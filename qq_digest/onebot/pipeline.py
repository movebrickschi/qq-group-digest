"""Summarize from OneBot message store."""

from __future__ import annotations

import json
import time
from pathlib import Path

from rich.markup import escape
from rich.progress import Progress, SpinnerColumn, TextColumn

from ..config import AppConfig
from ..llm_health import ensure_llm_ready
from ..report import write_report
from ..summarize import summarize_group
from ..ui import console
from .store import MessageStore


def run_onebot_once(cfg: AppConfig) -> Path | None:
    console.rule("[bold]OneBot 群聊摘要[/bold]")
    console.print(f"消息库: {cfg.onebot.db_path}")
    console.print(f"回看: {cfg.lookback_hours}h")

    # 与本地流水线同一条理由：模型后端不通就当场说清楚，别扫完库再交一份空报告。
    # 排在打开消息库之前——不通的话连库都不必碰。
    health = ensure_llm_ready(cfg.llm)
    console.print(f"摘要后端: {escape(health.detail)}")

    store = MessageStore(cfg.onebot.db_path)
    stats = store.stats()
    console.print(f"库内消息: {stats['messages']} / 群: {stats['groups']}")

    by_group = store.fetch_group_messages(
        lookback_hours=cfg.lookback_hours,
        whitelist=cfg.group_whitelist,
        max_per_group=cfg.max_messages_per_group,
    )
    console.print(f"时间窗内活跃群: {len(by_group)}")

    digests = []
    skipped: list[tuple[str, str, int]] = []
    items = sorted(by_group.items(), key=lambda kv: len(kv[1]), reverse=True)
    # 整轮固定一份提示词：用户在控制台改词时可能正好有一轮在跑，逐群现取会让同一份
    # 报告里前后几个群按不同的要求总结。
    template = cfg.summary.prompt

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        console=console,
    ) as progress:
        task = progress.add_task("总结中…", total=len(items) or 1)
        for gid, msgs in items:
            gname = msgs[0].group_name if msgs else gid
            if len(msgs) < cfg.min_messages_to_summarize:
                skipped.append((gname, gid, len(msgs)))
                progress.advance(task)
                continue
            progress.update(task, description=f"总结 {gname}（{len(msgs)} 条）")
            try:
                digests.append(
                    summarize_group(gid, gname, msgs, cfg.llm, template=template)
                )
            except Exception as e:
                console.print(f"[red]总结失败 {gname}: {e}[/red]")
            progress.advance(task)

    report = write_report(
        digests,
        cfg.paths.reports_dir,
        lookback_hours=cfg.lookback_hours,
        skipped=skipped,
    )
    _update_state(cfg.paths.state_file, report, len(digests), source="onebot")
    console.print(f"[green]报告已写入[/green] {report}")
    return report


def print_status(cfg: AppConfig) -> None:
    store = MessageStore(cfg.onebot.db_path)
    stats = store.stats()
    console.print(f"db: {cfg.onebot.db_path}")
    console.print(f"messages: {stats['messages']}")
    console.print(f"groups: {stats['groups']}")
    latest = stats["latest_timestamp_ms"]
    if latest:
        console.print(
            f"latest: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(latest / 1000))}"
        )
    else:
        console.print("latest: (empty)")
    console.print(f"mode: {cfg.onebot.mode}")
    console.print(f"listen: {cfg.onebot.host}:{cfg.onebot.port}{cfg.onebot.path}")
    if cfg.onebot.mode == "ws":
        console.print(f"url: {cfg.onebot.url}")


def _update_state(
    state_file: Path, report: Path, count: int, *, source: str
) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state = {
        "last_run_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "last_report": str(report),
        "groups_summarized": count,
        "source": source,
    }
    state_file.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
