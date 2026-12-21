#!/usr/bin/env python3
# All rights reserved. Copyright (c) 2026 Bates LLC / Daniel Bates
# Licensed under the PolyForm Noncommercial License 1.0.0 (https://batesai.org | help@batesai.org)
import os
import AppKit

# Hide from Dock immediately before any other imports
info = AppKit.NSBundle.mainBundle().infoDictionary()
info["LSUIElement"] = "1"

import re
import math
import time
import json
import ctypes
import atexit
import signal
import subprocess
import statistics
from datetime import datetime, timedelta
from typing import Dict, Any, Optional, List, Tuple

os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
import rumps


class DisplayBrightnessController:
    """Native macOS display brightness reader/writer via DisplayServices + CoreGraphics.

    Works on both Apple Silicon (where IODisplaySetFloatParameter / brew `brightness`
    returns kIOReturnUnsupported) and Intel Macs, with zero external dependencies.
    """

    def __init__(self):
        self._ds = None
        self._cg = None
        self._loaded = False

    def _ensure_loaded(self) -> bool:
        if self._loaded:
            return self._ds is not None and self._cg is not None
        self._loaded = True
        try:
            ds = ctypes.CDLL("/System/Library/PrivateFrameworks/DisplayServices.framework/DisplayServices")
            cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")

            cg.CGMainDisplayID.restype = ctypes.c_uint32
            cg.CGGetOnlineDisplayList.argtypes = [
                ctypes.c_uint32,
                ctypes.POINTER(ctypes.c_uint32),
                ctypes.POINTER(ctypes.c_uint32),
            ]
            cg.CGGetOnlineDisplayList.restype = ctypes.c_int32
            cg.CGDisplayIsBuiltin.argtypes = [ctypes.c_uint32]
            cg.CGDisplayIsBuiltin.restype = ctypes.c_uint32
            cg.CGDisplayIsAsleep.argtypes = [ctypes.c_uint32]
            cg.CGDisplayIsAsleep.restype = ctypes.c_uint32

            ds.DisplayServicesGetBrightness.argtypes = [ctypes.c_uint32, ctypes.POINTER(ctypes.c_float)]
            ds.DisplayServicesGetBrightness.restype = ctypes.c_int
            ds.DisplayServicesSetBrightness.argtypes = [ctypes.c_uint32, ctypes.c_float]
            ds.DisplayServicesSetBrightness.restype = ctypes.c_int
            if hasattr(ds, "DisplayServicesCanChangeBrightness"):
                ds.DisplayServicesCanChangeBrightness.argtypes = [ctypes.c_uint32]
                ds.DisplayServicesCanChangeBrightness.restype = ctypes.c_bool

            self._ds = ds
            self._cg = cg
            return True
        except Exception:
            self._ds = None
            self._cg = None
            return False

    def get_controllable_displays(self) -> Dict[int, bool]:
        """Return {display_id: is_builtin} for all awake, brightness-controllable displays."""
        if not self._ensure_loaded():
            return {}
        result: Dict[int, bool] = {}
        try:
            max_displays = 16
            displays = (ctypes.c_uint32 * max_displays)()
            count = ctypes.c_uint32(0)
            err = self._cg.CGGetOnlineDisplayList(max_displays, displays, ctypes.byref(count))
            ids = [int(displays[i]) for i in range(count.value)] if err == 0 and count.value > 0 else [int(self._cg.CGMainDisplayID())]
            has_can = hasattr(self._ds, "DisplayServicesCanChangeBrightness")
            for did in ids:
                if did == 0:
                    continue
                if self._cg.CGDisplayIsAsleep(did):
                    continue
                if has_can and not self._ds.DisplayServicesCanChangeBrightness(did):
                    continue
                result[did] = bool(self._cg.CGDisplayIsBuiltin(did))
        except Exception:
            return {}
        return result

    def get_brightness(self, display_id: int) -> Optional[float]:
        if not self._ensure_loaded():
            return None
        try:
            val = ctypes.c_float()
            rc = self._ds.DisplayServicesGetBrightness(ctypes.c_uint32(display_id), ctypes.byref(val))
            if rc != 0:
                return None
            level = float(val.value)
            if math.isnan(level) or not (0.0 <= level <= 1.0):
                return None
            return round(level, 4)
        except Exception:
            return None

    def set_brightness(self, display_id: int, level: float) -> bool:
        if not self._ensure_loaded():
            return False
        try:
            clamped = max(0.0, min(1.0, float(level)))
            rc = self._ds.DisplayServicesSetBrightness(ctypes.c_uint32(display_id), ctypes.c_float(clamped))
            return rc == 0
        except Exception:
            return False

    def capture_snapshot(self) -> Dict[str, Dict[str, Any]]:
        """Capture current brightness for every awake controllable display."""
        snapshot: Dict[str, Dict[str, Any]] = {}
        for did, is_builtin in self.get_controllable_displays().items():
            level = self.get_brightness(did)
            if level is not None:
                snapshot[str(did)] = {"brightness": level, "builtin": is_builtin}
        return snapshot

    def resolve_target_display(
        self,
        saved_id_str: str,
        entry: Dict[str, Any],
        awake_displays: Dict[int, bool],
    ) -> Optional[int]:
        try:
            saved_id = int(saved_id_str)
            if saved_id in awake_displays:
                return saved_id
        except (TypeError, ValueError):
            pass
        if entry.get("builtin"):
            for did, is_builtin in awake_displays.items():
                if is_builtin:
                    return did
        return None

    def apply_snapshot(
        self, snapshot: Dict[str, Dict[str, Any]]
    ) -> Tuple[bool, List[Tuple[int, float, Optional[float]]]]:
        """Apply a saved brightness snapshot to currently awake controllable displays.

        Returns (any_applied, [(display_id, target_level, previous_level), ...]).
        """
        if not snapshot:
            return False, []
        awake = self.get_controllable_displays()
        if not awake:
            return False, []
        applied: List[Tuple[int, float, Optional[float]]] = []
        for saved_id_str, entry in snapshot.items():
            if not isinstance(entry, dict) or "brightness" not in entry:
                continue
            target_did = self.resolve_target_display(saved_id_str, entry, awake)
            if target_did is None:
                continue
            try:
                target = max(0.0, min(1.0, float(entry["brightness"])))
            except (TypeError, ValueError):
                continue
            before = self.get_brightness(target_did)
            if self.set_brightness(target_did, target):
                applied.append((target_did, target, before))
        return len(applied) > 0, applied

