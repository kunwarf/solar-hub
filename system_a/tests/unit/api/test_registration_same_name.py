"""Users who share a first name must all be able to register."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from system_a.app.application.services.registration_service import (
    RegistrationRequest,
    RegistrationService,
)


async def _register(first_name, email):
    users = AsyncMock()
    users.get_by_email.return_value = None
    hasher = MagicMock()
    hasher.hash.return_value = "hashed"
    uow = AsyncMock()
    for repository in (uow.users, uow.organizations, uow.sites):
        repository.add.side_effect = lambda entity: entity
    service = RegistrationService(users, hasher, MagicMock(), AsyncMock())
    result = await service.register(
        RegistrationRequest(
            email=email, password="Test1234!x", first_name=first_name, last_name="User"
        ),
        uow,
    )
    assert result.success, result.error
    return uow.organizations.add.await_args.args[0]


@pytest.mark.asyncio
async def test_same_first_name_gets_same_name_but_different_slug():
    first = await _register("Ali", "ali1@example.com")
    second = await _register("Ali", "ali2@example.com")
    assert first.name == second.name == "Ali's Organization"
    assert first.slug != second.slug
    assert first.slug.startswith("alis-organization-")


@pytest.mark.asyncio
async def test_slug_fits_the_column_for_a_long_first_name():
    org = await _register("A" * 100, "long@example.com")
    assert len(org.slug) <= 100
