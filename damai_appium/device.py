# -*- coding: UTF-8 -*-
"""
Android 真机 ADB 探测与 uiautomator2 连接封装模块。

支持自动发现系统 PATH 或 adbutils 内置的 adb.exe，无需用户额外配置 Appium Server。
"""

from __future__ import annotations

import re
import shutil
import time
from dataclasses import dataclass
from typing import Any, Callable

import adbutils
import uiautomator2 as u2

from damai_appium.matcher import fast_dump_hierarchy

_ORIG_SHUTIL_WHICH = shutil.which
_ORIG_ADBUTILS_ADB_PATH = adbutils.adb_path
_ADB_PATH_CACHE: str | None = None


def clear_adb_path_cache() -> None:
    """清空进程级 adb 路径缓存（仅用于测试或显式刷新环境）。"""
    global _ADB_PATH_CACHE
    _ADB_PATH_CACHE = None


@dataclass(frozen=True)
class DeviceInfo:
    """已连接 Android 设备摘要信息。"""

    serial: str
    state: str
    model: str = ""
    android_version: str = ""


@dataclass(frozen=True)
class DeviceTimingProbe:
    """真机 ADB 通道延迟与手机端时钟偏差探测结果。"""

    min_rtt_ms: float
    oneway_ms: float
    phone_offset_vs_local_ms: float | None = None


def _parse_epoch_seconds(raw: str) -> float | None:
    """从设备 shell 输出中提取 Unix epoch 秒级浮点时间戳。"""
    for line in (raw or "").splitlines():
        token = line.strip()
        if not token:
            continue
        try:
            val = float(token)
            if val > 1_000_000_000:
                return val
        except ValueError:
            continue
    return None


