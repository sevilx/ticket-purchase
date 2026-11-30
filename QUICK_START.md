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
   - Log in to **Damai** beforehand and pre-register your attendee(s).

---

## Step 2: Check Device & Calibrate Clock

```bash
uv run damai-check
uv run damai-clock
```

Set your target `city`, `date`, `price`, and `users` in `damai_appium/config.jsonc` — or pass them directly as CLI flags (see Step 3). If an AI assistant (Antigravity / Codex / Claude Code) manages this for you, point it to `AGENTS.md`.

---

## Step 3: Dry Run, Timed Drop, or Restock Watch

Open the target event page on your phone, then run:

```bash
# 1. Dry run (stops before Submit Order; add --auto-search if starting from Damai home)
uv run damai-buy --artist "<ARTIST>" --city "<CITY>" --date "2026-12-31" --price "680" --users "Attendee1" --dry-run

# 2. Scheduled drop with MTOP server clock sync
uv run damai-buy --start-time "2026-12-01 12:00:00" --lead-ms 80

# 3. Restock watch mode (press Ctrl+C anytime to exit cleanly)
uv run damai-buy --watch --watch-interval 2.0 --watch-minutes 30
```

When slider verification, an online seat map, or the payment screen appears, the bot sounds an alert so you can finish it manually on your phone.
