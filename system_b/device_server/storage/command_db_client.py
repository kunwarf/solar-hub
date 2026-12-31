"""
Command Database Client for Device Server.

Provides database access to command queue for the CommandWorker.
"""
import logging
from typing import Any, Dict, List, Optional
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
from sqlalchemy.future import select
from sqlalchemy import and_, cast, func, or_, update, Column, String, Integer, DateTime, JSON, Text
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import declarative_base
from datetime import datetime, timedelta, timezone
from enum import Enum

from ..commands.command_definitions import DATALOGGER_COMMAND_TYPES
from ..config import DeviceRegistryDBSettings

# A command is given up after this long in "sent".  Must be longer than
# CommandWorker.command_timeout, so only commands of a stopped server match.
SENT_GIVE_UP_AFTER = timedelta(minutes=10)

# Define CommandStatus enum locally to avoid circular imports
class CommandStatus(str, Enum):
    """Command execution status."""
    PENDING = "pending"
    SENT = "sent"
    ACKNOWLEDGED = "acknowledged"
    COMPLETED = "completed"
    FAILED = "failed"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"

# Define minimal CommandModel locally to avoid cross-package imports
Base = declarative_base()

class CommandModel(Base):
    """Minimal command model for database operations."""
    __tablename__ = "device_commands"

    id = Column(PGUUID(as_uuid=True), primary_key=True)
    device_id = Column(PGUUID(as_uuid=True), nullable=False)
    site_id = Column(PGUUID(as_uuid=True), nullable=False)
    device_serial = Column(String(100), nullable=True)  # Optional: device serial for direct lookup
    command_type = Column(String(100), nullable=False)
    command_params = Column(JSON)
    status = Column(String(50), nullable=False)
    priority = Column(Integer, default=5)
    created_at = Column(DateTime(timezone=True), nullable=False)
    scheduled_at = Column(DateTime(timezone=True))
    sent_at = Column(DateTime(timezone=True))
    expires_at = Column(DateTime(timezone=True))
    completed_at = Column(DateTime(timezone=True))
    result = Column(JSON)  # Note: column is 'result', not 'result_data'
    error_message = Column(Text)

logger = logging.getLogger(__name__)


