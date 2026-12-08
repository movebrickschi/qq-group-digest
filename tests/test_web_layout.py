"""Layout rules the console cannot express as behaviour anywhere else."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "qq_digest" / "static" / "web"
CSS = (STATIC / "app.css").read_text(encoding="utf-8")
HTML = (STATIC / "index.html").read_text(encoding="utf-8")
JS = (STATIC / "app.js").read_text(encoding="utf-8")


def _declarations(selector: str) -> str:
    match = re.search(rf"^{re.escape(selector)}\s*\{{(.*?)^\}}", CSS, re.S | re.M)
    assert match is not None, f"no top-level rule for {selector}"
    return match.group(1)


def test_the_console_shell_is_sized_by_the_window_not_by_the_report() -> None:
    """A minimum height is not enough.

    With ``min-height`` the workspace grows past the viewport as soon as a
    report is long, so the page gains a scrollbar around the one already inside
    the report and the same text has to be scrolled to twice.  A definite
    height makes the panels shrink and scroll inside themselves instead.
    """
    shell = _declarations("main")
    assert "height: 100vh" in shell
    assert "min-height" not in shell
    assert "flex-direction: column" in shell


def test_the_workspace_panels_have_no_height_of_their_own() -> None:
    """Clamped panel heights are what left the lower third of a 4K screen blank."""
    panels = _declarations(".history-panel,\n.report-panel")
    assert "clamp(" not in panels
    # A floor, not a height: it keeps the workspace usable at the window's own
    # 620px minimum without reaching for a page scrollbar.
    assert "min-height: 240px" in panels


def test_the_tab_strip_does_not_hard_code_how_many_tabs_there_are() -> None:
    """A fixed column count strands the next tab added on a row of its own.

    That is what ``repeat(3, ...)`` did the moment a fourth tab appeared: three
    across the top and one hanging below, next to two thirds of empty strip.
    """
    tabs = _declarations(".workspace-tabs")
    assert "grid-auto-flow: column" in tabs
    assert not re.search(r"grid-template-columns:\s*repeat\(\d", tabs)


def test_the_report_text_does_not_run_the_full_width_of_the_panel() -> None:
    """报告面板在宽屏上有一千三百像素，一行排得下八十多个汉字。

    读到行尾再回来就找不着下一行的行首，整段读下来像一堵墙。折叠卡片本身不受这条限制，
    十几个群列下来才是齐的。
    """
    measure = _declarations(".report > :not(details),\n.report .group-body > *")
    assert "max-width" in measure

    body = _declarations(".report")
    assert "max-width" not in body


def test_the_settings_drawer_stays_out_of_the_way_until_it_is_opened() -> None:
    """A ``<dialog>`` is only hidden while the UA's ``:not([open])`` rule wins.

    One ``display`` declaration on the drawer itself outranks it, and the panel
    then covers the right third of the console for good -- over a report nobody
    can reach any more, with no way to dismiss it.
    """
    drawer = _declarations(".settings-drawer")
    assert "display" not in drawer

    opened = _declarations(".settings-drawer[open]")
    assert "display: flex" in opened


def test_every_settings_tab_owns_a_panel_the_script_can_switch_to() -> None:
    """The drawer swaps panels by name, exactly like the workspace tabs do.

    A category button whose name is missing from the script's list falls back to
    the first one, so it highlights itself and then shows somebody else's
    settings -- and a panel with no button is simply unreachable.
    """
    tabs = re.findall(r'data-settings-tab="([^"]+)"', HTML)
    panels = re.findall(r'data-settings-panel="([^"]+)"', HTML)
    known = re.search(r"const SETTINGS_SECTIONS = \[(.*?)\]", JS)
    assert known is not None
    registered = re.findall(r'"([^"]+)"', known.group(1))

    assert tabs == registered
    assert sorted(panels) == sorted(tabs)


def test_every_aria_controls_points_at_an_element_that_exists() -> None:
    """A dangling ``aria-controls`` is invisible to everyone who can see.

    The tab strip and the settings nav both announce which panel they own. When
    the id does not resolve, a screen reader is left with a list of buttons and
    no way to tell what any of them govern -- and nothing on screen looks wrong.
    """
    for target in re.findall(r'aria-controls="([^"]+)"', HTML):
        assert f'id="{target}"' in HTML, target


def test_every_settings_section_is_one_the_script_can_flag() -> None:
    """Sections are marked as broken by name against a list in the script.

    A section missing from that list keeps its neutral heading while the config
    behind it is refused on every run, and the alert dot on the settings button
    -- the only trace of it while the drawer is shut -- never lights up.
    """
    sections = re.findall(r'data-settings-section="([^"]+)"', HTML)
    known = re.search(r"const SETTINGS_SECTIONS = \[(.*?)\]", JS)
    assert known is not None
    registered = re.findall(r'"([^"]+)"', known.group(1))

    assert sections == registered


def test_every_tab_button_is_one_the_script_knows_how_to_switch_to() -> None:
    """The panels are swapped by name against a list in the script.

    A button whose name is missing from that list falls back to the digest tab,
    so it looks like a tab, highlights like a tab, and shows the wrong panel.
    """
    buttons = re.findall(r'data-workspace-tab="([^"]+)"', HTML)
    panels = re.findall(r'data-workspace-panel="([^"]+)"', HTML)
    known = re.search(r"const WORKSPACE_TABS = \[(.*?)\]", JS)
    assert known is not None
    registered = re.findall(r'"([^"]+)"', known.group(1))

    assert buttons == registered
    assert sorted(panels) == sorted(buttons)
