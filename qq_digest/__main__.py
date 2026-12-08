"""CLI entry: python -m qq_digest …

定时相关的装配（任务 12.1、12.2、12.3）分三条路径，彼此刻意不一样：

- ``web``：调度器与闸门在 ``web.py::serve_web`` 里装配（任务 10.4 已完成），本文件只
  转调，不重复装配一遍——两处各装一份就会有两个调度源（需求 10.7）。
- ``onebot serve --with-digest``：由 ``DigestScheduler`` 接管（design.md 决策 D7），
  老的 ``onebot-digest`` job 与手写 ``BackgroundScheduler`` 不再存在（需求 10.5、10.6）。
- ``serve``：**完全不读** ``schedule`` 段落（决策 D6），只在检测到段落时多提示一行
  （需求 10.4）。它的 ``BlockingScheduler`` + job id ``digest`` + ``--interval`` 优先级
  与升级前逐字一致。
"""

from __future__ import annotations

import argparse
import dataclasses
import sys
from collections.abc import Callable
from pathlib import Path

from apscheduler.schedulers.blocking import BlockingScheduler
from rich.markup import escape

from .config import ROOT, load_config
from .jobs import TRIGGER_MANUAL, JobRunner, get_runner
from .llm_health import LlmUnavailableError
from .onebot.bridge import serve_onebot
from .onebot.pipeline import print_status, run_onebot_once
from .pipeline import inspect, run_once
from .schedule import (
    MODES,
    DigestScheduler,
    ScheduleConfig,
    SchedulerError,
    format_hhmm,
    load_schedule_from_app,
)
from .ui import console
from .web import serve_web, start_web_server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="扫描本地 QQ 群聊并生成摘要")
    parser.add_argument(
        "-c",
        "--config",
        type=Path,
        default=ROOT / "config.yaml",
        help="配置文件路径",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_once = sub.add_parser("once", help="立即扫本地库并总结一次")
    p_once.add_argument("--force-decrypt", action="store_true", help="强制重新解密")

    p_serve = sub.add_parser("serve", help="按配置间隔循环扫本地库总结")
    p_serve.add_argument(
        "--interval",
        type=int,
        default=None,
        help="覆盖配置中的扫描间隔（分钟）",
    )
    p_serve.add_argument("--force-decrypt", action="store_true")
    p_serve.add_argument(
        "--run-immediately",
        action="store_true",
        help="启动后立刻跑一轮，再进入定时",
    )

    sub.add_parser("inspect", help="解密并打印数据库表结构（调试用）")
    sub.add_parser("paths", help="显示当前解析到的路径")
    sub.add_parser(
        "desktop-runtime",
        help="运行供 Electron 监督的本机 sidecar",
    )
    sub.add_parser(
        "desktop-setup",
        help="执行供 Electron 首次启动向导使用的一次性 setup 请求",
    )

    p_onebot = sub.add_parser("onebot", help="NapCat / OneBot v11 接入")
    onebot_sub = p_onebot.add_subparsers(dest="onebot_command", required=True)

    p_ob_serve = onebot_sub.add_parser(
        "serve",
        help="接收 OneBot 事件并入库（反向 WS / 正向 WS / HTTP）",
    )
    p_ob_serve.add_argument(
        "--with-digest",
        action="store_true",
        help=(
            "同时定时总结：有 config.yaml 的 schedule 段落按段落，"
            "否则按 onebot.digest_interval_minutes"
        ),
    )
    p_ob_serve.add_argument(
        "--digest-now",
        action="store_true",
        help="启动时立刻总结一轮（需配合 --with-digest）",
    )
    p_ob_serve.add_argument(
        "--web",
        action="store_true",
        help="同时打开 Web 控制台（可点击总结）",
    )

    onebot_sub.add_parser("once", help="从 OneBot 消息库总结一次")
    onebot_sub.add_parser("status", help="查看 OneBot 消息库状态")

    p_web = sub.add_parser("web", help="打开 Web 控制台（点击总结）")
    p_web.add_argument(
        "--no-browser",
        action="store_true",
        help="不自动打开浏览器",
    )

    args = parser.parse_args(argv)
    if args.command == "desktop-runtime":
        from .desktop.runtime import run_desktop_runtime

        return run_desktop_runtime()
    if args.command == "desktop-setup":
        from .desktop.setup import run_desktop_setup

        return run_desktop_setup()

    cfg = load_config(args.config)

    if args.command == "paths":
        console.print(f"config: {args.config}")
        console.print(f"qq_uin: {cfg.qq_uin}")
        console.print(f"nt_db_dir: {cfg.nt_db_dir} (exists={cfg.nt_db_dir.is_dir()})")
        console.print(f"decrypted: {cfg.account_decrypted_dir}")
        console.print(f"reports: {cfg.paths.reports_dir}")
        console.print(f"interval: {cfg.scan_interval_minutes} minutes")
        console.print(f"llm: {cfg.llm.provider} / {cfg.llm.active_model}")
        console.print(f"ollama: {cfg.ollama.base_url} / {cfg.ollama.model}")
        console.print(f"onebot.mode: {cfg.onebot.mode}")
        console.print(f"onebot.db: {cfg.onebot.db_path}")
        console.print(
            f"onebot.listen: ws://{cfg.onebot.host}:{cfg.onebot.port}{cfg.onebot.path}"
        )
        return 0

    if args.command == "inspect":
        inspect(cfg)
        return 0

    if args.command == "once":
        return _run_pipeline(
            lambda: run_once(cfg, force_decrypt=args.force_decrypt or None)
        )

    if args.command == "serve":
        interval = args.interval or cfg.scan_interval_minutes
        if interval < 1:
            console.print("[red]间隔必须 >= 1 分钟[/red]")
            return 1
        cfg.scan_interval_minutes = interval

        # 决策 D6：本路径**不读** schedule 段落。上面那条优先级链
        # （--interval → DIGEST_INTERVAL_MINUTES → scan_interval_minutes，需求 10.4）
        # 与 BlockingScheduler、job id `digest` 都保持升级前的样子，一个字都没改。
        #
        # 只加一行提示：段落存在说明用户已经在配定时了，而 serve 看不见它，不说清楚就会
        # 得到「我明明配了 mode: daily，怎么还是按分钟跑」这种困惑。提示放在
        # --run-immediately 之前打印，否则要等一整轮摘要跑完才看得到。
        if cfg.schedule_raw is not None:
            console.print(
                "[yellow]提示[/yellow] serve 不读 config.yaml 的 schedule 段落，"
                f"本次仍按每 {interval} 分钟扫本地库；"
                "要用定时设置（每天钟点 / Web 控制台改设置）请改用 "
                "python -m qq_digest web 或 python -m qq_digest onebot serve --with-digest。"
            )

        def job() -> None:
            try:
                run_once(cfg, force_decrypt=args.force_decrypt or None)
            except Exception as e:
                console.print(f"[red]本轮失败: {e}[/red]")

        if args.run_immediately:
            job()

        scheduler = BlockingScheduler()
        scheduler.add_job(job, "interval", minutes=interval, id="digest")
        console.print(f"已启动定时任务：每 {interval} 分钟扫库一次。Ctrl+C 退出。")
        try:
            scheduler.start()
        except (KeyboardInterrupt, SystemExit):
            console.print("已停止")
        return 0

    if args.command == "web":
        serve_web(
            cfg,
            open_browser=not args.no_browser and cfg.web.open_browser,
            config_path=args.config,
        )
        return 0

    if args.command == "onebot":
        return _run_onebot(cfg, args)

    return 1


#: 后端不可用时的退出码。与 1（参数 / 配置不对）分开：调用方脚本据此能判断
#: 「配置没错，是 Ollama 没起」，重试或提示用户去启动，而不是去改配置。
EXIT_LLM_UNAVAILABLE = 2


def _run_pipeline(pipeline: Callable[[], Path | None]) -> int:
    """跑一轮摘要。后端不可用时只留一行红字，不甩一段 traceback。

    这一路的用户是在终端里敲 ``once`` 的人：一段 Python 调用栈对他毫无用处，他要看的
    就是「Ollama 没启动，去启动它」这一句。其余异常照旧向上抛——那些是真的 bug。
    """
    try:
        pipeline()
    except LlmUnavailableError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        return EXIT_LLM_UNAVAILABLE
    return 0


def _digest_plan_text(schedule: ScheduleConfig) -> str:
    """把定时计划说成一句人话，用于 ``onebot serve --with-digest`` 的启动提示。

    ``interval`` 模式的说法与升级前逐字相同（``每 N 分钟``）；``daily`` 模式列出全部
    时间点（``每天 09:00、21:00``）。``daily`` 的 ``times`` 必然非空——校验器不放过空列表
    （需求 1.6），而兜底配置是 ``interval`` 模式。
    """
    if schedule.mode == MODES[1]:  # daily
        return "每天 " + "、".join(format_hhmm(value) for value in schedule.times)
    return f"每 {schedule.interval_minutes} 分钟"


def _run_onebot(cfg, args) -> int:
    if args.onebot_command == "status":
        print_status(cfg)
        return 0

    if args.onebot_command == "once":
        return _run_pipeline(lambda: run_onebot_once(cfg))

    if args.onebot_command == "serve":
        runner: JobRunner | None = None
        scheduler: DigestScheduler | None = None

        if args.with_digest:
            # 需求 10.5：有 schedule 段落就按段落注册（可能是 daily 多时间点）。
            # 需求 10.6：没有段落时 load_schedule_from_app 给出的正是
            # default_schedule(onebot.digest_interval_minutes)——interval 模式、onebot
            # 源、周期取 digest_interval_minutes，也就是升级前那一个触发器。段落写坏时
            # 走的是同一份兜底配置，加载器已经打过一行红字（需求 10.1 的口径）。
            schedule, errors = load_schedule_from_app(cfg)

            # --with-digest 本身就是「启用」信号，覆盖段落里的 enabled: false
            # （design.md「各启动路径的行为对照」）。用户在命令行明说要定时总结，不该
            # 因为文件里那一行还是 false 就什么都不做。
            schedule = dataclasses.replace(schedule, enabled=True)

            if schedule.mode == MODES[0] and schedule.interval_minutes < 1:
                # 只有兜底那条路径够得着这里：段落合法时 interval 模式的下界已由
                # validate_schedule 拦掉（需求 1.5），daily 模式根本不看这个字段。
                # 也就是说这条检查等价于升级前 `interval < 1` 的那一条，文案照旧。
                # 少了它，IntervalTrigger(minutes=0) 会被调度库悄悄改成「每秒一轮」。
                console.print("[red]onebot.digest_interval_minutes 必须 >= 1[/red]")
                return 1

            # 一个进程一个闸门：这里拿到的 JobRunner 与 Web 控制台
            # （start_web_server 的默认值也是 get_runner(cfg)）是同一个实例，于是定时
            # 触发与页面上的「开始总结」不可能同时跑（需求 7.2，决策 D7 顺带修掉的
            # 既有缺陷）。fire 按位置参数调用，转成 run_blocking 的关键字参数。
            runner = get_runner(cfg)
            scheduler = DigestScheduler(
                schedule,
                # 闭包读的是本分支里刚赋过值的 runner，之后不会被改写；只有本分支会
                # 构造 DigestScheduler，所以回调里它必然不是 None。
                fire=lambda source: runner.run_blocking(source=source),
                errors=errors,
            )
            try:
                # 无条件 start()：enabled 已被置真，这一步会注册触发器并按 catch_up
                # 决定是否补跑一轮（需求 11.5）；--web 时后续 PUT 的启停也依赖底层
                # 调度器已经在跑（否则 job 只挂成 pending、算不出下次执行时间）。
                scheduler.start()
            except SchedulerError as exc:
                # 与 web.py::_build_scheduler 同一取舍：注册失败只留一行红字，消息接收
                # 照常跑起来。--web 时用户还能在页面上改设置重试；把整个进程弄挂反而
                # 让「接收入库」这件更要紧的事一起停了。
                #
                # 原因来自调度库的异常，可能带方括号，rich 会拿它当标记解析并抛错——
                # 固定文案用标记、动态部分先 escape（与 jobs.py / schedule.py 的做法一致）。
                console.print(f"[red]{escape(str(exc))}[/red]")
            else:
                console.print(
                    f"已启用定时总结：{_digest_plan_text(schedule)}。Ctrl+C 退出。"
                )

            if args.digest_now:
                # 语义与升级前相同（启动即跑一轮、不阻塞接入），只是改为经闸门发起：
                # 与 catch_up 补跑或页面点击撞上时会被拒掉，而不是两轮同时写 latest.md。
                result = runner.trigger_async(
                    source=schedule.source,
                    trigger=TRIGGER_MANUAL,
                )
                if not result.get("ok"):
                    console.print(f"[yellow]{result.get('error')}[/yellow]")

        web_server = None
        if args.web:
            # 把上面那两份实例传进去，Web、调度器、JobRunner 就是同一份（design.md
            # 「各启动路径的行为对照」）。不带 --with-digest 时两者都是 None，
            # start_web_server 走自己的默认装配，行为与升级前一致。
            web_server = start_web_server(
                cfg,
                open_browser=cfg.web.open_browser,
                background=True,
                runner=runner,
                scheduler=scheduler,
                config_path=args.config,
            )

        try:
            serve_onebot(cfg)
        finally:
            if scheduler is not None:
                scheduler.shutdown(wait=False)
            if web_server is not None:
                web_server.shutdown()
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
