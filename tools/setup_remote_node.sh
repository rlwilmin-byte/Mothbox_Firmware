#!/bin/bash
# setup_remote_node.sh -- Configure a Raspberry Pi 5 Mothbox for 90-day remote
# solar + Starlink deployment (rclone, tailscale, Pi 5 hardware watchdog,
# logrotate, script permissions, and interactive OAuth/Tailscale checklists).
#
# Usage:
#   bash tools/setup_remote_node.sh            # interactive install & apply
#   bash tools/setup_remote_node.sh --dry-run  # print actions without modifying system

set -uo pipefail

DRY_RUN=0
if [ "${1:-}" = "--dry-run" ]; then
  DRY_RUN=1
fi

MOTHBOX_DIR="/home/pi/Desktop/Mothbox"
WATCHDOG_DIR="/etc/systemd/system.conf.d"
WATCHDOG_CONF="$WATCHDOG_DIR/99-mothbox-watchdog.conf"
LOGROTATE_CONF="/etc/logrotate.d/mothbox"

info() { printf '[setup_remote_node] %s\n' "$1"; }
warn() { printf '[setup_remote_node] WARN: %s\n' "$1" >&2; }

run_or_echo() {
  if [ "$DRY_RUN" = "1" ]; then
    echo "  [dry-run] $*"
  else
    "$@"
  fi
}

echo "================================================================"
echo " Mothbox Remote Node Setup (rclone + Tailscale + Watchdog)"
echo "================================================================"
[ "$DRY_RUN" = "1" ] && info "Running in --dry-run mode (no system changes will be made)."

# 1. Install rclone if missing
info "Step 1/5: Checking rclone..."
if command -v rclone >/dev/null 2>&1; then
  info "rclone already installed: $(rclone --version | head -1)"
else
  info "Installing rclone..."
  if [ "$DRY_RUN" = "1" ]; then
    echo "  [dry-run] sudo apt-get update && sudo apt-get install -y rclone"
  else
    sudo apt-get update && sudo apt-get install -y rclone || {
      warn "apt-get install rclone failed; trying official rclone installer..."
      curl -fsSL https://rclone.org/install.sh | sudo bash
    }
  fi
fi

# 2. Install Tailscale if missing
info "Step 2/5: Checking Tailscale..."
if command -v tailscale >/dev/null 2>&1; then
  info "tailscale already installed: $(tailscale version | head -1)"
else
  info "Installing Tailscale..."
  if [ "$DRY_RUN" = "1" ]; then
    echo "  [dry-run] curl -fsSL https://tailscale.com/install.sh | sh"
  else
    curl -fsSL https://tailscale.com/install.sh | sh
  fi
fi

# 3. Configure Pi 5 hardware watchdog (RuntimeWatchdogSec=60s)
info "Step 3/5: Configuring systemd hardware watchdog ($WATCHDOG_CONF)..."
WATCHDOG_CONTENT="[Manager]
RuntimeWatchdogSec=60s
RebootWatchdogSec=2min
"
if [ "$DRY_RUN" = "1" ]; then
  echo "  [dry-run] Write $WATCHDOG_CONF:"
  printf '%s\n' "$WATCHDOG_CONTENT" | sed 's/^/    /'
  echo "  [dry-run] sudo systemctl daemon-reexec"
else
  sudo mkdir -p "$WATCHDOG_DIR"
  printf '%s' "$WATCHDOG_CONTENT" | sudo tee "$WATCHDOG_CONF" >/dev/null
  sudo systemctl daemon-reexec
  info "Watchdog configured: $(systemctl show -p RuntimeWatchdogUSec 2>/dev/null || echo 'RuntimeWatchdogSec=60s')"
fi

# 4. Configure logrotate for Mothbox logs (copytruncate preserves open Tee handles)
info "Step 4/5: Configuring logrotate ($LOGROTATE_CONF)..."
LOGROTATE_CONTENT="/home/pi/Desktop/Mothbox/logs/*.log /home/pi/Desktop/Mothbox/logs/*_log.txt {
    su root root
    weekly
    rotate 8
    compress
    delaycompress
    missingok
    notifempty
    copytruncate
    maxsize 50M
}
"
if [ "$DRY_RUN" = "1" ]; then
  echo "  [dry-run] Write $LOGROTATE_CONF:"
  printf '%s\n' "$LOGROTATE_CONTENT" | sed 's/^/    /'
