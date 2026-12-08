"""config.yaml 写回：属性 4、5、6 + 需求 4.3/4.4/4.7 示例（任务 4.2~4.5）。

**属性 4**（任务 4.2）：任意合法 ``ScheduleConfig`` 经
``to_yaml_section`` → ``write_schedule_section`` 落盘，再经 ``load_config`` →
``load_schedule_from_app`` 读回，得到的对象必须与写入的那一个相等。

链路刻意走完整的四步、真的落到 ``tmp_path`` 上的文件，而不是在内存里比
``load_schedule(to_yaml_section(cfg))``：需求 4.6 说的是「读回由 ConfigWriter 写出的
``config.yaml``」，中间那一趟 YAML 文本正是往返里最容易出问题的一段。一个具体例子是
``"21:30"`` 这样的时间点——按 YAML 1.1 的六十进制整数规则，无引号的 ``21:30`` 会被读成
整数 ``1290``，只有 ``safe_dump`` 主动加引号才能原样读回。这类问题只有真写文件、真重读
文件才暴露得出来。

**属性 5**（任务 4.3）：写回只改动 ``schedule`` 段落。与属性 4 的分工是「另一半文件」
——属性 4 只看写进去的那一段，属性 5 只看没被写的其它每一个键（含需求 10.8 点名的
``scan_interval_minutes`` 与 ``onebot.digest_interval_minutes``）。

**属性 6**（任务 4.4）：写盘失败时原文件保持不变。在四个接触外部世界的步骤上各注入一次
故障，断言异常被收敛成带中文原因的 ``ConfigWriteError``、目标文件字节不变、临时文件
不残留。

末尾的示例部分（任务 4.5）用普通 pytest 函数覆盖三条「行为不随输入变化」的验收标准：
临时文件的位置与落地方式（需求 4.3）、备份文件名与内容（需求 4.4）、目标文件不存在时
新建（需求 4.7）。按 design.md「测试策略 → 单元测试 / 集成测试 / 人工验收的分工」，
这些断言与输入无关，跑 200 次迭代只是把同一句话重复 200 遍。
"""

from __future__ import annotations

import os
import shutil
from datetime import time as dt_time
from pathlib import Path
from typing import Any, Callable

import pytest
import yaml
from hypothesis import given, settings
from hypothesis import strategies as st

# conftest 先 import：它负责把项目根放进 sys.path（见 conftest 顶部注释），
# 之后 `qq_digest` 才一定可导入。
from conftest import schedule_configs, yaml_dicts
from qq_digest import config as config_module
from qq_digest.config import ConfigWriteError, load_config, write_schedule_section
from qq_digest.schedule import ScheduleConfig, load_schedule_from_app, to_yaml_section

#: 写盘前先落在 ``tmp_path`` 上的基础配置，即「用户已有的 config.yaml」。
#:
#: ``qq_uin`` 必须非空：``schedule_configs()`` 会生成 ``source == "local"``，而需求 9.5
#: 规定本地扫库源要求 ``qq_uin`` 已设置。段落里不含 ``qq_uin``，生成器管不到这一条，
#: 空值会让一半样例在读回时被判非法，往返也就无从谈起。
#:
#: ``onebot.digest_interval_minutes`` 只是让兜底间隔有个确定取值（需求 10.1）。
#: ``to_yaml_section`` 总会写出 ``interval_minutes``，所以兜底实际不参与本属性的往返。
_BASE_CONFIG: dict[str, Any] = {
    "qq_uin": "123456789",
    "scan_interval_minutes": 1440,
    "onebot": {"digest_interval_minutes": 60},
}


