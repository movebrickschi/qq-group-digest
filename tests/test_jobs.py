"""JobRunner：属性 9、10、11 + 需求 3.4 与 8.3 的示例。

对应任务：属性 10（5.2）、属性 11（5.3）、需求 8.3 示例（5.4）、属性 9（7.4）、
需求 3.4 示例（7.6）。后两条的断言各有一半落在调度侧（「摘要 job 的 id 集合与
``next_run_time`` 不变」），必须等 ``DigestScheduler`` 就位后才能一次写完，因此它们晚一
步补上，连同自己那几个辅助函数单独排在本文件末尾一节里。

四条共同的约定：

- 一律 ``JobRunner(cfg, pipelines=...)``，**不用** ``get_runner()``：进程级单例会把上一
  个用例的任务状态与 LastRunRecord 带进下一个用例。
- 配置用 ``AppConfig()`` 直接构造。假流水线不读 ``cfg``，所以不必落一份 ``config.yaml``，
  真实 QQ 库、Ollama 与项目内 ``data/`` 全程不被碰到。
- 异步轮次（``trigger_async``）用 ``wait_idle()`` 等收尾，不用裸 ``sleep``：``_begin`` 在
  起线程**之前**就清掉了空闲事件，所以「返回 ok 之后立刻 wait」不会错过那一轮。
- 装配了 ``DigestScheduler`` 或用了阻塞流水线的用例，必须在 ``finally`` 里
  ``shutdown(wait=False)`` 并放开阻塞事件：200 次迭代会攒出 200 个调度线程与 200 个卡在
  流水线里的线程。
"""

from __future__ import annotations

import re
import string
import threading
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

# conftest 先 import：它负责把项目根放进 sys.path（见 conftest 顶部注释），
# 之后 `qq_digest` 才一定可导入。
from conftest import DEFAULT_FAKE_REPORT, fail, fake_pipelines
from qq_digest.config import AppConfig
from qq_digest.jobs import (
    ERR_BUSY,
    MSG_RUNNING,
    SKIPPED_REASON,
    TRIGGER_MANUAL,
    TRIGGER_SCHEDULED,
    JobRunner,
    LastRunRecord,
    error_message,
    trigger_label,
)
from qq_digest.schedule import MODES, SOURCES, DigestScheduler, ScheduleConfig

#: TriggerSource 的全部取值。jobs.py 只给出两个常量，这里组成元组供取样。
TRIGGERS = (TRIGGER_MANUAL, TRIGGER_SCHEDULED)

#: 等一轮异步摘要收尾的上限。假流水线是纯内存操作、微秒级返回，这个值只在「线程没起来
#: 或闸门写坏了」时才会被用到——那种情况下我们要的是一条失败断言，不是永久挂住。
WAIT_TIMEOUT = 30.0

#: ``LastRunRecord.finished_at`` 的格式（jobs.py 的 ``TIME_FORMAT``，本地时区、到秒）。
_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")


def _other_source(source: str) -> str:
    """``SOURCES`` 里除 ``source`` 之外的那一个数据源。"""
    return next(other for other in SOURCES if other != source)


def _run_round(runner: JobRunner, *, source: str, trigger: str) -> LastRunRecord:
    """跑完一轮并返回本轮记录，两个入口都等到轮次真正收尾。

    ``manual`` 走 ``trigger_async``（起线程、立刻返回 202 的那条路），因此要先等
    ``wait_idle`` 再读 ``last_run``；``scheduled`` 走 ``run_blocking``，返回值就是本轮记录。
    两条路都断言「这一轮确实被受理了」——闸门被占时前者返回 ``ok=False``、后者返回
    ``None``，那属于属性 9 的场景，在这里出现即为测试前提被破坏。
    """
    if trigger == TRIGGER_MANUAL:
        assert runner.trigger_async(source=source, trigger=trigger) == {"ok": True}
        assert runner.wait_idle(WAIT_TIMEOUT), "手动轮次未在超时内收尾"
        record = runner.last_run
    else:
        record = runner.run_blocking(source=source, trigger=trigger)
    assert record is not None, "本轮被闸门拒了，测试前提不成立"
    return record


