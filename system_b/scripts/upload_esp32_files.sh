#!/usr/bin/env bash
# upload_esp32_files.sh — push individual firmware files straight to ESP32
# dataloggers over their web file manager (same as http://<ip>/files),
# verify the size on flash, then reboot each one.
#
# Usage (on the server, from the repo root):
#   system_b/scripts/upload_esp32_files.sh "<ip> [<ip> ...]" <file> [<file> ...]
# Example:
#   system_b/scripts/upload_esp32_files.sh "192.168.88.248 192.168.88.250" \
#       esp32_datalogger/modbus_bridge.py esp32_datalogger/serial_bridge.py
#
# A logger is only rebooted when EVERY file uploaded with the right size,
# so a failed upload never leaves it booting a half-written file set.
set -uo pipefail

IPS="${1:?usage: $0 \"<ip> [<ip>...]\" <file> [<file>...]}"; shift
[ $# -ge 1 ] || { echo "no files given" >&2; exit 1; }
for f in "$@"; do [ -f "$f" ] || { echo "missing: $f" >&2; exit 1; }; done

for ip in $IPS; do
  echo "== $ip"
  if ! curl -s -m 5 -o /dev/null "http://$ip/api/status"; then
    echo "   unreachable — skipped"; continue
  fi
  ok=1
  for f in "$@"; do
    name=$(basename "$f"); want=$(wc -c < "$f")
    resp=$(curl -s -m 60 -X POST --data-binary "@$f" \
           -H "Content-Type: application/octet-stream" \
           "http://$ip/api/files/upload?filename=$name")
    got=$(curl -s -m 10 "http://$ip/api/files/list" | python3 -c '
import json,sys
d=json.load(sys.stdin); files=d.get("files",d) if isinstance(d,dict) else d
for e in files:
    if isinstance(e,dict) and e.get("name")==sys.argv[1]: print(e.get("size")); break
' "$name" 2>/dev/null)
    if [ "$got" = "$want" ]; then
      echo "   ✓ $name ($want bytes)"
    else
      echo "   ✗ $name: flash size '${got:-?}' != $want  (upload said: ${resp:0:120})"; ok=0
    fi
  done
  if [ $ok = 1 ]; then
    curl -s -m 5 -o /dev/null "http://$ip/api/files/reboot"
    echo "   rebooting"
  else
    echo "   NOT rebooted — fix the upload and re-run for this IP"
  fi
done
