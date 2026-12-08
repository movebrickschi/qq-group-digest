"""设置抽屉里「摘要范围」与「模型后端」两类配置的校验与序列化。

定时设置住在 :mod:`qq_digest.schedule`、提示词住在 :mod:`qq_digest.summarize`，各自
和它们要驱动的东西放在一起。这两类没有对应的运行时组件——改完只是换几个数字、换一个
后端——所以单独收在这里，:mod:`qq_digest.web` 只负责接线。

与 :mod:`qq_digest.desktop.setup` 的关系：首启向导校验的是同一批字段，但它一遇错就抛
:class:`~qq_digest.desktop.setup.DesktopSetupError` 中止整份配置，而设置抽屉要把错误
逐个挂到对应输入框下面（与 ``PUT /api/schedule`` 的 ``errors`` 同一套约定），所以这里
的校验器返回 ``(值, errors)`` 而不抛异常。两处共用一份 URL 规整会把桌面向导的错误语义
拖进来，得不偿失。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .config import (
    DEFAULT_OPENAI_BASE_URL,
    DEFAULT_OPENAI_MODEL,
    LLM_API_KEY_ENV,
    LLM_PROVIDERS,
    AppConfig,
    LLMConfig,
    OllamaConfig,
    OpenAIConfig,
)

# --------------------------------------------------------------------------- #
# 摘要范围
# --------------------------------------------------------------------------- #

#: ``config.yaml`` 顶层键 → (下限, 上限)。区间都是闭区间，两端都取得到。
#:
#: 上限不是随手定的：回看窗口 720 小时（30 天）已经远超「日报/周报」这个产品形态，
#: 再大只会让一次总结把整个消息库读进内存；每群 5000 条按中文平均长度算已经能撑爆
#: 大多数本地模型的上下文，超过这个数不是配置问题而是用法问题。
SCOPE_LIMITS: dict[str, tuple[int, int]] = {
    "lookback_hours": (1, 720),
    "max_messages_per_group": (1, 5000),
    "min_messages_to_summarize": (0, 1000),
}

#: 各字段在页面上的中文名，用于拼错误文案。
_SCOPE_LABELS = {
    "lookback_hours": "回看窗口（小时）",
    "max_messages_per_group": "每个群最多送入条数",
    "min_messages_to_summarize": "最少消息数门槛",
}


def scope_payload(cfg: AppConfig) -> dict[str, Any]:
    """``GET /api/summary-scope`` 与 ``PUT`` 成功时的响应体。"""
    return {
        "lookback_hours": cfg.lookback_hours,
        "max_messages_per_group": cfg.max_messages_per_group,
        "min_messages_to_summarize": cfg.min_messages_to_summarize,
        "limits": {
            key: {"min": low, "max": high} for key, (low, high) in SCOPE_LIMITS.items()
        },
    }


def _as_int(value: Any) -> int | None:
    """把请求体里的值收成整数；``True`` / ``1.5`` / ``"12abc"`` 一律判非法。

    ``bool`` 要单独挡：它是 ``int`` 的子类，``int(True)`` 得到 1，不拦就会让
    ``{"lookback_hours": true}`` 悄悄存成 1 小时。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r"[+-]?[0-9]{1,9}", text):
            return int(text)
        return None
    return None


def validate_scope(
    payload: dict[str, Any],
    *,
    current: AppConfig,
) -> tuple[dict[str, int] | None, dict[str, str]]:
    """校验摘要范围。

    :param payload: 请求体。缺席的键按 ``current`` 的现值补齐——页面只提交它改过的
        部分时，不该把没碰过的字段重置成默认值。
    :param current: 当前生效的配置。
    :return: ``(values, errors)``。``values`` 是三个键都齐全的整数 dict，可直接写回
        ``config.yaml`` 顶层；任一字段有错时为 ``None``，``errors`` 是字段名 → 中文原因。
    """
    fallback = {
        "lookback_hours": current.lookback_hours,
        "max_messages_per_group": current.max_messages_per_group,
        "min_messages_to_summarize": current.min_messages_to_summarize,
    }
    values: dict[str, int] = {}
    errors: dict[str, str] = {}

    for key, (low, high) in SCOPE_LIMITS.items():
        if key not in payload:
            values[key] = fallback[key]
            continue
        number = _as_int(payload[key])
        if number is None:
            errors[key] = f"{_SCOPE_LABELS[key]}必须是整数"
            continue
        if not low <= number <= high:
            errors[key] = f"{_SCOPE_LABELS[key]}需在 {low} 到 {high} 之间"
            continue
        values[key] = number

    if errors:
        return None, errors
    return values, {}


