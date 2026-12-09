# -*- coding: UTF-8 -*-
"""
大麦 App 环境体检与真机界面控件探测工具。

用于：
1. 在开抢前验证 Python、ADB、Android 真机授权、大麦安装与配置有效性；
2. 抓取真机当前大麦界面 XML 并总结演出标题、场次、票价索引（含缺货登记标记）与底部单价。
"""

from __future__ import annotations

import platform
from pathlib import Path
from typing import Any

from damai_appium.clock import ServerClock
from damai_appium.config import DEFAULT_CONFIG_PATH, TicketConfig, load_config
from damai_appium.device import (
    connect_u2,
    is_package_installed,
    list_devices,
    probe_device_network_risks,
    probe_device_timing,
    probe_device_ui_risks,
    resolve_adb_path,
)
from damai_appium.matcher import (
    DEFAULT_PERFORM_CONTAINER_ID,
    DEFAULT_PRICE_CONTAINER_ID,
    detect_page_state,
    fast_dump_hierarchy,
    get_container_clickable_items,
    get_selected_bottom_price,
    get_show_title,
    parse_hierarchy_xml,
)
from damai_appium.vision import ocr_recognize_nodes


def summarize_hierarchy(xml_str: str) -> dict[str, Any]:
    """
    从界面 XML 中提取结构化排查信息（纯函数，无真机依赖）。

    Returns:
        包含页面状态、演出标题、底部实测单价、场次节点（直接可点击子项）、
        票档节点（直接可点击子项，含缺货标记）与关键按钮的字典。
    """
    nodes = parse_hierarchy_xml(xml_str)
    state = detect_page_state(nodes)
    show_title = get_show_title(nodes)
    bottom_price = get_selected_bottom_price(nodes)

    date_nodes = get_container_clickable_items(nodes, DEFAULT_PERFORM_CONTAINER_ID)
    price_nodes = get_container_clickable_items(nodes, DEFAULT_PRICE_CONTAINER_ID)

    date_items: list[dict[str, Any]] = [
        {
            "index": n.index,
            "text": n.text,
            "content_desc": n.content_desc,
            "subtree_text": n.subtree_text,
            "unavailable": n.is_unavailable,
            "selected": n.selected,
            "bounds": n.bounds,
        }
        for n in date_nodes
    ]

    price_items: list[dict[str, Any]] = [
        {
            "index": n.index,
            "text": n.text,
            "content_desc": n.content_desc,
            "subtree_text": n.subtree_text,
            "unavailable": n.is_unavailable,
            "clickable": n.clickable,
            "enabled": n.enabled,
            "bounds": n.bounds,
        }
        for n in price_nodes
    ]

    key_buttons: list[dict[str, Any]] = []
    for node in nodes:
        txt = node.combined_text
        if txt and any(kw in txt for kw in ("购买", "预订", "预约", "确定", "提交", "付款", "支付", "元")):
            if len(txt) <= 40:
                key_buttons.append(
                    {
                        "text": txt,
                        "resource_id": node.resource_id,
                        "clickable": node.clickable,
                        "bounds": node.bounds,
                    }
                )

    return {
        "page_state": state.value,
        "show_title": show_title,
        "selected_bottom_price": bottom_price,
        "total_nodes": len(nodes),
        "date_items": date_items,
        "price_items": price_items,
        "key_buttons": key_buttons,
    }


