"""A created command must be stored before the API answers."""
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import app.api.v1.commands as commands_api
from app.api.schemas.command_schemas import CommandCreateRequest
from app.domain.entities.command import DeviceCommand


async def test_command_is_committed_before_the_response():
    device_id, site_id = uuid4(), uuid4()
    command = DeviceCommand(
        id=uuid4(), device_id=device_id, site_id=site_id,
        command_type="query_settings", created_at=datetime.now(timezone.utc),
    )
    session = AsyncMock()
    with patch.object(commands_api, "CommandService") as service:
        service.return_value.create_command = AsyncMock(return_value=command)
        response = await commands_api.create_command(
            CommandCreateRequest(device_id=device_id, site_id=site_id, command_type="query_settings"),
            session,
        )
    session.commit.assert_awaited_once()
    assert response.id == command.id
