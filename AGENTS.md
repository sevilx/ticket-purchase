# AGENTS.md — AI Coding Agent Playbook (Antigravity / Codex / Claude Code)

This repository is a mobile-only **Damai (`cn.damai`) Android real-device ticket assistant** powered by pure Python `uiautomator2`, `adbutils`, and `uv`. Legacy PC/Web Selenium scripts and Appium dependencies have been removed.

Follow this guide whenever a user asks an AI agent (Antigravity, OpenAI Codex, Claude Code, Cursor, etc.) to configure purchase parameters, schedule a drop, monitor restocks, or maintain the codebase.

---

## 1. Strict Safety, Privacy, and Platform Rules

1. **No Anti-Bot / CAPTCHA Bypass**: Never attempt to bypass slider CAPTCHAs, login screens, or risk-control checks. The engine detects them, plays an audible alert, and waits for the human user to complete them on the phone.
2. **No Automated Payment**: The bot stops at the checkout/pending-payment screen (`PageState.PAYMENT_PAGE`, including cross-app switches into `com.eg.android.AlipayGphone` or WeChat payment), sounds an alert, and leaves Damai/cashier open in the foreground for the user to pay manually. When `立即提交 / 提交订单` is visible on Damai's order confirmation page, embedded `"支付宝支付 / 选择支付方式"` labels will not trigger a false payment stop.
3. **Never Modify Phone System Settings**: Never switch the phone IME/keyboard, disable window animations, or force-kill Damai (`stop=True` is forbidden). Always ensure any background `adb logcat` watcher (`ActivityWatcher`) stops cleanly without leaving orphan processes.
4. **PII Protection Before Git Push**: Never commit or push real attendee names, phone numbers, or device serials in `damai_appium/config.jsonc` or tests. Always sanitize `"users"` back to placeholders such as `["Attendee1"]` before any `git commit` / `git push`.
5. **Android 17 Compatibility**: Never call `driver.info` (raises `ApplicationSharedMemory not initialized`) and never rely solely on `driver.app_current()` (can lag behind the active window). Use `fast_dump_hierarchy(driver)` and XML package checks instead.
6. **Damai UI Language Rule**: The Damai Android app **only has a Simplified Chinese UI** (no English version). When writing `keyword` (`artist`), `city`, `price`, or `users`, **always keep the exact Chinese text shown in Damai** (for example `"周杰伦"`, `"深圳"`, `"看台680元"`, `"张三"` — never translate `"深圳"` into `"Shenzhen"`).

---

## 2. Standard Agent Workflows

### A. Update Purchase Info for the User（购票信息填写与示例）