# --------------------------------------------------------------------------- #
# 模型后端
# --------------------------------------------------------------------------- #

#: 模型名：一行可打印文本即可。各家命名差别太大（``qwen3:8b``、``deepseek-chat``、
#: ``gpt-4o-mini``、带斜杠的 HuggingFace 风格都有），只挡控制字符与超长。
_MODEL_RE = re.compile(r"^[^\x00-\x1f\x7f]{1,128}$")

#: 云端 API Key：可见 ASCII，有长度上限。挡住换行与控制字符——它最终会进
#: ``Authorization`` 请求头，一个换行就能拼出第二个头。
_API_KEY_RE = re.compile(r"^[\x21-\x7e]{1,512}$")

#: 超时秒数的闭区间。低于 5 秒本地模型连首个 token 都吐不出来；高于半小时的等待
#: 已经不是「慢」而是「卡死」，定时任务会被它一直占着闸门。
TIMEOUT_LIMITS = (5, 1800)

#: Ollama 只接受本机回环地址。它没有鉴权，指向局域网/公网的地址等于把一个开放推理
#: 端点当成自己的；真要用远端模型，那是「云端 API」那一路该做的事。
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _normalize_ollama_url(value: Any) -> tuple[str | None, str | None]:
    """规整 Ollama 地址，返回 ``(地址, 错误)``。"""
    raw = str(value or "").strip()
    if not raw:
        return None, "Ollama 地址不能为空"
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError:
        return None, "Ollama 地址无效"
    if (
        parsed.scheme != "http"
        or parsed.hostname not in _LOOPBACK_HOSTS
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
    ):
        return None, "Ollama 地址必须是无凭据的本机回环 HTTP 地址，例如 http://127.0.0.1:11434"
    netloc = parsed.hostname or "127.0.0.1"
    if ":" in netloc and not netloc.startswith("["):
        netloc = f"[{netloc}]"
    if port is not None:
        netloc = f"{netloc}:{port}"
    return urlunsplit(("http", netloc, "", "", "")), None


def _normalize_cloud_url(value: Any) -> tuple[str | None, str | None]:
    """规整云端 API 根地址，返回 ``(地址, 错误)``。

    云端是公网服务商域名，不做回环限制；但仍拒绝带凭据、查询串、片段的畸形地址。
    ``path`` 保留（有的服务商要 ``/v1`` 前缀），只去掉多余的结尾斜杠。
    """
    raw = str(value or "").strip()
    if not raw:
        return None, "云端 API 地址不能为空"
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return None, "云端 API 地址无效"
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        return None, "云端 API 地址必须是无凭据的 http(s) 地址，例如 https://api.deepseek.com"
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", "")), None


@dataclass(frozen=True)
class LlmSettings:
    """一份校验过的模型后端配置，可直接落盘。

    ``api_key`` 是**要写进文件的那个值**，未必等于运行时生效的密钥：用户没重填时它是
    磁盘上的原值，环境变量兜底的那份永远不会出现在这里（详见 :func:`validate_llm`）。
    """

    provider: str
    ollama_base_url: str
    ollama_model: str
    ollama_timeout_seconds: int
    openai_base_url: str
    openai_model: str
    openai_timeout_seconds: int
    api_key: str

    def to_yaml_sections(self) -> dict[str, dict[str, Any]]:
        """→ ``config.yaml`` 的两个顶层段落。

        本机 Ollama 复用顶层 ``ollama`` 段落（``_load_llm`` 就是这么读的），所以这里
        必须一次写两段，不能只写 ``llm``。
        """
        return {
            "ollama": {
                "base_url": self.ollama_base_url,
                "model": self.ollama_model,
                "timeout_seconds": self.ollama_timeout_seconds,
            },
            "llm": {
                "provider": self.provider,
                "openai": {
                    "base_url": self.openai_base_url,
                    "api_key": self.api_key,
                    "model": self.openai_model,
                    "timeout_seconds": self.openai_timeout_seconds,
                },
            },
        }


