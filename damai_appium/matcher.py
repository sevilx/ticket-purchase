# -*- coding: UTF-8 -*-
"""
大麦 App 界面 XML 层级解析、日期/票价智能匹配与页面状态识别模块。

本模块为纯函数/数据类实现，不依赖真实手机连接，便于快速执行单元测试与离线调试。
适配大麦新版隐藏场次/票档文本、子树保留缺货标签（tv_tag）及底部明文单价（tv_price）的布局。
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from enum import Enum
from typing import Any

# 默认大麦 App 票价/场次容器资源 ID
DEFAULT_PRICE_CONTAINER_ID = "cn.damai:id/project_detail_perform_price_flowlayout"
DEFAULT_PERFORM_CONTAINER_ID = "cn.damai:id/project_detail_perform_flowlayout"

# 明确表示无票或不可购买的状态关键词
UNAVAILABLE_KEYWORDS = ("缺货登记", "已售罄", "售罄", "无票", "缺货", "暂无")

# 区域关键词（用于票价优先评分）
AREA_KEYWORDS = ("看台", "内场", "VIP", "vip", "包厢", "亲子", "双人", "套票", "学生", "惠民")

# 视野受限/遮挡类提示词（含常见 OCR 截断词）：除非目标文本明确点名，否则评分降权以优先选中同价正常视角
OBSTRUCTED_VIEW_KEYWORDS = ("视线不佳", "视线不", "视野不佳", "视野不", "视野受限", "遮挡", "柱子", "控台")

# 下单提交后的硬止损关键词：售罄立即停抢，限购/实名校验错误立即中止；漏选观演人拆出单独补救
SUBMIT_HARD_STOP_SOLD_OUT_MARKERS = (
    "已售罄",
    "售罄",
    "库存不足",
    "余票不足",
    "当前票档已售罄",
    "手慢了，票票被抢光了",
    "票票被抢光了",
    "被抢光了",
)
SUBMIT_MISSING_VIEWER_MARKERS = ("请先选择观演人", "请选择观演人", "未选择观演人")
SUBMIT_HARD_STOP_ERROR_MARKERS = ("限购", "超出限购", "实名认证")

# DMThemeDialogV2 拥堵弹窗自动重提期间的加载文案（此时严禁重复点击）
CONGESTION_LOADING_MARKERS = ("努力提交中", "正在提交", "提交中...")

# 大麦 ONLY_BACK 强制退场弹窗按钮文案
ONLY_BACK_BUTTON_TEXTS = ("返回重新选购", "重新选购")

# 大麦官方候补购票入口控件与文案特征（仅作识别与提示，不自动代理下单）
WAITLIST_RESOURCE_IDS = (
    "cn.damai:id/btn_buy_waiting",
    "cn.damai:id/btn_waiting_left1",
    "cn.damai:id/btn_waiting_right1",
    "cn.damai:id/btnbolck_waiting_right",
)
WAITLIST_MARKERS = ("候补购票", "去候补", "申请候补", "提交候补", "立即候补")
WAITLIST_BLOCKED_MARKERS = ("不可候补", "已满", "已结束", "售罄", "无票", "暂不可")

_BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")
_FULL_DATE_RE = re.compile(r"(?:(\d{4})[-./年])?(\d{1,2})[-./月](\d{1,2})日?")


class PageState(str, Enum):
    """大麦 App 当前页面状态枚举。"""

    PAYMENT_PAGE = "payment_page"
    CAPTCHA_OR_VERIFY = "captcha_or_verify"
    LOGIN_REQUIRED = "login_required"
    CONGESTION_DIALOG = "congestion_dialog"
    NOTICE_DIALOG = "notice_dialog"
    SEAT_SELECT_PAGE = "seat_select_page"
    HOME_OR_MINE_PAGE = "home_or_mine_page"
    ORDER_CONFIRM_PAGE = "order_confirm_page"
    SKU_SELECT_PAGE = "sku_select_page"
    DETAIL_PAGE = "detail_page"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class UiNode:
    """从 Android dump_hierarchy XML 解析出的单个控件节点。"""

    text: str
    content_desc: str
    resource_id: str
    class_name: str
    clickable: bool
    selected: bool
    checked: bool
    enabled: bool
    bounds: tuple[int, int, int, int] | None
    index: int
    parent_resource_id: str = ""
    direct_parent_resource_id: str = ""
    subtree_text: str = ""
    package: str = ""

    @property
    def combined_text(self) -> str:
        """合并自身 text 与 content_desc 供模糊/正则匹配使用。"""
        parts = [p.strip() for p in (self.text, self.content_desc) if p and p.strip()]
        return " ".join(parts)

    @property
    def center(self) -> tuple[int, int] | None:
        """返回控件边界中心点 (x, y) 像素坐标。"""
        if self.bounds is None:
            return None
        x1, y1, x2, y2 = self.bounds
        return (x1 + x2) // 2, (y1 + y2) // 2

    @property
    def is_unavailable(self) -> bool:
        """判断控件自身或子树文本是否包含缺货/售罄标记（如子树中的 '缺货登记'）。"""
        txt = f"{self.combined_text} {self.subtree_text}".strip()
        return any(kw in txt for kw in UNAVAILABLE_KEYWORDS)


def _is_system_ui(node: UiNode) -> bool:
    """判断节点是否属于 Android 系统状态栏/通知栏（防止推送通知文本干扰页面识别）。"""
    return node.package == "com.android.systemui"


def _parse_bool(val: str | None) -> bool:
    return (val or "").strip().lower() == "true"


def _parse_bounds(raw: str | None) -> tuple[int, int, int, int] | None:
    if not raw:
        return None
    m = _BOUNDS_RE.search(raw)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))


def parse_hierarchy_xml(xml_str: str) -> list[UiNode]:
    """
    解析 uiautomator2 `dump_hierarchy()` 返回的 XML 文本为 UiNode 列表。

    遍历时同步计算每个节点的直接父节点 resource-id、最近祖先 resource-id
    以及包含所有子孙节点的聚合文本 subtree_text。
    """
    if not xml_str or not xml_str.strip():
        return []

    root = ET.fromstring(xml_str)
    nodes: list[UiNode] = []

    def _walk(elem: ET.Element, nearest_ancestor_rid: str, direct_parent_rid: str) -> list[str]:
        rid = elem.attrib.get("resource-id", "") or ""
        next_ancestor_rid = rid or nearest_ancestor_rid

        own_parts: list[str] = []
        txt = (elem.attrib.get("text", "") or "").strip()
        desc = (elem.attrib.get("content-desc", "") or "").strip()
        if txt:
            own_parts.append(txt)
        if desc:
            own_parts.append(desc)

        node_pos: int | None = None
        if elem.tag == "node":
            idx_raw = elem.attrib.get("index", "0")
            try:
                idx = int(idx_raw)
            except ValueError:
                idx = 0
            node_pos = len(nodes)
            # 先占位插入以保持前序遍历顺序，待子树收集完毕后回填 subtree_text
            nodes.append(
                UiNode(
                    text=elem.attrib.get("text", "") or "",
                    content_desc=elem.attrib.get("content-desc", "") or "",
                    resource_id=rid,
                    class_name=elem.attrib.get("class", "") or "",
                    clickable=_parse_bool(elem.attrib.get("clickable")),
                    selected=_parse_bool(elem.attrib.get("selected")),
                    checked=_parse_bool(elem.attrib.get("checked")),
                    enabled=_parse_bool(elem.attrib.get("enabled", "true")),
                    bounds=_parse_bounds(elem.attrib.get("bounds")),
                    index=idx,
                    parent_resource_id=nearest_ancestor_rid,
                    direct_parent_resource_id=direct_parent_rid,
                    subtree_text="",
                    package=elem.attrib.get("package", "") or "",
                )
            )

        collected_parts: list[str] = list(own_parts)
        for child in elem:
            collected_parts.extend(_walk(child, next_ancestor_rid, rid))

        if node_pos is not None:
            placeholder = nodes[node_pos]
            nodes[node_pos] = UiNode(
                text=placeholder.text,
                content_desc=placeholder.content_desc,
                resource_id=placeholder.resource_id,
                class_name=placeholder.class_name,
                clickable=placeholder.clickable,
                selected=placeholder.selected,
                checked=placeholder.checked,
                enabled=placeholder.enabled,
                bounds=placeholder.bounds,
                index=placeholder.index,
                parent_resource_id=placeholder.parent_resource_id,
                direct_parent_resource_id=placeholder.direct_parent_resource_id,
                subtree_text=" ".join(collected_parts),
                package=placeholder.package,
            )

        return collected_parts

    _walk(root, "", "")
    return nodes


def extract_price_amount(text: str) -> float | None:
    """
    从价格字符串中提取数值金额，例如：
    - "看台680元" -> 680.0
    - "¥1,280.00" -> 1280.0
    - "680" -> 680.0
    """
    if not text:
        return None
    cleaned = text.replace(",", "").replace("，", "").strip()
    m = re.search(r"(\d+(?:\.\d+)?)", cleaned)
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def get_container_clickable_items(nodes: list[UiNode], container_id: str) -> list[UiNode]:
    """
    返回指定容器下直接可点击的子节点列表（按 index 升序）。
    使用 direct_parent_resource_id 过滤，避免混入内部装饰或嵌套节点。
    """
    items = [
        n
        for n in nodes
        if n.direct_parent_resource_id == container_id
        and n.clickable
        and n.enabled
        and n.bounds is not None
    ]
    items.sort(key=lambda n: n.index)
    return items


def get_selected_bottom_price(nodes: list[UiNode]) -> float | None:
    """读取选票页底部左下角明文单价 `cn.damai:id/tv_price` 的数值。"""
    for n in nodes:
        if n.resource_id == "cn.damai:id/tv_price":
            return extract_price_amount(n.combined_text)
    return None


def get_selected_ticket_count(nodes: list[UiNode], unit_price: float | None = None) -> int:
    """
    识别选票页当前已选购买张数（用于大麦“抢票攻略”已预填 3 张时跳过加号，或精准计算加减号点击次数）：
    1. 优先读取数量控件 `cn.damai:id/tv_num` / `et_num` / `tv_buy_num` / `sku_num_tv` 内的数字（兼容 "1张"、"3张"、"3"、"×3"）；
    2. 其次查找加号按钮 `cn.damai:id/img_jia` 同一水平行左侧紧邻的数量文本节点（1~20）；
    3. 若控件文字被隐藏且传入有效单价 `unit_price > 0`，通过底部总价 ÷ 单价反推整数张数（2~20）；
    4. 均未识别到时默认安全返回 1。
    """
    qty_pattern = re.compile(r"\s*[×xX]?\s*(\d{1,2})\s*张?\s*")
    num_rids = ("cn.damai:id/tv_num", "cn.damai:id/et_num", "cn.damai:id/tv_buy_num", "cn.damai:id/sku_num_tv")
    for n in nodes:
        if _is_system_ui(n):
            continue
        if n.resource_id in num_rids:
            m = qty_pattern.fullmatch(n.combined_text)
            if m:
                val = int(m.group(1))
                if 1 <= val <= 20:
                    return val

    plus_node = next(
        (n for n in nodes if not _is_system_ui(n) and n.resource_id == "cn.damai:id/img_jia" and n.center is not None),
        None,
    )
    if plus_node is not None and plus_node.center is not None:
        px, py = plus_node.center
        best_dx = 9999
        best_qty: int | None = None
        for n in nodes:
            if _is_system_ui(n) or n.center is None:
                continue
            m = qty_pattern.fullmatch(n.combined_text)
            if not m:
                continue
            val = int(m.group(1))
            if not (1 <= val <= 20):
                continue
            nx, ny = n.center
            if abs(ny - py) <= 60 and 0 < (px - nx) <= 180 and (px - nx) < best_dx:
                best_dx = px - nx
                best_qty = val
        if best_qty is not None:
            return best_qty

    if unit_price is not None and unit_price > 0:
        bottom_price = get_selected_bottom_price(nodes)
        if bottom_price is not None and bottom_price > 0:
            ratio = bottom_price / unit_price
            rounded = round(ratio)
            if 2 <= rounded <= 20 and abs(ratio - rounded) <= 0.01:
                return int(rounded)

    return 1


def get_show_title(nodes: list[UiNode]) -> str:
    """提取当前演出标题（兼容选票页 `tv_title`/`title_tv`、详情页 `info_v2_title_tv1` 及悬浮顶栏 `project_detail_title_bar_title`）。"""
    for rid in (
        "cn.damai:id/tv_title",
        "cn.damai:id/title_tv",
        "cn.damai:id/info_v2_title_tv1",
        "cn.damai:id/project_detail_title_bar_title",
    ):
        for n in nodes:
            if n.resource_id == rid and n.combined_text:
                return n.combined_text
    return ""


# 预约态页面与按钮特征关键词（未进入可下单购票态）
RESERVE_MODE_MARKERS = ("预约想看票档", "取消预约", "预约抢票", "即将开抢", "开抢提醒")


def is_sku_in_reserve_mode(nodes: list[UiNode]) -> bool:
    """
    判断当前选票页是否仍处于“预约想看票档/取消预约/未解锁”状态（非可下单购票态）：
    1. 非系统栏聚合文本出现预约态特征词；
    2. 或底部主确认按钮包含“预约/缺货/即将开抢”或处于禁用状态；
    3. 或所有票档子节点均带有“可预约”标记。
    """
    app_nodes = [n for n in nodes if not _is_system_ui(n)]
    all_texts = " | ".join(n.combined_text for n in app_nodes if n.combined_text)
    if any(marker in all_texts for marker in RESERVE_MODE_MARKERS):
        return True

    for n in app_nodes:
        is_confirm_btn = n.resource_id in ("cn.damai:id/btn_buy_view", "cn.damai:id/btn_buy") or (
            n.text.strip() in ("确定", "立即购买", "去结算", "取消预约", "即将开抢")
            or n.content_desc.strip() in ("确定", "立即购买", "去结算", "取消预约", "即将开抢")
        )
        if is_confirm_btn:
            btn_txt = f"{n.combined_text} {n.subtree_text}".strip()
            # 仅明确包含未开售预约文案时才判为预约态，避免开售后单档缺货按钮置灰/显示“缺货”误判退出选票页
            if any(kw in btn_txt for kw in ("预约", "即将开抢", "开抢提醒")):
                return True

    prices = get_container_clickable_items(nodes, DEFAULT_PRICE_CONTAINER_ID)
    if prices and all("可预约" in p.subtree_text for p in prices):
        return True
    return False


def is_sku_unlocked_for_purchase(nodes: list[UiNode]) -> UiNode | None:
    """
    严格正向白名单校验选票页是否已真正解锁为“可下单购票态”：
    1. 不得命中任何预约态特征；
    2. 票档容器已渲染且包含至少 1 个非“可预约”票档（过滤切场加载/重绘空帧）；
    3. 底部确认按钮自身或子树明确显示“确定 / 立即购买 / 立即预订 / 去结算”（绝不仅凭空 resource-id 误判）。
    满足时返回该确认按钮节点，否则返回 None。
    """
    if is_sku_in_reserve_mode(nodes):
        return None
    prices = get_container_clickable_items(nodes, DEFAULT_PRICE_CONTAINER_ID)
    if not prices or all("可预约" in p.subtree_text for p in prices):
        return None

    app_nodes = [n for n in nodes if not _is_system_ui(n)]
    buy_markers = ("确定", "立即购买", "立即预订", "去结算")
    # 新版大麦真机经常将底部“确定”按钮封装为自定义 View（text/content-desc 为空），需结合数量栏或底价确认可购态
    has_live_purchase_controls = (get_selected_bottom_price(nodes) or 0) > 0 or any(
        x.resource_id in ("cn.damai:id/tv_num", "cn.damai:id/img_jia", "cn.damai:id/layout_sku_num_ll")
        for x in app_nodes
    )
    for n in app_nodes:
        if not n.enabled or n.bounds is None:
            continue
        is_buy_btn_id = n.resource_id in ("cn.damai:id/btn_buy_view", "cn.damai:id/btn_buy")
        is_candidate = is_buy_btn_id or (
            n.text.strip() in buy_markers or n.content_desc.strip() in buy_markers
        )
        if not is_candidate:
            continue
        btn_txt = f"{n.combined_text} {n.subtree_text}".strip()
        if btn_txt:
            if any(m in btn_txt for m in buy_markers) and not any(
                bad in btn_txt for bad in ("预约", "缺货", "即将开抢")
            ):
                return n
        elif is_buy_btn_id and has_live_purchase_controls:
            return n
    return None


def build_date_patterns(date_str: str) -> list[str]:
    """
    将目标日期字符串展开为按优先级排序的多种常见格式。

    例如 "2026-12-31" ->
    ["2026-12-31", "2026.12.31", "2026年12月31日", "12-31", "12.31", "12月31日"]
    """
    cleaned = (date_str or "").strip()
    if not cleaned:
        return []

    patterns: list[str] = [cleaned]
    m = _FULL_DATE_RE.search(cleaned)
    if m:
        year, month_s, day_s = m.group(1), m.group(2), m.group(3)
        month_i, day_i = int(month_s), int(day_s)
        month_2, day_2 = f"{month_i:02d}", f"{day_i:02d}"

        if year:
            patterns.extend(
                [
                    f"{year}-{month_2}-{day_2}",
                    f"{year}.{month_2}.{day_2}",
                    f"{year}/{month_2}/{day_2}",
                    f"{year}年{month_2}月{day_2}日",
                    f"{year}年{month_i}月{day_i}日",
                ]
            )
        patterns.extend(
            [
                f"{month_2}-{day_2}",
                f"{month_2}.{day_2}",
                f"{month_2}/{day_2}",
                f"{month_2}月{day_2}日",
                f"{month_i}月{day_i}日",
                f"{month_i}.{day_i}",
            ]
        )

    # 保序去重
    seen: set[str] = set()
    ordered: list[str] = []
    for p in patterns:
        if p and p not in seen:
            seen.add(p)
            ordered.append(p)
    return ordered


def find_best_date_node(nodes: list[UiNode], target_date: str) -> UiNode | None:
    """
    在界面节点中查找最匹配目标日期/场次的可用节点。

    优先匹配带年份的完整格式，且自动跳过已标注售罄/缺货/不可用的节点；
    若候选为不可点击的内部 TextView，仍返回该节点（上层通过 bounds 中心坐标点击即可）。
    """
    patterns = build_date_patterns(target_date)
    if not patterns:
        return None

    best_score = -1
    best_node: UiNode | None = None
    has_perform_container = any(n.resource_id == DEFAULT_PERFORM_CONTAINER_ID for n in nodes)
    # 选票页过渡态尚未渲染出场次容器时禁止回退全树搜节点，防止将无关索引（如 index=8）误判为场次
    if not has_perform_container and any(
        n.resource_id in ("cn.damai:id/layout_sku", "cn.damai:id/preform_scrollview", "cn.damai:id/tv_perform_name")
        for n in nodes
    ):
        return None

    for node in nodes:
        if _is_system_ui(node):
            continue
        if node.resource_id in ("cn.damai:id/tv_title", "cn.damai:id/tv_desc", "cn.damai:id/tv_price"):
            continue
        if has_perform_container and node.parent_resource_id != DEFAULT_PERFORM_CONTAINER_ID:
            continue
        txt = node.combined_text
        if not txt or node.bounds is None or not node.enabled:
            continue
        if node.is_unavailable:
            continue

        # 避免整页容器或极长介绍文案误命中
        if len(txt) > 80:
            continue

        for priority_idx, pat in enumerate(patterns):
            if pat in txt:
                score = (len(patterns) - priority_idx) * 10
                if node.parent_resource_id == DEFAULT_PERFORM_CONTAINER_ID:
                    score += 5
                if node.clickable:
                    score += 2
                if node.text.strip() == pat:
                    score += 3
                if score > best_score:
                    best_score = score
                    best_node = node
                break

    return best_node


def find_fallback_date_node(
    nodes: list[UiNode],
    date_index: int | None = None,
    perform_container_id: str = DEFAULT_PERFORM_CONTAINER_ID,
) -> tuple[UiNode | None, str]:
    """
    当新版大麦隐藏了场次日期文字时，对场次容器做兜底选择：
    1. 过滤掉子树标注缺货/售罄的可点击场次直接子节点；
    2. 若配置了 date_index，则按 index 精确返回；
    3. 若未配置 date_index 且仅有 1 个可用场次（单场演出），自动选中该唯一场次；
    4. 若存在多个隐藏文本场次且未配置 date_index，返回 None 与中文指引。
    """
    items = get_container_clickable_items(nodes, perform_container_id)
    available = [n for n in items if not n.is_unavailable]
    if not available:
        return None, "场次容器中未找到可用（非售罄）的场次项。"

    if date_index is not None:
        for item in available:
            if item.index == date_index:
                return item, f"按 date_index={date_index} 选中隐藏文本场次"
        # 仅当 XML 未提供有效递增 index（如全部同为 0）时才回退列表下标，严防顶部隐藏导致 items[0] 错指 idx=3
        if (
            min(n.index for n in items) == 0
            and len({n.index for n in items}) <= 1
            and 0 <= date_index < len(items)
            and not items[date_index].is_unavailable
        ):
            return items[date_index], f"按顺序位置 date_index={date_index} 选中隐藏文本场次"
        return None, f"配置的 date_index={date_index} 在可用场次中不存在或已售罄。"

    if len(available) == 1:
        return available[0], "大麦隐藏了场次日期文字，且当前仅 1 个可用场次，自动选中该场次"

    return None, (
        f"当前共有 {len(available)} 个场次且大麦隐藏了日期文字，无法自动区分日期；"
        "请在手机查看场次顺序后，在 config.jsonc 中设置 date_index（从 0 开始）。"
    )


def _extract_price_parts(target_price: str) -> tuple[list[str], str | None]:
    """从目标票价文本中拆分区域关键词列表与精确数字金额（如 '680'）。"""
    cleaned = (target_price or "").strip()
    areas = [kw for kw in AREA_KEYWORDS if kw.lower() in cleaned.lower()]
    num_match = re.search(r"(\d+(?:\.\d+)?)", cleaned)
    amount = num_match.group(1) if num_match else None
    return areas, amount


def find_best_price_node(
    nodes: list[UiNode],
    target_price: str,
    price_index: int | None = None,
    price_container_id: str = DEFAULT_PRICE_CONTAINER_ID,
) -> UiNode | None:
    """
    在界面节点中查找目标票档节点。

    策略：
    1. 文本精准匹配：使用数字边界 `(?<!\\d)680(?!\\d)` 避免 1680 元误中 680 元，
       且“区域词 + 金额”同时命中得分高于纯金额命中，自动跳过缺货登记/售罄节点；
    2. 索引兜底：仅当配置了 price_index 时，从直接子节点中跳过缺货登记项并按索引选取。
    """
    cleaned_target = (target_price or "").strip()
    areas, amount = _extract_price_parts(cleaned_target)
    amount_re = re.compile(rf"(?<!\d){re.escape(amount)}(?!\d)") if amount else None
    target_wants_obstructed = any(kw in cleaned_target for kw in OBSTRUCTED_VIEW_KEYWORDS)

    best_score = -1
    best_node: UiNode | None = None
    has_price_container = any(n.resource_id == price_container_id for n in nodes)

    if cleaned_target:
        for node in nodes:
            if _is_system_ui(node):
                continue
            if node.resource_id in (
                "cn.damai:id/tv_price",
                "cn.damai:id/tv_title",
                "cn.damai:id/tv_desc",
                "cn.damai:id/tv_sku_price_prefix",
            ):
                continue
            if has_price_container and node.parent_resource_id != price_container_id:
                continue
            txt = node.combined_text
            if not txt or node.bounds is None or not node.enabled:
                continue
            if node.is_unavailable:
                continue
            if len(txt) > 80:
                continue

            score = 0
            if cleaned_target in txt:
                score += 100
                if txt.strip() == cleaned_target:
                    score += 20
            elif amount_re and amount_re.search(txt):
                score += 50
                if areas and any(a.lower() in txt.lower() for a in areas):
                    score += 30
            elif not amount_re and cleaned_target.lower() in txt.lower():
                score += 40

            if score > 0:
                if node.parent_resource_id == price_container_id:
                    score += 10
                if node.clickable:
                    score += 3
                node_is_obstructed = any(kw in txt for kw in OBSTRUCTED_VIEW_KEYWORDS)
                if node_is_obstructed:
                    score += 25 if target_wants_obstructed else -35
                if score > best_score:
                    best_score = score
                    best_node = node

    if best_node is not None:
        return best_node

    # 文本未命中时，若配置了 price_index 且票价容器存在可点击直接子节点，则按索引兜底（跳过缺货登记）
    if price_index is not None:
        container_children = get_container_clickable_items(nodes, price_container_id)
        for child in container_children:
            if child.index == price_index:
                return None if child.is_unavailable else child
        if 0 <= price_index < len(container_children):
            candidate = container_children[price_index]
            return None if candidate.is_unavailable else candidate

    return None


def is_attendee_picker_sheet(nodes: list[UiNode]) -> bool:
    """
    识别大麦“选择实名观演人”H5 预选/管理页（防止被误判为确认订单页）。
    若页面同时出现明确的确认订单/提交订单信号，则返回 False。
    """
    app_nodes = [n for n in nodes if not _is_system_ui(n)]
    if not app_nodes:
        return False
    all_texts = " | ".join(n.combined_text for n in app_nodes if n.combined_text)
    all_ids = {n.resource_id for n in app_nodes if n.resource_id}

    has_order_submit = (
        "cn.damai:id/submit_order" in all_ids
        or "cn.damai:id/recycler_main" in all_ids
        or any(
            (n.text.strip() in ("立即提交", "提交订单") or n.content_desc.strip() in ("立即提交", "提交订单"))
            for n in app_nodes
        )
        or "确认订单" in all_texts
        or "订单金额" in all_texts
    )
    if has_order_submit:
        return False

    return (
        "选择实名观演人" in all_texts
        or "查看支持证件类型" in all_texts
        or ("新增观演人" in all_texts and "确定" in all_texts)
    )


def is_congestion_dialog_loading(nodes: list[UiNode]) -> bool:
    """
    判断当前拥堵弹窗是否处于 `DMThemeDialogV2` 自动重提的加载态（如“努力提交中...”）。
    处于加载态时禁止再次点击弹窗按钮或底层提交按钮，避免动画屏蔽或触发重复叠击。
    """
    if not nodes:
        return False
    all_texts = " | ".join(
        n.combined_text for n in nodes if not _is_system_ui(n) and n.combined_text
    )
    if not all_texts:
        return False
    return any(marker in all_texts for marker in CONGESTION_LOADING_MARKERS)


def is_sku_waitlist_available(nodes: list[UiNode]) -> UiNode | None:
    """
    识别选票页或详情页是否开放了大麦官方「候补购票」可用入口。
    仅用于温和提示用户手动决定是否提交候补，绝不影响 `is_sku_unlocked_for_purchase()` 直购判定。
    """
    for n in nodes:
        if _is_system_ui(n) or not n.enabled or n.bounds is None:
            continue
        merged = f"{n.combined_text} {n.subtree_text}".strip()
        if n.resource_id in WAITLIST_RESOURCE_IDS:
            if not any(bad in merged for bad in ("售罄", "无票", "暂不可", "不可候补", "已满", "已结束")):
                return n
            if any(marker in merged for marker in WAITLIST_MARKERS) and not any(
                bad in merged for bad in ("不可候补", "已满", "已结束")
            ):
                return n
        if any(marker in merged for marker in WAITLIST_MARKERS) and not any(
            bad in merged for bad in WAITLIST_BLOCKED_MARKERS
        ):
            return n
    return None


def detect_page_state(nodes: list[UiNode]) -> PageState:
    """
    根据界面节点文本与资源 ID 判断当前处于大麦 App 的哪一阶段页面。
    判断顺序从高风险中断状态（跨 App 收银台、付款页、安全验证、登录页）向常规业务页面递减。
    """
    if not nodes:
        return PageState.UNKNOWN

    app_nodes = [n for n in nodes if not _is_system_ui(n)]
    all_texts = " | ".join(n.combined_text for n in app_nodes if n.combined_text)
    all_ids = {n.resource_id for n in app_nodes if n.resource_id}
    app_packages = {n.package for n in app_nodes if n.package}

    # 0. 跨 App 真实收银台包名直接判定为已锁单待付款页（最高置信度）
    if "com.eg.android.AlipayGphone" in app_packages or "com.alipay.android.app" in app_packages:
        return PageState.PAYMENT_PAGE
    if "com.tencent.mm" in app_packages and any(
        kw in all_texts for kw in ("立即支付", "确认支付", "微信支付", "输入支付密码", "付款")
    ):
        return PageState.PAYMENT_PAGE

    # 确认订单页存在明确提交按钮时，防止确认页内的支付方式提示被误判为收银台
    has_order_submit_btn = ("cn.damai:id/submit_order" in all_ids) or any(
        (n.text.strip() in ("立即提交", "提交订单") or n.content_desc.strip() in ("立即提交", "提交订单"))
        for n in app_nodes
    )

    # 1. 付款收银台或已锁单待付款页（必须第一时间识别并停手交由人工付款）
    payment_markers = (
        "确认付款",
        "立即付款",
        "立即支付",
        "待付款",
        "请尽快完成支付",
        "收银台",
        "订单支付",
        "确认支付",
        "支付成功",
    )
    if not has_order_submit_btn and any(marker in all_texts for marker in payment_markers):
        return PageState.PAYMENT_PAGE

    # 2. 滑块或安全验证页面（不可绕过，需暂停人工处理）
    captcha_markers = (
        "拖动滑块",
        "滑块验证",
        "安全验证",
        "请完成安全验证",
        "点击重试",
        "行为验证",
        "向右滑动",
        "拖动下方滑块",
        "验证通过",
        "人机验证",
    )
    if any(marker in all_texts for marker in captcha_markers):
        return PageState.CAPTCHA_OR_VERIFY

    # 3. 登录页面
    login_markers = ("手机号登录", "验证码登录", "密码登录", "一键登录", "请先登录")
    if any(marker in all_texts for marker in login_markers):
        return PageState.LOGIN_REQUIRED

    # 4. 拥堵/限流/排队弹窗（高并发开抢高频出现，需立即触发消除并重击）
    congestion_markers = (
        "前方拥堵",
        "当前排队人数过多",
        "当前排队的人数太多啦",
        "当前排队人数较多",
        "排队的人数太多啦",
        "人数过多",
        "同一时间下单人数过多",
        "下单人数过多",
        "F-10012",
        "努力刷新",
        "努力提交中",
        "系统繁忙",
        "网络开小差",
        "请稍后再试",
        "再试一次",
        "继续尝试",
        "操作过于频繁",
    )
    if any(marker in all_texts for marker in congestion_markers):
        return PageState.CONGESTION_DIALOG

    # 5. 购票须知/实名制确认弹窗
    notice_markers = ("购票须知", "实名制购票", "观演须知", "票务公告")
    notice_btn_markers = ("我知道了", "知道了", "同意并继续", "我已阅读", "确认并知悉")
    if any(marker in all_texts for marker in notice_markers) and any(
        btn in all_texts for btn in notice_btn_markers
    ):
        return PageState.NOTICE_DIALOG
    if "cn.damai:id/damai_theme_dialog_confirm_btn" in all_ids and (
        any(marker in all_texts for marker in notice_markers)
        or (
            DEFAULT_PRICE_CONTAINER_ID not in all_ids
            and DEFAULT_PERFORM_CONTAINER_ID not in all_ids
            and not has_order_submit_btn
        )
    ):
        return PageState.NOTICE_DIALOG

    # 6. 在线选座页面（注意：绝不用“选座购买”误判，它是详情页按钮）
    seat_markers = ("确认选座", "请先选座", "已选座位", "推荐座位", "可选座位", "舞台方向", "选座图")
    if (
        any(marker in all_texts for marker in seat_markers)
        or any("seat_view" in rid or "seat_confirm" in rid for rid in all_ids)
    ):
        return PageState.SEAT_SELECT_PAGE

    # 7. 首页 / “我的” / 演出频道列表页面（防将“观演人/地址”误判为确认订单页，或将频道页误判为详情页）
    is_channel_list = (
        "cn.damai:id/trade_project_detail_purchase_status_bar_container_fl" not in all_ids
        and any(
            rid in all_ids
            for rid in (
                "cn.damai:id/channel_search_text",
                "cn.damai:id/homepage_project_item_title",
                "cn.damai:id/channel_header_search_btn",
            )
        )
    )
    if (
        "cn.damai:id/id_pioneer_home_tab_container" in all_ids
        or "cn.damai:id/pioneer_mine_center_header_user_name" in all_ids
        or ("首页" in all_texts and "我的" in all_texts and "大麦VIP" in all_texts)
        or is_channel_list
    ):
        return PageState.HOME_OR_MINE_PAGE

    # 7. 确认订单页面（选观演人与提交订单；去掉宽泛的“观演人”防止误伤“观演人/地址”，并排除“选择实名观演人”H5 弹窗）
    order_markers = ("确认订单", "提交订单", "立即提交", "实名观演人", "观演人信息", "配送方式", "电子票", "订单金额")
    if (
        not is_attendee_picker_sheet(app_nodes)
        and (any(marker in all_texts for marker in order_markers) or "cn.damai:id/recycler_main" in all_ids)
    ):
        return PageState.ORDER_CONFIRM_PAGE

    # 5. 选场次与选票档页面
    if (
        DEFAULT_PRICE_CONTAINER_ID in all_ids
        or DEFAULT_PERFORM_CONTAINER_ID in all_ids
        or "cn.damai:id/btn_buy_view" in all_ids
        or ("场次" in all_texts and "票档" in all_texts)
    ):
        return PageState.SKU_SELECT_PAGE

    # 6. 演出详情页
    detail_markers = ("立即购买", "立即预订", "预约抢票", "即将开抢", "选座购买")
    if (
        "cn.damai:id/trade_project_detail_purchase_status_bar_container_fl" in all_ids
        or any(marker in all_texts for marker in detail_markers)
    ):
        return PageState.DETAIL_PAGE

    return PageState.UNKNOWN


def extract_visible_texts(nodes: list[UiNode], limit: int = 25) -> list[str]:
    """提取界面中去重后的非空文本摘要，用于失败诊断日志打印。"""
    seen: set[str] = set()
    result: list[str] = []
    for n in nodes:
        if _is_system_ui(n):
            continue
        txt = n.combined_text.strip()
        if txt and txt not in seen:
            seen.add(txt)
            result.append(txt)
            if len(result) >= limit:
                break
    return result


def fast_dump_hierarchy(driver: Any) -> str:
    """
    优先直调 jsonrpc.dumpWindowHierarchy(True, 50, http_timeout=2.0) 绕开 uiautomator2 的
    1s×3 阻塞重试与 300s 超时黑洞；不兼容或失败时再降级至 driver.dump_hierarchy。
    """
    rpc = getattr(driver, "jsonrpc", None)
    rpc_dump = getattr(rpc, "dumpWindowHierarchy", None) if rpc is not None else None
    if callable(rpc_dump):
        try:
            try:
                xml = rpc_dump(True, 50, http_timeout=2.0)
            except TypeError:
                xml = rpc_dump(True, 50)
            if isinstance(xml, str) and xml.strip():
                return xml
        except Exception:
            pass
    try:
        return driver.dump_hierarchy(compressed=True, pretty=False) or ""
    except TypeError:
        return driver.dump_hierarchy() or ""


def get_viewport_size(nodes: list[UiNode]) -> tuple[int, int]:
    """
    从界面 XML 全屏根节点推导屏幕视口宽高 (width, height)。
    优先查找高度 >= 400 的全屏节点；若正处于 Activity 滑入动画期间仅系统状态栏位于 (0, 0)，
    则结合状态栏宽度与页面最大高度推算真实视口尺寸，防止状态栏 (1216, 135) 误当成全屏视口。
    若精简 XML 未包含以 (0, 0) 为起点的根节点则返回 (0, 0) 表示不限制边界。
    """
    best_area = 0
    best_size = (0, 0)
    origin_max_w = 0
    top_tall_max_h = 0
    any_max_h = 0

    for n in nodes:
        if n.bounds is None:
            continue
        x1, y1, x2, y2 = n.bounds
        if y2 > any_max_h:
            any_max_h = y2
        if y1 == 0 and y2 >= 400 and y2 > top_tall_max_h:
            top_tall_max_h = y2
        if x1 == 0 and y1 == 0 and x2 > 0 and y2 > 0:
            if x2 > origin_max_w:
                origin_max_w = x2
            if y2 >= 400:
                area = x2 * y2
                if area > best_area:
                    best_area = area
                    best_size = (x2, y2)

    if best_area > 0:
        return best_size
    if origin_max_w > 0:
        inferred_h = top_tall_max_h or any_max_h
        if inferred_h > 0:
            return (origin_max_w, inferred_h)
    return (0, 0)


def get_sku_bottom_safe_y(
    nodes: list[UiNode],
    viewport: tuple[int, int] | None = None,
) -> int:
    """
    计算选票页底部固定确认栏之上的安全可点击最大 Y 坐标，避免误点进遮挡底栏触发空枪：
    - 识别 `btn_buy_bottom_div_line` / `btn_buy_bottom_div` / `btn_buy_view` / `btn_buy`；
    - 返回其顶部最小 y1 - 4；未识别到底栏时回退为视口高度 vh（未知视口返回 0）。
    """
    _, vh = viewport if viewport is not None else get_viewport_size(nodes)
    bottom_rids = (
        "cn.damai:id/btn_buy_bottom_div_line",
        "cn.damai:id/btn_buy_bottom_div",
        "cn.damai:id/btn_buy_view",
        "cn.damai:id/btn_buy",
    )
    bottom_tops = [
        n.bounds[1]
        for n in nodes
        if n.resource_id in bottom_rids
        and n.bounds is not None
        and (vh <= 0 or n.bounds[1] >= int(vh * 0.65))
    ]
    if bottom_tops:
        return max(0, min(bottom_tops) - 4)
    return vh if vh > 0 else 0


def get_visible_tap_point(
    node: UiNode,
    viewport: tuple[int, int],
    min_visible_ratio: float = 0.5,
    max_y: int | None = None,
) -> tuple[int, int] | None:
    """
    计算控件节点在当前屏幕安全视口内的可点中心点：
    - 扣除可选上界 `max_y`（如 SKU 底部确认栏顶部 y）与视口 `[0, 0, vw, vh]` 交集；
    - 仅当安全交集宽高均达到原控件的 min_visible_ratio（默认 50%）时放行，并返回交集中心。
    """
    if node.bounds is None:
        return None
    vw, vh = viewport
    x1, y1, x2, y2 = node.bounds
    w = x2 - x1
    h = y2 - y1
    if w <= 0 or h <= 0:
        return None
    has_max_y = max_y is not None and max_y > 0
    if vw <= 0 or vh <= 0:
        if not has_max_y:
            return node.center
        vy1 = max(0, y1)
        vy2 = min(max_y, y2)  # type: ignore[arg-type]
        if vy2 <= vy1 or (vy2 - vy1) / h < min_visible_ratio:
            return None
        return (x1 + x2) // 2, (vy1 + vy2) // 2
    eff_vh = min(vh, max_y) if has_max_y else vh  # type: ignore[arg-type]
    vx1 = max(0, x1)
    vy1 = max(0, y1)
    vx2 = min(vw, x2)
    vy2 = min(eff_vh, y2)
    if vx2 <= vx1 or vy2 <= vy1:
        return None
    if (vx2 - vx1) / w < min_visible_ratio or (vy2 - vy1) / h < min_visible_ratio:
        return None
    return (vx1 + vx2) // 2, (vy1 + vy2) // 2


def is_node_in_viewport(node: UiNode, viewport: tuple[int, int]) -> bool:
    """
    检查节点完整边界是否已完全滑入当前屏幕视口内，防止误击右侧滑入动画中的屏幕外坐标（如 x=1824）。
    """
    if node.bounds is None:
        return False
    vw, vh = viewport
    if vw <= 0 or vh <= 0:
        return True
    x1, y1, x2, y2 = node.bounds
    return 0 <= x1 and x2 <= vw and 0 <= y1 and y2 <= vh


def find_attendee_checkbox_state(
    nodes: list[UiNode],
    user_node: UiNode,
) -> tuple[bool, UiNode | None]:
    """
    识别确认订单页观演人行对应的勾选框状态及实际可点击节点：
    大麦新版将选中态放在同行右侧 `checkbox` 上，姓名文本本身 checked 恒为 false。
    返回 `(是否已勾选, 应点击的勾选框节点或回退节点)`，已勾选时绝不再点击防反选。
    """
    if user_node.checked or user_node.selected:
        return True, user_node
    if user_node.center is None:
        return False, user_node

    ux, uy = user_node.center
    best_dist = 99999
    best_cb: UiNode | None = None

    for n in nodes:
        if _is_system_ui(n) or n is user_node or n.center is None:
            continue
        rid_lower = n.resource_id.lower()
        is_checkbox_like = any(k in rid_lower for k in ("checkbox", "check_box", "cb_")) or any(
            k in n.class_name for k in ("CheckBox", "CompoundButton")
        )
        if not is_checkbox_like:
            continue
        nx, ny = n.center
        if abs(ny - uy) > 65:
            continue
        dist = abs(nx - ux)
        if dist < best_dist:
            best_dist = dist
            best_cb = n

    if best_cb is not None:
        is_checked = bool(best_cb.checked or best_cb.selected)
        # 若复选框贴近屏幕最右缘（x2 >= 1000 易被全面屏侧滑手势或防误触吞点），优先返回整行可点击卡片容器中段
        if best_cb.bounds is not None and best_cb.bounds[2] >= 1000 and best_cb.center is not None:
            cx, cy = best_cb.center
            best_row: UiNode | None = None
            best_area = 10**9
            for n in nodes:
                if _is_system_ui(n) or not n.clickable or n.bounds is None:
                    continue
                x1, y1, x2, y2 = n.bounds
                w = x2 - x1
                h = y2 - y1
                if w < 400 or h <= 0 or h > 280:
                    continue
                if x1 <= ux <= x2 and y1 <= uy <= y2 and x1 <= cx <= x2 and y1 <= cy <= y2:
                    area = w * h
                    if area < best_area:
                        best_area = area
                        best_row = n
            if best_row is not None:
                return is_checked, best_row
        return is_checked, best_cb
    return False, user_node
