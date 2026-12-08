"""时间点解析与格式化：属性 1（任务 2.2）、属性 2（任务 2.4）。

属性 2 走 ``validate_schedule``（任务 2.3）：``ScheduleConfig.times`` 的「去重升序」
不变量是由校验器在构造配置时建立的，没有独立的规范化函数可测，因此这里从校验器的
输出上观察该不变量。
"""

from __future__ import annotations

from datetime import time as dt_time

from hypothesis import given, settings
from hypothesis import strategies as st

# conftest 先 import：它负责把项目根放进 sys.path（见 conftest 顶部注释），
# 之后 `qq_digest` 才一定可导入。
from conftest import hhmm_strings
from qq_digest.schedule import format_hhmm, parse_hhmm, validate_schedule


# Feature: scheduled-digest, Property 1: 时间点解析与格式化双向往返一致
@settings(max_examples=200, deadline=None)
@given(
    text=hhmm_strings(),
    hour=st.integers(min_value=0, max_value=23),
    minute=st.integers(min_value=0, max_value=59),
)
def test_hhmm_round_trip(text: str, hour: int, minute: int) -> None:
    """两个方向的往返都必须是恒等映射。

    - 字符串侧：任意合法 ``HH:MM``（由 ``hhmm_strings()`` 生成，必然是严格两位）
      先解析再格式化，得到与输入**逐字相同**的字符串。这条同时钉住了「解析器不得
      接受 ``"9:00"`` 这类非两位形式」——一旦放宽，格式化会把它改写成 ``"09:00"``，
      往返立刻失败。
    - 时刻侧：任意分钟精度的 naive ``datetime.time`` 先格式化再解析，得到相等的时刻。

    **Validates: Requirements 2.1, 2.5, 2.6**
    """
    # 方向一：s -> time -> s
    parsed = parse_hhmm(text)
    assert parsed is not None, f"合法时间点被拒：{text!r}"
    assert format_hhmm(parsed) == text

    # 方向二：t -> s -> t
    value = dt_time(hour, minute)
    assert parse_hhmm(format_hhmm(value)) == value


# Feature: scheduled-digest, Property 2: 时间点集合被规范化为去重升序序列
@settings(max_examples=200, deadline=None)
@given(raw=st.lists(hhmm_strings(), min_size=1, max_size=12))
def test_times_normalized_sorted_unique(raw: list[str]) -> None:
    """任意合法时间点列表（可含重复、任意顺序）校验通过后必须被规范化。

    三条断言分别对应「集合不变」「有序」「无重复」：

    - ``set(cfg.times)`` 与输入逐项解析所得集合相等——去重排序既不丢时刻也不凭空添时刻。
    - ``cfg.times`` 严格单调递增（相邻元素 ``<``），即已按时刻升序且不含相邻重复。
    - 长度等于去重后的元素个数。``hhmm_strings()`` 只产出严格两位的规范形式，
      不同字符串必然解析成不同时刻，所以「解析结果去重后的个数」与
      「输入字符串去重后的个数」一致，两者一并钉住。

    ``mode="daily"`` 是这条属性唯一相关的模式（``interval`` 模式下 ``times`` 同样会被
    规范化，但空列表也合法，覆盖不到「非空列表」的规范化）。``source`` 取默认的
    ``onebot``，故 ``qq_uin`` 不参与校验，传什么都不影响结论。

    **Validates: Requirements 2.4**
    """
    cfg, errors = validate_schedule({"mode": "daily", "times": raw}, qq_uin="123456789")

    assert errors == {}, f"合法时间点列表被拒：{raw!r} -> {errors!r}"
    assert cfg is not None

    expected = {parse_hhmm(text) for text in raw}
    assert set(cfg.times) == expected
    assert all(
        earlier < later for earlier, later in zip(cfg.times, cfg.times[1:])
    ), f"时间点未严格升序：{cfg.times!r}"
    assert len(cfg.times) == len(expected) == len(set(raw))
