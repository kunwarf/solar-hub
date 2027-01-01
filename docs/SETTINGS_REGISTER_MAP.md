# Settings redesign: design field → register map

This doc maps each field on the new settings page (`D:\downloads\SettingsPage.jsx`) to the inverter registers or commands that implement it, for each inverter family.
**Status:** research complete. The Senergy rows marked **S** must be located by a live scan before they can be written.

## Sources

| Tag | Source | Trust |
|---|---|---|
| **D** | Senergy *Modbus Protocol V4.21* (`D:\Downloads\specs\Senergy Modbus Protocol.docx`) | Official |
| **M** | `register_maps/senergy_registers.json` (window 2/3 and 0x2168 block come from a newer doc than V4.21) | In production |
| **P** | Same platform, public: Duracell Dura-i register dump ([HA thread, post 7](https://community.home-assistant.io/t/duracell-dura-i-g3-dura-5-battery/988204)) and [ha-solarmax-modbus](https://github.com/salmanahmadkk/ha-solarmax-modbus) | Addresses agree with D/M wherever they overlap. Meanings are inferred, never write-tested |
| **S** | Not in any document. Found by `scan_registers` plus diffs against the vendor app (below) | Pending |
| **Deye** | `D:\Downloads\specs\Modbus_Deye_12_KW.docx`. Powdrive's map uses this exact numbering (e.g. 133 gen port, 145 solar sell, 178/179 special functions) | Official |
| **PI30** | `E:\backup\solar-logger\docs\protocols\PI30MAX.Communication.Protocol20210217.pdf` | Official |

The oracle: the design's `INITIAL` values and the screenshots in `D:\Downloads\solarmax\` are the vendor app's reading of inverter **2630-25150020PH** (logger SH01GW93WJYX8YR0) on 2026-12-06.
A register is **confirmed** when it reads back that value.

---

## Senergy

### Overview / Schedule
| Design field | Register(s) | Encoding | Src |
|---|---|---|---|
| Energy strategy | 0x2100 | 0 self-use, 1 feed-in, 2 time-based, 3 backup, 4 battery discharge | D |
| Follow the schedule | **0x214C** time-based-control enable | 0/1 | P |
| Charge/discharge window *n* times | 0x2102-0x2105 / 0x2107-0x210A / 0x210C-0x210F | hi byte hour, lo byte minute | D (n=1), M |
| Window *n* repeats | **0x2101 / 0x2106 / 0x210B, ONE flag shared by charge *n* and discharge *n*** | 0 once, 1 every day | D, M |
| Window power / stop SOC | 0x2168-0x217F (charge *n*: power U32 lo-word, SOC, end-V; discharge *n*: same) | W, % | M, P |

### Battery
| Design field | INITIAL | Register(s) | Encoding | Src |
|---|---|---|---|---|
| Never drain below | 5 | 0x211B | % | D |
| Stop charging at | 100 | 0x2119 | % | D |
| Stop using battery at (grid on) | 20 | **0x214A** | % | P |
| Restart backup at | 30 | 0x211F | % | D |
| Emergency top-up starts / stops | 10 / 20 | **0x2144 / 0x2145** (SOC mode); **0x2146 / 0x2147** (0.1 V, voltage mode) | % or 0.1 V | P |
| Emergency top-up power | 1000 | **0x2150** | W | P |
| Stop grid charging at | 90 | 0x2117 | % | D |
| Charge battery from grid | on | 0x2115 | 0/1 | D |
| Max grid charge power | 1000 | 0x2116 | W | D |
| Max charge / discharge power | 5000 / 8000 | 0x2118 / 0x211A | W. **The limit is rated power 0x1A46, not the 5000 our map uses** | D |
| Power grid-side appliances from battery | on | **0x2141** | 0/1 | P |
| Battery brand | PYLON | 0x2110 | 0 none, 1 lead-acid, 2 PYLON, 3 Dyness, 4 Aobo, 5 UZ, 6 VestMoods, 7 XinYi. **No BYD in this list, so the options must come from this enum** | D |
| BMS address | 1 | 0x2111 | | D |
| Battery capacity | 1120 | 0x2112 | Ah | D |
| Stop discharge / charge V | 46 / 53.2 | 0x2113 / 0x2114 | 0.1 V (lead-acid only) | D |
| Max discharge / charge current | 210 / 210 | 0x2120 / 0x2121 | 0.01 A | D |
| Track battery level by (SOC/Voltage) | SOC | ? | | **S**. The 0x2138-0x213B and 0x2144-0x2147 SOC/voltage pairs show the mode exists |
| If the battery stops reporting | Trickle charge | ? | | **S** |
| Force charge from grid now | off | ? | | **S** |

### Grid & export
| Design field | INITIAL | Register(s) | Encoding | Src |
|---|---|---|---|---|
| Max export power | 12000 | 0x30B9-0x30BA | U32, hi word first | D |
| Grid power is measured by | CT sensor | 0x30B3 | 0 none, 1 external device (G2000), **2 CT**, **3 smart meter** | D |
| Meter location | Grid side | 0x30B5 | 0 grid, 1 load. **Today's profile wrongly shows it as a toggle** | D |
| Power flow direction | grid→inverter | 0x30B2 | 0 positive, 1 negative (scan confirms which is "grid→inverter") | D |
| (meter type / meter address / CT ratio) | not in design | 0x30B1 / 0x30B0 / 0x30B4 | meter-type enum (CHINT DTSU666 = 2 …); CT ratio 1=1000:1 … 8=10000:1 | D |
| Grid standard | IN (IEC61727) | **0x5101** | full table in doc; **0x000F = IND (IEC61727)** | D |
| Meter error offset (Max. Grid Import) | 10 | ? (0x2125 read 9000 on Duracell, probably a different limit) | W | **S** |
| Limit applies to (total/per phase) | Total power | ? | | **S**. Not 0x5104, which is derating % of rated power (10-100) |

### Backup & gen port
| Design field | INITIAL | Register(s) | Encoding | Src |
|---|---|---|---|---|
| Backup outlets | on | 0x211C | 0/1 | D |
| Output voltage | 230 | **0x211D** | 0.1 V; 200/220/230/240 | D |
| Output frequency | 50 | **0x211E** | 0.01 Hz; 50/60 | D |
| Highest / lowest allowed voltage | 264 / 176 | ? Candidates 0x5004 / 0x5005 (D: grid-voltage level-1 high/low limit, 0.1 V) | 0.1 V | **S**. The scan shows whether 2640/1760 sit there |
| Gen port is used for | Smart load | candidate **0x2122** | enum unknown | P → **S** |
| Turn on / off at battery % | 100 / 80 | candidates **0x2138 / 0x2139** (SOC), 0x213A / 0x213B (V). Duracell read the pair {80, 100} | % | P → **S** |
| Solar needed to run it | 500 | ? | W | **S** |
| Keep on whenever grid is available | off | ? | | **S** |
| (supported at all?) | | 0x1A5A production type: 3 = hybrid **with** smart load | RO | D |

### Connection
| Design field | Register(s) | Note | Src |
|---|---|---|---|
| RS485 address | 0x303E | 1-247. **Changing it breaks our own ESP32 polling. Show as danger** | D |
| Wi-Fi SSID / password, LAN, DNS | dongle block 0x3060 / 0x3070 / 0x30C0-0x310F | Belongs to the vendor dongle; plaintext password. **Read-only display; never write** | P |
| Terminal resistor | ? | | **S** |

### Device
| Design field | Register(s) | Encoding | Src |
|---|---|---|---|
| Inverter power | 0x6001 | 0 on, 1 shut down | D |
| Inverter clock / Sync now | **0x3000-0x3003, one 0x10 write of 4 registers** | year; month<<8\|day; hour<<8\|min; sec<<8 | D |
| Buzzer, After an overload, Start on solar alone, DRM, Solar string wiring, Dry contact | ? | | **S**. Likely in the 0x2123-0x2137 / 0x2142 / 0x214B-0x215F gaps or the 0x5100 feature block (which holds islanding 0x510E and PV string detection 0x5111) |

Extra documented settings that are not in the design and are installer-only: soft-start 0x5000, reconnect time 0x5001, derating % 0x5104, islanding 0x510E, reactive power 0x5030+.

---

## Locating the **S** registers (read-only)

New diagnostic command `scan_registers` (System B, never writes). Insert it into `solar_hub_telemetry.device_commands`:

```sql
INSERT INTO device_commands (id, device_id, site_id, device_serial, command_type, command_params,
                             status, created_at, retry_count, max_retries, priority)
SELECT gen_random_uuid(), device_id, site_id, device_serial, 'scan_registers',
       '{"ranges": [[6720,48],[8448,256],[12288,96],[12416,128],[20480,288],[24576,32]]}'::jsonb,
       'pending', now(), 0, 0, 5
FROM device_commands
WHERE command_type = 'query_settings' AND device_serial IN ('SH01GW93WJYX8YR0','2630-25150020PH')
ORDER BY created_at DESC LIMIT 1
RETURNING id;
```
The ranges are 0x1A40+48, 0x2100-0x21FF, 0x3000-0x305F, 0x3080-0x30FF, 0x5000-0x511F and 0x6000-0x601F: 848 registers.
They skip 0x3060-0x307F so the Wi-Fi password never lands in the DB.
The result goes to `result->'settings'->'registers'`.

Diff two scans:
```sql
SELECT a.key, a.value AS before, b.value AS after
FROM jsonb_each((SELECT result->'settings'->'registers' FROM device_commands WHERE id = :before)) a
JOIN jsonb_each((SELECT result->'settings'->'registers' FROM device_commands WHERE id = :after))  b USING (key)
WHERE a.value <> b.value ORDER BY a.key;
```

Procedure:
1. Scan once and match every value against INITIAL.
2. For each remaining **S** field, change it in the vendor app, scan, diff, then change it back.
   - Toggle fields need one change per scan.
   - Numeric fields can share a scan if each gets a distinctive new value (e.g. smart-load min PV 500→700 and max import 10→37 together).

Some registers will change by themselves between scans (time, energy counters); ignore those.

---

## Powdrive (Deye numbering, `Modbus_Deye_12_KW.docx`)
Most fields are already in `powdrive_registers.json`. The ones the design needs and the map lacks:

| Design field | Register | Encoding |
|---|---|---|
| Buzzer | 228 (comm-board function) bits 2-3 | 2-bit control: 10 off, 11 on (bits 0-1 clock sync, 4-5 AM/PM) |
| Keep smart load on with grid ("On Grid always on") | 178 bits 6-7 | 2-bit pair: 10 off / 11 on (00/01 = no change). Other pairs: 0-1 micro-inverter export cutoff, 2-3 gen peak-shave, 4-5 grid peak-shave, 8-9 external relay, 10-11 lithium-loss fault |
| If the battery stops reporting | 178 bits 10-11 (report lithium-loss fault) | closest Deye equivalent |
| Force off-grid / CT direction auto-check | 179 bits 2-3 / 0-1 | 10 off / 11 on |
| Grid power measured by | 344 bit 0 | 0 CT, 1 meter |
| CT ratio / meter CT ratio | 347 / 348 | 30 = 30:1 |
| Island protection | 83 | 0/1 |
| Reconnect time | 180 | 10-300 s |
| Smart-load open delay | 192 | 1-120 min |
| Force gen as load | 132 | 0/1 (needs 133 = smart load) |
| Clock | 62-64 | packed bytes, year base 2000 |
| Parallel | 336 / 337 | |
| Modbus address | 1 | RO on Deye |

Already mapped: gen port 133, smart-load on/off SOC/V 134-137, solar sell 145, export 143, grid standard 182, battery mode V/SOC 111, shutdown/restart/low % and V 115-120, TOU 146-177, grid V/F limits 185-188.
There is no register for DRM, dry contact or terminal resistor; Deye exposes dry contact only as a status bit.

## Voltronic (PI30 / PI30MAX serial commands)
| Design field | Command |
|---|---|
| Energy strategy | `POP00/01/02` (utility / solar / SBU) |
| Charge source | `PCP01/02/03` (solar first / solar+utility / solar only); `PPCPmNN` for parallel |
| Never drain below | `PSDVnn.n` (cut-off V) |
| Recharge / re-discharge points | `PBCVnn.n` / `PBDVnn.n` |
| Max charge current / max grid charge current / max discharge current | `MNCHGCmnnn` / `MUCHGCmnn` / `PBATMAXDISCnnn` |
| Battery type | `PBTnn` (00 AGM, 01 flooded, 02 user, 03 Pylontech, 04 Shinheung, 05 Weco, 06 Soltaro, 07 BAK, 08 Lib, 09 Lic) |
| CV / float voltage, CV time | `PCVVnn.n`, `PBFTnn.n`, `PCVTnnn` |
| Output voltage / frequency | `Vnnn` / `F50`/`F60` |
| Grid input range | `PGR00/01` (appliance / UPS) |
| Buzzer, After an overload, over-temp restart, overload bypass, backlight, alarm on source loss, fault record | `PE`/`PD` + `a`, `u`, `v`, `b`, `x`, `y`, `z` |
| Charge/discharge on/off (≈ force charge) | `PBATCDabc` |
| Clock | `DATyymmddhhmmss` |
| Output mode / parallel | `POPMnn` |
| Equalisation | `PBEQE/T/P/V/OT/A` |

Grid export, meter, CT, smart load, TOU windows and Wi-Fi don't exist on these units, so those design fields are hidden for Voltronic (not just disabled).

---

## How settings are read and written (step 1, 2026-12-31)

Applies to all three families. Code: `system_b/device_server/commands/command_executor.py` (`_query_settings`, `_update_settings`) and `devices/adapter_factory.py`. The limits, options and locks below live in `register_maps/*.json` and `command_definitions.py`; those files are the source of truth.

- **Read:** only the requested settings, neighbouring registers grouped into one read.
- **Write:** check every value, read the current values, write only what differs, read back. A read-back that fails is tried once more after a second. If one setting is refused, the ones already changed are put back.
- **Bit fields** (Powdrive 146 and 172-178) change only their own bits.
- **Result per setting:** `saved`, `rejected`, `not_confirmed`, `not_written` or `rolled_back`. If anything was not saved, the command is stored as `failed` with the reason and the per-setting result.

### Shown but not writable for now
| Family | Setting | Why |
|---|---|---|
| Powdrive | 129, 130, 141, 144 | Meaning on this model is not confirmed. Compare with the inverter's own screen first |
| Powdrive | 182, 184 | Grid standard and grid type: installer safety settings |
| Powdrive | 178, 179 as whole registers | Only their documented bit fields may be written |
| Senergy | `modbus_address` | A change cuts the connection to the logger |
| Voltronic | Solar feed to grid, charger priority "utility", factory reset | Reserved or undocumented in PI30MAX, or cannot be undone |

Wi-Fi registers 0x3060-0x307F are never read or written.

### Still to confirm on real hardware
- Senergy windows 2 and 3 and the 0x2168 block, and rated power as the upper limit for power settings.
- Senergy caps: max discharge current 200 A and battery 1000 Ah are lower than the reference unit's 210 A and 1120 Ah.
- Powdrive 106 (equalisation time): 0.5 h per step.

### Tests
- `system_b/tests/unit/commands/`: engine against simulated inverters.
- `frontend/e2e/inverter-settings.spec.ts`: browser tests through the whole stack; the setup is described at the top of the file.

---

## Command queue and logger identity (step 2, 2026-12-31)

**Queue** (`workers/command_worker.py`, `storage/command_db_client.py`)
- Different inverters are served side by side, at most 50 at once. One inverter gets one command at a time.
- Only commands for connected inverters are fetched, one per inverter, so offline ones cannot block the rest. Saves (priority 4) go before reads (7).
- A command is claimed in the database before it runs, so two server processes cannot both run it.
- A command that hangs is given up after 5 minutes. One left behind by a stopped server ends as `timeout` after 10 minutes.
- `reboot_datalogger` is left for the logger itself.
- A command never falls back to "the only inverter connected".

**Logger identity** (`connection_manager.py`, `main.py`, `esp32_datalogger/modbus_bridge.py`)
- A Modbus logger may send its serial first: byte 0x07, 4-byte big-endian length, serial. Normal Modbus follows.
- The logger does so only if the answer to self-registration contains `accepts_identity: true`.
- The announced serial wins over the stored link, so a swapped inverter or logger is linked again by itself.
- Loggers with older firmware are paired as before: the stored link, else the most recently registered logger. That guess can be wrong when two new loggers start within 10 minutes.
- **Order when going live:** device server first, then the System B API, then the firmware. An older device server does not understand the 0x07 message.

---

## Lighter polling (step 3, 2026-12-31)

| | Before | Someone is watching | Nobody is watching |
|---|---|---|---|
| Readings | every 10 s | every 10 s | once a minute |
| Requests per reading, Powdrive | 29 | 14 | 14 |
| Requests per reading, Senergy | 30 | 12 | 12 |

Settings, nameplate and lifetime totals add 15 (Powdrive) or 18 (Senergy) requests every 5 minutes.

- **Watching:** `/dashboard/power-flow` and `/devices/{id}/telemetry/realtime` set `device:{serial}:watched` in Redis for 40 s. A page in a hidden tab sends `background=true` and does not count. The device server checks the keys every 2 s and reads at once when a page opens. Home Assistant does not count as watching.
- **Idle:** inverters only. Every inverter has its own fixed second, so each clock minute holds exactly one sample (battery energy is summed from 1-minute buckets). Batteries keep the 10 s rate: cell health needs at least 6 samples per bucket.
- **Slow registers:** `slow_registers` in `protocols.yaml`. The last values are still reported with every reading. They are read again after any write. Never list daily counters there: a remembered value would be stored in the new day after midnight.
- **Failures:** a failed reading is retried on the normal 10 s schedule with the existing back-off.
- **If Redis cannot be read:** every inverter is polled every 10 s, as before.
- **Switch off:** `DEVICE_POLLING_IDLE_INTERVAL=0`. Keep it at 60 or less: loggers reconnect after 120 s without a request.
- **Order when going live:** System A before the device server. Otherwise no page counts as watching and live pages update once a minute.

---

## All settings, review, owner and history (step 4, 2026-12-31)

- **All settings:** every writable setting is in a section, also the ones that have a card on the first page. A unit test compares the pages with the register maps. Left out on purpose: factory reset (Voltronic) and locked whole registers.
- **Review:** a save first lists old → new. Only those values are sent. Risky settings still ask for the serial number as well.
- **Record:** the stored `update_settings` commands are the record; there is no extra table. They must not be cleaned up. `command_params` holds `updated_by` and `source`; goals (step 5) store `source: "goal"`, `goal` and `reason`. `result.results` holds old value, new value and outcome per setting.
- **Owner:** compares the last write with the value the inverter has now. If they differ, the setting was changed on the inverter. No record means "No change recorded".
- **API:** System A `GET /devices/{id}/setting-changes` (anyone who may see the device; names, never emails), from System B `GET /commands/device/{id}/setting-changes`. Neither asks anything of the inverter.
- **Voltronic:** a command that got no answer and did not arrive is sent once more.
- **Order when going live:** System B API, then System A, then the web app. The device server can go at any time.

## Goals with a plan to approve (step 5, 2026-12-31)

The settings page starts with three goals: **Maximise self-sufficiency** (with the switch "Save spare battery for peak hours"), **Sell as much as allowed** and **Make the battery last**. Picking one shows the plan for the rest of the day. Nothing is sent until someone who may change settings (everyone except viewers) approves it.

- **Planner:** `goal_planner.py` simulates the day in quarter hours. It has no database or network access. 24 cases of the approved prototype are kept as a test (`tests/unit/services/data/goal_plans.json`).
- **Inputs:** battery level from the live reading (not older than 10 minutes), up to 14 days of hourly averages (`GET /telemetry/hourly/{device}` on System B, one request, from `telemetry_hourly_local` because raw readings are dropped after 7 days), expected outages, battery size, sanctioned load and net metering of the site. With fewer than 3 days of history a typical day is used, and the page says so.
- **Several inverters on a site** each get an equal share of the sanctioned load and of the site's battery and solar size.
- **From plan to settings:** `goal_settings.py`. Charging is never set faster than before the first goal. The export limit follows the sanctioned load.
- **Approve** uses the normal save (`update_settings`), so review, read-back, history and owner work the same. Only changed values are sent.
- **Settings that belong together are sent together or not at all.** If one of them is locked or could not be read, the whole part is held back.
- **Set by hand or on the inverter:** the plan leaves that part alone until someone presses "Return to automatic".

| | Senergy | Powdrive | Voltronic |
|---|---|---|---|
| Strategy | `hybrid_work_mode` | `limit_control_function`, `solar_sell` | output priority SBU |
| Battery kept for an outage | `grid_tied_stop_discharge_soc` (**locked**) | `prog1..6_capacity_pct` | not possible by itself |
| Grid charging times | windows 1–3, needs `time_based_control_enable` (**locked**) | `prog1..6`, `tou_*`, `grid_charge_battery_current_a` | not possible by itself |
| Charging speed and stop | `max_charge_power`, `capacity_of_charger_end_soc_` | `battery_max_charge_current_a` | max charging current |
| Export limit | `maximum_feed_in_grid_power` | `max_export_power_w` | none |

**Locked for now:** Senergy 8522 (0x214A) and 8524 (0x214C) come from third-party projects, not from the V4.21 document. They have `"poll": false` in the register map: read only when somebody opens a plan or that section, never in regular polling.

### Going live
1. Run the System A migration `20261231_goal01` first. It only adds the table `inverter_goals`.
2. Deploy System B before System A (new hourly endpoint). With an older System B the plan uses a typical day.
3. `GOAL_SEND_FAMILIES` is empty by default: plans are shown but cannot be sent. Add `powdrive` or `senergy` only after the supervised test of that family on a real inverter. Do not add `voltronic`: its timed charging from our server is not built.

### Tests
`tests/unit/services` in System A, `GoalPanel.test.ts`, and `frontend/e2e/inverter-goals.spec.ts` (run on its own, with `GOAL_SEND_FAMILIES=powdrive,senergy`).

**Choosing a goal.** `PUT /devices/{id}/goal` stores the choice without sending anything (button "Make this my goal" while plans are suggestions only). The first choice, or the first approved plan, is day 1 of the 14 days of suggestions.

**Peak hours** come from the billing settings of the site (tariff of the company, else its own), the same as the bills. Only a window that starts at noon or later counts. Without billing settings: 18:00 to 22:00. A tariff without evening peak hours hides the switch.

## Weekday patterns and the highest demand (step 6, 2026-12-31)

**Home use for each weekday.** Learned from up to 56 days of `telemetry_hourly_local`, which is kept for a year, so nothing is stored twice. From 14 days on, each weekday has its own pattern: the more of that weekday were seen, the more it counts against the average of all days. Solar uses the last 14 days, because it changes with the season.

**Highest demand (MDI).** The highest average import over any 30 minutes in a row, for each bill.
- System B measures it: `GET /telemetry/import-demand/{site}`, in steps of 5 minutes, with the import and export of all inverters of the site added first. Half hours with missing readings are left out.
- System A stores one row per bill in `site_demands`, for good. The job `site_demand` runs every hour at minute 7, because raw readings are dropped after 7 days. Opening a plan also brings it up to date.
- The bill starts on the billing day of the existing billing settings (15 if there are none).
- A person can correct it from the bill (`PUT /devices/{id}/highest-demand`, not for viewers). The measured value is kept.
- The plan keeps grid charging under the highest of: the demand already on this bill, the minimum the company bills anyway (`minimum_demand_pct` of the site, set in Tariff Settings; 25 % of the sanctioned load when empty), or what the home reaches without charging. Outage protection comes first.

**Limits**
- In the first bill after going live, only the last 7 days before it can be measured. The page says from which day.
- Senergy: `grid_w` is phase R only (register 4864). On a three-phase unit the demand is too low until phases S and T are added.
- If two inverters measure the same grid cable with their own CT clamps, their import is counted twice. Correct it from the bill.
- Slowing down a charge while it runs, and not starting everything together after an outage, come with automatic planning (step 7).

**Going live:** System A migration `20261231_demand01` (only adds a table), then System B, then System A.

## Daily results, "just for today" and automatic planning (step 7, 2026-12-31)

**One job.** `goal_job` runs every 2 minutes in the scheduler (`goal_day_service.py`) and looks at every inverter in use, 8 at a time. Each day from 06:00 to 06:00 is one row in `goal_days`:
- After 06:00 it reads the settings once and stores the plan. An inverter without a chosen goal gets suggestions for self-sufficiency.
- After 06:30 the next morning it compares that first plan with the hourly averages, the recorded power cuts and the highest demand (`compare`). For a day whose plan was not sent it also calculates what the plan would have reached.
- `GET /devices/{id}/goal/days` and `/goal/learned` feed the page **Daily results** (`/results`).

**Predictions** (`forecast.py`, plain Python). Three models each for home use and sun: average, recent days count more, and a regression on how far off yesterday was. Each home's last 14 days are predicted as if they had not happened yet, and the model with the smallest error is used. The rest of today's sun follows what the panels made so far. The battery margin above the predicted need is what 9 of 10 nights needed, between 10% and 60% (20% until 10 nights are known). The chance of a power cut starts from all days and moves to the weekday as more of them are seen.

**Just for today.** Charge to 100% now, no grid charging, we are away, pause, and "Not today" (the safe setting). They end at 06:00. Without automatic planning a person approves the plan for it, and the job puts the earlier settings back afterwards, except those a person changed in the meantime.

**Automatic planning** sends only when all of these are true: a person switched it on, that person may still manage the inverter, 14 days of suggestions have passed, and the inverter type (`GOAL_SEND_FAMILIES`) or this one inverter (`GOAL_SEND_SERIALS`) is released. Limits:

| What | Limit |
|---|---|
| Saves of the same setting | 6 a day |
| New plans | 12 a day, at least 10 minutes apart |
| Leaving the plan | more than 10% battery away for 30 minutes |
| After a power cut | 5 to 8 minutes of steady grid first |
| A failed read or save | one more try, then 30 minutes of rest, and a line in the daily results |
| Live readings older than 10 minutes | nothing is planned or sent |

If the last 30 minutes of import pass the ceiling while the grid charges the battery, charging is slowed. Settings are read again before every automatic plan, so what somebody set at the inverter stays.

### Approval, step by step
1. **Everywhere, from the first day:** plans and daily results for every inverter. Nothing is sent.
2. **Supervised test, one unit of each type:** put its serial number in `GOAL_SEND_SERIALS`, approve a plan while somebody stands next to it, compare the inverter's screen with the plan, use "Back to my goal now", and check the screen again.
3. **Release the type:** add it to `GOAL_SEND_FAMILIES`. Owners can then approve the plan of a day.
4. **Automatic:** 14 days after a goal was chosen, the owner of each inverter can switch it on, pause it, or switch it off.

`GOAL_SEND_FAMILIES` and `GOAL_SEND_SERIALS` must be the same for System A and the scheduler.

**Going live:** migration `20261231_goal02` (one table, new columns with defaults), then restart System A and the scheduler, and build the website.

**Not built:** timed grid charging for Voltronic from our server.

## Several inverters on one battery (2027-01-01)

Inverters on the same battery need one plan: planned one by one, the battery is counted more than once, and one inverter can sell what another keeps for an outage. A person says once which ones belong together and how big the battery is (`PUT /devices/{id}/shared-battery`, "Set up a shared battery" in the goal panel). Only inverters of the same type at the same site.

- **Stored** in `inverter_goals`: the first inverter holds the goal, "just for today", automatic planning, the days and `battery_kwh`; the others point to it with `shares_with` and keep only their own earlier values. Every goal endpoint works with the id of any of them.
- **Plan:** sun and home use of all added up (only hours that all of them have), one battery, the sanctioned load by the number of inverters. `goal_settings.together` joins what the plan has to accept, `parts_of` splits it: the same reserve, times and charge limit for all, and the power by how fast each may charge, in steps of 100 W that add up. Export is split by rated power.
- **Set by a person** on one of them: that part is left alone on all.
- **Sent to all or none:** nothing is planned or sent while one has not reported for 10 minutes or does not answer. Right before an approved plan is sent, each one is read once more, because one can drop out after the plan was shown. If one still refuses its part in automatic mode, the next ones get nothing new, and all are tried again after 30 minutes. All of them must be released (`GOAL_SEND_FAMILIES`, or every serial number in `GOAL_SEND_SERIALS`).
- **Changing the group** clears the goal and starts the 14 days again; correcting only the size does not. Days from before do not appear in the results of the group.

**Home use of Senergy.** An inverter can run a home without showing it on `load_w` or `total_load_w` (seen on both 2415 units in production). Therefore the use of each hour is at least sun + grid + battery. This needs the signs of the real readings: `grid_w` positive = import, `battery_w` positive = **discharge**, as the 7-day energy counters of 2027-01-01 show. The comment in the register map says the opposite. On the 2630, which shows its use, the sum was within 3%. It includes the losses of the inverter.

**Going live:** migration `20270101_battery01` (two empty columns), then restart System A and the scheduler, and build the website.

**Tests:** `test_shared_battery.py`, the last parts of `test_goal_service.py`, `test_goal_day_service.py` and `test_goal_settings.py`, and `frontend/e2e/shared-battery.spec.ts`.
