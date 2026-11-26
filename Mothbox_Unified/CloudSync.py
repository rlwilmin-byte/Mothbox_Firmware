#!/usr/bin/env python3
"""
CloudSync.py -- Unattended cloud backup, verified storage pruning, and daily
health reporting for long-term remote Mothbox deployments.

Design invariants:
  - Never uses `rclone move`. All uploads use `rclone copy` with bounded flags.
  - Never deletes any local photo folder unless `rclone check <local> <remote>
    --one-way` (size + hash verification, NEVER `--size-only`) exits 0.
  - Stops starting new transfers ~10 minutes before `sync_runtime` expires so
    Scheduler.py can complete post-sync diagnostics and clean RTC halt.
  - Avoids hard dependency on `psutil` (falls back to `/proc/mounts` +
    `os.statvfs`) and never imports `readCPUTemperature.py` (reads sysfs
    directly).
"""

import argparse
import atexit
import csv
import fcntl
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import types
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

try:
    import psutil
except ImportError:
    psutil = None

# Ensure Mothbox_Unified directory is importable regardless of cwd
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

try:
    import mothbox_paths
    STATE_ROOT = mothbox_paths.STATE_ROOT
    LEGACY_ROOT = mothbox_paths.LEGACY_ROOT
    DEFAULT_SETTINGS_CSV = mothbox_paths.SETTINGS_CSV
    resolve_read = mothbox_paths.resolve_read
except Exception:
    mothbox_paths = None
    STATE_ROOT = Path("/var/lib/mothbox/state")
    LEGACY_ROOT = Path("/boot/firmware/mothbox_custom/system/controls")
    DEFAULT_SETTINGS_CSV = Path("/boot/firmware/mothbox_custom/mothbox_settings.csv")

    def resolve_read(path):
        p = Path(path)
        if p.exists():
            return p
        legacy = LEGACY_ROOT / p.name
        if legacy.exists():
            return legacy
        return p

try:
    import mothbox_hw
except Exception:
    mothbox_hw = None


LOG_DIR = Path("/home/pi/Desktop/Mothbox/logs")
DEFAULT_LOG_FILE = LOG_DIR / "CloudSync_log.txt"
MAX_LOG_SIZE_MB = 200
TRIM_KEEP_MB = 10

PHOTOS_DIR = Path("/home/pi/Desktop/Mothbox/photos")
PHOTOS_BACKEDUP_DIR = Path("/home/pi/Desktop/Mothbox/photos_backedup")
LOCK_CANDIDATES = (
    Path("/run/mothbox_cloudsync.lock"),
    Path("/tmp/mothbox_cloudsync.lock"),
)

SHUTDOWN_BUFFER_SECONDS = 10 * 60

RCLONE_CONFIG_CANDIDATES = (
    Path("/root/.config/rclone/rclone.conf"),
    Path("/home/pi/.config/rclone/rclone.conf"),
)

RCLONE_COMMON_FLAGS = [
    "--transfers", "4",
    "--checkers", "8",
    "--retries", "5",
    "--low-level-retries", "10",
    "--timeout", "60s",
    "--contimeout", "30s",
    "--stats-one-line",
]


def _is_readable_file(path_obj):
    try:
        return path_obj.is_file() and os.access(path_obj, os.R_OK)
    except OSError:
        return False


def resolve_rclone_config(env=None, candidates=None):
    """
    Resolve an explicit rclone.conf path when CloudSync runs as root via Scheduler cron
    while an operator may have configured `rclone config` as user `pi`.
    Returns None if no accessible candidate file exists so rclone uses its built-in default.
    """
    env_map = os.environ if env is None else env
    env_cfg = (env_map.get("RCLONE_CONFIG") or "").strip()
    if env_cfg and _is_readable_file(Path(env_cfg)):
        return env_cfg
    for candidate in (RCLONE_CONFIG_CANDIDATES if candidates is None else candidates):
        p = Path(candidate)
        if _is_readable_file(p):
            return str(p)
    return None

PHOTO_EXTENSIONS = {".jpg", ".jpeg", ".png", ".dng", ".raw", ".tif", ".tiff"}
DAY_FOLDER_RE = re.compile(r"(\d{4}-\d{2}-\d{2})$")

DEFAULT_SETTINGS = {
    "rclone_remote": "gdrive:Mothbox",
    "sync_runtime": 90,
    "local_retention_days": 5,
    "disk_prune_threshold_pct": 80.0,
    "notify_url": "",
    "bat_20perVolts": 21.0,
}

NOW_BITS = {
    0: "under-voltage",
    1: "freq capped",
    2: "throttled",
    3: "soft temp limit",
}
SINCE_BOOT_BITS = {bit + 16: name for bit, name in NOW_BITS.items()}


class Tee:
    """Duplicate writes to multiple output streams."""

    def __init__(self, *streams):
        self.streams = streams

    def write(self, data):
        for s in self.streams:
            try:
                s.write(data)
                s.flush()
            except Exception:
                pass

    def flush(self):
        for s in self.streams:
            try:
                s.flush()
            except Exception:
                pass


def check_and_truncate_log(log_file_path, max_mb=MAX_LOG_SIZE_MB, keep_mb=TRIM_KEEP_MB):
    """Trim log file in place if it exceeds max_mb, retaining the latest keep_mb."""
    p = Path(log_file_path)
    if not p.exists():
        return
    size_mb = p.stat().st_size / (1024 * 1024)
    if size_mb > max_mb:
        print(f"[LOG] {p.name} is {size_mb:.1f} MB -- trimming...")
        keep_bytes = keep_mb * 1024 * 1024
        with open(p, "rb") as f:
            f.seek(0, os.SEEK_END)
            total = f.tell()
            if total > keep_bytes:
                f.seek(-keep_bytes, os.SEEK_END)
            else:
                f.seek(0)
            data = f.read()
        with open(p, "wb") as f:
            f.write(b"--- LOG TRIMMED: older entries removed ---\n\n")
            f.write(data)
        print(f"[LOG] Old log data removed, kept last {keep_mb} MB.\n")


