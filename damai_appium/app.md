# Mobile Engine Architecture (`damai_appium` v3 Turbo Engine)

## Overview

`damai_appium` is a pure-Python **`uiautomator2` + `adbutils`** mobile automation engine designed exclusively for the Damai Android app (`cn.damai`).

## Module Breakdown

- `damai_appium/assist.py`: Zero-ADB-injection read-only pre-flight audit (`damai-assist`), verifying phone-to-MTOP drift (`<=30 ms` target), proxy/VPN XQUIC risks, UI focus/accessibility conflicts, single-tier pricing warnings, and live page state without sending any touch/key events.
- `damai_appium/clock.py`: Keep-Alive HTTP clock synchronization against `mtop.damai.cn` with Min-RTT filtering, pre-drop re-sync, `5s / 2s` keepalive prewarm hooks, and millisecond `-300ms` pre-trigger spin-wait.
- `damai_appium/activity_watcher.py`: Daemon-threaded zero-polling `adb logcat` (`-b events -b system`) listener compatible with Android 17 (`wm_create_activity`, `wm_on_resume_called`, `wm_activity_launch_time`) and legacy AOSP (`START`, `Displayed`), waking hot transitions and Alipay handoffs instantly with clean Windows process termination.
- `damai_appium/calibration.py`: Persistent offline pre-calibration store with `viewport` resolution binding (`damai_appium/.damai_calibration.json`, git-ignored, zero attendee PII) saving show/session/tier/`plus_xy`/button coordinates for `0 ms` OCR at drop time (`damai-calibrate`).
- `damai_appium/alert.py`: Non-blocking daemon-thread audible alerts for payment (`play_payment_alert`), slider/login verification (`play_captcha_alert`), online seat selection (`play_seat_alert`), and official waitlist detection (`play_waitlist_alert`).
- `damai_appium/matcher.py`: Fast hierarchy XML parser (`compressed=True, pretty=False`), `com.android.systemui` notification filtering, status-bar-aware viewport inference (`get_viewport_size`) with half-screen slide-in tap targeting (`get_visible_tap_point`), `DMThemeDialogV2` loading detection (`is_congestion_dialog_loading`), official waitlist detection (`is_sku_waitlist_available`), reserve-mode vs whitelist unlock detection (`is_sku_in_reserve_mode`, `is_sku_unlocked_for_purchase`), smart ticket quantity reader (`get_selected_ticket_count`), top-offset safe session indexing, show-title matching (`tv_title` & `info_v2_title_tv1`), subtree text aggregation, digit-boundary price matching, live bottom unit price extraction (`cn.damai:id/tv_price`), cross-app cashier detection (`AlipayGphone` / `com.tencent.mm`) with checkout mutual-exclusion guard, row-level attendee `CheckBox` state reader (`find_attendee_checkbox_state`), and `F-10012` / notice/hard-stop markers.
- `damai_appium/vision.py`: Warmed-up offline cropped PP-OCR (`RapidOCR(use_cls=False)`) with fast single-cell `rec-only` + `det+rec` fallback to recognize hidden-text multi-session dates and zone-differentiated price tiers.
- `damai_appium/device.py`: Bundled ADB discovery, single-USB priority when wireless ADB coexists, pre-warmed persistent ADB shell tapper (`AdbFastTapper`) probing JVM-free `cmd input tap` / `keyevent` / `keepalive`, `probe_device_timing()` for ADB one-way latency & `$EPOCHREALTIME` phone-clock drift measurement, transient connection-drop 1-time auto-reconnect, zeroed UiAutomator action/idle timeouts, Android 17 `driver.info` avoidance, XML-based foreground verification, and `UiAutomation` conflict diagnostics.
- `damai_appium/bot.py`: `DamaiU2Bot` orchestrator featuring dual ultra-fast routes (standard zero-readback pipeline + `--blind-turbo` smart-quantity multi-ticket atomic `[tier -> +×N -> confirm]` combo taps & strategy preset fast-pass), optional `--sku-standby` (off by default) pre-drop `-300ms` Android Recents `onPause()->onResume()` hot refresh with automatic fallback to the detail page (`--standby-fallback-ms`), `logcat` zero-polling wakeups + 1-frame XML safety verification on hot transitions, auto-tuned `lead_time_ms` with slow-phone countdown compensation and `>80 ms` drift warnings, `DMThemeDialogV2` loading protection and suspected `420` `ApiLockHelper` cooldown escalation, official waitlist alert hints, auto scroll-to-top recovery for off-screen dates in 4–6+ session tours, first-frame order submit under `--blind-turbo --preset-users`, row `CheckBox` anti-uncheck attendee selection, zero-sleep live polling, `0.18s` in-place fold-scroll recovery, smart `350–500 ms` Toast rate-limit retry with sold-out/error hard stops, Alipay cash-register instant stop, three-phase smart `--watch` restock monitoring (`--fixed-watch` to disable), and root-cause failure diagnostics.
- `damai_appium/inspector.py` & `cli.py`: Exposes `damai-assist`, `damai-check`, `damai-clock`, `damai-inspect`, `damai-calibrate`, and `damai-buy` with clean `Ctrl+C` handling and CLI overrides (`--artist`, `--auto-search`, `--city`, `--date`, `--date-index`, `--price`, `--price-index`, `--users`, `--blind-turbo`, `--preset-users`, `--sku-standby`, `--standby-fallback-ms`, `--strict-price`, `--tap-ms`, `--fixed-watch`, `--calibration-file`).

## Common CLI Flags

```bash
uv run damai-assist
uv run damai-clock --samples 6
uv run damai-check
uv run damai-inspect --save-xml page.xml
uv run damai-calibrate --artist "<ARTIST>" --city "<CITY>" --date "2026-12-31" --price "内场980元"
uv run damai-buy --artist "<ARTIST>" --city "<CITY>" --date "2026-12-31" --price "内场980元" --users "Attendee1" --blind-turbo --preset-users --dry-run
uv run damai-buy --start-time "2026-12-01 12:00:00" --lead-ms 80 --blind-turbo --preset-users
uv run damai-buy --artist "<ARTIST>" --city "<CITY>" --date "2026-12-31" --price "看台680元" --users "Attendee1,Attendee2,Attendee3" --sku-standby --standby-fallback-ms 600 --blind-turbo --preset-users --start-time "2026-12-01 12:00:00" --lead-ms 80
uv run damai-buy --watch --watch-interval 2.0 --watch-minutes 30
```
