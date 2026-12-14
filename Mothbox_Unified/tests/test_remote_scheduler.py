#!/usr/bin/env python3
"""
Unit tests for Remote Deployment Settings (R1) & Scheduler SYNC / Dual-Schedule
Wakeup / Network Selection (R2).

Uses AST extraction and unittest.mock so all tests run cleanly on host systems
without Raspberry Pi hardware, python-crontab, psutil, schedule, or RPi.GPIO.
"""

import ast
import csv
import datetime as dt_mod
import os
import shutil
import socket
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

_HERE = Path(__file__).resolve().parent
_UNIFIED = _HERE.parent
_REPO_ROOT = _UNIFIED.parent
sys.path.insert(0, str(_UNIFIED))


def _load_scheduler_scope(control_root, boot_lock=None):
    """Extracts R2 Scheduler functions and constants via AST into an isolated scope."""
    with open(_UNIFIED / "Scheduler.py", "r", encoding="utf-8") as f:
        code = f.read()
    tree = ast.parse(code)

    target_assigns = {
        "SETTING_DEFAULTS",
        "EARLY_WAKE_GRACE_MIN",
        "MIN_WAKE_LEAD_S",
        "SHUTDOWN_DEADMAN_S",
        "FINAL_BACKUP_TIMEOUT_S",
        "TAKEPHOTO_DRAIN_TIMEOUT_S",
    }
    target_funcs = {
        "_open_csv_robust",
        "load_settings",
        "load_settings_for_wakeup",
        "_is_wired_ethernet_iface",
        "has_wired_ethernet_link",
        "set_wifi_radio",
        "select_and_bring_up_network",
        "wait_for_network_connectivity",
        "configure_wifi_for_mode",
        "_parse_bool_setting",
        "_parse_deploy_date",
        "_parse_cron_field",
        "_pure_cron_next_local",
        "_to_utc_datetime",
        "_calculate_cron_event",
        "calculate_next_dual_wakeup",
        "calculate_next_event",
        "parse_int_list",
        "build_cron_expression",
        "is_now_in_schedule",
        "is_now_in_sync_window",
        "check_sync_battery_ok",
        "sync_ntp_and_rtc",
        "ensure_tailscaled_active",
        "has_active_ssh_sessions",
        "wait_for_hold_awake_or_ssh",
        "wait_until_sync_window_end",
        "run_sync_session",
        "atomic_write",
        "atomic_update_kv",
        "get_control_values",
        "read_control",
        "run_shutdown_pi5",
        "run_shutdown_pi5_FAST",
    }

    nodes = []
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id in target_assigns for t in node.targets
        ):
            nodes.append(node)
        elif isinstance(node, ast.FunctionDef) and node.name in target_funcs:
            nodes.append(node)

    mod = ast.Module(body=nodes, type_ignores=[])
    compiled = compile(mod, filename="<scheduler_ast>", mode="exec")

    mock_subp = MagicMock()
    mock_subp.TimeoutExpired = __import__("subprocess").TimeoutExpired
    mock_subp.CalledProcessError = __import__("subprocess").CalledProcessError
    mock_subp.run.return_value = MagicMock(returncode=0, stdout="", stderr="")

    mock_hw = MagicMock()
    mock_hw.read_power.return_value = {"voltage_v": 24.0, "current_a": 0.2}

    scope = {
        "__file__": str(_UNIFIED / "Scheduler.py"),
        "os": os,
        "sys": sys,
        "csv": csv,
        "time": time,
        "datetime": dt_mod,
        "socket": socket,
        "subprocess": mock_subp,
        "CronTab": None,  # exercise pure-Python cron resolver in host tests
        "CONTROL_ROOT": str(control_root),
        "BOOT_LOCK": str(boot_lock or (Path(control_root) / "boot_lock")),
        "_resolve_read": lambda p: p,
        "mothbox_hw": mock_hw,
        "log_section": MagicMock(),
        "log_ok": MagicMock(),
        "log_warn": MagicMock(),
        "log_info": MagicMock(),
        "stopcron": MagicMock(),
        "run_mode_script": MagicMock(),
        "run_helper": MagicMock(),
        "run_script": MagicMock(),
        "clear_wakeup_alarm": MagicMock(),
        "set_wakeup_alarm": MagicMock(),
        "final_backup_before_shutdown": MagicMock(),
        "should_update_display": MagicMock(return_value=False),
        "get_epaper_mode": MagicMock(return_value="sparse"),
        "should_abort_shutdown": MagicMock(return_value=None),
        "should_reboot_before_poweroff": lambda: False,
        "filesystem_needs_expansion": lambda: False,
        "wait_for_firstboot_settle": MagicMock(),
        "arm_shutdown_deadman": MagicMock(),
        "schedule": MagicMock(),
        "use_switch_schedule": False,
        "switch_schedule": {},
        "runtime": 50,
        "utc_off": 11.0,
    }
    exec(compiled, scope)
    return scope


