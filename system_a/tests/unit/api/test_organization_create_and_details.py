"""Creating an extra organization, and showing members with their email."""
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from system_a.app.api.schemas.organization_schemas import (
    OrganizationCreate,
    OrganizationSettingsSchema,
)
from system_a.app.api.v1.organizations import create_organization, get_organization
from system_a.app.domain.entities.organization import MembershipStatus, Organization
from system_a.app.domain.entities.user import UserRole
from system_a.app.domain.value_objects.email import Email


@pytest.mark.asyncio
async def test_creator_becomes_active_owner_and_settings_are_used():
    user = MagicMock(id=uuid4())
    uow = AsyncMock()
    uow.organizations.slug_exists.return_value = False
    uow.organizations.add.side_effect = lambda entity: entity

    response = await create_organization(
        request=OrganizationCreate(
            name="Second Org", settings=OrganizationSettingsSchema(max_sites=3)
        ),
        current_user=user,
        uow=uow,
    )

    assert response.slug == "second-org"
    assert response.settings.max_sites == 3
    (member,) = uow.organizations.add.await_args.args[0].members
    assert (member.user_id, member.role) == (user.id, UserRole.OWNER)
    assert member.status == MembershipStatus.ACTIVE
    assert member.accepted_at is not None
    uow.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_details_show_member_email_as_text():
    user = MagicMock(
        id=uuid4(), email=Email("owner@example.com"), first_name="Test", last_name="Owner"
    )
    org = Organization.create(name="Test Org", owner_id=user.id)
    uow = AsyncMock()
    uow.organizations.get_by_id.return_value = org
    uow.users.get_by_id.return_value = user
    uow.sites.count_by_organization_id.return_value = 1
    uow.devices.count_by_organization_id.return_value = 2

    response = await get_organization(org_id=org.id, current_user=user, uow=uow)

    assert response.members[0].email == "owner@example.com"
    assert (response.site_count, response.device_count) == (1, 2)
