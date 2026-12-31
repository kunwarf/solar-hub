"""
Opens and closes the alerts in the app: device offline, inverter fault, battery low, grid power off.

Every organization gets one built-in rule for each. A rule can be switched off or changed, and any other rule
on one of these four measurements works too. Runs every two minutes and only reads live values that are
already there, so it causes no traffic to the inverters.
"""
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from uuid import UUID, uuid5
from zoneinfo import ZoneInfo

from ...domain.entities.alert import (
    Alert, AlertCondition, AlertRule, AlertSeverity, AlertStatus, ComparisonOperator,
)
from ...domain.entities.device import DeviceStatus

logger = logging.getLogger(__name__)

OFFLINE, FAULT, BATTERY, GRID = "device_offline", "inverter_fault", "battery_soc", "grid_outage"

# metric: name, description, severity, operator, threshold, seconds it must last
BUILT_IN = {
    OFFLINE: ("Device offline", "No readings from a device for about 10 minutes",
              AlertSeverity.WARNING, ComparisonOperator.GREATER_THAN_OR_EQUAL, 1, 300),
    FAULT: ("Inverter fault", "The inverter reports a fault",
            AlertSeverity.CRITICAL, ComparisonOperator.GREATER_THAN_OR_EQUAL, 1, 60),
    BATTERY: ("Battery low", "The battery level stays below the limit for 5 minutes",
              AlertSeverity.WARNING, ComparisonOperator.LESS_THAN, 20, 300),
    GRID: ("Grid power off", "The inverter sees no grid for 2 minutes",
           AlertSeverity.INFO, ComparisonOperator.GREATER_THAN_OR_EQUAL, 1, 100),
}
BATTERY_MARGIN = 5          # a low battery alert closes 5 points above its limit, not at the limit itself

SINCE_KEY, SINCE_TTL = "alert:since:{rule}:{subject}", 3600
SEEN_KEY, SEEN_TTL = "alert:seen:{serial}", 30 * 86400
NOT_IN_USE = (DeviceStatus.DECOMMISSIONED, DeviceStatus.MAINTENANCE)


def built_in_rule_id(organization_id: UUID, metric: str) -> UUID:
    """Always the same id, so that a rule is created once, whoever creates it."""
    return uuid5(organization_id, f"alert-rule:{metric}")


def is_built_in(rule: AlertRule) -> bool:
    return any(rule.id == built_in_rule_id(rule.organization_id, metric) for metric in BUILT_IN)


@dataclass
class Reading:
    """The value of one measurement now. None: not known, so nothing changes."""
    value: Optional[float]
    device: Any = None
    detail: str = ""
    since: Optional[datetime] = None        # when already known; otherwise it is counted from the first time


def _battery_level(telemetry: Dict[str, Any]) -> Optional[float]:
    battery = telemetry.get("battery") or {}
    level = battery.get("soc_pct")
    if level is None:
        level = (telemetry.get("raw") or {}).get("battery_capacity_pct")    # Voltronic
    if level is None or (not level and not battery.get("voltage_v")):       # 0 % and 0 V: no battery
        return None
    return float(level)