class TestRemoteSettingsCSV(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="mb_r1_test_")
        self.scope = _load_scheduler_scope(self.tmpdir)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_remote_csv_exists_and_matches_schema(self):
        pref_path = _REPO_ROOT / "preferred_mothbox_settings.csv"
        remote_path = _REPO_ROOT / "remote_mothbox_settings.csv"
        self.assertTrue(pref_path.exists(), "preferred_mothbox_settings.csv missing")
        self.assertTrue(remote_path.exists(), "remote_mothbox_settings.csv missing")

        with open(pref_path, newline="", encoding="utf-8") as f:
            pref_reader = csv.DictReader(f)
            pref_keys = [r["SETTING"].strip() for r in pref_reader]
            pref_fields = pref_reader.fieldnames

        with open(remote_path, newline="", encoding="utf-8") as f:
            rem_reader = csv.DictReader(f)
            rem_rows = {r["SETTING"].strip(): r["VALUE"].strip() for r in rem_reader}
            rem_fields = rem_reader.fieldnames

        self.assertEqual(pref_fields, ["SETTING", "VALUE", "DETAILS"])
        self.assertEqual(rem_fields, ["SETTING", "VALUE", "DETAILS"])

        # All stock keys preserved
        for k in pref_keys:
            self.assertIn(k, rem_rows, f"Missing stock key {k} in remote_mothbox_settings.csv")

        expected = {
            "capture_mode": "timelapse",
            "photo_interval": "1",
            "hour": "19;20;21;22;23;0;1;2;3;4;5",
            "runtime": "50",
            "weekday": "1;2;3;4;5;6;7",
            "sync_enabled": "True",
            "sync_hour": "12",
            "sync_runtime": "90",
            "network_interface": "auto",
            "rclone_remote": "gdrive:Mothbox",
            "local_retention_days": "5",
            "disk_prune_threshold_pct": "80",
            "notify_url": "",
            "deploy_start_date": "2026-12-15",
            "deploy_end_date": "2027-03-15",
        }
        for k, v in expected.items():
            self.assertEqual(rem_rows.get(k), v, f"Mismatch for {k} in remote_mothbox_settings.csv")

    def test_setting_defaults_backward_compatible(self):
        defaults = self.scope["SETTING_DEFAULTS"]
        self.assertFalse(defaults["sync_enabled"])
        self.assertEqual(defaults["sync_hour"], 12)
        self.assertEqual(defaults["sync_runtime"], 90)
        self.assertEqual(defaults["network_interface"], "auto")
        self.assertEqual(defaults["rclone_remote"], "gdrive:Mothbox")
        self.assertEqual(defaults["local_retention_days"], 5)
        self.assertEqual(defaults["disk_prune_threshold_pct"], 80)
        self.assertEqual(defaults["notify_url"], "")
        self.assertEqual(defaults["deploy_start_date"], "")
        self.assertEqual(defaults["deploy_end_date"], "")

    def test_load_settings_preferred_csv_backward_compatible(self):
        loaded = self.scope["load_settings"](str(_REPO_ROOT / "preferred_mothbox_settings.csv"))
        self.assertIsNotNone(loaded)
        self.assertFalse(loaded["sync_enabled"])
        self.assertEqual(loaded["sync_hour"], 12)
        self.assertEqual(loaded["sync_runtime"], 90)
        self.assertEqual(loaded["network_interface"], "auto")
        self.assertEqual(loaded["deploy_start_date"], "")
        self.assertEqual(loaded["deploy_end_date"], "")

    def test_load_settings_remote_csv_parses_all_new_keys(self):
        loaded = self.scope["load_settings"](str(_REPO_ROOT / "remote_mothbox_settings.csv"))
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["capture_mode"], "timelapse")
        self.assertEqual(loaded["photo_interval"], 1)
        self.assertEqual(loaded["runtime"], 50)
        self.assertTrue(loaded["sync_enabled"])
        self.assertEqual(loaded["sync_hour"], 12)
        self.assertEqual(loaded["sync_runtime"], 90)
        self.assertEqual(loaded["network_interface"], "auto")
        self.assertEqual(loaded["rclone_remote"], "gdrive:Mothbox")
        self.assertEqual(loaded["local_retention_days"], 5)
        self.assertEqual(loaded["disk_prune_threshold_pct"], 80)
        self.assertEqual(loaded["notify_url"], "")
        self.assertEqual(loaded["deploy_start_date"], "2026-12-15")
        self.assertEqual(loaded["deploy_end_date"], "2027-03-15")

    def test_load_settings_validation_fallbacks(self):
        bad_csv = Path(self.tmpdir) / "bad.csv"
        bad_csv.write_text(
            "SETTING,VALUE,DETAILS\n"
            "sync_enabled,YES,\n"
            "sync_hour,29,\n"
            "sync_runtime,0,\n"
            "network_interface,starlink_dish,\n"
            "rclone_remote,,\n"
            "local_retention_days,-2,\n"
            "disk_prune_threshold_pct,150,\n"
            "deploy_start_date,15-12-2026,\n"
            "deploy_end_date,not-a-date,\n",
            encoding="utf-8",
        )
        loaded = self.scope["load_settings"](str(bad_csv))
        self.assertTrue(loaded["sync_enabled"])
        self.assertEqual(loaded["sync_hour"], 12)
        self.assertEqual(loaded["sync_runtime"], 90)
        self.assertEqual(loaded["network_interface"], "auto")
        self.assertEqual(loaded["rclone_remote"], "gdrive:Mothbox")
        self.assertEqual(loaded["local_retention_days"], 5)
        self.assertEqual(loaded["disk_prune_threshold_pct"], 80)
        self.assertEqual(loaded["deploy_start_date"], "")
        self.assertEqual(loaded["deploy_end_date"], "")


