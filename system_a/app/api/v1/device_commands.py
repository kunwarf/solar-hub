"""
Device Commands API endpoints.

Provides endpoints for sending commands to physical devices and querying their current settings.
Settings are NOT stored in database - they are read from and written to actual devices.
Frontend uses localStorage for caching.
"""
import logging
from typing import Any, Dict, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from ..dependencies import (
    get_current_user,
    get_unit_of_work,
    get_system_b_client_instance,
)
from ...application.interfaces.unit_of_work import UnitOfWork
from ...domain.entities.user import User
from ...infrastructure.external.system_b_client import SystemBClient, SystemBClientError


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/devices", tags=["Device Commands"])


# ============== Request/Response Schemas ==============


class QuerySettingsRequest(BaseModel):
    """Request to query current settings from device"""

    setting_keys: Optional[list[str]] = Field(
        None,
        description="Specific setting keys to query. If None, query all settings."
    )


class QuerySettingsResponse(BaseModel):
    """Response from device settings query"""

    command_id: str
    status: str = "pending"
    settings: Optional[Dict[str, Any]] = None
    message: Optional[str] = None


class RebootDataloggerResponse(BaseModel):
    """Response from datalogger reboot command dispatch"""

    command_id: str
    status: str = "pending"
    message: Optional[str] = None


class UpdateSettingsRequest(BaseModel):
    """Request to update device settings"""

    settings: Dict[str, Any] = Field(..., description="Settings to update on device")
    apply_immediately: bool = Field(True, description="Apply settings immediately or queue for later")


class UpdateSettingsResponse(BaseModel):
    """Response from settings update command"""

    command_id: str
    status: str = "pending"
    message: str


class CommandStatusResponse(BaseModel):
    """Command execution status"""

    command_id: str
    status: str  # pending, sent, acknowledged, completed, failed, timeout
    progress: Optional[int] = None  # 0-100
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    created_at: str
    updated_at: Optional[str] = None


class SettingAuthor(BaseModel):
    """Who or what changed a setting"""

    source: str = Field("user", description="user or goal")
    name: Optional[str] = Field(None, description="Person, or name of the goal")
    is_me: bool = False
    reason: Optional[str] = None


class SettingChange(BaseModel):
    """What one save did to one setting"""

    key: str
    previous: Any = None
    requested: Any = None
    value: Any = Field(None, description="Value read back from the inverter")
    status: str  # saved, rejected, not_confirmed, not_written, rolled_back
    error: Optional[str] = None


class SettingSave(BaseModel):
    """One save, with everything it changed"""

    id: str
    at: str
    author: SettingAuthor
    changes: list[SettingChange]


class SettingLastWrite(BaseModel):
    """The last time a setting was written from here"""

    at: str
    author: SettingAuthor
    value: Any = None
    confirmed: bool = True


class SettingChangesResponse(BaseModel):
    """Change history and the last write of every setting"""

    saves: list[SettingSave]
    has_more: bool = False
    last_writes: Dict[str, SettingLastWrite] = Field(default_factory=dict)


# ============== Helper Functions ==============


def _changes_of(save: Dict[str, Any]) -> list[SettingChange]:
    """What a stored update_settings command changed, or tried to change."""
    results = (save.get("result") or {}).get("results")
    if isinstance(results, dict) and results:
        return [
            SettingChange(key=key, **{k: r.get(k) for k in ("previous", "requested", "value", "status", "error")})
            for key, r in results.items()
            # Already had this value: nothing happened
            if not (r.get("status") == "saved" and not r.get("changed"))
        ]
    # Never reached the inverter, or stored before results were kept per setting
    done = save.get("status") == "completed"
    return [
        SettingChange(
            key=key, requested=value, status="not_confirmed" if done else "not_written",
            error=save.get("error_message"),
        )
        for key, value in ((save.get("params") or {}).get("settings") or {}).items()
    ]


