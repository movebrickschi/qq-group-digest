"""Local web console: view status and click to summarize."""

from __future__ import annotations

import html
import json
import re
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

# DEFAULT_CONFIG_PATH 刻意通过模块属性读取（``_config.DEFAULT_CONFIG_PATH``）而不是
# ``from .config import DEFAULT_CONFIG_PATH``：写回走 ``write_schedule_section(section)``
# 的默认参数，那边也是在调用时读同一个模块属性。两处都晚绑定，才不会出现「展示的路径」
# 与「实际写入的路径」不一致（测试把它指到 tmp_path 时尤其明显）。
from . import config as _config
from .config import (
    SUMMARY_KEY,
    AppConfig,
    ConfigWriteError,
    read_config_values,
    write_config_section,
    write_config_values,
    write_schedule_section,
)
from .jobs import TRIGGER_MANUAL, JobRunner, get_runner, trigger_label
from .llm_health import check_llm
from .onebot.store import MessageStore
from .schedule import (
    DigestScheduler,
    SchedulerError,
    load_schedule_from_app,
    to_api_payload,
    to_yaml_section,
    validate_schedule,
)
from .settings import (
    about_payload,
    apply_llm,
    apply_scope,
    llm_payload,
    scope_payload,
    stored_api_key,
    validate_llm,
    validate_llm_probe,
    validate_scope,
)
from .summarize import (
    DEFAULT_PROMPT,
    MAX_PROMPT_CHARS,
    PROMPT_FIELDS,
    REQUIRED_PROMPT_FIELDS,
    validate_prompt,
)
from .ui import console
from .web_assets import read_app_css, read_app_js, render_index


# --------------------------------------------------------------------------- #
# 请求体与文案常量（design.md「组件与接口 → 8. Web API」）
# --------------------------------------------------------------------------- #
#
# 面向用户的中文文案一律在 Python 侧定义：需求 5.5、6.2、6.4、6.5 规定的是具体字样，
# 放在这里才能被测试直接断言，也不让中文业务语义散落进前端 JS 字符串
# （design.md「错误处理 → 错误信息的语言与位置」）。

#: ``PUT`` 请求体的字节上限。超过即拒，避免一个超大请求体占住内存。
MAX_BODY_BYTES = 64 * 1024

#: 请求体不是合法 JSON 对象（需求 5.5）。
#:
#: ``Content-Length`` 缺失/非法、解码失败、``json.loads`` 失败、解析结果不是对象——
#: 五种情形共用这一句。刻意不为协议层细节另造文案：用户能做的动作只有「把请求体改成
#: 一个 JSON 对象」，多几句他看不懂的区分没有价值（design.md「请求体读取」）。
ERR_BODY_NOT_OBJECT = "请求体必须是 JSON 对象"

#: 请求体超过 :data:`MAX_BODY_BYTES`。上限由常量算出，改常量不会让文案漂移。
ERR_BODY_TOO_LARGE = f"请求体过大（上限 {MAX_BODY_BYTES // 1024} KiB）"

#: ``PUT /api/schedule`` 校验失败时的概要（逐字段信息另在响应体的 ``errors`` 里，需求 5.4）。
ERR_INVALID_SCHEDULE = "定时设置有误"

#: ``PUT /api/prompt`` 校验失败时的概要（逐条原因另在响应体的 ``errors`` 里）。
ERR_INVALID_PROMPT = "总结提示词有误"

#: ``PUT /api/prompt`` 的 ``prompt`` 不是字符串。与上一条分开：这不是内容问题，
#: 页面上没有能让用户改的地方，只可能是调用方把请求体拼错了。
ERR_PROMPT_NOT_STRING = "prompt 必须是字符串"

#: ``PUT /api/summary-scope`` 校验失败时的概要（逐字段原因另在 ``errors`` 里）。
ERR_INVALID_SCOPE = "摘要范围有误"

#: ``PUT /api/llm`` 校验失败时的概要（逐字段原因另在 ``errors`` 里）。
ERR_INVALID_LLM = "模型后端设置有误"

#: ``POST /api/llm/health`` 的入参不合法时的概要。与上一条分开：这一条说的是「这次
#: 检测没跑起来」，而不是「你保存的设置有问题」——两者要修的东西不一样。
ERR_INVALID_LLM_PROBE = "检测参数有误"

#: 未找到路由。沿用现状文案（既有 ``do_GET`` / ``do_POST`` 就是这一句）。
ERR_NOT_FOUND = "not found"

#: 尚无任何 DigestRun 记录时「上次执行结果」的文案（需求 6.5）。
TEXT_NO_RECORD = "暂无记录"

#: 一轮成功 / 失败的说法（需求 6.4）。
TEXT_RUN_OK = "成功"
TEXT_RUN_FAILED = "失败"

#: ``last_run_text`` 各段之间的分隔符（design.md 的响应体示例即用这个中点）。
_LAST_RUN_JOINER = " · "


def _inline_md(text: str) -> str:
    safe = html.escape(text)
    safe = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", safe)
    safe = re.sub(r"`(.+?)`", r"<code>\1</code>", safe)
    return safe


#: 段内小标题。``## `` 在 :func:`_md_to_html` 已经被当成分群边界吃掉了，这里只从三级起。
_HEADING_RE = re.compile(r"^(#{3,6})\s+(\S.*)$")

