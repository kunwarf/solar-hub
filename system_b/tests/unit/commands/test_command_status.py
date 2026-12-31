"""
Defect 5: a command whose result says success=False is stored as FAILED
(with the error and the result), not as COMPLETED.
"""
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from device_server.storage.command_db_client import CommandDatabaseClient, CommandStatus
from device_server.workers.command_worker import CommandWorker

from .fakes import Rig


def _worker(result):
    worker = CommandWorker()
    executor = MagicMock(spec=["execute"])
    executor.execute = AsyncMock(return_value=result)
    worker.set_executor(executor)
    completed, failed = AsyncMock(), AsyncMock()
    worker.set_mark_completed(completed)
    worker.set_mark_failed(failed)
    worker.set_mark_sent(AsyncMock())
    return worker, completed, failed


COMMAND = {"id": uuid4(), "device_id": uuid4(), "command_type": "update_settings",
           "command_params": {"settings": {"x": 1}}}


async def test_unsuccessful_result_is_marked_failed_with_error_and_result():
    result = {"success": False, "error": "x: Unknown setting 'x'",
              "results": {"x": {"status": "rejected"}}}
    worker, completed, failed = _worker(result)
    await worker._execute_command(COMMAND)
    completed.assert_not_called()
    failed.assert_awaited_once_with(COMMAND["id"], "x: Unknown setting 'x'", result)
    assert worker.get_stats()["commands_failed"] == 1
    assert worker.get_stats()["commands_processed"] == 0


async def test_successful_result_is_marked_completed():
    result = {"success": True, "error": None}
    worker, completed, failed = _worker(result)
    await worker._execute_command(COMMAND)
    completed.assert_awaited_once_with(COMMAND["id"], result)
    failed.assert_not_called()
    assert worker.get_stats()["commands_processed"] == 1


async def test_unsuccessful_result_without_error_text_still_fails():
    worker, completed, failed = _worker({"success": False})
    await worker._execute_command(COMMAND)
    completed.assert_not_called()
    assert failed.await_args.args[1] == "Command failed"


class _Session:
    def __init__(self, log):
        self.log = log

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, statement):
        self.log.append(statement.compile().params)

    async def commit(self):
        pass


def _client():
    client = CommandDatabaseClient.__new__(CommandDatabaseClient)
    log = []
    client.session_factory = lambda: _Session(log)
    return client, log


async def test_db_client_stores_failed_status_error_result_and_completed_at():
    client, log = _client()
    result = {"success": False, "results": {"x": {"status": "rejected"}}}
    await client.mark_failed(uuid4(), "boom", result)
    values = log[0]
    assert values["status"] == CommandStatus.FAILED.value == "failed"
    assert values["error_message"] == "boom"
    assert values["result"] == result
    assert values["completed_at"] is not None


async def test_db_client_mark_failed_without_result_leaves_result_alone():
    client, log = _client()
    await client.mark_failed(uuid4(), "executor crashed")
    assert "result" not in log[0] and log[0]["completed_at"] is not None


async def test_db_client_mark_completed_sets_completed_at():
    client, log = _client()
    await client.mark_completed(uuid4(), {"success": True})
    assert log[0]["status"] == "completed" and log[0]["completed_at"] is not None


async def test_rejected_update_reaches_the_database_as_failed():
    """Executor -> worker -> db callbacks, for a real rejected update."""
    rig = Rig("senergy")
    worker = CommandWorker()
    worker.set_executor(rig.executor)
    completed, failed = AsyncMock(), AsyncMock()
    worker.set_mark_completed(completed)
    worker.set_mark_failed(failed)
    await worker._execute_command({
        "id": uuid4(), "device_id": rig.device.device_id, "device_serial": "SIM0000001",
        "command_type": "update_settings",
        "command_params": {"settings": {"modbus_address": 5}},
    })
    completed.assert_not_called()
    _, error, stored = failed.await_args.args
    assert "Read-only" in error
    assert stored["success"] is False
    assert stored["results"]["modbus_address"]["status"] == "rejected"
