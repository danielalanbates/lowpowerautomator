#!/usr/bin/env python3
# All rights reserved. Copyright (c) 2026 Bates LLC / Daniel Bates
# Licensed under the PolyForm Noncommercial License 1.0.0 (https://batesai.org | help@batesai.org)
"""Unit tests for pre-Low Power Mode brightness capture and plug-in restore."""

import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import lowpower_automator as lpa


class FakeBrightnessController(lpa.DisplayBrightnessController):
    """In-memory display brightness double for deterministic unit testing."""

    def __init__(self, displays=None):
        super().__init__()
        # displays: {did: {"brightness": float, "builtin": bool, "asleep": bool}}
        self.displays = displays if displays is not None else {
            1: {"brightness": 0.85, "builtin": True, "asleep": False}
        }
        self.set_calls = []

    def get_controllable_displays(self):
        return {
            did: info["builtin"]
            for did, info in self.displays.items()
            if not info.get("asleep", False)
        }

    def get_brightness(self, display_id):
        info = self.displays.get(display_id)
        if not info or info.get("asleep", False):
            return None
        return round(float(info["brightness"]), 4)

    def set_brightness(self, display_id, level):
        info = self.displays.get(display_id)
        if not info or info.get("asleep", False):
            return False
        clamped = round(max(0.0, min(1.0, float(level))), 4)
        info["brightness"] = clamped
        self.set_calls.append((display_id, clamped))
        return True


def make_test_app(tmpdir, brightness_ctrl):
    """Build a LowPowerAutomator instance without starting Cocoa timers or touching ~."""
    app = object.__new__(lpa.LowPowerAutomator)
    app.config_path = os.path.join(tmpdir, "config.json")
    app.armed_marker_path = os.path.join(tmpdir, "armed")
    app.brightness_state_path = os.path.join(tmpdir, "brightness.json")
    app.battery_data_path = os.path.join(tmpdir, "battery_data.json")
    app.config = {
        "threshold": 30,
        "threshold_mode": "percentage",
        "time_threshold_minutes": 90,
        "notifications": True,
        "setup_complete": True,
        "automation_enabled": True,
        "smart_auto_enabled": False,
        "schedule_enabled": False,
        "schedule_target": "18:00",
        "use_24h": False,
        "windows_enabled": False,
        "windows": [],
        "restore_brightness_on_ac": True,
    }
    app.threshold = 30
    app.threshold_mode = "percentage"
    app.time_threshold_minutes = 90
    app.notification_shown = False
    app.last_battery_level = 80
    app._pending_drop_reading = None
    app._last_power_source = None
    app._ws_observers = []
    app._last_lid_closed = False
    app.setup_complete = True
    app.battery_history = []
    app.charging_cycles = 0
    app.smart_auto_enabled = False
    app.automation_enabled = True
    app.trigger_start_time = None
    app._app_forced_lpm = False
    app._user_declined_lpm = False
    app.schedule_enabled = False
    app.schedule_target = "18:00"
    app._schedule_lpm_forced = False
    app.use_24h = False
    app.windows_enabled = False
    app.windows = []
    app._window_lpm_forced = False
    app.restore_brightness_on_ac = True
    app.brightness_controller = brightness_ctrl
    app._pre_lpm_brightness = app._load_pre_lpm_brightness()
    app._last_non_lpm_brightness = {}
    app._brightness_verify_timer = None
    app.update_icon = MagicMock()
    app.record_battery_data = MagicMock()
    app._schedule_brightness_verify = MagicMock()
    return app