else
  printf '%s' "$LOGROTATE_CONTENT" | sudo tee "$LOGROTATE_CONF" >/dev/null
  sudo chmod 644 "$LOGROTATE_CONF"
fi

# 5. Ensure executable permissions on Mothbox entry-point and shell scripts
info "Step 5/5: Ensuring script executable permissions under $MOTHBOX_DIR..."
if [ -d "$MOTHBOX_DIR" ]; then
  for entry in "$MOTHBOX_DIR/CloudSync.py" "$MOTHBOX_DIR/Scheduler.py" "$MOTHBOX_DIR/TakePhoto.py"; do
    if [ -f "$entry" ]; then
      run_or_echo chmod +x "$entry"
    fi
  done
  if [ -d "$MOTHBOX_DIR/scripts" ]; then
    shopt -s nullglob
    sh_scripts=("$MOTHBOX_DIR"/scripts/*.sh)
    shopt -u nullglob
    if [ ${#sh_scripts[@]} -gt 0 ]; then
      run_or_echo chmod +x "${sh_scripts[@]}"
    fi
  fi
else
  warn "$MOTHBOX_DIR not found yet; re-run chmod +x after flashing firmware."
fi

cat <<'CHECKLIST'

================================================================
 INTERACTIVE POST-SETUP CHECKLIST (REQUIRED BEFORE DEPLOYMENT)
================================================================

1. Configure rclone Google Drive remote (`rclone_remote`, e.g. `gdrive:Mothbox`):
   Run:
     rclone config
   - Choose `n` (New remote), name it `gdrive`, select `drive` (Google Drive).
   - Use your own Google Cloud Platform (GCP) OAuth Client ID & Secret.
   - NOTE: `CloudSync.py` runs as `root` under Scheduler cron and automatically
     checks `/root/.config/rclone/rclone.conf` first and then falls back to
     `/home/pi/.config/rclone/rclone.conf`.
   - CRITICAL FOR 90-DAY DEPLOYMENT:
       In Google Cloud Console -> APIs & Services -> OAuth consent screen,
       publish the app status to **"In production"** (NOT "Testing").
       Apps left in "Testing" expire OAuth refresh tokens every 7 days,
       which will silently break unattended uploads after Week 1!
   - Verify remote access (both as `pi` and via `sudo` as `root`):
       rclone lsd gdrive:Mothbox
       sudo rclone --config /home/pi/.config/rclone/rclone.conf lsd gdrive:Mothbox

2. Authenticate Tailscale with Tailscale SSH enabled:
   Run:
     sudo tailscale up --ssh
   - Open the URL printed by `tailscale up --ssh` to authorize this node.
   - CRITICAL FOR 90-DAY DEPLOYMENT:
       In Tailscale Admin Console -> Machines -> (...) menu on this node ->
       click **"Disable key expiry"** so the node key does not expire mid-season.
   - Verify status:
       tailscale status

3. Deploy Remote Settings Profile & Verify Watchdog:
   - Copy `remote_mothbox_settings.csv` to `/boot/firmware/mothbox_custom/mothbox_settings.csv`
     (or flash with: `python3 flash_mothbox.py --csv remote_mothbox_settings.csv ...`).
   - Run pre-deployment check:
       bash /home/pi/Desktop/Mothbox/scripts/setup_new_image.sh
   - Dry-run CloudSync:
       python3 /home/pi/Desktop/Mothbox/CloudSync.py --dry-run
   - Verify hardware watchdog active:
       systemctl show -p RuntimeWatchdogUSec

4. Soak Test Before Field Deployment:
   - Run a 72-hour continuous solar/battery soak test covering nightly capture
     (`19..05`) + daily `12:00` SYNC wakeups + `rclone check --one-way` pruning.
================================================================
CHECKLIST
