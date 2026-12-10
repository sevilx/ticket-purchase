# -*- coding: UTF-8 -*-
"""
大麦 App 手机端辅助工具统一 CLI 入口。

提供四条 uv 命令，均支持 Ctrl+C 安全优雅退出：
- damai-check   环境体检（含真机与服务器对时）
- damai-clock   独立大麦官方 MTOP 毫秒级校时诊断
- damai-inspect 真机控件与票价索引探测
- damai-buy     执行极速自动选票与回流票监控（到达付款页停手）
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import TextIO

from damai_appium.assist import format_assist_report, run_preflight_assist
from damai_appium.bot import DamaiU2Bot
from damai_appium.calibration import DEFAULT_CALIBRATION_PATH, run_calibrate
from damai_appium.clock import ServerClock
from damai_appium.config import load_config
from damai_appium.device import pick_device_serial, probe_device_timing
from damai_appium.inspector import run_env_check, run_inspect

INTERRUPT_EXIT_MSG = "\n🛑 已收到中断指令（Ctrl+C），程序已安全退出（未修改手机任何设置，大麦 App 保持原样）。"


def _ensure_utf8_stdio() -> None:
    """强制将标准输出/错误流切换为 UTF-8，避免 Windows 管道重定向时回退 GBK 导致 emoji 报错。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


class _TeeTextIO:
    """同时向原控制台流与 UTF-8 日志文件双写输出，彻底摆脱 PowerShell 管道重定向乱码。"""

    def __init__(self, primary: TextIO, mirror: TextIO) -> None:
        self._primary = primary
        self._mirror = mirror

    @property
    def encoding(self) -> str:
        return getattr(self._primary, "encoding", "utf-8")

    def isatty(self) -> bool:
        fn = getattr(self._primary, "isatty", None)
        return bool(fn()) if callable(fn) else False

    def write(self, data: str) -> int:
        written = self._primary.write(data)
        try:
            self._mirror.write(data)
        except Exception:
            pass
        return written

    def flush(self) -> None:
        self._primary.flush()
        try:
            self._mirror.flush()
        except Exception:
            pass


def main_check(argv: list[str] | None = None) -> int:
    """环境体检入口。"""
    _ensure_utf8_stdio()
    parser = argparse.ArgumentParser(description="检查 ADB、Android 真机连接、大麦安装、配置与服务器校时")
    parser.add_argument("--config", help="自定义 config.jsonc 路径", default=None)
    args = parser.parse_args(argv)
    try:
        return run_env_check(config_path=args.config)
    except KeyboardInterrupt:
        print(INTERRUPT_EXIT_MSG)
        return 130


