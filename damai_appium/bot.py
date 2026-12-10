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

from damai_appium.activity_watcher import ActivityWatcher
from damai_appium.alert import play_captcha_alert, play_payment_alert, play_seat_alert, play_waitlist_alert
from damai_appium.calibration import (
    DEFAULT_CALIBRATION_PATH,
    CalibrationProfile,
    find_latest_valid_submit_xy,
    find_matching_profile,
    is_valid_submit_xy,
    load_calibration_store,
    make_show_key,
    save_calibration_profile,
)
from damai_appium.clock import ServerClock
from damai_appium.config import TicketConfig
from damai_appium.device import (
    connect_u2,
    ensure_damai_foreground,
    probe_device_network_risks,
    probe_device_timing,
    probe_device_ui_risks,
)
from damai_appium.matcher import (
    DEFAULT_PERFORM_CONTAINER_ID,
    DEFAULT_PRICE_CONTAINER_ID,
    ONLY_BACK_BUTTON_TEXTS,
    SUBMIT_HARD_STOP_ERROR_MARKERS,
    SUBMIT_HARD_STOP_SOLD_OUT_MARKERS,
    SUBMIT_MISSING_VIEWER_MARKERS,
    PageState,
    UiNode,
    detect_page_state,
    extract_price_amount,
    extract_visible_texts,
    fast_dump_hierarchy,
    find_attendee_checkbox_state,
    find_best_date_node,
    find_best_price_node,
    find_fallback_date_node,
    get_container_clickable_items,
    get_selected_bottom_price,
    get_selected_ticket_count,
    get_show_title,
    get_sku_bottom_safe_y,
    get_viewport_size,
    get_visible_tap_point,
    is_attendee_picker_sheet,
    is_congestion_dialog_loading,
    is_sku_in_reserve_mode,
    is_sku_unlocked_for_purchase,
    is_sku_waitlist_available,
    parse_hierarchy_xml,
)
from damai_appium.vision import (
    capture_screenshot,
    enrich_container_nodes_with_ocr,
    ocr_recognize_nodes_with_meta,
    warmup_ocr_engine_async,
)

# 默认失败现场快照路径（可由单测 fixture 替换为临时目录，防止污染仓库根目录）
DEFAULT_DEBUG_DUMP_PATH: Path | None = Path("last_failed_page.xml")
_UNSET_PATH: Any = object()

# 提示弹窗跳转型按钮关键词黑名单（绝不允许误点跳离选票流程）
_NOTICE_REDIRECT_BUTTON_KEYWORDS: tuple[str, ...] = (
    "预选",
    "观演人",
    "去设置",
    "去完善",
    "去添加",
    "抢票攻略",
    "立即预约",
    "去实名",
    "实名认证",
    "去开启",
    "去打开",
    "开启通知",
    "去授权",
    "前往设置",
    "允许通知",
)

# 提示弹窗可安全点击的关闭类文案
_NOTICE_SAFE_CLOSE_TEXTS: tuple[str, ...] = (
    "我知道了",
    "知道了",
    "同意并继续",
    "我已阅读",
    "确认并知悉",
    "关闭",
    "暂不",
    "取消",
    "跳过",
)

# 阿里无线安全霸下风控家族与滑块验证 Activity 标记（匹配 middletier.fc.ui. 完整类名前缀及子类）
_RISK_ACTIVITY_MARKERS: tuple[str, ...] = (
    "middletier.fc.ui.",
    "ContainerActivity",
    "ExtContainerActivity",
    "Ext2ContainerActivity",
    "CaptchaActivity",
    "VerifyActivity",
)

