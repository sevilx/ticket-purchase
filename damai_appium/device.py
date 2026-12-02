# -*- coding: UTF-8 -*-
"""
Android 真机 ADB 探测与 uiautomator2 连接封装模块。

支持自动发现系统 PATH 或 adbutils 内置的 adb.exe，无需用户额外配置 Appium Server。
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from typing import Any

import adbutils
import uiautomator2 as u2

from damai_appium.matcher import fast_dump_hierarchy


@dataclass(frozen=True)
class DeviceInfo:
    """已连接 Android 设备摘要信息。"""

    serial: str
    state: str
    model: str = ""
    android_version: str = ""


class AdbFastTapper:
    """
    基于持久 ADB Shell 流的 0.1ms 级异步非阻塞触控器：
    - 彻底绕开 uiautomator2 HTTP JSON-RPC 在页面渲染期间 90~700ms 的同步锁阻塞；
    - 支持单点异步注入 `input tap x y &` 与单条后台子 shell 原子顺序双连击 `(input tap x1 y1; input tap x2 y2) &`；
    - 仅在首次真正触发点击时懒建连，不破坏任何纯 Mock 单测环境。
    """

    def __init__(
        self,
        serial: str,
        *,
        client_factory: Any | None = None,
        tap_cmd: str = "input tap",
    ) -> None:
        self.serial = serial
        self._client_factory = client_factory
        self.tap_cmd = tap_cmd
        self._conn: Any | None = None

    def _get_device(self) -> Any:
        client = (
            self._client_factory()
            if self._client_factory is not None
            else adbutils.AdbClient(host="127.0.0.1", port=5037)
        )
        return client.device(serial=self.serial)

    def _ensure_conn(self) -> Any:
        if self._conn is not None:
            return self._conn
        dev = self._get_device()
        self._conn = dev.shell("sh", stream=True)
        return self._conn

    def probe_and_warmup(self) -> str:
        """
        探测设备是否支持免 JVM 的 `cmd input` 并预先建立持久 ADB Shell 流：
        - 支持时切换 `tap_cmd = "cmd input tap"`（真机实测约 25ms，较传统 input 快 ~35%）；
        - 不支持或探测异常时自动保留 `input tap` 兼容旧版 Android；
        - 同时提前打开持久 `sh` 流消除首击建连延迟。
        """
        try:
            dev = self._get_device()
            out = str(dev.shell("cmd input keyevent 0") or "").strip().lower()
            err_markers = ("unknown", "not found", "error", "exception", "inaccessible")
            if not any(m in out for m in err_markers):
                self.tap_cmd = "cmd input tap"
            else:
                self.tap_cmd = "input tap"
        except Exception:
            self.tap_cmd = "input tap"

        try:
            self._ensure_conn()
        except Exception:
            pass
        return self.tap_cmd

    def _send_raw(self, cmd: str) -> bool:
        for attempt in range(2):
            try:
                conn = self._ensure_conn()
                conn.send(cmd.encode("ascii"))
                return True
            except Exception:
                self.close()
                if attempt == 1:
                    return False
        return False

    def tap(self, x: int, y: int) -> bool:
        """非阻塞异步下发单次点击（约 0.1ms 返回），失败返回 False 以便上层平滑降级。"""
        return self._send_raw(f"{self.tap_cmd} {int(x)} {int(y)} &\n")

    def keyevent(self, keycode: int) -> bool:
        """非阻塞异步下发系统按键事件（如 187=最近任务、4=返回），自动复用免 JVM 前缀。"""
        key_prefix = "cmd input keyevent" if self.tap_cmd.startswith("cmd input") else "input keyevent"
        return self._send_raw(f"{key_prefix} {int(keycode)} &\n")

    def keepalive(self) -> bool:
        """向持久 ADB Shell 流发送空指令保活，断流时自动重连。"""
        return self._send_raw(":\n")

    def tap_sequence(self, points: list[tuple[int, int]], gap_sec: float = 0.0) -> bool:
        """将多个点击封装进同一个后台顺序子 shell，严格按序执行且绝不阻塞抓树。"""
        if not points:
            return False
        if len(points) == 1:
            return self.tap(points[0][0], points[0][1])
        parts: list[str] = []
        for idx, (x, y) in enumerate(points):
            if idx > 0 and gap_sec > 0:
                parts.append(f"sleep {gap_sec:.3f}")
            parts.append(f"{self.tap_cmd} {int(x)} {int(y)}")
        cmd = "(" + "; ".join(parts) + ") &\n"
        return self._send_raw(cmd)

    def close(self) -> None:
        """静默关闭持久 ADB Shell 流句柄。"""
        conn = self._conn
        self._conn = None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def resolve_adb_path() -> str | None:
    """
    定位可用的 adb 可执行文件路径：
    1. 优先查找系统 PATH 中的 adb；
    2. 回退使用 adbutils 自带内置的 adb。
    """
    sys_adb = shutil.which("adb")
    if sys_adb:
        return sys_adb
    try:
        bundled = adbutils.adb_path()
        return str(bundled) if bundled else None
    except Exception:
        return None


def list_devices(include_props: bool = True) -> list[DeviceInfo]:
    """列出当前通过 USB 或无线调试连接的所有 Android 设备及状态（include_props=False 可省 ~350ms）。"""
    client = adbutils.AdbClient(host="127.0.0.1", port=5037)
    devices: list[DeviceInfo] = []
    for item in client.list():
        model = ""
        android_ver = ""
        if include_props and item.state == "device":
            try:
                dev = client.device(serial=item.serial)
                model = dev.prop.model or ""
                android_ver = dev.prop.get("ro.build.version.release") or ""
            except Exception:
                pass
        devices.append(
            DeviceInfo(
                serial=item.serial,
                state=item.state,
                model=model,
                android_version=android_ver,
            )
        )
    return devices


def is_package_installed(serial: str, package_name: str = "cn.damai") -> bool:
    """检查指定设备上是否已安装目标 App（默认 cn.damai）。"""
    client = adbutils.AdbClient(host="127.0.0.1", port=5037)
    dev = client.device(serial=serial)
    output = dev.shell(f"pm list packages {package_name}")
    return f"package:{package_name}" in output


def pick_device_serial(preferred_serial: str | None = None) -> str:
    """
    选择并返回可用的在线设备序列号；若未连接或未授权则抛出带中文排查指引的 RuntimeError。
    """
    try:
        devices = list_devices(include_props=False)
    except TypeError:
        devices = list_devices()
    if not devices:
        raise RuntimeError(
            "未检测到任何 Android 设备。\n"
            "请按以下顺序检查：\n"
            "1. 用数据线将手机连接电脑，并确认数据线支持传输文件（非仅充电线）；\n"
            "2. 在手机「设置 -> 开发者选项」中开启「USB 调试」；\n"
            "3. 连接后在手机弹窗中点击「一律允许使用此计算机进行调试」；\n"
            "4. 随后运行 `uv run damai-check` 确认设备状态。"
        )

    if preferred_serial:
        for d in devices:
            if d.serial == preferred_serial:
                if d.state != "device":
                    raise RuntimeError(
                        f"设备 {preferred_serial} 当前状态为 '{d.state}'（未就绪/未授权），"
                        "请在手机端确认 USB 调试授权弹窗后重试。"
                    )
                return d.serial
        available = ", ".join(f"{d.serial}({d.state})" for d in devices)
        raise RuntimeError(f"未找到指定设备 {preferred_serial}，当前已连接：{available}")

    online = [d for d in devices if d.state == "device"]
    if not online:
        states = ", ".join(f"{d.serial}({d.state})" for d in devices)
        raise RuntimeError(
            f"检测到设备但均未授权在线：{states}。\n"
            "请在手机屏幕上点击「允许 USB 调试」后重新运行。"
        )

    if len(online) > 1:
        # 优先选择唯一 USB 有线直连设备（排除无线 mDNS 或 IP:port 调试节点），免去每次手动指定 --serial
        usb_online = [
            d for d in online
            if "._adb-tls-connect." not in d.serial and ":" not in d.serial
        ]
        if len(usb_online) == 1:
            print(f"🔌 检测到有线与无线调试共存，自动优先使用 USB 设备：{usb_online[0].serial}", flush=True)
            return usb_online[0].serial

        names = ", ".join(f"{d.serial}({d.model or '未知机型'})" for d in online)
        raise RuntimeError(
            f"检测到多台在线设备：{names}。\n"
            "请在 damai_appium/config.jsonc 中设置 device_serial，或传入 --serial 参数指定目标手机。"
        )

    return online[0].serial


def connect_u2(serial: str | None = None) -> Any:
    """
    连接指定或唯一的 Android 真机并优化 uiautomator2 响应速度。
    捕获常见的 UiAutomationService 冲突错误，给出中文排查指引。
    """
    target_serial = pick_device_serial(serial)
    transient_markers = ("Remote end closed", "RemoteDisconnected", "ConnectionReset", "Connection aborted")
    for attempt in range(2):
        try:
            driver = u2.connect(target_serial)
            # Android 17 真机下调用 driver.info 会触发 ApplicationSharedMemory not initialized，
            # 因此严禁使用 driver.info，改用极速抓树探测并缓存供 ensure_damai_foreground 直接复用（省 ~140ms）
            probe_xml = fast_dump_hierarchy(driver)
            try:
                setattr(driver, "_damai_probe_xml", probe_xml)
            except Exception:
                pass
            break
        except Exception as exc:
            err_text = str(exc)
            if "already registered" in err_text or "UiAutomation" in err_text:
                raise RuntimeError(
                    "手机端 UiAutomation 无障碍通道当前已被其他服务占用，无法启动 uiautomator2。\n"
                    "常见占用源（Android 系统同一时刻仅允许 1 个 UiAutomation 连接）：\n"
                    "1. 手机上开启了 GKD (li.songe.gkd) 的 ADB/Shizuku 特权模式或其他跳广告/连点器工具；\n"
                    "2. 上一次未退出的 Appium / AutoJS / 自动化测试服务。\n"
                    "解决办法：在手机上暂时关闭 GKD 特权服务（或改用普通无障碍模式/暂时停用），"
                    "然后重新运行 `uv run damai-inspect` 验证。"
                ) from exc
            if attempt == 0 and any(m in err_text for m in transient_markers):
                continue
            raise

    # 缩短元素等待与空闲超时，并将 UiAutomator 动作确认延时清零（消除 500ms 同步阻塞）
    try:
        driver.implicitly_wait(0.5)
        driver.settings["wait_timeout"] = 2.0
    except Exception:
        pass
    try:
        jsonrpc = getattr(driver, "jsonrpc", None)
        if jsonrpc is not None and hasattr(jsonrpc, "getConfigurator") and hasattr(jsonrpc, "setConfigurator"):
            u2_cfg = dict(jsonrpc.getConfigurator() or {})
            u2_cfg["waitForIdleTimeout"] = 0
            u2_cfg["waitForSelectorTimeout"] = 0
            u2_cfg["actionAcknowledgmentTimeout"] = 0
            jsonrpc.setConfigurator(u2_cfg)
    except Exception:
        pass
    try:
        if hasattr(driver, "jsonrpc"):
            tapper = AdbFastTapper(target_serial)
            tapper.probe_and_warmup()
            setattr(driver, "_damai_fast_tapper", tapper)
    except Exception:
        pass
    return driver


def ensure_damai_foreground(driver: Any, package_name: str = "cn.damai") -> str:
    """
    确保大麦 App 位于前台运行，并在已处于前台时直接复用返回其首帧 XML 以消除重复抓树。
    Android 17 下 app_current() 可能返回残留后台包名，因此优先检查缓存探活 XML 或当前界面层级 XML；
    绝不使用 stop=True 强杀或重置 App，保护用户当前已打开的演出页面与登录态。
    """
    probe_xml = getattr(driver, "_damai_probe_xml", "")
    if probe_xml:
        try:
            setattr(driver, "_damai_probe_xml", "")
        except Exception:
            pass
        if f'package="{package_name}"' in probe_xml:
            return probe_xml

    try:
        xml_str = fast_dump_hierarchy(driver)
        if f'package="{package_name}"' in xml_str:
            return xml_str
    except Exception:
        pass

    try:
        current = driver.app_current() or {}
        if current.get("package") == package_name:
            return ""
    except Exception:
        pass

    driver.app_start(package_name, stop=False)
    return ""
