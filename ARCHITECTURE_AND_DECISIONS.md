# LowPower Automator — Architecture & Decision Log

> All rights reserved. Copyright (c) 2026 Bates LLC / Daniel Bates  
> Licensed under the PolyForm Noncommercial License 1.0.0 — [batesai.org](https://batesai.org) | `help@batesai.org`

This document records the architecture, fail-safe signal invariants, brightness restoration design, and future extension pathways so any remote or subsequent AI assistant (including Muse-coordinated workflows) can continue development cleanly without losing context.

---

## 1. Runtime & Source Locations

| Component | Path | Notes |
| :--- | :--- | :--- |
| **Canonical Source** | `Google Drive/My Drive/Code/Tools/LowPower_Automator/lowpower_automator.py` | Source of truth; must stay synced with `/Applications` bundle and GitHub. |
| **Installed macOS Bundle** | `/Applications/Lowpower Automator.app/Contents/Resources/lowpower_automator.py` | Launched via `Contents/MacOS/LowPower Automator` using the BatesAI Python runtime. |
| **GitHub Repository** | `https://github.com/danielalanbates/lowpowerautomator` | Public source and release tracking (no personal data or credentials). |
| **User Config (Local Only)** | `~/.lowpower_automator_config.json` | Persists thresholds, schedules, automation switch, and `restore_brightness_on_ac`. |
| **Sticky Arm Marker (Local Only)** | `~/.lowpower_automator_armed` | Present only while **this app** armed `pmset -b lowpowermode 1`. |
| **Pre-LPM Brightness State (Local Only)** | `~/.lowpower_automator_pre_lpm_brightness.json` | Persists pre-LPM display brightness snapshot across crashes/sleep until restored on AC. |

---

## 2. Core Fail-Safe Signal Invariants ("Absence of Signal Must Never Assume Low Power Mode")

Every sensor/system query is strictly fail-safe. Missing, timed-out, or transient readings **never** authorize enabling Low Power Mode:

| Signal | Method | Missing / Glitch Return | Behavior When Absent |
| :--- | :--- | :--- | :--- |
| **Power Source** | `get_power_source()` | `None` | `check_battery()` resets `trigger_start_time` and exits early without assuming battery or AC. |
| **Active Power Mode** | `get_power_mode()` | `None` | Activation guards require explicit `curr_power_mode == 0` (never `!= 1`). Icon defaults to normal when `None`. |
| **Battery Percentage** | `get_battery_level()` + `_validate_battery_reading()` | `None` | Never falls back to stale cached `last_battery_level` to trigger LPM. `last_battery_level` is continuously updated while on AC. Sudden `>20%` drops or `0%` glitches require 2 consecutive consistent readings (`+/-5%`) before acceptance. |
| **Time Remaining** | `get_time_remaining_minutes()` | `None` | In Time Remaining mode and "Last Until" mode (`schedule_needs_lpm()`), `None` (common during macOS `(no estimate)` after unplugging) returns `False` instead of falling back to a percentage guess. |
| **Clamshell / Lid State** | `is_lid_closed()` | `True` (fail-closed) | Any `ioreg` error or missing key assumes lid closed so LPM cannot activate. |
| **AC -> Battery Unplug Transition** | `check_battery()` (`just_unplugged`) | Grace cycle | Resets `trigger_start_time = None` on the unplug transition tick so transient readings cannot immediately arm LPM. |
| **Sticky `pmset -b` Flag Cleanup** | `disarm_battery_lpm()` + `NSWorkspace` observers | Retry on `None` | Disarmed immediately on AC (in `check_battery()`, `check_battery_on_launch()`, and `NSWorkspaceWillSleepNotification` / `NSWorkspaceDidWakeNotification`), on `Automation: OFF`, on exit/SIGTERM, and on battery if `self._app_forced_lpm` is true while battery % was charged above `threshold` during sleep. |

---

## 3. Display Brightness Save & Restore Pipeline

- **API Choice**: Uses macOS `DisplayServices.framework` (`DisplayServicesGetBrightness`, `DisplayServicesSetBrightness`, `DisplayServicesCanChangeBrightness`) + `CoreGraphics.framework` (`CGGetOnlineDisplayList`, `CGDisplayIsBuiltin`, `CGDisplayIsAsleep`) via `ctypes` inside `DisplayBrightnessController`.
  - *Why not Homebrew `brightness` (`IODisplaySetFloatParameter`)?* On Apple Silicon (M1+), `IODisplayGetFloatParameter` fails with `kIOReturnUnsupported` (`-536870201`). `DisplayServices.framework` works natively on both Apple Silicon and Intel with zero external dependencies.
- **Capture**: `arm_lpm()` captures brightness **before** executing `pmset -b lowpowermode 1`, persisting only after `set_power_mode(1)` succeeds. Externally initiated LPM captures `_last_non_lpm_brightness` sampled prior to LPM activation. Original pre-LPM snapshots are never overwritten on re-arm.
- **Restore on Plug-In**: Runs **after** `disarm_battery_lpm()` on AC power. Defers if lid is closed or display is asleep (`CGDisplayIsAsleep`). Schedules a single one-shot 1.5s verification timer (`_schedule_brightness_verify`) to re-apply if macOS's AC-transition animation overwrites brightness.

---

## 4. Alternate Pathways & Future Roadmap (Muse / Remote AI Continuity)

1. **Event-Driven Power Source Notifications (`IOPSNotificationCreateRunLoopSource`)**: Currently AC/battery transitions are caught within <=5s by `rumps.Timer` plus immediate `NSWorkspace` sleep/wake hooks. Replacing or augmenting the 5s poll with IOKit's `IOPSNotificationCreateRunLoopSource` on the Cocoa run loop would yield sub-second plug/unplug disarm & brightness restore with lower CPU wakeups.
2. **Swift Native Migration**: `Swift_Low_Battery*` subdirectories contain earlier Swift prototypes. If migrating to a signed native SwiftUI menu bar app (for Mac App Store or lower memory footprint), preserve all signal invariants from Section 2 and use `IOKit.ps` + `DisplayServices` bridging.
3. **Muse Integration Hooks**: Expose read-only status (power source, battery %, LPM armed owner, pending brightness restore) via a lightweight local JSON status file or Unix socket (gitignored) so Muse agents can inspect power state remotely without polling `pmset`.
4. **Testing**: Always run both suites before syncing `/Applications/Lowpower Automator.app`:
   ```bash
   python3 -m unittest test_brightness_restore.py test_unplug_and_signal_safety.py -v
   ```
