# Mobile Engine Architecture (`damai_appium` v3 Turbo Engine)

## Overview

The mobile automation package has been redesigned from legacy Appium scripts (`damai_app.py`, `damai_app_v2.py`, retained only for historical reference) to a pure-Python **`uiautomator2` + `adbutils`** engine.

## Module Breakdown

- `damai_appium/clock.py`: Keep-Alive HTTP clock synchronization against `mtop.damai.cn` with Min-RTT filtering, pre-drop re-sync, and monotonic `perf_counter()` spin-wait.
- `damai_appium/alert.py`: Non-blocking daemon-thread audible alerts for checkout/payment (`play_payment_alert`), slider/login verification (`play_captcha_alert`), and online seat selection (`play_seat_alert`).
- `damai_appium/matcher.py`: Fast hierarchy XML parser (`compressed=True, pretty=False`), subtree text aggregation (detecting nested out-of-stock tags), digit-boundary price matching, bottom live price extraction (`cn.damai:id/tv_price`), and page state classification (`PAYMENT_PAGE`, `CAPTCHA_OR_VERIFY`, `CONGESTION_DIALOG`, `NOTICE_DIALOG`, `SEAT_SELECT_PAGE`, `HOME_OR_MINE_PAGE`, `ORDER_CONFIRM_PAGE`, `SKU_SELECT_PAGE`, `DETAIL_PAGE`).
- `damai_appium/device.py`: Bundled ADB discovery, Android 17 `driver.info` avoidance, XML-based foreground verification, and friendly `UiAutomation` conflict diagnostics.
- `damai_appium/bot.py`: `DamaiU2Bot` orchestrator featuring hot-coordinate pre-locking, event-driven polling, `tv_price` probing and verification, congestion dialog breakout, seat-map handoff, and `--watch` restock monitoring.
- `damai_appium/inspector.py` & `cli.py`: Exposes `damai-check`, `damai-clock`, `damai-inspect`, and `damai-buy` with clean `Ctrl+C` handling.

## Common CLI Flags

```bash
uv run damai-clock --samples 6
uv run damai-check
uv run damai-inspect --save-xml page.xml
uv run damai-buy --start-time "2026-12-01 12:00:00" --lead-ms 80
uv run damai-buy --watch --watch-interval 2.0 --watch-minutes 30
uv run damai-buy --no-sync --no-sound
```
