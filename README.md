# Damai Mobile Ticket Assistant (`uiautomator2` Turbo Engine)

A pure-Python Android real-device ticket assistant for **Damai (`cn.damai`)**, built around `uiautomator2`, `adbutils`, and `uv`.

> **Safety & Compliance Notice**
> - **No Anti-Bot / CAPTCHA Bypass**: Slider verification, login prompts, and online seat maps trigger audible alerts and pause/monitor until you complete them manually on your phone.
> - **No Auto-Payment**: As soon as an order is locked onto the payment or pending-payment screen (`PageState.PAYMENT_PAGE`), the bot alerts you and stops without closing Damai.
> - **Zero System Settings Tampering**: Never switches your phone keyboard/IME, never disables Android window animations, and never force-kills the Damai app.

---

## Key Highlights

1. **Mobile-Only & Zero Appium**: Pure Python `uiautomator2` + bundled `adb` via `adbutils`. No Node.js, no Appium server, no emulator required. Cross-platform on **Windows, macOS, and Linux**.
2. **Damai Official MTOP Millisecond Clock Sync & Phone Drift Guard (`damai-clock`)**:
   - Measures clock offset against `https://mtop.damai.cn/gw/mtop.common.getTimestamp/` using Keep-Alive HTTP reuse and Min-RTT filtering.
   - Probes USB ADB one-way dispatch latency and phone clock (`$EPOCHREALTIME`) before a drop: warns immediately if the phone clock drifts `>150 ms` from Damai servers, and auto-tunes `lead_time_ms` using measured RTT/2 + ADB latency unless `--lead-ms` is explicitly locked.
   - Re-syncs ~15 seconds before drop time and spins tightly on `time.perf_counter()` during the final 60 ms to fire at `target_time - lead_time_ms`.
