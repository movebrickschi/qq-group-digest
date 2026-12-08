"""摘要后端的可用性自检：整轮摘要开跑之前，先确认模型这一路真的通。

存在的理由是一类**不会报错的失败**：选了本机 Ollama，但 Ollama 没装、装了没启动，或者
配置里那个模型压根没拉过。这时每个群的总结请求都失败，而两条流水线逐群 ``except`` 只在
控制台留一行红字，报告照样生成——只是一个群都没有。用户看到的现象是「总结不出来内容」，
页面上没有任何一处告诉他问题出在模型后端。

于是把「后端能不能用」提前到一轮摘要之前判定一次（:func:`ensure_llm_ready`），不通就抛
:class:`LlmUnavailableError`，由 ``JobRunner`` 记成本轮失败、显示到控制台状态行。同一份
判定还供设置抽屉的「检测」按钮使用，所以除了「行不行」，结果里还要带上「哪儿不对」
（``detail``）与「怎么修」（``hint``）——只说一句「连不上」等于没说。

本机 Ollama 的三种不通刻意分开，因为修法完全不同：找不到程序要去装、程序在但服务没起
要打开它、服务在但模型没拉要 ``ollama pull``。
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from .config import LLM_API_KEY_ENV, LLMConfig, OllamaConfig, OpenAIConfig

#: 后端就绪。
STATUS_OK = "ok"
#: 连不上，且这台机器上找不到 Ollama 程序——多半没装。
STATUS_NOT_INSTALLED = "not_installed"
#: 连不上，但 Ollama 程序在——装了没启动。
STATUS_NOT_RUNNING = "not_running"
#: 服务在，但配置里那个模型没拉过。
STATUS_MODEL_MISSING = "model_missing"
#: 有响应但不像 Ollama（HTTP 错误码、响应结构不对、读超时）。
STATUS_UNREACHABLE = "unreachable"
#: 选了云端后端却没有可用的 API Key。
STATUS_NO_API_KEY = "no_api_key"

#: 自检的超时（秒）。与 ``OllamaConfig.timeout_seconds``（默认 180 秒，那是等模型生成）
#: 不是一回事：``/api/tags`` 只读本机的模型清单，服务在时实测 200 ms 上下。
#:
#: 取 5 而不是更短，是因为超时的代价不对称：多等两秒只发生在本来就要失败的那一轮，
#: 而判早了会把一台只是磁盘卡了一下的机器判成「连不上」，从而拦掉一轮本来能跑的摘要。
#: 连接被拒不吃这个超时（Windows 上实测 2.2 秒返回）；连接阶段真超时了也仍归为「连不上」。
PROBE_TIMEOUT_SECONDS = 5.0

#: 列出已装模型的 Ollama 端点。
TAGS_PATH = "/api/tags"

#: 官方下载页，放进提示里，省得用户自己搜到一堆镜像站。
OLLAMA_DOWNLOAD_URL = "https://ollama.com/download"

#: 提示里最多列几个已装模型：列全了会把一行状态撑成一屏。
_MAX_LISTED_MODELS = 6

#: 异常原因的长度上限。原始异常消息可能带完整 URL 或响应体片段，这里只取类型名，
#: 上限是最后一道保险。
_MAX_REASON_CHARS = 120

#: Ollama 可执行文件在各平台的固定落点。PATH 里找不到时按这些位置兜一遍——Windows
#: 安装器默认装到 LocalAppData，而它是否进 PATH 取决于安装时的选项与是否重开过终端。
_WINDOWS_EXECUTABLE_CANDIDATES = (
    ("LOCALAPPDATA", ("Programs", "Ollama", "ollama.exe")),
    ("ProgramFiles", ("Ollama", "ollama.exe")),
    ("ProgramW6432", ("Ollama", "ollama.exe")),
    ("ProgramFiles(x86)", ("Ollama", "ollama.exe")),
)

_POSIX_EXECUTABLE_CANDIDATES = (
    "/usr/local/bin/ollama",
    "/usr/bin/ollama",
    "/opt/homebrew/bin/ollama",
    "/Applications/Ollama.app/Contents/Resources/ollama",
)


class LlmUnavailableError(RuntimeError):
    """摘要后端不可用：没装、没启动、模型没拉、或缺 API Key。

    与「模型返回了奇怪的内容」区分开：那种情况摘要照样产出，只是质量差；这个异常代表
    这一路根本走不通，重试多少次结果都一样，必须先由人去修。
    """


@dataclass(frozen=True)
class LlmHealth:
    """一次自检的结果。

    ``detail`` 说现象、``hint`` 说修法，分开存是为了让页面能分行显示，而拼起来
    （:attr:`summary`）又正好是异常消息该有的样子。``installed`` 只对本机 Ollama 有
    意义（云端恒为 ``None``）：它是把「没装」和「没启动」分开的唯一依据。
    """

    provider: str
    status: str
    detail: str
    hint: str = ""
    base_url: str = ""
    model: str = ""
    models: tuple[str, ...] = ()
    installed: bool | None = None

    @property
    def ok(self) -> bool:
        """后端是否可用。"""
        return self.status == STATUS_OK

    @property
    def summary(self) -> str:
        """一行话：现象 + 修法，用于异常消息与控制台。"""
        return f"{self.detail}；{self.hint}" if self.hint else self.detail

    def as_dict(self) -> dict[str, Any]:
        """JSON 安全的响应体（``POST /api/llm/health``）。

        不含 API Key，也不含原始异常消息——``detail`` / ``hint`` 都是本模块拼出来的
        固定文案加上地址与模型名。
        """
        return {
            "provider": self.provider,
            "status": self.status,
            "ok": self.ok,
            "detail": self.detail,
            "hint": self.hint,
            "summary": self.summary,
            "base_url": self.base_url,
            "model": self.model,
            "models": list(self.models),
            "installed": self.installed,
        }


def _executable_candidates(env: Mapping[str, str]) -> list[Path]:
    """按平台列出 Ollama 可执行文件的固定候选路径。"""
    if os.name == "nt":
        candidates: list[Path] = []
        for key, tail in _WINDOWS_EXECUTABLE_CANDIDATES:
            base = env.get(key)
            if base:
                candidates.append(Path(base).joinpath(*tail))
        return candidates

    candidates = [Path(item) for item in _POSIX_EXECUTABLE_CANDIDATES]
    home = env.get("HOME")
    if home:
        candidates.append(Path(home) / ".local" / "bin" / "ollama")
    return candidates


def find_ollama_executable(
    environment: Mapping[str, str] | None = None,
) -> Path | None:
    """找出这台机器上的 ollama 可执行文件；找不到返回 ``None``。

    先查 PATH（``shutil.which`` 在 Windows 上会照 ``PATHEXT`` 补后缀），再查各平台的
    默认安装位置。找不到**不等于**一定没装（可以装在任意目录），所以
    :data:`STATUS_NOT_INSTALLED` 的提示词里同时给了「若确认已装则手动启动」这条路。
    """
    env = os.environ if environment is None else environment
    on_path = shutil.which("ollama", path=env.get("PATH"))
    if on_path:
        return Path(on_path)
    for candidate in _executable_candidates(env):
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            # 路径来自环境变量，可能指向一个已断开的网络盘；探测不该因此中断。
            continue
    return None


@dataclass(frozen=True)
class _Probe:
    """``/api/tags`` 的一次请求结果。``offline`` 单独占一位而不是靠 ``reason`` 的字样
    判断：连不上与「连上了但不对」的修法不同，靠字符串匹配区分迟早会错。"""

    models: tuple[str, ...] | None
    reason: str
    offline: bool


def _reason(exc: Exception) -> str:
    """异常 → 一句短原因。只取类型名，避免把 URL、令牌、响应体带进页面。"""
    return type(exc).__name__[:_MAX_REASON_CHARS]


def _parse_models(payload: Any) -> tuple[str, ...] | None:
    """从 ``/api/tags`` 的响应里取模型名；结构不对返回 ``None``。"""
    if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
        return None
    names: set[str] = set()
    for item in payload["models"]:
        if not isinstance(item, dict):
            continue
        name = item.get("name") or item.get("model")
        if isinstance(name, str) and name.strip():
            names.add(name.strip())
    return tuple(sorted(names))


def _probe_tags(
    base_url: str,
    *,
    request_get: Callable[..., Any],
    timeout: float,
) -> _Probe:
    """请求 ``/api/tags``，把各类失败归成「连不上」与「连上了但不对」两类。"""
    try:
        response = request_get(f"{base_url}{TAGS_PATH}", timeout=timeout)
        response.raise_for_status()
        models = _parse_models(response.json())
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        return _Probe(None, _reason(exc), True)
    except httpx.TimeoutException:
        return _Probe(None, f"响应超时（{timeout:g} 秒）", False)
    except httpx.HTTPStatusError as exc:
        return _Probe(None, f"HTTP {exc.response.status_code}", False)
    except Exception as exc:  # noqa: BLE001 - 自检本身绝不能把调用方带崩
        return _Probe(None, _reason(exc), False)
    if models is None:
        return _Probe(None, "响应不是 Ollama 的模型列表", False)
    return _Probe(models, "", False)


def _tagged(name: str) -> str:
    """模型名归一化：Ollama 里不写标签等价于 ``:latest``，比较前先补齐。"""
    text = name.strip().lower()
    if not text:
        return ""
    return text if ":" in text else f"{text}:latest"


def _model_present(model: str, models: tuple[str, ...]) -> bool:
    """配置里的模型是否已经拉到本机。"""
    return _tagged(model) in {_tagged(item) for item in models}


def _offline_health(
    base_url: str, model: str, *, installed: bool
) -> LlmHealth:
    """连不上时的结论：按「程序在不在」分成没装与没启动两种。"""
    detail = f"连不上本地 Ollama（{base_url}）"
    if installed:
        return LlmHealth(
            provider="ollama",
            status=STATUS_NOT_RUNNING,
            detail=f"{detail}：Ollama 已安装但没有在运行",
            hint="请先启动 Ollama（开始菜单里打开 Ollama，或在终端执行 ollama serve）",
            base_url=base_url,
            model=model,
            installed=True,
        )
    return LlmHealth(
        provider="ollama",
        status=STATUS_NOT_INSTALLED,
        detail=f"{detail}：这台电脑上没有找到 Ollama",
        hint=(
            f"先安装并启动 Ollama（{OLLAMA_DOWNLOAD_URL}）再拉取模型；"
            "若确认已装，请手动启动它，或在设置里改用云端 API"
        ),
        base_url=base_url,
        model=model,
        installed=False,
    )


def _model_health(
    base_url: str, model: str, models: tuple[str, ...]
) -> LlmHealth:
    """服务在的情况下，按配置里那个模型拉没拉过给结论。"""
    if _model_present(model, models):
        return LlmHealth(
            provider="ollama",
            status=STATUS_OK,
            detail=f"本地 Ollama 已就绪（{base_url} · {model}）",
            base_url=base_url,
            model=model,
            models=models,
            installed=True,
        )
    listed = "、".join(models[:_MAX_LISTED_MODELS])
    available = f"；本机已有：{listed}" if listed else ""
    missing = (
        f"本地 Ollama 已启动，但没有模型 {model}"
        if models
        else "本地 Ollama 已启动，但一个模型都没有"
    )
    return LlmHealth(
        provider="ollama",
        status=STATUS_MODEL_MISSING,
        detail=missing,
        hint=f"先拉取模型：ollama pull {model}{available}",
        base_url=base_url,
        model=model,
        models=models,
        installed=True,
    )


def check_ollama(
    cfg: OllamaConfig,
    *,
    request_get: Callable[..., Any] = httpx.get,
    timeout: float = PROBE_TIMEOUT_SECONDS,
    environment: Mapping[str, str] | None = None,
) -> LlmHealth:
    """检查本机 Ollama：能不能连上、模型拉没拉过。

    :param cfg: 要检查的本机后端配置（地址与模型名）。
    :param request_get: HTTP GET，默认 ``httpx.get``（测试注入假实现）。
    :param timeout: 单次请求超时秒数，见 :data:`PROBE_TIMEOUT_SECONDS`。
    :param environment: 查找可执行文件用的环境变量，默认 ``os.environ``。
    :return: :class:`LlmHealth`。本函数**不抛异常**——它是诊断，任何失败都该变成一个
        能读的结论，而不是又一个需要上层去猜的异常。
    """
    base_url = cfg.base_url.strip().rstrip("/") or OllamaConfig().base_url
    model = cfg.model.strip()
    probe = _probe_tags(base_url, request_get=request_get, timeout=timeout)

    if probe.offline:
        installed = find_ollama_executable(environment) is not None
        return _offline_health(base_url, model, installed=installed)
    if probe.models is None:
        return LlmHealth(
            provider="ollama",
            status=STATUS_UNREACHABLE,
            detail=f"本地 Ollama 检测失败（{base_url}：{probe.reason}）",
            hint=f"确认 {base_url} 是 Ollama 的监听地址，且服务正常运行",
            base_url=base_url,
            model=model,
        )
    return _model_health(base_url, model, probe.models)


def check_openai(cfg: OpenAIConfig) -> LlmHealth:
    """检查云端后端：只看有没有 API Key，不发任何请求。

    刻意不联网试一发：云端调用按量计费，为了一次「检测」去烧一次请求不合适，而缺 Key
    是这一路唯一能在本地判定的硬失败——其余（模型名写错、余额不足）只有真正调用才知道。
    """
    base_url = cfg.base_url.strip().rstrip("/")
    model = cfg.model.strip()
    if not cfg.api_key.strip():
        return LlmHealth(
            provider="openai",
            status=STATUS_NO_API_KEY,
            detail="云端 API 没有可用的 API Key",
            hint=f"在设置里填写 API Key，或设置环境变量 {LLM_API_KEY_ENV}",
            base_url=base_url,
            model=model,
        )
    return LlmHealth(
        provider="openai",
        status=STATUS_OK,
        detail=f"云端 API 已配置（{base_url} · {model}）",
        hint="",
        base_url=base_url,
        model=model,
    )


def check_llm(
    llm: LLMConfig,
    *,
    request_get: Callable[..., Any] = httpx.get,
    timeout: float = PROBE_TIMEOUT_SECONDS,
    environment: Mapping[str, str] | None = None,
) -> LlmHealth:
    """按 ``llm.provider`` 分派到 :func:`check_openai` 或 :func:`check_ollama`。"""
    if llm.provider == "openai":
        return check_openai(llm.openai)
    return check_ollama(
        llm.ollama,
        request_get=request_get,
        timeout=timeout,
        environment=environment,
    )


def ensure_llm_ready(
    llm: LLMConfig,
    *,
    request_get: Callable[..., Any] = httpx.get,
    timeout: float = PROBE_TIMEOUT_SECONDS,
    environment: Mapping[str, str] | None = None,
) -> LlmHealth:
    """后端不可用就抛 :class:`LlmUnavailableError`，可用则返回自检结果。

    两条流水线在开跑前调用它。放在解密 / 扫库**之前**：那两步要花几十秒，而模型没起
    的话它们做的全是无用功，最后还只落一份空报告。
    """
    health = check_llm(
        llm,
        request_get=request_get,
        timeout=timeout,
        environment=environment,
    )
    if not health.ok:
        raise LlmUnavailableError(health.summary)
    return health