def setup_logging(log_dir=None, log_file=None):
    """Initialize Mothbox Tee logging to CloudSync_log.txt."""
    log_dir = Path(LOG_DIR if log_dir is None else log_dir)
    log_file = Path((log_dir / "CloudSync_log.txt") if log_file is None else log_file)
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        check_and_truncate_log(log_file)
        fh = open(log_file, "a", encoding="utf-8", buffering=1)
        orig_out, orig_err = sys.stdout, sys.stderr
        sys.stdout = Tee(orig_out, fh)
        sys.stderr = Tee(orig_err, fh)

        def _close():
            try:
                sys.stdout = orig_out
                sys.stderr = orig_err
                fh.close()
            except Exception:
                pass

        atexit.register(_close)
        return fh
    except OSError as e:
        print(f"[CloudSync] WARNING: Could not open log file {log_file}: {e}")
        return None


def acquire_lock(candidates=None):
    """Acquire non-blocking exclusive flock to prevent concurrent CloudSync runs."""
    if candidates is None:
        candidates = LOCK_CANDIDATES
    for candidate in candidates:
        p = Path(candidate)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            fh = open(p, "w", encoding="utf-8")
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, OSError):
                fh.close()
                return None, p
            fh.write(f"{os.getpid()}\n")
            fh.flush()
            return fh, p
        except OSError:
            continue
    return None, None


def release_lock(fh):
    """Release previously acquired flock handle."""
    if fh is None:
        return
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        fh.close()
    except Exception:
        pass


def _open_csv_robust(filename):
    """Open a potentially Excel-saved CSV handling UTF-8 BOM and CRLF/Latin-1."""
    for encoding in ("utf-8-sig", "utf-8", "latin-1", "cp1252"):
        f = None
        try:
            f = open(filename, newline="", encoding=encoding)
            f.read(512)
            f.seek(0)
            return f
        except (UnicodeDecodeError, LookupError):
            if f is not None:
                try:
                    f.close()
                except Exception:
                    pass
    return open(filename, newline="", encoding="utf-8", errors="replace")


def load_cloudsync_settings(csv_path=None):
    """Load CloudSync-relevant settings from mothbox_settings.csv with safe defaults."""
    settings = dict(DEFAULT_SETTINGS)
    p = Path(DEFAULT_SETTINGS_CSV if csv_path is None else csv_path)
    if not p.exists():
        print(f"[CloudSync] Settings CSV not found at {p}; using defaults.")
        return settings

    try:
        with _open_csv_robust(p) as f:
            reader = csv.DictReader(f)
            if not reader.fieldnames:
                return settings
            reader.fieldnames = [
                h.strip().lstrip("\ufeff").upper() for h in reader.fieldnames
            ]
            if "SETTING" not in reader.fieldnames or "VALUE" not in reader.fieldnames:
                print(f"[CloudSync] Malformed CSV header in {p}; using defaults.")
                return settings

            for row in reader:
                if not any(v and v.strip() for v in row.values()):
                    continue
                key = (row.get("SETTING") or "").strip().lstrip("\ufeff")
                val = (row.get("VALUE") or "").strip()
                if not key:
                    continue
                try:
                    if key == "rclone_remote":
                        if val:
                            settings["rclone_remote"] = val
                    elif key == "sync_runtime":
                        sr = int(val)
                        if 1 <= sr <= 360:
                            settings["sync_runtime"] = sr
                        else:
                            print(
                                f"[CloudSync] WARNING: sync_runtime={sr} outside 1-360, "
                                f"using {DEFAULT_SETTINGS['sync_runtime']}"
                            )
                            settings["sync_runtime"] = DEFAULT_SETTINGS["sync_runtime"]
                    elif key == "local_retention_days":
                        lrd = int(val)
                        if lrd >= 0:
                            settings["local_retention_days"] = lrd
                        else:
                            print(
                                f"[CloudSync] WARNING: local_retention_days={lrd} < 0, "
                                f"using {DEFAULT_SETTINGS['local_retention_days']}"
                            )
                            settings["local_retention_days"] = DEFAULT_SETTINGS["local_retention_days"]
                    elif key == "disk_prune_threshold_pct":
                        pct = float(val)
                        if 1.0 <= pct <= 100.0:
                            settings["disk_prune_threshold_pct"] = pct
                        else:
                            print(
                                f"[CloudSync] WARNING: disk_prune_threshold_pct={pct} outside 1-100, "
                                f"using {DEFAULT_SETTINGS['disk_prune_threshold_pct']}"
                            )
                            settings["disk_prune_threshold_pct"] = DEFAULT_SETTINGS["disk_prune_threshold_pct"]
                    elif key == "notify_url":
                        settings["notify_url"] = val
                    elif key == "bat_20perVolts":
                        settings["bat_20perVolts"] = float(val)
                except (ValueError, TypeError):
                    print(f"[CloudSync] WARNING: Invalid value '{val}' for '{key}'; keeping default {settings.get(key)}")
    except Exception as e:
        print(f"[CloudSync] WARNING: Failed to read settings CSV {p}: {e}; using defaults.")

    return settings


def _read_kv_file(path, key, default=""):
    """Read `key=value` or bare single-line value from a Mothbox state file."""
    p = Path(resolve_read(path))
    if not p.exists():
        return default
    try:
        text = p.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return default
    if not text:
        return default
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            if k.strip() == key:
                val = v.strip()
                return val if val else default
        else:
            return line
    return default


def resolve_box_name(state_root=None):
    """Resolve Mothbox name from state/name.txt with hostname fallback."""
    if state_root is None:
        state_root = STATE_ROOT
    name = _read_kv_file(Path(state_root) / "name.txt", "name", "").strip()
    if name and name.lower() != "errorname":
        return name
    hostname = socket.gethostname().strip()
    return hostname or "mothbox"


