# Alerts in the app

Four alerts, checked every two minutes from the live values that are already in Redis (no extra traffic to the inverters). They are only shown in the app; no e-mail or SMS is sent.

| Alert | Opens when | Closes when | Severity |
|---|---|---|---|
| Device offline | no readings for about 10 minutes, for a device that sent readings in the last 30 days | readings are back | warning |
| Inverter fault | the inverter reports a fault in two checks in a row | the fault is gone | critical |
| Battery low | below the limit (20 %) for 5 minutes | 5 points above the limit | warning |
| Grid power off | no inverter of the site sees the grid for 2 minutes | an inverter sees it again | info |

- A closed alert does not open again for the same device within 15 minutes.
- When a value is not known (incomplete reading, logger without power), nothing opens or closes.
- Devices marked as maintenance or decommissioned are not checked.
- With a battery device at the site, its own level counts; otherwise the level the inverter reports.
- Owners, admins and managers switch alerts on and off, and set the battery limit, under Alert Center → Preferences. Switching one off closes its open alerts. Built-in rules cannot be deleted.

## Where it is

- `system_a/app/application/services/alert_service.py`: rules and checks. Job `alerts` in `scheduler/jobs/registry.py` and, for the built-in scheduler, `system_a/app/infrastructure/scheduler/jobs.py`.
- `system_b/device_server/telemetry/inverter_status.py`: faults, warnings and grid state per inverter family, written to `status` of the Redis telemetry. A key is missing when the device does not tell.
- `system_a/app/application/services/outage_detection_service.py`: records outages in `grid_outages` from that grid state. The grid alert, the Outages page and the expected outages of the goals all use this table.

After an update, restart the device server, System A and the scheduler.

## What each family tells

| | Grid | Faults |
|---|---|---|
| Powdrive/Deye | grid voltage of any phase ≥ 100 V | fault words 555–558. The vendor table names codes F07–F64; code Fn = bit n−1 is the usual reading but is not spelled out there, so check it on the first real fault |
| Senergy | inverter mode: on grid / off grid; "grid absent" bit | error code 0x101E and error message 4 (0x2013). Left out because they are normal: power limit, control power low, PV under voltage, weak sun, no battery |
| Voltronic | grid voltage ≥ 100 V | fault mode only (PI17: fault code), without the reason |

Problems of the grid itself, and Deye's F13 (mode changed), are shown as warnings on the dashboard and open no fault alert.

## Browser test

`frontend/e2e/alerts.spec.ts` needs open alerts. Run the simulators normally for one check (2 minutes), then stop one and run the others without grid (`grid_voltage_v` 0 for Powdrive, `inverter_mode` 4 for Senergy), the Powdrive also with `battery_soc_pct` 12 and `fault_word_1` 2. After about 12 minutes all four alerts are open.

## Which power cuts are expected

`get_pattern_by_hour_slot` counts, for each two-hour slot, on how many of the past same weekdays (60 days, since the first recorded cut, up to yesterday) a cut started. A slot is expected from half of those days on, and only after two such weekdays. Days without a cut count too.