class LowPowerAutomator(rumps.App):
    def __init__(self):
        self.icon_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "assets",
            "icons",
            "lowpower_automator_menubar.png"
        )
        super(
            LowPowerAutomator,
            self
        ).__init__(
            "LowPower Automator",
            title="",
            icon=self.icon_path if os.path.exists(self.icon_path) else None,
            template=False
        )
        self.config_path = os.path.join(os.path.expanduser("~"), ".lowpower_automator_config.json")
        self.config = self.load_config()
        self.threshold = self.config.get("threshold", 20)
        self.threshold_mode = self.config.get("threshold_mode", "percentage")
        self.time_threshold_minutes = self.config.get("time_threshold_minutes", 90)
        self.notification_shown = False
        self.last_battery_level = None
        self._pending_drop_reading = None
        self._last_power_source = None
        self._ws_observers = []
        # Last *confirmed* clamshell reading (None until we get one). Used as a
        # fail-safe fallback when ioreg gives no usable signal — see is_lid_closed().
        self._last_lid_closed = None
        self.setup_complete = self.config.get("setup_complete", True)

        self.battery_data_path = os.path.join(os.path.expanduser("~"), ".lowpower_automator_battery_data.json")
        self.battery_history = []
        self.charging_cycles = 0
        self.last_cycle_check_time = datetime.now()
        self.last_battery_count = None
        self.smart_auto_enabled = self.config.get("smart_auto_enabled", False)
        # MASTER switch. While False the app never turns Low Power Mode on
        # through any path; it only hands back a flag it armed earlier.
        self.automation_enabled = self.config.get("automation_enabled", True)
        self.trigger_start_time = None
        # True only while LPM is on because THIS app turned it on. Used so we
        # release our own sticky flag and never fight a manual user choice.
        # Persisted as a marker file so a crash/SIGKILL can't orphan it: the
        # next launch picks it up and releases it on AC, OFF, or quit.
        self.armed_marker_path = os.path.join(os.path.expanduser("~"), ".lowpower_automator_armed")
        self._app_forced_lpm = os.path.exists(self.armed_marker_path)
        # Set when the user switches off LPM that we armed; we then don't
        # re-arm until the charger goes back in.
        self._user_declined_lpm = False
        # --- Scheduling: "make it last until" a target time of day. ---
        # User sets ONE target time (e.g. 18:00). The app smartly enables Low
        # Power Mode when needed so the Mac's battery survives until that time.
        self.schedule_enabled = self.config.get("schedule_enabled", False)
        self.schedule_target = self.config.get("schedule_target", "18:00")
        self._schedule_lpm_forced = False
        self.use_24h = self.config.get("use_24h", False)
        # --- Recurring scheduled LPM windows ---
        # A list of {"start": "HH:MM", "end": "HH:MM"} clock windows. While the
        # current time is inside any window, Low Power Mode is forced ON; it's
        # released when we leave the window (only LPM that *we* forced).
        self.windows_enabled = self.config.get("windows_enabled", False)
        self.windows = self.config.get("windows", [])
        self._window_lpm_forced = False
        # --- Restore display brightness to pre-LPM initiation levels on AC ---
        # Snapshot is persisted to disk so it survives crashes/restarts while
        # on battery and is restored once the Mac is plugged in with screen awake.
        self.restore_brightness_on_ac = self.config.get("restore_brightness_on_ac", True)
        self.brightness_controller = DisplayBrightnessController()
        self.brightness_state_path = os.path.join(os.path.expanduser("~"), ".lowpower_automator_pre_lpm_brightness.json")
        self._pre_lpm_brightness: Dict[str, Dict[str, Any]] = self._load_pre_lpm_brightness()
        self._last_non_lpm_brightness: Dict[str, Dict[str, Any]] = {}
        self._brightness_verify_timer = None
        init_lvl = self.get_battery_level()
        if init_lvl is not None and init_lvl > 0:
            self.last_battery_level = init_lvl
        self._last_power_source = self.get_power_source()
        if not self._pre_lpm_brightness and not self.is_lid_closed() and self.get_power_mode() == 0:
            self._sample_non_lpm_brightness()

        self.load_battery_data()

        if self.threshold_mode == "percentage":
            if self.smart_auto_enabled:
                self.threshold_menu = rumps.MenuItem(f"Threshold: Smart")
            else:
                self.threshold_menu = rumps.MenuItem(f"Threshold: {self.threshold}%")
        else:
            self.threshold_menu = rumps.MenuItem(f"Threshold: {self.time_threshold_minutes} minutes")

        self.automation_menu = rumps.MenuItem(self.get_automation_label(), callback=self.toggle_automation)
        self.threshold_mode_menu = rumps.MenuItem(self.get_threshold_mode_label(), callback=self.toggle_threshold_mode)
        self.smart_auto_menu = rumps.MenuItem(self.get_smart_auto_label(), callback=self.toggle_smart_auto)
        self.schedule_menu = rumps.MenuItem(self.get_schedule_label())
        self.build_schedule_submenu()
        self.windows_menu = rumps.MenuItem(self.get_windows_label())
        self.build_windows_submenu()
        self.restore_brightness_menu = rumps.MenuItem(
            self.get_restore_brightness_label(),
            callback=self.toggle_restore_brightness,
        )

        # Populate submenu BEFORE adding to menu so Cocoa registers it as a submenu
        self.build_threshold_submenu()

        self.menu = [
            self.automation_menu,
            self.threshold_menu,
            self.threshold_mode_menu,
            self.smart_auto_menu,
            self.schedule_menu,
            self.windows_menu,
            self.restore_brightness_menu,
            rumps.separator,
            rumps.MenuItem("Current Battery"),
            rumps.MenuItem("Current Power Mode"),
            rumps.MenuItem("Battery Analytics"),
            rumps.separator,
            rumps.MenuItem("About")
        ]

        self.menu["Current Battery"].set_callback(self.show_battery_info)
        self.menu["Current Power Mode"].set_callback(self.show_power_mode)
        self.menu["Battery Analytics"].set_callback(self.show_battery_analytics)
        self.menu["About"].set_callback(self.show_about)

        # Never leave the sticky flag armed behind us: release what we armed on
        # Quit / logout / shutdown (applicationWillTerminate -> before_quit),
        # on interpreter exit, and on SIGTERM/SIGHUP. SIGKILL or a crash can't
        # be caught; the marker file covers those on the next launch.
        rumps.events.before_quit.register(self.release_on_exit)
        atexit.register(self.release_on_exit)
        try:
            from PyObjCTools import MachSignals  # delivered on the Cocoa run loop
            for sig in (signal.SIGTERM, signal.SIGHUP):
                MachSignals.signal(sig, self._on_signal)
        except Exception:
            for sig in (signal.SIGTERM, signal.SIGHUP):
                signal.signal(sig, lambda signum, frame: self._on_signal(signum))

        self._register_workspace_observers()

        self.timer = rumps.Timer(self.check_battery, 5)
        self.timer.start()
        self.update_icon()

        if not self.setup_complete:
            self.launch_timer = rumps.Timer(self.show_first_launch_setup, 1)
            self.launch_timer.start()
        else:
            self.check_battery_on_launch()
            self.launch_timer = rumps.Timer(self.show_launch_notification, 1)
            self.launch_timer.start()


    # ---------------- Scheduling: "Make battery last until <time>" ----------------
    def _fmt_target(self) -> str:
        try:
            dt = datetime.strptime(self.schedule_target, "%H:%M")
            if self.use_24h:
                return dt.strftime("%H:%M")
            return dt.strftime("%-I:%M %p")
        except ValueError:
            return self.schedule_target

    def get_schedule_label(self) -> str:
        if self.schedule_enabled:
            return f"Last Until: {self._fmt_target()}"
        return "Last Until: OFF"

    def build_schedule_submenu(self):
        if self.schedule_menu._menu is not None:
            self.schedule_menu.clear()
        toggle = rumps.MenuItem(
            ("✓ Enabled — keep battery alive till target" if self.schedule_enabled
             else "Enable — make battery last until a time"),
            callback=self.toggle_schedule,
        )
        target_item = rumps.MenuItem(
            f"Set Target Time… ({self._fmt_target()})",
            callback=self.set_schedule_target,
        )
        fmt_label = "Time Format: 24h" if self.use_24h else "Time Format: 12h"
        fmt_item = rumps.MenuItem(fmt_label, callback=self.toggle_time_format)
        self.schedule_menu.add(toggle)
        self.schedule_menu.add(target_item)
        self.schedule_menu.add(fmt_item)

    def toggle_schedule(self, sender) -> None:
        self.schedule_enabled = not self.schedule_enabled
        self.save_config()
        self.schedule_menu.title = self.get_schedule_label()
        self.build_schedule_submenu()
        if self._schedule_lpm_forced and not self.schedule_enabled:
            self.disarm_battery_lpm()  # turning it OFF hands back our LPM
        self._schedule_lpm_forced = False

    def _prompt_time(self, title, current):
        # Set app icon before showing dialog so it doesn't use generic Python icon
        import AppKit
        # Prefer the .icns bundle icon for crisp rendering in dialogs
        icns_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lowpower_automator_icon.icns")
        app_icon_path = icns_path if os.path.exists(icns_path) else os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "icons", "lpa_ac.png")
        if os.path.exists(app_icon_path):
            ns_image = AppKit.NSImage.alloc().initWithContentsOfFile_(app_icon_path)
            if ns_image:
                AppKit.NSApplication.sharedApplication().setApplicationIconImage_(ns_image)
        resp = rumps.Window(
            message="Enter the target time you need the battery to last until,\n"
                    "in 24-hour HH:MM format (e.g. 18:00 for 6 PM):",
            title=title,
            default_text=current,
            ok="Save",
            cancel="Cancel",
            dimensions=(120, 22),
        ).run()
        if not resp.clicked:
            return None
        txt = resp.text.strip()
        try:
            datetime.strptime(txt, "%H:%M")
            return txt
        except ValueError:
            rumps.alert("Invalid time", "Please use 24-hour HH:MM format, e.g. 18:00.")
            return None

    def toggle_time_format(self, sender) -> None:
        self.use_24h = not self.use_24h
        self.save_config()
        self.schedule_menu.title = self.get_schedule_label()
        self.build_schedule_submenu()
        self.windows_menu.title = self.get_windows_label()
        self.build_windows_submenu()

    def set_schedule_target(self, sender) -> None:
        new = self._prompt_time("Make Battery Last Until…", self.schedule_target)
        if new:
            self.schedule_target = new
            self.save_config()
            self.schedule_menu.title = self.get_schedule_label()
            self.build_schedule_submenu()
            self._schedule_lpm_forced = False

    def _minutes_until_target(self) -> Optional[int]:
        """Minutes from now until the next occurrence of the target time."""
        try:
            t = datetime.strptime(self.schedule_target, "%H:%M").time()
        except ValueError:
            return None
        now = datetime.now()
        target = now.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        return int((target - now).total_seconds() // 60)

    def schedule_needs_lpm(self) -> bool:
        """
        Smart survival logic: do we need Low Power Mode on to reach the target?
        We compare projected runtime (system estimate) against the time left
        until the target. If runtime is at/under the remaining window (plus a
        safety margin), engage LPM to stretch the battery.

        Fail-safe rule: if any required signal (power source, lid state, or
        runtime estimate) is absent or unreliable, NEVER assume Low Power Mode.
        """
        mins_left = self._minutes_until_target()
        if mins_left is None or mins_left <= 0:
            return False
        # Require positively confirmed battery power; absent signal -> False.
        if self.get_power_source() != "battery":
            return False
        # Lid closed (or unknown lid signal): never activate LPM.
        if self.is_lid_closed():
            return False
        runtime = self.get_time_remaining_minutes()
        if runtime is None:
            # Missing runtime estimate (very common right after unplugging while
            # macOS says "(no estimate)"): never assume Low Power Mode.
            return False
        if runtime <= 0:
            lvl = self.get_battery_level()
            if lvl is None or lvl > 10:
                return False
        # 15% safety margin so we engage before it's too tight.
        return runtime <= mins_left * 1.15

    # ---------------- Recurring scheduled LPM windows ----------------
    def _fmt_hm(self, hhmm: str) -> str:
        try:
            dt = datetime.strptime(hhmm, "%H:%M")
            return dt.strftime("%H:%M") if self.use_24h else dt.strftime("%-I:%M %p")
        except ValueError:
            return hhmm

    def get_windows_label(self) -> str:
        if not self.windows_enabled or not self.windows:
            return "Scheduled LPM: OFF"
        w = self.windows[0]
        extra = f"  +{len(self.windows) - 1}" if len(self.windows) > 1 else ""
        return f"Scheduled LPM: {self._fmt_hm(w['start'])}–{self._fmt_hm(w['end'])}{extra}"

    def build_windows_submenu(self):
        if self.windows_menu._menu is not None:
            self.windows_menu.clear()
        toggle = rumps.MenuItem(
            ("✓ Enabled — force Low Power Mode on schedule" if self.windows_enabled
             else "Enable — force Low Power Mode on a schedule"),
            callback=self.toggle_windows,
        )
        self.windows_menu.add(toggle)
        self.windows_menu.add(rumps.separator)
        if self.windows:
            for i, w in enumerate(self.windows):
                item = rumps.MenuItem(
                    f"✕  {self._fmt_hm(w['start'])} – {self._fmt_hm(w['end'])}",
                    callback=self.remove_window,
                )
                item._lpa_index = i
                self.windows_menu.add(item)
        else:
            self.windows_menu.add(rumps.MenuItem("(no windows set)"))
        self.windows_menu.add(rumps.separator)
        self.windows_menu.add(rumps.MenuItem("Add Window…", callback=self.add_window))

    def toggle_windows(self, sender) -> None:
        self.windows_enabled = not self.windows_enabled
        self.save_config()
        self.windows_menu.title = self.get_windows_label()
        self.build_windows_submenu()
        if self._window_lpm_forced and not self.windows_enabled:
            self.disarm_battery_lpm()  # turning it OFF hands back our LPM
        self._window_lpm_forced = False

    def add_window(self, sender) -> None:
        start = self._prompt_time("Window Start Time", "09:00")
        if not start:
            return
        end = self._prompt_time("Window End Time", "17:00")
        if not end:
            return
        self.windows.append({"start": start, "end": end})
        self.save_config()
        self.windows_menu.title = self.get_windows_label()
        self.build_windows_submenu()

    def remove_window(self, sender) -> None:
        idx = getattr(sender, "_lpa_index", None)
        if idx is not None and 0 <= idx < len(self.windows):
            self.windows.pop(idx)
            self.save_config()
            self.windows_menu.title = self.get_windows_label()
            self.build_windows_submenu()

    def _in_scheduled_window(self) -> bool:
        now = datetime.now().time()
        for w in self.windows:
            try:
                s = datetime.strptime(w["start"], "%H:%M").time()
                e = datetime.strptime(w["end"], "%H:%M").time()
            except (ValueError, KeyError):
                continue
            if s == e:
                continue
            if s < e:
                if s <= now < e:
                    return True
            else:  # window crosses midnight (e.g. 22:00–06:00)
                if now >= s or now < e:
                    return True
        return False

    def get_automation_label(self) -> str:
        return "Automation: ON" if self.automation_enabled else "Automation: OFF"

    def toggle_automation(self, sender) -> None:
        self.automation_enabled = not self.automation_enabled
        self.save_config()
        sender.title = self.get_automation_label()
        self.trigger_start_time = None
        self.notification_shown = False
        self._user_declined_lpm = False
        if not self.automation_enabled:
            # OFF means off: hand back any Low Power Mode we switched on.
            self.disarm_battery_lpm()
        self.update_icon()

    def get_smart_auto_label(self) -> str:
        # Only the smart-threshold recommender; NOT a master on/off switch.
        return "Smart Threshold: ON" if self.smart_auto_enabled else "Smart Threshold: OFF"

    def toggle_smart_auto(self, sender) -> None:
        self.smart_auto_enabled = not self.smart_auto_enabled
        self.config["smart_auto_enabled"] = self.smart_auto_enabled
        self.save_config()
        sender.title = self.get_smart_auto_label()
        self.update_threshold_menu_title()
        self.build_threshold_submenu()

    # ---------------- Pre-LPM Display Brightness Save / Restore ----------------
    def get_restore_brightness_label(self) -> str:
        return (
            "Restore Brightness on Plug-In: ON"
            if self.restore_brightness_on_ac
            else "Restore Brightness on Plug-In: OFF"
        )

    def toggle_restore_brightness(self, sender) -> None:
        self.restore_brightness_on_ac = not self.restore_brightness_on_ac
        self.save_config()
        sender.title = self.get_restore_brightness_label()
        if not self.restore_brightness_on_ac:
            self._clear_pre_lpm_brightness()

    def _load_pre_lpm_brightness(self) -> Dict[str, Dict[str, Any]]:
        if not os.path.exists(self.brightness_state_path):
            return {}
        try:
            with open(self.brightness_state_path, 'r') as f:
                raw = json.load(f)
            displays = raw.get("displays", {}) if isinstance(raw, dict) else {}
            valid: Dict[str, Dict[str, Any]] = {}
            for did_str, entry in displays.items():
                if not isinstance(entry, dict) or "brightness" not in entry:
                    continue
                lvl = float(entry["brightness"])
                if not math.isnan(lvl) and 0.0 <= lvl <= 1.0:
                    valid[str(did_str)] = {
                        "brightness": round(lvl, 4),
                        "builtin": bool(entry.get("builtin", False)),
                    }
            return valid
        except Exception:
            return {}

    def _save_pre_lpm_brightness(self, snapshot: Dict[str, Dict[str, Any]]) -> None:
        """Persist pre-LPM brightness snapshot once per LPM session."""
        if not snapshot or self._pre_lpm_brightness:
            return
        self._pre_lpm_brightness = {
            str(k): {
                "brightness": round(max(0.0, min(1.0, float(v["brightness"]))), 4),
                "builtin": bool(v.get("builtin", False)),
            }
            for k, v in snapshot.items()
            if isinstance(v, dict) and "brightness" in v
        }
        if not self._pre_lpm_brightness:
            return
        try:
            payload = {
                "captured_at": datetime.now().isoformat(),
                "displays": self._pre_lpm_brightness,
            }
            with open(self.brightness_state_path, 'w') as f:
                json.dump(payload, f, indent=2)
        except Exception:
            pass

    def _clear_pre_lpm_brightness(self) -> None:
        self._pre_lpm_brightness = {}
        try:
            if os.path.exists(self.brightness_state_path):
                os.remove(self.brightness_state_path)
        except Exception:
            pass

    def _sample_non_lpm_brightness(self) -> None:
        snap = self.brightness_controller.capture_snapshot()
        if snap:
            self._last_non_lpm_brightness = snap

    def capture_pre_lpm_brightness(self) -> Dict[str, Dict[str, Any]]:
        """Capture current awake brightness right before LPM initiation.

        Falls back to the last non-LPM brightness sample if displays are
        momentarily asleep or unreadable. Never overwrites an already-saved
        pre-LPM snapshot.
        """
        if self._pre_lpm_brightness:
            return dict(self._pre_lpm_brightness)
        live = self.brightness_controller.capture_snapshot()
        if live:
            return live
        return dict(self._last_non_lpm_brightness)

    def _schedule_brightness_verify(self, snapshot: Dict[str, Dict[str, Any]]) -> None:
        """Run a single 1.5s follow-up check so macOS's AC power transition
        cannot immediately overwrite the restored brightness level."""
        if self._brightness_verify_timer is not None:
            try:
                self._brightness_verify_timer.stop()
            except Exception:
                pass
            self._brightness_verify_timer = None

        def _verify_once(timer):
            try:
                timer.stop()
            except Exception:
                pass
            self._brightness_verify_timer = None
            if not self.restore_brightness_on_ac or self.is_on_battery() or self.is_lid_closed():
                return
            awake = self.brightness_controller.get_controllable_displays()
            if not awake:
                return
            for saved_id_str, entry in snapshot.items():
                if not isinstance(entry, dict) or "brightness" not in entry:
                    continue
                target_did = self.brightness_controller.resolve_target_display(saved_id_str, entry, awake)
                if target_did is None:
                    continue
                target = max(0.0, min(1.0, float(entry["brightness"])))
                current = self.brightness_controller.get_brightness(target_did)
                if current is None or abs(current - target) > 0.015:
                    self.brightness_controller.set_brightness(target_did, target)

        try:
            self._brightness_verify_timer = rumps.Timer(_verify_once, 1.5)
            self._brightness_verify_timer.start()
        except Exception:
            self._brightness_verify_timer = None

    def restore_pre_lpm_brightness(self) -> bool:
        """Restore display brightness to pre-LPM initiation levels on AC power.

        Leaves the snapshot pending if no matching display is awake yet (e.g.
        plugged in while the screen is asleep), so it restores on wake.
        """
        if not self._pre_lpm_brightness:
            return False
        snapshot = dict(self._pre_lpm_brightness)
        restored, applied = self.brightness_controller.apply_snapshot(snapshot)
        if not restored:
            return False
        self._clear_pre_lpm_brightness()
        self._schedule_brightness_verify(snapshot)
        changed = [
            (did, target, before)
            for did, target, before in applied
            if before is None or abs(before - target) >= 0.015
        ]
        if changed and self.config.get("notifications", True):
            pct = round(changed[0][1] * 100)
            try:
                rumps.notification(
                    title="LowPower Automator Pro",
                    message=f"Brightness restored to {pct}% on AC power",
                )
            except Exception:
                pass
        return True

    def load_battery_data(self) -> None:
        if os.path.exists(self.battery_data_path):
            try:
                with open(self.battery_data_path, 'r') as f:
                    data = json.load(f)
                    self.battery_history = data.get('history', [])
                    self.charging_cycles = data.get('cycles', 0)
                    for entry in self.battery_history:
                        entry['timestamp'] = datetime.fromisoformat(entry['timestamp'])
            except:
                self.battery_history = []
                self.charging_cycles = 0

    def save_battery_data(self) -> None:
        try:
            data = {'history': [], 'cycles': self.charging_cycles}
            for entry in self.battery_history:
                data['history'].append({**entry, 'timestamp': entry['timestamp'].isoformat()})
            with open(self.battery_data_path, 'w') as f:
                json.dump(data, f, indent=2)
        except:
            pass

    def record_battery_data(self) -> None:
        battery_level = self.get_battery_level()
        if battery_level is None: return
        self.battery_history.append({
            'timestamp': datetime.now(),
            'battery_level': battery_level,
            'on_battery': self.is_on_battery(),
            'power_mode': self.get_power_mode(),
            'time_remaining_minutes': self.get_time_remaining_minutes()
        })
        if len(self.battery_history) > 1000:
            self.battery_history = self.battery_history[-1000:]
        self.save_battery_data()

    def get_battery_longevity_score(self) -> float:
        if not self.battery_history: return 100.0
        depth_of_discharge = [entry['battery_level'] for entry in self.battery_history if not entry['on_battery']]
        if not depth_of_discharge: return 100.0
        avg_low_level = sum(depth_of_discharge) / len(depth_of_discharge)
        score = 100.0 - (max(0, 40 - avg_low_level) * 1.5)
        return max(0, min(100, score))

    def get_smart_threshold_recommendation(self) -> Optional[int]:
        lpm_entries = [entry for entry in self.battery_history if entry['power_mode'] == 1]
        if len(lpm_entries) < 10: return None
        lpm_levels = [entry['battery_level'] for entry in lpm_entries]
        try:
            recommended = int((statistics.mode(lpm_levels) + statistics.median(lpm_levels)) / 2)
            return max(15, min(50, recommended))
        except:
            return None

    def get_battery_health_trends(self) -> Dict[str, Any]:
        if len(self.battery_history) < 10: return {'trend': 'insufficient_data', 'days': 0}
        thirty_days_ago = datetime.now() - timedelta(days=30)
        recent_data = [entry for entry in self.battery_history if entry['timestamp'] > thirty_days_ago]
        if not recent_data: return {'trend': 'insufficient_data', 'days': 0}
        discharge_entries = [entry for entry in recent_data if entry['on_battery'] and entry['time_remaining_minutes']]
        avg_discharge_time = statistics.mean(entry['time_remaining_minutes'] for entry in discharge_entries) if discharge_entries else 180
        power_mode_ratio = sum(1 for entry in recent_data if entry['power_mode'] == 1) / len(recent_data)
        trend = 'fair'
        if power_mode_ratio > 0.3: trend = 'frequent_lpm'
        elif avg_discharge_time > 300: trend = 'excellent'
        elif avg_discharge_time > 240: trend = 'good'
        return {'trend': trend, 'days': (datetime.now() - recent_data[0]['timestamp']).days, 'avg_discharge_time': max(30, avg_discharge_time), 'power_mode_ratio': power_mode_ratio, 'cycles': self.charging_cycles}

    def load_config(self) -> Dict[str, Any]:
        default_config = {"threshold": 20, "threshold_mode": "percentage", "time_threshold_minutes": 90, "notifications": True, "setup_complete": True, "automation_enabled": True, "smart_auto_enabled": False, "schedule_enabled": False, "schedule_target": "18:00", "use_24h": False, "windows_enabled": False, "windows": [], "restore_brightness_on_ac": True}
        if os.path.exists(self.config_path):
            try:
                with open(self.config_path, 'r') as f:
                    return {**default_config, **json.load(f)}
            except: pass
        return default_config

    def save_config(self):
        try:
            with open(self.config_path, 'w') as f:
                json.dump({
                    "threshold": self.threshold, 
                    "threshold_mode": self.threshold_mode, 
                    "time_threshold_minutes": self.time_threshold_minutes, 
                    "notifications": self.config.get("notifications", True), 
                    "setup_complete": self.setup_complete, 
                    "automation_enabled": self.automation_enabled,
                    "smart_auto_enabled": self.smart_auto_enabled,
                    "schedule_enabled": self.schedule_enabled,
                    "schedule_target": self.schedule_target,
                    "use_24h": self.use_24h,
                    "windows_enabled": self.windows_enabled,
                    "windows": self.windows,
                    "restore_brightness_on_ac": self.restore_brightness_on_ac
                }, f, indent=2)
        except: pass

    def get_battery_level(self) -> Optional[int]:
        try:
            result = subprocess.run(['pmset', '-g', 'batt'], capture_output=True, text=True, timeout=5)
            if result.returncode != 0:
                return None
            for line in result.stdout.split('\n'):
                if '%' in line:
                    match = re.search(r'(\d+)\s*%', line)
                    if match:
                        val = int(match.group(1))
                        if 0 <= val <= 100:
                            return val
        except Exception:
            pass
        return None

    def get_time_remaining(self) -> Optional[str]:
        try:
            result = subprocess.run(['pmset', '-g', 'batt'], capture_output=True, text=True, timeout=5)
            if result.returncode != 0:
                return None
            for line in result.stdout.split('\n'):
                if 'remaining' in line.lower():
                    match = re.search(r'(\d+:\d+)\s+remaining', line)
                    if match:
                        return match.group(1)
        except Exception:
            pass
        return None

    def get_time_remaining_minutes(self) -> Optional[int]:
        time_str = self.get_time_remaining()
        if not time_str: return None
        try:
            h, m = map(int, time_str.split(":"))
            return h * 60 + m
        except Exception:
            return None

    def update_threshold_menu_title(self) -> None:
        if self.threshold_mode == "percentage":
            self.threshold_menu.title = "Threshold: Smart" if self.smart_auto_enabled else f"Threshold: {self.threshold}%"
        else:
            self.threshold_menu.title = f"Threshold: {self.time_threshold_minutes} minutes"

    def get_threshold_mode_label(self) -> str:
        return "Mode: Battery %" if self.threshold_mode == "percentage" else "Mode: Time Remaining"

    def toggle_threshold_mode(self, sender) -> None:
        self.threshold_mode = "time" if self.threshold_mode == "percentage" else "percentage"
        self.save_config()
        sender.title = self.get_threshold_mode_label()
        self.update_threshold_menu_title()
        self.build_threshold_submenu()

    def get_power_source(self) -> Optional[str]:
        """Tri-state power source reader: 'battery', 'ac', or None (no signal).

        Fail-safe: if pmset fails, times out, or emits neither power-source
        header, return None so callers never guess or assume battery/LPM.
        """
        try:
            result = subprocess.run(['pmset', '-g', 'batt'], capture_output=True, text=True, timeout=5)
            if result.returncode != 0:
                return None
            if 'Battery Power' in result.stdout:
                return 'battery'
            if 'AC Power' in result.stdout:
                return 'ac'
        except Exception:
            pass
        return None

    def is_on_battery(self) -> bool:
        return self.get_power_source() == 'battery'

    def get_power_mode(self) -> Optional[int]:
        """Return active Low Power Mode state (0 or 1), or None if unreadable.

        Fail-safe: returns None when pmset or power-source signal is absent so
        callers checking `== 0` never activate LPM on missing signal and callers
        checking `== 1` never assume LPM is active on missing signal.
        """
        source = self.get_power_source()
        if source is None:
            return None
        try:
            result = subprocess.run(['pmset', '-g', 'custom'], capture_output=True, text=True, timeout=5)
            if result.returncode != 0:
                return None
            curr_section = ""
            for line in result.stdout.split('\n'):
                if 'Battery Power:' in line:
                    curr_section = "battery"
                elif 'AC Power:' in line:
                    curr_section = "ac"
                elif 'lowpowermode' in line.lower() and curr_section == source:
                    val = int(line.strip().split()[-1])
                    if val in (0, 1):
                        return val
        except Exception:
            pass
        return None

    def get_battery_lpm_setting(self) -> Optional[int]:
        """The PERSISTED 'Battery Power' lowpowermode flag, regardless of the
        source we're on right now.

        `pmset -b lowpowermode 1` is sticky: macOS re-applies it on every
        unplug until something sets it back to 0. get_power_mode() can't see it
        while we're on AC (it reports the AC section), so the app used to leave
        it armed forever. Returns None if we can't read it — absence of signal
        is never treated as "it's armed" nor as "it's clear".
        """
        try:
            result = subprocess.run(['pmset', '-g', 'custom'], capture_output=True, text=True, timeout=5)
            if result.returncode != 0:
                return None
            curr_section = ""
            for line in result.stdout.split('\n'):
                if 'Battery Power:' in line: curr_section = "batt"
                elif 'AC Power:' in line: curr_section = "ac"
                elif 'lowpowermode' in line.lower() and curr_section == "batt":
                    val = int(line.strip().split()[-1])
                    if val in (0, 1):
                        return val
        except Exception:
            pass
        return None

    def _set_armed_marker(self, armed: bool) -> None:
        self._app_forced_lpm = armed
        try:
            if armed:
                with open(self.armed_marker_path, 'w') as f:
                    f.write(datetime.now().isoformat())
            elif os.path.exists(self.armed_marker_path):
                os.remove(self.armed_marker_path)
        except: pass

    def arm_lpm(self) -> bool:
        """The ONLY way this app turns Low Power Mode on. Refuses while the
        master switch is OFF, and records that we armed the sticky flag so it
        is released on AC, on OFF, on quit, or after a crash.

        Captures the current display brightness right BEFORE enabling Low Power
        Mode so we can restore pre-LPM initiation levels when plugged back in.
        """
        if not self.automation_enabled:
            return False
        pre_lpm_snapshot = None
        if self.restore_brightness_on_ac and not self._pre_lpm_brightness:
            pre_lpm_snapshot = self.capture_pre_lpm_brightness()
        if self.set_power_mode(1):
            self._set_armed_marker(True)
            if pre_lpm_snapshot and not self._pre_lpm_brightness:
                self._save_pre_lpm_brightness(pre_lpm_snapshot)
            return True
        return False

    def disarm_battery_lpm(self, interactive: bool = True) -> None:
        """Clear the sticky battery-power LPM flag ONLY if this app armed it.
        Prevents the 'LPM turns on every time I unplug' behaviour without ever
        touching a flag the user (or anything else) set."""
        if not self._app_forced_lpm:
            return
        setting = self.get_battery_lpm_setting()
        if setting == 1:
            if self.set_power_mode(0, interactive=interactive):
                self._set_armed_marker(False)
        elif setting == 0:
            self._set_armed_marker(False)  # already clear
        # None: unreadable -> keep the marker and retry next time.

    def release_on_exit(self) -> None:
        self.disarm_battery_lpm(interactive=False)
        if not self._app_forced_lpm:
            self._clear_pre_lpm_brightness()

    def _on_signal(self, signum) -> None:
        self.release_on_exit()
        rumps.quit_application()
        os._exit(0)

    def get_battery_health(self) -> Optional[Dict[str, str]]:
        try:
            result = subprocess.run(['system_profiler', 'SPPowerDataType'], capture_output=True, text=True, timeout=10)
            health = {}
            for line in result.stdout.split('\n'):
                if 'Cycle Count:' in line: health['cycle_count'] = line.split(':')[1].strip()
                elif 'Condition:' in line: health['condition'] = line.split(':')[1].strip()
                elif 'Maximum Capacity:' in line: health['max_capacity'] = line.split(':')[1].strip()
            return health
        except: return None

    def set_power_mode(self, mode: int, interactive: bool = True) -> bool:
        try:
            if subprocess.run(['sudo', '-n', 'pmset', '-b', 'lowpowermode', str(mode)], capture_output=True, timeout=5).returncode == 0:
                return True
            if not interactive:
                return False  # no admin-password dialog while quitting/logging out
            script = f'do shell script "pmset -b lowpowermode {mode}" with administrator privileges'
            return subprocess.run(['osascript', '-e', script], capture_output=True, timeout=30).returncode == 0
        except: return False

    def is_lid_closed(self) -> bool:
        """Fail-safe lid state.

        Returns True ("assume closed") whenever we cannot positively confirm the
        lid is open. The old version returned False on any error/missing key, so
        a slow or failed ioreg during the lid-close transition read as "lid open"
        and let the automation switch Low Power Mode on. Absence of signal must
        never be treated as permission to act.
        """
        state = self._read_clamshell_state()
        if state is None:
            # No usable signal -> assume closed so nothing activates. Never fall
            # back to a cached "open": the signal typically drops out exactly
            # during the lid-close transition, which is the case we're guarding.
            return True
        self._last_lid_closed = state
        return state

    def _read_clamshell_state(self):
        """True=closed, False=open, None=unknown (no signal / error).

        A machine with no lid at all (desktop Mac) never exposes the key on a
        successful IOPMrootDomain dump; that reads as "open" rather than unknown,
        so the automation still works on desktops.
        """
        queried_root_domain = False
        for args in (['ioreg', '-r', '-k', 'AppleClamshellState', '-d', '1'],
                     ['ioreg', '-r', '-c', 'IOPMrootDomain', '-d', '1']):
            try:
                result = subprocess.run(args, capture_output=True, text=True, timeout=5)
            except Exception:
                continue
            if result.returncode != 0:
                continue
            for line in result.stdout.splitlines():
                if '"AppleClamshellState"' not in line:
                    continue
                value = line.split('=', 1)[1].strip()
                if value == 'Yes':
                    return True
                if value == 'No':
                    return False
                return None  # key present but unparseable -> unknown
            if args[2] == '-c':
                # IOPMrootDomain dumped fine and has no clamshell key -> no lid.
                queried_root_domain = True
        return False if queried_root_domain else None

    def _register_workspace_observers(self) -> None:
        """React immediately to macOS sleep/wake so sticky battery LPM is
        disarmed as soon as AC power is present before sleep or upon wake,
        instead of waiting up to 5 seconds for the polling timer."""
        try:
            nc = AppKit.NSWorkspace.sharedWorkspace().notificationCenter()
            main_q = AppKit.NSOperationQueue.mainQueue()
            for name in (
                AppKit.NSWorkspaceWillSleepNotification,
                AppKit.NSWorkspaceDidWakeNotification,
            ):
                tok = nc.addObserverForName_object_queue_usingBlock_(
                    name,
                    None,
                    main_q,
                    lambda _note: self._on_sleep_or_wake(),
                )
                self._ws_observers.append(tok)
        except Exception:
            pass

    def _on_sleep_or_wake(self) -> None:
        self.trigger_start_time = None
        self._pending_drop_reading = None
        source = self.get_power_source()
        if source == "ac":
            self._last_power_source = "ac"
            lvl = self.get_battery_level()
            if lvl is not None and lvl > 0:
                self.last_battery_level = lvl
            self.disarm_battery_lpm(interactive=False)
            if self._pre_lpm_brightness and self.restore_brightness_on_ac and not self.is_lid_closed():
                self.restore_pre_lpm_brightness()
            self.update_icon()

    def _validate_battery_reading(self, raw_lvl: Optional[int]) -> Optional[int]:
        """Return a trusted fresh battery percentage, or None if missing/glitchy.

        Fail-safe: absence of signal (None) or an unconfirmed sudden drop (e.g.
        transient 0% or >20-point jump on unplug/wake) returns None rather than
        substituting a stale cached value that could falsely trigger LPM.
        Genuine drops after long sleep are confirmed on the second consecutive
        consistent reading (within +/-5%).
        """
        if raw_lvl is None or not (0 <= raw_lvl <= 100):
            self._pending_drop_reading = None
            return None

        last = self.last_battery_level
        is_suspicious = (
            last is not None
            and last > 10
            and (raw_lvl == 0 or (last - raw_lvl > 20))
        )
        if is_suspicious:
            if (
                self._pending_drop_reading is not None
                and abs(raw_lvl - self._pending_drop_reading) <= 5
            ):
                # Confirmed across two consecutive readings (e.g. real discharge
                # during sleep) -> accept and update baseline.
                self._pending_drop_reading = None
                self.last_battery_level = raw_lvl
                return raw_lvl
            # First suspicious tick: hold off without assuming LPM.
            self._pending_drop_reading = raw_lvl
            return None

        self._pending_drop_reading = None
        self.last_battery_level = raw_lvl
        return raw_lvl

    def should_trigger_threshold(self, validated_lvl: Optional[int] = None) -> bool:
        """Decide whether the configured threshold is met.

        Fail-safe rule: if ANY required signal (lid state, power source,
        battery level, or time remaining in time mode) is missing or unconfirmed,
        return False — NEVER assume Low Power Mode on absent signal.
        """
        if self.is_lid_closed():
            return False
        if self.get_power_source() != "battery":
            return False

        if validated_lvl is None:
            raw_lvl = self.get_battery_level()
            lvl = self._validate_battery_reading(raw_lvl)
        else:
            lvl = validated_lvl

        if lvl is None:
            return False

        if self.threshold_mode == "percentage":
            return lvl <= self.threshold

        rem = self.get_time_remaining_minutes()
        if rem is None:
            return False
        # Sanity check: 0 mins remaining while battery > 10% is a transient sensor glitch
        if rem <= 0 and lvl > 10:
            return False

        return rem <= self.time_threshold_minutes

    def check_battery_on_launch(self) -> None:
        """On launch, immediately release any orphaned sticky LPM flag if on AC
        (and restore pending brightness), but NEVER bypass the confirmation
        timer to force LPM on without consecutive validated readings."""
        source = self.get_power_source()
        if source is None:
            return
        self._last_power_source = source
        if source == "ac":
            lvl = self.get_battery_level()
            if lvl is not None and lvl > 0:
                self.last_battery_level = lvl
            self.disarm_battery_lpm()
            if self._pre_lpm_brightness:
                if not self.restore_brightness_on_ac:
                    self._clear_pre_lpm_brightness()
                elif not self.is_lid_closed():
                    self.restore_pre_lpm_brightness()
            self.update_icon()

    def check_battery(self, _) -> None:
        # Master switch OFF: never turn LPM on through any path; only hand
        # back a flag this app armed earlier (no-op otherwise).
        if not self.automation_enabled:
            self.trigger_start_time = None
            self.notification_shown = False
            self.disarm_battery_lpm()
            self._window_lpm_forced = False
            self._schedule_lpm_forced = False
            if self._pre_lpm_brightness and self.get_power_source() == "ac":
                if not self.restore_brightness_on_ac:
                    self._clear_pre_lpm_brightness()
                elif not self.is_lid_closed():
                    self.restore_pre_lpm_brightness()
            self.update_icon()
            return

        source = self.get_power_source()
        # Missing power-source signal: NEVER assume battery or Low Power Mode.
        if source is None:
            self.trigger_start_time = None
            return

        raw_lvl = self.get_battery_level()

        # AUTHORITATIVE lid guard: while the lid is closed (or clamshell signal
        # is absent) we NEVER turn Low Power Mode on, through any path.
        lid_closed = self.is_lid_closed()

        # On AC there is nothing to conserve, and the sticky battery-power LPM
        # flag WE armed must not be left armed — otherwise macOS switches Low
        # Power Mode on by itself the moment the charger comes out. Disarm our
        # flag (never the user's own "Only on Battery" choice), keep the cached
        # battery level fresh while charging, and restore pre-LPM brightness.
        if source == "ac":
            self._last_power_source = "ac"
            self.trigger_start_time = None
            self.notification_shown = False
            self._user_declined_lpm = False
            self._pending_drop_reading = None
            if raw_lvl is not None and raw_lvl > 0:
                self.last_battery_level = raw_lvl
            self.disarm_battery_lpm()
            self._window_lpm_forced = False
            self._schedule_lpm_forced = False
            if self._pre_lpm_brightness:
                if not self.restore_brightness_on_ac:
                    self._clear_pre_lpm_brightness()
                elif not lid_closed:
                    self.restore_pre_lpm_brightness()
            elif not lid_closed and self.get_power_mode() == 0:
                self._sample_non_lpm_brightness()
            self.update_icon()
            return

        # Confirmed on battery power. Detect fresh AC -> Battery unplug transition
        # so transient unplug readings never trigger LPM without confirmation.
        just_unplugged = self._last_power_source == "ac"
        self._last_power_source = "battery"
        if just_unplugged:
            self.trigger_start_time = None
            self.notification_shown = False
            self._pending_drop_reading = None

        # Read active power mode explicitly; None means signal is unavailable
        # (never treat None as 0 or 1).
        curr_power_mode = self.get_power_mode()

        # Track pre-LPM brightness while on battery so both app-initiated and
        # externally-initiated Low Power Mode restore cleanly when plugged in.
        if curr_power_mode == 0 and not lid_closed and not self._pre_lpm_brightness:
            self._sample_non_lpm_brightness()
        elif curr_power_mode == 1 and not self._pre_lpm_brightness and self.restore_brightness_on_ac:
            if self._last_non_lpm_brightness:
                self._save_pre_lpm_brightness(self._last_non_lpm_brightness)

        # The user (or anything else) switched off the LPM we armed: our arm is
        # gone. Forget it and don't re-arm until the charger goes back in.
        if self._app_forced_lpm and self.get_battery_lpm_setting() == 0:
            self._set_armed_marker(False)
            self._window_lpm_forced = False
            self._schedule_lpm_forced = False
            self._user_declined_lpm = True

        # Validate fresh battery reading (returns None on missing/glitchy signal).
        lvl = self._validate_battery_reading(raw_lvl)

        if lvl is not None:
            self.record_battery_data()
        self.update_icon()

        # If we just transitioned from AC -> Battery, allow one clean cycle for
        # macOS battery/estimate telemetry to settle before considering activation.
        # Still disarm any sticky app-forced LPM if battery was charged above threshold!
        in_window = bool(self.windows_enabled and self.windows and self._in_scheduled_window())
        if (
            self._app_forced_lpm
            and not in_window
            and not self.schedule_enabled
            and self.threshold_mode == "percentage"
            and lvl is not None
            and lvl > self.threshold
        ):
            # Battery was charged above threshold (e.g. while asleep on AC and
            # unplugged before a timer tick ran): release our sticky LPM flag!
            self.disarm_battery_lpm()
            self._window_lpm_forced = False
            self._schedule_lpm_forced = False
            self.update_icon()
            curr_power_mode = self.get_power_mode()

        if just_unplugged:
            return

        # Recurring scheduled windows take top priority: while inside a window
        # force LPM on; on leaving, release only the LPM we forced, then fall
        # through to the rest of the automation.
        if self.windows_enabled and self.windows:
            if in_window:
                if not lid_closed and not self._user_declined_lpm and curr_power_mode == 0 and self.arm_lpm():
                    self._window_lpm_forced = True
                    rumps.notification(title="LowPower Automator Pro", message="Low Power Mode ON (scheduled window)")
                self.update_icon()
                return
            if self._window_lpm_forced:
                if curr_power_mode == 1:
                    self.disarm_battery_lpm()
                    rumps.notification(title="LowPower Automator Pro", message="Scheduled window ended — Low Power Mode released")
                self._window_lpm_forced = False
                self.update_icon()

        # "Last Until" scheduling takes priority: smartly engage LPM only when
        # the battery is projected to run out before the target time. Once we
        # pass the target, release the LPM we forced (don't fight the user).
        if self.schedule_enabled:
            mins_left = self._minutes_until_target()
            if mins_left is not None and mins_left <= 0:
                # Target reached: release any LPM we forced.
                if self._schedule_lpm_forced and curr_power_mode == 1:
                    self.disarm_battery_lpm()
                    rumps.notification(title="LowPower Automator Pro", message=f"Made it to {self._fmt_target()} — Low Power Mode released")
                self._schedule_lpm_forced = False
                return
            if self.schedule_needs_lpm() and not lid_closed and not self._user_declined_lpm:
                if curr_power_mode == 0 and self.arm_lpm():
                    self._schedule_lpm_forced = True
                    rumps.notification(title="LowPower Automator Pro", message=f"Low Power Mode ON to last until {self._fmt_target()}")
            return

        if self.smart_auto_enabled and self.threshold_mode == "percentage":
            smart = self.get_smart_threshold_recommendation()
            if smart and smart != self.threshold:
                self.threshold = smart
                self.save_config()
                self.update_threshold_menu_title()
                self.build_threshold_submenu()

        # Activation Logic with 5s confirmation timer (requires confirmed
        # battery power, open lid, valid fresh reading, and power_mode == 0).
        if (
            not lid_closed
            and not self._user_declined_lpm
            and curr_power_mode == 0
            and lvl is not None
            and self.should_trigger_threshold(validated_lvl=lvl)
        ):
            if self.trigger_start_time is None:
                self.trigger_start_time = time.time()

            if time.time() - self.trigger_start_time >= 5:
                if self.arm_lpm():
                    if not self.notification_shown:
                        rumps.notification(title="LowPower Automator Pro", message="Low Power Mode enabled automatically (Confirmed)")
                        self.notification_shown = True
        else:
            self.trigger_start_time = None
            self.notification_shown = False
            # No release here on battery: LPM stretches the time-remaining
            # estimate (or blanks it), which made the old release flap LPM
            # on/off every couple of minutes. What we armed is held until AC,
            # Automation OFF, or quit — all of which release it.

    def show_launch_notification(self, timer) -> None:
        timer.stop()
        rumps.notification(title="LowPower Automator Pro", message="App is active in menu bar")

    def update_icon(self) -> None:
        icons_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "icons")
        if (self.schedule_enabled and self._schedule_lpm_forced) or \
           (self.windows_enabled and self._window_lpm_forced):
            icon_file = "lpa_lpm_scheduled.png"
        elif self.get_power_mode() == 1:
            icon_file = "lpa_lpm.png"
        else:
            icon_file = "lpa_ac.png"
        icon_path = os.path.join(icons_dir, icon_file)
        if os.path.exists(icon_path):
            self.icon = icon_path
            self.title = ""
        else:
            self.icon = None
            self.title = "LPA"

    def build_threshold_submenu(self):
        if self.threshold_menu._menu is not None:
            self.threshold_menu.clear()
        if self.threshold_mode == "percentage":
            for p in range(10, 100, 10):
                self.threshold_menu.add(rumps.MenuItem(f"{'✓ ' if p==self.threshold else ''}{p}%", callback=self.change_threshold))
        else:
            for m in [30, 60, 90, 120, 180, 240]:
                self.threshold_menu.add(rumps.MenuItem(f"{'✓ ' if m==self.time_threshold_minutes else ''}{m} mins", callback=self.change_time_threshold))

    def change_threshold(self, sender):
        self.threshold = int(sender.title.replace('✓','').replace('%','').strip())
        self.save_config()
        self.update_threshold_menu_title()
        self.build_threshold_submenu()

    def change_time_threshold(self, sender):
        self.time_threshold_minutes = int(sender.title.replace('✓','').replace('mins','').strip())
        self.save_config()
        self.update_threshold_menu_title()
        self.build_threshold_submenu()

    def show_battery_info(self, _):
        lvl = self.get_battery_level()
        msg = f"Level: {lvl}%\nSource: {'Battery' if self.is_on_battery() else 'AC'}\nThreshold: {self.threshold}%"
        if self._pre_lpm_brightness:
            first = next(iter(self._pre_lpm_brightness.values()), None)
            if first and "brightness" in first:
                msg += f"\nPre-LPM Brightness: {round(first['brightness'] * 100)}% (restores on plug-in)"
        rumps.alert(title="Battery Info", message=msg)

    def show_power_mode(self, _):
        m = self.get_power_mode()
        if m == 1:
            title = "Low Power Mode"
        elif m == 0:
            title = "Normal Mode"
        else:
            title = "Power Mode Unknown (No Signal)"
        rumps.alert(title=title)

    def show_battery_analytics(self, _):
        rumps.alert(title="Analytics", message="Data collection in progress...")

    def show_about(self, _):
        icon = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lowpower_automator_icon.icns")
        rumps.alert(
            title="LowPower Automator Pro",
            message="v2.1.0 Pro\nAll rights reserved. Copyright (c) 2026 Bates LLC / Daniel Bates\nbatesai.org | help@batesai.org",
            icon_path=icon if os.path.exists(icon) else None,
        )

    def show_first_launch_setup(self, timer):
        timer.stop()
        self.setup_complete = True
        self.save_config()

if __name__ == "__main__":
    app = LowPowerAutomator()
    app.run()
