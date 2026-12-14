#!/usr/bin/python

"""
This script will schedule the next wakeups for the Mothbox
It should work on a Pi5 whose EEPROM is configured

 sudo -E rpi-eeprom-config --edit

 POWER_OFF_ON_HALT=1
WAKE_ON_GPIO=0
It also tries to set the EEPROM correctly too! So you don't have to do anything!

It should work on a Pi4 if it has a pijuice attached and installed

--------------------------------------------------------------------------
EEPROM SAFETY NOTE (see eeprom_safe.py, must be alongside this script)
--------------------------------------------------------------------------
`rpi-eeprom-config --apply` does not write the EEPROM immediately -- it stages
an update that is flashed by recovery.bin on the NEXT boot. The old version of
this script staged that update and then powered the device off on the SAME
boot (via run_shutdown_pi5 / run_shutdown_pi5_FAST + RTC wake-alarm), which
could interrupt the SPI flash mid-write and corrupt the bootloader -- exactly
the "reflash the bootloader, put the SD card back in, works" symptom.

This version:
  1. Delegates EEPROM provisioning to eeprom_safe.ensure_eeprom_configured(),
     which is gated by a persistent flag so it only ever runs once, edits ONLY
     the keys we care about (preserving BOOT_ORDER etc.), and applies staged
     changes via a CLEAN reboot -- never a halt/wake-alarm power-off.
  2. Verifies the live/running config after that reboot before declaring
     success, with bounded retries and an onboard-LED error blink if the
     flash genuinely won't take.
  3. Guards both shutdown paths so the device will reboot-to-apply instead of
     powering off whenever an EEPROM flash is still staged and pending.
--------------------------------------------------------------------------
"""

###------Boot Lock-------------###
#create boot lock. This stops other scripts that might get called by cron from running

BOOT_LOCK = "/run/boot_script_running"

# create lock
# create lock (only when executed directly as script, never on module import)
if __name__ == "__main__":
    try:
        with open(BOOT_LOCK, "w") as f:
            f.write("booting\n")
    except (PermissionError, OSError):
        pass
#-------------------#


import time
from time import sleep
import csv
import time
import datetime
#from datetime import datetime
import subprocess
from subprocess import Popen  # For executing external scripts
import os
import shutil
import glob
import numpy as np
import sys
import schedule
import psutil
from pathlib import Path

import crontab
from crontab import CronTab
import logging
import re
import RPi.GPIO as GPIO
import fcntl
import socket

# EEPROM safety module -- must live alongside this script (or on PYTHONPATH)
from eeprom_safe import (
    ensure_eeprom_configured,
    should_reboot_before_poweroff,
    reboot_to_apply,
)

# First-boot filesystem-expansion guard -- must live alongside this script too
from firstboot_guard import wait_for_firstboot_settle, filesystem_needs_expansion

# Hardware abstraction (Mothbox Pro PCB vs DIY relay build) -- alongside too
try:
    import mothbox_hw
except Exception as _e:
    print(f"[Scheduler] mothbox_hw unavailable ({_e}); scripts will assume Mothbox Pro")
    mothbox_hw = None

# Path to user configuration CSV
usersettingsFpath = "/boot/firmware/mothbox_custom/mothbox_settings.csv"

# -----Scheduler Functions-------------------
def configure_display_for_mode(mode):
    """
    Default boot target is multi-user (headless) -- set once via:
        sudo systemctl set-default multi-user.target
    This function only starts the desktop when explicitly needed (DEBUG/PARTY).
    """
    desktop_modes = {"DEBUG", "PARTY"}

    if mode in desktop_modes:
        print(f"Mode is {mode} -- starting graphical desktop for this session")
        subprocess.run(
            ["sudo", "systemctl", "start", "graphical.target"],
            check=False
        )
    else:
        print(f"Mode is {mode} -- running headless (multi-user default)")
        # Nothing to do -- headless is already the boot default


def get_epaper_mode(settings_dict):
    """
    Returns normalized epaper_mode: 'sparse' (default), 'always', or 'never'.
    Defaults to 'sparse' to eliminate nocturnal brownout loops during field deployments.
    """
    if not isinstance(settings_dict, dict):
        return "sparse"
    val = str(settings_dict.get("epaper_mode", settings_dict.get("enable_epaper", "sparse"))).strip().lower()
    if val in ("always", "1", "true", "on"):
        return "always"
    if val in ("never", "0", "false", "off"):
        return "never"
    return "sparse"


def should_update_display(event, settings_dict, current_mode, next_epoch=None, now_dt=None):
    """
    Determines whether to update the ePaper display:
      - Physical operator modes ('DEBUG', 'PARTY', 'OFF'): always updates display.
      - 'never': only updates in DEBUG, PARTY, or OFF mode.
      - 'always': updates on every boot and shutdown, unless battery is critically depleted (<9.8V).
      - 'sparse' (default):
          * Daytime (06:00 - 18:00): ALWAYS allows updates on wake (boot) and shutdown (sleep),
            ensuring operators deploying or collecting boxes receive immediate device feedback
            (battery %, schedule, device name, storage status, and capture summaries).
          * End-of-night summary: allows shutdown update at dawn if transitioning to daytime sleep (>2h).
          * Nocturnal Blackout (18:00 - 06:00): suppresses ePaper updates during active night
            capture hours, preserving battery and preventing PMIC brownouts or SPI disruptions.
          * Safety gate: battery voltage < 9.8V always suppresses updates to prevent PMIC brownout.
          * Override: active media warnings or camera failures always force display updates.
    """
    if current_mode in ("DEBUG", "PARTY", "OFF"):
        return True

    # 1. Low-voltage brownout safety gate (<9.8V PMIC safety floor)
    # The Pi 5 PMIC undervoltage reset floor is ~8.8V. A 9.8V cutoff prevents brownouts
    # on depleted packs while avoiding over-cautious cutoffs (e.g. 11.0V) that block morning updates.
    if mothbox_hw is not None:
        try:
            pwr = mothbox_hw.read_power()
            v = float(pwr.get("voltage_v", -1))
            if 0.0 < v < 9.8:
                log_warn(f"[Scheduler] Battery voltage ({v:.2f}V < 9.8V floor) -- suppressing ePaper update to prevent brownout.")
                return False
        except Exception:
            pass

    ep_mode = get_epaper_mode(settings_dict)
    if ep_mode == "never":
        return False

    # Determine current local hour for nocturnal blackout calculation
    if now_dt:
        dt = now_dt
    elif hasattr(datetime, "datetime"):
        dt = datetime.datetime.now()
    else:
        dt = datetime.now()

    # Deep-night unattended blackout (10 PM to 5 AM / dawn):
    # During evening deployment (18:00 - 22:00) and daytime/morning collection (05:00+),
    # operators are actively handling the box and need on-screen feedback on boot.
    # Between 22:00 and 05:00, all hourly wakeups are autonomous unattended capture slots;
    # suppressing ePaper refreshes during deep night eliminates PMIC reset risk entirely.
    is_deep_night = False
    if dt.year >= 2024:
        is_deep_night = (dt.hour >= 22 or dt.hour < 5)

    # 2. Critical warning override:
    # If a media issue (missing USB, read-only drive, full disk) or camera failure is present,
    # override suppression so deployment operators are immediately alerted on-screen!
    # Non-fatal media advisories ("NO USB DRIVE", "SD CUSHION LOW") must NEVER override deep-night
    # blackout, as unattended nighttime refreshes on a sagging battery risk tripping PMIC resets.
    media_warn = str(read_control("media_warning", "")).strip()
    cam_state = str(read_control("camera", "ok")).strip()
    is_numeric = False
    try:
        if media_warn:
            float(media_warn)
            is_numeric = True
    except (ValueError, TypeError):
        pass
    if (media_warn and not is_numeric) or cam_state.lower() == "missing":
        if not is_deep_night or media_warn not in ("NO USB DRIVE", "SD CUSHION LOW"):
            log_warn(f"[Scheduler] Alert active (media='{media_warn}', camera='{cam_state}') -- forcing ePaper display update.")
            return True
        else:
            log_info(f"[Scheduler] Advisory alert active (media='{media_warn}'), but suppressed during deep-night unattended hours.")

    if ep_mode == "always":
        return True

    # ep_mode == 'sparse'
    if event == "boot":
        if is_deep_night:
            log_info(f"ePaper sparse mode: deep-night boot blackout active ({dt.strftime('%H:%M')} in 22:00-05:00) -- skipping display refresh.")
            return False
        return True

    # Shutdown / Sleep:
    if dt.year >= 2024:
        if is_deep_night:
            # Exception: final sleep of the night session (sleep > 2h until next session).
            # Ensures morning collection operators see the completed night summary!
            if next_epoch is not None:
                now_epoch = time.time()
                sleep_duration = next_epoch - now_epoch
                if sleep_duration > 7200:
                    log_info(f"ePaper sparse mode: night session complete (sleep {sleep_duration/3600:.1f}h > 2h) -- updating dawn summary display.")
                    return True

            log_info(f"ePaper sparse mode: deep-night shutdown blackout active ({dt.strftime('%H:%M')} in 22:00-05:00) -- skipping display refresh.")
            return False

    # Daytime shutdown (05:00 to 22:00) allows display refresh for collection feedback
    return True


def _is_wired_ethernet_iface(iface_name):
    """Returns True if interface name looks like a wired Ethernet NIC."""
    name = str(iface_name or "").strip().lower()
    return name.startswith(("eth", "en"))


def has_wired_ethernet_link(net_dir="/sys/class/net"):
    """
    Checks /sys/class/net for a wired Ethernet interface (eth*, en*) with link/carrier up.
    Returns the interface name (e.g. 'eth0') if carrier is up, or None otherwise.
    """
    try:
        if not os.path.isdir(net_dir):
            return None
        for iface in sorted(os.listdir(net_dir)):
            if not _is_wired_ethernet_iface(iface):
                continue
            iface_dir = os.path.join(net_dir, iface)
            carrier_path = os.path.join(iface_dir, "carrier")
            operstate_path = os.path.join(iface_dir, "operstate")
            try:
                if os.path.exists(carrier_path):
                    with open(carrier_path, "r") as f:
                        if f.read().strip() == "1":
                            return iface
                    continue
            except OSError:
                # carrier may return EINVAL if interface is down; check operstate below
                pass
            try:
                if os.path.exists(operstate_path):
                    with open(operstate_path, "r") as f:
                        if f.read().strip().lower() == "up":
                            return iface
            except OSError:
                pass
    except Exception:
        pass
    return None


def heal_accesspopup_profile():
    """Restores 0-byte AccessPopup.nmconnection from stranded atomic-write temp sibling if needed."""
    nm_dir = "/etc/NetworkManager/system-connections"
    ap_path = os.path.join(nm_dir, "AccessPopup.nmconnection")
    try:
        if os.path.isdir(nm_dir) and (not os.path.exists(ap_path) or os.path.getsize(ap_path) == 0):
            backups = sorted(
                p for p in glob.glob(os.path.join(nm_dir, "AccessPopup.nmconnection.*"))
                if os.path.isfile(p) and os.path.getsize(p) > 100
            )
            if backups:
                shutil.copy2(backups[-1], ap_path)
                os.chmod(ap_path, 0o600)
                os.chown(ap_path, 0, 0)
                subprocess.run(["nmcli", "connection", "reload"], check=False, capture_output=True, timeout=10)
                print(f"[NET] Healed 0-byte AccessPopup.nmconnection from {os.path.basename(backups[-1])}")
    except Exception as e:
        print(f"[NET] AccessPopup profile check skipped: {e}")


def set_wifi_radio(enabled):
    """
    Brings Wi-Fi radio up (stopping lowpower.timer and unblocking rfkill/nmcli)
    or forces Wi-Fi radio down to save power.
    """
    MOTHPOWER = "/home/pi/Desktop/Mothbox/scripts/MothPower"
    if enabled:
        print("[NET] Bringing up Wi-Fi and stopping lowpower.timer")
        _heal_ap = globals().get("heal_accesspopup_profile")
        if callable(_heal_ap):
            _heal_ap()
        for cmd in (
            ["bash", f"{MOTHPOWER}/stop_lowpower.sh"],
            ["systemctl", "stop", "lowpower.timer"],
            ["bash", f"{MOTHPOWER}/powerup_wifi.sh"],
            ["nmcli", "radio", "wifi", "on"],
        ):
            try:
                subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=15)
            except Exception:
                pass
    else:
        print("[NET] Disabling Wi-Fi radio to save power")
        for cmd in (
            ["bash", f"{MOTHPOWER}/lowpower.sh"],
            ["nmcli", "radio", "wifi", "off"],
        ):
            try:
                subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=15)
            except Exception:
                pass


def select_and_bring_up_network(network_interface="auto", net_dir="/sys/class/net", carrier_wait_s=0):
    """
    Selects and configures the active network interface ('auto', 'wifi', or 'ethernet'):
      - 'ethernet': uses wired LAN and keeps Wi-Fi radio down.
      - 'wifi': stops lowpower.timer and brings up Wi-Fi.
      - 'auto': prefers wired Ethernet when carrier/link is up (disabling Wi-Fi to save
        power); otherwise falls back to Wi-Fi.
    Returns 'ethernet' or 'wifi'.
    """
    mode_sel = str(network_interface or "auto").strip().lower()
    if mode_sel not in ("auto", "wifi", "ethernet"):
        print(f"[NET] Unknown network_interface '{network_interface}' -- defaulting to 'auto'")
        mode_sel = "auto"

    if mode_sel == "ethernet":
        print("[NET] network_interface=ethernet -- keeping Wi-Fi radio down and using wired LAN")
        set_wifi_radio(False)
        wired = has_wired_ethernet_link(net_dir=net_dir)
        if not wired and os.path.isdir(net_dir):
            for iface in sorted(os.listdir(net_dir)):
                if _is_wired_ethernet_iface(iface):
                    try:
                        subprocess.run(["ip", "link", "set", iface, "up"], check=False, capture_output=True, timeout=10)
                    except Exception:
                        pass
            if carrier_wait_s > 0:
                deadline = time.time() + float(carrier_wait_s)
                while time.time() < deadline:
                    wired = has_wired_ethernet_link(net_dir=net_dir)
                    if wired:
                        break
                    time.sleep(0.5)
        if wired:
            print(f"[NET] Wired Ethernet carrier active on {wired}")
        else:
            print("[NET] Warning: network_interface=ethernet selected, but no wired carrier detected yet")
        return "ethernet"

    if mode_sel == "wifi":
        print("[NET] network_interface=wifi -- enabling Wi-Fi")
        set_wifi_radio(True)
        return "wifi"

    # mode_sel == "auto"
    wired = has_wired_ethernet_link(net_dir=net_dir)
    if not wired and carrier_wait_s > 0 and os.path.isdir(net_dir):
        has_wired_nic = any(_is_wired_ethernet_iface(i) for i in os.listdir(net_dir))
        if has_wired_nic:
            deadline = time.time() + float(carrier_wait_s)
            while time.time() < deadline:
                wired = has_wired_ethernet_link(net_dir=net_dir)
                if wired:
                    break
                time.sleep(0.5)

    if wired:
        print(f"[NET] Auto-selected wired Ethernet ({wired}) -- disabling Wi-Fi radio to save power")
        set_wifi_radio(False)
        return "ethernet"

    print("[NET] Auto-selected Wi-Fi (no wired Ethernet carrier detected)")
    set_wifi_radio(True)
    return "wifi"


def wait_for_network_connectivity(timeout_s=90, poll_interval_s=2.0):
    """
    Waits up to timeout_s seconds for network connectivity (default route + TCP/ICMP reachability).
    Returns True if connectivity is established, False on timeout.
    """
    deadline = time.time() + float(timeout_s)
    attempt = 0
    while True:
        attempt += 1
        route_ok = False
        try:
            r = subprocess.run(["ip", "route", "show", "default"], capture_output=True, text=True, timeout=5)
            route_ok = (r.returncode == 0 and bool((r.stdout or "").strip()))
        except Exception:
            route_ok = True  # allow socket/ping check if `ip` binary is absent in test env

        if route_ok:
            for host, port in (("1.1.1.1", 53), ("8.8.8.8", 53)):
                try:
                    with socket.create_connection((host, port), timeout=2):
                        print(f"[NET] Connectivity verified via TCP {host}:{port} (attempt {attempt}).")
                        return True
                except OSError:
                    pass
            try:
                p = subprocess.run(["ping", "-c", "1", "-W", "2", "1.1.1.1"], capture_output=True, text=True, timeout=5)
                if p.returncode == 0:
                    print(f"[NET] Connectivity verified via ICMP 1.1.1.1 (attempt {attempt}).")
                    return True
            except Exception:
                pass

        if time.time() >= deadline:
            break
        time.sleep(min(float(poll_interval_s), max(0.1, deadline - time.time())))

    print(f"[NET] WARNING: Network connectivity not verified within {timeout_s}s.")
    return False


def configure_wifi_for_mode(mode, enable_wifi=False, network_interface="auto", defer_wifi_block=False):
    """
    Enable wifi for modes that need it, disable for everything else.
    Uses existing MothPower scripts.
    If enable_wifi is True (configured via CSV), wifi is kept on unless network_interface == 'ethernet'.
    If defer_wifi_block is True (e.g. SYNC boot candidate), avoid blocking Wi-Fi before SYNC selects the interface.
    """
    MOTHPOWER = "/home/pi/Desktop/Mothbox/scripts/MothPower"
    wifi_modes = {"DEBUG", "PARTY", "HI_POW"}
    iface_pref = str(network_interface or "auto").strip().lower()

    if mode in wifi_modes or enable_wifi:
        if iface_pref == "ethernet" and mode not in {"DEBUG", "PARTY"}:
            print(f"Mode is {mode} (network_interface=ethernet) -- keeping wifi disabled")
            subprocess.run(["bash", f"{MOTHPOWER}/lowpower.sh"], check=False)
        else:
            print(f"Mode is {mode} (enable_wifi={enable_wifi}) -- enabling wifi")
            _heal_ap = globals().get("heal_accesspopup_profile")
            if callable(_heal_ap):
                _heal_ap()
            subprocess.run(["bash", f"{MOTHPOWER}/stop_lowpower.sh"], check=False)
            subprocess.run(["bash", f"{MOTHPOWER}/powerup_wifi.sh"], check=False)
            subprocess.run(["nmcli", "radio", "wifi", "on"], check=False)
    elif defer_wifi_block:
        print(f"Mode is {mode} (SYNC candidate) -- deferring network configuration to SYNC mode")
    else:
        print(f"Mode is {mode} -- disabling wifi")
        subprocess.run(["bash", f"{MOTHPOWER}/lowpower.sh"], check=False)

def get_pi_ram_mb():
    """Returns total RAM in MB by reading /proc/meminfo, or None on failure."""
    try:
        with open("/proc/meminfo", "r") as f:
            for line in f:
                if line.startswith("MemTotal"):
                    kb = int(line.split()[1])
                    return kb // 1024
    except Exception:
        pass
    return None


def get_os_codename():
    """
    Returns the Debian/Raspbian OS codename (e.g. 'bookworm', 'bullseye')
    by reading /etc/os-release, or 'unknown' on failure.
    """
    try:
        with open("/etc/os-release", "r") as f:
            for line in f:
                if line.startswith("VERSION_CODENAME="):
                    return line.split("=", 1)[1].strip().strip('"').lower()
    except Exception:
        pass
    return "unknown"


def _uptime_s():
    """Seconds since boot -- the number that makes a boot-time race obvious in the log."""
    try:
        with open("/proc/uptime") as f:
            return float(f.read().split()[0])
    except Exception:
        return -1.0


