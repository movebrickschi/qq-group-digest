"""摘要正文的层级：模型写出来的结构，得在页面上真的看得见。

报告正文是本地模型直接吐出来的 Markdown，每一轮的写法都不一样——有的用 ``###`` 分小节，
有的用 ``1. 2. 3.`` 列字段，有的在条目下再缩进一层 ``-``。渲染器只认 ``- `` 的时候，这些
标记全都原样落进 ``<p>``：一屏几百字，字号缩进全一样，读者一眼抓不到重点。
"""

from __future__ import annotations

import re

from qq_digest.web import _md_to_html


def _sections(html: str) -> dict[str, str]:
    """按 ``<summary>`` 的标题切出每个折叠卡片的正文。

    标签之间的换行只是让生成的 HTML 好读，断言不该被它绊住，先并掉。
    """
    found = re.findall(
        r"<summary>(.*?)</summary><div class=\"group-body\">(.*?)</div></details>",
        re.sub(r">\s+<", "><", html),
        re.S,
    )
    return {title: body for title, body in found}


def test_the_subheadings_the_model_writes_are_rendered_as_headings() -> None:
    """``###`` 落进 ``<p>`` 时，小节标题和它下面的正文是同一个字号。

    读者要靠逐行读完才知道分了几段，而不是扫一眼就看见。
    """
    body = _sections(
        _md_to_html(
            "## ai大模型\n"
            "\n"
            "### 聊天摘要\n"
            "\n"
            "#### 扫码服务与价格讨论\n"
            "\n"
            "低价方案被频繁提及。\n"
        )
    )["ai大模型"]

    assert "<h3>聊天摘要</h3>" in body
    assert "<h4>扫码服务与价格讨论</h4>" in body
    assert "#" not in body


def test_a_bold_wrapped_heading_does_not_get_bolded_twice() -> None:
    """模型常写 ``#### **1. 小节名**``。标题本来就是粗的，再套一层 ``<strong>``
    会让四级标题看着比三级还重，层级正好反过来。"""
    body = _sections(
        _md_to_html("## 群\n\n#### **1. 扫码服务**\n\n正文。\n")
    )["群"]

    assert "<h4>1. 扫码服务</h4>" in body


def test_numbered_points_keep_the_number_the_model_wrote() -> None:
    """``1. 一句话主题 / 2. 要点 / 3. 待办`` 中间常夹着说明段落，列表因此被切成几截。

    交给 ``<ol>`` 自己数，后半截会从 1 重新开始，页面上的「第 3 点」就不是模型说的那一点。
    """
    body = _sections(
        _md_to_html(
            "## 群\n"
            "\n"
            "1. 一句话主题\n"
            "\n"
            "讨论模型使用与发车安排。\n"
            "\n"
            "2. 要点\n"
            "3. 待办\n"
        )
    )["群"]

    assert '<li value="1">一句话主题' in body
    assert '<li value="2">要点' in body
    assert '<li value="3">待办' in body


def test_indented_bullets_nest_inside_the_point_they_belong_to() -> None:
    """子条目被拉平到父条目同一列时，「扫码价格」和它的两条明细看着是并列的三件事。"""
    body = _sections(
        _md_to_html(
            "## 群\n"
            "\n"
            "- **扫码价格**：\n"
            "  - 0.9 元每次\n"
            "  - 韩国渠道较高\n"
            "- **扫码工具**：\n"
        )
    )["群"]

    nested = re.search(r"扫码价格.*?<ul>(.*?)</ul>", body, re.S)
    assert nested is not None
    assert "0.9 元每次" in nested.group(1)
    assert "韩国渠道较高" in nested.group(1)
    assert "扫码工具" not in nested.group(1)
    # 子列表要收在父条目里面：收在外面浏览器照样显示，但缩进会退回父条目那一列。
    assert "</ul></li>" in body


def test_a_group_number_is_not_the_first_thing_the_eye_lands_on() -> None:
    """每个群固定以 ``- 群号 / - 有效消息`` 开头。

    这两行是标注不是内容，和摘要同字号排在一起时，卡片里第一个抓住眼睛的是一串数字，
    而不是这个群在聊什么。
    """
    body = _sections(
        _md_to_html(
            "## 无限列车\n"
            "\n"
            "- 群号：`535017138`\n"
            "- 有效消息：200\n"
            "\n"
            "讨论服务器稳定性。\n"
        )
    )["无限列车"]

    assert body.startswith('<div class="meta">')
    assert "群号" in body[: body.index("</div>")]
    assert "<p>讨论服务器稳定性。</p>" in body[body.index("</div>") :]


def test_the_overview_list_is_not_mistaken_for_a_footnote() -> None:
    """总览整节都是 ``- `` 行，形状和群号标注一样。

    把它也弱化成小灰字，就等于把「一眼看完 17 个群」这一层给关掉了。
    """
    body = _sections(
        _md_to_html(
            "## 总览\n"
            "\n"
            "- **甲群**（1，200 条）— 讨论 A\n"
            "- **乙群**（2，180 条）— 讨论 B\n"
            "\n"
            "---\n"
        )
    )["总览"]

    assert 'class="meta"' not in body
    assert body.count("<li>") == 2


def test_report_text_is_escaped_wherever_it_lands() -> None:
    """正文是模型对群消息的转述，群消息由陌生人写。标题、列表、正文都不能例外。"""
    payload = "<img src=x onerror=alert(1)>"
    html = _md_to_html(
        f"# {payload}\n"
        f"\n"
        f"## {payload}\n"
        f"\n"
        f"### {payload}\n"
        f"\n"
        f"- {payload}\n"
        f"\n"
        f"1. {payload}\n"
        f"\n"
        f"{payload}\n"
    )

    assert "<img" not in html
    assert html.count("&lt;img src=x onerror=alert(1)&gt;") == 6
