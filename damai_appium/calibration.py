# -*- coding: UTF-8 -*-
"""
大麦 App 离线预校准模块（零 OCR 开抢基础）。

核心职责：
1. 在非抢票时间运行 `uv run damai-calibrate`，读取真机当前页面（详情页 / 选票页 / 确认订单页），
   自动识别或读取隐藏文本场次与票档索引及全部可点击控件像素坐标，增量落盘至 `.damai_calibration.json`；
2. 在极速模式或 `--blind-turbo` 盲打极速档开抢时，直接按演出/城市/日期/票档匹配并复用校准档案，
   彻底跳过开抢热路径的 OCR 识别耗时与多轮抓树开销；
3. 严禁向校准文件中保存任何观演人真实姓名或敏感证件信息。
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from damai_appium.config import load_config
from damai_appium.device import connect_u2
from damai_appium.matcher import (
    DEFAULT_PERFORM_CONTAINER_ID,
    DEFAULT_PRICE_CONTAINER_ID,
    PageState,
    UiNode,
    detect_page_state,
    extract_price_amount,
    fast_dump_hierarchy,
    find_best_date_node,
    find_best_price_node,
    get_container_clickable_items,
    get_show_title,
    get_viewport_size,
    is_sku_in_reserve_mode,
    is_sku_unlocked_for_purchase,
    parse_hierarchy_xml,
)
from damai_appium.vision import capture_screenshot, enrich_container_nodes_with_ocr, ocr_recognize_nodes

DEFAULT_CALIBRATION_PATH = Path(__file__).resolve().parent / ".damai_calibration.json"


def _normalize_xy(val: Any) -> tuple[int, int] | None:
    """将 JSON 中的 [x, y] 或元组安全规整为二元整数坐标。"""
    if isinstance(val, (list, tuple)) and len(val) == 2:
        try:
            return int(val[0]), int(val[1])
        except (TypeError, ValueError):
            return None
    return None


@dataclass
class CalibrationProfile:
    """单场演出的预校准索引与热区坐标档案（绝不包含用户个人身份信息）。"""

    show_key: str
    show_title: str = ""
    city: str = ""
    date: str = ""
    date_index: int | None = None
    price: str = ""
    price_index: int | None = None
    buy_xy: tuple[int, int] | None = None
    date_xy: tuple[int, int] | None = None
    price_xy: tuple[int, int] | None = None
    plus_xy: tuple[int, int] | None = None
    confirm_xy: tuple[int, int] | None = None
    user_xy: tuple[int, int] | None = None
    submit_xy: tuple[int, int] | None = None
    viewport: tuple[int, int] | None = None
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        """序列化为可安全写入 JSON 的字典。"""
        data = asdict(self)
        for key in ("buy_xy", "date_xy", "price_xy", "plus_xy", "confirm_xy", "user_xy", "submit_xy", "viewport"):
            if data[key] is not None:
                data[key] = [int(data[key][0]), int(data[key][1])]
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CalibrationProfile":
        """从 JSON 字典反序列化 CalibrationProfile，兼容缺失字段。"""
        vp_raw = _normalize_xy(data.get("viewport"))
        vp = vp_raw if (vp_raw is not None and vp_raw[0] > 0 and vp_raw[1] > 0) else None
        return cls(
            show_key=str(data.get("show_key") or "").strip(),
            show_title=str(data.get("show_title") or "").strip(),
            city=str(data.get("city") or "").strip(),
            date=str(data.get("date") or "").strip(),
            date_index=int(data["date_index"]) if data.get("date_index") is not None else None,
            price=str(data.get("price") or "").strip(),
            price_index=int(data["price_index"]) if data.get("price_index") is not None else None,
            buy_xy=_normalize_xy(data.get("buy_xy")),
            date_xy=_normalize_xy(data.get("date_xy")),
            price_xy=_normalize_xy(data.get("price_xy")),
            plus_xy=_normalize_xy(data.get("plus_xy")),
            confirm_xy=_normalize_xy(data.get("confirm_xy")),
            user_xy=_normalize_xy(data.get("user_xy")),
            submit_xy=_normalize_xy(data.get("submit_xy")),
            viewport=vp,
            updated_at=str(data.get("updated_at") or "").strip(),
        )


def make_show_key(keyword: str = "", city: str = "", show_title: str = "") -> str:
    """生成用于索引校准档案的唯一 key：优先 `keyword|city`，否则回落到演出完整标题。"""
    kw = keyword.strip().lower()
    ct = city.strip().lower()
    if kw:
        return f"{kw}|{ct}"
    title = show_title.strip().lower()
    if title:
        return f"{title}|{ct}" if ct else title
    return f"default|{ct}" if ct else "default"


def load_calibration_store(path: Path | None = None) -> dict[str, CalibrationProfile]:
    """读取本地校准档案字典；文件不存在或格式损坏时安全返回空字典。"""
    target_path = path if path is not None else DEFAULT_CALIBRATION_PATH
    if not target_path.exists():
        return {}
    try:
        raw = json.loads(target_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    store: dict[str, CalibrationProfile] = {}
    for key, val in raw.items():
        if isinstance(val, dict):
            prof = CalibrationProfile.from_dict(val)
            if not prof.show_key:
                prof.show_key = str(key)
            store[str(key)] = prof
    return store


def merge_calibration_profile(
    existing: CalibrationProfile | None,
    incoming: CalibrationProfile,
) -> CalibrationProfile:
    """增量合并两份档案：仅用 incoming 中非空字段更新 existing；若屏幕分辨率变更则丢弃旧分辨率坐标。"""
    if existing is None:
        return CalibrationProfile.from_dict(incoming.to_dict())

    merged = CalibrationProfile.from_dict(existing.to_dict())
    merged.show_key = incoming.show_key or existing.show_key
    for attr in ("show_title", "city", "date", "price", "updated_at"):
        val = getattr(incoming, attr)
        if val:
            setattr(merged, attr, val)

    xy_attrs = ("buy_xy", "date_xy", "price_xy", "plus_xy", "confirm_xy", "user_xy", "submit_xy")
    vp_changed = bool(
        existing.viewport is not None
        and incoming.viewport is not None
        and existing.viewport != incoming.viewport
    )
    if vp_changed:
        # 更换不同分辨率设备时，严禁保留旧设备的像素坐标，仅沿用或更新索引与新分辨率坐标
        for attr in ("date_index", "price_index"):
            val = getattr(incoming, attr)
            if val is not None:
                setattr(merged, attr, val)
        for attr in xy_attrs:
            setattr(merged, attr, getattr(incoming, attr))
        merged.viewport = incoming.viewport
        return merged

    for attr in ("date_index", "price_index", *xy_attrs):
        val = getattr(incoming, attr)
        if val is not None:
            setattr(merged, attr, val)
    if incoming.viewport is not None:
        merged.viewport = incoming.viewport
    return merged


def is_valid_submit_xy(
    xy: tuple[int, int] | None,
    viewport: tuple[int, int] | None = None,
) -> bool:
    """校验确认订单页“立即提交”坐标是否落在右下角合法安全热区内，防异分辨率误击。"""
    if xy is None or xy[0] <= 0 or xy[1] <= 0:
        return False
    if viewport is not None and viewport[0] > 0 and viewport[1] > 0:
        vw, vh = viewport
        if xy[0] < int(vw * 0.65) or xy[1] < int(vh * 0.85):
            return False
    return True


def find_latest_valid_submit_xy(
    store: dict[str, CalibrationProfile],
    viewport: tuple[int, int] | None = None,
) -> tuple[tuple[int, int], str] | None:
    """
    从全库校准档案中筛选最近一次有效的确认页提交坐标 `submit_xy`（同机同布局可跨演出安全复用）。
    按 `updated_at` 降序（同时间戳按逆序优先取最新录入）检索，并校验分辨率一致性与右下角热区；
    兼容历史无 `viewport` 字段的旧档案。
    """
    if not store:
        return None
    has_valid_vp = viewport is not None and viewport[0] > 0 and viewport[1] > 0
    candidates = []
    for idx, prof in enumerate(store.values()):
        if not is_valid_submit_xy(prof.submit_xy, viewport):
            continue
        if has_valid_vp and prof.viewport is not None and prof.viewport != viewport:
            continue
        candidates.append((prof.updated_at or "", idx, prof))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    _, _, best = candidates[0]
    assert best.submit_xy is not None
    return best.submit_xy, best.show_key


def save_calibration_profile(
    profile: CalibrationProfile,
    path: Path | None = None,
) -> CalibrationProfile:
    """读取现有档案、合并目标演出增量数据并写回磁盘。"""
    target_path = path if path is not None else DEFAULT_CALIBRATION_PATH
    if not profile.updated_at:
        profile.updated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    store = load_calibration_store(target_path)
    merged = merge_calibration_profile(store.get(profile.show_key), profile)
    store[merged.show_key] = merged
    target_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {k: v.to_dict() for k, v in store.items()}
    target_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return merged


def _price_conflicts(stored_price: str, wanted_price: str) -> bool:
    """判断两份票档描述是否明显冲突（数字金额不一致或核心分区词相反）。"""
    sp = stored_price.strip()
    wp = wanted_price.strip()
    if not sp or not wp:
        return False
    sa = extract_price_amount(sp)
    wa = extract_price_amount(wp)
    if sa is not None and wa is not None and abs(sa - wa) > 0.01:
        return True
    for area in ("看台", "内场", "VIP", "包厢", "亲子"):
        if area in wp and any(other in sp for other in ("看台", "内场", "VIP", "包厢", "亲子") if other != area):
            if area not in sp:
                return True
    return False


def _sanitize_profile_for_request(
    prof: CalibrationProfile,
    *,
    date: str,
    price: str,
) -> CalibrationProfile | None:
    """返回一份浅拷贝并清理与本次请求 date/price 明显冲突的字段，避免换档位时点错旧坐标。"""
    clean = CalibrationProfile.from_dict(prof.to_dict())
    if date.strip() and clean.date and date.strip() != clean.date.strip():
        clean.date_index = None
        clean.date_xy = None
        clean.date = ""
    if _price_conflicts(clean.price, price):
        clean.price_index = None
        clean.price_xy = None
        clean.price = ""
    if not any(
        [
            clean.buy_xy,
            clean.date_xy,
            clean.price_xy,
            clean.confirm_xy,
            clean.submit_xy,
            clean.date_index is not None,
            clean.price_index is not None,
        ]
    ):
        return None
    return clean


def find_matching_profile(
    store: dict[str, CalibrationProfile],
    *,
    keyword: str = "",
    city: str = "",
    date: str = "",
    price: str = "",
    show_title: str = "",
) -> CalibrationProfile | None:
    """按表演者/城市/标题从离线校准仓库检索最匹配的档案，并自动过滤冲突日期或价位字段。"""
    if not store:
        return None

    direct_key = make_show_key(keyword=keyword, city=city, show_title=show_title)
    if direct_key in store:
        return _sanitize_profile_for_request(store[direct_key], date=date, price=price)

    kw = keyword.strip().lower()
    ct = city.strip().lower()
    st = show_title.strip().lower()

    best_score = -1
    best_prof: CalibrationProfile | None = None
    for prof in store.values():
        score = 0
        p_key = prof.show_key.lower()
        p_title = prof.show_title.lower()
        p_city = prof.city.lower()
        if ct and p_city:
            if ct != p_city:
                continue
            score += 2
        if kw and (kw in p_key or kw in p_title):
            score += 5
        elif st and p_title and (st in p_title or p_title in st):
            score += 4
        if score > best_score:
            best_score = score
            best_prof = prof

    if best_prof is not None and best_score >= 4:
        return _sanitize_profile_for_request(best_prof, date=date, price=price)
    return None


def _pick_first(nodes: list[UiNode], *, resource_ids: tuple[str, ...] = (), texts: tuple[str, ...] = ()) -> UiNode | None:
    """在校准抓取阶段按 resource-id 或精准文本定位控件。"""
    for n in nodes:
        if n.enabled and n.bounds is not None and resource_ids and n.resource_id in resource_ids:
            return n
    for t in texts:
        for n in nodes:
            if n.enabled and n.bounds is not None and (n.text.strip() == t or n.content_desc.strip() == t):
                return n
    return None


def run_calibrate(
    *,
    config_path: str | None = None,
    serial: str | None = None,
    keyword: str | None = None,
    city: str | None = None,
    date: str | None = None,
    date_index: int | None = None,
    price: str | None = None,
    price_index: int | None = None,
    users: list[str] | None = None,
    calibration_path: Path | None = None,
    driver: Any | None = None,
) -> int:
    """
    连接真机采集当前大麦页面的索引与热区坐标并持久化到 `.damai_calibration.json`。
    支持从详情页 / 选票页 / 确认订单页分步多次调用增量累积。
    """
    target_cal_path = calibration_path if calibration_path is not None else DEFAULT_CALIBRATION_PATH
    cfg = load_config(config_path)
    eff_serial = serial or cfg.device_serial
    eff_keyword = (keyword if keyword is not None else cfg.keyword).strip()
    eff_city = (city if city is not None else cfg.city).strip()
    eff_date = (date if date is not None else cfg.date).strip()
    eff_price = (price if price is not None else cfg.price).strip()
    switched_show = (
        (keyword is not None and eff_keyword != cfg.keyword)
        or (city is not None and eff_city != cfg.city)
    )
    eff_date_index = (
        date_index
        if date_index is not None
        else (None if (switched_show or (date is not None and eff_date != cfg.date)) else cfg.date_index)
    )
    eff_price_index = (
        price_index
        if price_index is not None
        else (None if (switched_show or (price is not None and eff_price != cfg.price)) else cfg.price_index)
    )
    eff_users = users if users is not None else cfg.users

    drv = driver if driver is not None else connect_u2(eff_serial)
    xml_str = fast_dump_hierarchy(drv)
    nodes = parse_hierarchy_xml(xml_str)
    state = detect_page_state(nodes)
    title = get_show_title(nodes)
    vp = get_viewport_size(nodes)

    show_key = make_show_key(keyword=eff_keyword, city=eff_city, show_title=title)
    profile = CalibrationProfile(
        show_key=show_key,
        show_title=title,
        city=eff_city,
        date=eff_date,
        price=eff_price,
        viewport=vp if (vp[0] > 0 and vp[1] > 0) else None,
    )

    print("=" * 60)
    print("🎯 大麦 App 离线预校准工具（开抢 0ms OCR 基础）")
    print("=" * 60)
    print(f"当前页面状态：{state.value} | 演出标题：{title or '(未识别)'}")
    print(f"档案 Key：{show_key}")

    if state == PageState.DETAIL_PAGE:
        buy_btn = _pick_first(
            nodes,
            resource_ids=("cn.damai:id/trade_project_detail_purchase_status_bar_container_fl",),
            texts=("立即购买", "立即预订", "选座购买", "去购票"),
        )
        if buy_btn and buy_btn.center:
            profile.buy_xy = buy_btn.center
            print(f"  ✓ 已记录详情页购买按钮坐标 buy_xy={buy_btn.center}")
        else:
            print("  ! 未找到详情页底部购买按钮。")

    elif state == PageState.SKU_SELECT_PAGE:
        perform_items = get_container_clickable_items(nodes, DEFAULT_PERFORM_CONTAINER_ID)
        price_items = get_container_clickable_items(nodes, DEFAULT_PRICE_CONTAINER_ID)

        need_ocr_dates = bool(perform_items) and all(not n.combined_text for n in perform_items)
        need_ocr_prices = bool(price_items) and all(not n.combined_text for n in price_items)
        shot = capture_screenshot(drv) if (need_ocr_dates or need_ocr_prices) else None

        work_nodes = nodes
        if perform_items:
            def _scan_perform_in_cur_frame(cur_nodes: list[UiNode], cur_items: list[UiNode], cur_shot: Any | None) -> tuple[list[UiNode], UiNode | None]:
                wn = cur_nodes
                full_items = [n for n in cur_items if n.bounds is not None and (n.bounds[3] - n.bounds[1]) >= 80]
                if full_items and all(not n.combined_text for n in full_items) and cur_shot is not None:
                    ocr_dates = ocr_recognize_nodes(drv, full_items, screenshot_img=cur_shot, fast_rec_first=False)
                    wn = enrich_container_nodes_with_ocr(wn, ocr_dates, DEFAULT_PERFORM_CONTAINER_ID)
                    for idx_k, txt in sorted(ocr_dates.items()):
                        print(f"  [场次 index={idx_k}] {txt}")
                dn = find_best_date_node(wn, eff_date) if eff_date else None
                if dn is None and eff_date_index is not None:
                    dn = next((n for n in cur_items if n.index == eff_date_index), None)
                return wn, dn

            work_nodes, date_node = _scan_perform_in_cur_frame(work_nodes, perform_items, shot)
            for _ in range(2):
                if date_node is not None:
                    break
                if min(n.index for n in perform_items) == 0:
                    break
                vw, vh = get_viewport_size(nodes)
                if vw <= 0 or vh <= 0:
                    vw, vh = 1216, 2640
                if hasattr(drv, "swipe"):
                    drv.swipe(vw // 2, max(280, int(vh * 0.30)), vw // 2, min(vh - 200, int(vh * 0.78)), duration=0.12)
                    time.sleep(0.16)
                    nodes = parse_hierarchy_xml(fast_dump_hierarchy(drv))
                    perform_items = get_container_clickable_items(nodes, DEFAULT_PERFORM_CONTAINER_ID)
                    price_items = get_container_clickable_items(nodes, DEFAULT_PRICE_CONTAINER_ID)
                    shot = capture_screenshot(drv)
                    work_nodes, date_node = _scan_perform_in_cur_frame(nodes, perform_items, shot)
                else:
                    break
            if date_node is None and len(perform_items) == 1:
                date_node = perform_items[0]
            if date_node is not None:
                profile.date_index = date_node.index
                profile.date_xy = date_node.center
                print(f"  ✓ 已锁定目标场次：date_index={date_node.index}, date_xy={date_node.center}")

        def _scan_prices_in_cur_frame(
            cur_nodes: list[UiNode],
            cur_p_items: list[UiNode],
            cur_shot: Any | None,
        ) -> tuple[list[UiNode], UiNode | None, dict[int, str]]:
            wn_p = cur_nodes
            ocr_map_p: dict[int, str] = {}
            full_p_items = [n for n in cur_p_items if n.bounds is not None and (n.bounds[3] - n.bounds[1]) >= 70]
            if full_p_items and all(not n.combined_text for n in full_p_items) and cur_shot is not None:
                ocr_map_p = ocr_recognize_nodes(drv, full_p_items, screenshot_img=cur_shot, fast_rec_first=True)
                if not ocr_map_p:
                    ocr_map_p = ocr_recognize_nodes(drv, full_p_items, screenshot_img=cur_shot, fast_rec_first=False)
                if ocr_map_p:
                    wn_p = enrich_container_nodes_with_ocr(wn_p, ocr_map_p, DEFAULT_PRICE_CONTAINER_ID)
                    for idx_k, txt in sorted(ocr_map_p.items()):
                        print(f"  [票档 index={idx_k}] {txt}")
            pn = find_best_price_node(wn_p, target_price=eff_price, price_index=eff_price_index)
            if pn is None and eff_price_index is not None:
                pn = next((n for n in cur_p_items if n.index == eff_price_index), None)
            return wn_p, pn, ocr_map_p

        def _prices_need_scroll(
            cur_nodes: list[UiNode],
            cur_p_items: list[UiNode],
            cur_perf_items: list[UiNode],
            matched_pn: UiNode | None,
        ) -> bool:
            if matched_pn is not None:
                return False
            if not cur_p_items:
                return len(cur_perf_items) >= 3
            _, cur_vh = get_viewport_size(cur_nodes)
            if cur_vh <= 0:
                cur_vh = 2640
            clipped = any(
                n.bounds is not None and ((n.bounds[3] - n.bounds[1]) < 70 or n.bounds[3] >= cur_vh - 80)
                for n in cur_p_items
            )
            return clipped or len(cur_p_items) <= 2

        price_node: UiNode | None = None
        all_ocr_prices: dict[int, str] = {}
        if price_items:
            work_nodes, price_node, cur_ocr_p = _scan_prices_in_cur_frame(work_nodes, price_items, shot)
            all_ocr_prices.update(cur_ocr_p)

        for _ in range(2):
            if not _prices_need_scroll(nodes, price_items, perform_items, price_node):
                break
            if not hasattr(drv, "swipe"):
                break
            vw, vh = get_viewport_size(nodes)
            if vw <= 0 or vh <= 0:
                vw, vh = 1216, 2640
            prev_p_sig = [(n.index, n.bounds) for n in price_items]
            drv.swipe(vw // 2, min(vh - 200, int(vh * 0.72)), vw // 2, max(280, int(vh * 0.25)), duration=0.12)
            time.sleep(0.18)
            nodes = parse_hierarchy_xml(fast_dump_hierarchy(drv))
            perform_items = get_container_clickable_items(nodes, DEFAULT_PERFORM_CONTAINER_ID)
            price_items = get_container_clickable_items(nodes, DEFAULT_PRICE_CONTAINER_ID)
            shot = capture_screenshot(drv) if any(not n.combined_text for n in price_items) else None
            work_nodes, price_node, cur_ocr_p = _scan_prices_in_cur_frame(nodes, price_items, shot)
            all_ocr_prices.update(cur_ocr_p)
            cur_p_sig = [(n.index, n.bounds) for n in price_items]
            if cur_p_sig == prev_p_sig and price_node is None:
                break

        if price_node is not None:
            profile.price_index = price_node.index
            profile.price_xy = price_node.center
            print(f"  ✓ 已锁定目标票档：price_index={price_node.index}, price_xy={price_node.center}")
        elif all_ocr_prices and any("预约" in txt for txt in all_ocr_prices.values()):
            print("  ! 检测到当前票档区处于预约态（尚未放出可购价位），本次不记录/不覆盖票档索引。")

        plus_btn = _pick_first(nodes, resource_ids=("cn.damai:id/img_jia",), texts=("+", "＋"))
        if plus_btn and plus_btn.center:
            profile.plus_xy = plus_btn.center
            print(f"  ✓ 已记录数量加号坐标 plus_xy={plus_btn.center}")

        if is_sku_in_reserve_mode(nodes):
            print("  ! 当前选票页处于预约态，跳过记录 confirm_xy（防止预约居中按钮在开售后落入死区）。")
        else:
            confirm_btn = is_sku_unlocked_for_purchase(nodes)
            if confirm_btn is not None and confirm_btn.center:
                profile.confirm_xy = confirm_btn.center
                print(f"  ✓ 已记录选票确认按钮坐标 confirm_xy={confirm_btn.center}")
            else:
                print("  ! 未检测到已解锁的可下单确认按钮（确定/立即购买/去结算），跳过记录 confirm_xy。")

    elif state == PageState.ORDER_CONFIRM_PAGE:
        if eff_users:
            user_node = _pick_first(nodes, texts=(eff_users[0],))
            if user_node and user_node.center:
                profile.user_xy = user_node.center
                print(f"  ✓ 已记录首位观演人坐标 user_xy={user_node.center}")
        submit_btn = _pick_first(nodes, texts=("立即提交", "提交订单"))
        if submit_btn and submit_btn.center:
            profile.submit_xy = submit_btn.center
            print(f"  ✓ 已记录提交订单按钮坐标 submit_xy={submit_btn.center}")
    else:
        print("⚠️  请先在手机上打开目标演出的【详情页】、【选场次/票档页】或【确认订单页】后再运行校准。")
        return 1

    saved = save_calibration_profile(profile, path=target_cal_path)
    print("-" * 60)
    print(f"💾 校准档案已保存至：{target_cal_path}")
    print(
        f"当前已累计：date_index={saved.date_index} | price_index={saved.price_index} | "
        f"buy_xy={saved.buy_xy} | date_xy={saved.date_xy} | price_xy={saved.price_xy} | "
        f"confirm_xy={saved.confirm_xy} | submit_xy={saved.submit_xy}"
    )
    print("⚡ 推荐开抢命令（跳过 OCR + 盲打连击 + 信任大麦预选观演人）：")
    kw_arg = f'--artist "{eff_keyword}" ' if eff_keyword else ""
    print(f"   uv run damai-buy {kw_arg}--blind-turbo --preset-users")
    print("=" * 60)
    return 0
