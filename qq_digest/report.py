"""Write markdown digest reports."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from .summarize import GroupDigest

#: 提示词让模型写的字段名（见 :data:`qq_digest.summarize.DEFAULT_PROMPT`）。模型经常把字段名
#: 单独占一行、内容写在下一行，总览只好跟着抄一行没有信息量的字段名。
#:
#: 内置提示词现在只用「主题 / 要点 / 待办 / 链接」，旧写法（一句话主题、核心要点……）仍然
#: 留着：提示词可以在控制台自定义，历史报告也是按旧措辞生成的。
_FIELD_LABELS = frozenset(
    {
        "一句话主题",
        "一句话总结",
        "一句话概括",
        "主题",
        "总结",
        "概要",
        "摘要",
        "要点",
        "核心要点",
        "主要要点",
        "待办",
        "决定",
        "待办/决定",
        "待办与决定",
        "重要链接",
        "链接",
        "提醒",
        "重要链接/@提醒",
        "注意事项",
    }
)

#: 这几个字段名后面跟的就是主题句本身，总览里再把字段名抄一遍是白占地方。
_TOPIC_LABEL_RE = re.compile(r"^(?:一句话)?(?:主题|总结|概括|概要|摘要)\s*[:：]\s*(?=\S)")

#: 行首的标题号、项目符号、序号。留着它们，总览里就会冒出字面的 ``###`` 和 ``1.``。
_LINE_MARKER_RE = re.compile(r"^\s*(?:#{1,6}|[-*]|\d{1,3}[.)])\s+")


def _strip_markers(line: str) -> str:
    # 一行可能叠着好几层：``#### **1. 扫码服务**`` 是标题号套序号，剥一层还剩一层。
    text = line.replace("**", "").replace("`", "")
    while (trimmed := _LINE_MARKER_RE.sub("", text, count=1)) != text:
        text = trimmed
    return text.strip()


def overview_topic(summary: str) -> str:
    """从一个群的摘要里挑出放进总览的那一句。

    模型的第一行经常不是主题：有时是 ``### QQ群聊天摘要`` 这种整篇的标题，有时是
    ``1. 一句话主题`` 这样一个光秃秃的字段名、真正的主题写在下一行。照直取第一行，总览
    里就是一列 ``1. 一句话主题`` 和带井号的标题——而总览恰恰是「一眼扫完十几个群」的
    那一层，它空转了，摘要就只能一个个点开看。

    找不到任何可用的一句话时返回空串，由调用方决定怎么收尾。
    """
    for line in summary.splitlines():
        text = _strip_markers(line)
        if not text or text == "---":
            continue
        # 以冒号收尾 = 这一行只是在引出下面的内容，自己没有信息。
        if text.endswith((":", "：")):
            continue
        if re.sub(r"\s+", "", text) in _FIELD_LABELS:
            continue
        return _TOPIC_LABEL_RE.sub("", text)
    return ""


def write_report(
    digests: list[GroupDigest],
    reports_dir: Path,
    *,
    lookback_hours: int,
    skipped: list[tuple[str, str, int]] | None = None,
) -> Path:
    reports_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    stamp = now.strftime("%Y%m%d_%H%M%S")

    lines = [
        "# QQ 群聊摘要",
        "",
        f"- 生成时间：{now.strftime('%Y-%m-%d %H:%M:%S')}",
        f"- 回看窗口：最近 {lookback_hours} 小时",
        f"- 有摘要的群：{len(digests)}",
        "",
        "## 总览",
        "",
    ]
    if digests:
        for d in digests:
            entry = f"- **{d.group_name}**（{d.group_id}，{d.message_count} 条）"
            topic = overview_topic(d.summary)
            lines.append(f"{entry}— {topic}" if topic else entry)
    else:
        lines.append("- （本轮没有可总结的群）")

    lines.extend(["", "---", ""])

    for d in digests:
        lines.extend(
            [
                f"## {d.group_name}",
                "",
                f"- 群号：`{d.group_id}`",
                f"- 有效消息：{d.message_count}",
                "",
                d.summary,
                "",
                "---",
                "",
            ]
        )

    if skipped:
        lines.extend(["## 已跳过", ""])
        for name, gid, count in skipped:
            lines.append(f"- {name}（{gid}）：有效消息 {count} 条，未达阈值")
        lines.append("")

    content = "\n".join(lines)

    # 同一秒内连续完成多轮时也不能覆盖历史。使用独占创建原子抢占文件名；
    # 首份沿用旧命名，后续追加固定宽度序号，历史列表仍可按名称稳定排序。
    sequence = 0
    while True:
        suffix = "" if sequence == 0 else f"_{sequence:06d}"
        path = reports_dir / f"digest_{stamp}{suffix}.md"
        try:
            with path.open("x", encoding="utf-8") as report_file:
                report_file.write(content)
            break
        except FileExistsError:
            sequence += 1

    latest = reports_dir / "latest.md"
    latest.write_text(content, encoding="utf-8")
    return path