class CommandDatabaseClient:
    """
    Database client for accessing command queue.

    Provides methods for the CommandWorker to fetch and update commands.
    """

    def __init__(self, db_settings: DeviceRegistryDBSettings):
        """
        Initialize the command database client.

        Args:
            db_settings: Database connection settings.
        """
        self.db_settings = db_settings
        self.engine = None
        self.session_factory = None

    async def connect(self) -> None:
        """Establish database connection."""
        logger.info(f"[COMMAND_DB] Connecting to database: {self.db_settings.host}:{self.db_settings.port}/{self.db_settings.name}")

        self.engine = create_async_engine(
            self.db_settings.url,
            echo=False,
            pool_pre_ping=True,
            pool_size=5,
            max_overflow=10,
        )

        self.session_factory = async_sessionmaker(
            bind=self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )

        logger.info("[COMMAND_DB] Database connection established")

    async def disconnect(self) -> None:
        """Close database connection."""
        if self.engine:
            logger.info("[COMMAND_DB] Closing database connection")
            await self.engine.dispose()
            logger.info("[COMMAND_DB] Database connection closed")

    async def fetch_pending_commands(
        self,
        limit: int = 10,
        serials: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Fetch the next pending command of each device.

        Commands that are not due yet, have expired, or belong to the data
        logger itself are left alone.

        Args:
            limit: Maximum number of commands to fetch.
            serials: Only commands for these device serials (and commands
                without a serial).  None = all devices.

        Returns:
            List of command dictionaries.
        """
        if not self.session_factory:
            logger.error("[COMMAND_DB] Cannot fetch commands: not connected")
            return []

        try:
            async with self.session_factory() as session:
                now = datetime.now(timezone.utc)
                conditions = [
                    CommandModel.status == CommandStatus.PENDING.value,
                    CommandModel.command_type.notin_(DATALOGGER_COMMAND_TYPES),
                    or_(CommandModel.scheduled_at.is_(None), CommandModel.scheduled_at <= now),
                    or_(CommandModel.expires_at.is_(None), CommandModel.expires_at > now),
                ]
                if serials is not None:
                    conditions.append(or_(
                        CommandModel.device_serial.is_(None),
                        CommandModel.device_serial.in_(serials),
                    ))

                # One command per device, so a long queue for one device
                # cannot use up the limit.
                device = func.coalesce(
                    CommandModel.device_serial, cast(CommandModel.device_id, String)
                )
                next_ids = (
                    select(CommandModel.id)
                    .where(and_(*conditions))
                    .distinct(device)
                    .order_by(device, CommandModel.priority.asc(), CommandModel.created_at.asc())
                )
                result = await session.execute(
                    select(CommandModel)
                    .where(CommandModel.id.in_(next_ids))
                    .order_by(CommandModel.priority.asc(), CommandModel.created_at.asc())
                    .limit(limit)
                )

                models = result.scalars().all()

                commands = []
                for model in models:
                    commands.append({
                        "id": model.id,
                        "device_id": model.device_id,
                        "site_id": model.site_id,
                        "device_serial": model.device_serial,  # Include serial for direct lookup
                        "command_type": model.command_type,
                        "command_params": model.command_params or {},
                        "status": model.status,
                        "priority": model.priority,
                        "created_at": model.created_at,
                    })

                logger.debug(f"[COMMAND_DB] Fetched {len(commands)} pending commands")
                return commands

        except Exception as e:
            logger.error(f"[COMMAND_DB] Error fetching pending commands: {e}", exc_info=True)
            return []

    async def mark_sent(self, command_id: UUID) -> bool:
        """
        Claim a pending command by marking it as sent.

        Args:
            command_id: Command UUID.

        Returns:
            True if this call claimed it.  False if it is no longer pending
            (taken by another worker, cancelled, expired) or on an error; the
            caller must then not execute it.
        """
        if not self.session_factory:
            logger.error("[COMMAND_DB] Cannot mark command as sent: not connected")
            return False

        try:
            async with self.session_factory() as session:
                result = await session.execute(
                    update(CommandModel)
                    .where(
                        CommandModel.id == command_id,
                        CommandModel.status == CommandStatus.PENDING.value,
                    )
                    .values(status=CommandStatus.SENT.value, sent_at=datetime.now(timezone.utc))
                )
                await session.commit()
                return result.rowcount == 1

        except Exception as e:
            logger.error(f"[COMMAND_DB] Error marking command {command_id} as sent: {e}", exc_info=True)
            return False

    async def mark_completed(self, command_id: UUID, result_data: Optional[Dict[str, Any]] = None) -> None:
        """
        Mark command as completed.

        Args:
            command_id: Command UUID.
            result_data: Optional result data.
        """
        if not self.session_factory:
            logger.error("[COMMAND_DB] Cannot mark command as completed: not connected")
            return

        try:
            async with self.session_factory() as session:
                await session.execute(
                    update(CommandModel)
                    .where(CommandModel.id == command_id)
                    .values(
                        status=CommandStatus.COMPLETED.value,
                        completed_at=datetime.now(timezone.utc),
                        result=result_data,  # Column name is 'result'
                    )
                )
                await session.commit()
                logger.debug(f"[COMMAND_DB] Marked command {command_id} as COMPLETED with result: {result_data}")

        except Exception as e:
            logger.error(f"[COMMAND_DB] Error marking command {command_id} as completed: {e}", exc_info=True)

    async def mark_failed(
        self,
        command_id: UUID,
        error_message: str,
        result_data: Optional[Dict[str, Any]] = None,
    ) -> None:
        """
        Mark command as failed.

        Args:
            command_id: Command UUID.
            error_message: Error message.
            result_data: Optional executor result (kept so the caller can see
                         which settings were rejected and why).
        """
        if not self.session_factory:
            logger.error("[COMMAND_DB] Cannot mark command as failed: not connected")
            return

        try:
            async with self.session_factory() as session:
                await session.execute(
                    update(CommandModel)
                    .where(CommandModel.id == command_id)
                    .values(
                        status=CommandStatus.FAILED.value,
                        completed_at=datetime.now(timezone.utc),
                        error_message=error_message,
                        **({"result": result_data} if result_data is not None else {}),
                    )
                )
                await session.commit()
                logger.debug(f"[COMMAND_DB] Marked command {command_id} as FAILED: {error_message}")

        except Exception as e:
            logger.error(f"[COMMAND_DB] Error marking command {command_id} as failed: {e}", exc_info=True)

    async def expire_stale_commands(self) -> int:
        """
        Expire old pending commands, and commands that were sent but never
        finished because the server stopped meanwhile.

        Returns:
            Number of commands expired.
        """
        if not self.session_factory:
            logger.error("[COMMAND_DB] Cannot expire commands: not connected")
            return 0

        try:
            async with self.session_factory() as session:
                now = datetime.now(timezone.utc)
                # Expire commands that are past their expiration time
                result = await session.execute(
                    update(CommandModel)
                    .where(
                        CommandModel.status == CommandStatus.PENDING.value,
                        CommandModel.expires_at < now
                    )
                    .values(
                        status=CommandStatus.TIMEOUT.value,
                        error_message="Command expired before execution"
                    )
                )
                abandoned = await session.execute(
                    update(CommandModel)
                    .where(
                        CommandModel.status == CommandStatus.SENT.value,
                        CommandModel.command_type.notin_(DATALOGGER_COMMAND_TYPES),
                        func.coalesce(CommandModel.sent_at, CommandModel.created_at)
                        < now - SENT_GIVE_UP_AFTER,
                    )
                    .values(
                        status=CommandStatus.TIMEOUT.value,
                        error_message=(
                            "The server stopped before this finished. "
                            "Read the settings again to see what the inverter holds."
                        ),
                    )
                )
                await session.commit()

                count = result.rowcount + abandoned.rowcount
                if count > 0:
                    logger.info(f"[COMMAND_DB] Expired {count} stale commands")
                return count

        except Exception as e:
            logger.error(f"[COMMAND_DB] Error expiring stale commands: {e}", exc_info=True)
            return 0