def _kernel_camera_log():
    """Last few kernel lines about the camera sensor, to tell 'not ready' from 'probe failed'."""
    try:
        r = subprocess.run(["dmesg"], capture_output=True, text=True, timeout=10)
        lines = [l for l in (r.stdout or "").splitlines()
                 if "ov64a40" in l or "imx" in l.lower() or "cfe" in l.lower()]
        return lines[-6:]
    except Exception:
        return []


def gps_devices_attached(timeout_s=2.0):
    """
    Ask gpsd how many devices it actually has, so a box with no GPS (nearly all
    of them) does not spend 10 s every boot waiting for one. Asking gpsd is the
    authoritative check: looking for /dev/ttyAMA0 and friends false-positives on
    any Pi, GPS or not.

    Returns the device count, or -1 if gpsd could not be reached at all.
    """
    import socket, json
    try:
        with socket.create_connection(("127.0.0.1", 2947), timeout=timeout_s) as sk:
            sk.settimeout(timeout_s)
            sk.sendall(b'?DEVICES;\n')
            deadline = time.time() + timeout_s
            buf = ""
            while time.time() < deadline:
                try:
                    chunk = sk.recv(4096).decode("utf-8", "replace")
                except Exception:
                    break
                if not chunk:
                    break
                buf += chunk
                for line in buf.splitlines():
                    line = line.strip()
                    if not line.startswith("{"):
                        continue
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        continue
                    if msg.get("class") == "DEVICES":
                        return len(msg.get("devices", []))
            return 0
    except Exception:
        return -1


_SENSOR_DRIVER = re.compile(r"/(ov\d+\w*|imx\d+\w*|ar\d{4}\w*|arducam[\w-]*)$", re.I)


def _camera_sensor_bound():
    """
    Ask the KERNEL whether a camera sensor has bound to its driver, rather than
    inferring it from how long boot has taken.
      True  -- a sensor is bound: the camera is present and probed
      False -- a sensor driver exists but nothing is bound: still probing, or probe failed
      None  -- no sensor driver in sysfs; cannot tell, so just try the camera
    """
    try:
        seen_driver = False
        for d in glob.glob("/sys/bus/i2c/drivers/*"):
            if not _SENSOR_DRIVER.search(d):
                continue
            seen_driver = True
            for e in os.listdir(d):
                if re.fullmatch(r"\d+-[0-9a-f]{4}", e):
                    return True
        return False if seen_driver else None
    except Exception:
        return None


def _camera_probe_failed():
    """True if the kernel already tried and failed to probe the sensor (bad cable)."""
    return any(("probe with driver" in l and "failed" in l) or "Failed to read chip id" in l
               for l in _kernel_camera_log())


def check_camera(total_wait_s=40, retry_every_s=5):
    """
    Check that a camera is connected and can actually stream, RETRYING until
    total_wait_s before giving up.

    The retry is the whole point. This runs as little as ~15 s into boot, and
    the sensor's I2C probe on the CSI bus is not always finished by then --
    libcamera then correctly reports "no cameras available" because at that
    instant there are none. A single shot at that moment produced a false
    "camera missing" warning (8 blinks) on a perfectly good box, while the
    same command run by hand a minute later always worked (Sept 2026).

    Streaming for 500 ms rather than just listing cameras is also deliberate:
    a ribbon unplugged AFTER boot still appears in the list, because the
    overlay registered the sensor at boot, and only fails when streaming
    starts with 'Remote I/O error'.

    On final failure the kernel's own view is printed, which distinguishes a
    probe that never happened from one that failed with -121 (bad cable).

    Returns True if a camera is detected, False otherwise.
    """
    tool = next((t for t in ("rpicam-hello", "libcamera-hello") if shutil.which(t)), None)
    if tool is None:
        print("[WARN] Neither rpicam-hello nor libcamera-hello found -- cannot verify camera.")
        return False

    deadline = time.time() + total_wait_s
    attempt = 0
    last = ""
    while True:
        attempt += 1

        # Ask the kernel before spending any time waiting. This turns the two
        # common cases into instant answers and leaves only the genuinely
        # ambiguous one -- driver loaded, sensor not bound yet -- to the retry.
        bound = _camera_sensor_bound()
        if bound is False and _camera_probe_failed():
            print(f"[WARN] Kernel reports the camera sensor probe FAILED "
                  f"({_uptime_s():.0f}s into boot) -- waiting will not help. "
                  f"Check the ribbon cable seating and orientation.")
            for l in _kernel_camera_log():
                print(f"       kernel: {l[-160:]}")
            return False
        if bound is False:
            if time.time() >= deadline:
                break
            print(f"[-]    Sensor not bound yet at {_uptime_s():.0f}s into boot "
                  f"(attempt {attempt}) -- driver still probing; retrying in {retry_every_s}s...")
            time.sleep(retry_every_s)
            continue

        try:
            r = subprocess.run([tool, "-n", "-t", "500"], capture_output=True, text=True, timeout=25)
            last = (r.stdout + r.stderr).strip()
            low = last.lower()
            # A camera that is BUSY is a camera that is PRESENT. If TakePhoto
            # (or anything else) holds it at this instant, the test fails for a
            # reason that has nothing to do with the cable. Reporting that as
            # "disconnected" is the false positive that cost whole sessions.
            if any(k in low for k in ("device or resource busy", "__init__ sequence did not complete",
                                      "failed to acquire camera", "camera in use", "resource temporarily unavailable")):
                print(f"[OK]   Camera is present but busy ({tool}) -- counting that as connected.")
                return True
            if r.returncode == 0 and "no cameras available" not in low:
                print(f"[OK]   Camera detected via {tool} "
                      f"(attempt {attempt}, {_uptime_s():.0f}s into boot).")
                return True
        except subprocess.TimeoutExpired:
            last = f"{tool} timed out after 25s"
        except Exception as e:
            last = f"{e.__class__.__name__}: {e}"

        if time.time() >= deadline:
            break
        print(f"[-]    No camera yet at {_uptime_s():.0f}s into boot (attempt {attempt}) -- "
              f"the driver may still be probing; retrying in {retry_every_s}s...")
        time.sleep(retry_every_s)

    print(f"[WARN] {tool}: no camera after {attempt} attempt(s) over {total_wait_s}s "
          f"({_uptime_s():.0f}s into boot).")
    print(f"       Last output: {last[:200]}")
    for l in _kernel_camera_log():
        print(f"       kernel: {l[-160:]}")
    return False


def determinePiModel():

    # Check Raspberry Pi model using CPU info
    cpuinfo = open("/proc/cpuinfo", "r")
    model  = None
    serial = None
    themodel = None

    for line in cpuinfo:
        if line.startswith("Model"):
            model = line.split(":")[1].strip()
        if line.startswith("Serial"):
            serial = line.split(":")[1].strip()
    cpuinfo.close()

    ram_mb   = get_pi_ram_mb()
    os_name  = get_os_codename()

    ram_str    = f"{ram_mb} MB RAM" if ram_mb is not None else "unknown RAM"
    serial_str = serial if serial else "unknown serial"

    # Execute function based on model
    if model:
        print(f"Model:  {model}")
        print(f"RAM:    {ram_str}")
        print(f"Serial: {serial_str}")
        print(f"OS:     {os_name}")
        if "Pi 4" in model:
            themodel = 4
        elif "Pi 5" in model:
            themodel = 5
        else:
            print("Unknown Raspberry Pi model detected. Going to treat as model 5")
            themodel = 5
    else:
        print("Error: Could not read Raspberry Pi model information.")
        print(f"RAM:    {ram_str}")
        print(f"Serial: {serial_str}")
        print(f"OS:     {os_name}")
        themodel = 5
    return themodel


def read_csv_into_lists(filename, encoding="utf-8"):
    """
    Reads a CSV file with headers into separate lists for each column, handling diacritical marks.

    Args:
        filename: The path to the CSV file.
        encoding: The character encoding of the CSV file (default: 'utf-8').

    Returns:
        A dictionary where keys are column names (strings) and values are lists of data (strings).
    """
    data = {}
    with open(filename, "r", newline="", encoding=encoding) as csvfile:
        reader = csv.reader(csvfile)
        # Read header row
        headers = next(reader)
        # Initialize empty lists for each column
        for header in headers:
            data[header] = []
        # Read data rows and populate corresponding lists by column index
        for row in reader:
            for i, value in enumerate(row):
                if value:  # Only append non-empty values
                    data[headers[i]].append(value)
    return data


def get_serial_number():
    """
    This function retrieves the Raspberry Pi's serial number from the CPU info file.
    """
    try:
        with open("/proc/cpuinfo", "r") as cpuinfo:
            for line in cpuinfo:
                if line.startswith("Serial"):
                    return line.split(":")[1].strip()
    except (IOError, IndexError):
        return None


def word_to_seed(word, encoding="utf-8"):
    """Converts a serial number string to a stable unique seed for numpy."""
    import hashlib
    hash_bytes = hashlib.md5(word.encode(encoding)).digest()
    # Convert first 4 bytes of hash to an integer within numpy's valid seed range
    seed = int.from_bytes(hash_bytes[:4], byteorder='big') % (2**32)
    return seed

def word_to_seed_old(word, encoding="utf-8"):
    """Converts a word to a number suitable for np.random.seed using encoding, sum, and modulo.
    Args:
        word: The string to be converted.
        encoding: The character encoding of the word (default: 'utf-8').

    Returns:
        An integer seed value within the valid range for np.random.seed.
    """
    encoded_word = word.encode(encoding)
    seed = sum(encoded_word) # this can lead to same numbers if the digits in the  serial number are the same
    max_seed_value = 2**32 - 1
    return seed


def set_timings(mins, hours, weekdays, runtimes):
    atomic_update_kv(os.path.join(CONTROL_ROOT, "minutes.txt"), "minutes", mins)
    atomic_update_kv(os.path.join(CONTROL_ROOT, "hours.txt"),   "hours",   hours)
    atomic_update_kv(os.path.join(CONTROL_ROOT, "weekdays.txt"),"weekdays",weekdays)
    atomic_update_kv(os.path.join(CONTROL_ROOT, "runtime.txt"), "runtime", runtimes)

def generate_unique_name(serial, lang):
    """
    Generates a unique name based on the Raspberry Pi's serial number.
    Args:
        serial: The Raspberry Pi's serial number as a string.

    Returns:
        A string containing a random word and a suffix based on the serial number.
    """
    # Use the serial number to create a unique seed for the random word generation.
    word_seed = word_to_seed(serial)
    np.random.seed(word_seed)
    # Create two word phrases
    if lang == 0:  # English
        extra = adjectives + colors + verbs
        random_extra = str(np.random.choice(extra, 1)[0]).lower()
        random_animal = str(np.random.choice(animals, 1)[0]).capitalize()
        finalCombo = random_extra + random_animal
    elif lang == 1:  # Spanish
        extra = adjectivos + colores + verbos + sustantivos
        random_extra = np.random.choice(extra, 1)[0]
        random_animal = np.random.choice(animales, 1)[0]
        finalCombo = (
            str(random_animal).lower() + str(random_extra).capitalize()
        )  # generally putting a noun before descriptor in spanish
    elif lang == 3:  # Spanglish
        extra = (
            adjectivos
            + colores
            + verbos
            + sustantivos
            + adjectives
            + verbs
            + adjectivos
            + colores
            + verbos
            + sustantivos
        )
        dosanimales = animals + animales
        random_extra = np.random.choice(extra, 1)[0]
        random_animal = np.random.choice(dosanimales, 1)[0]
        finalCombo = str(random_extra).lower() + str(random_animal).capitalize()
    return finalCombo


def find_file(path, filename, depth=1):
    """
    Recursively searches for a file within a directory and its subdirectories
    up to a specified depth.
    Args:
        path: The path to start searching from.
        filename: The name of the file to find.
        depth: The maximum depth of subdirectories to search (default 1).

    Returns:
        The full path to the file if found, otherwise None.
    """
    for root, dirs, files in os.walk(path):
        if (
            filename in files
            and len(root.split(os.sep)) - len(path.split(os.sep)) <= depth
        ):
            return os.path.join(root, filename)
        if depth > 1:
            # Prune directories beyond the specified depth
            dirs[:] = [
                d
                for d in dirs
                if len(os.path.join(root, d).split(os.sep)) - len(path.split(os.sep))
                <= depth
            ]
    return None

SETTING_DEFAULTS = {
    "runtime":      0,
    "photo_interval": 1,
    "capture_mode": "timelapse",
    "burst_count":  8,
    "burst_interval_s": 6.0,
    "backup_interval": 5,
    "hardware": "auto",
    "utc_off":      0,
    "ssid":         None,
    "wifipass":     None,
    "manualTime":   "1986-04-06 11:11:11",
    "autoSystemTime": "true",
    "timezone":     "Africa/Timbuktu",
    "autoname":     "true",
    "name":         "ErrorName",
    "onlyflash":    0,
    "bat_voltage":  1.0,
    "bat_Wh":       10.0,
    "bat_80perVolts": 2.0,
    "bat_20perVolts": 1.0,
    "epaper_mode":  "sparse",
    "enable_gps":   False,
    "enable_wifi":  False,
    "sync_enabled": False,
    "sync_hour":    12,
    "sync_runtime": 90,
    "network_interface": "auto",
    "rclone_remote": "gdrive:Mothbox",
    "local_retention_days": 5,
    "disk_prune_threshold_pct": 80,
    "notify_url":   "",
    "deploy_start_date": "",
    "deploy_end_date":   "",
}

def load_settings_for_wakeup(filepath=None):
    """
    Safely loads settings needed to calculate the next wakeup alarm.
    Falls back to SETTING_DEFAULTS if the CSV is missing or corrupt.
    Never returns None.
    """
    if filepath is None:
        filepath = globals().get("usersettingsFpath", "/boot/firmware/mothbox_custom/mothbox_settings.csv")
    settings = load_settings(filepath)

    if settings is None:
        print("[!] WARNING: Could not load settings for wakeup -- using defaults")
        settings = dict(SETTING_DEFAULTS)

    settings.pop("runtime", None)  # runtime not needed for wakeup scheduling
    settings.pop("utc_off", None)  # comes from controls, not CSV

    # Normalize semicolons to commas
    for key, value in settings.items():
        if isinstance(value, str) and ";" in value:
            settings[key] = value.replace(";", ",")

    return settings

def _open_csv_robust(filename):
    """
    Opens a CSV file that may have been saved by Excel.
    Handles:
      - UTF-8 BOM  (utf-8-sig strips the BOM automatically)
      - Windows CRLF line endings  (universal newlines via newline='')
      - Latin-1 / cp1252 fallback  (Excel 'Save as CSV' on Windows)
    Returns an open file object; caller is responsible for closing it.
    """
    for encoding in ("utf-8-sig", "utf-8", "latin-1", "cp1252"):
        try:
            f = open(filename, newline="", encoding=encoding)
            f.read(512)        # probe — will raise on bad encoding
            f.seek(0)
            return f, encoding
        except (UnicodeDecodeError, LookupError):
            try:
                f.close()
            except Exception:
                pass
    # Last-ditch: ignore undecodable bytes
    f = open(filename, newline="", encoding="utf-8", errors="replace")
    return f, "utf-8-replace"


def load_settings(filename):
    result = dict(SETTING_DEFAULTS)
    newwifidetected = False

    try:
        f, enc = _open_csv_robust(filename)
        print(f"[i] Reading settings with encoding: {enc}")
    except FileNotFoundError:
        print(f"Error: CSV file not found: {filename}")
        return None

    try:
        reader = csv.DictReader(f)

        # Excel sometimes renames / reformats the header row.
        # Normalise header names: strip whitespace + BOM residue, lowercase.
        if reader.fieldnames:
            reader.fieldnames = [
                h.strip().lstrip("\ufeff").upper()
                for h in reader.fieldnames
            ]

        # Require at minimum a SETTING and VALUE column
        if not reader.fieldnames or \
           "SETTING" not in reader.fieldnames or \
           "VALUE" not in reader.fieldnames:
            print(f"[!] CSV header malformed (got {reader.fieldnames}) -- returning None")
            return None

        for row in reader:
            # Skip completely blank rows (Excel often appends these)
            if not any(v and v.strip() for v in row.values()):
                continue

            raw_setting = row.get("SETTING", "") or ""
            raw_value   = row.get("VALUE",   "") or ""

            setting = raw_setting.strip().lstrip("\ufeff")
            value   = raw_value.strip()

            if not setting:
                continue   # empty setting name → skip silently

            try:
                if setting in ("day", "weekday", "hour", "minute",
                               "minutes_period", "second"):
                    result[setting] = value
                    print(setting + value)
                elif setting == "runtime":
                    result["runtime"] = int(value)
                elif setting in ("ssid", "wifissid"):
                    result["ssid"] = value
                    newwifidetected = True
                elif setting in ("wifipass", "wifipassword"):
                    result["wifipass"] = value
                    newwifidetected = True
                elif setting == "manualTime":
                    result["manualTime"] = value
                elif setting == "autoSystemTime":
                    result["autoSystemTime"] = value.strip().lower()
                elif setting == "timezone":
                    result["timezone"] = value
                elif setting == "autoname":
                    result["autoname"] = value.strip().lower()
                elif setting == "name":
                    result["name"] = value
                elif setting == "onlyflash":
                    result["onlyflash"] = int(value)
                elif setting == "bat_voltage":
                    result["bat_voltage"] = float(value)
                elif setting == "bat_Wh":
                    result["bat_Wh"] = float(value)
                elif setting == "bat_80perVolts":
                    result["bat_80perVolts"] = float(value)
                elif setting == "bat_20perVolts":
                    result["bat_20perVolts"] = float(value)
                elif setting == "photo_interval":
                    result["photo_interval"] = int(value)
                elif setting == "capture_mode":
                    cm = value.strip().lower()
                    if cm in ("burst", "timelapse"):
                        result["capture_mode"] = cm
                    else:
                        print(f"WARNING: Unknown capture_mode '{value}', defaulting to timelapse")
                        result["capture_mode"] = "timelapse"
                elif setting == "burst_count":
                    try:
                        bc = int(value)
                        result["burst_count"] = max(1, min(60, bc))
                    except ValueError:
                        result["burst_count"] = 8
                elif setting == "burst_interval_s":
                    try:
                        bi_s = float(value)
                        result["burst_interval_s"] = max(0.5, min(60.0, bi_s))
                    except ValueError:
                        result["burst_interval_s"] = 6.0
                elif setting == "backup_interval":
                    # Consumed by Backup_Files.py directly from the CSV; parsed
                    # here only so it is recognised (no "Unknown setting" nag)
                    # and validated in the boot log. Valid 0-999 (0=disabled/SD-only), default 5.
                    bi = int(value)
                    if not 0 <= bi <= 999:
                        print(f"WARNING: backup_interval={bi} outside 0-999, using 5")
                        bi = 5
                    result["backup_interval"] = bi
                elif setting == "hardware":
                    # auto | pro | diy -- read directly by mothbox_hw.py; parsed
                    # here only so it is recognised and shown in the boot log.
                    result["hardware"] = value.strip().lower()
                elif setting in ("epaper_mode", "enable_epaper"):
                    # always | sparse | never (or 1 | 2 | 0)
                    result["epaper_mode"] = value.strip().lower()
                elif setting == "enable_gps":
                    result["enable_gps"] = value.strip().lower() in ("true", "1", "yes")
                elif setting in ("enable_wifi", "wifi_enabled"):
                    result["enable_wifi"] = value.strip().lower() in ("true", "1", "yes")
                elif setting == "sync_enabled":
                    result["sync_enabled"] = value.strip().lower() in ("true", "1", "yes")
                elif setting == "sync_hour":
                    raw_sh = str(value).strip()
                    if ";" in raw_sh or "," in raw_sh:
                        tokens = [t.strip() for t in raw_sh.replace(";", ",").split(",") if t.strip()]
                        parsed_hours = [int(t) for t in tokens]
                        if parsed_hours and all(0 <= h <= 23 for h in parsed_hours):
                            result["sync_hour"] = ";".join(str(h) for h in parsed_hours)
                        else:
                            print(f"WARNING: sync_hour={raw_sh} outside 0-23, using 12")
                            result["sync_hour"] = 12
                    else:
                        sh = int(raw_sh)
                        if 0 <= sh <= 23:
                            result["sync_hour"] = sh
                        else:
                            print(f"WARNING: sync_hour={sh} outside 0-23, using 12")
                            result["sync_hour"] = 12
                elif setting == "sync_runtime":
                    sr = int(value)
                    if 1 <= sr <= 360:
                        result["sync_runtime"] = sr
                    else:
                        print(f"WARNING: sync_runtime={sr} outside 1-360, using 90")
                        result["sync_runtime"] = 90
                elif setting == "network_interface":
                    ni = value.strip().lower()
                    if ni in ("auto", "wifi", "ethernet"):
                        result["network_interface"] = ni
                    else:
                        print(f"WARNING: Unknown network_interface '{value}', using auto")
                        result["network_interface"] = "auto"
                elif setting == "rclone_remote":
                    rr = value.strip()
                    result["rclone_remote"] = rr if rr else "gdrive:Mothbox"
                elif setting == "local_retention_days":
                    lrd = int(value)
                    if lrd >= 0:
                        result["local_retention_days"] = lrd
                    else:
                        print(f"WARNING: local_retention_days={lrd} < 0, using 5")
                        result["local_retention_days"] = 5
                elif setting == "disk_prune_threshold_pct":
                    pct = float(value)
                    if 1 <= pct <= 100:
                        result["disk_prune_threshold_pct"] = int(pct) if pct.is_integer() else pct
                    else:
                        print(f"WARNING: disk_prune_threshold_pct={pct} outside 1-100, using 80")
                        result["disk_prune_threshold_pct"] = 80
                elif setting == "notify_url":
                    result["notify_url"] = value.strip()
                elif setting in ("deploy_start_date", "deploy_end_date"):
                    ds = value.strip()
                    if not ds:
                        result[setting] = ""
                    else:
                        try:
                            datetime.date.fromisoformat(ds)
                            result[setting] = ds
                        except ValueError:
                            print(f"WARNING: Invalid {setting} '{value}' (expected YYYY-MM-DD), ignoring")
                            result[setting] = ""
                else:
                    print(f"Warning: Unknown setting: {setting}. Ignoring.")
            except (ValueError, TypeError):
                print(f"WARNING: Could not parse '{setting}' value '{value}', "
                      f"using default {result.get(setting, 'N/A')}")

    except Exception as e:
        print(f"[!] Unexpected error reading settings CSV: {e}")
        return None
    finally:
        f.close()

    result["newwifidetected"] = newwifidetected
    return result


