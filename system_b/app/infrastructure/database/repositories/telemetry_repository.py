"""
Repository for raw telemetry data in TimescaleDB.

Handles efficient batch inserts and time-series queries optimized for TimescaleDB.
"""
import logging
from datetime import datetime, timezone, timedelta
from typing import List, Optional, Dict, Any, Tuple
from uuid import UUID

from sqlalchemy import select, delete, func, and_, text, desc
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.telemetry_model import (
    TelemetryRawModel,
    IngestionBatchesModel,
    MetricDefinitionsModel,
)
from ....domain.entities.telemetry import (
    TelemetryPoint,
    TelemetryBatch,
    TelemetryAggregate,
    MetricDefinition,
    DataQuality,
    DeviceType,
)

logger = logging.getLogger(__name__)


_INTERVAL_UNIT_ALIASES = {
    "second": "seconds", "seconds": "seconds", "sec": "seconds", "secs": "seconds",
    "minute": "minutes", "minutes": "minutes", "min": "minutes", "mins": "minutes",
    "hour": "hours",     "hours": "hours",     "hr": "hours",     "hrs": "hours",
    "day": "days",       "days": "days",
    "week": "weeks",     "weeks": "weeks",
}


def _parse_pg_interval(spec: str) -> timedelta:
    """Parse a Postgres-style ``'1 hour'`` / ``'5 minutes'`` string.

    asyncpg requires a Python ``timedelta`` when binding a query parameter
    to the ``interval`` type — a raw string yields ``('str' object has no
    attribute 'days')``. The API accepts strings for ergonomics; this
    converts them for the driver.

    Months / years aren't representable as ``timedelta`` (variable length)
    and aren't used by any current caller, so we deliberately fail loudly
    if one shows up.
    """
    parts = spec.strip().split()
    if len(parts) != 2:
        raise ValueError(f"Unsupported interval format: {spec!r}")
    try:
        n = int(parts[0])
    except ValueError as exc:
        raise ValueError(f"Interval count must be an integer: {spec!r}") from exc
    unit = _INTERVAL_UNIT_ALIASES.get(parts[1].lower())
    if unit is None:
        raise ValueError(f"Unsupported interval unit in {spec!r}")
    return timedelta(**{unit: n})