#: 无序条目，前导空格表示层级。
_BULLET_RE = re.compile(r"^(\s*)[-*]\s+(\S.*)$")

#: 有序条目，序号原样保留（理由见 :func:`_render_block_lines`）。
_ORDERED_RE = re.compile(r"^(\s*)(\d{1,3})[.)]\s+(\S.*)$")

#: 整行被一对 ``**`` 包住。模型爱写 ``#### **1. 小节名**``，而标题本来就是粗的，
#: 再套一层 ``<strong>`` 只会让四级标题看着比三级还重。
_WHOLE_LINE_BOLD_RE = re.compile(r"^\*\*(.+)\*\*$")

#: 一节开头最多几行算标注（见 :func:`_split_leading_meta`）。``write_report`` 只写两行，
#: 留一点余量即可；再长就不是标注而是内容了。
_MAX_SECTION_META_LINES = 4


def _heading_text(raw: str) -> str:
    match = _WHOLE_LINE_BOLD_RE.match(raw.strip())
    return _inline_md(match.group(1) if match else raw.strip())


def _render_block_lines(lines: list[str]) -> str:
    """摘要正文 → HTML。

    模型每一轮的结构都不一样：有的用 ``### / ####`` 分小节，有的用 ``1. 2. 3.`` 列字段，
    有的在条目下再缩进一层 ``-``。渲染器只认 ``- `` 的时候，这些标记全都原样落进 ``<p>``，
    一屏下来每行都是同一个字号、同一个缩进——「一眼抓不到重点」就是这么来的。这里把它们
    还原成真的标题和真的列表，层级交给 CSS 表达。
    """
    out: list[str] = []
    # 每层是（标签, 该层条目的缩进列）。栈顶那层始终留着一个未闭合的 ``<li>``，
    # 更深一层的列表要嵌进它里面，否则浏览器会把子条目拉平到和父条目同一列。
    stack: list[tuple[str, int]] = []

    def close_deeper_than(indent: int) -> None:
        while stack and stack[-1][1] > indent:
            tag, _ = stack.pop()
            out.append(f"</li></{tag}>")

    def open_item(tag: str, indent: int, body: str, value: int | None = None) -> None:
        close_deeper_than(indent)
        if stack and stack[-1][1] == indent and stack[-1][0] != tag:
            # 同一层从 ``-`` 换成 ``1.``（或反过来）要换个容器，不能混在一个列表里。
            popped, _ = stack.pop()
            out.append(f"</li></{popped}>")
        if not stack or stack[-1][1] < indent:
            out.append(f"<{tag}>")
            stack.append((tag, indent))
        else:
            out.append("</li>")
        marker = "" if value is None else f' value="{value}"'
        out.append(f"<li{marker}>{body}")

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped == "---":
            continue

        heading = _HEADING_RE.match(line)
        if heading is not None:
            close_deeper_than(-1)
            level = min(len(heading.group(1)), 5)
            out.append(f"<h{level}>{_heading_text(heading.group(2))}</h{level}>")
            continue

        bullet = _BULLET_RE.match(line)
        if bullet is not None:
            open_item("ul", len(bullet.group(1)), _inline_md(bullet.group(2)))
            continue

        ordered = _ORDERED_RE.match(line)
        if ordered is not None:
            # 序号照抄原文，不交给 ``<ol>`` 自己数：正文里的 1./2./3. 常被一段说明打断，
            # 浏览器重排会让后半截从 1 重新开始，读者就对不上模型说的「第 3 点」了。
            open_item(
                "ol",
                len(ordered.group(1)),
                _inline_md(ordered.group(3)),
                value=int(ordered.group(2)),
            )
            continue

        if stack and line[:1].isspace():
            # 缩进的普通行是上一条的续行；另起一段会把它甩到列表外面、退回一级缩进。
            out.append(f"<br>{_inline_md(stripped)}")
            continue

        close_deeper_than(-1)
        out.append(f"<p>{_inline_md(stripped)}</p>")

    close_deeper_than(-1)
    return "\n".join(out)


def _meta_html(items: list[str]) -> str:
    return (
        '<div class="meta"><ul>'
        + "".join(f"<li>{_inline_md(x)}</li>" for x in items)
        + "</ul></div>"
    )


def _split_leading_meta(lines: list[str]) -> tuple[list[str], list[str]]:
    """把一节开头的标注行（群号、有效消息）从摘要正文里切出来。

    :func:`qq_digest.report.write_report` 固定先写这几行 ``- ``、空一行、再接正文。它们和
    正文同字号排在一起时，卡片里第一个抓住眼睛的是群号，而不是这个群在聊什么。

    只有「两三行 ``- `` + 一个空行 + 后面确实还有正文」才算标注；否则这就是一个正常的
    列表开头，原样交回去，不能弱化成小灰字。总览那一节整节都是 ``- `` 行，正是靠这几个
    条件排除掉的。
    """
    index = 0
    while index < len(lines) and not lines[index].strip():
        index += 1
    meta: list[str] = []
    while index < len(lines) and lines[index].startswith("- "):
        meta.append(lines[index][2:])
        index += 1
    rest = lines[index:]
    if not meta or len(meta) > _MAX_SECTION_META_LINES:
        return [], lines
    if index >= len(lines) or lines[index].strip():
        return [], lines
    # 分节线不算正文：只剩一条 ``---`` 说明整节就是那个列表，没有被标注的对象。
    if not any(line.strip() and line.strip() != "---" for line in rest):
        return [], lines
    return meta, rest


