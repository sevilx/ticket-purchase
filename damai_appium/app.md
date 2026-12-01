# Mobile Engine Architecture (`damai_appium` v3 Turbo Engine)

## Overview

`damai_appium` is a pure-Python **`uiautomator2` + `adbutils`** mobile automation engine designed exclusively for the Damai Android app (`cn.damai`).

## Module Breakdown

- `damai_appium/clock.py`: Keep-Alive HTTP clock synchronization against `mtop.damai.cn` with Min-RTT filtering, pre-drop re-sync, and monotonic `perf_counter()` spin-wait.
- `damai_appium/alert.py`: Non-blocking daemon-thread audible alerts for payment (`play_payment_alert`), slider/login verification (`play_captcha_alert`), and online seat selection (`play_seat_alert`).
- `damai_appium/matcher.py`: Fast hierarchy XML parser (`compressed=True, pretty=False`), `com.android.systemui` notification filtering, subtree text aggregation (detecting nested out-of-stock tags), digit-boundary price matching, live bottom unit price extraction (`cn.damai:id/tv_price`), and page state classification.
- `damai_appium/vision.py`: Offline cropped PP-OCR via `rapidocr-onnxruntime` to recognize hidden-text multi-session dates and zone-differentiated price tiers (with automatic fallback when OCR is unavailable).
- `damai_appium/device.py`: Bundled ADB discovery, single-USB priority when wireless ADB coexists, Android 17 `driver.info` avoidance, XML-based foreground verification, and `UiAutomation` conflict diagnostics.
- `damai_appium/bot.py`: `DamaiU2Bot` orchestrator featuring hot-coordinate pre-locking, event-driven polling, `tv_price` probing and verification, congestion dialog breakout, seat-map handoff, and `--watch` restock monitoring.
- `damai_appium/inspector.py` & `cli.py`: Exposes `damai-check`, `damai-clock`, `damai-inspect`, and `damai-buy` with clean `Ctrl+C` handling and CLI target overrides (`--artist`, `--auto-search`, `--city`, `--date`, `--price`, `--users`).

## Common CLI Flags

```bash
uv run damai-clock --samples 6
uv run damai-check
uv run damai-inspect --save-xml page.xml
uv run damai-buy --artist "<ARTIST>" --auto-search --city "<CITY>" --date "2026-12-31" --price "680" --users "Attendee1" --dry-run
uv run damai-buy --start-time "2026-12-01 12:00:00" --lead-ms 80
uv run damai-buy --watch --watch-interval 2.0 --watch-minutes 30
```
