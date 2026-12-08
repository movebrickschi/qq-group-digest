"""既有配置兼容：属性 17（任务 2.8）+ 需求 10.4~10.7 装配示例（任务 12.4）。

本文件当前只包含**属性 17**。它一次性钉住三件与「升级后不需要改任何东西」直接相关的事：

1. ``config.yaml`` 里没有 ``schedule`` 段落时，加载出的 :class:`ScheduleConfig` 是
   「已停止 + interval + onebot + 300 秒 + 间隔取 ``onebot.digest_interval_minutes``」
   （需求 10.1、11.1）。
2. 加不加一个**合法**的 ``schedule`` 段落，``load_config`` 的其余字段逐字段完全相同
   ——即新段落对既有配置项零影响（需求 10.2）。
3. ``DIGEST_INTERVAL_MINUTES`` 对 ``scan_interval_minutes`` 的覆盖在两种情形下都照旧
   生效（需求 10.3）。

需求 10.4~10.7 的启动路径示例测试排在任务 12.4，届时追加到本文件。
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any, Callable

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

# conftest 先 import：它负责把项目根放进 sys.path（见 conftest 顶部注释），
# 之后 `qq_digest` 才一定可导入。
from conftest import hhmm_strings, yaml_dicts
from qq_digest.config import AppConfig, load_config
from qq_digest.schedule import (
    DEFAULT_MISFIRE_GRACE_SECONDS,
    MODES,
    SOURCES,
    load_schedule_from_app,
)

#: 覆盖 ``scan_interval_minutes`` 的环境变量名（既有语义，需求 10.3）。
ENV_INTERVAL = "DIGEST_INTERVAL_MINUTES"

#: 比较「其余字段」时唯一被排除的 ``AppConfig`` 字段。
#:
#: 不能直接比整个 ``AppConfig``：``schedule_raw`` 存的就是段落原始值，加段落与不加段落
#: 必然不同（``None`` vs. 段落 dict），那正是本属性要放行的那一处差异。
_SCHEDULE_FIELD = "schedule_raw"


# --------------------------------------------------------------------------- #
# 生成器：合法的 schedule 段落（YAML 纯数据形态）
# --------------------------------------------------------------------------- #
#
# 这里刻意只生成**段落 dict**（而不是 ScheduleConfig）：本属性关心的是「config.yaml 里
# 多出这么一段之后 load_config 会不会受影响」，输入形态就该是写进 YAML 的那份纯数据。
# 合法 ScheduleConfig 的生成器 schedule_configs() 由任务 4.2 补到 conftest，供属性 4、5 用。
#
# 「合法」在这里是硬要求：属性 17 的后半句说的是「加/不加**合法** schedule 段落」，
# 所以测试里还会断言 load_schedule_from_app 的错误字典为空（顺带避免走到那条会打印红字
# 的分支上去）。

#: 各字段的可选取值：与 ``validate_schedule`` 接受的范围一致（下界照需求 1.5、11.7）。
_OPTIONAL_FIELDS: dict[str, st.SearchStrategy[Any]] = {
    "enabled": st.booleans(),
    # source 取 SOURCES 全集：yaml_dicts() 生成的 qq_uin 恒为非空数字串，
    # 所以 "local" 不会触发需求 9.5 的跨字段规则。
    "source": st.sampled_from(SOURCES),
    "misfire_grace_seconds": st.integers(min_value=0, max_value=86_400),
    "catch_up": st.booleans(),
    "interval_minutes": st.integers(min_value=1, max_value=10_000),
}


def _valid_schedule_sections() -> st.SearchStrategy[dict[str, Any]]:
    """合法 ``schedule`` 段落：``interval`` 与 ``daily`` 两种形态，字段可缺省。

    - ``interval`` 变体连 ``mode`` 都是可选的（缺省即 ``interval``），因此也覆盖
      ``schedule: {}`` 这个极端形态——空映射的每个字段都取默认值，同样合法。
    - ``daily`` 变体的 ``times`` 强制非空（需求 1.6），其余字段可缺省。

    两个变体都允许出现「与当前模式无关」的字段（``daily`` 段落里带 ``interval_minutes``、
    ``interval`` 段落里带 ``times``），这与校验器「忽略但不清除」的策略一致。
    """
    interval = st.fixed_dictionaries(
        {},
        optional={
            **_OPTIONAL_FIELDS,
            "mode": st.just(MODES[0]),
            "times": st.lists(hhmm_strings(), max_size=4),
        },
    )
    daily = st.fixed_dictionaries(
        {
            "mode": st.just(MODES[1]),
            "times": st.lists(hhmm_strings(), min_size=1, max_size=4),
        },
        optional=dict(_OPTIONAL_FIELDS),
    )
    return st.one_of(interval, daily)


# --------------------------------------------------------------------------- #
# 辅助断言
# --------------------------------------------------------------------------- #


def _assert_same_except_schedule(left: AppConfig, right: AppConfig) -> None:
    """逐字段比较两份 ``AppConfig``，只放行 ``schedule_raw``。

    用 ``dataclasses.fields`` 遍历而不是手写字段清单：将来给 ``AppConfig`` 加字段时，
    这条断言自动把新字段一并纳入，不需要回来改测试。

    嵌套的 ``ollama`` / ``paths`` / ``decrypt`` / ``onebot`` / ``web`` 都是 dataclass，
    ``==`` 即逐字段比较（``PathsConfig`` 里的 ``Path`` 也可比），所以这一层遍历已经覆盖
    到全部叶子取值。
    """
    names = {f.name for f in dataclasses.fields(AppConfig)}
    assert _SCHEDULE_FIELD in names, f"AppConfig 不再有 {_SCHEDULE_FIELD} 字段"

    for name in sorted(names - {_SCHEDULE_FIELD}):
        assert getattr(left, name) == getattr(right, name), (
            f"加上 schedule 段落后 {name} 变了："
            f"{getattr(left, name)!r} -> {getattr(right, name)!r}"
        )


# --------------------------------------------------------------------------- #
# 属性 17
# --------------------------------------------------------------------------- #


# Feature: scheduled-digest, Property 17: 无 schedule 段落时的默认值与既有配置语义
@settings(max_examples=200, deadline=None)
@given(
    data=yaml_dicts(),
    section=_valid_schedule_sections(),
    env_interval=st.integers(min_value=1, max_value=10_000),
)
def test_missing_schedule_defaults_and_existing_config_semantics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    write_config: Callable[..., Path],
    data: dict[str, Any],
    section: dict[str, Any],
    env_interval: int,
) -> None:
    """新增的 ``schedule`` 段落对既有配置零影响，缺段落时取一份「已停止」的默认配置。

    同一份配置字典写成两个文件（一个不含 ``schedule``、一个只多这一段），然后：

    - 缺段落那份：``schedule_raw is None``、加载无错误，且六个字段逐一等于需求 10.1、
      11.1 规定的默认值——其中 ``interval_minutes`` 必须等于
      ``onebot.digest_interval_minutes``（不是常量 60），这是需求 10.1 的原文。
    - 两份都断言 ``scan_interval_minutes`` 与 ``onebot.digest_interval_minutes`` 仍等于
      YAML 里的取值（需求 10.2），再逐字段比较除 ``schedule_raw`` 以外的全部字段。
    - 最后设上 ``DIGEST_INTERVAL_MINUTES`` 重新加载两份，断言覆盖在两种情形下都生效
      （需求 10.3），且覆盖只作用于 ``scan_interval_minutes``、不碰
      ``onebot.digest_interval_minutes``（两者是独立的配置项，历来如此）。

    每个样例开头先 ``delenv``：``monkeypatch`` 是函数级夹具，在同一个 ``@given`` 的多个
    样例之间**不会**重置，上一个样例设进去的环境变量会漏到下一个样例；同时也隔离掉开发
    机上本来就设了这个变量的情形。

    **Validates: Requirements 10.1, 10.2, 10.3, 11.1**
    """
    monkeypatch.delenv(ENV_INTERVAL, raising=False)

    yaml_interval = data["scan_interval_minutes"]
    digest_interval = data["onebot"]["digest_interval_minutes"]

    without_path = write_config(tmp_path, data, name="config_without_schedule.yaml")
    with_path = write_config(
        tmp_path, {**data, "schedule": section}, name="config_with_schedule.yaml"
    )

    without = load_config(without_path)
    with_section = load_config(with_path)

    # --- 缺段落 → 默认停止配置（需求 10.1、11.1）--------------------------- #
    assert without.schedule_raw is None
    schedule, errors = load_schedule_from_app(without)
    assert errors == {}, f"缺 schedule 段落不该产生错误：{errors!r}"
    assert schedule.enabled is False
    assert schedule.mode == "interval"
    assert schedule.source == "onebot"
    assert schedule.misfire_grace_seconds == 300  # 需求 11.1 的原文默认值
    assert DEFAULT_MISFIRE_GRACE_SECONDS == 300
    assert schedule.interval_minutes == without.onebot.digest_interval_minutes
    assert schedule.times == ()
    assert schedule.catch_up is False

    # --- 段落确实合法：否则「加/不加合法段落」这半条属性无从谈起 ----------- #
    assert with_section.schedule_raw == section
    parsed, section_errors = load_schedule_from_app(with_section)
    assert section_errors == {}, (
        f"生成的段落被判为非法：{section!r} -> {section_errors!r}"
    )
    assert parsed.mode in MODES
    assert parsed.source in SOURCES
    # 段落里没写 interval_minutes 时，兜底来源同样是 onebot.digest_interval_minutes
    # ——需求 10.1 的这条语义对「有段落但字段缺省」一样成立。
    assert parsed.interval_minutes == section.get("interval_minutes", digest_interval)

    # --- 既有配置项语义不变（需求 10.2）----------------------------------- #
    for cfg in (without, with_section):
        assert cfg.scan_interval_minutes == yaml_interval
        assert cfg.onebot.digest_interval_minutes == digest_interval

    # --- 其余字段完全相同 -------------------------------------------------- #
    _assert_same_except_schedule(without, with_section)

    # --- 环境变量覆盖在两种情形下都生效（需求 10.3）------------------------ #
    monkeypatch.setenv(ENV_INTERVAL, str(env_interval))
    without_env = load_config(without_path)
    with_env = load_config(with_path)

    assert without_env.scan_interval_minutes == env_interval
    assert with_env.scan_interval_minutes == env_interval
    # 覆盖只作用于 scan_interval_minutes，另一个既有间隔项不受影响
    assert without_env.onebot.digest_interval_minutes == digest_interval
    assert with_env.onebot.digest_interval_minutes == digest_interval
    _assert_same_except_schedule(without_env, with_env)
