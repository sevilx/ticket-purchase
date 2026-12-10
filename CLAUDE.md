# CLAUDE.md

See `AGENTS.md` for full AI agent workflows, safety boundaries, and ready-to-use prompts.

## Project Overview
Mobile-only Damai (`cn.damai`) Android real-device ticket assistant powered by pure-Python `uiautomator2`, `adbutils`, and `uv`.

## Core Commands
- Sync environment: `uv sync`
- Run test suite with coverage (`>= 80%`): `uv run pytest`
- Zero-ADB-injection read-only pre-flight audit: `uv run damai-assist`
- Check device, config & clock: `uv run damai-check`
- Measure MTOP server clock offset, ADB one-way dispatch latency & phone clock drift: `uv run damai-clock`
- Inspect live phone hierarchy: `uv run damai-inspect`
- Offline pre-calibration (0 ms OCR, auto top-scroll): `uv run damai-calibrate`
- Run purchase engine (ultra-fast dry run): `uv run damai-buy --blind-turbo --preset-users --dry-run`
- Timed SKU standby (`-300ms` Recents `onResume` refresh + fallback, `logcat` zero-polling wakeups): `uv run damai-buy --sku-standby --standby-fallback-ms 600 --blind-turbo --preset-users --start-time "YYYY-MM-DD HH:MM:SS" --lead-ms 80`

## Guidelines
- Use `uv` for all dependency management and script execution.
- Keep all documentation and commit messages in English unless explicitly requested otherwise.
- Never bypass CAPTCHAs, never automate payment, and sanitize `damai_appium/config.jsonc` before pushing.