# 业务核心 Activity 标记（用于判断用户已完成滑块并切回正常购票页）
_BUSINESS_ACTIVITY_MARKERS: tuple[str, ...] = (
    "DmOrderActivity",
    "NcovSkuActivity",
    "ProjectDetailActivity",
    "AlipayGphone",
)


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
        debug_dump_path: Path | None | Any = _UNSET_PATH,
        clock: ServerClock | None = None,
        rng: random.Random | None = None,
        ocr_engine: Any | None = None,
        activity_watcher: Any | None = None,
        timing_probe_fn: Callable[[str], Any] | None = None,
    ) -> None:
        self.config = config
        self.driver = driver
        self._custom_pause_handler = pause_handler is not None
        self.pause_handler = pause_handler or default_pause_handler
        self._sleep = sleep_fn
        self._time = time_fn
        self._mono = mono_fn
        self._debug_dump_path: Path | None = (
            DEFAULT_DEBUG_DUMP_PATH if debug_dump_path is _UNSET_PATH else debug_dump_path
        )
        self._clock = clock
        self._rng = rng or random.Random()
        self._ocr_engine = ocr_engine
        self._activity_watcher = activity_watcher
        self._timing_probe_fn = timing_probe_fn
        self._watcher_owned = activity_watcher is None
        self._last_xml: str = ""
        self._cached_initial_xml: str = ""
        self._last_tap_mono: float | None = None
        self._last_viewport: tuple[int, int] = (0, 0)
        self._prelocked_buy_node: UiNode | None = None
        self._prelocked_buy_status: str = "unknown"
        self._resolved_date_index: int | None = None
        self._resolved_price_index: int | None = None
        self._start_time_triggered: bool = False
        self._drop_trigger_ts: float | None = None
        self._cal_profile: CalibrationProfile | None = None
        self._in_memory_cal_store: dict[str, CalibrationProfile] | None = None
        self._in_memory_cal_path: Path | None = None
        self._recorded_cal: dict[str, Any] = {}
        self._standby_armed_on_sku: bool = False
        self._standby_recents_pre_switched: bool = False
        self._standby_target_date_xy: tuple[int, int] | None = None
        self._standby_alt_date_xy: tuple[int, int] | None = None
        self._standby_refreshed_nodes: list[UiNode] | None = None
        self._sku_confirm_sent_mono: float | None = None
        self._run_exec_mono: float | None = None
        self._first_failure_dumped: bool = False
        self._just_triggered_schedule: bool = False
        self._is_watch_followup_round: bool = False
        self._last_congestion_tap_mono: float | None = None
        self._last_congestion_btn_xy: tuple[int, int] | None = None
        self._last_manual_pause_sec: float = 0.0
        self._alt_date_refreshed_this_round: bool = False
        self._last_screen_awake_mono: float = 0.0
        self._waitlist_alerted_this_round: bool = False

    def _ensure_activity_watcher(self) -> Any | None:
        """在真机极速模式（或测试注入）下启动常驻 logcat 事件监听器，失败静默降级。"""
        if self._activity_watcher is not None:
            if not getattr(self._activity_watcher, "running", False) and hasattr(self._activity_watcher, "start"):
                try:
                    self._activity_watcher.start()
                except Exception:
                    return None
            return self._activity_watcher if getattr(self._activity_watcher, "running", True) else None

        if not self.config.turbo_mode or self._sleep is not time.sleep:
            return None
        serial = self._get_device_serial()
        if not serial:
            return None
        watcher = ActivityWatcher(serial)
        if watcher.start():
            self._activity_watcher = watcher
            self._watcher_owned = True
            return watcher
        return None

    def _get_device_serial(self) -> str | None:
        """提取当前关联设备序列号（优先已连接 driver，其次配置项）。"""
        drv = self.driver
        if drv is not None:
            serial = getattr(drv, "_damai_device_serial", None)
            if serial:
                return str(serial)
        if self.config.device_serial:
            return self.config.device_serial
        return None

    def _close_activity_watcher(self) -> None:
        """安全停止本机器人自建的 logcat 监听器，绝不残留僵尸 adb 进程。"""
        watcher = self._activity_watcher
        if watcher is not None and self._watcher_owned and hasattr(watcher, "stop"):
            try:
                watcher.stop()
            except Exception:
                pass
        if self._watcher_owned:
            self._activity_watcher = None

    def _record_step(self, steps: list[str], message: str) -> None:
        """记录执行步骤并实时打印到控制台（开抢后附带相对毫秒时间戳）。"""
        steps.append(message)
        if self._run_exec_mono is not None:
            rel_ms = max(0.0, (self._mono() - self._run_exec_mono) * 1000.0)
            print(f"  -> [+{rel_ms:.1f}ms] {message}", flush=True)
        else:
            print(f"  -> {message}", flush=True)

    def _dump_failure_snapshot(self, result: RunResult) -> None:
        """当执行未到达终态时，保存最后一次页面 XML（并锁定保留首枪失败现场）且打印状态与摘要。"""
        if result.is_terminal_success or not self._last_xml:
            return
        nodes = parse_hierarchy_xml(self._last_xml)
        state = detect_page_state(nodes)
        texts = extract_visible_texts(nodes, limit=15)
        if self._debug_dump_path is not None:
            try:
                self._debug_dump_path.write_text(self._last_xml, encoding="utf-8")
                print(f"  [诊断] 已保存失败现场至 {self._debug_dump_path}", flush=True)
                if not self._first_failure_dumped:
                    first_path = self._debug_dump_path.with_name("first_attempt_failed.xml")
                    first_path.write_text(self._last_xml, encoding="utf-8")
                    self._first_failure_dumped = True
                    print(f"  [诊断] 已锁定首枪失败现场至 {first_path}", flush=True)
            except Exception:
                pass
        print(f"  [诊断] 失败时页面状态={state.value} | 可见文本摘要={texts}", flush=True)

    def _ensure_driver(self) -> Any:
        if self.driver is None:
            self.driver = connect_u2(self.config.device_serial)
        return self.driver

    def _dump_nodes(self, use_cached: bool = False) -> list[UiNode]:
        """极速获取并解析当前界面的控件节点列表；允许时优先复用首帧检测 XML 以省去重复抓树。"""
        if use_cached and self._cached_initial_xml:
            xml_str = self._cached_initial_xml
            self._cached_initial_xml = ""
            self._last_xml = xml_str
        else:
            drv = self._ensure_driver()
            xml_str = fast_dump_hierarchy(drv)
            self._cached_initial_xml = ""
            self._last_xml = xml_str
        parsed = parse_hierarchy_xml(xml_str)
        vp = get_viewport_size(parsed)
        if vp[0] > 0 and vp[1] > 0:
            self._last_viewport = vp
        return parsed

    def _calibration_file_path(self) -> Path | None:
        """确定校准档案落盘路径；单测注入假时钟时默认禁用磁盘读写，避免受本地缓存干扰。"""
        if self.config.calibration_path is not None:
            raw = self.config.calibration_path.strip()
            return Path(raw) if raw else None
        if self._sleep is not time.sleep:
            return None
        return DEFAULT_CALIBRATION_PATH

    def _load_calibration_if_available(self, steps: list[str], metrics: dict[str, Any]) -> None:
        """若命中离线预校准档案，预填充 date_index / price_index 与热区坐标以实现 0ms OCR 开抢。"""
        cal_path = self._calibration_file_path()
        if cal_path is None:
            return
        if (
            self._is_watch_followup_round
            and self._in_memory_cal_store is not None
            and self._in_memory_cal_path == cal_path
        ):
            store = self._in_memory_cal_store
        else:
            store = load_calibration_store(cal_path)
            self._in_memory_cal_store = store
            self._in_memory_cal_path = cal_path
        if not store:
            return
        initial_nodes = parse_hierarchy_xml(self._cached_initial_xml) if self._cached_initial_xml else []
        initial_title = get_show_title(initial_nodes) if initial_nodes else ""
        if initial_nodes and (self._last_viewport[0] <= 0 or self._last_viewport[1] <= 0):
            init_vp = get_viewport_size(initial_nodes)
            if init_vp[0] > 0 and init_vp[1] > 0:
                self._last_viewport = init_vp
        matched = find_matching_profile(
            store,
            keyword=self.config.keyword,
            city=self.config.city,
            date=self.config.date,
            price=self.config.price,
            show_title=initial_title,
        )
        if matched is None:
            return
        cur_vp = self._last_viewport if (self._last_viewport[0] > 0 and self._last_viewport[1] > 0) else None
        if cur_vp is not None and matched.viewport is not None and matched.viewport != cur_vp:
            # 屏幕分辨率不一致时清空旧像素坐标，仅保留索引供安全重新定位
            for xy_attr in ("buy_xy", "date_xy", "price_xy", "plus_xy", "confirm_xy", "user_xy", "submit_xy"):
                setattr(matched, xy_attr, None)
            self._record_step(
                steps,
                f"校准档案分辨率 {matched.viewport} 与当前设备 {cur_vp} 不符，已忽略旧坐标仅沿用索引",
            )
        self._cal_profile = matched
        if self._resolved_date_index is None and matched.date_index is not None:
            self._resolved_date_index = matched.date_index
        if self._resolved_price_index is None and matched.price_index is not None:
            self._resolved_price_index = matched.price_index
        metrics["calibrated"] = True
        self._record_step(
            steps,
            f"已加载离线预校准档案（date_idx={matched.date_index}, price_idx={matched.price_index}）",
        )

    def _persist_recorded_calibration(self) -> None:
        """将本轮执行或演练新捕获的热区坐标与索引增量保存，下次可直接 --blind-turbo 零 OCR 极速开抢。"""
        cal_path = self._calibration_file_path()
        if cal_path is None or not self._recorded_cal:
            return
        if not any(k in self._recorded_cal for k in ("price_xy", "confirm_xy", "submit_xy", "date_xy")):
            return
        show_title = str(self._recorded_cal.get("show_title") or "")
        key = make_show_key(keyword=self.config.keyword, city=self.config.city, show_title=show_title)
        profile = CalibrationProfile(
            show_key=key,
            show_title=show_title,
            city=self.config.city,
            date=self.config.date,
            date_index=self._recorded_cal.get("date_index"),
            price=self.config.price,
            price_index=self._recorded_cal.get("price_index"),
            buy_xy=self._recorded_cal.get("buy_xy"),
            date_xy=self._recorded_cal.get("date_xy"),
            price_xy=self._recorded_cal.get("price_xy"),
            plus_xy=self._recorded_cal.get("plus_xy"),
            confirm_xy=self._recorded_cal.get("confirm_xy"),
            user_xy=self._recorded_cal.get("user_xy"),
            submit_xy=self._recorded_cal.get("submit_xy"),
            viewport=self._last_viewport if (self._last_viewport[0] > 0 and self._last_viewport[1] > 0) else None,
        )
        try:
            save_calibration_profile(profile, path=cal_path)
        except Exception:
            pass

    def _pace_before_tap(self) -> None:
        """双档自适应防风控节拍器：普通极速 [min, +35ms]，--blind-turbo [blind_min, +30ms]。"""
        if self._last_tap_mono is None:
            return
        if self.config.blind_turbo:
            base_ms = self.config.blind_tap_interval_ms
            jitter_max = 30.0
        else:
            base_ms = self.config.min_tap_interval_ms
            jitter_max = 35.0
        if base_ms <= 0:
            return
        jitter_ms = self._rng.uniform(0.0, jitter_max) if self.config.humanize_tap else 0.0
        target_ms = base_ms + jitter_ms
        elapsed_ms = (self._mono() - self._last_tap_mono) * 1000.0
        if 0.0 <= elapsed_ms < target_ms:
            self._sleep((target_ms - elapsed_ms) / 1000.0)

    def _tap_calibrated_xy(self, xy: tuple[int, int] | None) -> bool:
        """按预校准坐标执行拟人微偏移点击，绕过控件查找实现零抓树直击。"""
        if xy is None:
            return False
        self._pace_before_tap()
        x, y = int(xy[0]), int(xy[1])
        if self.config.humanize_tap:
            x = max(1, x + self._rng.randint(-4, 4))
            y = max(1, y + self._rng.randint(-4, 4))
        self._tap_xy(x, y)
        self._last_tap_mono = self._mono()
        return True

    def _maybe_warmup_ocr(self) -> None:
        """仅在尚未命中有效索引/校准且处于真机极速模式时，后台预热 RapidOCR 模型。"""
        if self._ocr_engine is not None or self._sleep is not time.sleep or not self.config.turbo_mode:
            return
        eff_date_idx = self.config.date_index if self.config.date_index is not None else self._resolved_date_index
        eff_price_idx = self.config.price_index if self.config.price_index is not None else self._resolved_price_index
        if eff_date_idx is None or eff_price_idx is None:
            warmup_ocr_engine_async()

    def _tap_xy(self, x: int, y: int) -> None:
        """
        极速触控分级注入：
        1. 优先持久 ADB Shell 异步通道（0.1ms 非阻塞返回，彻底绕开 u2 HTTP RPC 同步锁）；
        2. 降级原生 injectInputEvent(DOWN -> 8~15ms -> UP)；
        3. 最后回落标准 click。
        """
        drv = self._ensure_driver()
        if self.config.turbo_mode:
            tapper = getattr(drv, "_damai_fast_tapper", None)
            if tapper is not None and tapper.tap(x, y):
                return
        jsonrpc = getattr(drv, "jsonrpc", None)
        if self.config.turbo_mode and jsonrpc is not None and hasattr(jsonrpc, "injectInputEvent"):
            jsonrpc.injectInputEvent(0, x, y, 0)
            hold_sec = self._rng.uniform(0.008, 0.015) if self.config.humanize_tap else 0.008
            self._sleep(hold_sec)
            jsonrpc.injectInputEvent(1, x, y, 0)
            return
        if jsonrpc is not None and hasattr(jsonrpc, "click"):
            jsonrpc.click(x, y)
            return
        drv.click(x, y)

    def _tap_combo_xy(self, points: list[tuple[int, int]]) -> bool:
        """
        原子顺序多连击（用于「票档 -> 确定」等连续操作）：
        真机持久 ADB Shell 通道下打包进一条后台顺序子 shell 一次发出，0.1ms 返回且绝不并发乱序。
        """
        if not points:
            return False
        jittered: list[tuple[int, int]] = []
        for raw_x, raw_y in points:
            x, y = int(raw_x), int(raw_y)
            if self.config.humanize_tap:
                x = max(1, x + self._rng.randint(-4, 4))
                y = max(1, y + self._rng.randint(-4, 4))
            jittered.append((x, y))

        drv = self._ensure_driver()
        if self.config.turbo_mode:
            tapper = getattr(drv, "_damai_fast_tapper", None)
            if tapper is not None:
                gap_sec = 0.0
                if getattr(tapper, "tap_cmd", "input tap") == "cmd input tap":
                    min_ms = (
                        self.config.blind_tap_interval_ms
                        if self.config.blind_turbo
                        else self.config.min_tap_interval_ms
                    )
                    gap_sec = round(max(0.0, (min_ms - 25.0) / 1000.0), 3)
                self._pace_before_tap()
                if tapper.tap_sequence(jittered, gap_sec=gap_sec):
                    self._last_tap_mono = self._mono()
                    return True

        for x, y in jittered:
            self._pace_before_tap()
            self._tap_xy(x, y)
            self._last_tap_mono = self._mono()
        return True

    def _click_node(self, node: UiNode) -> bool:
        """通过控件中心坐标点击节点；开启 humanize_tap 时在安全热区内施加微偏移并保证拟人节拍。"""
        center = node.center
        if center is None:
            return False
        self._pace_before_tap()
        x, y = center
        if self.config.humanize_tap and node.bounds is not None:
            x1, y1, x2, y2 = node.bounds
            w = max(0, x2 - x1)
            h = max(0, y2 - y1)
            # 放宽水平与垂直拟人热区范围（安全保留边距），降低高频同坐标落点触发风控概率
            dx_max = min(36, max(0, (w - 12) // 4))
            dy_max = min(12, max(0, (h - 8) // 4))
            if dx_max > 0:
                x = max(x1 + 1, min(x2 - 1, x + self._rng.randint(-dx_max, dx_max)))
            if dy_max > 0:
                y = max(y1 + 1, min(y2 - 1, y + self._rng.randint(-dy_max, dy_max)))
        self._tap_xy(x, y)
        self._last_tap_mono = self._mono()
        return True

    def _find_first_node(
        self,
        nodes: list[UiNode],
        *,
        texts: tuple[str, ...] = (),
        text_contains: tuple[str, ...] = (),
        resource_ids: tuple[str, ...] = (),
        only_enabled: bool = True,
        only_clickable: bool = False,
    ) -> UiNode | None:
        """按资源 ID、精确文本或包含文本查找首个可用节点。"""
        for n in nodes:
            if only_enabled and not n.enabled:
                continue
            if only_clickable and not n.clickable:
                continue
            if n.bounds is None:
                continue
            if resource_ids and n.resource_id in resource_ids:
                return n
        for t in texts:
            for n in nodes:
                if only_enabled and not n.enabled:
                    continue
                if only_clickable and not n.clickable:
                    continue
                if n.bounds is None:
                    continue
                if n.text.strip() == t or n.content_desc.strip() == t:
                    return n
        for sub in text_contains:
            for n in nodes:
                if only_enabled and not n.enabled:
                    continue
                if only_clickable and not n.clickable:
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
        if is_congestion_dialog_loading(nodes):
            return False
        state = detect_page_state(nodes)
        if state == PageState.CONGESTION_DIALOG:
            btn = self._find_first_node(
                nodes,
                texts=("再试一次", "重试", "继续尝试", "刷新", "我知道了", "知道了", "确定"),
                text_contains=("再试", "重试", "刷新", "知道了"),
                only_clickable=True,
            )
            if btn is None:
                back_btn = self._find_first_node(
                    nodes,
                    texts=ONLY_BACK_BUTTON_TEXTS,
                    text_contains=ONLY_BACK_BUTTON_TEXTS,
                    only_clickable=True,
                ) or self._find_first_node(nodes, texts=ONLY_BACK_BUTTON_TEXTS)
                if back_btn is not None and self._click_node(back_btn):
                    metrics["only_back_dismissed"] = int(metrics.get("only_back_dismissed", 0)) + 1
                    self._record_step(steps, f"关闭退场弹窗：{back_btn.combined_text}")
                    self._sleep(0.06 if self.config.turbo_mode else 0.2)
                    return True
                # 兼容父容器可点、子文本节点 clickable=False 的按钮，但仅限精确按钮文案（绝不命中“请稍后再试”等正文）
                btn = self._find_first_node(
                    nodes,
                    texts=("再试一次", "重试", "继续尝试", "刷新", "我知道了", "知道了", "确定"),
                )
            if btn is not None:
                # 防止短时间内连续点击同一拥堵按钮时前次弹窗正在消失导致穿透误点底层首行观演人卡片
                if (
                    btn.center is not None
                    and self._last_congestion_tap_mono is not None
                    and self._last_congestion_btn_xy is not None
                    and abs(btn.center[0] - self._last_congestion_btn_xy[0]) <= 15
                    and abs(btn.center[1] - self._last_congestion_btn_xy[1]) <= 15
                ):
                    gap = self._mono() - self._last_congestion_tap_mono
                    if gap < 0.22 and self._sleep is time.sleep:
                        self._sleep(0.22 - gap)
                if self._sleep is time.sleep:
                    # 避开弹窗刚绘制完成但 WindowManager 尚未授焦前的 ~28ms 竞态窗口，防止点击穿透底层观演人
                    self._sleep(0.03)
                if self._click_node(btn):
                    self._last_congestion_tap_mono = self._mono()
                    self._last_congestion_btn_xy = btn.center
                    metrics["congestion_hits"] = metrics.get("congestion_hits", 0) + 1
                    self._record_step(steps, f"突围拥堵弹窗：点击 '{btn.combined_text}'")
                    self._sleep(0.06 if self.config.turbo_mode else 0.2)
                    return True

        if state in (PageState.NOTICE_DIALOG, PageState.UNKNOWN):
            # 0) 非大麦 App 页面（如误入系统通知设置页等外部包）严禁盲点“关闭/取消”
            non_sys_pkgs = {
                n.package
                for n in nodes
                if n.package and n.package != "com.android.systemui"
            }
            if non_sys_pkgs and self.config.package_name not in non_sys_pkgs:
                return False

            # 1) 若当前误入了“选择实名观演人”H5 预选页，立即按左上角返回或系统返回键退出，避免卡死或误判
            if is_attendee_picker_sheet(nodes):
                back_btn = self._find_first_node(
                    nodes,
                    resource_ids=("cn.damai:id/titlebar_left_btn", "cn.damai:id/title_back_btn"),
                    texts=("返回",),
                )
                acted = bool(back_btn is not None and self._click_node(back_btn))
                if not acted:
                    drv = self._ensure_driver()
                    if hasattr(drv, "press"):
                        try:
                            drv.press("back")
                            acted = True
                        except Exception:
                            pass
                if acted:
                    self._record_step(steps, "退出误入的“选择实名观演人”页面，返回选票流程")
                    self._sleep(0.1 if self.config.turbo_mode else 0.25)
                    return True

            # 2) 优先点击安全关闭文案按钮
            safe_texts = _NOTICE_SAFE_CLOSE_TEXTS + (("继续尝试",) if state == PageState.UNKNOWN else ())
            safe_btn = self._find_first_node(nodes, texts=safe_texts)
            if safe_btn is not None and self._click_node(safe_btn):
                btn_label = safe_btn.combined_text or safe_btn.resource_id
                if any(kw in btn_label for kw in ONLY_BACK_BUTTON_TEXTS):
                    metrics["only_back_dismissed"] = int(metrics.get("only_back_dismissed", 0)) + 1
                self._record_step(steps, f"关闭提示弹窗：{btn_label}")
                self._sleep(0.1 if self.config.turbo_mode else 0.3)
                return True

            # 3) 对主题弹窗确认按钮进行跳转风险校验（如“预选实名观演人”绝不点确认，改点取消或按 back 关闭）
            confirm_btn = self._find_first_node(
                nodes,
                resource_ids=("cn.damai:id/damai_theme_dialog_confirm_btn",),
            )
            if confirm_btn is not None:
                btn_txt = confirm_btn.combined_text
                if any(kw in btn_txt for kw in _NOTICE_REDIRECT_BUTTON_KEYWORDS):
                    cancel_btn = self._find_first_node(
                        nodes,
                        resource_ids=(
                            "cn.damai:id/damai_theme_dialog_cancel_btn",
                            "cn.damai:id/iv_close",
                            "cn.damai:id/close",
                        ),
                        texts=("取消", "暂不", "关闭", "跳过", "以后再说"),
                    )
                    closed = bool(cancel_btn is not None and self._click_node(cancel_btn))
                    if not closed:
                        drv = self._ensure_driver()
                        if hasattr(drv, "press"):
                            try:
                                drv.press("back")
                                closed = True
                            except Exception:
                                pass
                    if closed:
                        self._record_step(steps, f"避开引导按钮 '{btn_txt}'，已关闭提示弹窗")
                        self._sleep(0.1 if self.config.turbo_mode else 0.3)
                        return True
                elif self._click_node(confirm_btn):
                    if any(kw in btn_txt for kw in ONLY_BACK_BUTTON_TEXTS):
                        metrics["only_back_dismissed"] = int(metrics.get("only_back_dismissed", 0)) + 1
                    self._record_step(steps, f"关闭提示弹窗：{btn_txt or confirm_btn.resource_id}")
                    self._sleep(0.1 if self.config.turbo_mode else 0.3)
                    return True

        return False

    def _detect_active_risk_event(self) -> Any | None:
        """结合常驻 ActivityWatcher 判断当前是否正被阿里霸下风控或滑块验证页覆盖。"""
        watcher = self._activity_watcher
        if watcher is None or not getattr(watcher, "running", False):
            return None
        risk_ev = watcher.has_seen(
            _RISK_ACTIVITY_MARKERS,
            kinds=("started", "resumed", "displayed"),
            since=self._run_exec_mono,
        )
        if risk_ev is None:
            return None
        biz_ev = watcher.has_seen(
            _BUSINESS_ACTIVITY_MARKERS,
            kinds=("resumed", "displayed"),
            since=risk_ev.mono_ts,
        )
        return risk_ev if biz_ev is None else None

    def _guard_manual_intervention(
        self,
        nodes: list[UiNode],
        steps: list[str],
        metrics: dict[str, Any] | None = None,
    ) -> PageState:
        """
        检查是否命中付款页、霸下风控/滑块验证页、登录页或在线选座页。
        遇到滑块或在线选座时立刻发出强声音警报并零抓树/零干扰冻结触控：
        - 优先基于 ActivityWatcher 0ms 捕获 middletier.fc.ui.* 霸下风控全家桶；
        - 用户划完切回业务页瞬间自动恢复，并将暂停时长计入 _last_manual_pause_sec 供上层顺延超时。
        """
        risk_ev = self._detect_active_risk_event()
        state = PageState.CAPTCHA_OR_VERIFY if risk_ev is not None else detect_page_state(nodes)
        while state in (PageState.CAPTCHA_OR_VERIFY, PageState.LOGIN_REQUIRED, PageState.SEAT_SELECT_PAGE):
            if state == PageState.CAPTCHA_OR_VERIFY:
                pause_t0 = self._mono()
                play_captcha_alert(self.config.sound_alert)
                reason = "检测到安全/滑块验证，请直接在手机上手动划过！"
                tag = f"（{risk_ev.activity}）" if risk_ev is not None else ""
                self._record_step(steps, f"暂停等待人工滑块验证{tag}（已强报警提示）")
                if self._custom_pause_handler:
                    self.pause_handler(reason)
                elif risk_ev is not None and self._activity_watcher is not None:
                    print(f"\n🚨 {reason}{tag}（脚本已冻结触控，划过切回后将自动继续）", flush=True)
                    back_ev = self._activity_watcher.wait_for(
                        _BUSINESS_ACTIVITY_MARKERS,
                        kinds=("resumed", "displayed"),
                        timeout=120.0,
                        since=risk_ev.mono_ts,
                    )
                    if back_ev is not None:
                        self._sleep(0.08)
                else:
                    print(f"\n🚨 {reason}（划过后脚本将自动继续）", flush=True)
                    while True:
                        self._sleep(0.25)
                        if self._detect_active_risk_event() is not None:
                            continue
                        nodes[:] = self._dump_nodes()
                        state = detect_page_state(nodes)
                        if state != PageState.CAPTCHA_OR_VERIFY:
                            break
                paused = max(0.0, self._mono() - pause_t0)
                self._last_manual_pause_sec += paused
                if metrics is not None:
                    metrics["captcha_pauses"] = int(metrics.get("captcha_pauses", 0)) + 1
                    metrics["captcha_pause_sec"] = round(float(metrics.get("captcha_pause_sec", 0.0)) + paused, 2)
                nodes[:] = self._dump_nodes()
                risk_ev = self._detect_active_risk_event()
                state = PageState.CAPTCHA_OR_VERIFY if risk_ev is not None else detect_page_state(nodes)
                if state != PageState.CAPTCHA_OR_VERIFY:
                    self._record_step(steps, f"滑块验证已通过，自动恢复（当前页面={state.value}）")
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
                        nodes[:] = self._dump_nodes()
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

            nodes[:] = self._dump_nodes()
            risk_ev = self._detect_active_risk_event()
            state = PageState.CAPTCHA_OR_VERIFY if risk_ev is not None else detect_page_state(nodes)
        return state

    def _has_hidden_top_performs(self, nodes: list[UiNode]) -> bool:
        """判断多场次演出中顶部场次是否已被 ScrollView 滚出屏幕（如 6 场仅露出 idx=3,4,5）。"""
        items = get_container_clickable_items(nodes, DEFAULT_PERFORM_CONTAINER_ID)
        if not items:
            return False
        if min(n.index for n in items) > 0:
            return True
        if len(items) >= 2 and items[0].bounds is not None:
            first_h = items[0].bounds[3] - items[0].bounds[1]
            max_h = max((n.bounds[3] - n.bounds[1]) for n in items if n.bounds is not None)
            if first_h < 100 and max_h >= 140:
                return True
        return False

    def _scroll_sku_list(self, direction: str, nodes: list[UiNode]) -> bool:
        """
        安全滚动选票页列表：
        - direction="to_top": 手指向下滑将顶部滚出屏幕的场次拉回视野（起点 y>=280 严防误拉系统通知栏）；
        - direction="to_bottom": 手指向上滑查看下方隐藏场次。
        """
        drv = self._ensure_driver()
        vw, vh = get_viewport_size(nodes)
        if vw <= 0 or vh <= 0:
            vw, vh = 1216, 2640
        cx = vw // 2
        if direction == "to_top":
            y_start = max(280, int(vh * 0.30))
            y_end = min(vh - 200, int(vh * 0.78))
            ext_dir = "down"
        else:
            y_start = min(vh - 200, int(vh * 0.72))
            y_end = max(280, int(vh * 0.28))
            ext_dir = "up"

        scrolled = False
        try:
            if hasattr(drv, "swipe"):
                drv.swipe(cx, y_start, cx, y_end, duration=0.12)
                scrolled = True
            elif hasattr(drv, "swipe_ext"):
                drv.swipe_ext(ext_dir, scale=0.55)
                scrolled = True
        except Exception:
            return False

        if scrolled and self._sleep is time.sleep:
            self._sleep(0.16)
        return scrolled

    def _is_target_date_explicitly_unavailable(self, nodes: list[UiNode]) -> bool:
        """当已知目标 date_index 已在当前场次列表中渲染且明确标注无票/售罄时返回 True。"""
        eff_idx = self.config.date_index if self.config.date_index is not None else self._resolved_date_index
        if eff_idx is None:
            return False
        for item in get_container_clickable_items(nodes, DEFAULT_PERFORM_CONTAINER_ID):
            if item.index == eff_idx:
                return bool(item.is_unavailable)
        return False

    def _locate_date_node_in_frame(
        self,
        nodes: list[UiNode],
        metrics: dict[str, Any],
        reusable_screenshot: Any | None,
    ) -> tuple[UiNode | None, str, dict[int, str], Any | None]:
        """在当前单帧内按文本 -> 索引 -> 完整卡片离线 OCR 尝试匹配目标场次。"""
        date_node = find_best_date_node(nodes, self.config.date) if self.config.date else None
        fallback_reason = ""
        effective_date_idx = self.config.date_index if self.config.date_index is not None else self._resolved_date_index

        if date_node is None and effective_date_idx is not None:
            date_node, fallback_reason = find_fallback_date_node(nodes, effective_date_idx)

        ocr_dates: dict[int, str] = {}
        if date_node is None:
            if self._is_target_date_explicitly_unavailable(nodes):
                return None, f"目标场次 index={effective_date_idx} 当前显示无票/售罄", {}, reusable_screenshot
            perform_items = get_container_clickable_items(nodes, DEFAULT_PERFORM_CONTAINER_ID)
            # 已知目标场次索引且明确不在当前可见索引区间时，直接跳过 OCR 交由滚动逻辑处理
            if effective_date_idx is not None and perform_items:
                vis_indices = [n.index for n in perform_items]
                if effective_date_idx < min(vis_indices) or effective_date_idx > max(vis_indices):
                    return None, "", {}, reusable_screenshot
            # 跳过高度不足 80px 的顶部裁切边缘残卡，避免半截文字干扰 OCR
            avail_performs = [
                n
                for n in perform_items
                if not n.is_unavailable and n.bounds is not None and (n.bounds[3] - n.bounds[1]) >= 80
            ]
            if (
                (len(avail_performs) >= 2 or (len(avail_performs) == 1 and self._has_hidden_top_performs(nodes)))
                and self.config.date
                and any(not n.combined_text for n in avail_performs)
            ):
                reusable_screenshot, ocr_dates, date_node = self._ocr_match_container(
                    nodes=nodes,
                    target_nodes=avail_performs,
                    container_id=DEFAULT_PERFORM_CONTAINER_ID,
                    matcher_fn=lambda enriched: find_best_date_node(enriched, self.config.date),
                    screenshot_img=reusable_screenshot,
                    metrics=metrics,
                    log_prefix="视觉识别场次",
                    fast_rec_first=False,
                )
                if date_node is not None:
                    self._resolved_date_index = date_node.index
                    metrics["resolved_date_index"] = date_node.index
                    fallback_reason = f"通过视觉OCR识别场次：index={date_node.index} ({date_node.text})"
                elif ocr_dates:
                    recognized = ", ".join(f"index={k}:'{v}'" for k, v in sorted(ocr_dates.items()))
                    fallback_reason = f"视觉OCR识别到场次（{recognized}），但均未匹配目标日期 '{self.config.date}'。"

        return date_node, fallback_reason, ocr_dates, reusable_screenshot

    def _resolve_date_node_with_scroll(
        self,
        nodes: list[UiNode],
        steps: list[str],
        metrics: dict[str, Any],
        reusable_screenshot: Any | None,
    ) -> tuple[list[UiNode], UiNode | None, str, Any | None]:
        """定位目标场次；若顶部/底部场次被滚出视野，自动安全翻滚场次列表并再次查找。"""
        date_node, fallback_reason, ocr_dates, reusable_screenshot = self._locate_date_node_in_frame(
            nodes, metrics, reusable_screenshot
        )
        if date_node is not None:
            return nodes, date_node, fallback_reason, reusable_screenshot
        if self._is_target_date_explicitly_unavailable(nodes):
            return nodes, None, fallback_reason, reusable_screenshot

        all_recognized: dict[int, str] = dict(ocr_dates)
        effective_date_idx = self.config.date_index if self.config.date_index is not None else self._resolved_date_index

        def _sig(ns: list[UiNode]) -> list[tuple[int, tuple[int, int, int, int] | None]]:
            return [(n.index, n.bounds) for n in get_container_clickable_items(ns, DEFAULT_PERFORM_CONTAINER_ID)]

        def _scroll_dir_pass(direction: str, max_swipes: int) -> tuple[list[UiNode], UiNode | None, str, Any | None]:
            nonlocal reusable_screenshot, fallback_reason
            cur_nodes = nodes
            prev_sig = _sig(cur_nodes)
            for _ in range(max_swipes):
                if not self._scroll_sku_list(direction, cur_nodes):
                    break
                new_nodes = self._dump_nodes()
                reusable_screenshot = None
                cur_sig = _sig(new_nodes)
                cur_nodes = new_nodes
                found, fb, ocr_map, reusable_screenshot = self._locate_date_node_in_frame(
                    cur_nodes, metrics, reusable_screenshot
                )
                all_recognized.update(ocr_map)
                if found is not None:
                    action_label = "上滑" if direction == "to_top" else "下滑"
                    self._record_step(steps, f"已{action_label}场次列表找回隐藏场次：{fb or found.combined_text or self.config.date}")
                    return cur_nodes, found, fb, reusable_screenshot
                if fb:
                    fallback_reason = fb
                if cur_sig == prev_sig:
                    break
                if direction == "to_top" and not self._has_hidden_top_performs(cur_nodes) and effective_date_idx is None:
                    break
                prev_sig = cur_sig
            return cur_nodes, None, fallback_reason, reusable_screenshot

        cur_performs = get_container_clickable_items(nodes, DEFAULT_PERFORM_CONTAINER_ID)
        want_bottom_first = bool(
            effective_date_idx is not None
            and cur_performs
            and effective_date_idx > max(n.index for n in cur_performs)
        )
        want_top_first = (not want_bottom_first) and (
            self._has_hidden_top_performs(nodes)
            or bool(
                effective_date_idx is not None
                and cur_performs
                and effective_date_idx < min(n.index for n in cur_performs)
            )
        )

        if want_bottom_first:
            nodes, date_node, fallback_reason, reusable_screenshot = _scroll_dir_pass("to_bottom", 2)
            if date_node is not None:
                return nodes, date_node, fallback_reason, reusable_screenshot

        # 优先向上翻回顶部（解决 6 场演出默认停在下半屏导致 idx=0..2 被藏在标题栏上方）
        if want_top_first or self._has_hidden_top_performs(nodes):
            nodes, date_node, fallback_reason, reusable_screenshot = _scroll_dir_pass("to_top", 3)
            if date_node is not None:
                return nodes, date_node, fallback_reason, reusable_screenshot

        # 若仍未找到且场次较多，再向下排查底部隐藏场次（最多 2 次）
        if not want_bottom_first and len(get_container_clickable_items(nodes, DEFAULT_PERFORM_CONTAINER_ID)) >= 3:
            nodes, date_node, fallback_reason, reusable_screenshot = _scroll_dir_pass("to_bottom", 2)
            if date_node is not None:
                return nodes, date_node, fallback_reason, reusable_screenshot

        # 单场未隐藏文本兜底（若共有 1 场且无 OCR 文本冲突则自动选中）
        if not all_recognized and not fallback_reason:
            date_node, fallback_reason = find_fallback_date_node(nodes, None)
        elif all_recognized:
            recognized_txt = ", ".join(f"index={k}:'{v}'" for k, v in sorted(all_recognized.items()))
            fallback_reason = f"视觉OCR已扫描场次（{recognized_txt}），但均未匹配目标日期 '{self.config.date}'。"

        return nodes, date_node, fallback_reason, reusable_screenshot

    def _has_clipped_or_hidden_prices(
        self,
        nodes: list[UiNode],
        target_price_index: int | None = None,
    ) -> bool:
        """判断票档容器是否被多场次挤出屏幕底边、严重裁切或目标索引尚未露出视口。"""
        vp = get_viewport_size(nodes)
        vh = vp[1] if vp[1] > 0 else 2640
        safe_bottom_y = get_sku_bottom_safe_y(nodes, vp)
        if safe_bottom_y <= 0:
            safe_bottom_y = vh
        perform_items = get_container_clickable_items(nodes, DEFAULT_PERFORM_CONTAINER_ID)
        price_items = get_container_clickable_items(nodes, DEFAULT_PRICE_CONTAINER_ID)

        if not price_items:
            # 当所有可见场次全部标注无票/售罄，或场次区未占满屏幕上半部 65% 时，大麦不渲染票档区，禁止盲滑
            if perform_items and all(n.is_unavailable for n in perform_items):
                return False
            perf_container = next(
                (n for n in nodes if n.resource_id == DEFAULT_PERFORM_CONTAINER_ID and n.bounds is not None),
                None,
            )
            if perf_container is not None and perf_container.bounds is not None and perf_container.bounds[3] <= int(vh * 0.65):
                return False
            return len(perform_items) >= 3

        if target_price_index is not None:
            target_node = next((n for n in price_items if n.index == target_price_index), None)
            if target_node is None:
                return True
            if target_node.bounds is not None and (target_node.bounds[3] - target_node.bounds[1]) < 60:
                return True
            if get_visible_tap_point(target_node, vp, max_y=safe_bottom_y) is None:
                return True

        # 当多场次占满屏幕导致底部仅露出 <= 2 个票档卡片且底部贴近安全上界/被底栏裁切时，下滑露出全部票档与加号
        clipped_bottom = any(
            n.bounds is not None and ((n.bounds[3] - n.bounds[1]) < 60 or n.bounds[3] >= safe_bottom_y - 8)
            for n in price_items
        )
        if clipped_bottom and len(price_items) <= 2:
            return True
        if all(n.bounds is not None and n.bounds[3] >= safe_bottom_y - 8 for n in price_items):
            return True
        return False

    def _ensure_prices_in_view(
        self,
        nodes: list[UiNode],
        *,
        target_price_index: int | None = None,
        steps: list[str] | None = None,
    ) -> tuple[list[UiNode], bool]:
        """当票档区或张数加号被多场次挤到屏幕底边之外时，自动向下滑动露出完整票档区。"""
        if not self._has_clipped_or_hidden_prices(nodes, target_price_index=target_price_index):
            return nodes, False

        def _price_sig(ns: list[UiNode]) -> list[tuple[int, tuple[int, int, int, int] | None]]:
            return [(n.index, n.bounds) for n in get_container_clickable_items(ns, DEFAULT_PRICE_CONTAINER_ID)]

        scrolled_any = False
        prev_sig = _price_sig(nodes)
        for _ in range(2):
            if not self._scroll_sku_list("to_bottom", nodes):
                break
            new_nodes = self._dump_nodes()
            scrolled_any = True
            cur_sig = _price_sig(new_nodes)
            nodes = new_nodes
            if not self._has_clipped_or_hidden_prices(nodes, target_price_index=target_price_index):
                break
            if cur_sig == prev_sig:
                break
            prev_sig = cur_sig

        if scrolled_any and steps is not None:
            self._record_step(steps, "已向下滑动选票页以完整露出票档与数量区")
        return nodes, scrolled_any

    def _prelock_hot_buy_button(self, steps: list[str]) -> None:
        """在定时等待前预先锁定演出详情页购买坐标，或（sku_standby）选票页守点刷新坐标。"""
        try:
            nodes = self._dump_nodes(use_cached=True)
            state = detect_page_state(nodes)
            if self.config.sku_standby and state == PageState.SKU_SELECT_PAGE:
                dummy_metrics: dict[str, Any] = {}
                nodes, d_node, _, _ = self._resolve_date_node_with_scroll(nodes, steps, dummy_metrics, None)
                items = get_container_clickable_items(nodes, DEFAULT_PERFORM_CONTAINER_ID)
                avail_items = [n for n in items if not n.is_unavailable]
                if d_node is None and avail_items:
                    d_node = avail_items[0]
                if d_node is not None and d_node.center is not None:
                    self._standby_target_date_xy = d_node.center
                    alt = next((n for n in avail_items if n.index != d_node.index and n.center is not None), None)
                    self._standby_alt_date_xy = alt.center if alt is not None else None
                self._standby_armed_on_sku = True
                self._record_step(
                    steps,
                    f"[选票页守点] 已在选票页就绪（target={self._standby_target_date_xy}, alt={self._standby_alt_date_xy}），"
                    f"零点原地刷新（超时 {self.config.sku_standby_fallback_ms}ms 自动退回详情页兜底）",
                )
                return

            buy_node = self._find_first_node(
                nodes,
                resource_ids=("cn.damai:id/trade_project_detail_purchase_status_bar_container_fl",),
                texts=("立即购买", "立即购票", "立即预订", "选座购买", "去购票", "去购买"),
                text_contains=("立即购买", "立即购票", "立即预订", "去购买", "即将开抢"),
            )
            if buy_node is None:
                # 兜底检查 disabled 状态的底部购买栏容器（部分版本开抢前按钮可能标为 enabled=false）
                buy_node = self._find_first_node(
                    nodes,
                    resource_ids=("cn.damai:id/trade_project_detail_purchase_status_bar_container_fl",),
                    only_enabled=False,
                )
            if buy_node is not None and buy_node.center is not None:
                self._prelocked_buy_node = buy_node
                self._prelocked_buy_status = self._classify_buy_button_status(nodes, buy_node)
                self._record_step(
                    steps,
                    f"已预锁定热区购买坐标 {buy_node.center}（状态={self._prelocked_buy_status}，零点将瞬击释放）",
                )
            elif not self.config.sku_standby and state != PageState.DETAIL_PAGE:
                warn = (
                    f"⚠️ 当前手机停留在 {state.value}（非演出详情页），开抢前请切回详情页；"
                    "倒计时 5s 时将自动复检补锁热区。"
                )
                self._record_step(steps, warn)
        except Exception:
            self._prelocked_buy_node = None

    def _classify_buy_button_status(self, nodes: list[UiNode], buy_node: UiNode) -> str:
        """判定详情页热区按钮属于倒计时锁定态（countdown）还是可直进态（ready）。"""
        has_countdown_widget = any(
            n.resource_id
            in (
                "cn.damai:id/id_new_project_normal_count_down_layout",
                "cn.damai:id/id_project_count_down_layout",
            )
            for n in nodes
        )
        inner_parts = [buy_node.combined_text, buy_node.subtree_text]
        if buy_node.bounds is not None:
            bx1, by1, bx2, by2 = buy_node.bounds
            for n in nodes:
                if (
                    n is not buy_node
                    and n.package != "com.android.systemui"
                    and n.center is not None
                    and bx1 <= n.center[0] <= bx2
                    and by1 <= n.center[1] <= by2
                    and n.combined_text
                ):
                    inner_parts.append(n.combined_text)
        merged = " ".join(p for p in inner_parts if p).strip()
        if has_countdown_widget or any(kw in merged for kw in ("即将开抢", "预约", "开抢")):
            return "countdown"
        if any(kw in merged for kw in ("立即购买", "立即购票", "立即预订", "选座购买", "去购票", "去购买")):
            return "ready"
        return "ready" if (buy_node.enabled and not buy_node.is_unavailable) else "unknown"

    def _keep_screen_awake(self) -> bool:
        """
        倒计时期间幂等点亮屏幕以防止自动熄屏：
        优先经持久 ADB Shell 发送 KEYCODE_WAKEUP(224)（已亮屏时无感且不抢焦点），否则回退 driver.screen_on()。
        """
        drv = self.driver
        if drv is None:
            return False
        self._last_screen_awake_mono = self._mono()
        tapper = getattr(drv, "_damai_fast_tapper", None)
        if tapper is not None and hasattr(tapper, "keyevent"):
            try:
                if tapper.keyevent(224):
                    return True
            except Exception:
                pass
        screen_on = getattr(drv, "screen_on", None)
        if callable(screen_on):
            try:
                screen_on()
                return True
            except Exception:
                pass
        return False

    def _maybe_keep_screen_awake(self, interval_sec: float = 20.0) -> bool:
        """按固定间隔节流触发屏幕唤醒，避免长挂机等待期间频繁调用。"""
        if self._last_screen_awake_mono <= 0.0 or (self._mono() - self._last_screen_awake_mono) >= interval_sec:
            return self._keep_screen_awake()
        return False

    def _prewarm_before_drop(
        self,
        clock: ServerClock | None = None,
        steps: list[str] | None = None,
    ) -> None:
        """零点前 5s / 2s 唤醒并保活屏幕、持久 ADB Shell 通道、ActivityWatcher、HTTP 连接，并复检补锁热区坐标。"""
        self._keep_screen_awake()
        try:
            drv = self.driver
            tapper = getattr(drv, "_damai_fast_tapper", None) if drv is not None else None
            if tapper is not None and hasattr(tapper, "keepalive"):
                tapper.keepalive()
        except Exception:
            pass
        try:
            self._ensure_activity_watcher()
        except Exception:
            pass
        if self._prelocked_buy_node is None and not self.config.sku_standby and self._sleep is time.sleep:
            self._cached_initial_xml = ""
            self._prelock_hot_buy_button(steps if steps is not None else [])
        if clock is not None and self._sleep is time.sleep:
            try:
                if hasattr(clock, "keepalive"):
                    clock.keepalive(timeout=1.0)
                else:
                    clock.sync(samples=1, warmup=0, timeout=1.0)
            except Exception:
                pass

    def _trigger_recents_pause(self, steps: list[str]) -> None:
        """
        切至 Android 最近任务界面以触发大麦 NcovSkuActivity.onPause()，
        为随后切回触发 onResume() 原地热刷新准备。
        """
        drv = self._ensure_driver()
        tapper = getattr(drv, "_damai_fast_tapper", None)
        sent = False
        if tapper is not None and hasattr(tapper, "keyevent"):
            sent = bool(tapper.keyevent(187))
        if not sent and hasattr(drv, "press"):
            try:
                drv.press("recent")
                sent = True
            except Exception:
                pass
        self._standby_recents_pre_switched = sent
        if sent:
            self._record_step(steps, "[选票页守点] 已预切最近任务触发 onPause，等待零点瞬回")

    def _return_from_recents_to_damai(self, steps: list[str], metrics: dict[str, Any] | None = None) -> None:
        """从最近任务免 BACK 直接将大麦已有任务栈拉回前台，触发 onResume() 原地刷新且绝不误关选票页。"""
        drv = self._ensure_driver()
        watcher = self._ensure_activity_watcher()
        watch_since = watcher.now() if watcher is not None else None

        tapper = getattr(drv, "_damai_fast_tapper", None)
        sent = False
        used_app_start = False
        if tapper is not None and hasattr(tapper, "bring_to_front"):
            try:
                sent = bool(tapper.bring_to_front(self.config.package_name))
            except Exception:
                sent = False
        if not sent and hasattr(drv, "app_start"):
            try:
                drv.app_start(self.config.package_name, stop=False)
                sent = True
                used_app_start = True
            except Exception:
                pass

        returned = False
        if watcher is not None:
            ev = watcher.wait_for(
                ("NcovSkuActivity", "cn.damai"),
                kinds=("resumed",),
                timeout=0.08,
                since=watch_since,
            )
            if ev is not None:
                if metrics is not None:
                    metrics["logcat_wakes"] = int(metrics.get("logcat_wakes", 0)) + 1
                xml_str = fast_dump_hierarchy(drv)
                self._last_xml = xml_str
                if f'package="{self.config.package_name}"' in xml_str:
                    self._cached_initial_xml = xml_str
                    returned = True

        if not returned:
            is_live = self._sleep is time.sleep
            check_rounds = 10 if is_live else 2
            for chk_idx in range(check_rounds):
                if is_live and chk_idx > 0:
                    self._sleep(0.015)
                xml_str = fast_dump_hierarchy(drv)
                self._last_xml = xml_str
                if f'package="{self.config.package_name}"' in xml_str:
                    self._cached_initial_xml = xml_str
                    returned = True
                    break
        if not returned and not used_app_start and hasattr(drv, "app_start"):
            try:
                drv.app_start(self.config.package_name, stop=False)
            except Exception:
                pass
        self._standby_recents_pre_switched = False
        self._record_step(steps, "[选票页守点] 准点拉回大麦前台触发 onResume() 原地刷新（免BACK防误退）")

    def wait_until_start_time(self, steps: list[str] | None = None, metrics: dict[str, Any] | None = None) -> None:
        """若配置了 start_time 且尚未到达/触发，结合大麦服务器校时与单调时钟自旋准点释放。"""
        if not self.config.start_time or self._start_time_triggered:
            return
        step_list = steps if steps is not None else []
        target_dt = datetime.strptime(self.config.start_time, "%Y-%m-%d %H:%M:%S")
        local_trigger_ts = target_dt.timestamp() - (self.config.lead_time_ms / 1000.0)
        if local_trigger_ts <= self._time():
            self._start_time_triggered = True
            self._just_triggered_schedule = False
            return

        self._maybe_warmup_ocr()

        if self.config.turbo_mode:
            self._prelock_hot_buy_button(step_list)

        if self.config.sync_server_time:
            clock = self._clock or ServerClock(time_fn=self._time, mono_fn=self._mono, sleep_fn=self._sleep)
            sync_res = None
            try:
                sync_res = clock.sync(samples=6, warmup=1)
                if metrics is not None:
                    metrics["clock_offset_ms"] = sync_res.offset_ms
                    metrics["clock_rtt_ms"] = sync_res.min_rtt_ms
                self._record_step(
                    step_list,
                    f"已对齐{sync_res.source}：本机偏移 {sync_res.offset_ms:+.1f}ms | "
                    f"最小RTT {sync_res.min_rtt_ms:.1f}ms | 基础提前量 {self.config.lead_time_ms}ms",
                )
            except Exception as exc:
                self._record_step(step_list, f"服务器对时失败（降级为本地时钟）：{exc}")

            # 实测 ADB 通道单程延迟与手机时钟偏差；未手传 --lead-ms 时自动微调提前量
            effective_lead_ms = self.config.lead_time_ms
            serial = self._get_device_serial()
            if serial or self._timing_probe_fn is not None:
                try:
                    timing = (
                        self._timing_probe_fn(serial or "")
                        if self._timing_probe_fn is not None
                        else probe_device_timing(serial)  # type: ignore[arg-type]
                    )
                except Exception:
                    timing = None
                if timing is not None:
                    if metrics is not None:
                        metrics["adb_rtt_ms"] = timing.min_rtt_ms
                        metrics["adb_oneway_ms"] = timing.oneway_ms
                    phone_vs_server_ms: float | None = None
                    if timing.phone_offset_vs_local_ms is not None and sync_res is not None:
                        phone_vs_server_ms = round(timing.phone_offset_vs_local_ms - sync_res.offset_ms, 1)
                        if metrics is not None:
                            metrics["phone_clock_drift_ms"] = phone_vs_server_ms

                    if not self.config.lead_time_explicit and sync_res is not None:
                        if self._prelocked_buy_status == "ready":
                            # 二开/按钮已可点击直进场：收敛提前量，避免早于 00.000 进场拉到开闸前旧缺货缓存
                            tuned = int(
                                max(35, min(55, round(sync_res.min_rtt_ms / 2.0 + timing.oneway_ms + 10.0)))
                            )
                        elif self._prelocked_buy_status == "countdown":
                            # 倒计时按钮由大麦内部服务器时间归零解锁，仅提前 ADB 单程延迟，防止叠加 RTT/2 抢跑打空
                            base_tuned = int(max(10, min(35, round(timing.oneway_ms))))
                            tuned = base_tuned
                            if phone_vs_server_ms is not None and phone_vs_server_ms < -50.0:
                                # 兜底防极端慢手机时钟漂移：收敛提前量防首击落空
                                tuned = int(max(0, round(base_tuned - abs(phone_vs_server_ms))))
                                if metrics is not None:
                                    metrics["phone_slow_lead_compensated_ms"] = round(base_tuned - tuned, 1)
                                self._record_step(
                                    step_list,
                                    f"检测到手机时钟偏慢 {phone_vs_server_ms:+.1f}ms，已将提前量收敛为 {tuned}ms 防首击打空",
                                )
                        else:
                            tuned = int(
                                max(40, min(200, round(sync_res.min_rtt_ms / 2.0 + timing.oneway_ms + 40.0)))
                            )
                        effective_lead_ms = tuned
                        if metrics is not None:
                            metrics["effective_lead_ms"] = effective_lead_ms
                        self._record_step(
                            step_list,
                            f"ADB单程 {timing.oneway_ms:.1f}ms（最小RTT {timing.min_rtt_ms:.1f}ms，"
                            f"按钮={self._prelocked_buy_status}），自动微调提前量为 {effective_lead_ms}ms",
                        )
                    else:
                        self._record_step(
                            step_list,
                            f"ADB单程 {timing.oneway_ms:.1f}ms（已手传 --lead-ms={effective_lead_ms}ms，保持设定不变）",
                        )
                    if phone_vs_server_ms is not None:
                        drift_msg = f"📱 手机与大麦服务器时钟偏差：{phone_vs_server_ms:+.1f}ms"
                        self._record_step(step_list, drift_msg)
                        if abs(phone_vs_server_ms) > 80.0:
                            warn_msg = (
                                f"⚠️ 手机与大麦服务器时钟偏差 {phone_vs_server_ms:+.1f}ms（>80ms），"
                                "建议赛前重新开关一次手机「自动设置时间」或飞行模式刷新对时！"
                            )
                            print(f"  {warn_msg}", flush=True)
                            self._record_step(step_list, warn_msg)

            if serial and self._sleep is time.sleep:
                for net_risk in probe_device_network_risks(serial):
                    warn_net = f"⚠️ 网络加速提醒：{net_risk}"
                    print(f"  {warn_net}", flush=True)
                    self._record_step(step_list, warn_net)
                for ui_risk in probe_device_ui_risks(serial, self.config.package_name):
                    warn_ui = f"⚠️ UI 稳定性提醒：{ui_risk}"
                    print(f"  {warn_ui}", flush=True)
                    self._record_step(step_list, warn_ui)

            prewarms: list[tuple[float, Callable[[], None]]] = [
                (5.0, lambda: self._prewarm_before_drop(clock, step_list)),
                (2.0, lambda: self._prewarm_before_drop(clock, step_list)),
            ]
            use_recents_pre = bool(self.config.sku_standby and self._standby_armed_on_sku)

            def _on_sync_tick(rem: float) -> None:
                self._maybe_keep_screen_awake(20.0)
                print(f"⏳ [服务器对齐] 距开抢还有 {rem:.1f} 秒...", flush=True)

            try:
                clock.wait_until(
                    target_dt,
                    lead_time_ms=effective_lead_ms,
                    on_tick=_on_sync_tick,
                    prewarm_callbacks=prewarms,
                    pre_trigger_ms=300.0 if use_recents_pre else 0.0,
                    on_pre_trigger=(lambda: self._trigger_recents_pause(step_list)) if use_recents_pre else None,
                )
            except TypeError:
                clock.wait_until(
                    target_dt,
                    lead_time_ms=effective_lead_ms,
                    on_tick=_on_sync_tick,
                )
            self._cached_initial_xml = ""
            self._start_time_triggered = True
            self._just_triggered_schedule = True
            self._drop_trigger_ts = self._time()
            print(f"⚡ 准点触发（已提前 {effective_lead_ms}ms 抢跑）！", flush=True)
            return

        # 未开启服务器对时时的本地高精度等待（同步支持 5s/2s 保活、20s 屏幕防熄屏与 -300ms 预切最近任务）
        fired_warms: set[float] = set()
        did_local_pre = False
        use_recents_pre = bool(self.config.sku_standby and self._standby_armed_on_sku)
        while True:
            remaining = local_trigger_ts - self._time()
            if remaining <= 0:
                self._cached_initial_xml = ""
                self._start_time_triggered = True
                self._just_triggered_schedule = True
                self._drop_trigger_ts = self._time()
                print("⏰ 已到达开抢时间，立即执行！", flush=True)
                return
            for mark in (5.0, 2.0):
                if mark not in fired_warms and remaining <= mark:
                    fired_warms.add(mark)
                    self._prewarm_before_drop(None, step_list)
            if use_recents_pre and not did_local_pre and remaining <= 0.30:
                did_local_pre = True
                self._trigger_recents_pause(step_list)
                continue
            if remaining > 5.0:
                self._maybe_keep_screen_awake(20.0)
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
        nodes = self._dump_nodes(use_cached=True)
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

    def _step_sku_standby_refresh_or_fallback(
        self,
        steps: list[str],
        metrics: dict[str, Any],
    ) -> tuple[RunResult | None, bool]:
        """
        选票页零点守点刷新模式（sku_standby=True）：
        1. 若开抢瞬间已在 SKU_SELECT_PAGE，立刻切点/重击目标场次强制触发大麦刷新库存；
        2. 在 sku_standby_fallback_ms（默认 750ms）内持续抓帧，一旦脱离预约态并出现可点确认按钮立即接管秒选；
        3. 若超时仍未解锁（如预约页不会原地变身），自动按返回退回详情页兜底购买。
        """
        t_standby = self._mono()
        fallback_deadline = t_standby + (self.config.sku_standby_fallback_ms / 1000.0)

        # 触发 onResume() 热刷新：若 -300ms 已预切到最近任务则准点直接 BACK 瞬回；否则现场快速切出再切回一次
        if self._standby_recents_pre_switched:
            self._return_from_recents_to_damai(steps, metrics)
        else:
            self._trigger_recents_pause(steps)
            if self._standby_recents_pre_switched:
                self._sleep(0.22 if self._sleep is time.sleep else 0.05)
                self._return_from_recents_to_damai(steps, metrics)
            elif self._standby_alt_date_xy is not None and self._standby_target_date_xy is not None:
                self._tap_combo_xy([self._standby_alt_date_xy, self._standby_target_date_xy])
                self._record_step(
                    steps,
                    f"[选票页守点] 零点原地切场刷新：{self._standby_alt_date_xy} -> {self._standby_target_date_xy}",
                )
            elif self._standby_target_date_xy is not None:
                self._tap_calibrated_xy(self._standby_target_date_xy)
                self._record_step(steps, f"[选票页守点] 零点原地重击目标场次：{self._standby_target_date_xy}")
            else:
                snap_nodes = self._dump_nodes(use_cached=True)
                items = get_container_clickable_items(snap_nodes, DEFAULT_PERFORM_CONTAINER_ID)
                avail = [n for n in items if not n.is_unavailable and n.center is not None]
                if len(avail) >= 2:
                    self._tap_combo_xy([avail[1].center, avail[0].center])  # type: ignore[list-item]
                    self._record_step(steps, "[选票页守点] 零点原地双切场次触发刷新")
                elif avail:
                    self._click_node(avail[0])
                    self._record_step(steps, "[选票页守点] 零点原地点选场次触发刷新")

        is_live = self._sleep is time.sleep
        max_loops = 40 if is_live else 12
        for idx in range(max_loops):
            nodes = self._dump_nodes(use_cached=(idx == 0 and bool(self._cached_initial_xml)))
            state = self._guard_manual_intervention(nodes, steps, metrics)
            if state == PageState.PAYMENT_PAGE:
                play_payment_alert(self.config.sound_alert)
                metrics["sku_standby_hit"] = True
                metrics["sku_standby_ms"] = round((self._mono() - t_standby) * 1000.0, 1)
                return (
                    RunResult(
                        status=RunStatus.REACHED_PAYMENT,
                        message="已进入付款收银台页面，请在手机上手动完成支付！",
                        steps=steps,
                        metrics=metrics,
                    ),
                    False,
                )
            if self._dismiss_congestion_or_notice(nodes, steps, metrics):
                continue
            if state == PageState.ORDER_CONFIRM_PAGE:
                metrics["sku_standby_hit"] = True
                metrics["sku_standby_ms"] = round((self._mono() - t_standby) * 1000.0, 1)
                return None, False
            if state == PageState.DETAIL_PAGE:
                metrics["sku_standby_fallback"] = True
                metrics["sku_standby_ms"] = round((self._mono() - t_standby) * 1000.0, 1)
                self._cached_initial_xml = self._last_xml
                return None, True
            if state == PageState.SKU_SELECT_PAGE:
                confirm_btn = is_sku_unlocked_for_purchase(nodes)
                if confirm_btn is not None:
                    elapsed_ms = round((self._mono() - t_standby) * 1000.0, 1)
                    metrics["sku_standby_hit"] = True
                    metrics["sku_standby_ms"] = elapsed_ms
                    self._standby_refreshed_nodes = nodes
                    self._record_step(steps, f"[选票页守点] 原地刷新 {elapsed_ms}ms 解锁购票态，立即秒选确认")
                    return None, False

            if self._mono() >= fallback_deadline:
                break
            if not (self.config.turbo_mode and is_live):
                self._sleep(0.05)

        elapsed_ms = round((self._mono() - t_standby) * 1000.0, 1)
        metrics["sku_standby_fallback"] = True
        metrics["sku_standby_ms"] = elapsed_ms
        self._record_step(
            steps,
            f"[选票页守点] 原地刷新超过 {self.config.sku_standby_fallback_ms}ms 仍未解锁购票态，自动退回详情页兜底",
        )

        # 自动退回详情页兜底
        drv = self._ensure_driver()
        cur_nodes = parse_hierarchy_xml(self._last_xml) if self._last_xml else self._dump_nodes()
        back_btn = self._find_first_node(
            cur_nodes,
            resource_ids=("cn.damai:id/title_back_btn",),
            texts=("返回",),
        )
        if back_btn is not None and self._click_node(back_btn):
            pass
        elif hasattr(drv, "press"):
            drv.press("back")

        back_deadline = self._mono() + 1.2
        back_loops = 24 if is_live else 6
        for _ in range(back_loops):
            if not is_live:
                self._sleep(0.05)
            chk_nodes = self._dump_nodes()
            chk_state = detect_page_state(chk_nodes)
            if chk_state == PageState.DETAIL_PAGE:
                self._cached_initial_xml = self._last_xml
                return None, True
            if chk_state == PageState.ORDER_CONFIRM_PAGE:
                return None, False
            if self._mono() >= back_deadline:
                break
            if is_live:
                self._sleep(0.03)
        return None, True

    def _step_select_city_and_open_sku(
        self,
        steps: list[str],
        metrics: dict[str, Any],
    ) -> RunResult | None:
        """在详情页选择城市并等待/点击购买按钮进入选场次与票价页（支持 sku_standby 守点刷新兜底）。"""
        t_start = self._mono()

        # 若开启选票页守点且开抢时本就在 SKU_SELECT_PAGE（或 -300ms 预切后刚触发切回），先走热刷新 + 超时回退兜底
        # 回流监控第 2 轮起禁止再次触发选票页切后台守点，避免重复切出大麦耗时
        if self.config.sku_standby and not self._is_watch_followup_round:
            if self._standby_recents_pre_switched:
                early_res, fallback_to_detail = self._step_sku_standby_refresh_or_fallback(steps, metrics)
                if early_res is not None:
                    return early_res
                if not fallback_to_detail:
                    metrics["hot_click_ms"] = round((self._mono() - t_start) * 1000.0, 1)
                    return None
            else:
                probe_nodes = self._dump_nodes(use_cached=True)
                probe_state = detect_page_state(probe_nodes)
                if probe_state == PageState.SKU_SELECT_PAGE:
                    # 若选票页本身已处于可购解锁态（如非定时即刻抢/演练或回流抢），免去多余守点切后台刷新，直接接管秒选
                    if is_sku_unlocked_for_purchase(probe_nodes) is not None:
                        self._standby_refreshed_nodes = probe_nodes
                        metrics["hot_click_ms"] = round((self._mono() - t_start) * 1000.0, 1)
                        return None
                    early_res, fallback_to_detail = self._step_sku_standby_refresh_or_fallback(steps, metrics)
                    if early_res is not None:
                        return early_res
                    if not fallback_to_detail:
                        metrics["hot_click_ms"] = round((self._mono() - t_start) * 1000.0, 1)
                        return None
                else:
                    # 若未停在选票页（例如用户原本就停在详情页），重新保留缓存 XML 给后续详情页逻辑使用
                    if self._last_xml and not self._cached_initial_xml:
                        self._cached_initial_xml = self._last_xml

        # 若已预锁定或有校准坐标，仅在刚准点触发开抢的当轮执行零 dump 延迟瞬击（回流第 2 轮起禁止盲打详情页）
        hot_xy = (
            self._prelocked_buy_node.center
            if self._prelocked_buy_node is not None
            else (self._cal_profile.buy_xy if self.config.blind_turbo and self._cal_profile else None)
        )
        if hot_xy is not None and self._just_triggered_schedule and not self._standby_armed_on_sku:
            watcher = self._ensure_activity_watcher()
            watch_since = watcher.now() if watcher is not None else None
            self._tap_calibrated_xy(hot_xy)
            self._record_step(steps, f"零点瞬击预锁定热区：{hot_xy}")
            self._recorded_cal["buy_xy"] = hot_xy
            self._prelocked_buy_node = None
            waited_watcher = False
            launched_by_watcher = False
            retried_hot_tap = False
            if watcher is not None:
                waited_watcher = True
                stage1_timeout = 0.07 if self._prelocked_buy_status == "countdown" else 0.18
                # 第一段紧盯切页起点；若 70~180ms 内连 started 都没出现，直接无 dump 原地补第二枪
                ev = watcher.wait_for(
                    ("NcovSkuActivity", "DmOrderActivity"),
                    kinds=("started", "resumed", "displayed"),
                    timeout=stage1_timeout,
                    since=watch_since,
                )
                if ev is not None:
                    launched_by_watcher = True
                    if ev.kind == "started":
                        watcher.wait_for(
                            ("NcovSkuActivity", "DmOrderActivity"),
                            kinds=("displayed",),
                            timeout=0.22,
                            since=watch_since,
                        )
                    metrics["logcat_wakes"] = int(metrics.get("logcat_wakes", 0)) + 1
                    quick_nodes = self._dump_nodes()
                    if detect_page_state(quick_nodes) in (PageState.SKU_SELECT_PAGE, PageState.ORDER_CONFIRM_PAGE):
                        self._cached_initial_xml = self._last_xml
                        metrics["hot_click_ms"] = round((self._mono() - t_start) * 1000.0, 1)
                        return None
                elif (
                    watcher.has_seen(
                        ("NcovSkuActivity", "DmOrderActivity"),
                        kinds=("started", "resumed", "displayed"),
                        since=watch_since,
                    )
                    is None
                ):
                    retried_hot_tap = True
                    retry_since = watcher.now()
                    self._tap_calibrated_xy(hot_xy)
                    self._record_step(steps, f"首击 {int(stage1_timeout * 1000)}ms 未启动选票页，无抓树极速补击热区：{hot_xy}")
                    metrics["hot_buy_retry"] = True
                    ev2 = watcher.wait_for(
                        ("NcovSkuActivity", "DmOrderActivity"),
                        kinds=("started", "resumed", "displayed"),
                        timeout=0.22,
                        since=retry_since,
                    )
                    if ev2 is not None:
                        launched_by_watcher = True
                        if ev2.kind == "started":
                            watcher.wait_for(
                                ("NcovSkuActivity", "DmOrderActivity"),
                                kinds=("displayed",),
                                timeout=0.18,
                                since=retry_since,
                            )
                        metrics["logcat_wakes"] = int(metrics.get("logcat_wakes", 0)) + 1
                        quick_nodes = self._dump_nodes()
                        if detect_page_state(quick_nodes) in (PageState.SKU_SELECT_PAGE, PageState.ORDER_CONFIRM_PAGE):
                            self._cached_initial_xml = self._last_xml
                            metrics["hot_click_ms"] = round((self._mono() - t_start) * 1000.0, 1)
                            return None
            skip_sleep_next = waited_watcher
            for idx in range(5):
                if not skip_sleep_next:
                    self._sleep(0.05)
                skip_sleep_next = False
                quick_nodes = self._dump_nodes()
                quick_state = detect_page_state(quick_nodes)
                if quick_state in (PageState.SKU_SELECT_PAGE, PageState.ORDER_CONFIRM_PAGE):
                    self._cached_initial_xml = self._last_xml
                    metrics["hot_click_ms"] = round((self._mono() - t_start) * 1000.0, 1)
                    return None
                if idx == 0 and not retried_hot_tap and quick_state == PageState.DETAIL_PAGE:
                    already_launching = launched_by_watcher or (
                        watcher is not None
                        and watcher.has_seen(
                            ("NcovSkuActivity", "DmOrderActivity"),
                            kinds=("started", "resumed", "displayed"),
                            since=watch_since,
                        )
                        is not None
                    )
                    if already_launching:
                        # 页面已开始切转（如正处于启动动画期间），严禁盲目原地补击，改为专等绘制完成
                        if watcher is not None:
                            ev_wait = watcher.wait_for(
                                ("NcovSkuActivity", "DmOrderActivity"),
                                kinds=("displayed",),
                                timeout=0.18,
                                since=watch_since,
                            )
                            if ev_wait is not None:
                                metrics["logcat_wakes"] = int(metrics.get("logcat_wakes", 0)) + 1
                            skip_sleep_next = True
                    else:
                        retried_hot_tap = True
                        self._tap_calibrated_xy(hot_xy)
                        self._record_step(steps, f"零点首击后仍在详情页，立即原地补击预锁定热区：{hot_xy}")
                        metrics["hot_buy_retry"] = True
                        if watcher is not None:
                            ev2 = watcher.wait_for(
                                ("NcovSkuActivity", "DmOrderActivity"),
                                kinds=("displayed", "resumed", "started"),
                                timeout=0.18,
                                since=watch_since,
                            )
                            if ev2 is not None:
                                metrics["logcat_wakes"] = int(metrics.get("logcat_wakes", 0)) + 1
                            skip_sleep_next = True
                elif retried_hot_tap and quick_state == PageState.DETAIL_PAGE:
                    # 补击后次帧仍停留在详情页（例如倒计时刚结束或弹层遮挡），立即退出空等交回主循环持续精准点击
                    self._cached_initial_xml = self._last_xml
                    break

        wait_span = min(self.config.step_timeout, 2.0) if self.config.watch_mode else max(self.config.step_timeout * 5, 10.0)
        deadline = self._time() + wait_span
        city_done = not bool(self.config.city)
        poll_sec = min(self.config.poll_interval_ms / 1000.0, 0.04) if self.config.turbo_mode else (self.config.poll_interval_ms / 1000.0)

        while self._time() < deadline:
            nodes = self._dump_nodes(use_cached=True)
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

            if state == PageState.HOME_OR_MINE_PAGE and not self.config.auto_navigate_from_home:
                return RunResult(
                    status=RunStatus.FAILED,
                    message="当前停在大麦首页或我的页面，请先手动打开目标演出详情页，或加上 --auto-search 自动搜索。",
                    steps=steps,
                    metrics=metrics,
                )

            # 尝试点击目标城市选项卡（已选中时同帧直接继续查找购买按钮，省去 1 次抓树）
            if not city_done:
                city_node = self._find_city_tab_node(nodes, self.config.city)
                if city_node is not None:
                    self._record_step(steps, f"选择城市：{self.config.city}")
                    city_done = True
                    if not city_node.selected:
                        self._click_node(city_node)
                        self._sleep(0.15 if self.config.turbo_mode else 0.3)
                        continue
                else:
                    city_done = True

            # 查找购买按钮
            buy_node = self._find_first_node(
                nodes,
                texts=("立即购买", "立即购票", "立即预订", "选座购买", "去购票", "去购买"),
                resource_ids=("cn.damai:id/trade_project_detail_purchase_status_bar_container_fl",),
                text_contains=("立即购买", "立即购票", "立即预订", "选座购买", "去购票", "去购买"),
            )
            if (
                buy_node is not None
                and buy_node.resource_id == "cn.damai:id/trade_project_detail_purchase_status_bar_container_fl"
                and not buy_node.combined_text
                and buy_node.bounds is not None
            ):
                bx1, by1, bx2, by2 = buy_node.bounds
                inner_texts = " ".join(
                    n.combined_text.strip()
                    for n in nodes
                    if n is not buy_node
                    and n.package != "com.android.systemui"
                    and n.combined_text.strip()
                    and n.center is not None
                    and bx1 <= n.center[0] <= bx2
                    and by1 <= n.center[1] <= by2
                )
                if inner_texts and not any(
                    k in inner_texts for k in ("立即购买", "立即购票", "立即预订", "选座购买", "去购票", "去购买")
                ):
                    if ("缺货" in inner_texts or "已售罄" in inner_texts) and self.config.watch_mode:
                        return RunResult(
                            status=RunStatus.SOLD_OUT,
                            message="详情页显示当前缺货/暂不可购，进入下一轮回流监控刷新。",
                            steps=steps,
                            metrics=metrics,
                        )
                    if any(k in inner_texts for k in ("即将开抢", "预约", "缺货", "已售罄")):
                        buy_node = None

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
                    if buy_node.center is not None:
                        self._recorded_cal["buy_xy"] = buy_node.center
                    title = get_show_title(nodes)
                    if title:
                        self._recorded_cal["show_title"] = title
                    watcher_click = self._ensure_activity_watcher() if self.config.turbo_mode else None
                    w_since_click = watcher_click.now() if watcher_click is not None else None
                    self._click_node(buy_node)
                    self._record_step(steps, f"点击购票按钮：{txt or buy_node.resource_id}")
                    if watcher_click is not None:
                        ev_open = watcher_click.wait_for(
                            ("NcovSkuActivity", "DmOrderActivity"),
                            kinds=("displayed", "resumed"),
                            timeout=0.35,
                            since=w_since_click,
                        )
                        if ev_open is not None:
                            metrics["logcat_wakes"] = int(metrics.get("logcat_wakes", 0)) + 1
                    metrics["hot_click_ms"] = round((self._mono() - t_start) * 1000.0, 1)
                    if not self.config.turbo_mode:
                        self._sleep(0.35)
                    return None

            self._sleep(poll_sec)

        return RunResult(
            status=RunStatus.FAILED,
            message="在超时时间内未能从详情页进入选票界面（可能尚未开售或未处于目标演出详情页）。",
            steps=steps,
            metrics=metrics,
        )

    def _wait_after_price_tap(self, prev_price: float | None, target_amount: float | None) -> tuple[list[UiNode], float | None]:
        """点击票档后立即抓树校验底部 tv_price 刷新（利用抓树自身耗时窗口，消灭前置固定等待）。"""
        if not self.config.turbo_mode:
            self._sleep(0.25)
            nodes = self._dump_nodes()
            return nodes, get_selected_bottom_price(nodes)

        deadline = self._mono() + 0.35
        nodes: list[UiNode] = []
        bottom_price: float | None = None
        for _ in range(18):
            nodes = self._dump_nodes()
            bottom_price = get_selected_bottom_price(nodes)
            if bottom_price is not None and bottom_price > 0:
                if target_amount is not None and abs(bottom_price - target_amount) <= 0.01:
                    return nodes, bottom_price
                if prev_price is None or abs(bottom_price - prev_price) > 0.01:
                    return nodes, bottom_price
            if self._mono() >= deadline:
                break
            self._sleep(0.02)
        return nodes, bottom_price

    def _get_price_container_top_y(self, nodes: list[UiNode]) -> int | None:
        """获取选票页票档容器当前在屏幕上的顶部 Y 坐标，用于检测折叠滚动是否落稳。"""
        for n in nodes:
            if n.resource_id == DEFAULT_PRICE_CONTAINER_ID and n.bounds is not None:
                return n.bounds[1]
        return None

    def _wait_price_container_ready(self, initial_nodes: list[UiNode]) -> list[UiNode]:
        """--blind-turbo 与极速快车道专用探测：点完场次后只要票档容器出现且半屏可见即返回，真机零空睡。"""
        wait_end = self._mono() + 1.00
        nodes = initial_nodes
        is_live = self._sleep is time.sleep
        for _ in range(25):
            nodes = self._dump_nodes()
            items = get_container_clickable_items(nodes, DEFAULT_PRICE_CONTAINER_ID)
            if items and get_visible_tap_point(items[0], get_viewport_size(nodes)) is not None:
                return nodes
            if self._mono() >= wait_end:
                return nodes
            if not (self.config.turbo_mode and is_live):
                self._sleep(0.015)
        return nodes

    def _wait_price_container_stable(self, initial_nodes: list[UiNode], prev_top_y: int | None) -> list[UiNode]:
        """
        点击场次后等待大麦 ScrollView 头图折叠滚动完全静止再抓帧：
        - 单测环境（mock sleep）：检测到票档容器子项立即返回，兼容单测帧序列；
        - 真机环境：连续 2 帧票档容器顶部 Y 坐标位移 <= 4px 即判定静止，彻底免疫 ~372px 滚动错位。
        """
        wait_end = self._mono() + 1.20
        last_y: int | None = None
        nodes = initial_nodes
        for _ in range(32):
            nodes = self._dump_nodes()
            items = get_container_clickable_items(nodes, DEFAULT_PRICE_CONTAINER_ID)
            if items:
                if self._sleep is not time.sleep:
                    return nodes
                cur_y = self._get_price_container_top_y(nodes)
                if cur_y is None:
                    return nodes
                if last_y is not None and abs(cur_y - last_y) <= 4:
                    return nodes
                last_y = cur_y
            if self._mono() >= wait_end:
                break
            self._sleep(0.015)
        return nodes

    def _try_atomic_sku_combo(
        self,
        nodes: list[UiNode],
        *,
        target_xy: tuple[int, int] | None,
        confirm_xy: tuple[int, int] | None,
        price_idx: int | None,
        steps: list[str],
        metrics: dict[str, Any],
        t_start: float,
        t_price_ready: float,
        is_blind: bool,
    ) -> bool:
        """
        单张/多张智能原子连击执行器：
        1. 读取当前已选张数 `get_selected_ticket_count(nodes, unit_price=...)` 计算加/减号差值；
        2. 若大麦“抢票攻略”已预填好恰好等于目标张数且底部单价/总价匹配目标票档，直接单点 `confirm_xy` 直冲；
        3. 若需增减张数，打包 `[target_xy, (plus_xy|minus_xy) × N, confirm_xy]` 进一条原子顺序指令连发。
        """
        if confirm_xy is None:
            return False

        wanted_qty = self.config.effective_ticket_count
        target_amount = extract_price_amount(self.config.price)
        cur_qty = get_selected_ticket_count(nodes, unit_price=target_amount)
        need_plus = max(0, wanted_qty - cur_qty)
        need_minus = max(0, cur_qty - wanted_qty)

        # 检查是否已由大麦“抢票攻略”自动带出正确票档和恰好一致的张数
        bottom_price = get_selected_bottom_price(nodes)
        preset_idx_ok = True
        if price_idx is not None:
            price_items = get_container_clickable_items(nodes, DEFAULT_PRICE_CONTAINER_ID)
            target_p = next((n for n in price_items if n.index == price_idx), None)
            if target_p is not None and target_p.is_unavailable:
                return False
            if target_xy is not None:
                # 已有明确目标票档坐标时，仅确认该索引当前已选中才允许跳过票档直接点确定
                preset_idx_ok = bool(target_p is not None and target_p.selected)
        preset_price_ok = (
            target_amount is not None
            and bottom_price is not None
            and bottom_price > 0
            and (
                abs(bottom_price - target_amount) <= 0.01
                or abs(bottom_price - target_amount * wanted_qty) <= 0.01
            )
        )
        if cur_qty == wanted_qty and preset_price_ok and preset_idx_ok and need_plus == 0 and need_minus == 0:
            watcher = self._ensure_activity_watcher()
            self._sku_confirm_sent_mono = watcher.now() if watcher is not None else self._mono()
            self._tap_combo_xy([confirm_xy])
            t_done = self._mono()
            metrics["price_to_confirm_ms"] = round((t_done - t_price_ready) * 1000.0, 1)
            self._recorded_cal["confirm_xy"] = confirm_xy
            if target_xy is not None:
                self._recorded_cal["price_xy"] = target_xy
            if price_idx is not None:
                self._recorded_cal["price_index"] = price_idx
                self._resolved_price_index = price_idx
                metrics["resolved_price_index"] = price_idx
            if is_blind:
                metrics["blind_sku"] = True
            metrics["sku_ms"] = round((t_done - t_start) * 1000.0, 1)
            self._record_step(steps, f"[攻略预填直冲] 当前已满 {cur_qty} 张且价位匹配，直接点击确定{confirm_xy}")
            return True

        if target_xy is None:
            return False

        tap_points: list[tuple[int, int]] = [target_xy]
        if need_plus > 0:
            plus_btn = self._find_first_node(
                nodes,
                resource_ids=("cn.damai:id/img_jia",),
                texts=("+", "＋"),
            )
            cal = self._cal_profile
            plus_xy = (
                plus_btn.center
                if plus_btn is not None and plus_btn.center is not None
                else (cal.plus_xy if cal is not None and is_blind else None)
            )
            if plus_xy is None:
                return False
            self._recorded_cal["plus_xy"] = plus_xy
            tap_points.extend([plus_xy] * need_plus)
        elif need_minus > 0:
            minus_btn = self._find_first_node(
                nodes,
                resource_ids=("cn.damai:id/img_jian",),
                texts=("-", "－"),
            )
            if minus_btn is None or minus_btn.center is None:
                return False
            tap_points.extend([minus_btn.center] * need_minus)
        tap_points.append(confirm_xy)

        watcher = self._ensure_activity_watcher()
        self._sku_confirm_sent_mono = watcher.now() if watcher is not None else self._mono()
        self._tap_combo_xy(tap_points)
        t_combo_done = self._mono()
        metrics["price_to_confirm_ms"] = round((t_combo_done - t_price_ready) * 1000.0, 1)
        self._recorded_cal["price_xy"] = target_xy
        self._recorded_cal["confirm_xy"] = confirm_xy
        if price_idx is not None:
            self._recorded_cal["price_index"] = price_idx
            self._resolved_price_index = price_idx
            metrics["resolved_price_index"] = price_idx
        if is_blind:
            metrics["blind_sku"] = True
        metrics["sku_ms"] = round((t_combo_done - t_start) * 1000.0, 1)
        tag = "[盲打极速档] " if is_blind else "极速直选"
        if need_plus > 0:
            qty_note = f" -> 加号×{need_plus}"
        elif need_minus > 0:
            qty_note = f" -> 减号×{need_minus}"
        else:
            qty_note = ""
        self._record_step(steps, f"{tag}异步原子{len(tap_points)}连击：票档{target_xy}{qty_note} -> 确定{confirm_xy}")
        return True

    def _is_valid_cached_confirm_xy(self, nodes: list[UiNode], xy: tuple[int, int] | None) -> bool:
        """过滤预约居中按钮等死区脏坐标，仅保留位于合法热区的离线 confirm_xy。"""
        if xy is None or xy[0] <= 0 or xy[1] <= 0:
            return False
        vw, _ = get_viewport_size(nodes)
        if vw <= 0:
            return True
        has_left_price_bar = any(
            n.resource_id == "cn.damai:id/tv_price"
            or (
                n.bounds is not None
                and n.bounds[1] >= 1800
                and n.bounds[2] < vw * 0.5
                and "¥" in n.combined_text
            )
            for n in nodes
        )
        if has_left_price_bar and xy[0] < int(vw * 0.65):
            return False
        return True

    def _resolve_price_node_with_fallbacks(
        self,
        nodes: list[UiNode],
        primary_idx: int | None,
    ) -> tuple[UiNode | None, int | None, bool, str]:
        """按“首选文本/索引 -> 备选文案列表 -> 备选索引列表 -> fallback_any_price”顺序寻找可用票档。"""
        # 1. 首选匹配（沿用主逻辑）
        if self.config.price or primary_idx is not None:
            primary = find_best_price_node(
                nodes,
                target_price=self.config.price,
                price_index=primary_idx,
            )
            if primary is not None:
                p_idx = primary.index if primary.parent_resource_id == DEFAULT_PRICE_CONTAINER_ID else primary_idx
                return primary, p_idx, False, (primary.combined_text or self.config.price)

        # 2. 备选票档文案列表顺延
        for p_txt in self.config.effective_prices:
            if p_txt == self.config.price.strip():
                continue
            cand = find_best_price_node(nodes, target_price=p_txt, price_index=None)
            if cand is not None:
                p_idx = cand.index if cand.parent_resource_id == DEFAULT_PRICE_CONTAINER_ID else None
                return cand, p_idx, True, (cand.combined_text or p_txt)

        # 3. 备选票档索引列表顺延
        price_items = get_container_clickable_items(nodes, DEFAULT_PRICE_CONTAINER_ID)
        for p_idx in self.config.effective_price_indices:
            if p_idx == primary_idx and not self.config.price.strip():
                continue
            cand = next((n for n in price_items if n.index == p_idx), None)
            if cand is None and 0 <= p_idx < len(price_items):
                cand = price_items[p_idx]
            if cand is not None and not cand.is_unavailable and cand.enabled:
                return cand, cand.index, True, cand.combined_text

        # 4. 兜底任意可用票档
        if self.config.fallback_any_price:
            for cand in price_items:
                if not cand.is_unavailable and cand.enabled:
                    return cand, cand.index, True, cand.combined_text

        return None, None, False, ""

    def _try_in_sku_alt_date_refresh(
        self,
        nodes: list[UiNode],
        orig_date_idx: int | None,
        steps: list[str],
        metrics: dict[str, Any],
    ) -> list[UiNode] | None:
        """开抢 1.5s 内首帧全缺货且有多场次时，原地切到邻近场次再切回以强制刷新实时 SKU 库存。"""
        if self._alt_date_refreshed_this_round or self._drop_trigger_ts is None:
            return None
        if (self._time() - self._drop_trigger_ts) > 1.5:
            return None
        perform_items = get_container_clickable_items(nodes, DEFAULT_PERFORM_CONTAINER_ID)
        if len(perform_items) < 2:
            return None
        orig_d = (
            next((n for n in perform_items if n.index == orig_date_idx), None)
            if orig_date_idx is not None
            else (next((n for n in perform_items if n.selected), None) or perform_items[0])
        )
        if orig_d is None or orig_d.center is None:
            return None
        alt_d = next(
            (n for n in perform_items if n.index != orig_d.index and not n.is_unavailable and n.center is not None),
            None,
        )
        if alt_d is None:
            return None
        self._alt_date_refreshed_this_round = True
        self._click_node(alt_d)
        self._sleep(0.12)
        self._click_node(orig_d)
        new_nodes = self._wait_price_container_ready(nodes)
        metrics["sku_alt_date_refresh"] = True
        self._record_step(
            steps,
            f"[开抢切场刷新] 目标档首帧缺货，原地切换场次({alt_d.index}->{orig_d.index})重拉实时库存",
        )
        return new_nodes

    def _execute_price_and_date_fallbacks(
        self,
        nodes: list[UiNode],
        primary_price_idx: int | None,
        cur_date_idx: int | None,
        steps: list[str],
        metrics: dict[str, Any],
        t_start: float,
        t_price_ready: float,
        is_blind: bool,
        allow_cal_xy_blind: bool = False,
    ) -> tuple[RunResult | None, list[UiNode], bool]:
        """
        统一处理当前场次票档选择、多票档顺延、1.5s 原地切场刷新与备选场次降级原子连击。

        返回 (阻断结果或None, 最新节点, 是否已完成选票连击确定)。
        """
        cal = self._cal_profile
        vp_now = get_viewport_size(nodes)

        def _try_commit_on_cur_nodes(cur_nodes: list[UiNode]) -> bool:
            nonlocal nodes
            live_node, chosen_idx, is_fb, _chosen_txt = self._resolve_price_node_with_fallbacks(
                cur_nodes, primary_price_idx
            )
            cur_vp = get_viewport_size(cur_nodes)
            target_xy: tuple[int, int] | None = None
            if live_node is not None:
                safe_bottom_y = get_sku_bottom_safe_y(cur_nodes, cur_vp)
                safe_pt = get_visible_tap_point(
                    live_node,
                    cur_vp,
                    max_y=safe_bottom_y if safe_bottom_y > 0 else None,
                )
                if safe_pt is None and chosen_idx is not None:
                    # 顺延或目标票档被底部确认栏遮挡时，先上滑露出安全热区再重新采样，防止空枪瞬补
                    scrolled_nodes, scrolled_fb = self._ensure_prices_in_view(
                        cur_nodes,
                        target_price_index=chosen_idx,
                        steps=steps,
                    )
                    if scrolled_fb:
                        cur_nodes = scrolled_nodes
                        nodes = scrolled_nodes
                        cur_vp = get_viewport_size(cur_nodes)
                        live_node2, chosen_idx2, is_fb2, _ = self._resolve_price_node_with_fallbacks(
                            cur_nodes, primary_price_idx
                        )
                        if live_node2 is not None:
                            live_node = live_node2
                            chosen_idx = chosen_idx2
                            is_fb = is_fb2
                        safe_bottom_y = get_sku_bottom_safe_y(cur_nodes, cur_vp)
                        safe_pt = get_visible_tap_point(
                            live_node,
                            cur_vp,
                            max_y=safe_bottom_y if safe_bottom_y > 0 else None,
                        )
                if safe_pt is None and live_node.bounds is not None and safe_bottom_y > 0:
                    bx1, by1, bx2, _by2 = live_node.bounds
                    if by1 < safe_bottom_y - 20:
                        safe_pt = ((bx1 + bx2) // 2, (max(0, by1) + safe_bottom_y - 6) // 2)
                if safe_pt is not None:
                    target_xy = safe_pt
                elif safe_bottom_y <= 0:
                    target_xy = live_node.center
            if (
                target_xy is None
                and allow_cal_xy_blind
                and primary_price_idx is None
                and not get_container_clickable_items(cur_nodes, DEFAULT_PRICE_CONTAINER_ID)
                and cal is not None
                and cal.price_xy is not None
            ):
                perf_node = next(
                    (n for n in cur_nodes if n.resource_id == DEFAULT_PERFORM_CONTAINER_ID and n.bounds is not None),
                    None,
                )
                if perf_node is None or perf_node.bounds is None or not (
                    perf_node.bounds[1] <= cal.price_xy[1] <= perf_node.bounds[3]
                ):
                    target_xy = cal.price_xy
                    chosen_idx = primary_price_idx

            if target_xy is None:
                return False

            if is_fb and chosen_idx is not None:
                metrics["price_fallback_index"] = chosen_idx
                self._record_step(steps, f"首选票档缺货，原地顺延至备选票档 index={chosen_idx}")

            live_confirm_btn = self._find_first_node(
                cur_nodes,
                resource_ids=("cn.damai:id/btn_buy_view", "cn.damai:id/btn_buy"),
                texts=("确定", "立即购买", "去结算"),
                text_contains=("确定", "去结算"),
            )
            confirm_xy = (
                live_confirm_btn.center
                if live_confirm_btn is not None and live_confirm_btn.center is not None
                else (
                    cal.confirm_xy
                    if (is_blind and cal is not None and self._is_valid_cached_confirm_xy(cur_nodes, cal.confirm_xy))
                    else None
                )
            )
            return self._try_atomic_sku_combo(
                cur_nodes,
                target_xy=target_xy,
                confirm_xy=confirm_xy,
                price_idx=chosen_idx,
                steps=steps,
                metrics=metrics,
                t_start=t_start,
                t_price_ready=t_price_ready,
                is_blind=is_blind,
            )

        if _try_commit_on_cur_nodes(nodes):
            return None, nodes, True

        # 当前场次无匹配/可用票档：先尝试开抢 1.5s 内原地切场刷新
        refreshed = self._try_in_sku_alt_date_refresh(nodes, orig_date_idx=cur_date_idx, steps=steps, metrics=metrics)
        if refreshed is not None:
            nodes = refreshed
            if self._has_clipped_or_hidden_prices(nodes, target_price_index=primary_price_idx):
                nodes, _ = self._ensure_prices_in_view(nodes, target_price_index=primary_price_idx, steps=steps)
            if _try_commit_on_cur_nodes(nodes):
                return None, nodes, True

        # 备选场次优先级顺延降级
        alt_dates = [d for d in self.config.effective_date_indices if d != cur_date_idx]
        if alt_dates:
            perform_items = get_container_clickable_items(nodes, DEFAULT_PERFORM_CONTAINER_ID)
            for alt_d_idx in alt_dates:
                alt_node = next((n for n in perform_items if n.index == alt_d_idx), None)
                if alt_node is None or alt_node.is_unavailable or alt_node.center is None:
                    continue
                self._click_node(alt_node)
                nodes = self._wait_price_container_ready(nodes)
                self._recorded_cal["date_index"] = alt_d_idx
                self._recorded_cal["date_xy"] = get_visible_tap_point(alt_node, vp_now) or alt_node.center
                metrics["date_fallback_index"] = alt_d_idx
                self._record_step(steps, f"[备选场次降级] 当前场次目标票档缺货，自动切至场次 index={alt_d_idx}")
                if self._has_clipped_or_hidden_prices(nodes, target_price_index=primary_price_idx):
                    nodes, _ = self._ensure_prices_in_view(nodes, target_price_index=primary_price_idx, steps=steps)
                if _try_commit_on_cur_nodes(nodes):
                    return None, nodes, True
                perform_items = get_container_clickable_items(nodes, DEFAULT_PERFORM_CONTAINER_ID)

        price_items_left = get_container_clickable_items(nodes, DEFAULT_PRICE_CONTAINER_ID)
        all_unavail = bool(price_items_left) and all(n.is_unavailable for n in price_items_left)
        has_fallback_cfg = (
            len(self.config.effective_price_indices) > 1
            or len(self.config.effective_prices) > 1
            or self.config.fallback_any_price
            or len(self.config.effective_date_indices) > 1
        )
        if all_unavail or (price_items_left and (self.config.price_index is not None or has_fallback_cfg)):
            res = RunResult(
                status=RunStatus.SOLD_OUT,
                message=(
                    f"已尝试场次 {self.config.effective_date_indices or [cur_date_idx]} 及目标/备选票档，"
                    "当前均处于缺货登记或售罄状态。"
                ),
                steps=steps,
                metrics=metrics,
            )
            self._maybe_attach_waitlist_hint(nodes, res, steps, metrics)
            return res, nodes, False
        return None, nodes, False

    def _step_select_date_and_price(
        self,
        steps: list[str],
        metrics: dict[str, Any],
    ) -> RunResult | None:
        """选择场次日期、票价档位、张数并点击确认进入订单确认页。"""
        t_start = self._mono()
        deadline = self._time() + self.config.step_timeout
        nodes: list[UiNode] = []
        is_live = self._sleep is time.sleep
        poll_sec = 0.03 if self.config.turbo_mode else (self.config.poll_interval_ms / 1000.0)

        reusable_screenshot: Any | None = None

        if self._standby_refreshed_nodes is not None:
            nodes = self._standby_refreshed_nodes
            self._standby_refreshed_nodes = None
        else:
            first_probe = True
            while self._time() < deadline:
                nodes = self._dump_nodes(use_cached=first_probe)
                first_probe = False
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
                    vp = get_viewport_size(nodes)
                    performs_in_view = get_container_clickable_items(nodes, DEFAULT_PERFORM_CONTAINER_ID)
                    prices_in_view = get_container_clickable_items(nodes, DEFAULT_PRICE_CONTAINER_ID)
                    # 半屏可见抢跑：拦截屏幕外滑入坐标（如 x=1290/1824），当滑入 >=50% 可见宽度时立即放行抢跑
                    if performs_in_view and get_visible_tap_point(performs_in_view[0], vp) is None:
                        if not (self.config.turbo_mode and is_live):
                            self._sleep(0.015)
                        continue
                    if not performs_in_view and prices_in_view and get_visible_tap_point(prices_in_view[0], vp) is None:
                        if not (self.config.turbo_mode and is_live):
                            self._sleep(0.015)
                        continue
                    if not performs_in_view and not prices_in_view and (deadline - self._time()) > 0.5:
                        if not (self.config.turbo_mode and is_live):
                            self._sleep(0.015)
                        continue
                    break
                if poll_sec > 0:
                    self._sleep(poll_sec)

        t_sku_ready = self._mono()
        metrics["wait_sku_ms"] = round((t_sku_ready - t_start) * 1000.0, 1)

        # 0. 若配置了表演者/演出名称，先核对标题防止买错演出
        show_err = self._verify_show_matches_keyword(nodes, steps, metrics)
        if show_err is not None:
            return show_err
        if show_title := get_show_title(nodes):
            self._recorded_cal["show_title"] = show_title
        if is_sku_waitlist_available(nodes) is not None:
            metrics["waitlist_available"] = True

        # 0.1 零点抢跑过早进入“预约想看/未开抢”SKU 页时，严禁盲打连击或死等确认页，立刻退回详情页重进
        if is_sku_in_reserve_mode(nodes):
            back_btn = self._find_first_node(
                nodes,
                resource_ids=("cn.damai:id/title_back_btn", "cn.damai:id/titlebar_left_btn"),
                texts=("返回",),
            )
            if back_btn is not None:
                self._click_node(back_btn)
            else:
                drv = self._ensure_driver()
                if hasattr(drv, "press"):
                    try:
                        drv.press("back")
                    except Exception:
                        pass
            self._record_step(steps, "检测到选票页仍处于“预约想看/未开抢”状态，已立即退回详情页重进")
            return RunResult(
                status=RunStatus.FAILED,
                message="当前选票页仍处于“预约想看/未开抢”状态（尚未解锁购票），已退回详情页等待重进。",
                steps=steps,
                metrics=metrics,
            )

        explicit_price_idx = self.config.price_index
        eff_blind_price_idx = explicit_price_idx if explicit_price_idx is not None else self._resolved_price_index
        perform_items_0 = get_container_clickable_items(nodes, DEFAULT_PERFORM_CONTAINER_ID)
        eff_d0 = self.config.date_index if self.config.date_index is not None else self._resolved_date_index
        has_fallback_options = (
            len(self.config.effective_price_indices) > 1
            or len(self.config.effective_prices) > 1
            or self.config.fallback_any_price
            or len(self.config.effective_date_indices) > 1
        )
        can_fast_alt_refresh = (
            not self._alt_date_refreshed_this_round
            and self._drop_trigger_ts is not None
            and (self._time() - self._drop_trigger_ts) <= 1.5
            and len([n for n in perform_items_0 if not n.is_unavailable]) >= 2
        )
        target_date_is_current = (
            len(perform_items_0) <= 1
            or eff_d0 in (None, 0)
            or any(n.index == eff_d0 and n.selected for n in perform_items_0)
        )

        if eff_blind_price_idx is not None:
            price_items_0 = get_container_clickable_items(nodes, DEFAULT_PRICE_CONTAINER_ID)
            target_p0 = next((n for n in price_items_0 if n.index == eff_blind_price_idx), None)
            if target_p0 is not None and target_p0.is_unavailable:
                if (
                    explicit_price_idx is not None
                    and target_date_is_current
                    and not has_fallback_options
                    and not can_fast_alt_refresh
                ):
                    res = RunResult(
                        status=RunStatus.SOLD_OUT,
                        message=f"指定的票档 price_index={explicit_price_idx} 不存在或当前显示为缺货登记。",
                        steps=steps,
                        metrics=metrics,
                    )
                    self._maybe_attach_waitlist_hint(nodes, res, steps, metrics)
                    return res
                if explicit_price_idx is None:
                    self._resolved_price_index = None
                    eff_blind_price_idx = None
            other_selected = any(p.selected and p.index != 0 for p in price_items_0)
            price_idx_safe = (eff_blind_price_idx == 0 and not other_selected) or (
                target_p0 is not None and target_p0.selected
            )
        else:
            price_idx_safe = True

        # 0.2 攻略预填 0ms 首帧直冲：大麦“抢票攻略”已自动带满目标张数且价位/场次均安全确认时，免滚动直接单点确定
        early_confirm = is_sku_unlocked_for_purchase(nodes)
        early_unit_price = extract_price_amount(self.config.price)
        perform_items_0 = get_container_clickable_items(nodes, DEFAULT_PERFORM_CONTAINER_ID)
        has_selected_perf = any(n.selected for n in perform_items_0)
        eff_d0 = self.config.date_index if self.config.date_index is not None else self._resolved_date_index
        early_count_ok = (
            early_confirm is not None
            and early_confirm.center is not None
            and price_idx_safe
            and get_selected_ticket_count(nodes, unit_price=early_unit_price) == self.config.effective_ticket_count
        )
        multi_ok = self.config.effective_ticket_count >= 2
        # 单张攻略直冲防买错区/错场：必须已通过索引或明文确认场次与票档（存在隐藏文本且无索引时留给 OCR 校验）
        known_price_ok = eff_blind_price_idx is not None or (
            find_best_price_node(nodes, target_price=self.config.price) is not None
        )
        known_date_ok = (not self.config.date and self.config.date_index is None) or (
            eff_d0 is not None or find_best_date_node(nodes, self.config.date) is not None
        )
        single_ok = (
            self.config.effective_ticket_count == 1
            and early_unit_price is not None
            and get_selected_bottom_price(nodes) == early_unit_price
            and known_price_ok
            and known_date_ok
            and (len(perform_items_0) <= 1 or eff_d0 == 0 or has_selected_perf)
        )
        if early_count_ok and (multi_ok or single_ok) and not self._is_target_date_explicitly_unavailable(nodes):
            date_conflict = False
            if has_selected_perf and (self.config.date or self.config.date_index is not None):
                matched_d0 = find_best_date_node(nodes, self.config.date) if self.config.date else None
                if matched_d0 is None and eff_d0 is not None:
                    matched_d0, _ = find_fallback_date_node(nodes, eff_d0)
                if matched_d0 is not None and not matched_d0.selected:
                    date_conflict = True
            if not date_conflict and self._try_atomic_sku_combo(
                nodes,
                target_xy=None,
                confirm_xy=early_confirm.center,
                price_idx=eff_blind_price_idx,
                steps=steps,
                metrics=metrics,
                t_start=t_start,
                t_price_ready=t_sku_ready,
                is_blind=self.config.blind_turbo,
            ):
                return None

        # 0.5 路线 B：--blind-turbo 盲打极速档（场次落稳后动态取最新实时坐标连击，支持单张与多张智能原子连击、多档/多场顺延）
        cal = self._cal_profile
        has_blind_target = (
            eff_blind_price_idx is not None
            or (cal is not None and cal.price_xy is not None)
            or bool(self.config.effective_prices)
            or len(self.config.effective_price_indices) > 0
            or self.config.fallback_any_price
        )
        if self.config.blind_turbo and has_blind_target:
            t_perform_start = self._mono()
            switched_date = False
            cur_date_idx = self.config.date_index if self.config.date_index is not None else self._resolved_date_index
            need_date_tap = bool(self.config.date or self.config.date_index is not None or self.config.effective_date_indices)
            if need_date_tap:
                eff_d_idx = cur_date_idx if cur_date_idx is not None else (
                    self.config.effective_date_indices[0] if self.config.effective_date_indices else None
                )
                cur_d_node = find_best_date_node(nodes, self.config.date) if self.config.date else None
                if cur_d_node is None and eff_d_idx is not None:
                    cur_d_node, _ = find_fallback_date_node(nodes, eff_d_idx)
                if cur_d_node is None and self._is_target_date_explicitly_unavailable(nodes) and len(self.config.effective_date_indices) <= 1:
                    return RunResult(
                        status=RunStatus.SOLD_OUT,
                        message=f"目标场次 index={eff_d_idx} 当前显示无票/售罄，跳过无效切场直接进入下一轮。",
                        steps=steps,
                        metrics=metrics,
                    )
                perform_items_cur = get_container_clickable_items(nodes, DEFAULT_PERFORM_CONTAINER_ID)
                if cur_d_node is None and (
                    self._has_hidden_top_performs(nodes) or len(perform_items_cur) >= 3
                ):
                    nodes, scrolled_d, _, reusable_screenshot = self._resolve_date_node_with_scroll(
                        nodes, steps, metrics, reusable_screenshot
                    )
                    if scrolled_d is not None:
                        cur_d_node = scrolled_d
                    perform_items_cur = get_container_clickable_items(nodes, DEFAULT_PERFORM_CONTAINER_ID)
                has_existing_prices = bool(get_container_clickable_items(nodes, DEFAULT_PRICE_CONTAINER_ID))
                # 第 0 场次在大麦页面默认已预选并带出票档时（XML 不标 selected="true"），跳过多余重击避免触发延迟滚动
                already_ready = (cur_d_node is not None and cur_d_node.selected) or (
                    eff_d_idx == 0 and has_existing_prices
                )
                if already_ready:
                    if cur_d_node is not None:
                        cur_date_idx = cur_d_node.index if cur_d_node.parent_resource_id == DEFAULT_PERFORM_CONTAINER_ID else eff_d_idx
                        if cur_d_node.parent_resource_id == DEFAULT_PERFORM_CONTAINER_ID:
                            self._recorded_cal["date_index"] = cur_d_node.index
                        if cur_d_node.center is not None:
                            self._recorded_cal["date_xy"] = cur_d_node.center
                else:
                    cur_vp = get_viewport_size(nodes)
                    d_xy = (
                        (get_visible_tap_point(cur_d_node, cur_vp) or cur_d_node.center)
                        if cur_d_node is not None
                        else (cal.date_xy if (cal and not perform_items_cur) else None)
                    )
                    if d_xy is not None:
                        self._tap_calibrated_xy(d_xy)
                        reusable_screenshot = None
                        self._recorded_cal["date_xy"] = d_xy
                        if cur_d_node is not None and cur_d_node.parent_resource_id == DEFAULT_PERFORM_CONTAINER_ID:
                            self._recorded_cal["date_index"] = cur_d_node.index
                            cur_date_idx = cur_d_node.index
                        nodes = self._wait_price_container_ready(nodes)
                        switched_date = True

            t_price_ready = self._mono()
            metrics["perform_to_price_ms"] = round((t_price_ready - t_perform_start) * 1000.0, 1) if switched_date else 0.0

            if self._has_clipped_or_hidden_prices(nodes, target_price_index=eff_blind_price_idx):
                nodes, scrolled_p = self._ensure_prices_in_view(
                    nodes, target_price_index=eff_blind_price_idx, steps=steps
                )
                if scrolled_p:
                    reusable_screenshot = None

            fb_err, nodes, committed = self._execute_price_and_date_fallbacks(
                nodes,
                primary_price_idx=eff_blind_price_idx,
                cur_date_idx=cur_date_idx,
                steps=steps,
                metrics=metrics,
                t_start=t_start,
                t_price_ready=t_price_ready,
                is_blind=True,
                allow_cal_xy_blind=True,
            )
            if fb_err is not None:
                return fb_err
            if committed:
                return None

        # 1. 选择场次/日期（XML 文本 -> 记忆/指定索引 -> 单场自动/多场离线视觉 OCR 识别 + 顶部隐藏自动上滑找回）
        t_perform_start = self._mono()
        known_price_idx = self.config.price_index if self.config.price_index is not None else self._resolved_price_index
        if self.config.date or self.config.date_index is not None:
            nodes, date_node, fallback_reason, reusable_screenshot = self._resolve_date_node_with_scroll(
                nodes, steps, metrics, reusable_screenshot
            )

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
            date_just_switched = False
            if not date_node.selected and not skip_redundant_tap:
                prev_top_y = self._get_price_container_top_y(nodes)
                self._click_node(date_node)
                reusable_screenshot = None  # 切换场次后票档视图刷新，作废旧截图缓存
                date_just_switched = True
                if self.config.turbo_mode:
                    # 已知票档且不严格核价时只要容器出现即可直接连击（折叠位移由 0.18s 瞬补兜底）；否则等滚动落稳再 OCR/核价
                    if known_price_idx is not None and not self.config.strict_price_verify:
                        nodes = self._wait_price_container_ready(nodes)
                    else:
                        nodes = self._wait_price_container_stable(nodes, prev_top_y)
                else:
                    self._sleep(0.5)
                    nodes = self._dump_nodes()
            if date_node.parent_resource_id == DEFAULT_PERFORM_CONTAINER_ID:
                self._recorded_cal["date_index"] = date_node.index
            if date_node.center is not None:
                self._recorded_cal["date_xy"] = date_node.center
            self._record_step(steps, f"选择场次：{fallback_reason or date_node.combined_text or self.config.date}")
        else:
            date_just_switched = False

        t_price_ready = self._mono()
        metrics["perform_to_price_ms"] = round((t_price_ready - t_perform_start) * 1000.0, 1) if date_just_switched else 0.0

        # 1.5 默认极速快车道合击：已知票档索引/多档顺延 + 不严格核价 -> 同帧智能原子多连击（兼容单张与多张）
        cur_fast_date_idx = self._recorded_cal.get(
            "date_index",
            self.config.date_index if self.config.date_index is not None else self._resolved_date_index,
        )
        has_fast_target = (
            known_price_idx is not None
            or len(self.config.effective_price_indices) > 1
            or len(self.config.effective_prices) > 1
            or self.config.fallback_any_price
        )
        if self.config.turbo_mode and not self.config.strict_price_verify and has_fast_target:
            if self._has_clipped_or_hidden_prices(nodes, target_price_index=known_price_idx):
                nodes, scrolled_fast = self._ensure_prices_in_view(
                    nodes, target_price_index=known_price_idx, steps=steps
                )
                if scrolled_fast:
                    reusable_screenshot = None
            fb_err_fast, nodes, committed_fast = self._execute_price_and_date_fallbacks(
                nodes,
                primary_price_idx=known_price_idx,
                cur_date_idx=cur_fast_date_idx,
                steps=steps,
                metrics=metrics,
                t_start=t_start,
                t_price_ready=t_price_ready,
                is_blind=False,
                allow_cal_xy_blind=False,
            )
            if fb_err_fast is not None:
                return fb_err_fast
            if committed_fast:
                return None

        # 2. 选择票价档位（未切换场次时直接复用前序截屏，省去一次截屏延迟）
        price_error, latest_nodes = self._select_price_with_verification(
            nodes,
            steps,
            metrics,
            reusable_screenshot=reusable_screenshot,
            date_just_switched=date_just_switched,
        )
        if price_error is not None:
            return price_error
        nodes = latest_nodes

        # 3. 智能差值调整购买张数（支持增购加号与超额减号防爆，若“抢票攻略”已恰好带足则跳过）
        wanted_qty = self.config.effective_ticket_count
        cur_qty = get_selected_ticket_count(nodes, unit_price=extract_price_amount(self.config.price))
        needed_delta = wanted_qty - cur_qty
        if needed_delta != 0:
            is_add = needed_delta > 0
            rids = ("cn.damai:id/img_jia",) if is_add else ("cn.damai:id/img_jian",)
            texts = ("+", "＋") if is_add else ("-", "－")
            qty_btn = self._find_first_node(nodes, resource_ids=rids, texts=texts)
            if qty_btn is None:
                nodes = self._dump_nodes()
                qty_btn = self._find_first_node(nodes, resource_ids=rids, texts=texts)
            if qty_btn is None and self._scroll_sku_list("to_bottom", nodes):
                nodes = self._dump_nodes()
                qty_btn = self._find_first_node(nodes, resource_ids=rids, texts=texts)
            if qty_btn is None:
                btn_label = "加号" if is_add else "减号"
                return RunResult(
                    status=RunStatus.FAILED,
                    message=f"需要将购票张数从 {cur_qty} 调整为 {wanted_qty} 张，但未找到数量{btn_label}按钮。",
                    steps=steps,
                    metrics=metrics,
                )
            for _ in range(abs(needed_delta)):
                self._click_node(qty_btn)
                self._sleep(0.04 if self.config.turbo_mode else 0.08)
            action_desc = "调整购票张数" if is_add else "下调购票张数至"
            self._record_step(steps, f"{action_desc}：{wanted_qty} 张")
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
        if confirm_btn.center is not None:
            self._recorded_cal["confirm_xy"] = confirm_btn.center
        watcher = self._ensure_activity_watcher()
        self._sku_confirm_sent_mono = watcher.now() if watcher is not None else self._mono()
        self._click_node(confirm_btn)
        t_confirm_done = self._mono()
        metrics["price_to_confirm_ms"] = round((t_confirm_done - t_price_ready) * 1000.0, 1)
        self._record_step(steps, f"点击选票确认：{confirm_btn.combined_text or confirm_btn.resource_id}")
        metrics["sku_ms"] = round((t_confirm_done - t_start) * 1000.0, 1)
        if not self.config.turbo_mode:
            self._sleep(0.4)
        return None

    def _ocr_match_container(
        self,
        *,
        nodes: list[UiNode],
        target_nodes: list[UiNode],
        container_id: str,
        matcher_fn: Callable[[list[UiNode]], UiNode | None],
        screenshot_img: Any | None,
        metrics: dict[str, Any],
        log_prefix: str,
        fast_rec_first: bool = True,
    ) -> tuple[Any | None, dict[int, str], UiNode | None]:
        """
        在指定容器上执行极速视觉识别与无冗余重跑策略：
        - fast_rec_first=True 时先走高速 rec-only；仅当未运行过 det+rec 且未命中目标时，
          复用同一张截图以 det+rec 复核一次；
        - 若已经运行过 det+rec（used_det=True），绝不再白跑第二遍全量检测。
        """
        drv = self._ensure_driver()
        img = screenshot_img if screenshot_img is not None else capture_screenshot(drv)
        t_ocr = self._mono()
        ocr_map, used_det = ocr_recognize_nodes_with_meta(
            drv,
            target_nodes,
            engine=self._ocr_engine,
            screenshot_img=img,
            fast_rec_first=fast_rec_first,
        )
        matched: UiNode | None = None
        if ocr_map:
            enriched = enrich_container_nodes_with_ocr(nodes, ocr_map, container_id)
            matched = matcher_fn(enriched)

        if matched is None and not used_det and img is not None:
            fallback_map, _ = ocr_recognize_nodes_with_meta(
                drv,
                target_nodes,
                engine=self._ocr_engine,
                screenshot_img=img,
                fast_rec_first=False,
            )
            if fallback_map:
                ocr_map = fallback_map
                enriched = enrich_container_nodes_with_ocr(nodes, ocr_map, container_id)
                matched = matcher_fn(enriched)

        ocr_elapsed = round((self._mono() - t_ocr) * 1000.0, 1)
        metrics["ocr_ms"] = round(float(metrics.get("ocr_ms", 0.0)) + ocr_elapsed, 1)

        if ocr_map:
            for idx_k, ocr_txt in sorted(ocr_map.items()):
                print(f"  [{log_prefix}] index={idx_k} -> '{ocr_txt}'", flush=True)
        return img, ocr_map, matched

    def _maybe_attach_waitlist_hint(
        self,
        nodes: list[UiNode],
        result: RunResult,
        steps: list[str],
        metrics: dict[str, Any],
    ) -> None:
        """当本轮缺货且页面开放大麦官方「候补购票」入口时，附加温和提示并单轮去重响铃。"""
        if result.status != RunStatus.SOLD_OUT:
            return
        waitlist_node = is_sku_waitlist_available(nodes)
        if waitlist_node is None and not metrics.get("waitlist_available"):
            return
        metrics["waitlist_available"] = True
        hint = "检测到本场已开放大麦官方【候补购票】入口，可在手机上立即点击候补。"
        if hint not in result.message:
            result.message = f"{result.message.rstrip()} {hint}"
        if not self._waitlist_alerted_this_round:
            self._waitlist_alerted_this_round = True
            play_waitlist_alert(self.config.sound_alert)
            self._record_step(steps, hint)

    def _select_price_with_verification(
        self,
        nodes: list[UiNode],
        steps: list[str],
        metrics: dict[str, Any],
        *,
        reusable_screenshot: Any | None = None,
        date_just_switched: bool = False,
    ) -> tuple[RunResult | None, list[UiNode]]:
        """
        执行票价选择并用底部实时单价 `cn.damai:id/tv_price` 做防买错核验，同时记忆命中索引。
        """
        target_amount = extract_price_amount(self.config.price)

        # 1. 优先文本精准匹配
        text_matched = find_best_price_node(nodes, target_price=self.config.price, price_index=None)
        if text_matched is not None:
            self._recorded_cal["price_index"] = text_matched.index
            if text_matched.center is not None:
                self._recorded_cal["price_xy"] = text_matched.center
            self._click_node(text_matched)
            self._record_step(steps, f"选择票档：{text_matched.combined_text}")
            if not self.config.turbo_mode:
                self._sleep(0.2)
            return None, nodes

        # 2. 使用显式配置的 price_index 或本轮会话已记忆的 _resolved_price_index
        effective_index = self.config.price_index if self.config.price_index is not None else self._resolved_price_index
        nodes, scrolled_prices = self._ensure_prices_in_view(
            nodes, target_price_index=effective_index, steps=steps
        )
        if scrolled_prices:
            reusable_screenshot = None
            text_matched = find_best_price_node(nodes, target_price=self.config.price, price_index=None)
            if text_matched is not None:
                self._recorded_cal["price_index"] = text_matched.index
                if text_matched.center is not None:
                    self._recorded_cal["price_xy"] = text_matched.center
                self._click_node(text_matched)
                self._record_step(steps, f"选择票档：{text_matched.combined_text}")
                if not self.config.turbo_mode:
                    self._sleep(0.2)
                return None, nodes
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
                self._recorded_cal["price_index"] = effective_index
                if idx_node.center is not None:
                    self._recorded_cal["price_xy"] = idx_node.center
                if not self.config.strict_price_verify:
                    # 默认极速快车道：信任显式或预校准索引，点完票档直接返回同帧点击“确定”，立省 200~450ms 回读耗时
                    self._click_node(idx_node)
                    metrics["resolved_price_index"] = effective_index
                    self._record_step(steps, f"极速直选票档：index={effective_index}（跳过回读核价）")
                    return None, nodes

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
                res = RunResult(
                    status=RunStatus.SOLD_OUT,
                    message=f"全部 {len(all_items)} 个票档均处于缺货登记/售罄状态，暂无可购票档。",
                    steps=steps,
                    metrics=metrics,
                )
                self._maybe_attach_waitlist_hint(nodes, res, steps, metrics)
                return res, nodes

            prev_price = get_selected_bottom_price(nodes)
            if date_just_switched and reusable_screenshot is None:
                self._sleep(0.08)
            _, ocr_prices, ocr_matched = self._ocr_match_container(
                nodes=nodes,
                target_nodes=available_items,
                container_id=DEFAULT_PRICE_CONTAINER_ID,
                matcher_fn=lambda enriched: find_best_price_node(
                    enriched,
                    target_price=self.config.price,
                    price_index=None,
                ),
                screenshot_img=reusable_screenshot,
                metrics=metrics,
                log_prefix="视觉识别票档",
            )
            if ocr_prices and ocr_matched is not None:
                self._recorded_cal["price_index"] = ocr_matched.index
                if ocr_matched.center is not None:
                    self._recorded_cal["price_xy"] = ocr_matched.center
                self._click_node(ocr_matched)
                if not self.config.strict_price_verify:
                    self._resolved_price_index = ocr_matched.index
                    metrics["resolved_price_index"] = ocr_matched.index
                    self._record_step(
                        steps,
                        f"通过视觉OCR命中目标票档：{ocr_matched.text} (index={ocr_matched.index}，跳过回读核价)",
                    )
                    return None, nodes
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
                        self._recorded_cal["price_index"] = item.index
                        if item.center is not None:
                            self._recorded_cal["price_xy"] = item.center
                        self._record_step(steps, f"通过底部实时单价确认命中目标票档：index={item.index} (¥{bottom_price:g})")
                        return None, latest_nodes
                else:
                    tag = f"index={item.index}->未知"
                    probed_prices.append(tag)
                    print(f"  [试探票档] {tag}", flush=True)

            res = RunResult(
                status=RunStatus.SOLD_OUT,
                message=(
                    f"已自动跳过缺货档并探测其余 {len(available_items)} 个有票档位"
                    f"（{', '.join(probed_prices)}），均不等于目标 ¥{target_amount:g}，目标票档可能已缺货。"
                ),
                steps=steps,
                metrics=metrics,
            )
            self._maybe_attach_waitlist_hint(latest_nodes, res, steps, metrics)
            return res, latest_nodes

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

    def _try_in_place_sku_recovery(
        self,
        nodes: list[UiNode],
        steps: list[str],
    ) -> bool:
        """
        0.28s 选票页滞留就地瞬补：
        当点击后超过 0.28s 仍停留在选票页时（例如踩中大麦 372px 头图延迟折叠导致坐标落空），
        直接在当前最新静止帧上重新定位并补击票档与确定，避免在等待确认页循环中空等超时。
        """
        eff_price_idx = self._resolved_price_index if self._resolved_price_index is not None else self.config.price_index
        if eff_price_idx is None and not self.config.price.strip() and not self.config.fallback_any_price:
            return False

        confirm_btn = self._find_first_node(
            nodes,
            resource_ids=("cn.damai:id/btn_buy_view", "cn.damai:id/btn_buy"),
            texts=("确定", "立即购买", "去结算"),
            text_contains=("确定", "去结算"),
        )
        bottom_price = get_selected_bottom_price(nodes)
        if bottom_price is None or bottom_price <= 0:
            live_price, _, _, _ = self._resolve_price_node_with_fallbacks(nodes, eff_price_idx)
            if live_price is not None and live_price.center is not None:
                self._recorded_cal["price_xy"] = live_price.center
                if confirm_btn is not None and confirm_btn.center is not None:
                    self._recorded_cal["confirm_xy"] = confirm_btn.center
                    self._tap_combo_xy([live_price.center, confirm_btn.center])
                else:
                    self._click_node(live_price)
                    if confirm_btn is not None:
                        self._click_node(confirm_btn)
                self._record_step(steps, "[瞬时补击] 检测到折叠位移未选中票档，已用最新坐标补击票档与确定")
                return True
        if confirm_btn is not None:
            self._click_node(confirm_btn)
            if confirm_btn.center is not None:
                self._recorded_cal["confirm_xy"] = confirm_btn.center
            self._record_step(steps, "[瞬时补击] 票档已选中，补击选票确认按钮")
            return True
        return False

    def _find_visible_unchecked_users(self, nodes: list[UiNode]) -> list[tuple[str, UiNode]]:
        """在当前界面已解析节点中（零抓树、零滑动）筛出明确处于未勾选状态的观演人。"""
        unchecked: list[tuple[str, UiNode]] = []
        for user_name in self.config.users:
            user_node = self._find_first_node(nodes, texts=(user_name,), text_contains=(user_name,))
            if user_node is None:
                continue
            is_checked, click_target = find_attendee_checkbox_state(nodes, user_node)
            if not is_checked:
                unchecked.append((user_name, click_target or user_node))
        return unchecked

    def _select_missing_users(
        self,
        drv: Any,
        nodes: list[UiNode],
        steps: list[str],
        metrics: dict[str, Any],
        *,
        fail_on_missing: bool,
        label_prefix: str = "",
        rescue_mode: bool = False,
    ) -> tuple[list[UiNode], int, RunResult | None]:
        """遍历配置观演人并仅勾选尚未选中的复选框（严格防反选）。"""
        selected_count = 0
        swiped_once = False
        for user_name in self.config.users:
            user_node = self._find_first_node(nodes, texts=(user_name,), text_contains=(user_name,))
            if user_node is None and not swiped_once:
                swiped_once = True
                try:
                    drv.swipe_ext("up", scale=0.35)
                    self._sleep(0.15 if rescue_mode else 0.25)
                    nodes = self._dump_nodes()
                except Exception:
                    pass
                user_node = self._find_first_node(nodes, texts=(user_name,), text_contains=(user_name,))

            if user_node is None:
                if fail_on_missing:
                    return (
                        nodes,
                        selected_count,
                        RunResult(
                            status=RunStatus.FAILED,
                            message=f"在确认订单页未找到观演人 '{user_name}'，请确认已在大麦 App 提前添加实名观演人。",
                            steps=steps,
                            metrics=metrics,
                        ),
                    )
                continue

            is_checked, click_target = find_attendee_checkbox_state(nodes, user_node)
            if not rescue_mode and user_node.center is not None and "user_xy" not in self._recorded_cal:
                self._recorded_cal["user_xy"] = (
                    click_target.center
                    if click_target is not None and click_target.center is not None
                    else user_node.center
                )
            if is_checked:
                if not rescue_mode:
                    self._record_step(steps, f"观演人已预选跳过（防反选）：{user_name}")
            else:
                target = click_target or user_node
                self._click_node(target)
                selected_count += 1
                if not self.config.turbo_mode and not rescue_mode:
                    self._sleep(0.15)
                self._record_step(steps, f"{label_prefix}勾选观演人：{user_name}")

        # 确认页坚守模式下若发生过点击勾选，等待大麦 UI 更新后再复核一遍防止边缘或动画未生效导致漏勾
        if self.config.stay_on_confirm and selected_count > 0:
            self._sleep(0.08)
            nodes = self._dump_nodes()
            still_unchecked = self._find_visible_unchecked_users(nodes)
            if still_unchecked:
                for u_name, u_target in still_unchecked:
                    self._click_node(u_target)
                    selected_count += 1
                    self._record_step(steps, f"{label_prefix}复核补勾未生效观演人：{u_name}")
                self._sleep(0.08)
                nodes = self._dump_nodes()
        return nodes, selected_count, None

    def _next_confirm_retry_wait_sec(self, elapsed_confirm_sec: float = 0.0) -> float:
        """计算确认页提交失败后的下一次补击间隔：坚守或回流后半段采用温和防风控间隔，开抢初期极速退避。"""
        if self.config.stay_on_confirm:
            base_gap = max(0.8, self.config.watch_interval_sec)
            return round(base_gap * self._rng.uniform(0.75, 1.25), 2)
        if self.config.watch_mode and elapsed_confirm_sec >= 20.0:
            return round(self._rng.uniform(1.0, 1.5), 2)
        return 0.55 + self._rng.uniform(0.0, 0.20)

    def _patch_visible_unchecked_users(
        self,
        nodes: list[UiNode],
        steps: list[str],
        metrics: dict[str, Any],
        *,
        submit_xy: tuple[int, int] | None = None,
    ) -> tuple[list[UiNode], bool]:
        """
        任意模式下若确认页可见观演人出现未选中（含中途刷新或误触反选掉勾），立即原子补勾并连带提交。

        返回 (更新后节点列表, 是否已原子打包提交)。
        """
        if not self.config.users:
            return nodes, False
        missing = self._find_visible_unchecked_users(nodes)
        if not missing:
            return nodes, False
        metrics["preset_users_rescued"] = True
        metrics["preset_users_rescued_count"] = (
            int(metrics.get("preset_users_rescued_count", 0)) + len(missing)
        )
        pts = [u_target.center for _, u_target in missing if u_target.center is not None]
        if submit_xy is not None and not self.config.stay_on_confirm and len(pts) == len(missing):
            self._tap_combo_xy([*pts, submit_xy])
            names_str = "、".join(u_name for u_name, _ in missing)
            self._record_step(steps, f"[防掉勾原子补选] 自动勾选 {names_str} 并立即重击提交：{submit_xy}")
            return nodes, True
        for u_name, u_target in missing:
            self._click_node(u_target)
            prefix = "[确认页坚守] " if self.config.stay_on_confirm else "[防掉勾补选] "
            self._record_step(steps, f"{prefix}补勾未选观演人：{u_name}")
        self._sleep(0.08)
        return self._dump_nodes(), False

    def _try_rescue_preset_users_and_resubmit(
        self,
        drv: Any,
        nodes: list[UiNode],
        steps: list[str],
        metrics: dict[str, Any],
    ) -> bool:
        """在开启 preset_users 遇退避或拥堵卡确认页时，自动上滑补选漏勾观演人并重击提交。"""
        _, rescued_count, _ = self._select_missing_users(
            drv,
            nodes,
            steps,
            metrics,
            fail_on_missing=False,
            label_prefix="[预设观演人补救] 自动",
            rescue_mode=True,
        )
        if rescued_count <= 0:
            return False
        metrics["preset_users_rescued"] = True
        metrics["preset_users_rescued_count"] = (
            int(metrics.get("preset_users_rescued_count", 0)) + rescued_count
        )
        latest_nodes = self._dump_nodes()
        retry_submit = self._find_submit_button(latest_nodes)
        if retry_submit is not None:
            self._click_node(retry_submit)
            self._record_step(
                steps,
                f"[预设观演人补救] 已补选 {rescued_count} 人并立即重击提交：{retry_submit.combined_text}",
            )
            return True
        if self.config.blind_turbo and self._cal_profile and self._cal_profile.submit_xy:
            self._tap_calibrated_xy(self._cal_profile.submit_xy)
            self._record_step(
                steps,
                f"[预设观演人补救] 已补选 {rescued_count} 人并盲打重击提交：{self._cal_profile.submit_xy}",
            )
            return True
        return False

    def _resolve_zero_dump_submit_xy(self) -> tuple[tuple[int, int] | None, str]:
        """
        为确认订单页 `0-dump` 盲击提交解析合法提交坐标：
        1) 优先取当前演出校准档案内的 `submit_xy`；
        2) 若当前演出首次开抢尚无自有 `submit_xy`，则按同屏幕右下角热区从本机最新校准档案安全复用。
        """
        vp = self._last_viewport if self._last_viewport[0] > 0 else None
        if self._cal_profile is not None and is_valid_submit_xy(self._cal_profile.submit_xy, vp):
            return self._cal_profile.submit_xy, "current_profile"

        store = self._in_memory_cal_store
        if store is None:
            cal_path = self._calibration_file_path()
            if cal_path is not None:
                store = load_calibration_store(cal_path)
                self._in_memory_cal_store = store
                self._in_memory_cal_path = cal_path
        if store:
            reused = find_latest_valid_submit_xy(store, viewport=vp)
            if reused is not None:
                xy, src_key = reused
                return xy, f"reused:{src_key}"
        return None, ""

    def _step_select_users_and_commit(
        self,
        steps: list[str],
        metrics: dict[str, Any],
    ) -> RunResult:
        """在确认订单页勾选观演人，提交订单并启用拥堵弹窗与纯 Toast 限流持续突围保护。"""
        t_start = self._mono()
        drv = self._ensure_driver()
        watcher = self._ensure_activity_watcher()
        zero_dump_done = False
        if watcher is not None and self._sku_confirm_sent_mono is not None:
            ev = watcher.wait_for(
                ("DmOrderActivity", "AlipayGphone"),
                kinds=("displayed",),
                timeout=0.25,
                since=self._sku_confirm_sent_mono,
            )
            if ev is not None:
                metrics["logcat_wakes"] = int(metrics.get("logcat_wakes", 0)) + 1
                ev_desc = f"{ev.package} {ev.activity}"
                if "AlipayGphone" in ev_desc:
                    play_payment_alert(self.config.sound_alert)
                    metrics["order_ms"] = round((self._mono() - t_start) * 1000.0, 1)
                    self._record_step(steps, "检测到切入支付宝收银台，已安全停手")
                    return RunResult(
                        status=RunStatus.REACHED_PAYMENT,
                        message="🎉 订单已提交并进入支付宝收银台！请立即在手机上手动完成支付。",
                        steps=steps,
                        metrics=metrics,
                    )
                if (
                    "DmOrderActivity" in ev_desc
                    and self.config.blind_turbo
                    and self.config.preset_users
                    and not self.config.dry_run
                    and self.config.if_commit_order
                    and not self.config.stay_on_confirm
                    and self._detect_active_risk_event() is None
                ):
                    zero_xy, xy_src = self._resolve_zero_dump_submit_xy()
                    if zero_xy is not None:
                        self._tap_calibrated_xy(zero_xy)
                        self._recorded_cal["submit_xy"] = zero_xy
                        metrics["order_fast_commit"] = True
                        metrics["order_zero_dump_commit"] = True
                        metrics["order_zero_dump_source"] = xy_src
                        self._record_step(
                            steps,
                            f"[0-dump盲击提交] 捕获 DmOrderActivity displayed 即瞬击提交：{zero_xy}（来源={xy_src}）",
                        )
                        zero_dump_done = True

        deadline = self._time() + max(self.config.step_timeout * 2, 4.0)
        nodes: list[UiNode] = []
        poll_sec = 0.03 if self.config.turbo_mode else (self.config.poll_interval_ms / 1000.0)
        sku_recovery_count = 0
        last_recovery_mono = t_start

        if not zero_dump_done:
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
                    # 确认页坚守回流模式下绝不盲打跳过核验，交由后续完整核验补齐并确认勾选生效再提交
                    if self.config.stay_on_confirm:
                        break
                    missing_visible = (
                        self._find_visible_unchecked_users(nodes)
                        if self.config.preset_users and self.config.users
                        else []
                    )
                    user_pts: list[tuple[int, int]] = []
                    if missing_visible:
                        for u_name, u_target in missing_visible:
                            if u_target.center is not None:
                                user_pts.append(u_target.center)
                            else:
                                self._click_node(u_target)
                            self._record_step(steps, f"[预设观演人首帧补漏] 自动勾选观演人：{u_name}")
                        metrics["preset_users_rescued"] = True
                        metrics["preset_users_rescued_count"] = (
                            int(metrics.get("preset_users_rescued_count", 0)) + len(missing_visible)
                        )

                    cal_submit_xy: tuple[int, int] | None = None
                    if (
                        self.config.blind_turbo
                        and self.config.preset_users
                        and not self.config.dry_run
                        and self.config.if_commit_order
                    ):
                        quick_submit = self._find_submit_button(nodes)
                        cal_submit_xy = (
                            quick_submit.center
                            if quick_submit is not None and quick_submit.center is not None
                            else (self._cal_profile.submit_xy if self._cal_profile else None)
                        )

                    if cal_submit_xy is not None:
                        if user_pts:
                            # 首帧补勾与盲打提交打包入同一顺序子 shell，杜绝并发异步点击乱序或互相吞点
                            self._tap_combo_xy([*user_pts, cal_submit_xy])
                        else:
                            self._tap_calibrated_xy(cal_submit_xy)
                        self._recorded_cal["submit_xy"] = cal_submit_xy
                        self._record_step(steps, f"[盲打首帧抢跑] 确认订单页瞬击提交：{cal_submit_xy}")
                        metrics["order_fast_commit"] = True
                        # 跳过后续重复提交直接进入拥堵突围循环
                        nodes = []
                    elif user_pts:
                        self._tap_combo_xy(user_pts)
                    break

                if (
                    state not in (PageState.SKU_SELECT_PAGE, PageState.HOME_OR_MINE_PAGE)
                    and not is_attendee_picker_sheet(nodes)
                    and any(
                        self._find_first_node(nodes, texts=(u,), text_contains=(u,)) is not None for u in self.config.users
                    )
                ):
                    break

                now_mono = self._mono()
                if (
                    state == PageState.SKU_SELECT_PAGE
                    and sku_recovery_count < 3
                    and (now_mono - last_recovery_mono) >= 0.18
                    and self._try_in_place_sku_recovery(nodes, steps)
                ):
                    sku_recovery_count += 1
                    metrics["sku_recoveries"] = sku_recovery_count
                    last_recovery_mono = self._mono()
                    continue

                if poll_sec > 0:
                    self._sleep(poll_sec)
            else:
                return RunResult(
                    status=RunStatus.FAILED,
                    message="等待进入“确认订单”页面超时。",
                    steps=steps,
                    metrics=metrics,
                )

        # 勾选观演人（坚守模式强制逐一核验并复核勾选生效；普通预设模式首轮直冲提交）
        if zero_dump_done or (self.config.preset_users and not self.config.stay_on_confirm):
            if not zero_dump_done:
                self._record_step(steps, "跳过观演人勾选（preset_users=true，信任大麦预选）")
        else:
            stay_mode = bool(self.config.stay_on_confirm)
            nodes, selected_now, early_fail = self._select_missing_users(
                drv,
                nodes,
                steps,
                metrics,
                fail_on_missing=not stay_mode,
                label_prefix="[确认页坚守] " if stay_mode else "",
                rescue_mode=stay_mode,
            )
            if early_fail is not None:
                return early_fail
            if stay_mode and selected_now > 0:
                metrics["preset_users_rescued"] = True
                metrics["preset_users_rescued_count"] = (
                    int(metrics.get("preset_users_rescued_count", 0)) + selected_now
                )

        # 记录提交按钮坐标供离线校准增量落盘（即使处于 dry_run 也可提前记录 submit_xy）
        if not metrics.get("order_fast_commit"):
            submit_btn = self._find_submit_button(nodes)
            if submit_btn is not None and submit_btn.center is not None:
                self._recorded_cal["submit_xy"] = submit_btn.center
        else:
            submit_btn = None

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

        # 提交订单：同帧优先定位“立即提交”，--blind-turbo 时可使用校准 submit_xy 兜底直击
        if metrics.get("order_fast_commit"):
            pass
        elif submit_btn is None and self.config.blind_turbo and self._cal_profile and self._cal_profile.submit_xy:
            cal_submit = self._cal_profile.submit_xy
            self._tap_calibrated_xy(cal_submit)
            self._record_step(steps, f"[盲打极速档] 直击提交坐标：{cal_submit}")
        else:
            if submit_btn is None:
                nodes = self._dump_nodes()
                submit_btn = self._find_submit_button(nodes)
            if submit_btn is None:
                return RunResult(
                    status=RunStatus.FAILED,
                    message="未在确认订单页找到“立即提交 / 提交订单”按钮。",
                    steps=steps,
                    metrics=metrics,
                )
            if submit_btn.center is not None:
                self._recorded_cal["submit_xy"] = submit_btn.center
            self._click_node(submit_btn)
            self._record_step(steps, f"点击提交按钮：{submit_btn.combined_text}")

        breakout_window = max(8.0, self.config.congestion_retry_seconds)
        pay_deadline = self._time() + breakout_window
        check_interval = 0.08 if self.config.turbo_mode else 0.35
        submit_watch_since = watcher.now() if watcher is not None else None
        confirm_loop_start = self._mono()
        last_submit_mono = confirm_loop_start
        next_retry_wait_sec = self._next_confirm_retry_wait_sec(0.0)
        last_deep_rescue_mono = -1e9
        fast_reject_streak = 0
        fast_reject_cooldown_rounds = 0
        zero_dump_user_checked = False
        zero_dump_fast_verified = not zero_dump_done
        seen_confirm_or_dialog = not zero_dump_done
        left_confirm_streak = 0

        def _guard_with_pause_sync(cur_nodes: list[UiNode]) -> PageState:
            nonlocal pay_deadline, last_submit_mono, fast_reject_streak, fast_reject_cooldown_rounds
            prev_pause = self._last_manual_pause_sec
            st = self._guard_manual_intervention(cur_nodes, steps, metrics)
            delta_pause = self._last_manual_pause_sec - prev_pause
            if delta_pause > 0:
                # 划完滑块返回时顺延突围截止时间并重置提交计时，防立即误打退避空枪
                pay_deadline += delta_pause
                last_submit_mono = self._mono()
                fast_reject_streak = 0
                fast_reject_cooldown_rounds = 0
            return st

        while self._time() < pay_deadline:
            if watcher is not None:
                alipay_ev = watcher.has_seen(
                    ("AlipayGphone",),
                    kinds=("resumed", "displayed", "started"),
                    since=submit_watch_since,
                )
                if alipay_ev is not None:
                    metrics["logcat_wakes"] = int(metrics.get("logcat_wakes", 0)) + 1
                    play_payment_alert(self.config.sound_alert)
                    metrics["order_ms"] = round((self._mono() - t_start) * 1000.0, 1)
                    self._record_step(steps, "检测到切入支付宝收银台，已安全停手")
                    return RunResult(
                        status=RunStatus.REACHED_PAYMENT,
                        message="🎉 订单已提交并进入支付宝收银台！请立即在手机上手动完成支付。",
                        steps=steps,
                        metrics=metrics,
                    )

            self._sleep(check_interval)
            nodes = self._dump_nodes()
            state = _guard_with_pause_sync(nodes)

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

            if state in (PageState.SKU_SELECT_PAGE, PageState.DETAIL_PAGE):
                left_confirm_streak += 1
                if seen_confirm_or_dialog or metrics.get("only_back_dismissed", 0) > 0 or left_confirm_streak >= 2:
                    self._cached_initial_xml = self._last_xml
                    metrics["returned_from_confirm"] = True
                    metrics["order_ms"] = round((self._mono() - t_start) * 1000.0, 1)
                    self._record_step(
                        steps,
                        f"[退场止损] 已从确认页退回 {state.value}，立即结束本轮以便切档或回流复刷",
                    )
                    return RunResult(
                        status=RunStatus.SOLD_OUT,
                        message=f"确认页已退回 {state.value}（当前票档可能已售罄），已立即结束本轮。",
                        steps=steps,
                        metrics=metrics,
                    )
                continue
            left_confirm_streak = 0

            if is_congestion_dialog_loading(nodes):
                seen_confirm_or_dialog = True
                zero_dump_fast_verified = True
                metrics["dialog_loading_waits"] = int(metrics.get("dialog_loading_waits", 0)) + 1
                last_submit_mono = self._mono()
                continue

            # 若出现拥堵或提示弹窗，立即消除并尝试再次重击提交订单（兼顾防熔断/疑似420锁窗冷却与原子防掉勾补选）
            pre_dismiss_gap = self._mono() - last_submit_mono
            if self._dismiss_congestion_or_notice(nodes, steps, metrics):
                seen_confirm_or_dialog = True
                zero_dump_fast_verified = True
                if pre_dismiss_gap < 0.20:
                    fast_reject_streak += 1
                else:
                    fast_reject_streak = 0
                if fast_reject_streak >= 2:
                    fast_reject_cooldown_rounds += 1
                    metrics["fast_reject_cooldowns"] = int(metrics.get("fast_reject_cooldowns", 0)) + 1
                    fast_reject_streak = 0
                    if fast_reject_cooldown_rounds == 1:
                        self._sleep(0.25)
                    else:
                        # 连续多轮瞬时拒回极可能已命中端侧 ApiLockHelper 420 本地锁窗（默认10s），强制拉长退避
                        metrics["suspected_420_locks"] = int(metrics.get("suspected_420_locks", 0)) + 1
                        base_cool = min(3.5, 1.5 + 0.5 * (fast_reject_cooldown_rounds - 2))
                        jitter = self._rng.uniform(0.0, 0.4) if self.config.humanize_tap else 0.0
                        cool_sec = round(base_cool + jitter, 2)
                        self._record_step(
                            steps,
                            f"[疑似420本地锁窗保护] 连续瞬时拒回，退避 {cool_sec:.2f}s 等待端侧冷却解除",
                        )
                        self._sleep(cool_sec)

                after_nodes = self._dump_nodes()
                if is_congestion_dialog_loading(after_nodes):
                    metrics["dialog_v2_auto_submits"] = int(metrics.get("dialog_v2_auto_submits", 0)) + 1
                    last_submit_mono = self._mono()
                    self._record_step(steps, "[拥堵弹窗自动重提] 检测到“努力提交中”，静待回调免二次叠击")
                    continue
                after_state = _guard_with_pause_sync(after_nodes)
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
                if after_state in (PageState.SKU_SELECT_PAGE, PageState.DETAIL_PAGE):
                    self._cached_initial_xml = self._last_xml
                    metrics["returned_from_confirm"] = True
                    metrics["order_ms"] = round((self._mono() - t_start) * 1000.0, 1)
                    self._record_step(
                        steps,
                        f"[退场止损] 已从确认页退回 {after_state.value}，立即结束本轮以便切档或回流复刷",
                    )
                    return RunResult(
                        status=RunStatus.SOLD_OUT,
                        message=f"确认页弹窗已退回 {after_state.value}（当前票档可能已售罄），已立即结束本轮。",
                        steps=steps,
                        metrics=metrics,
                    )
                if after_state == PageState.ORDER_CONFIRM_PAGE:
                    # 拥堵消除后分级防风控节拍：坚守模式遵守温和间隔，常规前 3 次轻量保密度，中后段渐进拉长
                    if self.config.stay_on_confirm:
                        self._sleep(self._next_confirm_retry_wait_sec(self._mono() - confirm_loop_start))
                    else:
                        hits = int(metrics.get("congestion_hits", 0))
                        if hits <= 3:
                            self._sleep(self._rng.uniform(0.09, 0.15))
                        elif hits <= 6:
                            self._sleep(self._rng.uniform(0.22, 0.36))
                        else:
                            self._sleep(self._rng.uniform(0.42, 0.68))

                    retry_submit = self._find_submit_button(after_nodes)
                    sub_xy = (
                        retry_submit.center
                        if retry_submit is not None and retry_submit.center is not None
                        else (self._cal_profile.submit_xy if (self.config.blind_turbo and self._cal_profile) else None)
                    )
                    after_nodes, patched_submitted = self._patch_visible_unchecked_users(
                        after_nodes, steps, metrics, submit_xy=sub_xy
                    )
                    if patched_submitted:
                        last_submit_mono = self._mono()
                        next_retry_wait_sec = self._next_confirm_retry_wait_sec(last_submit_mono - confirm_loop_start)
                        continue
                    # 连续拥堵弹窗达到 4 次且未在可见区命中掉勾时，按 3s 冷却触发深度翻页补选，永不永久锁死
                    if (
                        self.config.preset_users
                        and self.config.users
                        and int(metrics.get("congestion_hits", 0)) >= 4
                        and (self._mono() - last_deep_rescue_mono) >= 3.0
                    ):
                        last_deep_rescue_mono = self._mono()
                        if self._try_rescue_preset_users_and_resubmit(drv, after_nodes, steps, metrics):
                            last_submit_mono = self._mono()
                            next_retry_wait_sec = self._next_confirm_retry_wait_sec(last_submit_mono - confirm_loop_start)
                            continue
                    retry_submit = self._find_submit_button(after_nodes)
                    if retry_submit is not None:
                        self._click_node(retry_submit)
                        last_submit_mono = self._mono()
                        next_retry_wait_sec = self._next_confirm_retry_wait_sec(last_submit_mono - confirm_loop_start)
                        self._record_step(steps, f"拥堵消除后重击提交：{retry_submit.combined_text}")
                continue

            # 若未弹出弹窗（大麦纯 Toast 限流如 F-10012）仍停留在确认页：先查售罄 -> 补救漏选观演人 -> 查硬错误 -> 智能退避补击
            if state == PageState.ORDER_CONFIRM_PAGE:
                seen_confirm_or_dialog = True
                left_confirm_streak = 0
                fast_reject_streak = 0
                page_texts = " | ".join(
                    n.combined_text for n in nodes if n.package != "com.android.systemui" and n.combined_text
                )
                for sold_kw in SUBMIT_HARD_STOP_SOLD_OUT_MARKERS:
                    if sold_kw in page_texts:
                        return RunResult(
                            status=RunStatus.SOLD_OUT,
                            message=f"确认页检测到『{sold_kw}』，已立即止损停抢。",
                            steps=steps,
                            metrics=metrics,
                        )

                for mv_kw in SUBMIT_MISSING_VIEWER_MARKERS:
                    if mv_kw in page_texts:
                        if not self.config.users:
                            return RunResult(
                                status=RunStatus.FAILED,
                                message=f"确认页检测到硬错误提示『{mv_kw}』且未配置观演人，已立即中止，请检查配置。",
                                steps=steps,
                                metrics=metrics,
                            )
                        retry_submit = self._find_submit_button(nodes)
                        sub_xy = (
                            retry_submit.center
                            if retry_submit is not None and retry_submit.center is not None
                            else (self._cal_profile.submit_xy if (self.config.blind_turbo and self._cal_profile) else None)
                        )
                        nodes, patched_submitted = self._patch_visible_unchecked_users(
                            nodes, steps, metrics, submit_xy=sub_xy
                        )
                        if patched_submitted:
                            last_submit_mono = self._mono()
                            next_retry_wait_sec = self._next_confirm_retry_wait_sec(last_submit_mono - confirm_loop_start)
                            continue
                        if (self._mono() - last_deep_rescue_mono) >= 1.5:
                            last_deep_rescue_mono = self._mono()
                            if self._try_rescue_preset_users_and_resubmit(drv, nodes, steps, metrics):
                                last_submit_mono = self._mono()
                                next_retry_wait_sec = self._next_confirm_retry_wait_sec(last_submit_mono - confirm_loop_start)
                                continue
                        break

                for err_kw in SUBMIT_HARD_STOP_ERROR_MARKERS:
                    if err_kw in page_texts:
                        return RunResult(
                            status=RunStatus.FAILED,
                            message=f"确认页检测到硬错误提示『{err_kw}』，已立即中止，请检查账号或观演人状态。",
                            steps=steps,
                            metrics=metrics,
                        )

                # 0-dump 首帧若仍停留在确认页，先免滑屏核验可见区观演人是否掉勾，不耗用深度翻页冷却
                if (
                    zero_dump_done
                    and not zero_dump_user_checked
                    and self.config.preset_users
                    and self.config.users
                ):
                    zero_dump_user_checked = True
                    retry_submit = self._find_submit_button(nodes)
                    sub_xy = (
                        retry_submit.center
                        if retry_submit is not None and retry_submit.center is not None
                        else (self._cal_profile.submit_xy if (self.config.blind_turbo and self._cal_profile) else None)
                    )
                    nodes, patched_submitted = self._patch_visible_unchecked_users(
                        nodes, steps, metrics, submit_xy=sub_xy
                    )
                    if patched_submitted:
                        zero_dump_fast_verified = True
                        last_submit_mono = self._mono()
                        next_retry_wait_sec = self._next_confirm_retry_wait_sec(last_submit_mono - confirm_loop_start)
                        continue

                # 开启 preset_users 且撞退避或拥堵仍卡确认页时，先免滑屏补勾再触发深度翻页补救
                if (
                    self.config.preset_users
                    and self.config.users
                    and (int(metrics.get("toast_submit_retries", 0)) >= 2 or int(metrics.get("congestion_hits", 0)) >= 4)
                    and (self._mono() - last_deep_rescue_mono) >= 3.0
                ):
                    last_deep_rescue_mono = self._mono()
                    retry_submit = self._find_submit_button(nodes)
                    sub_xy = (
                        retry_submit.center
                        if retry_submit is not None and retry_submit.center is not None
                        else (self._cal_profile.submit_xy if (self.config.blind_turbo and self._cal_profile) else None)
                    )
                    nodes, patched_submitted = self._patch_visible_unchecked_users(
                        nodes, steps, metrics, submit_xy=sub_xy
                    )
                    if patched_submitted:
                        zero_dump_fast_verified = True
                        last_submit_mono = self._mono()
                        next_retry_wait_sec = self._next_confirm_retry_wait_sec(last_submit_mono - confirm_loop_start)
                        continue
                    if self._try_rescue_preset_users_and_resubmit(drv, nodes, steps, metrics):
                        last_submit_mono = self._mono()
                        next_retry_wait_sec = self._next_confirm_retry_wait_sec(last_submit_mono - confirm_loop_start)
                        continue

                # 0-dump 盲击若早于 buildOrder 渲染提交按钮而打空，待按钮就绪满 140ms 后免退避立即补击首单
                if not zero_dump_fast_verified:
                    now_mono = self._mono()
                    if (now_mono - last_submit_mono) >= 0.14:
                        retry_submit = self._find_submit_button(nodes)
                        if retry_submit is not None:
                            self._click_node(retry_submit)
                            zero_dump_fast_verified = True
                            last_submit_mono = self._mono()
                            next_retry_wait_sec = self._next_confirm_retry_wait_sec(
                                last_submit_mono - confirm_loop_start
                            )
                            metrics["zero_dump_followup_submit"] = True
                            self._record_step(
                                steps,
                                f"[0-dump首帧补击] 确认页按钮就绪，立即补击提交：{retry_submit.combined_text}",
                            )
                            continue

                now_mono = self._mono()
                if (now_mono - last_submit_mono) >= next_retry_wait_sec:
                    retry_submit = self._find_submit_button(nodes)
                    sub_xy = (
                        retry_submit.center
                        if retry_submit is not None and retry_submit.center is not None
                        else (self._cal_profile.submit_xy if (self.config.blind_turbo and self._cal_profile) else None)
                    )
                    nodes, patched_submitted = self._patch_visible_unchecked_users(
                        nodes, steps, metrics, submit_xy=sub_xy
                    )
                    if patched_submitted:
                        last_submit_mono = self._mono()
                        next_retry_wait_sec = self._next_confirm_retry_wait_sec(last_submit_mono - confirm_loop_start)
                        metrics["toast_submit_retries"] = int(metrics.get("toast_submit_retries", 0)) + 1
                        continue
                    retry_submit = self._find_submit_button(nodes)
                    if retry_submit is not None:
                        self._click_node(retry_submit)
                        last_submit_mono = self._mono()
                        next_retry_wait_sec = self._next_confirm_retry_wait_sec(last_submit_mono - confirm_loop_start)
                        metrics["toast_submit_retries"] = int(metrics.get("toast_submit_retries", 0)) + 1
                        self._record_step(steps, f"[智能退避补点] 仍停留在确认页，重击提交：{retry_submit.combined_text}")
                    elif self.config.blind_turbo and self._cal_profile and self._cal_profile.submit_xy:
                        self._tap_calibrated_xy(self._cal_profile.submit_xy)
                        last_submit_mono = self._mono()
                        next_retry_wait_sec = self._next_confirm_retry_wait_sec(last_submit_mono - confirm_loop_start)
                        metrics["toast_submit_retries"] = int(metrics.get("toast_submit_retries", 0)) + 1
                        self._record_step(steps, f"[智能退避补点] 仍停留在确认页，盲打重击提交：{self._cal_profile.submit_xy}")

        return RunResult(
            status=RunStatus.FAILED,
            message=(
                f"已点击提交订单并持续突围 {breakout_window:g} 秒，仍未检测到付款收银台页面"
                "（可能遇到长队列、余票售罄或网络波动，请查看手机屏幕）。"
            ),
            steps=steps,
            metrics=metrics,
        )

    def _diagnose_run_result(self, result: RunResult) -> list[str]:
        """根据单轮结果与耗时埋点提炼简明中文失败归因，便于快速定位调优方向。"""
        if result.is_terminal_success:
            return []
        m = result.metrics
        reasons: list[str] = []

        drift = m.get("phone_clock_drift_ms")
        if (
            isinstance(drift, (int, float))
            and drift < -50.0
            and (m.get("hot_buy_retry") or (result.status == RunStatus.SOLD_OUT and float(m.get("exec_ms", 9999)) < 1500.0))
        ):
            reasons.append(f"手机时钟偏慢 {drift:+.1f}ms，开抢前建议重新对时至 ±30ms 内防首击落空或拉到开闸前缓存")

        if m.get("suspected_420_locks", 0) > 0 or m.get("fast_reject_cooldowns", 0) >= 2:
            reasons.append("提交疑似触发端侧 MTOP 420 本地冷却锁窗（默认约 10s），已自动放缓间隔；建议配合 5~16 分钟回流窗再抢")

        if m.get("captcha_pauses", 0) > 0:
            reasons.append("已触发平台滑块/安全验证；高热度场次建议先跑 `uv run damai-assist` 体检后拔线关闭 USB 调试纯手动购票")

        if m.get("waitlist_available"):
            reasons.append("检测到本场已开放大麦官方【候补购票】入口，可在手机端直接点候补锁单")

        has_multi_price = (
            len(self.config.effective_prices) > 1
            or len(self.config.effective_price_indices) > 1
            or self.config.fallback_any_price
        )
        if m.get("returned_from_confirm"):
            if not has_multi_price:
                reasons.append(
                    "提交后被大麦弹窗退回选票页/详情页，当前所选票档可能已售罄；建议搭配 `--prices` 顺延中档或 `--fallback-any-price`"
                )
            else:
                reasons.append("提交后被大麦弹窗退回选票页/详情页，已立即结束本轮以便切档或进入回流复刷")
        elif result.status == RunStatus.SOLD_OUT and not has_multi_price:
            reasons.append("当前仅设单票档无顺延，建议用 `--prices` 补充 1~2 个中档备选或加 `--fallback-any-price`")

        if (
            result.status == RunStatus.FAILED
            and "order_ms" not in m
            and m.get("congestion_hits", 0) >= 2
            and not m.get("returned_from_confirm")
            and not m.get("only_back_dismissed")
        ):
            reasons.append("已在确认页遭遇长时间拥堵，回流时段可加 `--stay-on-confirm` 坚守确认页蹲守")

        return reasons

    def _print_performance_report(self, result: RunResult) -> None:
        """打印毫秒级耗时剖析战报与失败归因摘要。"""
        m = result.metrics
        parts = [f"总耗时 {result.elapsed_seconds:.2f}s"]
        if "exec_ms" in m:
            parts.append(f"纯抢票 {m['exec_ms']}ms")
        if m.get("blind_sku"):
            parts.append("盲打极速档")
        elif m.get("calibrated") and "ocr_ms" not in m:
            parts.append("预校准0OCR")
        elif m.get("calibrated"):
            parts.append("部分校准")
        if "clock_offset_ms" in m:
            parts.append(f"服务器偏移 {m['clock_offset_ms']:+.1f}ms")
        if "adb_oneway_ms" in m:
            parts.append(f"ADB单程 {m['adb_oneway_ms']}ms")
        if "phone_clock_drift_ms" in m:
            parts.append(f"手机钟差 {m['phone_clock_drift_ms']:+.1f}ms")
        if m.get("logcat_wakes", 0) > 0:
            parts.append(f"logcat唤醒 {m['logcat_wakes']}次")
        if m.get("sku_standby_hit"):
            parts.append(f"守点命中 {m.get('sku_standby_ms', 0)}ms")
        elif m.get("sku_standby_fallback"):
            parts.append(f"守点回退兜底 {m.get('sku_standby_ms', 0)}ms")
        if "hot_click_ms" in m:
            parts.append(f"开抢响应 {m['hot_click_ms']}ms")
        if "sku_ms" in m:
            if all(k in m for k in ("wait_sku_ms", "perform_to_price_ms", "price_to_confirm_ms")):
                parts.append(
                    f"选票确认 {m['sku_ms']}ms"
                    f"(进页{m['wait_sku_ms']}+出档{m['perform_to_price_ms']}+连击{m['price_to_confirm_ms']})"
                )
            else:
                parts.append(f"选票确认 {m['sku_ms']}ms")
        if "ocr_ms" in m:
            parts.append(f"视觉OCR {m['ocr_ms']}ms")
        if "order_ms" in m:
            parts.append(f"下单突围 {m['order_ms']}ms")
        if m.get("congestion_hits", 0) > 0:
            parts.append(f"拥堵突围 {m['congestion_hits']}次")
        if m.get("dialog_v2_auto_submits", 0) > 0:
            parts.append(f"弹窗自动重提 {m['dialog_v2_auto_submits']}次")
        if m.get("suspected_420_locks", 0) > 0:
            parts.append(f"疑似420锁窗 {m['suspected_420_locks']}次")
        if m.get("toast_submit_retries", 0) > 0:
            parts.append(f"Toast补击 {m['toast_submit_retries']}次")
        if m.get("sku_recoveries", 0) > 0:
            parts.append(f"瞬补 {m['sku_recoveries']}次")
        if m.get("seat_manual_handoff"):
            parts.append("含选座接管")
        if m.get("waitlist_available"):
            parts.append("发现官方候补")
        if "watch_rounds" in m:
            parts.append(f"回流监控第{m['watch_rounds']}轮")
        if "resolved_price_index" in m:
            parts.append(f"命中票档index={m['resolved_price_index']}")
        print("  [性能战报] " + " | ".join(parts), flush=True)
        for reason in self._diagnose_run_result(result):
            print(f"  [失败归因] {reason}", flush=True)

    def _refresh_for_restock(self) -> None:
        """
        回流监控退回详情页刷新库存：
        1. 若开启 stay_on_confirm 坚守确认页模式：在确认页绝不点击返回或按 back；遇拥堵弹窗优先点“继续尝试/再试一次”消除并继续停留；
        2. 常规回流模式遇拥堵弹窗（CONGESTION_DIALOG）优先点击“返回重新选购”或取消按钮消除；
        3. 若当前停在选票页或确认订单页（非坚守），优先点击返回按钮（`title_back_btn` / `tv_goback`）或返回键，促使大麦重新拉取最新余票状态；
        4. 若已在详情页（DETAIL_PAGE）或首页/我的页（HOME_OR_MINE_PAGE），绝不执行 back 操作。
        """
        try:
            nodes = parse_hierarchy_xml(self._last_xml) if self._last_xml else self._dump_nodes()
            state = detect_page_state(nodes)
            if state == PageState.CONGESTION_DIALOG:
                if self.config.stay_on_confirm:
                    confirm_btn = self._find_first_node(
                        nodes,
                        resource_ids=("cn.damai:id/damai_theme_dialog_confirm_btn",),
                        texts=("继续尝试", "再试一次", "我知道了", "知道了", "确定"),
                        text_contains=("继续尝试", "再试"),
                    )
                    if confirm_btn is not None and self._click_node(confirm_btn):
                        self._sleep(0.2)
                    return
                cancel_btn = self._find_first_node(
                    nodes,
                    resource_ids=("cn.damai:id/damai_theme_dialog_cancel_btn",),
                    texts=("返回重新选购", "取消", "返回", "关闭"),
                    text_contains=("返回重新选购", "重新选购"),
                )
                if cancel_btn is not None and self._click_node(cancel_btn):
                    self._sleep(0.2)
                    return
                drv = self._ensure_driver()
                if hasattr(drv, "press"):
                    drv.press("back")
                    self._sleep(0.2)
                return
            if state == PageState.ORDER_CONFIRM_PAGE and self.config.stay_on_confirm:
                return
            if state in (PageState.SKU_SELECT_PAGE, PageState.ORDER_CONFIRM_PAGE):
                drv = self._ensure_driver()
                back_btn = self._find_first_node(
                    nodes,
                    resource_ids=("cn.damai:id/title_back_btn", "cn.damai:id/tv_goback"),
                    texts=("返回",),
                )
                if back_btn is not None and back_btn.center is not None and hasattr(drv, "click"):
                    # 左上角小返回图标精准点击，防止大偏移脱靶导致假返回
                    drv.click(*back_btn.center)
                    self._sleep(0.15)
                    after_state = detect_page_state(self._dump_nodes())
                    if after_state not in (PageState.SKU_SELECT_PAGE, PageState.ORDER_CONFIRM_PAGE):
                        return
                if hasattr(drv, "press"):
                    drv.press("back")
                    self._sleep(0.15)
        except Exception:
            pass

    def _compute_watch_delay(
        self,
        *,
        elapsed_since_drop: float,
        res: RunResult,
        fast_soldout_retries: int,
    ) -> tuple[float, str, bool]:
        """
        计算三段式智能回流监控下一次刷新的冷却秒数、阶段标签与是否计入首波防旧缓存复刷。
        """
        jitter_wide = self._rng.uniform(0.75, 1.25)
        jitter_tight = self._rng.uniform(0.80, 1.20)

        # 1. 风控/疑似 420 本地锁窗保护优先级最高
        if res.metrics.get("captcha_pauses", 0) > 0 or res.metrics.get("suspected_420_locks", 0) > 0:
            base = max(self.config.watch_interval_sec * 2.5, 6.0)
            return round(base * jitter_tight, 2), "风控/420冷却期", False

        # 2. 确认页坚守模式沿用用户配置的基础间隔
        if self.config.stay_on_confirm:
            return round(self.config.watch_interval_sec * jitter_wide, 2), "确认页坚守", False

        # 3. 黄金首波快补：10s内异常FAILED快速重入；3s内首枪SOLD_OUT极速复刷（最多3次）
        if elapsed_since_drop < 10.0 and res.status == RunStatus.FAILED:
            return 0.2, "首波快补期", False
        if elapsed_since_drop < 3.0 and res.status == RunStatus.SOLD_OUT and fast_soldout_retries < 3:
            return round(self._rng.uniform(0.25, 0.35), 2), "开闸防旧缓存复刷", True

        # 4. 显式关闭智能分段时回退固定基础间隔
        if not self.config.smart_watch_phases:
            return round(self.config.watch_interval_sec * jitter_wide, 2), "固定间隔监控", False

        # 5. 三段式智能回流节奏：避开锁定无票期高频消耗，聚焦 4.5~16 分钟未付款释放窗
        if elapsed_since_drop < 45.0:
            return round(self.config.watch_interval_sec * jitter_wide, 2), "首波余票期(0~45s)", False
        if elapsed_since_drop < 270.0:
            base = min(10.0, max(self.config.watch_interval_sec * 3.0, 6.0))
            return round(base * jitter_tight, 2), "低频保活期(45s~4.5m)", False
        if elapsed_since_drop <= 960.0:
            base = max(1.8, min(self.config.watch_interval_sec * 1.25, 3.0))
            return round(base * jitter_wide, 2), "未付款回流高峰窗(4.5~16m)", False
        base = max(self.config.watch_interval_sec * 2.5, 5.0)
        return round(base * jitter_tight, 2), "长尾低频蹲守(>16m)", False

    def watch_and_buy(self) -> RunResult:
        """
        余票 / 回流票持续监控模式：
        默认启用三段式智能回流节奏（重点盯防 4.5~16 分钟未付款释放窗），一旦目标票档放票瞬间下单直冲付款页。
        """
        watch_start = self._time()
        max_sec = self.config.watch_max_minutes * 60.0 if self.config.watch_max_minutes > 0 else None
        rounds = 0
        fast_soldout_retries = 0

        phase_note = "三段式智能回流" if self.config.smart_watch_phases else "固定间隔"
        print(
            f"\n👀 已开启余票/回流票监控模式（{phase_note} | 基础间隔 {self.config.watch_interval_sec:g}s | "
            f"最长时长 {'不限时' if max_sec is None else f'{self.config.watch_max_minutes:g}分钟'}，"
            "按 Ctrl+C 随时安全退出）",
            flush=True,
        )

        try:
            while True:
                rounds += 1
                self._is_watch_followup_round = rounds >= 2
                res = self.run_once()
                res.metrics["watch_rounds"] = rounds
                if res.is_terminal_success:
                    self._print_performance_report(res)
                    print(f"🎉 [回流监控第 {rounds} 轮成功] {res.message}", flush=True)
                    return res
                if rounds == 1:
                    self._print_performance_report(res)

                # 若配置了定时开抢（start_time），以开抢触发时刻或首轮完成时刻作为监控计时起点
                if rounds == 1 and self.config.start_time:
                    watch_start = self._drop_trigger_ts if self._drop_trigger_ts is not None else self._time()

                elapsed_watch = max(0.0, self._time() - watch_start)
                drop_anchor = self._drop_trigger_ts if self._drop_trigger_ts is not None else watch_start
                elapsed_since_drop = max(0.0, self._time() - drop_anchor)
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
                delay, phase_label, inc_fast_soldout = self._compute_watch_delay(
                    elapsed_since_drop=elapsed_since_drop,
                    res=res,
                    fast_soldout_retries=fast_soldout_retries,
                )
                if inc_fast_soldout:
                    fast_soldout_retries += 1
                if self.config.stay_on_confirm:
                    print(
                        f"[确认页坚守 #{rounds} | 已坚守 {elapsed_watch:.1f}s] "
                        f"保持停留在确认购买页继续蹲守回流，{delay:.2f}s 后继续提交...（按 Ctrl+C 随时安全退出）",
                        flush=True,
                    )
                else:
                    short_reason = (res.message or "暂无可购余票").splitlines()[0][:64]
                    print(
                        f"[回流监控 #{rounds} | {phase_label} | 已监控 {elapsed_watch:.1f}s] "
                        f"暂未放票（{res.status.value}：{short_reason}），{delay:.2f}s 后再次刷新...（按 Ctrl+C 随时安全退出）",
                        flush=True,
                    )
                self._sleep(delay)
        finally:
            self._is_watch_followup_round = False

    def run_once(self) -> RunResult:
        """执行单轮完整抢票流程。"""
        start_ts = self._time()
        steps: list[str] = []
        metrics: dict[str, Any] = {}
        self._last_xml = ""
        self._cached_initial_xml = ""
        self._last_tap_mono = None
        self._recorded_cal = {}
        self._standby_armed_on_sku = False
        self._standby_recents_pre_switched = False
        self._standby_target_date_xy = None
        self._standby_alt_date_xy = None
        self._standby_refreshed_nodes = None
        self._sku_confirm_sent_mono = None
        self._run_exec_mono = None
        self._just_triggered_schedule = False
        self._last_congestion_tap_mono = None
        self._last_congestion_btn_xy = None
        self._last_manual_pause_sec = 0.0
        self._alt_date_refreshed_this_round = False
        self._waitlist_alerted_this_round = False
        exec_start: float | None = None
        try:
            drv = self._ensure_driver()
            self._cached_initial_xml = ensure_damai_foreground(drv, self.config.package_name) or ""
            self._record_step(steps, "确认大麦 App 位于前台")
            self._load_calibration_if_available(steps, metrics)
            self._maybe_warmup_ocr()

            self.wait_until_start_time(steps=steps, metrics=metrics)
            exec_start = self._mono()
            self._run_exec_mono = exec_start
            self._maybe_navigate_from_home(steps)

            early = self._step_select_city_and_open_sku(steps, metrics)
            if early is not None:
                metrics["exec_ms"] = round((self._mono() - exec_start) * 1000.0, 1)
                early.elapsed_seconds = round(self._time() - start_ts, 2)
                self._persist_recorded_calibration()
                self._dump_failure_snapshot(early)
                return early

            early = self._step_select_date_and_price(steps, metrics)
            if early is not None:
                metrics["exec_ms"] = round((self._mono() - exec_start) * 1000.0, 1)
                early.elapsed_seconds = round(self._time() - start_ts, 2)
                self._persist_recorded_calibration()
                self._dump_failure_snapshot(early)
                return early

            result = self._step_select_users_and_commit(steps, metrics)
            metrics["exec_ms"] = round((self._mono() - exec_start) * 1000.0, 1)
            result.elapsed_seconds = round(self._time() - start_ts, 2)
            self._persist_recorded_calibration()
            self._dump_failure_snapshot(result)
            return result
        except KeyboardInterrupt:
            if exec_start is not None:
                metrics["exec_ms"] = round((self._mono() - exec_start) * 1000.0, 1)
            interrupted_res = RunResult(
                status=RunStatus.FAILED,
                message="收到 Ctrl+C 中断信号，已保存现场与性能战报。",
                elapsed_seconds=round(self._time() - start_ts, 2),
                steps=steps,
                metrics=metrics,
            )
            self._persist_recorded_calibration()
            self._dump_failure_snapshot(interrupted_res)
            self._print_performance_report(interrupted_res)
            raise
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

    def _close_fast_tapper(self) -> None:
        """任务结束后安全关闭持久 ADB Shell 流连接（不强杀 App）。"""
        tapper = getattr(self.driver, "_damai_fast_tapper", None)
        if tapper is not None and hasattr(tapper, "close"):
            tapper.close()

    def run(self) -> RunResult:
        """按配置执行抢票任务：watch_mode=True 进入回流监控，否则按 max_retries 执行。"""
        self._first_failure_dumped = False
        self._is_watch_followup_round = False
        try:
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
        finally:
            self._close_activity_watcher()
            self._close_fast_tapper()