async def check_device_access(
    device_id: UUID,
    user: User,
    uow: UnitOfWork,
    require_manage: bool = False,
) -> None:
    """
    Check if user has access to the device.

    With require_manage=True the user must also be allowed to change device
    settings (viewers are refused).
    """
    device = await uow.devices.get_by_id(device_id)

    if not device:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Device not found",
        )

    # Check organization membership
    org = await uow.organizations.get_by_id(device.organization_id)
    if not org:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Organization not found",
        )

    is_member = await uow.organizations.is_member(org.id, user.id)
    if not is_member:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have access to this device",
        )

    if require_manage and not org.can_manage_devices(user.id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your role does not allow changing device settings",
        )


# ============== API Endpoints ==============


@router.post(
    "/{device_id}/commands/query-settings",
    response_model=QuerySettingsResponse,
    summary="Query current settings from device",
    description="Sends a command to the physical device to read its current settings. "
                "Settings are returned from the actual device hardware, not from a database.",
)
async def query_device_settings(
    device_id: UUID,
    request: QuerySettingsRequest = QuerySettingsRequest(),
    current_user: User = Depends(get_current_user),
    uow: UnitOfWork = Depends(get_unit_of_work),
    system_b_client: SystemBClient = Depends(get_system_b_client_instance),
) -> QuerySettingsResponse:
    """Query current settings from the physical device."""
    logger.info("=" * 100)
    logger.info("[query-settings] ===== QUERY SETTINGS API CALL START =====")
    logger.info("[query-settings] User: %s", current_user.email)
    logger.info("[query-settings] Device ID: %s", device_id)
    logger.info("[query-settings] Setting keys: %s", request.setting_keys or "ALL")
    logger.info("=" * 100)

    await check_device_access(device_id, current_user, uow)

    # Get device to find site_id
    device = await uow.devices.get_by_id(device_id)
    logger.info("[query-settings] Device found:")
    logger.info("[query-settings]   - Name: %s", device.name)
    logger.info("[query-settings]   - Serial: %s", device.serial_number)
    logger.info("[query-settings]   - Site ID: %s", device.site_id)

    try:
        # Send query command to device via System B
        logger.info("-" * 100)
        logger.info("[query-settings] STEP 1: Sending command to System B")
        logger.info("[query-settings] Endpoint: POST /api/v1/commands/")
        logger.info("[query-settings] Payload:")
        logger.info("[query-settings]   - device_id: %s", device_id)
        logger.info("[query-settings]   - site_id: %s", device.site_id)
        logger.info("[query-settings]   - command_type: query_settings")
        logger.info("[query-settings]   - priority: 7")
        logger.info("[query-settings]   - expires_in: 15 minutes")

        command_response = await system_b_client.send_command(
            device_id=device_id,
            site_id=device.site_id,
            command_type="query_settings",
            command_params={
                "setting_keys": request.setting_keys,
            } if request.setting_keys else None,
            device_serial=device.serial_number,
            priority=7,
            # 15 min queue lifetime — leaves room for command_worker to pick
            # up a slow device without the command silently expiring while a
            # frontend retry is still in flight.
            expires_in_minutes=15,
        )

        logger.info("-" * 100)
        logger.info("[query-settings] STEP 2: System B Response Received")
        logger.info("[query-settings] Response type: %s", type(command_response))
        logger.info("[query-settings] Response keys: %s", list(command_response.keys()) if isinstance(command_response, dict) else "N/A")
        logger.info("[query-settings] Command ID: %s", command_response.get("id"))
        logger.info("[query-settings] Status: %s", command_response.get("status"))
        logger.info("[query-settings] Has 'result' key: %s", "result" in command_response)

        if command_response.get("result"):
            logger.info("[query-settings] Result exists:")
            result = command_response.get("result", {})
            logger.info("[query-settings]   - Result type: %s", type(result))
            logger.info("[query-settings]   - Result keys: %s", list(result.keys()) if isinstance(result, dict) else "N/A")
            logger.info("[query-settings]   - Has 'settings': %s", "settings" in result)
            if result.get("settings"):
                logger.info("[query-settings]   - Settings count: %d", len(result.get("settings", {})))
                logger.info("[query-settings]   - First 5 setting keys: %s", list(result.get("settings", {}).keys())[:5])
        else:
            logger.info("[query-settings] Result is None or empty (expected for 'pending' status)")

        logger.info("-" * 100)
        logger.info("[query-settings] STEP 3: Building Response")
        response = QuerySettingsResponse(
            command_id=command_response.get("id", ""),
            status=command_response.get("status", "pending"),
            settings=command_response.get("result", {}).get("settings") if command_response.get("result") else None,
            message="Settings query command sent to device",
        )

        logger.info("[query-settings] Response to frontend:")
        logger.info("[query-settings]   - command_id: %s", response.command_id)
        logger.info("[query-settings]   - status: %s", response.status)
        logger.info("[query-settings]   - has settings: %s", response.settings is not None)
        if response.settings:
            logger.info("[query-settings]   - settings count: %d", len(response.settings))
        logger.info("[query-settings]   - message: %s", response.message)

        logger.info("-" * 100)
        logger.info("[query-settings] IMPORTANT ARCHITECTURAL NOTES:")
        logger.info("[query-settings] 1. System A does NOT store command or result locally")
        logger.info("[query-settings] 2. System B owns the command and its result")
        logger.info("[query-settings] 3. Frontend MUST poll GET /commands/{command_id}/status")
        logger.info("[query-settings] 4. System A will proxy the status request to System B")
        logger.info("=" * 100)
        logger.info("[query-settings] ===== QUERY SETTINGS API CALL END =====")
        logger.info("=" * 100)

        return response

    except SystemBClientError as e:
        logger.error("=" * 100)
        logger.error("[query-settings] ERROR: System B client failure")
        logger.error("[query-settings] Status code: %s", e.status_code)
        logger.error("[query-settings] Error message: %s", str(e))
        logger.error("=" * 100)
        raise HTTPException(
            status_code=e.status_code or status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to query device settings: {str(e)}",
        )