def probe_device_timing(
    serial: str,
    *,
    samples: int = 3,
    client_factory: Any | None = None,
    time_fn: Callable[[], float] = time.time,
    mono_fn: Callable[[], float] = time.perf_counter,
) -> DeviceTimingProbe | None:
    """
    测量 PC 到 Android 真机的 ADB 通道最小往返延迟，并读取手机 `$EPOCHREALTIME` 与本机时间差。
    用于微调未显式指定的开抢提前量，以及在手机时钟与大麦服务器偏差较大时提前预警。
    """
    try:
        client = (
            client_factory()
            if client_factory is not None
            else adbutils.AdbClient(host="127.0.0.1", port=5037)
        )
        dev = client.device(serial=serial)
    except Exception:
        return None

    best_rtt_ms: float | None = None
    best_offset_ms: float | None = None
    cmd = "echo $EPOCHREALTIME"

    for attempt in range(max(1, samples)):
        try:
            wall_before = time_fn()
            mono_before = mono_fn()
            out = str(dev.shell(cmd) or "")
            mono_after = mono_fn()
            wall_after = time_fn()

            phone_sec = _parse_epoch_seconds(out)
            if phone_sec is None and attempt == 0:
                cmd = "date +%s.%N"
                wall_before = time_fn()
                mono_before = mono_fn()
                out = str(dev.shell(cmd) or "")
                mono_after = mono_fn()
                wall_after = time_fn()
                phone_sec = _parse_epoch_seconds(out)

            rtt_ms = max(0.0, (mono_after - mono_before) * 1000.0)
            local_mid_ms = ((wall_before + wall_after) / 2.0) * 1000.0
            offset_ms = (phone_sec * 1000.0 - local_mid_ms) if phone_sec is not None else None

            if best_rtt_ms is None or rtt_ms < best_rtt_ms:
                best_rtt_ms = rtt_ms
                best_offset_ms = round(offset_ms, 1) if offset_ms is not None else None
        except Exception:
            continue

    if best_rtt_ms is None:
        return None
    oneway_ms = round(min(best_rtt_ms / 2.0, 30.0), 1)
    return DeviceTimingProbe(
        min_rtt_ms=round(best_rtt_ms, 1),
        oneway_ms=oneway_ms,
        phone_offset_vs_local_ms=best_offset_ms,
    )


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

    def bring_to_front(self, package_name: str) -> bool:
        """非阻塞异步将目标 App 已有任务栈拉回前台触发 onResume()，绝不发送 BACK 键以免误关选票页。"""
        pkg = package_name.strip()
        if not pkg:
            return False
        cmd = (
            f"(cmd activity start-activity -a android.intent.action.MAIN "
            f"-c android.intent.category.LAUNCHER -f 0x10200000 --activity-no-animation {pkg} "
            f"|| monkey -p {pkg} -c android.intent.category.LAUNCHER 1) >/dev/null 2>&1 &\n"
        )
        return self._send_raw(cmd)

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
    定位可用的 adb 可执行文件路径（默认带进程级缓存，避免每次扫描 PATH 耗时 ~90ms）：
    1. 优先查找系统 PATH 中的 adb；
    2. 回退使用 adbutils 自带内置的 adb。
    """
    global _ADB_PATH_CACHE
    can_cache = shutil.which is _ORIG_SHUTIL_WHICH and adbutils.adb_path is _ORIG_ADBUTILS_ADB_PATH
    if can_cache and _ADB_PATH_CACHE:
        return _ADB_PATH_CACHE

    sys_adb = shutil.which("adb")
    if sys_adb:
        if can_cache:
            _ADB_PATH_CACHE = sys_adb
        return sys_adb
    try:
        bundled = adbutils.adb_path()
        res = str(bundled) if bundled else None
        if res and can_cache:
            _ADB_PATH_CACHE = res
        return res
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
    try:
        setattr(driver, "_damai_device_serial", target_serial)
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


def probe_device_network_risks(serial: str | None) -> list[str]:
    """
    检测手机系统全局代理与 VPN 隧道（tun/ppp/wg）状态。

    大麦 9.0.39 的 NetworkStatusMonitor 会监听代理与 VPN 变更，触发 XQUIC(HTTP/3 0-RTT)
    与 TNet 传输策略快速降级并累计风控环境变化计数，因此赛前检测到时应给出明确提示。
    """
    if not serial:
        return []
    risks: list[str] = []
    try:
        client = adbutils.AdbClient(host="127.0.0.1", port=5037)
        dev = client.device(serial=serial)
        out = dev.shell('settings get global http_proxy; echo "---NET---"; ip link show 2>/dev/null')
        if "---NET---" in out:
            proxy_part, net_part = out.split("---NET---", 1)
        else:
            proxy_part, net_part = out, ""
        proxy_val = proxy_part.strip()
        if proxy_val and proxy_val.lower() not in ("null", ":0", "none", "0"):
            risks.append(
                f"检测到手机已设置系统全局代理 ({proxy_val})，可能触发大麦 NetworkStatusMonitor 降级并关闭 HTTP/3 (XQUIC) 加速，建议开抢前关闭抓包/代理。"
            )
        vpn_ifaces: list[str] = []
        for line in net_part.splitlines():
            m = re.match(r"^\d+:\s+([a-zA-Z0-9_.-]+)[@:]", line.strip())
            if not m:
                continue
            iface = m.group(1)
            if re.match(r"^(?:tun|ppp|wg)\d+$", iface) and ("UP" in line or "UNKNOWN" in line):
                vpn_ifaces.append(iface)
        if vpn_ifaces:
            risks.append(
                f"检测到手机活跃 VPN/代理隧道网卡 ({', '.join(vpn_ifaces)})，易导致大麦 XQUIC 降级或延迟抖动并增加风控状态切换计数，建议赛前断开 VPN。"
            )
    except Exception:
        return []
    return risks


def probe_device_ui_risks(serial: str | None, package_name: str = "cn.damai") -> list[str]:
    """
    只读检测真机屏幕、锁屏、多窗口（小窗/分屏）、前台焦点与易冲突无障碍服务状态。

    绝不修改手机任何系统设置，仅返回人类可读的中文预警列表，便于赛前主动消除误触与焦点抢占风险。
    """
    if not serial:
        return []
    risks: list[str] = []
    try:
        client = adbutils.AdbClient(host="127.0.0.1", port=5037)
        dev = client.device(serial=serial)
        cmd = (
            'dumpsys window policy 2>/dev/null; '
            'echo "---UITASKS---"; '
            'dumpsys window visible-apps 2>/dev/null; '
            'echo "---UIFOCUS---"; '
            'dumpsys window 2>/dev/null | grep -E "mCurrentFocus=|mFocusedApp="; '
            'echo "---UIA11Y---"; '
            'settings get secure enabled_accessibility_services 2>/dev/null'
        )
        out = dev.shell(cmd)
        if "---UITASKS---" not in out:
            return []
        policy_part, rest = out.split("---UITASKS---", 1)
        tasks_part, rest2 = rest.split("---UIFOCUS---", 1) if "---UIFOCUS---" in rest else (rest, "")
        focus_part, a11y_part = rest2.split("---UIA11Y---", 1) if "---UIA11Y---" in rest2 else (rest2, "")

        # 1. 检测熄屏与锁屏状态（仅统计 KeyguardServiceDelegate 区块及明确锁屏标记，避免误报）
        screen_off = "screenState=SCREEN_STATE_OFF" in policy_part
        locked = False
        in_keyguard_block = False
        for line in policy_part.splitlines():
            stripped = line.strip()
            if "KeyguardServiceDelegate" in stripped:
                in_keyguard_block = True
                continue
            if in_keyguard_block:
                if stripped.startswith("showing=true"):
                    locked = True
                    break
                if not stripped or stripped.endswith(":") or "Controller" in stripped or "Policy" in stripped:
                    if "=" not in stripped:
                        in_keyguard_block = False
            if "isStatusBarKeyguard=true" in stripped or "mDreamingLockscreen=true" in stripped:
                locked = True
        if screen_off:
            risks.append("检测到手机当前处于熄屏状态，开抢前请点亮屏幕并确保大麦停留目标演出页。")
        elif locked:
            risks.append("检测到手机当前处于锁屏界面，开抢前请先解锁并让大麦独占前台。")

        # 2. 检测可见任务中的分屏、悬浮小窗、画中画及多应用同屏竞争
        multi_mode_markers = ("mode=freeform", "mode=multi-window", "mode=split-screen", "mode=pinned")
        has_floating_or_split = False
        visible_apps: list[str] = []
        for line in tasks_part.splitlines():
            if "Task{" not in line or "visible=true" not in line:
                continue
            low = line.lower()
            if "type=home" in low or "launcher" in low:
                continue
            if any(m in low for m in multi_mode_markers):
                has_floating_or_split = True
            m_pkg = re.search(r"\bA=\d+:([a-zA-Z0-9_.-]+)", line) or re.search(
                r"\bI=([a-zA-Z0-9_.-]+)/", line
            )
            pkg_name = m_pkg.group(1) if m_pkg else ""
            if pkg_name and pkg_name not in visible_apps:
                visible_apps.append(pkg_name)

        if has_floating_or_split:
            risks.append(
                "检测到手机存在悬浮小窗、分屏或画中画窗口，易吞掉触控点击或偏移坐标，请关闭所有小窗并保持大麦全屏显示。"
            )
        elif len(visible_apps) >= 2:
            risks.append(
                f"检测到屏幕同时存在多个可见应用（{', '.join(visible_apps)}），可能干扰坐标命中或焦点抢占，建议关闭多余窗口。"
            )

        # 3. 亮屏且未锁屏时，检测当前焦点是否偏离目标 App
        if not screen_off and not locked:
            m_focus = re.search(r"mCurrentFocus=Window\{[^}]*\s+([a-zA-Z0-9_.-]+)/[^\s}]+\}", focus_part)
            if m_focus:
                focus_pkg = m_focus.group(1)
                if focus_pkg and focus_pkg != package_name and "keyguard" not in focus_pkg.lower():
                    risks.append(
                        f"检测到当前焦点位于 {focus_pkg} 而非大麦（{package_name}），开抢前请切回大麦目标演出页面并保持独占全屏。"
                    )

        # 4. 检测已知易抢占无障碍或误触跳广告的第三方工具
        a11y_text = a11y_part.strip()
        if a11y_text and a11y_text.lower() not in ("null", "none"):
            matched_tools: list[str] = []
            for marker, label in (("gkd", "GKD"), ("autojs", "AutoJS"), ("autox", "AutoX")):
                if marker in a11y_text.lower() and label not in matched_tools:
                    matched_tools.append(label)
            if matched_tools:
                risks.append(
                    f"检测到已启用辅助/跳广告无障碍服务（{', '.join(matched_tools)}），可能占用 UiAutomation 通道或误点弹窗，建议开抢前暂时关闭。"
                )
    except Exception:
        return []
    return risks