def run_cmd(cmd):
    """Run a shell command safely"""
    subprocess.run(cmd, shell=True, check=False)


def atomic_write(path, content):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)

def atomic_update_kv(path, key, value):
    os.makedirs(os.path.dirname(path), exist_ok=True)

    lines = []
    if os.path.exists(path):
        with open(path, "r") as f:
            for line in f:
                if "=" in line:
                    lines.append(line)

    found = False
    for i, line in enumerate(lines):
        if line.startswith(key + "="):
            lines[i] = f"{key}={value}\n"
            found = True

    if not found:
        lines.append(f"{key}={value}\n")

    atomic_write(path, "".join(lines))

def get_control_values(filename):
    """
    Safely reads key=value pairs from a control file.
    Returns {} if file does not exist or is unreadable.
    Ignores malformed lines.
    Never raises on read failure.
    """

    control_values = {}

    filename = str(_resolve_read(filename))
    if not os.path.exists(filename):
        return control_values

    try:
        with open(filename, "r") as file:
            for line in file:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" not in line:
                    continue

                key, value = line.split("=", 1)
                control_values[key.strip()] = value.strip()

    except Exception as e:
        print(f"[!] Warning: Failed reading {filename}: {e}")

    return control_values


def check_media_health(mounts_file="/proc/mounts"):
    """
    Checks the health of SD card and external USB media on startup.
    Conditions checked:
      1. SD card filesystem mounted read-only (ro) -> attempts self-healing remount rw
      2. External USB drive missing
      3. External USB mounted read-only (ro) -> attempts self-healing remount rw
      4. Low external USB storage (< 1.0 GB)
      5. Low internal SD cushion (< 8.0 GB)
      6. Orphaned .REC corruption files on external storage -> purges/quarantines them

    If an issue is found:
      - Writes issue description to CONTROL_ROOT / "media_warning.txt"
      - Triggers one-time self-recovery reboot if an unrecoverable ro mount is detected
      - Returns warning string (or None if all is well)
    """
    warning = None
    media_warning_file = os.path.join(CONTROL_ROOT, "media_warning.txt")
    reboot_file = os.path.join(CONTROL_ROOT, "media_reboot_attempted.txt")

    # 1. Check rootfs '/' mount options
    root_ro = False
    try:
        with open(mounts_file, "r") as f:
            for line in f:
                parts = line.strip().split()
                if len(parts) >= 4 and parts[1] == "/":
                    opts = parts[3].split(",")
                    if "ro" in opts:
                        root_ro = True
                    break
    except Exception as e:
        log_warn(f"Could not inspect /proc/mounts: {e}")

    if root_ro:
        log_warn("[MEDIA] SD card rootfs '/' is mounted READ-ONLY! Attempting self-healing remount rw...")
        res = subprocess.run(["sudo", "mount", "-o", "remount,rw", "/"], capture_output=True, text=True)
        if res.returncode == 0:
            log_ok("[MEDIA] Successfully remounted rootfs rw.")
            root_ro = False
        else:
            log_warn(f"[MEDIA] Rootfs remount rw failed: {res.stderr.strip()}")
            warning = "SD READ-ONLY"

    # 2. Check internal SD cushion (<8.0 GB)
    sd_low = False
    try:
        sd_usage = shutil.disk_usage("/")
        sd_free_gb = sd_usage.free / (1024**3)
        if sd_free_gb < 8.0:
            sd_low = True
            log_warn(f"[MEDIA] Internal SD cushion low: {sd_free_gb:.2f} GB free (< 8.0 GB safety cushion).")
    except Exception as e:
        log_warn(f"Could not check SD usage: {e}")

    # 3. Check external USB storage
    usb_found = False
    usb_ro = False
    usb_low_space = False
    largest_usb_path = None
    largest_usb_free = 0

    # Determine whether external USB backup is expected (backup_interval > 0)
    backup_enabled = True
    try:
        from Backup_Files import get_backup_interval
        backup_enabled = (get_backup_interval() > 0)
    except Exception:
        pass

    try:
        for part in psutil.disk_partitions(all=False):
            if (part.mountpoint.startswith("/media") or part.mountpoint.startswith("/mnt")) and "mmcblk" not in part.device:
                try:
                    usage = shutil.disk_usage(part.mountpoint)
                    if usage.total == 0:
                        continue  # skip 0GB ghost mount
                    usb_found = True
                    if usage.free > largest_usb_free:
                        largest_usb_free = usage.free
                        largest_usb_path = part.mountpoint

                    # Check read-only option
                    opts = part.opts.split(",")
                    if "ro" in opts:
                        log_warn(f"[MEDIA] USB drive {part.mountpoint} is mounted READ-ONLY! Attempting self-healing remount rw...")
                        rem = subprocess.run(["sudo", "mount", "-o", "remount,rw", part.mountpoint], capture_output=True, text=True)
                        if rem.returncode == 0:
                            log_ok(f"[MEDIA] Successfully remounted USB {part.mountpoint} rw.")
                        else:
                            log_warn(f"[MEDIA] USB remount rw failed: {rem.stderr.strip()}")
                            usb_ro = True
                except Exception as pe:
                    log_warn(f"Error checking partition {part.mountpoint}: {pe}")
    except Exception as e:
        log_warn(f"Error enumerating disk partitions: {e}")

    if usb_found and largest_usb_path:
        usb_free_gb = largest_usb_free / (1024**3)
        if usb_free_gb < 1.0:
            usb_low_space = True
            log_warn(f"[MEDIA] USB storage nearly full: {usb_free_gb:.2f} GB free (< 1.0 GB).")

        # Reclaim orphaned .REC files
        try:
            from Backup_Files import reclaim_orphaned_rec_files
            reclaim_orphaned_rec_files(Path(largest_usb_path))
        except (Exception, BaseException) as re_err:
            log_warn(f"Could not reclaim .REC files: {re_err}")

    # Prioritize primary warning message
    if root_ro:
        warning = "SD READ-ONLY"
    elif backup_enabled and not usb_found:
        warning = "NO USB DRIVE"
    elif usb_ro:
        warning = "USB READ-ONLY"
    elif usb_low_space:
        warning = "USB FULL"
    elif sd_low:
        warning = "SD CUSHION LOW"

    # Self-heal reboot handler:
    # If a filesystem is stuck in read-only mode, a single reboot allows fsck
    # to repair dirty journals. Guarded against reboot loops via a state file.
    if warning in ("SD READ-ONLY", "USB READ-ONLY"):
        reboot_tried = read_control("media_reboot_attempted", "0")
        if reboot_tried == "0":
            log_warn(f"[MEDIA] Unrecoverable {warning} condition detected. Attempting one-time self-recovery reboot to trigger fsck...")
            atomic_update_kv(reboot_file, "media_reboot_attempted", "1")
            time.sleep(2)
            os.system("sudo reboot")
            sys.exit(0)
    else:
        # If media is healthy or error is not read-only, clear any old reboot attempt flag
        if os.path.exists(reboot_file):
            try: os.remove(reboot_file)
            except Exception: pass

    if warning:
        log_section(f"MEDIA ALERT -- {warning}")
        log_warn(f"Active media warning: {warning}. Operator intervention may be required.")
        atomic_update_kv(media_warning_file, "media_warning", warning)
    else:
        log_ok("[MEDIA] All storage media healthy (SD cushion & USB verified).")
        if os.path.exists(media_warning_file):
            try: os.remove(media_warning_file)
            except Exception: pass

    return warning


def is_takephoto_active():
    """Returns True if TakePhoto.py is currently executing or holding its single-instance lock."""
    for lock_path in ["/run/mothbox_takephoto.lock", "/tmp/mothbox_takephoto.lock"]:
        if os.path.exists(lock_path):
            try:
                import fcntl
                with open(lock_path, "r") as f:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(f, fcntl.LOCK_UN)
            except (BlockingIOError, OSError):
                return True
            except Exception:
                pass
    return False


def schedule_shutdown(minutes):
    """Schedules the execution of shutdown after the specified delay in minutes."""
    if rpiModel == 4:
        "pi4 no longer suppored"
        schedule.every(minutes).minutes.do(run_shutdown_pi5)
    if rpiModel == 5:
        schedule.every(minutes).minutes.do(run_shutdown_pi5)

    try:
        last_voltage_check = time.time()
        while True:
            #control_values = get_control_values("/boot/firmware/mothbox_custom/system/controls.txt")
            shutdown_enabled = read_control("shutdown_enabled", "true").lower() == "true"
            if not shutdown_enabled:
                print("Shutdown scheduling stopped.")
                break

            # 1. Early shutdown request check (e.g. 10 capture aborts or critical battery)
            early_reason = read_control("early_shutdown_reason", "")
            if early_reason:
                log_section(f"EARLY SHUTDOWN -- Triggered ({early_reason})")
                log_warn(f"Early shutdown requested: {early_reason}. Halting Mothbox gracefully.")
                run_shutdown_pi5(early_reason=early_reason)
                break

            # 2. Periodic critical battery monitor (every 30s)
            now_time = time.time()
            if (now_time - last_voltage_check) >= 30:
                last_voltage_check = now_time
                if mothbox_hw is not None:
                    try:
                        # Skip if TakePhoto is active or flash is firing (dynamic strobe sag is not battery depletion)
                        if is_takephoto_active() or (hasattr(mothbox_hw, "flash_is_on") and mothbox_hw.flash_is_on()):
                            pass
                        else:
                            p = mothbox_hw.read_power()
                            v = float(p.get("voltage_v", -1))
                            if 0.0 < v < 10.5:
                                # Debounce: re-sample after 2.0s to confirm persistent resting voltage, not transient recovery
                                time.sleep(2.0)
                                if not is_takephoto_active() and not (hasattr(mothbox_hw, "flash_is_on") and mothbox_hw.flash_is_on()):
                                    p2 = mothbox_hw.read_power()
                                    v2 = float(p2.get("voltage_v", -1))
                                    if 0.0 < v2 < 10.5:
                                        reason = f"critical_battery_{v2:.2f}V"
                                        log_section(f"EARLY SHUTDOWN -- Critical Battery ({v2:.2f}V)")
                                        log_warn(f"Battery resting voltage {v2:.2f}V < 10.5V floor! Halting Mothbox gracefully to prevent PMIC brownout.")
                                        atomic_update_kv(os.path.join(CONTROL_ROOT, "early_shutdown_reason.txt"), "early_shutdown_reason", reason)
                                        run_shutdown_pi5(early_reason=reason)
                                        break
                    except Exception as e:
                        log_warn(f"Periodic battery check error: {e}")

            schedule.run_pending()
            time.sleep(1)
    except KeyboardInterrupt:
        print("Shutdown scheduling stopped.")


def should_abort_shutdown(cron_source, runtime_minutes, grace_minutes=1):
    """
    Checks whether the device is still inside a valid scheduled session window.

    This guards against the edge case where a slow SD card or a runtime that
    exceeds the gap between scheduled wakeups causes shutdown to fire slightly
    after the next slot's start time.  Without this check, calculate_next_event
    would skip that slot and the device would wake an hour (or more) late.

    Args:
        cron_source:     dict with 'minute', 'hour', 'weekday' keys (same format
                         as build_cron_expression expects).
        runtime_minutes: configured session length in minutes.
        grace_minutes:   minimum window past a slot's start time that is still
                         considered "in session" (default: 1 minute).  Catches
                         slow-SD-card delays even when runtime < slot gap.

    Returns:
        Remaining minutes (float) if shutdown should be postponed -- the caller
        should reschedule shutdown for that many minutes from now.
        None if it is safe to proceed with shutdown immediately.
    """
    now = datetime.datetime.now()

    minutes      = parse_int_list(cron_source.get("minute",  "0"))
    hours        = parse_int_list(cron_source.get("hour",    "20"))
    weekdays_raw = parse_int_list(cron_source.get("weekday", "1,2,3,4,5,6,7"))

    # Convert CSV weekday (1-7, 1=Monday) -> Python weekday (0-6, 0=Monday)
    weekdays = [(d - 1) % 7 for d in weekdays_raw]

    now_weekday = now.weekday()

    # Check today and yesterday to catch sessions that started before midnight
    for day_offset in (0, -1):
        day     = now.date() + datetime.timedelta(days=day_offset)
        weekday = (now_weekday + day_offset) % 7

        if weekday not in weekdays:
            continue

        for h in hours:
            for m in minutes:
                start = datetime.datetime.combine(day, datetime.time(hour=h, minute=m))
                # Use whichever is larger: the configured runtime, or the grace
                # floor.  This means a 1-minute slip on a 59-minute session is
                # caught, AND a runtime longer than the slot gap is also caught.
                effective_end = start + datetime.timedelta(
                    minutes=max(runtime_minutes, grace_minutes)
                )

                if start <= now < effective_end:
                    remaining = (effective_end - now).total_seconds() / 60.0
                    print(
                        f"[!]  Shutdown requested at {now.strftime('%H:%M:%S')} but "
                        f"session window {start.strftime('%H:%M')}-"
                        f"{effective_end.strftime('%H:%M')} is still active. "
                        f"Rescheduling shutdown in {remaining:.1f} min."
                    )
                    return remaining

    return None


# ---------------------------------------------------------------------------
# End-of-session final backup
# ---------------------------------------------------------------------------
FINAL_BACKUP_TIMEOUT_S    = 15 * 60  # hard cap: a wedged USB drive must not keep the box awake all night
TAKEPHOTO_DRAIN_TIMEOUT_S = 120      # longest we wait for an in-flight capture to finish


def wait_for_takephoto_to_finish(timeout_s=TAKEPHOTO_DRAIN_TIMEOUT_S):
    """
    The boot lock stops cron from launching any NEW TakePhoto.py, but one may
    already be mid-capture when shutdown fires (HDR stacks take a while).
    Backing up at that moment would copy a truncated JPEG to the USB drive and
    then move the original out of photos/. Poll until it exits.

    Returns True if no TakePhoto.py is running, False if we gave up waiting.
    """
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        # pgrep exit status: 0 = at least one match, 1 = none. pgrep never
        # matches itself.
        rc = subprocess.run(
            ["pgrep", "-f", "Mothbox/TakePhoto.py"],
            capture_output=True,
        ).returncode
        if rc != 0:
            return True
        time.sleep(2)
    return False


def final_backup_before_shutdown():
    """
    End-of-session safety net so the box powers down fully backed up.

    Why this exists: Backup_Files.py runs from cron but throttles itself to
    once per backup_interval minutes (default 5). run_shutdown_pi5() re-arms
    the boot lock as its very first action, which makes every later
    cron-launched Backup_Files.py exit immediately -- so any photo taken after
    the last throttled backup used to sit in photos/ until the NEXT session.

    Ordering:
      1. wait for an in-flight TakePhoto.py to finish  (partial-JPEG hazard)
      2. attract lights off                            (don't burn 12V while copying)
      3. Backup_Files.py --final                       (bypasses boot lock + throttle)

    Bounded by FINAL_BACKUP_TIMEOUT_S. The wake alarm has already been set by
    the time this runs, so the worst case is powering off with a partial copy
    on the USB drive -- which the next backup simply overwrites (copy2 with
    dirs_exist_ok), and the originals stay in photos/ because the move to
    photos_backedup/ only happens after a completed copy. Never raises.
    """
    log_section("SHUTDOWN -- Final Backup")

    # 1. Let an in-flight capture finish. Its flash/attract cycle needs the
    #    lights, so they stay on for (at most) TAKEPHOTO_DRAIN_TIMEOUT_S here.
    try:
        if wait_for_takephoto_to_finish():
            log_ok("No TakePhoto.py running -- photo capture has stopped.")
        else:
            log_warn(f"TakePhoto.py still running after {TAKEPHOTO_DRAIN_TIMEOUT_S}s "
                     f"-- proceeding with backup anyway.")
    except Exception as e:
        log_warn(f"Could not check for a running TakePhoto.py ({e}) -- continuing.")

    # 2. Lights OFF, unconditionally, before any copying starts. The attract
    #    lights are the main power drain, and a backup can take minutes. This
    #    is deliberately outside the backup try-block so nothing can skip it,
    #    and it retries once because a copy with the lights on is the one
    #    outcome we never want.
    lights_off = False
    for attempt in (1, 2):
        try:
            rc = subprocess.run(["python", "/home/pi/Desktop/Mothbox/Attract_Off.py"],
                                check=False, timeout=30).returncode
            if rc == 0:
                lights_off = True
                break
            log_warn(f"Attract_Off.py exited {rc} (attempt {attempt}/2).")
        except Exception as e:
            log_warn(f"Attract_Off.py failed (attempt {attempt}/2): {e}")
        time.sleep(1)
    if lights_off:
        log_ok("Attract lights off.")
    else:
        log_warn("Could not confirm attract lights are off -- backing up anyway; "
                 "power-off will cut them shortly.")

    # 3. The backup itself.
    try:
        from Backup_Files import get_backup_interval
        if get_backup_interval() == 0:
            log_info("USB backup disabled in settings (backup_interval=0 / SD-only mode). Skipping final backup.")
            return
    except Exception:
        pass

    try:
        log_info("Running final backup (bypassing interval throttle)...")
        t0 = time.time()
        result = subprocess.run(
            ["python3", "/home/pi/Desktop/Mothbox/Backup_Files.py", "--final"],
            capture_output=True, text=True, timeout=FINAL_BACKUP_TIMEOUT_S,
        )
        out = result.stdout.strip()
        if out:
            print(out)
        elapsed = time.time() - t0
        if result.returncode == 0:
            log_ok(f"Final backup complete in {elapsed:.0f}s.")
        else:
            detail = result.stderr.strip() or "see output above"
            log_warn(f"Final backup exited {result.returncode} after {elapsed:.0f}s -- {detail}. "
                     f"Unbacked photos stay in photos/ for the next session.")
    except subprocess.TimeoutExpired:
        log_warn(f"Final backup exceeded {FINAL_BACKUP_TIMEOUT_S}s and was killed. "
                 f"Unbacked photos stay in photos/; shutting down to protect the battery.")
    except Exception as e:
        log_warn(f"Final backup step failed: {e} -- continuing shutdown.")