def main_clock(argv: list[str] | None = None) -> int:
    """大麦官方服务器毫秒级校时独立工具。"""
    _ensure_utf8_stdio()
    parser = argparse.ArgumentParser(description="对大麦官方 MTOP 服务器进行毫秒级校时并测算推荐提前量")
    parser.add_argument("--samples", type=int, default=6, help="正式采样次数（默认 6）")
    args = parser.parse_args(argv)
    try:
        clock = ServerClock()
        res = clock.sync(samples=max(1, args.samples), warmup=1)
        print("=" * 54)
        print("⏱️  大麦官方服务器毫秒级校时报告")
        print("=" * 54)
        print(f"校时来源：{res.source}")
        print(f"采样次数：{res.samples_count} 次（取最小 RTT 前 3 优样本中位数）")
        print(f"时钟偏差 (服务器 - 本机)：{res.offset_ms:+.2f} ms")
        print(f"最小往返延迟 (Min RTT)：{res.min_rtt_ms:.2f} ms | 平均：{res.avg_rtt_ms:.2f} ms")
        print(f"理论校时误差上限：±{res.uncertainty_ms:.2f} ms")
        print(f"推荐开抢提前量 (lead_time_ms)：{res.recommended_lead_ms} ms")

        # 若检测到唯一在线设备，补充测量 ADB 通道单程延迟与手机时钟偏差
        try:
            serial = pick_device_serial()
            timing = probe_device_timing(serial)
            if timing is not None:
                print(
                    f"📱 ADB 通道延迟 (设备 {serial})：最小RTT {timing.min_rtt_ms:.1f} ms | "
                    f"单程估算 {timing.oneway_ms:.1f} ms"
                )
                if timing.phone_offset_vs_local_ms is not None:
                    # 手机 - 服务器 = (手机 - 本机) + (本机 - 服务器) = (手机 - 本机) - (服务器 - 本机)
                    phone_vs_server_ms = round(timing.phone_offset_vs_local_ms - res.offset_ms, 1)
                    print(f"🕒 手机与大麦服务器时钟差：{phone_vs_server_ms:+.1f} ms")
                    if abs(phone_vs_server_ms) > 80.0:
                        print(
                            f"⚠️  手机时钟与大麦服务器偏差达 {phone_vs_server_ms:+.1f} ms（>80ms），"
                            "开抢请以服务器校时为准；建议赛前在手机设置重新开关一次「自动设置时间」或飞行模式触发对时！"
                        )
        except Exception:
            pass

        print("=" * 54)
        return 0
    except KeyboardInterrupt:
        print(INTERRUPT_EXIT_MSG)
        return 130
    except Exception as exc:
        print(f"❌ 校时失败：{exc}", file=sys.stderr)
        return 1


def main_inspect(argv: list[str] | None = None) -> int:
    """真机页面控件探测入口。"""
    _ensure_utf8_stdio()
    parser = argparse.ArgumentParser(description="抓取真机当前大麦界面控件结构，排查改版或确认 price_index")
    parser.add_argument("--serial", help="指定 Android 设备序列号", default=None)
    parser.add_argument("--save-xml", help="可选：将抓取的 XML 保存到指定文件路径", default=None)
    args = parser.parse_args(argv)
    try:
        return run_inspect(serial=args.serial, output_xml=args.save_xml)
    except KeyboardInterrupt:
        print(INTERRUPT_EXIT_MSG)
        return 130
    except Exception as exc:
        print(f"❌ 探测失败：{exc}", file=sys.stderr)
        return 1


def main_calibrate(argv: list[str] | None = None) -> int:
    """离线预校准入口：在开抢前捕获目标演出的索引与热区坐标，实现 0ms OCR 开抢。"""
    _ensure_utf8_stdio()
    parser = argparse.ArgumentParser(description="离线预校准当前大麦页面（详情页/选票页/确认页）索引与热区坐标")
    parser.add_argument("--config", help="自定义 config.jsonc 路径", default=None)
    parser.add_argument("--serial", help="指定 Android 设备序列号", default=None)
    parser.add_argument("--artist", "--keyword", dest="keyword", help="指定目标表演者/演出名称", default=None)
    parser.add_argument("--city", help="指定目标城市", default=None)
    parser.add_argument("--date", help="指定目标场次日期", default=None)
    parser.add_argument("--date-index", type=int, help="显式指定场次索引（从 0 开始）", default=None)
    parser.add_argument("--price", help="指定目标票档", default=None)
    parser.add_argument("--price-index", type=int, help="显式指定票档索引（从 0 开始）", default=None)
    parser.add_argument("--users", help="可选：传入观演人姓名以记录确认页点击坐标（绝不写入名字到文件）", default=None)
    parser.add_argument("--out", help="自定义校准档案保存路径", default=None)
    args = parser.parse_args(argv)
    try:
        from pathlib import Path

        parsed_users = (
            [u.strip() for u in args.users.replace("，", ",").split(",") if u.strip()]
            if args.users is not None
            else None
        )
        return run_calibrate(
            config_path=args.config,
            serial=args.serial,
            keyword=args.keyword,
            city=args.city,
            date=args.date,
            date_index=args.date_index,
            price=args.price,
            price_index=args.price_index,
            users=parsed_users,
            calibration_path=Path(args.out) if args.out else DEFAULT_CALIBRATION_PATH,
        )
    except KeyboardInterrupt:
        print(INTERRUPT_EXIT_MSG)
        return 130
    except Exception as exc:
        print(f"❌ 校准失败：{exc}", file=sys.stderr)
        return 1