#### Field Mapping（核心字段中文对照表）
| Config Key / CLI Flag | 中文含义 | 填写要求与真实示例 |
| :--- | :--- | :--- |
| `keyword` (或 `artist`) / `--artist` | **表演者 / 演出名称** | 如 `"周杰伦"`、`"潘玮柏"`、`"林俊杰"`。填了之后具备双重作用：① 选票前核对演出标题防止抢错别人的演出；② 配合 `auto_navigate_from_home: true` 或 `--auto-search` 从首页自动搜演进入 |
| `auto_navigate_from_home` / `--auto-search` | 是否从首页自动搜索 | `false`（推荐）：提前手动在手机打开目标演出页最稳最快；`true`：自动按 `keyword` + `city` 从首页搜索进入 |
| `city` / `--city` | 演出城市 | 必须填大麦页面显示的中文城市名，如 `"深圳"`、`"上海"`、`"广州"` |
| `date` / `--date` | 演出日期/场次 | 建议 `YYYY-MM-DD` 格式，如 `"2026-12-31"`（自动兼容 `2026.12.31`、`12月31日`） |
| `date_index` / `--date-index` | 隐藏日期场次索引 | 从 `0` 开始；单场自动选中，多场隐藏日期时会自动启用**离线局部 OCR** 识别日期（也可通过 `damai-inspect` 确认后手填索引作为加速） |
| `price` / `--price` | 目标票档价格 | 填中文票档或精确数字（支持**离线局部 OCR** 自动区分「内场980元」与「看台980元」且不误选 `1980`），如 `"看台680元"`、`"内场980元"` |
| `price_index` / `--price-index` | 票档索引兜底 | 设为 `null` 时会自动跳过「缺货登记」并用底部实时单价 `tv_price` 核验；也可填整数 `0, 1, 2...` |
| `users` / `--users` | 实名观演人姓名 | 须与大麦 App「常用观演人」中已绑定的实名完全一致，如 `["张三"]` 或 `["张三", "李四"]`（已自动校验同行 `checkbox` 状态防止对已预勾观演人反选） |
| `ticket_count` | 购买张数 | `null` 表示自动等于 `users` 人数（如 1 人即 1 张） |
| `if_commit_order` | 是否自动点提交订单 | `true`：自动点提交并支持 `F-10012` / 纯 Toast 限流 `350~500ms` 智能退避补击（遇售罄/未选观演人立即止损），到达支付宝或待付款页停手；`false`：停在确认订单页不提交 |
| `start_time` / `--start-time` | 定时开抢时间 | 格式 `"YYYY-MM-DD HH:MM:SS"`，如 `"2026-12-01 12:00:00"`；立即运行填 `null` |
| `lead_time_ms` / `--lead-ms` | 定时开抢提前量(ms) | 默认 `80` 毫秒；未手传 `--lead-ms` 时会结合 MTOP RTT/2 与实测 ADB 单程延迟自动微调，手传 `--lead-ms` 则严格锁定；同时检测手机与服务器时钟差（`>150ms` 高亮预警） |
| `blind_turbo` / `--blind-turbo` | 路线 B 盲打极速档 | `true`（推荐先演练或校准一次后开启）：选票页就绪后零中途抓树，按实时坐标执行智能张数差值原子多连击（`[票档 -> + × N -> 确定]`，攻略已带满目标张数和价位则单点直冲「确定」），并在开启 `--preset-users` 时支持确认页首帧抢跑提交 |
| `preset_users` / `--preset-users` | 预选观演人直冲提交 | `true`：信任你已在大麦 App「抢票攻略」中预选好观演人，进确认订单页跳过找人与勾选直接点提交 |
| `sku_standby` / `--sku-standby` / `--no-sku-standby` | 选票页零点守点热刷新 | 默认 **`false`（关闭）**，推荐停在详情页零点瞬击；手动开启后会在 `-300ms` 预切最近任务并在开抢点 `bring_to_front` 拉回触发 `onResume()`，超时自动退回详情页兜底 |
| `sku_standby_fallback_ms` / `--standby-fallback-ms` | 守点超时回退详情页阈值(ms) | 默认 `600` 毫秒（范围 `150~5000`），仅当 `sku_standby=true` 时生效 |
| `strict_price_verify` / `--strict-price` | 严格回读底部核价 | `false`（默认）：已知/校准票档后跳过底部 `tv_price` 回读，立省 `200~450ms`；填 `true` 恢复严格核价 |
| `min_tap_interval_ms` / `blind_tap_interval_ms` / `--tap-ms` | 防风控最小连击间隔(ms) | 默认普通极速 `50ms`（加抖动 `50~85ms`）、盲打极速 `35ms`（加抖动 `35~65ms`）；可用 `--tap-ms` 自定义 |
| `calibration_path` / `--calibration-file` | 离线预校准档案路径 | 默认 `damai_appium/.damai_calibration.json`（已 `.gitignore`，带分辨率 `viewport` 校验且**绝不写入观演人姓名**） |
| `watch_mode` / `--watch` | 余票/回流监控开关 | `true`：缺货时自动刷新等待回流放票；`false`：常规单次抢票 |
| `smart_watch_phases` / `--fixed-watch` | 三段式智能回流节奏 | 默认 `true`（`0~45s` 首波期、`45s~4.5m` 低频防风控保活、`4.5~16m` 未付款回流高峰窗）；传 `--fixed-watch` 可切回固定间隔 |

#### Option 1 — Pass CLI overrides directly（单次命令行传参，推荐，不污染仓库配置）
```bash
uv run damai-buy \
  --artist "周杰伦" \
  --auto-search \
  --city "深圳" \
  --date "2026-12-31" \
  --price "看台680元" \
  --users "张三,李四" \
  --dry-run
```

