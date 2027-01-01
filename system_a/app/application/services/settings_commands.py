"""Reading and saving inverter settings through System B, for people and for goals."""
import asyncio
from typing import Any, Dict, List, Optional

from ...infrastructure.external.system_b_client import SystemBClient, SystemBClientError

DONE = ("completed", "failed", "timeout", "cancelled", "expired")


async def send_update(system_b: SystemBClient, device, settings: Dict[str, Any], user, *, source: str,
                      apply_immediately: bool = True, **origin: Any) -> Dict[str, Any]:
    """``source`` is "user" or "goal"; a goal adds its name (goal) and the reason, which the history shows."""
    return await system_b.send_command(
        device_id=device.id,
        site_id=device.site_id,
        command_type="update_settings",
        command_params={
            "settings": settings,
            "apply_immediately": apply_immediately,
            "updated_by": str(user.id),
            "updated_by_email": str(user.email),
            "source": source,
            **origin,
        },
        device_serial=device.serial_number,  # Pass serial for direct lookup in System B
        priority=4,  # Lower runs first: saves go before reads (7)
        expires_in_minutes=10,
    )


async def wait_for(system_b: SystemBClient, command: Dict[str, Any], seconds: float = 60, step: float = 2) -> Dict[str, Any]:
    """The finished command, or the unfinished one when the time is over."""
    for _ in range(int(seconds / step)):
        if str(command.get("status")).lower() in DONE:
            break
        await asyncio.sleep(step)
        command = await system_b.get_command_status(command["id"])
    return command


async def read_settings(system_b: SystemBClient, device, keys: List[str]) -> Optional[Dict[str, Any]]:
    """{values, read_only} as the inverter holds them now; None when it did not answer."""
    try:
        command = await wait_for(system_b, await system_b.send_command(
            device_id=device.id, site_id=device.site_id, command_type="query_settings",
            command_params={"setting_keys": keys}, device_serial=device.serial_number,
            priority=7, expires_in_minutes=2))
    except SystemBClientError:
        return None
    result = command.get("result") or {}
    values = {k: v for k, v in (result.get("settings") or {}).items() if v is not None}
    if str(command.get("status")).lower() != "completed" or not values:
        return None
    return {"values": values, "read_only": sorted(result.get("read_only") or {})}


async def save_settings(system_b: SystemBClient, device, settings: Dict[str, Any], user, **origin: Any) -> Dict[str, Any]:
    """
    Save and wait.  What was not confirmed is sent once more; every save is read
    back by the device server.  Returns {saved: {key: value}, failed: {key: error}}.
    """
    saved: Dict[str, Any] = {}
    left, errors = dict(settings), {}
    for _ in range(2):
        try:
            command = await wait_for(system_b, await send_update(system_b, device, left, user, **origin))
        except SystemBClientError as e:
            errors = {k: str(e) for k in left}
            continue
        results = (command.get("result") or {}).get("results") or {}
        for key in list(left):
            if (results.get(key) or {}).get("status") == "saved":
                saved[key] = left.pop(key)
        errors = {k: (results.get(k) or {}).get("error") or command.get("error_message") or "no answer" for k in left}
        if not left:
            break
    return {"saved": saved, "failed": errors}
