# Quick Start Guide (Android Real Device + `uv`)

This guide gets the mobile **Damai `uiautomator2` Turbo Engine** running in three steps on **Windows, macOS, or Linux** without Node.js, Appium, or an Android emulator.

---

## Step 1: Install Dependencies & Connect Your Phone

1. Sync the project environment using [uv](https://docs.astral.sh/uv/):
   ```bash
   cd ticket-purchase
   uv sync
   ```
2. On your Android device:
   - Enable **Developer Options -> USB Debugging** (and **USB Debugging (Security Settings)** if available on your ROM).
   - Connect via USB and accept the computer debugging authorization dialog.
   - Sign in to the **Damai** app and add your real-name attendee(s) beforehand.

---

## Step 2: Check Device & Sync Damai Server Clock

```bash
# Verify bundled ADB, USB device, Damai installation, config, and clock sync
uv run damai-check

# Measure exact MTOP clock offset and recommended lead_time_ms
uv run damai-clock
```

Edit `damai_appium/config.jsonc` with your target `city`, `date`, `price`, and `users` (attendee names).

> **Tip**: If Damai hides tier text on your target event, open the ticket-tier selection sheet on your phone and run `uv run damai-inspect` to inspect available indices and out-of-stock flags. Even with `price_index: null`, the bot automatically skips out-of-stock cards and probes live `tv_price` values.

---

## Step 3: Dry Run, Scheduled Drop, or Restock Watch

Open the target event detail page on your phone, then run one of the following:

```bash
# 1. Dry run (selects session, tier, and attendee, then stops before Submit Order)
uv run damai-buy --dry-run

# 2. Scheduled drop (syncs with mtop.damai.cn and fires early by lead_time_ms)
uv run damai-buy --start-time "2026-12-01 12:00:00" --lead-ms 80

# 3. Restock watch mode (refreshes inventory until tickets drop or Ctrl+C)
uv run damai-buy --watch --watch-interval 2.0 --watch-minutes 30
```

When a **slider verification**, **online seat map**, or **payment / pending-payment screen** appears, the bot sounds an alert so you can complete it directly on your phone.
