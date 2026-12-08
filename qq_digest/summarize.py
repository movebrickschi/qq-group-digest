"""Summarize group chats via Ollama."""

from __future__ import annotations

from dataclasses import dataclass
from string import Formatter

import httpx

from .config import LLM_API_KEY_ENV, LLMConfig, OllamaConfig, OpenAIConfig
from .llm_health import LlmUnavailableError
from .messages import ChatMessage


@dataclass
class GroupDigest:
    group_id: str
    group_name: str
    message_count: int
    summary: str


#: 内置提示词。
#:
#: 给的是一份**字面模板**而不是「要写哪几件事」的清单：本地小模型照着抄一个形状，比让
#: 它自己决定怎么排稳得多。原先那版列的是 ``1. 一句话主题 / 2. 要点 / …``，模型有时把
#: 序号当字段编号照抄、内容换到下一行，摘要开头就成了光秃秃一句「1. 一句话主题」；有时
#: 干脆自己发明 ``### / ####`` 小节，跟报告本身的 ``#`` / ``##`` 层级打架。
#:
#: 字段名加粗是有意的：控制台把段首粗体当字段名上色，每一段因此都有现成的视觉锚点。
#: 字段名本身（主题 / 要点 / 待办 / 链接）与 :data:`qq_digest.report._FIELD_LABELS`
#: 对应——总览要靠它剥掉字段名只留主题句，改这里就要一起改那里。
DEFAULT_PROMPT = """你是群聊摘要助手。读下面某 QQ 群最近的消息，用中文写一份摘要。

严格按下面的格式输出，不要加标题、不要分小节、不要写结语：

**主题**：<一句话说清这个群在聊什么，30 字以内>
**要点**：
- <一条 40 字以内，按重要性排，3 到 5 条>
**待办**：<一句话；没有写「无」>
**链接**：<URL 或 @某人，多个用空格隔开；没有写「无」>

规则：
- 只写消息里出现过的内容，不推测、不补全
- 忽略表情、复读、刷屏、纯闲聊
- 「**主题**：」后面直接跟内容，不要换行再写
- 不要使用 # 号标题，报告已经有自己的层级
- 全文 250 字以内，不要输出思考过程

群名：{group_name}
群号：{group_id}
消息：
{messages}
"""

#: 提示词模板里允许出现的占位符。
PROMPT_FIELDS = ("group_name", "group_id", "messages")

#: 必须出现的占位符。少了它，送进模型的就是一份没有聊天记录的指令，而模型照样会
#: 回一段像模像样的摘要——整篇都是编的，且从结果上看不出来。
REQUIRED_PROMPT_FIELDS = ("messages",)

#: 提示词长度上限（字符）。上限存在只为挡住误粘贴进来的整篇文档：真正的约束是
#: 模型的上下文窗口，而消息本身还要占掉其中大部分。
MAX_PROMPT_CHARS = 4000

_FIELD_LIST = "、".join(f"{{{field}}}" for field in PROMPT_FIELDS)


def validate_prompt(template: str) -> list[str]:
    """检查自定义提示词，返回中文错误列表；可用时为空列表。

    校验的全部意义在于「现在拒绝，而不是下一次定时执行时逐群失败」：模板要到
    :func:`render_prompt` 才会被 ``str.format`` 展开，那时出错只会在报告里留下一串
    「总结失败」，用户却以为自己刚才只是改了几句措辞。
    """
    errors: list[str] = []
    if len(template) > MAX_PROMPT_CHARS:
        errors.append(
            f"提示词过长（上限 {MAX_PROMPT_CHARS} 字，当前 {len(template)} 字）"
        )

    try:
        fields = [
            name for _, name, _, _ in Formatter().parse(template) if name is not None
        ]
    except ValueError:
        # 花括号不成对时 parse 直接抛错，此时拿不到字段名，后面的检查无从谈起。
        errors.append("提示词里的花括号不成对；字面量花括号要写成 {{ 和 }}")
        return errors

    unknown = [name for name in fields if name not in PROMPT_FIELDS]
    if unknown:
        listed = "、".join(f"{{{name}}}" for name in dict.fromkeys(unknown))
        errors.append(f"无法识别的占位符 {listed}；可用的是 {_FIELD_LIST}")

    missing = [name for name in REQUIRED_PROMPT_FIELDS if name not in fields]
    if missing:
        listed = "、".join(f"{{{name}}}" for name in missing)
        errors.append(f"提示词必须包含 {listed}，否则模型收不到任何聊天记录")
    return errors