def _parse_int_list(raw: str, flag_name: str) -> list[int]:
    """解析逗号分隔的非负整数列表（兼容中文逗号），非法项抛出中文 ValueError。"""
    parts = [p.strip() for p in raw.replace("，", ",").split(",") if p.strip()]
    out: list[int] = []
    for p in parts:
        try:
            val = int(p)
        except ValueError as exc:
            raise ValueError(f"参数错误：{flag_name} 包含非整数项 '{p}'。") from exc
        if val < 0:
            raise ValueError(f"参数错误：{flag_name} 不能包含负数 {val}。")
        if val not in out:
            out.append(val)
    return out


def main_buy(argv: list[str] | None = None) -> int:
    """手机端极速自动选票与回流票监控主入口。"""
    _ensure_utf8_stdio()
    parser = argparse.ArgumentParser(description="启动大麦 App 手机端极速选票（付款需由本人手工操作）")
    parser.add_argument("--config", help="自定义 config.jsonc 路径", default=None)
    parser.add_argument("--serial", help="覆盖配置中的 device_serial", default=None)
    parser.add_argument("--artist", "--keyword", dest="keyword", help="覆盖目标表演者/演出名称（如 周杰伦）", default=None)
    parser.add_argument("--auto-search", action="store_true", help="从大麦首页自动搜索目标表演者并进入详情页")
    parser.add_argument("--city", help="覆盖目标城市（如 深圳）", default=None)
    parser.add_argument("--date", help="覆盖目标日期/场次（如 2026-12-31）", default=None)
    parser.add_argument("--date-index", type=int, help="覆盖隐藏日期时的场次索引（从 0 开始）", default=None)
    parser.add_argument("--date-indices", help="备选场次索引优先级列表（逗号分隔，如 0,1）", default=None)
    parser.add_argument("--price", help="覆盖目标票档（如 看台680元）", default=None)
    parser.add_argument("--price-index", type=int, help="覆盖票档索引兜底（从 0 开始）", default=None)
    parser.add_argument("--prices", help="备选票档文案优先级列表（逗号分隔，如 看台488元,看台688元）", default=None)
    parser.add_argument("--price-indices", help="备选票档索引优先级列表（逗号分隔，如 0,1,2）", default=None)
    parser.add_argument(
        "--fallback-any-price",
        action="store_true",
        help="当指定的首选与备选票档均缺货时，按当前页可用顺序顺延至任意有票档位",
    )
    parser.add_argument("--users", help="覆盖观演人姓名列表（逗号分隔，如 Attendee1,Attendee2）", default=None)
    parser.add_argument("--dry-run", action="store_true", help="仅演练到选完观演人，不点击提交订单")
    parser.add_argument("--start-time", help="覆盖开抢时间，格式 'YYYY-MM-DD HH:MM:SS'", default=None)
    parser.add_argument("--lead-ms", type=int, help="覆盖定时开抢提前量（毫秒）", default=None)
    parser.add_argument("--no-sync", action="store_true", help="关闭大麦服务器自动对时")
    parser.add_argument("--no-sound", action="store_true", help="关闭滑块、选座与付款提示音")
    parser.add_argument("--watch", action="store_true", help="开启余票/回流票持续监控模式")
    parser.add_argument("--watch-interval", type=float, help="回流监控基础刷新间隔（秒）", default=None)
    parser.add_argument("--watch-minutes", type=float, help="回流监控最长持续分钟数（0 表示不限时）", default=None)
    parser.add_argument(
        "--fixed-watch",
        action="store_true",
        help="关闭三段式智能回流节奏，恢复按固定 watch_interval 轮询（默认启用三段式智能回流）",
    )
    parser.add_argument("--blind-turbo", action="store_true", help="开启路线B盲打极速档：页面就绪后按预校准坐标零中途抓树连击")
    parser.add_argument("--preset-users", action="store_true", help="信任大麦“抢票攻略”已预选观演人，进确认页跳过核对直击提交")
    parser.add_argument("--strict-price", action="store_true", help="强制恢复底部 tv_price 严格回读核价（默认跳过回读立省200~450ms）")
    parser.add_argument("--tap-ms", type=int, help="自定义连续点击基础间隔（毫秒，默认极速50ms / 盲打35ms）", default=None)
    parser.add_argument(
        "--sku-standby",
        action="store_true",
        help="可选：开启选票页零点守点刷新模式（默认关闭，推荐停在详情页零点瞬击）：停在选票页等待倒计时，到点原地触发刷新秒选确认；超时自动退回详情页兜底",
    )
    parser.add_argument(
        "--no-sku-standby",
        action="store_true",
        help="显式关闭选票页守点刷新模式（默认已关闭），停在详情页点击购买进入选票页",
    )
    parser.add_argument(
        "--standby-fallback-ms",
        type=int,
        help="选票页守点原地刷新超时回退详情页阈值（毫秒，默认 600）",
        default=None,
    )
    parser.add_argument(
        "--stay-on-confirm",
        action="store_true",
        help="确认页坚守回流模式：停留在“确认购买”页绝不按返回退出，补齐观演人后按温和间隔持续提交直到进入付款页",
    )
    parser.add_argument("--calibration-file", help="指定预校准档案文件路径", default=None)
    parser.add_argument(
        "--log-file",
        help="同时将完整运行日志以 UTF-8 写入指定文件（替代 PowerShell Tee-Object，彻底避免乱码）",
        default=None,
    )
    args = parser.parse_args(argv)

    log_fp: TextIO | None = None
    orig_stdout, orig_stderr = sys.stdout, sys.stderr
    try:
        if args.log_file:
            log_path = Path(args.log_file)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_fp = log_path.open("w", encoding="utf-8", errors="replace", buffering=1)
            sys.stdout = _TeeTextIO(orig_stdout, log_fp)  # type: ignore[assignment]
            sys.stderr = _TeeTextIO(orig_stderr, log_fp)  # type: ignore[assignment]

        cfg = load_config(args.config)
        orig_kw, orig_city, orig_date, orig_price = cfg.keyword, cfg.city, cfg.date, cfg.price
        switched_show = (
            (args.keyword is not None and args.keyword.strip() != orig_kw)
            or (args.city is not None and args.city.strip() != orig_city)
        )
        # 切换演出或覆盖日期/票档但命令行未显式指定索引时，自动清空 config.jsonc 遗留旧索引防串用
        if (
            args.date_index is None
            and args.date_indices is None
            and (switched_show or (args.date is not None and args.date.strip() != orig_date))
        ):
            cfg.date_index = None
        if (
            args.price_index is None
            and args.price_indices is None
            and (switched_show or (args.price is not None and args.price.strip() != orig_price))
        ):
            cfg.price_index = None

        if args.serial:
            cfg.device_serial = args.serial
        if args.keyword is not None:
            cfg.keyword = args.keyword.strip()
        if args.auto_search:
            cfg.auto_navigate_from_home = True
        if args.city is not None:
            cfg.city = args.city.strip()
        if args.date is not None:
            cfg.date = args.date.strip()
        if args.date_index is not None:
            cfg.date_index = args.date_index
        if args.date_indices is not None:
            parsed_d_indices = _parse_int_list(args.date_indices, "--date-indices")
            cfg.date_indices = parsed_d_indices
            if args.date_index is None and parsed_d_indices:
                cfg.date_index = parsed_d_indices[0]
        if args.price is not None:
            cfg.price = args.price.strip()
        if args.price_index is not None:
            cfg.price_index = args.price_index
        if args.prices is not None:
            parsed_prices = [p.strip() for p in args.prices.replace("，", ",").split(",") if p.strip()]
            cfg.prices = parsed_prices
            if args.price is None and parsed_prices:
                cfg.price = parsed_prices[0]
        if args.price_indices is not None:
            parsed_p_indices = _parse_int_list(args.price_indices, "--price-indices")
            cfg.price_indices = parsed_p_indices
            if args.price_index is None and parsed_p_indices:
                cfg.price_index = parsed_p_indices[0]
        if args.fallback_any_price:
            cfg.fallback_any_price = True
        if args.users is not None:
            parsed_users = [u.strip() for u in args.users.replace("，", ",").split(",") if u.strip()]
            cfg.users = parsed_users
        if args.dry_run:
            cfg.dry_run = True
        if args.start_time is not None:
            cfg.start_time = args.start_time.strip() or None
        if args.lead_ms is not None:
            cfg.lead_time_ms = args.lead_ms
            cfg.lead_time_explicit = True
        if args.no_sync:
            cfg.sync_server_time = False
        if args.no_sound:
            cfg.sound_alert = False
        if args.watch:
            cfg.watch_mode = True
        if args.watch_interval is not None:
            cfg.watch_interval_sec = args.watch_interval
        if args.watch_minutes is not None:
            cfg.watch_max_minutes = args.watch_minutes
        if args.fixed_watch:
            cfg.smart_watch_phases = False
        if args.blind_turbo:
            cfg.blind_turbo = True
        if args.preset_users:
            cfg.preset_users = True
        if args.strict_price:
            cfg.strict_price_verify = True
        if args.tap_ms is not None:
            cfg.min_tap_interval_ms = args.tap_ms
            cfg.blind_tap_interval_ms = args.tap_ms
        if args.sku_standby:
            cfg.sku_standby = True
        if args.no_sku_standby:
            cfg.sku_standby = False
        if args.standby_fallback_ms is not None:
            cfg.sku_standby_fallback_ms = args.standby_fallback_ms
        if args.stay_on_confirm:
            cfg.stay_on_confirm = True
            cfg.watch_mode = True
            cfg.sku_standby = False
        if args.calibration_file is not None:
            cfg.calibration_path = args.calibration_file
        cfg.validate()

        mode_label = "盲打极速档" if cfg.blind_turbo else ("极速流水线" if cfg.turbo_mode else "标准模式")
        standby_label = f"开启(兜底{cfg.sku_standby_fallback_ms}ms)" if cfg.sku_standby else "关闭"
        stay_label = " | 确认页坚守=开启" if cfg.stay_on_confirm else ""
        fallback_parts: list[str] = []
        if len(cfg.effective_date_indices) > 1:
            fallback_parts.append(f"场次顺延={','.join(str(i) for i in cfg.effective_date_indices)}")
        if len(cfg.effective_price_indices) > 1:
            fallback_parts.append(f"票档顺延={','.join(str(i) for i in cfg.effective_price_indices)}")
        elif len(cfg.effective_prices) > 1:
            fallback_parts.append(f"备选票档={','.join(cfg.effective_prices)}")
        if cfg.fallback_any_price:
            fallback_parts.append("缺货任选=开启")
        fallback_label = (" | " + " | ".join(fallback_parts)) if fallback_parts else ""
        print(
            f"🎫 任务配置：表演者={cfg.keyword or '(当前打开的演出)'} | 城市={cfg.city or '不限'} | "
            f"日期={cfg.date or '不限'} | 票档={cfg.price or f'index={cfg.price_index}'} | "
            f"观演人={','.join(cfg.users)} ({cfg.effective_ticket_count}张) | "
            f"模式={mode_label} | 选票守点={standby_label} | 预选观演人={'开启' if cfg.preset_users else '关闭'} | "
            f"严格核价={'开启' if cfg.strict_price_verify else '关闭'} | "
            f"回流监控={'开启' if cfg.watch_mode else '关闭'} | "
            f"演练模式={'是' if cfg.dry_run else '否'}{stay_label}{fallback_label}"
        )
        if cfg.start_time:
            print(
                f"⏰ 定时开抢：{cfg.start_time} | 服务器校时={'开启' if cfg.sync_server_time else '关闭'} | "
                f"提前量={cfg.lead_time_ms}ms"
            )
        if (
            len(cfg.effective_prices) <= 1
            and len(cfg.effective_price_indices) <= 1
            and not cfg.fallback_any_price
        ):
            print(
                "💡 策略提示：当前仅设单一票档且未启用顺延；热门场次建议用 `--prices` 增加 1~2 个中档备选或加 `--fallback-any-price` 提高中签率。"
            )
        bot = DamaiU2Bot(cfg)
        result = bot.run()
        return 0 if result.is_terminal_success else 1
    except KeyboardInterrupt:
        print(INTERRUPT_EXIT_MSG)
        return 130
    except Exception as exc:
        print(f"❌ 启动失败：{exc}", file=sys.stderr)
        return 1
    finally:
        if log_fp is not None:
            try:
                sys.stdout.flush()
                sys.stderr.flush()
            except Exception:
                pass
            sys.stdout = orig_stdout
            sys.stderr = orig_stderr
            try:
                log_fp.close()
            except Exception:
                pass


