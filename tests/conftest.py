"""scheduled-digest 测试设施：共用夹具与 hypothesis 生成器。

约定（任务 1.2）：

- 三个夹具（``write_config`` / ``fake_pipelines`` / ``freeze_now``）都返回**同名的模块级
  可调用对象**。因此不论以夹具方式注入，还是 ``from conftest import write_config`` 直接
  导入，调用写法完全一致，后续任务不必记两套签名。
- 生成器（``hhmm_strings`` / ``schedule_configs`` / ``invalid_sections`` / ``yaml_dicts``）
  是普通模块级函数，返回 hypothesis strategy，供 ``@given`` 直接使用。
- 本文件只 import ``qq_digest.schedule`` 的纯函数层（``schedule_configs()`` 要造
  ``ScheduleConfig`` 实例），不 import ``qq_digest.jobs``。该 import 必须排在下面的
  ``sys.path`` 修补之后，因此不在文件顶部。
- 测试不接触真实 QQ 库、不调 Ollama、不写项目内 ``data/``：配置一律写在 ``tmp_path``，
  流水线一律用 ``fake_pipelines()`` 注入。
"""

from __future__ import annotations

import copy
import string
import sys
import threading
import time
from collections import abc as cabc
from dataclasses import dataclass, field
from datetime import datetime
from datetime import time as dt_time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Mapping, Sequence

import pytest
import yaml
from hypothesis import HealthCheck, settings
from hypothesis import strategies as st

if TYPE_CHECKING:  # pragma: no cover - 仅供类型检查
    from qq_digest.config import AppConfig

# 让 `pytest`（不经 `python -m`）也能 import qq_digest：pytest 只会把 tests/ 放进
# sys.path，项目根需要自己补。
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 只在 sys.path 补好之后才能 import qq_digest（见上一段），所以这一行刻意不在文件顶部。
# 取的是 schedule.py 的纯函数层，它只依赖标准库，不会把 apscheduler 拖进 conftest。
from qq_digest.schedule import MODES, SOURCES, ScheduleConfig, parse_hhmm  # noqa: E402


