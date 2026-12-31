"""
Command execution worker.

Processes commands from the queue and dispatches them to devices.
"""
import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional, Protocol
from uuid import UUID

logger = logging.getLogger(__name__)


class CommandExecutor(Protocol):
    """Protocol for command executors."""

    async def execute(
        self,
        device_id: UUID,
        command_type: str,
        command_params: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Execute a command on a device."""
        ...


class CommandWorker:
    """
    Background worker for processing device commands.

    Fetches pending commands from the database and dispatches
    them to devices through registered executors.  Devices are served side by
    side; each device gets one command at a time.
    """

    def __init__(
        self,
        poll_interval: float = 1.0,
        batch_size: int = 10,
        max_concurrent: int = 50,
        command_timeout: float = 300.0,
    ):
        """
        Initialize the command worker.

        Args:
            poll_interval: Interval between queue checks in seconds.
            batch_size: Maximum commands to process per cycle.
            max_concurrent: Maximum devices served at the same time.
            command_timeout: Seconds after which a command that hangs is
                given up, so it cannot block its device for good.
        """
        self.poll_interval = poll_interval
        self.batch_size = batch_size
        self.max_concurrent = max_concurrent
        self.command_timeout = command_timeout

        # Command in progress per device
        self._active: Dict[Any, asyncio.Task] = {}
        self._wake = asyncio.Event()

        # Executor callback
        self._executor: Optional[CommandExecutor] = None

        # Database callbacks
        self._fetch_pending: Optional[Callable] = None
        self._mark_sent: Optional[Callable] = None
        self._mark_completed: Optional[Callable] = None
        self._mark_failed: Optional[Callable] = None
        self._expire_stale: Optional[Callable] = None
        self._connected_serials: Optional[Callable] = None

        # State
        self._running = False
        self._task: Optional[asyncio.Task] = None
        self._shutdown_event = asyncio.Event()

        # Stats
        self._commands_processed = 0
        self._commands_failed = 0
        self._last_check_time: Optional[datetime] = None

    def set_executor(self, executor: CommandExecutor) -> None:
        """Set the command executor."""
        self._executor = executor

    def set_fetch_pending(self, callback: Callable) -> None:
        """Set callback to fetch pending commands."""
        self._fetch_pending = callback

    def set_mark_sent(self, callback: Callable) -> None:
        """Set callback to mark command as sent."""
        self._mark_sent = callback

    def set_mark_completed(self, callback: Callable) -> None:
        """Set callback to mark command as completed."""
        self._mark_completed = callback

    def set_mark_failed(self, callback: Callable) -> None:
        """Set callback to mark command as failed."""
        self._mark_failed = callback

    def set_expire_stale(self, callback: Callable) -> None:
        """Set callback to expire stale commands."""
        self._expire_stale = callback

    def set_connected_serials(self, callback: Callable) -> None:
        """Set callback returning the serials of connected devices.

        Called with the ids of busy devices, which it must leave out.
        """
        self._connected_serials = callback

    async def start(self) -> None:
        """Start the command worker."""
        if self._running:
            logger.warning("Command worker already running")
            return

        logger.info("Starting command worker")
        self._running = True
        self._shutdown_event.clear()

        self._task = asyncio.create_task(
            self._run_loop(),
            name="command_worker",
        )

    async def stop(self) -> None:
        """Stop the command worker."""
        if not self._running:
            return

        logger.info("Stopping command worker")
        self._running = False
        self._shutdown_event.set()

        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

        # Let commands in progress finish: a write must not stop half-way
        await self.wait_idle(timeout=20)
        for task in list(self._active.values()):
            task.cancel()

        logger.info(
            f"Command worker stopped. "
            f"Processed: {self._commands_processed}, Failed: {self._commands_failed}"
        )

    async def _run_loop(self) -> None:
        """Main processing loop."""
        logger.debug("Command worker loop started")

        next_expire = 0.0

        while self._running:
            try:
                self._last_check_time = datetime.now(timezone.utc)

                # Expire stale commands on startup and once a minute
                now = asyncio.get_running_loop().time()
                if now >= next_expire:
                    await self._run_expire_stale()
                    next_expire = now + 60

                # Process pending commands
                self._wake.clear()
                await self._process_pending_commands()

                # Wait for the next cycle, or until a device becomes free
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=self.poll_interval)
                    await asyncio.sleep(0.05)  # No busy loop if claims keep failing
                except asyncio.TimeoutError:
                    pass  # Normal timeout

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in command worker loop: {e}")
                await asyncio.sleep(5)  # Brief pause on error

        logger.debug("Command worker loop ended")

    async def _process_pending_commands(self) -> None:
        """Start the next command of every idle device."""
        if not self._fetch_pending or not self._executor:
            # Log why we're not processing
            if not self._fetch_pending:
                logger.warning("[COMMAND_WORKER] Cannot process commands: _fetch_pending callback not set")
            if not self._executor:
                logger.warning("[COMMAND_WORKER] Cannot process commands: executor not set")
            return

        try:
            # Fetch pending commands
            logger.debug("[COMMAND_WORKER] Fetching pending commands (batch_size=%d)", self.batch_size)
            limit = min(self.batch_size, self.max_concurrent - len(self._active))
            if limit <= 0:
                return
            if self._connected_serials:
                commands = await self._fetch_pending(
                    limit=limit, serials=self._connected_serials(set(self._active))
                )
            else:
                commands = await self._fetch_pending(limit=limit)

            if commands:
                logger.info("[COMMAND_WORKER] Fetched %d pending commands", len(commands))
            else:
                logger.debug("[COMMAND_WORKER] No pending commands found")

            for command in commands:
                self._start_command(command)

        except Exception as e:
            logger.error(f"[COMMAND_WORKER] Error fetching pending commands: {e}", exc_info=True)

    def _start_command(self, command: Dict[str, Any]) -> None:
        """Run a command in the background unless its device is busy."""
        device: Any = command.get("device_id")
        serial = command.get("device_serial")
        if serial and hasattr(self._executor, "device_manager"):
            # A device is known by its own serial and by its logger's serial;
            # both must lead to the same queue.
            state = self._executor.device_manager.get_device_by_serial(serial)
            if state:
                device = state.device_id
        if device in self._active:
            return  # Stays PENDING until the device is free

        task = asyncio.create_task(self._execute_command(command), name=f"command_{command.get('id')}")
        self._active[device] = task

        def finished(_: asyncio.Task) -> None:
            self._active.pop(device, None)
            self._wake.set()

        task.add_done_callback(finished)

    async def wait_idle(self, timeout: Optional[float] = None) -> None:
        """Wait until the commands in progress have finished."""
        if self._active:
            await asyncio.wait(list(self._active.values()), timeout=timeout)

    async def _execute_command(self, command: Dict[str, Any]) -> None:
        """
        Execute a single command.

        Args:
            command: Command dictionary with id, device_id, command_type, command_params, device_serial.
        """
        command_id = command.get("id")
        device_id = command.get("device_id")
        device_serial = command.get("device_serial")  # Get serial from command
        command_type = command.get("command_type")
        command_params = command.get("command_params") or {}

        # In a multi-process setup (polling-manager with N workers) every worker
        # polls the same device_commands table.  Only the worker that actually has
        # the device connected should process the command; all others must skip it
        # and leave it PENDING so the right worker picks it up.
        if device_serial and hasattr(self._executor, "device_manager"):
            if not self._executor.device_manager.get_device_by_serial(device_serial):
                logger.debug(
                    "[COMMAND_WORKER] Skipping command %s (device serial=%s not in this worker)",
                    command_id, device_serial,
                )
                return  # Leave command PENDING for the correct worker

        # Claim it: another worker may have taken it since it was fetched
        if self._mark_sent:
            try:
                claimed = await self._mark_sent(command_id)
            except Exception as e:
                logger.error(f"[COMMAND_WORKER] Failed to claim command {command_id}: {e}")
                return
            if claimed is False:
                logger.info(f"[COMMAND_WORKER] Command {command_id} is no longer pending, skipping")
                return

        logger.info(
            f"[COMMAND_WORKER] Executing command {command_id}: "
            f"type={command_type}, device={device_id}, serial={device_serial}, params={command_params}"
        )

        try:
            # Execute through device
            logger.info(f"[COMMAND_WORKER] Sending command {command_id} to device {device_id} via executor...")
            try:
                result = await asyncio.wait_for(
                    self._executor.execute(
                        device_id=device_id,
                        command_type=command_type,
                        command_params=command_params,
                        device_serial=device_serial,  # Pass serial for direct lookup
                    ),
                    timeout=self.command_timeout,
                )
            except asyncio.TimeoutError:
                raise RuntimeError(
                    f"The inverter did not finish within {self.command_timeout:.0f} s"
                ) from None

            logger.info(
                f"[COMMAND_WORKER] Command {command_id} executor result: "
                f"success={result.get('success')}, error={result.get('error')}"
            )

            if result.get("success") is False:
                # The executor ran but the device did not do what was asked
                # (validation error, NAK, value not kept, ...).  Store it as
                # FAILED together with the result, so the per-setting outcome
                # is still available to the caller.
                error_message = result.get("error") or "Command failed"
                if self._mark_failed:
                    await self._mark_failed(command_id, error_message, result)
                    logger.info(f"[COMMAND_WORKER] Marked command {command_id} as FAILED")
                self._commands_failed += 1
                logger.warning(
                    f"[COMMAND_WORKER] ✗ Command {command_id} failed: {error_message}"
                )
                return

            # Mark as completed
            if self._mark_completed:
                await self._mark_completed(command_id, result)
                logger.info(f"[COMMAND_WORKER] Marked command {command_id} as COMPLETED")

            self._commands_processed += 1
            logger.info(f"[COMMAND_WORKER] ✓ Command {command_id} completed successfully")

        except Exception as e:
            # Mark as failed
            logger.error(
                f"[COMMAND_WORKER] ✗ Command {command_id} execution failed: {e}",
                exc_info=True
            )

            if self._mark_failed:
                try:
                    await self._mark_failed(command_id, str(e))
                    logger.info(f"[COMMAND_WORKER] Marked command {command_id} as FAILED")
                except Exception as mark_err:
                    logger.error(f"[COMMAND_WORKER] Failed to mark command {command_id} as failed: {mark_err}")

            self._commands_failed += 1

    async def _run_expire_stale(self) -> None:
        """Expire stale commands."""
        if not self._expire_stale:
            return

        try:
            count = await self._expire_stale()
            if count > 0:
                logger.info(f"Expired {count} stale commands")
        except Exception as e:
            logger.error(f"Error expiring stale commands: {e}")

    def get_stats(self) -> Dict[str, Any]:
        """Get worker statistics."""
        return {
            "running": self._running,
            "commands_processed": self._commands_processed,
            "commands_failed": self._commands_failed,
            "last_check_time": self._last_check_time.isoformat() if self._last_check_time else None,
            "poll_interval": self.poll_interval,
            "batch_size": self.batch_size,
            "commands_active": len(self._active),
        }

    @property
    def is_running(self) -> bool:
        """Check if worker is running."""
        return self._running
