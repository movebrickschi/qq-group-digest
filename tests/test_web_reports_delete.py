"""``DELETE /api/reports/{id}``：删历史报告，并让 ``latest.md`` 始终指着最新幸存者。

规则本体在 ``qq_digest.web._delete_history_report``。容易错的不是「能删文件」，
而是三条边界：

1. ``latest.md`` 是最新一份的别名——删掉最新那份必须把别名改写成下一份的内容，
   一份不剩时别名也要跟着消失，否则「最新报告」永远显示一份已不存在的摘要；
2. 删旧的一份不许碰 ``latest.md``——它的 mtime 就是前端的 ``report_version``，
   白改一次页面就白刷一次；
3. id 与读取共用同一条白名单（``_resolve_history_report``）：路径穿越、别名文件
   本身、不存在的名字都必须是 404，且磁盘一个字节不动。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterator

import pytest

from test_web_settings_api import Console


def _write_report(
    reports_dir: Path, stamp: str, content: str, *, mtime_seconds: int
) -> Path:
    """写一份历史报告并钉死 mtime——排序键是 mtime，连着写两份分不出先后。"""
    path = reports_dir / f"digest_{stamp}.md"
    path.write_text(content, encoding="utf-8")
    nanoseconds = mtime_seconds * 1_000_000_000
    os.utime(path, ns=(nanoseconds, nanoseconds))
    return path


@pytest.fixture(name="console")
def console_fixture(tmp_path: Path) -> Iterator[Console]:
    reports_dir = tmp_path / "reports"
    reports_dir.mkdir()
    console = Console(
        tmp_path,
        mapping={
            "qq_uin": "123456789",
            "paths": {"reports_dir": str(reports_dir)},
        },
    )
    try:
        yield console
    finally:
        console.close()


def test_deleting_an_old_report_leaves_the_latest_alias_alone(
    console: Console,
) -> None:
    reports_dir = console.cfg.paths.reports_dir
    old = _write_report(reports_dir, "20260810_090000", "# 旧\n", mtime_seconds=1_000)
    newest = _write_report(
        reports_dir, "20260812_090000", "# 新\n", mtime_seconds=2_000
    )
    latest = reports_dir / "latest.md"
    latest.write_text("# 新\n", encoding="utf-8")
    alias_mtime_before = latest.stat().st_mtime_ns

    status, payload = console.delete("/api/reports/digest_20260810_090000.md")
    assert status == 200, payload
    assert payload == {"ok": True, "deleted": "digest_20260810_090000.md"}
    assert not old.exists()
    assert newest.exists()
    # 别名内容与 mtime 都原封不动：mtime 变了前端就会认为报告更新了。
    assert latest.read_text(encoding="utf-8") == "# 新\n"
    assert latest.stat().st_mtime_ns == alias_mtime_before


def test_deleting_the_newest_report_repoints_the_latest_alias(
    console: Console,
) -> None:
    reports_dir = console.cfg.paths.reports_dir
    _write_report(reports_dir, "20260810_090000", "# 旧\n", mtime_seconds=1_000)
    _write_report(reports_dir, "20260812_090000", "# 新\n", mtime_seconds=2_000)
    (reports_dir / "latest.md").write_text("# 新\n", encoding="utf-8")

    status, payload = console.delete("/api/reports/digest_20260812_090000.md")
    assert status == 200, payload
    assert (reports_dir / "latest.md").read_text(encoding="utf-8") == "# 旧\n"

    status, listing = console.get("/api/reports")
    assert status == 200
    assert [item["id"] for item in listing["reports"]] == [
        "digest_20260810_090000.md"
    ]


def test_deleting_the_last_report_removes_the_latest_alias_too(
    console: Console,
) -> None:
    reports_dir = console.cfg.paths.reports_dir
    _write_report(reports_dir, "20260812_090000", "# 唯一\n", mtime_seconds=1_000)
    (reports_dir / "latest.md").write_text("# 唯一\n", encoding="utf-8")

    status, payload = console.delete("/api/reports/digest_20260812_090000.md")
    assert status == 200, payload
    assert not (reports_dir / "latest.md").exists()

    status, listing = console.get("/api/reports")
    assert status == 200
    assert listing["reports"] == []


@pytest.mark.parametrize(
    "report_id",
    [
        # 不合规名字：白名单正则直接拒。
        "nope.md",
        # 别名不是历史条目，不许经这个口删。
        "latest.md",
        # 编码过的路径穿越（unquote 后是 ../config.yaml）。
        "..%2Fconfig.yaml",
        # 名字合规但文件不存在。
        "digest_20260812_090000.md",
    ],
)
def test_ids_outside_the_whitelist_are_refused_as_404(
    console: Console, report_id: str
) -> None:
    status, payload = console.delete(f"/api/reports/{report_id}")
    assert status == 404
    assert payload == {"error": "未找到该历史报告"}


def test_delete_without_csrf_is_refused_and_nothing_is_removed(
    console: Console,
) -> None:
    reports_dir = console.cfg.paths.reports_dir
    target = _write_report(
        reports_dir, "20260812_090000", "# 在\n", mtime_seconds=1_000
    )

    status, _, body = console._raw(
        "DELETE",
        "/api/reports/digest_20260812_090000.md",
        headers={"Cookie": console.cookie, "Origin": console.server.origin},
    )
    assert status == 403, body
    assert target.exists()