def run_shutdown_pi5(early_reason=None):
    """
    Shut down the raspberry pi
    """
    if not early_reason:
        early_reason = read_control("early_shutdown_reason", "")

    # --- EEPROM safety guard: never power off with a staged flash pending ---
    # If eeprom_safe staged a bootloader update earlier this boot (or a prior
    # boot) and it hasn't been applied/verified yet, a halt here could
    # interrupt the SPI flash mid-write and corrupt the bootloader. Reboot
    # cleanly instead so recovery.bin can apply it on stable power.
    if should_reboot_before_poweroff():
        print("[!] EEPROM flash still pending -- rebooting to apply instead of powering off.")
        reboot_to_apply()
        return
    # --- End EEPROM guard ---

    # --- Guard: don't power off while the first-boot filesystem resize may
    # still be in flight. A fresh, shrunk image's root filesystem is much
    # smaller than the physical SD card until this completes; cutting power
    # mid-resize can corrupt the root filesystem. This does NOT delay the
    # wake-alarm write below -- that already happens before power-off and
    # only depends on clock/timezone/RTC, so scheduled wakeups stay on time
    # regardless of resize status.
    #
    # We update the ePaper display with a "please wait" message BEFORE
    # blocking -- otherwise the wait is silent on-screen (nothing gets drawn
    # until UpdateDisplay.py normally runs later, by which point the resize
    # has already finished). Since e-ink holds its image with zero power,
    # this message will sit on the display for the whole wait. ---
    if filesystem_needs_expansion():
        log_warn("Filesystem not yet expanded -- updating ePaper display with a "
                 "'please wait' message before blocking on the resize.")
        run_helper("/home/pi/Desktop/Mothbox/UpdateDisplay.py", "UpdateDisplay error")
    wait_for_firstboot_settle(log=log_warn)
    # --- End first-boot guard ---

    # create lock
    try:
        with open(BOOT_LOCK, "w") as f:
            f.write("booting\n")
    except (PermissionError, OSError):
        pass

    #-------------------#

    # --- Guard: don't shut down if we're still inside a scheduled session window ---
    # Bypassed if this is an intentional early shutdown (e.g. storage full or critical battery)
    # or when shutting down from SYNC mode.
    current_mode = read_control("mode", "ACTIVE")
    if not early_reason and current_mode != "SYNC":
        cron_source = switch_schedule if use_switch_schedule else load_settings_for_wakeup()
        current_runtime = int(read_control("runtime", runtime))
        remaining_minutes = should_abort_shutdown(cron_source, current_runtime)
        if remaining_minutes is not None:
            print(f"Shutdown aborted -- rescheduling in {remaining_minutes:.1f} min.")
            # Clear the old fired job and schedule a new one for the remaining window.
            # This ensures the device shuts down at the true end of the session rather
            # than running forever.
            schedule.clear()
            schedule.every(remaining_minutes).minutes.do(run_shutdown_pi5)
            # Release the boot lock so TakePhoto.py can continue capturing
            if os.path.exists(BOOT_LOCK):
                try:
                    os.remove(BOOT_LOCK)
                except OSError:
                    pass
            return
    elif current_mode == "SYNC" and not early_reason:
        log_info("Mode is SYNC -- session window abort guard bypassed.")
    else:
        log_info(f"Early shutdown active ({early_reason}) -- session window guard bypassed.")
    # --- End guard ---

    arm_shutdown_deadman()

    log_section("SHUTDOWN -- Graceful")

    # SCHEDULE WAKEUP AGAIN FOR SECURITY
    settings = load_settings_for_wakeup()
    cron_source = switch_schedule if use_switch_schedule else settings
    cron_expression = build_cron_expression(cron_source)
    log_info(f"Cron expression: {cron_expression}")

    skip_sync_window = (current_mode == "SYNC" or early_reason == "sync_complete")
    next_epoch_time = calculate_next_event(
        cron_expression,
        utc_off,
        settings=settings,
        skip_current_sync_window=skip_sync_window,
    )
    clear_wakeup_alarm()
    set_wakeup_alarm(next_epoch_time)
    log_ok(f"Next wakeup scheduled for: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(next_epoch_time))}")

    # Photo capture is locked out (boot lock above) and the wake alarm is safely
    # set -- now flush whatever the throttled cron backup didn't get to.
    if early_reason and "battery" in str(early_reason).lower():
        log_warn("[SHUTDOWN] Critical battery condition: skipping final backup to cut load immediately and prevent brownout.")
    elif current_mode == "SYNC" or early_reason == "sync_complete":
        log_info("[SHUTDOWN] SYNC mode complete -- skipping capture final USB backup.")
    else:
        final_backup_before_shutdown()

    ''' # Cutting out GPS check at shutdown, feels not really needed
    # GPS check / 10 second delay
    print("Checking GPS (if available) for 10 seconds")
    process = subprocess.Popen(['python', '/home/pi/Desktop/Mothbox/GPS.py'],
                              stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE)
    stdout, stderr = process.communicate()
    if stderr:
      print(f"Error running script: {stderr.decode()}")
    else:
      print(stdout.decode())
    '''
    # Change the mode to "STANDBY" (if we got to this point, the board must have been "ACTIVE" and so now we are switching to "STANDBY". This is because OFF mode will just use the fast shutdown script, and DEBUG modes will never shut down

    # Write mode to controls.txt
    #set_Mode("/boot/firmware/mothbox_custom/system/controls.txt", "STANDBY")

    mode="STANDBY"
    atomic_update_kv(os.path.join(CONTROL_ROOT, "mode.txt"), "mode", mode)

    #Epaper
    #Update the Epaper screen if policy allows
    if should_update_display("shutdown", settings, mode, next_epoch=next_epoch_time):
        if mothbox_hw is not None:
            try:
                mothbox_hw.attract_off()
                mothbox_hw.rail_12v(False)
            except Exception:
                pass
        log_info("Quiescent delay (3s) for power rail settling prior to shutdown ePaper update...")
        time.sleep(3.0)
        log_info("Updating ePaper display before shutdown (if available)...")
        run_helper("/home/pi/Desktop/Mothbox/UpdateDisplay.py", "UpdateDisplay error")
    else:
        log_info(f"Skipping ePaper display update before shutdown (epaper_mode={get_epaper_mode(settings)}).")

    atomic_update_kv(os.path.join(CONTROL_ROOT, "last_shutdown_epoch.txt"), "last_shutdown_epoch", str(time.time()))
    atomic_update_kv(os.path.join(CONTROL_ROOT, "shutdown_state.txt"), "shutdown_state", "clean")
    atomic_update_kv(os.path.join(CONTROL_ROOT, "dirty_boot_count.txt"), "dirty_boot_count", "0")

    log_info("Shutting down in ~4 seconds...")
    time.sleep(1)
    run_script("/home/pi/Desktop/Mothbox/Diagnostics.py", "Shutdown_Check", show_output=True)

    time.sleep(3)

    for temp_f in ("early_shutdown_reason.txt", "consecutive_aborted_captures.txt"):
        fp = os.path.join(CONTROL_ROOT, temp_f)
        if os.path.exists(fp):
            try: os.remove(fp)
            except Exception: pass

    # Final RTC alarm verification immediately before hardware halt:
    # Delays from final_backup (e.g. large USB transfers) or diagnostics can push
    # the actual shutdown past the earlier armed wake target. Re-check now!
    now_epoch = time.time()
    min_shutdown_margin_s = 45  # Linux poweroff takes ~10-20s; need margin so alarm is in future
    if next_epoch_time <= (now_epoch + min_shutdown_margin_s):
        log_warn(f"[SHUTDOWN] Delays pushed actual halt ({now_epoch:.0f}) past or within {min_shutdown_margin_s}s "
                 f"of armed wake target ({next_epoch_time}). Advancing to next scheduled window...")
        next_epoch_time = calculate_next_event(
            cron_expression,
            utc_off,
            base_time=(now_epoch + min_shutdown_margin_s),
            settings=settings,
            skip_current_sync_window=skip_sync_window,
        )

    clear_wakeup_alarm()
    set_wakeup_alarm(next_epoch_time)
    log_ok(f"Final confirmed wakeup alarm armed for: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(next_epoch_time))}")

    os.system("sudo shutdown -h now")



def run_shutdown_pi5_FAST(early_reason=None):
    """
    Shut down the raspberry pi
    """
    log_section("SHUTDOWN -- Fast")

    if not early_reason:
        early_reason = read_control("early_shutdown_reason", "")

    # --- EEPROM safety guard: never power off with a staged flash pending ---
    if should_reboot_before_poweroff():
        print("[!] EEPROM flash still pending -- rebooting to apply instead of powering off.")
        reboot_to_apply()
        return
    # --- End EEPROM guard ---

    # --- Guard: don't power off while the first-boot filesystem resize may
    # still be in flight (see run_shutdown_pi5 for the full explanation).
    # This covers the OFF-mode path and the "outside schedule -> STANDBY"
    # path too, since both call into this function.
    #
    # Show the "please wait" message on the ePaper display BEFORE blocking --
    # otherwise the wait is invisible on-screen. ---
    if filesystem_needs_expansion():
        log_warn("Filesystem not yet expanded -- updating ePaper display with a "
                 "'please wait' message before blocking on the resize.")
        run_helper("/home/pi/Desktop/Mothbox/UpdateDisplay.py", "UpdateDisplay error")
    wait_for_firstboot_settle(log=log_warn)
    # --- End first-boot guard ---

    # Re-lock the other scripts (don't want it to start taking a photo before shutting down)
    ###------Boot Lock-------------###
    #create boot lock. This stops other scripts that might get called by cron from running

    BOOT_LOCK = "/run/boot_script_running"

    # create lock
    try:
        with open(BOOT_LOCK, "w") as f:
            f.write("booting\n")
    except (PermissionError, OSError):
        pass

    #-------------------#

    # --- Guard: don't shut down if we're still inside a scheduled session window ---
    # Note: OFF mode bypasses this check intentionally -- if the user flipped the
    # Active switch off, they want the device to shut down regardless of schedule.
    current_mode = read_control("mode", "ACTIVE")
    if current_mode not in ("OFF", "STANDBY", "SYNC") and not early_reason:
        cron_source = switch_schedule if use_switch_schedule else load_settings_for_wakeup()
        current_runtime = int(read_control("runtime", runtime))
        remaining_minutes = should_abort_shutdown(cron_source, current_runtime)
        if remaining_minutes is not None:
            print(f"Shutdown aborted -- rescheduling in {remaining_minutes:.1f} min.")
            schedule.clear()
            schedule.every(remaining_minutes).minutes.do(run_shutdown_pi5_FAST)
            # Release the boot lock so TakePhoto.py can continue capturing
            if os.path.exists(BOOT_LOCK):
                try:
                    os.remove(BOOT_LOCK)
                except OSError:
                    pass
            return
    elif early_reason:
        log_info(f"Early shutdown active ({early_reason}) -- session window guard bypassed.")
    else:
        log_info(f"Fast shutdown requested for mode='{current_mode}' -- session window guard bypassed.")
    # --- End guard ---

    arm_shutdown_deadman()

    #Stop big lights from turning on!
    offlight_script_path = "/home/pi/Desktop/Mothbox/Attract_Off.py"
    # Call the script using subprocess.run
    run_mode_script(offlight_script_path)

    # SCHEDULE WAKEUP AGAIN FOR SECURITY
    settings = load_settings_for_wakeup()
    cron_source = switch_schedule if use_switch_schedule else settings
    cron_expression = build_cron_expression(cron_source)
    log_info(f"Cron expression: {cron_expression}")

    skip_sync_window = (current_mode == "SYNC" or early_reason == "sync_complete")
    next_epoch_time = calculate_next_event(
        cron_expression,
        utc_off,
        settings=settings,
        skip_current_sync_window=skip_sync_window,
    )
    clear_wakeup_alarm()
    set_wakeup_alarm(next_epoch_time)
    log_ok(f"Next wakeup scheduled for: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(next_epoch_time))}")

    if should_update_display("shutdown", settings, current_mode, next_epoch=next_epoch_time):
        if mothbox_hw is not None:
            try:
                mothbox_hw.attract_off()
                mothbox_hw.rail_12v(False)
            except Exception:
                pass
        log_info("Quiescent delay (3s) for power rail settling prior to fast shutdown ePaper update...")
        time.sleep(3.0)
        log_info("Updating ePaper display before shutdown (if available)...")
        run_helper("/home/pi/Desktop/Mothbox/UpdateDisplay.py", "UpdateDisplay error")
        time.sleep(2)
    else:
        log_info(f"Skipping ePaper display update before shutdown (epaper_mode={get_epaper_mode(settings)}).")

    atomic_update_kv(os.path.join(CONTROL_ROOT, "last_shutdown_epoch.txt"), "last_shutdown_epoch", str(time.time()))
    atomic_update_kv(os.path.join(CONTROL_ROOT, "shutdown_state.txt"), "shutdown_state", "clean")
    atomic_update_kv(os.path.join(CONTROL_ROOT, "dirty_boot_count.txt"), "dirty_boot_count", "0")

    time.sleep(1)
    for temp_f in ("early_shutdown_reason.txt", "consecutive_aborted_captures.txt"):
        fp = os.path.join(CONTROL_ROOT, temp_f)
        if os.path.exists(fp):
            try: os.remove(fp)
            except Exception: pass

    # Final RTC alarm verification immediately before hardware halt in fast shutdown
    now_epoch = time.time()
    min_shutdown_margin_s = 45
    if next_epoch_time <= (now_epoch + min_shutdown_margin_s):
        log_warn(f"[SHUTDOWN] Fast shutdown delays pushed halt past or within {min_shutdown_margin_s}s of armed wake target. Advancing wake...")
        next_epoch_time = calculate_next_event(
            cron_expression,
            utc_off,
            base_time=(now_epoch + min_shutdown_margin_s),
            settings=settings,
            skip_current_sync_window=skip_sync_window,
        )

    clear_wakeup_alarm()
    set_wakeup_alarm(next_epoch_time)
    log_ok(f"Final confirmed wakeup alarm armed for: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(next_epoch_time))}")

    os.system("sudo shutdown -h now")



def enable_shutdown():
    atomic_update_kv(
        os.path.join(CONTROL_ROOT, "shutdown_enabled.txt"),
        "shutdown_enabled",
        "true"
    )
'''
def enable_onlyflash():
    atomic_update_kv(
        os.path.join(CONTROL_ROOT, "onlyflash.txt"),
        "onlyflash",
        onlyflash
    )
'''

def stopcron():
    """Executes the '/home/pi/Desktop/Mothbox/StopCron.py' script."""
    print("stopping cron, you need to enable it yourself if needed, or reboot")
    subprocess.run(["python3", "/home/pi/Desktop/Mothbox/StopCron.py"])


def is_wifi_already_known(ssid):
    """
    Returns True if NetworkManager already has a saved WiFi connection whose
    SSID matches the given string.

    Uses 'nmcli -t -f NAME,TYPE connection show' to list all saved profiles,
    then checks wifi-type connections by their SSID field specifically.
    This avoids a false-positive where a connection profile has a different
    name than the SSID (e.g. NM auto-names them differently).
    """
    try:
        # First pass: check connection names directly (fast, covers most cases)
        result = subprocess.run(
            ["nmcli", "-t", "-f", "NAME,TYPE", "connection", "show"],
            capture_output=True, text=True, check=True
        )
        wifi_profile_names = []
        for line in result.stdout.splitlines():
            parts = line.strip().split(":")
            if len(parts) >= 2 and "wireless" in parts[1]:
                wifi_profile_names.append(parts[0])

        if ssid in wifi_profile_names:
            return True

        # Second pass: check actual SSID field of each wifi profile, because
        # NetworkManager profile names don't always match the SSID exactly
        for profile_name in wifi_profile_names:
            try:
                detail = subprocess.run(
                    ["nmcli", "-t", "-f", "802-11-wireless.ssid", "connection",
                     "show", profile_name],
                    capture_output=True, text=True, check=True
                )
                for line in detail.stdout.splitlines():
                    if ":" in line:
                        val = line.split(":", 1)[1].strip()
                        if val == ssid:
                            return True
            except subprocess.CalledProcessError:
                continue

        return False

    except subprocess.CalledProcessError as e:
        print(f"[WARN] Could not query NetworkManager connections: {e}")
        return False  # Assume unknown -- safer to try provisioning than to skip it


def provision_wifi(ssid, password):
    """
    Adds a new WiFi network to NetworkManager and attempts to connect.
    Skips silently if the SSID is already a saved connection.

    Returns True if the network was newly added and connection succeeded,
    False if it was skipped (already known) or if connection failed.
    """
    if not ssid or ssid in ("examplessid", "", None):
        print("No valid SSID provided -- skipping wifi provisioning.")
        return False

    if not password or password in ("examplepass", "", None):
        print(f"No valid password provided for '{ssid}' -- skipping wifi provisioning.")
        return False

    if is_wifi_already_known(ssid):
        print(f"WiFi '{ssid}' is already a saved connection -- skipping.")
        return False

    print(f"New WiFi SSID detected: '{ssid}' -- attempting to add and connect...")
    last_err = None
    for attempt in range(1, 4):
        try:
            subprocess.run(["nmcli", "dev", "wifi", "rescan"], check=False, capture_output=True, timeout=10)
        except Exception:
            pass
        time.sleep(3)
        try:
            subprocess.run(
                ["nmcli", "dev", "wifi", "connect", ssid, "password", password],
                check=True,
                timeout=30,
            )
            print(f"[OK] Successfully added and connected to WiFi network: '{ssid}' (attempt {attempt})")
            return True
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            last_err = error
            print(f"[!] WiFi connect attempt {attempt}/3 to '{ssid}' failed: {error}")
            if attempt < 3:
                time.sleep(4)
    print(f"[!] Failed to connect to WiFi network '{ssid}' after 3 attempts: {last_err}")
    return False