def _render_preamble(lines: list[str]) -> list[str]:
    """报告抬头：``# `` 标题、紧随其后的几行标注，以及可能出现的正文。"""
    out: list[str] = []
    meta: list[str] = []
    block: list[str] = []

    def flush_meta() -> None:
        if meta:
            out.append(_meta_html(meta))
            meta.clear()

    def flush_block() -> None:
        if block:
            out.append(_render_block_lines(block))
            block.clear()

    for line in lines:
        if line.startswith("# "):
            flush_meta()
            flush_block()
            out.append(f"<h1>{html.escape(line[2:])}</h1>")
        elif line.startswith("- "):
            flush_block()
            meta.append(line[2:])
        elif line.strip() and line.strip() != "---":
            flush_meta()
            block.append(line)

    flush_meta()
    flush_block()
    return out


def _md_to_html(text: str) -> str:
    """Markdown report → HTML; each ## group section is collapsed by default."""
    lines = text.splitlines()
    preamble: list[str] = []
    sections: list[tuple[str, list[str]]] = []
    current_title: str | None = None
    current_body: list[str] = []

    for line in lines:
        if line.startswith("## "):
            if current_title is None:
                preamble = current_body
            else:
                sections.append((current_title, current_body))
            current_title = line[3:].strip()
            current_body = []
            continue
        current_body.append(line)
    if current_title is None:
        preamble = current_body
    else:
        sections.append((current_title, current_body))

    out: list[str] = _render_preamble(preamble)

    for title, body in sections:
        # 总览默认展开，各群摘要 / 已跳过默认折叠
        opened = " open" if title in {"总览"} else ""
        meta, content = _split_leading_meta(body)
        body_html = _render_block_lines(content)
        if meta:
            body_html = _meta_html(meta) + body_html
        out.append(
            f'<details class="group"{opened}>'
            f"<summary>{html.escape(title)}</summary>"
            f'<div class="group-body">{body_html}</div>'
            f"</details>"
        )
    return "\n".join(out)


_REPORT_NAME_RE = re.compile(
    r"^digest_(?P<date>\d{8})_(?P<clock>\d{6})(?:_(?P<sequence>\d{6}))?\.md$"
)


def _format_file_time(timestamp: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(timestamp))


def _report_metadata(path: Path) -> dict[str, Any]:
    """Return JSON-safe metadata for one generated digest report."""
    stat = path.stat()
    match = _REPORT_NAME_RE.fullmatch(path.name)
    generated_at = _format_file_time(stat.st_mtime)
    if match is not None:
        try:
            parsed = time.strptime(
                f"{match.group('date')}{match.group('clock')}",
                "%Y%m%d%H%M%S",
            )
            generated_at = time.strftime("%Y-%m-%d %H:%M:%S", parsed)
        except ValueError:
            # 手工放入一个格式相似但日期非法的文件时，仍可用文件时间展示。
            pass
    return {
        "id": path.name,
        "generated_at": generated_at,
        "updated_at": _format_file_time(stat.st_mtime),
        "report_version": str(stat.st_mtime_ns),
        "size_bytes": stat.st_size,
        "_sort_mtime_ns": stat.st_mtime_ns,
    }


def _list_report_history(reports_dir: Path) -> list[dict[str, Any]]:
    """List immutable digest files newest first; ``latest.md`` is only an alias."""
    if not reports_dir.is_dir():
        return []

    reports: list[dict[str, Any]] = []
    try:
        paths = list(reports_dir.iterdir())
    except OSError:
        return []

    for path in paths:
        if (
            not _REPORT_NAME_RE.fullmatch(path.name)
            or path.is_symlink()
            or not path.is_file()
        ):
            continue
        try:
            reports.append(_report_metadata(path))
        except OSError:
            # 文件可能正好被用户移走；下一次刷新会得到稳定结果。
            continue

    reports.sort(
        key=lambda item: (item["_sort_mtime_ns"], item["id"]),
        reverse=True,
    )
    for item in reports:
        item.pop("_sort_mtime_ns", None)
    return reports


def _resolve_history_report(reports_dir: Path, report_id: str) -> Path | None:
    """Resolve only report IDs generated by :func:`write_report`, without traversal."""
    if not _REPORT_NAME_RE.fullmatch(report_id):
        return None
    path = reports_dir / report_id
    if path.is_symlink() or not path.is_file():
        return None
    return path


def _read_history_report(
    reports_dir: Path, report_id: str
) -> dict[str, Any] | None:
    path = _resolve_history_report(reports_dir, report_id)
    if path is None:
        return None
    try:
        text = path.read_text(encoding="utf-8")
        payload = _report_metadata(path)
    except (OSError, UnicodeError):
        return None
    payload.pop("_sort_mtime_ns", None)
    payload["report_html"] = _md_to_html(text)
    payload["report_updated_at"] = payload["updated_at"]
    return payload