def get_storage_info(path):
    """Return (total_bytes, available_bytes) for a filesystem path via os.statvfs."""
    try:
        st = os.statvfs(str(path))
        total = st.f_blocks * st.f_bsize
        avail = st.f_bavail * st.f_bsize
        return total, avail
    except OSError:
        return 0, 0


def get_disk_usage_pct(path):
    """Return used percentage (0.0 - 100.0) for the filesystem hosting path."""
    try:
        usage = shutil.disk_usage(str(path))
        if usage.total <= 0:
            return 0.0
        return round((usage.used / usage.total) * 100.0, 2)
    except OSError:
        total, avail = get_storage_info(path)
        if total <= 0:
            return 0.0
        return round(((total - avail) / total) * 100.0, 2)


def _unescape_mount_path(raw):
    """Decode octal escapes used in /proc/mounts (e.g. \\040 for space)."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), raw)


def _iter_partitions_proc_mounts(proc_mounts_path="/proc/mounts"):
    """Fallback partition enumerator parsing /proc/mounts without psutil."""
    parts = []
    p = Path(proc_mounts_path)
    if not p.exists():
        return parts
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                fields = line.split()
                if len(fields) < 3:
                    continue
                device = _unescape_mount_path(fields[0])
                mountpoint = _unescape_mount_path(fields[1])
                parts.append((device, mountpoint))
    except OSError:
        pass
    return parts


def discover_external_mounts(proc_mounts_path="/proc/mounts"):
    """
    Discover active external USB storage mounts under /media, /mnt, or /run/media.
    Ignores internal SD card devices (mmcblk) and 0-byte ghost mounts.
    Returns dict: {Path(mountpoint): (total_bytes, available_bytes)}.
    """
    disks = {}
    entries = []
    if psutil is not None:
        try:
            for part in psutil.disk_partitions(all=False):
                entries.append((part.device, part.mountpoint))
        except Exception as e:
            print(f"[CloudSync] psutil.disk_partitions failed ({e}); falling back to /proc/mounts")
            entries = _iter_partitions_proc_mounts(proc_mounts_path)
    else:
        entries = _iter_partitions_proc_mounts(proc_mounts_path)

    for device, mp in entries:
        if not (mp.startswith("/media") or mp.startswith("/mnt") or mp.startswith("/run/media")):
            continue
        if "mmcblk" in device:
            continue
        p = Path(mp)
        if not p.is_dir():
            continue
        total_size, avail_size = get_storage_info(p)
        if total_size > 0:
            disks[p] = (total_size, avail_size)
    return disks


def parse_day_folder_date(folder_name):
    """Extract and validate YYYY-MM-DD date from `<box>_YYYY-MM-DD` or `YYYY-MM-DD`."""
    m = DAY_FOLDER_RE.search(folder_name)
    if not m:
        return None
    date_str = m.group(1)
    try:
        return datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        return None


def build_remote_day_dir(rclone_remote, box_name, day_date):
    """Build `<rclone_remote>/<box_name>/photos/<YYYY-MM-DD>/`."""
    remote = rclone_remote.rstrip("/")
    date_str = day_date.strftime("%Y-%m-%d") if isinstance(day_date, date) else str(day_date)
    return f"{remote}/{box_name}/photos/{date_str}/"


def discover_day_folders(
    box_name,
    rclone_remote,
    photos_dir=None,
    photos_backedup_dir=None,
    external_mounts=None,
):
    """
    Scan SD (`photos/`, `photos_backedup/`) and USB (`photos_backup_<box>/`, `photos/`)
    for dated photo folders (`<box>_YYYY-MM-DD` or `YYYY-MM-DD`).

    Returns list of dicts sorted newest-first:
      {
        "path": Path,
        "date": date,
        "date_str": "YYYY-MM-DD",
        "source": str,
        "volume_root": Path,
        "is_sd": bool,
        "remote_dir": str,
      }
    """
    if photos_dir is None:
        photos_dir = PHOTOS_DIR
    if photos_backedup_dir is None:
        photos_backedup_dir = PHOTOS_BACKEDUP_DIR
    if external_mounts is None:
        external_mounts = discover_external_mounts()

    candidate_roots = [
        (Path(photos_dir), Path(photos_dir), "sd_photos", True),
        (Path(photos_backedup_dir), Path(photos_backedup_dir), "sd_backedup", True),
    ]
    for mount_path in sorted(external_mounts.keys()):
        mp = Path(mount_path)
        candidate_roots.append((mp / f"photos_backup_{box_name}", mp, "usb_backup", False))
        candidate_roots.append((mp / "photos", mp, "usb_photos", False))

    seen_real_dirs = set()
    folders = []

    for root_dir, volume_root, source_label, is_sd in candidate_roots:
        if not root_dir.is_dir():
            continue
        try:
            children = sorted(root_dir.iterdir())
        except OSError:
            continue
        for entry in children:
            if not entry.is_dir():
                continue
            real = os.path.realpath(entry)
            if real in seen_real_dirs:
                continue
            day_dt = parse_day_folder_date(entry.name)
            if day_dt is None:
                continue
            seen_real_dirs.add(real)
            folders.append({
                "path": entry,
                "date": day_dt,
                "date_str": day_dt.strftime("%Y-%m-%d"),
                "source": source_label,
                "volume_root": volume_root,
                "is_sd": is_sd,
                "remote_dir": build_remote_day_dir(rclone_remote, box_name, day_dt),
            })

    folders.sort(key=lambda item: (item["date"], str(item["path"])), reverse=True)
    return folders


def count_photos_in_dir(folder_path):
    """Count image files recursively inside a day folder."""
    p = Path(folder_path)
    if not p.is_dir():
        return 0
    count = 0
    try:
        for root, _dirs, files in os.walk(p):
            for fname in files:
                if Path(fname).suffix.lower() in PHOTO_EXTENSIONS:
                    count += 1
    except OSError:
        pass
    return count


def count_last_night_photos(day_folders, reference_date=None):
    """Count unique photo filenames from yesterday's nocturnal session across SD + USB."""
    if reference_date is None:
        reference_date = date.today()
    target_date = reference_date - timedelta(days=1)
    seen_names = set()
    total_fallback = 0
    for item in day_folders:
        if item["date"] != target_date:
            continue
        p = Path(item["path"])
        if not p.is_dir():
            continue
        try:
            for root, _dirs, files in os.walk(p):
                for fname in files:
                    if Path(fname).suffix.lower() in PHOTO_EXTENSIONS:
                        seen_names.add(fname)
                        total_fallback += 1
        except OSError:
            pass
    return len(seen_names) if seen_names else total_fallback


