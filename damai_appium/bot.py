# -*- coding: UTF-8 -*-
"""
大麦 App 手机端毫秒级极速选票引擎（Turbo Engine）。

核心特性：
1. 官方校时：接入大麦 MTOP 服务器毫秒校时 + 单调时钟 50ms 紧致自旋准点释放；
2. 热坐标预锁定：开抢前预锁定购买按钮坐标，零点到达时零 dump 延迟瞬击；
3. 事件驱动短轮询：采用 compressed+no-pretty 极速抓树（~55ms），消灭固定大 sleep；
4. 智能防买错与记忆：自动跳过缺货登记、读取底部明文 tv_price 核验并记忆命中索引；
5. 拥堵弹窗突围：遇“前方拥堵/人数过多”自动消除并持续重击提交；
6. 安全与多模态报警：滑块/登录/付款页绝不自动绕过或付款，播放提示音且滑块通过后自动恢复。
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from damai_appium.alert import play_captcha_alert, play_payment_alert, play_seat_alert
from damai_appium.clock import ServerClock
from damai_appium.config import TicketConfig
from damai_appium.device import connect_u2, ensure_damai_foreground
from damai_appium.matcher import (
    DEFAULT_PERFORM_CONTAINER_ID,
    DEFAULT_PRICE_CONTAINER_ID,
    PageState,
    UiNode,
    detect_page_state,
    extract_price_amount,
    extract_visible_texts,
    fast_dump_hierarchy,
    find_best_date_node,
    find_best_price_node,
    find_fallback_date_node,
    get_container_clickable_items,
    get_selected_bottom_price,
    get_show_title,
    parse_hierarchy_xml,
)
from damai_appium.vision import enrich_container_nodes_with_ocr, ocr_recognize_nodes


class RunStatus(str, Enum):
    """单次执行结果状态。"""

    REACHED_PAYMENT = "reached_payment"
    STOPPED_BEFORE_COMMIT = "stopped_before_commit"
    DRY_RUN_DONE = "dry_run_done"
    SOLD_OUT = "sold_out"
    FAILED = "failed"


@dataclass
class RunResult:
    """购票任务执行结果摘要（含毫秒级耗时剖析指标）。"""

    status: RunStatus
    message: str
    elapsed_seconds: float = 0.0
    steps: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)

    @property
    def is_terminal_success(self) -> bool:
        """是否已到达预期的安全终态（不应再重试）。"""
        return self.status in {
            RunStatus.REACHED_PAYMENT,
            RunStatus.STOPPED_BEFORE_COMMIT,
            RunStatus.DRY_RUN_DONE,
        }


def default_pause_handler(reason: str) -> None:
    """默认人工介入暂停回调（用于登录等长阻塞交互）。"""
    print("\a", end="", flush=True)
    print(f"\n⚠️  需要人工操作：{reason}")
    input("请在手机上完成上述操作后，按 Enter 键继续...")


class DamaiU2Bot:
    """基于 uiautomator2 的大麦 App 极速抢票机器人。"""

    def __init__(
        self,
        config: TicketConfig,
        driver: Any | None = None,
        pause_handler: Callable[[str], None] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        time_fn: Callable[[], float] = time.time,
        mono_fn: Callable[[], float] = time.perf_counter,
        debug_dump_path: Path | None = Path("last_failed_page.xml"),
        clock: ServerClock | None = None,
        rng: random.Random | None = None,
        ocr_engine: Any | None = None,
    ) -> None:
        self.config = config
        self.driver = driver
        self._custom_pause_handler = pause_handler is not None
        self.pause_handler = pause_handler or default_pause_handler
        self._sleep = sleep_fn
        self._time = time_fn
        self._mono = mono_fn
        self._debug_dump_path = debug_dump_path
        self._clock = clock
        self._rng = rng or random.Random()
        self._ocr_engine = ocr_engine
        self._last_xml: str = ""
        self._prelocked_buy_node: UiNode | None = None
        self._resolved_date_index: int | None = None
        self._resolved_price_index: int | None = None
        self._start_time_triggered: bool = False

    def _record_step(self, steps: list[str], message: str) -> None:
        """记录执行步骤并实时打印到控制台。"""
        steps.append(message)
        print(f"  -> {message}", flush=True)

    def _dump_failure_snapshot(self, result: RunResult) -> None:
        """当执行未到达终态时，保存最后一次页面 XML 并打印状态与文本摘要。"""
        if result.is_terminal_success or not self._last_xml:
            return
        nodes = parse_hierarchy_xml(self._last_xml)
        state = detect_page_state(nodes)
        texts = extract_visible_texts(nodes, limit=15)
        if self._debug_dump_path is not None:
            try:
                self._debug_dump_path.write_text(self._last_xml, encoding="utf-8")
                print(f"  [诊断] 已保存失败现场至 {self._debug_dump_path}", flush=True)
            except Exception:
                pass
        print(f"  [诊断] 失败时页面状态={state.value} | 可见文本摘要={texts}", flush=True)

    def _ensure_driver(self) -> Any:
        if self.driver is None:
            self.driver = connect_u2(self.config.device_serial)
        return self.driver

    def _dump_nodes(self) -> list[UiNode]:
        """极速获取并解析当前界面的控件节点列表。"""
        drv = self._ensure_driver()
        xml_str = fast_dump_hierarchy(drv)
        self._last_xml = xml_str
        return parse_hierarchy_xml(xml_str)

    def _tap_xy(self, x: int, y: int) -> None:
        """优先直连 jsonrpc.click 降低调用栈开销，兼容普通 driver.click。"""
        drv = self._ensure_driver()
        jsonrpc = getattr(drv, "jsonrpc", None)
        if jsonrpc is not None and hasattr(jsonrpc, "click"):
            jsonrpc.click(x, y)
            return
        drv.click(x, y)

    def _click_node(self, node: UiNode) -> bool:
        """通过控件中心坐标点击节点；开启 humanize_tap 时在安全热区内施加微偏移。"""
        center = node.center
        if center is None:
            return False
        x, y = center
        if self.config.humanize_tap and node.bounds is not None:
            x1, y1, x2, y2 = node.bounds
            w = max(0, x2 - x1)
            h = max(0, y2 - y1)
            dx_max = min(5, max(0, (w - 4) // 6))
            dy_max = min(5, max(0, (h - 4) // 6))
            if dx_max > 0:
                x = max(x1 + 1, min(x2 - 1, x + self._rng.randint(-dx_max, dx_max)))
            if dy_max > 0:
                y = max(y1 + 1, min(y2 - 1, y + self._rng.randint(-dy_max, dy_max)))
        self._tap_xy(x, y)
        return True

    def _find_first_node(
        self,
        nodes: list[UiNode],
        *,
        texts: tuple[str, ...] = (),
        text_contains: tuple[str, ...] = (),
        resource_ids: tuple[str, ...] = (),
        only_enabled: bool = True,
    ) -> UiNode | None:
        """按资源 ID、精确文本或包含文本查找首个可用节点。"""
        for n in nodes:
            if only_enabled and not n.enabled:
                continue
            if n.bounds is None:
                continue
            if resource_ids and n.resource_id in resource_ids:
                return n
        for t in texts:
            for n in nodes:
                if only_enabled and not n.enabled:
                    continue
                if n.bounds is None:
                    continue
                if n.text.strip() == t or n.content_desc.strip() == t:
                    return n
        for sub in text_contains:
            for n in nodes:
                if only_enabled and not n.enabled:
                    continue
                if n.bounds is None:
                    continue
                if sub in n.combined_text:
                    return n
        return None

    def _dismiss_congestion_or_notice(
        self,
        nodes: list[UiNode],
        steps: list[str],
        metrics: dict[str, Any],
    ) -> bool:
        """
        检查并处理拥堵弹窗或购票须知弹窗，返回 True 表示已点击消除一次弹窗。
        """
        state = detect_page_state(nodes)
        if state == PageState.CONGESTION_DIALOG:
            btn = self._find_first_node(
                nodes,
                texts=("再试一次", "重试", "继续尝试", "刷新", "我知道了", "知道了", "确定"),
                text_contains=("再试", "重试", "刷新", "知道了"),
            )
            if btn is not None and self._click_node(btn):
                metrics["congestion_hits"] = metrics.get("congestion_hits", 0) + 1
                self._record_step(steps, f"突围拥堵弹窗：点击 '{btn.combined_text}'")
                self._sleep(0.06 if self.config.turbo_mode else 0.2)
                return True

        if state == PageState.NOTICE_DIALOG:
            btn = self._find_first_node(
                nodes,
                texts=("我知道了", "知道了", "同意并继续", "我已阅读"),
            )
            if btn is not None and self._click_node(btn):
                self._record_step(steps, f"关闭提示弹窗：{btn.combined_text}")
                self._sleep(0.1 if self.config.turbo_mode else 0.3)
                return True

        # 兼容极简未命中完整关键词但明确弹出“我知道了”按钮的提示框
        if state == PageState.UNKNOWN:
            notice_btn = self._find_first_node(nodes, texts=("我知道了", "知道了", "同意并继续", "我已阅读"))
            if notice_btn is not None and self._click_node(notice_btn):
                self._record_step(steps, f"关闭提示弹窗：{notice_btn.combined_text}")
                self._sleep(0.1 if self.config.turbo_mode else 0.3)
                return True

        return False

    def _guard_manual_intervention(
        self,
        nodes: list[UiNode],
        steps: list[str],
        metrics: dict[str, Any] | None = None,
    ) -> PageState:
        """
        检查是否命中付款页、滑块验证页、登录页或在线选座页。
        遇到滑块或在线选座时立刻声音报警：
        - 真机模式：自动以 200~250ms 静默监听屏幕，用户划完滑块或选完座位后零延迟自动接管继续；
        - 注入 pause_handler 模式：调用回调保持单元测试与自定义交互兼容。
        """
        state = detect_page_state(nodes)
        while state in (PageState.CAPTCHA_OR_VERIFY, PageState.LOGIN_REQUIRED, PageState.SEAT_SELECT_PAGE):
            if state == PageState.CAPTCHA_OR_VERIFY:
                play_captcha_alert(self.config.sound_alert)
                reason = "检测到安全/滑块验证，请直接在手机上手动划过！"
                self._record_step(steps, "暂停等待人工滑块验证（已报警提示）")
                if self._custom_pause_handler:
                    self.pause_handler(reason)
                else:
                    print(f"\n🚨 {reason}（划过后脚本将自动继续）", flush=True)
                    while True:
                        self._sleep(0.25)
                        nodes = self._dump_nodes()
                        state = detect_page_state(nodes)
                        if state != PageState.CAPTCHA_OR_VERIFY:
                            self._record_step(steps, f"滑块验证已通过，自动恢复（当前页面={state.value}）")
                            break
                    continue
            elif state == PageState.SEAT_SELECT_PAGE:
                play_seat_alert(self.config.sound_alert)
                if metrics is not None:
                    metrics["seat_manual_handoff"] = True
                reason = "检测到在线选座界面，请在手机上点选座位并点击“确认选座”！"
                self._record_step(steps, "检测到在线选座界面，已报警等待人工点选座位")
                if self._custom_pause_handler:
                    self.pause_handler(reason)
                else:
                    print(f"\n💺 {reason}（选完确认后脚本将自动接管勾选观演人并提交）", flush=True)
                    seat_deadline = self._time() + 90.0
                    while self._time() < seat_deadline:
                        self._sleep(0.2)
                        nodes = self._dump_nodes()
                        state = detect_page_state(nodes)
                        if state != PageState.SEAT_SELECT_PAGE:
                            self._record_step(steps, f"选座完成，自动接管继续（当前页面={state.value}）")
                            break
                    continue
            else:
                play_captcha_alert(self.config.sound_alert)
                reason = "检测到大麦账号未登录，请先在手机上完成登录。"
                self._record_step(steps, "暂停等待人工登录")
                self.pause_handler(reason)

            nodes = self._dump_nodes()
            state = detect_page_state(nodes)
        return state

    def _prelock_hot_buy_button(self, steps: list[str]) -> None:
        """在定时等待前预先锁定演出详情页底部的购买/倒计时按钮坐标，避免零点再抓树浪费时间。"""
        try:
            nodes = self._dump_nodes()
            buy_node = self._find_first_node(
                nodes,
                resource_ids=("cn.damai:id/trade_project_detail_purchase_status_bar_container_fl",),
                texts=("立即购买", "立即预订", "选座购买", "去购票"),
                text_contains=("立即购买", "立即预订", "即将开抢"),
            )
            if buy_node is not None and buy_node.center is not None:
                self._prelocked_buy_node = buy_node
                self._record_step(steps, f"已预锁定热区购买坐标 {buy_node.center}（零点将瞬击释放）")
        except Exception:
            self._prelocked_buy_node = None

    def wait_until_start_time(self, steps: list[str] | None = None, metrics: dict[str, Any] | None = None) -> None:
        """若配置了 start_time 且尚未到达/触发，结合大麦服务器校时与单调时钟自旋准点释放。"""
        if not self.config.start_time or self._start_time_triggered:
            return
        step_list = steps if steps is not None else []
        target_dt = datetime.strptime(self.config.start_time, "%Y-%m-%d %H:%M:%S")
        local_trigger_ts = target_dt.timestamp() - (self.config.lead_time_ms / 1000.0)
        if local_trigger_ts <= self._time():
            self._start_time_triggered = True
            return

        if self.config.turbo_mode:
            self._prelock_hot_buy_button(step_list)

        if self.config.sync_server_time:
            clock = self._clock or ServerClock(time_fn=self._time, mono_fn=self._mono, sleep_fn=self._sleep)
            try:
                sync_res = clock.sync(samples=6, warmup=1)
                if metrics is not None:
                    metrics["clock_offset_ms"] = sync_res.offset_ms
                    metrics["clock_rtt_ms"] = sync_res.min_rtt_ms
                self._record_step(
                    step_list,
                    f"已对齐{sync_res.source}：本机偏移 {sync_res.offset_ms:+.1f}ms | "
                    f"最小RTT {sync_res.min_rtt_ms:.1f}ms | 提前量 {self.config.lead_time_ms}ms",
                )
            except Exception as exc:
                self._record_step(step_list, f"服务器对时失败（降级为本地时钟）：{exc}")

            clock.wait_until(
                target_dt,
                lead_time_ms=self.config.lead_time_ms,
                on_tick=lambda rem: print(f"⏳ [服务器对齐] 距开抢还有 {rem:.1f} 秒...", flush=True),
            )
            self._start_time_triggered = True
            print(f"⚡ 准点触发（已提前 {self.config.lead_time_ms}ms 抢跑）！", flush=True)
            return

        # 未开启服务器对时时的本地高精度等待
        while True:
            remaining = local_trigger_ts - self._time()
            if remaining <= 0:
                self._start_time_triggered = True
                print("⏰ 已到达开抢时间，立即执行！", flush=True)
                return
            if remaining > 5.0:
                print(f"⏳ 距离开抢还有 {remaining:.1f} 秒...", flush=True)
                self._sleep(min(remaining - 2.0, 5.0))
            elif remaining > 0.06:
                self._sleep(min(remaining - 0.04, 0.08))
            elif self._sleep is not time.sleep:
                self._sleep(max(0.001, remaining))
            else:
                pass

    def _verify_show_matches_keyword(
        self,
        nodes: list[UiNode],
        steps: list[str],
        metrics: dict[str, Any],
    ) -> RunResult | None:
        """若配置了表演者/演出名称（keyword），核对当前页面演出标题防止抢错其他艺人的演出。"""
        kw = self.config.keyword.strip()
        if not kw:
            return None
        title = get_show_title(nodes).strip()
        if not title or title in ("专属推荐", "动态"):
            return None
        title_lower = title.lower()
        tokens = [t.lower() for t in kw.split() if t.strip()]
        if tokens and not all(tok in title_lower for tok in tokens):
            return RunResult(
                status=RunStatus.FAILED,
                message=(
                    f"防买错演出保护触发：当前手机打开的演出是『{title}』，"
                    f"与目标表演者『{kw}』不符，已中止！请先打开目标演出或加上 --auto-search。"
                ),
                steps=steps,
                metrics=metrics,
            )
        return None

    def _maybe_navigate_from_home(self, steps: list[str]) -> None:
        """可选：从首页（或切回首页）按表演者与城市自动搜索进入目标演出详情页。"""
        if not (self.config.auto_navigate_from_home and self.config.keyword):
            return
        drv = self._ensure_driver()
        nodes = self._dump_nodes()
        state = detect_page_state(nodes)
        if state in (PageState.DETAIL_PAGE, PageState.SKU_SELECT_PAGE, PageState.ORDER_CONFIRM_PAGE):
            return

        search_btn = self._find_first_node(
            nodes,
            resource_ids=("cn.damai:id/homepage_header_search_btn",),
            text_contains=("搜索",),
        )
        if search_btn is None and state == PageState.HOME_OR_MINE_PAGE:
            home_tab = self._find_first_node(
                nodes,
                resource_ids=("cn.damai:id/pioneer_home_tab_container_1",),
                texts=("首页",),
            )
            if home_tab is not None and self._click_node(home_tab):
                self._sleep(0.4)
                nodes = self._dump_nodes()
                search_btn = self._find_first_node(
                    nodes,
                    resource_ids=("cn.damai:id/homepage_header_search_btn",),
                    text_contains=("搜索",),
                )

        if search_btn and self._click_node(search_btn):
            self._sleep(0.5)
            drv.send_keys(self.config.keyword, clear=True)
            self._sleep(0.6)
            nodes = self._dump_nodes()

            target_item: UiNode | None = None
            if self.config.city:
                for n in nodes:
                    if not n.enabled or n.bounds is None:
                        continue
                    txt = f"{n.combined_text} {n.subtree_text}"
                    if self.config.keyword in txt and self.config.city in txt:
                        target_item = n
                        break
            if target_item is None:
                target_item = self._find_first_node(
                    nodes,
                    resource_ids=(
                        "cn.damai:id/ll_search_item",
                        "cn.damai:id/search_v2_suggest_recycler",
                    ),
                    text_contains=(self.config.keyword,),
                )
            if target_item:
                self._click_node(target_item)
                self._sleep(0.6)
                self._record_step(steps, f"从首页搜索进入：{self.config.keyword}")

    def _find_city_tab_node(self, nodes: list[UiNode], city: str) -> UiNode | None:
        """精准查找城市切换选项卡，严防误点包含城市名的演出标题或场馆地址。"""
        for n in nodes:
            if not n.enabled or n.bounds is None:
                continue
            if n.resource_id == "cn.damai:id/tv_tour_city" and city in n.combined_text:
                return n
        for n in nodes:
            if not n.enabled or n.bounds is None or not n.clickable:
                continue
            if n.resource_id in ("cn.damai:id/tv_title", "cn.damai:id/tv_desc"):
                continue
            txt = n.combined_text.strip()
            if txt and len(txt) <= 10 and city in txt:
                return n
        return None

    def _step_select_city_and_open_sku(
        self,
        steps: list[str],
        metrics: dict[str, Any],
    ) -> RunResult | None:
        """在详情页选择城市并等待/点击购买按钮进入选场次与票价页。"""
        t_start = self._mono()

        # 若已预锁定开抢热区坐标且未到选票页，准点到达后零 dump 延迟瞬击一次
        if self._prelocked_buy_node is not None and self.config.start_time:
            self._click_node(self._prelocked_buy_node)
            self._record_step(steps, f"零点瞬击预锁定热区：{self._prelocked_buy_node.center}")
            self._prelocked_buy_node = None
            for _ in range(5):
                self._sleep(0.05)
                quick_nodes = self._dump_nodes()
                if detect_page_state(quick_nodes) in (PageState.SKU_SELECT_PAGE, PageState.ORDER_CONFIRM_PAGE):
                    metrics["hot_click_ms"] = round((self._mono() - t_start) * 1000.0, 1)
                    return None

        wait_span = min(self.config.step_timeout, 2.0) if self.config.watch_mode else max(self.config.step_timeout * 5, 10.0)
        deadline = self._time() + wait_span
        city_done = not bool(self.config.city)
        poll_sec = min(self.config.poll_interval_ms / 1000.0, 0.04) if self.config.turbo_mode else (self.config.poll_interval_ms / 1000.0)

        while self._time() < deadline:
            nodes = self._dump_nodes()
            state = self._guard_manual_intervention(nodes, steps, metrics)

            if state == PageState.PAYMENT_PAGE:
                play_payment_alert(self.config.sound_alert)
                metrics["hot_click_ms"] = round((self._mono() - t_start) * 1000.0, 1)
                return RunResult(
                    status=RunStatus.REACHED_PAYMENT,
                    message="已进入付款收银台页面，请在手机上手动完成支付！",
                    steps=steps,
                    metrics=metrics,
                )

            if self._dismiss_congestion_or_notice(nodes, steps, metrics):
                continue

            if state in (PageState.SKU_SELECT_PAGE, PageState.ORDER_CONFIRM_PAGE):
                metrics["hot_click_ms"] = round((self._mono() - t_start) * 1000.0, 1)
                return None

            # 尝试点击目标城市选项卡（不误点标题/场馆）
            if not city_done:
                city_node = self._find_city_tab_node(nodes, self.config.city)
                if city_node is not None:
                    if not city_node.selected:
                        self._click_node(city_node)
                        self._sleep(0.15 if self.config.turbo_mode else 0.3)
                    self._record_step(steps, f"选择城市：{self.config.city}")
                    city_done = True
                    continue
                city_done = True

            # 查找购买按钮
            buy_node = self._find_first_node(
                nodes,
                texts=("立即购买", "立即预订", "选座购买", "去购票"),
                resource_ids=("cn.damai:id/trade_project_detail_purchase_status_bar_container_fl",),
                text_contains=("立即购买", "立即预订", "选座购买"),
            )
            if buy_node is not None:
                txt = buy_node.combined_text
                if (buy_node.is_unavailable or "缺货" in txt) and self.config.watch_mode:
                    return RunResult(
                        status=RunStatus.SOLD_OUT,
                        message="详情页显示当前缺货/暂不可购，进入下一轮回流监控刷新。",
                        steps=steps,
                        metrics=metrics,
                    )
                if not buy_node.is_unavailable and "即将开抢" not in txt and "预约" not in txt and "缺货" not in txt:
                    self._click_node(buy_node)
                    self._record_step(steps, f"点击购票按钮：{txt or buy_node.resource_id}")
                    metrics["hot_click_ms"] = round((self._mono() - t_start) * 1000.0, 1)
                    self._sleep(0.08 if self.config.turbo_mode else 0.35)
                    return None

            self._sleep(poll_sec)

        return RunResult(
            status=RunStatus.FAILED,
            message="在超时时间内未能从详情页进入选票界面（可能尚未开售或未处于目标演出详情页）。",
            steps=steps,
            metrics=metrics,
        )

    def _wait_after_price_tap(self, prev_price: float | None, target_amount: float | None) -> tuple[list[UiNode], float | None]:
        """点击票档后短轮询等待底部 tv_price 刷新，消灭固定 0.25s 死等。"""
        if not self.config.turbo_mode:
            self._sleep(0.25)
            nodes = self._dump_nodes()
            return nodes, get_selected_bottom_price(nodes)

        deadline = self._mono() + 0.35
        nodes: list[UiNode] = []
        bottom_price: float | None = None
        for _ in range(18):
            self._sleep(0.02)
            nodes = self._dump_nodes()
            bottom_price = get_selected_bottom_price(nodes)
            if bottom_price is not None and bottom_price > 0:
                if target_amount is not None and abs(bottom_price - target_amount) <= 0.01:
                    return nodes, bottom_price
                if prev_price is None or abs(bottom_price - prev_price) > 0.01:
                    return nodes, bottom_price
            if self._mono() >= deadline:
                break
        return nodes, bottom_price

    def _step_select_date_and_price(
        self,
        steps: list[str],
        metrics: dict[str, Any],
    ) -> RunResult | None:
        """选择场次日期、票价档位、张数并点击确认进入订单确认页。"""
        t_start = self._mono()
        deadline = self._time() + self.config.step_timeout
        nodes: list[UiNode] = []
        poll_sec = 0.03 if self.config.turbo_mode else (self.config.poll_interval_ms / 1000.0)

        while self._time() < deadline:
            nodes = self._dump_nodes()
            state = self._guard_manual_intervention(nodes, steps, metrics)
            if state == PageState.PAYMENT_PAGE:
                play_payment_alert(self.config.sound_alert)
                return RunResult(
                    status=RunStatus.REACHED_PAYMENT,
                    message="已进入付款收银台页面，请在手机上手动完成支付！",
                    steps=steps,
                    metrics=metrics,
                )
            if self._dismiss_congestion_or_notice(nodes, steps, metrics):
                continue
            if state == PageState.ORDER_CONFIRM_PAGE:
                return None
            if state == PageState.SKU_SELECT_PAGE:
                break
            self._sleep(poll_sec)

        # 0. 若配置了表演者/演出名称，先核对标题防止买错演出
        show_err = self._verify_show_matches_keyword(nodes, steps, metrics)
        if show_err is not None:
            return show_err

        # 1. 选择场次/日期（XML 文本 -> 记忆/指定索引 -> 单场自动/多场离线视觉 OCR 识别）
        if self.config.date or self.config.date_index is not None:
            date_node = find_best_date_node(nodes, self.config.date) if self.config.date else None
            fallback_reason = ""
            effective_date_idx = self.config.date_index if self.config.date_index is not None else self._resolved_date_index

            if date_node is None and effective_date_idx is not None:
                date_node, fallback_reason = find_fallback_date_node(nodes, effective_date_idx)

            if date_node is None:
                perform_items = get_container_clickable_items(nodes, DEFAULT_PERFORM_CONTAINER_ID)
                avail_performs = [n for n in perform_items if not n.is_unavailable]
                if len(avail_performs) >= 2 and self.config.date:
                    ocr_dates = ocr_recognize_nodes(self._ensure_driver(), avail_performs, engine=self._ocr_engine)
                    if ocr_dates:
                        for idx_k, ocr_txt in sorted(ocr_dates.items()):
                            print(f"  [视觉识别场次] index={idx_k} -> '{ocr_txt}'", flush=True)
                        enriched = enrich_container_nodes_with_ocr(nodes, ocr_dates, DEFAULT_PERFORM_CONTAINER_ID)
                        date_node = find_best_date_node(enriched, self.config.date)
                        if date_node is not None:
                            self._resolved_date_index = date_node.index
                            metrics["resolved_date_index"] = date_node.index
                            fallback_reason = f"通过视觉OCR识别场次：index={date_node.index} ({date_node.text})"
                        else:
                            recognized = ", ".join(f"index={k}:'{v}'" for k, v in sorted(ocr_dates.items()))
                            fallback_reason = (
                                f"视觉OCR识别到场次（{recognized}），但均未匹配目标日期 '{self.config.date}'。"
                            )
                if date_node is None and not fallback_reason:
                    date_node, fallback_reason = find_fallback_date_node(nodes, None)

            if date_node is None:
                return RunResult(
                    status=RunStatus.SOLD_OUT,
                    message=fallback_reason or f"未找到可用场次日期 '{self.config.date}'（可能该日期已售罄或尚未放出）。",
                    steps=steps,
                    metrics=metrics,
                )

            has_price_items = bool(get_container_clickable_items(nodes, DEFAULT_PRICE_CONTAINER_ID))
            skip_redundant_tap = bool(
                fallback_reason
                and self.config.date_index is None
                and self._resolved_date_index is None
                and has_price_items
            )
            if not date_node.selected and not skip_redundant_tap:
                self._click_node(date_node)
                if self.config.turbo_mode:
                    # 切换多场次后，事件驱动等待票档容器加载完成（最多 1.5s）
                    wait_end = self._mono() + 1.50
                    for _ in range(30):
                        self._sleep(0.05)
                        nodes = self._dump_nodes()
                        if get_container_clickable_items(nodes, DEFAULT_PRICE_CONTAINER_ID) or self._mono() >= wait_end:
                            break
                else:
                    self._sleep(0.5)
                    nodes = self._dump_nodes()
            self._record_step(steps, f"选择场次：{fallback_reason or date_node.combined_text or self.config.date}")

        # 2. 选择票价档位
        price_error, latest_nodes = self._select_price_with_verification(nodes, steps, metrics)
        if price_error is not None:
            return price_error
        nodes = latest_nodes

        # 3. 调整购买张数（单人默认 1 张不点加号）
        needed_extra = self.config.effective_ticket_count - 1
        if needed_extra > 0:
            plus_btn = self._find_first_node(
                nodes,
                resource_ids=("cn.damai:id/img_jia",),
                texts=("+", "＋"),
            )
            if plus_btn is None:
                nodes = self._dump_nodes()
                plus_btn = self._find_first_node(
                    nodes,
                    resource_ids=("cn.damai:id/img_jia",),
                    texts=("+", "＋"),
                )
            if plus_btn is None:
                return RunResult(
                    status=RunStatus.FAILED,
                    message=f"需要购买 {self.config.effective_ticket_count} 张，但未找到数量加号按钮。",
                    steps=steps,
                    metrics=metrics,
                )
            for _ in range(needed_extra):
                self._click_node(plus_btn)
                self._sleep(0.04 if self.config.turbo_mode else 0.08)
            self._record_step(steps, f"调整购票张数：{self.config.effective_ticket_count} 张")
            nodes = self._dump_nodes()

        # 4. 点击确定/购买进入确认订单页
        confirm_btn = self._find_first_node(
            nodes,
            resource_ids=("cn.damai:id/btn_buy_view", "cn.damai:id/btn_buy"),
            texts=("确定", "立即购买", "去结算"),
            text_contains=("确定", "去结算"),
        )
        if confirm_btn is None:
            return RunResult(
                status=RunStatus.FAILED,
                message="已选择票档，但未找到“确定”按钮进入确认订单页。",
                steps=steps,
                metrics=metrics,
            )
        self._click_node(confirm_btn)
        self._record_step(steps, f"点击选票确认：{confirm_btn.combined_text or confirm_btn.resource_id}")
        metrics["sku_ms"] = round((self._mono() - t_start) * 1000.0, 1)
        self._sleep(0.04 if self.config.turbo_mode else 0.4)
        return None

    def _select_price_with_verification(
        self,
        nodes: list[UiNode],
        steps: list[str],
        metrics: dict[str, Any],
    ) -> tuple[RunResult | None, list[UiNode]]:
        """
        执行票价选择并用底部实时单价 `cn.damai:id/tv_price` 做防买错核验，同时记忆命中索引。
        """
        target_amount = extract_price_amount(self.config.price)

        # 1. 优先文本精准匹配
        text_matched = find_best_price_node(nodes, target_price=self.config.price, price_index=None)
        if text_matched is not None:
            self._click_node(text_matched)
            self._record_step(steps, f"选择票档：{text_matched.combined_text}")
            self._sleep(0.04 if self.config.turbo_mode else 0.2)
            return None, nodes

        # 2. 使用显式配置的 price_index 或本轮会话已记忆的 _resolved_price_index
        effective_index = self.config.price_index if self.config.price_index is not None else self._resolved_price_index
        if effective_index is not None:
            idx_node = find_best_price_node(
                nodes,
                target_price=self.config.price,
                price_index=effective_index,
            )
            if idx_node is None:
                if self.config.price_index is not None:
                    return (
                        RunResult(
                            status=RunStatus.SOLD_OUT,
                            message=f"指定的票档 price_index={self.config.price_index} 不存在或当前显示为缺货登记。",
                            steps=steps,
                            metrics=metrics,
                        ),
                        nodes,
                    )
                # 记忆索引失效时清空，回落到全量探测
                self._resolved_price_index = None
            else:
                prev_price = get_selected_bottom_price(nodes)
                self._click_node(idx_node)
                after_nodes, bottom_price = self._wait_after_price_tap(prev_price, target_amount)
                if (
                    target_amount is not None
                    and bottom_price is not None
                    and bottom_price > 0
                    and abs(bottom_price - target_amount) > 0.01
                ):
                    if self.config.price_index is not None:
                        return (
                            RunResult(
                                status=RunStatus.FAILED,
                                message=(
                                    f"防买错保护触发：price_index={self.config.price_index} 实测底部单价为 "
                                    f"¥{bottom_price:g}，与目标 '{self.config.price}' (¥{target_amount:g}) 不符，已中止。"
                                ),
                                steps=steps,
                                metrics=metrics,
                            ),
                            after_nodes,
                        )
                    self._resolved_price_index = None
                else:
                    metrics["resolved_price_index"] = effective_index
                    self._record_step(
                        steps,
                        f"命中票档：index={effective_index}" + (f" (¥{bottom_price:g})" if bottom_price else ""),
                    )
                    return None, after_nodes

        # 3. 文本被隐藏且无有效索引时：先尝试局部离线 OCR（可精准区分“内场980元”与“看台980元”），再回落到 tv_price 逐档试探
        if target_amount is not None:
            all_items = get_container_clickable_items(nodes, DEFAULT_PRICE_CONTAINER_ID)
            available_items = [n for n in all_items if not n.is_unavailable]
            if not available_items:
                return (
                    RunResult(
                        status=RunStatus.SOLD_OUT,
                        message=f"全部 {len(all_items)} 个票档均处于缺货登记/售罄状态，暂无可购票档。",
                        steps=steps,
                        metrics=metrics,
                    ),
                    nodes,
                )

            prev_price = get_selected_bottom_price(nodes)
            ocr_prices = ocr_recognize_nodes(self._ensure_driver(), available_items, engine=self._ocr_engine)
            if ocr_prices:
                for idx_k, ocr_txt in sorted(ocr_prices.items()):
                    print(f"  [视觉识别票档] index={idx_k} -> '{ocr_txt}'", flush=True)
                enriched_nodes = enrich_container_nodes_with_ocr(nodes, ocr_prices, DEFAULT_PRICE_CONTAINER_ID)
                ocr_matched = find_best_price_node(enriched_nodes, target_price=self.config.price, price_index=None)
                if ocr_matched is not None:
                    self._click_node(ocr_matched)
                    after_nodes, bottom_price = self._wait_after_price_tap(prev_price, target_amount)
                    if bottom_price is None or bottom_price <= 0 or abs(bottom_price - target_amount) <= 0.01:
                        self._resolved_price_index = ocr_matched.index
                        metrics["resolved_price_index"] = ocr_matched.index
                        price_note = f"¥{bottom_price:g}" if bottom_price else self.config.price
                        self._record_step(
                            steps,
                            f"通过视觉OCR与底部单价确认命中目标票档：{ocr_matched.text} (index={ocr_matched.index}, {price_note})",
                        )
                        return None, after_nodes
                    prev_price = bottom_price
                    nodes = after_nodes

            probed_prices: list[str] = []
            latest_nodes = nodes
            for item in available_items:
                self._click_node(item)
                latest_nodes, bottom_price = self._wait_after_price_tap(prev_price, target_amount)
                prev_price = bottom_price
                if bottom_price is not None and bottom_price > 0:
                    tag = f"index={item.index}->¥{bottom_price:g}"
                    probed_prices.append(tag)
                    print(f"  [试探票档] {tag}", flush=True)
                    if abs(bottom_price - target_amount) <= 0.01:
                        self._resolved_price_index = item.index
                        metrics["resolved_price_index"] = item.index
                        self._record_step(steps, f"通过底部实时单价确认命中目标票档：index={item.index} (¥{bottom_price:g})")
                        return None, latest_nodes
                else:
                    tag = f"index={item.index}->未知"
                    probed_prices.append(tag)
                    print(f"  [试探票档] {tag}", flush=True)

            return (
                RunResult(
                    status=RunStatus.SOLD_OUT,
                    message=(
                        f"已自动跳过缺货档并探测其余 {len(available_items)} 个有票档位"
                        f"（{', '.join(probed_prices)}），均不等于目标 ¥{target_amount:g}，目标票档可能已缺货。"
                    ),
                    steps=steps,
                    metrics=metrics,
                ),
                latest_nodes,
            )

        return (
            RunResult(
                status=RunStatus.SOLD_OUT,
                message=f"未找到可用票档 '{self.config.price}'，请检查配置或运行 `uv run damai-inspect`。",
                steps=steps,
                metrics=metrics,
            ),
            nodes,
        )

    def _find_submit_button(self, nodes: list[UiNode]) -> UiNode | None:
        return self._find_first_node(
            nodes,
            texts=("立即提交", "提交订单"),
            text_contains=("立即提交", "提交订单"),
        )

    def _step_select_users_and_commit(
        self,
        steps: list[str],
        metrics: dict[str, Any],
    ) -> RunResult:
        """在确认订单页勾选观演人，提交订单并启用拥堵弹窗持续突围保护。"""
        t_start = self._mono()
        drv = self._ensure_driver()
        deadline = self._time() + max(self.config.step_timeout * 2, 4.0)
        nodes: list[UiNode] = []
        poll_sec = 0.03 if self.config.turbo_mode else (self.config.poll_interval_ms / 1000.0)

        while self._time() < deadline:
            nodes = self._dump_nodes()
            state = self._guard_manual_intervention(nodes, steps, metrics)
            if state == PageState.PAYMENT_PAGE:
                play_payment_alert(self.config.sound_alert)
                metrics["order_ms"] = round((self._mono() - t_start) * 1000.0, 1)
                return RunResult(
                    status=RunStatus.REACHED_PAYMENT,
                    message="已进入付款收银台页面，请在手机上手动完成支付！",
                    steps=steps,
                    metrics=metrics,
                )
            if self._dismiss_congestion_or_notice(nodes, steps, metrics):
                continue
            if state == PageState.ORDER_CONFIRM_PAGE:
                break

            if state not in (PageState.SKU_SELECT_PAGE, PageState.HOME_OR_MINE_PAGE) and any(
                self._find_first_node(nodes, texts=(u,), text_contains=(u,)) is not None for u in self.config.users
            ):
                break

            self._sleep(poll_sec)
        else:
            return RunResult(
                status=RunStatus.FAILED,
                message="等待进入“确认订单”页面超时。",
                steps=steps,
                metrics=metrics,
            )

        # 勾选观演人
        for user_name in self.config.users:
            user_node = self._find_first_node(nodes, texts=(user_name,), text_contains=(user_name,))
            if user_node is None:
                try:
                    drv.swipe_ext("up", scale=0.35)
                    self._sleep(0.25)
                    nodes = self._dump_nodes()
                except Exception:
                    pass
                user_node = self._find_first_node(nodes, texts=(user_name,), text_contains=(user_name,))

            if user_node is None:
                return RunResult(
                    status=RunStatus.FAILED,
                    message=f"在确认订单页未找到观演人 '{user_name}'，请确认已在大麦 App 提前添加实名观演人。",
                    steps=steps,
                    metrics=metrics,
                )
            if not user_node.checked and not user_node.selected:
                self._click_node(user_node)
                self._sleep(0.05 if self.config.turbo_mode else 0.15)
            self._record_step(steps, f"勾选观演人：{user_name}")

        # 演练模式或配置禁止提交订单时在此安全停手
        if self.config.dry_run:
            metrics["order_ms"] = round((self._mono() - t_start) * 1000.0, 1)
            return RunResult(
                status=RunStatus.DRY_RUN_DONE,
                message="演练模式（dry_run=true）已完成选票与观演人勾选，已安全停在提交订单前。",
                steps=steps,
                metrics=metrics,
            )
        if not self.config.if_commit_order:
            metrics["order_ms"] = round((self._mono() - t_start) * 1000.0, 1)
            return RunResult(
                status=RunStatus.STOPPED_BEFORE_COMMIT,
                message="配置 if_commit_order=false，已按要求停在“确认订单”页面，未点击提交订单。",
                steps=steps,
                metrics=metrics,
            )

        # 提交订单 + 拥堵弹窗突围循环
        nodes = self._dump_nodes()
        submit_btn = self._find_submit_button(nodes)
        if submit_btn is None:
            return RunResult(
                status=RunStatus.FAILED,
                message="未在确认订单页找到“立即提交 / 提交订单”按钮。",
                steps=steps,
                metrics=metrics,
            )
        self._click_node(submit_btn)
        self._record_step(steps, f"点击提交按钮：{submit_btn.combined_text}")

        breakout_window = max(8.0, self.config.congestion_retry_seconds)
        pay_deadline = self._time() + breakout_window
        check_interval = 0.08 if self.config.turbo_mode else 0.35

        while self._time() < pay_deadline:
            self._sleep(check_interval)
            nodes = self._dump_nodes()
            state = self._guard_manual_intervention(nodes, steps, metrics)

            if state == PageState.PAYMENT_PAGE:
                play_payment_alert(self.config.sound_alert)
                metrics["order_ms"] = round((self._mono() - t_start) * 1000.0, 1)
                self._record_step(steps, "到达付款收银台，已安全停手")
                return RunResult(
                    status=RunStatus.REACHED_PAYMENT,
                    message="🎉 订单已提交并进入付款收银台！请立即在手机上手动完成支付。",
                    steps=steps,
                    metrics=metrics,
                )

            # 若出现拥堵或提示弹窗，立即消除并尝试再次重击提交订单
            if self._dismiss_congestion_or_notice(nodes, steps, metrics):
                after_nodes = self._dump_nodes()
                after_state = self._guard_manual_intervention(after_nodes, steps, metrics)
                if after_state == PageState.PAYMENT_PAGE:
                    play_payment_alert(self.config.sound_alert)
                    metrics["order_ms"] = round((self._mono() - t_start) * 1000.0, 1)
                    self._record_step(steps, "突围后成功到达付款收银台，已安全停手")
                    return RunResult(
                        status=RunStatus.REACHED_PAYMENT,
                        message="🎉 拥堵突围成功，订单已进入付款收银台！请立即在手机上手动完成支付。",
                        steps=steps,
                        metrics=metrics,
                    )
                if after_state == PageState.ORDER_CONFIRM_PAGE:
                    retry_submit = self._find_submit_button(after_nodes)
                    if retry_submit is not None:
                        self._click_node(retry_submit)
                        self._record_step(steps, f"拥堵消除后重击提交：{retry_submit.combined_text}")

        return RunResult(
            status=RunStatus.FAILED,
            message=(
                f"已点击提交订单并持续突围 {breakout_window:g} 秒，仍未检测到付款收银台页面"
                "（可能遇到长队列、余票售罄或网络波动，请查看手机屏幕）。"
            ),
            steps=steps,
            metrics=metrics,
        )

    def _print_performance_report(self, result: RunResult) -> None:
        """打印毫秒级耗时剖析战报。"""
        m = result.metrics
        parts = [f"总耗时 {result.elapsed_seconds:.2f}s"]
        if "clock_offset_ms" in m:
            parts.append(f"服务器偏移 {m['clock_offset_ms']:+.1f}ms")
        if "hot_click_ms" in m:
            parts.append(f"开抢响应 {m['hot_click_ms']}ms")
        if "sku_ms" in m:
            parts.append(f"选票确认 {m['sku_ms']}ms")
        if "order_ms" in m:
            parts.append(f"下单突围 {m['order_ms']}ms")
        if m.get("congestion_hits", 0) > 0:
            parts.append(f"拥堵突围 {m['congestion_hits']}次")
        if m.get("seat_manual_handoff"):
            parts.append("含选座接管")
        if "watch_rounds" in m:
            parts.append(f"回流监控第{m['watch_rounds']}轮")
        if "resolved_price_index" in m:
            parts.append(f"命中票档index={m['resolved_price_index']}")
        print("  [性能战报] " + " | ".join(parts), flush=True)

    def _refresh_for_restock(self) -> None:
        """
        回流监控退回详情页刷新库存：
        若当前停在选票页，优先点击左上角返回按钮（`cn.damai:id/title_back_btn`），
        未找到则返回按键，促使大麦重新拉取最新余票状态。
        """
        try:
            nodes = parse_hierarchy_xml(self._last_xml) if self._last_xml else self._dump_nodes()
            if detect_page_state(nodes) == PageState.SKU_SELECT_PAGE:
                back_btn = self._find_first_node(
                    nodes,
                    resource_ids=("cn.damai:id/title_back_btn",),
                    texts=("返回",),
                )
                if back_btn is not None and self._click_node(back_btn):
                    self._sleep(0.2)
                    return
                drv = self._ensure_driver()
                if hasattr(drv, "press"):
                    drv.press("back")
                    self._sleep(0.2)
        except Exception:
            pass

    def watch_and_buy(self) -> RunResult:
        """
        余票 / 回流票持续监控模式：
        按带随机防风控抖动的间隔温和刷新库存，一旦目标票档放票瞬间下单直冲付款页。
        """
        watch_start = self._time()
        max_sec = self.config.watch_max_minutes * 60.0 if self.config.watch_max_minutes > 0 else None
        rounds = 0

        print(
            f"\n👀 已开启余票/回流票监控模式（基础间隔 {self.config.watch_interval_sec:g}s | "
            f"最长时长 {'不限时' if max_sec is None else f'{self.config.watch_max_minutes:g}分钟'}，"
            "按 Ctrl+C 随时安全退出）",
            flush=True,
        )

        while True:
            rounds += 1
            res = self.run_once()
            res.metrics["watch_rounds"] = rounds
            if res.is_terminal_success:
                self._print_performance_report(res)
                print(f"🎉 [回流监控第 {rounds} 轮成功] {res.message}", flush=True)
                return res

            elapsed_watch = self._time() - watch_start
            if max_sec is not None and elapsed_watch >= max_sec:
                return RunResult(
                    status=RunStatus.SOLD_OUT,
                    message=(
                        f"已监控 {rounds} 轮（共 {elapsed_watch:.1f} 秒，达到最长监控时长），"
                        "暂未监控到回流余票。"
                    ),
                    elapsed_seconds=round(elapsed_watch, 2),
                    steps=res.steps,
                    metrics=res.metrics,
                )

            self._refresh_for_restock()
            delay = round(self.config.watch_interval_sec * self._rng.uniform(0.75, 1.25), 2)
            print(
                f"[回流监控 #{rounds} | 已监控 {elapsed_watch:.1f}s] "
                f"暂未放票，{delay:.2f}s 后再次刷新...（按 Ctrl+C 随时安全退出）",
                flush=True,
            )
            self._sleep(delay)

    def run_once(self) -> RunResult:
        """执行单轮完整抢票流程。"""
        start_ts = self._time()
        steps: list[str] = []
        metrics: dict[str, Any] = {}
        self._last_xml = ""
        try:
            drv = self._ensure_driver()
            ensure_damai_foreground(drv, self.config.package_name)
            self._record_step(steps, "确认大麦 App 位于前台")

            self.wait_until_start_time(steps=steps, metrics=metrics)
            self._maybe_navigate_from_home(steps)

            early = self._step_select_city_and_open_sku(steps, metrics)
            if early is not None:
                early.elapsed_seconds = round(self._time() - start_ts, 2)
                self._dump_failure_snapshot(early)
                return early

            early = self._step_select_date_and_price(steps, metrics)
            if early is not None:
                early.elapsed_seconds = round(self._time() - start_ts, 2)
                self._dump_failure_snapshot(early)
                return early

            result = self._step_select_users_and_commit(steps, metrics)
            result.elapsed_seconds = round(self._time() - start_ts, 2)
            self._dump_failure_snapshot(result)
            return result
        except Exception as exc:
            err_res = RunResult(
                status=RunStatus.FAILED,
                message=f"执行异常：{exc}",
                elapsed_seconds=round(self._time() - start_ts, 2),
                steps=steps,
                metrics=metrics,
            )
            self._dump_failure_snapshot(err_res)
            return err_res

    def run(self) -> RunResult:
        """按配置执行抢票任务：watch_mode=True 进入回流监控，否则按 max_retries 执行。"""
        if self.config.watch_mode:
            return self.watch_and_buy()
        last_result = RunResult(status=RunStatus.FAILED, message="未开始执行")
        for attempt in range(1, self.config.max_retries + 1):
            print(f"\n🚀 第 {attempt}/{self.config.max_retries} 次尝试...")
            last_result = self.run_once()
            self._print_performance_report(last_result)
            print(f"结果 [{last_result.status.value}] ({last_result.elapsed_seconds:.2f}s): {last_result.message}")
            if last_result.is_terminal_success:
                return last_result
            if attempt < self.config.max_retries:
                print("⏳ 0.4 秒后开始下一轮尝试...")
                self._sleep(0.4 if self.config.turbo_mode else 1.0)
        return last_result