def env_api_key() -> str:
    """环境变量里的云端密钥（:data:`~qq_digest.config.LLM_API_KEY_ENV`）。"""
    return os.environ.get(LLM_API_KEY_ENV, "").strip()


def stored_api_key(raw_llm: Any) -> str:
    """从 ``config.yaml`` 原始 ``llm`` 段落里取出已保存的密钥。

    刻意不从 :class:`~qq_digest.config.AppConfig` 取：那里的值可能来自环境变量兜底，
    照它写回去就把一个本来只存在于环境里的密钥落到了盘上。
    """
    if not isinstance(raw_llm, dict):
        return ""
    openai_raw = raw_llm.get("openai")
    if not isinstance(openai_raw, dict):
        return ""
    return str(openai_raw.get("api_key") or "").strip()


def llm_payload(cfg: AppConfig, *, saved_api_key: str) -> dict[str, Any]:
    """``GET /api/llm`` 与 ``PUT`` 成功时的响应体。

    响应里**没有**密钥本身，只有它存不存在、存在哪儿：页面要显示的是「已配置」还是
    「要填一个」，把明文回传给浏览器只会让它多躺在一处日志、缓存和 devtools 里。

    :param saved_api_key: ``config.yaml`` 里存着的那份（:func:`stored_api_key`）。
    """
    from_env = env_api_key()
    return {
        "provider": cfg.llm.provider,
        "providers": list(LLM_PROVIDERS),
        "backend_label": cfg.llm.backend_label,
        "active_model": cfg.llm.active_model,
        "ollama": {
            "base_url": cfg.llm.ollama.base_url,
            "model": cfg.llm.ollama.model,
            "timeout_seconds": cfg.llm.ollama.timeout_seconds,
        },
        "openai": {
            "base_url": cfg.llm.openai.base_url,
            "model": cfg.llm.openai.model,
            "timeout_seconds": cfg.llm.openai.timeout_seconds,
            "api_key_set": bool(saved_api_key),
            "api_key_from_env": bool(not saved_api_key and from_env),
            "api_key_env": LLM_API_KEY_ENV,
        },
        "timeout_limits": {"min": TIMEOUT_LIMITS[0], "max": TIMEOUT_LIMITS[1]},
    }


def _timeout(value: Any, fallback: int, label: str) -> tuple[int | None, str | None]:
    number = _as_int(value)
    if number is None:
        return None, f"{label}必须是整数秒"
    low, high = TIMEOUT_LIMITS
    if not low <= number <= high:
        return None, f"{label}需在 {low} 到 {high} 秒之间"
    return number, None


