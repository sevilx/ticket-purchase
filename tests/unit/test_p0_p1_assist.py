# -*- coding: UTF-8 -*-
"""
针对 P0（拥堵加载保护/疑似420锁窗退避/慢手机时钟补偿/分辨率绑定）、
P1（三段式智能回流/官方候补识别提醒/失败归因战报）
及零 ADB 注入赛前只读体检（damai-assist）的单元测试。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from damai_appium import assist, cli
from damai_appium.activity_watcher import ActivityEvent
from damai_appium.alert import play_waitlist_alert
from damai_appium.bot import DamaiU2Bot, RunResult, RunStatus
from damai_appium.calibration import (
    CalibrationProfile,
    find_latest_valid_submit_xy,
    load_calibration_store,
    merge_calibration_profile,
    run_calibrate,
    save_calibration_profile,
)
from damai_appium.config import TicketConfig
from damai_appium.device import DeviceInfo, DeviceTimingProbe
from damai_appium.matcher import (
    PageState,
    detect_page_state,
    is_congestion_dialog_loading,
    is_sku_unlocked_for_purchase,
    is_sku_waitlist_available,
    parse_hierarchy_xml,
)


class _StubDriver:
    """轻量假驱动，仅记录触控点击与页面层级返回序列。"""

    def __init__(self, pages: list[str]) -> None:
        self._pages = list(pages)
        self._idx = 0
        self.clicks: list[tuple[int, int]] = []
        self.presses: list[str] = []

    def dump_hierarchy(self, compressed: bool = True, pretty: bool = False) -> str:
        if not self._pages:
            return ""
        val = self._pages[min(self._idx, len(self._pages) - 1)]
        if self._idx < len(self._pages) - 1:
            self._idx += 1
        return val

    def click(self, x: int, y: int) -> None:
        self.clicks.append((int(x), int(y)))

    def press(self, key: str) -> None:
        self.presses.append(key)

    def app_current(self) -> dict[str, str]:
        return {"package": "cn.damai", "activity": "NcovSkuActivity"}

    def app_start(self, pkg: str, stop: bool = False) -> None:
        pass

    def implicitly_wait(self, sec: float) -> None:
        pass


_SKU_XML = """<hierarchy rotation="0">
  <node index="0" text="" package="cn.damai" bounds="[0,0][1216,2640]" />
  <node index="1" text="深圳·测试演唱会" resource-id="cn.damai:id/tv_title" package="cn.damai" bounds="[74,183][900,240]" />
  <node index="2" resource-id="cn.damai:id/project_detail_perform_flowlayout" package="cn.damai" bounds="[74,342][1142,542]">
    <node index="0" text="2026-12-31 周四 19:30" class="android.view.ViewGroup" package="cn.damai" clickable="true" selected="true" enabled="true" bounds="[74,342][776,542]" />
  </node>
  <node index="3" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" package="cn.damai" bounds="[74,710][960,1200]">
    <node index="0" text="看台380元" class="android.widget.FrameLayout" package="cn.damai" clickable="true" enabled="true" bounds="[74,710][596,910]" />
  </node>
  <node index="4" text="确定" resource-id="cn.damai:id/btn_buy_view" package="cn.damai" clickable="true" enabled="true" bounds="[756,2402][1142,2556]" />
</hierarchy>"""

_CONFIRM_XML = """<hierarchy rotation="0">
  <node index="0" text="确认购买" package="cn.damai" bounds="[40,100][300,180]" />
  <node index="1" resource-id="cn.damai:id/layout_main" package="cn.damai" clickable="true" enabled="true" bounds="[74,1435][1142,1606]">
    <node index="0" text="张三" resource-id="cn.damai:id/text_name" package="cn.damai" bounds="[74,1456][240,1522]" />
    <node index="1" resource-id="cn.damai:id/checkbox" package="cn.damai" checkable="true" checked="true" clickable="true" enabled="true" bounds="[1065,1456][1142,1533]" />
  </node>
  <node index="2" text="立即提交" resource-id="cn.damai:id/submit_order" package="cn.damai" clickable="true" enabled="true" bounds="[687,2403][1142,2557]" />
</hierarchy>"""

_PAYMENT_XML = """<hierarchy rotation="0">
  <node index="0" text="支付宝付款" package="com.eg.android.AlipayGphone" bounds="[100,200][900,300]" />
  <node index="1" text="确认付款" package="com.eg.android.AlipayGphone" bounds="[200,2000][900,2200]" />