def _parse_rclone_transferred(output_text):
    """Best-effort parse of transferred file count from rclone --stats-one-line output."""
    if not output_text:
        return None
    matches = re.findall(r"Transferred:\s*(\d+)\s*/\s*(\d+)", output_text)
    if not matches:
        return None
    try:
        return int(matches[-1][0])
    except (ValueError, IndexError):
        return None


def build_rclone_copy_cmd(local_src, remote_dst, dry_run=False, rclone_config=None):
    """Construct `rclone copy` command with required resilience flags (NEVER `move`)."""
    cmd = ["rclone", "copy", str(local_src), remote_dst] + list(RCLONE_COMMON_FLAGS)
    if rclone_config:
        cmd.extend(["--config", str(rclone_config)])
    if dry_run:
        cmd.append("--dry-run")
    return cmd


def sync_folders_and_logs(
    day_folders,
    rclone_remote,
    box_name,
    sync_runtime_minutes,
    logs_dir=None,
    dry_run=False,
    start_time=None,
    now_fn=None,
    run_fn=None,
    rclone_config=None,
):
    """
    Sync discovered photo day-folders (newest first) and `/home/pi/Desktop/Mothbox/logs/`
    using `rclone copy`, stopping new transfers 10 minutes before `sync_runtime` expires.
    """
    if logs_dir is None:
        logs_dir = LOG_DIR
    if now_fn is None:
        now_fn = time.monotonic
    if run_fn is None:
        run_fn = subprocess.run
    if start_time is None:
        start_time = now_fn()

    transfer_budget_s = max(0, int(sync_runtime_minutes) * 60 - SHUTDOWN_BUFFER_SECONDS)
    transfer_deadline = start_time + transfer_budget_s

    uploaded_count = 0
    pending_count = 0
    synced_folders = []
    failed_folders = []
    skipped_due_to_budget = []
    warnings = []
    budget_exhausted = False

    for folder in day_folders:
        local_dir = folder["path"]
        remote_dir = folder["remote_dir"]
        file_count = count_photos_in_dir(local_dir)
        remaining_s = transfer_deadline - now_fn()
        if remaining_s <= 0:
            budget_exhausted = True
            pending_count += file_count
            skipped_due_to_budget.append(str(local_dir))
            continue

        cmd = build_rclone_copy_cmd(local_dir, remote_dir, dry_run=dry_run, rclone_config=rclone_config)
        print(f"[CloudSync] Syncing {local_dir} -> {remote_dir} (budget remaining: {remaining_s:.0f}s)")
        try:
            res = run_fn(
                cmd,
                capture_output=True,
                text=True,
                timeout=max(1.0, remaining_s),
            )
            combined_out = (res.stdout or "") + "\n" + (res.stderr or "")
            if res.returncode == 0:
                synced_folders.append(folder)
                parsed = _parse_rclone_transferred(combined_out)
                uploaded_count += parsed if parsed is not None else file_count
            else:
                failed_folders.append(str(local_dir))
                pending_count += file_count
                err_tail = (res.stderr or res.stdout or f"exit {res.returncode}").strip().splitlines()[-1:]
                warnings.append(f"rclone copy failed for {local_dir.name}: {err_tail[0] if err_tail else res.returncode}")
        except subprocess.TimeoutExpired:
            budget_exhausted = True
            pending_count += file_count
            failed_folders.append(str(local_dir))
            warnings.append(f"Transfer deadline reached while syncing {local_dir.name}")
            break
        except FileNotFoundError:
            pending_count += file_count
            failed_folders.append(str(local_dir))
            warnings.append("rclone binary not found")
            break
        except Exception as e:
            pending_count += file_count
            failed_folders.append(str(local_dir))
            warnings.append(f"rclone copy error for {local_dir.name}: {e}")

    if budget_exhausted:
        warnings.append(
            f"Stopped starting new transfers at 10-min shutdown buffer ({len(skipped_due_to_budget)} folder(s) deferred)"
        )

    # Sync logs directory if within transfer deadline
    logs_path = Path(logs_dir)
    logs_synced = False
    if logs_path.is_dir():
        remaining_s = transfer_deadline - now_fn()
        if remaining_s > 0:
            remote_logs = f"{rclone_remote.rstrip('/')}/{box_name}/logs/"
            cmd = build_rclone_copy_cmd(logs_path, remote_logs, dry_run=dry_run, rclone_config=rclone_config)
            print(f"[CloudSync] Syncing logs {logs_path} -> {remote_logs}")
            try:
                res = run_fn(cmd, capture_output=True, text=True, timeout=max(1.0, remaining_s))
                logs_synced = (res.returncode == 0)
                if not logs_synced:
                    warnings.append(f"Logs sync failed (exit {res.returncode})")
            except subprocess.TimeoutExpired:
                warnings.append("Transfer deadline reached while syncing logs")
            except FileNotFoundError:
                if "rclone binary not found" not in warnings:
                    warnings.append("rclone binary not found")
            except Exception as e:
                warnings.append(f"Logs sync error: {e}")
        else:
            warnings.append("Skipped logs sync due to 10-min shutdown buffer")

    return {
        "uploaded_count": uploaded_count,
        "pending_count": pending_count,
        "synced_folders": synced_folders,
        "failed_folders": failed_folders,
        "skipped_due_to_budget": skipped_due_to_budget,
        "logs_synced": logs_synced,
        "warnings": warnings,
    }


