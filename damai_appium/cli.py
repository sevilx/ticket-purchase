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
import sys

from damai_appium.bot import DamaiU2Bot
from damai_appium.clock import ServerClock
from damai_appium.config import load_config
from damai_appium.inspector import run_env_check, run_inspect

INTERRUPT_EXIT_MSG = "\n🛑 已收到中断指令（Ctrl+C），程序已安全退出（未修改手机任何设置，大麦 App 保持原样）。"


def main_check(argv: list[str] | None = None) -> int:
    """环境体检入口。"""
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


def main_buy(argv: list[str] | None = None) -> int:
    """手机端极速自动选票与回流票监控主入口。"""
    parser = argparse.ArgumentParser(description="启动大麦 App 手机端极速选票（付款需由本人手工操作）")
    parser.add_argument("--config", help="自定义 config.jsonc 路径", default=None)
    parser.add_argument("--serial", help="覆盖配置中的 device_serial", default=None)
    parser.add_argument("--artist", "--keyword", dest="keyword", help="覆盖目标表演者/演出名称（如 周杰伦）", default=None)
    parser.add_argument("--auto-search", action="store_true", help="从大麦首页自动搜索目标表演者并进入详情页")
    parser.add_argument("--city", help="覆盖目标城市（如 深圳）", default=None)
    parser.add_argument("--date", help="覆盖目标日期/场次（如 2026-12-31）", default=None)
    parser.add_argument("--date-index", type=int, help="覆盖隐藏日期时的场次索引（从 0 开始）", default=None)
    parser.add_argument("--price", help="覆盖目标票档（如 看台680元）", default=None)
    parser.add_argument("--price-index", type=int, help="覆盖票档索引兜底（从 0 开始）", default=None)
    parser.add_argument("--users", help="覆盖观演人姓名列表（逗号分隔，如 Attendee1,Attendee2）", default=None)
    parser.add_argument("--dry-run", action="store_true", help="仅演练到选完观演人，不点击提交订单")
    parser.add_argument("--start-time", help="覆盖开抢时间，格式 'YYYY-MM-DD HH:MM:SS'", default=None)
    parser.add_argument("--lead-ms", type=int, help="覆盖定时开抢提前量（毫秒）", default=None)
    parser.add_argument("--no-sync", action="store_true", help="关闭大麦服务器自动对时")
    parser.add_argument("--no-sound", action="store_true", help="关闭滑块、选座与付款提示音")
    parser.add_argument("--watch", action="store_true", help="开启余票/回流票持续监控模式")
    parser.add_argument("--watch-interval", type=float, help="回流监控基础刷新间隔（秒）", default=None)
    parser.add_argument("--watch-minutes", type=float, help="回流监控最长持续分钟数（0 表示不限时）", default=None)
    args = parser.parse_args(argv)

    try:
        cfg = load_config(args.config)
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
        if args.price is not None:
            cfg.price = args.price.strip()
        if args.price_index is not None:
            cfg.price_index = args.price_index
        if args.users is not None:
            parsed_users = [u.strip() for u in args.users.replace("，", ",").split(",") if u.strip()]
            cfg.users = parsed_users
        if args.dry_run:
            cfg.dry_run = True
        if args.start_time is not None:
            cfg.start_time = args.start_time.strip() or None
        if args.lead_ms is not None:
            cfg.lead_time_ms = args.lead_ms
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
        cfg.validate()

        print(
            f"🎫 任务配置：表演者={cfg.keyword or '(当前打开的演出)'} | 城市={cfg.city or '不限'} | "
            f"日期={cfg.date or '不限'} | 票档={cfg.price or f'index={cfg.price_index}'} | "
            f"观演人={','.join(cfg.users)} ({cfg.effective_ticket_count}张) | "
            f"极速模式={'开启' if cfg.turbo_mode else '关闭'} | "
            f"回流监控={'开启' if cfg.watch_mode else '关闭'} | "
            f"演练模式={'是' if cfg.dry_run else '否'}"
        )
        if cfg.start_time:
            print(
                f"⏰ 定时开抢：{cfg.start_time} | 服务器校时={'开启' if cfg.sync_server_time else '关闭'} | "
                f"提前量={cfg.lead_time_ms}ms"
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
