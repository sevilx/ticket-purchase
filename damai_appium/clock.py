# -*- coding: UTF-8 -*-
"""
大麦官方 MTOP 服务器毫秒级校时与高精度自旋等待模块。

原理：
1. 使用 Keep-Alive 会话复用 TCP/TLS 连接，先预热消除握手抖动，再采样多次；
2. 采用类 NTP 最小往返时延（Min-RTT）滤波取前 3 优样本中位数计算 (server_ms - local_ms)；
3. 锁定单调时钟 `time.perf_counter()` 锚点，避免系统 NTP 跳变影响；
4. 倒计时阶段采用“长睡眠 -> 临门再校时 -> 50ms 紧致自旋”，将触发误差压缩至 <1ms。
"""

from __future__ import annotations

import statistics
import time
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any, Callable

import requests

# 大麦官方校时源列表（按优先级排列，仅调用公开标准时间接口）
TIME_SOURCES: tuple[tuple[str, str, str], ...] = (
    ("大麦 MTOP 官方时间接口", "https://mtop.damai.cn/gw/mtop.common.getTimestamp/", "mtop_json"),
    ("阿里 MTOP 备用时间接口", "https://acs.m.taobao.com/gw/mtop.common.getTimestamp/", "mtop_json"),
    ("大麦官网 HTTP Date 头", "https://www.damai.cn/", "http_date"),
)


@dataclass(frozen=True)
class ClockSyncResult:
    """单次服务器校时结果摘要。"""

    source: str
    offset_ms: float
    min_rtt_ms: float
    avg_rtt_ms: float
    uncertainty_ms: float
    samples_count: int
    recommended_lead_ms: int
    synced_at_mono: float
    server_ms_at_anchor: float