def render_prompt(
    template: str, *, group_id: str, group_name: str, messages: str
) -> str:
    """把占位符填成最终提示词；模板不可用时抛 :class:`ValueError`。

    保存时已经校验过，走到这里还失败只有一种来路：有人手改了 ``config.yaml``。
    那也要报出具体哪里不对——``str.format`` 自己抛的 ``KeyError: 'topic'`` 传到页面上
    只是一行没头没尾的英文。
    """
    errors = validate_prompt(template)
    if errors:
        raise ValueError("总结提示词无效：" + "；".join(errors))
    return template.format(
        group_name=group_name, group_id=group_id, messages=messages
    )


def _format_messages(messages: list[ChatMessage]) -> str:
    lines: list[str] = []
    for m in messages:
        name = m.sender_name or m.sender_id or "?"
        lines.append(f"[{name}] {m.text}")
    return "\n".join(lines)


#: 部分模型（qwen3、deepseek-r1 等）会把思维链包在 ``<think>…</think>`` 里，
#: 摘要只取闭合标签之后的正文。
_THINK_CLOSE = "</think>"

#: 采样温度调低：摘要要稳定复述群里说过的话，不需要发散。
_TEMPERATURE = 0.2

#: 模型没吐出任何内容时的占位，避免报告里出现空白卡片。
_EMPTY_SUMMARY = "（模型未返回内容）"


def _strip_think(text: str) -> str:
    """去掉思维链前缀，返回真正的摘要正文。"""
    cleaned = text.strip()
    if _THINK_CLOSE in cleaned:
        cleaned = cleaned.split(_THINK_CLOSE, 1)[-1].strip()
    return cleaned


#: Ollama 的生成端点。
_OLLAMA_GENERATE_PATH = "/api/generate"


def _ollama_error(exc: Exception, cfg: OllamaConfig) -> str:
    """把 httpx 的异常翻成一句能照着修的中文。

    默认的英文异常（``ConnectError: [Errno 111] Connection refused``）会原样落进报告与
    控制台状态行，而看它的人正在等一份中文摘要。逐类翻译，且每一句都带上下一步做什么：
    「连不上」本身不构成一条可执行的信息。
    """
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        return f"连不上本地 Ollama（{cfg.base_url}）：请确认 Ollama 已安装并正在运行"
    if isinstance(exc, httpx.TimeoutException):
        return (
            f"本地 Ollama 超时（{cfg.timeout_seconds} 秒）：模型 {cfg.model} 可能正在"
            "加载或这台机器跑不动它，可调大超时或换更小的模型"
        )
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        # Ollama 对没拉过的模型回 404，而这是本地后端最常见的一种「不通」。
        if code == 404:
            return f"本地 Ollama 里没有模型 {cfg.model}：请先执行 ollama pull {cfg.model}"
        return f"本地 Ollama 返回 HTTP {code}（{cfg.base_url}）"
    return f"本地 Ollama 请求失败（{type(exc).__name__}）"


def _generate_ollama(prompt: str, cfg: OllamaConfig) -> str:
    """调用本机 Ollama 的 ``/api/generate``，返回摘要正文。

    失败一律收敛成带中文原因的 :class:`~qq_digest.llm_health.LlmUnavailableError`：
    调用方（两条流水线）逐群 ``except`` 后只把 ``str(e)`` 打出来，那句话就是用户能看到
    的全部信息。
    """
    url = cfg.base_url.rstrip("/") + _OLLAMA_GENERATE_PATH
    try:
        with httpx.Client(timeout=cfg.timeout_seconds) as client:
            resp = client.post(
                url,
                json={
                    "model": cfg.model,
                    "prompt": prompt,
                    "stream": False,
                    "options": {"temperature": _TEMPERATURE},
                },
            )
            resp.raise_for_status()
            data = resp.json()
    except httpx.HTTPError as exc:
        raise LlmUnavailableError(_ollama_error(exc, cfg)) from exc
    except ValueError as exc:  # 响应不是 JSON
        raise LlmUnavailableError(
            f"本地 Ollama 返回的不是 JSON（{cfg.base_url}）"
        ) from exc
    if not isinstance(data, dict):
        raise LlmUnavailableError(f"本地 Ollama 返回结构异常（{cfg.base_url}）")
    return _strip_think(str(data.get("response") or ""))


