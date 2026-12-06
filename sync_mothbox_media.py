#!/usr/bin/env python3
"""
Mothbox Multi-Source Media Sync & Verification Tool
===================================================
Auto-discovers attached Mothbox USB backup drives and Mothbox SD cards,
prompts for the deployment site (Selwyn / Kosciuszko / Glenhare), sorts
photos and diagnostic logs into the 2TB Mothbox data store (WD2TB) using
rclone with progress, verifies 100% of transferred files, and safely cleans
verified source media so it is ready for field reuse.

Destination layout on WD2TB (/run/media/<user>/WD2TB/Mothbox):
  <device>_<location>/
    photos/<device>_YYYY-MM-DD/
    logs/<YYYY-MM-DD_HH-MM-SS>_{sd|usb}/
    backup_reports/<YYYY-MM-DD_HH-MM-SS>/

Usage:
  python3 sync_mothbox_media.py                    # Interactive discovery & sync
  python3 sync_mothbox_media.py --dry-run          # Preview plan without writing/deleting
  python3 sync_mothbox_media.py --site Glenhare    # Pre-select site
  python3 sync_mothbox_media.py --keep-source      # Copy & verify without deleting source
  python3 sync_mothbox_media.py --checksum         # Full MD5 verification (slower)
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import getpass
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple, Union

KNOWN_LOCATIONS = ["Selwyn", "Kosciuszko", "Glenhare"]
KNOWN_DEVICES = ["wittyBee", "webbedPavo", "jumpChucla"]
PREFERRED_DEST_LABELS = ["WD2TB", "2-TB-WD", "Elements"]
EXCLUDED_PATTERNS = [".Trash*", "System Volume Information", ".*"]
DATE_DIR_RE = re.compile(r"^(?P<box>.+?)_(?P<date>\d{4}-\d{2}-\d{2})(?:_.*)?$")

REPO_ROOT = Path(__file__).resolve().parent
REPO_LOG_DIR = REPO_ROOT / "logs"


@dataclasses.dataclass
class BlockDevice:
    name: str
    path: str
    size_bytes: int
    fstype: str
    label: str
    mountpoint: Optional[str]
    rm: bool
    tran: str
    hotplug: bool
    pkname: str


@dataclasses.dataclass
class DatastoreTarget:
    label: str
    role: str           # "primary" | "overflow"
    dest_base: Path
    mount_root: Path
    free_bytes: int


@dataclasses.dataclass
class TransferJob:
    kind: str           # "photos" | "logs"
    source_type: str    # "usb" | "sd"
    device: str
    src: Path
    dst_rel: str        # e.g. "photos/jumpChucla_2026-10-13" or "PENDING_LOGS"
    dst: Optional[Path] = None
    target_store: Optional[DatastoreTarget] = None
    tag: str = ""
    skip_copy: bool = False
    file_count: int = 0
    zero_byte_count: int = 0
    total_bytes: int = 0
    status_note: str = ""
    already_uploaded_bytes: int = 0
    matched_size_only_archive: bool = False


@dataclasses.dataclass
class DatastoreIndex:
    # folder_name (<box>_YYYY-MM-DD) -> list of (DatastoreTarget, unit_dir_name, category "photos"|"_processed", Path)
    photo_dirs: Dict[str, List[Tuple[DatastoreTarget, str, str, Path]]] = dataclasses.field(default_factory=dict)
    # device_name -> list of (DatastoreTarget, unit_dir_name, Path) sorted newest-first by snapshot name
    log_dirs_by_device: Dict[str, List[Tuple[DatastoreTarget, str, Path]]] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class DiscoveredSource:
    source_type: str    # "usb" | "sd"
    label: str
    dev_path: str
    mountpoint: Path
    root_path: Path     # mountpoint for USB, .../Desktop/Mothbox for SD
    devices: List[str]
    dated_folders: List[str]
    photo_count: int
    log_count: int
    total_bytes: int
    jobs: List[TransferJob]
    usb_purge_dirs: List[Path] = dataclasses.field(default_factory=list)
    sd_photos_purge_items: List[Path] = dataclasses.field(default_factory=list)
    sd_backedup_purge_items: List[Path] = dataclasses.field(default_factory=list)


class TeeLogger:
    """Mirror stdout prints into a persistent log file."""

    def __init__(self, log_path: Path) -> None:
        self.log_path = log_path
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._fp = log_path.open("a", encoding="utf-8")

    def log(self, text: str = "", stream=None) -> None:
        target = stream if stream is not None else sys.stdout
        print(text, file=target, flush=True)
        self._fp.write(text + "\n")
        self._fp.flush()

    def write_only(self, text: str) -> None:
        self._fp.write(text)
        self._fp.flush()

    def close(self) -> None:
        self._fp.close()


def format_bytes(num_bytes: int) -> str:
    value = float(num_bytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024.0 or unit == "TiB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.2f} {unit}"
        value /= 1024.0
    return f"{num_bytes} B"


def _subprocess_env(cmd: Sequence[str]) -> Optional[Dict[str, str]]:
    """Bypass encrypted user rclone.conf for local-to-local rclone transfers."""
    if cmd and Path(cmd[0]).name == "rclone":
        env = os.environ.copy()
        env["RCLONE_CONFIG"] = "/dev/null"
        return env
    return None


def run_cmd(
    cmd: Sequence[str],
    capture: bool = True,
    check: bool = False,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        list(cmd),
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
        text=True,
        check=check,
        env=_subprocess_env(cmd),
    )


def run_rclone_streaming(cmd: Sequence[str], logger: TeeLogger) -> int:
    """Run an rclone command while preserving terminal progress output and logging."""
    logger.write_only(f"$ {' '.join(cmd)}\n")
    proc = subprocess.Popen(
        list(cmd),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        env=_subprocess_env(cmd),
    )
    assert proc.stdout is not None
    for line in proc.stdout:
        sys.stdout.write(line)
        sys.stdout.flush()
        logger.write_only(line)
    return proc.wait()


def list_block_devices() -> List[BlockDevice]:
    """Query lsblk JSON for partitions and removable media."""
    res = run_cmd(
        [
            "lsblk",
            "-J",
            "-b",
            "-o",
            "NAME,PATH,SIZE,FSTYPE,LABEL,MOUNTPOINT,RM,TRAN,HOTPLUG,PKNAME",
        ]
    )
    if res.returncode != 0:
        raise RuntimeError(f"lsblk failed: {res.stderr.strip()}")
    data = json.loads(res.stdout)
    devices: List[BlockDevice] = []

    def walk(nodes: Sequence[dict]) -> None:
        for node in nodes:
            devices.append(
                BlockDevice(
                    name=node.get("name") or "",
                    path=node.get("path") or f"/dev/{node.get('name', '')}",
                    size_bytes=int(node.get("size") or 0),
                    fstype=node.get("fstype") or "",
                    label=node.get("label") or "",
                    mountpoint=node.get("mountpoint") or None,
                    rm=bool(node.get("rm")),
                    tran=(node.get("tran") or "").lower(),
                    hotplug=bool(node.get("hotplug")),
                    pkname=node.get("pkname") or "",
                )
            )
            if node.get("children"):
                walk(node["children"])

    walk(data.get("blockdevices", []))
    return devices


def udisks_mount(dev_path: str) -> Optional[Path]:
    """Mount a block device via udisksctl without requiring sudo."""
    res = run_cmd(["udisksctl", "mount", "-b", dev_path, "--no-user-interaction"])
    if res.returncode != 0:
        return None
    # Typical output: "Mounted /dev/sdd1 at /run/media/user/WD2TB"
    match = re.search(r"at\s+(/\S+)", res.stdout)
    if match:
        return Path(match.group(1).rstrip("."))
    # Fallback: re-query lsblk
    for blk in list_block_devices():
        if blk.path == dev_path and blk.mountpoint:
            return Path(blk.mountpoint)
    return None


def find_mountpoint(path: Path) -> Path:
    cur = path.resolve() if path.exists() else path
    while cur != cur.parent and not cur.exists():
        cur = cur.parent
    res = run_cmd(["df", "-P", str(cur)])
    if res.returncode == 0:
        lines = res.stdout.strip().splitlines()
        if len(lines) >= 2:
            parts = lines[1].split()
            if len(parts) >= 6:
                return Path(" ".join(parts[5:]))
    return Path("/")


def is_excluded_relpath(rel_path: Path) -> bool:
    for part in rel_path.parts:
        if part.startswith(".") or part == "System Volume Information":
            return True
    return False


def catalog_tree(root: Path) -> Tuple[int, int, int]:
    """Return (file_count, zero_byte_count, total_bytes) excluding hidden/system files."""
    count = 0
    zero_count = 0
    total_bytes = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in sorted(dirnames)
            if not d.startswith(".") and d != "System Volume Information"
        ]
        for fname in filenames:
            if fname.startswith("."):
                continue
            fpath = Path(dirpath) / fname
            try:
                st = fpath.stat()
            except OSError:
                continue
            count += 1
            if st.st_size == 0:
                zero_count += 1
            total_bytes += st.st_size
    return count, zero_count, total_bytes


def infer_device_from_folder(folder_name: str, fallback: str) -> str:
    match = DATE_DIR_RE.match(folder_name)
    if match:
        return match.group("box")
    prefix = folder_name.split("_", 1)[0]
    if prefix in KNOWN_DEVICES:
        return prefix
    return fallback


def detect_device_from_sd(sd_mothbox: Path, mountpoint: Path) -> Optional[str]:
    candidates = [
        mountpoint / "var" / "lib" / "mothbox" / "state" / "name.txt",
        sd_mothbox / "mothbox_settings.csv",
    ]
    media_parent = mountpoint.parent
    bootfs = media_parent / "bootfs"
    if bootfs.is_dir():
        candidates.extend(
            [
                bootfs / "mothbox_custom" / "system" / "controls" / "name.txt",
                bootfs / "controls.txt",
            ]
        )
    for cand in candidates:
        if cand.is_file():
            try:
                for line in cand.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if line.startswith("name="):
                        val = line.split("=", 1)[1].strip()
                        if val:
                            return val
            except OSError:
                continue
    hostname_file = mountpoint / "etc" / "hostname"
    if hostname_file.is_file():
        val = hostname_file.read_text(encoding="utf-8", errors="ignore").strip()
        if val:
            return val
    return None


def _datastore_subdir_for_label(label: str) -> str:
    return "mothbox" if label == "Elements" else "Mothbox"


def discover_datastores(
    explicit_dest: Optional[str],
    prefer_overflow: bool,
    dry_run: bool,
    logger: TeeLogger,
) -> List[DatastoreTarget]:
    """Locate or mount primary and overflow Mothbox datastores (WD2TB, 2-TB-WD, Elements)."""
    if explicit_dest:
        dest_base = Path(explicit_dest).expanduser().resolve()
        mount_root = find_mountpoint(dest_base)
        if mount_root == Path("/"):
            raise RuntimeError(
                f"Destination '{dest_base}' resolves to '/' instead of a mounted external drive."
            )
        if not dry_run:
            dest_base.mkdir(parents=True, exist_ok=True)
        return [
            DatastoreTarget(
                label=mount_root.name or "custom",
                role="primary",
                dest_base=dest_base,
                mount_root=mount_root,
                free_bytes=shutil.disk_usage(mount_root).free,
            )
        ]

    devices = list_block_devices()
    found: List[DatastoreTarget] = []
    seen_mounts: Set[Path] = set()

    for label in PREFERRED_DEST_LABELS:
        # 1. Mounted partitions matching label
        for blk in devices:
            if blk.label == label and blk.mountpoint:
                mnt = Path(blk.mountpoint)
                if mnt not in seen_mounts:
                    seen_mounts.add(mnt)
                    dest_base = mnt / _datastore_subdir_for_label(label)
                    found.append(
                        DatastoreTarget(
                            label=label,
                            role="pending",
                            dest_base=dest_base,
                            mount_root=mnt,
                            free_bytes=shutil.disk_usage(mnt).free,
                        )
                    )
        # 2. Unmounted partitions matching label (auto-mount)
        for blk in devices:
            if blk.label == label and not blk.mountpoint:
                logger.log(f"Mounting datastore {blk.label} ({blk.path})...")
                mounted = udisks_mount(blk.path)
                if mounted and mounted not in seen_mounts:
                    seen_mounts.add(mounted)
                    dest_base = mounted / _datastore_subdir_for_label(label)
                    found.append(
                        DatastoreTarget(
                            label=label,
                            role="pending",
                            dest_base=dest_base,
                            mount_root=mounted,
                            free_bytes=shutil.disk_usage(mounted).free,
                        )
                    )

    # 3. Explicit fallback mount paths for 2-TB-WD / WD2TB
    user = getpass.getuser()
    for label in ("WD2TB", "2-TB-WD"):
        for base in (Path(f"/run/media/{user}/{label}"), Path(f"/media/{user}/{label}")):
            if base.is_dir():
                mnt = find_mountpoint(base)
                if mnt != Path("/") and mnt not in seen_mounts:
                    seen_mounts.add(mnt)
                    dest_base = base / _datastore_subdir_for_label(label)
                    found.append(
                        DatastoreTarget(
                            label=label,
                            role="pending",
                            dest_base=dest_base,
                            mount_root=mnt,
                            free_bytes=shutil.disk_usage(mnt).free,
                        )
                    )

    if not found:
        raise RuntimeError(
            "Could not find or mount any datastore labeled 'WD2TB', '2-TB-WD', or 'Elements'. "
            "Connect a datastore drive or pass --dest <path>."
        )

    if prefer_overflow:
        overflow_first = [s for s in found if s.label == "2-TB-WD"]
        others = [s for s in found if s.label != "2-TB-WD"]
        found = overflow_first + others

    for idx, store in enumerate(found):
        store.role = "primary" if idx == 0 else "overflow"
        if not dry_run:
            store.dest_base.mkdir(parents=True, exist_ok=True)

    return found


def inspect_usb_mount(mountpoint: Path, dev_path: str, label: str) -> Optional[DiscoveredSource]:
    photo_roots = sorted(p for p in mountpoint.glob("photos_backup_*") if p.is_dir())
    log_roots = sorted(p for p in mountpoint.glob("logs_*") if p.is_dir())
    if not photo_roots and not log_roots:
        return None

    jobs: List[TransferJob] = []
    devices_set: Set[str] = set()
    dated_folders: List[str] = []
    purge_dirs: List[Path] = []
    total_photos = 0
    total_logs = 0
    total_bytes = 0
    safe_label = re.sub(r"[^A-Za-z0-9_-]+", "_", label or mountpoint.name)

    for ldir in log_roots:
        ldev = ldir.name[len("logs_"):]
        if not ldev:
            continue
        fcount, zcount, sbytes = catalog_tree(ldir)
        purge_dirs.append(ldir)
        if fcount == 0:
            continue
        devices_set.add(ldev)
        total_logs += fcount
        total_bytes += sbytes
        jobs.append(
            TransferJob(
                kind="logs",
                source_type="usb",
                device=ldev,
                src=ldir,
                dst_rel="PENDING_LOGS",
                tag=f"usb_{safe_label}_logs_{ldev}",
                file_count=fcount,
                zero_byte_count=zcount,
                total_bytes=sbytes,
            )
        )

    for pdir in photo_roots:
        unit_hint = pdir.name[len("photos_backup_"):]
        purge_dirs.append(pdir)
        for sub in sorted(p for p in pdir.iterdir() if p.is_dir() and not p.name.startswith(".")):
            fdev = infer_device_from_folder(sub.name, unit_hint)
            tname = sub.name if sub.name.startswith(f"{fdev}_") else f"{fdev}_{sub.name}"
            fcount, zcount, sbytes = catalog_tree(sub)
            devices_set.add(fdev)
            dated_folders.append(sub.name)
            total_photos += fcount
            total_bytes += sbytes
            jobs.append(
                TransferJob(
                    kind="photos",
                    source_type="usb",
                    device=fdev,
                    src=sub,
                    dst_rel=f"photos/{tname}",
                    tag=f"usb_{safe_label}_photos_{tname}",
                    file_count=fcount,
                    zero_byte_count=zcount,
                    total_bytes=sbytes,
                )
            )

    if not jobs:
        return None

    return DiscoveredSource(
        source_type="usb",
        label=label or mountpoint.name,
        dev_path=dev_path,
        mountpoint=mountpoint,
        root_path=mountpoint,
        devices=sorted(devices_set),
        dated_folders=sorted(dated_folders),
        photo_count=total_photos,
        log_count=total_logs,
        total_bytes=total_bytes,
        jobs=jobs,
        usb_purge_dirs=purge_dirs,
    )


def inspect_sd_mount(mountpoint: Path, dev_path: str, label: str) -> Optional[DiscoveredSource]:
    sd_mothbox = mountpoint / "home" / "pi" / "Desktop" / "Mothbox"
    if not sd_mothbox.is_dir():
        return None
    sd_photos = sd_mothbox / "photos"
    sd_backedup = sd_mothbox / "photos_backedup"
    sd_logs = sd_mothbox / "logs"
    if not sd_logs.is_dir() and not sd_photos.is_dir() and not sd_backedup.is_dir():
        return None

    detected_dev = detect_device_from_sd(sd_mothbox, mountpoint)
    jobs: List[TransferJob] = []
    devices_set: Set[str] = set()
    dated_folders: List[str] = []
    sd_purge: List[Path] = []
    sd_backedup_purge: List[Path] = []
    total_photos = 0
    total_logs = 0
    total_bytes = 0

    for stype, pdir, purge_list in (
        ("sd", sd_photos, sd_purge),
        ("sd_backedup", sd_backedup, sd_backedup_purge),
    ):
        if not pdir.is_dir():
            continue
        for entry in sorted(pdir.iterdir()):
            if entry.name.startswith("."):
                continue
            if entry.is_dir():
                fallback_dev = detected_dev or "unknownBox"
                fdev = infer_device_from_folder(entry.name, fallback_dev)
                tname = entry.name if entry.name.startswith(f"{fdev}_") else f"{fdev}_{entry.name}"
                fcount, zcount, sbytes = catalog_tree(entry)
                devices_set.add(fdev)
                dated_folders.append(entry.name)
                total_photos += fcount
                total_bytes += sbytes
                purge_list.append(entry)
                jobs.append(
                    TransferJob(
                        kind="photos",
                        source_type=stype,
                        device=fdev,
                        src=entry,
                        dst_rel=f"photos/{tname}",
                        tag=f"{stype}_photos_{tname}",
                        file_count=fcount,
                        zero_byte_count=zcount,
                        total_bytes=sbytes,
                    )
                )
            elif entry.is_file():
                purge_list.append(entry)

    sd_dev = detected_dev or (sorted(devices_set)[0] if devices_set else "unknownBox")
    if sd_logs.is_dir():
        fcount, zcount, sbytes = catalog_tree(sd_logs)
        if fcount > 0:
            devices_set.add(sd_dev)
            total_logs += fcount
            total_bytes += sbytes
            jobs.append(
                TransferJob(
                    kind="logs",
                    source_type="sd",
                    device=sd_dev,
                    src=sd_logs,
                    dst_rel="PENDING_LOGS",
                    tag=f"sd_logs_{sd_dev}",
                    file_count=fcount,
                    zero_byte_count=zcount,
                    total_bytes=sbytes,
                )
            )

    if not jobs:
        return None

    return DiscoveredSource(
        source_type="sd",
        label=label or mountpoint.name,
        dev_path=dev_path,
        mountpoint=mountpoint,
        root_path=sd_mothbox,
        devices=sorted(devices_set),
        dated_folders=sorted(dated_folders),
        photo_count=total_photos,
        log_count=total_logs,
        total_bytes=total_bytes,
        jobs=jobs,
        sd_photos_purge_items=sd_purge,
        sd_backedup_purge_items=sd_backedup_purge,
    )


def scan_mothbox_sources(
    dest_mounts: Set[Path],
    explicit_source: Optional[str],
    mount_unmounted: bool,
    logger: TeeLogger,
) -> Tuple[List[DiscoveredSource], List[BlockDevice]]:
    """Scan mounted media for Mothbox USB backup drives or SD cards."""
    if explicit_source:
        src_path = Path(explicit_source).expanduser().resolve()
        if not src_path.exists():
            raise RuntimeError(f"Source path '{src_path}' does not exist.")
        if src_path.name == "Mothbox" and (src_path.parent.name == "Desktop"):
            mnt = find_mountpoint(src_path)
            src = inspect_sd_mount(mnt, "explicit", mnt.name)
        else:
            src = inspect_usb_mount(src_path, "explicit", src_path.name) or inspect_sd_mount(
                src_path, "explicit", src_path.name
            )
        if not src:
            raise RuntimeError(f"No Mothbox photos_backup_*, logs_*, or Desktop/Mothbox found at '{src_path}'.")
        return [src], []

    devices = list_block_devices()
    # Identify system/OS disk so we never treat it as removable media
    root_mount_blk = next((b for b in devices if b.mountpoint in ("/", "/var", "/home")), None)
    system_disk = root_mount_blk.pkname or root_mount_blk.name if root_mount_blk else ""

    sources: List[DiscoveredSource] = []
    unmounted_candidates: List[BlockDevice] = []
    seen_mounts: Set[Path] = set()

    for blk in devices:
        if not blk.fstype or blk.fstype == "squashfs":
            continue
        if blk.name == system_disk or blk.pkname == system_disk:
            continue
        if blk.label in PREFERRED_DEST_LABELS:
            continue

        if blk.mountpoint:
            mnt = Path(blk.mountpoint)
            if mnt in dest_mounts or mnt in seen_mounts:
                continue
            seen_mounts.add(mnt)
            if blk.label == "bootfs":
                continue
            found = inspect_usb_mount(mnt, blk.path, blk.label) or inspect_sd_mount(
                mnt, blk.path, blk.label
            )
            if found:
                sources.append(found)
        elif blk.fstype in ("vfat", "exfat", "ext4", "ntfs", "fuseblk"):
            if blk.label != "bootfs":
                unmounted_candidates.append(blk)

    # Also check manual mounts under /run/media/<user>, /media/<user>, /mnt not returned above
    user = getpass.getuser()
    for base in (Path(f"/run/media/{user}"), Path(f"/media/{user}"), Path("/mnt")):
        if not base.is_dir():
            continue
        for entry in sorted(base.iterdir()):
            if not entry.is_dir() or entry in seen_mounts or entry in dest_mounts:
                continue
            if entry.name == "bootfs" or entry.name in PREFERRED_DEST_LABELS:
                continue
            seen_mounts.add(entry)
            found = inspect_usb_mount(entry, str(entry), entry.name) or inspect_sd_mount(
                entry, str(entry), entry.name
            )
            if found:
                sources.append(found)

    if mount_unmounted and unmounted_candidates:
        for blk in unmounted_candidates:
            logger.log(f"Mounting candidate partition {blk.path} ({blk.label or blk.fstype})...")
            mnt = udisks_mount(blk.path)
            if mnt and mnt not in dest_mounts and mnt not in seen_mounts:
                seen_mounts.add(mnt)
                found = inspect_usb_mount(mnt, blk.path, blk.label) or inspect_sd_mount(
                    mnt, blk.path, blk.label
                )
                if found:
                    sources.append(found)

    return sources, unmounted_candidates


def prompt_select_sources(
    sources: List[DiscoveredSource],
    auto_yes: bool,
    logger: TeeLogger,
) -> List[DiscoveredSource]:
    logger.log("")
    logger.log("Detected Mothbox Media:")
    logger.log("-" * 72)
    for idx, src in enumerate(sources, start=1):
        dates_str = ", ".join(src.dated_folders) if src.dated_folders else "(logs only)"
        devs_str = ", ".join(src.devices)
        logger.log(
            f"  [{idx}] {src.label} ({src.dev_path}) -> {src.mountpoint}\n"
            f"      Type: {src.source_type.upper()} | Box: {devs_str} | "
            f"Photos: {src.photo_count} | Logs: {src.log_count} | Size: {format_bytes(src.total_bytes)}\n"
            f"      Dates: {dates_str}"
        )
    logger.log("-" * 72)

    if auto_yes:
        return sources

    if len(sources) == 1:
        ans = input(f"Sync [{sources[0].label}] to datastore? [Y/n]: ").strip().lower()
        if ans in ("", "y", "yes"):
            return sources
        return []

    raw = input(f"Select media to sync [1-{len(sources)}, comma-separated, 'a' for all, 'q' to quit] (default: a): ").strip().lower()
    if raw in ("q", "quit"):
        return []
    if raw in ("", "a", "all"):
        return sources

    selected: List[DiscoveredSource] = []
    for token in raw.split(","):
        token = token.strip()
        if not token.isdigit():
            raise ValueError(f"Invalid selection: '{token}'")
        idx = int(token)
        if idx < 1 or idx > len(sources):
            raise ValueError(f"Selection out of range: {idx}")
        if sources[idx - 1] not in selected:
            selected.append(sources[idx - 1])
    return selected


def prompt_site_for_device(
    device: str,
    dates: Sequence[str],
    preset_site: Optional[str],
) -> str:
    if preset_site:
        return normalize_site_name(preset_site)

    dates_hint = f" ({', '.join(dates)})" if dates else ""
    print(f"\nSelect deployment location for {device}{dates_hint}:")
    for idx, loc in enumerate(KNOWN_LOCATIONS, start=1):
        print(f"  {idx}) {loc}")
    print(f"  {len(KNOWN_LOCATIONS) + 1}) Custom site name")

    while True:
        choice = input(f"Enter choice [1-{len(KNOWN_LOCATIONS) + 1}] or site name: ").strip()
        if choice.isdigit():
            idx = int(choice)
            if 1 <= idx <= len(KNOWN_LOCATIONS):
                return KNOWN_LOCATIONS[idx - 1]
            if idx == len(KNOWN_LOCATIONS) + 1:
                custom = input("Enter custom site name: ").strip()
                if custom:
                    return normalize_site_name(custom)
        elif choice:
            return normalize_site_name(choice)
        print("Invalid selection. Please try again.")


def normalize_site_name(raw: str) -> str:
    for known in KNOWN_LOCATIONS:
        if raw.strip().lower() == known.lower():
            return known
    return re.sub(r"\s+", "_", raw.strip())


def build_datastore_index(datastores: Sequence[DatastoreTarget]) -> DatastoreIndex:
    """Index existing photos/, _processed*, and all logs/ snapshots across all connected datastores."""
    index = DatastoreIndex()
    for store in datastores:
        dest_base = store.dest_base
        if not dest_base.is_dir():
            continue

        for unit_dir in sorted(p for p in dest_base.iterdir() if p.is_dir() and not p.name.startswith(".")):
            unit_name = unit_dir.name
            device_prefix = unit_name.split("_", 1)[0]

            # 1. Active photos/<box>_YYYY-MM-DD folders
            photos_root = unit_dir / "photos"
            if photos_root.is_dir():
                for pdir in sorted(p for p in photos_root.iterdir() if p.is_dir() and not p.name.startswith(".")):
                    index.photo_dirs.setdefault(pdir.name, []).append((store, unit_name, "photos", pdir))

            # 2. Archived _processed* trees (pruned at dated folders so leaf JPEGs are never walked)
            for proc_root in sorted(p for p in unit_dir.glob("_processed*") if p.is_dir()):
                for dirpath, dirnames, _ in os.walk(proc_root):
                    rel = Path(dirpath).relative_to(proc_root)
                    rel_depth = 0 if rel == Path(".") else len(rel.parts)
                    kept: List[str] = []
                    for dname in sorted(dirnames):
                        if dname.startswith(".") or re.match(r"^\d{2}_", dname):
                            continue
                        cand = Path(dirpath) / dname
                        if DATE_DIR_RE.match(dname):
                            index.photo_dirs.setdefault(dname, []).append((store, unit_name, "_processed", cand))
                            continue  # Prune leaf photo folder
                        if rel_depth < 3:
                            kept.append(dname)
                    dirnames[:] = kept

            # 3. All historical log snapshots (newest first)
            logs_root = unit_dir / "logs"
            if logs_root.is_dir():
                snaps = sorted(
                    (p for p in logs_root.iterdir() if p.is_dir() and not p.name.startswith(".")),
                    key=lambda p: p.name,
                    reverse=True,
                )
                for snap in snaps:
                    index.log_dirs_by_device.setdefault(device_prefix, []).append((store, unit_name, snap))

    return index


def quick_match_source_against_dir(src: Path, cand_dst: Path) -> Tuple[int, int, int]:
    """Return (matched_files, total_src_files, matched_bytes) checking exact size at relative path."""
    if not cand_dst.is_dir():
        return 0, 0, 0
    matched = 0
    total = 0
    matched_bytes = 0
    for dirpath, dirnames, filenames in os.walk(src):
        dirnames[:] = [
            d for d in sorted(dirnames)
            if not d.startswith(".") and d != "System Volume Information"
        ]
        for fname in filenames:
            if fname.startswith("."):
                continue
            src_file = Path(dirpath) / fname
            try:
                src_size = src_file.stat().st_size
            except OSError:
                continue
            total += 1
            dst_file = cand_dst / src_file.relative_to(src)
            try:
                dst_stat = dst_file.stat()
            except OSError:
                continue
            if dst_file.is_file() and dst_stat.st_size == src_size:
                matched += 1
                matched_bytes += src_size
    return matched, total, matched_bytes


def is_rclone_size_identical(src: Path, dst: Path) -> bool:
    """Return True if rclone check --one-way --size-only succeeds with 0 differences."""
    chk = run_cmd(
        ["rclone", "check", str(src), str(dst), "--one-way", "--size-only", "--quiet", *_exclude_args()]
    )
    return chk.returncode == 0


def report_existing_uploads(
    selected_sources: List[DiscoveredSource],
    ds_index: DatastoreIndex,
    logger: TeeLogger,
) -> None:
    """Report which source photo/log folders already match existing data across all datastores."""
    logger.log("")
    logger.log("Already-on-Datastore Pre-Check:")
    logger.log("-" * 72)
    for src_obj in selected_sources:
        for job in src_obj.jobs:
            if job.kind == "photos":
                tname = Path(job.dst_rel).name
                candidates = ds_index.photo_dirs.get(tname, [])
                best_full: Optional[Tuple[int, int, DatastoreTarget, Path]] = None
                best_partial: Optional[Tuple[int, int, DatastoreTarget, Path]] = None
                for store, _, _, cand_path in candidates:
                    matched, total, _ = quick_match_source_against_dir(job.src, cand_path)
                    if total > 0 and matched == total:
                        best_full = (matched, total, store, cand_path)
                        break
                    if matched > 0 and (best_partial is None or matched > best_partial[0]):
                        best_partial = (matched, total, store, cand_path)
                if best_full:
                    st, cp = best_full[2], best_full[3]
                    rel_dst = f"{st.label}:{cp.relative_to(st.dest_base)}"
                    logger.log(
                        f"  [ALREADY UPLOADED] {tname} -> {rel_dst} "
                        f"({best_full[0]}/{best_full[1]} files)"
                    )
                elif best_partial:
                    st, cp = best_partial[2], best_partial[3]
                    rel_dst = f"{st.label}:{cp.relative_to(st.dest_base)}"
                    logger.log(
                        f"  [PARTIAL MATCH]    {tname} -> {rel_dst} "
                        f"({best_partial[0]}/{best_partial[1]} files)"
                    )
                else:
                    logger.log(f"  [NEW]              {tname} (not yet on any datastore)")
            else:
                matched_store: Optional[DatastoreTarget] = None
                matched_snap: Optional[Path] = None
                for store, _, snap_path in ds_index.log_dirs_by_device.get(job.device, []):
                    matched, total, _ = quick_match_source_against_dir(job.src, snap_path)
                    if total > 0 and matched == total and is_rclone_size_identical(job.src, snap_path):
                        matched_store = store
                        matched_snap = snap_path
                        break
                if matched_store and matched_snap:
                    rel_dst = f"{matched_store.label}:{matched_snap.relative_to(matched_store.dest_base)}"
                    logger.log(
                        f"  [ALREADY UPLOADED] logs ({job.device}) -> {rel_dst} "
                        f"({job.file_count}/{job.file_count} files)"
                    )
                else:
                    logger.log(
                        f"  [NEW / UPDATED]    logs ({job.device}) (no identical snapshot on datastores)"
                    )
    logger.log("-" * 72)


def _select_store_for_bytes(
    datastores: Sequence[DatastoreTarget],
    remaining_usable: Dict[str, int],
    remaining_raw: Dict[str, int],
    needed_bytes: int,
) -> DatastoreTarget:
    for store in datastores:
        if remaining_usable[store.label] >= needed_bytes:
            remaining_usable[store.label] -= needed_bytes
            remaining_raw[store.label] = max(0, remaining_raw[store.label] - needed_bytes)
            return store
    if len(datastores) == 1 and remaining_raw[datastores[0].label] >= needed_bytes:
        s0 = datastores[0]
        remaining_raw[s0.label] -= needed_bytes
        remaining_usable[s0.label] = max(0, remaining_usable[s0.label] - needed_bytes)
        return s0
    avail_desc = ", ".join(f"{s.label}: {format_bytes(remaining_raw[s.label])} free" for s in datastores)
    raise RuntimeError(
        f"Insufficient datastore space for payload ({format_bytes(needed_bytes)} needed). "
        f"Available: {avail_desc}."
    )


def resolve_job_destinations(
    selected_sources: List[DiscoveredSource],
    device_site_map: Dict[str, str],
    datastores: Sequence[DatastoreTarget],
    timestamp: str,
    ds_index: DatastoreIndex,
    min_free_gb: float,
    auto_yes: bool,
    logger: TeeLogger,
) -> Tuple[List[TransferJob], List[Tuple[Path, Path]]]:
    """Resolve destination paths across primary/overflow datastores with duplicate & capacity routing."""
    all_jobs: List[TransferJob] = []
    sd_config_snapshots: List[Tuple[Path, Path]] = []

    reserve_bytes = int(max(0.0, min_free_gb) * (1024 ** 3))
    remaining_raw: Dict[str, int] = {s.label: s.free_bytes for s in datastores}
    remaining_usable: Dict[str, int] = {}
    for idx, store in enumerate(datastores):
        res = reserve_bytes if idx < len(datastores) - 1 else 0
        remaining_usable[store.label] = max(0, store.free_bytes - res)

    log_jobs_pending: List[Tuple[DiscoveredSource, TransferJob]] = []
    unit_stores_receiving_photos: Dict[str, List[DatastoreTarget]] = {}

    for src_obj in selected_sources:
        for job in src_obj.jobs:
            if job.kind == "logs":
                log_jobs_pending.append((src_obj, job))
                continue

            site = device_site_map[job.device]
            target_unit = f"{job.device}_{site}"
            tname = Path(job.dst_rel).name
            candidates = ds_index.photo_dirs.get(tname, [])

            # 1. Check same-site photos/<tname> across all datastores
            partial_match: Optional[Tuple[DatastoreTarget, Path, int, int, int]] = None
            for store in datastores:
                same_dir = store.dest_base / target_unit / job.dst_rel
                if same_dir.is_dir():
                    matched, total, matched_bytes = quick_match_source_against_dir(job.src, same_dir)
                    if total > 0 and matched == total:
                        if is_rclone_identical(job.src, same_dir):
                            job.target_store = store
                            job.dst = same_dir
                            job.skip_copy = True
                            job.already_uploaded_bytes = job.total_bytes
                            job.status_note = f"[already uploaded on {store.label} ({total}/{total} files), skip copy]"
                            break
                        if is_rclone_size_identical(job.src, same_dir):
                            job.target_store = store
                            job.dst = same_dir
                            job.skip_copy = True
                            job.matched_size_only_archive = True
                            job.already_uploaded_bytes = job.total_bytes
                            job.status_note = f"[already uploaded on {store.label} ({total}/{total} files, size-verified), skip copy]"
                            break
                    elif matched > 0 and (partial_match is None or matched > partial_match[2]):
                        partial_match = (store, same_dir, matched, total, matched_bytes)

            if not job.skip_copy and partial_match is not None:
                p_store, p_dir, matched, total, matched_bytes = partial_match
                needed = max(0, job.total_bytes - matched_bytes)
                if needed <= remaining_raw[p_store.label]:
                    remaining_raw[p_store.label] -= needed
                    remaining_usable[p_store.label] = max(0, remaining_usable[p_store.label] - needed)
                    job.target_store = p_store
                    job.dst = p_dir
                    job.already_uploaded_bytes = matched_bytes
                    job.status_note = (
                        f"[partial on {p_store.label}: {matched}/{total} already uploaded, "
                        f"copying {total - matched} new]"
                    )

            # 2. Check same-site _processed* archives across all datastores
            if not job.skip_copy and job.dst is None:
                for store, u_name, cat, cand_path in candidates:
                    if u_name == target_unit and cat == "_processed":
                        matched, total, _ = quick_match_source_against_dir(job.src, cand_path)
                        if total > 0 and matched == total and is_rclone_size_identical(job.src, cand_path):
                            job.target_store = store
                            job.dst = cand_path
                            job.skip_copy = True
                            job.matched_size_only_archive = True
                            job.already_uploaded_bytes = job.total_bytes
                            rel_dst = f"{store.label}:{cand_path.relative_to(store.dest_base)}"
                            job.status_note = f"[already archived in {rel_dst}, skip copy]"
                            break

            # 3. Check cross-site photos/ or _processed* across all datastores
            if not job.skip_copy and job.dst is None:
                for store, u_name, _, cand_path in candidates:
                    if u_name != target_unit:
                        matched, total, _ = quick_match_source_against_dir(job.src, cand_path)
                        if total > 0 and matched == total and is_rclone_size_identical(job.src, cand_path):
                            rel_dst = f"{store.label}:{cand_path.relative_to(store.dest_base)}"
                            if auto_yes:
                                reuse = True
                            else:
                                ans = input(
                                    f"\n  {tname} is already 100% uploaded at {rel_dst}.\n"
                                    f"  Reuse existing copy instead of duplicating into {target_unit}? [Y/n]: "
                                ).strip().lower()
                                reuse = ans in ("", "y", "yes")
                            if reuse:
                                job.target_store = store
                                job.dst = cand_path
                                job.skip_copy = True
                                job.matched_size_only_archive = True
                                job.already_uploaded_bytes = job.total_bytes
                                job.status_note = f"[already in {rel_dst}, skip duplicate]"
                                break

            # 4. New upload: place on primary or spill over to overflow datastore
            if job.dst is None:
                chosen = _select_store_for_bytes(datastores, remaining_usable, remaining_raw, job.total_bytes)
                job.target_store = chosen
                job.dst = chosen.dest_base / target_unit / job.dst_rel
                if chosen.role == "overflow":
                    job.status_note = f"[OVERFLOW -> {chosen.label}]"

            if not job.skip_copy and job.target_store is not None:
                lst = unit_stores_receiving_photos.setdefault(target_unit, [])
                if job.target_store not in lst:
                    lst.append(job.target_store)
            all_jobs.append(job)

    # Second pass: resolve log jobs across ALL historical snapshots & mirror onto overflow drives when used
    for src_obj, job in log_jobs_pending:
        site = device_site_map[job.device]
        target_unit = f"{job.device}_{site}"
        suffix = job.source_type
        device_snaps = ds_index.log_dirs_by_device.get(job.device, [])
        receiving_stores = unit_stores_receiving_photos.get(target_unit, [])

        # 1. Check same-site historical log snapshots across all datastores (only skip if not writing to another new store)
        matched_same_site = False
        for store, u_name, snap_dir in device_snaps:
            if u_name != target_unit:
                continue
            matched, total, _ = quick_match_source_against_dir(job.src, snap_dir)
            if total > 0 and matched == total:
                ident = is_rclone_identical(job.src, snap_dir)
                size_ident = ident or is_rclone_size_identical(job.src, snap_dir)
                if size_ident:
                    # If photos only went to this same store (or no new photos), skip log copy completely
                    extra_stores = [s for s in receiving_stores if s != store]
                    if not extra_stores:
                        job.target_store = store
                        job.dst = snap_dir
                        job.skip_copy = True
                        job.matched_size_only_archive = not ident
                        job.already_uploaded_bytes = job.total_bytes
                        rel_dst = f"{store.label}:{snap_dir.relative_to(store.dest_base)}"
                        job.status_note = (
                            f"[already uploaded in {rel_dst}"
                            + ("" if ident else " (size-verified)")
                            + ", skip copy]"
                        )
                        if job.source_type == "sd" and not (snap_dir / "config_snapshot" / "state").is_dir():
                            sd_config_snapshots.append((src_obj.mountpoint, snap_dir))
                        all_jobs.append(job)
                    else:
                        # Photos went to an overflow store that doesn't have these logs yet
                        for idx_s, target_store in enumerate(extra_stores):
                            clone = dataclasses.replace(job)
                            if idx_s > 0:
                                clone.tag = f"{job.tag}_{target_store.label}"
                            remaining_raw[target_store.label] = max(0, remaining_raw[target_store.label] - clone.total_bytes)
                            remaining_usable[target_store.label] = max(0, remaining_usable[target_store.label] - clone.total_bytes)
                            clone.target_store = target_store
                            clone.dst = target_store.dest_base / target_unit / "logs" / f"{timestamp}_{suffix}"
                            if target_store.role == "overflow":
                                clone.status_note = f"[OVERFLOW -> {target_store.label}]"
                            if clone.source_type == "sd":
                                sd_config_snapshots.append((src_obj.mountpoint, clone.dst))
                            all_jobs.append(clone)
                    matched_same_site = True
                    break

        if matched_same_site:
            continue

        # 2. Cross-site historical log snapshots (when no new photos are being written to target_unit)
        cross_match_note = ""
        for store, u_name, snap_dir in device_snaps:
            if u_name == target_unit:
                continue
            matched, total, _ = quick_match_source_against_dir(job.src, snap_dir)
            if total > 0 and matched == total and is_rclone_size_identical(job.src, snap_dir):
                rel_dst = f"{store.label}:{snap_dir.relative_to(store.dest_base)}"
                if not receiving_stores:
                    job.target_store = store
                    job.dst = snap_dir
                    job.skip_copy = True
                    job.matched_size_only_archive = True
                    job.already_uploaded_bytes = job.total_bytes
                    job.status_note = f"[already in {rel_dst}, skip duplicate]"
                    all_jobs.append(job)
                    matched_same_site = True
                else:
                    cross_match_note = f"[note: also matches {rel_dst}]"
                break

        if matched_same_site:
            continue

        # 3. Copy logs to every datastore receiving new photos for this unit (or pick store by capacity)
        target_stores = receiving_stores if receiving_stores else [
            _select_store_for_bytes(datastores, remaining_usable, remaining_raw, job.total_bytes)
        ]
        for idx_s, t_store in enumerate(target_stores):
            ljob = job if idx_s == 0 else dataclasses.replace(job, tag=f"{job.tag}_{t_store.label}")
            if receiving_stores:
                remaining_raw[t_store.label] = max(0, remaining_raw[t_store.label] - ljob.total_bytes)
                remaining_usable[t_store.label] = max(0, remaining_usable[t_store.label] - ljob.total_bytes)
            ljob.target_store = t_store
            ljob.dst = t_store.dest_base / target_unit / "logs" / f"{timestamp}_{suffix}"
            notes = []
            if t_store.role == "overflow":
                notes.append(f"[OVERFLOW -> {t_store.label}]")
            if cross_match_note:
                notes.append(cross_match_note)
            if notes:
                ljob.status_note = " ".join(notes)
            if ljob.source_type == "sd":
                sd_config_snapshots.append((src_obj.mountpoint, ljob.dst))
            all_jobs.append(ljob)

    # Preserve deterministic order (logs before photos per source)
    all_jobs.sort(key=lambda j: (0 if j.kind == "logs" else 1, j.tag))
    return all_jobs, sd_config_snapshots


def is_rclone_identical(src: Path, dst: Path) -> bool:
    """Return True if rclone detects zero pending diffs and check passes."""
    dry = run_cmd(
        [
            "rclone",
            "copy",
            str(src),
            str(dst),
            "--modify-window",
            "2s",
            "--metadata=false",
            "--dry-run",
            "--stats=0",
            "--log-level=NOTICE",
            *_exclude_args(),
        ]
    )
    pending = [
        line for line in (dry.stdout + "\n" + dry.stderr).splitlines()
        if line.strip() and "Config file" not in line
    ]
    if pending:
        return False
    chk = run_cmd(
        ["rclone", "check", str(src), str(dst), "--one-way", "--size-only", "--quiet", *_exclude_args()]
    )
    return chk.returncode == 0


def _exclude_args() -> List[str]:
    args: List[str] = []
    for pat in EXCLUDED_PATTERNS:
        args.extend(["--exclude", pat])
    return args


def verify_job(
    job: TransferJob,
    report_dir: Path,
    use_checksum: bool,
    logger: TeeLogger,
) -> None:
    """Three-gate verification: rclone check, audit report check, and Python size walk."""
    assert job.dst is not None
    report_dir.mkdir(parents=True, exist_ok=True)
    audit_file = report_dir / f"{job.tag}_audit.txt"
    missing_file = report_dir / f"{job.tag}_missing.txt"
    error_file = report_dir / f"{job.tag}_errors.txt"

    logger.log(f"Checking [{job.tag}]: {job.src} <-> {job.dst}")
    check_cmd = [
        "rclone",
        "check",
        str(job.src),
        str(job.dst),
        "--one-way",
        "--checkers",
        "8",
        "--progress",
        "--stats",
        "5s",
        "--combined",
        str(audit_file),
        "--missing-on-dst",
        str(missing_file),
        "--error",
        str(error_file),
        *_exclude_args(),
    ]
    if not use_checksum:
        check_cmd.append("--size-only")

    rc = run_rclone_streaming(check_cmd, logger)
    if rc != 0:
        raise RuntimeError(f"rclone check exited with {rc} for {job.tag}. See {report_dir}")

    # Gate 2: Inspect rclone check audit outputs
    audit_lines = [l for l in audit_file.read_text(encoding="utf-8", errors="ignore").splitlines() if l.strip()]
    matched = sum(1 for l in audit_lines if l.startswith("="))
    non_match = sum(1 for l in audit_lines if not l.startswith("="))
    missing = len([l for l in missing_file.read_text(encoding="utf-8", errors="ignore").splitlines() if l.strip()])
    errs = len([l for l in error_file.read_text(encoding="utf-8", errors="ignore").splitlines() if l.strip()])

    if missing != 0 or errs != 0 or non_match != 0 or matched != job.file_count:
        raise RuntimeError(
            f"rclone audit mismatch for {job.tag}: expected={job.file_count}, "
            f"matched={matched}, missing={missing}, errors={errs}, non_match={non_match}"
        )

    # Gate 2b: Timestamp check when not in --checksum mode (skip for size-verified archives)
    if not use_checksum and not job.matched_size_only_archive:
        ts_res = run_cmd(
            [
                "rclone",
                "copy",
                str(job.src),
                str(job.dst),
                "--modify-window",
                "2s",
                "--metadata=false",
                "--checkers",
                "8",
                "--dry-run",
                "--stats",
                "0",
                "--log-level",
                "NOTICE",
                *_exclude_args(),
            ]
        )
        diffs = [
            l for l in (ts_res.stdout + "\n" + ts_res.stderr).splitlines()
            if l.strip() and "Config file" not in l
        ]
        if diffs:
            ts_file = report_dir / f"{job.tag}_time_mismatches.txt"
            ts_file.write_text("\n".join(diffs) + "\n", encoding="utf-8")
            raise RuntimeError(
                f"Size/timestamp mismatch detected for {job.tag}. See {ts_file}"
            )

    # Gate 3: Independent Python filesystem size & existence check
    verified_files = 0
    verified_bytes = 0
    for dirpath, dirnames, filenames in os.walk(job.src):
        dirnames[:] = [
            d for d in sorted(dirnames)
            if not d.startswith(".") and d != "System Volume Information"
        ]
        for fname in filenames:
            if fname.startswith("."):
                continue
            src_file = Path(dirpath) / fname
            rel = src_file.relative_to(job.src)
            dst_file = job.dst / rel
            if not dst_file.is_file():
                raise RuntimeError(f"Independent check failed: missing destination file {dst_file}")
            src_size = src_file.stat().st_size
            dst_size = dst_file.stat().st_size
            if src_size != dst_size:
                raise RuntimeError(
                    f"Independent check failed: size mismatch for {dst_file} "
                    f"(src={src_size}, dst={dst_size})"
                )
            verified_files += 1
            verified_bytes += src_size

    if verified_files != job.file_count:
        raise RuntimeError(
            f"Independent check count mismatch for {job.tag}: "
            f"verified={verified_files}, expected={job.file_count}"
        )

    logger.log(
        f"  OK: Verified {verified_files}/{job.file_count} files "
        f"({format_bytes(verified_bytes)})"
    )


def _copy_file_exfat_safe(src: Union[str, os.PathLike], dst: Union[str, os.PathLike]) -> str:
    dst_path = Path(dst)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst_path)
    try:
        shutil.copystat(src, dst_path)
    except OSError:
        pass
    return str(dst_path)


def copy_sd_config_snapshot(mountpoint: Path, log_dst: Path) -> None:
    snap_dir = log_dst / "config_snapshot"
    snap_dir.mkdir(parents=True, exist_ok=True)
    sd_mothbox = mountpoint / "home" / "pi" / "Desktop" / "Mothbox"
    boot_custom = mountpoint.parent / "bootfs" / "mothbox_custom"
    for cfg in (
        sd_mothbox / "mothbox_settings.csv",
        boot_custom / "mothbox_settings.csv",
        boot_custom / "camera_settings.csv",
    ):
        if cfg.is_file():
            _copy_file_exfat_safe(cfg, snap_dir / cfg.name)
    state_dir = mountpoint / "var" / "lib" / "mothbox" / "state"
    if state_dir.is_dir():
        dst_state = snap_dir / "state"
        shutil.copytree(state_dir, dst_state, dirs_exist_ok=True, copy_function=_copy_file_exfat_safe)


def check_purge_permissions(sources: Sequence[DiscoveredSource]) -> Tuple[bool, List[str]]:
    """Verify source media is writable before copying if cleanup will occur."""
    warnings: List[str] = []
    sd_backedup_writable = True
    for src in sources:
        if src.source_type == "usb":
            for udir in src.usb_purge_dirs:
                if not os.access(udir.parent, os.W_OK) or not os.access(udir, os.W_OK):
                    raise PermissionError(
                        f"Source USB folder '{udir}' is not writable by {getpass.getuser()}; "
                        "post-verify cleanup would fail."
                    )
        else:
            sd_photos = src.root_path / "photos"
            if src.sd_photos_purge_items and not os.access(sd_photos, os.W_OK):
                raise PermissionError(
                    f"Source SD folder '{sd_photos}' is not writable by {getpass.getuser()}; "
                    "re-run with --keep-source or fix permissions."
                )
            sd_backedup = src.root_path / "photos_backedup"
            if src.sd_backedup_purge_items:
                if not os.access(sd_backedup, os.W_OK) or any(
                    item.is_dir() and not os.access(item, os.W_OK)
                    for item in src.sd_backedup_purge_items
                ):
                    sd_backedup_writable = False
                    warnings.append(
                        f"Note: {sd_backedup} contains root-owned entries; "
                        "will use sudo during post-verify cleanup."
                    )
    return sd_backedup_writable, warnings


def purge_verified_sources(
    sources: Sequence[DiscoveredSource],
    sd_backedup_writable: bool,
    logger: TeeLogger,
) -> List[str]:
    status_lines: List[str] = []
    for src in sources:
        if src.source_type == "usb":
            for udir in src.usb_purge_dirs:
                if udir.exists():
                    logger.log(f"Purging verified USB folder: {udir}")
                    shutil.rmtree(udir)
            os.sync()
            status_lines.append(f"USB [{src.label}]: purged {len(src.usb_purge_dirs)} folder(s)")
        else:
            sd_photos = src.root_path / "photos"
            if src.sd_photos_purge_items:
                logger.log(f"Purging verified SD photos/: {sd_photos}")
                for item in src.sd_photos_purge_items:
                    if item.is_dir():
                        shutil.rmtree(item)
                    elif item.exists():
                        item.unlink()
                os.sync()
                status_lines.append(f"SD [{src.label}]: purged photos/")

            if src.sd_backedup_purge_items:
                sd_backedup = src.root_path / "photos_backedup"
                if sd_backedup_writable:
                    logger.log(f"Purging verified SD photos_backedup/: {sd_backedup}")
                    for item in src.sd_backedup_purge_items:
                        if item.is_dir():
                            shutil.rmtree(item)
                        elif item.exists():
                            item.unlink()
                    os.sync()
                    status_lines.append(f"SD [{src.label}]: purged photos_backedup/")
                else:
                    logger.log(f"Purging root-owned SD photos_backedup/ via sudo: {sd_backedup}")
                    targets = [str(item) for item in src.sd_backedup_purge_items if item.exists()]
                    if targets:
                        rc = subprocess.run(["sudo", "-n", "rm", "-rf", "--", *targets]).returncode
                        if rc != 0 and sys.stdin.isatty():
                            rc = subprocess.run(["sudo", "rm", "-rf", "--", *targets]).returncode
                        remaining = [p for p in src.sd_backedup_purge_items if p.exists()]
                        if rc == 0 and not remaining:
                            os.sync()
                            status_lines.append(f"SD [{src.label}]: purged photos_backedup/ (via sudo)")
                        else:
                            logger.log(
                                f"WARNING: Could not purge root-owned {sd_backedup} (rc={rc}); "
                                "re-run cleanup with sudo.",
                                stream=sys.stderr,
                            )
                            status_lines.append(f"SD [{src.label}]: skipped root-owned photos_backedup/")

            sd_logs = src.root_path / "logs"
            if sd_logs.is_dir():
                removed_logs = 0
                for log_file in list(sd_logs.iterdir()):
                    if log_file.is_file() and not log_file.name.startswith("."):
                        log_file.unlink()
                        removed_logs += 1
                os.sync()
                status_lines.append(f"SD [{src.label}]: cleared {removed_logs} log file(s)")
    return status_lines


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Auto-discover Mothbox USB/SD media, sync via rclone with progress & 3-gate verification to WD2TB, and safely purge verified source media."
    )
    parser.add_argument(
        "-l",
        "--site",
        "--location",
        dest="site",
        help="Deployment site for all discovered units (e.g. Selwyn, Kosciuszko, Glenhare).",
    )
    parser.add_argument(
        "-s",
        "--source",
        help="Explicit source mount path (if omitted, auto-discovers attached Mothbox USB/SD media).",
    )
    parser.add_argument(
        "-d",
        "--dest",
        help="Explicit single destination base directory (disables auto-discovery of WD2TB / 2-TB-WD).",
    )
    parser.add_argument(
        "--prefer-overflow",
        action="store_true",
        help="Write new uploads to the overflow drive (2-TB-WD) first when connected.",
    )
    parser.add_argument(
        "--min-free-gb",
        type=float,
        default=2.0,
        help="Minimum free space (GiB) to preserve on primary drive before spilling to overflow (default: 2.0).",
    )
    parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Simulate discovery, sorting, and rclone copy without writing or deleting any files.",
    )
    parser.add_argument(
        "--keep-source",
        "--copy-only",
        action="store_true",
        help="Keep original files on source media after verification instead of cleaning up for reuse.",
    )
    parser.add_argument(
        "--checksum",
        action="store_true",
        help="Verify with full MD5 checksums during rclone check (slower on large media).",
    )
    parser.add_argument(
        "--mount-unmounted",
        action="store_true",
        help="Attempt to mount unmounted removable partitions during source discovery.",
    )
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Skip interactive media selection and confirmation prompts.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    if shutil.which("rclone") is None:
        print("ERROR: 'rclone' is not installed or not in PATH.", file=sys.stderr)
        return 1

    timestamp = dt.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    log_path = REPO_LOG_DIR / f"sync_{timestamp}.log"
    logger = TeeLogger(log_path)

    try:
        logger.log("=" * 72)
        logger.log("  Mothbox Media Sync & Verification Pipeline")
        logger.log("=" * 72)
        logger.log(f"Session log: {log_path}")

        datastores = discover_datastores(
            explicit_dest=args.dest,
            prefer_overflow=args.prefer_overflow,
            dry_run=args.dry_run,
            logger=logger,
        )
        for store in datastores:
            tag = "Primary " if store.role == "primary" else "Overflow"
            logger.log(
                f"Datastore [{tag}]: {store.dest_base} "
                f"(label={store.label}, free={format_bytes(store.free_bytes)})"
            )

        dest_mounts = {s.mount_root for s in datastores}
        sources, unmounted = scan_mothbox_sources(
            dest_mounts=dest_mounts,
            explicit_source=args.source,
            mount_unmounted=args.mount_unmounted,
            logger=logger,
        )

        if unmounted:
            desc = ", ".join(f"{b.path} ({b.label or b.fstype})" for b in unmounted)
            logger.log(
                f"Info: Ignored unmounted removable partition(s): {desc} "
                "(mount or pass --mount-unmounted to include)."
            )

        if not sources:
            logger.log("No attached Mothbox USB drives or SD cards found to sync.")
            return 0

        selected = prompt_select_sources(sources, auto_yes=args.yes, logger=logger)
        if not selected:
            logger.log("No media selected. Exiting.")
            return 0

        ds_index = build_datastore_index(datastores)
        report_existing_uploads(selected, ds_index, logger)

        # Resolve site per detected device
        device_dates: Dict[str, List[str]] = {}
        for src in selected:
            for job in src.jobs:
                device_dates.setdefault(job.device, [])
                if job.kind == "photos":
                    device_dates[job.device].append(job.src.name)

        device_site_map: Dict[str, str] = {}
        for dev in sorted(device_dates):
            device_site_map[dev] = prompt_site_for_device(
                dev, sorted(set(device_dates[dev])), args.site
            )

        jobs, sd_snapshots = resolve_job_destinations(
            selected_sources=selected,
            device_site_map=device_site_map,
            datastores=datastores,
            timestamp=timestamp,
            ds_index=ds_index,
            min_free_gb=args.min_free_gb,
            auto_yes=args.yes,
            logger=logger,
        )

        # Space summary across all targets
        total_photos = sum(j.file_count for j in jobs if j.kind == "photos")
        total_logs = sum(j.file_count for j in jobs if j.kind == "logs")
        total_zero = sum(j.zero_byte_count for j in jobs if j.kind == "photos")
        total_bytes = sum(j.total_bytes for j in jobs if not j.skip_copy)

        est_new_bytes = sum(
            max(0, j.total_bytes - j.already_uploaded_bytes)
            for j in jobs
            if not j.skip_copy
        )

        sd_backedup_writable = True
        if not args.dry_run and not args.keep_source:
            sd_backedup_writable, perm_warnings = check_purge_permissions(selected)
            for warn in perm_warnings:
                logger.log(warn)

        logger.log("")
        logger.log("=" * 72)
        logger.log("  MOTHBOX SYNC PLAN")
        logger.log("=" * 72)
        logger.log(
            "  Device -> Site    : "
            + " ".join(f"{d}->{device_site_map[d]}" for d in sorted(device_site_map))
        )
        logger.log(
            f"  Jobs Planned      : {len(jobs)} ({total_photos} photos, {total_logs} logs, "
            f"0-byte photos: {total_zero})"
        )
        logger.log(
            f"  Payload / Est New : {format_bytes(total_bytes)} / ~{format_bytes(est_new_bytes)}"
        )
        for store in datastores:
            logger.log(
                f"  Dest Free ({store.label:<7}): {format_bytes(store.free_bytes)} ({store.role})"
            )
        logger.log(
            f"  Verify Mode       : {'MD5 checksum + size' if args.checksum else 'Size + timestamp (2s) + Python byte walk'}"
        )
        logger.log(
            f"  Cleanup After Ok  : {'NO (dry-run)' if args.dry_run else ('NO (--keep-source)' if args.keep_source else 'YES (verified move)')}"
        )
        logger.log("-" * 72)
        for idx, job in enumerate(jobs, start=1):
            if job.status_note:
                skip_note = f" {job.status_note}"
            elif job.skip_copy:
                skip_note = " [up-to-date, skip copy]"
            else:
                skip_note = ""
            logger.log(
                f"  [{idx:2d}] ({job.source_type} {job.kind:<6}) {job.src}\n"
                f"       ==> {job.dst}{skip_note}"
            )
        logger.log("=" * 72)

        if total_zero > 0:
            logger.log(
                f"  NOTE: {total_zero} zero-byte file(s) found (likely unclean field power loss); "
                "they will still be copied and verified."
            )

        if not args.yes:
            confirm = input("\nProceed with sync? [y/N]: ").strip().lower()
            if confirm not in ("y", "yes"):
                logger.log("Aborted by user.")
                return 0

        # Phase 1: rclone copy
        logger.log("\n=== [1/3] Syncing media via rclone ===")
        for job in jobs:
            assert job.dst is not None and job.target_store is not None
            if job.skip_copy:
                logger.log(f"-> [{job.source_type} {job.kind}] Already up-to-date: {job.dst} (skipped)")
                continue
            logger.log(f"\n-> [{job.source_type} {job.kind}] {job.src} ==> {job.dst}")
            if not args.dry_run:
                try:
                    unit_name = job.dst.relative_to(job.target_store.dest_base).parts[0]
                except ValueError:
                    unit_name = f"{job.device}_{device_site_map[job.device]}"
                unit_root = job.target_store.dest_base / unit_name
                for sub in ("photos", "logs", "backup_reports"):
                    (unit_root / sub).mkdir(parents=True, exist_ok=True)
                job.dst.mkdir(parents=True, exist_ok=True)
            copy_cmd = [
                "rclone",
                "copy",
                str(job.src),
                str(job.dst),
                "--modify-window",
                "2s",
                "--metadata=false",
                "--progress",
                "--stats",
                "5s",
                "--transfers",
                "4",
                "--checkers",
                "8",
                *_exclude_args(),
            ]
            if args.dry_run:
                copy_cmd.append("--dry-run")
            rc = run_rclone_streaming(copy_cmd, logger)
            if rc != 0:
                raise RuntimeError(f"rclone copy failed (exit {rc}) for {job.src}")

        if args.dry_run:
            logger.log("\n=== Dry-run complete (no files written, verified, or deleted) ===")
            return 0

        # Phase 2: 3-Gate Verification
        logger.log("\n=== [2/3] Verifying every transferred file ===")
        jobs_by_store_unit: Dict[Tuple[str, str], Tuple[DatastoreTarget, List[TransferJob]]] = {}
        for job in jobs:
            assert job.dst is not None and job.target_store is not None
            store = job.target_store
            try:
                unit_name = job.dst.relative_to(store.dest_base).parts[0]
            except ValueError:
                unit_name = f"{job.device}_{device_site_map[job.device]}"
            key = (store.label, unit_name)
            if key not in jobs_by_store_unit:
                jobs_by_store_unit[key] = (store, [])
            jobs_by_store_unit[key][1].append(job)
            report_dir = store.dest_base / unit_name / "backup_reports" / timestamp
            verify_job(job, report_dir, use_checksum=args.checksum, logger=logger)

        for mnt, log_dst in sd_snapshots:
            copy_sd_config_snapshot(mnt, log_dst)

        # Phase 3: Cleanup verified sources
        logger.log("\n=== [3/3] Post-verification source cleanup ===")
        if args.keep_source:
            purge_status = ["Kept all source files (--keep-source)."]
            logger.log(purge_status[0])
        else:
            purge_status = purge_verified_sources(selected, sd_backedup_writable, logger)

        # Write per-(store, unit) backup summary reports
        for (store_label, unit_name) in sorted(jobs_by_store_unit):
            store, unit_jobs = jobs_by_store_unit[(store_label, unit_name)]
            unit_dir = store.dest_base / unit_name
            report_dir = unit_dir / "backup_reports" / timestamp
            report_dir.mkdir(parents=True, exist_ok=True)
            summary_path = report_dir / "backup_summary.txt"
            dest_free_after = format_bytes(shutil.disk_usage(store.mount_root).free)
            lines = [
                "",
                "=" * 72,
                f"  MOTHBOX SYNC COMPLETE ({unit_name} @ {store_label})",
                "=" * 72,
                f"  Timestamp       : {timestamp}",
                f"  Datastore       : {store_label} ({store.role})",
                f"  Destination     : {unit_dir}",
                f"  Free Space Now  : {dest_free_after}",
                f"  Cleanup Status  : {'; '.join(purge_status)}",
                f"  Audit Reports   : {report_dir}",
                "  Jobs Verified   :",
            ]
            for job in unit_jobs:
                lines.append(f"    - [{job.source_type} {job.kind}] {job.src} -> {job.dst}")
            lines.append("=" * 72)
            text = "\n".join(lines) + "\n"
            summary_path.write_text(text, encoding="utf-8")
            logger.log(text.rstrip())

        return 0
    except KeyboardInterrupt:
        logger.log("\nInterrupted by user. No unverified deletions were performed.", stream=sys.stderr)
        return 130
    except Exception as exc:
        logger.log(f"\nERROR: {exc}", stream=sys.stderr)
        logger.log("Source files were left untouched.", stream=sys.stderr)
        return 1
    finally:
        logger.close()


if __name__ == "__main__":
    sys.exit(main())
