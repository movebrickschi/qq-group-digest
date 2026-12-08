"""账号榜：``store.sender_counts`` 的聚合口径与 ``GET /api/senders`` 的契约。

统计窗口跟「活跃群」一致（``lookback_hours``），只是聚合维度从群换成人。
末尾几条覆盖控制台那侧「点账号 → 拿去查单」的接线。
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

from qq_digest.config import AppConfig
from qq_digest.messages import ChatMessage
from qq_digest.onebot.store import MessageStore
from qq_digest.web import start_web_server
from test_web_security import FakeRunner, FakeScheduler, _bootstrap, _request

NOW_MS = int(time.time() * 1000)
HOUR_MS = 3600 * 1000


def _msg(
    sender_id: str,
    *,
    text: str,
    ago_hours: float,
    group_id: str = "1001",
    sender_name: str = "",
) -> ChatMessage:
    return ChatMessage(
        group_id=group_id,
        group_name=f"群{group_id}",
        sender_id=sender_id,
        sender_name=sender_name or f"昵称{sender_id}",
        text=text,
        timestamp_ms=NOW_MS - int(ago_hours * HOUR_MS),
    )


def _store(tmp_path: Path, messages: list[ChatMessage]) -> MessageStore:
    store = MessageStore(tmp_path / "messages.db")
    for msg in messages:
        assert store.insert_message(msg)
    return store


def test_sender_counts_sorts_by_message_count(tmp_path: Path) -> None:
    store = _store(
        tmp_path,
        [
            _msg("a", text="a1", ago_hours=5),
            _msg("a", text="a2", ago_hours=4),
            _msg("a", text="a3", ago_hours=3),
            _msg("b", text="b1", ago_hours=2),
            _msg("c", text="c1", ago_hours=0.5),
            _msg("c", text="c2", ago_hours=0.2),
        ],
    )

    ranked = store.sender_counts(lookback_hours=24)

    assert [row["sender_id"] for row in ranked] == ["a", "c", "b"]
    assert [row["count"] for row in ranked] == [3, 2, 1]
    assert ranked[0]["sender_name"] == "昵称a"


def test_sender_counts_sorts_by_latest_message(tmp_path: Path) -> None:
    store = _store(
        tmp_path,
        [
            _msg("a", text="a1", ago_hours=5),
            _msg("a", text="a2", ago_hours=4),
            _msg("a", text="a3", ago_hours=3),
            _msg("b", text="b1", ago_hours=2),
            _msg("c", text="c1", ago_hours=0.5),
        ],
    )

    ranked = store.sender_counts(lookback_hours=24, sort_by="latest")

    assert [row["sender_id"] for row in ranked] == ["c", "b", "a"]
    assert ranked[0]["latest_timestamp_ms"] > ranked[-1]["latest_timestamp_ms"]


def test_sender_counts_aggregates_across_groups(tmp_path: Path) -> None:
    store = _store(
        tmp_path,
        [
            _msg("a", text="在群一", ago_hours=3, group_id="1001"),
            _msg("a", text="在群二", ago_hours=2, group_id="1002"),
            _msg("b", text="只在群一", ago_hours=1, group_id="1001"),
        ],
    )

    ranked = {row["sender_id"]: row for row in store.sender_counts(lookback_hours=24)}

    assert ranked["a"]["count"] == 2
    assert ranked["a"]["group_count"] == 2
    assert ranked["b"]["group_count"] == 1


def test_sender_counts_ignores_messages_outside_window(tmp_path: Path) -> None:
    store = _store(
        tmp_path,
        [
            _msg("a", text="窗口内", ago_hours=1),
            _msg("a", text="窗口外", ago_hours=30),
            _msg("old", text="全在窗口外", ago_hours=48),
        ],
    )

    ranked = store.sender_counts(lookback_hours=24)

    assert [row["sender_id"] for row in ranked] == ["a"]
    assert ranked[0]["count"] == 1


def test_sender_counts_skips_empty_sender_and_honours_limit(tmp_path: Path) -> None:
    store = _store(
        tmp_path,
        [
            _msg("", text="没有发言者", ago_hours=1),
            _msg("a", text="a1", ago_hours=1),
            _msg("b", text="b1", ago_hours=1),
            _msg("b", text="b2", ago_hours=1),
        ],
    )

    ranked = store.sender_counts(lookback_hours=24)
    assert [row["sender_id"] for row in ranked] == ["b", "a"]

    assert len(store.sender_counts(lookback_hours=24, limit=1)) == 1


def test_sender_counts_falls_back_to_sender_id_when_name_missing(
    tmp_path: Path,
) -> None:
    store = MessageStore(tmp_path / "messages.db")
    assert store.insert_message(
        ChatMessage(
            group_id="1001",
            group_name="群1001",
            sender_id="12345",
            sender_name="",
            text="无昵称",
            timestamp_ms=NOW_MS - HOUR_MS,
        )
    )

    ranked = store.sender_counts(lookback_hours=24)

    assert ranked[0]["sender_name"] == "12345"


def _server(tmp_path: Path, messages: list[ChatMessage]) -> Any:
    db_path = tmp_path / "messages.db"
    _store(tmp_path, messages)
    cfg = AppConfig(qq_uin="123456789")
    cfg.onebot.db_path = db_path
    cfg.web.host = "127.0.0.1"
    cfg.web.port = 0
    config_path = tmp_path / "config.yaml"
    config_path.write_text("qq_uin: '123456789'\n", encoding="utf-8")
    return start_web_server(
        cfg,
        open_browser=False,
        background=True,
        runner=FakeRunner(),
        scheduler=FakeScheduler(),
        config_path=config_path,
    )


def _senders(server: Any, cookie: str, query: str = "") -> dict[str, Any]:
    status, _, body = _request(
        server, "GET", "/api/senders" + query, headers={"Cookie": cookie}
    )
    assert status == 200, body
    return json.loads(body)


def test_senders_endpoint_serves_both_sorts(tmp_path: Path) -> None:
    server = _server(
        tmp_path,
        [
            _msg("a", text="a1", ago_hours=5),
            _msg("a", text="a2", ago_hours=4),
            _msg("b", text="b1", ago_hours=0.5),
        ],
    )
    try:
        cookie, _ = _bootstrap(server)

        default = _senders(server, cookie)
        assert default["sort"] == "count"
        assert default["lookback_hours"] == 24
        assert [row["sender_id"] for row in default["senders"]] == ["a", "b"]

        latest = _senders(server, cookie, "?sort=latest")
        assert latest["sort"] == "latest"
        assert [row["sender_id"] for row in latest["senders"]] == ["b", "a"]
    finally:
        server.shutdown()
        server.server_close()


def test_senders_endpoint_rejects_unknown_sort_and_requires_auth(
    tmp_path: Path,
) -> None:
    server = _server(tmp_path, [_msg("a", text="a1", ago_hours=1)])
    try:
        status, _, body = _request(server, "GET", "/api/senders")
        assert status == 401, body

        cookie, _ = _bootstrap(server)
        for raw in ("bogus", "latest; DROP TABLE messages", "' OR 1=1 --"):
            payload = _senders(server, cookie, "?sort=" + quote(raw))
            assert payload["sort"] == "count"
            assert [row["sender_id"] for row in payload["senders"]] == ["a"]
    finally:
        server.shutdown()
        server.server_close()


STATIC_WEB = Path(__file__).resolve().parent.parent / "qq_digest" / "static" / "web"
CONSOLE_HTML = (STATIC_WEB / "index.html").read_text(encoding="utf-8")
CONSOLE_JS = (STATIC_WEB / "app.js").read_text(encoding="utf-8")


def test_a_clicked_account_offers_both_the_number_and_its_qq_mail() -> None:
    """下单时预留的是 QQ 号还是 QQ 邮箱，只有用户自己知道，不能替他猜。

    两个选项各带一个 value，脚本靠它区分选了哪个；少一个就等于替用户决定了。
    """
    assert 'id="contactDialog"' in CONSOLE_HTML
    assert re.search(r'type="submit" value="qq"', CONSOLE_HTML)
    assert re.search(r'type="submit" value="mail"', CONSOLE_HTML)

    assert "`${qq}@qq.com`" in CONSOLE_JS
    # 选中的那个得真的传下去：不带参数的调用等于开了个空窗口，用户还得自己敲。
    assert "bridge.openOrderLookup(contact)" in CONSOLE_JS
    # 账号榜点进去要走自动识别验证码，而不是只预填再让人手工点。
    assert "自动识别验证码" in CONSOLE_JS


def test_the_dialog_sits_outside_the_tab_panels() -> None:
    """页签面板一 hidden 就是 ``display: none``，里面的 dialog 连顶层都上不去。

    放在面板里时它不会报错，只是点了什么都不弹——正是最难查的那种坏法。
    """
    assert CONSOLE_HTML.index('id="contactDialog"') > CONSOLE_HTML.rindex(
        "</section>"
    )


def test_only_something_shaped_like_a_qq_number_is_clickable() -> None:
    """本地解密库那条路存的是 ``u_xxx`` 这种 uid，拿去查单查不出东西。

    主进程的白名单也会拒掉它，但那时用户已经点过一次、还等来一句报错。
    """
    assert re.search(r"const QQ_NUMBER = /\^\[1-9\]\[0-9\]\{4,10\}\$/", CONSOLE_JS)
    assert "QQ_NUMBER.test(senderId)" in CONSOLE_JS