#### Option 2 — Concrete `damai_appium/config.jsonc` Example（完整配置填写示例）
```jsonc
{
  "device_serial": null,                 // 仅连 1 台 USB 手机时留空即可自动识别
  "package_name": "cn.damai",
  "keyword": "周杰伦",                   // 表演者/演出名称（如 "周杰伦"）；留空则默认操作当前已打开的演出
  "city": "深圳",                        // 城市：务必与大麦中文界面一致
  "date": "2026-12-31",                  // 日期场次：2026-12-31
  "date_index": null,                    // 单场填 null 自动选；多场隐藏日期时填 0,1,2...
  "price": "看台680元",                  // 票档：支持区域+价格，自动跳过“缺货登记”
  "price_index": null,                   // 留空 null 将自动读取底部实时单价匹配 680 元
  "users": ["张三"],                     // 观演人实名（推公开仓库前务必脱敏为占位符）
  "ticket_count": null,                  // 留空 null 自动按观演人数量购买
  "if_commit_order": true,               // 提交后进入付款/待付款页面立即停手交由人工付款
  "auto_navigate_from_home": false,      // false=已手动打开演出页直接抢（最快）；true=从首页搜索 keyword 进入
  "start_time": "2026-12-01 12:00:00",   // 定时开抢时间；立即试跑请设为 null
  "sync_server_time": true,              // 自动对齐大麦官方 MTOP 服务器毫秒时间
  "lead_time_ms": 80,                    // 开抢提前量（毫秒），可运行 uv run damai-clock 获取
  "turbo_mode": true,                    // 极速事件驱动模式（含零空睡轮询与免 JVM cmd input tap 连击）
  "blind_turbo": false,                  // 路线B盲打极速档：命中校准后选票页零中途抓树实时连击
  "preset_users": false,                 // 信任大麦“抢票攻略”已预选观演人，确认页直冲提交
  "strict_price_verify": false,          // 默认跳过底部 tv_price 回读提速；设为 true 恢复严格核价
  "min_tap_interval_ms": 50,             // 默认极速模式最小点击间隔（ms）
  "blind_tap_interval_ms": 35,           // 盲打极速档最小点击间隔（ms）
  "sku_standby": false,                  // 默认 false=停在详情页零点瞬击（推荐）；设为 true 开启选票页守点热刷新
  "sku_standby_fallback_ms": 600,        // 选票页守点原地刷新超时回退详情页阈值（毫秒）
  "calibration_path": null,              // 预校准档案路径（null 使用默认本地忽略文件）
  "congestion_retry_seconds": 45.0,      // 提交遭遇“前方拥堵/努力提交中”时持续突围秒数（含疑似420本地锁窗自动冷却）
  "humanize_tap": true,                  // 按钮安全热区 ±5px 自然微偏移
  "sound_alert": true,                   // 付款/滑块/选座/官方候补声音提醒
  "watch_mode": false,                   // 回流票监控模式开关
  "watch_interval_sec": 2.0,             // 回流刷新基础间隔（秒）
  "watch_max_minutes": 30.0,             // 回流监控最长分钟数（0 表示不限时）
  "smart_watch_phases": true             // 三段式智能回流（重点盯防4.5~16分钟未付款释放窗）
}
```

### B. Pre-Flight Diagnostics, Clock Sync & Offline Calibration
Always run these before a live drop:
```bash
# 0. Zero-ADB-injection read-only pre-flight audit (clock <=30ms, XQUIC/VPN, UI focus, multi-price check)
uv run damai-assist

# 1. Check bundled ADB, USB device (auto-prefers single USB device), Damai install, config, and MTOP clock
uv run damai-check

# 2. Measure exact MTOP clock offset, ADB one-way dispatch latency & phone clock drift (>150ms auto-warns)
uv run damai-clock

# 3. Optional offline pre-calibration (open SKU/detail page on phone -> caches session/tier indices for 0 ms OCR)
uv run damai-calibrate --artist "周杰伦" --city "深圳" --date "2026-12-31" --price "内场980元"

# 4. Read-only UI inspection (useful if Damai changes layout or hides text)
uv run damai-inspect --save-xml current_page.xml
```