class TestDualScheduleWakeupAndDateBounds(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="mb_dual_test_")
        self.scope = _load_scheduler_scope(self.tmpdir)
        self.calc_next = self.scope["calculate_next_event"]
        self.calc_dual = self.scope["calculate_next_dual_wakeup"]
        self.in_sched = self.scope["is_now_in_schedule"]
        self.in_sync = self.scope["is_now_in_sync_window"]

        self.remote_settings = {
            "minute": "0",
            "hour": "19,20,21,22,23,0,1,2,3,4,5",
            "weekday": "1,2,3,4,5,6,7",
            "sync_enabled": True,
            "sync_hour": 12,
            "sync_runtime": 90,
            "deploy_start_date": "2026-12-15",
            "deploy_end_date": "2027-03-15",
        }
        self.cron_expr = "0 19,20,21,22,23,0,1,2,3,4,5 * * 1,2,3,4,5,6,7"
        self.utc_off = 11.0  # AEDT

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _local_dt_to_utc_epoch(self, y, m, d, hh, mm, ss=0, utc_off=11.0):
        local_dt = dt_mod.datetime(y, m, d, hh, mm, ss, tzinfo=dt_mod.timezone.utc)
        return int((local_dt - dt_mod.timedelta(hours=utc_off)).timestamp())

    def test_calculate_next_event_backward_compatible_2_and_3_args(self):
        base = self._local_dt_to_utc_epoch(2026, 12, 20, 10, 0)
        # 2-arg call just runs without error
        ep2 = self.calc_next("0 19 * * 1,2,3,4,5,6,7", self.utc_off)
        self.assertIsInstance(ep2, int)
        # 3-arg call with base_time picks 19:00 local same day
        ep3 = self.calc_next("0 19 * * 1,2,3,4,5,6,7", self.utc_off, base)
        expected = self._local_dt_to_utc_epoch(2026, 12, 20, 19, 0)
        self.assertEqual(ep3, expected)

    def test_inside_window_picks_sync_at_dawn_and_capture_after_sync(self):
        # At 05:30 local -> next capture is 19:00, next sync is 12:00 -> picks 12:00
        dawn = self._local_dt_to_utc_epoch(2026, 12, 20, 5, 30)
        wake_dawn = self.calc_next(self.cron_expr, self.utc_off, base_time=dawn, settings=self.remote_settings)
        self.assertEqual(wake_dawn, self._local_dt_to_utc_epoch(2026, 12, 20, 12, 0))

        # At 13:30 local -> next capture is 19:00, next sync is tomorrow 12:00 -> picks 19:00
        afternoon = self._local_dt_to_utc_epoch(2026, 12, 20, 13, 30)
        wake_pm = self.calc_next(self.cron_expr, self.utc_off, base_time=afternoon, settings=self.remote_settings)
        self.assertEqual(wake_pm, self._local_dt_to_utc_epoch(2026, 12, 20, 19, 0))

    def test_midnight_rollover_inside_window(self):
        # At 23:55 local on 2026-12-20 -> next wake is 2026-12-21 00:00
        before_mid = self._local_dt_to_utc_epoch(2026, 12, 20, 23, 55)
        wake = self.calc_next(self.cron_expr, self.utc_off, base_time=before_mid, settings=self.remote_settings)
        self.assertEqual(wake, self._local_dt_to_utc_epoch(2026, 12, 21, 0, 0))

    def test_before_deploy_start_date_sync_fires_and_capture_defers(self):
        # 2026-12-10 08:00 local -> sync_enabled=True picks 2026-12-10 12:00
        pre_start = self._local_dt_to_utc_epoch(2026, 12, 10, 8, 0)
        wake_sync = self.calc_next(self.cron_expr, self.utc_off, base_time=pre_start, settings=self.remote_settings)
        self.assertEqual(wake_sync, self._local_dt_to_utc_epoch(2026, 12, 10, 12, 0))

        # With sync_enabled=False -> capture deferred to 2026-12-15 00:00
        no_sync = dict(self.remote_settings, sync_enabled=False)
        wake_cap = self.calc_next(self.cron_expr, self.utc_off, base_time=pre_start, settings=no_sync)
        self.assertEqual(wake_cap, self._local_dt_to_utc_epoch(2026, 12, 15, 0, 0))

    def test_after_deploy_end_date_capture_suppressed_sync_still_fires(self):
        # Midnight rollover right on deploy_end_date (2027-03-15 23:55):
        # 2027-03-16 00:00 capture is past deploy_end_date, so sync at 2027-03-16 12:00 wins.
        end_night = self._local_dt_to_utc_epoch(2027, 3, 15, 23, 55)
        wake = self.calc_next(self.cron_expr, self.utc_off, base_time=end_night, settings=self.remote_settings)
        self.assertEqual(wake, self._local_dt_to_utc_epoch(2027, 3, 16, 12, 0))

        # Days after deploy_end_date (2027-03-20 13:30) -> sync at 2027-03-21 12:00
        post_end = self._local_dt_to_utc_epoch(2027, 3, 20, 13, 30)
        wake_post = self.calc_next(self.cron_expr, self.utc_off, base_time=post_end, settings=self.remote_settings)
        self.assertEqual(wake_post, self._local_dt_to_utc_epoch(2027, 3, 21, 12, 0))

    def test_start_after_end_date_does_not_crash(self):
        inverted = dict(self.remote_settings, deploy_start_date="2027-04-01", deploy_end_date="2027-03-15")
        now_ep = self._local_dt_to_utc_epoch(2027, 3, 10, 8, 0)
        wake = self.calc_next(self.cron_expr, self.utc_off, base_time=now_ep, settings=inverted)
        self.assertEqual(wake, self._local_dt_to_utc_epoch(2027, 3, 10, 12, 0))

        inverted_no_sync = dict(inverted, sync_enabled=False)
        wake_fallback = self.calc_next(self.cron_expr, self.utc_off, base_time=now_ep, settings=inverted_no_sync)
        self.assertEqual(wake_fallback, now_ep + 86400)

    def test_sync_enabled_false_never_schedules_sync_hour(self):
        no_sync = dict(self.remote_settings, sync_enabled=False)
        dawn = self._local_dt_to_utc_epoch(2026, 12, 20, 5, 30)
        wake = self.calc_next(self.cron_expr, self.utc_off, base_time=dawn, settings=no_sync)
        self.assertEqual(wake, self._local_dt_to_utc_epoch(2026, 12, 20, 19, 0))

    def test_is_now_in_schedule_respects_deploy_dates_and_semicolons(self):
        semicolon_sched = dict(self.remote_settings, hour="19;20;21;22;23;0;1;2;3;4;5", weekday="1;2;3;4;5;6;7")
        # Before start date (even during night hour 21:10) -> False
        self.assertFalse(self.in_sched(semicolon_sched, 50, now_dt=dt_mod.datetime(2026, 12, 14, 21, 10)))
        # Grace 2 min before deploy_start_date 00:00 -> True (slot day is 2026-12-15)
        self.assertTrue(self.in_sched(semicolon_sched, 50, now_dt=dt_mod.datetime(2026, 12, 14, 23, 58)))
        # Inside window -> True
        self.assertTrue(self.in_sched(semicolon_sched, 50, now_dt=dt_mod.datetime(2026, 12, 20, 21, 10)))
        # Grace before 2027-03-16 00:00 (after end_date 2027-03-15) -> False
        self.assertFalse(self.in_sched(semicolon_sched, 50, now_dt=dt_mod.datetime(2027, 3, 15, 23, 58)))
        # After end date -> False
        self.assertFalse(self.in_sched(semicolon_sched, 50, now_dt=dt_mod.datetime(2027, 3, 16, 20, 10)))

    def test_is_now_in_sync_window_ignores_capture_date_bounds(self):
        # Before deploy_start_date at 12:05 -> True
        self.assertTrue(self.in_sync(self.remote_settings, now_dt=dt_mod.datetime(2026, 12, 10, 12, 5)))
        # Early wake grace at 11:58 -> True
        self.assertTrue(self.in_sync(self.remote_settings, now_dt=dt_mod.datetime(2026, 12, 10, 11, 58)))
        # Inside 90m window at 13:15 -> True
        self.assertTrue(self.in_sync(self.remote_settings, now_dt=dt_mod.datetime(2027, 3, 20, 13, 15)))
        # Past 90m window at 13:31 -> False
        self.assertFalse(self.in_sync(self.remote_settings, now_dt=dt_mod.datetime(2027, 3, 20, 13, 31)))
        # sync_enabled=False -> False
        self.assertFalse(self.in_sync(dict(self.remote_settings, sync_enabled=False), now_dt=dt_mod.datetime(2026, 12, 20, 12, 5)))

    def test_early_wake_sync_complete_skips_same_day_sync(self):
        # 11:58 boot enters SYNC window; fast sync finishing at 11:59:10 with
        # skip_current_sync_window=True must NOT re-arm today's 12:00:00.
        self.assertTrue(self.in_sync(self.remote_settings, now_dt=dt_mod.datetime(2026, 12, 15, 11, 58, 0)))

        # 1. Inside deploy dates (2026-12-15 11:59:10 AEDT) -> arms tonight's 19:00 capture
        finish_inside = self._local_dt_to_utc_epoch(2026, 12, 15, 11, 59, 10)
        wake_inside = self.calc_next(
            self.cron_expr,
            self.utc_off,
            base_time=finish_inside,
            settings=self.remote_settings,
            skip_current_sync_window=True,
        )
        self.assertEqual(wake_inside, self._local_dt_to_utc_epoch(2026, 12, 15, 19, 0, 0))

        # 2. Outside deploy dates (2027-03-20 11:59:10 AEDT) -> arms tomorrow's 12:00 sync
        finish_outside = self._local_dt_to_utc_epoch(2027, 3, 20, 11, 59, 10)
        wake_outside = self.calc_next(
            self.cron_expr,
            self.utc_off,
            base_time=finish_outside,
            settings=self.remote_settings,
            skip_current_sync_window=True,
        )
        self.assertEqual(wake_outside, self._local_dt_to_utc_epoch(2027, 3, 21, 12, 0, 0))

        # 3. Before deploy_start_date with capture hours 19..23 only -> arms tomorrow's 12:00 sync
        pre_deploy_settings = dict(self.remote_settings, hour="19,20,21,22,23")
        pre_deploy_cron = "0 19,20,21,22,23 * * 1,2,3,4,5,6,7"
        finish_pre = self._local_dt_to_utc_epoch(2026, 12, 14, 11, 59, 10)
        wake_pre = self.calc_next(
            pre_deploy_cron,
            self.utc_off,
            base_time=finish_pre,
            settings=pre_deploy_settings,
            skip_current_sync_window=True,
        )
        self.assertEqual(wake_pre, self._local_dt_to_utc_epoch(2026, 12, 15, 12, 0, 0))

    def test_non_sync_1155_still_arms_today_sync(self):
        # At 11:55:00 in non-SYNC mode, today's 12:00:00 sync MUST still be armed
        t_1155_inside = self._local_dt_to_utc_epoch(2026, 12, 15, 11, 55, 0)
        wake_inside = self.calc_next(
            self.cron_expr,
            self.utc_off,
            base_time=t_1155_inside,
            settings=self.remote_settings,
            skip_current_sync_window=False,
        )
        self.assertEqual(wake_inside, self._local_dt_to_utc_epoch(2026, 12, 15, 12, 0, 0))

        # Even outside deploy dates at 11:55, today's 12:00 sync is armed
        t_1155_outside = self._local_dt_to_utc_epoch(2027, 3, 20, 11, 55, 0)
        wake_outside = self.calc_next(
            self.cron_expr,
            self.utc_off,
            base_time=t_1155_outside,
            settings=self.remote_settings,
            skip_current_sync_window=False,
        )
        self.assertEqual(wake_outside, self._local_dt_to_utc_epoch(2027, 3, 20, 12, 0, 0))

        # Even if skip_current_sync_window=True were passed at 11:55 (outside 3-min grace),
        # today's 12:00 is still armed.
        wake_outside_flag = self.calc_next(
            self.cron_expr,
            self.utc_off,
            base_time=t_1155_outside,
            settings=self.remote_settings,
            skip_current_sync_window=True,
        )
        self.assertEqual(wake_outside_flag, self._local_dt_to_utc_epoch(2027, 3, 20, 12, 0, 0))

    def test_early_wake_midnight_sync_hour_zero_skips_upcoming_0000(self):
        # If sync_hour=0 and unit woke early at 23:58:30, sync_complete must skip
        # 00:00:00 (90s away) and arm the following day's 00:00:00.
        midnight_settings = dict(self.remote_settings, sync_hour=0)
        finish_late = self._local_dt_to_utc_epoch(2027, 3, 20, 23, 59, 10)
        self.assertTrue(self.in_sync(midnight_settings, now_dt=dt_mod.datetime(2027, 3, 20, 23, 58, 30)))
        wake = self.calc_next(
            self.cron_expr,
            self.utc_off,
            base_time=finish_late,
            settings=midnight_settings,
            skip_current_sync_window=True,
        )
        self.assertEqual(wake, self._local_dt_to_utc_epoch(2027, 3, 22, 0, 0, 0))