def handle_wifi_provisioning(ssid, password, mode):
    """
    Entry point for wifi provisioning logic.  Behaviour depends on mode:

    DEBUG / HI_POW / PARTY:
        Wifi is already up (configure_wifi_for_mode ran before this).
        Attempt provisioning immediately.  On success, clear the CSV values
        so the same credentials are not re-provisioned on every boot.

    ACTIVE / STANDBY / OFF:
        We do not want to spin up wifi just to provision -- it would delay
        the boot sequence.  Instead, write a "pending" flag to controls so
        the next DEBUG/HI_POW session picks it up automatically.
        (The user just needs to flip the Debug switch once to provision.)

    In all cases, if there is nothing new to provision the function returns
    immediately without side-effects.
    """
    PENDING_PATH = os.path.join(CONTROL_ROOT, "wifi_pending.txt")

    # Normalise: treat placeholder values the same as empty
    placeholder_ssids  = {"examplessid", "", None}
    placeholder_passes = {"examplepass", "", None}

    has_new_ssid = ssid not in placeholder_ssids
    has_new_pass = password not in placeholder_passes

    log_info(f"WiFi provisioning check -- SSID from CSV: {repr(ssid)}, new={has_new_ssid}, mode={mode}")

    if not has_new_ssid:
        # Nothing in the CSV -- but check if a previous boot left a pending job
        pending = get_control_values(PENDING_PATH)
        pending_ssid = pending.get("pending_ssid", "")
        pending_pass = pending.get("pending_pass", "")
        if not pending_ssid or pending_ssid in placeholder_ssids:
            log_info("No new WiFi credentials found -- skipping.")
            return  # Genuinely nothing to do
        print(f"Found pending wifi provisioning request for '{pending_ssid}' from a previous boot.")
        ssid     = pending_ssid
        password = pending_pass
        has_new_ssid = True
        has_new_pass = bool(pending_pass)

    wifi_modes = {"DEBUG", "HI_POW", "PARTY", "SYNC"}

    if mode in wifi_modes or settings.get("enable_wifi", False):
        # Wifi is up -- attempt provisioning now
        success = provision_wifi(ssid, password if has_new_pass else "")
        if success:
            # Clear the CSV credentials so they don't re-trigger on every boot.
            # We write the placeholder values back rather than blanking the rows,
            # so the CSV structure stays valid for the user to edit again later.
            print("Clearing provisioned credentials from CSV...")
            # Try both key names so it works regardless of which the user's CSV uses
            update_csv_setting(usersettingsFpath, "wifissid", "examplessid")
            update_csv_setting(usersettingsFpath, "ssid",     "examplessid")
            update_csv_setting(usersettingsFpath, "wifipass", "examplepass")
            update_csv_setting(usersettingsFpath, "wifipassword", "examplepass")
            # Also clear any pending flag
            if os.path.exists(PENDING_PATH):
                os.remove(PENDING_PATH)
        else:
            # Connection failed -- leave pending flag so user can retry
            print("Provisioning unsuccessful. Will retry next time wifi is available.")
            atomic_update_kv(PENDING_PATH, "pending_ssid", ssid)
            atomic_update_kv(PENDING_PATH, "pending_pass", password if has_new_pass else "")
    else:
        # Wifi is off in this mode -- park the request for a future DEBUG session
        if not is_wifi_already_known(ssid):
            print(
                f"Mode is {mode} -- wifi is off. Saving '{ssid}' as pending; "
                f"switch to DEBUG mode to provision it."
            )
            atomic_update_kv(PENDING_PATH, "pending_ssid", ssid)
            atomic_update_kv(PENDING_PATH, "pending_pass", password if has_new_pass else "")
        else:
            print(f"WiFi '{ssid}' is already known -- nothing to do.")


def modify_hours(data, offsett_value, key="hour"):
    """
    Modifies a list of hours stored in a dictionary value by subtracting a static number from each hour,
    but only if the key matches the provided key (default: "hour").
    Args:
        data: A dictionary containing a key with a value as a string representing hours separated by semicolons.
        offsett_value: The static value to subtract from each hour (integer).
        key: The specific key in the dictionary to modify (default: "hour").

    Returns:
        A modified dictionary with the updated list of hours (if the key exists).
    """
    # Check if the key exists in the dictionary and value type is string (containing hours)
    if key in data and isinstance(data[key], str):
        # Split the string into a list of hours (integers)
        hours = [int(hour) for hour in data[key].split(";")]

        # Subtract the static value from each hour
        modified_hours = [(hour - offsett_value) % 24 for hour in hours]

        # Ensure hours are between 0 and 24 (negative numbers become 24-hour format)
        modified_hours = [hour if hour >= 0 else hour + 24 for hour in modified_hours]

        # Update the dictionary value with the modified list
        data[key] = ";".join(str(hour) for hour in modified_hours)

    return data  # Return the modified dictionary (or original if no modification)

def _parse_bool_setting(val, default=False):
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    s = str(val).strip().lower()
    if s in ("true", "1", "yes"):
        return True
    if s in ("false", "0", "no"):
        return False
    return default


def _parse_deploy_date(value):
    s = str(value or "").strip()
    if not s:
        return None
    try:
        return datetime.date.fromisoformat(s)
    except (ValueError, TypeError):
        return None


def _parse_cron_field(field_str, min_val, max_val):
    """Parses a single 5-field cron component (*, */n, a-b, comma lists) into a sorted list of ints."""
    field_str = str(field_str).strip()
    if field_str == "*":
        return list(range(min_val, max_val + 1))
    values = set()
    for part in field_str.split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        if "/" in part:
            base, step_s = part.split("/", 1)
            step = max(1, int(step_s))
        else:
            base = part
        if base == "*":
            lo, hi = min_val, max_val
        elif "-" in base:
            lo_s, hi_s = base.split("-", 1)
            lo, hi = int(lo_s), int(hi_s)
        else:
            val = int(base)
            if min_val <= val <= max_val:
                values.add(val)
            continue
        for v in range(max(min_val, lo), min(max_val, hi) + 1, step):
            values.add(v)
    return sorted(values)


def _pure_cron_next_local(cron_expression, now_local):
    """
    Pure-Python next-occurrence resolver for standard 5-field cron expressions
    ('minute hour dom month dow'). Used as fallback when python-crontab is unavailable.
    """
    parts = str(cron_expression).strip().split()
    if len(parts) != 5:
        raise ValueError(f"Invalid cron expression: {cron_expression!r}")
    min_f, hr_f, dom_f, mon_f, dow_f = parts
    minutes = _parse_cron_field(min_f, 0, 59)
    hours = _parse_cron_field(hr_f, 0, 23)
    doms = set(_parse_cron_field(dom_f, 1, 31)) if dom_f != "*" else None
    months = set(_parse_cron_field(mon_f, 1, 12)) if mon_f != "*" else None
    if dow_f == "*":
        py_weekdays = set(range(7))
    else:
        raw_dows = _parse_cron_field(dow_f, 0, 7)
        py_weekdays = {(d - 1) % 7 for d in raw_dows}

    start_dt = now_local.replace(second=0, microsecond=0) + datetime.timedelta(minutes=1)
    for day_offset in range(0, 366 * 4):
        d = start_dt.date() + datetime.timedelta(days=day_offset)
        if months is not None and d.month not in months:
            continue
        if doms is not None and d.day not in doms:
            continue
        if d.weekday() not in py_weekdays:
            continue
        for h in hours:
            for m in minutes:
                cand = datetime.datetime(d.year, d.month, d.day, h, m, tzinfo=now_local.tzinfo)
                if cand >= start_dt:
                    return cand
    raise RuntimeError(f"No cron match within 4 years for {cron_expression!r}")


def _to_utc_datetime(base_time=None):
    if base_time is not None:
        if isinstance(base_time, (int, float)):
            return datetime.datetime.fromtimestamp(base_time, tz=datetime.timezone.utc)
        if hasattr(base_time, "tzinfo"):
            if base_time.tzinfo is not None:
                return base_time.astimezone(datetime.timezone.utc)
            return base_time.replace(tzinfo=datetime.timezone.utc)
    return datetime.datetime.now(datetime.timezone.utc)


def _calculate_cron_event(cron_expression, utcOff, base_time=None):
    now_utc = _to_utc_datetime(base_time)
    offset_td = datetime.timedelta(hours=float(utcOff))
    now_local = now_utc + offset_td

    crontab_cls = globals().get("CronTab")
    if crontab_cls is not None:
        cron = crontab_cls(user="root")
        job = cron.new(command="echo hello_world")
        job.setall(cron_expression)
        sched = job.schedule(date_from=now_local)
        next_local = sched.get_next()
    else:
        next_local = _pure_cron_next_local(cron_expression, now_local)

    next_utc = next_local - offset_td
    return int(next_utc.timestamp())


EARLY_WAKE_GRACE_MIN = 3   # a wake that lands this much before a slot still counts as "in session"


def calculate_next_dual_wakeup(
    cron_expression,
    utcOff,
    settings=None,
    base_time=None,
    skip_current_sync_window=False,
):
    """
    Computes the earliest upcoming RTC wakeup epoch between:
      1. Nightly capture schedule (`cron_expression`), gated by optional
         `deploy_start_date` and `deploy_end_date` in local wall-clock dates.
      2. Daily `sync_hour` (`0 <sync_hour> * * *`) when `sync_enabled` is True
         (NEVER suppressed by capture date bounds, keeping the unit remotely
         accessible before/after capture deployment dates).
    """
    if not settings:
        return _calculate_cron_event(cron_expression, utcOff, base_time=base_time)

    now_utc = _to_utc_datetime(base_time)
    offset_td = datetime.timedelta(hours=float(utcOff))
    now_local = now_utc + offset_td

    sync_enabled = _parse_bool_setting(settings.get("sync_enabled", False), default=False)
    raw_sh = settings.get("sync_hour", 12)
    sync_hours = []
    try:
        tokens = [t.strip() for t in str(raw_sh).replace(";", ",").split(",") if t.strip()]
        parsed_sh = [int(t) for t in tokens]
        if parsed_sh and all(0 <= h <= 23 for h in parsed_sh):
            sync_hours = sorted(set(parsed_sh))
        else:
            sync_hours = [12]
    except (ValueError, TypeError):
        sync_hours = [12]

    start_date = _parse_deploy_date(settings.get("deploy_start_date", ""))
    end_date = _parse_deploy_date(settings.get("deploy_end_date", ""))

    # 1. Next capture wakeup (bounded by deploy_start_date / deploy_end_date)
    next_capture_epoch = None
    if start_date is not None and end_date is not None and start_date > end_date:
        print(f"[!] deploy_start_date ({start_date}) > deploy_end_date ({end_date}) -- capture schedule disabled.")
    else:
        search_utc = now_utc
        if start_date is not None and now_local.date() < start_date:
            # Start searching just before 00:00:00 local on deploy_start_date so
            # a midnight (00:xx) capture slot on deploy_start_date itself is included.
            start_local_dt = datetime.datetime.combine(
                start_date, datetime.time(0, 0, 0), tzinfo=datetime.timezone.utc
            ) - datetime.timedelta(seconds=1)
            search_utc = start_local_dt - offset_td

        cand_capture = _calculate_cron_event(cron_expression, utcOff, base_time=search_utc)
        cand_local = datetime.datetime.fromtimestamp(cand_capture, tz=datetime.timezone.utc) + offset_td
        if end_date is not None and cand_local.date() > end_date:
            next_capture_epoch = None
        else:
            next_capture_epoch = cand_capture

    # 2. Next daily SYNC wakeup (never gated by capture deploy dates)
    next_sync_epoch = None
    if sync_enabled:
        sync_search_utc = now_utc
        if skip_current_sync_window:
            grace_td = datetime.timedelta(minutes=EARLY_WAKE_GRACE_MIN)
            matched = False
            for day_offset in (0, 1):
                for sh in sync_hours:
                    slot_local = datetime.datetime.combine(
                        now_local.date() + datetime.timedelta(days=day_offset),
                        datetime.time(hour=sh, minute=0),
                        tzinfo=now_local.tzinfo,
                    )
                    if slot_local - grace_td <= now_local < slot_local + datetime.timedelta(seconds=60):
                        sync_search_utc = (slot_local + datetime.timedelta(seconds=60)) - offset_td
                        matched = True
                        break
                if matched:
                    break
        sync_cron = f"0 {','.join(str(h) for h in sync_hours)} * * *"
        next_sync_epoch = _calculate_cron_event(sync_cron, utcOff, base_time=sync_search_utc)

    candidates = [t for t in (next_capture_epoch, next_sync_epoch) if t is not None]
    if candidates:
        return min(candidates)

    print("[!] Warning: No valid capture or sync wakeup found (deployment ended and sync_enabled=False). Defaulting to +24h wakeup.")
    return int(now_utc.timestamp()) + 86400


def calculate_next_event(
    cron_expression,
    utcOff,
    base_time=None,
    settings=None,
    skip_current_sync_window=False,
):
    if settings is not None:
        return calculate_next_dual_wakeup(
            cron_expression,
            utcOff,
            settings=settings,
            base_time=base_time,
            skip_current_sync_window=skip_current_sync_window,
        )
    return _calculate_cron_event(cron_expression, utcOff, base_time=base_time)

def clear_wakeup_alarm():
    """
    Clears the existing wakeup alarm for the Raspberry Pi using /sys/class/rtc/rtc0/wakealarm.
    """
    # Open the wakealarm file for writing with sudo
    with open("/sys/class/rtc/rtc0/wakealarm", "w") as f:
        f.write("0")  # Write 0 to clear the alarm


MIN_WAKE_LEAD_S = 90   # never arm an alarm that could pass while we are still shutting down

def set_wakeup_alarm(epoch_time):
    """
    Sets the wakeup alarm for the Raspberry Pi using /sys/class/rtc/rtc0/wakealarm.

    The kernel compares the alarm against the RTC's own clock and silently
    DISABLES an alarm that is already in the past (the write still succeeds),
    so this also: refuses to arm anything less than MIN_WAKE_LEAD_S away,
    warns if the RTC and system clocks disagree, and reads the alarm back to
    log what the RTC actually holds.

    Args:
        epoch_time: A unix timestamp representing the next wakeup time.
    """
    epoch_time = int(epoch_time)
    now_sys = int(time.time())
    if epoch_time - now_sys < MIN_WAKE_LEAD_S:
        print(f"[!] Wake alarm only {epoch_time - now_sys}s away -- pushing it to {MIN_WAKE_LEAD_S}s "
              f"so it cannot be swallowed by the shutdown itself.")
        epoch_time = now_sys + MIN_WAKE_LEAD_S

    # RTC vs system clock: the alarm is judged against the RTC, not `date`.
    try:
        with open("/sys/class/rtc/rtc0/since_epoch") as f:
            rtc_now = int(f.read().strip())
        skew = rtc_now - now_sys
        if abs(skew) > 30:
            print(f"[!] RTC is {skew:+d}s from the system clock -- syncing RTC with 'hwclock -w' before arming.")
            os.system("sudo hwclock -w")
    except Exception as e:
        print(f"[!] Could not read RTC time: {e}")

    # Clear any existing alarm first to prevent kernel sysfs EBUSY
    try:
        with open("/sys/class/rtc/rtc0/wakealarm", "w") as f:
            f.write("0")
    except Exception:
        pass

    # Open the wakealarm file for writing
    with open("/sys/class/rtc/rtc0/wakealarm", "w") as f:
        # Write the epoch time in seconds
        f.write(str(epoch_time))
    logging.info("Set the Wakeup Alarm" + str(epoch_time))

    # Read back what the RTC actually holds -- empty means it was rejected.
    try:
        with open("/sys/class/rtc/rtc0/wakealarm") as f:
            armed = f.read().strip()
        if armed == str(epoch_time):
            print(f"[OK] RTC confirms wake alarm armed for {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(epoch_time))} (epoch {epoch_time})")
        else:
            print(f"[!!] RTC did NOT accept the wake alarm (holds {armed!r}, wanted {epoch_time}). "
                  f"The box will not wake on its own.")
    except Exception as e:
        print(f"[!] Could not read back wake alarm: {e}")
    # Write to controls here!
    try:
        atomic_update_kv(os.path.join(CONTROL_ROOT, "nextwake.txt"), "nextwake", epoch_time)
    except Exception as e:
        log_warn(f"Could not record nextwake to controls: {e}")


def arm_provisional_rtc_wakeup():
    """
    Fail-safe early-boot RTC wake alarm arming.
    Latches a provisional wakeup alarm into the hardware RTC register within 100ms
    of boot. If the board subsequently crashes, brownouts, or hangs during startup,
    the hardware RTC comparator will still pull the PMIC enable line at the next
    scheduled hour instead of remaining bricked in the field.
    """
    try:
        # Check for RTC wakealarm capability (Pi 5 PMIC or external RTC)
        if not os.path.exists("/sys/class/rtc/rtc0/wakealarm"):
            return None

        # 1. Quick resolve settings
        settings_path = "/boot/firmware/mothbox_custom/mothbox_settings.csv"
        settings = None
        if os.path.exists(settings_path):
            try:
                settings = load_settings(settings_path)
            except Exception:
                pass
        if not settings:
            settings = dict(SETTING_DEFAULTS)

        for key, value in list(settings.items()):
            if isinstance(value, str) and ";" in value:
                settings[key] = value.replace(";", ",")

        cron_expr = build_cron_expression(settings)

        # 2. Resolve UTC offset
        utc_off = 0.0
        try:
            from mothbox_paths import STATE_ROOT
            utc_file = os.path.join(str(STATE_ROOT), "utc.txt")
            if os.path.exists(utc_file):
                with open(utc_file, "r") as f:
                    for line in f:
                        if "=" in line:
                            utc_off = float(line.strip().split("=")[1])
                            break
        except Exception:
            pass

        if utc_off == 0.0:
            try:
                local_tz_s = time.localtime().tm_gmtoff
                utc_off = float(local_tz_s) / 3600.0
            except Exception:
                utc_off = 0.0

        next_epoch = calculate_next_event(cron_expr, utc_off, settings=settings)

        # 3. Latch to hardware sysfs
        clear_wakeup_alarm()
        set_wakeup_alarm(next_epoch)
        log_ok(f"[EARLY_BOOT] Provisional fail-safe RTC wakeup armed for: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(next_epoch))}")
        return next_epoch
    except Exception as e:
        log_warn(f"[EARLY_BOOT] Provisional RTC wakeup arming deferred ({e}) -- proceeding with boot.")
        return None


# Must exceed the WORST CASE of everything the shutdown path can legitimately
# wait for, or the safety net becomes the fault: drain 120s + final backup 900s
# + display 120s + diagnostics 180s + sleeps = 1325s (22.1 min). 1800s leaves
# ~8 min of headroom. Keep this above that sum if any of those caps change.
SHUTDOWN_DEADMAN_S = 1800   # 30 min

def arm_shutdown_deadman(seconds=SHUTDOWN_DEADMAN_S):
    """
    Last-resort guarantee that the box actually powers off.

    Everything in the shutdown path is now individually bounded, but "bounded"
    only helps if the Python process is still running. A box that stays
    powered keeps its lights on, flattens the battery, and then loses power
    mid-write -- which is how a FAT boot partition gets corrupted and a box
    stops booting entirely (Oct 2026, 3 of 6 deployed units).

    So before the long part of shutdown, hand a detached shell a stopwatch.
    It survives this process hanging, being killed, or crashing. If we power
    off normally it dies with the system and never fires.

    Only armed AFTER the abort guard, so a shutdown that is correctly
    cancelled mid-session can never be force-halted by it.
    """
    try:
        subprocess.Popen(
            ["/bin/sh", "-c",
             f"sleep {seconds}; "
             f"echo '[deadman] shutdown did not complete in {seconds}s -- forcing power off'; "
             f"sync; sudo shutdown -h now; "
             f"sleep 180; sync; sudo systemctl poweroff -ff"],
            start_new_session=True)
        log_info(f"Shutdown deadman armed ({seconds}s) -- the box will power off even if this script hangs.")
    except Exception as e:
        log_warn(f"Could not arm the shutdown deadman: {e}")


