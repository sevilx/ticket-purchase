# -*- coding: UTF-8 -*-
"""
零 ADB 注入纯人工赛前护航体检模块（`damai-assist`）。

核心原则：
1. 全程只读检测，绝不注入任何点击、滑动、按键（连 `cmd input keyevent 0` 都不发送），也绝不修改手机设置；
2. 赛前通过只读检查排除四大核心踩坑点：
   - 手机本地时钟与大麦 MTOP 服务器偏差过大（导致详情页倒计时提前/延后）；
   - 全局代理 / VPN 隧道导致大麦 `NetworkStatusMonitor` 触发 HTTP/3 (XQUIC) 降级与延迟抖动；
   - 熄屏/锁屏/悬浮小窗/分屏/GKD 等第三方无障碍服务抢占焦点或误触弹窗；
   - 仅押注单一低价档、误开 `sku_standby`、或页面演出标题与配置不符；
3. 检查完成后给出清晰修复清单，并引导高热度场次客户**拔掉数据线、关闭 USB/无线调试后用真手指配合大麦「抢票攻略」下单**，
   从根源规避端侧 `SafeTouchListener` / `TouchHelper` 的 ADB 与非手指触控风控检测。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

import uiautomator2 as u2

from damai_appium.clock import ServerClock
from damai_appium.config import DEFAULT_CONFIG_PATH, TicketConfig, load_config
from damai_appium.device import (
    DeviceInfo,
    DeviceTimingProbe,
    is_package_installed,
    list_devices,
    probe_device_network_risks,
    probe_device_timing,
    probe_device_ui_risks,
)
from damai_appium.matcher import (
    PageState,
    detect_page_state,
    extract_price_amount,
    fast_dump_hierarchy,
    get_show_title,
    is_sku_waitlist_available,
    parse_hierarchy_xml,
)


@dataclass(frozen=True)
class AssistCheckItem:
    """赛前体检单项结果。"""

    name: str
    status: str  # "PASS" | "WARN" | "FAIL"
    summary: str
    suggestion: str = ""

    def to_dict(self) -> dict[str, Any]:
        """转为可 JSON 序列化的字典。"""
        return asdict(self)


@dataclass
class AssistReport:
    """赛前只读体检完整报告。"""

    items: list[AssistCheckItem] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    manual_checklist: list[str] = field(default_factory=list)
    recommended_command: str = ""

    @property
    def has_fail(self) -> bool:
        """是否存在阻断性 FAIL 项。"""
        return any(item.status == "FAIL" for item in self.items)

    @property
    def has_warn(self) -> bool:
        """是否存在需要关注或优化的 WARN 项。"""
        return any(item.status == "WARN" for item in self.items)

    def to_dict(self) -> dict[str, Any]:
        """转为可 JSON 序列化的结构化字典。"""
        return {
            "passed": not self.has_fail,
            "has_fail": self.has_fail,
            "has_warn": self.has_warn,
            "items": [item.to_dict() for item in self.items],
            "metrics": dict(self.metrics),
            "manual_checklist": list(self.manual_checklist),
            "recommended_command": self.recommended_command,
        }


def _default_readonly_ui_probe(serial: str) -> str:
    """
    通过 `uiautomator2` 纯只读抓取一次界面 XML（绝不初始化 AdbFastTapper、绝不发送任何按键或点击）。
    """
    driver = u2.connect(serial)
    return fast_dump_hierarchy(driver)


def _select_online_device(
    devices: list[DeviceInfo],
    preferred_serial: str | None,
) -> tuple[DeviceInfo | None, str]:
    """从设备列表筛选目标在线设备，并返回友好说明。"""
    if not devices:
        return None, "未检测到任何在线 Android 设备，请用数据线连接手机并开启「USB 调试」"
    if preferred_serial:
        for dev in devices:
            if dev.serial == preferred_serial:
                if dev.state != "device":
                    return None, f"指定设备 {preferred_serial} 状态为 '{dev.state}'，请在手机端确认 USB 调试授权"
                return dev, ""
        return None, f"未找到指定设备 {preferred_serial}"
    online = [d for d in devices if d.state == "device"]
    if not online:
        return None, "检测到设备但均未授权在线，请在手机屏幕点击「允许 USB 调试」"
    if len(online) > 1:
        usb_online = [d for d in online if "._adb-tls-connect." not in d.serial and ":" not in d.serial]
        if len(usb_online) == 1:
            return usb_online[0], ""
        return None, f"检测到 {len(online)} 台在线设备，请使用 --serial 指定目标设备"
    return online[0], ""


def _build_manual_checklist() -> list[str]:
    """生成高热度场次「零 ADB 注入纯人工模式」收尾清单。"""
    return [
        "1. 在手机大麦 App「抢票攻略」中预选好场次、票档、购买张数与实名观演人（并提前开启开售前 1~2 分钟停在详情页）。",
        "2. 确认手机时间与大麦服务器偏差 <=30ms，且已关闭系统代理/VPN、悬浮小窗及 GKD/AutoJS 等跳广告无障碍服务。",
        "3. 【防端侧风控核心】若按纯人工手抢高热度场次，体检通过后请直接拔掉 USB 线并在「开发者选项」关闭 USB 调试与无线调试，并彻底重启一次大麦 App 后用真实手指下单。",
        "4. 首波开票若弹拥堵切勿连续狂点（避免触发端侧 420 默认 10 秒本地锁窗），重点盯防开票后 5~16 分钟未付款订单集中回流窗及官方「候补购票」入口。",
    ]


def _build_recommended_command(cfg: TicketConfig) -> str:
    """根据当前配置生成参考命令（供希望使用极速脚本的场次参考）。"""
    parts = ["uv run damai-buy"]
    if cfg.keyword:
        parts.append(f'--artist "{cfg.keyword}"')
    if cfg.city:
        parts.append(f'--city "{cfg.city}"')
    if cfg.date:
        parts.append(f'--date "{cfg.date}"')
    if len(cfg.effective_prices) > 1:
        parts.append(f'--prices "{",".join(cfg.effective_prices)}"')
    elif cfg.price:
        parts.append(f'--price "{cfg.price}"')
    if cfg.users and not (len(cfg.users) == 1 and cfg.users[0] == "Attendee1"):
        parts.append(f'--users "{",".join(cfg.users)}"')
    parts.append("--blind-turbo --preset-users")
    return " ".join(parts)


def run_preflight_assist(
    *,
    config_path: str | Path | None = None,
    serial: str | None = None,
    keyword: str | None = None,
    city: str | None = None,
    date: str | None = None,
    price: str | None = None,
    prices: list[str] | None = None,
    users: list[str] | None = None,
    probe_ui: bool = True,
    list_devices_fn: Callable[[], list[DeviceInfo]] = list_devices,
    is_pkg_installed_fn: Callable[[str, str], bool] = is_package_installed,
    clock_sync_fn: Callable[[], Any] | None = None,
    timing_probe_fn: Callable[[str], DeviceTimingProbe | None] = probe_device_timing,
    network_risk_fn: Callable[[str], list[str]] = probe_device_network_risks,
    ui_risk_fn: Callable[[str, str], list[str]] = probe_device_ui_risks,
    ui_probe_fn: Callable[[str], str] | None = None,
) -> AssistReport:
    """
    执行零 ADB 注入赛前只读体检，返回结构化 `AssistReport`。
    所有外部设备与网络探针均支持依赖注入，便于离线单测完整验证。
    """
    items: list[AssistCheckItem] = []
    metrics: dict[str, Any] = {"zero_adb_injection": True}

    # 1. 配置文件与选档策略自检
    cfg: TicketConfig | None = None
    try:
        cfg_target = Path(config_path) if config_path is not None else DEFAULT_CONFIG_PATH
        cfg = load_config(cfg_target)
        orig_kw = cfg.keyword
        if keyword is not None:
            new_kw = keyword.strip()
            if new_kw != orig_kw:
                # 切换演出时自动清理 config.jsonc 遗留的旧城市、旧日期与旧票档列表，防止推荐命令串场
                if city is None:
                    cfg.city = ""
                if date is None:
                    cfg.date = ""
                    cfg.date_index = None
                if prices is None:
                    cfg.prices = []
                    cfg.price_indices = []
            cfg.keyword = new_kw
        if city is not None:
            cfg.city = city.strip()
        if date is not None:
            cfg.date = date.strip()
        if price is not None or prices is not None:
            # 覆盖票档时清除旧配置遗留的索引列表与未指定时的旧多档列表，确保单/多档风险评估准确
            cfg.price_index = None
            cfg.price_indices = []
            if price is not None and prices is None:
                cfg.prices = []
        if price is not None:
            cfg.price = price.strip()
        if prices is not None:
            cleaned_prices = [p.strip() for p in prices if p.strip()]
            cfg.prices = cleaned_prices
            if price is None and cleaned_prices:
                cfg.price = cleaned_prices[0]
        if users is not None:
            cfg.users = [u.strip() for u in users if u.strip()]
        cfg.validate()

        policy_warnings: list[str] = []
        if not cfg.users or (len(cfg.users) == 1 and cfg.users[0] == "Attendee1"):
            policy_warnings.append("观演人仍为占位符或未配置")
        has_multi_price = (
            len(cfg.effective_prices) > 1
            or len(cfg.effective_price_indices) > 1
            or cfg.fallback_any_price
        )
        if not has_multi_price:
            amt = extract_price_amount(cfg.price)
            if amt is not None and amt <= 500:
                policy_warnings.append(f"仅配单一低价档({cfg.price})，热门场次极易秒罄")
            else:
                policy_warnings.append("仅配单一票档且未开启多档顺延")
        if cfg.sku_standby:
            policy_warnings.append("已开启 sku_standby（新版建议停在详情页零点瞬击更稳）")

        if policy_warnings:
            items.append(
                AssistCheckItem(
                    name="配置与选档策略",
                    status="WARN",
                    summary="；".join(policy_warnings),
                    suggestion="建议补充 1~2 个中档备选票档（--prices），并确保观演人与大麦账号内一致。",
                )
            )
        else:
            items.append(
                AssistCheckItem(
                    name="配置与选档策略",
                    status="PASS",
                    summary=f"目标={cfg.keyword or '(当前演出)'} | 备选票档={len(cfg.effective_prices)}个 | 观演人={len(cfg.users)}位",
                )
            )
    except Exception as exc:
        items.append(
            AssistCheckItem(
                name="配置与选档策略",
                status="FAIL",
                summary=f"配置加载或校验失败：{exc}",
                suggestion="请检查 damai_appium/config.jsonc 语法与必填字段。",
            )
        )

    eff_serial_arg = serial or (cfg.device_serial if cfg is not None else None)
    target_pkg = cfg.package_name if cfg is not None else "cn.damai"

    # 2. Android 真机与大麦安装只读检查
    target_dev: DeviceInfo | None = None
    try:
        devices = list_devices_fn()
        target_dev, dev_err = _select_online_device(devices, eff_serial_arg)
    except Exception as exc:
        target_dev = None
        dev_err = f"ADB 枚举设备失败：{exc}"

    if target_dev is None:
        items.append(
            AssistCheckItem(
                name="设备与大麦安装",
                status="FAIL",
                summary=dev_err,
                suggestion="请确认数据线支持传输文件、开启「USB 调试」并点击手机弹窗「允许」。",
            )
        )
        return AssistReport(
            items=items,
            metrics=metrics,
            manual_checklist=_build_manual_checklist(),
            recommended_command=_build_recommended_command(cfg) if cfg is not None else "",
        )

    metrics["device_serial"] = target_dev.serial
    is_wireless = "._adb-tls-connect." in target_dev.serial or ":" in target_dev.serial
    installed = is_pkg_installed_fn(target_dev.serial, target_pkg)
    if not installed:
        items.append(
            AssistCheckItem(
                name="设备与大麦安装",
                status="FAIL",
                summary=f"设备 {target_dev.serial} 未安装 {target_pkg}",
                suggestion="请先在手机安装官方版大麦 App 并提前完成登录与实名观演人绑定。",
            )
        )
    elif is_wireless:
        items.append(
            AssistCheckItem(
                name="设备与大麦安装",
                status="WARN",
                summary=f"已通过无线调试连接 {target_dev.serial}（{target_dev.model or 'Android'}）且已安装 {target_pkg}",
                suggestion="无线 ADB 延迟抖动较大，高热度场次建议改用 USB 有线连接或体检后关闭无线调试手抢。",
            )
        )
    else:
        items.append(
            AssistCheckItem(
                name="设备与大麦安装",
                status="PASS",
                summary=f"USB 有线直连就绪：{target_dev.serial}（{target_dev.model or 'Android'}）| 已安装 {target_pkg}",
            )
        )

    # 3. MTOP 服务器毫秒校时与手机时钟漂移检查
    sync_res = None
    try:
        if clock_sync_fn is not None:
            sync_res = clock_sync_fn()
        else:
            sync_res = ServerClock().sync(samples=4, warmup=1, timeout=2.0)
        metrics["clock_offset_ms"] = sync_res.offset_ms
        metrics["clock_rtt_ms"] = sync_res.min_rtt_ms
    except Exception as exc:
        items.append(
            AssistCheckItem(
                name="MTOP 服务器与手机对时",
                status="WARN",
                summary=f"无法连接大麦校时接口：{exc}",
                suggestion="请检查当前电脑网络是否通畅，避免开代理导致校时失准。",
            )
        )

    if sync_res is not None:
        timing = None
        try:
            timing = timing_probe_fn(target_dev.serial)
        except Exception:
            timing = None
        if timing is not None and timing.phone_offset_vs_local_ms is not None:
            phone_vs_server_ms = round(timing.phone_offset_vs_local_ms - sync_res.offset_ms, 1)
            metrics["phone_clock_drift_ms"] = phone_vs_server_ms
            metrics["adb_oneway_ms"] = timing.oneway_ms
            abs_drift = abs(phone_vs_server_ms)
            if abs_drift <= 30.0:
                items.append(
                    AssistCheckItem(
                        name="MTOP 服务器与手机对时",
                        status="PASS",
                        summary=f"手机与大麦服务器偏差 {phone_vs_server_ms:+.1f}ms（<=30ms 优秀）| MTOP Min-RTT {sync_res.min_rtt_ms:.1f}ms",
                    )
                )
            elif abs_drift <= 80.0:
                items.append(
                    AssistCheckItem(
                        name="MTOP 服务器与手机对时",
                        status="WARN",
                        summary=f"手机与大麦服务器偏差 {phone_vs_server_ms:+.1f}ms（建议控制在 ±30ms 内）",
                        suggestion="可在手机设置中重新开关一次「自动设置时间」或开关飞行模式触发 NTP 刷新。",
                    )
                )
            else:
                items.append(
                    AssistCheckItem(
                        name="MTOP 服务器与手机对时",
                        status="FAIL",
                        summary=f"手机与大麦服务器偏差达 {phone_vs_server_ms:+.1f}ms（>80ms，极易导致首击提前落空或晚点）",
                        suggestion="请立即重新开关手机「自动设置时间」或开关飞行模式校时后再测。",
                    )
                )
        else:
            items.append(
                AssistCheckItem(
                    name="MTOP 服务器与手机对时",
                    status="WARN",
                    summary=f"服务器对时成功（Min-RTT {sync_res.min_rtt_ms:.1f}ms），但未能读取手机系统时钟",
                    suggestion="建议在手机设置中确认已开启「自动设置时间」。",
                )
            )

    # 4. 网络通道与 XQUIC 加速只读检查
    net_risks = network_risk_fn(target_dev.serial)
    metrics["network_risk_count"] = len(net_risks)
    if net_risks:
        items.append(
            AssistCheckItem(
                name="网络通道与 XQUIC 加速",
                status="FAIL",
                summary=" | ".join(net_risks),
                suggestion="请关闭手机系统 HTTP 代理与 VPN（tun/wg/ppp），保障大麦 HTTP/3 XQUIC 直连速度并降低风控标记。",
            )
        )
    else:
        items.append(
            AssistCheckItem(
                name="网络通道与 XQUIC 加速",
                status="PASS",
                summary="未检测到系统全局代理或活跃 VPN 隧道，大麦 XQUIC(HTTP/3) 通道畅通",
            )
        )

    # 5. 手机界面稳定性与无障碍冲突只读检查
    ui_risks = ui_risk_fn(target_dev.serial, target_pkg)
    metrics["ui_risk_count"] = len(ui_risks)
    if ui_risks:
        has_severe_ui = any(
            kw in msg for msg in ui_risks for kw in ("熄屏", "锁屏", "悬浮小窗", "分屏", "画中画")
        )
        items.append(
            AssistCheckItem(
                name="界面焦点与无障碍冲突",
                status="FAIL" if has_severe_ui else "WARN",
                summary=" | ".join(ui_risks),
                suggestion="请解锁亮屏、关闭所有悬浮窗/分屏，并暂时关闭 GKD/AutoJS 等跳广告无障碍服务。",
            )
        )
    else:
        items.append(
            AssistCheckItem(
                name="界面焦点与无障碍冲突",
                status="PASS",
                summary="屏幕已亮起解锁、大麦独占全屏且未检测到高风险无障碍服务占用",
            )
        )

    # 6. 可选只读页面层级核查（绝不点击/滑动/按键）
    if probe_ui:
        probe_fn = ui_probe_fn or _default_readonly_ui_probe
        try:
            xml_str = probe_fn(target_dev.serial)
            nodes = parse_hierarchy_xml(xml_str)
            state = detect_page_state(nodes)
            title = get_show_title(nodes)
            waitlist_node = is_sku_waitlist_available(nodes)
            metrics["page_state"] = state.value
            if title:
                metrics["show_title"] = title
            if waitlist_node is not None:
                metrics["waitlist_available"] = True

            kw = cfg.keyword.strip() if cfg is not None else ""
            tokens = [t.lower() for t in kw.split() if t.strip()]
            title_mismatch = bool(
                tokens and title and title not in ("专属推荐", "动态") and not all(t in title.lower() for t in tokens)
            )
            waitlist_tag = " | 发现官方【候补购票】入口" if waitlist_node is not None else ""
            if title_mismatch:
                items.append(
                    AssistCheckItem(
                        name="当前大麦页面只读核查",
                        status="FAIL",
                        summary=f"当前演出『{title}』与配置目标『{kw}』不符{waitlist_tag}",
                        suggestion="请切回目标演出的详情页，避免抢错演出。",
                    )
                )
            elif state == PageState.HOME_OR_MINE_PAGE:
                items.append(
                    AssistCheckItem(
                        name="当前大麦页面只读核查",
                        status="WARN",
                        summary=f"当前停留在首页/我的页面（{state.value}）",
                        suggestion="开抢前 1~2 分钟请手动打开目标演出详情页，并确认已在「抢票攻略」预填场次/票档/观演人。",
                    )
                )
            else:
                items.append(
                    AssistCheckItem(
                        name="当前大麦页面只读核查",
                        status="PASS",
                        summary=f"页面={state.value} | 演出={title or '(当前页面)'}{waitlist_tag}",
                    )
                )
        except Exception as exc:
            items.append(
                AssistCheckItem(
                    name="当前大麦页面只读核查",
                    status="WARN",
                    summary=f"只读页面抓树失败（已跳过）：{exc}",
                    suggestion="若提示 UiAutomation 冲突，请先关闭 GKD 特权模式后再重试。",
                )
            )

    return AssistReport(
        items=items,
        metrics=metrics,
        manual_checklist=_build_manual_checklist(),
        recommended_command=_build_recommended_command(cfg) if cfg is not None else "",
    )


def format_assist_report(report: AssistReport) -> str:
    """将 `AssistReport` 格式化为简洁可读的中文控制台体检报告。"""
    icon_map = {"PASS": "✅", "WARN": "⚠️ ", "FAIL": "❌"}
    lines = [
        "=" * 62,
        "🛡️  大麦零 ADB 注入赛前只读体检报告（damai-assist）",
        "=" * 62,
    ]
    for idx, item in enumerate(report.items, start=1):
        icon = icon_map.get(item.status, "•")
        lines.append(f"[{idx}/{len(report.items)}] {icon} {item.name} [{item.status}]：{item.summary}")
        if item.suggestion:
            lines.append(f"      -> 建议：{item.suggestion}")

    lines.append("-" * 62)
    lines.append("📋 纯人工零风控收尾清单（不依赖任何自动化注入）：")
    for step in report.manual_checklist:
        lines.append(f"   {step}")

    if report.recommended_command:
        lines.append("-" * 62)
        lines.append("⚡ 若改用自动化极速引擎，推荐命令：")
        lines.append(f"   {report.recommended_command}")

    lines.append("=" * 62)
    if report.has_fail:
        lines.append("❌ 体检存在阻断项（FAIL），请按上述建议修复后再开抢。")
    elif report.has_warn:
        lines.append("⚠️  体检已通过基础检查但含优化提醒（WARN），建议按需调整。")
    else:
        lines.append("✅ 全部赛前体检项通过！高热度场次可直接拔线关闭 USB 调试手抢。")
    return "\n".join(lines)