def _delete_history_report(reports_dir: Path, report_id: str) -> bool | None:
    """Delete one digest file; keep ``latest.md`` aliasing the newest survivor.

    ``latest.md`` 是 :func:`qq_digest.report.write_report` 落下的「最新一份」副本。
    删掉的正好是最新那份时，把别名改写成下一份的内容；一份不剩时把别名一并删掉，
    否则「最新报告」会一直显示一份磁盘上已经不存在的摘要。删的不是最新那份则
    完全不碰 ``latest.md``——它的 mtime 就是前端的 ``report_version``，白改一次
    就会让页面白刷一次。

    Returns:
        删除成功返回 ``True``；``report_id`` 不在白名单内（名字不合规、路径穿越、
        符号链接、文件已不存在）返回 ``None``，由调用方翻译成 404。

    Raises:
        OSError: 文件系统拒绝删除（占用、权限）时向上抛，由调用方翻译成 500。
    """
    path = _resolve_history_report(reports_dir, report_id)
    if path is None:
        return None
    history = _list_report_history(reports_dir)
    was_newest = bool(history) and history[0]["id"] == report_id
    path.unlink()
    if not was_newest:
        return True
    latest = reports_dir / "latest.md"
    successor = next((item for item in history if item["id"] != report_id), None)
    successor_path = (
        None
        if successor is None
        else _resolve_history_report(reports_dir, successor["id"])
    )
    try:
        if successor_path is None:
            latest.unlink(missing_ok=True)
        else:
            latest.write_text(
                successor_path.read_text(encoding="utf-8"), encoding="utf-8"
            )
    except (OSError, UnicodeError):
        # 报告本体已经删成功了，别名同步失败不该掩盖这一点；宁可丢别名，
        # 也不留一份指向已删除内容的脏别名。
        latest.unlink(missing_ok=True)
    return True


def _read_latest_report(reports_dir: Path) -> tuple[str, str]:
    latest = reports_dir / "latest.md"
    if not latest.is_file():
        return "", ""
    text = latest.read_text(encoding="utf-8")
    return _md_to_html(text), _format_file_time(latest.stat().st_mtime)


def _latest_report_version(reports_dir: Path) -> str:
    try:
        return str((reports_dir / "latest.md").stat().st_mtime_ns)
    except OSError:
        return ""


def _status_payload(cfg: AppConfig, runner: JobRunner) -> dict[str, Any]:
    """``GET /api/status`` 的响应体。

    与现状唯一的差别是 ``job`` 的来源：模块级 ``_job`` + ``_job_lock`` 换成
    ``runner.snapshot()["job"]``（design.md「对既有调用点的影响」）。那个子对象的六个键
    （``state`` / ``message`` / ``started_at`` / ``finished_at`` / ``report`` / ``error``）
    及其取值、文案与升级前逐字一致，``trigger`` / ``source`` 只做追加，因此既有前端
    ``updateJob()`` 与任何读这个端点的外部脚本都不受影响（需求 10.2）。

    ``qq_uin`` 是后加的：控制台原先不说自己在跟哪个号，换过账号的人看着消息数和摘要
    没法判断这是谁的数据。取 ``cfg.qq_uin`` 而不是 OneBot 的 ``self_id``——桌面运行时
    要求 ``napcat.self_id == onebot.self_id == cfg.qq_uin`` 三者相等才判就绪
    （``desktop/runtime.py``），控制台开得起来就说明它们一致，为此把 ``OneBotService``
    透传进 ``start_web_server`` 只是把同一件事再确认一遍。未配置时是空串，由前端显示
    成「未设置账号」。

    其余字段一个没动。
    """
    store = MessageStore(cfg.onebot.db_path)
    stats = store.stats()
    groups = store.group_counts(lookback_hours=cfg.lookback_hours)
    report_html, report_updated = _read_latest_report(cfg.paths.reports_dir)
    job = runner.snapshot()["job"]
    latest = stats["latest_timestamp_ms"]
    return {
        "qq_uin": cfg.qq_uin,
        "messages": stats["messages"],
        "groups": stats["groups"],
        "latest_timestamp_ms": latest,
        "latest_at": (
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(latest / 1000))
            if latest
            else ""
        ),
        "lookback_hours": cfg.lookback_hours,
        "min_messages_to_summarize": cfg.min_messages_to_summarize,
        "ollama_model": cfg.llm.active_model,
        "llm_provider": cfg.llm.provider,
        "llm_backend": cfg.llm.backend_label,
        "llm_model": cfg.llm.active_model,
        "active_groups": groups,
        "report_html": report_html,
        "report_updated_at": report_updated,
        "report_version": _latest_report_version(cfg.paths.reports_dir),
        "job": job,
    }


#: ``GET /api/senders`` 的排序字段白名单。前端只会送这两个，其余一律回落到
#: "count"，避免任意字符串进到 store 的 ORDER BY。
_SENDER_SORTS = ("count", "latest")


def _senders_payload(cfg: AppConfig, *, sort_by: str) -> dict[str, Any]:
    """``GET /api/senders`` 的响应体：回看窗口内按发言者的排行。

    与「活跃群」（``active_groups``）同源同窗口，只是聚合维度从群换成人。
    """
    store = MessageStore(cfg.onebot.db_path)
    senders = store.sender_counts(lookback_hours=cfg.lookback_hours, sort_by=sort_by)
    return {
        "senders": senders,
        "sort": sort_by,
        "lookback_hours": cfg.lookback_hours,
    }