class TestNetworkInterfaceSelection(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="mb_net_test_")
        self.scope = _load_scheduler_scope(self.tmpdir)
        self.net_dir = Path(self.tmpdir) / "sys_class_net"
        self.net_dir.mkdir(parents=True, exist_ok=True)
        self.select_net = self.scope["select_and_bring_up_network"]
        self.subp = self.scope["subprocess"]

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _cmds(self):
        return [" ".join(call.args[0]) for call in self.subp.run.call_args_list if call.args]

    def test_auto_with_wired_carrier_uses_ethernet_and_disables_wifi(self):
        eth0 = self.net_dir / "eth0"
        eth0.mkdir()
        (eth0 / "carrier").write_text("1\n")

        chosen = self.select_net("auto", net_dir=str(self.net_dir), carrier_wait_s=0)
        self.assertEqual(chosen, "ethernet")
        cmds = self._cmds()
        self.assertTrue(any("lowpower.sh" in c for c in cmds))
        self.assertTrue(any("nmcli radio wifi off" in c for c in cmds))
        self.assertFalse(any("powerup_wifi.sh" in c for c in cmds))

    def test_auto_without_wired_carrier_falls_back_to_wifi(self):
        eth0 = self.net_dir / "eth0"
        eth0.mkdir()
        (eth0 / "carrier").write_text("0\n")

        chosen = self.select_net("auto", net_dir=str(self.net_dir), carrier_wait_s=0)
        self.assertEqual(chosen, "wifi")
        cmds = self._cmds()
        self.assertTrue(any("stop_lowpower.sh" in c for c in cmds))
        self.assertTrue(any("powerup_wifi.sh" in c for c in cmds))

    def test_explicit_wifi_stops_lowpower_and_enables_wifi(self):
        eth0 = self.net_dir / "eth0"
        eth0.mkdir()
        (eth0 / "carrier").write_text("1\n")  # even if eth0 is up, explicit wifi wins

        chosen = self.select_net("wifi", net_dir=str(self.net_dir), carrier_wait_s=0)
        self.assertEqual(chosen, "wifi")
        cmds = self._cmds()
        self.assertTrue(any("stop_lowpower.sh" in c for c in cmds))
        self.assertTrue(any("powerup_wifi.sh" in c for c in cmds))

    def test_explicit_ethernet_keeps_wifi_down(self):
        chosen = self.select_net("ethernet", net_dir=str(self.net_dir), carrier_wait_s=0)
        self.assertEqual(chosen, "ethernet")
        cmds = self._cmds()
        self.assertTrue(any("lowpower.sh" in c for c in cmds))
        self.assertTrue(any("nmcli radio wifi off" in c for c in cmds))
        self.assertFalse(any("powerup_wifi.sh" in c for c in cmds))

    def test_configure_wifi_for_mode_defers_block_for_sync_candidate(self):
        cfg = self.scope["configure_wifi_for_mode"]
        cfg("ACTIVE", enable_wifi=False, network_interface="auto", defer_wifi_block=True)
        self.assertEqual(self.subp.run.call_count, 0)

        cfg("ACTIVE", enable_wifi=False, network_interface="auto", defer_wifi_block=False)
        cmds = self._cmds()
        self.assertTrue(any("lowpower.sh" in c for c in cmds))