@router.post(
    "/{device_id}/commands/update-settings",
    response_model=UpdateSettingsResponse,
    summary="Update device settings",
    description="Sends a command to the physical device to update its settings. "
                "Settings are written directly to the device hardware.",
)
async def update_device_settings(
    device_id: UUID,
    request: UpdateSettingsRequest,
    current_user: User = Depends(get_current_user),
    uow: UnitOfWork = Depends(get_unit_of_work),
    system_b_client: SystemBClient = Depends(get_system_b_client_instance),
) -> UpdateSettingsResponse:
    """Update settings on the physical device."""
    await check_device_access(device_id, current_user, uow, require_manage=True)
    device = await uow.devices.get_by_id(device_id)
    return await send_settings(
        device, request.settings, current_user, system_b_client,
        source="user", apply_immediately=request.apply_immediately)


async def send_settings(
    device,
    settings: Dict[str, Any],
    current_user: User,
    system_b_client: SystemBClient,
    *,
    source: str,
    apply_immediately: bool = True,
    **origin: Any,
) -> UpdateSettingsResponse:
    """
    Send a settings save to the inverter.  ``source`` is "user" or "goal";
    a goal adds its name (goal) and the reason, which the history shows.
    """
    try:
        command_response = await system_b_client.send_command(
            device_id=device.id,
            site_id=device.site_id,
            command_type="update_settings",
            command_params={
                "settings": settings,
                "apply_immediately": apply_immediately,
                "updated_by": str(current_user.id),
                "updated_by_email": str(current_user.email),
                "source": source,
                **origin,
            },
            device_serial=device.serial_number,  # Pass serial for direct lookup in System B
            priority=4,  # Lower runs first: saves go before reads (7)
            expires_in_minutes=10,
        )

        return UpdateSettingsResponse(
            command_id=command_response.get("id", ""),
            status=command_response.get("status", "pending"),
            message="Settings update command sent to device successfully",
        )

    except SystemBClientError as e:
        raise HTTPException(
            status_code=e.status_code or status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to update device settings: {str(e)}",
        )


