"""定时配置校验：属性 3（任务 2.5）+ 需求 1.1/1.6/2.3/9.1 示例（任务 2.9）。

文件末尾的示例部分（任务 2.9）用普通 pytest 函数覆盖四条「行为不随输入变化」的验收
标准：``MODES`` / ``SOURCES`` 两个常量的取值与顺序（需求 1.1、9.1）、``daily`` 模式
空时间点的字面文案（需求 1.6）、时间点一律是 naive 本地时刻（需求 2.3）。这些断言与
输入无关，按 design.md「测试策略 → 单元测试 / 集成测试 / 人工验收的分工」归为示例测试。

本文件的属性部分包含**属性 3**（任务 2.5）：

- 主属性 ``test_validate_never_raises_and_rejections_are_locatable``：喂
  ``invalid_sections()``（任意 JSON 可表达值），断言「不抛异常 + 非此即彼 + 每条错误
  信息都可定位且与 design.md 的字段错误信息表逐字一致」。
- 其后若干**定向**属性测试各自覆盖任务 2.5 列出的一类非法输入（非法 ``mode`` / 非法
  ``source`` / 非法 ``HH:MM`` 原文 / ``interval_minutes < 1`` / ``misfire_grace_seconds
  < 0`` / ``times`` 非字符串列表 / ``daily`` 空 ``times`` / ``local`` + 空 ``qq_uin``），
  并顺带钉住「被忽略的那一半模式规则不会误报」。

错误文案统一从 ``qq_digest.schedule`` 导入常量比对，避免测试与实现各写一份中文而漂移；
需求原文明确规定了字面文案的四条（1.5、2.7、9.5、11.7）另加一次字面断言，这样常量被
改动时能立刻定位到是「实现改了」还是「需求变了」。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import time as dt_time
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

# conftest 先 import：它负责把项目根放进 sys.path（见 conftest 顶部注释），
# 之后 `qq_digest` 才一定可导入。
from conftest import TRICKY_STRINGS, hhmm_strings, invalid_sections
from qq_digest.schedule import (
    DEFAULT_MISFIRE_GRACE_SECONDS,
    ERR_INTERVAL_MIN,
    ERR_INTERVAL_TYPE,
    ERR_MISFIRE_MIN,
    ERR_MISFIRE_TYPE,
    ERR_MODE,
    ERR_SECTION_NOT_MAPPING,
    ERR_SOURCE,
    ERR_SOURCE_NEEDS_UIN,
    ERR_TIMES_EMPTY,
    ERR_TIMES_TYPE,
    MODES,
    SOURCES,
    ScheduleConfig,
    err_bool,
    err_time,
    parse_hhmm,
    validate_schedule,
)

#: 错误字典允许出现的键：段落级一个 + 七个字段名。多一个键就说明信息无法在 UI 上定位
#: （Web 表单的锚点是 ``#err-{key}``，见 design.md「组件与接口 → 2」）。
ALLOWED_ERROR_KEYS = frozenset(
    {
        "schedule",
        "enabled",
        "mode",
        "interval_minutes",
        "times",
        "source",
        "misfire_grace_seconds",
        "catch_up",
    }
)

#: 各键允许出现的固定文案集合（``times`` 的逐项信息是动态拼的，单独处理）。
FIXED_MESSAGES: dict[str, frozenset[str]] = {
    "schedule": frozenset({ERR_SECTION_NOT_MAPPING}),
    "mode": frozenset({ERR_MODE}),
    "source": frozenset({ERR_SOURCE, ERR_SOURCE_NEEDS_UIN}),
    "enabled": frozenset({err_bool("enabled")}),
    "catch_up": frozenset({err_bool("catch_up")}),
    "interval_minutes": frozenset({ERR_INTERVAL_TYPE, ERR_INTERVAL_MIN}),
    "misfire_grace_seconds": frozenset({ERR_MISFIRE_TYPE, ERR_MISFIRE_MIN}),
}

#: 逐项时间点信息之间的分隔符（全角分号），与 ``schedule.py::_TIMES_JOINER`` 一致。
TIMES_JOINER = "；"

#: 一个必然合法的时间点：用于把 times 相关规则排除在其它字段的断言之外。
_A_LEGAL_TIME = "09:00"


# --------------------------------------------------------------------------- #
# 生成器
# --------------------------------------------------------------------------- #


def _uins() -> st.SearchStrategy[str]:
    """``qq_uin``：空字符串（未设置）或数字型字符串。"""
    return st.one_of(
        st.just(""),
        st.integers(min_value=10_000_000, max_value=9_999_999_999).map(str),
    )


def _nonempty_uins() -> st.SearchStrategy[str]:
    """已设置的 ``qq_uin``，用于把 ``local`` 的跨字段规则排除在断言之外。"""
    return st.integers(min_value=10_000_000, max_value=9_999_999_999).map(str)


def _not_in(values: tuple[str, ...]) -> st.SearchStrategy[Any]:
    """任意**不属于**给定枚举集合的值：类型错位的与拼错的都要覆盖。"""
    return st.one_of(
        st.none(),
        st.booleans(),
        st.integers(min_value=-10, max_value=10),
        st.sampled_from(TRICKY_STRINGS),
        st.text(max_size=8),
        st.lists(st.sampled_from(values), max_size=2),
        st.dictionaries(st.text(max_size=3), st.text(max_size=3), max_size=2),
    ).filter(lambda value: value not in values)


def _bad_time_texts() -> st.SearchStrategy[str]:
    """任意**不合法**的时间点字符串；其原文必须出现在错误信息里（需求 2.2）。"""
    return st.one_of(
        st.sampled_from(TRICKY_STRINGS),
        st.text(max_size=6),
        # 不补零 / 越界的数字形态："9:0"、"24:00"、"23:60"…（恰好合法的由 filter 滤掉）
        st.builds(
            lambda hour, minute: f"{hour}:{minute}",
            st.integers(min_value=0, max_value=99),
            st.integers(min_value=0, max_value=99),
        ),
    ).filter(lambda text: parse_hhmm(text) is None)


def _times_with_bad_items() -> st.SearchStrategy[list[str]]:
    """字符串列表，合法与非法混排，且**至少含一项非法**。"""
    return st.lists(
        st.one_of(hhmm_strings(), _bad_time_texts()),
        min_size=1,
        max_size=6,
    ).filter(lambda items: any(parse_hhmm(text) is None for text in items))


def _not_string_lists() -> st.SearchStrategy[Any]:
    """``times`` 的「不是字符串列表」形态：非列表，或列表里混入非字符串项。"""
    leaf = st.one_of(
        st.none(),
        st.booleans(),
        st.integers(min_value=-5, max_value=5),
        st.floats(allow_nan=False, allow_infinity=False, width=32),
        st.lists(hhmm_strings(), max_size=2),
        st.dictionaries(st.text(max_size=3), hhmm_strings(), max_size=2),
    )
    return st.one_of(
        # 非列表：None / 标量 / 单个字符串 / 字典
        st.none(),
        st.booleans(),
        st.integers(min_value=-5, max_value=5),
        st.sampled_from(TRICKY_STRINGS),
        hhmm_strings(),
        st.dictionaries(st.text(max_size=3), hhmm_strings(), max_size=2),
        # 是列表，但至少一项不是字符串
        st.lists(st.one_of(hhmm_strings(), leaf), min_size=1, max_size=4).filter(
            lambda items: any(not isinstance(item, str) for item in items)
        ),
    )


# --------------------------------------------------------------------------- #
# 主属性
# --------------------------------------------------------------------------- #


# Feature: scheduled-digest, Property 3: 校验器对任意输入都不抛异常，且拒绝时给出可定位的中文信息
@settings(max_examples=200, deadline=None)
@given(
    raw=invalid_sections(),
    qq_uin=_uins(),
    fallback=st.integers(min_value=1, max_value=1440),
)
def test_validate_never_raises_and_rejections_are_locatable(
    raw: Any, qq_uin: str, fallback: int
) -> None:
    """任意 JSON 可表达输入下，校验器只返回二元组，且每条错误都可定位。

    ``invalid_sections()`` 覆盖 ``None``、标量、列表、含 ``None`` 的列表、嵌套字典与
    各种畸形字符串。它**不保证**样例一定非法（例如 ``{"source": "local"}`` 在 ``qq_uin``
    非空时是合法的），所以断言写成「非此即彼」而不是「必然拒绝」。

    「不抛异常」由「直接调用、不套 try/except」表达：一旦抛出，hypothesis 会把该输入
    作为反例报出来。

    后半段逐字段核对错误信息，等价于把 design.md 的字段错误信息表当作 oracle：
    每个字段在什么条件下**必须**报什么文案、在什么条件下**必须不**报错，两个方向都钉住。
    否则「返回了非空错误字典」这件事本身无法说明错误是否指向了正确的字段。

    **Validates: Requirements 1.4, 1.5, 1.6, 2.2, 2.7, 9.4, 9.5, 11.7**
    """
    result = validate_schedule(
        raw, qq_uin=qq_uin, fallback_interval_minutes=fallback
    )

    # --- 始终是二元组，且非此即彼 -------------------------------------------- #
    assert isinstance(result, tuple)
    assert len(result) == 2
    cfg, errors = result
    assert isinstance(errors, dict)
    assert (cfg is None) is bool(errors), "必须要么 (配置, {})，要么 (None, 非空错误)"
    if cfg is not None:
        assert isinstance(cfg, ScheduleConfig)
        assert cfg.mode in MODES
        assert cfg.source in SOURCES

    # --- 每条信息都指向一个可定位的键，且文案在允许集合内 ------------------- #
    for key, message in errors.items():
        assert key in ALLOWED_ERROR_KEYS, f"错误键无法在 UI 上定位：{key!r}"
        assert isinstance(message, str)
        assert message.strip(), f"{key} 的错误信息为空"
        if key == "times":
            assert message in {ERR_TIMES_TYPE, ERR_TIMES_EMPTY} or message.startswith(
                "时间点「"
            )
        else:
            assert message in FIXED_MESSAGES[key]

    # --- 段落级：整段不是键值映射（含 raw is None）-------------------------- #
    if not isinstance(raw, Mapping):
        assert errors == {"schedule": ERR_SECTION_NOT_MAPPING}
        return

    # --- 枚举字段（需求 1.4、9.4）------------------------------------------- #
    mode_raw = raw.get("mode", MODES[0])
    if mode_raw in MODES:
        assert "mode" not in errors
    else:
        assert errors.get("mode") == ERR_MODE
        assert all(legal in errors["mode"] for legal in MODES)

    source_raw = raw.get("source", SOURCES[0])
    if source_raw not in SOURCES:
        # 枚举文案优先，不叠加 local + 空 qq_uin 的跨字段错误
        assert errors.get("source") == ERR_SOURCE
        assert all(legal in errors["source"] for legal in SOURCES)
    elif source_raw == "local" and qq_uin == "":
        assert errors.get("source") == ERR_SOURCE_NEEDS_UIN  # 需求 9.5
    else:
        assert "source" not in errors

    # --- 布尔字段：只接受真正的 bool --------------------------------------- #
    for key in ("enabled", "catch_up"):
        value = raw.get(key, False)
        if isinstance(value, bool):
            assert key not in errors
        else:
            assert errors.get(key) == err_bool(key)

    # --- 整数字段：类型优先于取值范围 -------------------------------------- #
    interval = raw.get("interval_minutes", fallback)
    if isinstance(interval, bool) or not isinstance(interval, int):
        assert errors.get("interval_minutes") == ERR_INTERVAL_TYPE
    elif mode_raw == "interval" and interval < 1:
        assert errors.get("interval_minutes") == ERR_INTERVAL_MIN  # 需求 1.5
    else:
        # daily 模式不校验 interval 下界（design.md：切换模式不被另一半表单卡住）
        assert "interval_minutes" not in errors

    misfire = raw.get("misfire_grace_seconds", DEFAULT_MISFIRE_GRACE_SECONDS)
    if isinstance(misfire, bool) or not isinstance(misfire, int):
        assert errors.get("misfire_grace_seconds") == ERR_MISFIRE_TYPE
    elif misfire < 0:
        assert errors.get("misfire_grace_seconds") == ERR_MISFIRE_MIN  # 需求 11.7
    else:
        assert "misfire_grace_seconds" not in errors

    # --- 时间点：类型 → 逐项原文 → daily 非空（需求 2.2、2.7、1.6）--------- #
    times_raw = raw.get("times", ())
    if not isinstance(times_raw, (list, tuple)) or any(
        not isinstance(item, str) for item in times_raw
    ):
        assert errors.get("times") == ERR_TIMES_TYPE
    else:
        bad = list(dict.fromkeys(t for t in times_raw if parse_hhmm(t) is None))
        if bad:
            assert errors.get("times") == TIMES_JOINER.join(err_time(t) for t in bad)
            for text in bad:
                assert text in errors["times"], "错误信息必须含非法时间点的原文"
        elif mode_raw == "daily" and not times_raw:
            assert errors.get("times") == ERR_TIMES_EMPTY
        else:
            assert "times" not in errors


# --------------------------------------------------------------------------- #
# 定向属性：逐类非法输入
# --------------------------------------------------------------------------- #


@settings(max_examples=200, deadline=None)
@given(
    mode=_not_in(MODES),
    with_times=st.booleans(),
    interval=st.integers(min_value=1, max_value=1440),
    qq_uin=_nonempty_uins(),
)
def test_invalid_mode_message_lists_all_legal_modes(
    mode: Any, with_times: bool, interval: int, qq_uin: str
) -> None:
    """非法 ``mode`` 被拒，信息含全部合法取值，且不牵连模式相关的另一半规则。

    ``with_times`` 两侧同时覆盖「空 times」与「有 times」：``mode`` 本身非法时
    ``daily`` 的非空要求不应被套用（用户得先把模式改对）。

    **Validates: Requirements 1.4**
    """
    section: dict[str, Any] = {
        "mode": mode,
        "interval_minutes": interval,
        "times": [_A_LEGAL_TIME] if with_times else [],
    }

    cfg, errors = validate_schedule(section, qq_uin=qq_uin)

    assert cfg is None
    assert errors == {"mode": ERR_MODE}
    for legal in MODES:
        assert legal in errors["mode"]


@settings(max_examples=200, deadline=None)
@given(source=_not_in(SOURCES), mode=st.sampled_from(MODES), qq_uin=_uins())
def test_invalid_source_message_lists_all_legal_sources(
    source: Any, mode: str, qq_uin: str
) -> None:
    """非法 ``source`` 被拒，信息含全部合法取值，且不叠加 ``qq_uin`` 跨字段错误。

    ``qq_uin`` 取空与非空两侧：``source`` 本身非法时，用户要先把数据源改对，
    「本地扫库源需要先设置 qq_uin」此刻没有意义（enum 文案优先）。

    **Validates: Requirements 9.4**
    """
    section = {"mode": mode, "source": source, "times": [_A_LEGAL_TIME]}

    cfg, errors = validate_schedule(section, qq_uin=qq_uin)

    assert cfg is None
    assert errors == {"source": ERR_SOURCE}
    for legal in SOURCES:
        assert legal in errors["source"]


@settings(max_examples=200, deadline=None)
@given(
    times=_times_with_bad_items(),
    mode=st.sampled_from(MODES),
    qq_uin=_nonempty_uins(),
)
def test_invalid_time_message_contains_every_original_text(
    times: list[str], mode: str, qq_uin: str
) -> None:
    """任一时间点不合规就整份拒绝，且每个非法项的**原文**都出现在信息里。

    格式校验不分模式（``ScheduleConfig.times`` 是 ``tuple[time, ...]``，非法字符串
    没有内部表示可存），所以 ``mode`` 两侧都断言同一结果；多项非法时逐项信息用全角
    分号连接，重复的错字只报一次。

    **Validates: Requirements 2.2**
    """
    bad = list(dict.fromkeys(text for text in times if parse_hhmm(text) is None))

    cfg, errors = validate_schedule({"mode": mode, "times": times}, qq_uin=qq_uin)

    assert cfg is None
    assert set(errors) == {"times"}
    assert errors["times"] == TIMES_JOINER.join(err_time(text) for text in bad)
    for text in bad:
        assert text in errors["times"]
        assert err_time(text) in errors["times"]


@settings(max_examples=200, deadline=None)
@given(times=_not_string_lists(), mode=st.sampled_from(MODES), qq_uin=_nonempty_uins())
def test_times_must_be_a_list_of_strings(
    times: Any, mode: str, qq_uin: str
) -> None:
    """``times`` 不是字符串列表时，文案与需求 2.7 逐字一致。

    覆盖两类形态：整体不是列表（``None`` / 标量 / 单个 ``"09:00"`` / 字典），
    以及是列表但混入了非字符串项。

    **Validates: Requirements 2.7**
    """
    cfg, errors = validate_schedule({"mode": mode, "times": times}, qq_uin=qq_uin)

    assert cfg is None
    assert errors == {"times": ERR_TIMES_TYPE}
    assert ERR_TIMES_TYPE == "时间点必须是 HH:MM 字符串列表"  # 需求 2.7 原文


@settings(max_examples=200, deadline=None)
@given(bad=st.integers(max_value=0), qq_uin=_nonempty_uins())
def test_interval_below_one_rejected_only_in_interval_mode(
    bad: int, qq_uin: str
) -> None:
    """``interval`` 模式下 ``interval_minutes < 1`` 被拒；``daily`` 模式下原样保留。

    后半段是需求 1.5 的边界：``daily`` 模式不校验 ``interval_minutes`` 下界，
    被忽略的取值仍会持久化，用户切回 ``interval`` 时值还在（design.md 的显式取舍）。

    **Validates: Requirements 1.5**
    """
    cfg, errors = validate_schedule(
        {"mode": "interval", "interval_minutes": bad}, qq_uin=qq_uin
    )
    assert cfg is None
    assert errors == {"interval_minutes": ERR_INTERVAL_MIN}
    assert ERR_INTERVAL_MIN == "间隔必须 >= 1 分钟"  # 需求 1.5 原文

    kept, no_errors = validate_schedule(
        {"mode": "daily", "interval_minutes": bad, "times": [_A_LEGAL_TIME]},
        qq_uin=qq_uin,
    )
    assert no_errors == {}
    assert kept is not None
    assert kept.interval_minutes == bad


@settings(max_examples=200, deadline=None)
@given(
    bad=st.integers(max_value=-1),
    ok=st.integers(min_value=0, max_value=86_400),
    mode=st.sampled_from(MODES),
    qq_uin=_nonempty_uins(),
)
def test_negative_misfire_rejected_in_every_mode(
    bad: int, ok: int, mode: str, qq_uin: str
) -> None:
    """``misfire_grace_seconds < 0`` 在两种模式下都被拒；``>= 0`` 一律接受。

    与 ``interval_minutes`` 不同，这一条不分模式生效；``0`` 是合法下界（需求 11.7
    只禁负数，落到调度库时才抬到 1 秒，见 design.md D8）。

    **Validates: Requirements 11.7**
    """
    section = {"mode": mode, "times": [_A_LEGAL_TIME]}

    cfg, errors = validate_schedule(
        {**section, "misfire_grace_seconds": bad}, qq_uin=qq_uin
    )
    assert cfg is None
    assert errors == {"misfire_grace_seconds": ERR_MISFIRE_MIN}
    assert ERR_MISFIRE_MIN == "misfire_grace_seconds 必须 >= 0"  # 需求 11.7 原文

    accepted, no_errors = validate_schedule(
        {**section, "misfire_grace_seconds": ok}, qq_uin=qq_uin
    )
    assert no_errors == {}
    assert accepted is not None
    assert accepted.misfire_grace_seconds == ok


@settings(max_examples=200, deadline=None)
@given(
    times_present=st.booleans(),
    enabled=st.booleans(),
    catch_up=st.booleans(),
    qq_uin=_nonempty_uins(),
)
def test_daily_without_times_rejected_but_interval_allows_empty(
    times_present: bool, enabled: bool, catch_up: bool, qq_uin: str
) -> None:
    """``daily`` 模式空时间点被拒；``interval`` 模式允许空时间点。

    ``times_present`` 两侧覆盖「显式空列表」与「字段缺失」，两者语义相同。

    **Validates: Requirements 1.6**
    """
    section: dict[str, Any] = {"enabled": enabled, "catch_up": catch_up}
    if times_present:
        section["times"] = []

    cfg, errors = validate_schedule({**section, "mode": "daily"}, qq_uin=qq_uin)
    assert cfg is None
    assert errors == {"times": ERR_TIMES_EMPTY}

    accepted, no_errors = validate_schedule(
        {**section, "mode": "interval"}, qq_uin=qq_uin
    )
    assert no_errors == {}
    assert accepted is not None
    assert accepted.times == ()


@settings(max_examples=200, deadline=None)
@given(qq_uin=_uins(), mode=st.sampled_from(MODES), enabled=st.booleans())
def test_local_source_requires_qq_uin(qq_uin: str, mode: str, enabled: bool) -> None:
    """``source == "local"`` 且 ``qq_uin`` 为空时被拒，否则接受。

    跨字段规则挂在 ``source`` 键上（UI 里定位到数据源选择框），文案与需求 9.5 一致。

    **Validates: Requirements 9.5**
    """
    section = {
        "mode": mode,
        "enabled": enabled,
        "source": "local",
        "times": [_A_LEGAL_TIME],
    }

    cfg, errors = validate_schedule(section, qq_uin=qq_uin)

    if qq_uin == "":
        assert cfg is None
        assert errors == {"source": ERR_SOURCE_NEEDS_UIN}
        assert ERR_SOURCE_NEEDS_UIN == "本地扫库源需要先设置 qq_uin"  # 需求 9.5 原文
    else:
        assert errors == {}
        assert cfg is not None
        assert cfg.source == "local"


# --------------------------------------------------------------------------- #
# 示例断言：模式/数据源常量与固定文案（任务 2.9）
# --------------------------------------------------------------------------- #
#
# 这四条验收标准的行为不随输入变化（两个常量的取值、一句固定文案、一条类型不变量），
# 用属性测试跑 200 次只是把同一句断言重复 200 遍，故按 design.md「测试策略 → 单元测试 /
# 集成测试 / 人工验收的分工」归为示例测试：普通 pytest 函数、单个断言场景。

#: 示例断言里用的「已设置」账号：只为让 ``source`` 的跨字段规则（需求 9.5）不参与，
#: 取值本身无关紧要。
_A_UIN = "123456789"


def test_modes_constant_and_both_modes_pass_validation() -> None:
    """``MODES`` 的取值与顺序固定，且两种模式各能通过校验一次。

    顺序一并钉住：``MODES[0]`` 既是校验器缺字段时的缺省与占位取值
    （``schedule.py`` 里 ``raw.get("mode", MODES[0])``），也是需求 10.1 规定的默认模式，
    顺序被调换会静默改掉「没写 mode 时按什么模式解释」。

    两次校验各取一份最小的合法段落：``interval`` 只给周期，``daily`` 只给时间点，
    其余字段走默认值。

    **Validates: Requirements 1.1**
    """
    assert MODES == ("interval", "daily")

    interval_cfg, interval_errors = validate_schedule(
        {"mode": "interval", "interval_minutes": 60}, qq_uin=_A_UIN
    )
    assert interval_errors == {}
    assert interval_cfg is not None
    assert interval_cfg.mode == "interval"
    assert interval_cfg.interval_minutes == 60

    daily_cfg, daily_errors = validate_schedule(
        {"mode": "daily", "times": ["09:00", "21:00"]}, qq_uin=_A_UIN
    )
    assert daily_errors == {}
    assert daily_cfg is not None
    assert daily_cfg.mode == "daily"
    assert daily_cfg.times == (dt_time(9, 0), dt_time(21, 0))


def test_daily_empty_times_error_message_is_verbatim() -> None:
    """``daily`` + 空 ``times`` 的错误文案与需求 1.6 的原文逐字一致。

    这里断言的是**字面量**而不是常量之间相等：属性测试（``test_daily_without_times_
    rejected_but_interval_allows_empty``）比对的是 ``ERR_TIMES_EMPTY`` 常量，一旦常量
    被改写，那条属性照样通过。字面断言把需求原文固定在测试里，改动实现时能立刻看出
    是「实现漂了」还是「需求变了」。

    **Validates: Requirements 1.6**
    """
    assert ERR_TIMES_EMPTY == "daily 模式至少需要一个时间点"

    cfg, errors = validate_schedule({"mode": "daily", "times": []}, qq_uin=_A_UIN)

    assert cfg is None
    assert errors == {"times": "daily 模式至少需要一个时间点"}


def test_parse_hhmm_returns_naive_minute_precision_time() -> None:
    """``parse_hhmm`` 产出的时刻是 naive、精度到分钟。

    按 design.md A5，naive（``tzinfo is None``）即「进程所在机器的本地时区」，与既有
    代码里 ``time.localtime`` / ``time.strftime`` 的口径一致。附上时区会有两处直接后果：
    ``sorted()`` 与 ``set()`` 在混合 aware/naive 值时行为不一致（需求 2.4 的去重升序），
    以及 ``format_hhmm`` 只输出时分、往返会丢掉这段信息（需求 2.6）。

    秒与微秒必须为 0：``HH:MM`` 里没有这两段信息，非零值只能来自实现自己造的默认值。

    **Validates: Requirements 2.3**
    """
    for text in ("00:00", "09:00", "12:34", "23:59"):
        moment = parse_hhmm(text)
        assert moment is not None, f"合法时间点被拒：{text!r}"
        assert moment.tzinfo is None, f"{text!r} 被附加了时区：{moment.tzinfo!r}"
        assert moment.utcoffset() is None
        assert moment.second == 0
        assert moment.microsecond == 0


def test_validator_keeps_times_naive_and_unshifted() -> None:
    """校验器不给时间点附加时区、也不做时区换算。

    ``cfg.times`` 逐项与输入字面对应（只是去重升序），因此「09:00」在配置里仍然是
    本地时刻 9 点，不会被折算成 UTC 或任何其它偏移。

    **Validates: Requirements 2.3**
    """
    cfg, errors = validate_schedule(
        {"mode": "daily", "times": ["23:59", "00:00", "09:00"]}, qq_uin=_A_UIN
    )

    assert errors == {}
    assert cfg is not None
    assert cfg.times == (dt_time(0, 0), dt_time(9, 0), dt_time(23, 59))
    for moment in cfg.times:
        assert moment.tzinfo is None
        assert moment.utcoffset() is None
        assert moment.second == 0
        assert moment.microsecond == 0


def test_sources_constant_and_default_source() -> None:
    """``SOURCES`` 的取值与顺序固定，``ScheduleConfig`` 带一个取值在其中的数据源字段。

    顺序同样是语义的一部分：``SOURCES[0]`` 是缺字段时的缺省取值，需求 10.1 规定无
    ``schedule`` 段落时数据源为 ``onebot``，也与 Web 控制台现有手动按钮（只调
    ``run_onebot_once``）保持一致。

    **Validates: Requirements 9.1**
    """
    assert SOURCES == ("onebot", "local")
    assert ScheduleConfig().source == "onebot"
    assert ScheduleConfig().source in SOURCES