3. **Dual Ultra-Fast Modes (`--blind-turbo` & `--preset-users`), Event-Driven `logcat` Wakeups & Persistent `cmd input tap` Combo Execution**:
   - **Pre-Locked Drop + Persistent ADB Shell (`AdbFastTapper`) + Pre-Drop Keepalive**: Probes and uses JVM-free `cmd input tap` / `cmd input keyevent` (`~25 ms` native dispatch) over a pre-warmed persistent ADB shell stream (with `5s / 2s` pre-drop keepalive and 1-time transient disconnect auto-reconnect) to fire non-blocking atomic ordered tap sequences — including multi-ticket smart quantity deltas (`[tier -> + × N -> confirm]`, or single-tap `[confirm]` if Damai's strategy pre-filled your quantity and price).
   - **Zero-Polling `logcat` Activity Wakeup (`activity_watcher.py`)**: Streams Android `-b events` (`wm_create_activity`, `wm_on_resume_called`, `wm_activity_launch_time`) and `-b system` (`START`, `Displayed`) to wake immediately on `NcovSkuActivity`, `DmOrderActivity`, and `AlipayGphone` transitions without competing with Damai's UI thread — always validating with 1 live XML check before confirming order actions and gracefully falling back to XML polling if unavailable.
   - **Half-Screen Slide-In Early Tap + Zero-Sleep Polling + Auto Scroll-to-Top**: Filters out system status bar bounds (`[0, 0, vw, 135]`) during activity transitions and triggers as soon as `>= 50%` of the target card enters the viewport (`get_visible_tap_point`), skipping fixed polling sleeps under live `turbo_mode`, and auto-scrolling multi-session tours (`4–6+` dates) back to the top when earlier dates are scrolled off-screen.
   - **First-Frame Order Commit + `0.18s` In-Place Fold Recovery**: Under `--blind-turbo --preset-users`, fires submit on the very first order confirmation frame, while `0.18s` in-place fold recovery protects against delayed ScrollView shifts and prints granular latency breakdowns (`wait_sku_ms + perform_to_price_ms + price_to_confirm_ms`).
   - **Tunable Anti-Risk Pacing**: Defaults to `50–85 ms` (`min_tap_interval_ms`) in standard turbo and `35–65 ms` (`blind_tap_interval_ms`) in `--blind-turbo`, with `±4–5 px` humanize jitter (customizable via `--tap-ms`).
4. **Offline Pre-Calibration (`damai-calibrate`) & 0 ms OCR + Live `tv_price` Guard (`rapidocr-onnxruntime`)**:
   - Captures session/tier indices and tap coordinates beforehand via `uv run damai-calibrate` (or increments automatically during `--dry-run`) into git-ignored `damai_appium/.damai_calibration.json` (**never stores attendee names**) for `0 ms` OCR at drop time.
   - When uncalibrated, runs a fast single-frame cropped offline OCR pass to distinguish multiple hidden-text dates and same-price tiers across zones (e.g., Infield vs Stand `980`), with optional `--strict-price` live `cn.damai:id/tv_price` readback verification.
5. **Wrong-Show Guard, Auto-Search & Home-Page Misclick Protection (`--artist` / `--auto-search`)**:
   - Verifies the live show title against your target artist/keyword before picking tickets, stops safely if left on the Damai home/mine tab without `--auto-search` (preventing accidental taps on the home city selector), or searches automatically when `--auto-search` is enabled.
6. **Congestion Breakout, Toast Backoff Retry & Checkout Guards**:
   - Dismisses high-traffic `"crowded / try again"` and theme notice dialogs (`damai_theme_dialog_confirm_btn`, `"确认并知悉"`, `"继续尝试"`), pauses safely when `DMThemeDialogV2` enters `"努力提交中"` auto-resubmit loading state, escalates cooldown (`1.5–3.5 s`) on suspected client-side `420` `ApiLockHelper` lockouts, and executes smart `350–500 ms` backoff submit retries when Damai shows transient Toast rate limits (e.g., `F-10012`) while immediately stopping on sold-out or missing-attendee hard errors.
   - Prevents false payment detection on checkout pages listing `"支付宝支付 / 选择支付方式"` when a submit button is present, inspects row-level attendee `CheckBox` state (`find_attendee_checkbox_state`) to avoid unchecking pre-selected attendees, and stops immediately when switching into real `AlipayGphone` / WeChat payment screens.
7. **Online Seat Selection Handoff**:
   - Alerts you when an online seat map appears and automatically resumes attendee selection and submission right after you confirm your seats.
8. **Smart Three-Phase Restock Watch (`--watch`) & Official Waitlist Alert**:
   - Uses a three-phase cadence by default (`0–45s` fast initial, `45s–4.5m` low-frequency anti-risk keepalive, `4.5–16m` unpaid-order release peak; pass `--fixed-watch` to restore fixed intervals), detects official Damai **候补购票** entry points with gentle audio alerts, and prints actionable failure root-cause diagnostics in every report.
9. **Zero-Injection Pre-Flight Audit (`damai-assist`) & USB Auto-Priority**:
   - Runs a strict read-only pre-flight audit (`uv run damai-assist`, zero ADB touch/key injection) checking phone clock drift (`<=30 ms` target), proxy/VPN XQUIC risks, multi-window/accessibility conflicts, and single-tier pricing risks so high-demand drops can be run manually after unplugging USB.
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
# 1. Zero-injection read-only pre-flight audit (recommended before high-demand drops)
uv run damai-assist

# 2. Full environment diagnostics (Python, bundled ADB, config, USB phone, Damai app, MTOP clock)
uv run damai-check

# 2. Measure clock offset & recommended lead_time_ms against Damai MTOP
uv run damai-clock

# 3. Read-only hierarchy inspector (page state, session/price indices, out-of-stock tags)
uv run damai-inspect

# 4. Offline pre-calibration on SKU/detail page (caches session/tier indices & coordinates for 0 ms OCR)
uv run damai-calibrate --artist "<ARTIST>" --city "<CITY>" --date "2026-12-31" --price "内场980元"

# 5. Dry-run rehearsal (stops before Submit Order & auto-records calibration profile)
uv run damai-buy --artist "<ARTIST>" --city "<CITY>" --date "2026-12-31" --price "内场980元" --users "Attendee1" --dry-run

# 6. Ultra-fast live / scheduled drop (detail-page pre-lock + smart multi-ticket atomic combo)
uv run damai-buy --artist "<ARTIST>" --city "<CITY>" --date "2026-12-31" --price "内场980元" --users "Attendee1,Attendee2,Attendee3" --blind-turbo --preset-users --start-time "2026-12-01 12:00:00" --lead-ms 80

# 7. SKU standby drop (-300ms Recents onResume hot refresh + 600ms auto Back fallback to detail page)
uv run damai-buy --artist "<ARTIST>" --city "<CITY>" --date "2026-12-31" --price "看台680元" --users "Attendee1,Attendee2,Attendee3" --sku-standby --standby-fallback-ms 600 --blind-turbo --preset-users --start-time "2026-12-01 12:00:00" --lead-ms 80

# 8. Restock watch mode (press Ctrl+C anytime to exit cleanly with code 130)
uv run damai-buy --watch --watch-interval 2.0 --watch-minutes 30
```

### Recommended Fast-Drop Flags (`damai-buy`)

| Flag | Default | Purpose |
| :--- | :--- | :--- |
| `--blind-turbo` | Off | Route B: skips mid-SKU hierarchy dumps once the SKU sheet appears and fires smart-quantity atomic combo taps (`[tier -> + × N -> confirm]`, or single-tap `[confirm]` if strategy pre-filled) + first-frame checkout submit |
| `--preset-users` | Off | Trusts attendees pre-selected in Damai's built-in **抢票攻略**, skipping attendee lookup/tapping on the order confirmation page |
| `--sku-standby` / `--no-sku-standby` | Off | Optional SKU-sheet standby mode (disabled by default; detail-page pre-lock is recommended). Auto-switches to Android Recents `300 ms` before drop (`onPause`) and returns via `bring_to_front` at drop time to trigger `onResume()`, falling back to the detail page if still locked |
| `--fixed-watch` | Off | Disables three-phase smart restock pacing and polls at fixed `watch_interval_sec` |
| `--standby-fallback-ms <N>` | `600` | Timeout (ms) before `--sku-standby` presses Back to fall back to the detail page |
| `--strict-price` | Off | Re-enables bottom `tv_price` readback verification after tapping a tier (off by default when `price_index` / calibration is known, saving `200–450 ms`) |
| `--tap-ms <N>` | `50` / `35` | Overrides minimum tap interval (ms) for both standard turbo (`50 ms`) and `--blind-turbo` (`35 ms`) |
| `--date-index <N>` / `--price-index <N>` | `None` | Explicit 0-based session/tier index overrides (auto-scrolls back to top when a multi-session tour hides earlier dates off-screen) |
| `--calibration-file <PATH>` | `.damai_calibration.json` | Custom path to store/load offline calibration profiles |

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
  "blind_turbo": false,
  "preset_users": false,
  "strict_price_verify": false,
  "min_tap_interval_ms": 50,
  "blind_tap_interval_ms": 35,
  "sku_standby": true,
  "sku_standby_fallback_ms": 600,
  "calibration_path": null,
  "congestion_retry_seconds": 20.0,
  "humanize_tap": true,
  "sound_alert": true,
  "watch_mode": false,
  "watch_interval_sec": 2.0,
  "watch_max_minutes": 30.0,
  "smart_watch_phases": true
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
│   ├── assist.py              # Zero-ADB-injection read-only pre-flight audit (damai-assist)
│   ├── clock.py               # Damai MTOP millisecond clock sync & precision spin wait
│   ├── activity_watcher.py    # Zero-polling logcat (-b events/-b system) activity & first-frame watcher
│   ├── calibration.py         # Offline index/coordinate pre-calibration store with viewport binding (0 ms OCR)
│   ├── vision.py              # Cropped offline RapidOCR recognition for hidden SKU cards
│   ├── alert.py               # Non-blocking sound alerts (payment, captcha, seat map, waitlist)
│   ├── matcher.py             # Compressed XML parser, loading/waitlist guards & state machine
│   ├── device.py              # Bundled ADB discovery, AdbFastTapper (cmd input tap) & Android 17 guards
│   ├── bot.py                 # Dual-route turbo engine, 420-lock cooldown, smart 3-phase watch & root-cause report
│   ├── inspector.py           # Environment diagnostics & read-only hierarchy inspector
│   ├── cli.py                 # Entrypoints: damai-assist, damai-check, damai-clock, damai-inspect, damai-calibrate, damai-buy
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