def verify_remote_folder(local_dir, remote_dir, run_fn=None, timeout_s=300, rclone_config=None):
    """
    Verify every file in `local_dir` matches `remote_dir` (size + hash) via
    `rclone check <local_dir> <remote_dir> --one-way`. Never passes `--size-only`.
    Returns True ONLY when exit code == 0.
    """
    if run_fn is None:
        run_fn = subprocess.run
    cmd = ["rclone", "check", str(local_dir), remote_dir, "--one-way"]
    if rclone_config:
        cmd.extend(["--config", str(rclone_config)])
    try:
        res = run_fn(cmd, capture_output=True, text=True, timeout=timeout_s)
        if res.returncode == 0:
            return True
        print(f"[CloudSync] Verification FAILED (exit {res.returncode}) for {local_dir} -> {remote_dir}")
        return False
    except Exception as e:
        print(f"[CloudSync] Verification ERROR for {local_dir}: {e}")
        return False


def _delete_folder(path):
    """Delete a verified local day folder."""
    shutil.rmtree(str(path))


def prune_verified_folders(
    day_folders,
    local_retention_days,
    disk_prune_threshold_pct,
    reference_date=None,
    dry_run=False,
    run_fn=None,
    disk_usage_fn=None,
    delete_fn=None,
    rclone_config=None,
):
    """
    Two-phase verified pruning:
      Phase A: Prune folders strictly older than `local_retention_days` ONLY after
               `rclone check <local> <remote> --one-way` exits 0.
      Phase B: For any volume exceeding `disk_prune_threshold_pct`, prune remaining
               folders oldest-first (even if younger than `local_retention_days`)
               ONLY after `rclone check ... --one-way` exits 0, until usage drops
               at or below `disk_prune_threshold_pct`.
    Never deletes unverified data.
    """
    if run_fn is None:
        run_fn = subprocess.run
    if disk_usage_fn is None:
        disk_usage_fn = get_disk_usage_pct
    if delete_fn is None:
        delete_fn = _delete_folder
    if reference_date is None:
        reference_date = date.today()

    age_cutoff = reference_date - timedelta(days=int(local_retention_days))
    pruned_paths = []
    skipped_unverified = []
    warnings = []
    deleted_set = set()

    # Oldest-first ordering for safe pruning
    oldest_first = sorted(day_folders, key=lambda item: (item["date"], str(item["path"])))

    # Phase A: Age-based retention pruning
    for folder in oldest_first:
        local_dir = folder["path"]
        if not Path(local_dir).exists():
            continue
        if folder["date"] >= age_cutoff:
            continue

        if verify_remote_folder(local_dir, folder["remote_dir"], run_fn=run_fn, rclone_config=rclone_config):
            if dry_run:
                print(f"[CloudSync] [DRY-RUN] Verified aged folder eligible for prune: {local_dir}")
                pruned_paths.append(str(local_dir))
                deleted_set.add(str(local_dir))
            else:
                try:
                    delete_fn(local_dir)
                    print(f"[CloudSync] Pruned verified aged folder: {local_dir}")
                    pruned_paths.append(str(local_dir))
                    deleted_set.add(str(local_dir))
                except OSError as e:
                    warnings.append(f"Failed to delete verified folder {local_dir}: {e}")
        else:
            skipped_unverified.append(str(local_dir))
            warnings.append(f"Unverified folder kept (age prune skipped): {local_dir.name}")

    # Phase B: Disk-pressure oldest-first verified pruning
    volumes_seen = []
    for folder in oldest_first:
        vr = folder["volume_root"]
        if vr not in volumes_seen:
            volumes_seen.append(vr)

    for volume_root in volumes_seen:
        current_pct = disk_usage_fn(volume_root)
        if current_pct <= disk_prune_threshold_pct:
            continue

        print(
            f"[CloudSync] Disk usage on {volume_root} is {current_pct:.1f}% "
            f"(> {disk_prune_threshold_pct:.1f}% threshold) -- pruning oldest verified folders"
        )
        candidates = [
            f for f in oldest_first
            if f["volume_root"] == volume_root and str(f["path"]) not in deleted_set and Path(f["path"]).exists()
        ]
        for folder in candidates:
            current_pct = disk_usage_fn(volume_root)
            if current_pct <= disk_prune_threshold_pct:
                break
            local_dir = folder["path"]
            if verify_remote_folder(local_dir, folder["remote_dir"], run_fn=run_fn, rclone_config=rclone_config):
                if dry_run:
                    print(f"[CloudSync] [DRY-RUN] Verified disk-pressure prune candidate: {local_dir}")
                    pruned_paths.append(str(local_dir))
                    deleted_set.add(str(local_dir))
                else:
                    try:
                        delete_fn(local_dir)
                        print(f"[CloudSync] Pruned verified folder for disk pressure: {local_dir}")
                        pruned_paths.append(str(local_dir))
                        deleted_set.add(str(local_dir))
                    except OSError as e:
                        warnings.append(f"Failed to delete verified folder {local_dir}: {e}")
            else:
                skipped_unverified.append(str(local_dir))
                warnings.append(f"Unverified folder kept during disk pressure: {local_dir.name}")

        final_pct = disk_usage_fn(volume_root)
        if final_pct > disk_prune_threshold_pct and not dry_run:
            warnings.append(
                f"Disk usage on {volume_root} remains {final_pct:.1f}% (> {disk_prune_threshold_pct:.1f}%)"
            )

    return {
        "pruned_count": len(pruned_paths),
        "pruned_paths": pruned_paths,
        "skipped_unverified": skipped_unverified,
        "warnings": warnings,
    }


def read_cpu_temp_c(thermal_path="/sys/class/thermal/thermal_zone0/temp"):
    """Read CPU temperature directly from sysfs (avoids importing readCPUTemperature.py)."""
    p = Path(thermal_path)
    if not p.exists():
        return None
    try:
        raw = p.read_text(encoding="utf-8", errors="replace").strip()
        return round(int(raw) / 1000.0, 2)
    except Exception:
        return None


