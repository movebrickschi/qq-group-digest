"""手动与定时总结共用的任务闸门（JobRunner）。

design.md「组件与接口 → 6. JobRunner」把 ``web.py`` 里的模块级 ``_job`` / ``_job_lock`` /
``_start_digest_job`` 收敛成本模块的一个类，另留一个进程级单例访问器 :func:`get_runner`
（决策 D4）。收敛只为一件事：**让「同一时刻最多跑一轮摘要」这条不变量只有一处实现**
（:meth:`JobRunner._begin`）。手动点击（``web.py`` 的 ``POST /api/digest``）与定时触发
（``schedule.py`` 的 ``DigestScheduler``）都必须先过它，需求 7.2 因此不依赖调用方自觉。

两个入口的分工（design.md 决策 D5）：

- :meth:`JobRunner.trigger_async`：手动触发。浏览器等着 202，所以抢到闸门后起一个
  daemon 线程就立刻返回，沿用现有 ``_start_digest_job`` 的写法。
- :meth:`JobRunner.run_blocking`：定时触发。在调度库的执行线程里**同步**跑完整轮，
  这样 ``coalesce`` / ``misfire_grace_time`` / ``max_instances`` 才对着「一轮摘要的真实
  耗时」生效；若定时回调也立刻返回，调度库会认为任务瞬间完成，积压合并与错过判定
  就都失去了意义。

对既有契约的态度：``snapshot()["job"]`` 的六个键（``state`` / ``message`` /
``started_at`` / ``finished_at`` / ``report`` / ``error``）及其取值、文案与现状**逐字
一致**，``trigger`` / ``source`` 只做追加。现有前端 ``updateJob()`` 因此不用改，任何读
``/api/status`` 的外部脚本也不会被破坏（design.md「数据模型 → JobRunner 状态快照」）。

依赖方向（design.md「架构 → 模块依赖」）：``jobs`` → ``config`` / ``pipeline`` /
``onebot.pipeline``。本模块**不 import ``schedule.py``**——它只收一个 ``source`` 字符串，
不认识 ``ScheduleConfig``，于是与调度层不可能形成环。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from rich.markup import escape

from .config import AppConfig
from .onebot.pipeline import run_onebot_once
from .pipeline import run_once
from .ui import console

#: TriggerSource（需求术语表）：一次 DigestRun 的发起方，``"manual"`` | ``"scheduled"``。
JobTrigger = str

#: 数据源：决定调用哪条摘要流水线（需求 9），``"onebot"`` | ``"local"``。
JobSource = str

#: 一条摘要流水线的签名，与 ``run_once`` / ``run_onebot_once`` 一致。
Pipeline = Callable[[AppConfig], Path | None]

#: 触发来源的两个取值。定义成常量而不是散落的字面量，调用方与本模块共用同一处拼写。
TRIGGER_MANUAL = "manual"
TRIGGER_SCHEDULED = "scheduled"

#: 时间戳格式。与 ``web.py`` / ``pipeline.py`` 里的 ``time.strftime`` 口径一致：
#: 本地时区（design.md A5），到秒。
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"

# --- 面向用户的文案 --------------------------------------------------------- #
#
# 前四条（MSG_IDLE / MSG_RUNNING / MSG_DONE / ERR_BUSY，连同 done_message 与
# error_message 拼出的两句）是既有前端 updateJob() 直接显示的内容，属于对外契约的一部分
# （任务 15.1 会逐项回归核对）：从 web.py 逐字搬来，一个字符都没有变。抽成常量只为
# 「一处定义、多处引用」。SKIPPED_REASON 是本功能新增的（需求 7.3）。

#: ``state == "idle"`` 时的提示，也是进程启动后的初始文案。
MSG_IDLE = "就绪"

#: ``state == "running"`` 时的提示。
MSG_RUNNING = "正在总结，请稍候…"

#: ``state == "done"`` 且流水线未返回报告路径时的提示。
MSG_DONE = "总结完成"

#: 手动触发时闸门已被占用的错误信息（需求 7.4：``POST /api/digest`` 回 409 用它）。
ERR_BUSY = "已有总结任务进行中"

#: 定时触发被闸门拒掉时记下的原因（需求 7.3）。
SKIPPED_REASON = "跳过（已有任务进行中）"

#: 日志与文案里 TriggerSource 的中文说法。
_TRIGGER_LABELS = {TRIGGER_MANUAL: "手动", TRIGGER_SCHEDULED: "定时"}


def trigger_label(trigger: JobTrigger) -> str:
    """``"scheduled"`` → ``"定时"``、``"manual"`` → ``"手动"``；未知取值原样返回。

    未知取值不抛异常：这行文案只服务日志与页面展示，不该因为多了一种触发来源就让
    正在收尾的那一轮摘要报错。
    """
    return _TRIGGER_LABELS.get(trigger, trigger)


def done_message(report: Any) -> str:
    """成功时的 ``message``：``总结完成：{报告}``；无报告时退回 ``总结完成``。

    ``report`` 刻意按原样插值（现有实现传进来的是 ``Path``），保证文案与现状逐字相同。
    """
    return f"{MSG_DONE}：{report}" if report else MSG_DONE


def error_message(detail: str) -> str:
    """失败时的 ``message``：``总结失败：{错误}``。"""
    return f"总结失败：{detail}"


@dataclass(frozen=True)
class LastRunRecord:
    """最近一次 DigestRun 的结束时间、触发来源与结果（需求 6.3）。

    ``frozen=True`` 与 ``ScheduleConfig`` 同理：该对象在摘要线程里被整体替换、在 HTTP
    线程里被读取，冻结之后「替换引用」是唯一的写操作，读侧拿到的永远是某一轮的完整
    结果，不会看到半更新的状态。

    字段顺序即 ``GET /api/schedule`` 里 ``last_run`` 的键顺序（:meth:`JobRunner.snapshot`
    用 ``dataclasses.asdict`` 摊平）。``ok`` 为真时 ``report`` 可能为 ``None``——流水线在
    没有任何群达到摘要门槛时仍算成功，只是没产出报告路径。
    """

    finished_at: str  # TIME_FORMAT，本地时区
    trigger: JobTrigger
    source: JobSource
    ok: bool
    report: str | None = None
    error: str | None = None


def _new_job_state() -> dict[str, Any]:
    """任务状态机的初始快照。

    前六个键与取值和现有 ``web.py::_job`` 完全一致；``trigger`` / ``source`` 是本功能
    追加的两个键，尚未跑过任何一轮时为 ``None``。
    """
    return {
        "state": "idle",
        "message": MSG_IDLE,
        "started_at": None,
        "finished_at": None,
        "report": None,
        "error": None,
        "trigger": None,
        "source": None,
    }


class JobRunner:
    """进程内唯一的摘要任务闸门：任一时刻最多执行一个 DigestRun（需求 7.2）。

    状态机（``state`` 取值沿用现状 ``idle`` / ``running`` / ``done`` / ``error``）::

        idle ─┐
        done ─┼─ _begin() 抢到闸门 ──> running ──┬─> done   流水线返回
        error ┘                                 └─> error  流水线抛异常

        running + 再次触发 ──> 被拒（手动回 ERR_BUSY / 定时记一次跳过），状态不变

    线程安全：所有可变状态（任务状态机、LastRunRecord、跳过计数）都在 ``_lock`` 内读写，
    这把锁替代现有的模块级 ``_job_lock``。锁内绝不做 I/O——失败日志在释放锁之后才打印。
    """

    def __init__(
        self,
        cfg: AppConfig,
        *,
        pipelines: Mapping[str, Pipeline] | None = None,
    ) -> None:
        """
        :param cfg: 传给流水线的运行期配置。整轮摘要的参数都取自它。
        :param pipelines: 数据源 → 流水线的分派表，默认
            ``{"onebot": run_onebot_once, "local": run_once}``（需求 9.2、9.3）。
            测试注入假实现，从而不碰真实 QQ 库、不调 Ollama。
            入参会被拷贝一份：调用方之后改动自己的字典不会影响已构造的 runner。
        """
        self._cfg = cfg
        self._pipelines: dict[str, Pipeline] = (
            {"onebot": run_onebot_once, "local": run_once}
            if pipelines is None
            else dict(pipelines)
        )

        self._lock = threading.Lock()
        self._job: dict[str, Any] = _new_job_state()
        self._last_run: LastRunRecord | None = None

        # 跳过的记账**独立于**任务状态机（需求 7.3）：被拒的定时触发不能污染正在跑的
        # 那一轮的 state / message / started_at，否则页面上会看到一轮摘要莫名其妙地
        # 「重新开始」或「已结束」。
        self._skipped_count = 0
        self._last_skipped_at: str | None = None
        self._last_skipped_reason: str | None = None

        # 不变量：事件已 set ⟺ state != "running"。只用于让调用方（尤其是测试）等一轮
        # 跑完，闸门本身完全由 _lock + state 决定，不依赖这个事件。
        self._idle = threading.Event()
        self._idle.set()

    # -- 只读视图 ----------------------------------------------------------- #

    @property
    def cfg(self) -> AppConfig:
        """构造时传入的运行期配置（流水线的入参）。"""
        return self._cfg

    @property
    def running(self) -> bool:
        """当前是否有一轮 DigestRun 在跑。"""
        with self._lock:
            return self._job["state"] == "running"

    @property
    def last_run(self) -> LastRunRecord | None:
        """最近一轮的结果；尚无记录时为 ``None``（需求 6.5 的「暂无记录」由此判定）。"""
        with self._lock:
            return self._last_run

    @property
    def skipped(self) -> int:
        """被闸门拒掉的定时触发次数。"""
        with self._lock:
            return self._skipped_count

    def snapshot(self) -> dict[str, Any]:
        """给 ``/api/status`` 与 ``/api/schedule`` 用的状态快照。

        结构照 design.md「数据模型 → JobRunner 状态快照」：

        - ``job``：现有六个键（键名、取值、文案均不变）+ 追加的 ``trigger`` / ``source``。
          ``/api/status`` 继续只取这一个子对象放在 ``job`` 键下。
        - ``last_run`` / ``skipped`` / ``last_skipped_at`` / ``last_skipped_reason``：
          本功能新增，供 ``/api/schedule`` 展示上次执行结果与跳过情况。

        返回的是拷贝：调用方随后拿去 ``json.dumps`` 或改字典都不会影响内部状态。
        """
        with self._lock:
            return {
                "job": dict(self._job),
                "last_run": (
                    asdict(self._last_run) if self._last_run is not None else None
                ),
                "skipped": self._skipped_count,
                "last_skipped_at": self._last_skipped_at,
                "last_skipped_reason": self._last_skipped_reason,
            }

    def wait_idle(self, timeout: float | None = None) -> bool:
        """阻塞到当前轮次结束；没有在跑的轮次时立即返回 ``True``。

        超时返回 ``False``。给「起了异步轮次之后需要等它收尾」的调用方（测试、进程退出
        前的收尾）用；:meth:`trigger_async` 在起线程**之前**就已清掉事件，所以它返回
        ``{"ok": True}`` 之后紧接着调用本方法不会错过那一轮。
        """
        return self._idle.wait(timeout)

    # -- 两个发起入口 ------------------------------------------------------- #

    def trigger_async(
        self,
        *,
        source: JobSource,
        trigger: JobTrigger = TRIGGER_MANUAL,
    ) -> dict[str, Any]:
        """抢闸门成功则起 daemon 线程跑一轮并立刻返回（手动触发）。

        :return: ``{"ok": True}``（调用方回 HTTP 202）或
            ``{"ok": False, "error": "已有总结任务进行中"}``（调用方回 HTTP 409，
            需求 7.4）。返回值只含可 JSON 序列化的值，``web.py`` 可以原样丢给 ``_json``。

        线程用 ``daemon=True``，与现有 ``_start_digest_job`` 一致：Ctrl+C 之后不会因为
        一轮摘要没跑完而卡住进程退出。

        被拒时是否记一次跳过，看触发来源：``manual`` 不记——错误信息当场回给了调用方，
        用户在页面上就能看到，再记一笔「跳过」只会让计数虚高；非 ``manual``（例如任务
        8.3 的启动补跑走的就是本方法 + ``trigger="scheduled"``）照需求 7.3 记账。
        """
        if not self._begin(trigger, source):
            if trigger != TRIGGER_MANUAL:
                self._skip()
            return {"ok": False, "error": ERR_BUSY}

        threading.Thread(
            target=self._run,
            args=(trigger, source),
            daemon=True,
        ).start()
        return {"ok": True}

    def run_blocking(
        self,
        *,
        source: JobSource,
        trigger: JobTrigger = TRIGGER_SCHEDULED,
    ) -> LastRunRecord | None:
        """在**调用线程内**同步跑完一轮（定时触发，design.md 决策 D5）。

        :return: 本轮的 :class:`LastRunRecord`（成功或失败都有）；闸门被占时返回
            ``None`` 并记一次跳过（需求 7.3），既有触发计划不受影响（需求 7.6）。

        本方法**不抛异常**（``KeyboardInterrupt`` / ``SystemExit`` 除外，见
        :meth:`_run`），因此可以直接作为调度库的 job 回调：一轮失败既不会让调度库收到
        ``EVENT_JOB_ERROR``，也不会影响后续触发（需求 8.2）。
        """
        if not self._begin(trigger, source):
            self._skip()
            return None
        return self._run(trigger, source)

    # -- 闸门与记账 --------------------------------------------------------- #

    def _begin(self, trigger: JobTrigger, source: JobSource) -> bool:
        """唯一的单飞闸门：抢到返回 ``True``，已有轮次在跑返回 ``False``。

        「检查 ``state == "running"``」与「写入 ``running``」在同一个 ``_lock`` 临界区里
        完成，所以并发触发只可能有一个胜出（需求 7.2）。抢到之后把上一轮的
        ``finished_at`` / ``report`` / ``error`` 一并清空，页面不会把上一轮的结果误当成
        本轮的。
        """
        with self._lock:
            if self._job["state"] == "running":
                return False
            self._job.update(
                {
                    "state": "running",
                    "message": MSG_RUNNING,
                    "started_at": time.strftime(TIME_FORMAT),
                    "finished_at": None,
                    "report": None,
                    "error": None,
                    "trigger": trigger,
                    "source": source,
                }
            )
            self._idle.clear()
            return True

    def _skip(self) -> None:
        """记一次「跳过（已有任务进行中）」（需求 7.3）。

        只动三个跳过字段，**绝不碰** ``state`` / ``message`` / ``started_at``：正在跑的
        那一轮的状态必须原样保留，页面上看到的仍是它。
        """
        with self._lock:
            self._skipped_count += 1
            self._last_skipped_at = time.strftime(TIME_FORMAT)
            self._last_skipped_reason = SKIPPED_REASON

    # -- 一轮摘要 ----------------------------------------------------------- #

    def _run(self, trigger: JobTrigger, source: JobSource) -> LastRunRecord:
        """按 ``source`` 分派流水线并跑完一轮，返回本轮记录。

        ``try`` 只包住流水线调用本身，记账放在外面：这样「写状态时出的错」不会被误报成
        「本轮摘要失败」。

        捕获 ``Exception`` 而不是 ``BaseException``（需求 8.1、8.3）：``KeyboardInterrupt``
        与 ``SystemExit`` 不属于 ``Exception``，照旧向上传播，Ctrl+C 行为不变。
        """
        try:
            pipeline = self._pipelines.get(source)
            if pipeline is None:
                # 正常路径到不了这里（source 来自已校验的 ScheduleConfig），但真到了
                # 也得给一句能看懂的话，而不是一个裸的 KeyError('bogus')。
                raise ValueError(f"未知数据源：{source}")
            report = pipeline(self._cfg)
        except Exception as exc:  # noqa: BLE001 - 需求 8.1：单轮失败不外溢
            return self._fail(trigger, source, exc)
        return self._finish(trigger, source, report)

    def _finish(
        self,
        trigger: JobTrigger,
        source: JobSource,
        report: Path | None,
    ) -> LastRunRecord:
        """本轮成功：状态转 ``done``，并用本次结果整体替换 LastRunRecord（需求 8.5）。"""
        finished_at = time.strftime(TIME_FORMAT)
        report_text = str(report) if report else None
        record = LastRunRecord(
            finished_at=finished_at,
            trigger=trigger,
            source=source,
            ok=True,
            report=report_text,
            error=None,
        )
        with self._lock:
            self._job.update(
                {
                    "state": "done",
                    "message": done_message(report),
                    "finished_at": finished_at,
                    "report": report_text,
                    "error": None,
                }
            )
            self._last_run = record
            self._idle.set()
        return record

    def _fail(
        self,
        trigger: JobTrigger,
        source: JobSource,
        exc: BaseException,
    ) -> LastRunRecord:
        """本轮失败：状态转 ``error``、记录错误、控制台留一行红字（需求 8.1、8.3）。

        记录整体替换，所以下一次成功会自然覆盖这次的错误信息（需求 8.5）。
        """
        finished_at = time.strftime(TIME_FORMAT)
        detail = str(exc)
        record = LastRunRecord(
            finished_at=finished_at,
            trigger=trigger,
            source=source,
            ok=False,
            report=None,
            error=detail,
        )
        with self._lock:
            self._job.update(
                {
                    "state": "error",
                    "message": error_message(detail),
                    "finished_at": finished_at,
                    "report": None,
                    "error": detail,
                }
            )
            self._last_run = record
            self._idle.set()

        # 日志在锁外打：console.print 会写终端（可能被重定向、可能很慢），不该占着
        # 任务状态锁。异常消息来自流水线甚至模型返回，里面完全可能带 `[` —— rich 会把
        # 它当标记解析并抛错，而这行日志所在的路径存在的意义正是「一轮失败也不影响
        # 后续」。故固定文案用标记，动态部分先 escape（与 schedule.py 的做法一致）。
        console.print(f"[red]{trigger_label(trigger)}总结失败：{escape(detail)}[/red]")
        return record


# --------------------------------------------------------------------------- #
# 进程级单例（design.md 决策 D4）
# --------------------------------------------------------------------------- #
#
# 现状是「模块级 _job + _job_lock」，语义上就是一个进程级单例。收敛成类之后保留一个
# 访问器，好处是 Web handler 与 DigestScheduler 不必层层传参也能共用同一个闸门——
# 这正是需求 7 要的「定时触发与手动触发共享单任务状态」。
#
# 测试不走这个访问器：需要注入假流水线时直接 ``JobRunner(cfg, pipelines=...)``，
# 于是单例状态不会在用例之间串味。

_runner_lock = threading.Lock()
_runner: JobRunner | None = None


def get_runner(cfg: AppConfig) -> JobRunner:
    """返回进程级唯一的 :class:`JobRunner`。

    首次调用用 ``cfg`` 构造，**后续调用忽略 ``cfg``**、直接返回同一实例。忽略而不是重建
    是刻意的：重建会把正在跑的那一轮的状态与 LastRunRecord 一起丢掉，闸门也就不再是
    「进程内唯一」。一个进程只装配一次配置（``__main__.py``），这条约定因此不构成限制。

    加锁只为「两个线程同时首次调用」这一种情况——``onebot serve --web`` 下 Web 线程与
    调度装配可能同时起来。
    """
    global _runner
    with _runner_lock:
        if _runner is None:
            _runner = JobRunner(cfg)
        return _runner
