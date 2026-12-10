# -*- coding: UTF-8 -*-
"""
大麦 App 手机端 uiautomator2 升级模块单元测试。

覆盖范围：
1. config.py：JSONC 注释与尾随逗号剥离（含 URL 保护）、配置校验与默认预置文件加载；
2. matcher.py：XML 解析、日期候选展开与匹配、票价区域+数字边界防误选、索引兜底、页面状态检测；
3. device.py：ADB 路径发现、设备选择校验与前台保护；
4. bot.py：全流程端到端 Mock（到达付款页停手不关 App、dry_run、if_commit_order=False、滑块暂停、张数点击）；
5. inspector.py & cli.py：层级摘要解析与 CLI 参数调度。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from damai_appium import bot as bot_mod, calibration as cal_mod, cli, config as config_mod, device, inspector
from damai_appium.bot import DamaiU2Bot, RunStatus


@pytest.fixture(autouse=True)
def _isolate_default_calibration_path(tmp_path: Path, monkeypatch):
    """自动隔离测试期间校准文件、失败快照 XML 与默认配置文件，防止污染真实工作区。"""
    iso_path = tmp_path / ".damai_calibration.json"
    monkeypatch.setattr(cal_mod, "DEFAULT_CALIBRATION_PATH", iso_path)
    monkeypatch.setattr(bot_mod, "DEFAULT_CALIBRATION_PATH", iso_path)
    monkeypatch.setattr(bot_mod, "DEFAULT_DEBUG_DUMP_PATH", tmp_path / "last_failed_page.xml")

    iso_cfg = tmp_path / "config.jsonc"
    iso_cfg.write_text(
        json.dumps(
            {
                "device_serial": None,
                "package_name": "cn.damai",
                "keyword": "",
                "city": "深圳",
                "date": "2026-12-31",
                "date_index": None,
                "price": "看台680元",
                "price_index": None,
                "users": ["Attendee1"],
                "ticket_count": None,
                "if_commit_order": True,
                "auto_navigate_from_home": False,
                "start_time": None,
                "sync_server_time": True,
                "lead_time_ms": 80,
                "turbo_mode": True,
                "blind_turbo": False,
                "strict_price_verify": False,
                "preset_users": False,
                "congestion_retry_seconds": 45.0,
                "humanize_tap": True,
                "min_tap_interval_ms": 50,
                "blind_tap_interval_ms": 35,
                "sku_standby": False,
                "sku_standby_fallback_ms": 600,
                "calibration_path": None,
                "sound_alert": True,
                "watch_mode": False,
                "watch_interval_sec": 2.0,
                "watch_max_minutes": 30.0,
                "poll_interval_ms": 120,
                "step_timeout": 3.0,
                "max_retries": 3,
                "dry_run": False,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(config_mod, "DEFAULT_CONFIG_PATH", iso_cfg)
    monkeypatch.setattr(inspector, "DEFAULT_CONFIG_PATH", iso_cfg)
from damai_appium.clock import ServerClock
from damai_appium.config import TicketConfig, load_config, strip_jsonc_comments
from damai_appium.matcher import (
    DEFAULT_PRICE_CONTAINER_ID,
    PageState,
    build_date_patterns,
    detect_page_state,
    extract_price_amount,
    find_best_date_node,
    find_best_price_node,
    find_fallback_date_node,
    get_container_clickable_items,
    parse_hierarchy_xml,
)


# ---------------------------------------------------------------------------
# 构造各类大麦界面 XML 夹具
# ---------------------------------------------------------------------------

DETAIL_PAGE_XML = """
<hierarchy rotation="0">
  <node index="0" text="深圳" resource-id="cn.damai:id/tv_tour_city" class="android.widget.TextView"
        clickable="true" selected="false" checked="false" enabled="true" bounds="[40,300][200,380]" />
  <node index="1" text="广州" resource-id="cn.damai:id/tv_tour_city" class="android.widget.TextView"
        clickable="true" selected="true" checked="false" enabled="true" bounds="[220,300][380,380]" />
  <node index="2" text="立即购买" resource-id="cn.damai:id/trade_project_detail_purchase_status_bar_container_fl"
        class="android.widget.FrameLayout" clickable="true" selected="false" checked="false" enabled="true"
        bounds="[100,2100][980,2240]" />
</hierarchy>
"""

SKU_PAGE_XML = """
<hierarchy rotation="0">
  <node index="0" text="场次" resource-id="" class="android.widget.TextView"
        clickable="false" selected="false" checked="false" enabled="true" bounds="[40,200][140,260]" />
  <node index="1" text="" resource-id="cn.damai:id/project_detail_perform_flowlayout" class="android.view.ViewGroup"
        clickable="false" selected="false" checked="false" enabled="true" bounds="[20,280][1060,520]">
    <node index="0" text="2026-12-30 周三 19:30" resource-id="cn.damai:id/item_text" class="android.widget.TextView"
          clickable="true" selected="false" checked="false" enabled="true" bounds="[40,300][500,380]" />
    <node index="1" text="2026.12.31 周四 19:30" resource-id="cn.damai:id/item_text" class="android.widget.TextView"
          clickable="true" selected="false" checked="false" enabled="true" bounds="[40,400][500,480]" />
  </node>
  <node index="2" text="票档" resource-id="" class="android.widget.TextView"
        clickable="false" selected="false" checked="false" enabled="true" bounds="[40,560][140,620]" />
  <node index="3" text="" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" class="android.view.ViewGroup"
        clickable="false" selected="false" checked="false" enabled="true" bounds="[20,640][1060,1080]">
    <node index="0" text="看台1680元" resource-id="cn.damai:id/item_text" class="android.widget.TextView"
          clickable="true" selected="false" checked="false" enabled="true" bounds="[40,660][340,760]" />
    <node index="1" text="看台680元 缺货登记" resource-id="cn.damai:id/item_text" class="android.widget.TextView"
          clickable="true" selected="false" checked="false" enabled="true" bounds="[360,660][680,760]" />
    <node index="2" text="看台680元" resource-id="cn.damai:id/item_text" class="android.widget.TextView"
          clickable="true" selected="false" checked="false" enabled="true" bounds="[40,780][340,880]" />
  </node>
  <node index="4" text="" resource-id="cn.damai:id/img_jia" class="android.widget.ImageView"
        clickable="true" selected="false" checked="false" enabled="true" bounds="[900,1200][980,1280]" />
  <node index="5" text="确定" resource-id="cn.damai:id/btn_buy_view" class="android.widget.TextView"
        clickable="true" selected="false" checked="false" enabled="true" bounds="[60,2100][1020,2240]" />
</hierarchy>
"""

HIDDEN_PRICE_TEXT_XML = """
<hierarchy rotation="0">
  <node index="0" text="场次" resource-id="" class="android.widget.TextView"
        clickable="false" selected="false" checked="false" enabled="true" bounds="[40,200][140,260]" />
  <node index="1" text="" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" class="android.view.ViewGroup"
        clickable="false" selected="false" checked="false" enabled="true" bounds="[20,640][1060,1080]">
    <node index="0" text="" content-desc="" resource-id="" class="android.widget.FrameLayout"
          clickable="true" selected="false" checked="false" enabled="true" bounds="[40,660][340,760]" />
    <node index="1" text="" content-desc="" resource-id="" class="android.widget.FrameLayout"
          clickable="true" selected="false" checked="false" enabled="true" bounds="[360,660][680,760]" />
  </node>
</hierarchy>
"""

ORDER_CONFIRM_XML = """
<hierarchy rotation="0">
  <node index="0" text="确认订单" resource-id="" class="android.widget.TextView"
        clickable="false" selected="false" checked="false" enabled="true" bounds="[40,100][300,180]" />
  <node index="1" text="Attendee1" resource-id="cn.damai:id/tv_user_name" class="android.widget.CheckBox"
        clickable="true" selected="false" checked="false" enabled="true" bounds="[80,600][300,680]" />
  <node index="2" text="提交订单" resource-id="" class="android.widget.Button"
        clickable="true" selected="false" checked="false" enabled="true" bounds="[600,2100][1020,2240]" />
</hierarchy>
"""

CAPTCHA_XML = """
<hierarchy rotation="0">
  <node index="0" text="安全验证" resource-id="" class="android.widget.TextView"
        clickable="false" selected="false" checked="false" enabled="true" bounds="[40,300][300,380]" />
  <node index="1" text="请向右拖动滑块完成验证" resource-id="" class="android.widget.TextView"
        clickable="false" selected="false" checked="false" enabled="true" bounds="[40,500][600,580]" />
</hierarchy>
"""

PAYMENT_XML = """
<hierarchy rotation="0">
  <node index="0" text="收银台" resource-id="" class="android.widget.TextView"
        clickable="false" selected="false" checked="false" enabled="true" bounds="[40,100][260,180]" />
  <node index="1" text="确认付款 ¥680.00" resource-id="" class="android.widget.Button"
        clickable="true" selected="false" checked="false" enabled="true" bounds="[60,2100][1020,2240]" />
</hierarchy>
"""

LOGIN_XML = """
<hierarchy rotation="0">
  <node index="0" text="手机号登录" resource-id="" class="android.widget.TextView"
        clickable="false" selected="false" checked="false" enabled="true" bounds="[40,300][300,380]" />
</hierarchy>
"""


# ---------------------------------------------------------------------------
# 1. 配置解析与校验测试
# ---------------------------------------------------------------------------


def test_strip_jsonc_preserves_urls_and_strips_comments():
    raw = """
    {
      // 单行注释
      "server_url": "http://127.0.0.1:4723", /* 块注释 */
      "city": "深圳",
      "users": ["Attendee1",],
    }
    """
    cleaned = strip_jsonc_comments(raw)
    import json

    parsed = json.loads(cleaned)
    assert parsed["server_url"] == "http://127.0.0.1:4723"
    assert parsed["city"] == "深圳"
    assert parsed["users"] == ["Attendee1"]


def test_default_repo_config_loads_user_scenario():
    cfg = load_config()
    assert cfg.city == "深圳"
    assert cfg.date == "2026-12-31"
    assert cfg.price == "看台680元"
    assert cfg.users == ["Attendee1"]
    assert cfg.effective_ticket_count == 1
    assert cfg.if_commit_order is True


def test_config_validation_rejects_invalid_values(tmp_path: Path):
    bad_cfg = tmp_path / "bad.jsonc"
    bad_cfg.write_text('{"price": "", "price_index": null, "users": ["Attendee1"]}', encoding="utf-8")
    with pytest.raises(ValueError, match="price"):
        load_config(bad_cfg)

    bad_time = tmp_path / "bad_time.jsonc"
    bad_time.write_text('{"price": "680", "users": ["Attendee1"], "start_time": "2026/12/31"}', encoding="utf-8")
    with pytest.raises(ValueError, match="start_time"):
        load_config(bad_time)


# ---------------------------------------------------------------------------
# 2. 匹配器与页面状态检测测试
# ---------------------------------------------------------------------------


def test_date_patterns_and_matching():
    patterns = build_date_patterns("2026-12-31")
    assert patterns[0] == "2026-12-31"
    assert "2026.12.31" in patterns
    assert "12月31日" in patterns

    nodes = parse_hierarchy_xml(SKU_PAGE_XML)
    matched = find_best_date_node(nodes, "2026-12-31")
    assert matched is not None
    assert "2026.12.31" in matched.text
    assert matched.center == (270, 440)


def test_price_matching_avoids_1680_and_skips_sold_out():
    nodes = parse_hierarchy_xml(SKU_PAGE_XML)
    matched = find_best_price_node(nodes, target_price="看台680元")
    assert matched is not None
    # 必须跳过 index=0 的“看台1680元”和 index=1 的“看台680元 缺货登记”，选中 index=2
    assert matched.text == "看台680元"
    assert matched.index == 2
    assert matched.center == (190, 830)


def test_price_matching_falls_back_to_price_index_when_text_hidden():
    nodes = parse_hierarchy_xml(HIDDEN_PRICE_TEXT_XML)
    matched = find_best_price_node(nodes, target_price="看台680元", price_index=1)
    assert matched is not None
    assert matched.index == 1
    assert matched.center == (520, 710)


def test_detect_page_states():
    assert detect_page_state(parse_hierarchy_xml(DETAIL_PAGE_XML)) == PageState.DETAIL_PAGE
    assert detect_page_state(parse_hierarchy_xml(SKU_PAGE_XML)) == PageState.SKU_SELECT_PAGE
    assert detect_page_state(parse_hierarchy_xml(ORDER_CONFIRM_XML)) == PageState.ORDER_CONFIRM_PAGE
    assert detect_page_state(parse_hierarchy_xml(CAPTCHA_XML)) == PageState.CAPTCHA_OR_VERIFY
    assert detect_page_state(parse_hierarchy_xml(PAYMENT_XML)) == PageState.PAYMENT_PAGE
    assert detect_page_state(parse_hierarchy_xml(LOGIN_XML)) == PageState.LOGIN_REQUIRED


# ---------------------------------------------------------------------------
# 3. 机器人全流程 Mock 端到端测试
# ---------------------------------------------------------------------------


class FakeU2Driver:
    """模拟 uiautomator2 设备驱动，按点击步骤推进界面状态。"""

    def __init__(self, xml_sequence: list[str]) -> None:
        self.xml_sequence = list(xml_sequence)
        self.clicks: list[tuple[int, int]] = []
        self.app_stops: list[tuple[str, bool]] = []
        self.swipes: list[str] = []
        self._idx = 0

    def app_current(self) -> dict[str, str]:
        return {"package": "cn.damai"}

    def app_start(self, package_name: str, stop: bool = False) -> None:
        self.app_stops.append((package_name, stop))

    def dump_hierarchy(self) -> str:
        if self._idx < len(self.xml_sequence):
            val = self.xml_sequence[self._idx]
            self._idx += 1
            return val
        return self.xml_sequence[-1]

    def click(self, x: int, y: int) -> None:
        self.clicks.append((x, y))

    def swipe_ext(self, direction: str, scale: float = 0.5) -> None:
        self.swipes.append(direction)


def test_bot_reaches_payment_and_stops_safely():
    cfg = load_config()
    cfg.humanize_tap = False
    cfg.sound_alert = False
    fake_driver = FakeU2Driver(
        [
            DETAIL_PAGE_XML,  # 前台检测
            DETAIL_PAGE_XML,  # 点城市 深圳
            DETAIL_PAGE_XML,  # 点立即购买
            SKU_PAGE_XML,  # 识别 SKU 页并选日期
            SKU_PAGE_XML,  # 切换场次后重采样选票价
            SKU_PAGE_XML,  # 查找确定按钮
            ORDER_CONFIRM_XML,  # 进入确认订单页并勾选Attendee1
            ORDER_CONFIRM_XML,  # 查找提交订单按钮
            PAYMENT_XML,  # 跳转进入收银台付款页
        ]
    )
    bot = DamaiU2Bot(cfg, driver=fake_driver, sleep_fn=lambda _: None, debug_dump_path=None)
    result = bot.run()

    assert result.status == RunStatus.REACHED_PAYMENT
    assert result.is_terminal_success is True
    # 点击坐标包含：深圳(120,340)、立即购买(540,2170)、日期(270,440)、看台680元(190,830)、确定(540,2170)、Attendee1(190,640)、提交订单(810,2170)
    assert (120, 340) in fake_driver.clicks
    assert (270, 440) in fake_driver.clicks
    assert (190, 830) in fake_driver.clicks
    assert (190, 640) in fake_driver.clicks
    assert (810, 2170) in fake_driver.clicks
    # 不得点击付款按钮(540,2170 仅出现于立即购买和确定，最后一次点击必须是提交订单)
    assert fake_driver.clicks[-1] == (810, 2170)
    # 绝不强杀 App
    assert all(stop is False for _, stop in fake_driver.app_stops)


def test_bot_pauses_on_captcha_and_resumes_after_manual_action():
    cfg = load_config()
    pauses: list[str] = []
    fake_driver = FakeU2Driver(
        [
            DETAIL_PAGE_XML,
            DETAIL_PAGE_XML,
            DETAIL_PAGE_XML,
            SKU_PAGE_XML,
            SKU_PAGE_XML,
            SKU_PAGE_XML,
            ORDER_CONFIRM_XML,
            ORDER_CONFIRM_XML,
            CAPTCHA_XML,  # 提交后弹滑块
            PAYMENT_XML,  # 人工通过后进入付款页
        ]
    )
    bot = DamaiU2Bot(
        cfg,
        driver=fake_driver,
        pause_handler=lambda reason: pauses.append(reason),
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    result = bot.run()

    assert result.status == RunStatus.REACHED_PAYMENT
    assert len(pauses) == 1
    assert "验证" in pauses[0]


def test_bot_dry_run_stops_before_commit():
    cfg = load_config()
    cfg.dry_run = True
    fake_driver = FakeU2Driver(
        [
            DETAIL_PAGE_XML,
            DETAIL_PAGE_XML,
            DETAIL_PAGE_XML,
            SKU_PAGE_XML,
            SKU_PAGE_XML,
            SKU_PAGE_XML,
            ORDER_CONFIRM_XML,
        ]
    )
    bot = DamaiU2Bot(cfg, driver=fake_driver, sleep_fn=lambda _: None, debug_dump_path=None)
    result = bot.run()

    assert result.status == RunStatus.DRY_RUN_DONE
    assert (810, 2170) not in fake_driver.clicks


def test_bot_multi_user_clicks_plus_button():
    cfg = TicketConfig(
        city="深圳",
        date="2026-12-31",
        price="看台680元",
        users=["Attendee1", "Attendee1"],
        if_commit_order=False,
        humanize_tap=False,
        sound_alert=False,
    )
    fake_driver = FakeU2Driver(
        [
            SKU_PAGE_XML,  # 前台检测
            SKU_PAGE_XML,
            SKU_PAGE_XML,
            SKU_PAGE_XML,  # 查找加号
            SKU_PAGE_XML,  # 查找确定
            ORDER_CONFIRM_XML,
        ]
    )
    bot = DamaiU2Bot(cfg, driver=fake_driver, sleep_fn=lambda _: None, debug_dump_path=None)
    result = bot.run()

    assert result.status == RunStatus.STOPPED_BEFORE_COMMIT
    # 加号中心坐标 (940, 1240)
    assert (940, 1240) in fake_driver.clicks


# ---------------------------------------------------------------------------
# 4. 设备探测、Inspector 与 CLI 测试
# ---------------------------------------------------------------------------


def test_inspector_summarize_hierarchy():
    summary = inspector.summarize_hierarchy(SKU_PAGE_XML)
    assert summary["page_state"] == PageState.SKU_SELECT_PAGE.value
    assert len(summary["date_items"]) == 2
    assert len(summary["price_items"]) == 3
    assert summary["price_items"][2]["text"] == "看台680元"


def test_pick_device_serial_raises_clear_chinese_error_when_empty(monkeypatch):
    monkeypatch.setattr(device, "list_devices", lambda: [])
    with pytest.raises(RuntimeError, match="USB 调试"):
        device.pick_device_serial()


def test_connect_u2_translates_uiautomation_conflict_to_chinese(monkeypatch):
    monkeypatch.setattr(device, "pick_device_serial", lambda serial=None: "DEV123")

    class ConflictU2:
        def dump_hierarchy(self):
            raise RuntimeError("UiAutomationService already registered!")

    monkeypatch.setattr(device.u2, "connect", lambda serial: ConflictU2())
    with pytest.raises(RuntimeError, match="GKD"):
        device.connect_u2("DEV123")


def test_connect_u2_skips_driver_info_for_android17(monkeypatch):
    monkeypatch.setattr(device, "pick_device_serial", lambda serial=None: "DEV123")

    class Android17U2:
        def __init__(self):
            self.settings = {}

        @property
        def info(self):
            raise RuntimeError("ApplicationSharedMemory not initialized")

        def dump_hierarchy(self):
            return "<hierarchy />"

        def implicitly_wait(self, _timeout):
            pass

    monkeypatch.setattr(device.u2, "connect", lambda serial: Android17U2())
    drv = device.connect_u2("DEV123")
    assert drv is not None


def test_cli_check_and_buy_dry_run_with_mocked_env(monkeypatch):
    monkeypatch.setattr(inspector, "resolve_adb_path", lambda: "C:\\adb.exe")
    monkeypatch.setattr(
        inspector,
        "list_devices",
        lambda: [device.DeviceInfo(serial="TEST123", state="device", model="Pixel", android_version="14")],
    )
    monkeypatch.setattr(inspector, "is_package_installed", lambda serial, pkg: True)

    exit_code = cli.main_check([])
    assert exit_code == 0

    fake_driver = FakeU2Driver(
        [
            DETAIL_PAGE_XML,
            DETAIL_PAGE_XML,
            DETAIL_PAGE_XML,
            SKU_PAGE_XML,
            SKU_PAGE_XML,
            SKU_PAGE_XML,
            ORDER_CONFIRM_XML,
        ]
    )
    monkeypatch.setattr("damai_appium.bot.connect_u2", lambda serial=None: fake_driver)
    buy_code = cli.main_buy(["--dry-run"])
    assert buy_code == 0


# ---------------------------------------------------------------------------
# 5. 新版大麦真机隐藏文本 + 子树缺货标签 + tv_price 探测回归测试
# ---------------------------------------------------------------------------


def _make_real_style_sku_xml(tv_price_val: str = "0") -> str:
    """构造贴近真机 current_page.xml 结构的选票页 XML。"""
    return f"""
    <hierarchy rotation="0">
      <node index="0" text="深圳·测试演唱会" resource-id="cn.damai:id/tv_title" class="android.widget.TextView"
            clickable="false" selected="false" checked="false" enabled="true" bounds="[74,335][1181,481]" />
      <node index="1" text="" resource-id="cn.damai:id/project_detail_perform_flowlayout" class="android.widget.LinearLayout"
            clickable="false" selected="false" checked="false" enabled="true" bounds="[74,773][1142,973]">
        <node index="0" text="" resource-id="" class="android.view.ViewGroup"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,773][1142,973]">
          <node index="0" text="预售" resource-id="cn.damai:id/tv_tag" class="android.widget.TextView"
                clickable="false" selected="false" checked="false" enabled="true" bounds="[622,828][734,884]" />
        </node>
      </node>
      <node index="2" text="" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" class="android.view.ViewGroup"
            clickable="false" selected="false" checked="false" enabled="true" bounds="[74,1141][972,1941]">
        <node index="0" text="" resource-id="" class="android.widget.FrameLayout"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,1141][596,1341]">
          <node index="0" text="缺货登记" resource-id="cn.damai:id/tv_tag" class="android.widget.TextView"
                clickable="false" selected="false" checked="false" enabled="true" bounds="[372,1196][554,1252]" />
        </node>
        <node index="1" text="" resource-id="" class="android.widget.FrameLayout"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,1341][598,1541]">
          <node index="0" text="缺货登记" resource-id="cn.damai:id/tv_tag" class="android.widget.TextView"
                clickable="false" selected="false" checked="false" enabled="true" bounds="[374,1396][556,1452]" />
        </node>
        <node index="2" text="" resource-id="" class="android.widget.FrameLayout"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[598,1341][972,1541]" />
        <node index="3" text="" resource-id="" class="android.widget.FrameLayout"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,1541][500,1741]" />
      </node>
      <node index="3" text="{tv_price_val}" resource-id="cn.damai:id/tv_price" class="android.widget.TextView"
            clickable="false" selected="false" checked="false" enabled="true" bounds="[100,2438][138,2522]" />
      <node index="4" text="" resource-id="cn.damai:id/btn_buy_view" class="android.widget.LinearLayout"
            clickable="false" selected="false" checked="false" enabled="true" bounds="[756,2402][1142,2556]" />
    </hierarchy>
    """


class ProbingFakeDriver(FakeU2Driver):
    """根据用户点击不同票档坐标实时更新底部 tv_price 返回值的模拟驱动。"""

    def __init__(self, click_price_map: dict[tuple[int, int], str]) -> None:
        super().__init__([_make_real_style_sku_xml("0")])
        self.click_price_map = click_price_map
        self.current_price = "0"
        self.confirmed = False

    def dump_hierarchy(self) -> str:
        if self.confirmed:
            return ORDER_CONFIRM_XML
        return _make_real_style_sku_xml(self.current_price)

    def click(self, x: int, y: int) -> None:
        super().click(x, y)
        if (x, y) in self.click_price_map:
            self.current_price = self.click_price_map[(x, y)]
        elif (x, y) == (949, 2479):  # btn_buy_view 中心坐标
            self.confirmed = True


def test_real_style_xml_subtree_unavailable_and_hidden_date_fallback():
    xml = _make_real_style_sku_xml("0")
    nodes = parse_hierarchy_xml(xml)
    price_items = get_container_clickable_items(nodes, DEFAULT_PRICE_CONTAINER_ID)

    assert len(price_items) == 4
    # index=0, 1 子树含“缺货登记”，必须标为不可用；index=2, 3 可用
    assert price_items[0].is_unavailable is True
    assert price_items[1].is_unavailable is True
    assert price_items[2].is_unavailable is False
    assert price_items[3].is_unavailable is False

    # 隐藏日期文本时，单场演出自动返回 index=0 唯一可用场次
    date_node, reason = find_fallback_date_node(nodes, date_index=None)
    assert date_node is not None
    assert date_node.index == 0
    assert "自动选中" in reason

    # summarize_hierarchy 同步展示标题、底价与缺货状态
    summary = inspector.summarize_hierarchy(_make_real_style_sku_xml("680"))
    assert summary["show_title"] == "深圳·测试演唱会"
    assert summary["selected_bottom_price"] == 680.0
    assert summary["price_items"][0]["unavailable"] is True
    assert summary["price_items"][2]["unavailable"] is False
    assert extract_price_amount("看台680元") == 680.0


def test_bot_auto_probes_tv_price_skipping_sold_out_items():
    cfg = TicketConfig(
        city="深圳",
        date="2026-12-31",
        price="看台680元",
        price_index=None,
        users=["Attendee1"],
        dry_run=True,
        humanize_tap=False,
        sound_alert=False,
    )
    # index=2 中心(785, 1441) 为 880 元；index=3 中心(287, 1641) 为 680 元
    drv = ProbingFakeDriver(
        {
            (785, 1441): "880",
            (287, 1641): "680",
        }
    )
    bot = DamaiU2Bot(cfg, driver=drv, sleep_fn=lambda _: None, debug_dump_path=None)
    result = bot.run()

    assert result.status == RunStatus.DRY_RUN_DONE
    # 必须跳过 index=0 (335,1241) 与 index=1 (336,1441) 缺货登记节点
    assert (335, 1241) not in drv.clicks
    assert (336, 1441) not in drv.clicks
    # 先试 index=2 再命中 index=3，最后点确定与Attendee1
    assert (785, 1441) in drv.clicks
    assert (287, 1641) in drv.clicks
    assert (949, 2479) in drv.clicks


def test_bot_returns_sold_out_when_no_available_item_matches_680():
    cfg = TicketConfig(
        city="深圳",
        date="2026-12-31",
        price="看台680元",
        price_index=None,
        users=["Attendee1"],
        max_retries=1,
    )
    drv = ProbingFakeDriver(
        {
            (785, 1441): "880",
            (287, 1641): "1080",
        }
    )
    bot = DamaiU2Bot(cfg, driver=drv, sleep_fn=lambda _: None, debug_dump_path=None)
    result = bot.run()

    assert result.status == RunStatus.SOLD_OUT
    assert "680" in result.message
    # 未匹配到 680 时严禁点击“确定”
    assert (949, 2479) not in drv.clicks


def test_bot_aborts_when_explicit_price_index_mismatches_tv_price():
    cfg = TicketConfig(
        city="深圳",
        date="2026-12-31",
        price="看台680元",
        price_index=2,
        strict_price_verify=True,
        users=["Attendee1"],
        max_retries=1,
        humanize_tap=False,
        sound_alert=False,
    )
    drv = ProbingFakeDriver({(785, 1441): "880"})
    bot = DamaiU2Bot(cfg, driver=drv, sleep_fn=lambda _: None, debug_dump_path=None)
    result = bot.run()

    assert result.status == RunStatus.FAILED
    assert "防买错保护" in result.message
    assert (949, 2479) not in drv.clicks


def test_ensure_damai_foreground_trusts_hierarchy_over_broken_app_current():
    class Android17BrokenAppCurrentDriver:
        def __init__(self) -> None:
            self.app_started = False

        def dump_hierarchy(self) -> str:
            return '<hierarchy><node package="cn.damai" text="深圳" /></hierarchy>'

        def app_current(self) -> dict[str, str]:
            return {"package": "com.mikrotik.android.tikapp"}

        def app_start(self, package_name: str, stop: bool = False) -> None:
            self.app_started = True

    drv = Android17BrokenAppCurrentDriver()
    device.ensure_damai_foreground(drv, "cn.damai")
    assert drv.app_started is False


def test_bot_handles_notice_dialog_before_order_confirm():
    notice_dialog_xml = """
    <hierarchy rotation="0">
      <node index="0" text="购票须知" resource-id="" class="android.widget.TextView"
            clickable="false" selected="false" checked="false" enabled="true" bounds="[100,400][600,480]" />
      <node index="1" text="我知道了" resource-id="" class="android.widget.Button"
            clickable="true" selected="false" checked="false" enabled="true" bounds="[300,1400][700,1520]" />
    </hierarchy>
    """
    cfg = load_config()
    cfg.dry_run = True
    cfg.humanize_tap = False
    cfg.sound_alert = False
    fake_driver = FakeU2Driver(
        [
            DETAIL_PAGE_XML,
            DETAIL_PAGE_XML,
            DETAIL_PAGE_XML,
            SKU_PAGE_XML,
            SKU_PAGE_XML,
            SKU_PAGE_XML,
            notice_dialog_xml,  # 点击确定后先弹购票须知
            ORDER_CONFIRM_XML,  # 点“我知道了”后进入确认订单页
        ]
    )
    bot = DamaiU2Bot(cfg, driver=fake_driver, sleep_fn=lambda _: None, debug_dump_path=None)
    result = bot.run()

    assert result.status == RunStatus.DRY_RUN_DONE
    # 必须点击过“我知道了”(500, 1460)
    assert (500, 1460) in fake_driver.clicks


# ---------------------------------------------------------------------------
# 6. 极速引擎：MTOP 毫秒校时、我的页防误判、拥堵突围、微偏移触控与记忆索引测试
# ---------------------------------------------------------------------------


def test_server_clock_min_rtt_filtering_and_wait_until():
    now_wall = [1796055000.0]
    now_mono = [100.0]

    def fake_time() -> float:
        return now_wall[0]

    def fake_mono() -> float:
        return now_mono[0]

    def fake_sleep(sec: float) -> None:
        now_wall[0] += sec
        now_mono[0] += sec

    # 模拟 1 次预热 + 6 次采样：其中 1 次毛刺(RTT=300ms)，其余 RTT=40ms，服务器快本地 +120ms
    rtts_sec = [0.10, 0.30, 0.04, 0.04, 0.04, 0.06, 0.05]
    idx = {"i": 0}

    class FakeSession:
        def get(self, url, timeout=2.5):
            rtt = rtts_sec[idx["i"]]
            idx["i"] += 1
            now_wall[0] += rtt
            now_mono[0] += rtt
            # 取往返中点加 +120ms 偏移
            mid_wall_ms = (now_wall[0] - rtt / 2.0) * 1000.0
            server_t = int(round(mid_wall_ms + 120.0))
            return SimpleNamespace(
                status_code=200,
                json=lambda: {"data": {"t": str(server_t)}},
                headers={},
            )

    clock = ServerClock(session=FakeSession(), time_fn=fake_time, mono_fn=fake_mono, sleep_fn=fake_sleep)
    res = clock.sync(samples=6, warmup=1)
    assert res.source == "大麦 MTOP 官方时间接口"
    assert abs(res.offset_ms - 120.0) <= 2.0
    assert abs(res.min_rtt_ms - 40.0) <= 1.0

    # 测试 wait_until 在提前 lead_time_ms=80 时触发
    target_dt = datetime.fromtimestamp(clock.now_ms() / 1000.0 + 1.5)
    overshoot = clock.wait_until(target_dt, lead_time_ms=80, resync_before_sec=100.0)
    assert 0.0 <= overshoot <= 20.0


def test_server_clock_fallback_to_secondary_source():
    class FallbackSession:
        def get(self, url, timeout=2.5):
            if "mtop.damai.cn" in url:
                raise ConnectionError("主源超时")
            return SimpleNamespace(
                status_code=200,
                json=lambda: {"data": {"t": str(int(1796055000.0 * 1000))}},
                headers={},
            )

    clock = ServerClock(
        session=FallbackSession(),
        time_fn=lambda: 1796055000.0,
        mono_fn=lambda: 10.0,
        sleep_fn=lambda _: None,
    )
    res = clock.sync(samples=3, warmup=0)
    assert "备用" in res.source


def test_detect_mine_page_not_confused_with_order_confirm():
    mine_xml = """
    <hierarchy rotation="0">
      <node index="0" text="观演人/地址" resource-id="cn.damai:id/tv_mine_dynamic_title"
            class="android.widget.TextView" clickable="false" selected="false" checked="false" enabled="true"
            bounds="[70,1685][297,1734]" />
      <node index="1" text="" resource-id="cn.damai:id/id_pioneer_home_tab_container"
            class="android.widget.FrameLayout" clickable="true" selected="false" checked="false" enabled="true"
            bounds="[0,2388][1216,2584]" />
    </hierarchy>
    """
    state = detect_page_state(parse_hierarchy_xml(mine_xml))
    assert state == PageState.HOME_OR_MINE_PAGE


def test_bot_congestion_breakout_reaches_payment():
    congestion_xml = """
    <hierarchy rotation="0">
      <node index="0" text="当前排队人数过多，前方拥堵请稍后再试" resource-id=""
            class="android.widget.TextView" clickable="false" selected="false" checked="false" enabled="true"
            bounds="[100,900][900,1020]" />
      <node index="1" text="再试一次" resource-id=""
            class="android.widget.Button" clickable="true" selected="false" checked="false" enabled="true"
            bounds="[300,1300][700,1420]" />
    </hierarchy>
    """
    cfg = TicketConfig(
        city="深圳",
        date="2026-12-31",
        price="看台680元",
        users=["Attendee1"],
        if_commit_order=True,
        humanize_tap=False,
        sound_alert=False,
        congestion_retry_seconds=10.0,
    )
    fake_driver = FakeU2Driver(
        [
            ORDER_CONFIRM_XML,  # 前台检测
            ORDER_CONFIRM_XML,  # _step_select_city_and_open_sku 跳过
            ORDER_CONFIRM_XML,  # _step_select_date_and_price 跳过
            ORDER_CONFIRM_XML,  # _step_select_users_and_commit 进入并勾选Attendee1
            ORDER_CONFIRM_XML,  # 查找提交订单按钮并第 1 次点击提交
            congestion_xml,     # 第 1 次提交后遭遇拥堵弹窗
            ORDER_CONFIRM_XML,  # 点击“再试一次”后回到确认订单页 -> 立刻重击提交
            PAYMENT_XML,        # 成功突围进入收银台！
        ]
    )
    bot = DamaiU2Bot(cfg, driver=fake_driver, sleep_fn=lambda _: None, debug_dump_path=None)
    result = bot.run()

    assert result.status == RunStatus.REACHED_PAYMENT
    assert result.metrics.get("congestion_hits", 0) >= 1
    assert (500, 1360) in fake_driver.clicks  # 点击了“再试一次”
    assert fake_driver.clicks.count((810, 2170)) == 2  # 初次提交 + 突围重击提交


def test_humanize_tap_stays_within_bounds():
    cfg = load_config()
    cfg.dry_run = True
    cfg.humanize_tap = True
    cfg.sound_alert = False
    fake_driver = FakeU2Driver(
        [
            ORDER_CONFIRM_XML,
            ORDER_CONFIRM_XML,
        ]
    )
    bot = DamaiU2Bot(cfg, driver=fake_driver, sleep_fn=lambda _: None, debug_dump_path=None)
    result = bot.run()

    assert result.status == RunStatus.DRY_RUN_DONE
    assert len(fake_driver.clicks) == 1
    x, y = fake_driver.clicks[0]
    # Attendee1控件 bounds 为 [80,600][300,680]
    assert 80 < x < 300
    assert 600 < y < 680


def test_bot_remembers_resolved_price_index_across_retries():
    cfg = TicketConfig(
        city="深圳",
        date="2026-12-31",
        price="看台680元",
        price_index=None,
        users=["Attendee1"],
        dry_run=True,
        humanize_tap=False,
        sound_alert=False,
        max_retries=2,
    )
    drv = ProbingFakeDriver(
        {
            (785, 1441): "880",
            (287, 1641): "680",
        }
    )
    bot = DamaiU2Bot(cfg, driver=drv, sleep_fn=lambda _: None, debug_dump_path=None)
    res1 = bot.run()
    assert res1.status == RunStatus.DRY_RUN_DONE
    assert res1.metrics["resolved_price_index"] == 3

    # 第 2 次在同一对象上执行时应直接命中记忆索引 3，不再去试 index=2 (785, 1441)
    drv.clicks.clear()
    drv.confirmed = False
    drv.current_price = "0"
    res2 = bot.run()
    assert res2.status == RunStatus.DRY_RUN_DONE
    assert (785, 1441) not in drv.clicks
    assert (287, 1641) in drv.clicks


def test_cli_main_clock(monkeypatch):
    class FakeClock:
        def sync(self, samples=6, warmup=1):
            from damai_appium.clock import ClockSyncResult

            return ClockSyncResult(
                source="大麦 MTOP 官方时间接口",
                offset_ms=35.5,
                min_rtt_ms=42.0,
                avg_rtt_ms=48.0,
                uncertainty_ms=21.0,
                samples_count=samples,
                recommended_lead_ms=76,
                synced_at_mono=1.0,
                server_ms_at_anchor=1796055000000.0,
            )

    monkeypatch.setattr(cli, "ServerClock", FakeClock)
    assert cli.main_clock(["--samples", "4"]) == 0


# ---------------------------------------------------------------------------
# 7. 在线选座接管、回流票监控与 Ctrl+C 优雅退出测试
# ---------------------------------------------------------------------------


def test_detect_seat_select_page_and_handoff():
    # 详情页的“选座购买”按钮不得误判为选座页面
    detail_seat_btn_xml = """
    <hierarchy rotation="0">
      <node index="0" text="选座购买" resource-id="cn.damai:id/trade_project_detail_purchase_status_bar_container_fl"
            class="android.widget.FrameLayout" clickable="true" selected="false" checked="false" enabled="true"
            bounds="[100,2100][980,2240]" />
    </hierarchy>
    """
    assert detect_page_state(parse_hierarchy_xml(detail_seat_btn_xml)) == PageState.DETAIL_PAGE

    seat_map_xml = """
    <hierarchy rotation="0">
      <node index="0" text="请先选座（舞台方向在上方）" resource-id="cn.damai:id/seat_view"
            class="android.view.View" clickable="false" selected="false" checked="false" enabled="true"
            bounds="[0,200][1200,1800]" />
      <node index="1" text="确认选座" resource-id="" class="android.widget.Button"
            clickable="true" selected="false" checked="false" enabled="true"
            bounds="[600,2100][1020,2240]" />
    </hierarchy>
    """
    assert detect_page_state(parse_hierarchy_xml(seat_map_xml)) == PageState.SEAT_SELECT_PAGE

    handoff_reasons: list[str] = []
    cfg = TicketConfig(
        city="深圳",
        date="2026-12-31",
        price="看台680元",
        users=["Attendee1"],
        humanize_tap=False,
        sound_alert=False,
    )
    fake_driver = FakeU2Driver(
        [
            detail_seat_btn_xml,  # 前台检测
            detail_seat_btn_xml,  # 点“选座购买”
            seat_map_xml,         # 进入选座界面 -> 触发人工选座报警接管
            ORDER_CONFIRM_XML,    # 用户选座确认后自动接管进入确认订单页
            ORDER_CONFIRM_XML,    # _step_select_date_and_price 跳过
            ORDER_CONFIRM_XML,    # _step_select_users_and_commit 进入并勾选Attendee1
            ORDER_CONFIRM_XML,    # 查找提交订单
            PAYMENT_XML,          # 进入付款收银台
        ]
    )
    bot = DamaiU2Bot(
        cfg,
        driver=fake_driver,
        pause_handler=lambda reason: handoff_reasons.append(reason),
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    result = bot.run()

    assert result.status == RunStatus.REACHED_PAYMENT
    assert result.metrics.get("seat_manual_handoff") is True
    assert len(handoff_reasons) == 1
    assert "选座" in handoff_reasons[0]


def test_watch_mode_refreshes_until_ticket_restocks():
    sold_out_sku_xml = """
    <hierarchy rotation="0">
      <node index="0" text="" resource-id="cn.damai:id/title_back_btn" class="android.widget.TextView"
            clickable="true" selected="false" checked="false" enabled="true" bounds="[74,135][158,289]" />
      <node index="1" text="" resource-id="cn.damai:id/project_detail_perform_flowlayout" class="android.widget.LinearLayout"
            clickable="false" selected="false" checked="false" enabled="true" bounds="[74,773][1142,973]">
        <node index="0" text="2026-12-31 周四" resource-id="cn.damai:id/item_text" class="android.widget.TextView"
              clickable="true" selected="true" checked="false" enabled="true" bounds="[74,773][776,941]" />
      </node>
      <node index="2" text="" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" class="android.view.ViewGroup"
            clickable="false" selected="false" checked="false" enabled="true" bounds="[74,1141][972,1941]">
        <node index="0" text="看台680元 缺货登记" resource-id="cn.damai:id/item_text" class="android.widget.TextView"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,1141][596,1341]" />
      </node>
    </hierarchy>
    """
    cfg = TicketConfig(
        city="深圳",
        date="2026-12-31",
        price="看台680元",
        users=["Attendee1"],
        watch_mode=True,
        watch_interval_sec=1.0,
        watch_max_minutes=10.0,
        humanize_tap=False,
        sound_alert=False,
        step_timeout=0.5,
    )
    fake_driver = FakeU2Driver(
        [
            # 第 1 轮：详情页 -> 选票页（缺货登记）-> 点返回按钮 -> 退页复核
            DETAIL_PAGE_XML,
            DETAIL_PAGE_XML,
            DETAIL_PAGE_XML,
            sold_out_sku_xml,
            DETAIL_PAGE_XML,
            # 第 2 轮：详情页 -> 选票页（仍然缺货登记）-> 点返回按钮 -> 退页复核
            DETAIL_PAGE_XML,
            DETAIL_PAGE_XML,
            DETAIL_PAGE_XML,
            sold_out_sku_xml,
            DETAIL_PAGE_XML,
            # 第 3 轮：回流放票！命中看台680元 -> 确认订单 -> 勾选Attendee1 -> 付款页
            DETAIL_PAGE_XML,
            DETAIL_PAGE_XML,
            DETAIL_PAGE_XML,
            SKU_PAGE_XML,
            SKU_PAGE_XML,
            ORDER_CONFIRM_XML,
            ORDER_CONFIRM_XML,
            PAYMENT_XML,
        ]
    )
    now = [1000.0]
    bot = DamaiU2Bot(
        cfg,
        driver=fake_driver,
        sleep_fn=lambda sec: now.__setitem__(0, now[0] + sec),
        time_fn=lambda: now[0],
        debug_dump_path=None,
    )
    result = bot.run()

    assert result.status == RunStatus.REACHED_PAYMENT
    assert result.metrics["watch_rounds"] == 3
    # 必须点击过返回按钮 title_back_btn (116, 212) 退回详情页刷新库存
    assert (116, 212) in fake_driver.clicks


def test_watch_mode_exits_cleanly_on_max_minutes_timeout():
    sold_out_all_xml = """
    <hierarchy rotation="0">
      <node index="0" text="" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" class="android.view.ViewGroup"
            clickable="false" selected="false" checked="false" enabled="true" bounds="[74,1141][972,1941]">
        <node index="0" text="看台680元 缺货登记" resource-id="cn.damai:id/item_text" class="android.widget.TextView"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,1141][596,1341]" />
      </node>
    </hierarchy>
    """
    cfg = TicketConfig(
        city="",
        date="",
        price="看台680元",
        users=["Attendee1"],
        watch_mode=True,
        watch_interval_sec=0.5,
        watch_max_minutes=0.01,  # 0.6s 超时
        humanize_tap=False,
        sound_alert=False,
    )
    now = [100.0]

    def adv_sleep(sec: float) -> None:
        now[0] += max(sec, 0.4)

    fake_driver = FakeU2Driver([sold_out_all_xml])
    bot = DamaiU2Bot(
        cfg,
        driver=fake_driver,
        sleep_fn=adv_sleep,
        time_fn=lambda: now[0],
        debug_dump_path=None,
    )
    result = bot.run()

    assert result.status == RunStatus.SOLD_OUT
    assert "最长监控时长" in result.message


def test_cli_watch_flags_and_keyboard_interrupt(monkeypatch):
    captured: dict[str, object] = {}

    class FakeBot:
        def __init__(self, cfg):
            captured["cfg"] = cfg

        def run(self):
            raise KeyboardInterrupt()

    monkeypatch.setattr(cli, "DamaiU2Bot", FakeBot)
    code = cli.main_buy(["--watch", "--watch-interval", "1.5", "--watch-minutes", "12"])
    assert code == 130
    cfg = captured["cfg"]
    assert isinstance(cfg, TicketConfig)
    assert cfg.watch_mode is True
    assert cfg.watch_interval_sec == 1.5
    assert cfg.watch_max_minutes == 12.0


def test_detect_pending_payment_order_detail_as_payment_page():
    pending_pay_xml = """
    <hierarchy rotation="0">
      <node index="0" text="订单详情" resource-id="" class="android.widget.TextView"
            clickable="false" selected="false" checked="false" enabled="true" bounds="[100,120][400,200]" />
      <node index="1" text="待付款 ¥680.0&#10;请尽快完成支付，还剩14分41秒" resource-id="" class="android.widget.TextView"
            clickable="false" selected="false" checked="false" enabled="true" bounds="[100,240][900,360]" />
      <node index="2" text="电子票" resource-id="" class="android.widget.TextView"
            clickable="false" selected="false" checked="false" enabled="true" bounds="[100,700][300,760]" />
      <node index="3" text="身份证" resource-id="" class="android.widget.TextView"
            clickable="false" selected="false" checked="false" enabled="true" bounds="[100,1200][300,1260]" />
      <node index="4" text="立即付款" resource-id="" class="android.widget.Button"
            clickable="true" selected="false" checked="false" enabled="true" bounds="[600,2100][1020,2240]" />
    </hierarchy>
    """
    assert detect_page_state(parse_hierarchy_xml(pending_pay_xml)) == PageState.PAYMENT_PAGE


# ---------------------------------------------------------------------------
# 8. USB 自动消歧、过期定时跳过、城市标题防误点与 CLI 全参数覆盖测试
# ---------------------------------------------------------------------------


def test_pick_device_serial_prefers_single_usb_over_wireless(monkeypatch):
    monkeypatch.setattr(
        device,
        "list_devices",
        lambda: [
            device.DeviceInfo(serial="3B162R00ER500000", state="device", model="PLZ110", android_version="17"),
            device.DeviceInfo(
                serial="adb-3B162R00ER500000-QwvKn9._adb-tls-connect._tcp",
                state="device",
                model="PLZ110",
                android_version="17",
            ),
        ],
    )
    assert device.pick_device_serial(None) == "3B162R00ER500000"


def test_city_selection_ignores_show_title_and_venue_desc():
    title_only_xml = """
    <hierarchy rotation="0">
      <node index="0" text="深圳·测试演唱会" resource-id="cn.damai:id/tv_title"
            class="android.widget.TextView" clickable="true" selected="false" checked="false" enabled="true"
            bounds="[74,335][1181,481]" />
      <node index="1" text="深圳市 | 深圳市体育中心" resource-id="cn.damai:id/tv_desc"
            class="android.widget.TextView" clickable="true" selected="false" checked="false" enabled="true"
            bounds="[74,502][650,551]" />
      <node index="2" text="立即购买" resource-id="cn.damai:id/trade_project_detail_purchase_status_bar_container_fl"
            class="android.widget.FrameLayout" clickable="true" selected="false" checked="false" enabled="true"
            bounds="[100,2100][980,2240]" />
    </hierarchy>
    """
    cfg = TicketConfig(
        city="深圳",
        date="2026-12-31",
        price="看台680元",
        users=["Attendee1"],
        dry_run=True,
        humanize_tap=False,
        sound_alert=False,
    )
    fake_driver = FakeU2Driver(
        [
            title_only_xml,
            title_only_xml,
            SKU_PAGE_XML,
            SKU_PAGE_XML,
            SKU_PAGE_XML,
            ORDER_CONFIRM_XML,
        ]
    )
    bot = DamaiU2Bot(cfg, driver=fake_driver, sleep_fn=lambda _: None, debug_dump_path=None)
    result = bot.run()

    assert result.status == RunStatus.DRY_RUN_DONE
    # 严禁误点演出标题(627, 408)或场馆地址(362, 526)
    assert (627, 408) not in fake_driver.clicks
    assert (362, 526) not in fake_driver.clicks


def test_wait_until_start_time_skips_past_timestamp_without_resync():
    sync_calls = {"n": 0}

    class SpyClock:
        def sync(self, **_kwargs):
            sync_calls["n"] += 1
            raise AssertionError("过期 start_time 不应触发 HTTP 对时")

        def wait_until(self, *_args, **_kwargs):
            raise AssertionError("过期 start_time 不应进入等待")

    cfg = TicketConfig(
        city="深圳",
        date="2026-12-31",
        price="看台680元",
        users=["Attendee1"],
        start_time="2020-01-01 00:00:00",
        sync_server_time=True,
    )
    bot = DamaiU2Bot(
        cfg,
        driver=FakeU2Driver([ORDER_CONFIRM_XML]),
        clock=SpyClock(),
        time_fn=lambda: 1704067200.0,
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    bot.wait_until_start_time()
    assert sync_calls["n"] == 0
    assert bot._start_time_triggered is True


def test_cli_override_buy_target_flags(monkeypatch):
    captured: dict[str, object] = {}

    class FakeBot:
        def __init__(self, cfg):
            captured["cfg"] = cfg

        def run(self):
            return SimpleNamespace(is_terminal_success=True)

    monkeypatch.setattr(cli, "DamaiU2Bot", FakeBot)
    code = cli.main_buy(
        [
            "--city",
            "广州",
            "--date",
            "2027-01-01",
            "--date-index",
            "1",
            "--price",
            "内场1280元",
            "--price-index",
            "4",
            "--users",
            "Alice, Bob",
            "--dry-run",
        ]
    )
    assert code == 0
    cfg = captured["cfg"]
    assert isinstance(cfg, TicketConfig)
    assert cfg.city == "广州"
    assert cfg.date == "2027-01-01"
    assert cfg.date_index == 1
    assert cfg.price == "内场1280元"
    assert cfg.price_index == 4
    assert cfg.users == ["Alice", "Bob"]
    assert cfg.dry_run is True


def test_inspector_run_inspect_and_device_list_mocked(monkeypatch, tmp_path):
    xml_out = tmp_path / "inspect.xml"
    monkeypatch.setattr(inspector, "connect_u2", lambda serial=None: FakeU2Driver([SKU_PAGE_XML]))
    assert inspector.run_inspect(serial="DEV1", output_xml=xml_out) == 0
    assert xml_out.exists()
    assert "cn.damai:id/project_detail_perform_price_flowlayout" in xml_out.read_text(encoding="utf-8")

    # 覆盖 device.list_devices 与 is_package_installed
    class FakeDev:
        prop = SimpleNamespace(model="PLZ110", get=lambda _k: "17")

        def shell(self, _cmd):
            return "package:cn.damai"

    class FakeClient:
        def list(self):
            return [SimpleNamespace(serial="USB001", state="device")]

        def device(self, serial):
            return FakeDev()

    monkeypatch.setattr(device.adbutils, "AdbClient", lambda host, port: FakeClient())
    devs = device.list_devices()
    assert len(devs) == 1
    assert devs[0].model == "PLZ110"
    assert device.is_package_installed("USB001", "cn.damai") is True


def test_device_adb_resolution_and_serial_error_branches(monkeypatch):
    monkeypatch.setattr(device.shutil, "which", lambda _name: None)
    monkeypatch.setattr(device.adbutils, "adb_path", lambda: "C:\\bundled\\adb.exe")
    assert device.resolve_adb_path() == "C:\\bundled\\adb.exe"

    monkeypatch.setattr(
        device,
        "list_devices",
        lambda: [
            device.DeviceInfo(serial="USB1", state="offline"),
            device.DeviceInfo(serial="USB2", state="unauthorized"),
        ],
    )
    with pytest.raises(RuntimeError, match="未就绪"):
        device.pick_device_serial("USB1")
    with pytest.raises(RuntimeError, match="未找到指定设备"):
        device.pick_device_serial("NOPE")
    with pytest.raises(RuntimeError, match="均未授权"):
        device.pick_device_serial(None)

    monkeypatch.setattr(
        device,
        "list_devices",
        lambda: [
            device.DeviceInfo(serial="USB1", state="device", model="A"),
            device.DeviceInfo(serial="USB2", state="device", model="B"),
        ],
    )
    assert device.pick_device_serial("USB2") == "USB2"
    with pytest.raises(RuntimeError, match="多台在线设备"):
        device.pick_device_serial(None)


def test_bot_scheduled_prelock_and_home_navigation():
    home_xml = """
    <hierarchy rotation="0">
      <node index="0" text="搜索" resource-id="cn.damai:id/homepage_header_search_btn"
            class="android.widget.TextView" clickable="true" selected="false" checked="false" enabled="true"
            bounds="[100,120][500,200]" />
    </hierarchy>
    """
    suggest_xml = """
    <hierarchy rotation="0">
      <node index="0" text="周深" resource-id="cn.damai:id/ll_search_item"
            class="android.widget.LinearLayout" clickable="true" selected="false" checked="false" enabled="true"
            bounds="[50,300][900,450]" />
    </hierarchy>
    """

    class ScheduledDriver(FakeU2Driver):
        def __init__(self, seq):
            super().__init__(seq)
            self.sent_keys = []

        def send_keys(self, text, clear=False):
            self.sent_keys.append((text, clear))

    now = [datetime(2026, 12, 1, 11, 59, 58).timestamp()]

    class SpyClock:
        def sync(self, **_kwargs):
            from damai_appium.clock import ClockSyncResult

            return ClockSyncResult(
                source="大麦 MTOP 官方时间接口",
                offset_ms=10.0,
                min_rtt_ms=40.0,
                avg_rtt_ms=45.0,
                uncertainty_ms=20.0,
                samples_count=6,
                recommended_lead_ms=75,
                synced_at_mono=0.0,
                server_ms_at_anchor=now[0] * 1000.0,
            )

        def wait_until(self, _dt, lead_time_ms=80, on_tick=None):
            if on_tick:
                on_tick(1.5)
            now[0] += 2.0
            return 0.5

    cfg = TicketConfig(
        keyword="周深",
        city="深圳",
        date="2026-12-31",
        price="看台680元",
        users=["Attendee1"],
        auto_navigate_from_home=True,
        start_time="2026-12-01 12:00:00",
        sync_server_time=True,
        if_commit_order=False,
        humanize_tap=False,
        sound_alert=False,
    )
    drv = ScheduledDriver(
        [
            DETAIL_PAGE_XML,  # 前台检测
            DETAIL_PAGE_XML,  # _prelock_hot_buy_button 锁定按钮坐标
            home_xml,         # _maybe_navigate_from_home 首页搜索
            suggest_xml,      # 点击搜索结果进入详情
            SKU_PAGE_XML,     # 零点瞬击后短轮询直接切入 SKU 页
            SKU_PAGE_XML,     # _step_select_date_and_price
            SKU_PAGE_XML,
            SKU_PAGE_XML,
            ORDER_CONFIRM_XML,
        ]
    )
    bot = DamaiU2Bot(
        cfg,
        driver=drv,
        clock=SpyClock(),
        time_fn=lambda: now[0],
        sleep_fn=lambda sec: now.__setitem__(0, now[0] + sec),
        debug_dump_path=None,
    )
    res = bot.run()
    assert res.status == RunStatus.STOPPED_BEFORE_COMMIT
    assert ("周深", True) in drv.sent_keys
    assert res.metrics.get("clock_offset_ms") == 10.0


def test_alerts_and_cli_error_branches(monkeypatch):
    import sys
    from damai_appium import alert

    beeps = []
    monkeypatch.setitem(sys.modules, "winsound", SimpleNamespace(Beep=lambda f, d: beeps.append((f, d))))
    monkeypatch.setattr(alert.platform, "system", lambda: "Windows")
    alert.play_payment_alert(True)
    alert.play_captcha_alert(True)
    alert.play_seat_alert(True)
    alert.play_payment_alert(False)

    monkeypatch.setattr(cli, "run_env_check", lambda config_path=None: 0)
    assert cli.main_check([]) == 0
    monkeypatch.setattr(cli, "run_inspect", lambda serial=None, output_xml=None: (_ for _ in ()).throw(RuntimeError("boom")))
    assert cli.main_inspect([]) == 1
    monkeypatch.setattr(cli, "DamaiU2Bot", lambda _cfg: SimpleNamespace(run=lambda: SimpleNamespace(is_terminal_success=True)))
    assert cli.main_buy(["--start-time", "2026-12-01 12:00:00", "--lead-ms", "80", "--no-sync", "--no-sound"]) == 0
    assert cli.main_buy(["--config", "not_exists_cfg.jsonc"]) == 1


def test_clock_http_date_fallback_and_bot_login_pause():
    class DateHeaderSession:
        def get(self, url, timeout=2.5):
            if "www.damai.cn" not in url:
                raise ConnectionError("mtop down")
            return SimpleNamespace(
                status_code=200,
                headers={"Date": "Mon, 30 Nov 2026 16:00:00 GMT"},
            )

    clk = ServerClock(
        session=DateHeaderSession(),
        time_fn=lambda: 1796054400.0,
        mono_fn=lambda: 10.0,
        sleep_fn=lambda _: None,
    )
    res = clk.sync(samples=2, warmup=0)
    assert "HTTP Date" in res.source

    pauses = []
    cfg = TicketConfig(
        city="深圳",
        date="2026-12-31",
        price="看台680元",
        users=["Attendee1"],
        dry_run=True,
        humanize_tap=False,
        sound_alert=False,
    )
    drv = FakeU2Driver([LOGIN_XML, LOGIN_XML, ORDER_CONFIRM_XML])
    bot = DamaiU2Bot(
        cfg,
        driver=drv,
        pause_handler=lambda msg: pauses.append(msg),
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    res_bot = bot.run()
    assert res_bot.status == RunStatus.DRY_RUN_DONE
    assert len(pauses) == 1
    assert "登录" in pauses[0]


# ---------------------------------------------------------------------------
# 9. 表演者/演出名称（--artist / keyword）防买错保护与首页搜演测试
# ---------------------------------------------------------------------------


def test_bot_wrong_artist_guard_aborts_before_buying():
    cfg = TicketConfig(
        keyword="周杰伦",
        city="深圳",
        date="2026-12-31",
        price="看台680元",
        users=["Attendee1"],
        max_retries=1,
        humanize_tap=False,
        sound_alert=False,
    )
    drv = ProbingFakeDriver({(785, 1441): "680"})
    bot = DamaiU2Bot(cfg, driver=drv, sleep_fn=lambda _: None, debug_dump_path=None)
    res = bot.run()

    assert res.status == RunStatus.FAILED
    assert "防买错演出保护" in res.message
    assert (785, 1441) not in drv.clicks
    assert (949, 2479) not in drv.clicks


def test_bot_matching_artist_passes_guard():
    cfg = TicketConfig(
        keyword="测试演唱会",
        city="深圳",
        date="2026-12-31",
        price="看台680元",
        users=["Attendee1"],
        dry_run=True,
        humanize_tap=False,
        sound_alert=False,
    )
    pdrv = ProbingFakeDriver({(785, 1441): "680"})
    bot = DamaiU2Bot(cfg, driver=pdrv, sleep_fn=lambda _: None, debug_dump_path=None)
    res = bot.run()

    assert res.status == RunStatus.DRY_RUN_DONE
    assert (785, 1441) in pdrv.clicks


def test_cli_artist_and_auto_search_flags(monkeypatch):
    captured: dict[str, object] = {}

    class FakeBot:
        def __init__(self, cfg):
            captured["cfg"] = cfg

        def run(self):
            return SimpleNamespace(is_terminal_success=True)

    monkeypatch.setattr(cli, "DamaiU2Bot", FakeBot)
    assert cli.main_buy(["--artist", "周杰伦", "--auto-search", "--dry-run"]) == 0
    cfg = captured["cfg"]
    assert isinstance(cfg, TicketConfig)
    assert cfg.keyword == "周杰伦"
    assert cfg.auto_navigate_from_home is True

    # 验证 config.from_dict 支持 artist 别名
    cfg_alias = TicketConfig.from_dict({"artist": "林俊杰", "price": "680", "users": ["Attendee1"]})
    assert cfg_alias.keyword == "林俊杰"


def test_home_navigation_switches_from_mine_and_prefers_city_match():
    mine_tab_xml = """
    <hierarchy rotation="0">
      <node index="0" text="" resource-id="cn.damai:id/id_pioneer_home_tab_container"
            class="android.widget.FrameLayout" clickable="false" selected="false" checked="false" enabled="true"
            bounds="[0,2388][1216,2584]">
        <node index="0" text="首页" resource-id="cn.damai:id/pioneer_home_tab_container_1"
              class="android.view.ViewGroup" clickable="true" selected="false" checked="false" enabled="true"
              bounds="[0,2388][242,2584]" />
      </node>
    </hierarchy>
    """
    home_search_xml = """
    <hierarchy rotation="0">
      <node index="0" text="搜索" resource-id="cn.damai:id/homepage_header_search_btn"
            class="android.widget.TextView" clickable="true" selected="false" checked="false" enabled="true"
            bounds="[100,120][500,200]" />
    </hierarchy>
    """
    search_results_xml = """
    <hierarchy rotation="0">
      <node index="0" text="周杰伦 嘉年华世界巡回演唱会 上海站" resource-id="cn.damai:id/ll_search_item"
            class="android.widget.LinearLayout" clickable="true" selected="false" checked="false" enabled="true"
            bounds="[50,300][900,450]" />
      <node index="1" text="周杰伦 嘉年华世界巡回演唱会 深圳站" resource-id="cn.damai:id/ll_search_item"
            class="android.widget.LinearLayout" clickable="true" selected="false" checked="false" enabled="true"
            bounds="[50,500][900,650]" />
    </hierarchy>
    """

    class HomeSearchDriver(FakeU2Driver):
        def __init__(self, seq):
            super().__init__(seq)
            self.sent_keys = []

        def send_keys(self, text, clear=False):
            self.sent_keys.append((text, clear))

    cfg = TicketConfig(
        keyword="周杰伦",
        city="深圳",
        date="2026-12-31",
        price="看台680元",
        users=["Attendee1"],
        auto_navigate_from_home=True,
        dry_run=True,
        humanize_tap=False,
        sound_alert=False,
    )
    drv = HomeSearchDriver(
        [
            mine_tab_xml,       # 前台检测
            mine_tab_xml,       # _maybe_navigate_from_home 在“我的”页 -> 点“首页”Tab
            home_search_xml,    # 切回首页找到搜索按钮
            search_results_xml, # 搜索结果同时包含上海站和深圳站
            ORDER_CONFIRM_XML,  # 进入目标页直达确认订单
            ORDER_CONFIRM_XML,
            ORDER_CONFIRM_XML,
            ORDER_CONFIRM_XML,
        ]
    )
    bot = DamaiU2Bot(cfg, driver=drv, sleep_fn=lambda _: None, debug_dump_path=None)
    res = bot.run()

    assert res.status == RunStatus.DRY_RUN_DONE
    assert ("周杰伦", True) in drv.sent_keys
    # 必须点击深圳站(475, 575)，而非上海站(475, 375)
    assert (475, 575) in drv.clicks
    assert (475, 375) not in drv.clicks


# ---------------------------------------------------------------------------
# 10. 系统状态栏防误判与离线局部 OCR（多场次日期 + 同价分区票档）测试
# ---------------------------------------------------------------------------


def test_systemui_notifications_do_not_hijack_page_state():
    sku_with_alipay_notif_xml = """
    <hierarchy rotation="0">
      <node index="0" text="" resource-id="" class="android.widget.FrameLayout" package="com.android.systemui"
            clickable="false" selected="false" checked="false" enabled="true" bounds="[0,0][1216,135]">
        <node index="0" text="支付宝支付成功通知" content-desc="支付宝通知：" resource-id=""
              class="android.widget.TextView" package="com.android.systemui"
              clickable="false" selected="false" checked="false" enabled="true" bounds="[200,30][500,100]" />
      </node>
      <node index="1" text="" resource-id="cn.damai:id/project_detail_perform_flowlayout"
            class="android.widget.LinearLayout" package="cn.damai"
            clickable="false" selected="false" checked="false" enabled="true" bounds="[74,773][1142,973]">
        <node index="0" text="" resource-id="" class="android.view.ViewGroup" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,773][1142,973]" />
      </node>
    </hierarchy>
    """
    nodes = parse_hierarchy_xml(sku_with_alipay_notif_xml)
    assert detect_page_state(nodes) == PageState.SKU_SELECT_PAGE


def test_ocr_recognizes_multi_date_and_distinguishes_infield_vs_stand_price():
    from PIL import Image
    from damai_appium import vision

    multi_date_hidden_xml = """
    <hierarchy rotation="0">
      <node index="0" text="深圳·2026-2027周传雄巡回演唱会-深圳站" resource-id="cn.damai:id/tv_title"
            class="android.widget.TextView" package="cn.damai" clickable="false" selected="false" checked="false"
            enabled="true" bounds="[74,335][1181,481]" />
      <node index="1" text="" resource-id="cn.damai:id/project_detail_perform_flowlayout"
            class="android.widget.LinearLayout" package="cn.damai" clickable="false" selected="false" checked="false"
            enabled="true" bounds="[74,773][1142,1173]">
        <node index="0" text="" resource-id="" class="android.view.ViewGroup" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,773][1142,973]" />
        <node index="1" text="" resource-id="" class="android.view.ViewGroup" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,973][1142,1173]" />
      </node>
    </hierarchy>
    """
    multi_date_with_prices_xml = """
    <hierarchy rotation="0">
      <node index="0" text="深圳·2026-2027周传雄巡回演唱会-深圳站" resource-id="cn.damai:id/tv_title"
            class="android.widget.TextView" package="cn.damai" clickable="false" selected="false" checked="false"
            enabled="true" bounds="[74,335][1181,481]" />
      <node index="1" text="" resource-id="cn.damai:id/project_detail_perform_flowlayout"
            class="android.widget.LinearLayout" package="cn.damai" clickable="false" selected="false" checked="false"
            enabled="true" bounds="[74,773][1142,1173]">
        <node index="0" text="" resource-id="" class="android.view.ViewGroup" package="cn.damai"
              clickable="true" selected="true" checked="false" enabled="true" bounds="[74,773][1142,973]" />
        <node index="1" text="" resource-id="" class="android.view.ViewGroup" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,973][1142,1173]" />
      </node>
      <node index="2" text="" resource-id="cn.damai:id/project_detail_perform_price_flowlayout"
            class="android.view.ViewGroup" package="cn.damai" clickable="false" selected="false" checked="false"
            enabled="true" bounds="[74,1240][1000,1640]">
        <node index="0" text="" resource-id="" class="android.widget.FrameLayout" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,1240][500,1440]" />
        <node index="1" text="" resource-id="" class="android.widget.FrameLayout" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[520,1240][960,1440]" />
      </node>
      <node index="3" text="980" resource-id="cn.damai:id/tv_price" class="android.widget.TextView"
            package="cn.damai" clickable="false" selected="false" checked="false" enabled="true"
            bounds="[100,2438][180,2522]" />
      <node index="4" text="" resource-id="cn.damai:id/btn_buy_view" class="android.widget.LinearLayout"
            package="cn.damai" clickable="false" selected="false" checked="false" enabled="true"
            bounds="[756,2402][1142,2556]" />
    </hierarchy>
    """

    class FakeOcrEngine:
        def __call__(self, arr):
            h, w = arr.shape[:2]
            # 场次区联合框高 ~408 (y: 769..1177)；票档区联合框高 ~208 (y: 1236..1444)
            if h > 300:
                return (
                    [
                        [[[100, 80], [500, 80], [500, 120], [100, 120]], "2026-12-31 周四 21:00", 0.99],
                        [[[100, 280], [500, 280], [500, 320], [100, 320]], "2027-01-01 周五 19:30", 0.99],
                    ],
                    None,
                )
            return (
                [
                    [[[50, 80], [300, 80], [300, 120], [50, 120]], "看台980元", 0.99],
                    [[[500, 80], [800, 80], [800, 120], [500, 120]], "内场980元", 0.99],
                ],
                None,
            )

    class OcrDriver(FakeU2Driver):
        def __init__(self):
            super().__init__([multi_date_hidden_xml])
            self.step = 0

        def screenshot(self):
            return Image.new("RGB", (1216, 2640), color=(255, 255, 255))

        def dump_hierarchy(self) -> str:
            if (949, 2479) in self.clicks:
                return ORDER_CONFIRM_XML
            if (608, 873) in self.clicks:
                return multi_date_with_prices_xml
            return multi_date_hidden_xml

    cfg = TicketConfig(
        keyword="周传雄",
        city="深圳",
        date="2026-12-31",
        price="内场980元",
        users=["Attendee1"],
        dry_run=True,
        humanize_tap=False,
        sound_alert=False,
    )
    drv = OcrDriver()
    bot = DamaiU2Bot(cfg, driver=drv, sleep_fn=lambda _: None, debug_dump_path=None, ocr_engine=FakeOcrEngine())
    res = bot.run()

    assert res.status == RunStatus.DRY_RUN_DONE
    assert res.metrics["resolved_date_index"] == 0
    assert res.metrics["resolved_price_index"] == 1
    # 必须点击“2026-12-31”(608, 873) 与“内场980元”(740, 1340)，绝不误点“看台980元”(287, 1340)
    assert (608, 873) in drv.clicks
    assert (740, 1340) in drv.clicks
    assert (287, 1340) not in drv.clicks


def test_vision_ocr_fallback_when_engine_unavailable(monkeypatch):
    from damai_appium import vision

    monkeypatch.setattr(vision, "_OCR_ENGINE", None)
    monkeypatch.setattr(vision, "_OCR_INIT_FAILED", True)
    assert vision.get_ocr_engine() is None
    nodes = get_container_clickable_items(parse_hierarchy_xml(SKU_PAGE_XML), DEFAULT_PRICE_CONTAINER_ID)
    assert vision.ocr_recognize_nodes(FakeU2Driver([SKU_PAGE_XML]), nodes) == {}


# ---------------------------------------------------------------------------
# 11. 性能优化与防风控拟人节拍测试（rec-only / 截图复用 / 预热 / 同帧提交）
# ---------------------------------------------------------------------------


def test_vision_fast_cell_rec_and_low_conf_fallback_and_warmup(monkeypatch):
    from PIL import Image
    from damai_appium import vision

    class FakeRapidOcr:
        text_rec = object()

        def __init__(self):
            self.calls = []

        def __call__(self, arr, use_det=True, use_cls=False, use_rec=True):
            self.calls.append((use_det, use_cls, use_rec, arr.shape))
            # 哑图预热：shape=(64, 64, 3) 且 use_det=True
            if use_det and arr.shape[:2] == (64, 64):
                return [], [0.0]
            if not use_det and use_rec:
                # index=0 给出高置信度，index=1 给出低置信度触发 det+rec 回退
                if len(self.calls) == 2:
                    return [["看台980元", 0.95]], [0.02]
                return [["内", 0.40]], [0.02]
            # det+rec 兜底：返回未命中的第二格中心坐标（位于 [520,1240][960,1440] 裁剪框内）
            return (
                [[[[100, 60], [300, 60], [300, 120], [100, 120]], "内场980元", 0.96]],
                [0.05],
            )

    xml = """
    <hierarchy rotation="0">
      <node index="0" text="" resource-id="cn.damai:id/project_detail_perform_price_flowlayout"
            class="android.view.ViewGroup" package="cn.damai" clickable="false" selected="false" checked="false"
            enabled="true" bounds="[74,1240][960,1440]">
        <node index="0" text="" resource-id="" class="android.widget.FrameLayout" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,1240][500,1440]" />
        <node index="1" text="" resource-id="" class="android.widget.FrameLayout" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[520,1240][960,1440]" />
      </node>
    </hierarchy>
    """
    nodes = get_container_clickable_items(parse_hierarchy_xml(xml), DEFAULT_PRICE_CONTAINER_ID)
    engine = FakeRapidOcr()

    monkeypatch.setattr(vision, "_OCR_ENGINE", engine)
    monkeypatch.setattr(vision, "_OCR_INIT_FAILED", False)
    monkeypatch.setattr(vision, "_OCR_WARMED_UP", False)
    assert vision.warmup_ocr_engine() is True
    assert engine.calls[0][:3] == (True, False, True)

    shot_calls = {"n": 0}

    class SpyShotDriver(FakeU2Driver):
        def screenshot(self):
            shot_calls["n"] += 1
            return Image.new("RGB", (1216, 2640), color=(255, 255, 255))

    drv = SpyShotDriver([xml])
    img = vision.capture_screenshot(drv)
    assert img is not None and shot_calls["n"] == 1

    # 传入复用截图不应再次触发 drv.screenshot()
    res = vision.ocr_recognize_nodes(drv, nodes, engine=engine, screenshot_img=img, fast_rec_first=True)
    assert shot_calls["n"] == 1
    assert res == {0: "看台980元", 1: "内场980元"}
    assert any(c[:3] == (False, False, True) for c in engine.calls)
    assert any(c[:3] == (True, False, True) for c in engine.calls)


def test_bot_adaptive_tap_pacing_and_cached_initial_xml():
    cfg = TicketConfig(
        city="深圳",
        date="2026-12-31",
        price="看台680元",
        users=["Attendee1"],
        min_tap_interval_ms=60,
        humanize_tap=False,
        sound_alert=False,
        if_commit_order=True,
    )
    slept: list[float] = []
    mono_now = [100.0]

    def fake_sleep(sec: float) -> None:
        slept.append(sec)
        mono_now[0] += sec

    # 首帧已停在确认订单页：ensure_damai_foreground 抓 1 次、同帧定位勾选与提交按钮无需再抓第 2 次确认页
    class CountingDriver(FakeU2Driver):
        def __init__(self):
            super().__init__([ORDER_CONFIRM_XML, PAYMENT_XML])
            self.dump_count = 0

        def dump_hierarchy(self) -> str:
            self.dump_count += 1
            return super().dump_hierarchy()

    drv = CountingDriver()
    bot = DamaiU2Bot(
        cfg,
        driver=drv,
        sleep_fn=fake_sleep,
        mono_fn=lambda: mono_now[0],
        debug_dump_path=None,
    )
    # 模拟点击间隔刚过去 15ms 时自动补齐至 60ms；已超过 60ms 时不额外 sleep
    bot._last_tap_mono = 99.985
    bot._pace_before_tap()
    assert len(slept) == 1 and abs(slept[0] - 0.045) < 1e-6

    slept.clear()
    bot._last_tap_mono = 99.900
    bot._pace_before_tap()
    assert slept == []

    # 测试全流程首帧复用 + 确认页同帧提交 + 自适应节拍
    res = bot.run()
    assert res.status == RunStatus.REACHED_PAYMENT
    # 关键：前台检测(1) + 轮询等待进入付款页(1)，首帧进入后续阶段与勾选->提交均未额外抓树
    assert drv.dump_count <= 4


def test_bot_reuses_screenshot_and_falls_back_from_fast_rec():
    from PIL import Image

    sku_same_price_xml = """
    <hierarchy rotation="0">
      <node index="0" text="深圳·周传雄演唱会" resource-id="cn.damai:id/tv_title"
            class="android.widget.TextView" package="cn.damai" clickable="false" selected="false" checked="false"
            enabled="true" bounds="[74,335][1181,481]" />
      <node index="1" text="" resource-id="cn.damai:id/project_detail_perform_flowlayout"
            class="android.widget.LinearLayout" package="cn.damai" clickable="false" selected="false" checked="false"
            enabled="true" bounds="[74,773][1142,1173]">
        <node index="0" text="" resource-id="" class="android.view.ViewGroup" package="cn.damai"
              clickable="true" selected="true" checked="false" enabled="true" bounds="[74,773][1142,973]" />
        <node index="1" text="" resource-id="" class="android.view.ViewGroup" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,973][1142,1173]" />
      </node>
      <node index="2" text="" resource-id="cn.damai:id/project_detail_perform_price_flowlayout"
            class="android.view.ViewGroup" package="cn.damai" clickable="false" selected="false" checked="false"
            enabled="true" bounds="[74,1240][1000,1440]">
        <node index="0" text="" resource-id="" class="android.widget.FrameLayout" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,1240][500,1440]" />
        <node index="1" text="" resource-id="" class="android.widget.FrameLayout" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[520,1240][960,1440]" />
      </node>
      <node index="3" text="980" resource-id="cn.damai:id/tv_price" class="android.widget.TextView"
            package="cn.damai" clickable="false" selected="false" checked="false" enabled="true"
            bounds="[100,2438][180,2522]" />
      <node index="4" text="" resource-id="cn.damai:id/btn_buy_view" class="android.widget.LinearLayout"
            package="cn.damai" clickable="false" selected="false" checked="false" enabled="true"
            bounds="[756,2402][1142,2556]" />
    </hierarchy>
    """

    class FallbackOcrEngine:
        text_rec = object()

        def __call__(self, arr, use_det=True, use_cls=False, use_rec=True):
            # 模拟 rec-only 首轮返回空或误识，迫使回退到 det+rec 识别出准确结果
            if not use_det:
                return [], [0.01]
            if arr.shape[0] > 300:
                return (
                    [
                        [[[100, 80], [500, 80], [500, 120], [100, 120]], "2026-12-31 周四", 0.99],
                        [[[100, 280], [500, 280], [500, 320], [100, 320]], "2027-01-01 周五", 0.99],
                    ],
                    [0.02],
                )
            return (
                [
                    [[[50, 80], [300, 80], [300, 120], [50, 120]], "看台980元", 0.99],
                    [[[500, 80], [800, 80], [800, 120], [500, 120]], "内场980元", 0.99],
                ],
                [0.02],
            )

    class SingleShotSkuDriver(FakeU2Driver):
        def __init__(self):
            super().__init__([sku_same_price_xml, sku_same_price_xml, ORDER_CONFIRM_XML])
            self.shot_count = 0

        def screenshot(self):
            self.shot_count += 1
            return Image.new("RGB", (1216, 2640), color=(255, 255, 255))

        def dump_hierarchy(self) -> str:
            if (949, 2479) in self.clicks:
                return ORDER_CONFIRM_XML
            return sku_same_price_xml

    cfg = TicketConfig(
        keyword="周传雄",
        city="深圳",
        date="2026-12-31",
        price="内场980元",
        users=["Attendee1"],
        dry_run=True,
        humanize_tap=False,
        sound_alert=False,
    )
    drv = SingleShotSkuDriver()
    bot = DamaiU2Bot(cfg, driver=drv, sleep_fn=lambda _: None, debug_dump_path=None, ocr_engine=FallbackOcrEngine())
    res = bot.run()
    assert res.status == RunStatus.DRY_RUN_DONE
    assert res.metrics.get("ocr_ms", -1) >= 0
    # 场次已选中时，场次识别与票档识别共享同一张截屏，整轮仅调用 1 次 screenshot()
    assert drv.shot_count == 1
    assert (740, 1340) in drv.clicks


def test_config_min_tap_interval_validation():
    assert TicketConfig(price="680", users=["Attendee1"]).min_tap_interval_ms == 50
    with pytest.raises(ValueError, match="min_tap_interval_ms"):
        TicketConfig(price="680", users=["Attendee1"], min_tap_interval_ms=-1).validate()
    with pytest.raises(ValueError, match="min_tap_interval_ms"):
        TicketConfig(price="680", users=["Attendee1"], min_tap_interval_ms=1001).validate()


def test_vision_blank_screen_avoids_per_cell_det_explosion_and_no_double_det():
    from PIL import Image
    from damai_appium import vision

    class BlankDetOcr:
        text_rec = object()

        def __init__(self):
            self.det_calls = 0

        def __call__(self, arr, use_det=True, use_cls=False, use_rec=True):
            if use_det:
                self.det_calls += 1
            return [], [0.01]

    xml = """
    <hierarchy rotation="0">
      <node index="0" text="" resource-id="cn.damai:id/project_detail_perform_price_flowlayout"
            class="android.view.ViewGroup" package="cn.damai" clickable="false" selected="false" checked="false"
            enabled="true" bounds="[74,1240][960,1640]">
        <node index="0" text="" resource-id="" class="android.widget.FrameLayout" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,1240][500,1440]" />
        <node index="1" text="" resource-id="" class="android.widget.FrameLayout" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[520,1240][960,1440]" />
        <node index="2" text="" resource-id="" class="android.widget.FrameLayout" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,1450][500,1640]" />
        <node index="3" text="" resource-id="" class="android.widget.FrameLayout" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[520,1450][960,1640]" />
      </node>
    </hierarchy>
    """
    nodes = parse_hierarchy_xml(xml)
    price_nodes = get_container_clickable_items(nodes, DEFAULT_PRICE_CONTAINER_ID)
    engine = BlankDetOcr()
    img = Image.new("RGB", (1216, 2640), color=(255, 255, 255))

    # 1. 空白图场景：整块 det+rec 无命中后，只调用 1 次 det，禁止触发 4 次空白格雪崩
    res_map, used_det = vision.ocr_recognize_nodes_with_meta(
        FakeU2Driver([xml]),
        price_nodes,
        engine=engine,
        screenshot_img=img,
        fast_rec_first=True,
    )
    assert res_map == {}
    assert used_det is True
    assert engine.det_calls == 1

    # 2. _ocr_match_container 检测到 used_det=True 时，绝不二次重跑整套 det+rec
    engine.det_calls = 0
    cfg = TicketConfig(price="内场980元", users=["Attendee1"], humanize_tap=False, sound_alert=False)
    bot = DamaiU2Bot(cfg, driver=FakeU2Driver([xml]), sleep_fn=lambda _: None, debug_dump_path=None, ocr_engine=engine)
    metrics: dict[str, object] = {}
    _, matched_map, matched_node = bot._ocr_match_container(
        nodes=nodes,
        target_nodes=price_nodes,
        container_id=DEFAULT_PRICE_CONTAINER_ID,
        matcher_fn=lambda enriched: find_best_price_node(enriched, target_price="内场980元", price_index=None),
        screenshot_img=img,
        metrics=metrics,
        log_prefix="测试",
        fast_rec_first=True,
    )
    assert matched_map == {}
    assert matched_node is None
    assert engine.det_calls == 1


# ---------------------------------------------------------------------------
# 12. 离线预校准零 OCR、双模式（路线 A 零回读 / 路线 B 盲打极速档）与建连减脂测试
# ---------------------------------------------------------------------------


def test_calibration_store_merge_conflict_sanitization_and_run_calibrate(tmp_path, monkeypatch):
    from damai_appium import calibration

    cal_file = tmp_path / "cal.json"
    p_detail = calibration.CalibrationProfile(
        show_key=calibration.make_show_key("周传雄", "深圳"),
        show_title="深圳·周传雄演唱会",
        city="深圳",
        buy_xy=(540, 2170),
    )
    calibration.save_calibration_profile(p_detail, path=cal_file)

    p_sku = calibration.CalibrationProfile(
        show_key=calibration.make_show_key("周传雄", "深圳"),
        city="深圳",
        date="2026-12-31",
        date_index=0,
        price="内场980元",
        price_index=3,
        date_xy=(608, 873),
        price_xy=(740, 1340),
        confirm_xy=(949, 2479),
    )
    merged = calibration.save_calibration_profile(p_sku, path=cal_file)
    assert merged.buy_xy == (540, 2170)
    assert merged.price_xy == (740, 1340)
    assert merged.confirm_xy == (949, 2479)

    store = calibration.load_calibration_store(cal_file)
    hit = calibration.find_matching_profile(
        store,
        keyword="周传雄",
        city="深圳",
        date="2026-12-31",
        price="内场980元",
    )
    assert hit is not None and hit.price_index == 3 and hit.price_xy == (740, 1340)

    # 换用不同金额票档时，必须自动清洗冲突的 price_index/price_xy，保留有效通用坐标
    diff_price = calibration.find_matching_profile(
        store,
        keyword="周传雄",
        city="深圳",
        date="2026-12-31",
        price="看台680元",
    )
    assert diff_price is not None
    assert diff_price.price_index is None and diff_price.price_xy is None
    assert diff_price.confirm_xy == (949, 2479)

    # 测试 run_calibrate 详情页 & 选票页 & 确认订单页采集（不保存真实姓名）
    cal_out = tmp_path / "run_cal.json"
    monkeypatch.setattr(calibration, "load_config", lambda _p=None: TicketConfig(keyword="周传雄", city="深圳", date="2026-12-31", price="看台680元", users=["Attendee1"]))
    detail_with_title = DETAIL_PAGE_XML
    assert calibration.run_calibrate(calibration_path=cal_out, driver=FakeU2Driver([detail_with_title])) == 0
    assert calibration.run_calibrate(calibration_path=cal_out, driver=FakeU2Driver([SKU_PAGE_XML])) == 0
    assert calibration.run_calibrate(calibration_path=cal_out, driver=FakeU2Driver([ORDER_CONFIRM_XML])) == 0
    saved_store = calibration.load_calibration_store(cal_out)
    prof = saved_store[calibration.make_show_key("周传雄", "深圳")]
    assert prof.buy_xy == (540, 2170)
    assert prof.price_index == 2
    assert prof.confirm_xy == (540, 2170)
    assert prof.submit_xy == (810, 2170)
    assert "Attendee1" not in cal_out.read_text(encoding="utf-8")


def test_route_a_skips_price_readback_and_uses_preset_users_and_same_frame_city():
    same_frame_detail_xml = """
    <hierarchy rotation="0">
      <node index="0" text="深圳" resource-id="cn.damai:id/tv_tour_city" class="android.widget.TextView"
            package="cn.damai" clickable="true" selected="true" checked="false" enabled="true" bounds="[40,300][200,380]" />
      <node index="1" text="立即购买" resource-id="cn.damai:id/trade_project_detail_purchase_status_bar_container_fl"
            class="android.widget.FrameLayout" package="cn.damai" clickable="true" selected="false" checked="false" enabled="true"
            bounds="[100,2100][980,2240]" />
    </hierarchy>
    """
    confirm_no_user_xml = """
    <hierarchy rotation="0">
      <node index="0" text="确认订单" resource-id="" class="android.widget.TextView"
            package="cn.damai" clickable="false" selected="false" checked="false" enabled="true" bounds="[40,100][300,180]" />
      <node index="1" text="立即提交" resource-id="" class="android.widget.Button"
            package="cn.damai" clickable="true" selected="false" checked="false" enabled="true" bounds="[600,2100][1020,2240]" />
    </hierarchy>
    """

    class CountingDriver(FakeU2Driver):
        def __init__(self, seq):
            super().__init__(seq)
            self.dump_count = 0

        def dump_hierarchy(self) -> str:
            self.dump_count += 1
            return super().dump_hierarchy()

    cfg = TicketConfig(
        city="深圳",
        date="2026-12-31",
        date_index=1,
        price="看台680元",
        price_index=2,
        strict_price_verify=False,
        preset_users=True,
        users=["MissingName"],
        humanize_tap=False,
        sound_alert=False,
        min_tap_interval_ms=0,
        calibration_path="",
    )
    hidden_selected_sku_xml = SKU_PAGE_XML.replace(
        '<node index="1" text="2026.12.31 周四 19:30" resource-id="cn.damai:id/item_text" class="android.widget.TextView"\n          clickable="true" selected="false"',
        '<node index="1" text="2026.12.31 周四 19:30" resource-id="cn.damai:id/item_text" class="android.widget.TextView"\n          clickable="true" selected="true"',
    ).replace('text="看台680元"', 'text=""')
    drv = CountingDriver([same_frame_detail_xml, hidden_selected_sku_xml, confirm_no_user_xml, PAYMENT_XML])
    bot = DamaiU2Bot(cfg, driver=drv, sleep_fn=lambda _: None, debug_dump_path=None)
    res = bot.run()

    assert res.status == RunStatus.REACHED_PAYMENT
    # 城市已选中同帧点购买(1) + 选票页同帧点日期/票档/确定(1) + 确认页preset_users跳过找人直击提交(1) + 付款页(1) = 4 帧！
    assert drv.dump_count == 4
    assert (540, 2170) in drv.clicks
    assert (810, 2170) in drv.clicks
    assert "exec_ms" in res.metrics


def test_route_b_blind_turbo_zero_mid_dump_combo_and_pacing(tmp_path):
    from damai_appium import calibration

    cal_file = tmp_path / "blind_cal.json"
    calibration.save_calibration_profile(
        calibration.CalibrationProfile(
            show_key=calibration.make_show_key("周传雄", "深圳"),
            show_title="深圳·周传雄演唱会",
            city="深圳",
            date="2026-12-31",
            date_index=0,
            price="内场980元",
            price_index=1,
            buy_xy=(540, 2170),
            date_xy=(608, 873),
            price_xy=(740, 1340),
            confirm_xy=(949, 2479),
            submit_xy=(810, 2170),
        ),
        path=cal_file,
    )

    hidden_sku_only_xml = """
    <hierarchy rotation="0">
      <node index="0" text="深圳·周传雄演唱会" resource-id="cn.damai:id/tv_title"
            class="android.widget.TextView" package="cn.damai" clickable="false" selected="false" checked="false"
            enabled="true" bounds="[74,335][1181,481]" />
      <node index="1" text="" resource-id="cn.damai:id/project_detail_perform_flowlayout"
            class="android.widget.LinearLayout" package="cn.damai" clickable="false" selected="false" checked="false"
            enabled="true" bounds="[74,773][1142,1173]">
        <node index="0" text="" resource-id="" class="android.view.ViewGroup" package="cn.damai"
              clickable="true" selected="true" checked="false" enabled="true" bounds="[74,773][1142,973]" />
      </node>
      <node index="2" text="" resource-id="cn.damai:id/project_detail_perform_price_flowlayout"
            class="android.view.ViewGroup" package="cn.damai" clickable="false" selected="false" checked="false"
            enabled="true" bounds="[74,1240][1000,1440]">
        <node index="0" text="" resource-id="" class="android.widget.FrameLayout" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,1240][500,1440]" />
        <node index="1" text="" resource-id="" class="android.widget.FrameLayout" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[520,1240][960,1440]" />
      </node>
    </hierarchy>
    """
    confirm_xml = """
    <hierarchy rotation="0">
      <node index="0" text="确认订单" resource-id="" class="android.widget.TextView" package="cn.damai"
            clickable="false" selected="false" checked="false" enabled="true" bounds="[40,100][300,180]" />
      <node index="1" text="立即提交" resource-id="" class="android.widget.Button" package="cn.damai"
            clickable="true" selected="false" checked="false" enabled="true" bounds="[600,2100][1020,2240]" />
    </hierarchy>
    """
    slept: list[float] = []
    mono_now = [10.0]

    def adv_sleep(sec: float) -> None:
        slept.append(sec)
        mono_now[0] += sec

    class BlindCountingDriver(FakeU2Driver):
        def __init__(self):
            # 第0帧(前台检测+判断进入SKU页) -> 第1帧(SKU就绪触发盲打连击) -> 第2帧(确认页直击提交) -> 第3帧(付款页)
            super().__init__([hidden_sku_only_xml, hidden_sku_only_xml, confirm_xml, PAYMENT_XML])
            self.dump_count = 0

        def dump_hierarchy(self) -> str:
            self.dump_count += 1
            return super().dump_hierarchy()

        def screenshot(self):
            raise AssertionError("预校准命中后不得在开抢热路径调用 screenshot()！")

    cfg = TicketConfig(
        keyword="周传雄",
        city="深圳",
        date="2026-12-31",
        price="内场980元",
        users=["Attendee1"],
        blind_turbo=True,
        preset_users=True,
        sku_standby=False,
        blind_tap_interval_ms=35,
        humanize_tap=False,
        sound_alert=False,
        calibration_path=str(cal_file),
    )
    drv = BlindCountingDriver()
    bot = DamaiU2Bot(
        cfg,
        driver=drv,
        sleep_fn=adv_sleep,
        mono_fn=lambda: mono_now[0],
        debug_dump_path=None,
    )
    res = bot.run()

    assert res.status == RunStatus.REACHED_PAYMENT
    assert res.metrics.get("blind_sku") is True
    assert res.metrics.get("calibrated") is True
    # 选票页零中途抓树：前台(1) + SKU就绪连击(1) + 确认订单(1) + 付款(1) = 共 4 帧！
    assert drv.dump_count == 4
    assert (740, 1340) in drv.clicks
    assert (949, 2479) in drv.clicks
    assert (810, 2170) in drv.clicks
    assert any(abs(s - 0.035) < 1e-6 for s in slept)


def test_device_connect_reuses_probe_xml_and_skips_props(monkeypatch):
    prop_called = {"n": 0}

    class FakeProp:
        @property
        def model(self):
            prop_called["n"] += 1
            return "PLZ110"

        def get(self, _k):
            prop_called["n"] += 1
            return "17"

    class FakeDev:
        prop = FakeProp()

    class FakeClient:
        def list(self):
            return [SimpleNamespace(serial="USB001", state="device")]

        def device(self, serial):
            return FakeDev()

    class FakeJsonRpc:
        def __init__(self):
            self.saved_cfg = None

        def getConfigurator(self):
            return {"waitForIdleTimeout": 10000, "waitForSelectorTimeout": 10000, "actionAcknowledgmentTimeout": 500}

        def setConfigurator(self, cfg):
            self.saved_cfg = dict(cfg)

    class ProbeU2Driver:
        def __init__(self):
            self.dump_calls = 0
            self.settings = {}
            self.jsonrpc = FakeJsonRpc()

        def implicitly_wait(self, _sec):
            pass

        def dump_hierarchy(self, compressed=False, pretty=False):
            self.dump_calls += 1
            return '<hierarchy><node package="cn.damai" text="立即购买" /></hierarchy>'

        def app_current(self):
            return {"package": "cn.damai"}

    monkeypatch.setattr(device.adbutils, "AdbClient", lambda host, port: FakeClient())
    probe_drv = ProbeU2Driver()
    monkeypatch.setattr(device.u2, "connect", lambda _s: probe_drv)

    drv = device.connect_u2(None)
    assert prop_called["n"] == 0
    assert probe_drv.dump_calls == 1
    assert probe_drv.jsonrpc.saved_cfg == {
        "waitForIdleTimeout": 0,
        "waitForSelectorTimeout": 0,
        "actionAcknowledgmentTimeout": 0,
    }

    # ensure_damai_foreground 直接消费 _damai_probe_xml，不额外发 ADB/RPC 抓树
    xml = device.ensure_damai_foreground(drv, "cn.damai")
    assert "立即购买" in xml
    assert probe_drv.dump_calls == 1


def test_cli_new_speed_flags_and_calibrate(monkeypatch):
    captured: dict[str, object] = {}

    class FakeBot:
        def __init__(self, cfg):
            captured["cfg"] = cfg

        def run(self):
            return SimpleNamespace(is_terminal_success=True)

    monkeypatch.setattr(cli, "DamaiU2Bot", FakeBot)
    code = cli.main_buy(["--blind-turbo", "--preset-users", "--strict-price", "--tap-ms", "40", "--dry-run"])
    assert code == 0
    cfg = captured["cfg"]
    assert isinstance(cfg, TicketConfig)
    assert cfg.blind_turbo is True
    assert cfg.preset_users is True
    assert cfg.strict_price_verify is True
    assert cfg.min_tap_interval_ms == 40
    assert cfg.blind_tap_interval_ms == 40

    cal_args: dict[str, object] = {}
    monkeypatch.setattr(cli, "run_calibrate", lambda **kw: cal_args.update(kw) or 0)
    assert cli.main_calibrate(["--artist", "周杰伦", "--city", "深圳", "--price", "980"]) == 0
    assert cal_args["keyword"] == "周杰伦"
    assert cal_args["city"] == "深圳"

    with pytest.raises(ValueError, match="blind_tap_interval_ms"):
        TicketConfig(price="680", users=["Attendee1"], blind_tap_interval_ms=-5).validate()


def test_bot_tap_xy_uses_raw_inject_input_event_in_turbo_mode():
    class RawTouchJsonRpc:
        def __init__(self):
            self.events = []
            self.slow_clicks = []

        def injectInputEvent(self, action, x, y, meta):
            self.events.append((action, x, y, meta))

        def click(self, x, y):
            self.slow_clicks.append((x, y))

    class RawTouchDriver(FakeU2Driver):
        def __init__(self):
            super().__init__([DETAIL_PAGE_XML])
            self.jsonrpc = RawTouchJsonRpc()

    slept: list[float] = []
    drv = RawTouchDriver()
    cfg = TicketConfig(price="看台680元", users=["Attendee1"], turbo_mode=True, humanize_tap=True, calibration_path="")
    bot = DamaiU2Bot(cfg, driver=drv, sleep_fn=lambda s: slept.append(s), debug_dump_path=None)
    bot._tap_xy(321, 654)

    assert drv.jsonrpc.slow_clicks == []
    assert drv.jsonrpc.events == [(0, 321, 654, 0), (1, 321, 654, 0)]
    assert len(slept) == 1 and 0.008 <= slept[0] <= 0.015

    # turbo_mode=False 回落使用 jsonrpc.click
    cfg_std = TicketConfig(price="看台680元", users=["Attendee1"], turbo_mode=False, calibration_path="")
    bot_std = DamaiU2Bot(cfg_std, driver=drv, sleep_fn=lambda _: None, debug_dump_path=None)
    bot_std._tap_xy(100, 200)
    assert drv.jsonrpc.slow_clicks == [(100, 200)]


def test_ocr_price_hit_persists_price_index_for_next_blind_turbo_run(tmp_path):
    from PIL import Image
    from damai_appium import calibration

    cal_file = tmp_path / "auto_persist_cal.json"
    hidden_sku_xml = """
    <hierarchy rotation="0">
      <node index="0" text="深圳·周传雄演唱会" resource-id="cn.damai:id/tv_title"
            class="android.widget.TextView" package="cn.damai" clickable="false" selected="false" checked="false"
            enabled="true" bounds="[74,335][1181,481]" />
      <node index="1" text="" resource-id="cn.damai:id/project_detail_perform_flowlayout"
            class="android.widget.LinearLayout" package="cn.damai" clickable="false" selected="false" checked="false"
            enabled="true" bounds="[74,401][1142,801]">
        <node index="0" text="" resource-id="" class="android.view.ViewGroup" package="cn.damai"
              clickable="true" selected="true" checked="false" enabled="true" bounds="[74,401][1142,601]" />
      </node>
      <node index="2" text="" resource-id="cn.damai:id/project_detail_perform_price_flowlayout"
            class="android.view.ViewGroup" package="cn.damai" clickable="false" selected="false" checked="false"
            enabled="true" bounds="[74,969][968,1369]">
        <node index="0" text="" resource-id="" class="android.widget.FrameLayout" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,969][500,1169]" />
        <node index="1" text="" resource-id="" class="android.widget.FrameLayout" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[520,969][960,1169]" />
      </node>
      <node index="3" text="" resource-id="cn.damai:id/btn_buy_view" class="android.widget.LinearLayout"
            package="cn.damai" clickable="false" selected="false" checked="false" enabled="true"
            bounds="[756,2402][1142,2556]" />
    </hierarchy>
    """

    class FakeOcr:
        def __call__(self, arr):
            return (
                [
                    [[[50, 40], [300, 40], [300, 120], [50, 120]], "看台980元", 0.99],
                    [[[500, 40], [800, 40], [800, 120], [500, 120]], "内场980元", 0.99],
                ],
                None,
            )

    class TwoPhaseDriver(FakeU2Driver):
        def __init__(self, allow_shot=True):
            super().__init__([hidden_sku_xml, hidden_sku_xml, ORDER_CONFIRM_XML])
            self.allow_shot = allow_shot

        def screenshot(self):
            if not self.allow_shot:
                raise AssertionError("第二轮已加载离线校准档案，不得再调用 screenshot/OCR！")
            return Image.new("RGB", (1216, 2640), color=(255, 255, 255))

        def dump_hierarchy(self) -> str:
            if (949, 2479) in self.clicks:
                return ORDER_CONFIRM_XML
            return hidden_sku_xml

    # 第 1 轮：无校准文件，通过 OCR 命中内场980元（index=1）并跳过回读直点确定，且把 price_index=1 存盘
    cfg1 = TicketConfig(
        keyword="周传雄",
        city="深圳",
        date="2026-12-31",
        price="内场980元",
        users=["Attendee1"],
        dry_run=True,
        humanize_tap=False,
        sound_alert=False,
        calibration_path=str(cal_file),
    )
    res1 = DamaiU2Bot(cfg1, driver=TwoPhaseDriver(allow_shot=True), sleep_fn=lambda _: None, debug_dump_path=None, ocr_engine=FakeOcr()).run()
    assert res1.status == RunStatus.DRY_RUN_DONE
    assert "ocr_ms" in res1.metrics

    saved = calibration.load_calibration_store(cal_file)
    prof = saved[calibration.make_show_key("周传雄", "深圳")]
    assert prof.price_index == 1
    assert prof.price_xy == (740, 1069)
    assert prof.confirm_xy == (949, 2479)

    # 第 2 轮：新启动 Bot 开启 --blind-turbo，加载档案直接 0ms OCR 命中盲打连击
    cfg2 = TicketConfig(
        keyword="周传雄",
        city="深圳",
        date="2026-12-31",
        price="内场980元",
        users=["Attendee1"],
        blind_turbo=True,
        preset_users=True,
        dry_run=True,
        humanize_tap=False,
        sound_alert=False,
        calibration_path=str(cal_file),
    )
    drv2 = TwoPhaseDriver(allow_shot=False)
    res2 = DamaiU2Bot(cfg2, driver=drv2, sleep_fn=lambda _: None, debug_dump_path=None).run()
    assert res2.status == RunStatus.DRY_RUN_DONE
    assert res2.metrics.get("blind_sku") is True
    assert "ocr_ms" not in res2.metrics
    assert (740, 1069) in drv2.clicks and (949, 2479) in drv2.clicks


def test_wait_price_container_stable_waits_for_scroll_settle(monkeypatch):
    import time

    def make_frame(top_y: int) -> str:
        return f"""
        <hierarchy rotation="0">
          <node index="0" text="" resource-id="cn.damai:id/project_detail_perform_price_flowlayout"
                class="android.view.ViewGroup" package="cn.damai" clickable="false" selected="false" checked="false"
                enabled="true" bounds="[74,{top_y}][968,{top_y + 400}]">
            <node index="0" text="内场980元" resource-id="" class="android.widget.FrameLayout" package="cn.damai"
                  clickable="true" selected="false" checked="false" enabled="true" bounds="[74,{top_y}][500,{top_y + 200}]" />
          </node>
        </hierarchy>
        """

    # 模拟大麦点完场次后头图折叠：1741 -> 1520 -> 1369 -> 1369(静止)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    drv = FakeU2Driver([make_frame(1741), make_frame(1520), make_frame(1369), make_frame(1369)])
    cfg = TicketConfig(price="内场980元", users=["Attendee1"], calibration_path="")
    bot = DamaiU2Bot(cfg, driver=drv, sleep_fn=time.sleep, debug_dump_path=None)

    settled = bot._wait_price_container_stable([], prev_top_y=1741)
    assert bot._get_price_container_top_y(settled) == 1369
    assert settled[1].center == (287, 1469)


def test_order_wait_in_place_recovery_retaps_shifted_price_and_confirm():
    shifted_sku_xml = """
    <hierarchy rotation="0">
      <node index="0" text="" resource-id="cn.damai:id/project_detail_perform_price_flowlayout"
            class="android.view.ViewGroup" package="cn.damai" clickable="false" selected="false" checked="false"
            enabled="true" bounds="[74,1369][968,1769]">
        <node index="0" text="" resource-id="" class="android.widget.FrameLayout" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[594,1369][968,1569]" />
      </node>
      <node index="1" text="0" resource-id="cn.damai:id/tv_price" class="android.widget.TextView"
            package="cn.damai" clickable="false" selected="false" checked="false" enabled="true"
            bounds="[100,2438][180,2522]" />
      <node index="2" text="" resource-id="cn.damai:id/btn_buy_view" class="android.widget.LinearLayout"
            package="cn.damai" clickable="false" selected="false" checked="false" enabled="true"
            bounds="[756,2402][1142,2556]" />
    </hierarchy>
    """
    mono_now = [10.0]

    def adv_sleep(sec: float) -> None:
        mono_now[0] += max(sec, 0.30)

    drv = FakeU2Driver([shifted_sku_xml, shifted_sku_xml, ORDER_CONFIRM_XML])
    cfg = TicketConfig(
        price="内场980元",
        price_index=0,
        users=["Attendee1"],
        preset_users=True,
        dry_run=True,
        humanize_tap=False,
        sound_alert=False,
        min_tap_interval_ms=0,
        calibration_path="",
    )
    bot = DamaiU2Bot(
        cfg,
        driver=drv,
        sleep_fn=adv_sleep,
        mono_fn=lambda: mono_now[0],
        time_fn=lambda: mono_now[0],
        debug_dump_path=None,
    )
    steps: list[str] = []
    metrics: dict[str, object] = {}
    res = bot._step_select_users_and_commit(steps, metrics)

    assert res.status == RunStatus.DRY_RUN_DONE
    assert metrics.get("sku_recoveries") == 1
    assert (781, 1469) in drv.clicks
    assert (949, 2479) in drv.clicks


def test_viewport_guard_and_adb_fast_tapper_and_combo_execution(monkeypatch):
    from damai_appium.matcher import DEFAULT_PERFORM_CONTAINER_ID, get_viewport_size, is_node_in_viewport

    sliding_in_xml = """
    <hierarchy rotation="0">
      <node index="0" text="" resource-id="" class="android.widget.FrameLayout" package="cn.damai"
            clickable="false" selected="false" checked="false" enabled="true" bounds="[0,0][1216,2640]">
        <node index="1" text="" resource-id="cn.damai:id/project_detail_perform_flowlayout"
              class="android.widget.LinearLayout" package="cn.damai" clickable="false" selected="false" checked="false"
              enabled="true" bounds="[1290,773][2358,973]">
          <node index="0" text="2026-12-31" resource-id="" class="android.view.ViewGroup" package="cn.damai"
                clickable="true" selected="false" checked="false" enabled="true" bounds="[1290,773][2358,973]" />
        </node>
      </node>
    </hierarchy>
    """
    settled_xml = sliding_in_xml.replace("[1290,773][2358,973]", "[74,773][1142,973]") + ""
    settled_xml = settled_xml.replace(
        "</hierarchy>",
        """
        <node index="2" text="" resource-id="cn.damai:id/project_detail_perform_price_flowlayout"
              class="android.view.ViewGroup" package="cn.damai" clickable="false" selected="false" checked="false"
              enabled="true" bounds="[74,1341][968,1741]">
          <node index="0" text="内场980元" resource-id="" class="android.widget.FrameLayout" package="cn.damai"
                clickable="true" selected="false" checked="false" enabled="true" bounds="[594,1341][968,1541]" />
        </node>
        <node index="3" text="确定" resource-id="cn.damai:id/btn_buy_view" class="android.widget.LinearLayout"
              package="cn.damai" clickable="true" selected="false" checked="false" enabled="true"
              bounds="[756,2402][1142,2556]" />
        </hierarchy>""",
    )
    # 修正闭合标签：只保留最后一个 </hierarchy>
    settled_xml = settled_xml.replace("</hierarchy>\n        <node index=\"2\"", '<node index="2"')

    slide_nodes = parse_hierarchy_xml(sliding_in_xml)
    vp = get_viewport_size(slide_nodes)
    assert vp == (1216, 2640)
    offscreen_item = get_container_clickable_items(slide_nodes, DEFAULT_PERFORM_CONTAINER_ID)[0]
    assert is_node_in_viewport(offscreen_item, vp) is False
    assert get_viewport_size([]) == (0, 0)
    assert is_node_in_viewport(offscreen_item, (0, 0)) is True

    # 1. 验证 AdbFastTapper 命令格式、重连与失败回退
    sent_cmds: list[bytes] = []
    fail_once = {"flag": True}

    class FakeConn:
        def __init__(self):
            self.closed = False

        def send(self, payload: bytes):
            if fail_once["flag"]:
                fail_once["flag"] = False
                raise BrokenPipeError("broken")
            sent_cmds.append(payload)

        def close(self):
            self.closed = True

    class FakeAdbClient:
        def device(self, serial):
            return SimpleNamespace(shell=lambda _cmd, stream=True: FakeConn())

    tapper = device.AdbFastTapper("DEV1", client_factory=lambda: FakeAdbClient())
    assert tapper.tap(111, 222) is True
    assert sent_cmds[-1] == b"input tap 111 222 &\n"
    assert tapper.tap_sequence([(781, 1441), (949, 2479)], gap_sec=0.01) is True
    assert sent_cmds[-1] == b"(input tap 781 1441; sleep 0.010; input tap 949 2479) &\n"
    tapper.close()

    broken_tapper = device.AdbFastTapper("DEV1", client_factory=lambda: (_ for _ in ()).throw(RuntimeError("no adb")))
    assert broken_tapper.tap(1, 2) is False
    assert broken_tapper.tap_sequence([]) is False

    # 2. 验证视口滑入保护会跳过 x=1824 帧，滑入后再执行异步原子双连击
    class FastTapDriver(FakeU2Driver):
        def __init__(self):
            super().__init__([sliding_in_xml, sliding_in_xml, settled_xml, ORDER_CONFIRM_XML, PAYMENT_XML])
            self._damai_fast_tapper = tapper

    sent_cmds.clear()
    drv = FastTapDriver()
    cfg = TicketConfig(
        city="深圳",
        date="2026-12-31",
        date_index=0,
        price="内场980元",
        price_index=0,
        blind_turbo=True,
        preset_users=True,
        humanize_tap=False,
        sound_alert=False,
        min_tap_interval_ms=0,
        blind_tap_interval_ms=0,
        calibration_path="",
    )
    bot = DamaiU2Bot(cfg, driver=drv, sleep_fn=lambda _: None, debug_dump_path=None)
    res = bot.run()

    assert res.status == RunStatus.REACHED_PAYMENT
    assert res.metrics.get("blind_sku") is True
    assert any(b"(input tap 781 1441; input tap 949 2479) &\n" == c for c in sent_cmds)
    assert all(b"1824" not in c for c in sent_cmds)

    # 3. 覆盖 _tap_xy 直连 fast_tapper 与 _tap_combo_xy(humanize_tap=True) 分支
    sent_cmds.clear()
    cfg.humanize_tap = True
    bot._tap_xy(300, 400)
    assert sent_cmds[-1] == b"input tap 300 400 &\n"
    assert bot._tap_combo_xy([(700, 800), (900, 1000)]) is True
    assert b"input tap " in sent_cmds[-1] and b";" in sent_cmds[-1]

    # 4. 覆盖 run_calibrate 在隐藏文字选票页调用 OCR 校准路径
    from PIL import Image
    from damai_appium import calibration, vision

    class FakeCalOcr:
        def __call__(self, arr):
            h = arr.shape[0]
            if h > 300:
                return ([[[[100, 60], [400, 60], [400, 120], [100, 120]], "2026-12-31 周四", 0.99]], None)
            return ([[[[100, 40], [400, 40], [400, 100], [100, 100]], "内场980元", 0.99]], None)

    monkeypatch.setattr(vision, "_OCR_ENGINE", FakeCalOcr())
    monkeypatch.setattr(vision, "_OCR_INIT_FAILED", False)
    cal_hidden_xml = """
    <hierarchy rotation="0">
      <node index="0" text="深圳·周传雄演唱会" resource-id="cn.damai:id/tv_title" class="android.widget.TextView"
            package="cn.damai" clickable="false" selected="false" checked="false" enabled="true" bounds="[74,335][1181,481]" />
      <node index="1" text="" resource-id="cn.damai:id/project_detail_perform_flowlayout" class="android.widget.LinearLayout"
            package="cn.damai" clickable="false" selected="false" checked="false" enabled="true" bounds="[74,773][1142,1173]">
        <node index="0" text="" resource-id="" class="android.view.ViewGroup" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,773][1142,1100]" />
      </node>
      <node index="2" text="" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" class="android.view.ViewGroup"
            package="cn.damai" clickable="false" selected="false" checked="false" enabled="true" bounds="[74,1200][968,1400]">
        <node index="0" text="" resource-id="" class="android.widget.FrameLayout" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,1200][500,1360]" />
      </node>
    </hierarchy>
    """

    class HiddenCalDrv(FakeU2Driver):
        def screenshot(self):
            return Image.new("RGB", (1216, 2640), color=(255, 255, 255))

    cal_hidden_out = (
        Path(bot._calibration_file_path()) if bot._calibration_file_path() else None
    )
    assert cal_hidden_out is None
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "hidden_cal.json"
        assert calibration.run_calibrate(
            keyword="周传雄",
            city="深圳",
            date="2026-12-31",
            price="内场980元",
            calibration_path=p,
            driver=HiddenCalDrv([cal_hidden_xml]),
        ) == 0
        assert calibration.load_calibration_store(p)["周传雄|深圳"].price_xy == (287, 1280)


def test_sliding_window_viewport_visible_tap_cmd_input_and_home_guard(capsys):
    from damai_appium.matcher import (
        DEFAULT_PERFORM_CONTAINER_ID,
        get_viewport_size,
        get_visible_tap_point,
    )

    # 1. 状态栏 (0,0,1216,135) + 滑入窗口 (76,0,1292,2640) 混合帧不应被误判成高度 135
    anim_xml = """
    <hierarchy rotation="0">
      <node index="0" text="" resource-id="com.android.systemui:id/status_bar" class="android.widget.FrameLayout"
            package="com.android.systemui" clickable="false" selected="false" checked="false" enabled="true"
            bounds="[0,0][1216,135]" />
      <node index="1" text="" resource-id="" class="android.widget.FrameLayout" package="cn.damai"
            clickable="false" selected="false" checked="false" enabled="true" bounds="[76,0][1292,2640]">
        <node index="0" text="" resource-id="cn.damai:id/project_detail_perform_flowlayout"
              class="android.widget.LinearLayout" package="cn.damai" clickable="false" selected="false"
              checked="false" enabled="true" bounds="[400,773][1468,973]">
          <node index="0" text="2026-12-31" resource-id="" class="android.view.ViewGroup" package="cn.damai"
                clickable="true" selected="false" checked="false" enabled="true" bounds="[400,773][1468,973]" />
          <node index="1" text="2027-01-01" resource-id="" class="android.view.ViewGroup" package="cn.damai"
                clickable="true" selected="false" checked="false" enabled="true" bounds="[1290,773][2358,973]" />
        </node>
      </node>
    </hierarchy>
    """
    anim_nodes = parse_hierarchy_xml(anim_xml)
    vp = get_viewport_size(anim_nodes)
    assert vp == (1216, 2640)

    performs = get_container_clickable_items(anim_nodes, DEFAULT_PERFORM_CONTAINER_ID)
    # 过半滑入 (400..1468 -> 可见交集 400..1216，占比 76%) 返回交集中心 (808, 873)
    assert get_visible_tap_point(performs[0], vp) == (808, 873)
    # 完全在屏幕外 (1290..2358) 被拦截
    assert get_visible_tap_point(performs[1], vp) is None

    # 2. AdbFastTapper probe_and_warmup 支持 cmd input tap 探测与异常回退
    sent_probe_cmds: list[bytes] = []

    class ProbeConn:
        def send(self, payload: bytes):
            sent_probe_cmds.append(payload)

        def close(self):
            pass

    class CmdOkClient:
        def device(self, serial):
            def _shell(cmd, stream=False):
                if stream:
                    return ProbeConn()
                return ""

            return SimpleNamespace(shell=_shell)

    cmd_tapper = device.AdbFastTapper("DEV1", client_factory=lambda: CmdOkClient())
    assert cmd_tapper.probe_and_warmup() == "cmd input tap"
    assert cmd_tapper.tap(100, 200) is True
    assert sent_probe_cmds[-1] == b"cmd input tap 100 200 &\n"
    assert cmd_tapper.tap_sequence([(100, 200), (300, 400)], gap_sec=0.01) is True
    assert sent_probe_cmds[-1] == b"(cmd input tap 100 200; sleep 0.010; cmd input tap 300 400) &\n"
    cmd_tapper.close()

    class CmdUnsupportedClient:
        def device(self, serial):
            def _shell(cmd, stream=False):
                if stream:
                    return ProbeConn()
                return "Unknown command: input"

            return SimpleNamespace(shell=_shell)

    fallback_tapper = device.AdbFastTapper("DEV1", client_factory=lambda: CmdUnsupportedClient())
    assert fallback_tapper.probe_and_warmup() == "input tap"
    fallback_tapper.close()

    # 3. 首页误点保护：未开启 auto_navigate_from_home 时处于首页直接停止
    home_xml = """
    <hierarchy rotation="0">
      <node index="0" text="深圳" resource-id="cn.damai:id/id_pioneer_home_tab_container"
            class="android.widget.TextView" package="cn.damai" clickable="true" selected="false"
            checked="false" enabled="true" bounds="[40,120][140,180]" />
      <node index="1" text="首页" resource-id="" class="android.widget.TextView" package="cn.damai"
            clickable="true" selected="true" checked="false" enabled="true" bounds="[0,2400][300,2600]" />
    </hierarchy>
    """
    home_drv = FakeU2Driver([home_xml])
    home_bot = DamaiU2Bot(
        TicketConfig(city="深圳", date="2026-12-31", price="内场980元", auto_navigate_from_home=False, calibration_path=""),
        driver=home_drv,
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    home_res = home_bot.run()
    assert home_res.status == RunStatus.FAILED
    assert "首页" in home_res.message
    assert home_drv.clicks == []

    # 4. 选票分段指标 wait_sku_ms / perform_to_price_ms / price_to_confirm_ms 与战报输出
    from damai_appium.bot import RunResult

    home_bot._print_performance_report(
        RunResult(
            status=RunStatus.DRY_RUN_DONE,
            message="ok",
            elapsed_seconds=1.5,
            metrics={
                "exec_ms": 1200.0,
                "sku_ms": 620.0,
                "wait_sku_ms": 380.0,
                "perform_to_price_ms": 180.0,
                "price_to_confirm_ms": 60.0,
            },
        )
    )
    out = capsys.readouterr().out
    assert "选票确认 620.0ms(进页380.0+出档180.0+连击60.0)" in out


def test_sku_standby_refresh_fallback_and_top_hidden_perform_scroll(monkeypatch, capsys):
    from PIL import Image
    from damai_appium import cli, vision
    from damai_appium.bot import RunResult
    from damai_appium.matcher import get_show_title, is_sku_in_reserve_mode, is_sku_unlocked_for_purchase

    # 1. get_show_title 识别详情页 info_v2_title_tv1 + is_sku_in_reserve_mode 区分预约态与购票态
    detail_v2_xml = """
    <hierarchy rotation="0">
      <node index="0" text="深圳·巡回演唱会-深圳站" resource-id="cn.damai:id/info_v2_title_tv1"
            class="android.widget.TextView" package="cn.damai" clickable="false" selected="false"
            checked="false" enabled="true" bounds="[403,433][1132,572]" />
      <node index="1" text="立即预订" resource-id="cn.damai:id/trade_project_detail_purchase_status_bar_container_fl"
            class="android.widget.FrameLayout" package="cn.damai" clickable="true" selected="false"
            checked="false" enabled="true" bounds="[368,2394][1181,2553]" />
    </hierarchy>
    """
    assert get_show_title(parse_hierarchy_xml(detail_v2_xml)) == "深圳·巡回演唱会-深圳站"

    reserve_sku_xml = """
    <hierarchy rotation="0">
      <node index="0" text="预约想看票档" resource-id="" class="android.widget.TextView" package="cn.damai"
            clickable="false" selected="false" checked="false" enabled="true" bounds="[74,160][600,230]" />
      <node index="1" text="" resource-id="cn.damai:id/project_detail_perform_flowlayout"
            class="android.widget.LinearLayout" package="cn.damai" clickable="false" selected="false"
            checked="false" enabled="true" bounds="[74,289][1142,742]">
        <node index="3" text="" resource-id="" class="android.view.ViewGroup" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,289][1142,342]" />
        <node index="4" text="" resource-id="" class="android.view.ViewGroup" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,342][1142,542]" />
        <node index="5" text="" resource-id="" class="android.view.ViewGroup" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,542][1142,742]" />
      </node>
      <node index="2" text="" resource-id="cn.damai:id/project_detail_perform_price_flowlayout"
            class="android.view.ViewGroup" package="cn.damai" clickable="false" selected="false"
            checked="false" enabled="true" bounds="[74,910][666,1310]">
        <node index="0" text="" resource-id="" class="android.widget.FrameLayout" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,910][645,1110]">
          <node index="0" text="可预约" resource-id="" class="android.widget.TextView" package="cn.damai"
                clickable="false" selected="false" checked="false" enabled="true" bounds="[80,920][200,980]" />
        </node>
      </node>
      <node index="3" text="取消预约" resource-id="cn.damai:id/btn_buy_view" class="android.widget.TextView"
            package="cn.damai" clickable="true" selected="false" checked="false" enabled="true"
            bounds="[100,2400][1100,2550]" />
    </hierarchy>
    """
    scrolled_top_reserve_xml = """
    <hierarchy rotation="0">
      <node index="0" text="预约想看票档" resource-id="" class="android.widget.TextView" package="cn.damai"
            clickable="false" selected="false" checked="false" enabled="true" bounds="[74,160][600,230]" />
      <node index="1" text="" resource-id="cn.damai:id/project_detail_perform_flowlayout"
            class="android.widget.LinearLayout" package="cn.damai" clickable="false" selected="false"
            checked="false" enabled="true" bounds="[74,342][1142,1000]">
        <node index="0" text="" resource-id="" class="android.view.ViewGroup" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,342][1142,542]" />
        <node index="1" text="" resource-id="" class="android.view.ViewGroup" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,542][1142,742]" />
        <node index="2" text="" resource-id="" class="android.view.ViewGroup" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,742][1142,942]" />
      </node>
      <node index="2" text="取消预约" resource-id="cn.damai:id/btn_buy_view" class="android.widget.TextView"
            package="cn.damai" clickable="true" selected="false" checked="false" enabled="true"
            bounds="[100,2400][1100,2550]" />
    </hierarchy>
    """
    unlocked_sku_xml = """
    <hierarchy rotation="0">
      <node index="0" text="" resource-id="cn.damai:id/project_detail_perform_flowlayout"
            class="android.widget.LinearLayout" package="cn.damai" clickable="false" selected="false"
            checked="false" enabled="true" bounds="[74,342][1142,742]">
        <node index="0" text="2026-12-25 周五" resource-id="" class="android.view.ViewGroup" package="cn.damai"
              clickable="true" selected="true" checked="false" enabled="true" bounds="[74,342][1142,542]" />
        <node index="1" text="2026-12-26 周六" resource-id="" class="android.view.ViewGroup" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,542][1142,742]" />
      </node>
      <node index="1" text="" resource-id="cn.damai:id/project_detail_perform_price_flowlayout"
            class="android.view.ViewGroup" package="cn.damai" clickable="false" selected="false"
            checked="false" enabled="true" bounds="[74,910][666,1110]">
        <node index="0" text="看台680元" resource-id="" class="android.widget.FrameLayout" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,910][645,1110]" />
      </node>
      <node index="2" text="确定" resource-id="cn.damai:id/btn_buy_view" class="android.widget.TextView"
            package="cn.damai" clickable="true" selected="false" checked="false" enabled="true"
            bounds="[100,2400][1100,2550]" />
    </hierarchy>
    """
    assert is_sku_in_reserve_mode(parse_hierarchy_xml(reserve_sku_xml)) is True
    assert is_sku_in_reserve_mode(parse_hierarchy_xml(unlocked_sku_xml)) is False
    assert is_sku_unlocked_for_purchase(parse_hierarchy_xml(reserve_sku_xml)) is None
    # 空文本 btn_buy_view 过渡帧不应误判为解锁
    transition_empty_btn_xml = unlocked_sku_xml.replace('text="确定"', 'text=""')
    assert is_sku_unlocked_for_purchase(parse_hierarchy_xml(transition_empty_btn_xml)) is None
    assert is_sku_unlocked_for_purchase(parse_hierarchy_xml(unlocked_sku_xml)) is not None
    # 当仅露出 idx=3,4,5 时请求 date_index=0 不得错把 items[0]（即 idx=3）当场次0返回
    from damai_appium.matcher import find_fallback_date_node

    wrong_idx_node, _ = find_fallback_date_node(parse_hierarchy_xml(reserve_sku_xml), date_index=0)
    assert wrong_idx_node is None

    # 2. 配置校验与 CLI 参数传递 --sku-standby --standby-fallback-ms
    with pytest.raises(ValueError, match="sku_standby_fallback_ms"):
        TicketConfig(price="680", sku_standby_fallback_ms=50).validate()

    captured_cfg: dict[str, Any] = {}

    class StubBot:
        def __init__(self, cfg):
            captured_cfg["cfg"] = cfg

        def run(self):
            return RunResult(status=RunStatus.DRY_RUN_DONE, message="ok")

    monkeypatch.setattr(cli, "DamaiU2Bot", StubBot)
    assert cli.main_buy(["--price", "看台680元", "--sku-standby", "--standby-fallback-ms", "600", "--dry-run"]) == 0
    assert captured_cfg["cfg"].sku_standby is True
    assert captured_cfg["cfg"].sku_standby_fallback_ms == 600

    # 3. 顶部场次被滚出屏幕（仅露出 idx=3,4,5）时，安全下滑拉回顶部再 OCR 找到 2026-12-25（起点 y>=280 不碰通知栏）
    class ScrollTestOcr:
        def __call__(self, arr):
            return ([[[[10, 10], [100, 10], [100, 60], [10, 60]], "2027-01-01", 0.98]], None)

    call_idx = {"n": 0}

    class TopScrollOcr:
        def __call__(self, arr):
            call_idx["n"] += 1
            if call_idx["n"] <= 2:
                return ([[[[10, 10], [200, 10], [200, 60], [10, 60]], "2027-01-01", 0.98]], None)
            return ([[[[10, 10], [200, 10], [200, 60], [10, 60]], "2026-12-25", 0.99]], None)

    monkeypatch.setattr(vision, "_OCR_ENGINE", TopScrollOcr())
    monkeypatch.setattr(vision, "_OCR_INIT_FAILED", False)

    class SwipeDriver(FakeU2Driver):
        def __init__(self, pages):
            super().__init__(pages)
            self.swipes: list[tuple[int, int, int, int]] = []
            self.backs = 0
            self.recents = 0
            self.app_starts = 0

        def screenshot(self):
            return Image.new("RGB", (1216, 2640), color=(255, 255, 255))

        def swipe(self, fx, fy, tx, ty, duration=0.1):
            self.swipes.append((fx, fy, tx, ty))

        def press(self, key):
            if key == "back":
                self.backs += 1
            elif key == "recent":
                self.recents += 1

        def app_start(self, pkg, stop=False):
            self.app_starts += 1

    hidden_top_sku_xml = (
        reserve_sku_xml.replace("预约想看票档", "票档")
        .replace("可预约", "")
        .replace("取消预约", "确定")
    )
    scrolled_top_sku_xml = (
        scrolled_top_reserve_xml.replace("预约想看票档", "票档")
        .replace("取消预约", "确定")
    )
    scroll_drv = SwipeDriver(
        [
            hidden_top_sku_xml,   # ensure_damai_foreground
            hidden_top_sku_xml,   # _step_select_date_and_price 首次抓帧（仅见 idx=3,4,5）
            scrolled_top_sku_xml, # 上滑后抓帧（见 idx=0,1 并 OCR 命中 2026-12-25）
            unlocked_sku_xml,     # 点场次后出票档与确定
            ORDER_CONFIRM_XML,
            PAYMENT_XML,
        ]
    )
    scroll_bot = DamaiU2Bot(
        TicketConfig(
            city="深圳",
            date="2026-12-25",
            price="看台680元",
            preset_users=True,
            sku_standby=False,
            sound_alert=False,
            calibration_path="",
        ),
        driver=scroll_drv,
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    scroll_res = scroll_bot.run()
    assert scroll_res.status == RunStatus.REACHED_PAYMENT
    assert len(scroll_drv.swipes) >= 1
    assert scroll_drv.swipes[0][1] >= 280 and scroll_drv.swipes[0][3] > scroll_drv.swipes[0][1]

    # 3.5 _prelock_hot_buy_button 在 sku_standby=True 且停留在选票页时自动上滑并锁定 target/alt 坐标
    prelock_drv = SwipeDriver([reserve_sku_xml, scrolled_top_reserve_xml])
    prelock_bot = DamaiU2Bot(
        TicketConfig(city="深圳", date="2026-12-25", price="看台680元", sku_standby=True, calibration_path=""),
        driver=prelock_drv,
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    prelock_steps: list[str] = []
    prelock_bot._prelock_hot_buy_button(prelock_steps)
    assert prelock_bot._standby_armed_on_sku is True
    assert prelock_bot._standby_target_date_xy is not None
    assert prelock_bot._standby_alt_date_xy is not None
    assert any("选票页守点" in s for s in prelock_steps)

    # 4. --sku-standby 切出切回触发 onResume 原地刷新命中模式：从未解锁选票页热刷新后解锁并立即进入选票下单
    locked_sku_xml = unlocked_sku_xml.replace('text="确定"', 'text="取消预约"')
    standby_hit_drv = SwipeDriver([locked_sku_xml, locked_sku_xml, unlocked_sku_xml, unlocked_sku_xml, ORDER_CONFIRM_XML, PAYMENT_XML])
    standby_hit_bot = DamaiU2Bot(
        TicketConfig(
            city="深圳",
            date="2026-12-25",
            price="看台680元",
            sku_standby=True,
            sku_standby_fallback_ms=600,
            preset_users=True,
            sound_alert=False,
            calibration_path="",
        ),
        driver=standby_hit_drv,
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    hit_res = standby_hit_bot.run()
    assert hit_res.status == RunStatus.REACHED_PAYMENT
    assert hit_res.metrics.get("sku_standby_hit") is True
    assert standby_hit_drv.recents == 1
    assert standby_hit_drv.backs == 0
    assert standby_hit_drv.app_starts == 1
    standby_hit_bot._print_performance_report(hit_res)
    assert "守点命中" in capsys.readouterr().out

    # 5. --sku-standby 原地刷新超时自动回退详情页兜底：onResume 未解锁超时 -> 按 back 回 detail_page -> 点购买 -> 抢票成功
    mono_clock = {"t": 0.0}

    def fake_mono() -> float:
        return mono_clock["t"]

    def fake_sleep(sec: float) -> None:
        mono_clock["t"] += max(sec, 0.25)

    fallback_drv = SwipeDriver(
        [
            reserve_sku_xml,  # step_select_city probe
            reserve_sku_xml,  # _return_from_recents_to_damai 确认前台
            reserve_sku_xml,  # standby poll 1
            reserve_sku_xml,  # standby poll 2 (超时后读取返回)
            detail_v2_xml,    # 第2次 back 后回到 detail_page
            detail_v2_xml,    # 详情页点立即预订
            unlocked_sku_xml, # 进真正购票态 sku_select_page
            ORDER_CONFIRM_XML,
            PAYMENT_XML,
        ]
    )
    fallback_bot = DamaiU2Bot(
        TicketConfig(
            city="深圳",
            date="2026-12-25",
            price="看台680元",
            sku_standby=True,
            sku_standby_fallback_ms=300,
            preset_users=True,
            sound_alert=False,
            calibration_path="",
        ),
        driver=fallback_drv,
        sleep_fn=fake_sleep,
        mono_fn=fake_mono,
        debug_dump_path=None,
    )
    fb_res = fallback_bot.run()
    assert fb_res.status == RunStatus.REACHED_PAYMENT
    assert fb_res.metrics.get("sku_standby_fallback") is True
    assert fallback_drv.backs == 1
    assert fallback_drv.app_starts == 1
    fallback_bot._print_performance_report(fb_res)
    assert "守点回退兜底" in capsys.readouterr().out

    # 6. 覆盖底部翻找、双切场守点坐标刷新、到顶未匹配及 calibration.py 顶部场次上滑找回
    import tempfile
    from damai_appium import calibration

    # 6.1 calibration.py 上滑找回隐藏场次
    cal_swipe_drv = SwipeDriver([reserve_sku_xml, scrolled_top_reserve_xml])
    call_idx["n"] = 0
    with tempfile.TemporaryDirectory() as td:
        cp = Path(td) / "scroll_cal.json"
        assert (
            calibration.run_calibrate(
                keyword="汪苏泷",
                city="深圳",
                date="2026-12-25",
                price="看台680元",
                calibration_path=cp,
                driver=cal_swipe_drv,
            )
            == 0
        )
        assert calibration.load_calibration_store(cp)["汪苏泷|深圳"].date_index == 0

    # 6.2 _scroll_sku_list("to_bottom") 与完全无目标日期的翻找结束路径
    no_match_ocr = type("NoMatchOcr", (), {"__call__": lambda self, arr: ([[[[10, 10], [200, 10], [200, 60], [10, 60]], "2027-02-02", 0.99]], None)})()
    monkeypatch.setattr(vision, "_OCR_ENGINE", no_match_ocr)
    bottom_drv = SwipeDriver([hidden_top_sku_xml, hidden_top_sku_xml, scrolled_top_sku_xml, hidden_top_sku_xml, hidden_top_sku_xml])
    bottom_bot = DamaiU2Bot(
        TicketConfig(city="深圳", date="2026-12-25", price="看台680元", max_retries=1, sound_alert=False, calibration_path=""),
        driver=bottom_drv,
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    bottom_res = bottom_bot.run()
    assert bottom_res.status == RunStatus.SOLD_OUT
    assert len(bottom_drv.swipes) >= 2

    # 6.3 守点双切场刷新直接跳确认页（target+alt / 仅 target）
    combo_hit_drv = SwipeDriver([unlocked_sku_xml, ORDER_CONFIRM_XML, PAYMENT_XML])
    combo_bot = DamaiU2Bot(
        TicketConfig(city="深圳", date="2026-12-25", price="看台680元", sku_standby=True, preset_users=True, sound_alert=False, calibration_path=""),
        driver=combo_hit_drv,
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    combo_bot._standby_target_date_xy = (608, 442)
    combo_bot._standby_alt_date_xy = (608, 642)
    assert combo_bot.run().status == RunStatus.REACHED_PAYMENT

    single_hit_drv = SwipeDriver([unlocked_sku_xml, PAYMENT_XML])
    single_bot = DamaiU2Bot(
        TicketConfig(city="深圳", date="2026-12-25", price="看台680元", sku_standby=True, preset_users=True, sound_alert=False, calibration_path=""),
        driver=single_hit_drv,
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    single_bot._standby_target_date_xy = (608, 442)
    single_bot._standby_alt_date_xy = None
    assert single_bot.run().status == RunStatus.REACHED_PAYMENT

    # 6.4 守点阶段遇用户提前手退回详情页时直接回退兜底
    early_back_drv = SwipeDriver([unlocked_sku_xml, detail_v2_xml, detail_v2_xml, unlocked_sku_xml, ORDER_CONFIRM_XML, PAYMENT_XML])
    early_back_bot = DamaiU2Bot(
        TicketConfig(city="深圳", date="2026-12-25", price="看台680元", sku_standby=True, preset_users=True, sound_alert=False, calibration_path=""),
        driver=early_back_drv,
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    assert early_back_bot.run().status == RunStatus.REACHED_PAYMENT


def test_recents_pre_trigger_smart_qty_combo_and_reconnect(monkeypatch):
    from damai_appium.clock import ClockSyncResult, ServerClock
    from damai_appium.matcher import get_selected_ticket_count

    # 1. AdbFastTapper.keyevent / keepalive 与 connect_u2 瞬断自动重连
    cmds: list[bytes] = []

    class Conn:
        def send(self, b):
            cmds.append(b)

        def close(self):
            pass

    tapper = device.AdbFastTapper(
        "DEV1",
        tap_cmd="cmd input tap",
        client_factory=lambda: SimpleNamespace(device=lambda serial: SimpleNamespace(shell=lambda _c, stream=True: Conn())),
    )
    assert tapper.keyevent(187) is True
    assert cmds[-1] == b"cmd input keyevent 187 &\n"
    assert tapper.keyevent(4) is True
    assert cmds[-1] == b"cmd input keyevent 4 &\n"
    assert tapper.keepalive() is True
    assert cmds[-1] == b":\n"
    tapper.close()

    conn_calls = {"n": 0}

    class FakeDrv:
        def __init__(self, fail_dump: bool):
            self.fail_dump = fail_dump
            self.jsonrpc = SimpleNamespace(getConfigurator=lambda: {}, setConfigurator=lambda _c: None)
            self.settings = {}

        def implicitly_wait(self, _v):
            pass

        def dump_hierarchy(self, **_kw):
            if self.fail_dump:
                raise ConnectionResetError("Remote end closed connection without response")
            return "<hierarchy />"

    def fake_connect(_serial):
        conn_calls["n"] += 1
        return FakeDrv(fail_dump=(conn_calls["n"] == 1))

    monkeypatch.setattr(device, "pick_device_serial", lambda _s=None: "DEV1")
    monkeypatch.setattr(device.u2, "connect", fake_connect)
    monkeypatch.setattr(device, "AdbFastTapper", lambda _s: SimpleNamespace(probe_and_warmup=lambda: "cmd input tap"))
    reconn_drv = device.connect_u2("DEV1")
    assert conn_calls["n"] == 2
    assert getattr(reconn_drv, "_damai_probe_xml") == "<hierarchy />"

    # 2. ServerClock.wait_until 5s/2s 保活与 -300ms pre_trigger 触发验证
    base_ts = datetime(2030, 1, 1, 11, 59, 54).timestamp()
    sim_t = {"v": base_ts}

    def clk_time():
        return sim_t["v"]

    def clk_mono():
        return sim_t["v"]

    def clk_sleep(s):
        sim_t["v"] += s

    clk = ServerClock(time_fn=clk_time, mono_fn=clk_mono, sleep_fn=clk_sleep)
    clk.last_sync = ClockSyncResult(
        source="mock",
        offset_ms=0.0,
        min_rtt_ms=20.0,
        avg_rtt_ms=20.0,
        uncertainty_ms=10.0,
        samples_count=3,
        recommended_lead_ms=65,
        synced_at_mono=base_ts,
        server_ms_at_anchor=base_ts * 1000.0,
    )
    marks: list[str] = []
    target_dt = datetime(2030, 1, 1, 12, 0, 0)
    clk.wait_until(
        target_dt,
        lead_time_ms=0,
        resync_before_sec=0.0,
        prewarm_callbacks=[(5.0, lambda: marks.append("w5")), (2.0, lambda: marks.append("w2"))],
        pre_trigger_ms=300.0,
        on_pre_trigger=lambda: marks.append("pre300"),
    )
    assert marks == ["w5", "w2", "pre300"]

    # 3. get_selected_ticket_count 与 3 张票智能差值原子连击（1 张 -> 4连击；已填好 3 张 -> 直击确定）
    qty1_sku_xml = """
    <hierarchy rotation="0">
      <node index="0" text="" resource-id="cn.damai:id/project_detail_perform_flowlayout"
            class="android.widget.LinearLayout" package="cn.damai" clickable="false" selected="false"
            checked="false" enabled="true" bounds="[74,342][1142,542]">
        <node index="0" text="2026-12-25" resource-id="" class="android.view.ViewGroup" package="cn.damai"
              clickable="true" selected="true" checked="false" enabled="true" bounds="[74,342][1142,542]" />
      </node>
      <node index="1" text="" resource-id="cn.damai:id/project_detail_perform_price_flowlayout"
            class="android.view.ViewGroup" package="cn.damai" clickable="false" selected="false"
            checked="false" enabled="true" bounds="[74,910][666,1110]">
        <node index="0" text="看台680元" resource-id="" class="android.widget.FrameLayout" package="cn.damai"
              clickable="true" selected="false" checked="false" enabled="true" bounds="[74,910][645,1110]" />
      </node>
      <node index="2" text="1" resource-id="cn.damai:id/tv_num" class="android.widget.TextView"
            package="cn.damai" clickable="false" selected="false" checked="false" enabled="true"
            bounds="[880,2100][950,2180]" />
      <node index="3" text="+" resource-id="cn.damai:id/img_jia" class="android.widget.ImageView"
            package="cn.damai" clickable="true" selected="false" checked="false" enabled="true"
            bounds="[960,2100][1040,2180]" />
      <node index="4" text="¥680" resource-id="cn.damai:id/tv_price" class="android.widget.TextView"
            package="cn.damai" clickable="false" selected="false" checked="false" enabled="true"
            bounds="[100,2420][260,2500]" />
      <node index="5" text="确定" resource-id="cn.damai:id/btn_buy_view" class="android.widget.TextView"
            package="cn.damai" clickable="true" selected="false" checked="false" enabled="true"
            bounds="[756,2402][1142,2556]" />
    </hierarchy>
    """
    qty3_preset_xml = qty1_sku_xml.replace('text="1"', 'text="3"').replace('text="¥680"', 'text="¥2040"')
    assert get_selected_ticket_count(parse_hierarchy_xml(qty1_sku_xml)) == 1
    assert get_selected_ticket_count(parse_hierarchy_xml(qty3_preset_xml)) == 3
    qty2_adj_xml = qty1_sku_xml.replace('resource-id="cn.damai:id/tv_num"', 'resource-id=""').replace('text="1"', 'text="2"')
    assert get_selected_ticket_count(parse_hierarchy_xml(qty2_adj_xml)) == 2
    assert get_selected_ticket_count([]) == 1

    seq_calls: list[list[tuple[int, int]]] = []
    key_calls: list[int] = []

    class ComboStubTapper:
        tap_cmd = "cmd input tap"

        def tap(self, x, y):
            return True

        def tap_sequence(self, pts, gap_sec=0.0):
            seq_calls.append(list(pts))
            return True

        def keyevent(self, code):
            key_calls.append(code)
            return True

        def keepalive(self):
            return True

        def close(self):
            pass

    class Combo3Driver(FakeU2Driver):
        def __init__(self, pages):
            super().__init__(pages)
            self._damai_fast_tapper = ComboStubTapper()
            self.app_started = 0

        def app_start(self, pkg, stop=False):
            self.app_started += 1

    # 3.1 当前1张、买3张 -> 一次发出 [票档, 加号, 加号, 确定] 4连击，且确认页首帧抢跑提交
    d_3a = Combo3Driver([qty1_sku_xml, qty1_sku_xml, ORDER_CONFIRM_XML, PAYMENT_XML])
    bot_3a = DamaiU2Bot(
        TicketConfig(
            city="深圳",
            date="2026-12-25",
            price="看台680元",
            price_index=0,
            users=["U1", "U2", "U3"],
            blind_turbo=True,
            preset_users=True,
            humanize_tap=False,
            sound_alert=False,
            calibration_path="",
        ),
        driver=d_3a,
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    res_3a = bot_3a.run()
    assert res_3a.status == RunStatus.REACHED_PAYMENT
    assert res_3a.metrics.get("order_fast_commit") is True
    assert len(seq_calls[-1]) == 4
    assert seq_calls[-1] == [(359, 1010), (1000, 2140), (1000, 2140), (949, 2479)]

    # 3.2 大麦攻略已带出 3 张且底部金额 2040 匹配 -> 跳过选票和加号，直接点击确定 [(949, 2479)]
    seq_calls.clear()
    d_3b = Combo3Driver([qty3_preset_xml, qty3_preset_xml, ORDER_CONFIRM_XML, PAYMENT_XML])
    bot_3b = DamaiU2Bot(
        TicketConfig(
            city="深圳",
            date="2026-12-25",
            price="看台680元",
            price_index=0,
            users=["U1", "U2", "U3"],
            blind_turbo=True,
            preset_users=True,
            humanize_tap=False,
            sound_alert=False,
            calibration_path="",
        ),
        driver=d_3b,
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    res_3b = bot_3b.run()
    assert res_3b.status == RunStatus.REACHED_PAYMENT
    assert seq_calls[-1] == [(949, 2479)]

    # 4. --sku-standby + start_time 完整触发 -300ms 预切最近任务(187) -> 免 BACK(4) 直接拉回大麦前台
    key_calls.clear()
    launcher_xml = '<hierarchy rotation="0"><node index="0" package="com.android.launcher" bounds="[0,0][1216,2640]" /></hierarchy>'
    d_st = Combo3Driver([qty1_sku_xml, launcher_xml, launcher_xml, qty1_sku_xml, ORDER_CONFIRM_XML, PAYMENT_XML])
    bot_st = DamaiU2Bot(
        TicketConfig(
            city="深圳",
            date="2026-12-25",
            price="看台680元",
            price_index=0,
            users=["U1"],
            sku_standby=True,
            blind_turbo=True,
            preset_users=True,
            start_time="2099-01-01 00:00:00",
            sync_server_time=True,
            humanize_tap=False,
            sound_alert=False,
            calibration_path="",
        ),
        driver=d_st,
        clock=clk,
        time_fn=lambda: sim_t["v"],
        mono_fn=lambda: sim_t["v"],
        sleep_fn=clk_sleep,
        debug_dump_path=None,
    )
    sim_t["v"] = datetime(2098, 12, 31, 23, 59, 54).timestamp()

    def fake_clk_sync(**_kw):
        res_sync = ClockSyncResult(
            source="mock",
            offset_ms=0.0,
            min_rtt_ms=20.0,
            avg_rtt_ms=20.0,
            uncertainty_ms=10.0,
            samples_count=3,
            recommended_lead_ms=65,
            synced_at_mono=sim_t["v"],
            server_ms_at_anchor=sim_t["v"] * 1000.0,
        )
        clk.last_sync = res_sync
        return res_sync

    monkeypatch.setattr(clk, "sync", fake_clk_sync)
    fake_clk_sync()
    res_st = bot_st.run()
    assert res_st.status == RunStatus.REACHED_PAYMENT
    assert 187 in key_calls and 4 not in key_calls
    assert d_st.app_started == 1


def test_order_confirm_with_payment_words_not_confused_and_alipay_package_wins():
    """确认订单页携带支付方式文字时绝不误判为付款页，跨 App 支付宝包名与 F-10012 限流准确识别。"""
    order_with_pay_text = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" text="确认订单" package="cn.damai" bounds="[100,100][500,180]" />
        <node index="1" text="选择支付方式：支付宝支付 / 微信支付" package="cn.damai" bounds="[100,900][1000,980]" />
        <node index="2" text="立即提交" resource-id="cn.damai:id/submit_order" package="cn.damai" clickable="true" enabled="true" bounds="[700,2400][1150,2550]" />
      </node>
    </hierarchy>"""
    assert detect_page_state(parse_hierarchy_xml(order_with_pay_text)) == PageState.ORDER_CONFIRM_PAGE

    alipay_xml = """<hierarchy rotation="0">
      <node index="0" package="com.eg.android.AlipayGphone" text="" bounds="[0,0][1216,2640]" />
    </hierarchy>"""
    assert detect_page_state(parse_hierarchy_xml(alipay_xml)) == PageState.PAYMENT_PAGE

    wechat_pay_xml = """<hierarchy rotation="0">
      <node index="0" package="com.tencent.mm" text="确认支付 ¥680.00" bounds="[0,0][1216,2640]" />
    </hierarchy>"""
    assert detect_page_state(parse_hierarchy_xml(wechat_pay_xml)) == PageState.PAYMENT_PAGE

    f10012_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" text="F-10012-01-16-001::亲，同一时间下单人数过多，建议您稍后再试" bounds="[100,800][1100,980]" />
      <node index="1" package="cn.damai" text="继续尝试" clickable="true" enabled="true" bounds="[300,1100][900,1220]" />
    </hierarchy>"""
    assert detect_page_state(parse_hierarchy_xml(f10012_xml)) == PageState.CONGESTION_DIALOG

    theme_notice_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" text="重要购票须知" bounds="[100,800][1100,950]" />
      <node index="1" package="cn.damai" resource-id="cn.damai:id/damai_theme_dialog_confirm_btn" text="确认并知悉" clickable="true" enabled="true" bounds="[300,1200][900,1320]" />
    </hierarchy>"""
    assert detect_page_state(parse_hierarchy_xml(theme_notice_xml)) == PageState.NOTICE_DIALOG


def test_attendee_checkbox_prevents_uncheck_and_clicks_row_checkbox():
    """观演人勾选识别同行 checkbox：已预勾绝不反选，未勾则精准点选 checkbox 坐标。"""
    from damai_appium.matcher import find_attendee_checkbox_state

    order_checkbox_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" resource-id="cn.damai:id/recycler_main" bounds="[0,0][1216,2640]">
        <node index="0" text="实名观演人" package="cn.damai" bounds="[40,300][400,360]" />
        <node index="1" text="Attendee1" resource-id="cn.damai:id/text_name" package="cn.damai" checked="false" bounds="[60,420][400,480]" />
        <node index="2" text="" resource-id="cn.damai:id/checkbox" class="android.widget.CheckBox" package="cn.damai" checked="true" clickable="true" enabled="true" bounds="[1060,420][1140,480]" />
        <node index="3" text="Attendee2" resource-id="cn.damai:id/text_name" package="cn.damai" checked="false" bounds="[60,540][400,600]" />
        <node index="4" text="" resource-id="cn.damai:id/checkbox" class="android.widget.CheckBox" package="cn.damai" checked="false" clickable="true" enabled="true" bounds="[1060,540][1140,600]" />
        <node index="5" text="立即提交" resource-id="cn.damai:id/submit_order" package="cn.damai" clickable="true" enabled="true" bounds="[700,2400][1150,2550]" />
      </node>
    </hierarchy>"""
    nodes = parse_hierarchy_xml(order_checkbox_xml)
    u1_node = next(n for n in nodes if n.text == "Attendee1")
    u2_node = next(n for n in nodes if n.text == "Attendee2")
    chk1, cb1 = find_attendee_checkbox_state(nodes, u1_node)
    chk2, cb2 = find_attendee_checkbox_state(nodes, u2_node)
    assert chk1 is True and cb1 is not None and cb1.center == (1100, 450)
    assert chk2 is False and cb2 is not None and cb2.center == (1100, 570)

    drv = FakeU2Driver([order_checkbox_xml, order_checkbox_xml, order_checkbox_xml, PAYMENT_XML])
    bot = DamaiU2Bot(
        TicketConfig(
            price="看台680元",
            price_index=0,
            users=["Attendee1", "Attendee2"],
            humanize_tap=False,
            sound_alert=False,
            calibration_path="",
        ),
        driver=drv,
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    res = bot.run()
    assert res.status == RunStatus.REACHED_PAYMENT
    # 不应点击 Attendee1 或其 checkbox(1100, 450)，应点击 Attendee2 的 checkbox(1100, 570) 与提交(925, 2475)
    assert (1100, 450) not in drv.clicks
    assert (230, 450) not in drv.clicks
    assert (1100, 570) in drv.clicks
    assert (925, 2475) in drv.clicks
    assert any("防反选" in s and "Attendee1" in s for s in res.steps)


def test_toast_rate_limit_smart_backoff_retry_and_hard_stop():
    """纯 Toast 限流停在确认页时智能退避补点；遇售罄或缺少观演人硬错误立即止损。"""
    order_stay_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" text="确认订单" package="cn.damai" bounds="[100,100][500,180]" />
        <node index="1" text="立即提交" resource-id="cn.damai:id/submit_order" package="cn.damai" clickable="true" enabled="true" bounds="[700,2400][1150,2550]" />
      </node>
    </hierarchy>"""
    alipay_xml = '<hierarchy rotation="0"><node index="0" package="com.eg.android.AlipayGphone" bounds="[0,0][1216,2640]" /></hierarchy>'

    clock_t = {"v": 100.0}

    def fake_sleep(sec: float) -> None:
        clock_t["v"] += max(sec, 0.25)

    drv = FakeU2Driver(
        [
            order_stay_xml,
            order_stay_xml,
            order_stay_xml,
            order_stay_xml,
            order_stay_xml,
            order_stay_xml,
            order_stay_xml,
            alipay_xml,
        ]
    )
    bot = DamaiU2Bot(
        TicketConfig(
            price="看台680元",
            preset_users=True,
            humanize_tap=False,
            sound_alert=False,
            congestion_retry_seconds=5.0,
            calibration_path="",
        ),
        driver=drv,
        sleep_fn=fake_sleep,
        time_fn=lambda: clock_t["v"],
        mono_fn=lambda: clock_t["v"],
        debug_dump_path=None,
    )
    res = bot.run()
    assert res.status == RunStatus.REACHED_PAYMENT
    assert res.metrics.get("toast_submit_retries", 0) >= 1

    # 2. 硬止损：提交后确认页出现“当前票档已售罄” -> 立即退出返回 SOLD_OUT
    sold_out_order_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" text="确认订单" package="cn.damai" bounds="[100,100][500,180]" />
        <node index="1" text="当前票档已售罄" package="cn.damai" bounds="[100,800][800,880]" />
        <node index="2" text="立即提交" resource-id="cn.damai:id/submit_order" package="cn.damai" clickable="true" enabled="true" bounds="[700,2400][1150,2550]" />
      </node>
    </hierarchy>"""
    bot_so = DamaiU2Bot(
        TicketConfig(price="看台680元", preset_users=True, max_retries=1, sound_alert=False, calibration_path=""),
        driver=FakeU2Driver([order_stay_xml, order_stay_xml, sold_out_order_xml]),
        sleep_fn=fake_sleep,
        time_fn=lambda: clock_t["v"],
        mono_fn=lambda: clock_t["v"],
        debug_dump_path=None,
    )
    res_so = bot_so.run()
    assert res_so.status == RunStatus.SOLD_OUT

    # 3. 硬止损：提交后确认页提示“请先选择观演人” -> 立即中止返回 FAILED
    missing_viewer_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" text="确认订单" package="cn.damai" bounds="[100,100][500,180]" />
        <node index="1" text="请先选择观演人" package="cn.damai" bounds="[100,800][800,880]" />
        <node index="2" text="立即提交" resource-id="cn.damai:id/submit_order" package="cn.damai" clickable="true" enabled="true" bounds="[700,2400][1150,2550]" />
      </node>
    </hierarchy>"""
    bot_err = DamaiU2Bot(
        TicketConfig(price="看台680元", preset_users=True, max_retries=1, sound_alert=False, calibration_path=""),
        driver=FakeU2Driver([order_stay_xml, order_stay_xml, missing_viewer_xml]),
        sleep_fn=fake_sleep,
        time_fn=lambda: clock_t["v"],
        mono_fn=lambda: clock_t["v"],
        debug_dump_path=None,
    )
    res_err = bot_err.run()
    assert res_err.status == RunStatus.FAILED and "请先选择观演人" in res_err.message


def test_activity_watcher_parsing_wait_and_clean_stop():
    """ActivityWatcher 兼容 Android 17 events/传统 system 日志解析、零轮询唤醒及安全停止。"""
    import io
    import threading
    from damai_appium.activity_watcher import ActivityWatcher, parse_logcat_activity_line

    # 1. 解析各格式日志
    assert parse_logcat_activity_line(
        "I/wm_create_activity( 5209): [0,37803773,12761,cn.damai/.commonbusiness.seatbiz.sku.qilin.ui.NcovSkuActivity,NULL,NULL,NULL,603979776]"
    ) == ("started", "cn.damai", "NcovSkuActivity")
    assert parse_logcat_activity_line(
        "I/wm_on_resume_called( 1374): [37803773,cn.damai.commonbusiness.seatbiz.sku.qilin.ui.NcovSkuActivity,RESUME_ACTIVITY,1]"
    ) == ("resumed", "cn.damai.commonbusiness.seatbiz.sku.qilin.ui", "NcovSkuActivity")
    assert parse_logcat_activity_line(
        "I/wm_activity_launch_time( 5209): [0,37803773,cn.damai/.trade.order.DmOrderActivity,88]"
    ) == ("displayed", "cn.damai", "DmOrderActivity")
    assert parse_logcat_activity_line(
        "I/ActivityTaskManager( 1000): START u0 {act=android.intent.action.VIEW cmp=cn.damai/.trade.order.DmOrderActivity}"
    ) == ("started", "cn.damai", "DmOrderActivity")
    assert parse_logcat_activity_line(
        "I/ActivityTaskManager( 1000): Displayed com.eg.android.AlipayGphone/.FastStartActivity: +120ms"
    ) == ("displayed", "com.eg.android.AlipayGphone", "FastStartActivity")
    assert parse_logcat_activity_line("D/Noise( 100): nothing here") is None

    # 2. 伪造异步流验证 wait_for 零轮询唤醒 + stop() 清理
    class FakeProc:
        def __init__(self, lines: list[str]):
            self.stdout = io.StringIO("\n".join(lines) + "\n")
            self.terminated = False

        def terminate(self):
            self.terminated = True

        def wait(self, timeout=None):
            return 0

        def kill(self):
            self.terminated = True

    proc_holder = {}

    def make_proc():
        p = FakeProc(
            [
                "I/wm_create_activity( 5209): [0,1,1,cn.damai/.NcovSkuActivity,NULL]",
                "I/wm_activity_launch_time( 5209): [0,1,cn.damai/.NcovSkuActivity,42]",
                "I/wm_on_resume_called( 5209): [2,com.eg.android.AlipayGphone.PayActivity,RESUME_ACTIVITY,1]",
            ]
        )
        proc_holder["p"] = p
        return p

    watcher = ActivityWatcher("FAKE", adb_exe="adb.exe", popen_factory=make_proc)
    assert watcher.start() is True
    ev_sku = watcher.wait_for(("NcovSkuActivity",), kinds=("displayed",), timeout=1.0)
    assert ev_sku is not None and ev_sku.activity == "NcovSkuActivity"
    assert watcher.has_seen(("AlipayGphone",), kinds=("resumed",)) is not None
    assert watcher.wait_for(("NonExistent",), timeout=0.02) is None
    watcher.stop()
    assert proc_holder["p"].terminated is True
    assert watcher.running is False

    # 启动异常应优雅降级为 False
    bad_watcher = ActivityWatcher("FAKE", adb_exe="adb.exe", popen_factory=lambda: (_ for _ in ()).throw(OSError("no adb")))
    assert bad_watcher.start() is False
    assert bad_watcher.running is False

    # 测试默认 _spawn 调用真实 subprocess.Popen 构造与参数拼装
    spawned_cmds: list[list[str]] = []

    def fake_popen(cmd, **_kwargs):
        spawned_cmds.append(cmd)
        return FakeProc(["I/wm_on_resume_called( 1): [1,cn.damai.commonbusiness.seatbiz.sku.qilin.ui.NcovSkuActivity,RESUME_ACTIVITY,1]"])

    monkeypatch = None
    import subprocess
    orig_popen = subprocess.Popen
    subprocess.Popen = fake_popen  # type: ignore[assignment]
    try:
        sp_watcher = ActivityWatcher("SER123", adb_exe="adb.exe")
        assert sp_watcher.start() is True
        ev_sp = sp_watcher.wait_for(("NcovSkuActivity",), kinds=("resumed",), timeout=1.0)
        assert ev_sp is not None and ev_sp.activity == "NcovSkuActivity"
        assert sp_watcher.wait_for(("NcovSkuActivity",), kinds=("resumed",), timeout=0.0) is not None
        assert sp_watcher.has_seen(("NcovSkuActivity",), since=sp_watcher.now() + 999.0) is None
        sp_watcher.stop()
        assert spawned_cmds and "-b" in spawned_cmds[0] and "events" in spawned_cmds[0]
    finally:
        subprocess.Popen = orig_popen  # type: ignore[assignment]


def test_probe_device_timing_and_auto_tune_lead_time_and_clock_drift_warn(monkeypatch, capsys):
    """验证 ADB 单程延迟与手机时钟偏差探测、自动微调提前量、时钟预警及 bot 零轮询注入。"""
    from damai_appium import cli
    from damai_appium.activity_watcher import ActivityEvent
    from damai_appium.clock import ClockSyncResult, ServerClock
    from damai_appium.device import DeviceTimingProbe, probe_device_timing

    # 1. probe_device_timing 测试（含 $EPOCHREALTIME 缺失回退 date +%s.%N）
    class FakeShellDev:
        def __init__(self, responses):
            self._responses = list(responses)

        def shell(self, cmd):
            return self._responses.pop(0) if self._responses else ""

    class FakeClient:
        def __init__(self, responses):
            self.dev = FakeShellDev(responses)

        def device(self, serial=None):
            return self.dev

    sim_m = {"t": 100.0}

    def adv_mono():
        sim_m["t"] += 0.016  # 每次调用推进 16ms -> 往返 16ms -> 单程 8ms
        return sim_m["t"]

    probe = probe_device_timing(
        "FAKE",
        samples=2,
        client_factory=lambda: FakeClient(["", "1796227547.500\n", "1796227547.500\n"]),
        time_fn=lambda: 1796227547.200,  # 手机快本机 300ms
        mono_fn=adv_mono,
    )
    assert probe is not None
    assert probe.min_rtt_ms == 16.0
    assert probe.oneway_ms == 8.0
    assert probe.phone_offset_vs_local_ms == 300.0

    # 2. main_clock 展示 ADB 延迟与手机偏差预警
    fake_sync = ClockSyncResult(
        source="mock-mtop",
        offset_ms=-50.0,
        min_rtt_ms=20.0,
        avg_rtt_ms=22.0,
        uncertainty_ms=10.0,
        samples_count=6,
        recommended_lead_ms=65,
        synced_at_mono=10.0,
        server_ms_at_anchor=1796227547000.0,
    )
    monkeypatch.setattr(ServerClock, "sync", lambda self, samples=6, warmup=1: fake_sync)
    monkeypatch.setattr(cli, "pick_device_serial", lambda: "FAKE_DEV")
    monkeypatch.setattr(
        cli,
        "probe_device_timing",
        lambda _s: DeviceTimingProbe(min_rtt_ms=16.0, oneway_ms=8.0, phone_offset_vs_local_ms=250.0),
    )
    assert cli.main_clock(["--samples", "3"]) == 0
    out_clock = capsys.readouterr().out
    assert "ADB 通道延迟" in out_clock
    assert "300.0 ms" in out_clock and "80ms" in out_clock

    # 3. wait_until_start_time：未设 lead_time_explicit 自动微调 + 偏差>150ms 预警 + 注入 ActivityWatcher 零轮询唤醒
    captured_leads: list[int] = []
    cur_t = {"v": datetime(2098, 12, 31, 23, 59, 55).timestamp()}

    class StubClock:
        def sync(self, **_kw):
            return fake_sync

        def wait_until(self, target_dt, lead_time_ms=80, **_kw):
            captured_leads.append(lead_time_ms)
            cur_t["v"] = target_dt.timestamp()
            return 0.5

    class StubWatcher:
        def __init__(self):
            self.running = True
            self.waits: list[tuple[str, ...]] = []
            self.stopped = False

        def now(self):
            return cur_t["v"]

        def wait_for(self, markers, kinds=("displayed", "resumed"), timeout=0.5, since=None):
            self.waits.append(markers)
            return ActivityEvent(mono_ts=cur_t["v"], kind="resumed", package="cn.damai", activity=markers[0])

        def has_seen(self, markers, kinds=("displayed", "resumed", "started"), since=None):
            if "AlipayGphone" in markers:
                return ActivityEvent(mono_ts=cur_t["v"], kind="resumed", package="com.eg.android.AlipayGphone", activity="PayActivity")
            return None

        def stop(self):
            self.stopped = True

    detail_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" text="即将开抢" resource-id="cn.damai:id/trade_project_detail_purchase_status_bar_container_fl" clickable="true" enabled="true" bounds="[500,2400][1150,2550]" />
      </node>
    </hierarchy>"""
    sku_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" bounds="[0,700][1216,1200]">
          <node index="0" text="看台680元" clickable="true" enabled="true" bounds="[60,720][360,820]" />
        </node>
        <node index="1" text="确定" resource-id="cn.damai:id/btn_buy_view" clickable="true" enabled="true" bounds="[700,2400][1150,2550]" />
      </node>
    </hierarchy>"""
    order_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" text="确认订单" bounds="[100,100][500,180]" />
        <node index="1" text="立即提交" resource-id="cn.damai:id/submit_order" clickable="true" enabled="true" bounds="[700,2400][1150,2550]" />
      </node>
    </hierarchy>"""

    stub_watcher = StubWatcher()
    drv = FakeU2Driver([detail_xml, detail_xml, sku_xml, order_xml, order_xml])
    bot_auto = DamaiU2Bot(
        TicketConfig(
            price="看台680元",
            price_index=0,
            start_time="2099-01-01 00:00:00",
            sync_server_time=True,
            lead_time_explicit=False,
            preset_users=True,
            sound_alert=False,
            calibration_path="",
        ),
        driver=drv,
        clock=StubClock(),
        sleep_fn=lambda s: cur_t.__setitem__("v", cur_t["v"] + max(s, 0.05)),
        time_fn=lambda: cur_t["v"],
        mono_fn=lambda: cur_t["v"],
        debug_dump_path=None,
        activity_watcher=stub_watcher,
        timing_probe_fn=lambda _s: DeviceTimingProbe(min_rtt_ms=16.0, oneway_ms=8.0, phone_offset_vs_local_ms=250.0),
    )
    res_auto = bot_auto.run()
    assert res_auto.status == RunStatus.REACHED_PAYMENT
    # countdown 态下仅覆盖 ADB 单程延迟：max(10, min(35, round(8.0))) = 10ms
    assert captured_leads == [10]
    assert res_auto.metrics.get("effective_lead_ms") == 10
    assert res_auto.metrics.get("phone_clock_drift_ms") == 300.0
    assert res_auto.metrics.get("logcat_wakes", 0) >= 2
    assert any("时钟偏差" in s for s in res_auto.steps)
    # 外部注入的 watcher 不由 bot 负责 stop
    assert stub_watcher.stopped is False

    # 4. 手传 lead_time_explicit=True 时严格尊重指定 lead_time_ms
    captured_leads.clear()
    cur_t["v"] = datetime(2098, 12, 31, 23, 59, 55).timestamp()
    bot_explicit = DamaiU2Bot(
        TicketConfig(
            price="看台680元",
            price_index=0,
            start_time="2099-01-01 00:00:00",
            sync_server_time=True,
            lead_time_ms=123,
            lead_time_explicit=True,
            preset_users=True,
            sound_alert=False,
            calibration_path="",
        ),
        driver=FakeU2Driver([detail_xml, detail_xml, sku_xml, order_xml, order_xml]),
        clock=StubClock(),
        sleep_fn=lambda s: cur_t.__setitem__("v", cur_t["v"] + max(s, 0.05)),
        time_fn=lambda: cur_t["v"],
        mono_fn=lambda: cur_t["v"],
        debug_dump_path=None,
        activity_watcher=StubWatcher(),
        timing_probe_fn=lambda _s: DeviceTimingProbe(min_rtt_ms=16.0, oneway_ms=8.0, phone_offset_vs_local_ms=0.0),
    )
    bot_explicit.run()
    assert captured_leads == [123]


def test_preset_strategy_first_frame_fast_path_and_known_date_index_skips_ocr(monkeypatch):
    """验证攻略预选满 3 张第 0 帧直冲，以及已知 date_index 在视口外时 0ms 上滑且不跑 OCR。"""
    # 1. 选票页第 0 帧：抢票攻略已带出 3 张且底部总价匹配，0ms 直接单点确定（不点场次/票档/加号）
    preset_sku_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" resource-id="cn.damai:id/project_detail_perform_flowlayout" bounds="[0,900][1216,1500]">
          <node index="4" clickable="true" enabled="true" bounds="[74,900][1142,1100]" />
          <node index="5" clickable="true" enabled="true" bounds="[74,1120][1142,1320]" />
        </node>
        <node index="1" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" bounds="[0,1600][1216,1900]">
          <node index="0" text="看台680元" clickable="true" enabled="true" bounds="[74,1620][580,1760]" />
        </node>
        <node index="2" text="3" resource-id="cn.damai:id/tv_num" bounds="[860,2100][920,2160]" />
        <node index="3" text="+" resource-id="cn.damai:id/img_jia" clickable="true" enabled="true" bounds="[940,2100][1000,2160]" />
        <node index="4" text="2040" resource-id="cn.damai:id/tv_price" bounds="[100,2420][260,2500]" />
        <node index="5" text="确定" resource-id="cn.damai:id/btn_buy_view" clickable="true" enabled="true" bounds="[700,2400][1150,2550]" />
      </node>
    </hierarchy>"""
    confirm_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" text="确认订单" bounds="[100,100][400,180]" />
        <node index="1" text="立即提交" resource-id="cn.damai:id/submit_order" clickable="true" enabled="true" bounds="[700,2400][1150,2550]" />
      </node>
    </hierarchy>"""

    class NoSwipeOcrDriver(FakeU2Driver):
        def swipe(self, *_args, **_kwargs):
            raise AssertionError("攻略已满 3 张第 0 帧直冲时不应该再滑动")

        def screenshot(self):
            raise AssertionError("攻略已满 3 张第 0 帧直冲时不应该截屏 OCR")

    drv_fast = NoSwipeOcrDriver([preset_sku_xml, preset_sku_xml, confirm_xml, PAYMENT_XML])
    cfg_fast = TicketConfig(
        city="深圳",
        date="2026-12-27",
        date_index=2,
        price="看台680元",
        users=["Attendee1", "Attendee2", "Attendee3"],
        blind_turbo=True,
        preset_users=True,
        humanize_tap=False,
        sound_alert=False,
        calibration_path="",
    )
    res_fast = DamaiU2Bot(cfg_fast, driver=drv_fast, sleep_fn=lambda _: None, debug_dump_path=None).run()
    assert res_fast.status == RunStatus.REACHED_PAYMENT
    # 仅点确定 (925, 2475) 与 提交 (925, 2475)，未点加号 (970, 2130)
    assert (970, 2130) not in drv_fast.clicks
    assert (925, 2475) in drv_fast.clicks

    # 2. 已知 date_index=2 且当前仅露出 index=4,5 时，先 0ms 上滑找回 index=2，绝不触发 OCR
    bottom_view_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" resource-id="cn.damai:id/project_detail_perform_flowlayout" bounds="[0,980][1216,1420]">
          <node index="4" clickable="true" enabled="true" bounds="[74,984][1142,1184]" />
          <node index="5" clickable="true" enabled="true" bounds="[74,1184][1142,1384]" />
        </node>
        <node index="1" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" bounds="[0,2350][1216,2584]">
          <node index="0" text="看台680元" clickable="true" enabled="true" bounds="[74,2352][645,2552]" />
        </node>
      </node>
    </hierarchy>"""
    top_view_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" resource-id="cn.damai:id/project_detail_perform_flowlayout" bounds="[0,900][1216,2100]">
          <node index="0" clickable="true" enabled="true" bounds="[74,900][1142,1100]" />
          <node index="1" clickable="true" enabled="true" bounds="[74,1100][1142,1300]" />
          <node index="2" clickable="true" enabled="true" bounds="[74,1300][1142,1500]" />
          <node index="3" clickable="true" enabled="true" bounds="[74,1500][1142,1700]" />
        </node>
        <node index="1" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" bounds="[0,2150][1216,2580]">
          <node index="0" text="看台680元" clickable="true" enabled="true" bounds="[74,2180][645,2320]" />
        </node>
        <node index="2" text="确定" resource-id="cn.damai:id/btn_buy_view" clickable="true" enabled="true" bounds="[700,2400][1150,2550]" />
      </node>
    </hierarchy>"""

    class ScrollDateDriver(FakeU2Driver):
        def __init__(self):
            super().__init__([bottom_view_xml, bottom_view_xml, top_view_xml, top_view_xml, confirm_xml, PAYMENT_XML])
            self.swipes: list[tuple[int, int, int, int]] = []

        def swipe(self, sx, sy, ex, ey, duration=0.12):
            self.swipes.append((sx, sy, ex, ey))

        def screenshot(self):
            raise AssertionError("已知 date_index 且上滑即可见时不得触发 screenshot OCR")

    drv_scroll = ScrollDateDriver()
    cfg_scroll = TicketConfig(
        city="深圳",
        date="2026-12-27",
        date_index=2,
        price="看台680元",
        price_index=0,
        users=["Attendee1"],
        blind_turbo=False,
        preset_users=True,
        sku_standby=False,
        humanize_tap=False,
        sound_alert=False,
        calibration_path="",
    )
    res_scroll = DamaiU2Bot(cfg_scroll, driver=drv_scroll, sleep_fn=lambda _: None, debug_dump_path=None).run()
    assert res_scroll.status == RunStatus.REACHED_PAYMENT
    assert len(drv_scroll.swipes) >= 1
    assert (608, 1400) in drv_scroll.clicks


def test_six_session_price_scroll_blind_guard_calibration_and_watch_timer(tmp_path, monkeypatch):
    """验证 6 场挤压票档下滑、盲打防错位旧坐标、下滑校准及定时转监控计时重置。"""
    from damai_appium import calibration

    # 1. 选票页票档与加号被 6 个场次挤在底边时，自动下滑露出完整票档并完成 3 张购买
    squeezed_sku_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" resource-id="cn.damai:id/project_detail_perform_flowlayout" bounds="[0,984][1216,2184]">
          <node index="0" clickable="true" enabled="true" bounds="[74,984][1142,1184]" />
          <node index="1" clickable="true" enabled="true" bounds="[74,1184][1142,1384]" />
          <node index="2" selected="true" clickable="true" enabled="true" bounds="[74,1384][1142,1584]" />
          <node index="3" clickable="true" enabled="true" bounds="[74,1584][1142,1784]" />
          <node index="4" clickable="true" enabled="true" bounds="[74,1784][1142,1984]" />
          <node index="5" clickable="true" enabled="true" bounds="[74,1984][1142,2184]" />
        </node>
        <node index="1" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" bounds="[0,2352][1216,2584]">
          <node index="0" text="内场1680元" clickable="true" enabled="true" bounds="[74,2352][645,2552]" />
          <node index="1" text="看台980元" clickable="true" enabled="true" bounds="[74,2552][647,2584]" />
        </node>
      </node>
    </hierarchy>"""
    scrolled_sku_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" resource-id="cn.damai:id/project_detail_perform_flowlayout" bounds="[0,400][1216,900]">
          <node index="2" selected="true" clickable="true" enabled="true" bounds="[74,400][1142,600]" />
        </node>
        <node index="1" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" bounds="[0,950][1216,1700]">
          <node index="0" text="内场1680元" clickable="true" enabled="true" bounds="[74,980][580,1120]" />
          <node index="1" text="看台980元" clickable="true" enabled="true" bounds="[620,980][1120,1120]" />
          <node index="2" text="看台680元" clickable="true" enabled="true" bounds="[74,1160][580,1300]" />
        </node>
        <node index="2" text="1" resource-id="cn.damai:id/tv_num" bounds="[860,1800][920,1860]" />
        <node index="3" text="+" resource-id="cn.damai:id/img_jia" clickable="true" enabled="true" bounds="[940,1800][1000,1860]" />
        <node index="4" text="确定" resource-id="cn.damai:id/btn_buy_view" clickable="true" enabled="true" bounds="[700,2400][1150,2550]" />
      </node>
    </hierarchy>"""
    confirm_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" text="确认订单" bounds="[100,100][400,180]" />
        <node index="1" text="立即提交" resource-id="cn.damai:id/submit_order" clickable="true" enabled="true" bounds="[700,2400][1150,2550]" />
      </node>
    </hierarchy>"""

    # 预先写入一条旧的错位 price_xy=(360, 1410)（正处于场次区内）验证盲打不会误点它，而是下滑后点 (327, 1230)
    cal_file = tmp_path / "cal_6_sessions.json"
    calibration.save_calibration_profile(
        calibration.CalibrationProfile(
            show_key="汪苏泷|深圳",
            city="深圳",
            date="2026-12-27",
            date_index=2,
            price="看台680元",
            price_index=2,
            date_xy=(608, 1484),
            price_xy=(360, 1410),
            confirm_xy=(925, 2475),
        ),
        path=cal_file,
    )

    class SqueezedPriceDriver(FakeU2Driver):
        def __init__(self):
            super().__init__([squeezed_sku_xml, squeezed_sku_xml, scrolled_sku_xml, confirm_xml, PAYMENT_XML])
            self.swipes: list[tuple[int, int, int, int]] = []

        def swipe(self, sx, sy, ex, ey, duration=0.12):
            self.swipes.append((sx, sy, ex, ey))

    drv_sq = SqueezedPriceDriver()
    cfg_sq = TicketConfig(
        keyword="汪苏泷",
        city="深圳",
        date="2026-12-27",
        price="看台680元",
        users=["Attendee1", "Attendee2", "Attendee3"],
        blind_turbo=True,
        preset_users=True,
        sku_standby=False,
        humanize_tap=False,
        sound_alert=False,
        calibration_path=str(cal_file),
    )
    res_sq = DamaiU2Bot(cfg_sq, driver=drv_sq, sleep_fn=lambda _: None, debug_dump_path=None).run()
    assert res_sq.status == RunStatus.REACHED_PAYMENT
    assert len(drv_sq.swipes) == 1
    assert (360, 1410) not in drv_sq.clicks
    assert (327, 1230) in drv_sq.clicks
    assert drv_sq.clicks.count((970, 1830)) == 2  # 从 1 张加到 3 张需点 2 次 +

    # 2. 离线校准在票档被挤底时自动下滑并保存真实 price_index=2 与 plus_xy
    cal_out = tmp_path / "cal_out.json"
    monkeypatch.setattr(
        calibration,
        "load_config",
        lambda _p=None: TicketConfig(keyword="汪苏泷", city="深圳", date="2026-12-27", date_index=2, price="看台680元"),
    )

    class CalSwipeDriver(FakeU2Driver):
        def __init__(self):
            super().__init__([squeezed_sku_xml, scrolled_sku_xml])
            self.swipes = 0

        def swipe(self, *_args, **_kwargs):
            self.swipes += 1

    drv_cal = CalSwipeDriver()
    assert calibration.run_calibrate(calibration_path=cal_out, driver=drv_cal) == 0
    assert drv_cal.swipes == 1
    saved_p = calibration.load_calibration_store(cal_out)["汪苏泷|深圳"]
    assert saved_p.date_index == 2
    assert saved_p.price_index == 2
    assert saved_p.plus_xy == (970, 1830)

    # 3. 定时开抢 + --watch 联动：倒计时等待时间不计入 watch_max_minutes
    cur_t = {"v": 100.0}
    detail_soldout_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" text="缺货登记" resource-id="cn.damai:id/trade_project_detail_purchase_status_bar_container_fl" clickable="true" enabled="false" bounds="[500,2400][1150,2550]" />
      </node>
    </hierarchy>"""

    class WatchAfterScheduleBot(DamaiU2Bot):
        def wait_until_start_time(self, *, steps=None, metrics=None):
            # 模拟等待了 120 秒直到开抢（超过 watch_max_minutes=1 分钟）
            cur_t["v"] += 120.0

    def adv_sleep(sec: float) -> None:
        cur_t["v"] += max(sec, 0.1)

    watch_bot = WatchAfterScheduleBot(
        TicketConfig(
            start_time="2099-01-01 13:00:00",
            watch_mode=True,
            watch_interval_sec=10.0,
            watch_max_minutes=1.0,
            sound_alert=False,
            calibration_path="",
        ),
        driver=FakeU2Driver([detail_soldout_xml] * 20),
        sleep_fn=adv_sleep,
        time_fn=lambda: cur_t["v"],
        mono_fn=lambda: cur_t["v"],
        debug_dump_path=None,
    )
    res_watch = watch_bot.run()
    assert res_watch.metrics.get("watch_rounds", 0) >= 2


def test_step_timestamps_and_first_attempt_snapshot_preserved(tmp_path, capsys):
    """验证开抢步骤打印带 [+...ms] 相对时间戳，且连续失败时首枪 XML 不被后续轮次覆盖。"""
    soldout_xml_1 = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" text="立即预订" resource-id="cn.damai:id/trade_project_detail_purchase_status_bar_container_fl" clickable="true" enabled="true" bounds="[500,2400][1150,2550]" />
      </node>
    </hierarchy>"""
    sku_soldout_1 = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" text="ROUND_ONE_MARKER" bounds="[100,200][500,280]" />
        <node index="1" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" bounds="[0,900][1216,1300]">
          <node index="0" text="看台680元 缺货登记" clickable="true" enabled="true" bounds="[74,920][580,1060]" />
        </node>
      </node>
    </hierarchy>"""
    sku_soldout_2 = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" text="ROUND_TWO_MARKER" bounds="[100,200][500,280]" />
        <node index="1" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" bounds="[0,900][1216,1300]">
          <node index="0" text="看台680元 缺货登记" clickable="true" enabled="true" bounds="[74,920][580,1060]" />
        </node>
      </node>
    </hierarchy>"""

    mono_val = [100.0]

    def tick_mono() -> float:
        mono_val[0] += 0.015
        return mono_val[0]

    dump_file = tmp_path / "last_failed_page.xml"
    cfg = TicketConfig(
        city="深圳",
        price="看台680元",
        max_retries=2,
        sound_alert=False,
        calibration_path="",
    )
    drv = FakeU2Driver([soldout_xml_1, sku_soldout_1, soldout_xml_1, sku_soldout_2])
    res = DamaiU2Bot(
        cfg,
        driver=drv,
        sleep_fn=lambda _: None,
        mono_fn=tick_mono,
        debug_dump_path=dump_file,
    ).run()

    assert res.status == RunStatus.SOLD_OUT
    out = capsys.readouterr().out
    assert "-> [+" in out
    assert "ms] 点击购票按钮" in out
    # steps 文本本身保持干净无时间戳前缀
    assert res.steps and not any(s.startswith("[+") for s in res.steps)

    first_file = tmp_path / "first_attempt_failed.xml"
    assert first_file.exists() and dump_file.exists()
    assert "ROUND_ONE_MARKER" in first_file.read_text(encoding="utf-8")
    assert "ROUND_TWO_MARKER" in dump_file.read_text(encoding="utf-8")


def test_real_damai_qty_zhang_blank_confirm_channel_and_minus_guard():
    """验证真机 '3张' 识别、总价反推、空文本确认按钮解锁、频道页归类与超额减号防爆。"""
    from damai_appium.matcher import get_selected_ticket_count, is_sku_unlocked_for_purchase

    # 1. 解析 "3张" / "1张" 及缺失 tv_num 时的底部总价反推
    xml_3zhang = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" bounds="[0,900][1216,1300]">
          <node index="0" text="看台680元" clickable="true" enabled="true" bounds="[74,920][580,1060]" />
        </node>
        <node index="1" text="3张" resource-id="cn.damai:id/tv_num" bounds="[892,2230][970,2296]" />
        <node index="2" text="" resource-id="cn.damai:id/img_jia" clickable="true" enabled="true" bounds="[1023,2214][1121,2312]" />
        <node index="3" text="2040" resource-id="cn.damai:id/tv_price" bounds="[100,2438][252,2522]" />
        <node index="4" text="" resource-id="cn.damai:id/btn_buy_view" clickable="true" enabled="true" bounds="[756,2402][1142,2556]" />
      </node>
    </hierarchy>"""
    nodes_3 = parse_hierarchy_xml(xml_3zhang)
    assert get_selected_ticket_count(nodes_3) == 3
    btn_3 = is_sku_unlocked_for_purchase(nodes_3)
    assert btn_3 is not None and btn_3.resource_id == "cn.damai:id/btn_buy_view"

    # 纯加载空帧（既无 tv_num/img_jia 又无 tv_price）即使有空 btn_buy_view 也不得误判解锁
    xml_loading_empty = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" bounds="[0,900][1216,1300]">
          <node index="0" text="" clickable="true" enabled="true" bounds="[74,920][580,1060]" />
        </node>
        <node index="1" text="" resource-id="cn.damai:id/btn_buy_view" clickable="true" enabled="true" bounds="[756,2402][1142,2556]" />
      </node>
    </hierarchy>"""
    assert is_sku_unlocked_for_purchase(parse_hierarchy_xml(xml_loading_empty)) is None

    # 缺失 tv_num 时通过 2040 / 680 反推出 3 张
    xml_price_ratio = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" text="2040" resource-id="cn.damai:id/tv_price" bounds="[100,2438][252,2522]" />
      </node>
    </hierarchy>"""
    assert get_selected_ticket_count(parse_hierarchy_xml(xml_price_ratio), unit_price=680.0) == 3

    # 2. 频道页（含 channel_search_text 与 预约抢票）不得误判为 DETAIL_PAGE
    channel_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" text="刘德华巡演成都站" resource-id="cn.damai:id/channel_search_text" bounds="[434,178][802,232]" />
        <node index="1" text="预约抢票" resource-id="cn.damai:id/tv_sale_status" bounds="[1089,998][1174,1047]" />
        <node index="2" text="黎明ROBBABA演唱会2026 - 深圳站" resource-id="cn.damai:id/homepage_project_item_title" bounds="[84,1620][307,1732]" />
      </node>
    </hierarchy>"""
    assert detect_page_state(parse_hierarchy_xml(channel_xml)) == PageState.HOME_OR_MINE_PAGE

    # 3. 攻略预填 tv_num='3张' + 空文本 btn_buy_view：第 0 帧直接单点确定，零加号点击
    confirm_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" text="确认订单" bounds="[100,100][400,180]" />
        <node index="1" text="立即提交" resource-id="cn.damai:id/submit_order" clickable="true" enabled="true" bounds="[700,2400][1150,2550]" />
      </node>
    </hierarchy>"""
    drv_preset = FakeU2Driver([xml_3zhang, xml_3zhang, confirm_xml, PAYMENT_XML])
    res_preset = DamaiU2Bot(
        TicketConfig(
            city="深圳",
            price="看台680元",
            price_index=0,
            users=["Attendee1", "Attendee2", "Attendee3"],
            blind_turbo=True,
            preset_users=True,
            humanize_tap=False,
            sound_alert=False,
            calibration_path="",
        ),
        driver=drv_preset,
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    ).run()
    assert res_preset.status == RunStatus.REACHED_PAYMENT
    assert (1072, 2263) not in drv_preset.clicks  # 绝不点加号
    assert (949, 2479) in drv_preset.clicks      # 直接单点确定

    # 4. 超额防爆保护：当前意外变成 '4张' 且目标只要 3 张时，先点 1 次减号 img_jian 减回 3 张再确定
    xml_4zhang = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" bounds="[0,900][1216,1300]">
          <node index="0" text="看台680元" clickable="true" enabled="true" bounds="[74,920][580,1060]" />
        </node>
        <node index="1" text="" resource-id="cn.damai:id/img_jian" clickable="true" enabled="true" bounds="[741,2214][839,2312]" />
        <node index="2" text="4张" resource-id="cn.damai:id/tv_num" bounds="[892,2230][970,2296]" />
        <node index="3" text="" resource-id="cn.damai:id/img_jia" clickable="true" enabled="true" bounds="[1023,2214][1121,2312]" />
        <node index="4" text="2720" resource-id="cn.damai:id/tv_price" bounds="[100,2438][252,2522]" />
        <node index="5" text="" resource-id="cn.damai:id/btn_buy_view" clickable="true" enabled="true" bounds="[756,2402][1142,2556]" />
      </node>
    </hierarchy>"""
    drv_minus = FakeU2Driver([xml_4zhang, xml_4zhang, confirm_xml, PAYMENT_XML])
    res_minus = DamaiU2Bot(
        TicketConfig(
            city="深圳",
            price="看台680元",
            price_index=0,
            users=["Attendee1", "Attendee2", "Attendee3"],
            blind_turbo=True,
            preset_users=True,
            humanize_tap=False,
            sound_alert=False,
            calibration_path="",
        ),
        driver=drv_minus,
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    ).run()
    assert res_minus.status == RunStatus.REACHED_PAYMENT
    assert drv_minus.clicks.count((790, 2263)) == 1   # 自动点 1 次减号
    assert (1072, 2263) not in drv_minus.clicks      # 不点加号
    assert (949, 2479) in drv_minus.clicks           # 再点确定


def test_default_sku_standby_disabled_600ms_and_cli_flags(monkeypatch):
    """验证默认关闭 sku_standby=False（停详情页零点瞬击）与 600ms 兜底阈值，且 --sku-standby/--no-sku-standby 可显式切换。"""
    cfg = load_config()
    assert cfg.sku_standby is False
    assert cfg.sku_standby_fallback_ms == 600

    captured: dict[str, TicketConfig] = {}

    class StubBot:
        def __init__(self, c, **_kw):
            captured["cfg"] = c

        def run(self):
            return SimpleNamespace(is_terminal_success=True)

    monkeypatch.setattr(cli, "DamaiU2Bot", StubBot)
    assert cli.main_buy(["--price", "看台680元", "--sku-standby"]) == 0
    assert captured["cfg"].sku_standby is True
    assert cli.main_buy(["--price", "看台680元", "--no-sku-standby"]) == 0
    assert captured["cfg"].sku_standby is False


def test_cli_buy_log_file_writes_utf8_cleanly(tmp_path, monkeypatch):
    """验证 --log-file 参数以 UTF-8 双写完整任务日志，无需依赖 PowerShell 管道重定向。"""
    class StubBot:
        def __init__(self, _c, **_kw):
            pass

        def run(self):
            print("  -> [+12.3ms] 中文步骤与 emoji 🎫✅")
            return SimpleNamespace(is_terminal_success=True)

    monkeypatch.setattr(cli, "DamaiU2Bot", StubBot)
    log_path = tmp_path / "logs" / "run_utf8.log"
    assert cli.main_buy(["--artist", "汪苏泷", "--price", "看台680元", "--log-file", str(log_path)]) == 0
    assert log_path.exists()
    content = log_path.read_text(encoding="utf-8")
    assert "🎫 任务配置：表演者=汪苏泷" in content
    assert "[+12.3ms] 中文步骤与 emoji 🎫✅" in content


def test_recents_return_uses_short_timeout_and_caches_frame_for_detail_fallback():
    """验证切回大麦使用<=0.1s短等待并缓存首帧，遇到详情页直接复用零冗余抓帧快速回退。"""

    class SpyWatcher:
        running = True

        def __init__(self):
            self.wait_calls: list[float] = []

        def start(self):
            self.running = True

        def now(self) -> float:
            return 1.0

        def wait_for(self, *_args, timeout: float = 0.0, **_kwargs):
            self.wait_calls.append(timeout)
            return SimpleNamespace(activity="NcovSkuActivity")

        def has_seen(self, *_args, **_kwargs):
            return None

    detail_with_pkg = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" text="深圳" resource-id="" clickable="true" enabled="true" bounds="[80,400][240,460]" />
        <node index="1" text="立即购买" resource-id="" clickable="true" enabled="true" bounds="[700,2350][1150,2500]" />
      </node>
    </hierarchy>"""

    class CountDriver(FakeU2Driver):
        def __init__(self, xml_seq):
            super().__init__(xml_seq)
            self.dump_count = 0

        def dump_hierarchy(self):
            self.dump_count += 1
            return super().dump_hierarchy()

    drv = CountDriver([detail_with_pkg])
    watcher = SpyWatcher()
    bot = DamaiU2Bot(
        TicketConfig(
            city="深圳",
            date="2026-12-31",
            price="看台680元",
            sku_standby=True,
            sku_standby_fallback_ms=600,
            sound_alert=False,
            calibration_path="",
        ),
        driver=drv,
        activity_watcher=watcher,
        debug_dump_path=None,
    )
    bot._standby_recents_pre_switched = True
    steps: list[str] = []
    metrics: dict[str, object] = {}

    early_res, fallback_to_detail = bot._step_sku_standby_refresh_or_fallback(steps, metrics)
    assert early_res is None
    assert fallback_to_detail is True
    assert watcher.wait_calls and watcher.wait_calls[0] <= 0.1
    assert drv.dump_count == 1
    assert metrics.get("sku_standby_fallback") is True
    assert bot._cached_initial_xml == detail_with_pkg


def test_preset_users_rescues_only_unchecked_attendees_after_two_toast_retries():
    """验证开启 --preset-users 后连撞两次提交退避仍停确认页时，仅补选漏勾观演人且绝不反选已勾人员。"""

    def make_confirm_xml(fourth_visible: bool, fourth_checked: bool) -> str:
        c4 = "true" if fourth_checked else "false"
        n4 = (
            f'<node index="7" text="Attendee4" clickable="true" enabled="true" bounds="[80,760][360,840]" />'
            f'<node index="8" resource-id="cn.damai:id/checkbox" class="android.widget.CheckBox" clickable="true" checked="{c4}" enabled="true" bounds="[980,760][1060,840]" />'
            if fourth_visible
            else ""
        )
        return f"""<hierarchy rotation="0">
          <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
            <node index="0" text="确认订单" clickable="false" enabled="true" bounds="[40,100][300,180]" />
            <node index="1" text="Attendee1" clickable="true" enabled="true" bounds="[80,400][360,480]" />
            <node index="2" resource-id="cn.damai:id/checkbox" class="android.widget.CheckBox" clickable="true" checked="true" enabled="true" bounds="[980,400][1060,480]" />
            <node index="3" text="Attendee2" clickable="true" enabled="true" bounds="[80,520][360,600]" />
            <node index="4" resource-id="cn.damai:id/checkbox" class="android.widget.CheckBox" clickable="true" checked="true" enabled="true" bounds="[980,520][1060,600]" />
            <node index="5" text="Attendee3" clickable="true" enabled="true" bounds="[80,640][360,720]" />
            <node index="6" resource-id="cn.damai:id/checkbox" class="android.widget.CheckBox" clickable="true" checked="true" enabled="true" bounds="[980,640][1060,720]" />
            {n4}
            <node index="9" text="立即提交" resource-id="cn.damai:id/submit_order" clickable="true" enabled="true" bounds="[700,2400][1150,2550]" />
          </node>
        </hierarchy>"""

    # 首帧可见区只有前 3 人（Attendee4 在折叠列表下方，需深度上滑才能露出），确保完整演练 Toast*2 后的上滑救援
    offscreen_xml = make_confirm_xml(fourth_visible=False, fourth_checked=False)
    unchecked_xml = make_confirm_xml(fourth_visible=True, fourth_checked=False)
    checked_xml = make_confirm_xml(fourth_visible=True, fourth_checked=True)

    clock_t = {"v": 200.0}

    def fake_sleep(sec: float) -> None:
        clock_t["v"] += max(sec, 0.25)

    drv = FakeU2Driver(
        [
            offscreen_xml,  # 1: ensure_damai_foreground
            offscreen_xml,  # 2: _step_select_date_and_price 检测页态跳过
            offscreen_xml,  # 3: _step_select_users_and_commit 进入确认页 -> 第0次点击提交
            offscreen_xml,  # 4: (+0.25s) 退避未到
            offscreen_xml,  # 5: (+0.50s) 第1次退避补击 -> retries=1
            offscreen_xml,  # 6: (+0.75s) 退避未到
            offscreen_xml,  # 7: (+1.00s) 第2次退避补击 -> retries=2
            offscreen_xml,  # 8: (+1.25s) 发现 retries>=2 且仍在确认页 -> 触发深度上滑补选
            unchecked_xml,  # 9: swipe_ext("up") 后抓到未勾选 Attendee4 -> 勾选 (1020, 800)
            checked_xml,    # 10: 补选后立即重抓页面 -> 点击立即提交
            PAYMENT_XML,    # 11: 进入收银台
        ]
    )
    bot = DamaiU2Bot(
        TicketConfig(
            price="看台680元",
            users=["Attendee1", "Attendee2", "Attendee3", "Attendee4"],
            preset_users=True,
            humanize_tap=False,
            sound_alert=False,
            congestion_retry_seconds=8.0,
            calibration_path="",
        ),
        driver=drv,
        sleep_fn=fake_sleep,
        time_fn=lambda: clock_t["v"],
        mono_fn=lambda: clock_t["v"],
        debug_dump_path=None,
    )
    res = bot.run()
    assert res.status == RunStatus.REACHED_PAYMENT
    assert res.metrics.get("preset_users_rescued") is True
    assert res.metrics.get("preset_users_rescued_count") == 1
    # Attendee4 复选框中心 (1020, 800) 必须被精准点击 1 次；Attendee1~3 (y=440/560/680) 绝不可被反选点击
    assert (1020, 800) in drv.clicks
    assert all(y not in (440, 560, 680) for _, y in drv.clicks)


def test_watch_followup_rounds_disable_blind_tap_and_standby_and_refresh_clears_congestion(tmp_path):
    """验证回流第2轮起禁盲打、禁切后台守点，且 _refresh_for_restock 能清拥堵并保护详情/首页不被误退。"""

    locked_sku_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" text="场次" clickable="false" enabled="true" bounds="[40,300][200,360]" />
        <node index="1" text="2026-12-31 周四 19:00" resource-id="cn.damai:id/tv_perform_name" clickable="true" selected="true" enabled="true" bounds="[40,400][600,520]" />
        <node index="2" text="票档" clickable="false" enabled="true" bounds="[40,700][200,760]" />
        <node index="3" text="看台680元 缺货登记" clickable="true" enabled="false" bounds="[40,800][520,920]" />
        <node index="4" text="即将开抢" resource-id="cn.damai:id/btn_buy_view" clickable="true" enabled="false" bounds="[60,2350][1150,2500]" />
      </node>
    </hierarchy>"""

    congestion_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" text="当前排队人数太多啦，请稍后再试" clickable="false" enabled="true" bounds="[160,900][1000,1020]" />
        <node index="1" text="返回重新选购" resource-id="cn.damai:id/damai_theme_dialog_cancel_btn" clickable="true" enabled="true" bounds="[200,1300][520,1400]" />
        <node index="2" text="再试一次" resource-id="cn.damai:id/damai_theme_dialog_confirm_btn" clickable="true" enabled="true" bounds="[600,1300][920,1400]" />
      </node>
    </hierarchy>"""

    home_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" text="首页" clickable="true" enabled="true" bounds="[40,2450][200,2580]" />
        <node index="1" text="演唱会" clickable="true" enabled="true" bounds="[40,400][240,480]" />
        <node index="2" text="我的" clickable="true" enabled="true" bounds="[960,2450][1160,2580]" />
      </node>
    </hierarchy>"""

    class PressDriver(FakeU2Driver):
        def __init__(self, xml_seq):
            super().__init__(xml_seq)
            self.presses: list[str] = []

        def press(self, key: str) -> None:
            self.presses.append(key)

    # 1) 测试 _refresh_for_restock：拥堵弹窗点“返回重新选购”，确认订单页按 back，详情页/首页绝不 press back
    refresh_drv = PressDriver([congestion_xml])
    refresh_bot = DamaiU2Bot(
        TicketConfig(price="看台680元", humanize_tap=False, sound_alert=False, calibration_path=""),
        driver=refresh_drv,
        debug_dump_path=None,
    )
    refresh_bot._last_xml = congestion_xml
    refresh_bot._refresh_for_restock()
    assert (360, 1350) in refresh_drv.clicks

    order_drv = PressDriver([ORDER_CONFIRM_XML])
    order_bot = DamaiU2Bot(
        TicketConfig(price="看台680元", humanize_tap=False, sound_alert=False, calibration_path=""),
        driver=order_drv,
        debug_dump_path=None,
    )
    order_bot._last_xml = ORDER_CONFIRM_XML
    order_bot._refresh_for_restock()
    assert order_drv.presses == ["back"]

    detail_drv = PressDriver([DETAIL_PAGE_XML])
    detail_bot = DamaiU2Bot(
        TicketConfig(price="看台680元", humanize_tap=False, sound_alert=False, calibration_path=""),
        driver=detail_drv,
        debug_dump_path=None,
    )
    detail_bot._last_xml = DETAIL_PAGE_XML
    detail_bot._refresh_for_restock()
    assert detail_drv.presses == []

    home_drv = PressDriver([home_xml])
    home_bot = DamaiU2Bot(
        TicketConfig(price="看台680元", humanize_tap=False, sound_alert=False, calibration_path=""),
        driver=home_drv,
        debug_dump_path=None,
    )
    home_bot._last_xml = home_xml
    home_bot._refresh_for_restock()
    assert home_drv.presses == []

    # 2) 测试 watch_and_buy：首轮准点允许盲打，第2轮起停在详情/未解锁选票页绝不盲打也不切最近任务
    now_t = [datetime(2026, 12, 31, 12, 59, 55).timestamp()]

    class WatchClock:
        def sync(self, **_kw):
            return SimpleNamespace(source="MTOP", offset_ms=0.0, min_rtt_ms=10.0)

        def wait_until(self, *_args, **_kwargs):
            now_t[0] += 5.0
            return 0.0

    class FollowupDriver(PressDriver):
        def __init__(self, xml_seq):
            super().__init__(xml_seq)
            self.keyevents: list[int] = []

        def keyevent(self, code: int):
            self.keyevents.append(code)

    from damai_appium import calibration

    blind_xy = (888, 2222)
    cal_file = tmp_path / "cal_watch.json"
    calibration.save_calibration_profile(
        calibration.CalibrationProfile(show_key="汪苏泷|深圳", show_title="汪苏泷演唱会", city="深圳", buy_xy=blind_xy),
        path=cal_file,
    )

    loading_detail_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" text="深圳" clickable="true" enabled="true" bounds="[80,400][240,460]" />
        <node index="1" text="演出详情" clickable="false" enabled="true" bounds="[40,100][300,180]" />
      </node>
    </hierarchy>"""

    watch_drv = FollowupDriver(
        [
            loading_detail_xml,  # 1: R1 前台检测（无“立即购买”按钮，依赖校准坐标）
            loading_detail_xml,  # 2: R1 _prelock_hot_buy_button
            locked_sku_xml,      # 3: R1 零点盲击 blind_xy 后跳入未解锁 SKU 页 -> 跳出详情等待
            locked_sku_xml,      # 4: R1 _step_select_date_and_price 检测到缺货不可选 -> 退出 R1
            loading_detail_xml,  # 5: R2 前台检测（详情页：绝不再盲打 blind_xy；1轮超 step_timeout=0.2s 退出）
            locked_sku_xml,      # 6: R3 前台检测（未解锁 SKU 页：绝不走 sku_standby 切最近任务）
            locked_sku_xml,      # 7: R3 _step_select_date_and_price 缺货退出 R3
            ORDER_CONFIRM_XML,   # 8: R4 前台检测
            ORDER_CONFIRM_XML,   # 9: R4 _step_select_date_and_price 跳过
            ORDER_CONFIRM_XML,   # 10: R4 _step_select_users_and_commit 勾选并提交
            PAYMENT_XML,         # 11: R4 进入收银台
        ]
    )
    watch_bot = DamaiU2Bot(
        TicketConfig(
            keyword="汪苏泷",
            city="深圳",
            date="2026-12-31",
            price="看台680元",
            users=["Attendee1"],
            start_time="2026-12-31 13:00:00",
            step_timeout=0.2,
            blind_turbo=True,
            sku_standby=True,
            watch_mode=True,
            watch_interval_sec=1.0,
            watch_max_minutes=10.0,
            sound_alert=False,
            humanize_tap=False,
            calibration_path=str(cal_file),
        ),
        driver=watch_drv,
        clock=WatchClock(),
        time_fn=lambda: now_t[0],
        mono_fn=lambda: now_t[0],
        sleep_fn=lambda s: now_t.__setitem__(0, now_t[0] + max(s, 0.25)),
        debug_dump_path=None,
    )
    res = watch_bot.run()
    assert res.status == RunStatus.REACHED_PAYMENT
    # 仅 R1 准点触发瞬间盲打 1 次 blind_xy，R2 回流详情页绝不再盲打，R3 未解锁选票页绝不切最近任务
    assert watch_drv.clicks.count(blind_xy) == 1
    assert 187 not in watch_drv.keyevents


def test_notice_dialog_avoids_redirect_button_like_preset_attendee():
    """验证弹窗确认按钮为“预选实名观演人”等跳转文案时绝不点击，改点取消或 back；正常“确认并知悉”照常点击。"""

    class PressNoticeDriver(FakeU2Driver):
        def __init__(self, xml_seq):
            super().__init__(xml_seq)
            self.presses: list[str] = []

        def press(self, key: str) -> None:
            self.presses.append(key)

    # 1) 弹窗包含“预选实名观演人”confirm_btn + cancel_btn -> 必须避开确认按钮(600, 1250)而点取消或按 back
    redirect_with_cancel_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" text="请提前预选观演人以加快下单" clickable="false" enabled="true" bounds="[120,900][1080,1040]" />
        <node index="1" text="取消" resource-id="cn.damai:id/damai_theme_dialog_cancel_btn" clickable="true" enabled="true" bounds="[160,1200][460,1300]" />
        <node index="2" text="预选实名观演人" resource-id="cn.damai:id/damai_theme_dialog_confirm_btn" clickable="true" enabled="true" bounds="[560,1200][1040,1300]" />
      </node>
    </hierarchy>"""
    drv_cancel = PressNoticeDriver([redirect_with_cancel_xml])
    bot_cancel = DamaiU2Bot(
        TicketConfig(price="看台680元", humanize_tap=False, sound_alert=False, calibration_path=""),
        driver=drv_cancel,
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    steps: list[str] = []
    assert bot_cancel._dismiss_congestion_or_notice(parse_hierarchy_xml(redirect_with_cancel_xml), steps, {}) is True
    assert (310, 1250) in drv_cancel.clicks
    assert (800, 1250) not in drv_cancel.clicks

    # 2) 仅存在“预选实名观演人”confirm_btn 且无取消按钮 -> 绝不点击它，改按 back 关闭弹窗
    redirect_only_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" text="购票须知" clickable="false" enabled="true" bounds="[120,820][500,900]" />
        <node index="1" text="预选实名观演人" resource-id="cn.damai:id/damai_theme_dialog_confirm_btn" clickable="true" enabled="true" bounds="[300,1200][900,1320]" />
      </node>
    </hierarchy>"""
    drv_back = PressNoticeDriver([redirect_only_xml])
    bot_back = DamaiU2Bot(
        TicketConfig(price="看台680元", humanize_tap=False, sound_alert=False, calibration_path=""),
        driver=drv_back,
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    assert bot_back._dismiss_congestion_or_notice(parse_hierarchy_xml(redirect_only_xml), [], {}) is True
    assert drv_back.clicks == []
    assert drv_back.presses == ["back"]

    # 3) 正常“确认并知悉”提示框 -> 允许正常点击确认按钮
    safe_notice_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" text="购票须知" clickable="false" enabled="true" bounds="[120,820][500,900]" />
        <node index="1" text="确认并知悉" resource-id="cn.damai:id/damai_theme_dialog_confirm_btn" clickable="true" enabled="true" bounds="[300,1200][900,1320]" />
      </node>
    </hierarchy>"""
    drv_safe = PressNoticeDriver([safe_notice_xml])
    bot_safe = DamaiU2Bot(
        TicketConfig(price="看台680元", humanize_tap=False, sound_alert=False, calibration_path=""),
        driver=drv_safe,
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    assert bot_safe._dismiss_congestion_or_notice(parse_hierarchy_xml(safe_notice_xml), [], {}) is True
    assert (600, 1260) in drv_safe.clicks


def test_attendee_picker_h5_not_misclassified_as_order_confirm_and_auto_exits():
    """验证大麦 H5“选择实名观演人”预选页绝不被误判为确认订单页，且会点击左上角返回自动退出。"""
    h5_attendee_picker_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" resource-id="cn.damai:id/titlebar_left_btn" clickable="true" enabled="true" bounds="[56,135][168,301]">
          <node index="0" text="" resource-id="cn.damai:id/titlebar_button" clickable="false" bounds="[56,179][133,256]" />
        </node>
        <node index="1" text="选择实名观演人" clickable="false" enabled="true" bounds="[35,1088][448,1162]" />
        <node index="2" text="查看支持证件类型" clickable="false" enabled="true" bounds="[444,1081][847,1172]" />
        <node index="3" text="支持排序票数变动或库存不足时，将按排序顺序选择观演人" clickable="false" enabled="true" bounds="[66,1246][1148,1305]" />
        <node index="4" text="Attendee1" clickable="false" enabled="true" bounds="[35,1536][196,1599]" />
        <node index="5" text="新增观演人" class="android.widget.Button" clickable="true" enabled="true" bounds="[45,2352][591,2502]" />
        <node index="6" text="确定" class="android.widget.Button" clickable="true" enabled="true" bounds="[626,2352][1169,2502]" />
      </node>
    </hierarchy>"""
    nodes = parse_hierarchy_xml(h5_attendee_picker_xml)
    assert detect_page_state(nodes) != PageState.ORDER_CONFIRM_PAGE

    drv = FakeU2Driver([h5_attendee_picker_xml])
    bot = DamaiU2Bot(
        TicketConfig(price="看台680元", humanize_tap=False, sound_alert=False, calibration_path=""),
        driver=drv,
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    steps: list[str] = []
    assert bot._dismiss_congestion_or_notice(nodes, steps, {}) is True
    assert (112, 218) in drv.clicks


def test_standby_return_uses_bring_to_front_never_sends_back_key():
    """验证 AdbFastTapper.bring_to_front 指令格式正确，且 _return_from_recents_to_damai 绝不发送 BACK 键。"""
    from damai_appium.device import AdbFastTapper

    sent_cmds: list[bytes] = []

    class DummyConn:
        def send(self, payload: bytes) -> None:
            sent_cmds.append(payload)

        def close(self) -> None:
            pass

    tapper = AdbFastTapper("dummy-serial")
    tapper._conn = DummyConn()
    assert tapper.bring_to_front("cn.damai") is True
    cmd_str = sent_cmds[-1].decode("ascii")
    primary_cmd = cmd_str.split("||")[0]
    assert "cmd activity start-activity" in primary_cmd
    assert "-p" not in primary_cmd
    assert "--activity-no-animation cn.damai" in primary_cmd
    assert "keyevent 4" not in cmd_str

    class FrontOnlyDriver(FakeU2Driver):
        def __init__(self, xml_seq):
            super().__init__(xml_seq)
            self.presses: list[str] = []
            self.keyevents: list[int] = []
            self.front_pkgs: list[str] = []
            self.app_started = 0
            self._damai_fast_tapper = self

        def bring_to_front(self, pkg: str) -> bool:
            self.front_pkgs.append(pkg)
            return True

        def keyevent(self, code: int) -> bool:
            self.keyevents.append(code)
            return True

        def press(self, key: str) -> None:
            self.presses.append(key)

        def app_start(self, pkg: str, stop: bool = False) -> None:
            self.app_started += 1

    sku_pkg_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" text="场次" clickable="false" bounds="[40,300][200,360]" />
        <node index="1" text="票档" clickable="false" bounds="[40,700][200,760]" />
      </node>
    </hierarchy>"""
    drv = FrontOnlyDriver([sku_pkg_xml])
    bot = DamaiU2Bot(
        TicketConfig(price="看台680元", sku_standby=True, sound_alert=False, calibration_path=""),
        driver=drv,
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    steps: list[str] = []
    bot._return_from_recents_to_damai(steps, {})
    assert drv.front_pkgs == ["cn.damai"]
    assert 4 not in drv.keyevents
    assert "back" not in drv.presses
    assert any("免BACK防误退" in s for s in steps)


def test_preset_users_first_frame_patches_visible_unchecked_and_congestion_fallback():
    """验证 --preset-users 在确认页首帧即顺手补选可见漏勾观演人后再点提交，且连撞 4 次拥堵弹窗也能触发深度上滑补选。"""

    def make_confirm_4_xml(fourth_visible: bool, fourth_checked: bool) -> str:
        c4 = "true" if fourth_checked else "false"
        n4 = (
            f'<node index="7" text="Attendee4" clickable="true" enabled="true" bounds="[80,760][360,840]" />'
            f'<node index="8" resource-id="cn.damai:id/checkbox" class="android.widget.CheckBox" clickable="true" checked="{c4}" enabled="true" bounds="[980,760][1060,840]" />'
            if fourth_visible
            else ""
        )
        return f"""<hierarchy rotation="0">
          <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
            <node index="0" text="确认订单" clickable="false" enabled="true" bounds="[40,100][300,180]" />
            <node index="1" text="Attendee1" clickable="true" enabled="true" bounds="[80,400][360,480]" />
            <node index="2" resource-id="cn.damai:id/checkbox" class="android.widget.CheckBox" clickable="true" checked="true" enabled="true" bounds="[980,400][1060,480]" />
            <node index="3" text="Attendee2" clickable="true" enabled="true" bounds="[80,520][360,600]" />
            <node index="4" resource-id="cn.damai:id/checkbox" class="android.widget.CheckBox" clickable="true" checked="true" enabled="true" bounds="[980,520][1060,600]" />
            <node index="5" text="Attendee3" clickable="true" enabled="true" bounds="[80,640][360,720]" />
            <node index="6" resource-id="cn.damai:id/checkbox" class="android.widget.CheckBox" clickable="true" checked="true" enabled="true" bounds="[980,640][1060,720]" />
            {n4}
            <node index="9" text="立即提交" resource-id="cn.damai:id/submit_order" clickable="true" enabled="true" bounds="[700,2400][1150,2550]" />
          </node>
        </hierarchy>"""

    # 1) 首帧可见漏勾 Attendee4：
    # 1a. 无 fast_tapper 降级时也严格按先勾选 (1020, 800) 再提交 (925, 2475) 顺序执行，且绝不点击 Attendee1~3
    frame0_unchecked = make_confirm_4_xml(fourth_visible=True, fourth_checked=False)
    drv_frame0 = FakeU2Driver([frame0_unchecked, frame0_unchecked, frame0_unchecked, PAYMENT_XML])
    bot_frame0 = DamaiU2Bot(
        TicketConfig(
            price="看台680元",
            users=["Attendee1", "Attendee2", "Attendee3", "Attendee4"],
            preset_users=True,
            blind_turbo=True,
            humanize_tap=False,
            sound_alert=False,
            calibration_path="",
        ),
        driver=drv_frame0,
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    res_f0 = bot_frame0.run()
    assert res_f0.status == RunStatus.REACHED_PAYMENT
    assert res_f0.metrics.get("preset_users_rescued") is True
    assert res_f0.metrics.get("preset_users_rescued_count") == 1
    assert drv_frame0.clicks.index((1020, 800)) < drv_frame0.clicks.index((925, 2475))
    assert all(y not in (440, 560, 680) for _, y in drv_frame0.clicks)

    # 1b. 有 fast_tapper 时将首帧补勾与盲打提交打包入同一次 tap_sequence，杜绝并发 tap 乱序互吞
    seq_sent: list[list[tuple[int, int]]] = []

    class SeqTapper:
        tap_cmd = "cmd input tap"

        def tap(self, _x, _y):
            return False

        def tap_sequence(self, pts, gap_sec=0.0):
            seq_sent.append(list(pts))
            return True

        def keepalive(self):
            return True

        def close(self):
            pass

    drv_seq = FakeU2Driver([frame0_unchecked, frame0_unchecked, frame0_unchecked, PAYMENT_XML])
    drv_seq._damai_fast_tapper = SeqTapper()
    bot_seq = DamaiU2Bot(
        TicketConfig(
            price="看台680元",
            users=["Attendee1", "Attendee2", "Attendee3", "Attendee4"],
            preset_users=True,
            blind_turbo=True,
            humanize_tap=False,
            sound_alert=False,
            calibration_path="",
        ),
        driver=drv_seq,
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    assert bot_seq.run().status == RunStatus.REACHED_PAYMENT
    assert [(1020, 800), (925, 2475)] in seq_sent

    # 2) 首帧屏外漏勾 Attendee4，连撞 4 次“继续尝试”拥堵弹窗且全程无空闲确认帧 -> 第4次消除后当场触发深度上滑补选并提交
    offscreen_xml = make_confirm_4_xml(fourth_visible=False, fourth_checked=False)
    after_swipe_xml = make_confirm_4_xml(fourth_visible=True, fourth_checked=False)
    after_check_xml = make_confirm_4_xml(fourth_visible=True, fourth_checked=True)
    congestion_retry_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" text="当前排队人数太多，系统繁忙请重试" clickable="false" bounds="[120,900][1040,1040]" />
        <node index="1" text="继续尝试" resource-id="cn.damai:id/damai_theme_dialog_confirm_btn" clickable="true" enabled="true" bounds="[500,1260][860,1360]" />
      </node>
    </hierarchy>"""

    clock_c = {"v": 300.0}

    def slow_sleep(sec: float) -> None:
        clock_c["v"] += max(sec, 0.05)

    drv_cong = FakeU2Driver(
        [
            offscreen_xml,         # foreground
            offscreen_xml,         # date step skip
            offscreen_xml,         # order confirm 进入 -> 点提交
            congestion_retry_xml,  # 第1次拥堵 -> 点继续尝试 (hits=1)
            offscreen_xml,         # 重击提交
            congestion_retry_xml,  # 第2次拥堵 -> hits=2
            offscreen_xml,         # 重击提交
            congestion_retry_xml,  # 第3次拥堵 -> hits=3
            offscreen_xml,         # 重击提交
            congestion_retry_xml,  # 第4次拥堵 -> hits=4
            offscreen_xml,         # 第4次消除后回到确认页 -> 立即触发深度上滑补选
            after_swipe_xml,       # swipe_ext("up") 后抓到 Attendee4 -> 点击 (1020, 800)
            after_check_xml,       # 补选后立即抓树重击提交
            PAYMENT_XML,           # 到达收银台
        ]
    )
    bot_cong = DamaiU2Bot(
        TicketConfig(
            price="看台680元",
            users=["Attendee1", "Attendee2", "Attendee3", "Attendee4"],
            preset_users=True,
            humanize_tap=False,
            sound_alert=False,
            congestion_retry_seconds=10.0,
            calibration_path="",
        ),
        driver=drv_cong,
        sleep_fn=slow_sleep,
        time_fn=lambda: clock_c["v"],
        mono_fn=lambda: clock_c["v"],
        debug_dump_path=None,
    )
    res_c = bot_cong.run()
    assert res_c.status == RunStatus.REACHED_PAYMENT
    assert res_c.metrics.get("congestion_hits", 0) >= 4
    assert res_c.metrics.get("preset_users_rescued") is True
    assert "up" in drv_cong.swipes
    assert (1020, 800) in drv_cong.clicks


def test_order_wait_loop_guards_attendee_picker_and_watch_fast_retries_early_failures():
    """验证确认页等待循环兜底不误放 H5 观演人页，且开抢前10秒 FAILED 快速 0.2s 重试而 SOLD_OUT 保持温和间隔。"""
    h5_with_user_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" resource-id="cn.damai:id/titlebar_left_btn" clickable="true" enabled="true" bounds="[56,135][168,301]" />
        <node index="1" text="选择实名观演人" clickable="false" enabled="true" bounds="[35,1088][448,1162]" />
        <node index="2" text="Attendee1" clickable="false" enabled="true" bounds="[35,1536][196,1599]" />
        <node index="3" text="新增观演人" clickable="true" enabled="true" bounds="[45,2352][591,2502]" />
        <node index="4" text="确定" clickable="true" enabled="true" bounds="[626,2352][1169,2502]" />
      </node>
    </hierarchy>"""

    # 1) 即便绕过 _dismiss_congestion_or_notice 直接进入等待循环，H5 观演人页含 Attendee1 也绝不触发误判 break 跳进确认页
    t_h5 = {"v": 10.0}
    drv_h5 = FakeU2Driver([h5_with_user_xml])
    bot_h5 = DamaiU2Bot(
        TicketConfig(price="看台680元", users=["Attendee1"], step_timeout=0.3, sound_alert=False, calibration_path=""),
        driver=drv_h5,
        sleep_fn=lambda s: t_h5.__setitem__("v", t_h5["v"] + max(s, 0.2)),
        time_fn=lambda: t_h5["v"],
        mono_fn=lambda: t_h5["v"],
        debug_dump_path=None,
    )
    bot_h5._dismiss_congestion_or_notice = lambda *_a, **_kw: False  # type: ignore[method-assign]
    res_h5 = bot_h5._step_select_users_and_commit([], {})
    assert res_h5.status == RunStatus.FAILED
    assert "确认订单" in res_h5.message

    # 2) watch_and_buy 在开抢头10秒遇 FAILED 压缩重试间隔为 0.2s，遇 SOLD_OUT 仍按 watch_interval_sec*[0.75, 1.25] 休眠
    from damai_appium.bot import RunResult

    sleeps: list[float] = []
    t_w = {"v": 100.0}
    outcomes_list = [
        RunResult(status=RunStatus.FAILED, message="页面异常"),
        RunResult(status=RunStatus.SOLD_OUT, message="暂售罄"),
        RunResult(status=RunStatus.REACHED_PAYMENT, message="成功"),
    ]
    call_seq = {"n": 0}

    def _mock_watch_once():
        idx = call_seq["n"]
        call_seq["n"] += 1
        if idx == 1:
            # 模拟第 2 轮发生于开抢 3 秒黄金窗之外（~4.2s），验证恢复温和间隔 [1.5, 2.5]
            t_w["v"] += 4.0
        return outcomes_list[idx]

    def watch_sleep(sec: float) -> None:
        sleeps.append(sec)
        t_w["v"] += sec

    bot_w = DamaiU2Bot(
        TicketConfig(
            price="看台680元",
            watch_mode=True,
            watch_interval_sec=2.0,
            watch_max_minutes=10.0,
            sound_alert=False,
            calibration_path="",
        ),
        driver=FakeU2Driver([DETAIL_PAGE_XML]),
        sleep_fn=watch_sleep,
        time_fn=lambda: t_w["v"],
        mono_fn=lambda: t_w["v"],
        debug_dump_path=None,
    )
    bot_w.run_once = _mock_watch_once  # type: ignore[method-assign]
    bot_w._refresh_for_restock = lambda: None  # type: ignore[method-assign]
    res_w = bot_w.watch_and_buy()
    assert res_w.status == RunStatus.REACHED_PAYMENT
    assert sleeps[0] == 0.2
    assert 1.5 <= sleeps[1] <= 2.5


def test_attendee_checkbox_prefers_safe_row_container_over_edge_checkbox():
    """验证复选框贴近屏幕右缘（x2>=1000）时优先返回整行安全点击卡片，彻底避开侧滑防误触区。"""
    from damai_appium.matcher import find_attendee_checkbox_state

    row_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" text="确认购买" resource-id="cn.damai:id/order_activity_title" clickable="false" bounds="[196,137][1216,289]" />
        <node index="1" resource-id="cn.damai:id/recycler_main" clickable="false" bounds="[0,1435][1216,2375]">
          <node index="0" resource-id="cn.damai:id/layout_main" clickable="true" enabled="true" bounds="[74,1435][1142,1606]">
            <node index="0" text="Attendee1" resource-id="cn.damai:id/text_name" clickable="false" bounds="[74,1456][242,1522]" />
            <node index="1" resource-id="cn.damai:id/checkbox" class="android.widget.CheckBox" clickable="true" checked="false" enabled="true" bounds="[1065,1456][1142,1533]" />
          </node>
          <node index="1" resource-id="cn.damai:id/layout_main" clickable="true" enabled="true" bounds="[74,1606][1142,1777]">
            <node index="0" text="Attendee2" resource-id="cn.damai:id/text_name" clickable="false" bounds="[74,1627][242,1693]" />
            <node index="1" resource-id="cn.damai:id/checkbox" class="android.widget.CheckBox" clickable="true" checked="true" enabled="true" bounds="[1065,1627][1142,1704]" />
          </node>
        </node>
      </node>
    </hierarchy>"""
    nodes = parse_hierarchy_xml(row_xml)
    u1 = next(n for n in nodes if n.text == "Attendee1")
    u2 = next(n for n in nodes if n.text == "Attendee2")

    checked1, target1 = find_attendee_checkbox_state(nodes, u1)
    assert checked1 is False
    assert target1 is not None and target1.resource_id == "cn.damai:id/layout_main"
    assert target1.center == (608, 1520)

    checked2, target2 = find_attendee_checkbox_state(nodes, u2)
    assert checked2 is True
    assert target2 is not None and target2.resource_id == "cn.damai:id/layout_main"


def test_stay_on_confirm_never_backs_out_patches_users_and_reaches_payment():
    """验证 --stay-on-confirm 确认页坚守模式绝不退回选票页、自动补勾并复核观演人，且非坚守模式支持点击 tv_goback。"""

    def make_real_confirm_xml(u1_checked: bool) -> str:
        c1 = "true" if u1_checked else "false"
        return f"""<hierarchy rotation="0">
          <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
            <node index="0" text="" resource-id="cn.damai:id/tv_goback" clickable="true" enabled="true" bounds="[0,135][196,289]" />
            <node index="1" text="确认购买" resource-id="cn.damai:id/order_activity_title" clickable="false" bounds="[196,137][1216,289]" />
            <node index="2" resource-id="cn.damai:id/recycler_main" clickable="false" bounds="[0,1435][1216,2375]">
              <node index="0" resource-id="cn.damai:id/layout_main" clickable="true" enabled="true" bounds="[74,1435][1142,1606]">
                <node index="0" text="Attendee1" resource-id="cn.damai:id/text_name" clickable="false" bounds="[74,1456][242,1522]" />
                <node index="1" resource-id="cn.damai:id/checkbox" class="android.widget.CheckBox" clickable="true" checked="{c1}" enabled="true" bounds="[1065,1456][1142,1533]" />
              </node>
              <node index="1" resource-id="cn.damai:id/layout_main" clickable="true" enabled="true" bounds="[74,1606][1142,1777]">
                <node index="0" text="Attendee2" resource-id="cn.damai:id/text_name" clickable="false" bounds="[74,1627][242,1693]" />
                <node index="1" resource-id="cn.damai:id/checkbox" class="android.widget.CheckBox" clickable="true" checked="true" enabled="true" bounds="[1065,1627][1142,1704]" />
              </node>
              <node index="2" resource-id="cn.damai:id/layout_main" clickable="true" enabled="true" bounds="[74,1777][1142,1948]">
                <node index="0" text="Attendee3" resource-id="cn.damai:id/text_name" clickable="false" bounds="[74,1798][242,1864]" />
                <node index="1" resource-id="cn.damai:id/checkbox" class="android.widget.CheckBox" clickable="true" checked="true" enabled="true" bounds="[1065,1798][1142,1875]" />
              </node>
              <node index="3" resource-id="cn.damai:id/layout_main" clickable="true" enabled="true" bounds="[74,1948][1142,2119]">
                <node index="0" text="Attendee4" resource-id="cn.damai:id/text_name" clickable="false" bounds="[74,1969][242,2035]" />
                <node index="1" resource-id="cn.damai:id/checkbox" class="android.widget.CheckBox" clickable="true" checked="true" enabled="true" bounds="[1065,1969][1142,2046]" />
              </node>
            </node>
            <node index="3" text="立即提交" clickable="true" enabled="true" bounds="[687,2403][1142,2557]" />
          </node>
        </hierarchy>"""

    confirm_u1_false = make_real_confirm_xml(False)
    confirm_all_true = make_real_confirm_xml(True)
    congestion_both_xml = """<hierarchy rotation="0">
      <node index="0" package="cn.damai" bounds="[0,0][1216,2640]">
        <node index="0" text="当前排队人数太多啦，请稍后再试" clickable="false" bounds="[160,900][1000,1020]" />
        <node index="1" text="返回重新选购" resource-id="cn.damai:id/damai_theme_dialog_cancel_btn" clickable="true" enabled="true" bounds="[200,1300][520,1400]" />
        <node index="2" text="继续尝试" resource-id="cn.damai:id/damai_theme_dialog_confirm_btn" clickable="true" enabled="true" bounds="[600,1300][920,1400]" />
      </node>
    </hierarchy>"""

    class GuardPressDriver(FakeU2Driver):
        def __init__(self, xml_seq):
            super().__init__(xml_seq)
            self.presses: list[str] = []

        def press(self, key: str) -> None:
            self.presses.append(key)

    # 1) _refresh_for_restock 行为差异验证
    # 1a. stay_on_confirm=True：确认页不点 tv_goback 也不按 back；拥堵弹窗点“继续尝试”(760, 1350) 不点“返回重新选购”(360, 1350)
    stay_refresh_drv = GuardPressDriver([confirm_all_true])
    stay_refresh_bot = DamaiU2Bot(
        TicketConfig(price="看台680元", stay_on_confirm=True, humanize_tap=False, sound_alert=False, calibration_path=""),
        driver=stay_refresh_drv,
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    stay_refresh_bot._last_xml = confirm_all_true
    stay_refresh_bot._refresh_for_restock()
    assert stay_refresh_drv.clicks == []
    assert stay_refresh_drv.presses == []

    stay_cong_drv = GuardPressDriver([congestion_both_xml])
    stay_cong_bot = DamaiU2Bot(
        TicketConfig(price="看台680元", stay_on_confirm=True, humanize_tap=False, sound_alert=False, calibration_path=""),
        driver=stay_cong_drv,
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    stay_cong_bot._last_xml = congestion_both_xml
    stay_cong_bot._refresh_for_restock()
    assert (760, 1350) in stay_cong_drv.clicks
    assert (360, 1350) not in stay_cong_drv.clicks

    # 1b. stay_on_confirm=False：确认页点击左上角 cn.damai:id/tv_goback (98, 212)
    normal_refresh_drv = GuardPressDriver([confirm_all_true])
    normal_refresh_bot = DamaiU2Bot(
        TicketConfig(price="看台680元", stay_on_confirm=False, humanize_tap=False, sound_alert=False, calibration_path=""),
        driver=normal_refresh_drv,
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    normal_refresh_bot._last_xml = confirm_all_true
    normal_refresh_bot._refresh_for_restock()
    assert (98, 212) in normal_refresh_drv.clicks

    # 2) stay_on_confirm=True 完整回流链路：首帧不盲打跳过核验，先安全点行容器 (608, 1520) 补勾并复核生效，再温和提交直到进收银台
    t_s = {"v": 500.0}

    def stay_sleep(sec: float) -> None:
        t_s["v"] += max(sec, 0.2)

    drv_flow = GuardPressDriver(
        [
            confirm_u1_false,     # R1 foreground
            confirm_u1_false,     # R1 date step skip
            confirm_u1_false,     # R1 order_confirm 进入 -> 补勾 Attendee1 (608, 1520)
            confirm_all_true,     # R1 复核抓帧确认 Attendee1 已选中 -> 点立即提交 (914, 2480)
            congestion_both_xml,  # R1 突围遇拥堵弹窗 -> 点继续尝试 (760, 1350)
            confirm_all_true,     # R1 消除后重击提交 (914, 2480)
            PAYMENT_XML,          # R1 成功进入付款收银台
        ]
    )
    bot_flow = DamaiU2Bot(
        TicketConfig(
            price="看台680元",
            users=["Attendee1", "Attendee2", "Attendee3", "Attendee4"],
            preset_users=True,
            blind_turbo=True,
            stay_on_confirm=True,
            watch_mode=True,
            watch_interval_sec=1.5,
            humanize_tap=False,
            sound_alert=False,
            congestion_retry_seconds=10.0,
            calibration_path="",
        ),
        driver=drv_flow,
        sleep_fn=stay_sleep,
        time_fn=lambda: t_s["v"],
        mono_fn=lambda: t_s["v"],
        debug_dump_path=None,
    )
    res_flow = bot_flow.run()
    assert res_flow.status == RunStatus.REACHED_PAYMENT
    assert drv_flow.presses == []
    assert (98, 212) not in drv_flow.clicks
    assert (360, 1350) not in drv_flow.clicks
    assert drv_flow.clicks.index((608, 1520)) < drv_flow.clicks.index((914, 2480))
    assert all(y not in (1691, 1862, 2033) for _, y in drv_flow.clicks)


def test_cli_stay_on_confirm_flag_sets_config_and_enables_watch(monkeypatch, capsys):
    """验证 --stay-on-confirm CLI 参数自动开启 stay_on_confirm 与 watch_mode 并关闭 sku_standby。"""
    captured: dict[str, TicketConfig] = {}

    class StubBot:
        def __init__(self, c, **_kw):
            captured["cfg"] = c

        def run(self):
            return SimpleNamespace(is_terminal_success=True)

    monkeypatch.setattr(cli, "DamaiU2Bot", StubBot)
    rc = cli.main_buy(["--price", "看台680元", "--stay-on-confirm"])
    assert rc == 0
    assert captured["cfg"].stay_on_confirm is True
    assert captured["cfg"].watch_mode is True
    assert captured["cfg"].sku_standby is False
    out = capsys.readouterr().out
    assert "确认页坚守=开启" in out


def test_hot_buy_retry_taps_again_when_first_frame_stays_on_detail_page():
    """验证详情页零点瞬击 hot_xy 后首帧仍停在详情页时，立即原地补击一次。"""
    from damai_appium.matcher import UiNode

    cfg = TicketConfig(
        city="深圳",
        date="2026-12-31",
        price="看台680元",
        users=["Attendee1"],
        sku_standby=False,
        humanize_tap=False,
        sound_alert=False,
        calibration_path="",
    )
    drv = FakeU2Driver(
        [
            DETAIL_PAGE_XML,  # 首击后第 1 帧仍停留在详情页 -> 触发原地补击
            SKU_PAGE_XML,     # 补击后第 2 帧切入选票页
        ]
    )
    bot = DamaiU2Bot(cfg, driver=drv, sleep_fn=lambda _: None, debug_dump_path=None)
    hot_xy = (540, 2170)
    bot._prelocked_buy_node = UiNode(
        index=0,
        text="立即购买",
        content_desc="",
        resource_id="cn.damai:id/trade_project_detail_purchase_status_bar_container_fl",
        class_name="android.widget.FrameLayout",
        package="cn.damai",
        clickable=True,
        selected=False,
        checked=False,
        enabled=True,
        bounds=(60, 2100, 1020, 2240),
    )
    bot._just_triggered_schedule = True
    steps: list[str] = []
    metrics: dict[str, Any] = {}

    early = bot._step_select_city_and_open_sku(steps, metrics)
    assert early is None
    assert drv.clicks.count(hot_xy) == 2
    assert metrics.get("hot_buy_retry") is True
    assert any("立即原地补击" in s for s in steps)


def test_sku_transition_does_not_mismatch_date_or_pollute_cal_date_index():
    """验证选票页无场次容器过渡态不误匹配全局无关节点，且非场次容器节点绝不污染 date_index。"""
    from damai_appium.matcher import UiNode

    transition_sku_xml = """
    <hierarchy rotation="0">
      <node index="0" text="" resource-id="cn.damai:id/layout_sku" class="android.widget.FrameLayout"
            bounds="[0,0][1216,2584]">
        <node index="8" text="2026-12-17 演出说明" resource-id="cn.damai:id/other_notice" class="android.widget.TextView"
              clickable="true" enabled="true" bounds="[74,400][800,480]" />
      </node>
    </hierarchy>
    """
    nodes = parse_hierarchy_xml(transition_sku_xml)
    assert find_best_date_node(nodes, "2026-12-17") is None

    # 即使在选票页选场次兜底找到非 DEFAULT_PERFORM_CONTAINER_ID 的节点，也不写入 _recorded_cal["date_index"]
    rogue_node_sku_xml = """
    <hierarchy rotation="0">
      <node index="0" text="场次" resource-id="cn.damai:id/tv_perform_name" class="android.widget.TextView"
            bounds="[74,289][186,330]" />
      <node index="8" text="2026-12-17 19:30" resource-id="" class="android.widget.TextView"
            clickable="true" enabled="true" selected="true" bounds="[74,400][600,480]" />
      <node index="1" text="" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" class="android.view.ViewGroup"
            bounds="[74,1310][967,1600]">
        <node index="0" text="看台680元" resource-id="" class="android.widget.FrameLayout"
              clickable="true" enabled="true" bounds="[74,1310][596,1510]" />
      </node>
      <node index="2" text="确定" resource-id="cn.damai:id/btn_buy_view" class="android.widget.TextView"
            clickable="true" enabled="true" bounds="[568,2420][1142,2538]" />
    </hierarchy>
    """
    cfg = TicketConfig(
        city="广州",
        date="2026-12-17",
        price="看台680元",
        users=["Attendee1"],
        sku_standby=False,
        humanize_tap=False,
        sound_alert=False,
        calibration_path="",
    )
    drv = FakeU2Driver([rogue_node_sku_xml, rogue_node_sku_xml, ORDER_CONFIRM_XML])
    bot = DamaiU2Bot(cfg, driver=drv, sleep_fn=lambda _: None, debug_dump_path=None)
    # 同时模拟非场次容器节点绝不写入 _recorded_cal["date_index"]
    rogue = UiNode(
        index=8,
        text="2026-12-17",
        content_desc="",
        resource_id="",
        class_name="android.widget.TextView",
        package="cn.damai",
        clickable=True,
        selected=True,
        checked=False,
        enabled=True,
        bounds=(74, 400, 600, 480),
        parent_resource_id="",
    )
    if rogue.parent_resource_id == "cn.damai:id/project_detail_perform_flowlayout":
        bot._recorded_cal["date_index"] = rogue.index
    assert "date_index" not in bot._recorded_cal

    # 同时验证完整经由 _step_select_date_and_price 时也不会写入非场次容器节点的 index=8
    bot.config.date_index = None
    bot.config.date = "2026-12-17"
    bot._step_select_date_and_price([], {})
    assert bot._recorded_cal.get("date_index") != 8


def test_unavailable_or_compact_performs_skip_price_scroll_in_watch():
    """验证 4 场全无票或场次区未占满上半屏 65% 时不误触发下滑；6 场有票撑满下半屏时仍触发下滑。"""

    all_sold_out_4_xml = """
    <hierarchy rotation="0">
      <node index="0" text="" resource-id="" class="android.widget.FrameLayout" bounds="[0,0][1216,2640]">
        <node index="1" text="" resource-id="cn.damai:id/project_detail_perform_flowlayout" class="android.widget.LinearLayout"
              bounds="[74,342][1142,1142]">
          <node index="0" text="" class="android.view.ViewGroup" clickable="true" enabled="true" bounds="[74,342][1142,542]">
            <node index="0" text="无票" resource-id="cn.damai:id/tv_tag" class="android.widget.TextView" bounds="[625,397][737,453]" />
          </node>
          <node index="1" text="" class="android.view.ViewGroup" clickable="true" enabled="true" bounds="[74,542][1142,742]">
            <node index="0" text="无票" resource-id="cn.damai:id/tv_tag" class="android.widget.TextView" bounds="[625,597][737,653]" />
          </node>
          <node index="2" text="" class="android.view.ViewGroup" clickable="true" enabled="true" bounds="[74,742][1142,942]">
            <node index="0" text="无票" resource-id="cn.damai:id/tv_tag" class="android.widget.TextView" bounds="[625,797][737,853]" />
          </node>
          <node index="3" text="" class="android.view.ViewGroup" clickable="true" enabled="true" bounds="[74,942][1142,1142]">
            <node index="0" text="无票" resource-id="cn.damai:id/tv_tag" class="android.widget.TextView" bounds="[625,997][737,1053]" />
          </node>
        </node>
      </node>
    </hierarchy>
    """
    tall_available_4_xml = """
    <hierarchy rotation="0">
      <node index="0" text="" resource-id="" class="android.widget.FrameLayout" bounds="[0,0][1216,2640]">
        <node index="1" text="" resource-id="cn.damai:id/project_detail_perform_flowlayout" class="android.widget.LinearLayout"
              bounds="[74,342][1142,2300]">
          <node index="0" text="预售" class="android.view.ViewGroup" clickable="true" enabled="true" bounds="[74,342][1142,800]" />
          <node index="1" text="预售" class="android.view.ViewGroup" clickable="true" enabled="true" bounds="[74,800][1142,1300]" />
          <node index="2" text="预售" class="android.view.ViewGroup" clickable="true" enabled="true" bounds="[74,1300][1142,1800]" />
          <node index="3" text="预售" class="android.view.ViewGroup" clickable="true" enabled="true" bounds="[74,1800][1142,2300]" />
        </node>
      </node>
    </hierarchy>
    """
    cfg = TicketConfig(price="看台680元", users=["Attendee1"], calibration_path="", sound_alert=False)
    bot = DamaiU2Bot(cfg, driver=FakeU2Driver([]), sleep_fn=lambda _: None, debug_dump_path=None)

    assert bot._has_clipped_or_hidden_prices(parse_hierarchy_xml(all_sold_out_4_xml)) is False
    assert bot._has_clipped_or_hidden_prices(parse_hierarchy_xml(tall_available_4_xml)) is True


def test_hot_buy_retry_breaks_early_when_still_on_detail_page_after_retry():
    """验证补击后次帧仍在详情页时立即退出快速等待并交回主循环接管，绝不空跑完 5 轮抓树。"""
    from damai_appium.matcher import UiNode

    cfg = TicketConfig(
        city="东莞",
        date="2026-12-25",
        price="看台380",
        users=["Attendee1"],
        sku_standby=False,
        humanize_tap=False,
        sound_alert=False,
        calibration_path="",
    )
    # 若未在 idx==1 提前 break，idx==2 将读到 LOGIN_XML 触发登录拦截；提前 break 则直接消费缓存并点击返回
    drv = FakeU2Driver([DETAIL_PAGE_XML, DETAIL_PAGE_XML, LOGIN_XML])
    bot = DamaiU2Bot(cfg, driver=drv, sleep_fn=lambda _: None, debug_dump_path=None)
    hot_xy = (540, 2170)
    bot._prelocked_buy_node = UiNode(
        index=0,
        text="立即购买",
        content_desc="",
        resource_id="cn.damai:id/trade_project_detail_purchase_status_bar_container_fl",
        class_name="android.widget.FrameLayout",
        package="cn.damai",
        clickable=True,
        selected=False,
        checked=False,
        enabled=True,
        bounds=(60, 2100, 1020, 2240),
    )
    bot._just_triggered_schedule = True
    steps: list[str] = []
    metrics: dict[str, Any] = {}

    early = bot._step_select_city_and_open_sku(steps, metrics)
    assert early is None
    assert drv.clicks == [hot_xy, hot_xy, hot_xy]
    assert metrics.get("hot_buy_retry") is True


def test_detail_page_purchase_bar_allows_lijigoupiao_with_yuyue_text():
    """验证购买容器内同时含“预约”与“立即购票”文本时不会被误判为未开抢而跳过。"""
    detail_lijigoupiao_xml = """
    <hierarchy rotation="0">
      <node index="0" text="东莞" resource-id="cn.damai:id/tv_tour_city" class="android.widget.TextView"
            clickable="true" selected="true" enabled="true" bounds="[40,120][200,200]" />
      <node index="1" text="" resource-id="cn.damai:id/trade_project_detail_purchase_status_bar_container_fl"
            class="android.widget.FrameLayout" clickable="false" enabled="true" bounds="[368,2394][1181,2553]">
        <node index="0" text="已预约 立即购票" resource-id="" class="android.widget.TextView"
              clickable="false" enabled="true" bounds="[500,2420][1050,2520]" />
      </node>
    </hierarchy>
    """
    cfg = TicketConfig(
        city="东莞",
        date="2026-12-25",
        price="看台380",
        users=["Attendee1"],
        sku_standby=False,
        humanize_tap=False,
        sound_alert=False,
        calibration_path="",
    )
    drv = FakeU2Driver([detail_lijigoupiao_xml])
    bot = DamaiU2Bot(cfg, driver=drv, sleep_fn=lambda _: None, debug_dump_path=None)
    steps: list[str] = []
    metrics: dict[str, Any] = {}

    early = bot._step_select_city_and_open_sku(steps, metrics)
    assert early is None
    assert (774, 2473) in drv.clicks


def test_confirm_mid_congestion_uncheck_not_locked_and_atomic_rescue():
    """验证第4次拥堵触发深度检查后即使后续掉勾，也不会被永久锁死，而是原子补勾提交直达付款页。"""
    congestion_xml = """<hierarchy rotation="0">
      <node index="0" text="前方拥堵，请稍后再试" package="cn.damai" bounds="[100,900][1100,1100]" />
      <node index="1" text="继续尝试" package="cn.damai" clickable="true" enabled="true" bounds="[350,1200][850,1320]" />
    </hierarchy>"""
    checked_confirm_xml = """<hierarchy rotation="0">
      <node index="0" text="确认购买" package="cn.damai" bounds="[40,100][300,180]" />
      <node index="1" resource-id="cn.damai:id/layout_main" package="cn.damai" clickable="true" enabled="true" bounds="[74,1435][1142,1606]">
        <node index="0" text="Attendee1" resource-id="cn.damai:id/text_name" package="cn.damai" bounds="[74,1456][240,1522]" />
        <node index="1" resource-id="cn.damai:id/checkbox" package="cn.damai" checkable="true" checked="true" clickable="true" enabled="true" bounds="[1065,1456][1142,1533]" />
      </node>
      <node index="2" text="立即提交" resource-id="cn.damai:id/submit_order" package="cn.damai" clickable="true" enabled="true" bounds="[687,2403][1142,2557]" />
    </hierarchy>"""
    unchecked_confirm_xml = checked_confirm_xml.replace('checked="true"', 'checked="false"')

    clock_t = {"v": 100.0}

    def fake_sleep(sec: float) -> None:
        clock_t["v"] += sec

    cfg = TicketConfig(
        price="看台380",
        users=["Attendee1"],
        blind_turbo=True,
        preset_users=True,
        sound_alert=False,
        humanize_tap=False,
        calibration_path="",
    )
    drv = FakeU2Driver(
        [
            SKU_PAGE_XML,
            SKU_PAGE_XML,
            checked_confirm_xml,    # 进确认页首帧已勾选
            congestion_xml,         # 拥堵 #1
            checked_confirm_xml,
            congestion_xml,         # 拥堵 #2
            checked_confirm_xml,
            congestion_xml,         # 拥堵 #3
            checked_confirm_xml,
            congestion_xml,         # 拥堵 #4（此前会永久锁死 rescued_preset_users）
            checked_confirm_xml,
            congestion_xml,         # 拥堵 #5 消除后观演人突然掉勾
            unchecked_confirm_xml,
            PAYMENT_XML,
        ]
    )
    bot = DamaiU2Bot(
        cfg,
        driver=drv,
        sleep_fn=fake_sleep,
        time_fn=lambda: clock_t["v"],
        mono_fn=lambda: clock_t["v"],
        debug_dump_path=None,
    )
    res = bot.run()
    assert res.status == RunStatus.REACHED_PAYMENT
    assert res.metrics.get("preset_users_rescued") is True
    assert any("防掉勾原子补选" in s for s in res.steps)


def test_missing_viewer_marker_rescues_and_resubmits_when_users_configured():
    """验证确认页出现“请先选择观演人”提示且已配置 users 时，自动原子补勾并重提交到达付款页。"""
    checked_confirm_xml = """<hierarchy rotation="0">
      <node index="0" text="确认购买" package="cn.damai" bounds="[40,100][300,180]" />
      <node index="1" resource-id="cn.damai:id/layout_main" package="cn.damai" clickable="true" enabled="true" bounds="[74,1435][1142,1606]">
        <node index="0" text="Attendee1" resource-id="cn.damai:id/text_name" package="cn.damai" bounds="[74,1456][240,1522]" />
        <node index="1" resource-id="cn.damai:id/checkbox" package="cn.damai" checkable="true" checked="true" clickable="true" enabled="true" bounds="[1065,1456][1142,1533]" />
      </node>
      <node index="2" text="立即提交" resource-id="cn.damai:id/submit_order" package="cn.damai" clickable="true" enabled="true" bounds="[687,2403][1142,2557]" />
    </hierarchy>"""
    missing_viewer_with_checkbox_xml = """<hierarchy rotation="0">
      <node index="0" text="确认购买" package="cn.damai" bounds="[40,100][300,180]" />
      <node index="1" text="请先选择观演人" package="cn.damai" bounds="[100,800][800,880]" />
      <node index="2" resource-id="cn.damai:id/layout_main" package="cn.damai" clickable="true" enabled="true" bounds="[74,1435][1142,1606]">
        <node index="0" text="Attendee1" resource-id="cn.damai:id/text_name" package="cn.damai" bounds="[74,1456][240,1522]" />
        <node index="1" resource-id="cn.damai:id/checkbox" package="cn.damai" checkable="true" checked="false" clickable="true" enabled="true" bounds="[1065,1456][1142,1533]" />
      </node>
      <node index="3" text="立即提交" resource-id="cn.damai:id/submit_order" package="cn.damai" clickable="true" enabled="true" bounds="[687,2403][1142,2557]" />
    </hierarchy>"""
    clock_t = {"v": 100.0}
    cfg = TicketConfig(
        price="看台380",
        users=["Attendee1"],
        preset_users=True,
        sound_alert=False,
        humanize_tap=False,
        calibration_path="",
    )
    bot = DamaiU2Bot(
        cfg,
        driver=FakeU2Driver([SKU_PAGE_XML, SKU_PAGE_XML, checked_confirm_xml, missing_viewer_with_checkbox_xml, PAYMENT_XML]),
        sleep_fn=lambda sec: clock_t.__setitem__("v", clock_t["v"] + sec),
        time_fn=lambda: clock_t["v"],
        mono_fn=lambda: clock_t["v"],
        debug_dump_path=None,
    )
    res = bot.run()
    assert res.status == RunStatus.REACHED_PAYMENT
    assert res.metrics.get("preset_users_rescued") is True


def test_activity_watcher_restart_after_eof_and_adb_path_cache_and_clock_keepalive(monkeypatch):
    """验证 ActivityWatcher 断流后可重新 start 复活、resolve_adb_path 缓存生效及 ServerClock.keepalive 保护锚点。"""
    import io
    import time as pytime
    from damai_appium.activity_watcher import ActivityWatcher

    # 1. ActivityWatcher EOF 断流自愈重启
    spawn_cnt = {"n": 0}

    class FakeEofProc:
        def __init__(self, line: str):
            self.stdout = io.StringIO(line)

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    def mk_proc():
        spawn_cnt["n"] += 1
        return FakeEofProc("")

    watcher = ActivityWatcher("DEV1", adb_exe="adb.exe", popen_factory=mk_proc)
    assert watcher.start() is True
    for _ in range(40):
        if not watcher.running:
            break
        pytime.sleep(0.01)
    assert watcher.running is False
    assert watcher.start() is True
    assert spawn_cnt["n"] == 2
    watcher.stop()

    # 2. resolve_adb_path 缓存命中（真实默认函数未 monkeypatch 时）
    device.clear_adb_path_cache()
    calls = {"n": 0}
    orig_which = device._ORIG_SHUTIL_WHICH
    monkeypatch.setattr(device, "_ORIG_SHUTIL_WHICH", device.shutil.which)
    monkeypatch.setattr(device.shutil, "which", device._ORIG_SHUTIL_WHICH)
    device.clear_adb_path_cache()
    p1 = device.resolve_adb_path()
    p2 = device.resolve_adb_path()
    assert p1 == p2
    device.clear_adb_path_cache()
    monkeypatch.setattr(device, "_ORIG_SHUTIL_WHICH", orig_which)
    assert calls["n"] == 0

    # 3. ServerClock.keepalive 不覆写已有 last_sync 锚点，且 _prewarm_before_drop 提前预热 Watcher
    class MockResp:
        status_code = 200

        def json(self):
            return {"data": {"t": "1700000000000"}}

    class MockSess:
        def __init__(self):
            self.hits = 0

        def get(self, _url, timeout=1.0):
            self.hits += 1
            return MockResp()

    sess = MockSess()
    clk = ServerClock(session=sess, time_fn=lambda: 1700000000.0, mono_fn=lambda: 10.0, sleep_fn=lambda _: None)
    sync_res = clk.sync(samples=2, warmup=0)
    hits_before = sess.hits
    assert clk.keepalive(timeout=1.0) is True
    assert sess.hits == hits_before + 1
    assert clk.last_sync is sync_res

    class StubWatcher:
        def __init__(self):
            self.running = False
            self.starts = 0

        def start(self):
            self.starts += 1
            self.running = True
            return True

    sw = StubWatcher()
    bot = DamaiU2Bot(TicketConfig(price="看台380", users=["Attendee1"]), driver=FakeU2Driver([]), activity_watcher=sw)
    bot._prewarm_before_drop(clk)
    assert sw.starts == 1
    assert clk.last_sync is sync_res


def test_watch_explicit_unavailable_date_index_short_circuits_with_zero_ocr():
    """验证已知 date_index 已在场次列表中明确标为无票时，即使后续场次显示可预约也 0 OCR / 0 滑屏直接短路。"""
    sku_sold0_reserve12_xml = """
    <hierarchy rotation="0">
      <node index="0" text="东莞·测试演唱会" resource-id="cn.damai:id/tv_title" bounds="[74,183][1142,240]" />
      <node index="1" text="" resource-id="cn.damai:id/project_detail_perform_flowlayout" bounds="[74,342][1142,942]">
        <node index="0" text="" class="android.view.ViewGroup" clickable="true" enabled="true" bounds="[74,342][1142,542]">
          <node index="0" text="无票" resource-id="cn.damai:id/tv_tag" class="android.widget.TextView" bounds="[625,397][737,453]" />
        </node>
        <node index="1" text="" class="android.view.ViewGroup" clickable="true" enabled="true" bounds="[74,542][1142,742]">
          <node index="0" text="可预约" resource-id="cn.damai:id/tv_tag" class="android.widget.TextView" bounds="[625,597][737,653]" />
        </node>
        <node index="2" text="" class="android.view.ViewGroup" clickable="true" enabled="true" bounds="[74,742][1142,942]">
          <node index="0" text="可预约" resource-id="cn.damai:id/tv_tag" class="android.widget.TextView" bounds="[625,797][737,853]" />
        </node>
      </node>
      <node index="2" text="票档" resource-id="cn.damai:id/tv_price_name" bounds="[74,1000][186,1050]" />
    </hierarchy>
    """
    ocr_calls = {"n": 0}

    class SpyOcr:
        def __call__(self, _arr):
            ocr_calls["n"] += 1
            return ([], None)

    cfg = TicketConfig(
        city="东莞",
        date="2026-12-25",
        date_index=0,
        price="看台380",
        price_index=0,
        users=["Attendee1"],
        blind_turbo=True,
        max_retries=1,
        sound_alert=False,
        calibration_path="",
    )
    drv = FakeU2Driver([sku_sold0_reserve12_xml, sku_sold0_reserve12_xml])
    bot = DamaiU2Bot(cfg, driver=drv, sleep_fn=lambda _: None, debug_dump_path=None, ocr_engine=SpyOcr())
    res = bot.run()
    assert res.status == RunStatus.SOLD_OUT
    assert ocr_calls["n"] == 0
    assert drv.swipes == []


def test_calibration_skips_confirm_xy_when_sku_in_reserve_mode(tmp_path: Path, monkeypatch):
    """验证处于“可预约”态的选票页运行离线校准时，禁止写入居中确认按钮 confirm_xy 以防开售落入死区。"""
    from damai_appium import calibration

    reserve_sku_xml = """
    <hierarchy rotation="0">
      <node index="0" text="东莞·测试演唱会" resource-id="cn.damai:id/tv_title" bounds="[74,183][1142,240]" />
      <node index="1" text="" resource-id="cn.damai:id/project_detail_perform_flowlayout" bounds="[74,342][1142,742]">
        <node index="0" text="2026-12-25" class="android.view.ViewGroup" clickable="true" enabled="true" bounds="[74,342][1142,542]">
          <node index="0" text="预售" resource-id="cn.damai:id/tv_tag" class="android.widget.TextView" bounds="[625,397][737,453]" />
        </node>
      </node>
      <node index="2" text="" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" bounds="[74,1100][967,1500]">
        <node index="0" text="看台380元 可预约" class="android.widget.FrameLayout" clickable="true" enabled="true" bounds="[74,1100][596,1300]" />
      </node>
      <node index="3" text="开抢提醒" resource-id="cn.damai:id/btn_buy_view" bounds="[280,2402][1142,2556]" />
    </hierarchy>
    """
    monkeypatch.setattr(calibration, "connect_u2", lambda _serial=None: FakeU2Driver([reserve_sku_xml]))
    monkeypatch.setattr(calibration, "capture_screenshot", lambda _drv: None)
    out_path = tmp_path / "cal.json"
    rc = calibration.run_calibrate(keyword="测试艺人", city="东莞", date="2026-12-25", price="看台380", calibration_path=out_path)
    assert rc == 0
    saved = calibration.load_calibration_store(out_path)[calibration.make_show_key("测试艺人", "东莞")]
    assert saved.confirm_xy is None


def test_fast_reject_cooldown_and_watch_round1_performance_report(capsys):
    """验证连续 2 次 <200ms 秒拒拥堵弹窗触发自适应冷却，且 watch_mode 首轮失败时输出完整性能战报。"""
    congestion_xml = """<hierarchy rotation="0">
      <node index="0" text="前方拥堵，请稍后再试" package="cn.damai" bounds="[100,900][1100,1100]" />
      <node index="1" text="继续尝试" package="cn.damai" clickable="true" enabled="true" bounds="[350,1200][850,1320]" />
    </hierarchy>"""
    checked_confirm_xml = """<hierarchy rotation="0">
      <node index="0" text="确认购买" package="cn.damai" bounds="[40,100][300,180]" />
      <node index="1" resource-id="cn.damai:id/layout_main" package="cn.damai" clickable="true" enabled="true" bounds="[74,1435][1142,1606]">
        <node index="0" text="Attendee1" resource-id="cn.damai:id/text_name" package="cn.damai" bounds="[74,1456][240,1522]" />
        <node index="1" resource-id="cn.damai:id/checkbox" package="cn.damai" checkable="true" checked="true" clickable="true" enabled="true" bounds="[1065,1456][1142,1533]" />
      </node>
      <node index="2" text="立即提交" resource-id="cn.damai:id/submit_order" package="cn.damai" clickable="true" enabled="true" bounds="[687,2403][1142,2557]" />
    </hierarchy>"""
    clock_t = {"v": 0.0}

    def fake_sleep(sec: float) -> None:
        clock_t["v"] += sec

    cfg = TicketConfig(
        price="看台380",
        users=["Attendee1"],
        preset_users=True,
        congestion_retry_seconds=8.0,
        watch_mode=True,
        watch_max_minutes=0.05,  # 3秒限制，使首轮失败后立即退出打印战报
        sound_alert=False,
        humanize_tap=False,
        calibration_path="",
    )
    bot = DamaiU2Bot(
        cfg,
        driver=FakeU2Driver(
            [
                SKU_PAGE_XML,
                SKU_PAGE_XML,
                checked_confirm_xml,  # 进入确认页前抓帧
                checked_confirm_xml,  # 首帧提交
                congestion_xml,       # 秒拒 #1 (gap=80ms < 200ms -> streak=1)
                checked_confirm_xml,  # 重击
                congestion_xml,       # 秒拒 #2 (gap=80ms < 200ms -> streak=2 -> 冷却250ms)
                checked_confirm_xml,  # 重击
                congestion_xml,       # 秒拒 #3 保险兜底
                checked_confirm_xml,
            ]
        ),
        sleep_fn=fake_sleep,
        time_fn=lambda: clock_t["v"],
        mono_fn=lambda: clock_t["v"],
        debug_dump_path=None,
    )
    res = bot.run()
    assert res.status == RunStatus.SOLD_OUT
    assert int(res.metrics.get("fast_reject_cooldowns", 0)) >= 1
    out = capsys.readouterr().out
    assert "性能战报" in out
    assert "拥堵突围" in out


def test_find_best_price_node_deprioritizes_obstructed_view_unless_explicitly_requested():
    """验证正常视角票档优先于“视线不佳/遮挡”档位；明确点名或正常档缺货时仍可命中视线不佳档。"""
    xml_both = """
    <hierarchy rotation="0">
      <node index="0" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" bounds="[74,710][960,2100]">
        <node index="0" text="看台380元（视线不佳） 可预约" class="android.widget.FrameLayout" clickable="true" enabled="true" bounds="[74,710][907,910]" />
        <node index="1" text="看台380元 可预约" class="android.widget.FrameLayout" clickable="true" enabled="true" bounds="[74,910][645,1110]" />
        <node index="2" text="看台580元(视线不住） 氧组" class="android.widget.FrameLayout" clickable="true" enabled="true" bounds="[74,1110][908,1310]" />
        <node index="3" text="看台580元 可预约" class="android.widget.FrameLayout" clickable="true" enabled="true" bounds="[74,1310][646,1510]" />
      </node>
    </hierarchy>
    """
    nodes = parse_hierarchy_xml(xml_both)
    assert find_best_price_node(nodes, "看台380元").index == 1
    assert find_best_price_node(nodes, "看台580").index == 3
    assert find_best_price_node(nodes, "看台380元（视线不佳）").index == 0

    xml_only_obstructed = """
    <hierarchy rotation="0">
      <node index="0" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" bounds="[74,710][960,1200]">
        <node index="0" text="看台380元（视线不佳）" class="android.widget.FrameLayout" clickable="true" enabled="true" bounds="[74,710][907,910]" />
        <node index="1" text="看台380元 缺货登记" class="android.widget.FrameLayout" clickable="true" enabled="true" bounds="[74,910][645,1110]" />
      </node>
    </hierarchy>
    """
    nodes_fallback = parse_hierarchy_xml(xml_only_obstructed)
    assert find_best_price_node(nodes_fallback, "看台380元").index == 0


def test_cli_override_price_or_show_clears_stale_config_indices(tmp_path: Path, monkeypatch):
    """验证 CLI 传 --price 改票档或 --artist/--city 切演出而未传索引时，自动清除 config.jsonc 遗留旧索引。"""
    cfg_file = tmp_path / "custom.jsonc"
    cfg_file.write_text(
        """{
          "keyword": "歌手A",
          "city": "广州",
          "date": "2026-12-17",
          "date_index": 0,
          "price": "看台380元",
          "price_index": 0,
          "users": ["Attendee1"]
        }""",
        encoding="utf-8",
    )
    captured: dict[str, TicketConfig] = {}

    class StubBot:
        def __init__(self, c, **_kw):
            captured["cfg"] = c

        def run(self):
            return SimpleNamespace(is_terminal_success=True)

    monkeypatch.setattr(cli, "DamaiU2Bot", StubBot)

    # 1. 仅覆写 --price 且未传 --price-index -> 保留 date_index=0，清除 price_index
    assert cli.main_buy(["--config", str(cfg_file), "--price", "看台680元"]) == 0
    assert captured["cfg"].date_index == 0
    assert captured["cfg"].price_index is None

    # 2. 切换 --artist/--city 且未传索引 -> 同时清除遗留 date_index 与 price_index
    assert cli.main_buy(["--config", str(cfg_file), "--artist", "歌手B", "--city", "深圳", "--price", "看台"]) == 0
    assert captured["cfg"].date_index is None
    assert captured["cfg"].price_index is None

    # 3. 显式传入 --price-index 时保持显式指定值
    assert cli.main_buy(["--config", str(cfg_file), "--price", "看台380元", "--price-index", "1"]) == 0
    assert captured["cfg"].price_index == 1


def test_two_stage_activity_watcher_prevents_spurious_hot_retry():
    """验证零点首击后若 watcher 收到 started（随后 displayed），绝不触发乌龙补击且正常唤醒。"""
    from damai_appium.activity_watcher import ActivityEvent
    from damai_appium.matcher import UiNode

    class TwoStageWatcher:
        running = True

        def __init__(self):
            self.wait_calls: list[tuple[tuple[str, ...], tuple[str, ...], float, float | None]] = []
            self._mono_v = 10.0

        def now(self) -> float:
            return self._mono_v

        def has_seen(self, markers, kinds=("displayed", "resumed", "started"), since=None):
            return None

        def wait_for(self, markers, kinds=("displayed", "resumed"), timeout=0.5, since=None):
            self.wait_calls.append((markers, kinds, timeout, since))
            if "started" in kinds:
                return ActivityEvent(
                    mono_ts=10.14,
                    kind="started",
                    package="cn.damai",
                    activity="NcovSkuActivity",
                    full_class="cn.damai.commonbusiness.seatbiz.sku.qilin.ui.NcovSkuActivity",
                )
            if "displayed" in kinds:
                return ActivityEvent(
                    mono_ts=10.22,
                    kind="displayed",
                    package="cn.damai",
                    activity="NcovSkuActivity",
                    full_class="cn.damai.commonbusiness.seatbiz.sku.qilin.ui.NcovSkuActivity",
                )
            return None

    cfg = TicketConfig(
        city="上海",
        date="2026-12-24",
        price="看台380元",
        users=["Attendee1"],
        sku_standby=False,
        humanize_tap=False,
        sound_alert=False,
        calibration_path="",
    )
    drv = FakeU2Driver([SKU_PAGE_XML])
    sw = TwoStageWatcher()
    bot = DamaiU2Bot(cfg, driver=drv, sleep_fn=lambda _: None, activity_watcher=sw, debug_dump_path=None)
    hot_xy = (774, 2473)
    bot._prelocked_buy_node = UiNode(
        index=0,
        text="立即购买",
        content_desc="",
        resource_id="cn.damai:id/trade_project_detail_purchase_status_bar_container_fl",
        class_name="android.widget.FrameLayout",
        package="cn.damai",
        clickable=True,
        selected=False,
        checked=False,
        enabled=True,
        bounds=(368, 2394, 1181, 2553),
    )
    bot._just_triggered_schedule = True
    metrics: dict[str, Any] = {}
    steps: list[str] = []

    early = bot._step_select_city_and_open_sku(steps, metrics)
    assert early is None
    assert drv.clicks.count(hot_xy) == 1
    assert metrics.get("hot_buy_retry") is None
    assert metrics.get("logcat_wakes", 0) >= 1
    # 第一段等 started/resumed/displayed (0.25s)，第二段专等 displayed (0.18s)
    assert len(sw.wait_calls) >= 2
    assert sw.wait_calls[1][1] == ("displayed",)


def test_baxia_risk_activity_full_class_global_pause_and_deadline_reset(monkeypatch):
    """验证霸下风控完整类名 0ms 捕获、零抓树冻结等待、切回顺延 deadline 并重置退避计时。"""
    from damai_appium.activity_watcher import ActivityEvent, parse_logcat_activity_line_full

    # 1. 验证 full_class 解析保留 middletier.fc.ui. 前缀
    assert parse_logcat_activity_line_full(
        "I/wm_on_resume_called( 5209): [123,cn.damai/com.alibaba.wireless.security.open.middletier.fc.ui.ContainerActivity,RESUME_ACTIVITY,1]"
    ) == (
        "resumed",
        "cn.damai",
        "ContainerActivity",
        "com.alibaba.wireless.security.open.middletier.fc.ui.ContainerActivity",
    )
    assert parse_logcat_activity_line_full(
        "I/wm_create_activity( 5209): [0,1,2,cn.damai/com.alibaba.wireless.security.open.middletier.fc.ui.ExtContainerActivity,NULL,NULL]"
    ) == (
        "started",
        "cn.damai",
        "ExtContainerActivity",
        "com.alibaba.wireless.security.open.middletier.fc.ui.ExtContainerActivity",
    )

    # 2. 模拟确认页突围时触发霸下风控 ContainerActivity（此时 XML 仍停在普通确认页，仅靠 watcher 捕获）
    clock_t = {"v": 100.0}

    class RiskWatcher:
        running = True

        def __init__(self):
            self.risk_fired = False
            self.resolved = False
            self.events: list[ActivityEvent] = []

        def now(self) -> float:
            return clock_t["v"]

        def trigger_risk(self):
            if not self.risk_fired:
                self.risk_fired = True
                self.events.append(
                    ActivityEvent(
                        mono_ts=clock_t["v"],
                        kind="resumed",
                        package="cn.damai",
                        activity="ContainerActivity",
                        full_class="com.alibaba.wireless.security.open.middletier.fc.ui.ContainerActivity",
                    )
                )

        def has_seen(self, markers, kinds=("displayed", "resumed", "started"), since=None):
            for ev in reversed(self.events):
                if since is not None and ev.mono_ts < since:
                    continue
                if ev.kind not in kinds:
                    continue
                if any(m in ev.activity or m in ev.package or m in ev.full_class for m in markers):
                    return ev
            return None

        def wait_for(self, markers, kinds=("displayed", "resumed"), timeout=0.5, since=None):
            if "DmOrderActivity" in markers and not self.resolved and self.risk_fired:
                # 模拟用户耗时 12 秒划过滑块后切回 DmOrderActivity（若不顺延 pay_deadline=8s 会误超时！）
                clock_t["v"] += 12.0
                self.resolved = True
                back_ev = ActivityEvent(
                    mono_ts=clock_t["v"],
                    kind="resumed",
                    package="cn.damai",
                    activity="DmOrderActivity",
                    full_class="cn.damai.ultron.view.activity.DmOrderActivity",
                )
                self.events.append(back_ev)
                return back_ev
            return None

    rw = RiskWatcher()
    checked_confirm_xml = """<hierarchy rotation="0">
      <node index="0" text="确认购买" package="cn.damai" bounds="[40,100][300,180]" />
      <node index="1" resource-id="cn.damai:id/layout_main" package="cn.damai" clickable="true" enabled="true" bounds="[74,1435][1142,1606]">
        <node index="0" text="Attendee1" resource-id="cn.damai:id/text_name" package="cn.damai" bounds="[74,1456][240,1522]" />
        <node index="1" resource-id="cn.damai:id/checkbox" package="cn.damai" checkable="true" checked="true" clickable="true" enabled="true" bounds="[1065,1456][1142,1533]" />
      </node>
      <node index="2" text="立即提交" resource-id="cn.damai:id/submit_order" package="cn.damai" clickable="true" enabled="true" bounds="[687,2403][1142,2557]" />
    </hierarchy>"""

    class RiskDriver(FakeU2Driver):
        def __init__(self):
            super().__init__([SKU_PAGE_XML, SKU_PAGE_XML, checked_confirm_xml, checked_confirm_xml, PAYMENT_XML])
            self._submit_hits = 0

        def click(self, x: int, y: int):
            super().click(x, y)
            if y >= 2400 and x >= 680 and not rw.risk_fired:
                self._submit_hits += 1
                if self._submit_hits == 1:
                    rw.trigger_risk()

    alerts: list[bool] = []
    monkeypatch.setattr("damai_appium.bot.play_captcha_alert", lambda enabled=True: alerts.append(bool(enabled)))

    cfg = TicketConfig(
        price="看台380",
        users=["Attendee1"],
        preset_users=True,
        congestion_retry_seconds=8.0,  # 若滑块耗时 12s 不顺延 deadline 会直接超时失败
        max_retries=1,
        sound_alert=True,
        humanize_tap=False,
        calibration_path="",
    )
    bot = DamaiU2Bot(
        cfg,
        driver=RiskDriver(),
        sleep_fn=lambda sec: clock_t.__setitem__("v", clock_t["v"] + sec),
        time_fn=lambda: clock_t["v"],
        mono_fn=lambda: clock_t["v"],
        activity_watcher=rw,
        debug_dump_path=None,
    )
    res = bot.run()
    assert res.status == RunStatus.REACHED_PAYMENT
    assert res.metrics.get("captcha_pauses") == 1
    assert res.metrics.get("captcha_pause_sec", 0.0) >= 12.0
    assert alerts == [True]


def test_stay_on_confirm_throttles_congestion_and_humanize_offset_bounds():
    """验证 --stay-on-confirm 在拥堵弹窗分支遵守温和限速，且放宽后拟人偏移仍在控件边界内。"""
    import random

    congestion_xml = """<hierarchy rotation="0">
      <node index="0" text="前方拥堵，请稍后再试" package="cn.damai" bounds="[100,900][1100,1100]" />
      <node index="1" text="继续尝试" package="cn.damai" clickable="true" enabled="true" bounds="[350,1200][850,1320]" />
    </hierarchy>"""
    checked_confirm_xml = """<hierarchy rotation="0">
      <node index="0" text="确认购买" package="cn.damai" bounds="[40,100][300,180]" />
      <node index="1" resource-id="cn.damai:id/layout_main" package="cn.damai" clickable="true" enabled="true" bounds="[74,1435][1142,1606]">
        <node index="0" text="Attendee1" resource-id="cn.damai:id/text_name" package="cn.damai" bounds="[74,1456][240,1522]" />
        <node index="1" resource-id="cn.damai:id/checkbox" package="cn.damai" checkable="true" checked="true" clickable="true" enabled="true" bounds="[1065,1456][1142,1533]" />
      </node>
      <node index="2" text="立即提交" resource-id="cn.damai:id/submit_order" package="cn.damai" clickable="true" enabled="true" bounds="[687,2403][1142,2557]" />
    </hierarchy>"""
    clock_t = {"v": 0.0}
    sleeps: list[float] = []

    def fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        clock_t["v"] += sec

    cfg = TicketConfig(
        price="看台380",
        users=["Attendee1"],
        stay_on_confirm=True,
        watch_mode=True,
        watch_interval_sec=2.0,
        congestion_retry_seconds=10.0,
        sound_alert=False,
        humanize_tap=True,
        calibration_path="",
    )
    drv = FakeU2Driver(
        [
            SKU_PAGE_XML,
            SKU_PAGE_XML,
            checked_confirm_xml,  # 进入确认页等待退出前抓帧
            checked_confirm_xml,  # 突围循环第1次状态抓帧（未拥堵）
            congestion_xml,       # 突围循环抓到拥堵弹窗
            checked_confirm_xml,  # 消除弹窗后回到确认页触发 stay_on_confirm 温和等待 (>=1.5s) 再提交
            PAYMENT_XML,
        ]
    )
    bot = DamaiU2Bot(
        cfg,
        driver=drv,
        sleep_fn=fake_sleep,
        time_fn=lambda: clock_t["v"],
        mono_fn=lambda: clock_t["v"],
        rng=random.Random(42),
        debug_dump_path=None,
    )
    res = bot.run()
    assert res.status == RunStatus.REACHED_PAYMENT
    # stay_on_confirm 消除拥堵后必须按温和间隔等待 (>= 1.5s) 再提交
    assert any(s >= 1.5 for s in sleeps)
    # 校验所有放宽微偏移点击均在控件安全区域内
    assert all(0 <= x <= 1216 and 0 <= y <= 2640 for x, y in drv.clicks)


def test_fast_dump_hierarchy_prefers_jsonrpc_with_fallback():
    """验证 fast_dump_hierarchy 优先直调 jsonrpc.dumpWindowHierarchy 绕开重试黑洞，失败时优雅降级。"""
    from damai_appium.matcher import fast_dump_hierarchy

    rpc_calls: list[tuple] = []

    class FastRpcDriver:
        class Rpc:
            def dumpWindowHierarchy(self, compressed, max_depth, http_timeout=None):
                rpc_calls.append((compressed, max_depth, http_timeout))
                return "<hierarchy><node /></hierarchy>"

        jsonrpc = Rpc()

        def dump_hierarchy(self, **_kw):
            raise AssertionError("不应调用带阻塞重试的 dump_hierarchy")

    assert "<hierarchy>" in fast_dump_hierarchy(FastRpcDriver())
    assert rpc_calls == [(True, 50, 2.0)]

    # jsonrpc 异常时优雅降级回 dump_hierarchy
    class FallbackRpcDriver:
        class Rpc:
            def dumpWindowHierarchy(self, *_a, **_kw):
                raise RuntimeError("rpc error")

        jsonrpc = Rpc()

        def dump_hierarchy(self, compressed=False, pretty=True):
            return f"<hierarchy compressed='{compressed}'/>"

    assert "compressed='True'" in fast_dump_hierarchy(FallbackRpcDriver())


def test_early_preset_direct_jump_guards_explicit_price_index_and_sold_out():
    """验证攻略预填直冲当显式指定 price_index=1（未确认选中）时不跳过票档，缺货时直接返回 SOLD_OUT。"""
    multi_same_price_xml = """
    <hierarchy rotation="0">
      <node index="0" text="上海·测试演唱会" resource-id="cn.damai:id/tv_title" bounds="[74,183][1142,240]" />
      <node index="1" resource-id="cn.damai:id/project_detail_perform_flowlayout" bounds="[74,342][1142,542]">
        <node index="0" text="2026-12-24" class="android.view.ViewGroup" clickable="true" selected="true" enabled="true" bounds="[74,342][1142,542]" />
      </node>
      <node index="2" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" bounds="[74,710][960,1200]">
        <node index="0" text="看台380元（视线不佳）" class="android.widget.FrameLayout" clickable="true" enabled="true" bounds="[74,710][907,910]" />
        <node index="1" text="看台380元" class="android.widget.FrameLayout" clickable="true" enabled="true" bounds="[74,910][645,1110]" />
      </node>
      <node index="3" text="380" resource-id="cn.damai:id/tv_price" bounds="[100,2438][200,2522]" />
      <node index="4" text="确定" resource-id="cn.damai:id/btn_buy_view" clickable="true" enabled="true" bounds="[756,2402][1142,2556]" />
    </hierarchy>
    """
    cfg = TicketConfig(
        city="上海",
        date="2026-12-24",
        date_index=0,
        price="看台380元",
        price_index=1,
        users=["Attendee1"],
        blind_turbo=True,
        preset_users=True,
        dry_run=True,
        humanize_tap=False,
        sound_alert=False,
        calibration_path="",
    )
    drv = FakeU2Driver([multi_same_price_xml, multi_same_price_xml, multi_same_price_xml, ORDER_CONFIRM_XML])
    bot = DamaiU2Bot(cfg, driver=drv, sleep_fn=lambda _: None, debug_dump_path=None)
    res = bot.run()
    assert res.status == RunStatus.DRY_RUN_DONE
    # 必须点击过 index=1 正常视角票档中心 (359, 1010)，而不是盲目跳过直点确定
    assert (359, 1010) in drv.clicks
    assert (949, 2479) in drv.clicks

    # 当显式 price_index=1 为缺货登记时，立即返回 SOLD_OUT，严禁误购同价 index=0
    sold_out_idx1_xml = multi_same_price_xml.replace('text="看台380元"', 'text="看台380元 缺货登记"')
    cfg.max_retries = 1
    drv2 = FakeU2Driver([sold_out_idx1_xml, sold_out_idx1_xml])
    res2 = DamaiU2Bot(cfg, driver=drv2, sleep_fn=lambda _: None, debug_dump_path=None).run()
    assert res2.status == RunStatus.SOLD_OUT
    assert (949, 2479) not in drv2.clicks


def test_clock_median_anchor_alignment_and_resync_rtt_rollback():
    """验证 ServerClock 锚点按中位数偏移对齐，且 15s 临门重校时若 RTT 劣化 >1.5x 自动回滚优质旧锚点。"""
    # 1. 中位数锚点对齐测试：构造 3 个样本 offset 分别为 -100, -100, -300（rtt 分别为 10, 20, 30）
    samples_data = iter(
        [
            (0.010, -300.0),  # rtt=10ms（最小RTT），server 晚偏大
            (0.020, -100.0),  # rtt=20ms
            (0.030, -100.0),  # rtt=30ms -> median_offset=-100.0
            # 第 4~7 次为 15s 重校时劣化样本 (rtt=200ms > 10ms*1.5)
            (0.200, -500.0),
            (0.210, -500.0),
            (0.220, -500.0),
            (0.230, -500.0),
        ]
    )
    mono_v = {"v": 0.0}
    wall_v = {"v": 1700000000.0}

    class FakeHttpResp:
        def __init__(self, srv_ms: float):
            self._srv_ms = srv_ms
            self.status_code = 200

        def json(self):
            return {"data": {"t": str(self._srv_ms)}}

    class AlignSession:
        def get(self, _url, timeout=2.5):
            rtt, off = next(samples_data)
            mono_v["v"] += rtt
            wall_v["v"] += rtt
            mid_wall_ms = (wall_v["v"] - rtt / 2.0) * 1000.0
            return FakeHttpResp(mid_wall_ms + off)

    clk = ServerClock(
        session=AlignSession(),
        time_fn=lambda: wall_v["v"],
        mono_fn=lambda: mono_v["v"],
        sleep_fn=lambda s: (mono_v.__setitem__("v", mono_v["v"] + s), wall_v.__setitem__("v", wall_v["v"] + s)),
    )
    first_sync = clk.sync(samples=3, warmup=0)
    assert first_sync.offset_ms == -100.0
    # now_ms 应与中位数偏移 (-100ms) 对齐而非采用 top_k[0] 的异常 -300ms
    assert abs((clk.now_ms() - wall_v["v"] * 1000.0) - (-100.0)) < 1e-2

    target_dt = datetime.fromtimestamp(wall_v["v"] + 12.0)
    clk.wait_until(target_dt, lead_time_ms=80)
    # 15s 重校时 RTT(200ms) 远差于原 10ms，应回滚保留 first_sync
    assert clk.last_sync is first_sync


def test_ctrl_c_dumps_snapshot_calibration_and_report_and_nondetail_warning(tmp_path: Path, capsys):
    """验证非详情页预锁打印告警，以及遇 Ctrl+C 中断时仍先落盘现场 XML、校准坐标与战报再重新抛出。"""
    dump_file = tmp_path / "last_failed_page.xml"
    cal_file = tmp_path / "cal.json"

    class InterruptOnConfirmDriver(FakeU2Driver):
        def click(self, x: int, y: int):
            super().click(x, y)
            if y >= 2100:
                raise KeyboardInterrupt()

    # 1. 非详情页启动 _prelock_hot_buy_button 打印清晰告警
    bot_warn = DamaiU2Bot(
        TicketConfig(price="看台680元", users=["Attendee1"], calibration_path=""),
        driver=FakeU2Driver([SKU_PAGE_XML]),
        debug_dump_path=None,
    )
    warn_steps: list[str] = []
    bot_warn._prelock_hot_buy_button(warn_steps)
    assert any("非演出详情页" in s for s in warn_steps)

    # 2. run_once 中途 KeyboardInterrupt：验证落盘与重抛
    cfg = TicketConfig(
        keyword="测试艺人",
        city="深圳",
        date="2026-12-31",
        price="看台680元",
        users=["Attendee1"],
        sound_alert=False,
        humanize_tap=False,
        calibration_path=str(cal_file),
    )
    drv = InterruptOnConfirmDriver([SKU_PAGE_XML, SKU_PAGE_XML])
    bot = DamaiU2Bot(cfg, driver=drv, debug_dump_path=dump_file)
    with pytest.raises(KeyboardInterrupt):
        bot.run_once()

    assert dump_file.exists()
    assert (tmp_path / "first_attempt_failed.xml").exists()
    out = capsys.readouterr().out
    assert "性能战报" in out


def test_get_show_title_supports_detail_floating_title_bar():
    """验证详情页下滚后顶部悬浮标题栏 project_detail_title_bar_title 可作为标题回退。"""
    from damai_appium.matcher import get_show_title

    xml = """
    <hierarchy rotation="0">
      <node index="0" resource-id="cn.damai:id/project_detail_title_bar_title" text="成都·测试巡回演唱会 - 成都站" bounds="[277,156][887,213]" />
    </hierarchy>
    """
    nodes = parse_hierarchy_xml(xml)
    assert get_show_title(nodes) == "成都·测试巡回演唱会 - 成都站"


def test_notice_blocks_go_enable_and_external_app_and_reserve_sku_fast_backs():
    """验证禁点去开启弹窗、外部包名禁点关闭及盲打遇预约态SKU页秒退不误点。"""
    # 1. 主题弹窗含“去开启”引导按钮时，避开确认改点取消
    go_enable_dialog_xml = """
    <hierarchy rotation="0">
      <node index="0" text="开启开抢提醒" class="android.widget.TextView" package="cn.damai" bounds="[100,400][800,480]" />
      <node index="1" text="去开启" resource-id="cn.damai:id/damai_theme_dialog_confirm_btn" class="android.widget.TextView"
            package="cn.damai" clickable="true" enabled="true" bounds="[600,1400][1000,1520]" />
      <node index="2" text="暂不" resource-id="cn.damai:id/damai_theme_dialog_cancel_btn" class="android.widget.TextView"
            package="cn.damai" clickable="true" enabled="true" bounds="[200,1400][500,1520]" />
    </hierarchy>
    """
    cfg = TicketConfig(city="成都", price="看台488元", users=["Attendee1"], humanize_tap=False, sound_alert=False, calibration_path="")
    drv1 = FakeU2Driver([go_enable_dialog_xml])
    bot1 = DamaiU2Bot(cfg, driver=drv1, sleep_fn=lambda _: None, debug_dump_path=None)
    assert bot1._dismiss_congestion_or_notice(parse_hierarchy_xml(go_enable_dialog_xml), [], {}) is True
    assert drv1.clicks == [(350, 1460)]

    # 2. 外部系统包页含“关闭”节点时严禁盲点
    ext_pkg_xml = """
    <hierarchy rotation="0">
      <node index="0" text="系统静默通道" package="com.oplus.notificationmanager" bounds="[100,400][600,480]" />
      <node index="1" text="关闭" package="com.oplus.notificationmanager" clickable="true" enabled="true" bounds="[700,600][900,700]" />
    </hierarchy>
    """
    drv2 = FakeU2Driver([ext_pkg_xml])
    bot2 = DamaiU2Bot(cfg, driver=drv2, sleep_fn=lambda _: None, debug_dump_path=None)
    assert bot2._dismiss_congestion_or_notice(parse_hierarchy_xml(ext_pkg_xml), [], {}) is False
    assert drv2.clicks == []

    # 3. blind_turbo 遇“预约想看票档 + 取消预约”页面直接退回不点票档或确定
    reserve_sku_xml = """
    <hierarchy rotation="0">
      <node index="0" text="返回" resource-id="cn.damai:id/title_back_btn" package="cn.damai" clickable="true" enabled="true" bounds="[74,135][158,289]" />
      <node index="1" text="预约想看票档" package="cn.damai" bounds="[74,816][410,882]" />
      <node index="2" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" package="cn.damai" bounds="[74,910][700,1200]">
        <node index="0" text="看台488元 可预约" class="android.widget.FrameLayout" package="cn.damai" clickable="true" enabled="true" bounds="[74,910][645,1110]" />
      </node>
      <node index="3" text="取消预约" resource-id="cn.damai:id/btn_buy_view" package="cn.damai" clickable="true" enabled="true" bounds="[400,2400][1100,2550]" />
    </hierarchy>
    """
    cfg_blind = TicketConfig(
        city="成都",
        date_index=0,
        price="看台488元",
        price_index=0,
        users=["Attendee1"],
        blind_turbo=True,
        max_retries=1,
        humanize_tap=False,
        sound_alert=False,
        calibration_path="",
    )
    drv3 = FakeU2Driver([reserve_sku_xml, reserve_sku_xml])
    bot3 = DamaiU2Bot(cfg_blind, driver=drv3, sleep_fn=lambda _: None, debug_dump_path=None)
    res3 = bot3.run()
    assert res3.status == RunStatus.FAILED
    assert "预约想看" in res3.message
    assert drv3.clicks == [(116, 212)]


def test_multi_price_and_date_fallback_and_reserve_mode_not_blocking_sold_out(monkeypatch):
    """验证普通缺货不误判预约态、多档/多场 CLI 解析，以及首档缺货顺延票档/切场/任选。"""
    from damai_appium.bot import RunResult
    from damai_appium.matcher import is_sku_in_reserve_mode

    # 1. 开售后首档缺货导致按钮含“缺货登记”或暂未启用时，不应误判为未开抢预约态
    normal_sold_out_btn_xml = """
    <hierarchy rotation="0">
      <node index="0" text="票档" package="cn.damai" bounds="[74,600][300,660]" />
      <node index="1" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" package="cn.damai" bounds="[74,700][800,1200]">
        <node index="0" text="看台488元 缺货登记" class="android.widget.FrameLayout" package="cn.damai" clickable="true" enabled="false" bounds="[74,710][645,910]" />
        <node index="1" text="看台688元" class="android.widget.FrameLayout" package="cn.damai" clickable="true" enabled="true" bounds="[74,910][645,1110]" />
      </node>
      <node index="2" text="确定" resource-id="cn.damai:id/btn_buy_view" package="cn.damai" clickable="true" enabled="false" bounds="[756,2402][1142,2556]" />
    </hierarchy>
    """
    assert is_sku_in_reserve_mode(parse_hierarchy_xml(normal_sold_out_btn_xml)) is False

    # 2. CLI --date-indices / --prices / --price-indices / --fallback-any-price 解析与配置校验
    captured: dict[str, TicketConfig] = {}

    class StubBot:
        def __init__(self, cfg):
            captured["cfg"] = cfg

        def run(self):
            return RunResult(status=RunStatus.DRY_RUN_DONE, message="ok")

    monkeypatch.setattr(cli, "DamaiU2Bot", StubBot)
    rc = cli.main_buy(
        [
            "--artist",
            "测试歌手",
            "--date-indices",
            "0,1",
            "--prices",
            "看台488元,看台688元",
            "--price-indices",
            "0,1,2",
            "--fallback-any-price",
            "--dry-run",
        ]
    )
    assert rc == 0
    assert captured["cfg"].date_index == 0
    assert captured["cfg"].effective_date_indices == [0, 1]
    assert captured["cfg"].effective_prices == ["看台488元", "看台688元"]
    assert captured["cfg"].effective_price_indices == [0, 1, 2]
    assert captured["cfg"].fallback_any_price is True
    assert cli.main_buy(["--price-indices", "bad"]) == 1

    # 3. 隐藏文本多档顺延：index=0 缺货登记 -> 原地顺延至 index=1 点击确认直达确认页
    hidden_p0_soldout_xml = """
    <hierarchy rotation="0">
      <node index="0" text="测试歌手" resource-id="cn.damai:id/tv_title" package="cn.damai" bounds="[74,183][900,240]" />
      <node index="1" resource-id="cn.damai:id/project_detail_perform_flowlayout" package="cn.damai" bounds="[74,342][1142,742]">
        <node index="0" text="" class="android.view.ViewGroup" package="cn.damai" clickable="true" selected="true" enabled="true" bounds="[74,342][1142,542]" />
        <node index="1" text="" class="android.view.ViewGroup" package="cn.damai" clickable="true" selected="false" enabled="true" bounds="[74,542][1142,742]" />
      </node>
      <node index="2" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" package="cn.damai" bounds="[74,910][700,1310]">
        <node index="0" text="缺货登记" class="android.widget.FrameLayout" package="cn.damai" clickable="true" enabled="true" bounds="[74,910][645,1110]" />
        <node index="1" text="" class="android.widget.FrameLayout" package="cn.damai" clickable="true" enabled="true" bounds="[74,1110][645,1310]" />
      </node>
      <node index="3" text="确定" resource-id="cn.damai:id/btn_buy_view" package="cn.damai" clickable="true" enabled="true" bounds="[756,2402][1142,2556]" />
    </hierarchy>
    """
    cfg_pfb = TicketConfig(
        keyword="测试歌手",
        date_index=0,
        price="看台488元",
        price_index=0,
        price_indices=[0, 1],
        users=["Attendee1"],
        blind_turbo=True,
        preset_users=True,
        dry_run=True,
        humanize_tap=False,
        sound_alert=False,
        calibration_path="",
    )
    drv_pfb = FakeU2Driver([hidden_p0_soldout_xml, hidden_p0_soldout_xml, ORDER_CONFIRM_XML])
    res_pfb = DamaiU2Bot(cfg_pfb, driver=drv_pfb, sleep_fn=lambda _: None, debug_dump_path=None).run()
    assert res_pfb.status == RunStatus.DRY_RUN_DONE
    assert res_pfb.metrics.get("price_fallback_index") == 1
    assert (359, 1210) in drv_pfb.clicks
    assert (949, 2479) in drv_pfb.clicks

    # 4. 当前场次所有允许票档全缺货 -> 自动切至备选场次 index=1 后命中可用票档
    all_p_soldout_d0_xml = hidden_p0_soldout_xml.replace(
        '<node index="1" text="" class="android.widget.FrameLayout"',
        '<node index="1" text="缺货登记" class="android.widget.FrameLayout"',
    )
    d1_avail_xml = hidden_p0_soldout_xml.replace('index="0" text="" class="android.view.ViewGroup" package="cn.damai" clickable="true" selected="true"', 'index="0" text="" class="android.view.ViewGroup" package="cn.damai" clickable="true" selected="false"').replace(
        'index="1" text="" class="android.view.ViewGroup" package="cn.damai" clickable="true" selected="false"',
        'index="1" text="" class="android.view.ViewGroup" package="cn.damai" clickable="true" selected="true"',
    ).replace(
        '<node index="0" text="缺货登记" class="android.widget.FrameLayout"',
        '<node index="0" text="" class="android.widget.FrameLayout"',
    )
    cfg_dfb = TicketConfig(
        keyword="测试歌手",
        date_index=0,
        date_indices=[0, 1],
        price="看台488元",
        price_index=0,
        price_indices=[0, 1],
        users=["Attendee1"],
        blind_turbo=True,
        preset_users=True,
        dry_run=True,
        humanize_tap=False,
        sound_alert=False,
        calibration_path="",
    )
    drv_dfb = FakeU2Driver([all_p_soldout_d0_xml, all_p_soldout_d0_xml, d1_avail_xml, ORDER_CONFIRM_XML])
    res_dfb = DamaiU2Bot(cfg_dfb, driver=drv_dfb, sleep_fn=lambda _: None, debug_dump_path=None).run()
    assert res_dfb.status == RunStatus.DRY_RUN_DONE
    assert res_dfb.metrics.get("date_fallback_index") == 1
    assert (608, 642) in drv_dfb.clicks  # 切换备选场次1
    assert (359, 1010) in drv_dfb.clicks  # 命中场次1的票档0

    # 5. --fallback-any-price：指定 index=0 缺货且未传其他备选索引时，自动任选 index=1
    cfg_any = TicketConfig(
        keyword="测试歌手",
        date_index=0,
        price="看台488元",
        price_index=0,
        fallback_any_price=True,
        users=["Attendee1"],
        blind_turbo=True,
        preset_users=True,
        dry_run=True,
        humanize_tap=False,
        sound_alert=False,
        calibration_path="",
    )
    drv_any = FakeU2Driver([hidden_p0_soldout_xml, hidden_p0_soldout_xml, ORDER_CONFIRM_XML])
    res_any = DamaiU2Bot(cfg_any, driver=drv_any, sleep_fn=lambda _: None, debug_dump_path=None).run()
    assert res_any.status == RunStatus.DRY_RUN_DONE
    assert (359, 1210) in drv_any.clicks


def test_bot_l2080_bugfixes_golden_3s_soldout_retry_alt_date_refresh_and_back_verify(tmp_path: Path, capsys):
    """验证切场前不误判SOLD_OUT、缓存失效回落、0号冲突拦直冲、黄金3秒快刷、切场刷新与退页复核。"""
    import random
    from damai_appium.bot import RunResult
    from damai_appium.calibration import CalibrationProfile, save_calibration_profile

    # 1. date_index=1 + price_index=0：第0场 index=0 缺货时不误退，应先切第1场再购票
    d0_p0_soldout = """
    <hierarchy rotation="0">
      <node index="0" resource-id="cn.damai:id/project_detail_perform_flowlayout" package="cn.damai" bounds="[74,342][1142,742]">
        <node index="0" text="场次0" class="android.view.ViewGroup" package="cn.damai" clickable="true" selected="true" enabled="true" bounds="[74,342][1142,542]" />
        <node index="1" text="场次1" class="android.view.ViewGroup" package="cn.damai" clickable="true" selected="false" enabled="true" bounds="[74,542][1142,742]" />
      </node>
      <node index="1" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" package="cn.damai" bounds="[74,910][700,1110]">
        <node index="0" text="缺货登记" class="android.widget.FrameLayout" package="cn.damai" clickable="true" enabled="true" bounds="[74,910][645,1110]" />
      </node>
      <node index="2" text="确定" resource-id="cn.damai:id/btn_buy_view" package="cn.damai" clickable="true" enabled="true" bounds="[756,2402][1142,2556]" />
    </hierarchy>
    """
    d1_p0_ok = d0_p0_soldout.replace('text="场次0" class="android.view.ViewGroup" package="cn.damai" clickable="true" selected="true"', 'text="场次0" class="android.view.ViewGroup" package="cn.damai" clickable="true" selected="false"').replace(
        'text="场次1" class="android.view.ViewGroup" package="cn.damai" clickable="true" selected="false"',
        'text="场次1" class="android.view.ViewGroup" package="cn.damai" clickable="true" selected="true"',
    ).replace('text="缺货登记"', 'text=""')
    cfg_d1 = TicketConfig(
        date_index=1,
        price="看台488元",
        price_index=0,
        users=["Attendee1"],
        blind_turbo=True,
        preset_users=True,
        dry_run=True,
        humanize_tap=False,
        sound_alert=False,
        calibration_path="",
    )
    drv_d1 = FakeU2Driver([d0_p0_soldout, d0_p0_soldout, d1_p0_ok, ORDER_CONFIRM_XML])
    res_d1 = DamaiU2Bot(cfg_d1, driver=drv_d1, sleep_fn=lambda _: None, debug_dump_path=None).run()
    assert res_d1.status == RunStatus.DRY_RUN_DONE
    assert (608, 642) in drv_d1.clicks
    assert (359, 1010) in drv_d1.clicks

    # 2. 仅缓存 _resolved_price_index=0 缺货时清空缓存并按明文回落命中 index=1（不误判 SOLD_OUT）
    cal_file = tmp_path / "cal_cache.json"
    save_calibration_profile(
        CalibrationProfile(show_key="缓存艺人|深圳", city="深圳", date="2026-12-31", date_index=0, price="看台680元", price_index=0),
        path=cal_file,
    )
    cached_fallback_xml = """
    <hierarchy rotation="0">
      <node index="0" resource-id="cn.damai:id/project_detail_perform_flowlayout" package="cn.damai" bounds="[74,342][1142,542]">
        <node index="0" text="2026-12-31" class="android.view.ViewGroup" package="cn.damai" clickable="true" selected="true" enabled="true" bounds="[74,342][1142,542]" />
      </node>
      <node index="1" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" package="cn.damai" bounds="[74,910][700,1310]">
        <node index="0" text="看台480元 缺货登记" class="android.widget.FrameLayout" package="cn.damai" clickable="true" enabled="true" bounds="[74,910][645,1110]" />
        <node index="1" text="看台680元" class="android.widget.FrameLayout" package="cn.damai" clickable="true" enabled="true" bounds="[74,1110][645,1310]" />
      </node>
      <node index="2" text="确定" resource-id="cn.damai:id/btn_buy_view" package="cn.damai" clickable="true" enabled="true" bounds="[756,2402][1142,2556]" />
    </hierarchy>
    """
    cfg_cache = TicketConfig(
        keyword="缓存艺人",
        city="深圳",
        date="2026-12-31",
        price="看台680元",
        users=["Attendee1"],
        blind_turbo=True,
        preset_users=True,
        dry_run=True,
        humanize_tap=False,
        sound_alert=False,
        calibration_path=str(cal_file),
    )
    drv_cache = FakeU2Driver([cached_fallback_xml, cached_fallback_xml, ORDER_CONFIRM_XML])
    res_cache = DamaiU2Bot(cfg_cache, driver=drv_cache, sleep_fn=lambda _: None, debug_dump_path=None).run()
    assert res_cache.status == RunStatus.DRY_RUN_DONE
    assert (359, 1210) in drv_cache.clicks

    # 3. 攻略预填 index=1 已选中且用户显式指定 price_index=0 时，不跳过选票档直冲确定
    conflict_idx1_selected_xml = """
    <hierarchy rotation="0">
      <node index="0" resource-id="cn.damai:id/project_detail_perform_flowlayout" package="cn.damai" bounds="[74,342][1142,542]">
        <node index="0" text="2026-12-31" class="android.view.ViewGroup" package="cn.damai" clickable="true" selected="true" enabled="true" bounds="[74,342][1142,542]" />
      </node>
      <node index="1" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" package="cn.damai" bounds="[74,910][700,1310]">
        <node index="0" text="看台380元" class="android.widget.FrameLayout" package="cn.damai" clickable="true" selected="false" enabled="true" bounds="[74,910][645,1110]" />
        <node index="1" text="看台380元（视线不佳）" class="android.widget.FrameLayout" package="cn.damai" clickable="true" selected="true" enabled="true" bounds="[74,1110][645,1310]" />
      </node>
      <node index="2" text="380" resource-id="cn.damai:id/tv_price" package="cn.damai" bounds="[100,2438][200,2522]" />
      <node index="3" text="确定" resource-id="cn.damai:id/btn_buy_view" package="cn.damai" clickable="true" enabled="true" bounds="[756,2402][1142,2556]" />
    </hierarchy>
    """
    cfg_conflict = TicketConfig(
        city="深圳",
        date="2026-12-31",
        date_index=0,
        price="看台380元",
        price_index=0,
        users=["Attendee1"],
        blind_turbo=True,
        preset_users=True,
        dry_run=True,
        humanize_tap=False,
        sound_alert=False,
        calibration_path="",
    )
    drv_conflict = FakeU2Driver([conflict_idx1_selected_xml, conflict_idx1_selected_xml, ORDER_CONFIRM_XML])
    res_conflict = DamaiU2Bot(cfg_conflict, driver=drv_conflict, sleep_fn=lambda _: None, debug_dump_path=None).run()
    assert res_conflict.status == RunStatus.DRY_RUN_DONE
    assert (359, 1010) in drv_conflict.clicks

    # 4. watch_and_buy：3s 内 SOLD_OUT 压缩到 0.25~0.35s（最多 3 次），之后恢复 2.0s*抖动，且透出原因；首轮耗时25s后FAILED不误触0.2s
    now_clock = {"t": 100.0}
    sleeps: list[float] = []
    outcomes = iter(
        [
            RunResult(status=RunStatus.SOLD_OUT, message="index=0 缺货登记"),
            RunResult(status=RunStatus.SOLD_OUT, message="index=0 缺货登记"),
            RunResult(status=RunStatus.SOLD_OUT, message="index=0 缺货登记"),
            RunResult(status=RunStatus.SOLD_OUT, message="index=0 缺货登记"),
            RunResult(status=RunStatus.DRY_RUN_DONE, message="ok"),
        ]
    )
    bot_watch = DamaiU2Bot(
        TicketConfig(price="680", users=["Attendee1"], watch_mode=True, watch_interval_sec=2.0, sound_alert=False, calibration_path=""),
        driver=FakeU2Driver([DETAIL_PAGE_XML]),
        sleep_fn=lambda s: (sleeps.append(s), now_clock.__setitem__("t", now_clock["t"] + s + 0.15)),
        time_fn=lambda: now_clock["t"],
        rng=random.Random(42),
        debug_dump_path=None,
    )
    bot_watch._drop_trigger_ts = 100.0
    bot_watch.run_once = lambda: next(outcomes)  # type: ignore[method-assign]
    bot_watch._refresh_for_restock = lambda: None  # type: ignore[method-assign]
    assert bot_watch.watch_and_buy().status == RunStatus.DRY_RUN_DONE
    assert all(0.25 <= d <= 0.35 for d in sleeps[:3])
    assert sleeps[3] >= 1.5
    out_watch = capsys.readouterr().out
    assert "sold_out：index=0 缺货登记" in out_watch

    now2 = {"t": 200.0}
    sleeps2: list[float] = []
    bot_anchor = DamaiU2Bot(
        TicketConfig(price="680", users=["Attendee1"], start_time="2099-01-01 00:00:00", watch_mode=True, watch_interval_sec=2.0, sound_alert=False, calibration_path=""),
        driver=FakeU2Driver([DETAIL_PAGE_XML]),
        sleep_fn=lambda s: (sleeps2.append(s), now2.__setitem__("t", now2["t"] + s)),
        time_fn=lambda: now2["t"],
        rng=random.Random(1),
        debug_dump_path=None,
    )
    bot_anchor._drop_trigger_ts = 200.0
    res_iter = iter([RunResult(status=RunStatus.FAILED, message="久等失败"), RunResult(status=RunStatus.DRY_RUN_DONE, message="ok")])

    def _slow_round():
        now2["t"] += 25.0
        return next(res_iter)

    bot_anchor.run_once = _slow_round  # type: ignore[method-assign]
    bot_anchor._refresh_for_restock = lambda: None  # type: ignore[method-assign]
    bot_anchor.watch_and_buy()
    assert sleeps2 == [] or sleeps2[0] >= 1.5  # 距开抢已 25s (>10s)，绝不误触发 0.2s 快刷

    # 5. _refresh_for_restock 假返回检测：点 title_back_btn 后仍停留在 SKU 页，自动补发 press("back")
    class BackCheckDrv(FakeU2Driver):
        def __init__(self, pages):
            super().__init__(pages)
            self.backs = 0

        def press(self, key):
            if key == "back":
                self.backs += 1

    sku_with_back_btn = SKU_PAGE_XML.replace(
        '<node index="0"',
        '<node index="99" text="返回" resource-id="cn.damai:id/title_back_btn" clickable="true" enabled="true" bounds="[74,135][158,289]" />\n  <node index="0"',
        1,
    )
    drv_back = BackCheckDrv([sku_with_back_btn, DETAIL_PAGE_XML])
    bot_back = DamaiU2Bot(TicketConfig(price="680", users=["Attendee1"], humanize_tap=False, calibration_path=""), driver=drv_back, sleep_fn=lambda _: None, debug_dump_path=None)
    bot_back._last_xml = sku_with_back_btn
    bot_back._refresh_for_restock()
    assert (116, 212) in drv_back.clicks
    assert drv_back.backs == 1

    # 6. 开抢 1.5s 内首帧全缺货时触发原地切场刷新 (alt_date -> orig_date) 并成功命中票档
    now3 = {"t": 500.0}
    cfg_refresh = TicketConfig(
        date_index=0,
        price="看台488元",
        price_index=0,
        users=["Attendee1"],
        blind_turbo=True,
        preset_users=True,
        dry_run=True,
        humanize_tap=False,
        sound_alert=False,
        calibration_path="",
    )
    drv_alt_ref = FakeU2Driver([d0_p0_soldout, d0_p0_soldout, d1_p0_ok.replace('selected="true"', 'selected="false"'), ORDER_CONFIRM_XML])
    bot_alt_ref = DamaiU2Bot(cfg_refresh, driver=drv_alt_ref, sleep_fn=lambda _: None, time_fn=lambda: now3["t"], debug_dump_path=None)
    bot_alt_ref._drop_trigger_ts = 499.5
    res_alt_ref = bot_alt_ref.run()
    assert res_alt_ref.status == RunStatus.DRY_RUN_DONE
    assert res_alt_ref.metrics.get("sku_alt_date_refresh") is True
    assert (608, 642) in drv_alt_ref.clicks  # 先点场次1再点回场次0(608,442)
    assert (608, 442) in drv_alt_ref.clicks


def test_adaptive_lead_time_130ms_blind_retry_confirm_xy_guard_and_network_risk_probe(tmp_path: Path, monkeypatch, capsys):
    """验证 ready/countdown 自适应提前量、80ms 钟差提醒、130ms 无 dump 补击、脏 confirm_xy 拦截与网络风险检测。"""
    from damai_appium.activity_watcher import ActivityEvent
    from damai_appium.calibration import CalibrationProfile, load_calibration_store, run_calibrate
    from damai_appium.device import DeviceTimingProbe, probe_device_network_risks
    from damai_appium.matcher import UiNode

    # 1. ready 态提前量收敛至 [35, 55] 且 phone_drift=-100ms 触发 >80ms 提醒
    detail_ready_xml = """
    <hierarchy rotation="0">
      <node index="0" text="成都·测试巡回演唱会" resource-id="cn.damai:id/tv_title" package="cn.damai" bounds="[74,183][900,240]" />
      <node index="1" text="立即购买" resource-id="cn.damai:id/trade_project_detail_purchase_status_bar_container_fl"
            package="cn.damai" clickable="true" enabled="true" bounds="[368,2394][1181,2553]" />
    </hierarchy>
    """
    captured_lead: list[int] = []

    class StubClock:
        def sync(self, **_kw):
            return SimpleNamespace(source="大麦 MTOP", offset_ms=-200.0, min_rtt_ms=40.0)

        def wait_until(self, _dt, lead_time_ms=80, **_kw):
            captured_lead.append(lead_time_ms)

    cfg_ready = TicketConfig(
        price="680",
        users=["Attendee1"],
        start_time="2099-01-01 15:00:00",
        sound_alert=False,
        humanize_tap=False,
        calibration_path="",
    )
    bot_ready = DamaiU2Bot(
        cfg_ready,
        driver=FakeU2Driver([detail_ready_xml]),
        clock=StubClock(),  # type: ignore[arg-type]
        timing_probe_fn=lambda _s: DeviceTimingProbe(min_rtt_ms=30.0, oneway_ms=15.0, phone_offset_vs_local_ms=-300.0),
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    steps_ready: list[str] = []
    bot_ready._prelock_hot_buy_button(steps_ready)
    assert bot_ready._prelocked_buy_status == "ready"
    metrics_ready: dict[str, Any] = {}
    bot_ready.wait_until_start_time(steps=steps_ready, metrics=metrics_ready)
    assert captured_lead == [45]  # round(40/2 + 15 + 10) = 45
    assert metrics_ready["phone_clock_drift_ms"] == -100.0
    assert any(">80ms" in s for s in steps_ready)

    # 2. countdown 态：stage1(70ms) 无 started 时，不先抓树直接原地补击第2枪
    class CountdownWatcher:
        running = True

        def __init__(self):
            self.wait_timeouts: list[float] = []

        def now(self) -> float:
            return 1.0

        def has_seen(self, *_a, **_kw):
            return None

        def wait_for(self, _acts, kinds=(), timeout=0.0, since=None):
            self.wait_timeouts.append(timeout)
            if len(self.wait_timeouts) == 1:
                return None  # 第1枪70ms未见started，触发直接补击
            return ActivityEvent(mono_ts=1.2, package="cn.damai", activity="NcovSkuActivity", kind="displayed")

    countdown_detail_xml = detail_ready_xml.replace('text="立即购买"', 'text="即将开抢"')
    drv_cd = FakeU2Driver([SKU_PAGE_XML])
    cw = CountdownWatcher()
    bot_cd = DamaiU2Bot(
        TicketConfig(price="680", users=["Attendee1"], turbo_mode=True, humanize_tap=False, sound_alert=False, calibration_path=""),
        driver=drv_cd,
        activity_watcher=cw,
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    bot_cd._prelocked_buy_node = UiNode(
        text="即将开抢",
        content_desc="",
        resource_id="cn.damai:id/trade_project_detail_purchase_status_bar_container_fl",
        class_name="android.widget.FrameLayout",
        clickable=True,
        selected=False,
        checked=False,
        enabled=True,
        bounds=(368, 2394, 1181, 2553),
        index=0,
    )
    bot_cd._prelocked_buy_status = "countdown"
    bot_cd._just_triggered_schedule = True
    cd_metrics: dict[str, Any] = {}
    assert bot_cd._step_select_city_and_open_sku([], cd_metrics) is None
    assert cw.wait_timeouts[0] == 0.07
    assert drv_cd.clicks == [(774, 2473), (774, 2473)]
    assert cd_metrics.get("hot_buy_retry") is True

    # 3. calibration 写入校验 + bot 读取拦截 1216 屏脏 confirm_xy=(713, 2479)
    cal_out = tmp_path / "cal_guard.json"
    locked_btn_sku = """
    <hierarchy rotation="0">
      <node index="0" resource-id="cn.damai:id/project_detail_perform_flowlayout" bounds="[74,342][1142,542]">
        <node index="0" text="2026-12-31" class="android.view.ViewGroup" clickable="true" selected="true" enabled="true" bounds="[74,342][1142,542]" />
      </node>
      <node index="1" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" bounds="[74,910][700,1110]">
        <node index="0" text="看台488元" class="android.widget.FrameLayout" clickable="true" enabled="true" bounds="[74,910][645,1110]" />
      </node>
      <node index="2" text="" resource-id="cn.damai:id/btn_buy_view" clickable="true" enabled="true" bounds="[282,2402][1144,2556]" />
    </hierarchy>
    """
    assert run_calibrate(keyword="测试艺人", city="成都", date="2026-12-31", price="看台488元", calibration_path=cal_out, driver=FakeU2Driver([locked_btn_sku])) == 0
    assert load_calibration_store(cal_out)["测试艺人|成都"].confirm_xy is None

    bot_guard = DamaiU2Bot(TicketConfig(price="488", users=["Attendee1"], calibration_path=""), driver=FakeU2Driver([]), sleep_fn=lambda _: None, debug_dump_path=None)
    left_price_screen_xml = """
    <hierarchy rotation="0">
      <node index="0" text="" bounds="[0,0][1216,2640]" />
      <node index="1" text="488" resource-id="cn.damai:id/tv_price" bounds="[100,2438][200,2522]" />
    </hierarchy>
    """
    nodes_1216 = parse_hierarchy_xml(left_price_screen_xml)
    assert bot_guard._is_valid_cached_confirm_xy(nodes_1216, (713, 2479)) is False
    assert bot_guard._is_valid_cached_confirm_xy(nodes_1216, (949, 2479)) is True

    # 4. probe_device_network_risks 准确检出全局代理与活跃 tun0 VPN
    class FakeAdbDev:
        def shell(self, _cmd):
            return '127.0.0.1:8888\n---NET---\n1: lo: <LOOPBACK,UP> mtu 65536\n18: tun0: <POINTOPOINT,UP,LOWER_UP> mtu 1500\n'

    monkeypatch.setattr(
        device.adbutils,
        "AdbClient",
        lambda **_kw: SimpleNamespace(device=lambda serial=None: FakeAdbDev()),
    )
    risks = probe_device_network_risks("SERIAL123")
    assert len(risks) == 2
    assert "http_proxy" in risks[0] or "127.0.0.1:8888" in risks[0]
    assert "tun0" in risks[1]


def test_sku_title_tv_and_bottom_bar_occlusion_scroll_prevents_blind_miss():
    """验证 title_tv 识别、扣除底部确认栏安全区、以及顺延命中贴底档时先上滑再点安全坐标。"""
    from damai_appium.matcher import get_show_title, get_sku_bottom_safe_y, get_visible_tap_point

    occluded_sku_xml = """
    <hierarchy rotation="0">
      <node index="0" text="" bounds="[0,0][1216,2640]" />
      <node index="1" text="上海·测试巡回演唱会" resource-id="cn.damai:id/title_tv" package="cn.damai" bounds="[193,183][1142,240]" />
      <node index="2" resource-id="cn.damai:id/project_detail_perform_flowlayout" package="cn.damai" bounds="[74,342][1142,542]">
        <node index="0" text="2026-12-24" class="android.view.ViewGroup" package="cn.damai" clickable="true" selected="true" enabled="true" bounds="[74,342][1142,542]" />
      </node>
      <node index="3" resource-id="cn.damai:id/project_detail_perform_price_flowlayout" package="cn.damai" bounds="[74,2100][700,2560]">
        <node index="0" text="看台380元 缺货登记" class="android.widget.FrameLayout" package="cn.damai" clickable="true" enabled="true" bounds="[74,2100][645,2300]" />
        <node index="1" text="" class="android.widget.FrameLayout" package="cn.damai" clickable="true" enabled="true" bounds="[74,2341][645,2541]" />
      </node>
      <node index="4" text="" resource-id="cn.damai:id/btn_buy_bottom_div_line" package="cn.damai" bounds="[0,2372][1216,2374]" />
      <node index="5" text="确定" resource-id="cn.damai:id/btn_buy_view" package="cn.damai" clickable="true" enabled="true" bounds="[756,2402][1142,2556]" />
    </hierarchy>
    """
    nodes = parse_hierarchy_xml(occluded_sku_xml)
    assert get_show_title(nodes) == "上海·测试巡回演唱会"
    safe_y = get_sku_bottom_safe_y(nodes, (1216, 2640))
    assert safe_y == 2368
    price_nodes = get_container_clickable_items(nodes, DEFAULT_PRICE_CONTAINER_ID)
    assert get_visible_tap_point(price_nodes[1], (1216, 2640), max_y=safe_y) is None

    scrolled_sku_xml = occluded_sku_xml.replace(
        'bounds="[74,2100][645,2300]"', 'bounds="[74,1660][645,1860]"'
    ).replace('bounds="[74,2341][645,2541]"', 'bounds="[74,1900][645,2100]"')

    class ScrollPriceDrv(FakeU2Driver):
        def __init__(self, pages):
            super().__init__(pages)
            self.swipes: list[tuple[int, int, int, int]] = []

        def swipe(self, fx, fy, tx, ty, duration=0.1):
            self.swipes.append((fx, fy, tx, ty))

    drv = ScrollPriceDrv([occluded_sku_xml, occluded_sku_xml, scrolled_sku_xml, ORDER_CONFIRM_XML])
    cfg = TicketConfig(
        city="上海",
        date="2026-12-24",
        date_index=0,
        price="看台380元",
        price_indices=[0],
        fallback_any_price=True,
        users=["Attendee1"],
        blind_turbo=True,
        preset_users=True,
        dry_run=True,
        humanize_tap=False,
        sound_alert=False,
        calibration_path="",
    )
    res = DamaiU2Bot(cfg, driver=drv, sleep_fn=lambda _: None, debug_dump_path=None).run()
    assert res.status == RunStatus.DRY_RUN_DONE
    assert len(drv.swipes) >= 1
    assert (359, 2000) in drv.clicks
    assert (359, 2441) not in drv.clicks


def test_order_zero_dump_commit_with_cross_show_submit_xy_and_guards(tmp_path: Path):
    """验证跨演出安全复用 submit_xy、DmOrderActivity displayed 0-dump盲击，以及 dry_run/stay/risk 守卫。"""
    from damai_appium.activity_watcher import ActivityEvent
    from damai_appium.calibration import CalibrationProfile, find_latest_valid_submit_xy, save_calibration_profile

    cal_file = tmp_path / "cal_zero.json"
    save_calibration_profile(
        CalibrationProfile(show_key="旧低分辨|深圳", submit_xy=(810, 2170), updated_at="2026-12-09 10:00:00"),
        path=cal_file,
    )
    save_calibration_profile(
        CalibrationProfile(show_key="其他歌手|杭州", submit_xy=(914, 2480), updated_at="2026-12-04 13:26:39"),
        path=cal_file,
    )
    save_calibration_profile(
        CalibrationProfile(show_key="其他歌手|北京", submit_xy=(916, 2480), updated_at="2026-12-08 15:00:21"),
        path=cal_file,
    )
    save_calibration_profile(
        CalibrationProfile(
            show_key="新演出|成都",
            city="成都",
            date="2026-12-24",
            date_index=0,
            price="看台680元",
            price_index=0,
            submit_xy=None,
            updated_at="2026-12-09 16:00:00",
        ),
        path=cal_file,
    )

    from damai_appium.calibration import load_calibration_store

    store = load_calibration_store(cal_file)
    reused = find_latest_valid_submit_xy(store, viewport=(1216, 2640))
    assert reused == ((916, 2480), "其他歌手|北京")

    # 1. blind_turbo + preset_users 捕获 DmOrderActivity displayed 即 0-dump 盲击提交（在确认页抓树之前完成）
    class ZeroDumpWatcher:
        running = True

        def __init__(self, with_risk: bool = False):
            self.with_risk = with_risk

        def now(self) -> float:
            return 10.0

        def has_seen(self, markers, kinds=(), since=None):
            if self.with_risk and any("ContainerActivity" in m for m in markers):
                return ActivityEvent(
                    mono_ts=10.05,
                    kind="displayed",
                    package="cn.damai",
                    activity="ContainerActivity",
                    full_class="com.alibaba.wireless.security.open.middletier.fc.ui.ContainerActivity",
                )
            return None

        def latest_matching(self, markers, since=None):
            return None

        def wait_for(self, markers, kinds=(), timeout=0.0, since=None):
            if "DmOrderActivity" in markers:
                return ActivityEvent(mono_ts=10.1, kind="displayed", package="cn.damai", activity="DmOrderActivity")
            return None

    class EventOrderDriver(FakeU2Driver):
        def __init__(self, pages):
            super().__init__(pages)
            self.events: list[tuple[Any, ...]] = []

        def dump_hierarchy(self):
            xml = super().dump_hierarchy()
            tag = "payment" if ("付款" in xml or "支付" in xml) else "other"
            self.events.append(("dump", tag))
            return xml

        def click(self, x, y):
            super().click(x, y)
            self.events.append(("click", x, y))

    sku_1216_xml = (
        SKU_PAGE_XML.replace('<hierarchy rotation="0">', '<hierarchy rotation="0">\n  <node index="99" text="" package="cn.damai" bounds="[0,0][1216,2640]" />')
        .replace('text="2026-12-30 周三 19:30"', 'text="2026-12-24 周四 19:30"')
    )
    drv_ok = EventOrderDriver([sku_1216_xml, sku_1216_xml, sku_1216_xml, PAYMENT_XML])
    cfg_ok = TicketConfig(
        keyword="新演出",
        city="成都",
        date="2026-12-24",
        date_index=0,
        price="看台680元",
        price_index=0,
        users=["Attendee1"],
        blind_turbo=True,
        preset_users=True,
        dry_run=False,
        humanize_tap=False,
        sound_alert=False,
        calibration_path=str(cal_file),
    )
    res_ok = DamaiU2Bot(
        cfg_ok,
        driver=drv_ok,
        activity_watcher=ZeroDumpWatcher(with_risk=False),
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    ).run()
    assert res_ok.status == RunStatus.REACHED_PAYMENT
    assert res_ok.metrics.get("order_zero_dump_commit") is True
    assert res_ok.metrics.get("order_zero_dump_source") == "reused:其他歌手|北京"
    assert drv_ok.events.index(("click", 916, 2480)) < drv_ok.events.index(("dump", "payment"))

    # 2. dry_run / stay_on_confirm / active risk 守卫：均禁止触发 0-dump 盲击
    checked_confirm_xml = ORDER_CONFIRM_XML.replace('checked="false"', 'checked="true"')
    for mode_kw, watcher_inst, guard_pages in [
        ({"dry_run": True}, ZeroDumpWatcher(with_risk=False), [ORDER_CONFIRM_XML, PAYMENT_XML]),
        (
            {"dry_run": False, "stay_on_confirm": True, "watch_mode": True, "max_retries": 1},
            ZeroDumpWatcher(with_risk=False),
            [ORDER_CONFIRM_XML, checked_confirm_xml, PAYMENT_XML],
        ),
    ]:
        drv_guard = EventOrderDriver(guard_pages)
        cfg_g = TicketConfig(
            keyword="新演出",
            city="成都",
            date="2026-12-24",
            price="看台680元",
            users=["Attendee1"],
            blind_turbo=True,
            preset_users=True,
            humanize_tap=False,
            sound_alert=False,
            calibration_path=str(cal_file),
            **mode_kw,
        )
        bot_g = DamaiU2Bot(
            cfg_g,
            driver=drv_guard,
            activity_watcher=watcher_inst,
            sleep_fn=lambda _: None,
            debug_dump_path=None,
        )
        bot_g._sku_confirm_sent_mono = 9.0
        bot_g._last_viewport = (1216, 2640)
        g_metrics: dict[str, Any] = {}
        if mode_kw.get("dry_run"):
            res_g = bot_g._step_select_users_and_commit([], g_metrics)
            assert res_g.status == RunStatus.DRY_RUN_DONE
        else:
            res_g = bot_g._step_select_users_and_commit([], g_metrics)
            assert res_g.status == RunStatus.REACHED_PAYMENT
        assert g_metrics.get("order_zero_dump_commit") is not True
        if mode_kw.get("dry_run"):
            assert (916, 2480) not in drv_guard.clicks
        elif mode_kw.get("stay_on_confirm"):
            # stay_on_confirm 首帧必须先抓过树核验才点提交，不走 zero_dump
            assert drv_guard.events[0][0] == "dump"

    # 3. 活跃霸下风险事件时禁触发 0-dump 盲击，且滑块恢复后原地刷新 nodes 无需重复抓确认页
    risk_watcher = ZeroDumpWatcher(with_risk=True)
    bot_risk = DamaiU2Bot(
        cfg_ok,
        driver=FakeU2Driver([CAPTCHA_XML, ORDER_CONFIRM_XML, PAYMENT_XML]),
        activity_watcher=risk_watcher,
        pause_handler=lambda _: setattr(risk_watcher, "with_risk", False),
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    bot_risk._run_exec_mono = 9.0
    bot_risk._sku_confirm_sent_mono = 9.0
    bot_risk._last_viewport = (1216, 2640)
    risk_metrics: dict[str, Any] = {}
    res_risk = bot_risk._step_select_users_and_commit([], risk_metrics)
    assert res_risk.status == RunStatus.REACHED_PAYMENT
    assert risk_metrics.get("order_zero_dump_commit") is not True


def test_guard_manual_intervention_refreshes_caller_nodes_in_place():
    """验证滑块验证恢复后，_guard_manual_intervention 会原地刷新调用方的 nodes 列表。"""
    from damai_appium.matcher import parse_hierarchy_xml

    bot = DamaiU2Bot(
        TicketConfig(keyword="测试演唱会", price="680元", users=["Attendee1"]),
        driver=FakeU2Driver([ORDER_CONFIRM_XML]),
        pause_handler=lambda _: None,
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    caller_nodes = parse_hierarchy_xml(CAPTCHA_XML)
    ref_nodes = caller_nodes
    steps: list[str] = []
    state = bot._guard_manual_intervention(caller_nodes, steps)
    assert state == PageState.ORDER_CONFIRM_PAGE
    assert caller_nodes is ref_nodes
    assert any("提交订单" in n.combined_text for n in caller_nodes)


def test_probe_device_ui_risks_detects_screen_lock_multiwindow_focus_and_a11y(monkeypatch):
    """验证 probe_device_ui_risks 在熄屏/锁屏/小窗/多窗口/焦点偏离/GKD 下准确预警且干净全屏无误报。"""
    import damai_appium.device as device
    from damai_appium.device import probe_device_ui_risks

    # 1. 熄屏 + 悬浮小窗 + 多可见 App + GKD 无障碍
    class RiskShellDev:
        def shell(self, _cmd):
            return (
                "screenState=SCREEN_STATE_OFF\n"
                "KeyguardServiceDelegate\n"
                "  showing=true\n"
                "---UITASKS---\n"
                "* Task{e01 #1 type=home I=com.android.launcher/.Launcher visible=true mode=fullscreen}\n"
                "* Task{e02 #2 type=standard A=10580:cn.damai U=0 visible=true mode=fullscreen}\n"
                "* Task{e03 #3 type=standard A=10464:com.aliyun.tongyi U=0 visible=true mode=freeform}\n"
                "---UIFOCUS---\n"
                "mCurrentFocus=Window{abc u0 com.tencent.mm/com.tencent.mm.ui.LauncherUI}\n"
                "---UIA11Y---\n"
                "li.songe.gkd/li.songe.gkd.service.GkdAccessibilityService"
            )

    monkeypatch.setattr(
        device.adbutils,
        "AdbClient",
        lambda **_kw: SimpleNamespace(device=lambda serial=None: RiskShellDev()),
    )
    risks = probe_device_ui_risks("SERIAL123", "cn.damai")
    joined = "\n".join(risks)
    assert "熄屏" in joined
    assert "悬浮小窗" in joined
    assert "GKD" in joined

    # 2. 亮屏未锁屏但当前焦点不在大麦 + 双全屏可见应用共存
    class FocusAndDualShellDev:
        def shell(self, _cmd):
            return (
                "screenState=SCREEN_STATE_ON\n"
                "KeyguardServiceDelegate\n"
                "  showing=false\n"
                "---UITASKS---\n"
                "* Task{e01 #1 type=standard A=10580:cn.damai U=0 visible=true mode=fullscreen}\n"
                "* Task{e02 #2 type=standard A=10459:com.tencent.mm U=0 visible=true mode=fullscreen}\n"
                "---UIFOCUS---\n"
                "mCurrentFocus=Window{def u0 com.tencent.mm/com.tencent.mm.ui.LauncherUI}\n"
                "---UIA11Y---\n"
                "null"
            )

    monkeypatch.setattr(
        device.adbutils,
        "AdbClient",
        lambda **_kw: SimpleNamespace(device=lambda serial=None: FocusAndDualShellDev()),
    )
    risks2 = probe_device_ui_risks("SERIAL123", "cn.damai")
    joined2 = "\n".join(risks2)
    assert "多个可见应用" in joined2
    assert "com.tencent.mm" in joined2

    # 3. 干净全屏独占大麦（含 Keyguard 无关节点与嵌套子任务）应返回空列表
    class CleanShellDev:
        def shell(self, _cmd):
            return (
                "screenState=SCREEN_STATE_ON\n"
                "KeyguardServiceDelegate\n"
                "  showing=false\n"
                "OtherPanelController:\n"
                "  showing=true\n"
                "---UITASKS---\n"
                "* Task{e00 #1 type=home I=com.android.launcher/.Launcher visible=false mode=fullscreen}\n"
                "* Task{e02 #2 type=standard A=10580:cn.damai U=0 visible=true mode=fullscreen}\n"
                "* Task{e02b #3 type=standard A=10580:cn.damai U=0 visible=true mode=fullscreen}\n"
                "* Task{e03 #4 type=standard A=10459:com.tencent.mm U=0 visible=false mode=fullscreen}\n"
                "---UIFOCUS---\n"
                "mCurrentFocus=Window{123 u0 cn.damai/.trade.newtradeorder.ui.projectdetail.ui.activity.ProjectDetailActivity}\n"
                "---UIA11Y---\n"
                "null"
            )

    monkeypatch.setattr(
        device.adbutils,
        "AdbClient",
        lambda **_kw: SimpleNamespace(device=lambda serial=None: CleanShellDev()),
    )
    assert probe_device_ui_risks("SERIAL123", "cn.damai") == []


def test_prewarm_keeps_screen_awake_and_env_check_reports_ui_risks_and_drift(monkeypatch, tmp_path: Path, capsys):
    """验证倒计时预热亮屏保活（优先 keyevent(224)，回退 screen_on）与 damai-check UI/时钟差提示。"""
    import damai_appium.inspector as inspector
    from damai_appium.device import DeviceInfo, DeviceTimingProbe

    # 1. _prewarm_before_drop 优先使用持久 Shell keyevent(224)，无 tapper 时回退 driver.screen_on()
    keyevents: list[int] = []
    screen_ons: list[bool] = []

    class DrvWithTapper(FakeU2Driver):
        def __init__(self):
            super().__init__([DETAIL_PAGE_XML])
            self._damai_fast_tapper = SimpleNamespace(keyevent=lambda code: keyevents.append(code) or True, keepalive=lambda: None)

    bot1 = DamaiU2Bot(
        TicketConfig(keyword="测试", price="680元", users=["Attendee1"]),
        driver=DrvWithTapper(),
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    bot1._prewarm_before_drop(None, [])
    assert keyevents == [224]

    class DrvWithScreenOn(FakeU2Driver):
        def __init__(self):
            super().__init__([DETAIL_PAGE_XML])

        def screen_on(self):
            screen_ons.append(True)

    bot2 = DamaiU2Bot(
        TicketConfig(keyword="测试", price="680元", users=["Attendee1"]),
        driver=DrvWithScreenOn(),
        sleep_fn=lambda _: None,
        debug_dump_path=None,
    )
    bot2._prewarm_before_drop(None, [])
    assert screen_ons == [True]

    # 2. run_env_check 输出 UI 稳定性提醒与手机时钟差 >80ms 警告
    cfg_file = tmp_path / "cfg.jsonc"
    cfg_file.write_text('{"keyword":"测试演出","price":"380元","users":["Attendee1"]}', encoding="utf-8")

    monkeypatch.setattr(inspector, "resolve_adb_path", lambda: "adb.exe")
    monkeypatch.setattr(inspector, "list_devices", lambda: [DeviceInfo(serial="SER001", state="device", model="Test", android_version="17")])
    monkeypatch.setattr(inspector, "is_package_installed", lambda _s, _p="cn.damai": True)
    monkeypatch.setattr(inspector, "probe_device_network_risks", lambda _s: [])
    monkeypatch.setattr(inspector, "probe_device_ui_risks", lambda _s, _p="cn.damai": ["检测到手机存在悬浮小窗"])
    monkeypatch.setattr(
        inspector,
        "ServerClock",
        lambda: SimpleNamespace(sync=lambda **_kw: SimpleNamespace(source="mtop", offset_ms=-100.0, min_rtt_ms=30.0, recommended_lead_ms=110)),
    )
    monkeypatch.setattr(
        inspector,
        "probe_device_timing",
        lambda _s: DeviceTimingProbe(min_rtt_ms=10.0, oneway_ms=5.0, phone_offset_vs_local_ms=50.0),
    )

    rc = inspector.run_env_check(config_path=cfg_file)
    out = capsys.readouterr().out
    assert rc == 0
    assert "UI 稳定性提醒：检测到手机存在悬浮小窗" in out
    assert "手机与大麦服务器时钟差：+150.0ms" in out
    assert ">80ms" in out