def run_env_check(config_path: str | Path | None = None) -> int:
    """
    执行运行环境全面体检并输出中文诊断结果。

    Returns:
        0 表示全部关键项就绪；1 表示存在未就绪项（如未连接手机）。
    """
    print("=" * 54)
    print("🔍 大麦 App 手机端抢票环境体检")
    print("=" * 54)

    all_ok = True

    # 1. Python 版本
    print(f"[1/5] Python 版本：{platform.python_version()} ({platform.system()})")

    # 2. ADB 路径
    adb_path = resolve_adb_path()
    if adb_path:
        print(f"[2/5] ADB 工具：✅ 已就绪 -> {adb_path}")
    else:
        print("[2/5] ADB 工具：❌ 未找到 adb，请确认 adbutils 或 Android Platform Tools 已安装")
        all_ok = False

    # 3. 配置文件校验
    cfg_target = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    cfg: TicketConfig | None = None
    try:
        cfg = load_config(cfg_target)
        print(f"[3/5] 配置文件：✅ 校验通过 -> {cfg_target}")
        print(
            f"      目标参数：表演者={cfg.keyword or '(当前打开的演出)'} | 城市={cfg.city or '(未限制)'} | 日期={cfg.date or '(未限制)'} | "
            f"票档={cfg.price or f'index={cfg.price_index}'} | "
            f"观演人={','.join(cfg.users) or '(未设置)'} ({cfg.effective_ticket_count}张) | "
            f"付款停手={'提交后进入收银台停手' if cfg.if_commit_order else '停在提交订单前'}"
        )
    except Exception as exc:
        print(f"[3/5] 配置文件：❌ {exc}")
        all_ok = False

    # 4. Android 真机与大麦 App 检查
    try:
        devices = list_devices()
    except Exception as exc:
        print(f"[4/5] 设备连接：❌ ADB 服务连接失败：{exc}")
        return 1

    if not devices:
        print("[4/5] 设备连接：❌ 未检测到已连接的 Android 设备")
        print("      排查指引：")
        print("      1) 手机打开「开发者选项 -> USB 调试」并接入数据线；")
        print("      2) 在手机弹窗点击「允许 USB 调试」；")
        print("      3) 重新运行 `uv run damai-check` 验证。")
        return 1

    online_devices = [d for d in devices if d.state == "device"]
    damai_installed_on_online = False
    for d in devices:
        pkg_status = "未检查"
        if d.state == "device":
            pkg = cfg.package_name if cfg else "cn.damai"
            installed = is_package_installed(d.serial, pkg)
            pkg_status = f"已安装 {pkg}" if installed else f"未安装 {pkg}"
            if installed:
                damai_installed_on_online = True
        print(
            f"[4/5] 发现设备：{d.serial} | 状态={d.state} | "
            f"机型={d.model or '未知'} | Android={d.android_version or '未知'} | {pkg_status}"
        )

    if not online_devices or not damai_installed_on_online:
        all_ok = False
    elif online_devices:
        target_pkg = cfg.package_name if cfg else "cn.damai"
        for risk_msg in probe_device_network_risks(online_devices[0].serial):
            print(f"      ⚠️  网络加速提醒：{risk_msg}")
        for ui_msg in probe_device_ui_risks(online_devices[0].serial, target_pkg):
            print(f"      ⚠️  UI 稳定性提醒：{ui_msg}")

    # 5. 大麦服务器对时（不阻塞总体通过，失败仅告警）
    try:
        sync_res = ServerClock().sync(samples=3, warmup=1, timeout=2.0)
        print(
            f"[5/5] 服务器对时：✅ {sync_res.source} | 偏移={sync_res.offset_ms:+.1f}ms | "
            f"Min RTT={sync_res.min_rtt_ms:.1f}ms | 建议提前量={sync_res.recommended_lead_ms}ms"
        )
        if online_devices:
            try:
                timing = probe_device_timing(online_devices[0].serial)
            except Exception:
                timing = None
            if timing is not None:
                print(
                    f"      📱 ADB 通道延迟：最小RTT {timing.min_rtt_ms:.1f}ms | "
                    f"单程估算 {timing.oneway_ms:.1f}ms"
                )
                if timing.phone_offset_vs_local_ms is not None:
                    phone_vs_server_ms = round(timing.phone_offset_vs_local_ms - sync_res.offset_ms, 1)
                    print(f"      🕒 手机与大麦服务器时钟差：{phone_vs_server_ms:+.1f}ms")
                    if abs(phone_vs_server_ms) > 80.0:
                        print(
                            f"      ⚠️  手机与大麦服务器时钟差达 {phone_vs_server_ms:+.1f}ms（>80ms），"
                            "建议赛前重新开关一次手机「自动设置时间」或飞行模式刷新对时！"
                        )
    except Exception as exc:
        print(f"[5/5] 服务器对时：⚠️ 暂时无法连接大麦校时接口（将回退本地时钟）：{exc}")

    print("=" * 54)
    print("✅ 环境就绪，可运行 `uv run damai-buy --dry-run` 演练！" if all_ok else "⚠️  尚有待处理项，请根据上述提示排查。")
    return 0 if all_ok else 1


