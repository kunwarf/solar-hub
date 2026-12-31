"""
Changing device settings needs the device-management permission; reading does not.
"""
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from system_a.app.api.v1.device_commands import (
    QuerySettingsRequest,
    UpdateSettingsRequest,
    query_device_settings,
    update_device_settings,
)
from system_a.app.domain.entities.organization import (
    MembershipStatus,
    Organization,
    OrganizationMember,
)
from system_a.app.domain.entities.user import UserRole


def _setup(role=None, member_status=MembershipStatus.ACTIVE, owner=False):
    user = MagicMock(id=uuid4(), email="user@example.com")
    org = Organization(name="Test org", owner_id=user.id if owner else uuid4())
    if role is not None:
        org.members.append(
            OrganizationMember(
                organization_id=org.id, user_id=user.id, role=role, status=member_status
            )
        )
    uow = AsyncMock()
    uow.devices.get_by_id.return_value = MagicMock(
        organization_id=org.id, site_id=uuid4(), serial_number="TEST-001"
    )
    uow.organizations.get_by_id.return_value = org
    uow.organizations.is_member.return_value = True
    system_b = AsyncMock()
    system_b.send_command.return_value = {"id": str(uuid4()), "status": "pending"}
    return user, uow, system_b


async def _update(user, uow, system_b):
    return await update_device_settings(
        device_id=uuid4(),
        request=UpdateSettingsRequest(settings={"max_export_power_w": 3000}),
        current_user=user,
        uow=uow,
        system_b_client=system_b,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "role", [UserRole.OWNER, UserRole.ADMIN, UserRole.MANAGER, UserRole.INSTALLER]
)
async def test_managing_roles_can_change_settings(role):
    user, uow, system_b = _setup(role)
    assert (await _update(user, uow, system_b)).status == "pending"
    system_b.send_command.assert_awaited_once()


@pytest.mark.asyncio
async def test_organization_owner_can_change_settings():
    user, uow, system_b = _setup(owner=True)
    assert (await _update(user, uow, system_b)).status == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "role,member_status",
    [
        (UserRole.VIEWER, MembershipStatus.ACTIVE),
        (UserRole.ADMIN, MembershipStatus.PENDING),
        (UserRole.ADMIN, MembershipStatus.REMOVED),
    ],
)
async def test_others_are_refused_and_nothing_is_queued(role, member_status):
    user, uow, system_b = _setup(role, member_status)
    with pytest.raises(HTTPException) as exc:
        await _update(user, uow, system_b)
    assert exc.value.status_code == 403
    system_b.send_command.assert_not_awaited()


@pytest.mark.asyncio
async def test_viewer_can_still_read_settings():
    user, uow, system_b = _setup(UserRole.VIEWER)
    response = await query_device_settings(
        device_id=uuid4(),
        request=QuerySettingsRequest(setting_keys=["max_export_power_w"]),
        current_user=user,
        uow=uow,
        system_b_client=system_b,
    )
    assert response.status == "pending"