@router.post(
    "/{device_id}/commands/reboot-datalogger",
    response_model=RebootDataloggerResponse,
    summary="Reboot the ESP32 datalogger",
    description=(
        "Sends a reboot command to the ESP32 datalogger itself.  This is "
        "different from the inverter 'restart' command — only the datalogger "
        "reboots; the connected inverter/battery is not affected.\n\n"
        "Delivery: queued as a datalogger-scope command in System B.  The "
        "ESP32 firmware polls GET /commands/pending/{id}?scope=datalogger "
        "every ~30s and executes machine.reset() locally.  Frontend should "
        "poll GET /devices/{id}/commands/{command_id}/status for completion."
    ),
)
async def reboot_datalogger(
    device_id: UUID,
    current_user: User = Depends(get_current_user),
    uow: UnitOfWork = Depends(get_unit_of_work),
    system_b_client: SystemBClient = Depends(get_system_b_client_instance),
) -> RebootDataloggerResponse:
    """Reboot the ESP32 datalogger via the datalogger-scope command queue."""
    await check_device_access(device_id, current_user, uow)

    device = await uow.devices.get_by_id(device_id)

    logger.info(
        "[reboot-datalogger] Dispatching reboot for device %s (serial=%s) by user %s",
        device_id,
        device.serial_number,
        current_user.email,
    )

    try:
        # 30 min expiry — if the datalogger is offline right now, the reboot
        # will apply when it comes back within that window, which is exactly
        # the recovery case this button is designed for.  Priority 3 is
        # below settings writes (7-8) so we don't block operational commands.
        command_response = await system_b_client.send_command(
            device_id=device_id,
            site_id=device.site_id,
            command_type="reboot_datalogger",
            command_params=None,
            device_serial=device.serial_number,
            priority=3,
            expires_in_minutes=30,
        )

        return RebootDataloggerResponse(
            command_id=command_response.get("id", ""),
            status=command_response.get("status", "pending"),
            message="Reboot command queued — datalogger will pick it up on next poll (~30s)",
        )

    except SystemBClientError as e:
        logger.error("[reboot-datalogger] System B error: %s", str(e))
        raise HTTPException(
            status_code=e.status_code or status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to queue datalogger reboot: {str(e)}",
        )


