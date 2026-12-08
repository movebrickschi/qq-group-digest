"""定时总结的配置模型、纯函数层与调度器。

本模块承担 design.md 中 ScheduleConfig / ScheduleValidator / ScheduleFormatter /
ScheduleConfigLoader / Scheduler 五个组件，分两层。

**纯函数层**（任务 2.1、2.3、2.6、2.7、8.3）——不碰时钟、不碰终端、不碰调度库：

- ``ScheduleConfig``：不可变配置对象（跨线程共享，见 design.md「数据模型」）
- 模式与数据源的合法取值常量、两个默认值常量
- ``parse_hhmm`` / ``format_hhmm``：``HH:MM`` 字符串与 ``datetime.time`` 的双向转换
- ``validate_schedule``：逐字段校验并产出中文错误信息，对任意输入都不抛异常
- ``to_yaml_section`` / ``to_api_payload``：把配置摊成可直接 ``yaml.safe_dump`` /
  ``json.dumps`` 的纯数据 dict（YAML 键、JSON 键、表单字段名三者同形）
- ``default_schedule`` / ``load_schedule`` / ``load_schedule_from_app``：宽容加载
  ``config.yaml`` 的 ``schedule`` 段落（段落缺失或写坏都不影响进程启动）
- ``catch_up_due``：给定参照时刻，判断进程启动时是否「刚错过」一个计划时刻
  （需求 11.5、11.6；参照时刻由调用方传入，因此可直接做属性测试）

**调度层**（任务 7.1、8.1、8.5）——本模块唯一有副作用的部分：

- ``DigestScheduler``：按 ``ScheduleConfig`` 注册/重建摘要触发器、给出下次执行时间、
  在错过执行窗口时留一行日志。摘要本身经**注入的 ``fire`` 回调**发起，因此本类不认识
  ``jobs.py``（design.md 决策 D5）
- ``SchedulerError``：注册触发器失败；此时先前的触发计划保持不变（需求 8.4）
- ``JOB_PREFIX`` 与 job id 的确定性派生（``daily_job_id``），需求 3.7 的唯一性由命名保证

时间的口径（design.md A5）：一律用 naive 的 ``datetime.time``（无 tzinfo），
即「进程所在机器的本地时区」，与既有代码里 ``time.localtime`` / ``time.strftime``
的口径一致；精度到分钟，``second == microsecond == 0``。

依赖方向（design.md「架构 → 模块依赖」）：``schedule`` → ``config``，反向绝不成立。
``AppConfig`` 只在 ``TYPE_CHECKING`` 下 import（本层实际只读 ``cfg`` 的三个字段），
因此纯函数层的导入代价与 ``config.py`` 无关，也不可能形成环。

``apscheduler`` 与 ``ui`` **都不在模块顶层 import**，一律在真正用到它们的函数/方法内部
**延迟 import**：``apscheduler`` 只有 ``DigestScheduler`` 用得到（构造底层调度器、构造
触发器、注册错过事件监听、移除 job 时捕获 ``JobLookupError``）；``ui`` 在导入时就会改写
stdout/stderr 编码与 Windows 控制台代码页，因此加载失败的那行红字（见
``load_schedule_from_app``）与错过窗口的那行黄字都只在需要时才拉起它。

于是 ``import qq_digest.schedule`` 本身既不拉起调度库也不碰终端：纯函数层（含
``catch_up_due``）可以脱离调度库、终端与 HTTP 单独测试，``tests/conftest.py`` 与
``config.py`` 一侧的导入代价也不受影响。延迟 import 的代价只是每次调用多一次
``sys.modules`` 字典查找——底层调度器一个进程只构造一次，触发器只在重建计划时构造，
都不在热路径上。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import time as dt_time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - 仅供类型检查，运行期不 import config
    from .config import AppConfig

#: ``schedule.mode`` 的全部合法取值。
MODES = ("interval", "daily")

#: ``schedule.source`` 的全部合法取值。
SOURCES = ("onebot", "local")

#: ``interval`` 模式的默认周期（分钟）。缺少兜底来源时使用。
DEFAULT_INTERVAL_MINUTES = 60

#: 计划时刻迟到多少秒以内仍然执行（需求 11.1）。
DEFAULT_MISFIRE_GRACE_SECONDS = 300

# 严格两位的 HH:MM。
#
# 两处刻意的收紧，都是为了让「解析 → 格式化」严格往返（需求 2.6）：
#
# 1. 不用 ``datetime.strptime(s, "%H:%M")``：它会接受 ``"9:00"`` / ``"09:0"``，
#    而 ``format_hhmm`` 只会输出两位补零形式，往返即被破坏。
# 2. 加 ``re.ASCII``：``\d`` 默认匹配全部 Unicode 十进制数字（含全角 ``０``），
#    而 ``int("０９")`` 同样能解析成 9，于是 ``"0９:00"`` 这类混合形态会被接受
#    并在格式化时被改写。需求 2.1 要的是 ASCII 两位十进制数字。
_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$", re.ASCII)


@dataclass(frozen=True)
class ScheduleConfig:
    """``config.yaml`` 中 ``schedule`` 段落的内部表示。

    ``frozen=True`` 是有意为之：该对象在 HTTP 线程里被整体替换、在调度线程里被读取，
    冻结后「替换引用」是唯一的写操作，读侧不会看到半更新的状态（design.md「数据模型」）。
    ``times`` 用 ``tuple`` 而非 ``list``，配合 ``frozen`` 才真正不可变，且可哈希。

    ``times`` 的不变量（由 ``validate_schedule`` 在构造时保证，见任务 2.3）：
    已去重、按时刻升序、naive、精度到分钟。
    """

    enabled: bool = False
    mode: str = "interval"  # "interval" | "daily"
    interval_minutes: int = DEFAULT_INTERVAL_MINUTES
    times: tuple[dt_time, ...] = ()  # 已去重、升序、naive、分钟精度
    source: str = "onebot"  # "onebot" | "local"
    misfire_grace_seconds: int = DEFAULT_MISFIRE_GRACE_SECONDS
    catch_up: bool = False


def parse_hhmm(text: Any) -> dt_time | None:
    """``"09:00"`` → ``time(9, 0)``；不合法返回 ``None``。

    对**任意**输入都不抛异常：``None``、数字、``bytes``、``list`` 等非字符串一律返回
    ``None``（``bytes`` 若直接喂给 ``str`` 正则会抛 ``TypeError``，故先做类型判断）。

    严格两位，下列形态全部视为不合法：``"9:00"``、``"09:0"``、``" 09:00"``、
    ``"09:00 "``、``"09:00\\n"``、全角冒号 ``"09：00"``、``"24:00"``、``"23:60"``、
    ``"09:00:00"``。

    用 ``fullmatch`` 而不是 ``match``：正则里的 ``$`` 允许匹配在末尾换行之前，
    只有 ``fullmatch`` 才能连 ``"09:00\\n"`` 一起拒掉。
    """
    if not isinstance(text, str):
        return None
    m = _HHMM.fullmatch(text)
    if m is None:
        return None
    return dt_time(int(m.group(1)), int(m.group(2)))


def format_hhmm(value: dt_time) -> str:
    """``time(9, 0)`` → ``"09:00"``（两位补零，秒与微秒不输出）。"""
    return f"{value.hour:02d}:{value.minute:02d}"


# --------------------------------------------------------------------------- #
# ScheduleValidator（任务 2.3）
# --------------------------------------------------------------------------- #
#
# 错误信息逐字取自 design.md「组件与接口 → 2. ScheduleValidator → 字段错误信息表」。
# 字典的键即 HTTP 400 响应体 ``errors`` 的键，也是 Web 表单里 ``#err-{key}`` 的锚点，
# 因此键名必须与 YAML / JSON 的字段名完全一致。
#
# ``mode`` 与 ``source`` 的信息由 MODES / SOURCES 拼出而不是写死，这样「信息里含全部
# 合法取值」（需求 1.4、9.4）与常量本身永远不会漂移。

#: 段落本身不是键值映射（``None``、标量、列表、``bytes`` 等）。
#:
#: design.md 的字段错误信息表只覆盖字段级错误；段落级错误用段落名 ``schedule`` 做键。
#: 两条既有路径都不会走到这里——Web 侧的非 JSON 对象请求体先被 ``请求体必须是 JSON
#: 对象``（需求 5.5）拦掉，Loader 侧的「段落缺失」（``raw is None``）由 Loader 自己
#: 兜默认值（需求 10.1，任务 2.7）。剩下的情形是手写坏了的 YAML（例如 ``schedule: 60``），
#: 属于配置错误而不是「段落缺失」，故照样按错误返回，绝不抛异常。
ERR_SECTION_NOT_MAPPING = "定时设置必须是键值映射"

#: ``mode`` 不属于 :data:`MODES`（需求 1.4）。
ERR_MODE = f"模式必须是 {' 或 '.join(MODES)}"

#: ``interval_minutes`` 不是整数。
ERR_INTERVAL_TYPE = "间隔必须是整数分钟"

#: ``mode == "interval"`` 且 ``interval_minutes < 1``（需求 1.5）。
ERR_INTERVAL_MIN = "间隔必须 >= 1 分钟"

#: ``times`` 不是字符串列表（需求 2.7）。
ERR_TIMES_TYPE = "时间点必须是 HH:MM 字符串列表"

#: ``mode == "daily"`` 且 ``times`` 为空（需求 1.6）。
ERR_TIMES_EMPTY = "daily 模式至少需要一个时间点"

#: ``source`` 不属于 :data:`SOURCES`（需求 9.4）。
ERR_SOURCE = f"数据源必须是 {' 或 '.join(SOURCES)}"

#: ``source == "local"`` 且 ``qq_uin`` 为空字符串（需求 9.5）。
ERR_SOURCE_NEEDS_UIN = "本地扫库源需要先设置 qq_uin"

#: ``misfire_grace_seconds`` 不是整数。
ERR_MISFIRE_TYPE = "misfire_grace_seconds 必须是整数秒"

#: ``misfire_grace_seconds < 0``（需求 11.7）。
ERR_MISFIRE_MIN = "misfire_grace_seconds 必须 >= 0"

#: 多个非法时间点时，逐项信息之间的分隔符（每一项仍是表里那句原文）。
_TIMES_JOINER = "；"


def err_bool(key: str) -> str:
    """布尔字段收到非布尔值时的信息：``{字段名} 必须是 true 或 false``。"""
    return f"{key} 必须是 true 或 false"


def err_time(text: str) -> str:
    """单个非法时间点的信息，含该字符串**原文**（需求 2.2）。"""
    return f"时间点「{text}」不是合法的 HH:MM"


def _bool_field(raw: Mapping, key: str, default: bool, errors: dict[str, str]) -> bool:
    """取一个布尔字段：只接受真正的 ``bool``，不接受 ``"true"`` / ``1``。

    YAML 与 JSON 都已经把 ``true`` / ``false`` 解析成 ``bool``，再去容忍字符串与
    数字只会掩盖前端 bug（design.md 的显式取舍）。

    注意 ``isinstance(1, bool)`` 为假但 ``isinstance(True, int)`` 为真，所以布尔字段
    只需判 ``bool``、而整数字段必须额外排除 ``bool``（见 :func:`_int_field`）。

    非法时记下错误并返回 ``default``：此刻 ``errors`` 已非空，调用方最终返回的配置是
    ``None``，这个占位值只是为了让后续字段照常校验（不短路）。
    """
    value = raw.get(key, default)
    if isinstance(value, bool):
        return value
    errors[key] = err_bool(key)
    return default


def _int_field(
    raw: Mapping,
    key: str,
    default: int,
    errors: dict[str, str],
    message: str,
) -> int:
    """取一个整数字段：排除 ``bool``，也排除 ``float``（``60.0`` 不算「整数分钟」）。

    返回值在非法时是 ``default``，取值范围检查由调用方在 ``key not in errors`` 的前提下
    另做，因此不会用一条范围信息覆盖掉更贴切的类型信息。
    """
    value = raw.get(key, default)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    errors[key] = message
    return default


def _times_field(
    raw: Mapping,
    mode: str,
    mode_ok: bool,
    errors: dict[str, str],
) -> tuple[dt_time, ...]:
    """解析 ``times``：类型 → 逐项格式 → ``daily`` 模式的非空要求。

    - 类型（需求 2.7）：必须是列表（``tuple`` 一并接受，方便内部直接回喂已规范化的值）
      且每一项都是 ``str``；``"09:00"``、``None``、``{...}``、``[["09:00"]]`` 全部按
      「不是字符串列表」拒绝。
    - 格式（需求 2.2）：**不分模式**都校验，因为 ``ScheduleConfig.times`` 是
      ``tuple[time, ...]``，非法字符串根本没有内部表示可存；「``interval`` 模式不校验
      ``times`` 的取值范围」指的是不套用 ``daily`` 的非空要求。
      多项非法时把每一项的原文各自成句拼起来，保证每个原文都出现在信息里。
    - 非空（需求 1.6）：只在 ``mode == "daily"`` 时要求；``mode`` 本身非法时不套用任何
      一半的模式相关规则（用户先得把模式改对）。
    - 规范化（需求 2.4）：``tuple(sorted(set(...)))`` 去重升序。
    """
    value = raw.get("times", ())
    if not isinstance(value, (list, tuple)):
        errors["times"] = ERR_TIMES_TYPE
        return ()

    parsed: list[dt_time] = []
    bad: list[str] = []
    for item in value:
        if not isinstance(item, str):
            errors["times"] = ERR_TIMES_TYPE
            return ()
        moment = parse_hhmm(item)
        if moment is None:
            if item not in bad:  # 同一个错字重复出现时不重复报
                bad.append(item)
        else:
            parsed.append(moment)

    if bad:
        errors["times"] = _TIMES_JOINER.join(err_time(text) for text in bad)
        return ()
    if mode_ok and mode == "daily" and not parsed:
        errors["times"] = ERR_TIMES_EMPTY
        return ()
    return tuple(sorted(set(parsed)))


def validate_schedule(
    raw: Any,
    *,
    qq_uin: str,
    fallback_interval_minutes: int = DEFAULT_INTERVAL_MINUTES,
) -> tuple[ScheduleConfig | None, dict[str, str]]:
    """校验一个「像 schedule 段落」的对象。

    返回 ``(配置, {})`` 或 ``(None, {字段名: 中文错误信息})``——二元组而不是抛异常：
    需求 5.4 要 HTTP 400 给出**逐字段**信息，需求 10.1 又要启动时段落缺失/写坏都不报错，
    二元组让 Web 的 PUT 与启动加载复用同一个函数（design.md「组件与接口 → 2」）。

    对**任意**输入都不抛异常：``None``、标量、``bytes``、列表、含 ``None`` 的列表、
    嵌套字典都只会得到错误字典。非键值映射的整段输入按 :data:`ERR_SECTION_NOT_MAPPING`
    记在 ``schedule`` 键下；``raw is None``（``config.yaml`` 里没有 ``schedule`` 段落）
    同样走这条路径，「缺段落用默认值」是 Loader 的宽容策略而不是校验器的语义（任务 2.7）。

    校验顺序是类型 → 取值范围 → 跨字段（``source == "local"`` 且 ``qq_uin`` 为空），
    且**不短路**：所有错误一次收齐，UI 才能一次全显示出来。每个字段至多一条信息，
    同字段多条规则按「类型优先于取值范围」取舍。

    缺失字段补默认值；``interval_minutes`` 缺失时取 ``fallback_interval_minutes``
    （需求 10.1 用 ``onebot.digest_interval_minutes`` 兜底）。未知键一律忽略，
    与 ``load_config`` 对陌生键的口径一致，也让 PUT 的部分字段提交不受影响。

    两个模式相关的取舍（design.md 明确要求）：``mode == "interval"`` 时不套用
    ``daily`` 的时间点非空要求，``mode == "daily"`` 时不校验 ``interval_minutes``
    的下界；被忽略的那一半原样保留在返回的配置里，用户在 UI 里切回来时值还在。

    :param raw: ``config.yaml`` 的 ``schedule`` 段落或 ``PUT /api/schedule`` 的请求体。
    :param qq_uin: 当前账号，只用于 ``source == "local"`` 的跨字段校验（需求 9.5）。
        传字符串而不是 ``AppConfig``，让本函数保持纯函数、不依赖运行期配置对象。
    :param fallback_interval_minutes: ``interval_minutes`` 缺失时的兜底取值。
    """
    if not isinstance(raw, Mapping):
        return None, {"schedule": ERR_SECTION_NOT_MAPPING}

    errors: dict[str, str] = {}

    # --- 类型与取值范围 ---------------------------------------------------- #
    # 枚举字段：非字符串（None / 1 / 列表）与拼错的字符串都是「不属于合法集合」，
    # 共用一条信息；不合法时按默认值占位，并用 *_ok 标记压住模式相关的后续规则。
    mode_raw = raw.get("mode", MODES[0])
    mode_ok = mode_raw in MODES
    mode: str = mode_raw if mode_ok else MODES[0]
    if not mode_ok:
        errors["mode"] = ERR_MODE

    source_raw = raw.get("source", SOURCES[0])
    source_ok = source_raw in SOURCES
    source: str = source_raw if source_ok else SOURCES[0]
    if not source_ok:
        errors["source"] = ERR_SOURCE

    enabled = _bool_field(raw, "enabled", False, errors)
    catch_up = _bool_field(raw, "catch_up", False, errors)

    interval_minutes = _int_field(
        raw, "interval_minutes", fallback_interval_minutes, errors, ERR_INTERVAL_TYPE
    )
    if (
        "interval_minutes" not in errors
        and mode_ok
        and mode == "interval"
        and interval_minutes < 1
    ):
        errors["interval_minutes"] = ERR_INTERVAL_MIN

    misfire_grace_seconds = _int_field(
        raw,
        "misfire_grace_seconds",
        DEFAULT_MISFIRE_GRACE_SECONDS,
        errors,
        ERR_MISFIRE_TYPE,
    )
    # 与 interval 不同，这一条不分模式都生效（需求 11.7）。
    if "misfire_grace_seconds" not in errors and misfire_grace_seconds < 0:
        errors["misfire_grace_seconds"] = ERR_MISFIRE_MIN

    times = _times_field(raw, mode, mode_ok, errors)

    # --- 跨字段：本地扫库源需要 qq_uin（需求 9.5）------------------------- #
    # 只在 source 本身合法时才谈这条；非字符串 qq_uin（调用方失误）按空处理，
    # 因为它同样无法用来定位本地库目录。空格串按需求原文「空字符串」不算空。
    uin = qq_uin if isinstance(qq_uin, str) else ""
    if source_ok and source == "local" and uin == "":
        errors["source"] = ERR_SOURCE_NEEDS_UIN

    if errors:
        return None, errors

    return (
        ScheduleConfig(
            enabled=enabled,
            mode=mode,
            interval_minutes=interval_minutes,
            times=times,
            source=source,
            misfire_grace_seconds=misfire_grace_seconds,
            catch_up=catch_up,
        ),
        {},
    )


# --------------------------------------------------------------------------- #
# ScheduleFormatter（任务 2.6）
# --------------------------------------------------------------------------- #
#
# 与 ScheduleValidator 互为逆向：校验器把「外部纯数据」收敛成 ScheduleConfig，
# 格式化器把 ScheduleConfig 摊回「外部纯数据」。两者合起来构成 design.md
# 「数据模型 → 时间点的往返链路」要求的恒等回路：
#
#   YAML "09:00" --parse_hhmm--> time(9, 0) --format_hhmm--> "09:00"
#   --safe_dump--> YAML "09:00"
#
# 整份配置层面：``load_schedule(to_yaml_section(cfg))[0] == cfg``（需求 4.6，属性 4）。


def to_yaml_section(cfg: ScheduleConfig) -> dict[str, Any]:
    """``ScheduleConfig`` → 可直接交给 ``yaml.safe_dump`` 的纯数据 dict。

    输出**只含** ``bool`` / ``int`` / ``str`` / ``list[str]``：没有 ``datetime.time``、
    没有 ``Path``、没有 ``tuple``。三点理由：

    1. ``yaml.safe_dump`` 与 ``json.dumps`` 都只认标准标量与 ``list`` / ``dict``；
       ``datetime.time`` 会被 safe_dump 直接拒掉，``Path`` 同理。
    2. ``times`` 转成 ``list`` 而不是留 ``tuple``：safe_dump 虽把 tuple 也当序列写出，
       但读回来是 ``list``，「写盘前的段落」与「读回的段落」逐键比较就会不等
       （属性 4、5 正是这么比的）；``json.dumps`` 同样把 tuple 写成数组。
    3. 三个标量字段用 ``bool()`` / ``int()`` / ``str()`` 收一道：safe_dump 是按
       ``type(data)`` 精确派发的，子类（``IntEnum``、``str`` 子类等）会落到
       ``represent_undefined`` 报错；顺手也把 ``bool`` 归一成 ``int``，避免
       ``interval_minutes: true`` 这种写出去就读不回来的形态。正常路径上这些值来自
       :func:`validate_schedule`，类型早已收好，这一道只是把「输出类型」写成契约。

    键顺序固定为 ``enabled, mode, interval_minutes, times, source,
    misfire_grace_seconds, catch_up``（Python 3.7+ 的 dict 保序），配合
    ``yaml.safe_dump(..., sort_keys=False)`` 让写回后的段落顺序稳定、diff 干净，
    也与 ``config.example.yaml`` 里示例段落的顺序一致（任务 13.1）。

    ``times`` 的顺序**原样保留**，本函数不排序也不去重：去重升序是
    :func:`validate_schedule` 建立的不变量（需求 2.4），格式化器只做投影，
    不越权做规范化——否则「配置里的 times 没规范化」这类 bug 会被它悄悄盖掉。
    """
    return {
        "enabled": bool(cfg.enabled),
        "mode": str(cfg.mode),
        "interval_minutes": int(cfg.interval_minutes),
        "times": [format_hhmm(value) for value in cfg.times],
        "source": str(cfg.source),
        "misfire_grace_seconds": int(cfg.misfire_grace_seconds),
        "catch_up": bool(cfg.catch_up),
    }


def to_api_payload(cfg: ScheduleConfig) -> dict[str, Any]:
    """``ScheduleConfig`` → HTTP 响应用 dict（与 :func:`to_yaml_section` 同形）。

    刻意委托给同一个实现，而不是另写一份：Web 表单的字段名、``GET`` / ``PUT
    /api/schedule`` 的 JSON 键、``config.yaml`` 里 ``schedule`` 段落的 YAML 键
    因此三者完全一致，中间不需要任何映射表（design.md「组件与接口 → 3」）。
    ``PUT`` 提交的请求体可以原封不动喂给 :func:`validate_schedule`，
    ``GET`` 拿到的 ``config`` 也可以原样回填表单再提交。

    保留独立函数名（而不是 ``to_api_payload = to_yaml_section`` 别名）只为可读性：
    调用点一眼能看出走的是 HTTP 出口，将来若 API 需要附加只读字段也有落点，
    但**同形**这条约束不会因此松动——两者始终共用这一份输出。
    """
    return to_yaml_section(cfg)


# --------------------------------------------------------------------------- #
# ScheduleConfigLoader（任务 2.7）
# --------------------------------------------------------------------------- #
#
# 与 PUT /api/schedule 共用同一个 validate_schedule，**只有失败分支的处置不同**：
#
#   PUT：校验失败 → HTTP 400 + 逐字段错误，磁盘配置与既有触发器都不动（需求 5.4）
#   加载：校验失败 → 默认停止配置 + 同一份错误字典，进程照常启动（需求 10.1 的口径）
#
# 这样不存在「两套解析逻辑各自漂移」的可能（design.md「组件与接口 → 4」）。
#
# 为什么加载要宽容：一个手写错的 schedule 段落不该让 `python -m qq_digest paths`
# 或 Web 控制台起不来。错误不会被咽掉——它同时进启动日志（一行红字）和
# GET /api/schedule 的 config_errors，用户在终端与页面上都看得到。

#: 加载失败时把逐字段错误拼成一行日志用的分隔符。
_ERRORS_JOINER = "；"


def default_schedule(
    fallback_interval_minutes: int = DEFAULT_INTERVAL_MINUTES,
) -> ScheduleConfig:
    """段落缺失或写坏时使用的默认配置（需求 10.1）。

    取值：已停止、``interval`` 模式、``onebot`` 源、``times`` 为空、
    ``misfire_grace_seconds`` 取 :data:`DEFAULT_MISFIRE_GRACE_SECONDS`、不补跑，
    ``interval_minutes`` 取 ``fallback_interval_minutes``（调用方传
    ``onebot.digest_interval_minutes``）。

    ``fallback_interval_minutes`` **原样保留、不做下界收敛**：需求 10.1 要的是
    「间隔取 ``onebot.digest_interval_minutes`` 的取值」，属性 17 也照这个等式断言。
    该取值不会被直接拿去注册触发器——本函数产出的配置 ``enabled`` 恒为 ``False``，
    而把它改成启用的两条路径都会先过校验（PUT 走 :func:`validate_schedule`，
    ``onebot serve --with-digest`` 见任务 12.2）。

    每次调用都新建对象：``ScheduleConfig`` 是冻结的，本可共享一个模块级常量，
    但那样一来 ``fallback_interval_minutes`` 就没法参数化了。
    """
    return ScheduleConfig(
        enabled=False,
        mode=MODES[0],
        interval_minutes=fallback_interval_minutes,
        times=(),
        source=SOURCES[0],
        misfire_grace_seconds=DEFAULT_MISFIRE_GRACE_SECONDS,
        catch_up=False,
    )


def load_schedule(
    raw: Any,
    *,
    qq_uin: str,
    fallback_interval_minutes: int,
) -> tuple[ScheduleConfig, dict[str, str]]:
    """宽容加载 ``schedule`` 段落。

    三种结果，配置项**永不为 ``None``**（与 :func:`validate_schedule` 的区别所在，
    调用方不必写 ``if cfg is None``）：

    - ``raw is None``（无 ``schedule`` 段落）→ :func:`default_schedule` + ``{}``
    - 合法段落 → 按段落解析的配置（``times`` 已去重升序）+ ``{}``
    - 非法段落 → :func:`default_schedule` + 非空错误字典

    ``raw is None`` 覆盖两种写法：``config.yaml`` 里根本没有 ``schedule`` 键，以及
    只写了 ``schedule:`` 而下面是空的（``yaml.safe_load`` 给出 ``None``）。两者都按
    「段落缺失」处理，得到默认停止配置且**不报错**（需求 10.1）。
    ``schedule: {}`` 则走校验路径，结果与默认配置等值——空映射的每个字段都取默认值。

    失败分支返回的是与缺失分支**同一份**默认配置，因此 ``enabled`` 已经是 ``False``
    （design.md 要求的「``enabled`` 强制为 ``False``」由此成立）：段落写坏时不能让
    上一次残留的 ``enabled: true`` 把一份不确定的计划跑起来，保持停止是唯一安全的选择。

    本函数不打日志、不读盘、不碰全局状态——纯函数一枚。启动路径上的那行红字由
    :func:`load_schedule_from_app` 负责，见该函数说明。

    :param raw: ``AppConfig.schedule_raw``，即 ``config.yaml`` 中 ``schedule`` 段落的原始值。
    :param qq_uin: 当前账号，只用于 ``source == "local"`` 的跨字段校验（需求 9.5）。
    :param fallback_interval_minutes: ``interval_minutes`` 缺失时的兜底取值，
        调用方传 ``onebot.digest_interval_minutes``（需求 10.1）。
    """
    if raw is None:
        return default_schedule(fallback_interval_minutes), {}

    schedule, errors = validate_schedule(
        raw,
        qq_uin=qq_uin,
        fallback_interval_minutes=fallback_interval_minutes,
    )
    if schedule is None:
        return default_schedule(fallback_interval_minutes), errors
    return schedule, errors


def load_schedule_from_app(cfg: AppConfig) -> tuple[ScheduleConfig, dict[str, str]]:
    """从 ``AppConfig.schedule_raw`` 加载，填好 ``qq_uin`` 与兜底间隔。

    只读 ``cfg`` 的三个字段（``schedule_raw`` / ``qq_uin`` /
    ``onebot.digest_interval_minutes``），因此测试里传一个同形的轻量替身也能用。

    这是**唯一**会打日志的加载入口：段落有误时输出一行红字，把「定时总结此刻是停的」
    这件事在终端里讲清楚（同一份错误还会经 ``GET /api/schedule`` 的 ``config_errors``
    显示在页面上，两处口径一致）。

    ``console`` 用函数内延迟 import，且只在错误分支才执行，有两个好处：
    ``qq_digest.schedule`` 的纯函数层不会因为被 import 就触发 ``ui`` 的导入副作用
    （改写 stdout/stderr 编码、Windows 控制台代码页）；正常启动路径也完全不碰终端。
    """
    schedule, errors = load_schedule(
        cfg.schedule_raw,
        qq_uin=cfg.qq_uin,
        fallback_interval_minutes=cfg.onebot.digest_interval_minutes,
    )
    if errors:
        from rich.markup import escape

        from .ui import console

        # 错误信息里嵌着 config.yaml 的原文（例如 err_time 会把非法时间点原样带出）。
        # rich 会把 `[...]` 当标记解析，于是一个 `times: ["[09:00]"]` 这样的笔误就能让
        # console.print 抛异常——而这行日志所在的整条路径存在的意义正是「配置写坏也不
        # 影响进程启动」。故只有固定文案用标记，动态部分先 escape。
        detail = _ERRORS_JOINER.join(
            f"{key}：{escape(message)}" for key, message in errors.items()
        )
        console.print(
            f"[red]config.yaml 的 schedule 段落有误，定时总结保持停止：[/red]{detail}"
        )
    return schedule, errors


# --------------------------------------------------------------------------- #
# DigestScheduler（任务 7.1、8.1、8.3、8.5）
# --------------------------------------------------------------------------- #
#
# 到这里为止的一切都是纯函数。下面这一段是本模块唯一有副作用、也是唯一用到 apscheduler
# 的部分。三条贯穿整段的约定：
#
# 1. **apscheduler 延迟 import**（见模块 docstring 末段）：符号一律在用到它的方法内部
#    import。顶层 import 会让「import qq_digest.schedule」等于「import apscheduler」，
#    而纯函数层（连同 tests/conftest.py 对它的 import）明确要求可以脱离调度库存在。
#    代价只是每次调用多一次 sys.modules 字典查找：底层调度器一个进程只构造一次，
#    触发器只在重建计划时构造，都不在热路径上。
# 2. **摘要不在本模块发起**：本类只调注入的 ``fire`` 回调（装配时是
#    ``lambda source: runner.run_blocking(source=source)``）。因此 schedule.py 不认识
#    jobs.py，依赖方向保持单向（design.md「架构 → 模块依赖」）。停止定时也只是移除
#    触发器，绝不触碰 JobRunner 的任何状态——正在跑的那一轮照样跑完（需求 3.4）。
# 3. **一把 RLock 管住全部可变状态**（当前配置、已应用的规格列表、错误字典）。job 回调
#    与错过事件监听都**不**取这把锁：一轮摘要可能跑几分钟，不能因此挡住 PUT 的重建。

# 本节要用到的标准库补充导入。刻意放在这里而不是并进文件顶部：顶部那一段（连同它的
# 注释）是纯函数层的成果，本节是**追加**上来的调度层，保持前者原样比省掉三行 noqa 更
# 重要。E402 即「模块级 import 不在文件开头」，这里正是有意为之。
import threading  # noqa: E402
from collections.abc import Callable  # noqa: E402
from datetime import datetime, timedelta  # noqa: E402

#: 摘要触发器的 job id 前缀（design.md 决策 D7）。
#:
#: 前缀有两个用途：一是把「本类管的 job」与同一进程里别处注册的 job 区分开（老的
#: ``digest`` / ``onebot-digest`` 都不带这个前缀，也都在各自独立的调度器实例里）；
#: 二是重建计划时只需按前缀清理，不必记住上一轮到底注册了哪些 id。
JOB_PREFIX = "sched-digest:"

#: ``interval`` 模式唯一的 job id。
JOB_ID_INTERVAL = f"{JOB_PREFIX}interval"

#: ``daily`` 模式 job id 的前缀，后面接时间点的 ``HH:MM`` 规范形式。
JOB_ID_DAILY_PREFIX = f"{JOB_PREFIX}daily:"

#: 下次执行时间的展示格式（需求 6.1）。
#:
#: 与 ``jobs.py::TIME_FORMAT`` 逐字相同却各自定义一份：本模块不能 import jobs.py
#: （依赖方向），而为一个格式串反向让 jobs.py 依赖 schedule.py 更糟。两处都是
#: 本地时区、到秒（design.md A5），与既有 ``time.strftime`` 的口径一致。
DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S"

#: 未启用时「下次执行时间」的文案（需求 6.2）。文案在 Python 侧生成，JS 只做展示。
TEXT_NOT_ENABLED = "未启用"

#: 注册触发器失败的错误信息前缀（需求 8.4，也是 ``PUT /api/schedule`` 的 500 文案）。
ERR_REGISTER_PREFIX = "注册定时触发器失败："

#: 配置里的 ``mode`` 不属于 :data:`MODES` 时的原因（正常路径到不了，见 ``_build_specs``）。
ERR_UNKNOWN_MODE = "未知定时模式："

#: 错过执行窗口时那行日志的固定文案（需求 11.3）。
LOG_MISSED = "已跳过（错过执行窗口）"


class SchedulerError(RuntimeError):
    """注册/重建摘要触发器失败，且先前的触发计划保持不变（需求 8.4）。

    与 ``config.py::ConfigWriteError`` 是一对：那个说「文件没被改动」，这个说
    「运行期计划没被改动」。``PUT /api/schedule`` 捕获本异常后回 HTTP 500 并附
    ``config_saved: true``——配置已经落盘，重启即生效（design.md「Web API」）。
    """


def err_register(reason: Any) -> str:
    """注册失败的完整错误信息：``注册定时触发器失败：{原因}``。"""
    return f"{ERR_REGISTER_PREFIX}{reason}"


def daily_job_id(moment: dt_time) -> str:
    """``time(9, 0)`` → ``"sched-digest:daily:09:00"``。

    id 由时间点的 ``HH:MM`` **规范形式**派生（走 :func:`format_hhmm`），于是同一个计划
    时刻只可能得到同一个 id。配合 ``add_job(replace_existing=True)``，需求 3.7
    「重建后同一计划时刻只存在一个触发器」由**命名本身**保证，不依赖清理逻辑正确
    （design.md「触发器与 job id」）。
    """
    return f"{JOB_ID_DAILY_PREFIX}{format_hhmm(moment)}"


def format_datetime(value: datetime | None) -> str | None:
    """``datetime`` → ``"YYYY-MM-DD HH:MM:SS"``（需求 6.1）；``None`` 原样返回。

    不关心 ``value`` 是否带时区：APScheduler 给出的 ``next_run_time`` 带本地时区，
    ``strftime`` 只取字段值，输出的就是用户在本机看到的钟点（design.md A5）。
    """
    return None if value is None else value.strftime(DATETIME_FORMAT)


def _last_occurrence(moment: dt_time, now: datetime) -> datetime | None:
    """``moment`` 在 ``now`` 之前（含相等）最近一次的出现；无法表示时返回 ``None``。

    今天的 ``moment`` 若已到（``<= now``）就取今天，否则取昨天——这就是「上一个计划
    时刻」，跨午夜的情形由此自然覆盖。

    两处细节：

    - ``tzinfo`` 跟随 ``now``（``datetime.combine`` 的第三个参数）：本功能的时间点一律
      naive（A5），``now`` 正常也是 ``datetime.now()`` 的 naive 值；万一调用方传了带
      时区的 ``now``，这样至少不会在比较时抛「naive 与 aware 不可比」。
    - ``date.min`` 减一天会抛 ``OverflowError``（属性 14 的生成器 ``st.datetimes()``
      能生成到公元 1 年）。此时「昨天」不存在，按「没有可用的上一个计划时刻」返回
      ``None``，绝不让一个判定函数因为边界日期把进程启动搞崩。
    """
    today = datetime.combine(now.date(), moment, now.tzinfo)
    if today <= now:
        return today
    try:
        return datetime.combine(now.date() - timedelta(days=1), moment, now.tzinfo)
    except OverflowError:
        return None


def catch_up_due(cfg: ScheduleConfig, now: datetime) -> bool:
    """``cfg.catch_up`` 为真且「刚错过一个计划时刻」时返回 ``True``（需求 11.5、11.6）。

    抽成纯函数是刻意的：判定逻辑不碰调度库、不碰时钟（参照时刻由调用方传入），
    因此可以直接用任意 ``now`` 做属性测试（属性 14，任务 8.4）。

    三条分支：

    - ``catch_up`` 为假 → 恒 ``False``，进程启动后老老实实等下一个计划时刻（需求 11.6）。
    - ``daily`` → 取每个时间点在 ``now`` 之前最近一次的出现（见 :func:`_last_occurrence`），
      其中**最晚**的那个与 ``now`` 的间隔 ``<= misfire_grace_seconds`` 才算「刚错过」。
      取最晚者而不是任意一个：多时间点里离 ``now`` 最近的那个才是「刚才那一次」，早些
      的时间点必然错过得更久。``times`` 为空（``daily`` 配置本不该出现，见需求 1.6）时
      没有任何计划时刻，返回 ``False``。
    - ``interval`` → ``True``。间隔模式没有绝对锚点：进程刚启动，没有「上一次计划时刻」
      的历史可查（APScheduler 的 ``IntervalTrigger`` 也是从构造那一刻起算）。design.md
      因此约定 ``catch_up=True`` 即「启动后立刻跑一轮」，等价于现有 ``--run-immediately``
      / ``--digest-now`` 的语义（该约定在 design.md「待评审的设计取舍汇总」第 6 条）。

    这里用的是 ``cfg.misfire_grace_seconds`` **原值**，不套 design.md 决策 D8 的
    「0 抬到 1 秒」——那条只针对交给 APScheduler 的 ``misfire_grace_time`` 参数
    （库要求正整数）。本函数自己算差值，``0`` 就该严格解释为「必须正好踩在计划时刻上」。

    :param cfg: 定时配置。只读 ``catch_up`` / ``mode`` / ``times`` /
        ``misfire_grace_seconds``，**不看 ``enabled``**：「是否启用」由调用方判断，
        :meth:`DigestScheduler.start` 里两者是 ``and`` 的关系。
    :param now: 参照时刻，按 A5 应是本地时区的 naive ``datetime``（通常是
        ``datetime.now()``）。
    """
    if not cfg.catch_up:
        return False

    if cfg.mode == MODES[1]:  # daily
        moments = [
            occurrence
            for occurrence in (_last_occurrence(value, now) for value in cfg.times)
            if occurrence is not None
        ]
        if not moments:
            return False
        delay = (now - max(moments)).total_seconds()
        return delay <= cfg.misfire_grace_seconds

    return True


@dataclass(frozen=True)
class _JobSpec:
    """一个摘要触发器的完整规格：``add_job`` 需要的东西全在这里。

    把 ``misfire_grace_time`` 也放进规格（而不是回滚时再去读当前配置）是为了让回滚
    真正复原**当时**注册的参数：``apply`` 失败时 ``self._cfg`` 还是旧配置，但如果将来
    有别的路径改了顺序，规格自带参数就不会出错。

    ``trigger`` 用 ``Any``：它是 apscheduler 的 ``IntervalTrigger`` / ``CronTrigger``
    实例，而本模块顶层不 import apscheduler。触发器对象本身是无状态的（
    ``get_next_fire_time`` 是纯计算），因此回滚时**复用同一个实例**是安全的，而且比
    重新构造更好——``IntervalTrigger`` 的 ``start_date`` 是在构造那一刻定下的，重新
    构造会把周期起点平移到现在。
    """

    job_id: str
    trigger: Any
    source: str
    misfire_grace_time: int


class DigestScheduler:
    """按 :class:`ScheduleConfig` 注册摘要触发器的进程内调度器。

    职责边界（design.md「组件与接口 → 7」）：

    - **只管触发计划**：什么时候该跑、下次什么时候跑、错过了要留一行日志。
    - **不管怎么跑**：一轮摘要经注入的 ``fire`` 回调发起，闸门、状态机、失败日志与
      LastRunRecord 全在 ``jobs.py::JobRunner``。
    - **不管配置从哪来**：``apply()`` 只收已经通过 :func:`validate_schedule` 的对象。

    启停不是两个接口，而是 :meth:`apply` 的两种输入：``enabled`` 为假时期望的触发器
    集合是空集，于是「停止」= 移除全部摘要触发器，底层 ``BackgroundScheduler`` 保持
    运行（一个空闲调度线程的代价可以忽略，换来的是再次启用是毫秒级、不必重建线程池）。
    幂等（需求 3.5、3.6）因此是自然结果：同一份配置派生出同一份期望集合。
    """

    def __init__(
        self,
        cfg: ScheduleConfig,
        *,
        fire: Callable[[str], None],
        errors: Mapping[str, str] | None = None,
    ) -> None:
        """
        :param cfg: 当前定时配置（来自 :func:`load_schedule_from_app` 或一次成功的 PUT）。
        :param fire: 发起一轮摘要的回调，入参是数据源字符串。装配时传
            ``lambda source: runner.run_blocking(source=source)``（design.md 决策 D5：
            定时触发在调度库的执行线程里同步跑完，``coalesce`` /
            ``misfire_grace_time`` / ``max_instances`` 才对着真实耗时生效）。
            注入而不是直接 import ``jobs.py``，依赖方向才保持单向。
        :param errors: 加载磁盘 ``schedule`` 段落时的逐字段错误（:func:`load_schedule`
            的第二个返回值）。原样带着走，经 :meth:`snapshot` 的 ``config_errors``
            显示在页面上（需求 10.1 的口径：段落写坏也照常启动，但错误要看得见）。
        """
        self._cfg = cfg
        self._fire = fire
        self._errors: dict[str, str] = dict(errors or {})

        # 一把 RLock 管住 _cfg / _applied / _errors。用 RLock 而非 Lock：snapshot() 会
        # 在持锁时调用同样要取锁的 running / next_run_at()，可重入省掉一层「_locked」
        # 私有方法的重复。
        self._lock = threading.RLock()

        # 上一次成功应用的规格列表，回滚的唯一依据（design.md：不从调度库反查，
        # 因为反查本身可能就是失败原因）。
        self._applied: tuple[_JobSpec, ...] = ()

        # 延迟 import（见本节开头第 1 条）。BackgroundScheduler 用默认的
        # ThreadPoolExecutor 与内存 jobstore：配置的持久化由 config.yaml 承担，
        # 不需要调度库的 jobstore；时区也不传，用库默认的本地时区（A5）。
        from apscheduler.events import EVENT_JOB_MISSED
        from apscheduler.schedulers.background import BackgroundScheduler

        self._scheduler: Any = BackgroundScheduler()
        # 错过判定交给库自己的事件，不自己算延迟，免得与库的口径漂移（需求 11.3）。
        self._scheduler.add_listener(self._on_job_missed, EVENT_JOB_MISSED)

    # -- 只读视图 ----------------------------------------------------------- #

    @property
    def config(self) -> ScheduleConfig:
        """当前生效的定时配置。

        ``ScheduleConfig`` 是冻结的，所以这里直接给出引用而不是拷贝：调用方拿不到
        任何改写它的手段。``web.py`` 的手动触发用它取数据源
        （``runner.trigger_async(source=scheduler.config.source, ...)``，需求 9.7）。
        """
        with self._lock:
            return self._cfg

    @property
    def running(self) -> bool:
        """是否已注册摘要触发器（即需求里的「已启用」）。

        取自**实际注册状态**而不是 ``self._cfg.enabled``：两者正常一致，但万一注册
        失败并回滚过，这里给出的是真话。``enabled`` 为真而 ``daily`` 的 ``times`` 为空
        （校验器不会放过，只能是手搓的配置对象）时同样为假——没有触发器就是没启用。
        """
        with self._lock:
            return bool(self._digest_jobs())

    def jobs(self) -> tuple[Any, ...]:
        """当前已注册的摘要 job，按 id 升序。

        只读视图，给状态展示与测试断言用（属性 7、8、12 要比较 id 集合与
        ``coalesce`` / ``max_instances`` / ``misfire_grace_time`` / ``args``）。
        返回的是 APScheduler 的 ``Job`` 对象——本模块不该为了包一层而复制它的字段，
        那只会多一处需要跟着库升级的映射。
        """
        with self._lock:
            return tuple(sorted(self._digest_jobs(), key=lambda job: str(job.id)))

    def next_run_at(self) -> datetime | None:
        """所有摘要 job 中最早的 ``next_run_time``；未启用返回 ``None``（需求 6.7）。

        ``daily`` 多时间点时天然就是「最早到达的那个计划时刻」（需求 6.7），
        因为每个时间点各有一个 job，各自的 ``next_run_time`` 已经算好了。

        用 ``getattr(job, "next_run_time", None)`` 而不是直接取属性：调度器尚未
        ``start()`` 时 ``add_job`` 只把 job 挂进 pending 列表，``next_run_time`` 这个
        slot 根本没被赋值，直接访问会抛 ``AttributeError``；被暂停的 job 该属性为
        ``None``。两种情形都按「没有下次执行时间」处理。
        """
        with self._lock:
            moments = [
                moment
                for moment in (
                    getattr(job, "next_run_time", None) for job in self._digest_jobs()
                )
                if moment is not None
            ]
        return min(moments) if moments else None

    def snapshot(self) -> dict[str, Any]:
        """定时状态快照：``config`` / ``running`` / ``next_run_at`` /
        ``next_run_text`` / ``config_errors``。

        ``web.py::_schedule_payload`` 把本字典与 ``JobRunner.snapshot()`` 合并成
        ``GET /api/schedule`` 的响应体，因此这里的每个值都必须可 ``json.dumps``：
        ``next_run_at`` 给的是**格式化后的字符串**（或 ``None``），而不是
        :meth:`next_run_at` 返回的 ``datetime``。

        ``next_run_text`` 是给人看的那一份：有下次执行时间就是同一个字符串，没有就是
        ``未启用``（需求 6.2）。文案在 Python 侧生成，好处是能被单元测试直接断言，
        也不让中文业务语义散落进 JS（design.md「错误处理 → 错误信息的语言与位置」）。
        """
        with self._lock:
            moment = format_datetime(self.next_run_at())
            return {
                "config": to_api_payload(self._cfg),
                "running": self.running,
                "next_run_at": moment,
                "next_run_text": moment if moment is not None else TEXT_NOT_ENABLED,
                "config_errors": dict(self._errors),
            }

    # -- 启停 --------------------------------------------------------------- #

    def start(self) -> None:
        """启动底层调度器并按当前配置注册触发器，必要时补跑一轮（需求 11.5）。

        重复调用是安全的：底层调度器已在跑就不再 ``start``，触发器按当前配置重建一次
        （幂等，需求 3.5）。``enabled`` 为假时什么触发器都不注册，但调度器照样起来，
        之后一个 :meth:`apply` 就能启用。

        补跑走 daemon 线程而不是在这里同步跑：本方法在装配路径上被调用（``web`` 子命令、
        ``onebot serve --with-digest``），一轮摘要要几十秒到几分钟，绝不能让 Web 服务或
        OneBot 接入等它（任务 8.3 的「不阻塞启动的路径」）。线程内仍走同一个 ``fire``，
        因此仍受 JobRunner 的单飞闸门保护——真有另一轮在跑，这次会被记成一次跳过。

        装配时**无条件**调用本方法（``enabled`` 为假也调）：底层调度器常驻，之后
        :meth:`apply` 就能在不重启进程的前提下启停（需求 3.1、3.2），也才算得出
        ``PUT`` 响应里的下次执行时间（需求 6.6，见 :meth:`apply` 的前置条件）。

        :raises SchedulerError: 注册触发器失败。走到这里的配置来自
            :func:`load_schedule_from_app`（要么已通过校验，要么是那份停用的默认配置），
            因此只可能是调度库本身出了问题；装配方要自行决定是让进程起不来还是记一行
            日志继续。
        """
        with self._lock:
            if not self._scheduler.running:
                # 先启动再注册：这样 add_job 立刻算出 next_run_time，而不是挂成 pending
                # （挂成 pending 时 GET /api/schedule 会显示「未启用」）。
                self._scheduler.start()
            self._apply_locked(self._cfg)
            due = self._cfg.enabled and catch_up_due(self._cfg, datetime.now())
            source = self._cfg.source

        if due:
            self._fire_async(source)

    def apply(self, cfg: ScheduleConfig) -> None:
        """按新配置重建触发器（需求 3.1、3.2、3.7）。

        成功后清空 ``config_errors``：能走到这里的 ``cfg`` 必然刚通过
        :func:`validate_schedule`（``PUT /api/schedule`` 的唯一路径），磁盘上那份段落
        也已经被写成它，于是加载时记下的那些错误已经过时，页面上不该继续挂着警告。
        :meth:`start` 里的内部应用**不**走这一步（它用的就是加载出来的那份配置，错误
        必须留着给 ``GET /api/schedule`` 报出去）。

        **前置条件**：装配路径应当**无条件**调用过 :meth:`start`（``enabled`` 为假时它
        什么触发器都不注册，只是把底层调度器起起来，见 design.md「启停语义」）。否则本
        方法注册出来的 job 只会挂成 pending、算不出 ``next_run_time``，``PUT
        /api/schedule`` 的响应就缺了「按新配置算出的下次执行时间」（需求 6.6）。

        :raises SchedulerError: 构造触发器或注册 job 失败。此时先前的触发计划保持不变
            （需求 8.4），调用方（``web.py``）回 HTTP 500 并附 ``config_saved: true``。
        """
        with self._lock:
            self._apply_locked(cfg)
            self._errors.clear()

    def shutdown(self, wait: bool = True) -> None:
        """关停底层调度器。重复调用安全；未启动过也安全。

        **不**触碰 JobRunner：正在跑的那一轮摘要在自己的线程里跑完（需求 3.4）。
        ``wait=False`` 是进程退出路径上的用法（``serve_web`` / ``onebot serve`` 的
        ``finally``），不等执行线程收尾。

        这是终局操作：APScheduler 3.x 的执行器关停后不能再启动，因此 shutdown 之后
        不要再指望 :meth:`start`。进程内的启停用 ``apply(enabled=False)``，那条路径才是
        为「不重启进程」设计的（需求 3.2）。
        """
        with self._lock:
            self._applied = ()
            if self._scheduler.running:
                self._scheduler.shutdown(wait=wait)

    # -- 重建触发器 --------------------------------------------------------- #

    def _apply_locked(self, cfg: ScheduleConfig) -> None:
        """:meth:`apply` 的实体，调用方必须已持 ``_lock``。

        顺序照 design.md 的流程图，「先构建、后替换」：

        1. 按新配置生成期望规格，**所有 Trigger 对象在动任何已注册 job 之前构造完**
           （``IntervalTrigger`` / ``CronTrigger`` 的参数校验发生在构造期），失败时
           一个 job 都还没被动过。
        2. 记下当前摘要 job 的 ``next_run_time``，供回滚复原。
        3. 移除全部 ``sched-digest:`` 前缀的 job，再逐个
           ``add_job(replace_existing=True)``。

        第 3 步整段包在一个 ``try`` 里：无论是移除中途出错还是某个 ``add_job`` 失败，
        都按 ``self._applied`` 回滚并抛 :class:`SchedulerError`（需求 8.4）。design.md
        的流程图只画了 ``add_job`` 那一支，这里把移除也收进同一张网——失败的语义一样
        （运行期计划要保持不变），没有理由让其中一支漏出一个裸异常。

        第 1 步之后有一条**幂等快路**：配置与当前生效的那份相等、且期望的 job id 集合与
        实际注册的完全一致时直接返回，一个 job 都不动。需求 3.5 要的是「已启用时再收到
        启用请求就**保持既有触发器不变**」，而 ``remove`` + ``add`` 会给
        ``IntervalTrigger`` 换一个新的周期起点（它的 ``start_date`` 在构造时就定下了），
        计划时刻会被往后推——那就不叫「不变」了。停用态（两边都是空集）同样走这条快路。

        快路上不更新 ``self._applied``，因为它此刻已经是对的：``_cfg`` 与 ``_applied``
        只在本方法末尾一起更新，而 ``__init__`` 给的初值是「``cfg`` + 空规格」——那种
        情形下只要期望非空，id 集合就不可能相等，快路不会命中。
        """
        desired = self._build_specs(cfg)
        # 当前注册状态只读一次：既用来判幂等，也用来记回滚要复原的计划时刻。
        previous = {
            str(job.id): getattr(job, "next_run_time", None)
            for job in self._digest_jobs()
        }
        if cfg == self._cfg and {spec.job_id for spec in desired} == set(previous):
            return

        try:
            self._remove_digest_jobs()
            for spec in desired:
                self._add_job(spec)
        except Exception as exc:  # noqa: BLE001 - 需求 8.4：失败要回滚并给中文原因
            self._rollback(previous)
            raise SchedulerError(err_register(exc)) from exc

        self._applied = desired
        self._cfg = cfg

    def _build_specs(self, cfg: ScheduleConfig) -> tuple[_JobSpec, ...]:
        """把配置翻译成期望的触发器规格（design.md「触发器与 job id」）。

        - ``enabled`` 为假 → 空元组。这就是「停止」：期望集合为空，:meth:`_apply_locked`
          会把全部摘要触发器移掉，底层调度器不受影响（需求 3.2）。
        - ``interval`` → 一个 ``IntervalTrigger(minutes=cfg.interval_minutes)``。
        - ``daily`` → 每个时间点一个 ``CronTrigger(hour=..., minute=...)``，
          共用同一个数据源与同一份参数（需求 1.7）。

        不传 ``timezone``：用库默认的本地时区（A5，不引入时区配置项）。

        :raises SchedulerError: 触发器构造失败，或 ``mode`` 不属于 :data:`MODES`。
            后者正常路径到不了（配置都过了校验器），但真到了也得给一句能看懂的话。
        """
        if not cfg.enabled:
            return ()

        # 决策 D8：APScheduler 3.x 要求 misfire_grace_time 为正整数或 None，0 会被拒；
        # 需求 11.7 只禁负数，所以 0 保留为合法输入，在这层适配时抬到 1 秒。
        grace = max(1, cfg.misfire_grace_seconds)

        try:
            if cfg.mode == MODES[1]:  # daily
                from apscheduler.triggers.cron import CronTrigger

                return tuple(
                    _JobSpec(
                        job_id=daily_job_id(value),
                        trigger=CronTrigger(hour=value.hour, minute=value.minute),
                        source=cfg.source,
                        misfire_grace_time=grace,
                    )
                    for value in cfg.times
                )

            if cfg.mode == MODES[0]:  # interval
                from apscheduler.triggers.interval import IntervalTrigger

                return (
                    _JobSpec(
                        job_id=JOB_ID_INTERVAL,
                        trigger=IntervalTrigger(minutes=cfg.interval_minutes),
                        source=cfg.source,
                        misfire_grace_time=grace,
                    ),
                )
        except Exception as exc:  # noqa: BLE001 - 需求 8.4：构造失败也要给中文原因
            raise SchedulerError(err_register(exc)) from exc

        raise SchedulerError(err_register(f"{ERR_UNKNOWN_MODE}{cfg.mode}"))

    def _add_job(
        self, spec: _JobSpec, *, next_run_time: datetime | None = None
    ) -> None:
        """按规格注册一个摘要 job（APScheduler 参数映射见 design.md 同名小节）。

        - ``coalesce=True``：积压的多个计划时刻合并成一次 DigestRun（需求 11.4）。
        - ``max_instances=1``：与 JobRunner 的闸门双重保险；同步执行（D5）下才有意义。
        - ``misfire_grace_time``：见 :meth:`_build_specs` 里的 D8 说明。
        - ``replace_existing=True``：同 id 覆盖而不是报错（需求 3.7）。
        - ``args=(source,)``：数据源绑在 job 上，一眼可查（属性 7 就是这么断言的）。

        ``next_run_time`` 只在回滚时传：复原被移除的那个 job 原本的计划时刻。**为
        ``None`` 时不传**——在 APScheduler 里 ``next_run_time=None`` 意思是「这个 job 被
        暂停了」，而不是「你来算」。
        """
        kwargs: dict[str, Any] = {}
        if next_run_time is not None:
            kwargs["next_run_time"] = next_run_time
        self._scheduler.add_job(
            self._invoke,
            trigger=spec.trigger,
            args=(spec.source,),
            id=spec.job_id,
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=spec.misfire_grace_time,
            **kwargs,
        )

    def _rollback(self, previous: Mapping[str, datetime | None]) -> None:
        """把触发器恢复成 ``self._applied`` 描述的样子（需求 8.4）。

        先清掉这次已经加进去的那几个，再按上一次成功的规格逐个加回来，并把移除前记下的
        ``next_run_time`` 一并复原——``CronTrigger`` 重算出来的本来就是同一个时刻，
        ``IntervalTrigger`` 复用同一个实例也会给出同一个时刻，显式传回去只是把「计划
        时刻不变」这条断言（属性 8）钉死，不受重建期间跨过某个整点的影响。

        本方法**吞掉自己遇到的异常**：能走到回滚说明底层调度器已经出过一次错（线程池
        关闭之类），回滚再失败也没有更好的招；而调用方即将抛出的 :class:`SchedulerError`
        带的是**原始**原因，那才是用户需要看到的那条。``self._applied`` 刻意不清空：
        它记的是「上一次成功应用的意图」，下一次 :meth:`apply` 或重启后仍按它恢复。
        """
        try:
            self._remove_digest_jobs()
            for spec in self._applied:
                try:
                    self._add_job(spec, next_run_time=previous.get(spec.job_id))
                except Exception:  # noqa: BLE001, S112 - 逐个尽力恢复，见上文
                    continue
        except Exception:  # noqa: BLE001 - 同上：回滚失败不能盖掉原始失败原因
            pass

    # -- 底层 job 的增删查 --------------------------------------------------- #

    def _digest_jobs(self) -> list[Any]:
        """当前已注册的摘要 job（只认 ``sched-digest:`` 前缀）。

        ``get_jobs()`` 在调度器未启动时返回 pending 列表、在关停后返回空列表，
        因此本方法在任何状态下都能安全调用。
        """
        return [
            job
            for job in self._scheduler.get_jobs()
            if str(job.id).startswith(JOB_PREFIX)
        ]

    def _remove_digest_jobs(self) -> None:
        """移除全部摘要 job。按前缀清理，因此不依赖「上一轮注册了哪些 id」的记账。"""
        from apscheduler.jobstores.base import JobLookupError

        for job in self._digest_jobs():
            try:
                self._scheduler.remove_job(str(job.id))
            except JobLookupError:
                # 已经不在了（并发的另一次重建先动了手）：目标状态本就是「没有它」。
                continue

    # -- 发起一轮摘要 ------------------------------------------------------- #

    def _invoke(self, source: str) -> None:
        """job 回调：把一轮摘要交给注入的 ``fire``（需求 7.1）。

        刻意不加 ``try/except``。装配时 ``fire`` 是 ``JobRunner.run_blocking``，它已经
        全捕获并写好状态、打好日志（需求 8.1、8.3），再包一层只会把「回调本身坏了」
        这种真问题也咽掉；而万一真有异常冒出来，APScheduler 会捕获它并派发
        ``EVENT_JOB_ERROR``，触发计划照旧（需求 8.2）。
        """
        self._fire(source)

    def _fire_async(self, source: str) -> None:
        """在 daemon 线程里发起一轮摘要，用于启动补跑（需求 11.5）。

        ``daemon=True`` 与 ``JobRunner.trigger_async`` 一致：Ctrl+C 之后不会因为一轮
        摘要没跑完而卡住进程退出。
        """
        threading.Thread(
            target=self._invoke,
            args=(source,),
            name="sched-digest-catch-up",
            daemon=True,
        ).start()

    # -- 错过执行窗口 ------------------------------------------------------- #

    def _on_job_missed(self, event: Any) -> None:
        """``EVENT_JOB_MISSED`` 的监听器：留一行「已跳过（错过执行窗口）」（需求 11.3）。

        判定完全交给 APScheduler：它在执行线程里比较 ``now - 计划时刻`` 与
        ``misfire_grace_time``，超了就不执行、只派发这个事件。自己再算一遍延迟只会与
        库的口径漂移（design.md 明确要求用事件机制）。

        两处防御：字段用 ``getattr`` 取（3.x 派发的是 ``JobExecutionEvent``，带
        ``job_id`` 与 ``scheduled_run_time``；手工构造的事件对象可能缺字段），动态部分
        先 ``escape``（rich 会把 ``[...]`` 当标记解析，一个带方括号的 job id 就能让这行
        日志抛异常——而它所在的路径存在的意义正是「错过了也只是记一行」）。
        """
        from rich.markup import escape

        from .ui import console

        job_id = getattr(event, "job_id", None)
        scheduled = getattr(event, "scheduled_run_time", None)
        console.print(
            f"[yellow]{LOG_MISSED}[/yellow] {escape(str(job_id))}"
            f" 计划时刻 {escape(str(scheduled))}"
        )
