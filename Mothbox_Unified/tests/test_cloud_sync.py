#!/usr/bin/env python3
"""
Unit tests for Mothbox_Unified/CloudSync.py (standard library unittest + mocks only):
  - Day-folder discovery across SD (photos/, photos_backedup/) and USB (/proc/mounts fallback)
  - `<box>_YYYY-MM-DD` -> `<rclone_remote>/<box>/photos/<YYYY-MM-DD>/` mapping
  - Exact `rclone copy` flags (never `move`) and 10-minute shutdown buffer enforcement
  - Verified pruning guard (`rclone check --one-way`, never `--size-only`):
      * exit 0 deletes aged folder; non-zero NEVER deletes
      * disk_prune_threshold_pct prunes oldest verified folders first (even if younger
        than local_retention_days) and skips unverified folders safely
  - Health report (.json/.txt) generation (git SHA fallback, read_power, camera.txt,
    dirty_boot_count) and `notify_url` elevated priority on warnings
  - CLI flags (--sync-runtime, --settings, --dry-run) exiting 0 on success
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

_HERE = Path(__file__).resolve().parent
_UNIFIED = _HERE.parent
sys.path.insert(0, str(_UNIFIED))

import CloudSync  # noqa: E402


class TestCloudSyncDiscoveryAndSettings(unittest.TestCase):
    def test_load_settings_defaults_when_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = CloudSync.load_cloudsync_settings(Path(tmp) / "missing.csv")
        self.assertEqual(settings["rclone_remote"], "gdrive:Mothbox")
        self.assertEqual(settings["sync_runtime"], 90)
        self.assertEqual(settings["local_retention_days"], 5)
        self.assertEqual(settings["disk_prune_threshold_pct"], 80.0)
        self.assertEqual(settings["notify_url"], "")

    def test_load_settings_parses_bom_csv_and_clamps_invalid(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "settings.csv"
            csv_path.write_text(
                "\ufeffSETTING,VALUE,DETAILS\r\n"
                "rclone_remote,gdrive:FieldMoth,remote\r\n"
                "sync_runtime,75,mins\r\n"
                "local_retention_days,3,days\r\n"
                "disk_prune_threshold_pct,85,pct\r\n"
                "notify_url,https://ntfy.sh/mothbox-test,url\r\n"
                "bat_20perVolts,20.8,volts\r\n",
                encoding="utf-8",
            )
            settings = CloudSync.load_cloudsync_settings(csv_path)
        self.assertEqual(settings["rclone_remote"], "gdrive:FieldMoth")
        self.assertEqual(settings["sync_runtime"], 75)
        self.assertEqual(settings["local_retention_days"], 3)
        self.assertEqual(settings["disk_prune_threshold_pct"], 85.0)
        self.assertEqual(settings["notify_url"], "https://ntfy.sh/mothbox-test")
        self.assertEqual(settings["bat_20perVolts"], 20.8)

    def test_load_settings_range_validation_matches_scheduler(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "edge_settings.csv"
            csv_path.write_text(
                "\ufeffSETTING,VALUE\r\n"
                "local_retention_days,-1\r\n"
                "disk_prune_threshold_pct,100\r\n"
                "sync_runtime,500\r\n",
                encoding="utf-8",
            )
            settings = CloudSync.load_cloudsync_settings(csv_path)
            self.assertEqual(settings["local_retention_days"], 5)
            self.assertEqual(settings["disk_prune_threshold_pct"], 100.0)
            self.assertEqual(settings["sync_runtime"], 90)

            csv_path.write_text(
                "SETTING,VALUE\n"
                "disk_prune_threshold_pct,101\n"
                "sync_runtime,0\n",
                encoding="utf-8",
            )
            settings2 = CloudSync.load_cloudsync_settings(csv_path)
            self.assertEqual(settings2["disk_prune_threshold_pct"], 80.0)
            self.assertEqual(settings2["sync_runtime"], 90)

            csv_path.write_text(
                "SETTING,VALUE\n"
                "disk_prune_threshold_pct,0\n"
                "sync_runtime,360\n",
                encoding="utf-8",
            )
            settings3 = CloudSync.load_cloudsync_settings(csv_path)
            self.assertEqual(settings3["disk_prune_threshold_pct"], 80.0)
            self.assertEqual(settings3["sync_runtime"], 360)

    def test_resolve_box_name_from_state_with_hostname_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            with patch.object(CloudSync, "resolve_read", side_effect=lambda p: p), \
                 patch("socket.gethostname", return_value="fallback-pi"):
                self.assertEqual(CloudSync.resolve_box_name(state), "fallback-pi")

                (state / "name.txt").write_text("name=errorname\n", encoding="utf-8")
                self.assertEqual(CloudSync.resolve_box_name(state), "fallback-pi")

                (state / "name.txt").write_text("name=wittyBee\n", encoding="utf-8")
                self.assertEqual(CloudSync.resolve_box_name(state), "wittyBee")

    def test_discover_external_mounts_proc_mounts_fallback_without_psutil(self):
        with tempfile.TemporaryDirectory() as tmp:
            usb_dir = Path(tmp) / "media" / "usb1"
            usb_dir.mkdir(parents=True)
            sd_boot = Path(tmp) / "media" / "boot"
            sd_boot.mkdir(parents=True)
            ghost_dir = Path(tmp) / "media" / "ghost"
            ghost_dir.mkdir(parents=True)

            proc_mounts = Path(tmp) / "mounts"
            proc_mounts.write_text(
                f"/dev/sda1 /media/usb1 ext4 rw 0 0\n"
                f"/dev/mmcblk0p1 /media/boot vfat rw 0 0\n"
                f"/dev/sdb1 /media/ghost vfat rw 0 0\n"
                f"/dev/nvme0n1p1 /home ext4 rw 0 0\n",
                encoding="utf-8",
            )

            def fake_statvfs(path_str):
                if str(path_str) == "/media/ghost":
                    return (0, 0)
                return (1000_000_000, 400_000_000)

            with patch.object(CloudSync, "psutil", None), \
                 patch.object(CloudSync, "get_storage_info", side_effect=fake_statvfs), \
                 patch("pathlib.Path.is_dir", return_value=True):
                mounts = CloudSync.discover_external_mounts(proc_mounts_path=proc_mounts)

            self.assertIn(Path("/media/usb1"), mounts)
            self.assertNotIn(Path("/media/boot"), mounts)
            self.assertNotIn(Path("/media/ghost"), mounts)
            self.assertNotIn(Path("/home"), mounts)

    def test_discover_day_folders_sd_and_usb_and_remote_mapping(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            photos = root / "photos"
            backedup = root / "photos_backedup"
            usb_mount = root / "usb0"
            (photos / "wittyBee_2026-12-16").mkdir(parents=True)
            (photos / "invalid_folder").mkdir(parents=True)
            (photos / "wittyBee_2026-99-99").mkdir(parents=True)
            (backedup / "wittyBee_2026-12-14").mkdir(parents=True)
            (usb_mount / "photos_backup_wittyBee" / "wittyBee_2026-12-15").mkdir(parents=True)
            (usb_mount / "photos" / "2026-12-13").mkdir(parents=True)

            folders = CloudSync.discover_day_folders(
                box_name="wittyBee",
                rclone_remote="gdrive:Mothbox/",
                photos_dir=photos,
                photos_backedup_dir=backedup,
                external_mounts={usb_mount: (1000, 500)},
            )

            dates = [f["date_str"] for f in folders]
            self.assertEqual(dates, ["2026-12-16", "2026-12-15", "2026-12-14", "2026-12-13"])
            self.assertEqual(
                folders[0]["remote_dir"],
                "gdrive:Mothbox/wittyBee/photos/2026-12-16/",
            )
            self.assertEqual(
                folders[3]["remote_dir"],
                "gdrive:Mothbox/wittyBee/photos/2026-12-13/",
            )
            self.assertTrue(folders[0]["is_sd"])
            self.assertFalse(folders[1]["is_sd"])

    def test_resolve_rclone_config_prefers_env_then_root_then_pi(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            env_cfg = t / "env.conf"
            root_cfg = t / "root.conf"
            pi_cfg = t / "pi.conf"
            pi_cfg.write_text("[gdrive]\n", encoding="utf-8")

            # Neither env nor root exists -> falls back to pi_cfg
            self.assertEqual(
                CloudSync.resolve_rclone_config(env={}, candidates=(root_cfg, pi_cfg)),
                str(pi_cfg),
            )
            # Root exists -> prefers root over pi
            root_cfg.write_text("[gdrive]\n", encoding="utf-8")
            self.assertEqual(
                CloudSync.resolve_rclone_config(env={}, candidates=(root_cfg, pi_cfg)),
                str(root_cfg),
            )
            # Env RCLONE_CONFIG exists -> prefers env
            env_cfg.write_text("[gdrive]\n", encoding="utf-8")
            self.assertEqual(
                CloudSync.resolve_rclone_config(env={"RCLONE_CONFIG": str(env_cfg)}, candidates=(root_cfg, pi_cfg)),
                str(env_cfg),
            )
            # None exist -> returns None
            self.assertIsNone(
                CloudSync.resolve_rclone_config(env={}, candidates=(t / "missing1.conf", t / "missing2.conf"))
            )
            # PermissionError on inaccessible candidate (e.g. non-root statting /root) -> safely skipped
            with patch("pathlib.Path.is_file", side_effect=[PermissionError("denied"), True]), \
                 patch("os.access", return_value=True):
                self.assertEqual(
                    CloudSync.resolve_rclone_config(env={}, candidates=(Path("/root/x.conf"), pi_cfg)),
                    str(pi_cfg),
                )

            # Command builders include --config only when rclone_config is provided
            cmd_no_cfg = CloudSync.build_rclone_copy_cmd("/src", "gdrive:Mothbox/x/")
            self.assertNotIn("--config", cmd_no_cfg)
            cmd_with_cfg = CloudSync.build_rclone_copy_cmd("/src", "gdrive:Mothbox/x/", rclone_config=str(pi_cfg))
            self.assertIn("--config", cmd_with_cfg)
            idx = cmd_with_cfg.index("--config")
            self.assertEqual(cmd_with_cfg[idx + 1], str(pi_cfg))

            recorded = []
            CloudSync.verify_remote_folder(
                "/src",
                "gdrive:Mothbox/x/",
                run_fn=lambda cmd, **kw: recorded.append(cmd) or subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
                rclone_config=str(pi_cfg),
            )
            self.assertIn("--config", recorded[0])
            self.assertEqual(recorded[0][recorded[0].index("--config") + 1], str(pi_cfg))
            CloudSync.verify_remote_folder(
                "/src",
                "gdrive:Mothbox/x/",
                run_fn=lambda cmd, **kw: recorded.append(cmd) or subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
                rclone_config=None,
            )
            self.assertNotIn("--config", recorded[1])


class TestCloudSyncTransferAndBuffer(unittest.TestCase):
    def test_rclone_copy_exact_flags_never_move(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            day1 = root / "photos" / "wittyBee_2026-12-16"
            day1.mkdir(parents=True)
            (day1 / "img1.jpg").write_bytes(b"abc")
            (day1 / "img2.jpg").write_bytes(b"def")
            logs_dir = root / "logs"
            logs_dir.mkdir()
            (logs_dir / "CloudSync_log.txt").write_text("log", encoding="utf-8")

            folders = CloudSync.discover_day_folders(
                box_name="wittyBee",
                rclone_remote="gdrive:Mothbox",
                photos_dir=root / "photos",
                photos_backedup_dir=root / "photos_backedup",
                external_mounts={},
            )

            recorded_cmds = []

            def fake_run(cmd, capture_output=True, text=True, timeout=None):
                recorded_cmds.append((cmd, timeout))
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="Transferred: 2 / 2, 100%, 1 MiB/s, ETA 0s\n", stderr=""
                )

            stats = CloudSync.sync_folders_and_logs(
                day_folders=folders,
                rclone_remote="gdrive:Mothbox",
                box_name="wittyBee",
                sync_runtime_minutes=90,
                logs_dir=logs_dir,
                dry_run=False,
                start_time=1000.0,
                now_fn=lambda: 1000.0,
                run_fn=fake_run,
            )

            self.assertEqual(len(recorded_cmds), 2)
            photo_cmd, photo_timeout = recorded_cmds[0]
            log_cmd, _ = recorded_cmds[1]

            self.assertEqual(photo_cmd[:4], ["rclone", "copy", str(day1), "gdrive:Mothbox/wittyBee/photos/2026-12-16/"])
            self.assertNotIn("move", photo_cmd)
            for flag in [
                "--transfers", "4",
                "--checkers", "8",
                "--retries", "5",
                "--low-level-retries", "10",
                "--timeout", "60s",
                "--contimeout", "30s",
                "--stats-one-line",
            ]:
                self.assertIn(flag, photo_cmd)
            # 90m - 10m shutdown buffer = 4800s
            self.assertEqual(photo_timeout, 4800.0)
            self.assertEqual(log_cmd[:4], ["rclone", "copy", str(logs_dir), "gdrive:Mothbox/wittyBee/logs/"])
            self.assertEqual(stats["uploaded_count"], 2)
            self.assertEqual(stats["pending_count"], 0)
            self.assertTrue(stats["logs_synced"])

    def test_shutdown_buffer_stops_new_transfers_10_min_before_expiry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            day2 = root / "photos" / "wittyBee_2026-12-16"
            day1 = root / "photos" / "wittyBee_2026-12-15"
            day2.mkdir(parents=True)
            day1.mkdir(parents=True)
            (day2 / "a.jpg").write_bytes(b"1")
            (day1 / "b.jpg").write_bytes(b"2")
            (day1 / "c.jpg").write_bytes(b"3")
            logs_dir = root / "logs"
            logs_dir.mkdir()

            folders = CloudSync.discover_day_folders(
                box_name="wittyBee",
                rclone_remote="gdrive:Mothbox",
                photos_dir=root / "photos",
                photos_backedup_dir=root / "photos_backedup",
                external_mounts={},
            )

            # sync_runtime = 20 min => transfer budget = 10 min (600s)
            # First check at t=100s (500s left -> runs day2), then clock jumps to t=605s (past 600s budget!)
            clock = iter([100.0, 605.0, 605.0])
            called = []

            def fake_run(cmd, capture_output=True, text=True, timeout=None):
                called.append(cmd[2])
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            stats = CloudSync.sync_folders_and_logs(
                day_folders=folders,
                rclone_remote="gdrive:Mothbox",
                box_name="wittyBee",
                sync_runtime_minutes=20,
                logs_dir=logs_dir,
                start_time=0.0,
                now_fn=lambda: next(clock, 605.0),
                run_fn=fake_run,
            )

            self.assertEqual(called, [str(day2)])
            self.assertEqual(stats["skipped_due_to_budget"], [str(day1)])
            self.assertEqual(stats["pending_count"], 2)
            self.assertFalse(stats["logs_synced"])
            self.assertTrue(any("10-min shutdown buffer" in w for w in stats["warnings"]))


class TestCloudSyncVerifiedPruning(unittest.TestCase):
    def test_age_pruning_deletes_only_when_rclone_check_one_way_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            photos = root / "photos"
            old_ok = photos / "wittyBee_2026-12-01"
            old_fail = photos / "wittyBee_2026-12-02"
            recent = photos / "wittyBee_2026-12-10"
            for d in (old_ok, old_fail, recent):
                d.mkdir(parents=True)
                (d / "pic.jpg").write_bytes(b"data")

            folders = CloudSync.discover_day_folders(
                box_name="wittyBee",
                rclone_remote="gdrive:Mothbox",
                photos_dir=photos,
                photos_backedup_dir=root / "photos_backedup",
                external_mounts={},
            )

            check_cmds = []

            def fake_run(cmd, capture_output=True, text=True, timeout=None):
                check_cmds.append(cmd)
                if str(old_ok) in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="hash mismatch")

            stats = CloudSync.prune_verified_folders(
                day_folders=folders,
                local_retention_days=5,
                disk_prune_threshold_pct=80.0,
                reference_date=date(2026, 12, 12),  # cutoff < 2026-12-07
                dry_run=False,
                run_fn=fake_run,
                disk_usage_fn=lambda _p: 40.0,
            )

            # Verify exact rclone check --one-way without --size-only
            self.assertEqual(len(check_cmds), 2)
            for cmd in check_cmds:
                self.assertEqual(cmd[:2], ["rclone", "check"])
                self.assertIn("--one-way", cmd)
                self.assertNotIn("--size-only", cmd)

            self.assertFalse(old_ok.exists())
            self.assertTrue(old_fail.exists(), "Unverified folder must NEVER be deleted")
            self.assertTrue(recent.exists())
            self.assertEqual(stats["pruned_count"], 1)
            self.assertEqual(stats["skipped_unverified"], [str(old_fail)])

    def test_disk_threshold_prunes_oldest_verified_even_younger_than_retention(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            photos = root / "photos"
            d1 = photos / "wittyBee_2026-12-09"  # oldest (3 days old < 5)
            d2 = photos / "wittyBee_2026-12-10"  # second oldest (2 days old < 5)
            d3 = photos / "wittyBee_2026-12-11"  # newest (1 day old < 5)
            for d in (d1, d2, d3):
                d.mkdir(parents=True)
                (d / "pic.jpg").write_bytes(b"data")

            folders = CloudSync.discover_day_folders(
                box_name="wittyBee",
                rclone_remote="gdrive:Mothbox",
                photos_dir=photos,
                photos_backedup_dir=root / "photos_backedup",
                external_mounts={},
            )

            # Simulate d1 failing rclone check, d2 passing and dropping disk usage below 80%
            def fake_run(cmd, capture_output=True, text=True, timeout=None):
                if str(d1) in cmd:
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="missing on remote")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            def fake_usage(_p):
                # Once d2 is deleted, usage drops from 88% to 74%
                return 88.0 if d2.exists() else 74.0

            stats = CloudSync.prune_verified_folders(
                day_folders=folders,
                local_retention_days=5,
                disk_prune_threshold_pct=80.0,
                reference_date=date(2026, 12, 12),
                dry_run=False,
                run_fn=fake_run,
                disk_usage_fn=fake_usage,
            )

            self.assertTrue(d1.exists(), "Unverified oldest folder must NOT be deleted")
            self.assertFalse(d2.exists(), "Next oldest verified folder should be pruned under disk pressure")
            self.assertTrue(d3.exists(), "Newest folder should remain once disk drops <= 80%")
            self.assertEqual(stats["pruned_count"], 1)
            self.assertEqual(stats["skipped_unverified"], [str(d1)])


class TestCloudSyncHealthAndNotify(unittest.TestCase):
    def test_health_report_generation_git_fallback_and_notify_priority(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state"
            state.mkdir()
            (state / "camera.txt").write_text("camera=missing\n", encoding="utf-8")
            (state / "dirty_boot_count.txt").write_text("dirty_boot_count=2\n", encoding="utf-8")
            (state / "softwareversion.txt").write_text("softwareversion=6.0.1*\n", encoding="utf-8")

            logs = root / "logs"
            photos = root / "photos"
            (photos / "wittyBee_2026-12-15").mkdir(parents=True)
            (photos / "wittyBee_2026-12-15" / "img1.jpg").write_bytes(b"1")
            (photos / "wittyBee_2026-12-15" / "img2.jpg").write_bytes(b"2")

            usb = root / "usb0"
            (usb / "photos_backup_wittyBee" / "wittyBee_2026-12-15").mkdir(parents=True)
            # Duplicate filename on USB shouldn't double-count last_night_photos
            (usb / "photos_backup_wittyBee" / "wittyBee_2026-12-15" / "img1.jpg").write_bytes(b"1")

            folders = CloudSync.discover_day_folders(
                box_name="wittyBee",
                rclone_remote="gdrive:Mothbox",
                photos_dir=photos,
                photos_backedup_dir=root / "photos_backedup",
                external_mounts={usb: (100 * 1024**3, 60 * 1024**3)},
            )

            # No .git dir inside root/non_git -> tests softwareversion.txt fallback
            non_git = root / "no_git_repo"
            non_git.mkdir()

            mock_hw = MagicMock()
            mock_hw.read_power.return_value = {"voltage_v": 20.1, "current_a": 0.42, "sensor": "ina219"}

            with patch.object(CloudSync, "resolve_read", side_effect=lambda p: p), \
                 patch.object(CloudSync, "mothbox_hw", mock_hw), \
                 patch.object(CloudSync, "read_cpu_temp_c", return_value=47.5):
                report, json_path, txt_path = CloudSync.generate_health_report(
                    box_name="wittyBee",
                    settings={"bat_20perVolts": 21.0, "disk_prune_threshold_pct": 80.0},
                    sync_stats={"uploaded_count": 2, "pending_count": 0, "warnings": []},
                    prune_stats={"pruned_count": 1, "warnings": []},
                    day_folders=folders,
                    logs_dir=logs,
                    state_root=state,
                    repo_dir=non_git,
                    sd_path=photos,
                    external_mounts={usb: (100 * 1024**3, 60 * 1024**3)},
                    now_local=datetime(2026, 12, 16, 12, 5, 0, tzinfo=timezone.utc),
                    run_fn=lambda cmd, **kw: subprocess.CompletedProcess(
                        cmd, 0, stdout="throttled=0x50000\n", stderr=""
                    ),
                )

            self.assertTrue(json_path.exists())
            self.assertTrue(txt_path.exists())
            parsed = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(parsed["box_name"], "wittyBee")
            self.assertEqual(parsed["firmware"]["firmware_id"], "6.0.1*")
            self.assertEqual(parsed["power"]["voltage_v"], 20.1)
            self.assertEqual(parsed["cpu_temp_c"], 47.5)
            self.assertEqual(parsed["counts"]["last_night_photos"], 2)
            self.assertEqual(parsed["counts"]["uploaded"], 2)
            self.assertEqual(parsed["counts"]["pruned"], 1)
            self.assertEqual(parsed["camera_status"], "missing")
            self.assertEqual(parsed["dirty_boot_count"], 2)
            self.assertTrue(any("Camera missing" in w for w in parsed["warnings"]))
            self.assertTrue(any("dirty_boot_count=2" in w for w in parsed["warnings"]))
            self.assertTrue(any("Low battery" in w for w in parsed["warnings"]))
            self.assertTrue(any("PMIC" in w for w in parsed["warnings"]))

            # Verify notify_url uses Priority: high on warnings, default on clean report
            captured_reqs = []

            class DummyResp:
                status = 200
                def __enter__(self): return self
                def __exit__(self, *args): return False

            def fake_urlopen(req, timeout=15):
                captured_reqs.append(req)
                return DummyResp()

            sent_warn = CloudSync.send_notification("https://ntfy.sh/mothbox", parsed, urlopen_fn=fake_urlopen)
            self.assertTrue(sent_warn)
            self.assertEqual(captured_reqs[0].headers["Priority"], "high")

            clean_report = dict(parsed, warnings=[])
            CloudSync.send_notification("https://ntfy.sh/mothbox", clean_report, urlopen_fn=fake_urlopen)
            self.assertEqual(captured_reqs[1].headers["Priority"], "default")
            self.assertFalse(CloudSync.send_notification("", parsed, urlopen_fn=fake_urlopen))

    def test_cli_dry_run_exits_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            csv_path = root / "settings.csv"
            csv_path.write_text("SETTING,VALUE\nrclone_remote,gdrive:Mothbox\n", encoding="utf-8")
            logs_dir = root / "logs"
            photos_dir = root / "photos"
            photos_dir.mkdir()
            lock_file = root / "cloudsync.lock"

            with patch.object(CloudSync, "LOG_DIR", logs_dir), \
                 patch.object(CloudSync, "DEFAULT_LOG_FILE", logs_dir / "CloudSync_log.txt"), \
                 patch.object(CloudSync, "PHOTOS_DIR", photos_dir), \
                 patch.object(CloudSync, "PHOTOS_BACKEDUP_DIR", root / "photos_backedup"), \
                 patch.object(CloudSync, "STATE_ROOT", root / "state"), \
                 patch.object(CloudSync, "LOCK_CANDIDATES", (lock_file,)), \
                 patch.object(CloudSync, "mothbox_hw", None), \
                 patch.object(CloudSync, "discover_external_mounts", return_value={}), \
                 patch("subprocess.run", return_value=subprocess.CompletedProcess(["rclone"], 0, stdout="", stderr="")):
                rc = CloudSync.main(["--settings", str(csv_path), "--sync-runtime", "30", "--dry-run"])

            self.assertEqual(rc, 0)
            self.assertTrue((logs_dir / "CloudSync_log.txt").exists())

    def test_generate_health_report_unwritable_log_dir_resilience(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blocker_file = root / "not_a_dir"
            blocker_file.write_text("x", encoding="utf-8")
            unwritable_logs = blocker_file / "logs"

            fallback_dir = root / "fallback_tmp"
            fallback_dir.mkdir()

            mock_hw = MagicMock()
            mock_hw.read_power.return_value = {"voltage_v": 24.0, "current_a": 0.1, "sensor": "ina219"}

            with patch.object(CloudSync, "resolve_read", side_effect=lambda p: p), \
                 patch.object(CloudSync, "mothbox_hw", mock_hw), \
                 patch.object(CloudSync, "read_cpu_temp_c", return_value=42.0), \
                 patch("tempfile.gettempdir", return_value=str(fallback_dir)):
                # dry_run=True: skips mothbox_hw.read_power() and falls back to temp dir
                report_dry, json_dry, txt_dry = CloudSync.generate_health_report(
                    box_name="wittyBee",
                    settings={"bat_20perVolts": 21.0, "disk_prune_threshold_pct": 80.0},
                    sync_stats={"uploaded_count": 0, "pending_count": 0, "warnings": []},
                    prune_stats={"pruned_count": 0, "warnings": []},
                    day_folders=[],
                    logs_dir=unwritable_logs,
                    state_root=root / "state",
                    repo_dir=root / "no_git",
                    sd_path=root,
                    external_mounts={},
                    now_local=datetime(2026, 12, 16, 12, 5, 0, tzinfo=timezone.utc),
                    dry_run=True,
                    run_fn=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr=""),
                )
                mock_hw.read_power.assert_not_called()
                self.assertEqual(report_dry["power"]["sensor"], "none")
                self.assertIsNotNone(json_dry)
                self.assertIsNotNone(txt_dry)
                self.assertTrue(json_dry.exists())
                self.assertTrue(txt_dry.exists())
                self.assertEqual(json_dry.parent, fallback_dir)

                # dry_run=False with unwritable logs_dir: does not raise, returns None paths
                report_live, json_live, txt_live = CloudSync.generate_health_report(
                    box_name="wittyBee",
                    settings={"bat_20perVolts": 21.0, "disk_prune_threshold_pct": 80.0},
                    sync_stats={"uploaded_count": 0, "pending_count": 0, "warnings": []},
                    prune_stats={"pruned_count": 0, "warnings": []},
                    day_folders=[],
                    logs_dir=unwritable_logs,
                    state_root=root / "state",
                    repo_dir=root / "no_git",
                    sd_path=root,
                    external_mounts={},
                    now_local=datetime(2026, 12, 16, 12, 5, 0, tzinfo=timezone.utc),
                    dry_run=False,
                    run_fn=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr=""),
                )
                mock_hw.read_power.assert_called_once()
                self.assertEqual(report_live["power"]["voltage_v"], 24.0)
                self.assertIsNone(json_live)
                self.assertIsNone(txt_live)
                self.assertFalse(
                    CloudSync.upload_health_files(json_live, txt_live, "gdrive:Mothbox", "wittyBee")
                )


if __name__ == "__main__":
    unittest.main()
