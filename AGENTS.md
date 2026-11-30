# AGENTS.md — AI Coding Agent Playbook (Antigravity / Codex / Claude Code)

This repository is a mobile-only **Damai (`cn.damai`) Android real-device ticket assistant** powered by pure Python `uiautomator2`, `adbutils`, and `uv`. Legacy PC/Web Selenium scripts and Appium dependencies have been removed.

Follow this guide whenever a user asks an AI agent (Antigravity, OpenAI Codex, Claude Code, Cursor, etc.) to configure purchase parameters, schedule a drop, monitor restocks, or maintain the codebase.

---

## 1. Strict Safety, Privacy, and Platform Rules

1. **No Anti-Bot / CAPTCHA Bypass**: Never attempt to bypass slider CAPTCHAs, login screens, or risk-control checks. The engine detects them, plays an audible alert, and waits for the human user to complete them on the phone.
2. **No Automated Payment**: The bot stops at the checkout/pending-payment screen (`PageState.PAYMENT_PAGE`), sounds an alert, and leaves Damai open in the foreground for the user to pay manually.
3. **Never Modify Phone System Settings**: Never switch the phone IME/keyboard, disable window animations, or force-kill Damai (`stop=True` is forbidden).
4. **PII Protection Before Git Push**: Never commit or push real attendee names, phone numbers, or device serials in `damai_appium/config.jsonc` or tests. Always sanitize `"users"` back to placeholders such as `["Attendee1"]` before any `git commit` / `git push`.
5. **Android 17 Compatibility**: Never call `driver.info` (raises `ApplicationSharedMemory not initialized`) and never rely solely on `driver.app_current()` (can lag behind the active window). Use `fast_dump_hierarchy(driver)` and XML package checks instead.

---

## 2. Standard Agent Workflows

### A. Update Purchase Info for the User
Option 1 — **Pass CLI overrides directly** (preferred when the user wants a one-off run without dirtying `config.jsonc`):
```bash
uv run damai-buy \
  --city "<CITY>" \
  --date "<YYYY-MM-DD>" \
  --price "<PRICE_TEXT>" \
  --users "<ATTENDEE_1,ATTENDEE_2>" \
  --dry-run
```

Option 2 — **Edit `damai_appium/config.jsonc`** (when the user wants persistent defaults):
- Update `"city"`, `"date"`, `"price"`, `"users"`, and optional `"date_index"` / `"price_index"` / `"start_time"`.
- Always verify validity afterward with `uv run damai-check`.

### B. Pre-Flight Diagnostics & Clock Calibration
Always run these before a live drop:
```bash
# 1. Check bundled ADB, USB device (auto-prefers single USB device), Damai install, config, and MTOP clock
uv run damai-check

# 2. Measure exact MTOP clock offset & recommended lead_time_ms
uv run damai-clock

# 3. Read-only UI inspection (useful if Damai changes layout or hides text)
uv run damai-inspect --save-xml current_page.xml
```

### C. Dry Run -> Timed Drop -> Restock Watch
```bash
# 1. Dry run (selects session, tier, and attendee, then stops before Submit Order)
uv run damai-buy --dry-run

# 2. Timed drop with MTOP server clock sync & hot-coordinate pre-lock
uv run damai-buy --start-time "2026-12-01 12:00:00" --lead-ms 80

# 3. Continuous restock watch mode (jittered refresh until tickets return or Ctrl+C)
uv run damai-buy --watch --watch-interval 2.0 --watch-minutes 30
```

### D. Development & Verification Commands
```bash
uv sync
uv run pytest
```
The test suite enforces `>= 80%` branch+line coverage on `damai_appium`.

---

## 3. Ready-to-Use Prompts for Users (Copy & Paste into Antigravity / Codex)

### Prompt 1 — Configure & Dry-Run a Ticket Purchase
> Read `AGENTS.md` in this repo. Update `damai_appium/config.jsonc` (or run via CLI overrides) for city `"Shenzhen"`, date `"2026-12-31"`, price tier `"680"`, and attendee `"<MY_NAME>"`. Run `uv run damai-check`, verify my phone is detected over USB, and execute `uv run damai-buy --dry-run` while my phone is on the event page. Stop before submitting the order and report the result.

### Prompt 2 — Schedule a Precision Timed Drop with MTOP Clock Sync
> Read `AGENTS.md`. Run `uv run damai-clock` to measure the current MTOP clock offset and recommended `lead_time_ms`. Then schedule `uv run damai-buy` for `"2026-12-01 12:00:00"` using the recommended `--lead-ms` for city `"<CITY>"`, date `"<YYYY-MM-DD>"`, price `"<PRICE>"`, and users `"<NAME>"`. Monitor the output and alert me as soon as it reaches the payment screen or needs slider/seat input.

### Prompt 3 — Monitor Dropped / Restocked Tickets
> Read `AGENTS.md`. Start restock watch mode using `uv run damai-buy --watch --watch-interval 2.0 --watch-minutes 30` for `"<PRICE>"` on `"<YYYY-MM-DD>"`. Keep running until a restock is locked into the payment screen or I ask you to stop. Do not pay automatically.

### Prompt 4 — Diagnose Damai UI Changes After an App Update
> Read `AGENTS.md`. My phone is currently on the Damai SKU selection screen. Run `uv run damai-inspect --save-xml current_page.xml`, inspect the saved XML without clicking anything on the phone, identify any changed resource IDs or hidden text tags, and propose or implement a safe update to `damai_appium/matcher.py` with unit tests.
