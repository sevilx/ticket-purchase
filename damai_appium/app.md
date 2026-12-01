# Mobile Engine Architecture (`damai_appium` v3 Turbo Engine)

## Overview

`damai_appium` is a pure-Python **`uiautomator2` + `adbutils`** mobile automation engine designed exclusively for the Damai Android app (`cn.damai`).

## Module Breakdown

- `damai_appium/clock.py`: Keep-Alive HTTP clock synchronization against `mtop.damai.cn` with Min-RTT filtering, pre-drop re-sync, and monotonic `perf_counter()` spin-wait.
- `damai_appium/calibration.py`: Persistent offline pre-calibration store (`damai_appium/.damai_calibration.json`, git-ignored, zero attendee PII) saving show/session/tier indices and hot coordinates for `0 ms` OCR at drop time (`damai-calibrate`).
- `damai_appium/alert.py`: Non-blocking daemon-thread audible alerts for payment (`play_payment_alert`), slider/login verification (`play_captcha_alert`), and online seat selection (`play_seat_alert`).
- `damai_appium/matcher.py`: Fast hierarchy XML parser (`compressed=True, pretty=False`), `com.android.systemui` notification filtering, status-bar-aware viewport inference (`get_viewport_size`) with half-screen slide-in tap targeting (`get_visible_tap_point`), subtree text aggregation (detecting nested out-of-stock tags), digit-boundary price matching, live bottom unit price extraction (`cn.damai:id/tv_price`), and page state classification.
- `damai_appium/vision.py`: Warmed-up offline cropped PP-OCR (`RapidOCR(use_cls=False)`) with fast single-cell `rec-only` + `det+rec` fallback to recognize hidden-text multi-session dates and zone-differentiated price tiers.
- `damai_appium/device.py`: Bundled ADB discovery, single-USB priority when wireless ADB coexists, pre-warmed persistent ADB shell tapper (`AdbFastTapper`) probing JVM-free `cmd input tap` (`~25 ms` dispatch, auto-falling back to `input tap`), zeroed UiAutomator action/idle timeouts, Android 17 `driver.info` avoidance, XML-based foreground verification, and `UiAutomation` conflict diagnostics.
- `damai_appium/bot.py`: `DamaiU2Bot` orchestrator featuring dual ultra-fast routes (standard zero-readback pipeline + `--blind-turbo` atomic `tier -> confirm` combo taps), `--preset-users` direct checkout, zero-sleep live polling, `0.18s` in-place fold-scroll recovery, granular SKU latency breakdown (`wait_sku_ms + perform_to_price_ms + price_to_confirm_ms`), home-page misclick protection, congestion dialog breakout, seat-map handoff, and `--watch` restock monitoring.
- `damai_appium/inspector.py` & `cli.py`: Exposes `damai-check`, `damai-clock`, `damai-inspect`, `damai-calibrate`, and `damai-buy` with clean `Ctrl+C` handling and CLI overrides (`--artist`, `--auto-search`, `--city`, `--date`, `--date-index`, `--price`, `--price-index`, `--users`, `--blind-turbo`, `--preset-users`, `--strict-price`, `--tap-ms`, `--calibration-file`).

## Common CLI Flags

```bash
uv run damai-clock --samples 6
uv run damai-check
uv run damai-inspect --save-xml page.xml
uv run damai-calibrate --artist "<ARTIST>" --city "<CITY>" --date "2026-12-31" --price "内场980元"
uv run damai-buy --artist "<ARTIST>" --city "<CITY>" --date "2026-12-31" --price "内场980元" --users "Attendee1" --blind-turbo --preset-users --dry-run
uv run damai-buy --start-time "2026-12-01 12:00:00" --lead-ms 80 --blind-turbo --preset-users
uv run damai-buy --watch --watch-interval 2.0 --watch-minutes 30
```