</hierarchy>"""


def test_dialog_v2_loading_state_never_double_clicks_and_waits_for_callback():
    """验证 DMThemeDialogV2 显示“努力提交中...”时不重复点弹窗也不叠点底层提交按钮。"""
    congestion_xml = """<hierarchy rotation="0">
      <node index="0" text="抢票人数太多啦，继续尝试别放弃" package="cn.damai" bounds="[100,900][1100,1100]" />
      <node index="1" text="继续尝试" resource-id="cn.damai:id/damai_theme_dialog_confirm_btn" package="cn.damai" clickable="true" enabled="true" bounds="[350,1200][850,1320]" />
    </hierarchy>"""
    loading_dialog_xml = """<hierarchy rotation="0">
      <node index="0" text="努力提交中..." package="cn.damai" bounds="[100,900][1100,1100]" />
      <node index="1" text="继续尝试" resource-id="cn.damai:id/damai_theme_dialog_confirm_btn" package="cn.damai" clickable="true" enabled="true" bounds="[350,1200][850,1320]" />
    </hierarchy>"""

    assert is_congestion_dialog_loading(parse_hierarchy_xml(loading_dialog_xml)) is True
    assert is_congestion_dialog_loading(parse_hierarchy_xml(congestion_xml)) is False
    assert is_congestion_dialog_loading([]) is False
    assert detect_page_state(parse_hierarchy_xml(loading_dialog_xml)) == PageState.CONGESTION_DIALOG

    clk = {"v": 0.0}
    drv = _StubDriver(
        [
            _SKU_XML,
            _SKU_XML,
            _CONFIRM_XML,
            _CONFIRM_XML,
            congestion_xml,       # 弹拥堵弹窗 -> 点一次“继续尝试” (600, 1260)
            loading_dialog_xml,   # after_nodes 正处于“努力提交中” -> 免二次叠击直接静待
            loading_dialog_xml,   # 下一轮轮询仍处于“努力提交中” -> 静待不点
            _PAYMENT_XML,         # 自动重提成功进入付款页
        ]
    )
    cfg = TicketConfig(
        price="看台380元",
        users=["张三"],
        preset_users=True,
        congestion_retry_seconds=10.0,
        sound_alert=False,
        humanize_tap=False,
        calibration_path="",
    )
    bot = DamaiU2Bot(
        cfg,
        driver=drv,
        sleep_fn=lambda s: clk.__setitem__("v", clk["v"] + s),
        time_fn=lambda: clk["v"],
        mono_fn=lambda: clk["v"],
        debug_dump_path=None,
    )
    res = bot.run()
    assert res.status == RunStatus.REACHED_PAYMENT
    assert res.metrics.get("dialog_v2_auto_submits", 0) == 1
    assert res.metrics.get("dialog_loading_waits", 0) == 1
    # 弹窗坐标 (600, 1260) 仅点击过 1 次，且提交按钮 (914, 2480) 仅首帧点击 1 次
    assert drv.clicks.count((600, 1260)) == 1
    assert drv.clicks.count((914, 2480)) == 1


def test_suspected_420_lock_escalates_cooldown_and_prints_diagnosis(capsys):
    """验证连续两轮 <200ms 秒拒拥堵弹窗触发疑似 420 本地锁窗保护与失败归因战报。"""
    congestion_xml = """<hierarchy rotation="0">
      <node index="0" text="前方拥堵，请稍后再试" package="cn.damai" bounds="[100,900][1100,1100]" />
      <node index="1" text="继续尝试" package="cn.damai" clickable="true" enabled="true" bounds="[350,1200][850,1320]" />
    </hierarchy>"""
    clk = {"v": 0.0}
    sleeps: list[float] = []

    def _rec_sleep(sec: float) -> None:
        sleeps.append(sec)
        clk["v"] += sec

    # 仅 2 轮快拒冷却：第1轮 streak=2 触发 0.25s，第2轮 streak=2 触发 >=1.5s 疑似420锁窗保护
    drv = _StubDriver(
        [
            _SKU_XML,
            _SKU_XML,
            _CONFIRM_XML,
            _CONFIRM_XML,
            congestion_xml,
            _CONFIRM_XML,
            congestion_xml,  # 第1轮冷却 0.25s
            _CONFIRM_XML,
            congestion_xml,
            _CONFIRM_XML,
            congestion_xml,  # 第2轮触发 suspected_420_locks (>=1.5s)
            _CONFIRM_XML,
        ]
    )
    cfg = TicketConfig(
        price="看台380元",
        users=["张三"],
        preset_users=True,
        congestion_retry_seconds=8.0,
        max_retries=1,
        sound_alert=False,
        humanize_tap=False,
        calibration_path="",
    )
    bot = DamaiU2Bot(
        cfg,
        driver=drv,
        sleep_fn=_rec_sleep,
        time_fn=lambda: clk["v"],
        mono_fn=lambda: clk["v"],
        debug_dump_path=None,
    )
    res = bot.run()
    assert res.status == RunStatus.FAILED
    assert int(res.metrics.get("suspected_420_locks", 0)) >= 1
    assert any(s >= 1.5 for s in sleeps)
    assert any("疑似420本地锁窗保护" in s for s in res.steps)
    out = capsys.readouterr().out
    assert "疑似420锁窗" in out
    assert "[失败归因]" in out


def test_slow_phone_countdown_compensates_lead_time():
    """验证倒计时态下手机比服务器慢 >50ms 时自动收敛提前量防首击打空，ready 态不受影响。"""
    cur_t = {"v": datetime(2098, 12, 31, 23, 59, 55).timestamp()}
    captured: list[int] = []

    class _StubClock:
        def sync(self, **_kw):
            return SimpleNamespace(source="大麦 MTOP", offset_ms=-200.0, min_rtt_ms=40.0)

        def wait_until(self, _dt, lead_time_ms=80, **_kw):
            captured.append(lead_time_ms)

    countdown_detail_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" text="即将开抢" resource-id="cn.damai:id/trade_project_detail_purchase_status_bar_container_fl" clickable="true" enabled="true" bounds="[500,2400][1150,2550]" />
      </node>
    </hierarchy>"""

    bot = DamaiU2Bot(
        TicketConfig(
            price="看台380元",
            users=["张三"],
            start_time="2099-01-01 00:00:00",
            lead_time_explicit=False,
            sound_alert=False,
            calibration_path="",
        ),
        driver=_StubDriver([countdown_detail_xml]),
        clock=_StubClock(),  # type: ignore[arg-type]
        # phone_offset_vs_local=-320ms, server offset=-200ms -> phone_vs_server = -120ms (手机慢120ms)
        timing_probe_fn=lambda _s: DeviceTimingProbe(min_rtt_ms=30.0, oneway_ms=15.0, phone_offset_vs_local_ms=-320.0),
        sleep_fn=lambda _: None,
        time_fn=lambda: cur_t["v"],
        mono_fn=lambda: cur_t["v"],
        debug_dump_path=None,
    )
    steps: list[str] = []
    metrics: dict[str, Any] = {}
    bot._prelock_hot_buy_button(steps)
    assert bot._prelocked_buy_status == "countdown"
    bot.wait_until_start_time(steps=steps, metrics=metrics)
    # countdown 态下 base_tuned = max(10, min(35, round(15.0))) = 15ms; 手机慢120ms -> 收敛为 max(0, 15 - 120) = 0ms
    assert captured == [0]
    assert metrics["effective_lead_ms"] == 0
    assert metrics["phone_slow_lead_compensated_ms"] == 15.0
    assert any("收敛为 0ms" in s for s in steps)