class ServerClock:
    """基于大麦官方 MTOP 接口与单调时钟的高精度校时器。"""

    def __init__(
        self,
        session: Any | None = None,
        time_fn: Callable[[], float] = time.time,
        mono_fn: Callable[[], float] = time.perf_counter,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._session = session or self._build_session()
        self._time = time_fn
        self._mono = mono_fn
        self._sleep = sleep_fn
        self.last_sync: ClockSyncResult | None = None

    @staticmethod
    def _build_session() -> requests.Session:
        sess = requests.Session()
        sess.headers.update(
            {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Accept": "application/json, text/plain, */*",
            }
        )
        return sess

    @staticmethod
    def _parse_server_ms(resp: Any, kind: str) -> float:
        if kind == "mtop_json":
            payload = resp.json()
            raw_t = payload["data"]["t"]
            return float(raw_t)
        date_hdr = resp.headers.get("Date")
        if not date_hdr:
            raise ValueError("HTTP 响应缺少 Date 头")
        dt = parsedate_to_datetime(date_hdr)
        return dt.timestamp() * 1000.0

    def _probe_once(self, url: str, kind: str, timeout: float) -> tuple[float, float, float, float]:
        """执行单次测时，返回 (rtt_ms, offset_ms, mono_mid, server_ms)。"""
        wall_before = self._time()
        mono_before = self._mono()
        resp = self._session.get(url, timeout=timeout)
        mono_after = self._mono()
        wall_after = self._time()

        if getattr(resp, "status_code", 200) >= 400:
            raise RuntimeError(f"HTTP 状态码异常：{resp.status_code}")

        server_ms = self._parse_server_ms(resp, kind)
        rtt_ms = max(0.0, (mono_after - mono_before) * 1000.0)
        wall_mid_ms = ((wall_before + wall_after) / 2.0) * 1000.0
        mono_mid = (mono_before + mono_after) / 2.0
        offset_ms = server_ms - wall_mid_ms
        return rtt_ms, offset_ms, mono_mid, server_ms

    def sync(self, samples: int = 6, warmup: int = 1, timeout: float = 2.5) -> ClockSyncResult:
        """
        对主备校时源依次测时并采用最小 RTT 滤波生成稳定时钟锚点。

        Args:
            samples: 正式采样次数（建议 4~8 次）。
            warmup: 预热请求次数（消除首次 DNS/TLS 握手毛刺）。
            timeout: 单次请求超时秒数。
        """
        errors: list[str] = []

        for source_name, url, kind in TIME_SOURCES:
            try:
                for _ in range(max(warmup, 0)):
                    self._probe_once(url, kind, timeout)

                records: list[tuple[float, float, float, float]] = []
                for _ in range(max(samples, 1)):
                    records.append(self._probe_once(url, kind, timeout))

                # 优先取 RTT 最小的 3 条样本计算中位数，有效剔除偶发网络拥塞抖动
                sorted_by_rtt = sorted(records, key=lambda item: item[0])
                top_k = sorted_by_rtt[: min(3, len(sorted_by_rtt))]

                median_offset = statistics.median(r[1] for r in top_k)
                min_rtt = sorted_by_rtt[0][0]
                avg_rtt = sum(r[0] for r in records) / len(records)

                # 将最稳定单调时钟对应服务器时间戳按中位数偏移对齐，消除单次采样异常漂移
                best_sample = top_k[0]
                aligned_server_ms = best_sample[3] + (median_offset - best_sample[1])
                # 推荐提前量：半个往返网络延迟 + 本机/USB约55ms传输开销，上限 200ms
                rec_lead = int(max(40, min(200, round(min_rtt / 2.0 + 55.0))))

                result = ClockSyncResult(
                    source=source_name,
                    offset_ms=round(median_offset, 2),
                    min_rtt_ms=round(min_rtt, 2),
                    avg_rtt_ms=round(avg_rtt, 2),
                    uncertainty_ms=round(min_rtt / 2.0, 2),
                    samples_count=len(records),
                    recommended_lead_ms=rec_lead,
                    synced_at_mono=best_sample[2],
                    server_ms_at_anchor=aligned_server_ms,
                )
                self.last_sync = result
                return result
            except Exception as exc:
                errors.append(f"{source_name}: {exc}")

        raise RuntimeError("所有大麦服务器时间校时源均不可达：" + " | ".join(errors))

    def keepalive(self, timeout: float = 1.0) -> bool:
        """轻量保活 HTTP/TLS 连接，绝不覆写已建立的 Min-RTT 精密时钟锚点。"""
        source_name = self.last_sync.source if self.last_sync is not None else None
        target_url = next((url for name, url, _ in TIME_SOURCES if name == source_name), TIME_SOURCES[0][1])
        try:
            resp = self._session.get(target_url, timeout=timeout)
            return getattr(resp, "status_code", 200) < 400
        except Exception:
            return False

    def now_ms(self) -> float:
        """
        返回校时后的当前大麦服务器毫秒时间戳。
        已校时则基于单调时钟推算，未校时则回退本地系统时间。
        """
        if self.last_sync is None:
            return self._time() * 1000.0
        elapsed_ms = (self._mono() - self.last_sync.synced_at_mono) * 1000.0
        return self.last_sync.server_ms_at_anchor + elapsed_ms

    def wait_until(
        self,
        target_dt: datetime,
        lead_time_ms: int = 80,
        resync_before_sec: float = 15.0,
        on_tick: Callable[[float], None] | None = None,
        prewarm_callbacks: list[tuple[float, Callable[[], None]]] | None = None,
        pre_trigger_ms: float = 0.0,
        on_pre_trigger: Callable[[], None] | None = None,
    ) -> float:
        """
        高精度等待至 `target_dt - lead_time_ms`。

        策略：
        1. 若剩余 > resync_before_sec，分段睡眠并在距开抢 ~15s 时执行一次临门再校时；
        2. 支持在开抢前指定秒数触发保活（prewarm_callbacks）及最后 pre_trigger_ms 毫秒预触发（如预切最近任务）；
        3. 最后 <=60ms 改用单调时钟紧致自旋，保证触发抖动 <1ms。

        Returns:
            实际触发瞬间的服务器时间相对目标点（含提前量）的偏差毫秒数。
        """
        trigger_server_ms = target_dt.timestamp() * 1000.0 - float(lead_time_ms)
        did_resync = False
        did_pre_trigger = False
        fired_prewarms: set[int] = set()
        sorted_prewarms = sorted(prewarm_callbacks or [], key=lambda item: -item[0])
        last_tick_mono = 0.0

        while True:
            remaining_ms = trigger_server_ms - self.now_ms()
            if remaining_ms <= 0:
                return -remaining_ms

            remaining_sec = remaining_ms / 1000.0

            # 距开抢约 15 秒时执行一次临门再校时，若临门 RTT 显著劣化则自动回退优质旧锚点
            if (
                not did_resync
                and self.last_sync is not None
                and resync_before_sec > 2.0
                and 4.0 <= remaining_sec <= resync_before_sec
            ):
                did_resync = True
                prev_sync = self.last_sync
                try:
                    new_sync = self.sync(samples=4, warmup=0, timeout=1.5)
                    if new_sync.min_rtt_ms > max(prev_sync.min_rtt_ms * 1.5, prev_sync.min_rtt_ms + 30.0):
                        self.last_sync = prev_sync
                except Exception:
                    self.last_sync = prev_sync
                continue

            # 开抢前指定时间窗口触发网络/ADB 通道保活
            for idx, (sec_mark, cb) in enumerate(sorted_prewarms):
                if idx not in fired_prewarms and remaining_sec <= sec_mark:
                    fired_prewarms.add(idx)
                    try:
                        cb()
                    except Exception:
                        pass

            # 毫秒级预触发回调（例如 -300ms 预切最近任务触发 onPause）
            if not did_pre_trigger and pre_trigger_ms > 0 and on_pre_trigger is not None and remaining_ms <= pre_trigger_ms:
                did_pre_trigger = True
                try:
                    on_pre_trigger()
                except Exception:
                    pass
                continue

            if on_tick is not None and (self._mono() - last_tick_mono >= 5.0 or remaining_sec <= 5.0):
                if remaining_sec > 0.2:
                    on_tick(remaining_sec)
                    last_tick_mono = self._mono()

            # 计算下次最早需要唤醒的里程碑边界（避免 sleep 跨过保活点或预触发点）
            next_stop_ms = 50.0
            if not did_pre_trigger and pre_trigger_ms > 0 and on_pre_trigger is not None:
                next_stop_ms = max(next_stop_ms, pre_trigger_ms)
            for idx, (sec_mark, _) in enumerate(sorted_prewarms):
                if idx not in fired_prewarms:
                    next_stop_ms = max(next_stop_ms, sec_mark * 1000.0)

            if remaining_ms > max(60.0, next_stop_ms + 15.0):
                sleep_sec = min((remaining_ms - next_stop_ms) / 1000.0, 5.0)
                self._sleep(max(0.005, sleep_sec))
            elif remaining_ms > 60.0 and not (not did_pre_trigger and pre_trigger_ms > 0 and remaining_ms <= pre_trigger_ms + 25.0):
                sleep_sec = min((remaining_ms - 50.0) / 1000.0, 0.25)
                self._sleep(max(0.005, sleep_sec))
            elif self._sleep is not time.sleep:
                # 兼容注入的 mock sleep 函数（推进模拟时钟）
                self._sleep(max(0.001, remaining_ms / 1000.0))
            else:
                # 最后紧致窗口使用真实单调时钟自旋，触发误差 < 1ms
                pass