def run_helper(script_path, label, timeout_s=120):
    """
    Run a helper script (UpdateDisplay, GPS, TimezoneUpdater) with a hard
    timeout, killing it if it overruns.

    Every one of these used to be `Popen(...).communicate()` with no timeout.
    UpdateDisplay in particular can block forever inside the e-paper driver's
    busy-pin wait, and it is called from the shutdown path -- so one wedged
    display stopped the box ever powering off. Nothing here is important
    enough to be worth that.
    """
    try:
        process = subprocess.Popen(["python", script_path],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except Exception as e:
        log_warn(f"{label}: could not start {script_path}: {e}")
        return
    try:
        stdout, stderr = process.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.communicate(timeout=10)
        except Exception:
            pass
        log_warn(f"{label}: {script_path} exceeded {timeout_s}s and was killed -- continuing.")
        return
    if stderr and stderr.strip():
        log_warn(f"{label} error: {stderr.decode(errors='replace').strip()}")
    else:
        print(stdout.decode(errors="replace"))


def run_script(script_path, *args, show_output=True, timeout_s=180):
    """
    Run a Python script and optionally display its output.
    Extra arguments (args) are passed to the script.
    Can run like these examples
    # No label (shared log)
    run_script("/home/pi/Desktop/Mothbox/Diagnostics.py", show_output=True)

    # With label (custom log)
    run_script("/home/pi/Desktop/Mothbox/Diagnostics.py", "Battery Test", show_output=True)

    # Or with multiple words
    run_script("/home/pi/Desktop/Mothbox/Diagnostics.py", "Morning", "Check", "Field", "Site", show_output=True)
    """
    try:
        # Build the command list safely
        cmd = ["python3", script_path] + list(args)

        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=True,
            timeout=timeout_s,      # never unbounded: this runs during shutdown
        )

        if show_output:
            output = result.stdout.strip()
            if output:
                print(output)

    except subprocess.TimeoutExpired:
        print(f"[!] {script_path} exceeded {timeout_s}s and was killed -- continuing.")
    except subprocess.CalledProcessError as e:
        print(f"[!] Error running {script_path}: {e.stderr.strip() if e.stderr else 'Unknown error'}")


def run_mode_script(script_path):
    """
    Run one of the per-mode scripts (DebugMode.py, Party.py, Attract_Off.py).

    Two deliberate choices:
      * "python3 <script>", never bare "<script>". Running it bare needs the
        executable bit, and an rsync from a machine where the file is not
        marked executable silently strips it.
      * never raises. This is called from the LAUNCH -- Final Mode block, which
        sits just before the boot lock is released; an exception here used to
        leave the lock in place, and every cron-launched TakePhoto / backup
        then exited quietly, disabling the box with no obvious cause.
    """
    try:
        subprocess.run(["python3", script_path], check=False)
    except Exception as e:
        log_warn(f"Could not run {script_path}: {e}")


# Check if now is in schedule

def parse_int_list(value):
    if isinstance(value, int):
        return [value]
    if isinstance(value, str):
        return [int(v.strip()) for v in value.split(",") if v.strip()]
    return []

def is_now_in_schedule(settings, runtime_minutes, grace_minutes=EARLY_WAKE_GRACE_MIN, now_dt=None):
    """
    True if now falls inside a scheduled session window.

    grace_minutes: an RTC wake that lands slightly before its slot (clock
    skew, or a boot that reaches this check a few seconds early) must count
    as IN the window. Without it the box decides it is outside, re-arms an
    alarm for the very same slot -- seconds away -- and starts shutting
    down; that alarm then fires during the shutdown, is consumed, and the
    box powers off with nothing pending. It never wakes again.
    """
    now = now_dt if now_dt is not None else datetime.datetime.now()
    grace = datetime.timedelta(minutes=grace_minutes)

    start_date = None
    end_date = None
    start_str = str(settings.get("deploy_start_date", "") or "").strip()
    end_str = str(settings.get("deploy_end_date", "") or "").strip()
    if start_str:
        try:
            start_date = datetime.date.fromisoformat(start_str)
        except ValueError:
            start_date = None
    if end_str:
        try:
            end_date = datetime.date.fromisoformat(end_str)
        except ValueError:
            end_date = None
    if start_date is not None and end_date is not None and start_date > end_date:
        return False

    minutes = parse_int_list(str(settings.get("minute", "")).replace(";", ","))
    hours = parse_int_list(str(settings.get("hour", "")).replace(";", ","))
    weekdays_raw = parse_int_list(str(settings.get("weekday", "")).replace(";", ","))

    # Convert CSV weekday (1-7) -> Python weekday (0-6)
    weekdays = [(d - 1) % 7 for d in weekdays_raw]

    now_weekday = now.weekday()

    # Try all scheduled start times for tomorrow, today and yesterday:
    # yesterday for cross-midnight runtimes, tomorrow so a wake that lands
    # a few seconds before a 00:00 slot is inside the grace window.
    for day_offset in (1, 0, -1):
        day = now.date() + datetime.timedelta(days=day_offset)
        if start_date is not None and day < start_date:
            continue
        if end_date is not None and day > end_date:
            continue

        weekday = (now_weekday + day_offset) % 7

        if weekday not in weekdays:
            continue

        for h in hours:
            for m in minutes:
                start = datetime.datetime.combine(
                    day,
                    datetime.time(hour=h, minute=m)
                )
                end = start + datetime.timedelta(minutes=runtime_minutes)

                if start - grace <= now < end:
                    if now < start:
                        print(f"[i] Woke {int((start - now).total_seconds())}s before the {start.strftime('%H:%M')} slot -- treating as in session.")
                    return True

    return False


def is_now_in_sync_window(settings, now_dt=None, grace_minutes=EARLY_WAKE_GRACE_MIN):
    """
    Returns True if sync_enabled is True and now_dt falls inside the daily
    [sync_hour:00 - grace, sync_hour:00 + sync_runtime) window.
    Never suppressed by deploy_start_date / deploy_end_date.
    """
    if not _parse_bool_setting(settings.get("sync_enabled", False), default=False):
        return False

    raw_sh = settings.get("sync_hour", 12)
    sync_hours = []
    try:
        tokens = [t.strip() for t in str(raw_sh).replace(";", ",").split(",") if t.strip()]
        parsed_sh = [int(t) for t in tokens]
        if parsed_sh and all(0 <= h <= 23 for h in parsed_sh):
            sync_hours = sorted(set(parsed_sh))
        else:
            sync_hours = [12]
    except (ValueError, TypeError):
        sync_hours = [12]

    try:
        sync_runtime = int(settings.get("sync_runtime", 90))
        if sync_runtime < 1:
            sync_runtime = 90
    except (ValueError, TypeError):
        sync_runtime = 90

    now = now_dt if now_dt is not None else datetime.datetime.now()
    grace = datetime.timedelta(minutes=grace_minutes)

    for day_offset in (1, 0, -1):
        day = now.date() + datetime.timedelta(days=day_offset)
        for sh in sync_hours:
            slot_start = datetime.datetime.combine(day, datetime.time(hour=sh, minute=0))
            slot_end = slot_start + datetime.timedelta(minutes=sync_runtime)
            if slot_start - grace <= now < slot_end:
                return True
    return False


def check_sync_battery_ok(bat20_volts, hw=None):
    """
    Low-battery guard for SYNC mode using bat_20perVolts.
    Returns (True, voltage) if safe to run heavy CloudSync upload (or sensor unreadable),
    or (False, voltage) if 0 < voltage < bat20_volts.
    """
    hw_obj = hw if hw is not None else globals().get("mothbox_hw")
    if hw_obj is None:
        return True, -1.0
    try:
        pwr = hw_obj.read_power()
        v = float(pwr.get("voltage_v", -1.0))
        threshold = float(bat20_volts)
        if 0.0 < v < threshold:
            return False, v
        return True, v
    except Exception:
        return True, -1.0


def sync_ntp_and_rtc(cron_expression, utc_off, settings, skip_current_sync_window=True):
    """
    Synchronizes system clock via NTP (timedatectl/chronyc) and writes the
    hardware RTC (sudo hwclock -w), then re-arms the RTC wakeup alarm in case
    the system clock shifted.
    """
    try:
        subprocess.run(["timedatectl", "set-ntp", "true"], check=False, timeout=10)
    except Exception as e:
        log_warn(f"[SYNC] timedatectl set-ntp warning: {e}")

    try:
        subprocess.run(["chronyc", "makestep"], check=False, capture_output=True, text=True, timeout=15)
    except Exception:
        pass

    try:
        time.sleep(2.0)
        subprocess.run(["sudo", "hwclock", "-w"], check=False, timeout=15)
        time.tzset()
    except Exception as e:
        log_warn(f"[SYNC] hwclock -w warning: {e}")

    try:
        next_epoch = calculate_next_event(
            cron_expression,
            utc_off,
            settings=settings,
            skip_current_sync_window=skip_current_sync_window,
        )
        clear_wakeup_alarm()
        set_wakeup_alarm(next_epoch)
        log_ok(f"[SYNC] Post-NTP RTC wakeup re-armed for: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(next_epoch))}")
    except Exception as e:
        log_warn(f"[SYNC] Could not re-arm RTC wakeup after NTP sync: {e}")


def ensure_tailscaled_active():
    """
    Verifies tailscaled is active for remote SSH access; attempts to start it
    with a warning if inactive. Returns True if active, False otherwise.
    """
    try:
        r = subprocess.run(["systemctl", "is-active", "--quiet", "tailscaled"], check=False, timeout=10)
        if r.returncode == 0:
            log_ok("[SYNC] tailscaled service is active.")
            return True
        log_warn("[SYNC] tailscaled is not active -- attempting to start tailscaled...")
        subprocess.run(["sudo", "systemctl", "start", "tailscaled"], check=False, timeout=20)
        r2 = subprocess.run(["systemctl", "is-active", "--quiet", "tailscaled"], check=False, timeout=10)
        if r2.returncode == 0:
            log_ok("[SYNC] tailscaled started successfully.")
            return True
        log_warn("[SYNC] tailscaled failed to become active -- remote SSH may be unavailable.")
        return False
    except Exception as e:
        log_warn(f"[SYNC] Could not verify tailscaled status: {e}")
        return False


def has_active_ssh_sessions(who_fn=None):
    """Returns True if `who` reports any active remote SSH/PTS login sessions (ignores local tty1 autologin)."""
    try:
        if who_fn is not None:
            out = who_fn()
        else:
            res = subprocess.run(["who"], capture_output=True, text=True, timeout=10)
            out = res.stdout if res.returncode == 0 else ""
        lines = [ln.strip() for ln in str(out or "").splitlines() if ln.strip()]
        return any("pts/" in ln for ln in lines)
    except Exception:
        return False


def wait_for_hold_awake_or_ssh(
    base_deadline_epoch,
    max_extension_s=2 * 3600,
    increment_s=15 * 60,
    hold_file="/tmp/mothbox_hold_awake",
    sleep_fn=None,
    who_fn=None,
    now_fn=None,
):
    """
    Before shutting down after SYNC, checks /tmp/mothbox_hold_awake and active
    SSH sessions (`who`). Extends awake time in 15-minute increments up to a
    +2 hour hard safety cap. Returns the number of extension increments waited.
    """
    _now = now_fn or time.time
    _sleep = sleep_fn or time.sleep
    hard_cap = float(base_deadline_epoch) + float(max_extension_s)
    extensions = 0
    while True:
        hold_exists = os.path.exists(hold_file)
        ssh_active = has_active_ssh_sessions(who_fn=who_fn)
        if not hold_exists and not ssh_active:
            break
        now_t = float(_now())
        if now_t >= hard_cap:
            log_warn(f"[SYNC] Hold-awake/SSH hard safety cap (+{max_extension_s / 3600.0:.1f}h) reached -- proceeding to shutdown.")
            break
        step = min(float(increment_s), hard_cap - now_t)
        if step <= 0:
            break
        extensions += 1
        reasons = []
        if hold_exists:
            reasons.append(hold_file)
        if ssh_active:
            reasons.append("active SSH session(s)")
        log_info(f"[SYNC] Extending wake by {step / 60.0:.1f} min (extension #{extensions}) due to: {', '.join(reasons)}.")
        _sleep(step)
    return extensions


def wait_until_sync_window_end(deadline_epoch, now_fn=None, sleep_fn=None, poll_s=30):
    """
    Keeps the SYNC SSH maintenance window open until `deadline_epoch` (start + sync_runtime).
    Returns total seconds waited.
    """
    _now = now_fn or time.time
    _sleep = sleep_fn or time.sleep
    rem = float(deadline_epoch) - float(_now())
    if rem <= 0:
        return 0.0
    log_info(
        f"[SYNC] Keeping SSH maintenance window open for {rem / 60.0:.1f} more min "
        f"(until {time.strftime('%H:%M:%S', time.localtime(deadline_epoch))})."
    )
    waited = 0.0
    while True:
        rem = float(deadline_epoch) - float(_now())
        if rem <= 0:
            break
        step = min(float(poll_s), rem)
        _sleep(step)
        waited += step
    return waited


def maybe_bootstrap_remote_node(
    settings,
    cron_expression,
    utc_off,
    next_epoch_time=None,
    hold_initial_ssh_window=False,
    hw=None,
):
    """
    One-time headless remote node bootstrap for unattended production deployment:
      - Ensures Wi-Fi/Ethernet is brought up and CSV Wi-Fi credentials are provisioned
      - Installs rclone, tailscale, Pi 5 watchdog, and logrotate via setup_remote_node.sh
      - Authenticates Tailscale with SSH enabled using CONTROL_ROOT/.tailscale_auth_key
        and deletes the one-time key file upon success
      - Optionally holds an initial 30-minute SSH check-in window (capped before next
        scheduled wake) so the operator can finish interactive rclone OAuth setup
    """
    auth_key_file = os.path.join(CONTROL_ROOT, ".tailscale_auth_key")
    marker_file = os.path.join(CONTROL_ROOT, "remote_node_bootstrapped.txt")

    if not settings.get("sync_enabled", False):
        return False

    if (
        read_control("remote_node_bootstrapped", "") == "done"
        and not os.path.isfile(auth_key_file)
        and shutil.which("tailscale")
        and shutil.which("rclone")
    ):
        return False

    log_section("BOOTSTRAP -- First-Boot Remote Node & Tailscale Provisioning")

    try:
        with open(BOOT_LOCK, "w") as f:
            f.write("bootstrapping\n")
    except (PermissionError, OSError):
        pass

    if hold_initial_ssh_window:
        stopcron()

    hw_obj = hw if hw is not None else globals().get("mothbox_hw")
    if hw_obj is not None:
        try:
            hw_obj.attract_off()
            hw_obj.rail_12v(False)
        except Exception as e:
            log_warn(f"[BOOTSTRAP] Could not force lights/12V off via mothbox_hw: {e}")

    iface_pref = settings.get("network_interface", "auto")
    selected_iface = select_and_bring_up_network(iface_pref, carrier_wait_s=3)
    log_info(f"[BOOTSTRAP] Network interface selected: {selected_iface} (configured={iface_pref})")

    if selected_iface == "wifi":
        handle_wifi_provisioning(settings.get("ssid", None), settings.get("wifipass", None), "SYNC")

    connected = wait_for_network_connectivity(timeout_s=90)
    if not connected:
        log_warn("[BOOTSTRAP] Internet not reachable yet -- keeping .tailscale_auth_key for next boot.")
        if not settings.get("enable_wifi", False):
            set_wifi_radio(False)
        return False

    sync_ntp_and_rtc(cron_expression, utc_off, settings)

    setup_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts", "setup_remote_node.sh")
    if os.path.exists(setup_script):
        log_info(f"[BOOTSTRAP] Running {setup_script} (installing rclone, tailscale, watchdog, logrotate)...")
        try:
            env = dict(os.environ)
            env["DEBIAN_FRONTEND"] = "noninteractive"
            res = subprocess.run(["bash", setup_script], env=env, check=False, timeout=480)
            if res.returncode == 0:
                log_ok("[BOOTSTRAP] setup_remote_node.sh completed.")
            else:
                log_warn(f"[BOOTSTRAP] setup_remote_node.sh exited with code {res.returncode}.")
        except Exception as e:
            log_warn(f"[BOOTSTRAP] setup_remote_node.sh failed: {e}")
    else:
        log_warn(f"[BOOTSTRAP] setup_remote_node.sh not found at {setup_script}")

    ensure_tailscaled_active()
    time.sleep(2.0)

    if os.path.isfile(auth_key_file):
        try:
            with open(auth_key_file, "r", encoding="utf-8") as kf:
                ts_key = kf.read().strip()
        except Exception as e:
            log_warn(f"[BOOTSTRAP] Failed to read {auth_key_file}: {e}")
            ts_key = ""

        box_name = str(read_control("name", "mothbox") or "mothbox")
        ts_host = "mothbox-" + (re.sub(r"[^a-z0-9-]+", "-", box_name.lower()).strip("-") or "node")

        if ts_key:
            log_info(f"[BOOTSTRAP] Authenticating Tailscale SSH as '{ts_host}'...")
            try:
                ts_res = subprocess.run(
                    ["tailscale", "up", "--ssh", f"--auth-key={ts_key}", f"--hostname={ts_host}"],
                    check=False,
                    timeout=90,
                )
                if ts_res.returncode == 0:
                    try:
                        os.remove(auth_key_file)
                    except OSError:
                        pass
                    atomic_update_kv(marker_file, "remote_node_bootstrapped", "done")
                    log_ok(f"[BOOTSTRAP] Tailscale SSH authenticated as '{ts_host}'; auth key removed.")
                else:
                    log_warn(f"[BOOTSTRAP] tailscale up returned code {ts_res.returncode} -- keeping auth key for retry.")
            except Exception as e:
                log_warn(f"[BOOTSTRAP] tailscale up failed: {e}")
    elif shutil.which("tailscale") and shutil.which("rclone"):
        atomic_update_kv(marker_file, "remote_node_bootstrapped", "done")

    if hold_initial_ssh_window:
        fresh_next = next_epoch_time
        try:
            fresh_next = calculate_next_event(cron_expression, utc_off, settings=settings)
            clear_wakeup_alarm()
            set_wakeup_alarm(fresh_next)
            log_ok(f"[BOOTSTRAP] Next wake re-armed: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(fresh_next))}")
        except Exception as e:
            log_warn(f"[BOOTSTRAP] Could not recompute next wake: {e}")

        deadline = time.time() + (30 * 60)
        if fresh_next:
            deadline = min(deadline, fresh_next - 180)

        if deadline > time.time() + 30:
            atomic_update_kv(os.path.join(CONTROL_ROOT, "mode.txt"), "mode", "SYNC")
            log_ok(
                f"[BOOTSTRAP] Holding initial SSH check-in window until "
                f"{time.strftime('%H:%M:%S', time.localtime(deadline))}."
            )
            wait_until_sync_window_end(deadline)
            max_ext = max(0, int((fresh_next - 120) - deadline)) if fresh_next else 3600
            wait_for_hold_awake_or_ssh(
                deadline,
                max_extension_s=min(3600, max_ext),
                increment_s=15 * 60,
            )
            atomic_update_kv(os.path.join(CONTROL_ROOT, "mode.txt"), "mode", "STANDBY")
        else:
            log_info("[BOOTSTRAP] Next scheduled wake is imminent -- skipping initial SSH hold window.")
    elif not settings.get("enable_wifi", False) and not os.path.exists(marker_file):
        set_wifi_radio(False)

    return True


