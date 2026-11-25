#!/bin/bash
# hold_awake.sh -- Prevent Mothbox SYNC-mode shutdown during interactive SSH maintenance.
#
# Usage:
#   bash /home/pi/Desktop/Mothbox/scripts/hold_awake.sh [optional note]
#   bash /home/pi/Desktop/Mothbox/scripts/hold_awake.sh --clear
#   bash /home/pi/Desktop/Mothbox/scripts/hold_awake.sh --status

set -euo pipefail

HOLD_FILE="/tmp/mothbox_hold_awake"

case "${1:-}" in
  --clear|clear|off|release)
    if [ -f "$HOLD_FILE" ]; then
      rm -f "$HOLD_FILE"
      echo "[hold_awake] Removed $HOLD_FILE. Scheduler.py may now shut down normally."
    else
      echo "[hold_awake] No hold file present at $HOLD_FILE."
    fi
    exit 0
    ;;
  --status|status)
    if [ -f "$HOLD_FILE" ]; then
      echo "[hold_awake] ACTIVE: $HOLD_FILE"
      cat "$HOLD_FILE"
    else
      echo "[hold_awake] INACTIVE: $HOLD_FILE does not exist."
    fi
    exit 0
    ;;
  --help|-h)
    echo "Usage: $(basename "$0") [note | --clear | --status]"
    exit 0
    ;;
esac

NOTE="${*:-interactive SSH maintenance}"
TS_UTC=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
TS_LOCAL=$(date +"%Y-%m-%d %H:%M:%S %Z")
USER_NAME=$(id -un 2>/dev/null || echo "${USER:-unknown}")
SSH_INFO="${SSH_CONNECTION:-local}"

cat <<EOF > "$HOLD_FILE"
created_utc=$TS_UTC
created_local=$TS_LOCAL
user=$USER_NAME
ssh_connection=$SSH_INFO
note=$NOTE
EOF

echo "================================================================"
echo " Mothbox Hold-Awake ENABLED: $HOLD_FILE"
echo "================================================================"
cat "$HOLD_FILE"
echo "----------------------------------------------------------------"
echo "IMPORTANT:"
echo "  1. Remove when finished so the Pi returns to low-power RTC sleep:"
echo "       rm -f $HOLD_FILE"
echo "     or:"
echo "       bash $(readlink -f "$0" 2>/dev/null || echo "$0") --clear"
echo "  2. Safety cap: Scheduler.py extends sleep in 15-minute increments"
echo "     up to a hard +2 hour maximum safety cap to protect battery."
echo "================================================================"
