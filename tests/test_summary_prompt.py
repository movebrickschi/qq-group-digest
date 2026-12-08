"""可配置的总结提示词：校验、落盘、以及控制台的读写入口。"""

from __future__ import annotations

import http.client
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

from qq_digest.config import SUMMARY_KEY, AppConfig, load_config, write_config_section
from qq_digest.schedule import ScheduleConfig, to_api_payload
from qq_digest.summarize import (
    DEFAULT_PROMPT,
    MAX_PROMPT_CHARS,
    PROMPT_FIELDS,
    render_prompt,
    validate_prompt,
)
from qq_digest.web import start_web_server

# --------------------------------------------------------------------------- #
# 校验
# --------------------------------------------------------------------------- #


def test_the_builtin_prompt_obeys_the_rules_it_imposes_on_custom_ones() -> None:
    """默认提示词若通不过校验，用户改一个字再存回来就会被拒。"""
    assert validate_prompt(DEFAULT_PROMPT) == []


def test_the_builtin_prompt_gives_a_shape_to_copy_not_a_list_to_interpret() -> None:
    """列清单，模型自己决定怎么排；给模板，它照着抄。

    原先列的是 ``1. 一句话主题 / 2. 要点 / …``，同一份提示词在十几个群上跑出了四种互不
    兼容的写法：加粗字段名、纯文本字段名、自造 ``### / ####`` 小节，以及最糟的一种——
    把序号当字段编号照抄，摘要开头就是光秃秃一句「1. 一句话主题」，内容在下一行。
    """
    for field in ("**主题**：", "**要点**：", "**待办**：", "**链接**："):
        assert field in DEFAULT_PROMPT

    assert "1. 一句话主题" not in DEFAULT_PROMPT


def test_a_prompt_that_never_asks_for_the_messages_is_rejected() -> None:
    """少了 {messages}，模型收到的是一份没有聊天记录的指令。

    它照样会回一段像模像样的摘要——整篇都是编的，而且看不出来。
    """
    errors = validate_prompt("用中文总结 {group_name} 这个群，200 字以内。")

    assert any("{messages}" in error for error in errors)


def test_an_unknown_placeholder_is_caught_when_saved_not_at_three_in_the_morning() -> None:
    """未知占位符会让 str.format 抛 KeyError。

    不在保存时拦下，它就留到下一次定时执行才发作：每个群逐一失败，最后落一份
    空报告，而用户以为自己只是改了几句措辞。
    """
    errors = validate_prompt("按 {topic} 归类：\n{messages}")

    assert any("{topic}" in error for error in errors)


def test_positional_placeholders_are_rejected_too() -> None:
    """``{}`` 与 ``{0}`` 同样会在 format 时抛错，只是抛的不是 KeyError。"""
    assert validate_prompt("{}\n{messages}")
    assert validate_prompt("{0}\n{messages}")


def test_an_unbalanced_brace_is_rejected() -> None:
    assert validate_prompt("总结如下：{messages")


def test_an_escaped_brace_is_not_mistaken_for_a_placeholder() -> None:
    """``{{`` 是字面量花括号，写 JSON 示例的提示词需要它。"""
    assert validate_prompt('输出 {{"topic": "..."}} 这样的 JSON：\n{messages}') == []


def test_a_prompt_past_the_length_limit_is_rejected() -> None:
    errors = validate_prompt("{messages}" + "凑" * MAX_PROMPT_CHARS)

    assert any(str(MAX_PROMPT_CHARS) in error for error in errors)


def test_every_documented_placeholder_actually_works() -> None:
    """对用户承诺可用的占位符，逐个都得能填上。"""
    template = "".join(f"[{{{field}}}]" for field in PROMPT_FIELDS)

    assert validate_prompt(template) == []
    assert render_prompt(
        template, group_id="123", group_name="测试群", messages="[甲] 在吗"
    ) == "[测试群][123][[甲] 在吗]"


def test_rendering_a_broken_template_says_what_is_wrong() -> None:
    """手改 config.yaml 绕过了保存校验时，报错也要说人话，而不是一句 KeyError。"""
    try:
        render_prompt("{topic}", group_id="1", group_name="群", messages="x")
    except ValueError as exc:
        assert "{topic}" in str(exc)
    else:  # pragma: no cover - 期望抛错
        raise AssertionError("损坏的模板必须抛错")


