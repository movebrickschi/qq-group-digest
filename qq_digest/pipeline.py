"""End-to-end digest pipeline."""

from __future__ import annotations

import json
import time
from pathlib import Path

from rich.markup import escape
from rich.progress import Progress, SpinnerColumn, TextColumn

from .config import AppConfig
from .decrypt import ensure_decrypted
from .llm_health import ensure_llm_ready
from .messages import fetch_group_messages, inspect_db, load_group_names, since_ms_from_hours
from .report import write_report
from .summarize import summarize_group
from .ui import console


def run_once(cfg: AppConfig, *, force_decrypt: bool | None = None) -> Path | None:
    if not cfg.qq_uin:
        raise ValueError("config.yaml 中未设置 qq_uin")

    console.rule("[bold]QQ 群聊摘要[/bold]")
    console.print(f"账号: {cfg.qq_uin}")
    console.print(f"数据库目录: {cfg.nt_db_dir}")
    console.print(f"回看: {cfg.lookback_hours}h | 间隔配置: {cfg.scan_interval_minutes} 分钟")

    # 后端自检放在解密之前：解密要花几十秒，而模型这一路不通的话它们做的全是无用功，
    # 最后只落一份一个群都没有的空报告——「总结不出来内容」正是这么来的。抛出的
    # LlmUnavailableError 由 JobRunner 记成本轮失败，原因会显示在控制台状态行上。
    health = ensure_llm_ready(cfg.llm)
    console.print(f"摘要后端: {escape(health.detail)}")

    force = cfg.decrypt.force if force_decrypt is None else force_decrypt
    result = ensure_decrypted(
        nt_db_dir=cfg.nt_db_dir,
        output_dir=cfg.account_decrypted_dir,
        databases=cfg.decrypt.databases,
        force=force,
        key_cache_path=cfg.account_decrypted_dir / "key_map.json",
    )

    nt_msg = cfg.account_decrypted_dir / "nt_msg.db"
    group_info = cfg.account_decrypted_dir / "group_info.db"
    if not nt_msg.is_file():
        raise FileNotFoundError("解密后未找到 nt_msg.db")

    group_names = load_group_names(group_info if group_info.is_file() else None)
    since_ms = since_ms_from_hours(cfg.lookback_hours)
    by_group = fetch_group_messages(
        nt_msg,
        since_ms=since_ms,
        group_names=group_names,
        whitelist=cfg.group_whitelist,
        max_per_group=cfg.max_messages_per_group,
    )

    console.print(f"活跃群数: {len(by_group)}")
    digests = []
    skipped: list[tuple[str, str, int]] = []
    # 整轮固定一份提示词：用户在控制台改词时可能正好有一轮在跑，逐群现取会让同一份
    # 报告里前后几个群按不同的要求总结。
    template = cfg.summary.prompt

    items = sorted(by_group.items(), key=lambda kv: len(kv[1]), reverse=True)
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
    _update_state(cfg.paths.state_file, report, len(digests))
    console.print(f"[green]报告已写入[/green] {report}")
    return report


def inspect(cfg: AppConfig) -> None:
    force = True
    ensure_decrypted(
        nt_db_dir=cfg.nt_db_dir,
        output_dir=cfg.account_decrypted_dir,
        databases=cfg.decrypt.databases,
        force=force,
        key_cache_path=cfg.account_decrypted_dir / "key_map.json",
    )
    for name in cfg.decrypt.databases:
        path = cfg.account_decrypted_dir / name
        if path.is_file():
            console.print(inspect_db(path))
            console.print()


def _update_state(state_file: Path, report: Path, count: int) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state = {
        "last_run_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "last_report": str(report),
        "groups_summarized": count,
    }
    state_file.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