def read_throttled_status(run_fn=None):
    """Read and decode Pi PMIC throttle flags via `vcgencmd get_throttled`."""
    if run_fn is None:
        run_fn = subprocess.run
    try:
        res = run_fn(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=10)
        if res.returncode != 0 or "=" not in (res.stdout or ""):
            return {"raw": None, "hex": None, "description": "unavailable", "has_flags": False}
        raw_val = int(res.stdout.strip().split("=", 1)[1], 16)
    except Exception:
        return {"raw": None, "hex": None, "description": "unavailable", "has_flags": False}

    now_flags = [name for bit, name in NOW_BITS.items() if raw_val & (1 << bit)]
    since_flags = [name for bit, name in SINCE_BOOT_BITS.items() if raw_val & (1 << bit)]
    if not now_flags and not since_flags:
        desc = f"{raw_val:#x} (nothing since boot)"
    else:
        parts = []
        if now_flags:
            parts.append("now: " + ", ".join(now_flags))
        if since_flags:
            parts.append("since boot: " + ", ".join(since_flags))
        desc = f"{raw_val:#x} ({' | '.join(parts)})"

    return {
        "raw": raw_val,
        "hex": f"{raw_val:#x}",
        "description": desc,
        "has_flags": bool(now_flags or since_flags),
    }


def read_firmware_version(repo_dir=_SCRIPT_DIR, state_root=None):
    """Read firmware git SHA with softwareversion.txt fallback when .git is absent."""
    if state_root is None:
        state_root = STATE_ROOT
    git_sha = None
    try:
        res = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode == 0:
            sha = res.stdout.strip()
            if sha:
                git_sha = sha
    except Exception:
        pass

    sw_ver = _read_kv_file(Path(state_root) / "softwareversion.txt", "softwareversion", "").strip()
    if not sw_ver:
        sw_ver = None

    firmware_id = git_sha or sw_ver or "unknown"
    return {
        "git_sha": git_sha,
        "software_version": sw_ver,
        "firmware_id": firmware_id,
    }