def _openai_chat_url(base_url: str) -> str:
    """把服务商根地址规整成 ``/v1/chat/completions``，容忍是否已带 ``/v1``。"""
    base = base_url.rstrip("/")
    if base.endswith("/v1"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def _openai_error(exc: Exception, cfg: OpenAIConfig) -> str:
    """云端一侧的异常翻译，理由同 :func:`_ollama_error`。"""
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        return f"连不上云端 API（{cfg.base_url}）：请检查网络，以及地址是否写对"
    if isinstance(exc, httpx.TimeoutException):
        return f"云端 API 超时（{cfg.timeout_seconds} 秒）：{cfg.base_url}"
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code in {401, 403}:
            return f"云端 API 拒绝了这个 Key（HTTP {code}）：请检查 API Key 是否正确"
        if code == 404:
            return f"云端 API 没有模型 {cfg.model}（HTTP 404）：请检查模型名与根地址"
        if code == 429:
            return f"云端 API 限流或余额不足（HTTP 429）：{cfg.base_url}"
        return f"云端 API 返回 HTTP {code}（{cfg.base_url}）"
    return f"云端 API 请求失败（{type(exc).__name__}）"


def _generate_openai(prompt: str, cfg: OpenAIConfig) -> str:
    """调用任意 OpenAI 兼容云端的 ``/v1/chat/completions``，返回摘要正文。

    缺 API Key 时直接抛出可读错误，而不是把一个 401 丢回去——群聊内容要上传第三方，
    密钥没配好时应当明确拦下，并提示可用环境变量兜底。
    """
    if not cfg.api_key:
        raise LlmUnavailableError(
            f"未配置云端 API Key：请在设置里填写，或设置环境变量 {LLM_API_KEY_ENV}"
        )
    url = _openai_chat_url(cfg.base_url)
    try:
        with httpx.Client(timeout=cfg.timeout_seconds) as client:
            resp = client.post(
                url,
                headers={"Authorization": f"Bearer {cfg.api_key}"},
                json={
                    "model": cfg.model,
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": _TEMPERATURE,
                    "stream": False,
                },
            )
            resp.raise_for_status()
            data = resp.json()
    except httpx.HTTPError as exc:
        raise LlmUnavailableError(_openai_error(exc, cfg)) from exc
    except ValueError as exc:  # 响应不是 JSON
        raise LlmUnavailableError(f"云端 API 返回的不是 JSON（{cfg.base_url}）") from exc
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError(f"云端返回结构异常：{exc}") from exc
    return _strip_think(str(content or ""))


def summarize_group(
    group_id: str,
    group_name: str,
    messages: list[ChatMessage],
    llm: LLMConfig,
    *,
    template: str = "",
) -> GroupDigest:
    """总结一个群。``template`` 为空表示用 :data:`DEFAULT_PROMPT`。

    空串而不是 ``None`` 作为「用默认」的记号，是为了和配置里的表示保持一致：
    ``summary.prompt`` 缺省即空串，两边不必各转一次。

    后端由 ``llm.provider`` 决定：``openai`` 走云端 API，其余一律走本机 Ollama。
    """
    prompt = render_prompt(
        template.strip() or DEFAULT_PROMPT,
        group_name=group_name or group_id,
        group_id=group_id,
        messages=_format_messages(messages),
    )
    if llm.provider == "openai":
        text = _generate_openai(prompt, llm.openai)
    else:
        text = _generate_ollama(prompt, llm.ollama)
    return GroupDigest(
        group_id=group_id,
        group_name=group_name or group_id,
        message_count=len(messages),
        summary=text or _EMPTY_SUMMARY,
    )