# Feature: scheduled-digest, Property 10: 数据源分派与触发来源无关
@settings(max_examples=200, deadline=None)
@given(source=st.sampled_from(SOURCES), trigger=st.sampled_from(TRIGGERS))
def test_source_dispatch_independent_of_trigger(source: str, trigger: str) -> None:
    """分派只看 ``source``，与谁发起这一轮无关。

    四个组合（2 个数据源 × 2 个触发来源）都必须满足：``source`` 映射的那一个流水线被调用
    恰好一次，另一个一次都没被调用。这条把需求 9.2 / 9.3 的「哪个源用哪条流水线」与需求
    9.7 的「手动触发也跟随 ``schedule.source``」钉在同一处——两个入口共用一张分派表，所以
    换触发来源不可能换掉流水线。

    ``trigger`` 不参与选择，但必须被原样记下（需求 7.5），故一并断言记录与快照里的
    ``trigger`` / ``source`` 等于发起时的取值。

    **Validates: Requirements 9.2, 9.3, 9.7**
    """
    pipelines = fake_pipelines()
    runner = JobRunner(AppConfig(), pipelines=pipelines)

    record = _run_round(runner, source=source, trigger=trigger)

    assert pipelines.calls_for(source) == 1
    assert pipelines.calls_for(_other_source(source)) == 0
    assert pipelines.call_count == 1
    assert pipelines.sources() == [source]

    job = runner.snapshot()["job"]
    assert (record.source, record.trigger) == (source, trigger)
    assert (job["source"], job["trigger"]) == (source, trigger)
    assert record.ok is True


#: 报告路径里允许出现的字符。固定前缀 + 安全字符：既保证非空（空串会让假流水线返回
#: ``Path("")``，也就是 ``.``，产生一个与「没有报告」难以区分的取值），也保证在 Windows
#: 上是合法路径。
_REPORT_STEM_CHARS = string.ascii_lowercase + string.digits + "_"

#: 异常消息里允许出现的字符。含中文、全角冒号、方括号与反斜杠：失败路径要经 rich 的
#: 标记转义（``jobs.py`` 用 ``escape()``），这些字符正是那条路径的输入边界。
_ERROR_CHARS = (
    string.ascii_letters + string.digits + r" :：，。-_/\[]" + "超时失败连接模型报告目录"
)

#: 定向覆盖的异常消息形态：像 rich 标记的整段、未闭合的收尾标记、Windows 路径、
#: 结尾反斜杠。自由文本命中这些形态的概率太低，直接取样保证每次运行都覆盖到。
TRICKY_ERRORS = (
    "模型超时",
    "[red]炸了[/red]",
    "[/red]",
    "打不开 C:\\temp\\nt_msg.db",
    "报告目录 [data/reports] 不可写",
    "结尾反斜杠\\",
)


def _report_paths() -> st.SearchStrategy[str]:
    """假流水线返回的报告路径。"""
    return st.builds(
        lambda stem: f"data/reports/digest_{stem}.md",
        st.text(alphabet=_REPORT_STEM_CHARS, min_size=1, max_size=8),
    )


def _error_messages() -> st.SearchStrategy[str]:
    """假流水线抛出的异常消息，非空。"""
    return st.one_of(
        st.sampled_from(TRICKY_ERRORS),
        st.text(alphabet=_ERROR_CHARS, min_size=1, max_size=20),
    )


def _rounds() -> st.SearchStrategy[tuple[str, str, bool, str]]:
    """一轮的发起取值与结果：``(source, trigger, ok, payload)``。

    ``ok`` 为真时 ``payload`` 是报告路径，为假时是异常消息。把两者压在同一个元组里而不是
    分成两个列表，是为了让「第 k 轮的结果」与「第 k 轮的断言」不可能错位。
    """
    outcome = st.one_of(
        st.tuples(st.just(True), _report_paths()),
        st.tuples(st.just(False), _error_messages()),
    )
    return st.builds(
        lambda source, trigger, out: (source, trigger, out[0], out[1]),
        st.sampled_from(SOURCES),
        st.sampled_from(TRIGGERS),
        outcome,
    )