class TestSyncModeGuardsAndHoldAwake(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="mb_sync_test_")
        self.control_root = Path(self.tmpdir) / "controls"
        self.control_root.mkdir(parents=True, exist_ok=True)
        self.boot_lock = Path(self.tmpdir) / "boot_script_running"
        self.scope = _load_scheduler_scope(self.control_root, boot_lock=self.boot_lock)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_low_battery_guard_threshold(self):
        check_bat = self.scope["check_sync_battery_ok"]
        hw = MagicMock()

        hw.read_power.return_value = {"voltage_v": 20.5}
        ok, v = check_bat(21.0, hw=hw)
        self.assertFalse(ok)
        self.assertAlmostEqual(v, 20.5)

        hw.read_power.return_value = {"voltage_v": 21.8}
        ok, v = check_bat(21.0, hw=hw)
        self.assertTrue(ok)

        hw.read_power.return_value = {"voltage_v": -1.0}
        ok, _ = check_bat(21.0, hw=hw)
        self.assertTrue(ok)

    def test_hold_awake_and_ssh_extension_and_hard_cap(self):
        wait_fn = self.scope["wait_for_hold_awake_or_ssh"]
        hold_file = Path(self.tmpdir) / "mothbox_hold_awake"

        # 1. Neither hold file nor SSH -> 0 extensions
        slept = []
        exts = wait_fn(1000.0, sleep_fn=slept.append, who_fn=lambda: "", now_fn=lambda: 1000.0, hold_file=str(hold_file))
        self.assertEqual(exts, 0)
        self.assertEqual(slept, [])

        # 2. Hold file present for 2 checks then removed
        hold_file.write_text("hold\n")
        slept.clear()
        t_now = [1000.0]

        def fake_sleep_clear_after_two(sec):
            slept.append(sec)
            t_now[0] += sec
            if len(slept) >= 2 and hold_file.exists():
                hold_file.unlink()

        exts = wait_fn(
            1000.0,
            sleep_fn=fake_sleep_clear_after_two,
            who_fn=lambda: "",
            now_fn=lambda: t_now[0],
            hold_file=str(hold_file),
        )
        self.assertEqual(exts, 2)
        self.assertEqual(slept, [900.0, 900.0])

        # 3. Active SSH session indefinitely -> hard cap at +2 hours (8 * 900s = 7200s)
        slept.clear()
        t_now = [1000.0]

        def fake_sleep_advance(sec):
            slept.append(sec)
            t_now[0] += sec

        exts = wait_fn(
            1000.0,
            sleep_fn=fake_sleep_advance,
            who_fn=lambda: "pi pts/0 2026-12-20 12:30 (100.64.0.2)\n",
            now_fn=lambda: t_now[0],
            hold_file=str(hold_file),
        )
        self.assertEqual(exts, 8)
        self.assertEqual(sum(slept), 7200.0)

        # 4. Local console autologin (tty1) alone must NOT trigger SSH extensions
        slept.clear()
        exts_tty = wait_fn(
            1000.0,
            sleep_fn=slept.append,
            who_fn=lambda: "pi       tty1         Dec 14 16:00\n",
            now_fn=lambda: 1000.0,
            hold_file=str(hold_file),
        )
        self.assertEqual(exts_tty, 0)
        self.assertEqual(slept, [])

    def test_wait_until_sync_window_end_waits_until_deadline(self):
        wait_window = self.scope["wait_until_sync_window_end"]
        # Already elapsed -> returns 0 immediately without sleeping
        slept_none = []
        waited0 = wait_window(
            1000.0,
            now_fn=lambda: 1005.0,
            sleep_fn=lambda s: slept_none.append(s),
            poll_s=30,
        )
        self.assertEqual(waited0, 0.0)
        self.assertEqual(slept_none, [])

        # Remaining 75s with poll_s=30 -> sleeps 30, 30, 15
        t_now = [1000.0]
        slept = []

        def fake_sleep(sec):
            slept.append(sec)
            t_now[0] += sec

        waited = wait_window(
            1075.0,
            now_fn=lambda: t_now[0],
            sleep_fn=fake_sleep,
            poll_s=30,
        )
        self.assertEqual(slept, [30.0, 30.0, 15.0])
        self.assertEqual(waited, 75.0)

    def test_run_sync_session_skips_upload_on_low_battery(self):
        run_sync = self.scope["run_sync_session"]
        hw = self.scope["mothbox_hw"]
        hw.read_power.return_value = {"voltage_v": 20.2}
        mock_shutdown = MagicMock()
        mock_wait_window = MagicMock(return_value=0.0)
        self.scope["run_shutdown_pi5"] = mock_shutdown
        self.scope["wait_for_network_connectivity"] = MagicMock(return_value=True)
        self.scope["sync_ntp_and_rtc"] = MagicMock()
        self.scope["ensure_tailscaled_active"] = MagicMock(return_value=True)
        self.scope["select_and_bring_up_network"] = MagicMock(return_value="ethernet")
        self.scope["wait_until_sync_window_end"] = mock_wait_window
        self.scope["wait_for_hold_awake_or_ssh"] = MagicMock(return_value=0)

        settings = {"network_interface": "auto", "sync_runtime": 90}
        run_sync(settings, "0 19 * * *", 11.0, 21.0, hw=hw)

        self.assertTrue(self.boot_lock.exists())
        self.scope["stopcron"].assert_called_once()
        hw.attract_off.assert_called_once()
        hw.rail_12v.assert_called_once_with(False)
        self.assertEqual(self.scope["read_control"]("mode"), "SYNC")
        # Ensure CloudSync.py was NOT invoked and low-battery skips full window wait
        called_cmds = [" ".join(map(str, c.args[0])) for c in self.scope["subprocess"].run.call_args_list if c.args]
        self.assertFalse(any("CloudSync.py" in c for c in called_cmds))
        mock_wait_window.assert_not_called()
        mock_shutdown.assert_called_once_with(early_reason="sync_complete")

    def test_run_sync_session_invokes_cloudsync_when_battery_ok(self):
        run_sync = self.scope["run_sync_session"]
        hw = self.scope["mothbox_hw"]
        hw.read_power.return_value = {"voltage_v": 23.4}
        mock_shutdown = MagicMock()
        mock_wait_window = MagicMock(return_value=0.0)
        self.scope["run_shutdown_pi5"] = mock_shutdown
        self.scope["wait_for_network_connectivity"] = MagicMock(return_value=True)
        self.scope["sync_ntp_and_rtc"] = MagicMock()
        self.scope["ensure_tailscaled_active"] = MagicMock(return_value=True)
        self.scope["select_and_bring_up_network"] = MagicMock(return_value="wifi")
        self.scope["wait_until_sync_window_end"] = mock_wait_window
        self.scope["wait_for_hold_awake_or_ssh"] = MagicMock(return_value=0)

        settings = {"network_interface": "auto", "sync_runtime": 90}
        orig_exists = os.path.exists
        with patch("os.path.exists", side_effect=lambda p: True if "CloudSync.py" in str(p) else orig_exists(p)):
            run_sync(settings, "0 19 * * *", 11.0, 21.0, hw=hw)

        called_cmds = [" ".join(map(str, c.args[0])) for c in self.scope["subprocess"].run.call_args_list if c.args]
        self.assertTrue(any("CloudSync.py" in c for c in called_cmds))
        mock_wait_window.assert_called_once()
        mock_shutdown.assert_called_once_with(early_reason="sync_complete")

    def test_run_shutdown_pi5_does_not_abort_in_sync_mode(self):
        self.scope["atomic_update_kv"](str(self.control_root / "mode.txt"), "mode", "SYNC")
        mock_abort = MagicMock(return_value=30.0)
        self.scope["should_abort_shutdown"] = mock_abort

        with patch("os.system") as mock_sys, patch("time.sleep"):
            self.scope["run_shutdown_pi5"](early_reason=None)
            mock_abort.assert_not_called()
            mock_sys.assert_called_with("sudo shutdown -h now")

    def test_takephoto_contains_sync_mode_guard(self):
        tp_src = (_UNIFIED / "TakePhoto.py").read_text(encoding="utf-8")
        self.assertIn('"SYNC"', tp_src)

    def _local_dt_to_utc_dt(self, y, m, d, hh, mm, ss=0, utc_off=11.0):
        local_dt = dt_mod.datetime(y, m, d, hh, mm, ss, tzinfo=dt_mod.timezone.utc)
        return local_dt - dt_mod.timedelta(hours=utc_off)

    def _install_fixed_clock(self, utc_dt):
        class _FixedDateTime(dt_mod.datetime):
            @classmethod
            def now(cls, tz=None):
                if tz is not None:
                    return utc_dt.astimezone(tz)
                return utc_dt.replace(tzinfo=None)

        class _FakeDTModule:
            datetime = _FixedDateTime
            date = dt_mod.date
            time = dt_mod.time
            timedelta = dt_mod.timedelta
            timezone = dt_mod.timezone

        self.scope["datetime"] = _FakeDTModule
        return utc_dt.timestamp()

    def test_run_shutdown_pi5_sync_complete_at_115910_never_rearms_today_1200(self):
        self.scope["usersettingsFpath"] = str(_REPO_ROOT / "remote_mothbox_settings.csv")
        self.scope["atomic_update_kv"](str(self.control_root / "mode.txt"), "mode", "SYNC")

        # Case 1: Inside deploy window (2026-12-15 11:59:10 AEDT) -> arms 19:00 today
        utc_inside = self._local_dt_to_utc_dt(2026, 12, 15, 11, 59, 10)
        ep_inside = self._install_fixed_clock(utc_inside)
        self.scope["set_wakeup_alarm"].reset_mock()

        with patch("os.system"), patch("time.sleep"), patch("time.time", return_value=ep_inside):
            self.scope["run_shutdown_pi5"](early_reason="sync_complete")

        armed_inside = self.scope["set_wakeup_alarm"].call_args_list[-1].args[0]
        expected_1900 = int(self._local_dt_to_utc_dt(2026, 12, 15, 19, 0, 0).timestamp())
        self.assertEqual(armed_inside, expected_1900)

        # Case 2: Outside deploy window (2027-03-20 11:59:10 AEDT) -> arms tomorrow's 12:00
        self.scope["atomic_update_kv"](str(self.control_root / "mode.txt"), "mode", "SYNC")
        utc_outside = self._local_dt_to_utc_dt(2027, 3, 20, 11, 59, 10)
        ep_outside = self._install_fixed_clock(utc_outside)
        self.scope["set_wakeup_alarm"].reset_mock()

        with patch("os.system"), patch("time.sleep"), patch("time.time", return_value=ep_outside):
            self.scope["run_shutdown_pi5"](early_reason="sync_complete")

        armed_outside = self.scope["set_wakeup_alarm"].call_args_list[-1].args[0]
        expected_tomorrow_1200 = int(self._local_dt_to_utc_dt(2027, 3, 21, 12, 0, 0).timestamp())
        self.assertEqual(armed_outside, expected_tomorrow_1200)

    def test_run_shutdown_pi5_fast_non_sync_1155_still_arms_today_1200(self):
        self.scope["usersettingsFpath"] = str(_REPO_ROOT / "remote_mothbox_settings.csv")
        self.scope["atomic_update_kv"](str(self.control_root / "mode.txt"), "mode", "STANDBY")

        utc_1155 = self._local_dt_to_utc_dt(2026, 12, 15, 11, 55, 0)
        ep_1155 = self._install_fixed_clock(utc_1155)
        self.scope["set_wakeup_alarm"].reset_mock()

        with patch("os.system"), patch("time.sleep"), patch("time.time", return_value=ep_1155):
            self.scope["run_shutdown_pi5_FAST"](early_reason=None)

        armed_1155 = self.scope["set_wakeup_alarm"].call_args_list[-1].args[0]
        expected_today_1200 = int(self._local_dt_to_utc_dt(2026, 12, 15, 12, 0, 0).timestamp())
        self.assertEqual(armed_1155, expected_today_1200)

    def test_sync_ntp_and_rtc_at_115830_skips_today_1200(self):
        settings = self.scope["load_settings"](str(_REPO_ROOT / "remote_mothbox_settings.csv"))
        for k, v in list(settings.items()):
            if isinstance(v, str) and ";" in v:
                settings[k] = v.replace(";", ",")
        cron_expr = self.scope["build_cron_expression"](settings)

        # Outside deploy window at 11:58:30 -> must arm tomorrow's 12:00, not today's 12:00
        utc_115830 = self._local_dt_to_utc_dt(2027, 3, 20, 11, 58, 30)
        ep_115830 = self._install_fixed_clock(utc_115830)
        self.scope["set_wakeup_alarm"].reset_mock()

        with patch("time.sleep"), patch("time.tzset", create=True), patch("time.time", return_value=ep_115830):
            self.scope["sync_ntp_and_rtc"](cron_expr, 11.0, settings)

        armed = self.scope["set_wakeup_alarm"].call_args_list[-1].args[0]
        expected_tomorrow_1200 = int(self._local_dt_to_utc_dt(2027, 3, 21, 12, 0, 0).timestamp())
        self.assertEqual(armed, expected_tomorrow_1200)


if __name__ == "__main__":
    unittest.main()
