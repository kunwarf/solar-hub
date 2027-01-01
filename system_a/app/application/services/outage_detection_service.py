"""
Outage Detection Service.

Runs as a background job (every 2 minutes via APScheduler).
Reads Redis telemetry for every online site, detects grid on/off transitions,
and writes records to the grid_outages table.

The grid state comes from the inverters themselves (status.grid_connected, see
device_server/telemetry/inverter_status.py). Zero grid power is not an outage: a
home that lives on its battery, or exports nothing, reads 0 W with the grid on.
While no inverter tells, nothing changes: a data logger without power says nothing
about the grid.

The open row in grid_outages is the only state, so a restart loses nothing.
"""
import logging
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional
from uuid import UUID, uuid4

logger = logging.getLogger(__name__)

# Pakistan Standard Time
_PKT = timezone(timedelta(hours=5))

_MIN_OUTAGE_MINUTES    = 2      # ignore flickers shorter than this


class OutageDetectionService:
    """
    Detects and records grid outage events from live telemetry.

    Designed to run as a periodic background task.  It is stateless between
    calls: an outage is open while its row has no end.
    """

    def __init__(
        self,
        telemetry_cache,       # TelemetryCacheReader
        session_factory,       # async_sessionmaker[AsyncSession]
    ) -> None:
        self._cache = telemetry_cache
        self._session_factory = session_factory

    # =========================================================================
    # Public entry point (called by scheduler)
    # =========================================================================

    async def run_detection_cycle(
        self,
        sites: List[Dict],   # [{site_id, device_serials: [...]}]
    ) -> None:
        """
        Check every site and update outage records.

        Called every 2 minutes by the APScheduler job.
        Each site is processed independently; failures for one site do not
        affect others.
        """
        for site in sites:
            try:
                await self._check_site(
                    site_id=UUID(site["site_id"]),
                    device_serials=site["device_serials"],
                )
            except Exception as exc:
                logger.warning(
                    "[outage] Error checking site=%s: %s",
                    site["site_id"], exc, exc_info=True,
                )

    # =========================================================================
    # Per-site logic
    # =========================================================================

    async def _check_site(
        self,
        site_id: UUID,
        device_serials: List[str],
    ) -> None:
        """Detect grid state for a site and write events to DB."""
        grid_on, serial = await self._detect_grid_state(device_serials)
        if grid_on is None:
            return
        active = await self._active_outage(site_id)
        now = datetime.now(timezone.utc)
        if grid_on and active:
            await self._close_outage(active, now)
            logger.info("[outage] site=%s grid RESTORED at %s UTC", site_id, now.isoformat())
        elif not grid_on and not active:
            outage_id = await self._open_outage(site_id, serial, now)
            logger.info("[outage] site=%s grid DOWN — new outage %s started at %s UTC",
                        site_id, outage_id, now.isoformat())

    async def _detect_grid_state(
        self,
        device_serials: List[str],
    ) -> tuple[Optional[bool], Optional[str]]:
        """
        Return (grid_is_on, serial of the inverter that says so).

        The grid is on when any inverter sees it, and None when no inverter tells.
        """
        without_grid = None
        for serial in device_serials:
            telemetry = await self._cache.get_telemetry(serial)
            if not telemetry or telemetry.get("device_type") != "inverter":
                continue
            connected = telemetry.get("status", {}).get("grid_connected")
            if connected:
                return True, serial
            if connected is False:
                without_grid = without_grid or serial
        return (False, without_grid) if without_grid else (None, None)

    async def _active_outage(self, site_id: UUID):
        async with self._session_factory() as session:
            from ...infrastructure.database.repositories.ai_repository import (
                SQLAlchemyGridOutageRepository,
            )
            return await SQLAlchemyGridOutageRepository(session).get_active_outage(site_id)

    async def _open_outage(
        self,
        site_id: UUID,
        detected_by_serial: Optional[str],
        started_at: datetime,
    ) -> str:
        """Insert a new outage row and return the outage UUID string."""
        from ...domain.entities.ai_entities import GridOutage

        now_pkt = started_at.astimezone(_PKT)
        outage = GridOutage(
            id=uuid4(),
            site_id=site_id,
            started_at=started_at,
            day_of_week=now_pkt.weekday(),
            week_of_year=int(now_pkt.strftime("%W")),
            month_pkt=now_pkt.month,
            started_hour_pkt=now_pkt.hour,
            detected_by_serial=detected_by_serial,
        )

        async with self._session_factory() as session:
            from ...infrastructure.database.repositories.ai_repository import (
                SQLAlchemyGridOutageRepository,
            )
            repo = SQLAlchemyGridOutageRepository(session)
            saved = await repo.add(outage)
            await session.commit()
            return str(saved.id)

    async def _close_outage(self, outage, ended_at: datetime) -> None:
        """
        Update an existing outage row with its end time and duration.

        Ignores outages shorter than _MIN_OUTAGE_MINUTES (flickering).
        """
        outage.close(ended_at)
        if outage.duration_minutes < _MIN_OUTAGE_MINUTES:
            logger.debug("[outage] Ignoring %dmin flicker (outage %s)", outage.duration_minutes, outage.id)
            await self._delete_outage(outage.id)
        else:
            await self._update_outage_end(outage)

    async def _update_outage_end(self, outage) -> None:
        async with self._session_factory() as session:
            from ...infrastructure.database.repositories.ai_repository import (
                SQLAlchemyGridOutageRepository,
            )
            repo = SQLAlchemyGridOutageRepository(session)
            await repo.close_outage(outage)
            await session.commit()

    async def _delete_outage(self, outage_id: UUID) -> None:
        async with self._session_factory() as session:
            from sqlalchemy import delete
            from ...infrastructure.database.models.ai_models import GridOutageModel
            await session.execute(
                delete(GridOutageModel).where(GridOutageModel.id == outage_id)
            )
            await session.commit()