def _last_run_text(record: dict[str, Any] | None) -> str:
    """LastRunRecord → 一行给人看的文案（需求 6.4、6.5）。

    形如 ``2026-07-27 21:00:42 定时 · 成功 · data/reports/digest_20260727_210042.md``：
    结束时间 + 触发来源 + 结果，成功时附报告路径、失败时附错误信息。尚无记录（``None``）
    时是 ``暂无记录``（需求 6.5，此时响应里的 ``last_run`` 也是 ``null``）。

    成功但没有报告路径（流水线跑完却没有群达到摘要门槛）时省掉第三段，不留一个空尾巴。

    :param record: ``JobRunner.snapshot()["last_run"]``，即 ``LastRunRecord`` 摊平后的
        dict 或 ``None``。
    """
    if not record:
        return TEXT_NO_RECORD

    ok = bool(record.get("ok"))
    parts = [
        f"{record.get('finished_at')} {trigger_label(record.get('trigger'))}",
        TEXT_RUN_OK if ok else TEXT_RUN_FAILED,
    ]
    detail = record.get("report") if ok else record.get("error")
    if detail:
        parts.append(str(detail))
    return _LAST_RUN_JOINER.join(parts)


def _schedule_payload(
    runner: JobRunner,
    scheduler: DigestScheduler,
    *,
    config_path: Path | None = None,
) -> dict[str, Any]:
    """``GET /api/schedule`` 与 ``PUT /api/schedule`` 成功时的响应体。

    只做一件事：把 ``DigestScheduler.snapshot()``（计划侧）与 ``JobRunner.snapshot()``
    （执行侧）拼成 design.md「Web API」里那张 JSON，字段名与顺序照示例。两份快照各自
    在自己的锁内取，本函数不持任何锁、不碰磁盘。

    值全部可 ``json.dumps``：``next_run_at`` 是格式化后的字符串（``DigestScheduler``
    已经转好），``last_run`` 是摊平的 dict 或 ``None``。

    ``config_path`` 给的是当前 ``config.yaml`` 的路径——保存会改写哪个文件，页面上得说
    清楚（design.md UI 里那句「保存会覆盖 config.yaml」指的就是它）。晚绑定读取，与
    ``PUT`` 实际写入的目标始终是同一个文件（见文件头对 ``_config`` 的说明）。
    """
    plan = scheduler.snapshot()
    state = runner.snapshot()
    last_run = state["last_run"]
    return {
        "config": plan["config"],
        "running": plan["running"],
        "next_run_at": plan["next_run_at"],
        "next_run_text": plan["next_run_text"],
        "last_run": last_run,
        "last_run_text": _last_run_text(last_run),
        "last_skipped_at": state["last_skipped_at"],
        "last_skipped_reason": state["last_skipped_reason"],
        "config_errors": plan["config_errors"],
        "config_path": str(
            Path(config_path) if config_path is not None else _config.DEFAULT_CONFIG_PATH
        ),
        "job": state["job"],
    }


def _prompt_payload(cfg: AppConfig, *, config_path: Path) -> dict[str, Any]:
    """``GET /api/prompt`` 与 ``PUT /api/prompt`` 成功时的响应体。

    ``prompt`` 是用户自己写的那份（未自定义时为空串），``effective_prompt`` 是真正
    送进模型的那份。两个都给：编辑框绑前者——否则用户一保存就把当时的默认全文变成了
    自己的副本，日后默认提示词改进了也与他无关；而「现在到底按什么在总结」得看后者，
    不能让页面上只有一个空框。

    ``errors`` 只在手改过 ``config.yaml`` 时非空：经页面保存的提示词一定是校验过的。
    """
    prompt = cfg.summary.prompt
    return {
        "prompt": prompt,
        "default_prompt": DEFAULT_PROMPT,
        "effective_prompt": prompt or DEFAULT_PROMPT,
        "is_default": not prompt,
        "placeholders": list(PROMPT_FIELDS),
        "required_placeholders": list(REQUIRED_PROMPT_FIELDS),
        "max_chars": MAX_PROMPT_CHARS,
        "errors": validate_prompt(prompt) if prompt else [],
        "config_path": str(config_path),
    }