def test_calibration_viewport_binding_prevents_cross_resolution_dirty_coords(tmp_path: Path):
    """验证 CalibrationProfile.viewport 序列化、跨分辨率合并清空旧坐标及检索拦截（兼顾旧无viewport档案）。"""
    cal_path = tmp_path / "cal_vp.json"
    p_old = CalibrationProfile(
        show_key="歌手A|深圳",
        city="深圳",
        date="2026-12-31",
        date_index=0,
        price="看台680元",
        price_index=1,
        buy_xy=(540, 2170),
        submit_xy=(810, 2170),
        viewport=(1080, 2400),
        updated_at="2026-12-09 10:00:00",
    )
    save_calibration_profile(p_old, path=cal_path)

    # 同 key 但更换为 1216x2640 新设备 -> 合并时丢弃旧坐标
    p_new = CalibrationProfile(
        show_key="歌手A|深圳",
        city="深圳",
        date="2026-12-31",
        date_index=0,
        price="看台680元",
        price_index=1,
        buy_xy=(774, 2473),
        viewport=(1216, 2640),
        updated_at="2026-12-09 12:00:00",
    )
    merged = merge_calibration_profile(p_old, p_new)
    assert merged.viewport == (1216, 2640)
    assert merged.buy_xy == (774, 2473)
    assert merged.submit_xy is None

    # find_latest_valid_submit_xy 在 viewport=(1216, 2640) 时跳过仅属于 (1080, 2400) 的旧提交坐标
    save_calibration_profile(
        CalibrationProfile(
            show_key="低分机|北京",
            submit_xy=(900, 2200),
            viewport=(1080, 2400),
            updated_at="2026-12-09 18:00:00",
        ),
        path=cal_path,
    )
    save_calibration_profile(
        CalibrationProfile(
            show_key="历史兼容|广州",
            submit_xy=(914, 2480),
            viewport=None,
            updated_at="2026-12-09 11:00:00",
        ),
        path=cal_path,
    )
    store = load_calibration_store(cal_path)
    assert find_latest_valid_submit_xy(store, viewport=(1216, 2640)) == ((914, 2480), "历史兼容|广州")

    # run_calibrate 自动落盘当前屏 viewport
    assert (
        run_calibrate(
            keyword="校准测试",
            city="深圳",
            date="2026-12-31",
            price="看台380元",
            calibration_path=cal_path,
            driver=_StubDriver([_SKU_XML]),
        )
        == 0
    )
    saved = load_calibration_store(cal_path)["校准测试|深圳"]
    assert saved.viewport == (1216, 2640)

    # Bot 加载命中但分辨率不符的档案时，清空像素坐标仅保留索引
    bot = DamaiU2Bot(
        TicketConfig(keyword="歌手A", city="深圳", date="2026-12-31", price="看台680元", users=["张三"]),
        driver=_StubDriver([]),
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    bot._cached_initial_xml = _SKU_XML  # 1216x2640
    bot._in_memory_cal_store = {"歌手A|深圳": p_old}
    bot._in_memory_cal_path = Path("fake_mem_cal.json")
    bot._is_watch_followup_round = True
    bot.config.calibration_path = "fake_mem_cal.json"
    steps: list[str] = []
    bot._load_calibration_if_available(steps, {})
    assert bot._cal_profile is not None
    assert bot._cal_profile.buy_xy is None
    assert bot._cal_profile.price_index == 1
    assert any("忽略旧坐标" in s for s in steps)


def test_smart_three_phase_watch_delay_and_fixed_watch_override():
    """验证三段式智能回流监控各阶段时长与 --fixed-watch 开关。"""
    bot = DamaiU2Bot(
        TicketConfig(price="看台380元", users=["张三"], watch_mode=True, watch_interval_sec=2.0),
        driver=_StubDriver([]),
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    sold_res = RunResult(status=RunStatus.SOLD_OUT, message="售罄")
    fail_res = RunResult(status=RunStatus.FAILED, message="失败")
    lock_res = RunResult(status=RunStatus.FAILED, message="失败", metrics={"suspected_420_locks": 1})

    d_fast_fail, lbl_ff, inc_ff = bot._compute_watch_delay(elapsed_since_drop=4.0, res=fail_res, fast_soldout_retries=0)
    assert d_fast_fail == 0.2 and "首波快补" in lbl_ff and inc_ff is False

    d_fast_so, lbl_so, inc_so = bot._compute_watch_delay(elapsed_since_drop=1.2, res=sold_res, fast_soldout_retries=0)
    assert 0.25 <= d_fast_so <= 0.35 and "防旧缓存" in lbl_so and inc_so is True

    d_p1, lbl_p1, _ = bot._compute_watch_delay(elapsed_since_drop=20.0, res=sold_res, fast_soldout_retries=3)
    assert 1.5 <= d_p1 <= 2.5 and "首波余票期" in lbl_p1

    d_p2, lbl_p2, _ = bot._compute_watch_delay(elapsed_since_drop=120.0, res=sold_res, fast_soldout_retries=3)
    assert 4.8 <= d_p2 <= 7.5 and "低频保活期" in lbl_p2

    d_p3, lbl_p3, _ = bot._compute_watch_delay(elapsed_since_drop=420.0, res=sold_res, fast_soldout_retries=3)
    assert 1.8 <= d_p3 <= 3.2 and "回流高峰窗" in lbl_p3

    d_tail, lbl_tail, _ = bot._compute_watch_delay(elapsed_since_drop=1200.0, res=sold_res, fast_soldout_retries=3)
    assert 4.0 <= d_tail <= 6.2 and "长尾低频" in lbl_tail

    d_lock, lbl_lock, _ = bot._compute_watch_delay(elapsed_since_drop=420.0, res=lock_res, fast_soldout_retries=3)
    assert d_lock >= 4.8 and "风控/420" in lbl_lock

    bot.config.smart_watch_phases = False
    d_fix, lbl_fix, _ = bot._compute_watch_delay(elapsed_since_drop=120.0, res=sold_res, fast_soldout_retries=3)
    assert 1.5 <= d_fix <= 2.5 and "固定间隔" in lbl_fix


def test_waitlist_detection_and_sold_out_hint(monkeypatch, capsys):
    """验证官方「候补购票」入口识别与售罄时温和提醒，且不误判为普通直购解锁态。"""
    waitlist_sku_xml = """<hierarchy rotation="0">
      <node index="0" text="" package="cn.damai" bounds="[0,0][1216,2640]" />
      <node index="1" text="深圳·周传雄演唱会" resource-id="cn.damai:id/tv_title" package="cn.damai" bounds="[74,183][900,240]" />
      <node index="2" resource-id="cn.damai:id/project_detail_perform_flowlayout" package="cn.damai" bounds="[74,342][1142,542]">
        <node index="0" text="2026-12-31 周四" class="android.view.ViewGroup" package="cn.damai" clickable="true" selected="true" enabled="true" bounds="[74,342][776,542]" />
      </node>
      <node index="3" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" package="cn.damai" bounds="[74,710][960,1200]">
        <node index="0" text="看台380元 缺货登记" class="android.widget.FrameLayout" package="cn.damai" clickable="true" enabled="true" bounds="[74,710][596,910]" />
      </node>
      <node index="4" resource-id="cn.damai:id/btn_buy_waiting" package="cn.damai" clickable="true" enabled="true" bounds="[600,2402][1142,2556]">
        <node index="0" text="候补购票" package="cn.damai" bounds="[700,2430][1000,2520]" />
      </node>
    </hierarchy>"""

    wl_nodes = parse_hierarchy_xml(waitlist_sku_xml)
    assert is_sku_waitlist_available(wl_nodes) is not None
    assert is_sku_unlocked_for_purchase(wl_nodes) is None

    alert_calls: list[bool] = []
    monkeypatch.setattr("damai_appium.bot.play_waitlist_alert", lambda enabled=True: alert_calls.append(enabled))
    play_waitlist_alert(False)

    bot = DamaiU2Bot(
        TicketConfig(price="看台380元", price_index=0, users=["张三"], max_retries=1, sound_alert=True, calibration_path=""),
        driver=_StubDriver([waitlist_sku_xml, waitlist_sku_xml]),
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    res = bot.run()
    assert res.status == RunStatus.SOLD_OUT
    assert res.metrics.get("waitlist_available") is True
    assert "候补购票" in res.message
    assert alert_calls == [True]
    out = capsys.readouterr().out
    assert "发现官方候补" in out
    assert "[失败归因]" in out


def test_preflight_assist_readonly_pass_warn_fail_and_cli(tmp_path: Path, monkeypatch, capsys):
    """验证 damai-assist 零 ADB 注入赛前体检的 PASS/WARN/FAIL 分支、--json 与零触控行为。"""
    cfg_file = tmp_path / "assist_cfg.jsonc"
    cfg_file.write_text(
        json.dumps(
            {
                "keyword": "周传雄",
                "city": "深圳",
                "date": "2026-12-31",
                "price": "看台380元",
                "prices": ["看台380元", "看台680元"],
                "users": ["张三"],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # 1. 全 PASS 场景（含只读页面抓树发现官方候补）
    detail_xml = """<hierarchy rotation="0">
      <node index="0" text="深圳·2026周传雄演唱会" resource-id="cn.damai:id/tv_title" package="cn.damai" bounds="[74,183][900,240]" />
      <node index="1" text="立即预订" resource-id="cn.damai:id/trade_project_detail_purchase_status_bar_container_fl" package="cn.damai" clickable="true" enabled="true" bounds="[500,2400][1150,2550]" />
    </hierarchy>"""
    rep_ok = assist.run_preflight_assist(
        config_path=cfg_file,
        list_devices_fn=lambda: [DeviceInfo(serial="USB123", state="device", model="Pixel", android_version="16")],
        is_pkg_installed_fn=lambda _s, _p: True,
        clock_sync_fn=lambda: SimpleNamespace(offset_ms=-100.0, min_rtt_ms=32.0),
        timing_probe_fn=lambda _s: DeviceTimingProbe(min_rtt_ms=10.0, oneway_ms=5.0, phone_offset_vs_local_ms=-112.0),
        network_risk_fn=lambda _s: [],
        ui_risk_fn=lambda _s, _p: [],
        ui_probe_fn=lambda _s: detail_xml,
    )
    assert rep_ok.has_fail is False
    assert rep_ok.has_warn is False
    assert rep_ok.metrics["zero_adb_injection"] is True
    assert rep_ok.metrics["phone_clock_drift_ms"] == -12.0
    txt_ok = assist.format_assist_report(rep_ok)
    assert "拔掉 USB 线" in txt_ok
    assert "全部赛前体检项通过" in txt_ok

    # 2. 钟差超标 + VPN + 小窗 + 演出名不符 -> FAIL
    wrong_show_xml = detail_xml.replace("周传雄", "其他歌手")
    rep_fail = assist.run_preflight_assist(
        config_path=cfg_file,
        list_devices_fn=lambda: [DeviceInfo(serial="192.168.1.2:5555", state="device", model="Mi", android_version="15")],
        is_pkg_installed_fn=lambda _s, _p: True,
        clock_sync_fn=lambda: SimpleNamespace(offset_ms=0.0, min_rtt_ms=40.0),
        timing_probe_fn=lambda _s: DeviceTimingProbe(min_rtt_ms=20.0, oneway_ms=10.0, phone_offset_vs_local_ms=-130.0),
        network_risk_fn=lambda _s: ["检测到 VPN tun0"],
        ui_risk_fn=lambda _s, _p: ["检测到手机存在悬浮小窗"],
        ui_probe_fn=lambda _s: wrong_show_xml,
    )
    assert rep_fail.has_fail is True
    assert rep_fail.has_warn is True  # 无线调试 WARN
    assert "阻断项（FAIL）" in assist.format_assist_report(rep_fail)

    # 3. 无设备时安全早退并返回 FAIL
    rep_nodev = assist.run_preflight_assist(
        config_path=cfg_file,
        list_devices_fn=lambda: [],
    )
    assert rep_nodev.has_fail is True
    assert rep_nodev.to_dict()["passed"] is False

    # 4. CLI main_assist (--json / --no-ui-probe) 与 main_buy --fixed-watch
    monkeypatch.setattr(cli, "run_preflight_assist", lambda **_kw: rep_ok)
    assert cli.main_assist(["--config", str(cfg_file), "--no-ui-probe", "--json"]) == 0
    json_out = json.loads(capsys.readouterr().out)
    assert json_out["passed"] is True

    monkeypatch.setattr(cli, "run_preflight_assist", lambda **_kw: rep_fail)
    assert cli.main_assist(["--config", str(cfg_file)]) == 1

    captured_buy: dict[str, TicketConfig] = {}

    class _StubBuyBot:
        def __init__(self, c: TicketConfig, **_kw) -> None:
            captured_buy["cfg"] = c

        def run(self):
            return SimpleNamespace(is_terminal_success=True)

    monkeypatch.setattr(cli, "DamaiU2Bot", _StubBuyBot)
    assert cli.main_buy(["--config", str(cfg_file), "--watch", "--fixed-watch"]) == 0
    assert captured_buy["cfg"].smart_watch_phases is False


def test_confirm_only_back_exits_immediately_without_45s_deadlock_or_misdiagnosis():
    """验证确认页弹窗点击“返回重新选购”退回选票页后立即止损退出，不空转满45秒且不误诊推荐 --stay-on-confirm。"""
    only_back_notice_xml = """<hierarchy rotation="0">
      <node index="0" text="手慢了，请重新选择票档" package="cn.damai" bounds="[100,900][1100,1100]" />
      <node index="1" text="返回重新选购" resource-id="cn.damai:id/damai_theme_dialog_confirm_btn" package="cn.damai" clickable="true" enabled="true" bounds="[350,1200][850,1320]" />
    </hierarchy>"""
    clk = {"v": 0.0}
    drv = _StubDriver(
        [
            _SKU_XML,
            _SKU_XML,
            _CONFIRM_XML,
            _CONFIRM_XML,
            only_back_notice_xml,  # 点“返回重新选购”
            _SKU_XML,              # 已退回选票页 -> 必须立即返回 SOLD_OUT
        ]
    )
    bot = DamaiU2Bot(
        TicketConfig(
            price="看台380元",
            users=["张三"],
            preset_users=True,
            congestion_retry_seconds=45.0,
            max_retries=1,
            sound_alert=False,
            humanize_tap=False,
            calibration_path="",
        ),
        driver=drv,
        sleep_fn=lambda s: clk.__setitem__("v", clk["v"] + s),
        time_fn=lambda: clk["v"],
        mono_fn=lambda: clk["v"],
        debug_dump_path=None,
    )
    res = bot.run()
    assert res.status == RunStatus.SOLD_OUT
    assert res.metrics.get("returned_from_confirm") is True
    assert res.metrics.get("only_back_dismissed") == 1
    assert clk["v"] < 5.0
    reasons = bot._diagnose_run_result(res)
    assert not any("--stay-on-confirm" in r for r in reasons)
    assert any("退回选票页/详情页" in r for r in reasons)


def test_congestion_dialog_only_back_and_9039_sold_out_markers():
    """验证含排队拥堵文案且仅含“返回重新选购”的弹窗可正常退场，并识别 9.0.39 真实售罄文案。"""
    combo_back_xml = """<hierarchy rotation="0">
      <node index="0" text="当前排队的人数太多啦，请稍后再试" package="cn.damai" bounds="[100,900][1100,1100]" />
      <node index="1" text="返回重新选购" resource-id="cn.damai:id/damai_theme_dialog_cancel_btn" package="cn.damai" clickable="true" enabled="true" bounds="[350,1200][850,1320]" />
    </hierarchy>"""
    assert detect_page_state(parse_hierarchy_xml(combo_back_xml)) == PageState.CONGESTION_DIALOG

    clk = {"v": 0.0}
    drv = _StubDriver([_SKU_XML, _SKU_XML, _CONFIRM_XML, _CONFIRM_XML, combo_back_xml, _SKU_XML])
    bot = DamaiU2Bot(
        TicketConfig(
            price="看台380元",
            users=["张三"],
            preset_users=True,
            congestion_retry_seconds=45.0,
            max_retries=1,
            sound_alert=False,
            humanize_tap=False,
            calibration_path="",
        ),
        driver=drv,
        sleep_fn=lambda s: clk.__setitem__("v", clk["v"] + s),
        time_fn=lambda: clk["v"],
        mono_fn=lambda: clk["v"],
        debug_dump_path=None,
    )
    res = bot.run()
    assert res.status == RunStatus.SOLD_OUT
    assert res.metrics.get("only_back_dismissed") == 1
    assert res.metrics.get("returned_from_confirm") is True
    assert (600, 1260) in drv.clicks

    # 验证确认页命中“手慢了，票票被抢光了”立即止损停抢
    sold_confirm_xml = _CONFIRM_XML.replace("确认购买", "手慢了，票票被抢光了")
    clk2 = {"v": 0.0}
    drv2 = _StubDriver([_SKU_XML, _SKU_XML, _CONFIRM_XML, _CONFIRM_XML, sold_confirm_xml])
    bot2 = DamaiU2Bot(
        TicketConfig(
            price="看台380元",
            users=["张三"],
            preset_users=True,
            congestion_retry_seconds=20.0,
            max_retries=1,
            sound_alert=False,
            humanize_tap=False,
            calibration_path="",
        ),
        driver=drv2,
        sleep_fn=lambda s: clk2.__setitem__("v", clk2["v"] + s),
        time_fn=lambda: clk2["v"],
        mono_fn=lambda: clk2["v"],
        debug_dump_path=None,
    )
    res2 = bot2.run()
    assert res2.status == RunStatus.SOLD_OUT
    assert "票票被抢光了" in res2.message


def test_zero_dump_miss_triggers_fast_followup_submit_without_backoff(tmp_path: Path):
    """验证 0-dump 在确认页未渲染完成时抢跑打空，按钮就绪满 140ms 后立即快速补击（不等 0.55~0.75s 退避）。"""
    cal_file = tmp_path / "cal_fast_followup.json"
    save_calibration_profile(
        CalibrationProfile(
            show_key="侧田|江门",
            city="江门",
            date="2027-01-09",
            date_index=0,
            price="看台380元",
            price_index=0,
            submit_xy=(914, 2480),
            viewport=(1216, 2640),
            updated_at="2026-12-10 15:00:00",
        ),
        path=cal_file,
    )

    class _ZeroDumpWatcher:
        running = True

        def now(self) -> float:
            return clk["v"]

        def has_seen(self, *_a, **_kw):
            return None

        def latest_matching(self, *_a, **_kw):
            return None

        def wait_for(self, markers, kinds=(), timeout=0.0, since=None):
            if "DmOrderActivity" in markers:
                return ActivityEvent(mono_ts=clk["v"], kind="displayed", package="cn.damai", activity="DmOrderActivity")
            return None

    # 确认页首帧尚在加载态（未渲染提交按钮），第2帧渲染出提交按钮
    confirm_loading_xml = """<hierarchy rotation="0">
      <node index="0" text="确认订单" package="cn.damai" bounds="[0,0][1216,2640]" />
      <node index="1" text="正在加载..." package="cn.damai" bounds="[400,1200][800,1300]" />
    </hierarchy>"""
    clk = {"v": 10.0}
    submit_times: list[float] = []

    class _TimedDriver(_StubDriver):
        def click(self, x: int, y: int) -> None:
            super().click(x, y)
            if (x, y) == (914, 2480):
                submit_times.append(clk["v"])

    sku_cetian_xml = _SKU_XML.replace("深圳·测试演唱会", "江门·侧田演唱会").replace(
        "2026-12-31 周四 19:30", "2027-01-09 周六 19:30"
    )
    drv = _TimedDriver(
        [
            sku_cetian_xml,
            sku_cetian_xml,
            sku_cetian_xml,
            confirm_loading_xml,  # +0.08s
            _CONFIRM_XML,         # +0.16s >= 0.14s -> 立即触发 0-dump 首帧补击
            _PAYMENT_XML,
        ]
    )
    bot = DamaiU2Bot(
        TicketConfig(
            keyword="侧田",
            city="江门",
            date="2027-01-09",
            price="看台380元",
            users=["张三"],
            blind_turbo=True,
            preset_users=True,
            turbo_mode=True,
            sound_alert=False,
            humanize_tap=False,
            calibration_path=str(cal_file),
        ),
        driver=drv,
        activity_watcher=_ZeroDumpWatcher(),
        sleep_fn=lambda s: clk.__setitem__("v", clk["v"] + s),
        time_fn=lambda: clk["v"],
        mono_fn=lambda: clk["v"],
        debug_dump_path=None,
    )
    res = bot.run()
    assert res.status == RunStatus.REACHED_PAYMENT
    assert res.metrics.get("order_zero_dump_commit") is True
    assert res.metrics.get("zero_dump_followup_submit") is True
    assert len(submit_times) == 2
    assert (submit_times[1] - submit_times[0]) < 0.30
    assert any("0-dump首帧补击" in s for s in res.steps)


def test_assist_clears_stale_city_date_on_show_switch_and_cli_overrides(tmp_path: Path, monkeypatch, capsys):
    """验证 damai-assist 切换演出时自动清理旧城市/旧日期，并支持 --city/--date/--users 覆盖。"""
    cfg_file = tmp_path / "stale_cfg.jsonc"
    cfg_file.write_text(
        json.dumps(
            {
                "keyword": "谢霆锋",
                "city": "广州",
                "date": "2026-12-17",
                "date_index": 0,
                "price": "看台680元",
                "prices": ["看台680元", "看台980元"],
                "price_indices": [0, 1],
                "users": ["旧观演人"],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    rep_switch = assist.run_preflight_assist(
        config_path=cfg_file,
        keyword="侧田",
        price="看台380元",
        probe_ui=False,
        list_devices_fn=lambda: [DeviceInfo(serial="USB123", state="device", model="OP", android_version="16")],
        is_pkg_installed_fn=lambda _s, _p: True,
        clock_sync_fn=lambda: SimpleNamespace(offset_ms=0.0, min_rtt_ms=30.0),
        timing_probe_fn=lambda _s: DeviceTimingProbe(min_rtt_ms=10.0, oneway_ms=5.0, phone_offset_vs_local_ms=5.0),
        network_risk_fn=lambda _s: [],
        ui_risk_fn=lambda _s, _p: [],
    )
    assert '--artist "侧田"' in rep_switch.recommended_command
    assert '--price "看台380元"' in rep_switch.recommended_command
    assert "广州" not in rep_switch.recommended_command
    assert "2026-12-17" not in rep_switch.recommended_command
    assert rep_switch.has_warn is True  # 旧 price_indices 已清，正确提示单一低价档

    orig_run_assist = assist.run_preflight_assist
    monkeypatch.setattr(
        cli,
        "run_preflight_assist",
        lambda **kw: orig_run_assist(
            **kw,
            list_devices_fn=lambda: [DeviceInfo(serial="USB123", state="device", model="OP", android_version="16")],
            is_pkg_installed_fn=lambda _s, _p: True,
            clock_sync_fn=lambda: SimpleNamespace(offset_ms=0.0, min_rtt_ms=30.0),
            timing_probe_fn=lambda _s: DeviceTimingProbe(min_rtt_ms=10.0, oneway_ms=5.0, phone_offset_vs_local_ms=5.0),
            network_risk_fn=lambda _s: [],
            ui_risk_fn=lambda _s, _p: [],
        ),
    )

    rc = cli.main_assist(
        [
            "--config",
            str(cfg_file),
            "--artist",
            "侧田",
            "--city",
            "江门",
            "--date",
            "2027-01-09",
            "--price",
            "看台380元",
            "--users",
            "熊奔",
            "--no-ui-probe",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert '--city "江门"' in payload["recommended_command"]
    assert '--date "2027-01-09"' in payload["recommended_command"]
    assert '--users "熊奔"' in payload["recommended_command"]