class TestBrightnessRestore(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_arm_lpm_captures_before_dim_and_restores_on_ac_plugin(self):
        ctrl = FakeBrightnessController({1: {"brightness": 0.88, "builtin": True, "asleep": False}})
        app = make_test_app(self.tmpdir.name, ctrl)

        # Simulate macOS dimming brightness to 0.55 when set_power_mode(1) runs
        def fake_set_power_mode(mode, interactive=True):
            if mode == 1:
                ctrl.displays[1]["brightness"] = 0.55
            return True

        app.set_power_mode = MagicMock(side_effect=fake_set_power_mode)
        app.get_battery_lpm_setting = MagicMock(return_value=1)

        with patch("lowpower_automator.rumps.notification") as mock_notify:
            self.assertTrue(app.arm_lpm())
            # Must have captured 0.88 BEFORE macOS dimmed to 0.55
            self.assertEqual(ctrl.displays[1]["brightness"], 0.55)
            self.assertEqual(app._pre_lpm_brightness["1"]["brightness"], 0.88)
            self.assertTrue(os.path.exists(app.brightness_state_path))

            # Now simulate plugging into AC with lid open
            app.get_battery_level = MagicMock(return_value=25)
            app.get_power_source = MagicMock(return_value="ac")
            app.is_lid_closed = MagicMock(return_value=False)
            app.get_power_mode = MagicMock(return_value=0)

            app.check_battery(None)

            # Brightness restored to pre-LPM 0.88, marker cleared, verify scheduled
            self.assertEqual(ctrl.displays[1]["brightness"], 0.88)
            self.assertEqual(app._pre_lpm_brightness, {})
            self.assertFalse(os.path.exists(app.brightness_state_path))
            app._schedule_brightness_verify.assert_called_once()
            mock_notify.assert_called_once()

    def test_failed_arm_lpm_does_not_persist_brightness(self):
        ctrl = FakeBrightnessController({1: {"brightness": 0.75, "builtin": True, "asleep": False}})
        app = make_test_app(self.tmpdir.name, ctrl)
        app.set_power_mode = MagicMock(return_value=False)

        self.assertFalse(app.arm_lpm())
        self.assertEqual(app._pre_lpm_brightness, {})
        self.assertFalse(os.path.exists(app.brightness_state_path))

    def test_external_lpm_initiation_captures_last_non_lpm_brightness(self):
        ctrl = FakeBrightnessController({1: {"brightness": 0.92, "builtin": True, "asleep": False}})
        app = make_test_app(self.tmpdir.name, ctrl)
        app.get_battery_level = MagicMock(return_value=60)
        app.get_power_source = MagicMock(return_value="battery")
        app.is_lid_closed = MagicMock(return_value=False)
        app.get_power_mode = MagicMock(return_value=0)
        app.should_trigger_threshold = MagicMock(return_value=False)

        # Tick 1: normal mode on battery -> samples 0.92
        app.check_battery(None)
        self.assertEqual(app._last_non_lpm_brightness["1"]["brightness"], 0.92)
        self.assertEqual(app._pre_lpm_brightness, {})

        # User/macOS turns on LPM externally -> screen dims to 0.60
        ctrl.displays[1]["brightness"] = 0.60
        app.get_power_mode = MagicMock(return_value=1)

        # Tick 2: external LPM detected -> saves 0.92 (NOT 0.60!)
        app.check_battery(None)
        self.assertEqual(app._pre_lpm_brightness["1"]["brightness"], 0.92)

        # Tick 3: user plugs into AC -> restores to 0.92
        app.get_power_source = MagicMock(return_value="ac")
        app.get_power_mode = MagicMock(return_value=0)
        with patch("lowpower_automator.rumps.notification"):
            app.check_battery(None)
        self.assertEqual(ctrl.displays[1]["brightness"], 0.92)
        self.assertEqual(app._pre_lpm_brightness, {})

    def test_plugin_with_lid_closed_defers_restore_until_lid_opens(self):
        ctrl = FakeBrightnessController({1: {"brightness": 0.80, "builtin": True, "asleep": False}})
        app = make_test_app(self.tmpdir.name, ctrl)
        app._save_pre_lpm_brightness({"1": {"brightness": 0.80, "builtin": True}})
        ctrl.displays[1]["brightness"] = 0.50

        app.get_battery_level = MagicMock(return_value=40)
        app.get_power_source = MagicMock(return_value="ac")
        app.is_lid_closed = MagicMock(return_value=True)
        app.get_power_mode = MagicMock(return_value=0)

        # Plugged in while lid closed -> must NOT discard snapshot yet
        app.check_battery(None)
        self.assertEqual(ctrl.displays[1]["brightness"], 0.50)
        self.assertEqual(app._pre_lpm_brightness["1"]["brightness"], 0.80)

        # Lid opens while still on AC -> restores immediately
        app.is_lid_closed = MagicMock(return_value=False)
        with patch("lowpower_automator.rumps.notification"):
            app.check_battery(None)
        self.assertEqual(ctrl.displays[1]["brightness"], 0.80)
        self.assertEqual(app._pre_lpm_brightness, {})

    def test_plugin_with_display_asleep_defers_restore_until_awake(self):
        ctrl = FakeBrightnessController({1: {"brightness": 0.50, "builtin": True, "asleep": True}})
        app = make_test_app(self.tmpdir.name, ctrl)
        app._save_pre_lpm_brightness({"1": {"brightness": 0.90, "builtin": True}})

        app.get_battery_level = MagicMock(return_value=40)
        app.get_power_source = MagicMock(return_value="ac")
        app.is_lid_closed = MagicMock(return_value=False)
        app.get_power_mode = MagicMock(return_value=0)

        # Display asleep -> keeps snapshot pending
        app.check_battery(None)
        self.assertEqual(app._pre_lpm_brightness["1"]["brightness"], 0.90)

        # Display wakes up -> restores to 0.90
        ctrl.displays[1]["asleep"] = False
        with patch("lowpower_automator.rumps.notification"):
            app.check_battery(None)
        self.assertEqual(ctrl.displays[1]["brightness"], 0.90)
        self.assertEqual(app._pre_lpm_brightness, {})

    def test_crash_recovery_loads_persisted_snapshot_and_restores_on_ac(self):
        ctrl = FakeBrightnessController({1: {"brightness": 0.50, "builtin": True, "asleep": False}})
        state_path = os.path.join(self.tmpdir.name, "brightness.json")
        with open(state_path, "w") as f:
            json.dump({
                "captured_at": "2026-12-21T12:00:00",
                "displays": {"1": {"brightness": 0.77, "builtin": True}},
            }, f)

        # Fresh app instance after simulated crash picks up persisted file
        app = make_test_app(self.tmpdir.name, ctrl)
        self.assertEqual(app._pre_lpm_brightness["1"]["brightness"], 0.77)

        app.get_battery_level = MagicMock(return_value=50)
        app.get_power_source = MagicMock(return_value="ac")
        app.is_lid_closed = MagicMock(return_value=False)
        app.get_power_mode = MagicMock(return_value=0)
        with patch("lowpower_automator.rumps.notification"):
            app.check_battery(None)
        self.assertEqual(ctrl.displays[1]["brightness"], 0.77)
        self.assertFalse(os.path.exists(state_path))

    def test_builtin_display_id_change_fallback(self):
        # Saved under display ID 1 (builtin), now online as display ID 42 (builtin)
        ctrl = FakeBrightnessController({42: {"brightness": 0.45, "builtin": True, "asleep": False}})
        app = make_test_app(self.tmpdir.name, ctrl)
        app._save_pre_lpm_brightness({"1": {"brightness": 0.82, "builtin": True}})

        with patch("lowpower_automator.rumps.notification"):
            self.assertTrue(app.restore_pre_lpm_brightness())
        self.assertEqual(ctrl.displays[42]["brightness"], 0.82)

    def test_does_not_overwrite_original_pre_lpm_brightness_on_rearm(self):
        ctrl = FakeBrightnessController({1: {"brightness": 0.85, "builtin": True, "asleep": False}})
        app = make_test_app(self.tmpdir.name, ctrl)
        app.set_power_mode = MagicMock(return_value=True)

        self.assertTrue(app.arm_lpm())
        self.assertEqual(app._pre_lpm_brightness["1"]["brightness"], 0.85)

        # Even if screen dimmed to 0.40 and arm_lpm is called again before AC
        ctrl.displays[1]["brightness"] = 0.40
        self.assertTrue(app.arm_lpm())
        self.assertEqual(app._pre_lpm_brightness["1"]["brightness"], 0.85)

    def test_toggle_restore_brightness_off_clears_pending_and_skips_restore(self):
        ctrl = FakeBrightnessController({1: {"brightness": 0.50, "builtin": True, "asleep": False}})
        app = make_test_app(self.tmpdir.name, ctrl)
        app._save_pre_lpm_brightness({"1": {"brightness": 0.90, "builtin": True}})
        sender = MagicMock()

        app.toggle_restore_brightness(sender)
        self.assertFalse(app.restore_brightness_on_ac)
        self.assertEqual(sender.title, "Restore Brightness on Plug-In: OFF")
        self.assertEqual(app._pre_lpm_brightness, {})
        self.assertFalse(os.path.exists(app.brightness_state_path))

    def test_verify_timer_reapplies_if_macos_clobbers_brightness_on_ac(self):
        ctrl = FakeBrightnessController({1: {"brightness": 0.55, "builtin": True, "asleep": False}})
        app = make_test_app(self.tmpdir.name, ctrl)
        app.is_on_battery = MagicMock(return_value=False)
        app.is_lid_closed = MagicMock(return_value=False)
        # Restore real _schedule_brightness_verify for this test
        app._schedule_brightness_verify = lpa.LowPowerAutomator._schedule_brightness_verify.__get__(app, lpa.LowPowerAutomator)

        captured = {}

        class FakeTimer:
            def __init__(self, cb, interval):
                captured["cb"] = cb
                captured["interval"] = interval
                captured["stopped"] = False

            def start(self):
                captured["started"] = True

            def stop(self):
                captured["stopped"] = True

        with patch("lowpower_automator.rumps.Timer", FakeTimer):
            app._schedule_brightness_verify({"1": {"brightness": 0.85, "builtin": True}})
            self.assertTrue(captured.get("started"))
            self.assertEqual(captured.get("interval"), 1.5)
            # Simulate macOS reverting brightness to 0.55 during AC transition
            ctrl.displays[1]["brightness"] = 0.55
            timer_obj = app._brightness_verify_timer
            captured["cb"](timer_obj)
            self.assertTrue(captured["stopped"])
            self.assertEqual(ctrl.displays[1]["brightness"], 0.85)
            self.assertIsNone(app._brightness_verify_timer)

    def test_disarm_lpm_runs_before_brightness_restore_on_plugin(self):
        ctrl = FakeBrightnessController({1: {"brightness": 0.50, "builtin": True, "asleep": False}})
        app = make_test_app(self.tmpdir.name, ctrl)
        app._save_pre_lpm_brightness({"1": {"brightness": 0.85, "builtin": True}})
        call_order = []

        app.disarm_battery_lpm = MagicMock(side_effect=lambda: call_order.append("disarm"))
        orig_restore = app.restore_pre_lpm_brightness

        def tracked_restore():
            call_order.append("restore")
            return orig_restore()

        app.restore_pre_lpm_brightness = tracked_restore
        app.get_battery_level = MagicMock(return_value=30)
        app.get_power_source = MagicMock(return_value="ac")
        app.is_lid_closed = MagicMock(return_value=False)
        app.get_power_mode = MagicMock(return_value=0)

        with patch("lowpower_automator.rumps.notification"):
            app.check_battery(None)
        self.assertEqual(call_order, ["disarm", "restore"])

    def test_live_display_services_read_smoke(self):
        ctrl = lpa.DisplayBrightnessController()
        snap = ctrl.capture_snapshot()
        # On a MacBook with awake built-in display, snapshot should be readable
        self.assertIsInstance(snap, dict)
        for did_str, info in snap.items():
            self.assertTrue(did_str.isdigit())
            self.assertGreaterEqual(info["brightness"], 0.0)
            self.assertLessEqual(info["brightness"], 1.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