# 属性测试里 tmp_path / monkeypatch 这类函数级夹具在同一个 @given 的多个样例间不重置，
# hypothesis 默认会因此报健康检查失败。本功能的写盘与 HTTP 属性测试（属性 4~6、15~17）
# 就是这么用的（design.md「测试策略」已定），故在配置层统一放行，让各测试保持
# @settings(max_examples=200, deadline=None) 的统一写法。
settings.register_profile(
    "qq-digest",
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
settings.load_profile("qq-digest")


# --------------------------------------------------------------------------- #
# 配置文件工厂
# --------------------------------------------------------------------------- #


def write_config(
    tmp_path: Path,
    mapping: Mapping[str, Any] | None = None,
    *,
    name: str = "config.yaml",
) -> Path:
    """把 dict 写成 YAML 文件并返回路径，供 ``load_config(path)`` 读。

    参数与 ``config.py::write_schedule_section`` 的序列化口径保持一致
    （``allow_unicode=True``、``sort_keys=False``），这样「先写后读」的往返测试
    比较的是同一套 YAML 表示。
    """
    path = Path(tmp_path) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(
        dict(mapping or {}),
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture(name="write_config")
def write_config_fixture() -> Callable[..., Path]:
    """夹具形式暴露 ``write_config``，签名与模块级函数一致。"""
    return write_config


# --------------------------------------------------------------------------- #
# 假流水线
# --------------------------------------------------------------------------- #

DEFAULT_FAKE_REPORT = "data/reports/digest_fake.md"


def fail(message: str = "假流水线失败") -> RuntimeError:
    """构造一个「本轮应抛出」的结果项，供 ``fake_pipelines(results=[...])`` 使用。"""
    return RuntimeError(message)


@dataclass(frozen=True)
class PipelineCall:
    """一次假流水线调用的记录。"""

    index: int  # 全局调用序号，从 0 开始，两个数据源共用一个计数
    source: str  # "onebot" | "local"
    cfg: AppConfig = field(compare=False, repr=False)


class FakePipelines(cabc.Mapping):
    """``{"onebot": fn, "local": fn}`` 形态的假流水线映射。

    每个 fn 的签名与真流水线一致：``(cfg) -> Path | None``。本对象自身即 Mapping，
    可以直接传给 ``JobRunner(cfg, pipelines=fp)``；也可以用 ``fp.mapping`` 取一份
    普通 dict。

    ``results`` 是按**全局调用序号**依次消费的结果序列，每一项可以是：

    - ``BaseException`` 实例 → 抛出该异常（用 ``fail("...")`` 快速构造）
    - ``str`` / ``Path`` → 作为报告路径返回 ``Path(...)``
    - ``None`` → 返回 ``None``（流水线未产出报告）

    序列耗尽后重复最后一项；``results`` 为 ``None``（默认）时每次都返回 ``report``。

    其它开关：

    - ``block_until``：给定 ``threading.Event`` 时，每次调用阻塞到该事件被 set
      （最多等 ``block_timeout`` 秒，避免测试挂死）。供并发属性（属性 9）用。
    - ``started``：每次调用进入时 set 的外部事件；不传也可以用自带的 ``fp.started``。
    - ``hold``：进入后先 sleep 这么多秒，用来加宽并发窗口。
    """

    def __init__(
        self,
        results: Sequence[Any] | None = None,
        *,
        report: str | Path | None = DEFAULT_FAKE_REPORT,
        block_until: threading.Event | None = None,
        started: threading.Event | None = None,
        hold: float = 0.0,
        block_timeout: float = 10.0,
    ) -> None:
        self._results = None if results is None else list(results)
        self._report = report
        self._block_until = block_until
        self._external_started = started
        self._hold = hold
        self._block_timeout = block_timeout

        self._lock = threading.Lock()
        self.calls: list[PipelineCall] = []
        self.active = 0
        self.concurrency_peak = 0
        #: 任一数据源被调用后即 set，供测试等到「有一轮确实在跑」再断言
        self.started = threading.Event()

        self.mapping: dict[str, Callable[[AppConfig], Path | None]] = {
            "onebot": self._make("onebot"),
            "local": self._make("local"),
        }

    # -- Mapping 协议 ------------------------------------------------------- #

    def __getitem__(self, key: str) -> Callable[[AppConfig], Path | None]:
        return self.mapping[key]

    def __iter__(self) -> cabc.Iterator:
        return iter(self.mapping)

    def __len__(self) -> int:
        return len(self.mapping)

    # -- 计数与断言辅助 ----------------------------------------------------- #

    @property
    def call_count(self) -> int:
        """两个数据源合计的调用次数。"""
        with self._lock:
            return len(self.calls)

    def calls_for(self, source: str) -> int:
        """指定数据源的调用次数。"""
        with self._lock:
            return sum(1 for c in self.calls if c.source == source)

    def sources(self) -> list[str]:
        """按调用顺序列出被调用的数据源。"""
        with self._lock:
            return [c.source for c in self.calls]

    def wait_started(self, timeout: float = 5.0) -> bool:
        """等到至少有一次调用进入过。"""
        return self.started.wait(timeout)

    # -- 内部 --------------------------------------------------------------- #

    def _outcome(self, index: int) -> Any:
        if not self._results:
            return self._report
        if index < len(self._results):
            return self._results[index]
        return self._results[-1]

    def _make(self, source: str) -> Callable[[AppConfig], Path | None]:
        def run(cfg: AppConfig) -> Path | None:
            with self._lock:
                index = len(self.calls)
                self.calls.append(PipelineCall(index=index, source=source, cfg=cfg))
                self.active += 1
                if self.active > self.concurrency_peak:
                    self.concurrency_peak = self.active
            try:
                self.started.set()
                if self._external_started is not None:
                    self._external_started.set()
                if self._hold > 0:
                    time.sleep(self._hold)
                if self._block_until is not None:
                    self._block_until.wait(self._block_timeout)
                outcome = self._outcome(index)
                if isinstance(outcome, BaseException):
                    raise outcome
                if outcome is None:
                    return None
                return Path(outcome)
            finally:
                with self._lock:
                    self.active -= 1

        run.__name__ = f"fake_{source}_pipeline"
        return run


def fake_pipelines(
    results: Sequence[Any] | None = None,
    *,
    report: str | Path | None = DEFAULT_FAKE_REPORT,
    block_until: threading.Event | None = None,
    started: threading.Event | None = None,
    hold: float = 0.0,
    block_timeout: float = 10.0,
) -> FakePipelines:
    """产出假流水线映射（``{"onebot": fn, "local": fn}``），见 ``FakePipelines``。"""
    return FakePipelines(
        results,
        report=report,
        block_until=block_until,
        started=started,
        hold=hold,
        block_timeout=block_timeout,
    )


@pytest.fixture(name="fake_pipelines")
def fake_pipelines_fixture() -> Callable[..., FakePipelines]:
    """夹具形式暴露 ``fake_pipelines``，签名与模块级函数一致。"""
    return fake_pipelines


# --------------------------------------------------------------------------- #
# 固定参照时刻
# --------------------------------------------------------------------------- #

#: 固定参照时刻：naive（按 A5 即本地时区），分钟不为 0、时刻在下午，便于覆盖
#: 「今天已过 / 今天未到 / 跨午夜」三种下次执行时间分支。
FROZEN_NOW = datetime(2026, 7, 27, 21, 30, 0)


def freeze_now(**overrides: Any) -> datetime:
    """返回固定参照 ``datetime``，供 ``next_run_at()`` / ``catch_up_due()`` 注入。

    可按字段覆盖：``freeze_now(hour=8, minute=59)``。
    """
    return FROZEN_NOW.replace(**overrides)


@pytest.fixture(name="freeze_now")
def freeze_now_fixture() -> Callable[..., datetime]:
    """夹具形式暴露 ``freeze_now``，签名与模块级函数一致。"""
    return freeze_now


# --------------------------------------------------------------------------- #
# 生成器：合法时间点
# --------------------------------------------------------------------------- #


def hhmm_strings() -> st.SearchStrategy[str]:
    """严格两位 ``HH:MM``（``00:00``–``23:59``）。

    由 ``st.integers`` 组合而成，不用自由文本，因此生成的每一个值都必然合法——
    非法形态由 ``invalid_sections()`` 与定向用例负责。
    """
    return st.builds(
        lambda h, m: f"{h:02d}:{m:02d}",
        st.integers(min_value=0, max_value=23),
        st.integers(min_value=0, max_value=59),
    )


# --------------------------------------------------------------------------- #
# 生成器：任意 schedule 段落（多为非法）
# --------------------------------------------------------------------------- #

SCHEDULE_KEYS = (
    "enabled",
    "mode",
    "interval_minutes",
    "times",
    "source",
    "misfire_grace_seconds",
    "catch_up",
)

# 定向覆盖需求 2.2 / 2.7 关心的字符串形态：空串、纯空格、全角冒号、全角数字、
# 单位数小时、缺位分钟、带首尾空格、越界、分隔符缺失、多余秒位、带换行。
TRICKY_STRINGS = (
    "",
    " ",
    "  ",
    "\t",
    "\n",
    "09：00",
    "０９:００",
    "9:00",
    "09:0",
    "9:0",
    " 09:00",
    "09:00 ",
    "09:00\n",
    "24:00",
    "23:60",
    "12:60",
    "-1:00",
    "0900",
    "09:00:00",
    "09-00",
    "interval",
    "daily",
    "cron",
    "onebot",
    "local",
    "true",
    "false",
    "60",
    "300",
    "每天九点",
)

# 定向覆盖的整段形态：None、标量、列表、含 None 的列表、嵌套字典、类型错位、越界取值。
_EDGE_SECTIONS: tuple[Any, ...] = (
    None,
    {},
    [],
    "",
    "schedule",
    0,
    -1,
    False,
    [None],
    ["09:00"],
    {"times": None},
    {"times": [None]},
    {"times": ["09:00", None]},
    {"times": "09:00"},
    {"times": {}},
    {"times": {"0": "09:00"}},
    {"times": [["09:00"]]},
    {"mode": "cron", "times": ["09:00"]},
    {"mode": "daily", "times": []},
    {"mode": "daily", "times": ["09：00"]},
    {"mode": "daily", "times": [" 09:00 "]},
    {"mode": "daily", "times": ["24:00"]},
    {"mode": "daily"},
    {"mode": "interval", "interval_minutes": 0},
    {"mode": "interval", "interval_minutes": -1},
    {"mode": "interval", "interval_minutes": "60"},
    {"mode": "interval", "interval_minutes": None},
    {"mode": None},
    {"source": "napcat"},
    {"source": "local"},
    {"source": None},
    {"misfire_grace_seconds": -1},
    {"misfire_grace_seconds": "300"},
    {"misfire_grace_seconds": None},
    {"enabled": "true", "catch_up": 1},
    {"enabled": None},
    {"enabled": 1},
    {"mode": None, "source": None, "times": None},
    {"enabled": True, "mode": "daily", "times": ["09:00", "09:00", "08:00"]},
    {"schedule": {"mode": "daily"}},
)


def _json_scalars() -> st.SearchStrategy[Any]:
    return st.one_of(
        st.none(),
        st.booleans(),
        st.integers(min_value=-1000, max_value=1000),
        st.floats(allow_nan=False, allow_infinity=False, width=32),
        st.sampled_from(TRICKY_STRINGS),
        st.text(max_size=8),
    )


def _json_values(max_leaves: int = 8) -> st.SearchStrategy[Any]:
    """任意 JSON 可表达值：标量 / 列表 / 嵌套字典的递归组合。"""
    return st.recursive(
        _json_scalars(),
        lambda children: st.one_of(
            st.lists(children, max_size=4),
            st.dictionaries(
                keys=st.one_of(st.sampled_from(SCHEDULE_KEYS), st.text(max_size=6)),
                values=children,
                max_size=5,
            ),
        ),
        max_leaves=max_leaves,
    )


def invalid_sections() -> st.SearchStrategy[Any]:
    """任意 JSON 可表达值，外加定向的边界形态。

    ``_EDGE_SECTIONS`` 里的值会被深拷贝，测试对其做任何改写都不会污染后续样例。
    绝大多数样例是非法段落，但**不保证**一定非法（例如 ``{"source": "local"}`` 在
    ``qq_uin`` 非空时是合法的），因此属性 3 的断言写成「非此即彼」而不是「必然拒绝」。
    """
    return st.one_of(
        _json_values(),
        st.sampled_from(_EDGE_SECTIONS).map(copy.deepcopy),
    )


# --------------------------------------------------------------------------- #
# 生成器：不含 schedule 键的 YAML 字典
# --------------------------------------------------------------------------- #

_CHINESE_CHARS = "群聊摘要测试中文键值日报早晚班项目组前端后端闲聊"
_SAFE_TEXT_CHARS = string.ascii_letters + string.digits + "_-." + _CHINESE_CHARS

# 与 load_config 无关的附加键，用来验证「写回只改动 schedule 段落」（属性 5）。
# 取自固定集合，保证既不与 load_config 认识的键冲突，也不会撞上 "schedule"。
EXTRA_KEYS = (
    "note",
    "备注",
    "custom_flag",
    "custom_count",
    "自定义",
    "legacy_option",
)


def _chinese_text(min_size: int = 1, max_size: int = 6) -> st.SearchStrategy[str]:
    return st.text(alphabet=_CHINESE_CHARS, min_size=min_size, max_size=max_size)


def _numeric_strings() -> st.SearchStrategy[str]:
    """数字型字符串，如 ``"123456789"``：YAML 里必须仍然读回 ``str``。"""
    return st.integers(min_value=10_000_000, max_value=9_999_999_999).map(str)


def _yaml_scalars() -> st.SearchStrategy[Any]:
    """能被 ``yaml.safe_dump`` → ``yaml.safe_load`` 原值读回的标量。

    不含 float（避免精度与 ``.0`` 表示的干扰）、不含控制字符（避免块标量改写）。
    """
    return st.one_of(
        st.booleans(),
        st.integers(min_value=-10_000, max_value=10_000),
        st.text(alphabet=_SAFE_TEXT_CHARS, max_size=10),
        _chinese_text(),
        _numeric_strings(),
    )


def _merge_extras(data: Mapping[str, Any]) -> dict[str, Any]:
    """把 ``_extras`` 子字典抬到顶层（纯函数，不改动入参）。"""
    out = {k: v for k, v in data.items() if k != "_extras"}
    out.update(data.get("_extras") or {})
    return out


def yaml_dicts() -> st.SearchStrategy[dict[str, Any]]:
    """YAML 可表达、且**不含 ``schedule`` 键**的配置字典。

    生成的每一份字典都能被 ``load_config`` 直接读（键的类型都在它的 ``int()`` /
    ``str()`` 口径内），并且保证覆盖：

    - ``scan_interval_minutes``（需求 10.2、10.3 的既有语义）
    - ``onebot.digest_interval_minutes``（需求 10.1 的兜底来源）
    - 数字型字符串 ``qq_uin``（如 ``"123456789"``）
    - 中文字符串（``group_whitelist`` 至少一项）
    - 若干与 schedule 无关的附加键（属性 5 要逐键比对）
    """
    interval = st.integers(min_value=1, max_value=10_000)
    return st.fixed_dictionaries(
        {
            "qq_uin": _numeric_strings(),
            "scan_interval_minutes": interval,
            "group_whitelist": st.lists(
                st.one_of(_chinese_text(), _numeric_strings()),
                min_size=1,
                max_size=3,
            ),
            "onebot": st.fixed_dictionaries(
                {"digest_interval_minutes": interval},
                optional={
                    "enabled": st.booleans(),
                    "mode": st.sampled_from(("reverse_ws", "ws")),
                    "host": st.just("127.0.0.1"),
                    "port": st.integers(min_value=1, max_value=65535),
                    "access_token": st.text(alphabet=_SAFE_TEXT_CHARS, max_size=8),
                },
            ),
        },
        optional={
            "lookback_hours": st.integers(min_value=1, max_value=240),
            "max_messages_per_group": st.integers(min_value=1, max_value=1000),
            "min_messages_to_summarize": st.integers(min_value=0, max_value=50),
            "ollama": st.fixed_dictionaries(
                {},
                optional={
                    "base_url": st.just("http://127.0.0.1:11434"),
                    "model": st.sampled_from(("qwen3:8b", "qwen2.5:14b")),
                    "timeout_seconds": st.integers(min_value=1, max_value=600),
                },
            ),
            "web": st.fixed_dictionaries(
                {},
                optional={
                    "host": st.just("127.0.0.1"),
                    "port": st.integers(min_value=0, max_value=65535),
                    "open_browser": st.booleans(),
                },
            ),
            "decrypt": st.fixed_dictionaries(
                {},
                optional={"force": st.booleans()},
            ),
            "_extras": st.dictionaries(
                keys=st.sampled_from(EXTRA_KEYS),
                values=_yaml_scalars(),
                max_size=4,
            ),
        },
    ).map(_merge_extras)


# --------------------------------------------------------------------------- #
# 生成器：合法 ScheduleConfig
# --------------------------------------------------------------------------- #
#
# 「合法」在这里是硬要求：这个生成器服务的属性（4、5、6 与后面的调度器属性）都假定
# 配置本身没问题，只考察写盘、读回、注册触发器这些环节。因此三条不变量必须在**生成阶段**
# 就成立，否则读回时被规范化或被拒绝，往返断言会失败在生成器身上而不是被测代码上：
#
# 1. ``times`` 已去重升序——``validate_schedule`` 会做 ``tuple(sorted(set(...)))``
#    （需求 2.4），生成器给出乱序或含重复的值时读回对象与写入对象不相等。
# 2. ``mode == "daily"`` 时 ``times`` 非空（需求 1.6）。
# 3. ``interval_minutes >= 1``（需求 1.5）。两种模式都满足：``daily`` 模式下校验器不看
#    这个下界，但让它照样合法，同一份取值切回 ``interval`` 也能原样往返。
#
# 唯一**不能**在生成器里保证的合法性是需求 9.5 的跨字段规则：``source == "local"`` 要求
# ``qq_uin`` 非空，而 ``qq_uin`` 不属于 schedule 段落。调用方要保证被读回的那份
# ``config.yaml`` 带一个非空 ``qq_uin``（``yaml_dicts()`` 生成的字典恒满足这一条），
# 否则 ``source == "local"`` 的样例会在读回时被判非法。

#: 生成的时间点个数上限。取 4 而不是更大：属性关心的是「多时间点」这一形态本身，
#: 列表再长也不会覆盖到新分支，只会拖慢 200 次迭代。
MAX_GENERATED_TIMES = 4

#: ``interval_minutes`` 的生成上限（约一周），与 ``test_config_compat`` 里的口径一致。
MAX_GENERATED_INTERVAL_MINUTES = 10_000

#: ``misfire_grace_seconds`` 的生成上限（一天）。下界取 0——需求 11.7 只禁负数，
#: ``0`` 是合法边界，交给生成器覆盖（design.md「测试策略」）。
MAX_GENERATED_MISFIRE_SECONDS = 86_400


def _times_tuples(
    *, min_size: int = 0, max_size: int = MAX_GENERATED_TIMES
) -> st.SearchStrategy[tuple[dt_time, ...]]:
    """``ScheduleConfig.times`` 的取值：``hhmm_strings()`` 解析后去重升序。

    走「字符串 → :func:`parse_hhmm`」而不是 ``st.times()``：配置里的时间点只可能来自
    ``HH:MM`` 的解析结果（naive、分钟精度、秒与微秒为 0），``st.times()`` 会带上秒与
    微秒，产出的对象根本不是这个功能能表示的状态，写盘时会被 ``format_hhmm`` 截断。

    ``min_size >= 1`` 时结果必然非空：每个 ``HH:MM`` 字符串都解析出一个时刻，去重只会
    减少个数、不可能清空。
    """
    return st.lists(hhmm_strings(), min_size=min_size, max_size=max_size).map(
        lambda texts: tuple(sorted({parse_hhmm(text) for text in texts}))
    )


def schedule_configs() -> st.SearchStrategy[ScheduleConfig]:
    """合法 ``ScheduleConfig``：``interval`` 与 ``daily`` 两支各占一半。

    字段取值全部落在 ``validate_schedule`` 接受的范围内（见本节开头的三条不变量），
    因此 ``load_schedule(to_yaml_section(cfg))`` 拿到的错误字典恒为空、配置对象与
    ``cfg`` 相等——除了 ``source == "local"`` 那条需要非空 ``qq_uin`` 的跨字段规则，
    那是调用方的责任。

    两支的差别只有 ``times``：``interval`` 支允许空列表（覆盖「没设时间点」这一形态），
    ``daily`` 支强制非空。其余字段两支共用同一组策略，于是「与当前模式无关的那一半字段」
    也会被填上取值（``daily`` 配置带着 ``interval_minutes``、``interval`` 配置带着
    ``times``），正好覆盖校验器「忽略但不清除」的策略要求往返保住的那部分数据。
    """
    common: dict[str, st.SearchStrategy[Any]] = {
        "enabled": st.booleans(),
        "interval_minutes": st.integers(
            min_value=1, max_value=MAX_GENERATED_INTERVAL_MINUTES
        ),
        "source": st.sampled_from(SOURCES),
        "misfire_grace_seconds": st.integers(
            min_value=0, max_value=MAX_GENERATED_MISFIRE_SECONDS
        ),
        "catch_up": st.booleans(),
    }
    interval = st.builds(
        ScheduleConfig,
        mode=st.just(MODES[0]),
        times=_times_tuples(min_size=0),
        **common,
    )
    daily = st.builds(
        ScheduleConfig,
        mode=st.just(MODES[1]),
        times=_times_tuples(min_size=1),
        **common,
    )
    return st.one_of(interval, daily)