def run_sync_session(settings, cron_expression, utc_off, bat20_volts, hw=None):
    """
    Executes the daytime SYNC mode workflow:
      - Keeps BOOT_LOCK present and pauses cron (`stopcron()`)
      - Forces attract_off() and rail_12v(False)
      - Writes mode="SYNC" to CONTROL_ROOT/mode.txt
      - Brings up network per `network_interface` and waits up to 90s for connectivity
      - Syncs NTP + hardware RTC (`hwclock -w`) and re-arms RTC wakeup
      - Verifies `tailscaled` is active
      - Guards heavy upload on `bat_20perVolts`
      - Invokes CloudSync.py
      - Keeps SSH maintenance window open for `sync_runtime` when battery is OK
      - Honors /tmp/mothbox_hold_awake and `who` SSH sessions in 15-min increments (+2h cap)
      - Calls run_shutdown_pi5(early_reason="sync_complete")
    """
    sync_start_epoch = time.time()
    log_section("SYNC MODE -- Daytime Remote Sync")

    # Ensure BOOT_LOCK stays present and cron is paused
    try:
        with open(BOOT_LOCK, "w") as f:
            f.write("syncing\n")
    except (PermissionError, OSError):
        pass
    stopcron()

    # Keep attractor lights and 12V rail off
    hw_obj = hw if hw is not None else globals().get("mothbox_hw")
    if hw_obj is not None:
        try:
            hw_obj.attract_off()
            hw_obj.rail_12v(False)
        except Exception as e:
            log_warn(f"[SYNC] Could not force lights/12V off via mothbox_hw: {e}")
    else:
        run_mode_script("/home/pi/Desktop/Mothbox/Attract_Off.py")

    atomic_update_kv(os.path.join(CONTROL_ROOT, "mode.txt"), "mode", "SYNC")
    log_ok("[SYNC] Mode set to SYNC; cron paused and capture locked out.")

    iface_pref = settings.get("network_interface", "auto")
    selected_iface = select_and_bring_up_network(iface_pref, carrier_wait_s=3)
    log_info(f"[SYNC] Network interface selected: {selected_iface} (configured={iface_pref})")

    if selected_iface == "wifi":
        _wifi_prov = globals().get("handle_wifi_provisioning")
        if callable(_wifi_prov):
            _wifi_prov(settings.get("ssid", None), settings.get("wifipass", None), "SYNC")

    connected = wait_for_network_connectivity(timeout_s=90)
    if connected:
        sync_ntp_and_rtc(cron_expression, utc_off, settings)
    else:
        log_warn("[SYNC] Proceeding without confirmed internet connectivity.")

    _bootstrap_fn = globals().get("maybe_bootstrap_remote_node")
    if callable(_bootstrap_fn):
        _bootstrap_fn(settings, cron_expression, utc_off, hold_initial_ssh_window=False, hw=hw_obj)

    ensure_tailscaled_active()

    bat_ok, v_now = check_sync_battery_ok(bat20_volts, hw=hw_obj)
    try:
        sync_runtime = max(1, int(settings.get("sync_runtime", 90)))
    except (ValueError, TypeError):
        sync_runtime = 90

    sync_deadline = sync_start_epoch + (sync_runtime * 60)

    if not bat_ok:
        log_warn(f"[SYNC] Battery voltage {v_now:.2f}V < bat_20perVolts ({bat20_volts:.2f}V) -- skipping heavy CloudSync upload.")
    else:
        cloudsync_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "CloudSync.py")
        if os.path.exists(cloudsync_path):
            log_info(f"[SYNC] Invoking CloudSync.py (sync_runtime={sync_runtime} min)...")
            try:
                res = subprocess.run(
                    [sys.executable, cloudsync_path, "--sync-runtime", str(sync_runtime)],
                    check=False,
                    timeout=max(60, sync_runtime * 60),
                )
                if res.returncode == 0:
                    log_ok("[SYNC] CloudSync.py completed successfully.")
                else:
                    log_warn(f"[SYNC] CloudSync.py exited with code {res.returncode}.")
            except subprocess.TimeoutExpired:
                log_warn(f"[SYNC] CloudSync.py exceeded {sync_runtime} min budget and was terminated.")
            except Exception as e:
                log_warn(f"[SYNC] Failed to run CloudSync.py: {e}")
        else:
            log_warn(f"[SYNC] CloudSync.py not found at {cloudsync_path} -- skipping cloud upload.")

        wait_until_sync_window_end(sync_deadline)

    wait_for_hold_awake_or_ssh(
        max(sync_deadline if bat_ok else time.time(), time.time()),
        max_extension_s=2 * 3600,
        increment_s=15 * 60,
    )
    run_shutdown_pi5(early_reason="sync_complete")


def update_csv_setting(filename, setting_name, new_value):
    rows = []
    fieldnames = []
    updated = False

    try:
        with open(filename, 'r', newline='') as csv_file:
            reader = csv.DictReader(csv_file)
            fieldnames = reader.fieldnames
            for row in reader:
                if row["SETTING"] == setting_name:
                    row["VALUE"] = str(new_value)
                    updated = True
                rows.append(row)
    except FileNotFoundError:
        print(f"Error: Could not find {filename} to update.")
        return

    if not updated:
        print(f"Warning: Setting '{setting_name}' not found in CSV.")
        return

    # Write to a temp file first, then atomically rename over the original
    tmp = filename + ".tmp"
    try:
        with open(tmp, 'w', newline='') as csv_file:
            writer = csv.DictWriter(csv_file, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)
            csv_file.flush()
            os.fsync(csv_file.fileno())
        os.replace(tmp, filename)
        print(f"Successfully updated {setting_name} to {new_value}.")
    except Exception as e:
        print(f"[!] Error writing updated CSV: {e}")
        # Clean up the temp file if something went wrong
        if os.path.exists(tmp):
            os.remove(tmp)

def read_control(key, default=None):
    # _resolve_read prefers the ext4 copy and falls back to the legacy
    # boot-partition one, so an upgrading box keeps its existing values and
    # the shipped read-only files are still found. See mothbox_paths.py.
    path = str(_resolve_read(os.path.join(CONTROL_ROOT, f"{key}.txt")))
    if not os.path.exists(path):
        return default
    vals = get_control_values(path)
    return vals.get(key, default)


def build_cron_expression(settings):
    minute  = settings.get("minute",  "0")
    hour    = settings.get("hour",    "20")
    weekday = settings.get("weekday", "1,2,3,4,5,6,7")
    return f"{minute} {hour} * * {weekday}"


def read_switch_schedule(switch_vals):
    """
    Reads the physical switches to determine the wake schedule.
    h00-h23 = hours 0-23
    d0-d6   = days of week (1-7 in cron format, 1=Monday)
    Runtime is always 59 mins, minute is always 0.
    """
    # Collect active hours
    # Note h00 = midnight (hour 0), h1-h23 = hours 1-23
    hour_map = {"h00": 0}
    for i in range(1, 24):
        hour_map[f"h{i}"] = i

    active_hours = []
    for switch_name, hour_val in hour_map.items():
        if int(switch_vals.get(switch_name, 0)) == 1:
            active_hours.append(hour_val)

    # Collect active days
    # d0=Sunday, d1=Monday ... d6=Saturday
    # Cron on this system uses 1=Monday...7=Sunday to match CSV weekday convention
    # Python weekday: Monday=0...Sunday=6
    # We'll store as cron-compatible: 1=Monday, 7=Sunday
    day_cron_map = {
        "d0": 7,  # Sunday -> 7
        "d1": 1,  # Monday -> 1
        "d2": 2,
        "d3": 3,
        "d4": 4,
        "d5": 5,
        "d6": 6,  # Saturday -> 6
    }

    active_days = []
    for switch_name, cron_day in day_cron_map.items():
        if int(switch_vals.get(switch_name, 0)) == 1:
            active_days.append(cron_day)

    # Fallback: if no hours or days selected, use safe defaults
    if not active_hours:
        print("Switch mode: no hours selected, defaulting to hour 20")
        active_hours = [19,21,23,2,4] # default schedule
    if not active_days:
        print("Switch mode: no days selected, defaulting to all days")
        active_days = [1, 2, 3, 4, 5, 6, 7]

    hour_str   = ",".join(str(h) for h in sorted(active_hours))
    weekday_str = ",".join(str(d) for d in sorted(active_days))

    print(f"Switch schedule -- hours: {hour_str}, days: {weekday_str}")

    return {
        "minute":  "0",
        "hour":    hour_str,
        "weekday": weekday_str,
        "runtime": 59,
    }

#~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~####
#                       Main Code
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~###

def log_section(title):
    """Prints a clearly delineated section header for the log."""
    width = 60
    print()
    print("=" * width)
    print(f"  [ {title} ]")
    print("=" * width)

def log_ok(msg):
    print(f"  \u2705 {msg}")

def log_warn(msg):
    print(f"  \u26a0\ufe0f  {msg}")

def log_info(msg):
    print(f"  \u2022  {msg}")



# Default module-level variables (populated during main execution)
rpiModel = 5
use_switch_schedule = False
switch_schedule = None
runtime = 59
utc_off = 0.0
mode = "ACTIVE"
try:
    from mothbox_paths import STATE_ROOT as _STATE_ROOT, resolve_read as _resolve_read, ensure_state_dir as _ensure_state_dir
    CONTROL_ROOT = str(_ensure_state_dir())
except Exception:
    CONTROL_ROOT = "/boot/firmware/mothbox_custom/system/controls"
    def _resolve_read(p):
        return p