# Feature: scheduled-digest, Property 4: ScheduleConfig 写入 config.yaml 后读回等价
@settings(max_examples=200, deadline=None)
@given(cfg=schedule_configs())
def test_schedule_config_round_trips_through_config_yaml(
    tmp_path: Path,
    write_config: Callable[..., Path],
    cfg: ScheduleConfig,
) -> None:
    """写盘再读回，必须拿回同一份配置。

    每个样例先把 ``_BASE_CONFIG`` 重写一遍：``tmp_path`` 是函数级夹具，在同一个
    ``@given`` 的多个样例之间**不会**重置（conftest 已统一放行该健康检查），上一个样例
    写进去的 ``schedule`` 段落会留在文件里。重写让每个样例都从同一个起点出发，反例也就
    能独立复现。

    四条断言层层收紧，各自钉住往返链路上的一环：

    1. 段落原样落盘（需求 4.1）——``schedule_raw`` 是 ``config.yaml`` 里那段的原始值，
       与 ``to_yaml_section`` 的输出逐键相等说明 YAML 文本这一趟没改写任何取值。
    2. 读回不产生错误——写出去的段落必须仍然是合法段落。这一条同时挡住「写盘把
       ``times`` 写成了校验器不认的形态、读回退回默认配置」这种假通过：默认配置也是一个
       完整的 ``ScheduleConfig``，只看第 3 条的话它可能恰好与某些样例相等。
    3. 配置对象相等（需求 4.6）——``ScheduleConfig`` 是 dataclass，``==`` 即逐字段比较，
       七个字段（含 ``times`` 这个 ``tuple[time, ...]``）一个都不放过。
    4. 再格式化一次得到同一份段落——说明第 3 条的相等不是靠某个字段被默默丢弃换来的。

    **Validates: Requirements 4.1, 4.6**
    """
    path = write_config(tmp_path, _BASE_CONFIG)
    section = to_yaml_section(cfg)

    write_schedule_section(section, path=path)

    app = load_config(path)
    assert app.schedule_raw == section, "schedule 段落没有原样落盘"

    loaded, errors = load_schedule_from_app(app)
    assert errors == {}, f"写出的段落被判为非法：{section!r} -> {errors!r}"
    assert loaded == cfg, f"读回的配置与写入的不等：{loaded!r} != {cfg!r}"
    assert to_yaml_section(loaded) == section


# --------------------------------------------------------------------------- #
# 属性 5：写回只改动 schedule 段落（任务 4.3）
# --------------------------------------------------------------------------- #


# Feature: scheduled-digest, Property 5: 写回只改动 schedule 段落
@settings(max_examples=200, deadline=None)
@given(other=yaml_dicts(), cfg=schedule_configs())
def test_write_touches_only_the_schedule_section(
    tmp_path: Path,
    write_config: Callable[..., Path],
    other: dict[str, Any],
    cfg: ScheduleConfig,
) -> None:
    """写入 ``schedule`` 段落之后，其它每一个键的取值都与写入前相同。

    每个样例开头把 ``other`` 重写一遍：``tmp_path`` 是函数级夹具，在同一个 ``@given``
    的多个样例之间**不会**重置（conftest 已统一放行该健康检查），上一个样例写进去的内容
    会留在文件里。重写让每个样例都从自己的 ``other`` 出发，反例能独立复现。

    ``yaml_dicts()`` 生成的字典恒含非空数字串 ``qq_uin``，所以
    ``schedule_configs()`` 里 ``source == "local"`` 的那一半样例也满足需求 9.5 的跨字段
    规则——本属性并不读回配置，但让文件整体保持「合法配置」的形态，反例更容易解读。

    断言分四层，从粗到细：

    1. 键集合只多出 ``schedule`` 一个——既不能丢键（需求 4.2），也不能凭空多出别的键。
    2. 逐键比较取值。嵌套的 ``onebot`` / ``ollama`` / ``web`` / ``decrypt`` 子映射由
       ``dict.__eq__`` 递归比较，所以这一层已经覆盖到全部叶子取值；数字型字符串
       ``qq_uin``、中文字符串 ``group_whitelist`` 与 ``_extras`` 里的中文键值都在其中。
    3. 需求 10.8 点名的两个键单独再断言一次，把需求原文钉在测试里。
    4. 段落本身确实被写进去了——否则「其它键没变」这条断言对一个什么都不做的实现同样成立。

    **Validates: Requirements 4.2, 10.8**
    """
    path = write_config(tmp_path, other)

    # 先确认基线是干净的：`other` 经一次 YAML 往返后仍逐键相等。这一步不考察被测代码，
    # 只为把「生成器造出了 YAML 表示不稳定的值」与「writer 动了别的键」两类失败分开。
    baseline = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert baseline == other, "生成的字典没能原样通过 YAML 往返，问题出在生成器上"
    assert "schedule" not in other, "yaml_dicts() 不该生成 schedule 键"

    section = to_yaml_section(cfg)
    write_schedule_section(section, path=path)

    after = yaml.safe_load(path.read_text(encoding="utf-8"))

    assert set(after) == set(other) | {"schedule"}

    for key in other:
        assert after[key] == other[key], (
            f"写回 schedule 段落时改动了 {key}：{other[key]!r} -> {after[key]!r}"
        )

    # 需求 10.8：这两个既有配置项的取值必须原样保留。
    assert after["scan_interval_minutes"] == other["scan_interval_minutes"]
    assert (
        after["onebot"]["digest_interval_minutes"]
        == other["onebot"]["digest_interval_minutes"]
    )

    # 数字型字符串仍须是 str：`qq_uin: "123456789"` 若被写成无引号的 123456789，读回就是
    # int。load_config 的 str() 会把它再变回同样的数字串、不报错，但 config.yaml 从此是
    # 错的（第 2 层的逐键比较已经能抓到这一点，这里把意图写明）。
    assert isinstance(after["qq_uin"], str)

    assert after["schedule"] == section, "段落本身没被写进去"