@router.get(
    "/{device_id}/commands/{command_id}/status",
    response_model=CommandStatusResponse,
    summary="Get command execution status",
    description="Check the status of a previously sent command to see if it completed successfully.",
)
async def get_command_status(
    device_id: UUID,
    command_id: UUID,
    current_user: User = Depends(get_current_user),
    uow: UnitOfWork = Depends(get_unit_of_work),
    system_b_client: SystemBClient = Depends(get_system_b_client_instance),
) -> CommandStatusResponse:
    """Get the status of a command."""
    logger.info("=" * 100)
    logger.info("[command-status] ===== GET COMMAND STATUS API CALL START =====")
    logger.info("[command-status] User: %s", current_user.email)
    logger.info("[command-status] Device ID: %s", device_id)
    logger.info("[command-status] Command ID: %s", command_id)
    logger.info("=" * 100)

    await check_device_access(device_id, current_user, uow)

    try:
        # Get command status from System B
        logger.info("-" * 100)
        logger.info("[command-status] STEP 1: Querying System B for command status")
        logger.info("[command-status] Endpoint: GET /api/v1/commands/%s", command_id)

        command_status = await system_b_client.get_command_status(command_id)

        logger.info("-" * 100)
        logger.info("[command-status] STEP 2: System B Response Received")
        logger.info("[command-status] Response type: %s", type(command_status))
        logger.info("[command-status] Response keys: %s", list(command_status.keys()) if isinstance(command_status, dict) else "N/A")
        logger.info("[command-status] Status: %s", command_status.get("status"))
        logger.info("[command-status] Progress: %s", command_status.get("progress"))
        logger.info("[command-status] Has error_message: %s", bool(command_status.get("error_message")))
        logger.info("[command-status] Has result: %s", bool(command_status.get("result")))

        if command_status.get("result"):
            result = command_status.get("result", {})
            logger.info("[command-status] Result details:")
            logger.info("[command-status]   - Result type: %s", type(result))
            logger.info("[command-status]   - Result keys: %s", list(result.keys()) if isinstance(result, dict) else "N/A")
            logger.info("[command-status]   - Has 'settings': %s", "settings" in result)
            if result.get("settings"):
                logger.info("[command-status]   - Settings type: %s", type(result.get("settings")))
                logger.info("[command-status]   - Settings count: %d", len(result.get("settings", {})))
                logger.info("[command-status]   - First 5 settings: %s", list(result.get("settings", {}).keys())[:5])
            logger.info("[command-status]   - Has 'success': %s (value: %s)", "success" in result, result.get("success"))
            logger.info("[command-status]   - Has 'error': %s (value: %s)", "error" in result, result.get("error"))
        else:
            logger.info("[command-status] Result is None/empty (command may still be pending)")

        logger.info("-" * 100)
        logger.info("[command-status] STEP 3: Building Response for Frontend")

        response = CommandStatusResponse(
            command_id=str(command_id),
            status=command_status.get("status", "unknown"),
            progress=command_status.get("progress"),
            result=command_status.get("result"),
            error=command_status.get("error_message"),
            created_at=command_status.get("created_at", ""),
            updated_at=command_status.get("updated_at"),
        )

        logger.info("[command-status] Response to frontend:")
        logger.info("[command-status]   - command_id: %s", response.command_id)
        logger.info("[command-status]   - status: %s", response.status)
        logger.info("[command-status]   - progress: %s", response.progress)
        logger.info("[command-status]   - has result: %s", response.result is not None)
        if response.result:
            logger.info("[command-status]   - result type: %s", type(response.result))
            if isinstance(response.result, dict):
                logger.info("[command-status]   - result keys: %s", list(response.result.keys()))
                if response.result.get("settings"):
                    logger.info("[command-status]   - SETTINGS FOUND: %d settings", len(response.result.get("settings", {})))
        logger.info("[command-status]   - has error: %s", response.error is not None)
        logger.info("[command-status]   - created_at: %s", response.created_at)
        logger.info("[command-status]   - updated_at: %s", response.updated_at)

        logger.info("-" * 100)
        logger.info("[command-status] CRITICAL CHECK:")
        if response.status == "completed" and response.result and response.result.get("settings"):
            logger.info("[command-status] ✅ SUCCESS: Command completed with settings data!")
            logger.info("[command-status] Frontend should receive %d settings", len(response.result.get("settings", {})))
        elif response.status == "completed" and not response.result:
            logger.error("[command-status] ⚠️  WARNING: Command completed but result is empty!")
        elif response.status == "pending":
            logger.info("[command-status] ⏳ Command still pending, frontend will poll again")
        elif response.status == "failed":
            logger.error("[command-status] ❌ Command failed: %s", response.error)

        logger.info("=" * 100)
        logger.info("[command-status] ===== GET COMMAND STATUS API CALL END =====")
        logger.info("=" * 100)

        return response

    except SystemBClientError as e:
        logger.error("=" * 100)
        logger.error("[command-status] ERROR: System B client failure")
        logger.error("[command-status] Status code: %s", e.status_code)
        logger.error("[command-status] Error message: %s", str(e))
        logger.error("=" * 100)
        if e.status_code == 404:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Command not found",
            )
        raise HTTPException(
            status_code=e.status_code or status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get command status: {str(e)}",
        )


