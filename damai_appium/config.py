# -*- coding: UTF-8 -*-
"""
大麦 App 手机端配置加载与校验模块。

支持解析带 `//` 单行注释与 `/* ... */` 块注释的 JSONC 配置文件，
并自动保护字符串字面量内的 `http://`、`https://` 等斜杠内容。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

# 默认配置文件路径（固定相对当前模块目录，避免受工作目录切换影响）
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "config.jsonc"


def strip_jsonc_comments(text: str) -> str:
    """
    安全剥离 JSONC 字符串中的注释，同时保留字符串字面量内的双斜杠等内容。

    Args:
        text: 原始 JSONC 文本内容。

    Returns:
        剥离注释并移除尾随逗号后可用于标准 json.loads 的字符串。
    """
    result: list[str] = []
    i = 0
    length = len(text)
    in_string = False
    escaped = False

    while i < length:
        ch = text[i]

        if in_string:
            result.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue

        # 进入字符串字面量
        if ch == '"':
            in_string = True
            result.append(ch)
            i += 1
            continue

        # 单行注释 //
        if ch == "/" and i + 1 < length and text[i + 1] == "/":
            i += 2
            while i < length and text[i] not in ("\r", "\n"):
                i += 1
            continue

        # 块注释 /* ... */
        if ch == "/" and i + 1 < length and text[i + 1] == "*":
            i += 2
            while i + 1 < length and not (text[i] == "*" and text[i + 1] == "/"):
                if text[i] == "\n":
                    result.append("\n")
                i += 1
            i += 2
            continue

        result.append(ch)
        i += 1

    cleaned = "".join(result)
    # 兼容 JSONC 常见对象/数组尾随逗号（注意仅替换右括号前的逗号）
    cleaned = _remove_trailing_commas(cleaned)
    return cleaned


def _remove_trailing_commas(text: str) -> str:
    """在忽略字符串字面量的前提下移除 JSON 对象/数组末尾多余逗号。"""
    out: list[str] = []
    i = 0
    length = len(text)
    in_string = False
    escaped = False

    while i < length:
        ch = text[i]
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue

        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue

        if ch == ",":
            # 向前窥视非空白字符，若紧接着是 } 或 ] 则跳过该逗号
            j = i + 1
            while j < length and text[j] in (" ", "\t", "\r", "\n"):
                j += 1
            if j < length and text[j] in ("}", "]"):
                i += 1
                continue

        out.append(ch)
        i += 1

    return "".join(out)


@dataclass
class TicketConfig:
    """大麦 App 手机端购票任务配置。"""

    device_serial: str | None = None
    package_name: str = "cn.damai"
    keyword: str = ""
    city: str = ""
    date: str = ""
    date_index: int | None = None
    date_indices: list[int] = field(default_factory=list)
    price: str = ""
    price_index: int | None = None
    prices: list[str] = field(default_factory=list)
    price_indices: list[int] = field(default_factory=list)
    fallback_any_price: bool = False
    users: list[str] = field(default_factory=list)
    ticket_count: int | None = None
    if_commit_order: bool = True
    auto_navigate_from_home: bool = False
    start_time: str | None = None
    poll_interval_ms: int = 120
    step_timeout: float = 3.0
    max_retries: int = 3
    dry_run: bool = False
    sync_server_time: bool = True
    lead_time_ms: int = 80
    lead_time_explicit: bool = False
    turbo_mode: bool = True
    blind_turbo: bool = False
    strict_price_verify: bool = False
    preset_users: bool = False
    congestion_retry_seconds: float = 45.0
    humanize_tap: bool = True
    min_tap_interval_ms: int = 50
    blind_tap_interval_ms: int = 35
    sku_standby: bool = False
    sku_standby_fallback_ms: int = 600
    calibration_path: str | None = None
    sound_alert: bool = True
    watch_mode: bool = False
    watch_interval_sec: float = 2.0
    watch_max_minutes: float = 30.0
    smart_watch_phases: bool = True
    stay_on_confirm: bool = False

    @property
    def effective_ticket_count(self) -> int:
        """返回最终应购买的张数：优先取显式配置的 ticket_count，否则取观演人数量（最少 1 张）。"""
        if self.ticket_count is not None:
            return self.ticket_count
        return max(len(self.users), 1)

    @property
    def effective_date_indices(self) -> list[int]:
        """合并首选 date_index 与备选 date_indices（去重保序）。"""
        merged: list[int] = []
        if self.date_index is not None:
            merged.append(self.date_index)
        for idx in self.date_indices:
            if idx not in merged:
                merged.append(idx)
        return merged

    @property
    def effective_price_indices(self) -> list[int]:
        """合并首选 price_index 与备选 price_indices（去重保序）。"""
        merged: list[int] = []
        if self.price_index is not None:
            merged.append(self.price_index)
        for idx in self.price_indices:
            if idx not in merged:
                merged.append(idx)
        return merged

    @property
    def effective_prices(self) -> list[str]:
        """合并首选 price 与备选 prices 文本（去重保序）。"""
        merged: list[str] = []
        if self.price.strip():
            merged.append(self.price.strip())
        for p in self.prices:
            s = p.strip()
            if s and s not in merged:
                merged.append(s)
        return merged

    def validate(self) -> None:
        """校验配置字段合法性，不合法时抛出带中文指引的 ValueError。"""
        if not self.package_name or not isinstance(self.package_name, str):
            raise ValueError("配置错误：package_name 必须为非空字符串（默认 cn.damai）。")

        if (
            not self.price.strip()
            and self.price_index is None
            and not self.prices
            and not self.price_indices
            and not self.fallback_any_price
        ):
            raise ValueError("配置错误：price（票价文本，如 '看台680元'）与 price_index/prices/price_indices 至少须填写一项，或开启 fallback_any_price。")

        if self.date_index is not None and (isinstance(self.date_index, bool) or not isinstance(self.date_index, int) or self.date_index < 0):
            raise ValueError("配置错误：date_index 必须为大于等于 0 的整数或 null。")

        if not isinstance(self.date_indices, list) or any(
            isinstance(x, bool) or not isinstance(x, int) or x < 0 for x in self.date_indices
        ):
            raise ValueError("配置错误：date_indices 必须为大于等于 0 的整数列表。")

        if self.price_index is not None and (isinstance(self.price_index, bool) or not isinstance(self.price_index, int) or self.price_index < 0):
            raise ValueError("配置错误：price_index 必须为大于等于 0 的整数或 null。")

        if not isinstance(self.price_indices, list) or any(
            isinstance(x, bool) or not isinstance(x, int) or x < 0 for x in self.price_indices
        ):
            raise ValueError("配置错误：price_indices 必须为大于等于 0 的整数列表。")

        if not isinstance(self.prices, list) or any(not isinstance(p, str) or not p.strip() for p in self.prices):
            raise ValueError("配置错误：prices 必须为非空票档文案字符串列表。")

        if not isinstance(self.users, list) or any(not isinstance(u, str) or not u.strip() for u in self.users):
            raise ValueError("配置错误：users 必须为非空观演人姓名字符串列表，例如 [\"Attendee1\"]。")

        if self.ticket_count is not None and (not isinstance(self.ticket_count, int) or self.ticket_count < 1):
            raise ValueError("配置错误：ticket_count 必须为大于等于 1 的整数或 null。")

        if self.poll_interval_ms < 20:
            raise ValueError("配置错误：poll_interval_ms 不能小于 20 毫秒，避免高频轮询阻塞设备。")

        if self.step_timeout <= 0:
            raise ValueError("配置错误：step_timeout 必须大于 0 秒。")

        if self.max_retries < 1:
            raise ValueError("配置错误：max_retries 必须大于等于 1。")

        if self.start_time:
            try:
                datetime.strptime(self.start_time.strip(), "%Y-%m-%d %H:%M:%S")
            except ValueError as exc:
                raise ValueError(
                    "配置错误：start_time 格式必须为 'YYYY-MM-DD HH:MM:SS'，例如 '2026-12-01 12:00:00'。"
                ) from exc

        if self.auto_navigate_from_home and not self.keyword.strip():
            raise ValueError("配置错误：开启 auto_navigate_from_home 时必须同时填写表演者/演出名称（keyword / artist）。")

        if not (0 <= self.lead_time_ms <= 2000):
            raise ValueError("配置错误：lead_time_ms 必须在 0 到 2000 毫秒之间。")

        if self.congestion_retry_seconds < 0:
            raise ValueError("配置错误：congestion_retry_seconds 不能为负数。")

        if not (0 <= self.min_tap_interval_ms <= 1000):
            raise ValueError("配置错误：min_tap_interval_ms 必须在 0 到 1000 毫秒之间。")

        if not (0 <= self.blind_tap_interval_ms <= 1000):
            raise ValueError("配置错误：blind_tap_interval_ms 必须在 0 到 1000 毫秒之间。")

        if not (150 <= self.sku_standby_fallback_ms <= 5000):
            raise ValueError("配置错误：sku_standby_fallback_ms 必须在 150 到 5000 毫秒之间。")

        if self.watch_interval_sec < 0.5:
            raise ValueError("配置错误：watch_interval_sec 不能小于 0.5 秒，避免高频刷新触发风控。")

        if self.watch_max_minutes < 0:
            raise ValueError("配置错误：watch_max_minutes 不能为负数（0 表示持续监控直至抢到或手动退出）。")

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TicketConfig":
        """从字典构建并校验 TicketConfig，自动兼容并忽略旧版 server_url 等废弃字段。"""
        if not isinstance(raw, dict):
            raise ValueError("配置错误：JSONC 根节点必须为对象 {}。")

        def _opt_str(val: Any) -> str | None:
            if val is None:
                return None
            s = str(val).strip()
            return s or None

        users_raw = raw.get("users") or []
        if not isinstance(users_raw, list):
            raise ValueError("配置错误：users 必须为数组，例如 [\"Attendee1\"]。")

        cfg = cls(
            device_serial=_opt_str(raw.get("device_serial")),
            package_name=str(raw.get("package_name") or "cn.damai").strip(),
            keyword=str(raw.get("keyword") or raw.get("artist") or "").strip(),
            city=str(raw.get("city") or "").strip(),
            date=str(raw.get("date") or "").strip(),
            date_index=raw.get("date_index"),
            date_indices=raw.get("date_indices") if raw.get("date_indices") is not None else [],
            price=str(raw.get("price") or "").strip(),
            price_index=raw.get("price_index"),
            prices=[str(p).strip() for p in (raw.get("prices") or []) if isinstance(p, str) and p.strip()]
            if isinstance(raw.get("prices"), list) and all(isinstance(p, str) for p in raw.get("prices"))
            else (raw.get("prices") if raw.get("prices") is not None else []),
            price_indices=raw.get("price_indices") if raw.get("price_indices") is not None else [],
            fallback_any_price=bool(raw.get("fallback_any_price", False)),
            users=[str(u).strip() for u in users_raw if isinstance(u, str) and u.strip()]
            if all(isinstance(u, str) for u in users_raw)
            else users_raw,
            ticket_count=raw.get("ticket_count"),
            if_commit_order=bool(raw.get("if_commit_order", True)),
            auto_navigate_from_home=bool(raw.get("auto_navigate_from_home", False)),
            start_time=_opt_str(raw.get("start_time")),
            poll_interval_ms=int(raw.get("poll_interval_ms", 120)),
            step_timeout=float(raw.get("step_timeout", 3.0)),
            max_retries=int(raw.get("max_retries", 3)),
            dry_run=bool(raw.get("dry_run", False)),
            sync_server_time=bool(raw.get("sync_server_time", True)),
            lead_time_ms=int(raw.get("lead_time_ms", 80)),
            turbo_mode=bool(raw.get("turbo_mode", True)),
            blind_turbo=bool(raw.get("blind_turbo", False)),
            strict_price_verify=bool(raw.get("strict_price_verify", False)),
            preset_users=bool(raw.get("preset_users", False)),
            congestion_retry_seconds=float(raw.get("congestion_retry_seconds", 45.0)),
            humanize_tap=bool(raw.get("humanize_tap", True)),
            min_tap_interval_ms=int(raw.get("min_tap_interval_ms", 50)),
            blind_tap_interval_ms=int(raw.get("blind_tap_interval_ms", 35)),
            sku_standby=bool(raw.get("sku_standby", False)),
            sku_standby_fallback_ms=int(raw.get("sku_standby_fallback_ms", 600)),
            calibration_path=_opt_str(raw.get("calibration_path")),
            sound_alert=bool(raw.get("sound_alert", True)),
            watch_mode=bool(raw.get("watch_mode", False)),
            watch_interval_sec=float(raw.get("watch_interval_sec", 2.0)),
            watch_max_minutes=float(raw.get("watch_max_minutes", 30.0)),
            smart_watch_phases=bool(raw.get("smart_watch_phases", True)),
            stay_on_confirm=bool(raw.get("stay_on_confirm", False)),
        )
        cfg.validate()
        return cfg

    @classmethod
    def load_config(cls, path: str | Path | None = None) -> "TicketConfig":
        """兼容旧版调用方式的配置加载入口。"""
        return load_config(path)


# 保留旧类名兼容别名
Config = TicketConfig


def load_config(path: str | Path | None = None) -> TicketConfig:
    """
    读取并解析 JSONC 配置文件，返回已校验的 TicketConfig 实例。

    Args:
        path: 配置文件路径；为空时默认读取 damai_appium/config.jsonc。

    Returns:
        校验通过的 TicketConfig 对象。
    """
    target = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    if not target.exists():
        raise FileNotFoundError(f"未找到配置文件：{target}，请检查路径是否正确。")

    raw_text = target.read_text(encoding="utf-8")
    stripped = strip_jsonc_comments(raw_text)
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise ValueError(f"配置文件 JSON 解析失败（第 {exc.lineno} 行第 {exc.colno} 列）：{exc.msg}") from exc

    return TicketConfig.from_dict(data)
