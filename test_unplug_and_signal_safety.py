#!/usr/bin/env python3
# All rights reserved. Copyright (c) 2026 Bates LLC / Daniel Bates
# Licensed under the PolyForm Noncommercial License 1.0.0 (https://batesai.org | help@batesai.org)
"""Unit tests for fail-safe signal handling and unplug Low Power Mode glitches."""

import os
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

import lowpower_automator as lpa
from test_brightness_restore import FakeBrightnessController, make_test_app


class TestUnplugAndSignalSafety(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.ctrl = FakeBrightnessController({1: {"brightness": 0.80, "builtin": True, "asleep": False}})
        self.app = make_test_app(self.tmpdir.name, self.ctrl)
        self.app.arm_lpm = MagicMock(return_value=True)
        self.app.set_power_mode = MagicMock(return_value=True)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_missing_power_source_signal_never_assumes_lpm(self):
        self.app.last_battery_level = 15  # below 30% threshold
        self.app.get_power_source = MagicMock(return_value=None)
        self.app.get_battery_level = MagicMock(return_value=15)
        self.app.is_lid_closed = MagicMock(return_value=False)
        self.app.get_power_mode = MagicMock(return_value=0)

        self.app.check_battery(None)
        self.app.arm_lpm.assert_not_called()
        self.assertIsNone(self.app.trigger_start_time)

    def test_missing_battery_level_signal_never_falls_back_to_stale_low_level(self):
        # Previously: charging on AC left last_battery_level at 20%, and a None
        # reading on unplug fell back to 20% <= 30% and triggered LPM!
        self.app.last_battery_level = 20
        self.app._last_power_source = "battery"
        self.app.get_power_source = MagicMock(return_value="battery")
        self.app.get_battery_level = MagicMock(return_value=None)
        self.app.is_lid_closed = MagicMock(return_value=False)
        self.app.get_power_mode = MagicMock(return_value=0)

        self.assertFalse(self.app.should_trigger_threshold())
        self.app.check_battery(None)
        self.app.arm_lpm.assert_not_called()

    def test_ac_updates_last_battery_level_so_unplug_has_fresh_baseline(self):
        self.app.last_battery_level = 20
        self.app.get_power_source = MagicMock(return_value="ac")
        self.app.get_battery_level = MagicMock(return_value=85)
        self.app.is_lid_closed = MagicMock(return_value=False)
        self.app.get_power_mode = MagicMock(return_value=0)

        self.app.check_battery(None)
        self.assertEqual(self.app.last_battery_level, 85)
        self.assertEqual(self.app._last_power_source, "ac")

        # Now unplug with a transient 0% glitch reading
        self.app.get_power_source = MagicMock(return_value="battery")
        self.app.get_battery_level = MagicMock(return_value=0)
        self.app.check_battery(None)
        self.app.arm_lpm.assert_not_called()
        self.assertEqual(self.app.last_battery_level, 85)

    def test_missing_power_mode_signal_never_activates_lpm(self):
        self.app._last_power_source = "battery"
        self.app.last_battery_level = 20
        self.app.trigger_start_time = time.time() - 10
        self.app.get_power_source = MagicMock(return_value="battery")
        self.app.get_battery_level = MagicMock(return_value=20)
        self.app.is_lid_closed = MagicMock(return_value=False)
        self.app.get_power_mode = MagicMock(return_value=None)  # signal absent

        self.app.check_battery(None)
        self.app.arm_lpm.assert_not_called()

    def test_get_power_mode_returns_none_on_pmset_failure(self):
        self.app.get_power_source = MagicMock(return_value="battery")
        failed = MagicMock(returncode=1, stdout="")
        with patch("lowpower_automator.subprocess.run", return_value=failed):
            self.assertIsNone(self.app.get_power_mode())

    def test_get_power_source_returns_none_when_signal_missing(self):
        empty = MagicMock(returncode=0, stdout="")
        with patch("lowpower_automator.subprocess.run", return_value=empty):
            self.assertIsNone(self.app.get_power_source())

    def test_schedule_needs_lpm_returns_false_when_runtime_estimate_missing(self):
        # Right after unplugging, macOS says "(no estimate)" -> runtime is None.
        # Must NOT assume LPM when the runtime signal is absent!
        self.app.schedule_enabled = True
        self.app._minutes_until_target = MagicMock(return_value=120)
        self.app.get_power_source = MagicMock(return_value="battery")
        self.app.is_lid_closed = MagicMock(return_value=False)
        self.app.get_time_remaining_minutes = MagicMock(return_value=None)
        self.app.get_battery_level = MagicMock(return_value=25)

        self.assertFalse(self.app.schedule_needs_lpm())

    def test_fresh_ac_to_battery_unplug_does_not_immediately_arm_lpm(self):
        # Even if battery happens to be at threshold, first tick after AC->Battery
        # unplug resets confirmation timer and waits for confirmed post-unplug cycle.
        self.app._last_power_source = "ac"
        self.app.last_battery_level = 30
        self.app.trigger_start_time = time.time() - 30
        self.app.get_power_source = MagicMock(return_value="battery")
        self.app.get_battery_level = MagicMock(return_value=28)
        self.app.is_lid_closed = MagicMock(return_value=False)
        self.app.get_power_mode = MagicMock(return_value=0)

        self.app.check_battery(None)
        self.app.arm_lpm.assert_not_called()
        self.assertIsNone(self.app.trigger_start_time)

    def test_sticky_app_forced_lpm_disarmed_when_charged_above_threshold_during_sleep(self):
        # Scenario: LPM armed at 20%, Mac slept & charged on AC to 80%, unplugged
        # before a 5s AC timer tick ran -> wakes on battery at 80% with sticky LPM=1.
        self.app._app_forced_lpm = True
        self.app._last_power_source = "battery"
        self.app.last_battery_level = 20
        self.app.get_power_source = MagicMock(return_value="battery")
        self.app.get_battery_level = MagicMock(return_value=80)
        self.app.is_lid_closed = MagicMock(return_value=False)
        self.app.get_power_mode = MagicMock(return_value=1)
        self.app.get_battery_lpm_setting = MagicMock(return_value=1)

        self.app.check_battery(None)
        # Sticky flag must be disarmed immediately since battery is 80% > 30%
        self.app.set_power_mode.assert_called_with(0, interactive=True)
        self.assertFalse(self.app._app_forced_lpm)

    def test_check_battery_on_launch_disarms_sticky_lpm_on_ac_and_never_arms_without_confirm(self):
        self.app._app_forced_lpm = True
        self.app.get_power_source = MagicMock(return_value="ac")
        self.app.get_battery_level = MagicMock(return_value=90)
        self.app.get_battery_lpm_setting = MagicMock(return_value=1)
        self.app.is_lid_closed = MagicMock(return_value=False)

        self.app.check_battery_on_launch()
        self.app.set_power_mode.assert_called_with(0, interactive=True)
        self.assertFalse(self.app._app_forced_lpm)
        self.assertEqual(self.app.last_battery_level, 90)

        # On battery at launch: must NOT bypass confirmation timer
        self.app.get_power_source = MagicMock(return_value="battery")
        self.app.get_battery_level = MagicMock(return_value=15)
        self.app.check_battery_on_launch()
        self.app.arm_lpm.assert_not_called()

    def test_sleep_or_wake_on_ac_disarms_sticky_lpm_immediately(self):
        self.app._app_forced_lpm = True
        self.app.get_power_source = MagicMock(return_value="ac")
        self.app.get_battery_level = MagicMock(return_value=70)
        self.app.get_battery_lpm_setting = MagicMock(return_value=1)
        self.app.is_lid_closed = MagicMock(return_value=False)

        self.app._on_sleep_or_wake()
        self.app.set_power_mode.assert_called_with(0, interactive=False)
        self.assertFalse(self.app._app_forced_lpm)
        self.assertEqual(self.app.last_battery_level, 70)

    def test_genuine_drop_after_sleep_requires_two_consistent_readings(self):
        self.app.last_battery_level = 80
        # Tick 1: sudden jump 80 -> 25 is held off as unconfirmed
        self.assertIsNone(self.app._validate_battery_reading(25))
        self.assertEqual(self.app.last_battery_level, 80)

        # Tick 2: consistent reading 24 confirms real discharge
        self.assertEqual(self.app._validate_battery_reading(24), 24)
        self.assertEqual(self.app.last_battery_level, 24)

    def test_single_tick_glitch_reverts_cleanly_without_triggering(self):
        self.app.last_battery_level = 80
        self.assertIsNone(self.app._validate_battery_reading(0))
        self.assertEqual(self.app.last_battery_level, 80)
        # Next tick recovers to 79 -> glitch discarded cleanly
        self.assertEqual(self.app._validate_battery_reading(79), 79)
        self.assertEqual(self.app.last_battery_level, 79)


if __name__ == "__main__":
    unittest.main(verbosity=2)
