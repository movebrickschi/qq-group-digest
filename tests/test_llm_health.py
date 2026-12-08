"""摘要后端自检：把「总结不出来内容」变成一句说得清的原因。

这组用例盯的不是「能不能连上」，而是三件更要紧的事：

1. 连不上时能分清**没装**和**装了没启动**——两者要用户做的事完全不同；
2. 服务起着但模型没拉时不放行——那样每个群都会 404，报告照样是空的；
3. 不可用时是**开跑前**就抛，而不是扫完库、解完密再交一份一个群都没有的报告。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest

from qq_digest import pipeline
from qq_digest.config import AppConfig, LLMConfig, OllamaConfig, OpenAIConfig
from qq_digest.llm_health import (
    STATUS_MODEL_MISSING,
    STATUS_NO_API_KEY,
    STATUS_NOT_INSTALLED,
    STATUS_NOT_RUNNING,
    STATUS_OK,
    STATUS_UNREACHABLE,
    LlmUnavailableError,
    check_llm,
    check_ollama,
    check_openai,
    ensure_llm_ready,
    find_ollama_executable,
)
from qq_digest.onebot import pipeline as onebot_pipeline

BASE_URL = "http://127.0.0.1:11434"


class _Response:
    """够用的 httpx 响应替身：只需要 ``raise_for_status`` 与 ``json``。"""

    def __init__(self, payload: Any, status_code: int = 200) -> None:
        self.payload = payload
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            request = httpx.Request("GET", f"{BASE_URL}/api/tags")
            httpx.Response(self.status_code, request=request).raise_for_status()

    def json(self) -> Any:
        return self.payload


def _tags(*names: str) -> Any:
    """构造 ``/api/tags`` 的响应体。"""
    return {"models": [{"name": name} for name in names]}


def _responder(payload: Any, status_code: int = 200) -> Any:
    def get(url: str, *, timeout: float) -> _Response:
        assert url == f"{BASE_URL}/api/tags"
        assert timeout > 0
        return _Response(payload, status_code)

    return get


def _raiser(exc: Exception) -> Any:
    def get(_url: str, *, timeout: float) -> _Response:
        raise exc

    return get


def _ollama(model: str = "qwen3:8b") -> OllamaConfig:
    return OllamaConfig(base_url=BASE_URL, model=model)


# --------------------------------------------------------------------------- #
# 本机 Ollama
# --------------------------------------------------------------------------- #


def test_a_running_ollama_with_the_model_pulled_is_ready() -> None:
    health = check_ollama(
        _ollama(), request_get=_responder(_tags("qwen3:8b", "gemma3:4b"))
    )

    assert health.status == STATUS_OK
    assert health.ok is True
    assert health.hint == ""
    assert health.models == ("gemma3:4b", "qwen3:8b")


@pytest.mark.parametrize(
    ("configured", "pulled"),
    [
        # Ollama 里不写标签等价于 :latest，两个方向都要认得。
        ("qwen3", "qwen3:latest"),
        ("qwen3:latest", "qwen3"),
        ("Qwen3:8B", "qwen3:8b"),
    ],
)
def test_the_model_name_is_matched_the_way_ollama_resolves_it(
    configured: str, pulled: str
) -> None:
    health = check_ollama(
        _ollama(configured), request_get=_responder(_tags(pulled))
    )

    assert health.status == STATUS_OK, health.summary


def test_a_model_that_was_never_pulled_is_not_ready() -> None:
    """服务起着照样不算通：这个模型的每一次生成请求都会是 404。"""
    health = check_ollama(
        _ollama("qwen3:8b"), request_get=_responder(_tags("gemma3:4b"))
    )

    assert health.status == STATUS_MODEL_MISSING
    assert health.ok is False
    # 提示必须是能照抄执行的那一条命令，而不是「请检查模型配置」。
    assert "ollama pull qwen3:8b" in health.hint
    assert "gemma3:4b" in health.hint


def test_an_ollama_with_no_models_at_all_says_so() -> None:
    health = check_ollama(_ollama(), request_get=_responder({"models": []}))

    assert health.status == STATUS_MODEL_MISSING
    assert "一个模型都没有" in health.detail


def test_an_unreachable_ollama_with_the_program_present_is_merely_stopped(
    tmp_path: Path,
) -> None:
    executable = _make_executable(tmp_path)

    health = check_ollama(
        _ollama(),
        request_get=_raiser(httpx.ConnectError("refused")),
        environment={"PATH": str(executable.parent)},
    )

    assert health.status == STATUS_NOT_RUNNING
    assert health.installed is True
    assert "ollama serve" in health.hint


def test_an_unreachable_ollama_with_no_program_anywhere_is_not_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    health = check_ollama(
        _ollama(),
        request_get=_raiser(httpx.ConnectError("refused")),
        environment=_blank_environment(monkeypatch),
    )

    assert health.status == STATUS_NOT_INSTALLED
    assert health.installed is False
    assert "ollama.com/download" in health.hint


def test_something_answering_that_is_not_ollama_is_reported_as_such() -> None:
    health = check_ollama(_ollama(), request_get=_responder({"ok": True}))

    assert health.status == STATUS_UNREACHABLE
    assert health.ok is False


def test_an_http_error_is_reported_with_its_status_code() -> None:
    health = check_ollama(_ollama(), request_get=_responder(None, 500))

    assert health.status == STATUS_UNREACHABLE
    assert "HTTP 500" in health.detail


def test_a_probe_never_raises_whatever_the_transport_does() -> None:
    """自检是诊断：它自己炸掉，调用方就又回到了「不知道问题在哪」。"""
    health = check_ollama(_ollama(), request_get=_raiser(OSError("boom")))

    assert health.ok is False
    assert health.detail


def test_the_probe_error_never_leaks_the_original_message() -> None:
    health = check_ollama(
        _ollama(), request_get=_raiser(OSError("token=super-secret"))
    )

    assert "super-secret" not in json.dumps(health.as_dict(), ensure_ascii=False)


# --------------------------------------------------------------------------- #
# 可执行文件探测
# --------------------------------------------------------------------------- #


def _executable_name() -> str:
    return "ollama.exe" if os.name == "nt" else "ollama"


def _make_executable(tmp_path: Path) -> Path:
    """在 tmp_path 下造一个假的 ollama 可执行文件并返回它。"""
    folder = tmp_path / "bin"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / _executable_name()
    path.write_bytes(b"")
    path.chmod(0o755)
    return path


def _blank_environment(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """造一个哪儿都找不到 Ollama 的环境。

    开发机上很可能真装着 Ollama，不清干净的话「未安装」这条分支永远测不到。空 PATH
    会让 ``shutil.which`` 直接返回 ``None``；POSIX 那几个固定路径不受环境变量影响，
    只能把 ``is_file`` 一并按住。
    """
    monkeypatch.setattr(Path, "is_file", lambda self: False)
    return {"PATH": ""}


def test_the_executable_is_found_on_the_path(tmp_path: Path) -> None:
    executable = _make_executable(tmp_path)

    found = find_ollama_executable({"PATH": str(executable.parent)})

    assert found is not None
    # Windows 上 shutil.which 按 PATHEXT 拼后缀，回来的是 ollama.EXE。
    assert found.name.lower() == executable.name.lower()
    assert found.parent == executable.parent


def test_the_executable_is_found_in_the_default_install_location(
    tmp_path: Path,
) -> None:
    """Windows 安装器默认装到 LocalAppData，而它进不进 PATH 要看安装选项。"""
    if os.name == "nt":
        target = tmp_path / "Programs" / "Ollama" / "ollama.exe"
        environment = {"PATH": "", "LOCALAPPDATA": str(tmp_path)}
    else:
        target = tmp_path / ".local" / "bin" / "ollama"
        environment = {"PATH": "", "HOME": str(tmp_path)}
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"")

    assert find_ollama_executable(environment) == target


# --------------------------------------------------------------------------- #
# 云端后端
# --------------------------------------------------------------------------- #


def test_the_cloud_backend_without_a_key_is_refused() -> None:
    health = check_openai(OpenAIConfig(api_key=""))

    assert health.status == STATUS_NO_API_KEY
    assert "QQ_DIGEST_LLM_API_KEY" in health.hint


def test_the_cloud_backend_check_never_echoes_the_key() -> None:
    secret = "sk-canary-must-not-be-echoed"

    health = check_openai(OpenAIConfig(api_key=secret))

    assert health.status == STATUS_OK
    assert secret not in json.dumps(health.as_dict(), ensure_ascii=False)


def test_the_provider_decides_which_backend_is_checked() -> None:
    """选了云端就不该去戳本机 Ollama——那台机器上有没有 Ollama 与这次总结无关。"""

    def explode(_url: str, *, timeout: float) -> _Response:
        raise AssertionError("云端后端不得探测本机 Ollama")

    llm = LLMConfig(provider="openai", openai=OpenAIConfig(api_key="sk-ok"))

    assert check_llm(llm, request_get=explode).ok is True


# --------------------------------------------------------------------------- #
# 开跑前置检查
# --------------------------------------------------------------------------- #


def test_ensure_raises_with_both_the_symptom_and_the_fix() -> None:
    llm = LLMConfig(provider="openai", openai=OpenAIConfig(api_key=""))

    with pytest.raises(LlmUnavailableError) as excinfo:
        ensure_llm_ready(llm)

    message = str(excinfo.value)
    assert "没有可用的 API Key" in message
    assert "环境变量" in message


def test_ensure_returns_the_health_when_the_backend_is_usable() -> None:
    llm = LLMConfig(provider="ollama", ollama=_ollama())

    health = ensure_llm_ready(llm, request_get=_responder(_tags("qwen3:8b")))

    assert health.status == STATUS_OK


def _unusable_config() -> AppConfig:
    """一份后端必然不可用的配置：选云端、没有 Key，判定过程不碰网络。"""
    cfg = AppConfig(qq_uin="123456789")
    cfg.llm.provider = "openai"
    cfg.llm.openai.api_key = ""
    return cfg


def test_the_local_pipeline_refuses_to_start_before_decrypting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """解密要几十秒，而后端不通时它做的全是无用功，最后只落一份空报告。"""

    def explode(**_kwargs: Any) -> None:
        raise AssertionError("后端不可用时不应开始解密")

    monkeypatch.setattr(pipeline, "ensure_decrypted", explode)

    with pytest.raises(LlmUnavailableError):
        pipeline.run_once(_unusable_config())


def test_the_onebot_pipeline_refuses_to_start_before_opening_the_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def explode(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("后端不可用时不应打开消息库")

    monkeypatch.setattr(onebot_pipeline, "MessageStore", explode)

    with pytest.raises(LlmUnavailableError):
        onebot_pipeline.run_onebot_once(_unusable_config())