def _build_scheduler(cfg: AppConfig, runner: JobRunner) -> DigestScheduler:
    """按 ``cfg`` 装配并启动一个 :class:`DigestScheduler`（需求 10.7）。

    ``start_web_server`` 与 :func:`serve_web` 共用这一处装配，免得两边对「要不要
    ``start()``」各写一遍。``__main__.py`` 的 ``web`` / ``onebot serve --web`` 路径
    （任务 12.1、12.2）自己装配后经关键字参数传进来，走不到这里。

    三处要点：

    - ``fire`` 注入 ``runner.run_blocking``，于是定时触发与手动点击共用同一个闸门
      （需求 7.1、7.2）；``DigestScheduler`` 因此不必认识 ``jobs.py``（design.md 决策 D5）。
      lambda 收位置参数（``_invoke`` 是这么调的），转成 ``run_blocking`` 的关键字参数。
    - **无条件** ``start()``：``enabled`` 为假时它一个触发器都不注册，只把底层调度器起
      起来。少了这一步，之后 ``PUT`` 启用时 job 只会挂成 pending、算不出下次执行时间
      （需求 6.6），页面上就会看到「已启用但下次执行未知」。
    - 加载磁盘段落的错误原样带给调度器，经 ``config_errors`` 显示在页面上（需求 10.1
      的口径：段落写坏也照常启动，但错误要看得见）。
    """
    schedule, errors = load_schedule_from_app(cfg)
    scheduler = DigestScheduler(
        schedule,
        fire=lambda source: runner.run_blocking(source=source),
        errors=errors,
    )
    try:
        scheduler.start()
    except SchedulerError as exc:
        # 走到这里只可能是调度库本身出了问题（配置已经过校验）。让 Web 控制台照常打开
        # 更有用：用户还能在页面上看状态、改设置（下一次 PUT 会重新 apply），而不是对着
        # 一个起不来的进程。错误留一行红字，不咽掉。
        console.print(f"[red]{exc}[/red]")
    return scheduler