def main_assist(argv: list[str] | None = None) -> int:
    """零 ADB 注入纯人工赛前只读体检入口（不含语音倒计时）。"""
    _ensure_utf8_stdio()
    parser = argparse.ArgumentParser(
        description="执行大麦零 ADB 注入赛前只读体检（校准对时、网络XQUIC、UI焦点与配置策略）"
    )
    parser.add_argument("--config", help="自定义 config.jsonc 路径", default=None)
    parser.add_argument("--serial", help="指定 Android 设备序列号", default=None)
    parser.add_argument("--artist", "--keyword", dest="keyword", help="覆盖检查的目标表演者/演出名称", default=None)
    parser.add_argument("--city", help="覆盖检查的目标城市", default=None)
    parser.add_argument("--date", help="覆盖检查的目标日期", default=None)
    parser.add_argument("--price", help="覆盖检查的目标票档", default=None)
    parser.add_argument("--prices", help="覆盖检查的备选票档列表（逗号分隔）", default=None)
    parser.add_argument("--users", help="覆盖检查的观演人列表（逗号分隔）", default=None)
    parser.add_argument("--no-ui-probe", action="store_true", help="跳过当前大麦页面层级只读核查")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出结构化体检结果")
    args = parser.parse_args(argv)
    try:
        parsed_prices = (
            [p.strip() for p in args.prices.replace("，", ",").split(",") if p.strip()]
            if args.prices is not None
            else None
        )
        parsed_users = (
            [u.strip() for u in args.users.replace("，", ",").split(",") if u.strip()]
            if args.users is not None
            else None
        )
        report = run_preflight_assist(
            config_path=args.config,
            serial=args.serial,
            keyword=args.keyword,
            city=args.city,
            date=args.date,
            price=args.price,
            prices=parsed_prices,
            users=parsed_users,
            probe_ui=not args.no_ui_probe,
        )
        if args.json:
            print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        else:
            print(format_assist_report(report))
        return 1 if report.has_fail else 0
    except KeyboardInterrupt:
        print(INTERRUPT_EXIT_MSG)
        return 130
    except Exception as exc:
        print(f"❌ 赛前体检异常：{exc}", file=sys.stderr)
        return 1