if __name__ == "__main__":
    # Boot header -- printed before anything else so the log
    # boundary is always visible even if startup crashes early
    _boot_time = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print()
    print("\u2554" + "\u2550" * 58 + "\u2557")
    print("\u2551" + "       MOTHBOX SCHEDULER  \u2014  STARTING             " + "\u2551")
    print(f"\u2551  Boot time : {_boot_time:<44} \u2551")
    print("\u255a" + "\u2550" * 58 + "\u255d")

    # --- IMMEDIATE PROVISIONAL RTC ARMING ---
    # Latch the next scheduled wake into the PMIC RTC register immediately (<100ms).
    # If the system brownouts, resets, or crashes during hardware/display/network setup,
    # the hardware RTC comparator already has the next scheduled hour armed in silicon.
    provisional_next_epoch = arm_provisional_rtc_wakeup()

    try:
        log_section("STARTUP -- Hardware")

        rpiModel = None
        rpiModel = determinePiModel()

        if rpiModel == 4:
            log_warn("Pi 4 is not fully supported -- it cannot wake itself back up without a PiJuice.")
            log_info("Use an older image if you need Pi 4 support.")

        if rpiModel == 5:
            # --------------------------------------------------------------------
            # EEPROM provisioning -- delegated to eeprom_safe.py
            #
            # ensure_eeprom_configured() is gated by a persistent flag so it only
            # ever does real work once. If a change is needed it stages the update
            # and performs a CLEAN REBOOT to apply it (never a halt/wake-alarm
            # power-off), then verifies the live config on the next boot before
            # declaring success. This is what prevents the "reflash the bootloader"
            # corruption that happened when the old code staged a flash and then
            # powered off in the same boot.
            # --------------------------------------------------------------------
            eeprom_status = ensure_eeprom_configured()

            if eeprom_status == "rebooting":
                # A reboot has already been issued inside ensure_eeprom_configured().
                # Stop this boot's script here; the next boot will pick up from a
                # clean slate once the EEPROM flash has been applied.
                log_info("EEPROM update staged -- rebooting cleanly to apply. Exiting this boot.")
                sys.exit(0)
            elif eeprom_status == "ok":
                log_ok("EEPROM settings verified correct.")
            elif eeprom_status == "failed":
                log_warn("EEPROM flash did NOT take after repeated attempts -- error pattern "
                         "was blinked on the onboard LED. Continuing boot in a degraded state "
                         "(device may not fully power off on halt until this is resolved).")
            elif eeprom_status == "defer":
                log_info("First-boot filesystem resize not finished yet -- EEPROM check deferred "
                         "to a future boot.")

        # Which Mothbox is this? Detected every boot (an SD card can move between
        # boxes) and cached in controls/hardware.txt for every other script to read.
        # See mothbox_hw.py for how: the Pro PCB's I2C switch expanders are the tell.
        if mothbox_hw is not None:
            try:
                _hw = mothbox_hw.detect_hardware(write_cache=True, verbose=False)
                log_ok(f"Mothbox hardware: {_hw['hardware'].upper()}  (by {_hw['detected_by']}; "
                       f"i2c: {[hex(a) for a in _hw['i2c_found']] or 'none'}; "
                       f"voltage sensor: {_hw['voltage_sensor']}; light sensor: {_hw['light_sensor']})")
                if _hw["hardware"] == "diy":
                    log_info("DIY build: relay-HAT lights, OFF/DEBUG jumpers only, schedule from the CSV.")
                else:
                    # Pro PCB: Hold 3.3V sensor rail continuously energized while system is awake
                    # to prevent unpowered ESD diodes from clamping the I2C/SPI bus.
                    mothbox_hw.rail_3v3(True)
            except Exception as e:
                log_warn(f"Hardware detection failed ({e}); scripts will assume Mothbox Pro.")

        # Figuring out the controls and settings
        controlsFpath="/boot/firmware/mothbox_custom/system"
        # Control files live on the JOURNALED ext4 root now -- see mothbox_paths.py.
        # The FAT boot partition also holds config.txt and the kernel, so a power cut
        # mid-write there can leave a box that will not boot at all (Oct 2026).
        try:
            from mothbox_paths import STATE_ROOT as _STATE_ROOT, resolve_read as _resolve_read, ensure_state_dir as _ensure_state_dir
            CONTROL_ROOT = str(_ensure_state_dir())
        except Exception as _e:
            print(f"[Scheduler] mothbox_paths unavailable ({_e}); using the legacy boot-partition controls")
            CONTROL_ROOT = os.path.join(controlsFpath, "controls")
            def _resolve_read(p):
                return p
        os.makedirs(CONTROL_ROOT, exist_ok=True)

        if "--early-shutdown" in sys.argv:
            early_reason = read_control("early_shutdown_reason", "cli_request")
            log_section(f"EARLY SHUTDOWN -- Direct Request ({early_reason})")
            run_shutdown_pi5(early_reason=early_reason)
            sys.exit(0)

        # --------------------------------------------------------------------
        # Clean Flight & Crash Recovery Guard
        # --------------------------------------------------------------------
        shutdown_state_file = os.path.join(CONTROL_ROOT, "shutdown_state.txt")
        dirty_count_file = os.path.join(CONTROL_ROOT, "dirty_boot_count.txt")
        last_state = read_control("shutdown_state", "clean")
        if last_state != "clean":
            try:
                dirty_count = int(read_control("dirty_boot_count", "0")) + 1
            except Exception:
                dirty_count = 1
            atomic_update_kv(dirty_count_file, "dirty_boot_count", str(dirty_count))
            log_warn(f"⚠️  Previous shutdown was NOT clean (unclean crash count: {dirty_count}).")

            # Circuit breaker: prevent infinite rapid reboot loops from destroying battery
            if dirty_count >= 3:
                log_warn(f"[CRASH_CIRCUIT_BREAKER] {dirty_count} consecutive unclean crashes detected. "
                         f"Aborting session and entering deep sleep for 1 hour to prevent death loop.")
                run_shutdown_pi5_FAST(early_reason="consecutive_crash_circuit_breaker")
                sys.exit(0)

            # 1. Break brownout death loop if battery is depleted
            if mothbox_hw is not None:
                try:
                    pwr = mothbox_hw.read_power()
                    v_rec = float(pwr.get("voltage_v", -1))
                    if 0 < v_rec < 10.5:
                        log_warn(f"[CRASH_RECOVERY] Battery voltage is critically low ({v_rec:.2f}V < 10.5V). "
                                 f"Aborting active session to prevent PMIC brownout crash loop.")
                        atomic_update_kv(os.path.join(CONTROL_ROOT, "mode.txt"), "mode", "STANDBY")
                        run_script("/home/pi/Desktop/Mothbox/Diagnostics.py", "Standby_Check", show_output=True)
                        run_shutdown_pi5_FAST(early_reason="critical_battery_crash_recovery")
                        sys.exit(0)
                except Exception as e:
                    log_warn(f"[CRASH_RECOVERY] Battery voltage pre-check error ({e}) -- proceeding.")

            # 2. Heal read-only filesystem mounts if Linux protected corrupted drives
            try:
                if os.path.exists("/proc/mounts"):
                    with open("/proc/mounts", "r") as mf:
                        for line in mf:
                            parts = line.strip().split()
                            if len(parts) >= 4 and parts[1].startswith("/media/"):
                                opts = parts[3].split(",")
                                if "ro" in opts:
                                    dev_node = parts[0]
                                    mp_path = parts[1]
                                    log_warn(f"[CRASH_RECOVERY] {mp_path} mounted READ-ONLY after crash. Attempting remount rw...")
                                    subprocess.run(["sudo", "mount", "-o", "remount,rw", mp_path], check=False, timeout=10)
            except Exception as e:
                log_warn(f"[CRASH_RECOVERY] Mount check error ({e}).")

        # Arm crash detection for this boot: if power cuts unexpectedly, next boot detects it
        atomic_update_kv(shutdown_state_file, "shutdown_state", "dirty")

        # Safe defaults -- will be properly set after switch reading
        use_switch_schedule = False
        switch_schedule = {}

        usersettingsFpath="/boot/firmware/mothbox_custom/mothbox_settings.csv"




        log_section("STARTUP -- Configuration")

        settings = load_settings(usersettingsFpath)
        if settings is None:
            log_warn("CRITICAL: Could not load settings -- using built-in defaults.")
            settings = dict(SETTING_DEFAULTS)
            settings["newwifidetected"] = False

        # Unpack explicitly -- no hidden globals
        autoname        = settings["autoname"]
        manName         = settings["name"]
        manTimezone     = settings["timezone"]
        autoTime        = settings["autoSystemTime"]
        manTime         = settings["manualTime"]
        bat80           = settings["bat_80perVolts"]
        bat20           = settings["bat_20perVolts"]
        bat_Wh          = settings["bat_Wh"]
        bat_voltage     = settings["bat_voltage"]
        onlyflash       = settings["onlyflash"]
        newwifidetected = settings["newwifidetected"]
        runtime         = settings["runtime"]
        log_info(f"Loaded settings: {settings}")


        if manTimezone.startswith("right/"):
            log_warn("Timezone uses 'right/' prefix which includes leap seconds and will cause scheduling errors. Use a standard timezone name instead.")

        # Change the timezone in controls
        #set_timezone(controlsFpath, manTimezone)
        atomic_update_kv(os.path.join(CONTROL_ROOT, "timezone.txt"), "timezone", manTimezone)

        # Todo - make control values use backup control values in emergency they got corrupted
        #thecontrol_values = get_control_values(controlsFpath)


        # Check the timezone

        log_info(f"Timezone set to: {manTimezone} -- running TimezoneUpdater...")
        run_helper("/home/pi/Desktop/Mothbox/TimezoneUpdater.py", "TimezoneUpdater error")

        # See if we should manually set the time
        # Todo: fix the time setting algorithm
        # Set the time manually!
        if autoTime == "false":
            log_info("Time mode: MANUAL -- setting system clock from CSV value.")
            try:
                subprocess.run(["timedatectl", "set-ntp", "false"], check=False, timeout=5)
                subprocess.run([
                    "python3",
                    "/home/pi/Desktop/Mothbox/SetTimeandDate.py",
                    manTime
                ], check=False, timeout=10)
                update_csv_setting(usersettingsFpath, "autoSystemTime", "True")
            except Exception as e:
                log_warn(f"Manual time setting warning: {e}")
        else:
            log_info("Time mode: AUTO (NTP)")
            try:
                subprocess.run(["timedatectl", "set-ntp", "true"], check=False, timeout=5)
                os.system("sudo hwclock -w")
            except Exception as e:
                log_warn(f"NTP/RTC sync warning: {e} -- proceeding with existing RTC clock.")

        #Reset python's cached version of the time
        time.tzset()

        now = datetime.datetime.now()
        formatted_time = now.strftime("%Y-%m-%d %H:%M:%S")  # Adjust the format as needed

        log_ok(f"Confirmed time: {formatted_time}   (RPi model {rpiModel})")


        log_section("STARTUP -- Identity")
        log_info(f"Auto-name enabled: {autoname}")
        # Add option for people to manually set a name, but default to autoname made by pi5 serial number
        if(autoname=="true"):
            filename = "/home/pi/Desktop/Mothbox/wordlist.csv"  # Replace with your actual filename
            data = read_csv_into_lists(filename)

            # Access data by category (column name)
            animals = data["Animal2"]
            adjectives = data["Adjectives"]
            colors = data["Colors"]
            verbs = data["Verbs"]
            animales = data["Animales"]
            # print(animales)
            adjectivos = data["Adjectivos"]
            # print(adjectivos)
            verbos = data["Verbos"]
            # print(verbos)
            colores = data["Colores"]
            # print(colores)
            sustantivos = data["Sustantivos"]
            # print(sustantivos)

            # SetRaspberrypiName
            serial_number = get_serial_number()
            # 0 is english 1 is spanish 2 is either spanish or enlgish 3 is spanglish
            unique_name = generate_unique_name(serial_number, 3)
            log_ok(f"Device name (auto): {unique_name}")

            # Change it in controls
            #set_computerName("/boot/firmware/mothbox_custom/system/controls.txt", unique_name)
            atomic_update_kv(os.path.join(CONTROL_ROOT, "name.txt"), "name", unique_name)
        else:
          computerName=manName
          atomic_update_kv(os.path.join(CONTROL_ROOT, "name.txt"), "name", manName)  # <- add this
          log_ok(f"Device name (manual): {computerName}")

        # ---- End figure out name -----




        # -----Set MODE: CHECK THE PHYSICAL SWITCH on the GPIO PINS--------------------
        # -----CHECK THE PHYSICAL SWITCH on the GPIO PINS--------------------

        '''
        There are several possible modes that a Mothbox can be in
        Off: sw-Active=0 sw-Debug=0- Mothbox will turn off as soon as it can anytime it wakes (useful for charging)

        Active: sw-Active=1 -  it is currently running a session. Automatic routines go. Wifi stops after 5 mins to save energy.
        Standby: sw-Active=1 (but not time for session) - the mothbox pi is shut down, but during the next scheduled session it will become active

        Debug: sw-Debug=1 + sw-Active=1 ------------------ When the mothbox has power, it will wake up and not shut down until manually turned off. Automatic Cron routines will not run. Lights are default off. Wifi stays on.
        Party: sw-Debug=1 + sw-Active=1 + sw-C1=1 ----- subset of debug mode, but it runs a routine to just cycle all the lights
        *TODO ActiveQRProgram:sw-Debug=1+ sw-Active=1+sw-U1=1   -  the schedule gets set by using the camera to read a QR code - will need to turn debug off after


        *TODO HI Power: sw-ACtive=1 + sw-HI=1  - like ACTIVE but Assumption is connected not to battery, but unlimited power supply. Wifi stays on, attempts to upload photos to internet servers automatically.


        '''
        mode = "ACTIVE"

        # Update hardware switch snapshot
        run_script("/home/pi/Desktop/Mothbox/GetConfigSwitches.py", show_output=True)

        # Read switches snapshot
        switch_path = os.path.join(CONTROL_ROOT, "switches.txt")
        switch_vals = get_control_values(switch_path)

        sActive = int(switch_vals.get("Active", 1))
        sDebug  = int(switch_vals.get("Debug", 0))
        sC1     = int(switch_vals.get("C1", 0))
        sU1     = int(switch_vals.get("U1", 0))
        sHI     = int(switch_vals.get("HI", 0))



        log_info(f"Switches -- Active:{sActive}  Debug:{sDebug}  C1:{sC1}  U1:{sU1}  HI:{sHI}")

        # Initialize scheduling variables early so shutdown functions can safely reference them
        # even if called before the scheduling block is reached
        use_switch_schedule = (sU1 == 1)
        switch_schedule = {}
        source_type = "physical switches" if use_switch_schedule else "CSV settings"
        log_info(f"Schedule source: {source_type}")



        # Clear any transient early shutdown reason or abort counters on fresh boot
        for temp_f in ("early_shutdown_reason.txt", "consecutive_aborted_captures.txt"):
            fp = os.path.join(CONTROL_ROOT, temp_f)
            if os.path.exists(fp):
                try: os.remove(fp)
                except Exception: pass

        # Read UTC offset from new control layout
        utc_off = float(read_control("utc", 0))



        # ~~~~~~~~~~~~ Figuring out Scheduling Details ~~~~~~~~~~~~~~~~~~~~~~~~~~~~
        # ~~~~ Pi 5 specific things to change cron-like commands to the next UTC target


        log_section("CONFIGURATION -- Scheduling")

        switch_schedule = {}
        if use_switch_schedule:
            log_info("Schedule source: physical switches")
            switch_schedule = read_switch_schedule(switch_vals)
            minute  = switch_schedule["minute"]
            hour    = switch_schedule["hour"]
            weekday = switch_schedule["weekday"]
            runtime = switch_schedule["runtime"]
        else:
            log_info("Schedule source: CSV settings")
            minute  = settings.get("minute",  "0")
            hour    = settings.get("hour",    "20")
            weekday = settings.get("weekday", "1,2,3,4,5,6,7")
            runtime = int(settings.get("runtime", 58))

        photo_interval = int(settings.get("photo_interval", 1))
        atomic_update_kv(os.path.join(CONTROL_ROOT, "photo_interval.txt"), "photo_interval", photo_interval)
        settings.pop("photo_interval", None)  # don't let it pollute cron builder
        capture_mode = settings.get("capture_mode", "timelapse").strip().lower()
        if capture_mode not in ("timelapse", "burst"):
            capture_mode = "timelapse"
        atomic_update_kv(os.path.join(CONTROL_ROOT, "capture_mode.txt"), "capture_mode", capture_mode)
        burst_count = int(settings.get("burst_count", 8))
        atomic_update_kv(os.path.join(CONTROL_ROOT, "burst_count.txt"), "burst_count", burst_count)
        burst_interval_s = float(settings.get("burst_interval_s", 6.0))
        atomic_update_kv(os.path.join(CONTROL_ROOT, "burst_interval_s.txt"), "burst_interval_s", burst_interval_s)
        log_info(f"Capture mode: {capture_mode} (burst_count={burst_count}, burst_interval={burst_interval_s}s)")
        settings.pop("capture_mode", None)
        settings.pop("burst_count", None)
        settings.pop("burst_interval_s", None)
        log_info(f"Backup interval: {settings.get('backup_interval', 5)} min (read live by Backup_Files.py)")
        settings.pop("backup_interval", None)
        log_info(f"Hardware override in settings: {settings.get('hardware', 'auto')}")
        settings.pop("hardware", None)

        set_timings(minute, hour, weekday, runtime)
        settings.pop("runtime", None)  # safe delete, no KeyError


        if rpiModel == 4:
            log_warn("Pi 4 not supported -- device cannot wake itself.")

        # Normalize semicolons to commas for cron / schedule evaluation while preserving all settings keys
        for key, value in settings.items():
            if isinstance(value, str) and ";" in value:
                settings[key] = value.replace(";", ",")
        cron_source = (
            switch_schedule
            if use_switch_schedule
            else {
                "minute": settings.get("minute", "0"),
                "hour": settings.get("hour", "20"),
                "weekday": settings.get("weekday", "1,2,3,4,5,6,7"),
            }
        )
        cron_expression = build_cron_expression(cron_source)

        if rpiModel == 5:
            # don't need to modify the hours to UTC like we do for pijuice
            # Build Cron expression
            # The cron expression is made of five fields. Each field can have the following values.
            # minute (0-59) |	hour (0 - 23)	|day of the month (1 - 31)	| month (1 - 12)	| day of the week (0 - 6)

            log_info(f"Cron expression : {cron_expression}")
            log_info(f"UTC offset      : {utc_off}")

            next_epoch_time = calculate_next_event(cron_expression, utc_off, settings=settings)

            # Clear existing wakeup alarm (assuming sudo access)
            clear_wakeup_alarm()

        set_wakeup_alarm(next_epoch_time)
        log_ok(f"Next wakeup alarm set for: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(next_epoch_time))}")

        #-- End Scheduling complete, now set all the other settings




        log_section("CONFIGURATION -- Mode")

        if sActive == 0:
            mode = "OFF"
            log_info("Active switch is OFF -> mode: OFF")

        if mode == "OFF":
            atomic_update_kv(os.path.join(CONTROL_ROOT, "mode.txt"), "mode", mode)
            run_shutdown_pi5_FAST()
            quit()

        # If Active Switch is OFF, it should never make it past here


        #### Check ACtive Modes
        # Now check for subsets of Active Mode, like Party Mode or Debug
        # TODO

        if(sDebug==1):
            None
            mode="DEBUG"

        if(sDebug==1 and sC1==1):
            None
            mode="PARTY"

        #Temporarily disabling QR prog mode
        # ~ if(sDebug==1 and sU1==1):
            # ~ None
            # ~ mode="QR_PROG"


        if(sDebug==0 and sHI==1):
            None
            mode="HI_POW"

        log_ok(f"Mode determined: {mode}")
        # Write mode to controls.txt
        #set_Mode(controlsFpath, mode)
        atomic_update_kv(os.path.join(CONTROL_ROOT, "mode.txt"), "mode", mode)



        # TODO - Implement these modes I haven't coded for yet
        # for now, temp solution

        if mode=="HI_POW" or mode=="QR_PROG":
            mode="ACTIVE"
            atomic_update_kv(os.path.join(CONTROL_ROOT, "mode.txt"), "mode", mode)
            #set_Mode(controlsFpath, mode)
            log_info(f"Mode normalised to: {mode}")

        # ----- Mode kills desktop mode for everything but DEBUG and PARTY
        configure_display_for_mode(mode)

        _sched_check = switch_schedule if use_switch_schedule else settings
        is_sync_candidate = (
            mode == "ACTIVE"
            and not is_now_in_schedule(_sched_check, runtime)
            and is_now_in_sync_window(settings)
        )
        configure_wifi_for_mode(
            mode,
            settings.get("enable_wifi", False),
            network_interface=settings.get("network_interface", "auto"),
            defer_wifi_block=is_sync_candidate,
        )

        log_section("CONFIGURATION -- WiFi Provisioning")
        handle_wifi_provisioning(settings.get("ssid", None), settings.get("wifipass", None), mode)


        ####---- END MODE LOGIC----#



        #------ Camera Check -----------
        # Run for every mode except OFF (already quit() before reaching here).
        # The result is stored in camera_ok so the standby blink block below can
        # use it to choose between a normal 2-blink and a warning 8-blink.

        log_section("CONFIGURATION -- Camera")
        camera_ok = check_camera()
        # Record it where UpdateDisplay.py can see it, so a disconnected camera shows
        # as a banner on the e-paper instead of only as a blink pattern nobody is
        # there to count. TakePhoto.py rewrites this too if the camera dies mid-session.
        atomic_update_kv(os.path.join(CONTROL_ROOT, "camera.txt"), "camera", "ok" if camera_ok else "missing")
        cam_reboot_file = os.path.join(CONTROL_ROOT, "cam_reboot_attempted.txt")
        if not camera_ok:
            cam_reboot_tried = read_control("cam_reboot_attempted", "0")
            if cam_reboot_tried == "0" and mode != "OFF":
                log_warn("[Scheduler] Camera not detected on cold boot (possible sensor probe -121 glitch). "
                         "Attempting one-time warm reboot to re-probe CSI bus...")
                atomic_update_kv(cam_reboot_file, "cam_reboot_attempted", "1")
                time.sleep(2)
                os.system("sudo reboot")
                sys.exit(0)
            else:
                # Warn the human NOW, on every path, then carry on exactly as normal.
                # The check is advisory only: nothing downstream is gated on it, so if this
                # was a false positive the box still takes its photos. Better a needless
                # warning than a silent night of blank frames.
                log_warn("Camera not detected -- display banner set. "
                         "Photos will still be attempted normally in case this is a false alarm.")
                if mode == "OFF":
                    log_info("Mode is OFF -- skipping the 8-blink warning (nothing may light up in OFF).")
                else:
                    log_warn("Blinking the 8x camera warning.")
                    run_cmd("python3 /home/pi/Desktop/Mothbox/scripts/blink_standby.py 8 0.5")
        else:
            if os.path.exists(cam_reboot_file):
                try:
                    os.remove(cam_reboot_file)
                except Exception:
                    pass
        #------ End Camera Check -------

        # ------ Media Health Check -------
        log_section("LAUNCH -- Media Health Check")
        media_issue = check_media_health()
        if media_issue:
            log_warn(f"[Scheduler] Media check warning: {media_issue}")
            if camera_ok and mode != "OFF":
                # Blink distinct 5-blink warning so operator on deployment knows media needs attention
                run_cmd("python3 /home/pi/Desktop/Mothbox/scripts/blink_standby.py 5 0.2")
        else:
            log_ok("[Scheduler] Media health check OK: USB and SD verified.")
        # ------ End Media Health Check ---

        log_section("LAUNCH -- Schedule Check")

        if mode == "ACTIVE":
            schedule_to_check = switch_schedule if use_switch_schedule else settings
            if is_now_in_schedule(schedule_to_check, runtime):
                now_is_in_schedule = 1
                log_ok("Within schedule window -- staying awake.")
                maybe_bootstrap_remote_node(
                    settings,
                    cron_expression,
                    utc_off,
                    next_epoch_time=next_epoch_time,
                    hold_initial_ssh_window=False,
                    hw=mothbox_hw,
                )
            elif is_now_in_sync_window(settings):
                now_is_in_schedule = 0
                mode = "SYNC"
                run_sync_session(settings, cron_expression, utc_off, bat20, hw=mothbox_hw)
                quit()
            else:
                now_is_in_schedule = 0
                log_info("Outside schedule window -> entering STANDBY.")
                mode = "STANDBY"
                atomic_update_kv(os.path.join(CONTROL_ROOT, "mode.txt"), "mode", mode)
                # Blink FIRST. Someone is usually standing there waiting to know the
                # box is healthy, and the diagnostics below take several seconds they
                # would otherwise spend staring at a dark box. The log still gets
                # everything -- it just gets it after the human has their answer.
                # Only the "all good" blink here -- a missing camera already blinked its
                # 8x warning right after the check, on whichever path we took.
                if camera_ok:
                    run_cmd("python3 /home/pi/Desktop/Mothbox/scripts/blink_standby.py 2 0.125")

                maybe_bootstrap_remote_node(
                    settings,
                    cron_expression,
                    utc_off,
                    next_epoch_time=next_epoch_time,
                    hold_initial_ssh_window=True,
                    hw=mothbox_hw,
                )

                log_section("STANDBY -- Sensors & Diagnostics")
                run_script("/home/pi/Desktop/Mothbox/Diagnostics.py", "Standby_Check", show_output=True)
                run_shutdown_pi5_FAST()
                quit()

        log_section("CONFIGURATION -- Sensors & Diagnostics")
        run_script("/home/pi/Desktop/Mothbox/Diagnostics.py", "Startup_Check", show_output=True)


        log_section("LAUNCH -- GPS")
        if not settings.get("enable_gps", False):
            log_info("GPS disabled in settings (enable_gps=False) -- skipping.")
        else:
            _gps_devs = gps_devices_attached()
            if _gps_devs == 0:
                log_info("gpsd has no device attached -- skipping the GPS read (saves ~10s).")
            elif _gps_devs < 0:
                log_info("gpsd not reachable -- skipping the GPS read.")
            else:
                log_info(f"gpsd reports {_gps_devs} device(s) -- reading GPS, up to 10 seconds...")
                run_helper("/home/pi/Desktop/Mothbox/GPS.py", "GPS error")

        # Toggle a mode where the flash lights are always on
        #enable_onlyflash()



        # ~~~~~~~ Display ~~~~~~~~~~~~~~~~~~~~

        log_section("LAUNCH -- Display")
        if should_update_display("boot", settings, mode):
            if mothbox_hw is not None:
                try:
                    mothbox_hw.attract_off()
                    mothbox_hw.rail_12v(False)
                except Exception:
                    pass
            log_info("Quiescent delay (5s) for power rail and PMIC settling prior to ePaper update...")
            time.sleep(5.0)
            log_info("Updating ePaper display (if available)...")
            run_helper("/home/pi/Desktop/Mothbox/UpdateDisplay.py", "Display error")
        else:
            log_info(f"Skipping ePaper display update (epaper_mode={get_epaper_mode(settings)} in mode={mode}).")


        log_section("LAUNCH -- Final Mode")

        # NOTE: no "OFF" branch here. OFF is handled much earlier, in CONFIGURATION --
        # Mode, which shuts down and quit()s before this point, so a branch here could
        # never run.
        if mode == "DEBUG":
            log_ok("Mode is DEBUG -- wifi on, cron off, staying alive.")
            # Define the path to your script (replace 'path/to/script' with the actual path)
            debug_script_path = "/home/pi/Desktop/Mothbox/DebugMode.py"
            run_mode_script(debug_script_path)
            stopcron()
        elif mode == "PARTY":
            log_ok("Mode is PARTY -- lights cycling, wifi on.")
            # Define the path to your script (replace 'path/to/script' with the actual path)
            debug_script_path = "/home/pi/Desktop/Mothbox/DebugMode.py"
            run_mode_script(debug_script_path)

            party_script_path = "/home/pi/Desktop/Mothbox/Party.py"
            run_mode_script(party_script_path)
            stopcron()
        elif mode == "ACTIVE":
            log_ok("Mode is ACTIVE -- session running.")
            # Ensure attractor lights are switched on immediately for the session
            if mothbox_hw is not None:
                try:
                    mothbox_hw.attract_on()
                except Exception as e:
                    log_warn(f"Failed to turn attractor lights on via mothbox_hw: {e}")
            else:
                run_helper("/home/pi/Desktop/Mothbox/Attract_On.py", "Attract lights error")
        else:
            log_warn(f"Unrecognised mode: {mode}")



        ###------ Remove the Boot lock ----------#
        # Allow other scripts to be run by cron can be enabled. Run any time-sensitive sensor scripts before this (e.g. measure light)

        if os.path.exists(BOOT_LOCK):
            try:
                os.remove(BOOT_LOCK)
            except OSError:
                pass

        ###--------------------------------------###


        log_section("LAUNCH -- Session Timer")
        if runtime > 0 and mode not in ("DEBUG", "PARTY"):
            enable_shutdown()
            time.sleep(0.05)

            # Calculate actual runtime aligned to next scheduled wake slot
            effective_runtime = runtime
            if 'next_epoch_time' in locals() and next_epoch_time is not None:
                seconds_to_next = next_epoch_time - time.time()
                # If the next scheduled wake is within the normal gap (e.g. within 75 mins),
                # shut down at least 4 minutes before next wake so we don't collide with the wake alarm
                if 0 < seconds_to_next <= (runtime + 20) * 60:
                    aligned_mins = max(1.0, (seconds_to_next / 60.0) - 4.0)
                    if aligned_mins < runtime:
                        log_info(f"Session aligned to next wake boundary: running for {aligned_mins:.1f} min instead of {runtime} min.")
                        effective_runtime = aligned_mins

            log_info(f"Session will run for {effective_runtime:.1f} minute(s) then shut down.")
            schedule_shutdown(effective_runtime)
        else:
            log_info("No shutdown scheduled -- running indefinitely.")
    except Exception as e:
        import traceback
        tb_str = traceback.format_exc()
        log_warn(f"💥 CRITICAL STARTUP EXCEPTION: {e}\n{tb_str}")

        # Clear BOOT_LOCK so TakePhoto or other processes are not locked out
        if os.path.exists(BOOT_LOCK):
            try:
                os.remove(BOOT_LOCK)
            except Exception:
                pass

        # Ensure provisional RTC wake alarm is armed before halting
        try:
            arm_provisional_rtc_wakeup()
        except Exception:
            pass

        log_warn("[CRASH_TRAP] Halting into deep sleep to prevent battery drain from unhandled crash.")
        try:
            run_shutdown_pi5_FAST(early_reason=f"startup_crash_{type(e).__name__}")
        except Exception as shut_err:
            log_warn(f"[CRASH_TRAP] Fast shutdown failed ({shut_err}) -- issuing emergency system halt.")
            os.system("sudo shutdown -h now")