def start_web_server(
    cfg: AppConfig,
    *,
    open_browser: bool = True,
    background: bool = False,
    runner: JobRunner | None = None,
    scheduler: DigestScheduler | None = None,
    config_path: Path | None = None,
    announce_url: bool = True,
) -> ThreadingHTTPServer:
    """Start an authenticated Web console bound only to IPv4 loopback.

    A one-time bootstrap URL establishes an HttpOnly browser session. Every later
    request requires that session; state-changing requests additionally require an
    exact same-origin ``Origin`` and the CSRF token embedded in the authenticated
    index page.
    """
    from urllib.parse import parse_qs

    from .web_security import (
        BOOTSTRAP_PATH,
        SECURITY_RESPONSE_HEADERS,
        WebSecurityState,
    )

    host = cfg.web.host
    if host != "127.0.0.1":
        raise ValueError("Web 控制台仅允许绑定 127.0.0.1")
    port = cfg.web.port
    runner = runner if runner is not None else get_runner(cfg)
    scheduler = scheduler if scheduler is not None else _build_scheduler(cfg, runner)
    active_config_path = (
        Path(config_path) if config_path is not None else _config.DEFAULT_CONFIG_PATH
    )
    security: WebSecurityState

    def _scope_payload() -> dict[str, Any]:
        return scope_payload(cfg)

    def _llm_payload() -> dict[str, Any]:
        # 「密钥存没存」这一位只有磁盘知道：cfg 里的那份可能是环境变量兜底来的，
        # 拿它回答会让页面显示「已配置」，而 config.yaml 里其实一个字都没有。
        saved = stored_api_key(
            read_config_values(("llm",), path=active_config_path).get("llm")
        )
        return llm_payload(cfg, saved_api_key=saved)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
            return

        def _send(
            self,
            code: int,
            body: bytes,
            content_type: str,
            *,
            headers: dict[str, str] | None = None,
        ) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            for name, value in SECURITY_RESPONSE_HEADERS.items():
                self.send_header(name, value)
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send(code, raw, "application/json; charset=utf-8")

        def _header_values(self, name: str) -> list[str]:
            return list(self.headers.get_all(name, []))

        def _valid_host(self) -> bool:
            if security.valid_host(self._header_values("Host")):
                return True
            self._json(400, {"error": "Host 校验失败"})
            return False

        def _authorized(self, *, mutation: bool = False) -> bool:
            if not self._valid_host():
                return False
            if not security.valid_session(self._header_values("Cookie")):
                self._json(401, {"error": "未认证"})
                return False
            if mutation and not security.valid_origin(
                self._header_values("Origin")
            ):
                self._json(403, {"error": "Origin 校验失败"})
                return False
            if mutation and not security.valid_csrf(
                self._header_values("X-CSRF-Token")
            ):
                self._json(403, {"error": "CSRF 校验失败"})
                return False
            return True

        def _handle_bootstrap(self, query: str) -> None:
            if not self._valid_host():
                return
            values = parse_qs(query, keep_blank_values=True)
            tokens = values.get("token", [])
            valid_query = set(values) == {"token"} and len(tokens) == 1
            if not valid_query or not security.consume_bootstrap(
                tokens[0] if tokens else ""
            ):
                self._json(410, {"error": "引导链接已失效"})
                return
            self._send(
                303,
                b"",
                "text/plain; charset=utf-8",
                headers={
                    "Location": "/",
                    "Set-Cookie": security.session_cookie,
                },
            )

        def _read_json_object(self) -> tuple[dict[str, Any] | None, str | None]:
            raw_length = (self.headers.get("Content-Length") or "").strip()
            if not (raw_length.isascii() and raw_length.isdigit()):
                return None, ERR_BODY_NOT_OBJECT
            length = int(raw_length)
            if length > MAX_BODY_BYTES:
                return None, ERR_BODY_TOO_LARGE

            body = self.rfile.read(length) if length else b""
            if len(body) != length:
                return None, ERR_BODY_NOT_OBJECT
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                return None, ERR_BODY_NOT_OBJECT
            if not isinstance(payload, dict):
                return None, ERR_BODY_NOT_OBJECT
            return payload, None

        def _handle_put_schedule(self) -> None:
            payload, error = self._read_json_object()
            if error is not None:
                self._json(400, {"error": error})
                if error == ERR_BODY_TOO_LARGE:
                    self.close_connection = True
                return

            merged = {**to_api_payload(scheduler.config), **payload}
            schedule, errors = validate_schedule(
                merged,
                qq_uin=cfg.qq_uin,
                fallback_interval_minutes=cfg.onebot.digest_interval_minutes,
            )
            if schedule is None:
                self._json(400, {"error": ERR_INVALID_SCHEDULE, "errors": errors})
                return

            try:
                write_schedule_section(
                    to_yaml_section(schedule), path=active_config_path
                )
            except ConfigWriteError as exc:
                self._json(500, {"error": str(exc)})
                return
            try:
                scheduler.apply(schedule)
            except SchedulerError as exc:
                self._json(500, {"error": str(exc), "config_saved": True})
                return
            self._json(
                200,
                _schedule_payload(
                    runner, scheduler, config_path=active_config_path
                ),
            )

        def _handle_put_prompt(self) -> None:
            payload, error = self._read_json_object()
            if error is not None:
                self._json(400, {"error": error})
                if error == ERR_BODY_TOO_LARGE:
                    self.close_connection = True
                return

            raw_prompt = payload.get("prompt", "")
            if not isinstance(raw_prompt, str):
                self._json(400, {"error": ERR_PROMPT_NOT_STRING})
                return

            # 只剩空白等同于「恢复默认」：编辑框清空后保存就是这条路径，页面上的
            # 「恢复默认」按钮也只是替用户清空再存一次，不需要另一个接口。
            prompt = raw_prompt.strip()
            errors = validate_prompt(prompt) if prompt else []
            if errors:
                self._json(400, {"error": ERR_INVALID_PROMPT, "errors": errors})
                return

            try:
                write_config_section(
                    SUMMARY_KEY, {"prompt": prompt}, path=active_config_path
                )
            except ConfigWriteError as exc:
                self._json(500, {"error": str(exc)})
                return
            # 配置只在进程启动时读一次。少了这一行，下一轮摘要仍按旧提示词跑，
            # 用户会以为保存没生效——直到重启才突然变了。
            cfg.summary.prompt = prompt
            self._json(200, _prompt_payload(cfg, config_path=active_config_path))

        def _handle_put_scope(self) -> None:
            payload, error = self._read_json_object()
            if error is not None:
                self._json(400, {"error": error})
                if error == ERR_BODY_TOO_LARGE:
                    self.close_connection = True
                return

            values, errors = validate_scope(payload, current=cfg)
            if values is None:
                self._json(400, {"error": ERR_INVALID_SCOPE, "errors": errors})
                return

            try:
                # 三个都是顶层标量键，一次写完；分三次写会让中途失败留下
                # 「回看窗口已经变了、门槛还没变」这种谁也没要求过的组合。
                write_config_values(values, path=active_config_path)
            except ConfigWriteError as exc:
                self._json(500, {"error": str(exc)})
                return
            apply_scope(cfg, values)
            self._json(200, _scope_payload())

        def _handle_put_llm(self) -> None:
            payload, error = self._read_json_object()
            if error is not None:
                self._json(400, {"error": error})
                if error == ERR_BODY_TOO_LARGE:
                    self.close_connection = True
                return

            saved_key = stored_api_key(
                read_config_values(("llm",), path=active_config_path).get("llm")
            )
            settings, errors = validate_llm(
                payload, current=cfg, saved_api_key=saved_key
            )
            if settings is None:
                self._json(400, {"error": ERR_INVALID_LLM, "errors": errors})
                return

            try:
                write_config_values(
                    settings.to_yaml_sections(), path=active_config_path
                )
            except ConfigWriteError as exc:
                self._json(500, {"error": str(exc)})
                return
            apply_llm(cfg, settings)
            self._json(200, _llm_payload())

        def _handle_post_llm_health(self) -> None:
            """按请求里的（或当前生效的）后端跑一次自检，只读，不写盘也不改运行配置。

            用 POST 而不是 GET，是因为它要按**表单里还没保存的那份**地址与模型来检测：
            参数走请求体，同时吃到与其他写接口一样的 CSRF / Origin 校验——这个端点会让
            服务端向一个由请求指定的地址发起连接，虽然已被限制成本机回环，也不该让它
            成为一个任何页面都能触发的动作。
            """
            payload, error = self._read_json_object()
            if error is not None:
                self._json(400, {"error": error})
                if error == ERR_BODY_TOO_LARGE:
                    self.close_connection = True
                return

            target, errors = validate_llm_probe(payload, current=cfg)
            if target is None:
                self._json(400, {"error": ERR_INVALID_LLM_PROBE, "errors": errors})
                return
            self._json(200, check_llm(target).as_dict())

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path == BOOTSTRAP_PATH:
                self._handle_bootstrap(parsed.query)
                return
            if not self._authorized():
                return

            path = parsed.path
            if path in {"/", "/index.html"}:
                self._send(
                    200,
                    render_index(security.csrf_token).encode("utf-8"),
                    "text/html; charset=utf-8",
                )
                return
            if path == "/assets/app.css":
                self._send(
                    200,
                    read_app_css().encode("utf-8"),
                    "text/css; charset=utf-8",
                )
                return
            if path == "/assets/app.js":
                self._send(
                    200,
                    read_app_js().encode("utf-8"),
                    "text/javascript; charset=utf-8",
                )
                return
            if path == "/api/status":
                self._json(200, _status_payload(cfg, runner))
                return
            if path == "/api/senders":
                requested = parse_qs(parsed.query).get("sort", [""])[0]
                sort_by = requested if requested in _SENDER_SORTS else "count"
                self._json(200, _senders_payload(cfg, sort_by=sort_by))
                return
            if path == "/api/schedule":
                self._json(
                    200,
                    _schedule_payload(
                        runner, scheduler, config_path=active_config_path
                    ),
                )
                return
            if path == "/api/prompt":
                self._json(
                    200, _prompt_payload(cfg, config_path=active_config_path)
                )
                return
            if path == "/api/summary-scope":
                self._json(200, _scope_payload())
                return
            if path == "/api/llm":
                self._json(200, _llm_payload())
                return
            if path == "/api/about":
                self._json(
                    200,
                    about_payload(
                        cfg,
                        config_path=active_config_path,
                        console_url=security.origin,
                    ),
                )
                return
            if path == "/api/reports":
                reports = _list_report_history(cfg.paths.reports_dir)
                self._json(200, {"reports": reports, "total": len(reports)})
                return
            if path.startswith("/api/reports/"):
                report_id = unquote(path.removeprefix("/api/reports/"))
                report = _read_history_report(cfg.paths.reports_dir, report_id)
                if report is None:
                    self._json(404, {"error": "未找到该历史报告"})
                    return
                self._json(200, report)
                return
            self._json(404, {"error": ERR_NOT_FOUND})

        def do_POST(self) -> None:  # noqa: N802
            if not self._authorized(mutation=True):
                return
            path = urlparse(self.path).path
            if path == "/api/digest":
                result = runner.trigger_async(
                    source=scheduler.config.source,
                    trigger=TRIGGER_MANUAL,
                )
                if not result.get("ok"):
                    self._json(409, result)
                    return
                self._json(202, result)
                return
            if path == "/api/llm/health":
                self._handle_post_llm_health()
                return
            self._json(404, {"error": ERR_NOT_FOUND})
            self.close_connection = True

        def do_DELETE(self) -> None:  # noqa: N802
            if not self._authorized(mutation=True):
                return
            path = urlparse(self.path).path
            if path.startswith("/api/reports/"):
                report_id = unquote(path.removeprefix("/api/reports/"))
                try:
                    deleted = _delete_history_report(
                        cfg.paths.reports_dir, report_id
                    )
                except OSError as exc:
                    self._json(
                        500,
                        {"error": f"删除失败（{report_id}）：{exc}"},
                    )
                    return
                if deleted is None:
                    self._json(404, {"error": "未找到该历史报告"})
                    return
                self._json(200, {"ok": True, "deleted": report_id})
                return
            self._json(404, {"error": ERR_NOT_FOUND})
            self.close_connection = True

        def do_PUT(self) -> None:  # noqa: N802
            if not self._authorized(mutation=True):
                self.close_connection = True
                return
            path = urlparse(self.path).path
            if path == "/api/schedule":
                self._handle_put_schedule()
                return
            if path == "/api/prompt":
                self._handle_put_prompt()
                return
            if path == "/api/summary-scope":
                self._handle_put_scope()
                return
            if path == "/api/llm":
                self._handle_put_llm()
                return
            self._json(404, {"error": ERR_NOT_FOUND})
            self.close_connection = True

    server = ThreadingHTTPServer((host, port), Handler)
    bound_host, bound_port = server.server_address[:2]
    security = WebSecurityState(str(bound_host), int(bound_port))
    server.origin = security.origin  # type: ignore[attr-defined]
    server.bootstrap_url = security.bootstrap_url  # type: ignore[attr-defined]
    if announce_url:
        console.print(f"[green]Web 控制台[/green] {security.bootstrap_url}")

    if background:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    if open_browser:
        try:
            webbrowser.open(security.bootstrap_url)
        except Exception:
            pass
    return server


def serve_web(
    cfg: AppConfig,
    *,
    open_browser: bool = True,
    config_path: Path | None = None,
) -> None:
    """前台跑 Web 控制台直到 Ctrl+C（``web`` 子命令的入口）。

    调度器在这里装配而不是交给 ``start_web_server`` 兜默认值，只为一件事：退出时得有
    引用可以 ``shutdown``。``wait=False`` 与 ``onebot serve`` 的 ``finally`` 一致——不等
    执行线程收尾，正在跑的那一轮摘要在自己的 daemon 线程里自行了结（需求 3.4）。
    """
    runner = get_runner(cfg)
    scheduler = _build_scheduler(cfg, runner)
    server = start_web_server(
        cfg,
        open_browser=open_browser,
        background=False,
        runner=runner,
        scheduler=scheduler,
        config_path=config_path,
    )
    console.print("浏览器打开后可点击「开始总结」。Ctrl+C 退出。")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        console.print("已停止 Web 控制台")
    finally:
        server.shutdown()
        scheduler.shutdown(wait=False)
