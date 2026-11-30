# Damai Ticket Automation (Android `uiautomator2` Turbo Engine & PC Web)

A modernized, cross-platform ticket-purchasing assistant for Damai (`cn.damai`), featuring a pure-Python **`uiautomator2` Turbo Engine** for real Android devices alongside the legacy Selenium Web module.

> **Safety & Compliance Notice**
> - **No Anti-Bot / CAPTCHA Bypass**: When login, slider verification, or online seat selection appears, the bot alerts you with sound cues and pauses/monitors until you complete the step manually on your phone.
> - **No Auto-Payment**: As soon as the order is locked and enters the payment/checkout screen, the bot alerts you and stops immediately without closing the Damai app.
> - **Zero System Settings Tampering**: Unlike legacy Appium scripts, this engine never switches your keyboard/IME, never disables Android window animations, and never force-kills the Damai app.

---

## Key Highlights

1. **Zero Appium / Zero Node.js Setup**: Powered by pure Python `uiautomator2` + `adbutils` (with bundled `adb` binary) managed through `uv`. Works identically on **Windows, macOS, and Linux**.
2. **Damai Official MTOP Millisecond Clock Sync (`damai-clock`)**:
   - Measures clock offset against `https://mtop.damai.cn/gw/mtop.common.getTimestamp/` using Keep-Alive HTTP sessions and Min-RTT filtering.
   - Automatically re-syncs ~15 seconds before drop time and spins tightly on `time.perf_counter()` during the final 60 ms to fire at `target_time - lead_time_ms`.
3. **Hot-Coordinate Pre-Lock & Event-Driven Loop**:
   - Pre-locks the purchase button coordinates before a scheduled drop so the first tap fires with zero `dump_hierarchy` delay.
   - Uses compressed hierarchy dumps (`compressed=True, pretty=False`, ~55 ms) and short 20 ms event-driven polling instead of fixed sleeps.
4. **Adaptive Hidden-Text Price Probing & Misbuy Guard**:
   - Modern Damai mobile builds hide accessibility text on session/tier cards while keeping nested out-of-stock tags and live bottom unit prices (`cn.damai:id/tv_price`).
   - Automatically skips out-of-stock cards, probes available tiers via live `tv_price`, remembers the resolved index across retries, and aborts if an explicit `price_index` mismatches your target price.
5. **Congestion Dialog Breakout**:
   - Automatically dismisses high-traffic `"crowded / try again"` dialogs during checkout and immediately retries submission within `congestion_retry_seconds`.
6. **Online Seat Selection Handoff**:
   - Detects seat-map screens, sounds an alert, and automatically resumes attendee selection and order submission as soon as you finish picking seats and confirm.
7. **Restock Watch Mode (`--watch`)**:
   - Continuously refreshes SKU availability with jittered intervals (`0.75x–1.25x`) and instantly grabs tickets the moment dropped/cancelled inventory returns.

---

## Cross-Platform Installation (`uv`)

### 1. Install `uv` (if not already installed)
- **Windows (PowerShell)**:
  ```powershell
  powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
  ```
- **macOS / Linux**:
  ```bash
  curl -LsSf https://astral.sh/uv/install.sh | sh
  ```

### 2. Clone and Sync Dependencies
```bash
git clone https://github.com/sevilx/ticket-purchase.git
cd ticket-purchase
uv sync
```

### 3. Prepare Your Android Device
1. Enable **Developer Options** -> **USB Debugging** on your Android phone (on Xiaomi/OPPO/OnePlus devices, also enable **USB Debugging (Security Settings)** to allow simulated taps).
2. Connect via USB and accept the **"Always allow from this computer"** prompt.
3. Log in to the **Damai** app beforehand and pre-register your real-name attendees.
4. If your phone runs tools that hold the single Android `UiAutomation` accessibility slot (e.g., **GKD** `li.songe.gkd` in ADB/Shizuku privileged mode), temporarily pause them while running the bot.

---

## CLI Commands