def validate_llm(
    payload: dict[str, Any],
    *,
    current: AppConfig,
    saved_api_key: str,
) -> tuple[LlmSettings | None, dict[str, str]]:
    """校验模型后端设置。

    :param payload: 请求体。嵌套两层：``{"provider": ..., "ollama": {...},
        "openai": {...}}``。缺席的键按当前值补齐。
    :param current: 当前生效的配置。
    :param saved_api_key: ``config.yaml`` 里已存的密钥（:func:`stored_api_key`）。
    :return: ``(settings, errors)``；``errors`` 的键与页面输入框一一对应
        （``provider`` / ``ollama_base_url`` / ``openai_api_key`` …）。

    密钥的三条路径：请求里给了非空值就用新的；``api_key_clear`` 为真就清空；两者都没有
    则原样保留 ``saved_api_key``。「留空 = 不改」是这里唯一说得通的默认——页面上那个框
    永远是空的（我们从不回传明文），把空串当成「清除」会让任何一次改模型名都顺手把
    密钥抹掉。
    """
    errors: dict[str, str] = {}
    ollama_raw = payload.get("ollama")
    ollama_raw = ollama_raw if isinstance(ollama_raw, dict) else {}
    openai_raw = payload.get("openai")
    openai_raw = openai_raw if isinstance(openai_raw, dict) else {}

    provider = str(payload.get("provider") or current.llm.provider).strip().lower()
    if provider not in LLM_PROVIDERS:
        errors["provider"] = "模型后端必须是 ollama 或 openai"

    ollama_url = current.llm.ollama.base_url
    if "base_url" in ollama_raw:
        normalized, reason = _normalize_ollama_url(ollama_raw["base_url"])
        if reason:
            errors["ollama_base_url"] = reason
        else:
            ollama_url = normalized or ollama_url

    ollama_model = str(
        ollama_raw.get("model", current.llm.ollama.model) or ""
    ).strip()
    if not _MODEL_RE.fullmatch(ollama_model):
        errors["ollama_model"] = "Ollama 模型名无效（不能为空或含控制字符）"

    ollama_timeout = current.llm.ollama.timeout_seconds
    if "timeout_seconds" in ollama_raw:
        number, reason = _timeout(
            ollama_raw["timeout_seconds"], ollama_timeout, "Ollama 超时"
        )
        if reason:
            errors["ollama_timeout_seconds"] = reason
        else:
            ollama_timeout = number or ollama_timeout

    openai_url = current.llm.openai.base_url
    if "base_url" in openai_raw:
        normalized, reason = _normalize_cloud_url(openai_raw["base_url"])
        if reason:
            errors["openai_base_url"] = reason
        else:
            openai_url = normalized or openai_url

    openai_model = str(
        openai_raw.get("model", current.llm.openai.model) or ""
    ).strip()
    if not _MODEL_RE.fullmatch(openai_model):
        errors["openai_model"] = "云端模型名无效（不能为空或含控制字符）"

    openai_timeout = current.llm.openai.timeout_seconds
    if "timeout_seconds" in openai_raw:
        number, reason = _timeout(
            openai_raw["timeout_seconds"], openai_timeout, "云端超时"
        )
        if reason:
            errors["openai_timeout_seconds"] = reason
        else:
            openai_timeout = number or openai_timeout

    api_key = saved_api_key
    if openai_raw.get("api_key_clear"):
        api_key = ""
    incoming = openai_raw.get("api_key")
    if isinstance(incoming, str) and incoming.strip():
        candidate = incoming.strip()
        if not _API_KEY_RE.fullmatch(candidate):
            errors["openai_api_key"] = "API Key 含非法字符（只允许可见 ASCII，最长 512 位）"
        else:
            api_key = candidate
    elif incoming is not None and not isinstance(incoming, str):
        errors["openai_api_key"] = "API Key 必须是字符串"

    # 选了云端却没有可用密钥：现在拦下，别等到下一轮总结才 401，而那时用户已经
    # 关掉设置去等报告了。环境变量兜底的那份也算数。
    if provider == "openai" and not api_key and not env_api_key():
        errors.setdefault("openai_api_key", "选择云端后端时必须先填写 API Key")

    if errors:
        return None, errors

    return (
        LlmSettings(
            provider=provider,
            ollama_base_url=ollama_url,
            ollama_model=ollama_model,
            ollama_timeout_seconds=ollama_timeout,
            openai_base_url=openai_url,
            openai_model=openai_model,
            openai_timeout_seconds=openai_timeout,
            api_key=api_key,
        ),
        {},
    )