@router.get(
    "/{device_id}/setting-changes",
    response_model=SettingChangesResponse,
    summary="Get the change history of the device settings",
    description="Who or which goal changed which setting, with old and new value, newest first. "
                "The first page also has the last write of every setting.",
)
async def get_setting_changes(
    device_id: UUID,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    current_user: User = Depends(get_current_user),
    uow: UnitOfWork = Depends(get_unit_of_work),
    system_b_client: SystemBClient = Depends(get_system_b_client_instance),
) -> SettingChangesResponse:
    """Get who changed which setting."""
    await check_device_access(device_id, current_user, uow)

    try:
        data = await system_b_client.get_setting_changes(device_id, limit=limit, offset=offset)
    except SystemBClientError as e:
        raise HTTPException(
            status_code=e.status_code or status.HTTP_502_BAD_GATEWAY,
            detail="Could not load the change history",
        )

    names: Dict[str, Optional[str]] = {str(current_user.id): current_user.full_name}

    async def author(params: Optional[Dict[str, Any]]) -> SettingAuthor:
        params = params or {}
        if params.get("source") == "goal":
            return SettingAuthor(source="goal", name=params.get("goal"), reason=params.get("reason"))
        user_id = params.get("updated_by")
        if user_id and user_id not in names:
            try:
                user = await uow.users.get_by_id(UUID(user_id))
            except ValueError:
                user = None
            names[user_id] = user.full_name if user else None
        return SettingAuthor(name=names.get(user_id), is_me=user_id == str(current_user.id))

    saves = []
    for save in data["saves"]:
        changes = _changes_of(save)
        if changes:
            saves.append(SettingSave(
                id=save["id"], at=save.get("completed_at") or save["created_at"],
                author=await author(save.get("params")), changes=changes,
            ))
    return SettingChangesResponse(
        saves=saves,
        has_more=data["has_more"],
        last_writes={
            w["key"]: SettingLastWrite(
                at=w["at"], value=w["value"], confirmed=w["confirmed"], author=await author(w["params"]),
            )
            for w in data["last_writes"]
        },
    )


@router.get(
    "/settings-schema/{protocol}",
    summary="Get settings schema for an inverter protocol",
    description=(
        "Returns the complete writable-field metadata for a given inverter protocol "
        "(powdrive, senergy, voltronic_pi30, voltronic_pi18, …). "
        "Frontend pages use this schema to render the correct controls, labels, "
        "units, and validation ranges without hard-coding them per page."
    ),
)
async def get_device_settings_schema(
    protocol: str,
    current_user: User = Depends(get_current_user),
    system_b_client: SystemBClient = Depends(get_system_b_client_instance),
) -> dict:
    """Proxy the settings schema request to System B."""
    try:
        return await system_b_client.get_settings_schema(protocol)
    except SystemBClientError as e:
        raise HTTPException(
            status_code=e.status_code or status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to fetch settings schema: {str(e)}",
        )


@router.get(
    "/{device_id}/commands",
    summary="List recent commands for device",
    description="Get a list of recent commands sent to this device.",
)
async def list_device_commands(
    device_id: UUID,
    limit: int = 10,
    current_user: User = Depends(get_current_user),
    uow: UnitOfWork = Depends(get_unit_of_work),
    system_b_client: SystemBClient = Depends(get_system_b_client_instance),
) -> list[CommandStatusResponse]:
    """List recent commands for a device."""
    await check_device_access(device_id, current_user, uow)

    try:
        commands = await system_b_client.get_device_commands(device_id, limit=limit)
    except SystemBClientError as e:
        logger.warning("Could not fetch commands from System B for device %s: %s", device_id, e)
        commands = []

    return [
        CommandStatusResponse(
            command_id=str(cmd.get("id", "")),
            status=str(cmd.get("status", "unknown")),
            progress=cmd.get("progress"),
            result=cmd.get("result"),
            error=cmd.get("error_message"),
            created_at=str(cmd.get("created_at", "")),
            updated_at=str(cmd.get("completed_at") or cmd.get("sent_at") or ""),
        )
        for cmd in commands
        if cmd
    ]
