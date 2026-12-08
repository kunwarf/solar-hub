#!/usr/bin/env bash
# settings_scan.sh — locate undocumented inverter setting registers.
#
# Queues a read-only scan_registers command, waits for it, and prints every
# register that differs from a BASELINE scan (ignoring the clock and the
# live energy statistics).  Workflow: change ONE setting in the vendor app,
# run this, note the changed register(s), set the app back.
#
# Usage (on the server, repo root):
#   system_b/scripts/settings_scan.sh "<label>" [baseline_command_id] [inverter_serial]
# Example:
#   system_b/scripts/settings_scan.sh "buzzer off"
set -euo pipefail

LABEL="${1:?usage: $0 \"<label>\" [baseline_id] [serial]}"
BASE="${2:-dd5cdf30-c4b3-4184-b0ab-d386e9704d17}"
SERIAL="${3:-2630-25150020PH}"

set -a; . /opt/solarhub/app/.env; set +a
export PGPASSWORD="$TIMESCALE_PASSWORD"
q() { psql -h localhost -U "$TIMESCALE_USER" -d "$TIMESCALE_NAME" -At -v ON_ERROR_STOP=1 -c "$1"; }

# Readable ranges only (0x2170-0x217F, 0x21A0+, 0x3050-0x305F, 0x6014+ are
# rejected by the inverter; 0x3060-0x307F hold the Wi-Fi password).
RANGES='[[8448,112],[8576,32],[8628,5],[12288,80],[12416,128],[20480,288],[24576,20]]'

ID=$(q "INSERT INTO device_commands (id, device_id, site_id, device_serial, command_type,
         command_params, status, created_at, retry_count, max_retries, priority)
       SELECT gen_random_uuid(), device_id, site_id, '$SERIAL', 'scan_registers',
              jsonb_build_object('ranges', '$RANGES'::jsonb, 'label', \$\$${LABEL}\$\$),
              'pending', now(), 0, 0, 5
       FROM device_commands WHERE id = '$BASE' RETURNING id;" | head -1)
echo "scan $ID ($LABEL) queued — waiting…"

for _ in $(seq 1 90); do
  st=$(q "SELECT status FROM device_commands WHERE id='$ID';")
  case "$st" in completed|failed|timeout|cancelled) break;; esac
  sleep 4
done
echo "status: $st  $(q "SELECT coalesce(error_message,'') FROM device_commands WHERE id='$ID';")"
[ "$st" = completed ] || exit 1

echo "── registers that differ from baseline ──"
q "SELECT key || ': ' || b.value || ' → ' || a.value
   FROM jsonb_each((SELECT result->'settings'->'registers' FROM device_commands WHERE id='$ID')) a
   JOIN jsonb_each((SELECT result->'settings'->'registers' FROM device_commands WHERE id='$BASE')) b USING (key)
   WHERE a.value <> b.value
     AND key NOT IN ('0x3000','0x3001','0x3002','0x3003')
     AND key NOT BETWEEN '0x2160' AND '0x2167'
   ORDER BY key;"
echo "(done — now set the app back)"
