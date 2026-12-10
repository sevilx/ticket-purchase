# -*- coding: UTF-8 -*-
"""
多模态非阻塞声音提醒模块。

在进入付款收银台或弹出滑块安全验证时，通过守护线程播放不同节奏的提示音，
绝不阻塞主抢票线程。Windows 下优先使用标准库 winsound.Beep，其他平台降级为终端响铃。
"""

from __future__ import annotations

import platform
import threading


def _play_pattern(tones: tuple[tuple[int, int], ...]) -> None:
    """在后台守护线程中依次播放 (频率Hz, 时长ms) 音调序列。"""

    def _worker() -> None:
        if platform.system() == "Windows":
            try:
                import winsound

                for freq, dur in tones:
                    winsound.Beep(freq, dur)
                return
            except Exception:
                pass
        print("\a", end="", flush=True)

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()


def play_payment_alert(enabled: bool = True) -> None:
    """播放进入付款收银台提示音（三连升调欢快提示）。"""
    if not enabled:
        return
    _play_pattern(((880, 120), (1175, 120), (1568, 220)))


def play_captcha_alert(enabled: bool = True) -> None:
    """播放安全验证/滑块提示音（4 声高亮急促双频提示，提醒立即手划）。"""
    if not enabled:
        return
    _play_pattern(((1760, 150), (2093, 150), (1760, 150), (2093, 240)))


def play_seat_alert(enabled: bool = True) -> None:
    """播放在线选座提示音（双短一长提醒用户快速点选座位，选完后脚本自动接管）。"""
    if not enabled:
        return
    _play_pattern(((1318, 120), (1318, 120), (1760, 260)))


def play_waitlist_alert(enabled: bool = True) -> None:
    """播放官方候补购票入口提示音（柔和双音提醒用户在手机端决定是否提交候补）。"""
    if not enabled:
        return
    _play_pattern(((1046, 140), (1318, 220)))