# Feature: scheduled-digest, Property 11: 轮次记录自洽且始终反映最后一轮
@settings(max_examples=200, deadline=None)
@given(rounds=st.lists(_rounds(), min_size=1, max_size=8))
def test_last_run_record_reflects_each_round(
    rounds: list[tuple[str, str, bool, str]],
) -> None:
    """连续跑若干轮，每轮结束后的记录都只反映刚结束的那一轮。

    结果序列由假流水线按调用序号依次消费（成功返回报告路径、失败抛 ``RuntimeError``），
    轮次严格串行——每轮都等到收尾才发起下一轮，所以「第 k 次调用」与「第 k 轮」一一对应，
    ``call_count == index`` 这条断言同时排除了「某轮被闸门拒掉」导致后续断言对着别人的
    结果成立的可能。

    每轮核对四组事实：

    - **自洽**：``ok`` 为真 → ``report`` 非空且等于本轮返回值、``error`` 为空、任务状态
      ``done``；``ok`` 为假 → ``error`` 含异常消息原文、``report`` 为空、任务状态 ``error``
      （需求 8.1）。
    - **归属**：``trigger`` / ``source`` 等于本轮发起时的取值（需求 6.3、7.5）。
    - **覆盖**：记录整体替换，所以成功轮的 ``error`` 恒为 ``None``——上一轮若失败，其错误
      信息不会残留到这一轮（需求 8.5）。
    - **一致**：``snapshot()`` 里的 ``last_run`` 与 ``job`` 子对象和记录本身说的是同一件事。

    成功轮的 ``report`` 在这条属性里恒非空，因为生成器只产出非空报告路径；流水线返回
    ``None``（没有任何群达到摘要门槛）时 ``ok`` 仍为真而 ``report`` 为 ``None``，那种形态
    不在本属性的输入空间内，故这里不断言「``ok`` 蕴含 ``report`` 非空」这条更强的话。

    **Validates: Requirements 6.3, 7.5, 8.1, 8.5**
    """
    results = [payload if ok else fail(payload) for _, _, ok, payload in rounds]
    pipelines = fake_pipelines(results)
    runner = JobRunner(AppConfig(), pipelines=pipelines)

    for index, (source, trigger, ok, payload) in enumerate(rounds, start=1):
        record = _run_round(runner, source=source, trigger=trigger)
        snapshot = runner.snapshot()
        job = snapshot["job"]

        # 本轮确实跑了，且串行地只跑了这一轮
        assert pipelines.call_count == index
        assert runner.running is False

        # 记录、快照、返回值三处说的是同一轮
        assert runner.last_run == record
        assert snapshot["last_run"] == asdict(record)

        assert (record.source, record.trigger) == (source, trigger)
        assert (job["source"], job["trigger"]) == (source, trigger)
        assert _TIMESTAMP.match(record.finished_at), record.finished_at
        assert job["finished_at"] == record.finished_at

        if ok:
            assert record.ok is True
            assert record.report is not None
            assert Path(record.report) == Path(payload)
            # 需求 8.5：本轮成功整体替换记录，先前失败的错误信息不残留
            assert record.error is None
            assert job["state"] == "done"
            assert job["report"] == record.report
            assert job["error"] is None
        else:
            assert record.ok is False
            assert record.error is not None
            assert payload in record.error
            assert record.report is None
            assert job["state"] == "error"
            assert job["error"] == record.error
            assert job["report"] is None


def test_failed_round_logs_error_and_returns_record(capsys) -> None:
    """一轮失败：控制台留下一行含错误信息的日志，``run_blocking`` 正常返回。

    这条是示例测试而不是属性测试：日志行的形态不随输入变化。断言分两半——

    - 返回值一半：拿到 ``LastRunRecord`` 本身就说明异常没有外溢（异常若外溢，这一行会直接
      抛错而不是拿到记录）。定时触发正是靠这一点才不会把 ``EVENT_JOB_ERROR`` 交给调度库。
    - 日志一半：非空行恰好一行，且含触发来源（``定时``）与「总结失败：{错误}」这句既有文案。

    **Validates: Requirements 8.3**
    """
    detail = "模型超时"
    runner = JobRunner(AppConfig(), pipelines=fake_pipelines([fail(detail)]))

    record = runner.run_blocking(source="onebot", trigger=TRIGGER_SCHEDULED)

    assert record is not None
    assert record.ok is False
    assert record.error == detail

    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(lines) == 1, lines
    assert trigger_label(TRIGGER_SCHEDULED) in lines[0]
    assert error_message(detail) in lines[0]


def test_failed_round_log_survives_markup_in_message(capsys) -> None:
    """错误信息里带 rich 标记时日志照样打得出来，本轮记录不受影响。

    异常消息可能来自流水线、HTTP 客户端甚至模型返回，里面完全可能出现 ``[red]`` 或
    ``[/red]`` 这类被 rich 当标记解析的片段——未闭合的标记会让 ``console.print`` 抛
    ``MarkupError``，而这行日志所在的代码路径存在的意义恰恰是「一轮失败也不影响后续」。
    ``jobs.py`` 因此对动态部分做 ``escape()``。

    断言只落在消息里的普通文字上：转义后的方括号经 rich 渲染会还原成字面量，但这属于 rich
    的实现细节，不该被测试钉住。

    **Validates: Requirements 8.3**
    """
    detail = "[red]报告目录 [data/reports] 不可写[/red]"
    runner = JobRunner(AppConfig(), pipelines=fake_pipelines([fail(detail)]))

    record = runner.run_blocking(source="local", trigger=TRIGGER_MANUAL)

    assert record is not None
    assert record.error == detail

    out = capsys.readouterr().out
    assert "报告目录" in out
    assert "不可写" in out
    assert runner.snapshot()["job"]["state"] == "error"