def validate_llm_probe(
    payload: dict[str, Any],
    *,
    current: AppConfig,
) -> tuple[LLMConfig | None, dict[str, str]]:
    """校验一次「检测后端」请求，返回一份**独立的** :class:`~qq_digest.config.LLMConfig`。

    与 :func:`validate_llm` 有两处刻意的差别：

    - 返回的是新造的配置对象，而不是能落盘的 :class:`LlmSettings`。检测既不写盘也不碰
      运行中的 ``cfg``——用户在表单里试一个地址，不该因为点了「检测」就把它存下来。
    - 云端一路不收密钥：检测只看「有没有 Key」，值取运行中的那份，免得为了检测一次
      而把明文密钥再从浏览器发一遍。

    :param payload: 请求体，形如 ``{"provider": ..., "ollama": {"base_url", "model"}}``；
        缺席的键按当前生效值补齐，空请求体即「按现在的配置检测」。
    :param current: 当前生效的配置。
    :return: ``(llm, errors)``；``errors`` 的键与 :func:`validate_llm` 一致，页面上能挂到
        同一批输入框下面。
    """
    errors: dict[str, str] = {}
    ollama_raw = payload.get("ollama")
    ollama_raw = ollama_raw if isinstance(ollama_raw, dict) else {}

    provider = str(payload.get("provider") or current.llm.provider).strip().lower()
    if provider not in LLM_PROVIDERS:
        errors["provider"] = "模型后端必须是 ollama 或 openai"

    base_url = current.llm.ollama.base_url
    if "base_url" in ollama_raw:
        normalized, reason = _normalize_ollama_url(ollama_raw["base_url"])
        if reason:
            errors["ollama_base_url"] = reason
        else:
            base_url = normalized or base_url

    model = str(ollama_raw.get("model", current.llm.ollama.model) or "").strip()
    if not _MODEL_RE.fullmatch(model):
        errors["ollama_model"] = "Ollama 模型名无效（不能为空或含控制字符）"

    if errors:
        return None, errors

    return (
        LLMConfig(
            provider=provider,
            ollama=OllamaConfig(
                base_url=base_url,
                model=model,
                timeout_seconds=current.llm.ollama.timeout_seconds,
            ),
            openai=OpenAIConfig(
                base_url=current.llm.openai.base_url,
                api_key=current.llm.openai.api_key,
                model=current.llm.openai.model,
                timeout_seconds=current.llm.openai.timeout_seconds,
            ),
        ),
        {},
    )


def apply_llm(cfg: AppConfig, settings: LlmSettings) -> None:
    """把校验过的设置写进运行中的 :class:`AppConfig`。

    配置只在进程启动时读一次，少了这一步下一轮摘要仍走旧后端，用户会以为保存没生效。
    密钥沿用 ``load_config`` 的规则：文件值优先，为空时回落环境变量。
    """
    cfg.llm.provider = settings.provider
    cfg.llm.ollama.base_url = settings.ollama_base_url
    cfg.llm.ollama.model = settings.ollama_model
    cfg.llm.ollama.timeout_seconds = settings.ollama_timeout_seconds
    cfg.llm.openai.base_url = settings.openai_base_url
    cfg.llm.openai.model = settings.openai_model
    cfg.llm.openai.timeout_seconds = settings.openai_timeout_seconds
    cfg.llm.openai.api_key = settings.api_key or env_api_key()


def apply_scope(cfg: AppConfig, values: dict[str, int]) -> None:
    """把校验过的摘要范围写进运行中的 :class:`AppConfig`（理由同 :func:`apply_llm`）。"""
    cfg.lookback_hours = values["lookback_hours"]
    cfg.max_messages_per_group = values["max_messages_per_group"]
    cfg.min_messages_to_summarize = values["min_messages_to_summarize"]


# --------------------------------------------------------------------------- #
# 关于
# --------------------------------------------------------------------------- #


def about_payload(
    cfg: AppConfig,
    *,
    config_path: Any,
    console_url: str = "",
) -> dict[str, Any]:
    """``GET /api/about`` 的响应体：版本与这台机器上的实际落点，全部只读。

    存在的理由是「东西到底存哪了」这个问题：报告、解密库、消息库散在三个目录，配置
    文件在桌面版里还不在项目下。它们都不该在页面上可改（改了要搬数据），但得看得见。

    :param console_url: 控制台**实际绑定**的地址。必须由调用方给出，不能照
        ``cfg.web.port`` 拼——桌面版的配置里那一项是 ``0``（让系统挑一个空闲端口），
        照它显示会给出 ``http://127.0.0.1:0`` 这种打不开的地址。缺省时退回配置值，
        那是纯 CLI 场景，两者本来就一致。
    """
    from . import __version__

    return {
        "version": __version__,
        "qq_uin": cfg.qq_uin,
        "backend_label": cfg.llm.backend_label,
        "active_model": cfg.llm.active_model,
        "config_path": str(config_path),
        "paths": {
            "reports_dir": str(cfg.paths.reports_dir),
            "decrypted_dir": str(cfg.paths.decrypted_dir),
            "state_file": str(cfg.paths.state_file),
            "onebot_db": str(cfg.onebot.db_path),
        },
        "web": {"url": console_url or f"http://{cfg.web.host}:{cfg.web.port}"},
    }
