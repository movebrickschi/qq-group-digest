"""总览那一行：十几个群能不能一眼扫完，就看它。

提示词让模型按「一句话主题 / 要点 / 待办 / 重要链接」四段写，但每一轮的落笔方式都不一样：
字段名有时单独占一行、内容在下一行，有时写成 ``一句话主题：xxx``，有时整篇先来一个
``### QQ群聊天摘要``。照直取摘要第一行，总览就成了一列 ``1. 一句话主题`` 和带井号的标题，
这一层等于白摆。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from qq_digest.report import _FIELD_LABELS, overview_topic, write_report
from qq_digest.summarize import DEFAULT_PROMPT, GroupDigest


@pytest.mark.parametrize(
    ("summary", "expected"),
    [
        pytest.param(
            "**一句话主题**：GPT PLUS资源价格波动及购买渠道讨论  \n\n**要点**：  \n",
            "GPT PLUS资源价格波动及购买渠道讨论",
            id="字段名与主题同一行",
        ),
        pytest.param(
            "1. 一句话主题  \n讨论模型使用、服务器稳定性及发车安排问题  \n",
            "讨论模型使用、服务器稳定性及发车安排问题",
            id="字段名单独占一行",
        ),
        pytest.param(
            "1. 一句话主题：AI模型资源交易与价格讨论  \n2. 要点：  \n",
            "AI模型资源交易与价格讨论",
            id="序号加字段名加主题",
        ),
        pytest.param(
            "### QQ群聊天摘要（技术讨论与资源分享）\n\n---\n\n#### **1. 扫码服务**\n",
            "QQ群聊天摘要（技术讨论与资源分享）",
            id="整篇先来一个标题",
        ),
        pytest.param(
            "1. 云端GPT服务部署及使用讨论  \n2. 充值页面已部署  \n",
            "云端GPT服务部署及使用讨论",
            id="有序号但没有字段名",
        ),
        pytest.param(
            "**一句话总结**：群内用户集中讨论Cursor使用问题。\n",
            "群内用户集中讨论Cursor使用问题。",
            id="字段名的变体",
        ),
    ],
)
def test_the_overview_gets_the_topic_whichever_way_the_model_wrote_it(
    summary: str, expected: str
) -> None:
    assert overview_topic(summary) == expected


def test_a_summary_written_the_way_the_prompt_asks_yields_a_clean_overview() -> None:
    summary = (
        "**主题**：群内讨论 Cursor 额度与退款\n"
        "**要点**：\n"
        "- 多人反馈卡不上，怀疑与节点有关\n"
        "**待办**：无\n"
        "**链接**：无\n"
    )

    assert overview_topic(summary) == "群内讨论 Cursor 额度与退款"


def test_every_field_the_prompt_asks_for_is_one_the_overview_can_strip() -> None:
    """提示词改了字段名而这边没跟上，总览就会把字段名连同内容一起抄进去。

    而总览那一行是「一眼扫完十几个群」这一层唯一的内容。
    """
    fields = re.findall(r"\*\*(.+?)\*\*：", DEFAULT_PROMPT)

    assert fields, "提示词不再用加粗字段名，这条断言的前提变了，得重看"
    for field in fields:
        assert field in _FIELD_LABELS


def test_a_field_name_on_its_own_is_never_the_answer() -> None:
    """``1. 一句话主题`` 后面什么都没有时，总览宁可空着，也不该抄这五个字。

    抄下来，一整列都是同一句话，读者反而以为十几个群都在聊同一件事。
    """
    assert overview_topic("1. 一句话主题\n\n2. 要点\n\n3. 待办 / 决定\n") == ""


def test_markdown_markers_never_reach_the_overview() -> None:
    """总览是给人扫的一行字，不是 Markdown 源码。"""
    topic = overview_topic("#### **1. 扫码服务与价格讨论**\n")

    assert "#" not in topic
    assert "*" not in topic
    assert topic == "扫码服务与价格讨论"


def test_a_group_with_no_usable_topic_does_not_trail_an_empty_dash(
    tmp_path: Path,
) -> None:
    """没主题可写就把破折号一起省掉，别在总览里留一截空尾巴。"""
    report = write_report(
        [GroupDigest("123", "某群", 8, "1. 一句话主题\n")],
        tmp_path,
        lookback_hours=6,
    )
    entry = next(
        line
        for line in report.read_text(encoding="utf-8").splitlines()
        if line.startswith("- **某群**")
    )

    assert entry == "- **某群**（123，8 条）"


def test_the_overview_entry_reads_as_one_sentence_about_the_group(
    tmp_path: Path,
) -> None:
    report = write_report(
        [
            GroupDigest(
                "535017138",
                "无限列车",
                200,
                "1. 一句话主题  \n讨论模型使用、服务器稳定性及发车安排问题  \n",
            )
        ],
        tmp_path,
        lookback_hours=6,
    )

    assert (
        "- **无限列车**（535017138，200 条）— 讨论模型使用、服务器稳定性及发车安排问题"
        in report.read_text(encoding="utf-8")
    )
