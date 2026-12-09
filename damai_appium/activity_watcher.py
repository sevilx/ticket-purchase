# -*- coding: UTF-8 -*-
"""
基于常驻 ADB logcat 的零轮询 Activity 页面切换与首帧感知模块。

实测兼容 Android 17（-b events 缓冲区的 wm_create_activity / wm_on_resume_called /
wm_activity_launch_time）以及传统 Android（-b system / main 的 START / Displayed /
Fully drawn），在页面跳转与切回瞬间实现毫秒级事件唤醒，不再与大麦 App 抢占 UI 线程。
任何 logcat 不可用情况均静默降级，交由上层平滑退回 XML 抓树轮询。
"""

from __future__ import annotations

import re
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable

from damai_appium.device import resolve_adb_path

# Android events 日志正则（兼容 brief/time 等前缀格式）
_WM_CREATE_RE = re.compile(r"\bwm_create_activity\b[^:]*:\s*\[[^,\]]+,[^,\]]+,[^,\]]+,([^,\]]+)")
_WM_RESUME_RE = re.compile(r"\bwm_on_resume_called\b[^:]*:\s*\[[^,\]]+,([^,\]]+)")
_WM_LAUNCH_RE = re.compile(r"\bwm_activity_launch_time\b[^:]*:\s*\[[^,\]]+,[^,\]]+,([^,\]]+)")

# 传统 system/main 日志正则
_SYS_START_RE = re.compile(r"\bSTART\s+u\d+\s+\{[^}]*cmp=([\w.$]+)/([\w.$]+)")
_SYS_DISPLAYED_RE = re.compile(r"\b(?:Displayed|Fully drawn)\s+([\w.$]+)/([\w.$]+)")

_MAX_EVENTS = 256


@dataclass(frozen=True)
class ActivityEvent:
    """单条解析后的页面生命周期事件（含完整类名以便精确识别霸下等安全风控子包）。"""

    mono_ts: float
    kind: str  # "started" | "resumed" | "displayed"
    package: str
    activity: str
    full_class: str = ""


def _split_component_full(component: str) -> tuple[str, str, str]:
    """将 `pkg/cls` 或全限定类名拆分为 `(package, short_activity, full_class)`。"""
    cleaned = (component or "").strip()
    if not cleaned:
        return "", "", ""
    if "/" in cleaned:
        pkg, cls_name = cleaned.split("/", 1)
        pkg = pkg.strip()
        cls_name = cls_name.strip()
        full_cls = f"{pkg}{cls_name}" if cls_name.startswith(".") else cls_name
        short_cls = cls_name.split(".")[-1]
        return pkg, short_cls, full_cls
    short_cls = cleaned.split(".")[-1]
    pkg_part = cleaned.rsplit(".", 1)[0] if "." in cleaned else cleaned
    return pkg_part, short_cls, cleaned


def _split_component(component: str) -> tuple[str, str]:
    """将 `pkg/cls` 或全限定类名拆分为 `(package, short_activity)`。"""
    pkg, short_cls, _ = _split_component_full(component)
    return pkg, short_cls


def parse_logcat_activity_line_full(line: str) -> tuple[str, str, str, str] | None:
    """
    从单行 logcat 输出解析 `(kind, package, short_activity, full_class)`。
    非目标 Activity 生命周期日志返回 None。
    """
    if not line:
        return None

    m = _WM_LAUNCH_RE.search(line)
    if m:
        pkg, act, full_cls = _split_component_full(m.group(1))
        return ("displayed", pkg, act, full_cls) if act else None

    m = _WM_RESUME_RE.search(line)
    if m:
        pkg, act, full_cls = _split_component_full(m.group(1))
        return ("resumed", pkg, act, full_cls) if act else None

    m = _WM_CREATE_RE.search(line)
    if m:
        pkg, act, full_cls = _split_component_full(m.group(1))
        return ("started", pkg, act, full_cls) if act else None

    m = _SYS_DISPLAYED_RE.search(line)
    if m:
        pkg, act, full_cls = _split_component_full(f"{m.group(1)}/{m.group(2)}")
        return ("displayed", pkg, act, full_cls) if act else None

    m = _SYS_START_RE.search(line)
    if m:
        pkg, act, full_cls = _split_component_full(f"{m.group(1)}/{m.group(2)}")
        return ("started", pkg, act, full_cls) if act else None

    return None


def parse_logcat_activity_line(line: str) -> tuple[str, str, str] | None:
    """
    从单行 logcat 输出解析 `(kind, package, short_activity)`。
    非目标 Activity 生命周期日志返回 None。
    """
    parsed = parse_logcat_activity_line_full(line)
    if parsed is None:
        return None
    kind, pkg, act, _ = parsed
    return kind, pkg, act