def run_inspect(serial: str | None = None, output_xml: str | Path | None = None) -> int:
    """
    连接真机并抓取当前大麦 App 页面层级结构，辅助确认新版控件 ID、缺货标签与票价索引。
    """
    driver = connect_u2(serial)
    xml_str = fast_dump_hierarchy(driver)

    if output_xml:
        out_path = Path(output_xml)
        out_path.write_text(xml_str, encoding="utf-8")
        print(f"📄 已保存当前界面 XML 至：{out_path}")

    summary = summarize_hierarchy(xml_str)
    nodes = parse_hierarchy_xml(xml_str)
    ocr_date_map: dict[int, str] = {}
    ocr_price_map: dict[int, str] = {}
    if summary["date_items"] and all(not it["text"] for it in summary["date_items"]):
        ocr_date_map = ocr_recognize_nodes(driver, get_container_clickable_items(nodes, DEFAULT_PERFORM_CONTAINER_ID))
    if summary["price_items"] and all(not it["text"] for it in summary["price_items"]):
        ocr_price_map = ocr_recognize_nodes(driver, get_container_clickable_items(nodes, DEFAULT_PRICE_CONTAINER_ID))

    print("=" * 54)
    print(f"🔎 页面状态识别：{summary['page_state']}（共 {summary['total_nodes']} 个控件节点）")
    if summary["show_title"]:
        print(f"🎤 当前演出：{summary['show_title']}")
    if summary["selected_bottom_price"] is not None:
        print(f"💰 底部当前单价 (tv_price)：¥{summary['selected_bottom_price']:g}")

    if summary["date_items"]:
        print("\n📅 场次容器直接可点击节点：")
        for item in summary["date_items"]:
            status_tag = "缺货/不可用" if item["unavailable"] else "可选"
            sub = f" | 子树标签='{item['subtree_text']}'" if item["subtree_text"] else ""
            ocr_s = f" | OCR='{ocr_date_map[item['index']]}'" if item["index"] in ocr_date_map else ""
            print(
                f"  - index={item['index']} | [{status_tag}] | text='{item['text']}'{sub}{ocr_s} | "
                f"selected={item['selected']} | bounds={item['bounds']}"
            )

    if summary["price_items"]:
        print("\n🎫 票档容器直接可点击节点（已过滤中间容器，可直接对应 price_index）：")
        for item in summary["price_items"]:
            status_tag = "❌ 缺货登记/售罄" if item["unavailable"] else "✅ 可选"
            sub = f" | 子树标签='{item['subtree_text']}'" if item["subtree_text"] else ""
            ocr_s = f" | OCR='{ocr_price_map[item['index']]}'" if item["index"] in ocr_price_map else ""
            print(
                f"  - index={item['index']} | [{status_tag}] | text='{item['text']}'{sub}{ocr_s} | "
                f"bounds={item['bounds']}"
            )

    if summary["key_buttons"]:
        print("\n🔘 关键文本/按钮（最多展示前 20 条）：")
        for btn in summary["key_buttons"][:20]:
            print(f"  - '{btn['text']}' | id={btn['resource_id'] or '(无)'} | clickable={btn['clickable']}")

    print("=" * 54)
    return 0
