# Quick Start Guide (Android Real Device + `uv`)

Get the mobile **Damai `uiautomator2` Turbo Engine** running in three steps on **Windows, macOS, or Linux**.

---

## Step 1: Install Dependencies & Connect Your Phone

1. Sync dependencies with [uv](https://docs.astral.sh/uv/):
   ```bash
   cd ticket-purchase
   uv sync
   ```
2. On your Android device:
   - Enable **Developer Options -> USB Debugging** (plus **USB Debugging (Security Settings)** if shown on your ROM).
   - Connect via USB and accept **"Always allow from this computer"**.
   - Log in to **Damai** beforehand, pre-register your attendee(s), and optionally pre-select your attendee in Damai's **抢票攻略** (enables `--preset-users`).

---

## Step 2: Check Device, Calibrate Clock & Pre-Calibrate Target Show

```bash
uv run damai-assist
uv run damai-check
uv run damai-clock

# Optional: open the target SKU sheet on your phone to cache session/tier indices for 0 ms OCR
uv run damai-calibrate --artist "<ARTIST>" --city "<CITY>" --date "2026-12-31" --price "内场980元"
```

Set your target `city`, `date`, `price`, and `users` in `damai_appium/config.jsonc` — or pass them directly as CLI flags (see Step 3). If an AI assistant (Antigravity / Codex / Claude Code) manages this for you, point it to `AGENTS.md`.

---

## Step 3: Dry Run, Ultra-Fast Timed Drop, or Restock Watch

Open the target event detail page on your phone, then run:

```bash
# 1. Dry run (stops before Submit Order & auto-records calibration coordinates for later --blind-turbo)
uv run damai-buy --artist "<ARTIST>" --city "<CITY>" --date "2026-12-31" --price "内场980元" --users "Attendee1" --dry-run

# 2. Scheduled drop at maximum speed (detail-page pre-lock + multi-ticket smart atomic combo)
uv run damai-buy --artist "<ARTIST>" --city "<CITY>" --date "2026-12-31" --price "看台680元" --users "Attendee1,Attendee2,Attendee3" --blind-turbo --preset-users --start-time "2026-12-01 12:00:00" --lead-ms 80

# 3. SKU standby drop (stay on SKU page: -300ms Recents onResume refresh + 600ms detail-page fallback)
uv run damai-buy --artist "<ARTIST>" --city "<CITY>" --date "2026-12-31" --price "看台680元" --users "Attendee1,Attendee2,Attendee3" --sku-standby --standby-fallback-ms 600 --blind-turbo --preset-users --start-time "2026-12-01 12:00:00" --lead-ms 80

# 4. Restock watch mode (press Ctrl+C anytime to exit cleanly)
uv run damai-buy --watch --watch-interval 2.0 --watch-minutes 30
```

| Extra Flag | When to Use |
| :--- | :--- |
| `--blind-turbo` | Fastest mode after `--dry-run` / `damai-calibrate`: multi-ticket smart atomic combo (`[tier -> + × N -> confirm]` or preset direct confirm) + first-frame submit |
| `--preset-users` | You already pre-selected the attendee in Damai's 抢票攻略 on the phone |
| `--sku-standby` | Off by default (`600 ms` fallback; detail-page pre-lock is recommended). When enabled, stays on the SKU sheet, pre-switches to Android Recents `-300 ms` before drop (`onPause`), snaps back via `bring_to_front` at drop time (`onResume()`), and falls back to detail page if still locked |
| `--fixed-watch` | Disables three-phase smart restock pacing and polls at fixed `watch_interval_sec` |
| `--strict-price` | Re-enable bottom `tv_price` readback verification after tapping a tier (slower by `200–450 ms`) |
| `--tap-ms <N>` | Override minimum inter-tap pacing in milliseconds (`50` default turbo / `35` blind-turbo) |

When slider verification, an online seat map, or the payment screen (including Alipay handoff) appears, the bot sounds an alert so you can finish it manually on your phone. Built-in guards prevent misreading checkout payment labels, avoid unchecking pre-ticked attendee checkboxes, wake instantly via `adb logcat` events, auto-warn if your phone clock drifts `>150 ms` from Damai servers, and retry transient `F-10012` / Toast rate limits with smart `350–500 ms` backoff.
