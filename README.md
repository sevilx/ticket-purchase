# Damai Mobile Ticket Assistant (`uiautomator2` Turbo Engine)

A pure-Python Android real-device ticket assistant for **Damai (`cn.damai`)**, built around `uiautomator2`, `adbutils`, and `uv`.

> **Safety & Compliance Notice**
> - **No Anti-Bot / CAPTCHA Bypass**: Slider verification, login prompts, and online seat maps trigger audible alerts and pause/monitor until you complete them manually on your phone.
> - **No Auto-Payment**: As soon as an order is locked onto the payment or pending-payment screen (`PageState.PAYMENT_PAGE`), the bot alerts you and stops without closing Damai.
> - **Zero System Settings Tampering**: Never switches your phone keyboard/IME, never disables Android window animations, and never force-kills the Damai app.

---

## Key Highlights

1. **Mobile-Only & Zero Appium**: Pure Python `uiautomator2` + bundled `adb` via `adbutils`. No Node.js, no Appium server, no emulator required. Cross-platform on **Windows, macOS, and Linux**.
2. **Damai Official MTOP Millisecond Clock Sync (`damai-clock`)**:
   - Measures clock offset against `https://mtop.damai.cn/gw/mtop.common.getTimestamp/` using Keep-Alive HTTP reuse and Min-RTT filtering.
   - Re-syncs ~15 seconds before drop time and spins tightly on `time.perf_counter()` during the final 60 ms to fire at `target_time - lead_time_ms`.
3. **Hot-Coordinate Pre-Lock & Event-Driven Execution**:
   - Pre-locks the purchase button coordinates before a scheduled drop for zero-`dump_hierarchy` first-tap latency.
   - Uses compressed XML hierarchy dumps (`compressed=True, pretty=False`) and 20 ms event-driven polling.
4. **Offline Cropped OCR + Live `tv_price` Guard (`rapidocr-onnxruntime`)**:
   - Modern Damai mobile builds hide accessibility text on session/tier cards while keeping nested out-of-stock tags and live bottom unit prices (`cn.damai:id/tv_price`).
   - Performs a single fast offline OCR pass on cropped session/tier regions to distinguish multiple hidden-text dates (e.g., `2026-12-31` vs `2027-01-01`) and same-price tiers across zones (e.g., Infield vs Stand `980`), verified by live `tv_price` and automatic fallback probing.
5. **Wrong-Show Guard & Auto-Search (`--artist` / `--auto-search`)**:
   - Verifies the live show title against your target artist/keyword before picking tickets to prevent buying the wrong show, or searches from the Damai home screen automatically when `--auto-search` is enabled.
6. **Congestion Dialog Breakout**:
   - Dismisses high-traffic `"crowded / try again"` dialogs during checkout and immediately retries submission within `congestion_retry_seconds`.
7. **Online Seat Selection Handoff**:
   - Alerts you when an online seat map appears and automatically resumes attendee selection and submission right after you confirm your seats.
8. **Restock Watch Mode (`--watch`)**:
   - Refreshes SKU availability with jittered intervals (`0.75x–1.25x`) and grabs dropped tickets as soon as stock returns.
9. **USB Auto-Priority & Status-Bar Isolation**:
   - Automatically prefers a single connected USB device even when wireless ADB debugging is also present, and ignores `com.android.systemui` status-bar notification text so alerts never hijack page state detection.

---

## Cross-Platform Installation (`uv`)

### 1. Install `uv`
- **Windows (PowerShell)**:
  ```powershell
  powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
  ```
- **macOS / Linux**:
  ```bash
  curl -LsSf https://astral.sh/uv/install.sh | sh
  ```

### 2. Clone & Sync
```bash
git clone https://github.com/sevilx/ticket-purchase.git
cd ticket-purchase
uv sync
```

### 3. Prepare Your Android Device
1. Enable **Developer Options** -> **USB Debugging** (and **USB Debugging (Security Settings)** on Xiaomi/OPPO/OnePlus ROMs).
2. Connect via USB and accept **"Always allow from this computer"**.
3. Sign in to **Damai** beforehand and pre-register your real-name attendee(s).
4. Temporarily pause any app holding the single Android `UiAutomation` slot (such as **GKD** `li.songe.gkd` in ADB/Shizuku privileged mode).

---

## CLI Reference

```bash
# 1. Full environment diagnostics (Python, bundled ADB, config, USB phone, Damai app, MTOP clock)
uv run damai-check

# 2. Measure clock offset & recommended lead_time_ms against Damai MTOP
uv run damai-clock

# 3. Read-only hierarchy inspector (page state, session/price indices, out-of-stock tags)
uv run damai-inspect

# 4. Dry-run (stops cleanly before Submit Order)
uv run damai-buy --dry-run

# 5. Direct CLI overrides (great for quick runs or AI agents)
uv run damai-buy --artist "<ARTIST>" --auto-search --city "<CITY>" --date "2026-12-31" --price "680" --users "Attendee1" --dry-run

# 6. Scheduled drop
uv run damai-buy --start-time "2026-12-01 12:00:00" --lead-ms 80

# 7. Restock watch mode (press Ctrl+C anytime to exit cleanly with code 130)
uv run damai-buy --watch --watch-interval 2.0 --watch-minutes 30
```

---

## Using with AI Coding Agents (Antigravity / Codex / Claude Code)

This repository includes dedicated agent instructions in [AGENTS.md](AGENTS.md) and [CLAUDE.md](CLAUDE.md), including copy-ready prompts so your AI assistant can:
- Update purchase parameters in `damai_appium/config.jsonc` or invoke `damai-buy` with CLI flags;
- Calibrate `lead_time_ms` with `damai-clock` and launch a scheduled drop;
- Start and monitor `--watch` restock loops;
- Inspect changed Damai UI hierarchies via `damai-inspect` and update matchers safely.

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

---

## Project Structure

```text
ticket-purchase/
├── AGENTS.md                  # AI agent playbook & ready-to-use prompts
├── CLAUDE.md                  # Claude Code quick instructions
├── README.md                  # Main documentation
├── QUICK_START.md             # 3-step quick start guide
├── pyproject.toml             # PEP 621 & uv project configuration
├── damai_appium/              # Android uiautomator2 Turbo Engine
│   ├── clock.py               # Damai MTOP millisecond clock sync & precision spin wait
│   ├── alert.py               # Non-blocking sound alerts (payment, captcha, seat map)
│   ├── matcher.py             # Compressed XML parser, subtree tags & page state machine
│   ├── device.py              # Bundled ADB discovery, USB priority & Android 17 guards
│   ├── bot.py                 # Purchase engine, congestion breakout, seat handoff & watch mode
│   ├── inspector.py           # Environment diagnostics & read-only hierarchy inspector
│   ├── cli.py                 # Entrypoints: damai-check, damai-clock, damai-inspect, damai-buy
│   ├── config.py              # JSONC parser & strict config validation
│   ├── config.jsonc           # Default purchase configuration template
│   └── app.md                 # Engine technical notes
└── tests/                     # Automated unit & setup test suite
```

---

## Troubleshooting & Testing

- **`UiAutomationService already registered`**: Pause GKD (`li.songe.gkd`) privileged mode or any other active accessibility service, then re-run `uv run damai-inspect`.
- **Android 17 (`API 37`) Notes**: `driver.info` triggers `ApplicationSharedMemory not initialized` and `app_current()` may lag; the engine avoids `driver.info` and checks foreground state directly from hierarchy XML.
- **Run Tests with Coverage (`>= 80%`)**:
  ```bash
  uv run pytest
  ```