# --------------------------------------------------------------------------- #
# 属性 6：写盘失败时原文件保持不变（任务 4.4）
# --------------------------------------------------------------------------- #
#
# 四个注入点对应 design.md「组件与接口 → 5」时序图里四个接触外部世界的步骤：序列化、
# 写临时文件、备份、原子替换。四个点都要覆盖而不是挑一个代表，因为它们失败时目标文件
# 所处的状态各不相同——`dump` 失败时连临时文件都还没有，`replace` 失败时临时文件与
# `.bak` 都已就位——「原文件不变 + 不残留 .tmp」这条不变量在四种状态下各有一条清理路径。

#: 注入的故障原因。刻意用中文：``ConfigWriteError`` 的信息由
#: ``f"写回 config.yaml 失败：{exc}"`` 拼出，断言它出现在信息里即验证了「含原因」。
_BOOM = "注入的写盘故障"

#: 与时序图的四个步骤一一对应，也是本属性的输入空间。
FAILURE_POINTS = ("dump", "write_tmp", "backup", "replace")


class _ModuleProxy:
    """按名字代理到真模块，只把指定的几个名字换成替身。

    用它替换 ``qq_digest.config`` 命名空间里的 ``yaml`` / ``shutil`` / ``os``，而不是
    直接改这三个模块自身的属性：``config.py`` 里的调用写法是 ``yaml.safe_dump(...)``
    这类「模块属性访问」，patch 模块对象上的函数会在注入窗口内影响到进程里所有代码
    （``write_config`` 也用 ``yaml.safe_dump``）。代理只改一个名字的绑定，作用域正好是
    被测模块。

    未被覆盖的名字一律透传，因此 ``_write_tmp`` 里的 ``os.fsync`` 在注入 ``os.replace``
    时照常工作。
    """

    def __init__(self, module: Any, **overrides: Any) -> None:
        self._module = module
        self._overrides = overrides

    def __getattr__(self, item: str) -> Any:
        try:
            return self._overrides[item]
        except KeyError:
            return getattr(self._module, item)


def _explode(*args: Any, **kwargs: Any) -> Any:
    """任何签名都能顶替的失败替身。

    抛 ``RuntimeError`` 而不是 ``ConfigWriteError``：后者会走 writer 里「已带好中文原因」
    的分支、不再套前缀，那条分支属于「顶层不是映射」的既有路径，与本属性要考察的
    「任意底层异常都被收敛」不是一回事。
    """
    raise RuntimeError(_BOOM)