```bash
# 1. Run full environment diagnostics (Python, bundled ADB, config, USB device, Damai app, MTOP clock)
uv run damai-check

# 2. Measure clock offset and recommended lead_time_ms against Damai MTOP servers
uv run damai-clock

# 3. Read-only hierarchy inspector (identify page state, date/price indices, and sold-out tags)
uv run damai-inspect

# 4. Dry-run (stops cleanly before clicking Submit Order)
uv run damai-buy --dry-run

# 5. Scheduled drop run (auto-syncs MTOP clock and fires early by lead_time_ms)
uv run damai-buy --start-time "2026-12-01 12:00:00" --lead-ms 80

# 6. Restock watch mode (press Ctrl+C anytime to exit cleanly)
uv run damai-buy --watch --watch-interval 2.0 --watch-minutes 30
```

All CLI commands handle `Ctrl+C` (`KeyboardInterrupt`) gracefully and exit with code `130` without touching phone settings or closing Damai.

---

## Configuration (`damai_appium/config.jsonc`)

```jsonc
{
  "device_serial": null,
  "package_name": "cn.damai",
  "keyword": "",
  "city": "Shenzhen",
  "date": "2026-12-31",
  "date_index": null,
  "price": "680",
  "price_index": null,
  "users": ["Attendee1"],
  "ticket_count": null,
  "if_commit_order": true,
  "auto_navigate_from_home": false,
  "start_time": null,
  "sync_server_time": true,
  "lead_time_ms": 80,
  "turbo_mode": true,
  "congestion_retry_seconds": 20.0,
  "humanize_tap": true,
  "sound_alert": true,
  "watch_mode": false,
  "watch_interval_sec": 2.0,
  "watch_max_minutes": 30.0
}
```

### Key Options
- `device_serial`: Target Android serial (leave `null` when only one authorized device is connected).
- `date` / `date_index`: Matches multiple date formats (`YYYY-MM-DD`, `YYYY.MM.DD`, `MM.DD`, etc.); when hidden by Damai, single-show events auto-select `index=0`, and multi-show events can use `date_index`.
- `price` / `price_index`: Enforces digit-boundary matching (so `680` never matches `1680`) and verifies against `cn.damai:id/tv_price`.
- `if_commit_order`: `true` submits the order and stops at the payment/pending-payment screen; `false` stops on the order confirmation screen.
- `start_time` / `sync_server_time` / `lead_time_ms`: Scheduled drop execution with MTOP millisecond synchronization.
- `watch_mode` / `watch_interval_sec` / `watch_max_minutes`: Continuous restock monitoring (`0` minutes = unlimited until stopped or purchased).

---

## Project Structure

```text
ticket-purchase/
├── damai_appium/              # Primary Android uiautomator2 Turbo Engine
│   ├── clock.py               # Damai MTOP millisecond clock sync & precision wait
│   ├── alert.py               # Non-blocking sound alerts (payment, captcha, seat map)
│   ├── matcher.py             # Compressed XML parser, subtree tags & page state machine
│   ├── device.py              # ADB discovery, Android 17 compatibility & foreground guard
│   ├── bot.py                 # Turbo purchase, congestion breakout, seat handoff & watch mode
│   ├── inspector.py           # Environment diagnostics & read-only hierarchy inspector
│   ├── cli.py                 # Entrypoints: damai-check, damai-clock, damai-inspect, damai-buy
│   └── config.jsonc           # JSONC configuration file
├── damai/                     # Legacy PC Web automation (Selenium)
├── tests/                     # Unit and setup validation test suite
├── QUICK_START.md             # 3-step quick start guide
└── pyproject.toml             # PEP 621 & uv project metadata
```

---

## Troubleshooting

- **`UiAutomationService already registered`**: Another service on the phone (such as GKD `li.songe.gkd` in privileged mode) holds the single `UiAutomation` slot. Temporarily pause it and re-run `uv run damai-inspect`.
- **Android 17 (`API 37`) Notes**: `uiautomator2`'s `device.info` RPC throws `ApplicationSharedMemory not initialized` on Android 17, and `app_current()` may lag behind the active window. This engine avoids `driver.info` completely and verifies the foreground app directly from the hierarchy XML.
- **Testing**: Run the unit test suite with:
  ```bash
  uv run pytest tests/unit/test_damai_u2.py tests/unit/test_check_environment_windows.py tests/test_setup_validation.py --no-cov -o "addopts="
  ```