class ActivityWatcher:
    """常驻轻量 logcat 监听器，提供毫秒级条件变量唤醒，关闭时彻底清理子进程。"""

    def __init__(
        self,
        serial: str,
        *,
        adb_exe: str | None = None,
        popen_factory: Callable[[], Any] | None = None,
        mono_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.serial = serial
        self._adb_exe = adb_exe or resolve_adb_path()
        self._popen_factory = popen_factory or self._spawn
        self._mono = mono_fn
        self._proc: Any | None = None
        self._thread: threading.Thread | None = None
        self._cond = threading.Condition()
        self._events: deque[ActivityEvent] = deque(maxlen=_MAX_EVENTS)
        self._running = False
        self._stopping = False
        self._error = ""

    @property
    def running(self) -> bool:
        """监听线程是否处于存活运行状态。"""
        return self._running

    def now(self) -> float:
        """返回与事件记录一致的单调时钟时间戳。"""
        return self._mono()

    def _spawn(self) -> Any:
        if not self._adb_exe:
            raise FileNotFoundError("未找到可用的 adb 可执行文件")
        cmd = [
            self._adb_exe,
            "-s",
            self.serial,
            "logcat",
            "-b",
            "events",
            "-b",
            "system",
            "-T",
            "1",
            "-v",
            "brief",
            "-s",
            "wm_create_activity:I",
            "wm_on_resume_called:I",
            "wm_activity_launch_time:I",
            "ActivityTaskManager:I",
            "*:S",
        ]
        kwargs: dict[str, Any] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
        }
        create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if create_no_window:
            kwargs["creationflags"] = create_no_window
        return subprocess.Popen(cmd, **kwargs)

    def _reader_loop(self, proc: Any) -> None:
        stdout = getattr(proc, "stdout", None)
        try:
            if stdout is not None:
                for line in stdout:
                    if self._stopping:
                        break
                    parsed = parse_logcat_activity_line_full(line)
                    if parsed is None:
                        continue
                    kind, pkg, act, full_cls = parsed
                    ev = ActivityEvent(
                        mono_ts=self._mono(),
                        kind=kind,
                        package=pkg,
                        activity=act,
                        full_class=full_cls,
                    )
                    with self._cond:
                        self._events.append(ev)
                        self._cond.notify_all()
        except Exception:
            pass
        finally:
            with self._cond:
                self._running = False
                self._cond.notify_all()

    def start(self) -> bool:
        """启动后台 logcat 监听线程；失败返回 False，调用方静默退回轮询。"""
        if self._running:
            return True
        if self._proc is not None:
            # 旧子进程已意外退出但句柄残留时先终止并清理句柄，确保允许断流重连
            stale_proc = self._proc
            self._proc = None
            try:
                stale_proc.terminate()
            except Exception:
                pass
            stale_stdout = getattr(stale_proc, "stdout", None)
            if stale_stdout is not None:
                try:
                    stale_stdout.close()
                except Exception:
                    pass
        try:
            proc = self._popen_factory()
        except Exception as exc:
            self._error = f"{type(exc).__name__}: {exc}"
            self._running = False
            return False
        if proc is None or getattr(proc, "stdout", None) is None:
            self._error = "logcat 子进程缺少 stdout 管道"
            self._running = False
            return False

        self._stopping = False
        self._proc = proc
        self._running = True
        self._thread = threading.Thread(
            target=self._reader_loop,
            args=(proc,),
            name="damai-activity-watcher",
            daemon=True,
        )
        self._thread.start()
        return True

    @staticmethod
    def _match_event(
        ev: ActivityEvent,
        markers: tuple[str, ...],
        kinds: tuple[str, ...],
        since: float | None,
    ) -> bool:
        if since is not None and ev.mono_ts < since:
            return False
        if kinds and ev.kind not in kinds:
            return False
        for marker in markers:
            if marker in ev.activity or marker in ev.package or (ev.full_class and marker in ev.full_class):
                return True
        return False

    def has_seen(
        self,
        markers: tuple[str, ...],
        kinds: tuple[str, ...] = ("displayed", "resumed", "started"),
        since: float | None = None,
    ) -> ActivityEvent | None:
        """非阻塞检查缓冲队列中是否已出现匹配的事件（按从新到旧扫描）。"""
        with self._cond:
            for ev in reversed(self._events):
                if self._match_event(ev, markers, kinds, since):
                    return ev
        return None

    def latest_matching(
        self,
        markers: tuple[str, ...],
        kinds: tuple[str, ...] = ("displayed", "resumed", "started"),
        since: float | None = None,
    ) -> ActivityEvent | None:
        """返回缓冲队列中最近一次匹配的生命周期事件，未命中返回 None。"""
        return self.has_seen(markers, kinds=kinds, since=since)

    def wait_for(
        self,
        markers: tuple[str, ...],
        kinds: tuple[str, ...] = ("displayed", "resumed"),
        timeout: float = 0.5,
        since: float | None = None,
    ) -> ActivityEvent | None:
        """零轮询阻塞等待匹配的页面生命周期事件到达，超时或未运行时返回 None。"""
        if timeout <= 0:
            return self.has_seen(markers, kinds=kinds, since=since)

        deadline = self._mono() + timeout
        with self._cond:
            while True:
                for ev in reversed(self._events):
                    if self._match_event(ev, markers, kinds, since):
                        return ev
                if not self._running or self._stopping:
                    return None
                remaining = deadline - self._mono()
                if remaining <= 0:
                    return None
                self._cond.wait(timeout=remaining)

    def stop(self) -> None:
        """
        停止监听线程并彻底关闭终止后台 adb logcat 进程，防止残留僵尸进程。
        注意必须先 terminate/kill 子进程使管道写入端断开并唤醒读线程 EOF，绝不可先调用阻塞读锁的 stdout.close()。
        """
        with self._cond:
            self._stopping = True
            self._running = False
            proc = self._proc
            self._proc = None
            thread = self._thread
            self._thread = None
            self._cond.notify_all()

        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                proc.wait(timeout=0.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=0.3)
                except Exception:
                    pass

        if thread is not None and thread is not threading.current_thread() and thread.is_alive():
            thread.join(timeout=0.4)

        if proc is not None and (thread is None or not thread.is_alive()):
            stdout = getattr(proc, "stdout", None)
            if stdout is not None:
                try:
                    stdout.close()
                except Exception:
                    pass
