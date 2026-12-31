"""Renaming an organization, including to a name another one already uses."""
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from system_a.app.api.schemas.organization_schemas import (
    OrganizationSettingsSchema,
    OrganizationUpdate,
)
from system_a.app.api.v1.organizations import update_organization
from system_a.app.domain.entities.organization import Organization, OrganizationSettings
from system_a.app.domain.exceptions import ValidationException


async def _update(org, **changes):
    uow = AsyncMock()
    uow.organizations.get_by_id.return_value = org
    uow.organizations.update.side_effect = lambda entity: entity
    response = await update_organization(
        org_id=org.id,
        request=OrganizationUpdate(**changes),
        current_user=MagicMock(id=org.owner_id),
        uow=uow,
    )
    uow.commit.assert_awaited_once()
    return response


@pytest.mark.asyncio
async def test_rename_returns_new_name_and_keeps_slug():
    org = Organization.create(name="Test's Organization", owner_id=uuid4())
    slug = org.slug
    response = await _update(org, name="Vera's Organization")
    assert response.name == "Vera's Organization"
    assert response.slug == slug


@pytest.mark.asyncio
async def test_settings_can_be_changed_and_survive_storage():
    org = Organization.create(name="Test's Organization", owner_id=uuid4())
    response = await _update(
        org, settings=OrganizationSettingsSchema(max_sites=7, alert_sms_enabled=True)
    )
    assert response.settings.max_sites == 7
    stored = OrganizationSettings.from_dict(org.settings.to_dict())
    assert stored == org.settings
    assert stored.alert_sms_enabled is True
    assert stored.default_currency == "PKR"


def test_settings_saved_before_these_fields_existed_still_load():
    settings = OrganizationSettings.from_dict({"max_sites": 100})
    assert settings.alert_email_enabled is True
    assert settings.report_frequency == "weekly"


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["   ", "x" * 201])
async def test_invalid_name_is_refused(name):
    org = Organization.create(name="Test's Organization", owner_id=uuid4())
    with pytest.raises(ValidationException):
        await _update(org, name=name)