# --------------------------------------------------------------------------- #
# 配置读写
# --------------------------------------------------------------------------- #


def test_no_summary_section_means_the_builtin_prompt(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("qq_uin: '1'\n", encoding="utf-8")

    assert load_config(path, path_base=tmp_path).summary.prompt == ""


def test_saving_the_prompt_leaves_the_rest_of_the_file_alone(tmp_path: Path) -> None:
    """写回只替换 summary 段落，和 schedule 的写回是同一条规矩。"""
    path = tmp_path / "config.yaml"
    path.write_text(
        "qq_uin: '1'\nlookback_hours: 6\nschedule:\n  enabled: true\n",
        encoding="utf-8",
    )
    prompt = "只列待办，其余不要：\n{messages}"

    write_config_section(SUMMARY_KEY, {"prompt": prompt}, path=path)

    cfg = load_config(path, path_base=tmp_path)
    assert cfg.summary.prompt == prompt
    assert cfg.qq_uin == "1"
    assert cfg.lookback_hours == 6
    assert cfg.schedule_raw == {"enabled": True}


def test_a_multiline_prompt_survives_the_yaml_round_trip(tmp_path: Path) -> None:
    """提示词天然是多行带中文的，YAML 转义把它写坏了就是静默改词。"""
    path = tmp_path / "config.yaml"
    prompt = "第一行\n第二行：「引号」与 #号\n\n{messages}\n"

    write_config_section(SUMMARY_KEY, {"prompt": prompt}, path=path)

    assert load_config(path, path_base=tmp_path).summary.prompt == prompt


# --------------------------------------------------------------------------- #
# Web 入口
# --------------------------------------------------------------------------- #


class _FakeRunner:
    def snapshot(self) -> dict[str, Any]:
        return {
            "last_run": None,
            "last_skipped_at": None,
            "last_skipped_reason": None,
            "job": {"state": "idle", "message": "就绪"},
        }


class _FakeScheduler:
    def __init__(self) -> None:
        self.config = ScheduleConfig()

    def snapshot(self) -> dict[str, Any]:
        return {
            "config": to_api_payload(self.config),
            "running": True,
            "next_run_at": None,
            "next_run_text": "未启用",
            "config_errors": {},
        }


class _Console:
    """起一个真的 Web 控制台，并带上已认证会话所需的 Cookie 与 CSRF 令牌。"""

    def __init__(self, tmp_path: Path) -> None:
        self.cfg = AppConfig(qq_uin="123456789")
        self.cfg.web.port = 0
        self.config_path = tmp_path / "config.yaml"
        self.config_path.write_text("qq_uin: '123456789'\n", encoding="utf-8")
        self.server = start_web_server(
            self.cfg,
            open_browser=False,
            background=True,
            runner=_FakeRunner(),
            scheduler=_FakeScheduler(),
            config_path=self.config_path,
        )
        self.cookie, self.csrf = self._bootstrap()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def request(
        self,
        method: str,
        path: str,
        *,
        payload: Any = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        status, _, body = self._raw(method, path, payload=payload, headers=headers)
        return status, (json.loads(body) if body else {})

    def get_prompt(self) -> dict[str, Any]:
        status, data = self.request("GET", "/api/prompt")
        assert status == 200, data
        return data

    def put_prompt(self, prompt: Any) -> tuple[int, dict[str, Any]]:
        return self.request(
            "PUT",
            "/api/prompt",
            payload={"prompt": prompt},
            headers={
                "Origin": self.server.origin,
                "X-CSRF-Token": self.csrf,
            },
        )

    def saved_section(self) -> Any:
        raw = yaml.safe_load(self.config_path.read_text(encoding="utf-8")) or {}
        return raw.get(SUMMARY_KEY)

    # -- 内部 --------------------------------------------------------------- #

    def _raw(
        self,
        method: str,
        path: str,
        *,
        payload: Any = None,
        headers: dict[str, str] | None = None,
        cookie: bool = True,
    ) -> tuple[int, dict[str, str], bytes]:
        host, port = self.server.server_address[:2]
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        request_headers = dict(headers or {})
        if cookie and getattr(self, "cookie", ""):
            request_headers.setdefault("Cookie", self.cookie)
        if body is not None:
            request_headers.setdefault("Content-Type", "application/json")
        connection = http.client.HTTPConnection(host, port, timeout=5)
        try:
            connection.request(method, path, body=body, headers=request_headers)
            response = connection.getresponse()
            return (
                response.status,
                {k.lower(): v for k, v in response.getheaders()},
                response.read(),
            )
        finally:
            connection.close()

    def _bootstrap(self) -> tuple[str, str]:
        parsed = urlparse(self.server.bootstrap_url)
        status, headers, _ = self._raw(
            "GET", parsed.path + "?" + parsed.query, cookie=False
        )
        assert status == 303
        cookie = headers["set-cookie"].split(";", 1)[0]
        self.cookie = cookie
        _, _, index = self._raw("GET", "/")
        match = re.search(
            rb'<meta name="qqdigest-csrf" content="([A-Za-z0-9_-]+)"', index
        )
        assert match is not None
        return cookie, match.group(1).decode("ascii")


def test_the_console_shows_the_prompt_that_is_actually_in_use(tmp_path: Path) -> None:
    """没自定义过也得看得见内容——否则用户面对的是一个空框，无从改起。"""
    console = _Console(tmp_path)
    try:
        data = console.get_prompt()
    finally:
        console.close()

    assert data["is_default"] is True
    assert data["prompt"] == ""
    assert data["effective_prompt"] == DEFAULT_PROMPT
    assert data["placeholders"] == list(PROMPT_FIELDS)


def test_a_saved_prompt_takes_effect_without_restarting(tmp_path: Path) -> None:
    """配置在进程启动时读一次。只落盘不更新内存，用户会以为保存没生效。"""
    console = _Console(tmp_path)
    prompt = "逐条列出待办：\n{messages}"
    try:
        status, data = console.put_prompt(prompt)

        assert status == 200, data
        assert data["is_default"] is False
        assert data["effective_prompt"] == prompt
        assert console.cfg.summary.prompt == prompt
        assert console.saved_section() == {"prompt": prompt}
        assert console.get_prompt()["prompt"] == prompt
    finally:
        console.close()


def test_an_empty_prompt_goes_back_to_the_builtin_one(tmp_path: Path) -> None:
    """「恢复默认」就是清空——存一份默认全文的副本，日后默认改进了它也跟不上。"""
    console = _Console(tmp_path)
    try:
        console.put_prompt("先随便存一个：\n{messages}")

        status, data = console.put_prompt("   ")

        assert status == 200, data
        assert data["is_default"] is True
        assert data["effective_prompt"] == DEFAULT_PROMPT
        assert console.cfg.summary.prompt == ""
    finally:
        console.close()


def test_an_invalid_prompt_is_refused_and_nothing_is_written(tmp_path: Path) -> None:
    console = _Console(tmp_path)
    try:
        console.put_prompt("能用的一版：\n{messages}")

        status, data = console.put_prompt("换成 {topic} 分类")

        assert status == 400
        assert data["errors"]
        assert console.cfg.summary.prompt == "能用的一版：\n{messages}"
        assert console.saved_section() == {"prompt": "能用的一版：\n{messages}"}
    finally:
        console.close()


def test_a_prompt_that_is_not_a_string_is_refused(tmp_path: Path) -> None:
    console = _Console(tmp_path)
    try:
        status, _ = console.put_prompt(42)
    finally:
        console.close()

    assert status == 400


def test_saving_the_prompt_needs_the_same_credentials_as_any_other_change(
    tmp_path: Path,
) -> None:
    """写配置的接口不能比 /api/schedule 松：漏掉 CSRF 令牌就该被拒。"""
    console = _Console(tmp_path)
    try:
        status, _ = console.request(
            "PUT",
            "/api/prompt",
            payload={"prompt": "{messages}"},
            headers={"Origin": console.server.origin},
        )
    finally:
        console.close()

    assert status == 403
