"""设置抽屉后加的两组接口：``/api/summary-scope``、``/api/llm``（外加只读 ``/api/about``）。

重点不在「能存能读」，而在三条容易写错、错了又不会当场报错的规则：

1. 校验失败时磁盘一个字节都不动（与 ``PUT /api/schedule`` 同一条约定）；
2. 云端 API Key 永远不回传给浏览器；
3. 不重填 Key 的保存不会把已存的 Key 抹掉——改一次模型名就丢密钥是最难被发现的那种 bug。
"""

from __future__ import annotations

import http.client
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest
import yaml

from qq_digest.config import AppConfig, load_config
from qq_digest.llm_health import STATUS_NOT_RUNNING, LlmHealth
from qq_digest.schedule import ScheduleConfig, to_api_payload
from qq_digest.web import start_web_server


class FakeRunner:
    def snapshot(self) -> dict[str, Any]:
        return {
            "last_run": None,
            "last_skipped_at": None,
            "last_skipped_reason": None,
            "job": {"state": "idle", "message": "就绪"},
        }

    def trigger_async(self, **_kwargs: Any) -> dict[str, bool]:
        return {"ok": True}


class FakeScheduler:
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

    def apply(self, schedule: ScheduleConfig) -> None:
        self.config = schedule


class Console:
    """一个起好的控制台：服务器、生效中的配置、配置文件路径与已建立的会话。"""

    def __init__(self, tmp_path: Path, mapping: dict[str, Any] | None = None) -> None:
        self.config_path = tmp_path / "config.yaml"
        self.config_path.write_text(
            yaml.safe_dump(
                mapping if mapping is not None else {"qq_uin": "123456789"},
                allow_unicode=True,
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        self.cfg = load_config(self.config_path)
        self.cfg.web.host = "127.0.0.1"
        self.cfg.web.port = 0
        self.server = start_web_server(
            self.cfg,
            open_browser=False,
            background=True,
            runner=FakeRunner(),
            scheduler=FakeScheduler(),
            config_path=self.config_path,
        )
        self.cookie, self.csrf = self._bootstrap()

    # -- HTTP ---------------------------------------------------------------- #

    def _raw(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        host, port = self.server.server_address
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        request_headers = dict(headers or {})
        if body is not None:
            request_headers.setdefault("Content-Type", "application/json")
        connection = http.client.HTTPConnection(host, port, timeout=5)
        try:
            connection.request(method, path, body=body, headers=request_headers)
            response = connection.getresponse()
            return (
                response.status,
                {key.lower(): value for key, value in response.getheaders()},
                response.read(),
            )
        finally:
            connection.close()

    def _bootstrap(self) -> tuple[str, str]:
        parsed = urlparse(self.server.bootstrap_url)
        status, headers, _ = self._raw("GET", parsed.path + "?" + parsed.query)
        assert status == 303
        cookie = headers["set-cookie"].split(";", 1)[0]
        status, _, index = self._raw("GET", "/", headers={"Cookie": cookie})
        assert status == 200
        match = re.search(
            rb'<meta name="qqdigest-csrf" content="([A-Za-z0-9_-]+)"', index
        )
        assert match, index[:200]
        return cookie, match.group(1).decode("ascii")

    def get(self, path: str) -> tuple[int, dict[str, Any]]:
        status, _, body = self._raw("GET", path, headers={"Cookie": self.cookie})
        return status, json.loads(body)

    def put(self, path: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        status, _, body = self._raw(
            "PUT",
            path,
            headers={
                "Cookie": self.cookie,
                "X-CSRF-Token": self.csrf,
                "Origin": self.server.origin,
            },
            payload=payload,
        )
        return status, json.loads(body)

    def post(self, path: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        status, _, body = self._raw(
            "POST",
            path,
            headers={
                "Cookie": self.cookie,
                "X-CSRF-Token": self.csrf,
                "Origin": self.server.origin,
            },
            payload=payload,
        )
        return status, json.loads(body)

    def delete(self, path: str) -> tuple[int, dict[str, Any]]:
        status, _, body = self._raw(
            "DELETE",
            path,
            headers={
                "Cookie": self.cookie,
                "X-CSRF-Token": self.csrf,
                "Origin": self.server.origin,
            },
        )
        return status, json.loads(body)

    # -- 磁盘 ---------------------------------------------------------------- #

    def on_disk(self) -> dict[str, Any]:
        return yaml.safe_load(self.config_path.read_text(encoding="utf-8")) or {}

    def close(self) -> None:
        self.server.shutdown()


@pytest.fixture(name="console")
def console_fixture(tmp_path: Path) -> Any:
    console = Console(tmp_path)
    try:
        yield console
    finally:
        console.close()


# --------------------------------------------------------------------------- #
# 摘要范围
# --------------------------------------------------------------------------- #


def test_scope_round_trips_through_disk_and_the_running_config(console: Console) -> None:
    status, payload = console.get("/api/summary-scope")
    assert status == 200
    assert payload["lookback_hours"] == console.cfg.lookback_hours
    assert payload["limits"]["lookback_hours"]["max"] == 720

    status, saved = console.put(
        "/api/summary-scope",
        {
            "lookback_hours": 48,
            "max_messages_per_group": 500,
            "min_messages_to_summarize": 0,
        },
    )
    assert status == 200, saved
    assert saved["lookback_hours"] == 48

    assert console.on_disk()["lookback_hours"] == 48
    assert console.on_disk()["min_messages_to_summarize"] == 0
    # 下一轮摘要读的是这个对象，不是文件；少了热更新用户得重启才见效。
    assert console.cfg.lookback_hours == 48
    assert console.cfg.max_messages_per_group == 500


def test_a_partial_scope_save_leaves_the_untouched_fields_alone(
    console: Console,
) -> None:
    before = console.cfg.max_messages_per_group
    status, saved = console.put("/api/summary-scope", {"lookback_hours": 12})
    assert status == 200, saved
    assert saved["max_messages_per_group"] == before
    assert console.on_disk()["max_messages_per_group"] == before


@pytest.mark.parametrize(
    ("payload", "field"),
    [
        ({"lookback_hours": 0}, "lookback_hours"),
        ({"lookback_hours": 10_000}, "lookback_hours"),
        ({"lookback_hours": "十二"}, "lookback_hours"),
        # bool 是 int 的子类：不单独挡就会被存成 1 小时。
        ({"lookback_hours": True}, "lookback_hours"),
        ({"max_messages_per_group": -5}, "max_messages_per_group"),
        ({"min_messages_to_summarize": 5000}, "min_messages_to_summarize"),
    ],
)
def test_a_rejected_scope_never_reaches_the_disk(
    console: Console, payload: dict[str, Any], field: str
) -> None:
    original = console.config_path.read_text(encoding="utf-8")
    status, body = console.put("/api/summary-scope", payload)
    assert status == 400
    assert field in body["errors"]
    assert console.config_path.read_text(encoding="utf-8") == original


# --------------------------------------------------------------------------- #
# 模型后端
# --------------------------------------------------------------------------- #


def test_the_api_key_never_travels_back_to_the_browser(tmp_path: Path) -> None:
    secret = "sk-canary-must-not-be-echoed"
    console = Console(
        tmp_path,
        {
            "qq_uin": "123456789",
            "llm": {"provider": "openai", "openai": {"api_key": secret}},
        },
    )
    try:
        status, _, body = console._raw(
            "GET", "/api/llm", headers={"Cookie": console.cookie}
        )
        assert status == 200
        assert secret.encode() not in body
        payload = json.loads(body)
        assert payload["openai"]["api_key_set"] is True
        assert "api_key" not in payload["openai"]
    finally:
        console.close()


def test_saving_other_fields_keeps_the_stored_key(tmp_path: Path) -> None:
    secret = "sk-canary-must-survive"
    console = Console(
        tmp_path,
        {
            "qq_uin": "123456789",
            "llm": {"provider": "openai", "openai": {"api_key": secret}},
        },
    )
    try:
        status, saved = console.put(
            "/api/llm", {"openai": {"model": "deepseek-reasoner"}}
        )
        assert status == 200, saved
        assert saved["openai"]["api_key_set"] is True
        assert console.on_disk()["llm"]["openai"]["api_key"] == secret
        assert console.on_disk()["llm"]["openai"]["model"] == "deepseek-reasoner"
    finally:
        console.close()


def test_clearing_the_key_is_explicit(tmp_path: Path) -> None:
    console = Console(
        tmp_path,
        {
            "qq_uin": "123456789",
            "llm": {"provider": "ollama", "openai": {"api_key": "sk-old"}},
        },
    )
    try:
        status, saved = console.put("/api/llm", {"openai": {"api_key_clear": True}})
        assert status == 200, saved
        assert saved["openai"]["api_key_set"] is False
        assert console.on_disk()["llm"]["openai"]["api_key"] == ""
    finally:
        console.close()


def test_switching_to_the_cloud_without_a_key_is_refused(
    console: Console, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("QQ_DIGEST_LLM_API_KEY", raising=False)
    original = console.config_path.read_text(encoding="utf-8")
    status, body = console.put("/api/llm", {"provider": "openai"})
    assert status == 400
    assert "openai_api_key" in body["errors"]
    assert console.config_path.read_text(encoding="utf-8") == original
    assert console.cfg.llm.provider == "ollama"


def test_the_environment_key_counts_as_configured(
    console: Console, monkeypatch: pytest.MonkeyPatch
) -> None:
    """密钥放环境变量是 config.yaml 里那段注释明说的用法，不能在这里被判成「没配」。"""
    monkeypatch.setenv("QQ_DIGEST_LLM_API_KEY", "sk-from-env")
    status, saved = console.put("/api/llm", {"provider": "openai"})
    assert status == 200, saved
    assert saved["openai"]["api_key_from_env"] is True
    # 环境变量里的密钥不该被顺手固化进配置文件。
    assert console.on_disk()["llm"]["openai"]["api_key"] == ""


def test_ollama_must_stay_on_the_loopback(console: Console) -> None:
    status, body = console.put(
        "/api/llm", {"ollama": {"base_url": "http://10.0.0.9:11434"}}
    )
    assert status == 400
    assert "ollama_base_url" in body["errors"]


def test_a_saved_backend_takes_effect_without_a_restart(console: Console) -> None:
    status, saved = console.put(
        "/api/llm",
        {"ollama": {"base_url": "http://localhost:11500/", "model": "qwen3:14b"}},
    )
    assert status == 200, saved
    assert console.cfg.llm.ollama.model == "qwen3:14b"
    # 结尾斜杠被规整掉，写盘与生效值是同一个字符串。
    assert console.cfg.llm.ollama.base_url == "http://localhost:11500"
    assert console.on_disk()["ollama"]["base_url"] == "http://localhost:11500"


def test_the_backend_save_writes_both_sections_at_once(console: Console) -> None:
    """本机 Ollama 复用顶层 ``ollama`` 段落，只写 ``llm`` 会让地址改了却不生效。"""
    status, saved = console.put(
        "/api/llm",
        {"provider": "ollama", "ollama": {"model": "qwen3:32b"}},
    )
    assert status == 200, saved
    disk = console.on_disk()
    assert disk["ollama"]["model"] == "qwen3:32b"
    assert disk["llm"]["provider"] == "ollama"


def test_unrelated_config_keys_survive_a_backend_save(tmp_path: Path) -> None:
    console = Console(
        tmp_path,
        {"qq_uin": "123456789", "备注": "别动我", "scan_interval_minutes": 1440},
    )
    try:
        status, saved = console.put("/api/llm", {"ollama": {"model": "qwen3:8b"}})
        assert status == 200, saved
        disk = console.on_disk()
        assert disk["备注"] == "别动我"
        assert disk["scan_interval_minutes"] == 1440
    finally:
        console.close()


# --------------------------------------------------------------------------- #
# 后端检测
# --------------------------------------------------------------------------- #
#
# 这一组存在的理由：选了本机 Ollama 却没启动它时，此前唯一的现象是「总结出来是空的」。
# 检测端点要能在设置抽屉里当场把原因说出来，而它自己既不写盘也不改运行中的配置。


def _stub_health(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """把 web 里的检查器换成假的，记下它收到的那份配置。

    真检查器会去连 127.0.0.1:11434——那台机器上装没装 Ollama 会让结果飘。
    """
    seen: list[Any] = []

    def fake_check(llm: Any, **_kwargs: Any) -> Any:
        seen.append(llm)
        return LlmHealth(
            provider=llm.provider,
            status=STATUS_NOT_RUNNING,
            detail="连不上本地 Ollama",
            hint="请先启动 Ollama",
            base_url=llm.ollama.base_url,
            model=llm.ollama.model,
            installed=True,
        )

    monkeypatch.setattr("qq_digest.web.check_llm", fake_check)
    return seen


def test_the_health_check_reports_why_the_backend_is_unusable(
    console: Console, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_health(monkeypatch)

    status, payload = console.post("/api/llm/health", {})

    assert status == 200, payload
    assert payload["ok"] is False
    assert payload["status"] == STATUS_NOT_RUNNING
    # 现象与修法都要在，页面直接显示这一行。
    assert payload["summary"] == "连不上本地 Ollama；请先启动 Ollama"


def test_the_health_check_uses_the_values_being_edited(
    console: Console, monkeypatch: pytest.MonkeyPatch
) -> None:
    """改完地址第一件想知道的就是新地址通不通，不该逼用户先保存再检测。"""
    seen = _stub_health(monkeypatch)

    status, payload = console.post(
        "/api/llm/health",
        {"ollama": {"base_url": "http://localhost:11500/", "model": "qwen3:14b"}},
    )

    assert status == 200, payload
    assert seen[0].ollama.base_url == "http://localhost:11500"
    assert seen[0].ollama.model == "qwen3:14b"


def test_the_health_check_changes_nothing(
    console: Console, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_health(monkeypatch)
    original = console.config_path.read_text(encoding="utf-8")

    status, payload = console.post(
        "/api/llm/health",
        {"ollama": {"base_url": "http://localhost:11500", "model": "qwen3:14b"}},
    )

    assert status == 200, payload
    assert console.config_path.read_text(encoding="utf-8") == original
    assert console.cfg.llm.ollama.base_url == "http://127.0.0.1:11434"
    assert console.cfg.llm.ollama.model == "qwen3:8b"


def test_the_health_check_refuses_a_non_loopback_address(
    console: Console, monkeypatch: pytest.MonkeyPatch
) -> None:
    """检测会让服务端主动发起一次连接，地址的限制不能比保存时松。"""
    seen = _stub_health(monkeypatch)

    status, body = console.post(
        "/api/llm/health", {"ollama": {"base_url": "http://10.0.0.9:11434"}}
    )

    assert status == 400
    assert "ollama_base_url" in body["errors"]
    assert seen == []


def test_the_health_check_needs_the_csrf_token(console: Console) -> None:
    status, _, body = console._raw(
        "POST", "/api/llm/health", headers={"Cookie": console.cookie}, payload={}
    )

    assert status == 403, body


# --------------------------------------------------------------------------- #
# 关于
# --------------------------------------------------------------------------- #


def test_about_reports_the_version_and_where_things_land(console: Console) -> None:
    status, payload = console.get("/api/about")
    assert status == 200
    assert payload["version"]
    assert payload["config_path"] == str(console.config_path)
    assert payload["paths"]["reports_dir"]
    assert payload["backend_label"] in {"本地 Ollama", "云端 API"}


def test_about_reports_the_port_the_console_actually_bound(console: Console) -> None:
    """桌面版的配置里 ``web.port`` 是 0——让系统挑一个空闲端口。

    照着配置值显示，「关于」页上就会写着 ``http://127.0.0.1:0``：一个哪儿也去不了的
    地址，而这一页存在的全部意义就是告诉用户东西在哪。
    """
    assert console.cfg.web.port == 0

    status, payload = console.get("/api/about")
    assert status == 200
    _, bound_port = console.server.server_address
    assert payload["web"]["url"] == f"http://127.0.0.1:{bound_port}"


def test_about_is_read_only(console: Console) -> None:
    status, body = console.put("/api/about", {"version": "9.9.9"})
    assert status == 404, body