### C. Dry Run -> Ultra-Fast Timed Drop -> Restock Watch
```bash
# 1. Dry run (stops before Submit Order & auto-records calibration indices/coordinates for blind-turbo)
uv run damai-buy --artist "周杰伦" --city "深圳" --date "2026-12-31" --price "看台680元" --users "张三" --dry-run

# 2. Ultra-fast timed drop (detail-page pre-lock + smart multi-ticket atomic combo + pre-selected attendees)
uv run damai-buy --artist "周杰伦" --city "深圳" --date "2026-12-31" --price "看台680元" --users "张三,李四,王五" --blind-turbo --preset-users --start-time "2026-12-01 12:00:00" --lead-ms 80

# 3. SKU standby timed drop (-300ms Recents onResume hot refresh + 600ms fallback to detail page)
uv run damai-buy --artist "周杰伦" --city "深圳" --date "2026-12-31" --price "看台680元" --users "张三,李四,王五" --sku-standby --standby-fallback-ms 600 --blind-turbo --preset-users --start-time "2026-12-01 12:00:00" --lead-ms 80

# 4. Continuous restock watch mode (jittered refresh until tickets return or Ctrl+C)
uv run damai-buy --artist "周杰伦" --watch --watch-interval 2.0 --watch-minutes 30
```

### D. Development & Verification Commands
```bash
uv sync
uv run pytest
```
The test suite enforces `>= 80%` branch+line coverage on `damai_appium`.

---

## 3. Ready-to-Use Prompts for Users（可直接复制给 Antigravity / Codex 使用的中文提示词）

### 提示词 1 — 离线预校准并先跑极限速度演练彩排
> 请先阅读本仓库的 `AGENTS.md`。我要抢 `"周杰伦"` 的演唱会门票，帮我配置并演练大麦手机端极速购票：表演者填 `"周杰伦"`，城市 `"深圳"`，日期 `"2026-12-31"`，票档 `"看台680元"`，观演人 `"张三"`。请先运行 `uv run damai-check` 检查手机 USB 连接和大麦状态；如果我已经手动打开了目标演出详情页（或先打开选票页运行 `uv run damai-calibrate` 记录 0ms OCR 校准档案），请用 `--dry-run` 演练运行 `uv run damai-buy` 到确认订单页停手（如果我在大麦「抢票攻略」里预选好了观演人可加上 `--blind-turbo --preset-users`），不要点提交订单，并把分段毫秒战报汇报给我。

### 提示词 2 — 大麦官方毫秒校时 + 选票页守点热刷新 + 盲打极速定时开抢
> 请先阅读 `AGENTS.md`。我要抢 `"周杰伦"` 的 3 张连座票，已在手机选票页准备好，并在大麦「抢票攻略」预选了观演人 `"张三,李四,王五"`。请先帮我运行 `uv run damai-clock` 测算本机与大麦官方 MTOP 服务器的时钟偏移和推荐 `lead_time_ms`；如有必要先用 `uv run damai-calibrate` 校准（支持 6 场大巡演顶部隐藏场次自动上滑找回）。然后启动带 `--sku-standby --standby-fallback-ms 600 --blind-turbo --preset-users` 的定时抢票：表演者 `--artist "周杰伦"`，开抢时间 `"2026-12-01 12:00:00"`，提前量填推荐 `--lead-ms`，城市 `"深圳"`，日期 `"2026-12-31"`，票档 `"看台680元"`，观演人 `"张三,李四,王五"`（到点自动 `-300ms` 预切最近任务触发 `onResume()` 热刷新 + 多张智能原子连击，超时未解锁自动退回详情页兜底）。如遇滑块验证或在线选座请提醒我手划，进入付款/待付款界面后立刻停手让我自己付款。

### 提示词 3 — 开启余票 / 回流票持续监控
> 请先阅读 `AGENTS.md`。当前 `"周杰伦"` 深圳站门票暂时缺货，请帮我用 `--watch` 模式持续监控余票和回流票：表演者 `"周杰伦"`，城市 `"深圳"`，日期 `"2026-12-31"`，票档 `"看台680元"`，观演人 `"张三"`，刷新间隔 `2.0` 秒，最长监控 `30` 分钟（命令示例：`uv run damai-buy --artist "周杰伦" --city "深圳" --date "2026-12-31" --price "看台680元" --users "张三" --watch --watch-interval 2.0 --watch-minutes 30`）。一旦抢进付款页请立刻响铃提醒我，不要自动付款。

### 提示词 4 — 大麦 App 改版或选票异常排查
> 请先阅读 `AGENTS.md`。我手机目前停在 `"周杰伦"` 演出的异常/选票界面，请在不点击手机屏幕的前提下运行 `uv run damai-inspect --save-xml current_page.xml` 抓取页面结构，帮我分析演出标题、控件 ID、隐藏文本或「缺货登记」标签是否变化，必要时安全更新 `damai_appium/matcher.py` 并补充单元测试通过 `uv run pytest`。