def _can_run_noninteractive_sudo():
    """Return True if running as root or passwordless sudo is available."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return True
    try:
        res = subprocess.run(
            ["sudo", "-n", "true"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=2,
        )
        return res.returncode == 0
    except Exception:
        return False


def read_power_telemetry(dry_run=False):
    """Safely read battery/solar voltage & current via mothbox_hw.read_power()."""
    default = {"voltage_v": -1.0, "current_a": 0.0, "sensor": "none"}
    if dry_run:
        print("[CloudSync] [DRY-RUN] Skipping hardware power probe (mothbox_hw.read_power).")
        return default
    if mothbox_hw is None:
        return default
    if isinstance(mothbox_hw, types.ModuleType) and not _can_run_noninteractive_sudo():
        print("[CloudSync] WARNING: Non-root without passwordless sudo; skipping mothbox_hw.read_power().")
        return default
    try:
        data = mothbox_hw.read_power()
        if isinstance(data, dict):
            return {
                "voltage_v": float(data.get("voltage_v", -1.0)),
                "current_a": float(data.get("current_a", 0.0)),
                "sensor": str(data.get("sensor", "none")),
            }
    except Exception as e:
        print(f"[CloudSync] WARNING: read_power() failed: {e}")
    return default


def collect_storage_summary(sd_path=None, external_mounts=None):
    """Collect SD and external USB free space and usage percentage."""
    target_sd = Path(PHOTOS_DIR if sd_path is None else sd_path)
    if not target_sd.exists():
        target_sd = target_sd.parent if target_sd.parent.exists() else Path("/")
    sd_total, sd_avail = get_storage_info(target_sd)
    sd_used_pct = get_disk_usage_pct(target_sd)
    sd_info = {
        "path": str(target_sd),
        "total_gb": round(sd_total / (1024 ** 3), 2),
        "free_gb": round(sd_avail / (1024 ** 3), 2),
        "used_pct": sd_used_pct,
    }

    if external_mounts is None:
        external_mounts = discover_external_mounts()

    usb_list = []
    for mp, (total_b, avail_b) in sorted(external_mounts.items()):
        usb_list.append({
            "mount": str(mp),
            "total_gb": round(total_b / (1024 ** 3), 2),
            "free_gb": round(avail_b / (1024 ** 3), 2),
            "used_pct": get_disk_usage_pct(mp),
        })

    return {"sd": sd_info, "usb": usb_list}


def generate_health_report(
    box_name,
    settings,
    sync_stats,
    prune_stats,
    day_folders,
    logs_dir=None,
    state_root=None,
    repo_dir=_SCRIPT_DIR,
    sd_path=None,
    external_mounts=None,
    now_local=None,
    dry_run=False,
    run_fn=None,
):
    """
    Build daily health report dictionary and write `health_YYYY-MM-DD.json` and
    `health_YYYY-MM-DD.txt` into `logs_dir`.
    """
    if logs_dir is None:
        logs_dir = LOG_DIR
    if state_root is None:
        state_root = STATE_ROOT
    if sd_path is None:
        sd_path = PHOTOS_DIR
    if run_fn is None:
        run_fn = subprocess.run
    if now_local is None:
        now_local = datetime.now().astimezone()
    now_utc = now_local.astimezone(timezone.utc)
    date_str = now_local.strftime("%Y-%m-%d")

    fw_info = read_firmware_version(repo_dir=repo_dir, state_root=state_root)
    power = read_power_telemetry(dry_run=dry_run)
    cpu_temp_c = read_cpu_temp_c()
    throttled = read_throttled_status(run_fn=run_fn)
    storage = collect_storage_summary(sd_path=sd_path, external_mounts=external_mounts)
    last_night_photos = count_last_night_photos(day_folders, reference_date=now_local.date())
    camera_status = _read_kv_file(Path(state_root) / "camera.txt", "camera", "unknown")

    dirty_raw = _read_kv_file(Path(state_root) / "dirty_boot_count.txt", "dirty_boot_count", "0")
    try:
        dirty_boot_count = int(dirty_raw)
    except ValueError:
        dirty_boot_count = 0

    warnings = []
    warnings.extend(sync_stats.get("warnings", []))
    warnings.extend(prune_stats.get("warnings", []))

    if camera_status.lower() == "missing":
        warnings.append("Camera missing (camera=missing)")
    if dirty_boot_count > 0:
        warnings.append(f"Unclean boots detected (dirty_boot_count={dirty_boot_count})")
    if throttled.get("has_flags"):
        warnings.append(f"PMIC throttle/undervoltage flags: {throttled['description']}")

    bat_low_v = float(settings.get("bat_20perVolts", 21.0))
    v = power.get("voltage_v", -1.0)
    if v > 0 and v < bat_low_v:
        warnings.append(f"Low battery voltage: {v:.2f}V (< {bat_low_v:.2f}V)")

    if cpu_temp_c is not None and cpu_temp_c >= 80.0:
        warnings.append(f"High CPU temperature: {cpu_temp_c:.1f}C")

    thresh = float(settings.get("disk_prune_threshold_pct", 80.0))
    if storage["sd"]["used_pct"] > thresh:
        warnings.append(f"SD usage {storage['sd']['used_pct']:.1f}% exceeds {thresh:.1f}%")
    for usb in storage["usb"]:
        if usb["used_pct"] > thresh:
            warnings.append(f"USB {usb['mount']} usage {usb['used_pct']:.1f}% exceeds {thresh:.1f}%")

    if sync_stats.get("pending_count", 0) > 0:
        warnings.append(f"{sync_stats['pending_count']} photo(s) pending upload")

    # Deduplicate warnings preserving order
    dedup_warnings = list(dict.fromkeys(warnings))

    report = {
        "date": date_str,
        "timestamp_local": now_local.isoformat(),
        "timestamp_utc": now_utc.isoformat(),
        "box_name": box_name,
        "firmware": fw_info,
        "power": power,
        "cpu_temp_c": cpu_temp_c,
        "throttled": throttled,
        "storage": storage,
        "counts": {
            "last_night_photos": last_night_photos,
            "uploaded": sync_stats.get("uploaded_count", 0),
            "pending": sync_stats.get("pending_count", 0),
            "pruned": prune_stats.get("pruned_count", 0),
        },
        "camera_status": camera_status,
        "dirty_boot_count": dirty_boot_count,
        "dry_run": bool(dry_run),
        "warnings": dedup_warnings,
    }

    usb_lines = (
        "\n".join(
            f"  USB ({u['mount']}): {u['free_gb']} GB free / {u['total_gb']} GB ({u['used_pct']}% used)"
            for u in storage["usb"]
        )
        if storage["usb"]
        else "  USB: none mounted"
    )
    txt_lines = [
        f"Mothbox Daily Health Report -- {box_name} ({date_str})",
        "=" * 60,
        f"Local time       : {report['timestamp_local']}",
        f"UTC time         : {report['timestamp_utc']}",
        f"Firmware         : {fw_info['firmware_id']} (git={fw_info['git_sha']}, sw={fw_info['software_version']})",
        f"Power            : {power['voltage_v']} V, {power['current_a']} A (sensor={power['sensor']})",
        f"CPU temp         : {cpu_temp_c if cpu_temp_c is not None else 'unavailable'} C",
        f"Throttled        : {throttled['description']}",
        f"SD storage       : {storage['sd']['free_gb']} GB free / {storage['sd']['total_gb']} GB ({storage['sd']['used_pct']}% used)",
        usb_lines,
        f"Last night photos: {last_night_photos}",
        f"Uploaded / Pend  : {report['counts']['uploaded']} / {report['counts']['pending']}",
        f"Pruned folders   : {report['counts']['pruned']}",
        f"Camera status    : {camera_status}",
        f"Dirty boot count : {dirty_boot_count}",
        f"Dry run          : {bool(dry_run)}",
        "Warnings         : " + ("; ".join(dedup_warnings) if dedup_warnings else "none"),
        "",
    ]

    logs_path = Path(logs_dir)
    json_path = logs_path / f"health_{date_str}.json"
    txt_path = logs_path / f"health_{date_str}.txt"
    json_payload = json.dumps(report, indent=2) + "\n"
    txt_payload = "\n".join(txt_lines)

    try:
        logs_path.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json_payload, encoding="utf-8")
        txt_path.write_text(txt_payload, encoding="utf-8")
    except OSError as e:
        print(f"[CloudSync] WARNING: Could not write health report to {logs_path}: {e}")
        if dry_run:
            fallback_dir = Path(tempfile.gettempdir())
            try:
                fallback_dir.mkdir(parents=True, exist_ok=True)
                json_path = fallback_dir / f"health_{date_str}.json"
                txt_path = fallback_dir / f"health_{date_str}.txt"
                json_path.write_text(json_payload, encoding="utf-8")
                txt_path.write_text(txt_payload, encoding="utf-8")
                print(f"[CloudSync] Wrote dry-run health report to fallback dir: {fallback_dir}")
            except OSError as e2:
                print(f"[CloudSync] WARNING: Could not write health report to fallback {fallback_dir}: {e2}")
                json_path = None
                txt_path = None
        else:
            json_path = None
            txt_path = None

    return report, json_path, txt_path


def upload_health_files(json_path, txt_path, rclone_remote, box_name, dry_run=False, run_fn=None, rclone_config=None):
    """Upload daily health .json and .txt to `<rclone_remote>/<box_name>/health/` via rclone copy."""
    if run_fn is None:
        run_fn = subprocess.run
    remote_health = f"{rclone_remote.rstrip('/')}/{box_name}/health/"
    all_ok = True
    for file_path in (json_path, txt_path):
        if file_path is None or not Path(file_path).exists():
            all_ok = False
            continue
        cmd = build_rclone_copy_cmd(file_path, remote_health, dry_run=dry_run, rclone_config=rclone_config)
        try:
            res = run_fn(cmd, capture_output=True, text=True, timeout=120)
            if res.returncode != 0:
                print(f"[CloudSync] WARNING: Failed to upload {Path(file_path).name} (exit {res.returncode})")
                all_ok = False
        except Exception as e:
            print(f"[CloudSync] WARNING: Error uploading {Path(file_path).name}: {e}")
            all_ok = False
    return all_ok


def send_notification(notify_url, report, urlopen_fn=None):
    """
    Send concise HTTP POST status push (ntfy.sh compatible) if notify_url is configured.
    Uses elevated Priority (`high`) when warnings are present.
    """
    if urlopen_fn is None:
        urlopen_fn = urllib.request.urlopen
    url = (notify_url or "").strip()
    if not url:
        return False

    warnings = report.get("warnings", [])
    box_name = report.get("box_name", "mothbox")
    date_str = report.get("date", "")
    counts = report.get("counts", {})
    power = report.get("power", {})
    sd = report.get("storage", {}).get("sd", {})

    status_tag = "WARNING" if warnings else "OK"
    title = f"Mothbox {box_name}: {status_tag} ({date_str})"
    priority = "high" if warnings else "default"
    tags = "warning" if warnings else "white_check_mark"

    lines = [
        f"Box: {box_name} | FW: {report.get('firmware', {}).get('firmware_id', 'unknown')}",
        f"Power: {power.get('voltage_v', -1)}V {power.get('current_a', 0)}A | Cam: {report.get('camera_status', '?')} | DirtyBoots: {report.get('dirty_boot_count', 0)}",
        f"Photos(night): {counts.get('last_night_photos', 0)} | Uploaded: {counts.get('uploaded', 0)} | Pending: {counts.get('pending', 0)} | Pruned: {counts.get('pruned', 0)}",
        f"SD free: {sd.get('free_gb', '?')}GB ({sd.get('used_pct', '?')}% used)",
    ]
    if warnings:
        lines.append("Warnings: " + "; ".join(warnings))

    body = "\n".join(lines).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "text/plain; charset=utf-8",
            "Title": title,
            "Priority": priority,
            "Tags": tags,
        },
    )
    try:
        with urlopen_fn(req, timeout=15) as resp:
            code = getattr(resp, "status", 200)
            print(f"[CloudSync] Notification sent to {url} (HTTP {code}, priority={priority})")
            return True
    except (urllib.error.URLError, OSError, ValueError) as e:
        print(f"[CloudSync] WARNING: Failed to send notification to {url}: {e}")
        return False


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Mothbox CloudSync: upload, verified prune, and health report")
    parser.add_argument("--sync-runtime", type=int, default=None, help="Override sync runtime budget in minutes")
    parser.add_argument("--settings", type=str, default=str(DEFAULT_SETTINGS_CSV), help="Path to mothbox_settings.csv")
    parser.add_argument("--dry-run", action="store_true", help="Run rclone with --dry-run and do not delete pruned folders")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    log_fh = setup_logging()

    print("----------------- STARTING CLOUDSYNC-------------------")
    print(f"Current time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

    lock_fh, lock_path = acquire_lock()
    if lock_fh is None:
        print(f"[CloudSync] Another instance holds lock ({lock_path}); exiting.")
        print("--end cloudsync------------------------------------\n")
        return 1

    exit_code = 0
    try:
        settings = load_cloudsync_settings(args.settings)
        if args.sync_runtime is not None:
            settings["sync_runtime"] = max(1, int(args.sync_runtime))

        box_name = resolve_box_name()
        rclone_remote = settings["rclone_remote"]
        rclone_config = resolve_rclone_config()
        print(
            f"[CloudSync] Box={box_name} | Remote={rclone_remote} | "
            f"Runtime={settings['sync_runtime']}m | Retention={settings['local_retention_days']}d | "
            f"DiskThreshold={settings['disk_prune_threshold_pct']}% | DryRun={args.dry_run}"
        )
        if rclone_config:
            print(f"[CloudSync] Using rclone config: {rclone_config}")

        external_mounts = discover_external_mounts()
        day_folders = discover_day_folders(
            box_name=box_name,
            rclone_remote=rclone_remote,
            external_mounts=external_mounts,
        )
        print(f"[CloudSync] Discovered {len(day_folders)} day-folder(s) across SD/USB.")

        sync_stats = sync_folders_and_logs(
            day_folders=day_folders,
            rclone_remote=rclone_remote,
            box_name=box_name,
            sync_runtime_minutes=settings["sync_runtime"],
            logs_dir=LOG_DIR,
            dry_run=args.dry_run,
            rclone_config=rclone_config,
        )

        prune_stats = prune_verified_folders(
            day_folders=day_folders,
            local_retention_days=settings["local_retention_days"],
            disk_prune_threshold_pct=settings["disk_prune_threshold_pct"],
            dry_run=args.dry_run,
            rclone_config=rclone_config,
        )

        report, json_path, txt_path = generate_health_report(
            box_name=box_name,
            settings=settings,
            sync_stats=sync_stats,
            prune_stats=prune_stats,
            day_folders=day_folders,
            logs_dir=LOG_DIR,
            external_mounts=external_mounts,
            dry_run=args.dry_run,
        )
        if json_path is not None and txt_path is not None:
            print(f"[CloudSync] Wrote health report: {json_path} and {txt_path}")
        else:
            print("[CloudSync] WARNING: Health report files could not be written to disk.")

        upload_health_files(
            json_path=json_path,
            txt_path=txt_path,
            rclone_remote=rclone_remote,
            box_name=box_name,
            dry_run=args.dry_run,
            rclone_config=rclone_config,
        )

        send_notification(settings.get("notify_url", ""), report)

        if "rclone binary not found" in sync_stats.get("warnings", []):
            exit_code = 1
    except Exception as e:
        print(f"[CloudSync] FATAL ERROR: {e}")
        exit_code = 1
    finally:
        release_lock(lock_fh)
        print("--end cloudsync------------------------------------\n")
        if log_fh is not None:
            try:
                log_fh.flush()
            except Exception:
                pass

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