class AlertService:
    def __init__(self, uow, telemetry_cache, redis, now: Optional[datetime] = None) -> None:
        self._uow, self._cache, self._redis = uow, telemetry_cache, redis
        self._now = now or datetime.now(timezone.utc)

    async def check_all_sites(self) -> None:
        rules: Dict[UUID, List[AlertRule]] = {}
        for site in await self._uow.sites.list_in_service():
            try:
                if site.organization_id not in rules:
                    async with self._uow._session.begin_nested():
                        found = await self._rules(site.organization_id)
                    rules[site.organization_id] = found
                async with self._uow._session.begin_nested():
                    await self.check_site(site, rules[site.organization_id])
            except Exception as e:
                logger.error("Alerts of site %s could not be checked: %s", site.id, e, exc_info=True)

    async def _rules(self, organization_id: UUID) -> List[AlertRule]:
        """All rules on our measurements; creates the built-in ones that do not exist yet."""
        rules = await self._uow.alert_rules.get_by_organization_id(organization_id, limit=1000)
        known = {rule.id for rule in rules}
        for metric, (name, description, severity, operator, threshold, seconds) in BUILT_IN.items():
            rule_id = built_in_rule_id(organization_id, metric)
            if rule_id not in known:
                rules.append(await self._uow.alert_rules.add(AlertRule(
                    id=rule_id, organization_id=organization_id, site_id=None, name=name, description=description,
                    condition=AlertCondition(metric, operator, threshold, seconds), severity=severity)))
        return [rule for rule in rules if rule.condition.metric in BUILT_IN]

    async def check_site(self, site, rules: List[AlertRule]) -> None:
        rules = {rule.id: rule for rule in rules if rule.site_id in (None, site.id)}
        readings = await self._read(site)
        alerts = self._uow.alerts
        open_alerts = {
            (alert.rule_id, alert.device_id): alert
            for alert in await alerts.get_active_alerts(site.organization_id, site.id)
            if alert.metric_name in BUILT_IN
        }
        # Closed when the rule is switched off, or the device is gone or out of use
        for (rule_id, device_id), alert in open_alerts.items():
            rule = rules.get(rule_id)
            if not rule or not rule.is_active or (alert.metric_name, device_id) not in readings:
                await self._close(alert)

        closed = [a for a in await alerts.get_by_site_id(site.id, limit=200, status=AlertStatus.RESOLVED.value)
                  if a.resolved_at]
        for rule in rules.values():
            if not rule.is_active:
                continue
            for (metric, device_id), reading in readings.items():
                if metric != rule.condition.metric or reading.value is None:
                    continue
                kind = rule.condition.device_type
                if kind and (reading.device is None or reading.device.device_type.value != kind):
                    continue
                alert = open_alerts.get((rule.id, device_id))
                key = SINCE_KEY.format(rule=rule.id, subject=device_id or site.id)
                true_now = rule.condition.evaluate(reading.value)
                if not true_now and alert and metric == BATTERY:
                    true_now = rule.condition.evaluate(reading.value - BATTERY_MARGIN)
                if not true_now:
                    await self._redis.delete(key)
                    if alert and rule.auto_resolve:
                        await self._close(alert)
                    continue
                since = reading.since or await self._first_time(key)
                pause = timedelta(minutes=rule.cooldown_minutes)
                if alert or (self._now - since).total_seconds() < rule.condition.duration_seconds or any(
                        a.rule_id == rule.id and a.device_id == device_id and self._now - a.resolved_at < pause
                        for a in closed):
                    continue
                title, message = self._words(metric, site, reading, since)
                await alerts.add(Alert(
                    rule_id=rule.id, organization_id=site.organization_id, site_id=site.id, device_id=device_id,
                    severity=rule.severity, title=title[:255], message=message, metric_name=metric,
                    metric_value=reading.value, threshold_value=rule.condition.threshold, triggered_at=self._now))
                rule.record_trigger()
                await self._uow.alert_rules.update(rule)
                logger.info("Alert opened at site %s: %s", site.id, title)

    async def _read(self, site) -> Dict[Tuple[str, Optional[UUID]], Reading]:
        devices = [d for d in await self._uow.devices.get_by_site_id(site.id, limit=1000)
                   if d.serial_number and d.status not in NOT_IN_USE]
        # Fails when Redis is down: the site is skipped, instead of all its devices looking offline
        await self._redis.ping()
        telemetry = await self._cache.get_telemetry_batch([d.serial_number for d in devices])
        batteries = [d for d in devices if d.device_type.value == "battery"]

        readings: Dict[Tuple[str, Optional[UUID]], Reading] = {}
        for device in devices:
            live = telemetry.get(device.serial_number)
            if live and not (live.get("power") or live.get("battery")):
                live = None         # the logger answers, but the inverter behind it does not
            seen = SEEN_KEY.format(serial=device.serial_number)
            if live:
                await self._redis.setex(seen, SEEN_TTL, "1")
                offline = 0
            else:       # a device that never sent anything is not offline
                offline = 1 if await self._redis.exists(seen) else None
            readings[OFFLINE, device.id] = Reading(offline, device)

            if device.device_type.value == "inverter":
                faults = (live or {}).get("status", {}).get("faults")
                readings[FAULT, device.id] = Reading(
                    None if faults is None else len(faults), device, ", ".join(faults or []))
            # The battery itself knows best; the inverter only speaks for a site without its own battery device
            if device in batteries or (not batteries and device.device_type.value == "inverter"):
                readings[BATTERY, device.id] = Reading(_battery_level(live) if live else None, device)

        outage = await self._uow.grid_outages.get_active_outage(site.id)
        readings[GRID, None] = Reading(1 if outage else 0, since=outage.started_at if outage else None)
        return readings

    async def _first_time(self, key: str) -> datetime:
        """When this was first noticed. Kept in Redis between the runs."""
        await self._redis.set(key, self._now.isoformat(), nx=True)
        await self._redis.expire(key, SINCE_TTL)
        value = await self._redis.get(key)
        return datetime.fromisoformat(value) if value else self._now

    async def _close(self, alert: Alert) -> None:
        alert.resolve(auto=True)
        alert.resolved_at = self._now
        await self._uow.alerts.update(alert)
        logger.info("Alert closed at site %s: %s", alert.site_id, alert.title)

    @staticmethod
    def _words(metric: str, site, reading: Reading, since: datetime) -> Tuple[str, str]:
        clock = since.astimezone(ZoneInfo(site.timezone or "Asia/Karachi")).strftime("%H:%M")
        name = reading.device.name if reading.device else ""
        if metric == OFFLINE:
            return f"{name} is offline", (
                f"No readings from {name} at {site.name} since about {clock}. "
                "Check its power, the data logger and the Wi-Fi.")
        if metric == FAULT:
            return f"{name} reports a fault", f"{name} at {site.name}: {reading.detail}."
        if metric == BATTERY:
            return "Battery is low", f"{name} at {site.name} is at {reading.value:.0f} %."
        return "Grid power is off", f"{site.name} has had no grid power since {clock}."