class TelemetryRepository:
    """
    Repository for raw telemetry data.

    Optimized for TimescaleDB hypertables with batch inserts
    and time-range queries.
    """

    def __init__(self, session: AsyncSession):
        self._session = session

    # =========================================================================
    # Batch Ingestion
    # =========================================================================

    async def ingest_batch(self, batch: TelemetryBatch) -> Tuple[int, int]:
        """
        Ingest a batch of telemetry points.

        Uses PostgreSQL INSERT ... ON CONFLICT for upsert semantics.

        Args:
            batch: TelemetryBatch containing points to ingest.

        Returns:
            Tuple of (inserted_count, failed_count).
        """
        if not batch.points:
            return 0, 0

        # Create batch tracking record
        batch_record = IngestionBatchesModel(
            id=batch.batch_id or UUID(int=0),
            source_type=batch.source_type,
            source_identifier=batch.source_identifier,
            device_count=batch.device_count,
            record_count=batch.record_count,
            status="processing",
        )
        self._session.add(batch_record)
        await self._session.flush()

        inserted = 0
        failed = 0
        start_time = datetime.now(timezone.utc)

        try:
            # Prepare values for bulk insert
            values = []
            for point in batch.points:
                values.append({
                    "time": point.time,
                    "device_id": point.device_id,
                    "site_id": point.site_id,
                    "metric_name": point.metric_name,
                    "metric_value": point.metric_value,
                    "metric_value_str": point.metric_value_str,
                    "quality": point.quality.value if isinstance(point.quality, DataQuality) else point.quality,
                    "unit": point.unit,
                    "source": point.source,
                    "tags": point.tags,
                    "raw_value": point.raw_value,
                    "received_at": point.received_at,
                    "processed": point.processed,
                })

            # Use PostgreSQL upsert for handling duplicates
            stmt = pg_insert(TelemetryRawModel).values(values)
            stmt = stmt.on_conflict_do_update(
                index_elements=["time", "device_id", "metric_name"],
                set_={
                    "metric_value": stmt.excluded.metric_value,
                    "metric_value_str": stmt.excluded.metric_value_str,
                    "quality": stmt.excluded.quality,
                    "received_at": stmt.excluded.received_at,
                }
            )

            await self._session.execute(stmt)
            inserted = len(values)

            # Update batch record
            elapsed_ms = int((datetime.now(timezone.utc) - start_time).total_seconds() * 1000)
            batch_record.status = "completed"
            batch_record.completed_at = datetime.now(timezone.utc)
            batch_record.records_inserted = inserted
            batch_record.records_failed = failed
            batch_record.processing_time_ms = elapsed_ms

            await self._session.commit()

            logger.info(
                f"Ingested {inserted} telemetry points in {elapsed_ms}ms "
                f"(batch: {batch_record.id})"
            )

        except Exception as e:
            logger.error(f"Batch ingestion failed: {e}")
            batch_record.status = "failed"
            batch_record.completed_at = datetime.now(timezone.utc)
            batch_record.errors = {"error": str(e)}
            failed = len(batch.points)
            await self._session.commit()
            raise

        return inserted, failed

    async def ingest_points(self, points: List[TelemetryPoint]) -> int:
        """
        Ingest individual telemetry points.

        Args:
            points: List of TelemetryPoint to ingest.

        Returns:
            Number of points ingested.
        """
        if not points:
            return 0

        values = []
        for point in points:
            values.append({
                "time": point.time,
                "device_id": point.device_id,
                "site_id": point.site_id,
                "metric_name": point.metric_name,
                "metric_value": point.metric_value,
                "metric_value_str": point.metric_value_str,
                "quality": point.quality.value if isinstance(point.quality, DataQuality) else point.quality,
                "unit": point.unit,
                "source": point.source,
                "tags": point.tags,
                "raw_value": point.raw_value,
                "received_at": point.received_at,
                "processed": point.processed,
            })

        stmt = pg_insert(TelemetryRawModel).values(values)
        stmt = stmt.on_conflict_do_update(
            index_elements=["time", "device_id", "metric_name"],
            set_={
                "metric_value": stmt.excluded.metric_value,
                "quality": stmt.excluded.quality,
                "received_at": stmt.excluded.received_at,
            }
        )

        await self._session.execute(stmt)
        return len(values)

    # =========================================================================
    # Query Methods
    # =========================================================================

    async def get_latest_readings(
        self,
        device_id: UUID,
        metric_names: Optional[List[str]] = None,
    ) -> Dict[str, TelemetryPoint]:
        """
        Get the latest reading for each metric from a device.

        Args:
            device_id: Device ID.
            metric_names: Optional list of specific metrics to retrieve.

        Returns:
            Dict mapping metric_name to latest TelemetryPoint.
        """
        # Use TimescaleDB last() function for efficiency
        if metric_names:
            conditions = and_(
                TelemetryRawModel.device_id == device_id,
                TelemetryRawModel.metric_name.in_(metric_names)
            )
        else:
            conditions = TelemetryRawModel.device_id == device_id

        # Subquery to get max time per metric
        subq = (
            select(
                TelemetryRawModel.metric_name,
                func.max(TelemetryRawModel.time).label("max_time")
            )
            .where(conditions)
            .group_by(TelemetryRawModel.metric_name)
            .subquery()
        )

        query = (
            select(TelemetryRawModel)
            .join(
                subq,
                and_(
                    TelemetryRawModel.metric_name == subq.c.metric_name,
                    TelemetryRawModel.time == subq.c.max_time,
                    TelemetryRawModel.device_id == device_id
                )
            )
        )

        result = await self._session.execute(query)
        rows = result.scalars().all()

        return {
            row.metric_name: self._model_to_point(row)
            for row in rows
        }

    async def get_time_range(
        self,
        device_id: UUID,
        start_time: datetime,
        end_time: datetime,
        metric_names: Optional[List[str]] = None,
        limit: int = 10000,
    ) -> List[TelemetryPoint]:
        """
        Get telemetry points for a device within a time range.

        Args:
            device_id: Device ID.
            start_time: Start of time range.
            end_time: End of time range.
            metric_names: Optional filter for specific metrics.
            limit: Maximum number of points to return.

        Returns:
            List of TelemetryPoint ordered by time.
        """
        conditions = [
            TelemetryRawModel.device_id == device_id,
            TelemetryRawModel.time >= start_time,
            TelemetryRawModel.time < end_time,
        ]

        if metric_names:
            conditions.append(TelemetryRawModel.metric_name.in_(metric_names))

        query = (
            select(TelemetryRawModel)
            .where(and_(*conditions))
            .order_by(TelemetryRawModel.time)
            .limit(limit)
        )

        result = await self._session.execute(query)
        rows = result.scalars().all()

        return [self._model_to_point(row) for row in rows]

    async def get_site_time_range(
        self,
        site_id: UUID,
        start_time: datetime,
        end_time: datetime,
        metric_names: Optional[List[str]] = None,
        device_ids: Optional[List[UUID]] = None,
        limit: int = 50000,
    ) -> List[TelemetryPoint]:
        """
        Get telemetry points for all devices at a site within a time range.

        Args:
            site_id: Site ID.
            start_time: Start of time range.
            end_time: End of time range.
            metric_names: Optional filter for specific metrics.
            device_ids: Optional filter for specific devices.
            limit: Maximum number of points to return.

        Returns:
            List of TelemetryPoint ordered by time.
        """
        conditions = [
            TelemetryRawModel.site_id == site_id,
            TelemetryRawModel.time >= start_time,
            TelemetryRawModel.time < end_time,
        ]

        if metric_names:
            conditions.append(TelemetryRawModel.metric_name.in_(metric_names))

        if device_ids:
            conditions.append(TelemetryRawModel.device_id.in_(device_ids))

        query = (
            select(TelemetryRawModel)
            .where(and_(*conditions))
            .order_by(TelemetryRawModel.time)
            .limit(limit)
        )

        result = await self._session.execute(query)
        rows = result.scalars().all()

        return [self._model_to_point(row) for row in rows]

    # =========================================================================
    # Aggregation Methods (using TimescaleDB functions)
    # =========================================================================

    async def get_time_bucket_aggregates(
        self,
        device_id: UUID,
        metric_name: str,
        start_time: datetime,
        end_time: datetime,
        bucket_interval: str = "1 hour",
    ) -> List[TelemetryAggregate]:
        """
        Get time-bucketed aggregates for a metric.

        Uses TimescaleDB time_bucket function for efficient aggregation.

        Args:
            device_id: Device ID.
            metric_name: Metric to aggregate.
            start_time: Start of time range.
            end_time: End of time range.
            bucket_interval: PostgreSQL interval string (e.g., '1 hour', '5 minutes').

        Returns:
            List of TelemetryAggregate for each bucket.
        """
        # Get site_id for the device (needed for aggregate)
        device_query = select(TelemetryRawModel.site_id).where(
            TelemetryRawModel.device_id == device_id
        ).limit(1)
        device_result = await self._session.execute(device_query)
        site_id = device_result.scalar()

        if not site_id:
            return []

        # Use TimescaleDB time_bucket for aggregation.
        #
        # Binding notes for asyncpg:
        # - time_bucket takes an INTERVAL as its first argument. asyncpg
        #   requires a Python ``timedelta`` for an interval bind; a raw
        #   string raises ``DataError: 'str' object has no attribute
        #   'days'``. We parse the API's ergonomic string form ('1 hour',
        #   '5 minutes') to a timedelta before binding.
        # - device_id is passed as a UUID object, not str(...). asyncpg
        #   sends strings as TEXT and Postgres won't implicitly cast to
        #   UUID in a WHERE clause on a UUID column. Same class of bug
        #   that commit 252fb50 fixed for the daily-peaks endpoint.
        interval_td = _parse_pg_interval(bucket_interval)

        query = text("""
            SELECT
                time_bucket(:interval, time) AS bucket,
                AVG(metric_value) AS avg_value,
                MIN(metric_value) AS min_value,
                MAX(metric_value) AS max_value,
                first(metric_value, time) AS first_value,
                last(metric_value, time) AS last_value,
                COUNT(*) AS sample_count,
                COUNT(*) FILTER (WHERE quality = 'good') AS good_count
            FROM telemetry_raw
            WHERE device_id = :device_id
              AND metric_name = :metric_name
              AND time >= :start_time
              AND time < :end_time
            GROUP BY bucket
            ORDER BY bucket
        """)

        result = await self._session.execute(
            query,
            {
                "interval": interval_td,
                "device_id": device_id,
                "metric_name": metric_name,
                "start_time": start_time,
                "end_time": end_time,
            }
        )

        aggregates = []
        for row in result:
            aggregates.append(TelemetryAggregate(
                bucket=row.bucket,
                device_id=device_id,
                site_id=site_id,
                metric_name=metric_name,
                avg_value=row.avg_value,
                min_value=row.min_value,
                max_value=row.max_value,
                first_value=row.first_value,
                last_value=row.last_value,
                delta_value=(row.last_value - row.first_value) if row.first_value and row.last_value else None,
                sample_count=row.sample_count,
                good_count=row.good_count,
            ))

        return aggregates

    async def get_import_demand(
        self,
        site_id: UUID,
        start_time: datetime,
        end_time: datetime,
    ) -> Dict[str, Any]:
        """
        The highest average import of a site over any 30 minutes in a row, in
        steps of 5 minutes.  Import and export of the site's inverters are
        added first, as the meter sees them.  Half hours with missing
        readings are left out, so the value is never made up.
        """
        result = await self._session.execute(
            text("""
                WITH device AS (
                    SELECT time_bucket('5 minutes', time) AS bucket, device_id, AVG(metric_value) AS watts
                    FROM telemetry_raw
                    WHERE site_id = :site_id
                      AND metric_name IN ('grid_w', 'grid_power_w')
                      AND metric_value IS NOT NULL
                      AND time >= :start_time
                      AND time < time_bucket('5 minutes', CAST(:end_time AS timestamptz))
                    GROUP BY 1, 2
                ),
                site AS (SELECT bucket, SUM(watts) AS watts FROM device GROUP BY bucket),
                half_hour AS (
                    SELECT bucket, AVG(watts) OVER w AS watts, COUNT(*) OVER w AS parts
                    FROM site
                    WINDOW w AS (ORDER BY bucket RANGE BETWEEN INTERVAL '25 minutes' PRECEDING AND CURRENT ROW)
                )
                SELECT GREATEST(watts, 0) / 1000 AS demand_kw, bucket + INTERVAL '5 minutes' AS ended_at,
                       (SELECT MIN(bucket) FROM site) AS measured_from
                FROM half_hour
                WHERE parts = 6
                ORDER BY watts DESC, bucket
                LIMIT 1
            """),
            {"site_id": site_id, "start_time": start_time, "end_time": end_time},
        )
        row = result.first()
        return {
            "demand_kw": row.demand_kw if row else None,
            "ended_at": row.ended_at if row else None,
            "measured_from": row.measured_from if row else None,
        }

    async def get_hourly_averages(
        self,
        device_id: UUID,
        metric_names: List[str],
        start_time: datetime,
        end_time: datetime,
    ) -> Dict[str, List[Tuple[datetime, float]]]:
        """
        Hourly averages of several metrics.

        Reads the hourly summary, which is kept for a year; raw readings are
        dropped after 7 days.
        """
        result = await self._session.execute(
            text("""
                SELECT metric_name, bucket, AVG(avg_value) AS avg_value
                FROM telemetry_hourly_local
                WHERE device_id = :device_id
                  AND metric_name = ANY(:metric_names)
                  AND bucket >= :start_time
                  AND bucket < :end_time
                  AND avg_value IS NOT NULL
                GROUP BY metric_name, bucket
                ORDER BY bucket
            """),
            {"device_id": device_id, "metric_names": metric_names, "start_time": start_time, "end_time": end_time},
        )
        averages: Dict[str, List[Tuple[datetime, float]]] = {}
        for row in result:
            averages.setdefault(row.metric_name, []).append((row.bucket, row.avg_value))
        return averages

    async def get_site_power_aggregate(
        self,
        site_id: UUID,
        start_time: datetime,
        end_time: datetime,
        bucket_interval: str = "5 minutes",
    ) -> List[Dict[str, Any]]:
        """
        Get aggregated power readings for a site.

        Args:
            site_id: Site ID.
            start_time: Start of time range.
            end_time: End of time range.
            bucket_interval: PostgreSQL interval string.

        Returns:
            List of dicts with bucket and aggregated power values.
        """
        query = text("""
            SELECT
                time_bucket(:interval, time) AS bucket,
                SUM(metric_value) AS total_power,
                COUNT(DISTINCT device_id) AS device_count
            FROM telemetry_raw
            WHERE site_id = :site_id
              AND metric_name = 'power_ac'
              AND time >= :start_time
              AND time < :end_time
            GROUP BY bucket
            ORDER BY bucket
        """)

        # Same asyncpg type-cast quirks as get_time_bucket_aggregates:
        # interval bind wants ``timedelta`` not a string, and site_id must
        # be passed as UUID not ``str(site_id)`` for the WHERE match.
        interval_td = _parse_pg_interval(bucket_interval)
        result = await self._session.execute(
            query,
            {
                "interval": interval_td,
                "site_id": site_id,
                "start_time": start_time,
                "end_time": end_time,
            }
        )

        return [
            {
                "bucket": row.bucket,
                "total_power_kw": row.total_power / 1000 if row.total_power else 0,
                "device_count": row.device_count,
            }
            for row in result
        ]

    def _select_aggregate_table(
        self,
        start_time: datetime,
        end_time: datetime
    ) -> Tuple[str, str]:
        """
        Select the most appropriate table and bucket interval based on time range.

        Strategy (aligned with retention policy):
        - Last 7 days: telemetry_raw (highest resolution, retained for 7 days)
        - Last 1 year: telemetry_hourly_local (timezone-aware hourly aggregate)
        - Last 3 years: telemetry_daily
        - 3-5 years: telemetry_monthly
        - 5+ years: telemetry_yearly

        Returns:
            Tuple of (table_name, recommended_bucket_interval)
        """
        time_range = end_time - start_time

        if time_range <= timedelta(days=7):
            # Recent data (< 7 days) - use raw table
            if time_range <= timedelta(hours=24):
                return ("telemetry_raw", "5 minutes")
            else:
                return ("telemetry_raw", "1 hour")

        elif time_range <= timedelta(days=365):
            # Last year - use timezone-aware hourly aggregate
            if time_range <= timedelta(days=30):
                return ("telemetry_hourly_local", "1 hour")
            else:
                return ("telemetry_hourly_local", "1 day")

        elif time_range <= timedelta(days=1095):  # 3 years
            # Multi-year - use daily aggregate
            return ("telemetry_daily", "1 day")

        elif time_range <= timedelta(days=1825):  # 5 years
            # Historical - use monthly aggregate
            return ("telemetry_monthly", "1 month")

        else:
            # Very long range - use yearly aggregate
            return ("telemetry_yearly", "1 year")

    async def get_site_energy_chart(
        self,
        site_id: UUID,
        start_time: datetime,
        end_time: datetime,
        bucket_interval: str = "auto",
    ) -> List[Dict[str, Any]]:
        """
        Get comprehensive energy chart data for a site.

        Automatically selects the best data source (raw, hourly, daily, monthly, yearly)
        based on the time range for optimal performance.

        Args:
            site_id: Site UUID.
            start_time: Start of time range.
            end_time: End of time range.
            bucket_interval: PostgreSQL interval string or "auto" for automatic selection.

        Returns:
            List of dicts with timestamp and all energy metrics.
        """
        # Auto-select best table and bucket interval
        if bucket_interval == "auto":
            table_name, bucket_interval = self._select_aggregate_table(start_time, end_time)
            logger.debug(
                f"✓ Auto-selected {table_name} with {bucket_interval} bucket "
                f"for range {start_time} to {end_time}"
            )
        elif bucket_interval == "hourly":
            # One value per hour whatever the range is: billing needs peak hours,
            # and only this table has the increase of the energy counters.
            table_name, bucket_interval = "telemetry_hourly_local", "1 hour"
        else:
            # Use specified interval with raw table
            table_name = "telemetry_raw"
            logger.debug(
                f"Using telemetry_raw with {bucket_interval} bucket "
                f"(explicit interval, not auto-selected)"
            )

        # Parse interval to seconds for energy calculations
        interval_seconds = 3600  # Default to 1 hour
        if "hour" in bucket_interval:
            hours = int(bucket_interval.split()[0]) if bucket_interval.split()[0].isdigit() else 1
            interval_seconds = hours * 3600
        elif "day" in bucket_interval:
            days = int(bucket_interval.split()[0]) if bucket_interval.split()[0].isdigit() else 1
            interval_seconds = days * 86400
        elif "minute" in bucket_interval:
            minutes = int(bucket_interval.split()[0]) if bucket_interval.split()[0].isdigit() else 1
            interval_seconds = minutes * 60
        elif "month" in bucket_interval:
            interval_seconds = 30 * 86400  # Approximate
        elif "year" in bucket_interval:
            interval_seconds = 365 * 86400  # Approximate

        # Build query based on table type
        if table_name != "telemetry_raw":
            # Using aggregate table (hourly, daily, monthly, yearly)
            logger.debug(
                f"[AGGREGATE DEBUG] Using table={table_name}, interval={bucket_interval}, "
                f"range={start_time} to {end_time}"
            )
            query = text(f"""
                WITH power_data AS (
                    SELECT
                        bucket,
                        metric_name,
                        AVG(avg_value) AS avg_value,
                        SUM(total_energy) AS total_energy
                    FROM {table_name}
                    WHERE site_id = :site_id
                      AND bucket >= :start_time
                      AND bucket < :end_time
                      AND metric_name IN (
                          'pv_total_w', 'grid_w', 'load_w', 'battery_w',
                          'pv_energy_today_kwh', 'load_energy_today_kwh',
                          'grid_import_energy_today_kwh', 'grid_export_energy_today_kwh',
                          'battery_charge_energy_today_kwh', 'battery_discharge_energy_today_kwh',
                          'inverter_temp_c'
                      )
                    GROUP BY bucket, metric_name
                )
                SELECT
                    bucket,
                    -- PV energy: Prefer energy counter (total_energy), fallback to power conversion
                    COALESCE(
                        SUM(CASE WHEN metric_name = 'pv_energy_today_kwh'
                            THEN total_energy END),
                        AVG(CASE WHEN metric_name = 'pv_total_w' THEN avg_value END)
                        * :interval_seconds / 3600000.0,
                        0
                    ) AS pv_kwh,

                    -- Load energy: Prefer energy counter (total_energy), fallback to power conversion
                    COALESCE(
                        SUM(CASE WHEN metric_name = 'load_energy_today_kwh'
                            THEN total_energy END),
                        AVG(CASE WHEN metric_name = 'load_w' THEN avg_value END)
                        * :interval_seconds / 3600000.0,
                        0
                    ) AS load_kwh,

                    -- Use total_energy (DELTA) for energy counters
                    COALESCE(
                        SUM(CASE WHEN metric_name = 'grid_import_energy_today_kwh'
                            THEN total_energy END),
                        0
                    ) AS grid_import_kwh,

                    COALESCE(
                        SUM(CASE WHEN metric_name = 'grid_export_energy_today_kwh'
                            THEN total_energy END),
                        0
                    ) AS grid_export_kwh,

                    COALESCE(
                        SUM(CASE WHEN metric_name = 'battery_charge_energy_today_kwh'
                            THEN total_energy END),
                        0
                    ) AS battery_charge_kwh,

                    COALESCE(
                        SUM(CASE WHEN metric_name = 'battery_discharge_energy_today_kwh'
                            THEN total_energy END),
                        0
                    ) AS battery_discharge_kwh,

                    -- Temperature
                    AVG(CASE WHEN metric_name = 'inverter_temp_c'
                        THEN avg_value END) AS temperature_c
                FROM power_data
                GROUP BY bucket
                ORDER BY bucket
            """)
        else:
            # Using raw telemetry_raw table
            query = text(f"""
                WITH power_data AS (
                    SELECT
                        time_bucket(INTERVAL '{bucket_interval}', time) AS bucket,
                        metric_name,
                        AVG(metric_value) AS avg_value
                    FROM telemetry_raw
                    WHERE site_id = :site_id
                      AND time >= :start_time
                      AND time < :end_time
                      AND metric_name IN (
                          'pv_total_w', 'grid_w', 'load_w', 'battery_w',
                          'pv_energy_today_kwh', 'load_energy_today_kwh',
                          'grid_import_energy_today_kwh', 'grid_export_energy_today_kwh',
                          'battery_charge_energy_today_kwh', 'battery_discharge_energy_today_kwh',
                          'inverter_temp_c'
                      )
                    GROUP BY bucket, metric_name
                )
                SELECT
                    bucket,
                    -- Convert instantaneous power (W) to energy (kWh)
                    COALESCE(
                        AVG(CASE WHEN metric_name = 'pv_total_w' THEN avg_value END)
                        * :interval_seconds / 3600000.0,
                        0
                    ) AS pv_kwh,

                    COALESCE(
                        AVG(CASE WHEN metric_name = 'load_w' THEN avg_value END)
                        * :interval_seconds / 3600000.0,
                        0
                    ) AS load_kwh,

                    COALESCE(
                        AVG(CASE WHEN metric_name = 'grid_import_energy_today_kwh'
                            THEN avg_value END),
                        0
                    ) AS grid_import_kwh,

                    COALESCE(
                        AVG(CASE WHEN metric_name = 'grid_export_energy_today_kwh'
                            THEN avg_value END),
                        0
                    ) AS grid_export_kwh,

                    COALESCE(
                        AVG(CASE WHEN metric_name = 'battery_charge_energy_today_kwh'
                            THEN avg_value END),
                        0
                    ) AS battery_charge_kwh,

                    COALESCE(
                        AVG(CASE WHEN metric_name = 'battery_discharge_energy_today_kwh'
                            THEN avg_value END),
                        0
                    ) AS battery_discharge_kwh,

                    AVG(CASE WHEN metric_name = 'inverter_temp_c'
                        THEN avg_value END) AS temperature_c
                FROM power_data
                GROUP BY bucket
                ORDER BY bucket
            """)

        result = await self._session.execute(
            query,
            {
                "interval_seconds": interval_seconds,
                "site_id": str(site_id),
                "start_time": start_time,
                "end_time": end_time,
            }
        )

        data_points = []
        row_count = 0
        for row in result:
            row_count += 1
            pv_kwh = float(row.pv_kwh or 0)
            load_kwh = float(row.load_kwh or 0)
            grid_import_kwh = float(row.grid_import_kwh or 0)
            grid_export_kwh = float(row.grid_export_kwh or 0)
            battery_charge_kwh = float(row.battery_charge_kwh or 0)
            battery_discharge_kwh = float(row.battery_discharge_kwh or 0)

            # DEBUG: Log first few rows to see actual values from aggregate
            if row_count <= 5:
                logger.debug(
                    f"[AGGREGATE DEBUG] Row {row_count}: bucket={row.bucket}, "
                    f"pv={pv_kwh:.3f}, load={load_kwh:.3f}, "
                    f"import={grid_import_kwh:.3f}, export={grid_export_kwh:.3f}, "
                    f"bat_charge={battery_charge_kwh:.3f}, bat_discharge={battery_discharge_kwh:.3f}"
                )

            # Calculate efficiency: (AC Output / DC Input) × 100
            # AC Output = Load + Grid Export + Battery Charge
            # DC Input = PV Generation
            efficiency_pct = None
            if pv_kwh > 0:
                ac_output = load_kwh + grid_export_kwh + battery_charge_kwh
                efficiency_pct = min((ac_output / pv_kwh) * 100, 100.0)

            # Calculate self-sufficiency: (1 - (Grid Import / Load)) × 100
            self_sufficiency_pct = None
            if load_kwh > 0:
                self_sufficiency_pct = max(0.0, min((1 - (grid_import_kwh / load_kwh)) * 100, 100.0))

            data_points.append({
                "timestamp": row.bucket,
                "pv_kwh": pv_kwh,
                "load_kwh": load_kwh,
                "grid_import_kwh": grid_import_kwh,
                "grid_export_kwh": grid_export_kwh,
                "battery_charge_kwh": battery_charge_kwh,
                "battery_discharge_kwh": battery_discharge_kwh,
                "efficiency_pct": round(efficiency_pct, 1) if efficiency_pct is not None else None,
                "self_sufficiency_pct": round(self_sufficiency_pct, 1) if self_sufficiency_pct is not None else None,
                "temperature_c": round(row.temperature_c, 1) if row.temperature_c else None,
            })

        # DEBUG: Log summary of returned data
        if data_points:
            total_export = sum(dp["grid_export_kwh"] for dp in data_points)
            total_import = sum(dp["grid_import_kwh"] for dp in data_points)
            total_pv = sum(dp["pv_kwh"] for dp in data_points)
            logger.debug(
                f"[AGGREGATE DEBUG] Returning {len(data_points)} data points: "
                f"total_pv={total_pv:.2f}kWh, total_import={total_import:.2f}kWh, "
                f"total_export={total_export:.2f}kWh"
            )

        return data_points

    # =========================================================================
    # Data Management
    # =========================================================================

    async def delete_old_data(
        self,
        older_than: datetime,
        device_id: Optional[UUID] = None,
    ) -> int:
        """
        Delete telemetry data older than a specified time.

        Args:
            older_than: Delete data before this time.
            device_id: Optional device to limit deletion to.

        Returns:
            Number of rows deleted.
        """
        conditions = [TelemetryRawModel.time < older_than]

        if device_id:
            conditions.append(TelemetryRawModel.device_id == device_id)

        stmt = delete(TelemetryRawModel).where(and_(*conditions))
        result = await self._session.execute(stmt)

        deleted = result.rowcount
        logger.info(f"Deleted {deleted} telemetry records older than {older_than}")

        return deleted

    async def mark_as_processed(
        self,
        device_id: UUID,
        before_time: datetime,
    ) -> int:
        """
        Mark telemetry records as processed (for aggregation tracking).

        Args:
            device_id: Device ID.
            before_time: Mark records before this time.

        Returns:
            Number of records updated.
        """
        query = text("""
            UPDATE telemetry_raw
            SET processed = TRUE
            WHERE device_id = :device_id
              AND time < :before_time
              AND processed = FALSE
        """)

        result = await self._session.execute(
            query,
            {"device_id": str(device_id), "before_time": before_time}
        )

        return result.rowcount

    # =========================================================================
    # Statistics
    # =========================================================================

    async def get_device_stats(self, device_id: UUID) -> Dict[str, Any]:
        """
        Get statistics for a device's telemetry data.

        Args:
            device_id: Device ID.

        Returns:
            Dict with statistics (count, time range, metrics).
        """
        query = select(
            func.count().label("total_count"),
            func.min(TelemetryRawModel.time).label("first_time"),
            func.max(TelemetryRawModel.time).label("last_time"),
            func.count(func.distinct(TelemetryRawModel.metric_name)).label("metric_count"),
        ).where(TelemetryRawModel.device_id == device_id)

        result = await self._session.execute(query)
        row = result.one()

        return {
            "total_records": row.total_count,
            "first_reading": row.first_time,
            "last_reading": row.last_time,
            "distinct_metrics": row.metric_count,
        }

    async def get_ingestion_stats(
        self,
        since: datetime,
    ) -> Dict[str, Any]:
        """
        Get ingestion statistics for monitoring.

        Args:
            since: Get stats since this time.

        Returns:
            Dict with ingestion statistics.
        """
        query = select(
            func.count().label("batch_count"),
            func.sum(IngestionBatchesModel.records_inserted).label("total_inserted"),
            func.sum(IngestionBatchesModel.records_failed).label("total_failed"),
            func.avg(IngestionBatchesModel.processing_time_ms).label("avg_time_ms"),
        ).where(
            and_(
                IngestionBatchesModel.started_at >= since,
                IngestionBatchesModel.status == "completed",
            )
        )

        result = await self._session.execute(query)
        row = result.one()

        return {
            "batch_count": row.batch_count or 0,
            "total_inserted": row.total_inserted or 0,
            "total_failed": row.total_failed or 0,
            "avg_processing_time_ms": float(row.avg_time_ms) if row.avg_time_ms else 0,
        }

    # =========================================================================
    # Metric Definitions
    # =========================================================================

    async def get_metric_definitions(
        self,
        device_type: Optional[DeviceType] = None,
    ) -> List[MetricDefinition]:
        """
        Get metric definitions, optionally filtered by device type.

        Args:
            device_type: Optional device type to filter by.

        Returns:
            List of MetricDefinition.
        """
        query = select(MetricDefinitionsModel)

        if device_type:
            query = query.where(
                MetricDefinitionsModel.device_types.contains([device_type.value])
            )

        result = await self._session.execute(query)
        rows = result.scalars().all()

        return [self._model_to_metric_def(row) for row in rows]

    async def upsert_metric_definition(
        self,
        metric_def: MetricDefinition,
    ) -> None:
        """
        Insert or update a metric definition.

        Args:
            metric_def: MetricDefinition to upsert.
        """
        stmt = pg_insert(MetricDefinitionsModel).values(
            metric_name=metric_def.metric_name,
            display_name=metric_def.display_name,
            description=metric_def.description,
            unit=metric_def.unit,
            data_type=metric_def.data_type,
            device_types=[dt.value for dt in metric_def.device_types],
            min_value=metric_def.min_value,
            max_value=metric_def.max_value,
            aggregation_method=metric_def.aggregation_method,
            is_cumulative=metric_def.is_cumulative,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["metric_name"],
            set_={
                "display_name": stmt.excluded.display_name,
                "description": stmt.excluded.description,
                "unit": stmt.excluded.unit,
                "data_type": stmt.excluded.data_type,
                "device_types": stmt.excluded.device_types,
                "min_value": stmt.excluded.min_value,
                "max_value": stmt.excluded.max_value,
                "aggregation_method": stmt.excluded.aggregation_method,
                "is_cumulative": stmt.excluded.is_cumulative,
            }
        )

        await self._session.execute(stmt)

    # =========================================================================
    # Helper Methods
    # =========================================================================

    def _model_to_point(self, model: TelemetryRawModel) -> TelemetryPoint:
        """Convert SQLAlchemy model to domain entity."""
        return TelemetryPoint(
            time=model.time,
            device_id=model.device_id,
            site_id=model.site_id,
            metric_name=model.metric_name,
            metric_value=model.metric_value,
            metric_value_str=model.metric_value_str,
            quality=DataQuality(model.quality) if model.quality else DataQuality.GOOD,
            unit=model.unit,
            source=model.source,
            tags=model.tags,
            raw_value=model.raw_value,
            received_at=model.received_at,
            processed=model.processed,
        )

    def _model_to_metric_def(self, model: MetricDefinitionsModel) -> MetricDefinition:
        """Convert metric definition model to domain entity."""
        return MetricDefinition(
            metric_name=model.metric_name,
            display_name=model.display_name,
            unit=model.unit,
            data_type=model.data_type,
            device_types=[DeviceType(dt) for dt in model.device_types],
            description=model.description,
            min_value=model.min_value,
            max_value=model.max_value,
            aggregation_method=model.aggregation_method,
            is_cumulative=model.is_cumulative,
        )