def _explode_after_partial_write(tmp_path: Path, text: str) -> None:
    """``_write_tmp`` 的替身：先落下半截内容再抛，模拟「写到一半失败」。

    刻意留下残片而不是直接抛：这样「目录内无残留 ``.tmp``」那条断言才真的在考察 writer
    的清理逻辑，而不是在考察「一个从未被创建的文件不存在」。
    """
    tmp_path.write_text(text[: len(text) // 2], encoding="utf-8")
    raise RuntimeError(_BOOM)


def _inject_failure(mp: pytest.MonkeyPatch, point: str) -> None:
    """在 ``qq_digest.config`` 的命名空间里把指定步骤换成抛异常的替身。"""
    if point == "dump":
        mp.setattr(config_module, "yaml", _ModuleProxy(yaml, safe_dump=_explode))
    elif point == "write_tmp":
        mp.setattr(config_module, "_write_tmp", _explode_after_partial_write)
    elif point == "backup":
        mp.setattr(config_module, "shutil", _ModuleProxy(shutil, copy2=_explode))
    elif point == "replace":
        mp.setattr(config_module, "os", _ModuleProxy(os, replace=_explode))
    else:  # pragma: no cover - 生成器只产出 FAILURE_POINTS 里的取值
        raise AssertionError(f"未知注入点：{point!r}")


def _tmp_leftovers(directory: Path) -> list[str]:
    """目录内残留的临时文件名（按名排序，便于反例可读）。"""
    return sorted(p.name for p in directory.iterdir() if p.name.endswith(".tmp"))


# Feature: scheduled-digest, Property 6: 写盘失败时原文件保持不变
@settings(max_examples=200, deadline=None)
@given(point=st.sampled_from(FAILURE_POINTS), cfg=schedule_configs())
def test_failed_write_leaves_the_original_file_untouched(
    tmp_path: Path,
    write_config: Callable[..., Path],
    point: str,
    cfg: ScheduleConfig,
) -> None:
    """任一步骤失败时：抛带中文原因的 ``ConfigWriteError``，原文件一个字节都不变。

    每个样例开头重写基础配置：``tmp_path`` 在同一个 ``@given`` 的多个样例之间不重置，
    重写让每个样例都从同一个已知起点出发（也保证 ``qq_uin`` 非空，见 ``_BASE_CONFIG``
    的说明）。「不变」的基线在这一步之后立刻用 ``read_bytes()`` 取一次，失败之后再取一次
    比较——比对字节而不是解析结果，才能连「内容等价但被重新格式化」也一并挡住。

    注入用 ``pytest.MonkeyPatch.context()`` 而不是 ``monkeypatch`` 夹具：夹具是函数级的，
    在同一个 ``@given`` 的多个样例之间**不会**回滚，上一个样例注入的故障会漏到下一个
    样例里（于是 ``backup`` 样例可能在 ``dump`` 步就失败，测的就不是它声称的注入点了）。
    ``context()`` 的作用域正好是一个样例。

    三条断言各自对应需求 4.5 的一半与设计承诺：

    1. 异常类型是 ``ConfigWriteError``，信息以固定中文前缀开头且带上底层原因原文——
       调用方（``PUT /api/schedule`` 的 500 分支）直接把它转成响应体。
    2. 目标文件字节不变。
    3. 目录内不残留 ``.tmp``；写到一半的残片也必须被清掉。

    **Validates: Requirements 4.5**
    """
    path = write_config(tmp_path, _BASE_CONFIG)
    before = path.read_bytes()
    section = to_yaml_section(cfg)

    with pytest.MonkeyPatch.context() as mp:
        _inject_failure(mp, point)
        with pytest.raises(ConfigWriteError) as excinfo:
            write_schedule_section(section, path=path)

    message = str(excinfo.value)
    assert message.startswith("写回 config.yaml 失败："), f"缺中文前缀：{message!r}"
    assert _BOOM in message, f"信息里没带上失败原因：{message!r}"

    assert path.read_bytes() == before, f"{point} 失败后原文件被改动了"
    assert _tmp_leftovers(tmp_path) == [], f"{point} 失败后残留了临时文件"


# --------------------------------------------------------------------------- #
# 示例断言：原子替换、备份与新建文件（任务 4.5）
# --------------------------------------------------------------------------- #
#
# 这三条验收标准的行为不随输入变化：临时文件的位置与落地方式、备份文件名、新建文件的
# 键集合，都是与写入内容无关的常量性质。按 design.md「测试策略 → 单元测试 / 集成测试 /
# 人工验收的分工」归为示例测试：普通 pytest 函数、单个场景、不套 hypothesis。

#: 示例断言里写入的那一份配置。
#:
#: ``times`` 含 ``21:30`` 不是随手挑的：按 YAML 1.1 的六十进制整数规则，无引号的
#: ``21:30`` 会被读成整数 ``1290``，只有 ``safe_dump`` 主动加引号才能原样读回。
#: ``source`` 取 ``onebot``：需求 4.7 那条用例写出的新文件里根本没有 ``qq_uin``，
#: 取 ``local`` 会让写出的段落按需求 9.5 不再合法。
_SAMPLE = ScheduleConfig(
    enabled=True,
    mode="daily",
    interval_minutes=90,
    times=(dt_time(9, 0), dt_time(21, 30)),
    source="onebot",
    misfire_grace_seconds=300,
    catch_up=True,
)


def test_write_lands_through_a_same_dir_tmp_file_via_os_replace(
    tmp_path: Path,
    write_config: Callable[..., Path],
) -> None:
    """新内容先落在同目录临时文件里，最终由一次 ``os.replace`` 原子替换到位。

    ``os.replace`` 换成一个**记录后转交真实实现**的替身（而不是断言最终结果就完事）：
    「写临时文件再原子替换」是过程性要求，一个直接 ``path.write_text(...)`` 的实现也能
    让最终内容正确，只有拦住替换那一刻才能证明中间真的有过一个完整的临时文件。

    替身里在替换**之前**把临时文件内容读出来，于是四件事一次钉住：临时文件与目标文件
    同目录（``os.replace`` 跨卷不是原子操作）、名字不是目标文件本身、替换发生时内容已经
    完整、替换恰好发生一次。

    **Validates: Requirements 4.3**
    """
    path = write_config(tmp_path, _BASE_CONFIG)
    section = to_yaml_section(_SAMPLE)

    real_replace = os.replace
    calls: list[tuple[Path, Path, str]] = []

    def recording_replace(src: Any, dst: Any, **kwargs: Any) -> Any:
        src_path, dst_path = Path(src), Path(dst)
        calls.append((src_path, dst_path, src_path.read_text(encoding="utf-8")))
        return real_replace(src, dst, **kwargs)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(config_module, "os", _ModuleProxy(os, replace=recording_replace))
        write_schedule_section(section, path=path)

    assert len(calls) == 1, f"目标文件必须恰好由一次 os.replace 落地：{calls!r}"
    src_path, dst_path, staged = calls[0]

    assert dst_path == path
    assert src_path != path, "不能直接原地改写目标文件"
    assert src_path.parent == path.parent, "临时文件必须与目标文件同目录"
    assert src_path.name.endswith(".tmp")
    # 替换发生前，临时文件里已经是完整的新内容
    assert yaml.safe_load(staged)["schedule"] == section

    # 替换之后：临时文件消失，新内容在目标文件里
    assert not src_path.exists()
    assert _tmp_leftovers(tmp_path) == []
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["schedule"] == section


def test_backup_is_named_config_yaml_bak_and_holds_the_original_bytes(
    tmp_path: Path,
    write_config: Callable[..., Path],
) -> None:
    """备份文件名恰为 ``config.yaml.bak``，内容与写入前的原文件逐字节相同。

    文件名单独断言，是因为最容易写错的那一版恰好也「能跑」：
    ``path.with_suffix(".bak")`` 替换的是最后一个后缀，得到 ``config.bak``——备份照样
    产生、写入照样成功，只有名字与需求 4.4 不符，而 ``.gitignore`` 里加的那一行
    （任务 13.2）也就挡不住它。

    内容比对用字节而不是解析结果：备份的用途是「误操作后原样恢复」，等价的 YAML 不够，
    要的是同一份文本。

    **Validates: Requirements 4.4**
    """
    path = write_config(tmp_path, _BASE_CONFIG)
    assert path.name == "config.yaml"
    original = path.read_bytes()
    section = to_yaml_section(_SAMPLE)

    backup = write_schedule_section(section, path=path)

    assert backup.name == "config.yaml.bak", "不能是 config.bak（with_suffix 的坑）"
    assert backup == tmp_path / "config.yaml.bak", "备份必须落在目标文件同目录"
    assert backup.read_bytes() == original

    # 目标文件确实被改写了，否则「备份等于原文件」这条断言毫无信息量
    assert path.read_bytes() != original
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["schedule"] == section


def test_missing_target_file_is_created_with_only_the_schedule_key(
    tmp_path: Path,
) -> None:
    """目标文件不存在时创建成功，新文件只含 ``schedule`` 一个顶层键。

    顺带钉住这条路径上的两处设计承诺：跳过备份（没有原文件可备份，不该凭空产生一个
    ``config.yaml.bak``），以及返回值退化为目标文件路径（有备份时返回 ``.bak``）。

    ``list(raw) == ["schedule"]`` 比 ``set(raw) == {"schedule"}`` 更严一点，顺带说明
    新文件里除这一段之外什么都没有——writer 不会顺手补上一堆默认配置项。

    **Validates: Requirements 4.7**
    """
    path = tmp_path / "config.yaml"
    assert not path.exists()
    section = to_yaml_section(_SAMPLE)

    returned = write_schedule_section(section, path=path)

    assert returned == path, "无备份时应返回目标文件路径"
    assert path.is_file()
    assert not (tmp_path / "config.yaml.bak").exists(), "原文件不存在时不该产生备份"
    assert _tmp_leftovers(tmp_path) == []

    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert list(raw) == ["schedule"]
    assert raw["schedule"] == section
    # 新文件是可加载的：load_config 能原样读出这一段（读回等价由属性 4 覆盖）
    assert load_config(path).schedule_raw == section
