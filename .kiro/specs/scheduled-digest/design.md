# 设计文档：定时总结（scheduled-digest）

## 概览

本设计在既有代码之上叠加三块能力：**按钟点定时**、**运行期可管理（含写回 `config.yaml`）**、**手动与定时共享同一个任务闸门**。

实现路径遵循现有代码风格：标准库 + 已有依赖（`apscheduler`、`pyyaml`、`rich`），不引入 Web 框架、不引入前端构建、不引入 `ruamel.yaml`。Web 页面继续是 `web.py` 里内嵌的 `INDEX_HTML` 字符串 + 原生 JS；HTTP 仍是 `ThreadingHTTPServer` + `BaseHTTPRequestHandler`。

### 变更范围

| 文件 | 变更性质 | 主要内容 |
|------|----------|----------|
| `qq_digest/schedule.py` | **新增** | `ScheduleConfig`、时间点解析/格式化、`ScheduleValidator`、`ScheduleFormatter`、`ScheduleConfigLoader`、`DigestScheduler` |
| `qq_digest/jobs.py` | **新增** | `JobRunner`、`LastRunRecord`、进程级单例访问器 `get_runner()` |
| `qq_digest/config.py` | 扩展 | `AppConfig.schedule_raw` 字段；`write_schedule_section()`（ConfigWriter）；`ConfigWriteError` |
| `qq_digest/web.py` | 扩展 + 重构 | `_job`/`_job_lock`/`_start_digest_job` 迁到 `JobRunner`；新增 `do_PUT`、请求体读取、`/api/schedule`；`INDEX_HTML` 新增「定时设置」卡片 |
| `qq_digest/__main__.py` | 扩展 | `web` 与 `onebot serve --with-digest` 接入 `DigestScheduler`；`serve` 保持原样 |
| `config.example.yaml` | 扩展 | 追加 `schedule` 段落示例 |
| `.gitignore` | 扩展 | 追加 `config.yaml.bak` |
| `requirements-dev.txt` | **新增** | `pytest`、`hypothesis`（运行期依赖不变） |
| `qq_digest/pipeline.py`、`qq_digest/onebot/pipeline.py` | **不改动** | 仅被 `JobRunner` 调用 |

### 关键设计决策一览

标注「待评审」的条目是本设计自行拍定的取舍，评审时可直接推翻。

| # | 决策 | 理由 | 状态 |
|---|------|------|------|
| D1 | 新增两个模块 `schedule.py` + `jobs.py`，不建 `scheduling/` 包 | 项目扁平风格：一个关注点一个单文件模块（`config.py`/`report.py`/`summarize.py`/`web.py`）；只有 `onebot` 因为有 4 个文件才成包。两个模块各 ~150 行，成包属于过度分层 | 已定 |
| D2 | `ScheduleConfig` 定义在 `schedule.py`（不在 `config.py`） | `config.py` 目前是依赖图的叶子（不 import 任何兄弟模块）。若把 `ScheduleConfig` 放进 `config.py`，`config.py` 就要 import `schedule.py`，进而把 `apscheduler` 拖进所有 import `config` 的路径（含 `scripts/probe_*.py`）。改为 `AppConfig` 只保存**原始 dict**（`schedule_raw`），解析交给 `schedule.py` | 已定 |
| D3 | ConfigWriter 放在 `config.py`，不单开模块 | 它的职责是「`config.yaml` 这一个文件的 I/O」，和 `load_config` 是同一件事的读写两面；`config.py` 里 `yaml`、`ROOT`、`Path` 都已 import。接口只收**纯 dict**，不认识 `ScheduleConfig`，因此不会引入反向依赖。若将来还有别的段落要写回，再抽 `config_io.py` | 已定 |
| D4 | `_job` 由模块级 dict 收敛为 `JobRunner` 类，另留一个模块级单例访问器 | 类可注入假流水线做单测；单例访问器保留现有「进程内只有一个任务闸门」的语义，Web handler 与 Scheduler 不必层层传参 | 已定 |
| D5 | 定时触发在 APScheduler 工作线程内**同步**跑完，手动触发仍另起线程 | 同步跑完让 `coalesce` / `misfire_grace_time` / `max_instances` 的语义与「一轮摘要」真正对齐；手动触发必须立刻返回 202 给浏览器 | 已定 |
| D6 | `serve` 子命令完全不读 `schedule` 段落 | 需求 10.4 要求 `--interval N` 优先；`serve` 是本地扫库的老循环（`BlockingScheduler` + id `digest`），需求已把它划在范围外。若 `schedule` 段落存在，启动时打印一行提示引导用户改用 `web` / `onebot serve` | **待评审** |
| D7 | `onebot serve --with-digest` 的老 `onebot-digest` job 由 `DigestScheduler` 接管，job id 改为 `sched-digest:*` | job id 不是用户可见契约；接管后这条路径也获得单飞闸门（今天 `--with-digest --web` 下定时与手动可以同时跑，会互相覆盖 `latest.md`，属于既有缺陷） | **待评审** |
| D8 | `misfire_grace_seconds = 0` 落到 APScheduler 时抬到 1 秒 | APScheduler 3.x 要求 `misfire_grace_time` 为正整数或 `None`，0 会被拒。需求 11.7 只禁止负数，故保留 0 为合法输入，但在适配层加 1 秒地板并在文档写明 | **待评审** |
| D9 | 页面每 30 秒轻量轮询 `GET /api/schedule`（表单未被编辑时才刷新展示） | 定时跑完之后页面需要能看到「上次执行结果」变化；`/api/schedule` 不碰消息库，代价远低于 `/api/status`。现有代码明确放弃了整页定时刷新，这里只刷新定时卡片的只读字段 | **待评审** |
| D10 | 写回 `config.yaml` 会丢注释（A7），只做 `.bak` 备份 | 用户已确认接受，不引入 `ruamel.yaml` | 已定（A7） |
| D11 | `PUT /api/schedule` 不加鉴权，维持 `web.host` 默认 `127.0.0.1` | 用户已确认（A6）。风险与触发条件见「安全取舍」小节 | 已定（A6） |

---

## 架构

### 模块依赖

```mermaid
graph TD
    main["__main__.py<br/>CLI 装配"]
    web["web.py<br/>WebConsole"]
    sch["schedule.py<br/>ScheduleConfig / Validator<br/>Formatter / Loader / DigestScheduler"]
    jobs["jobs.py<br/>JobRunner / LastRunRecord"]
    cfg["config.py<br/>AppConfig / load_config<br/>write_schedule_section"]
    pl["pipeline.run_once"]
    obpl["onebot.pipeline.run_onebot_once"]
    aps[["apscheduler<br/>BackgroundScheduler"]]

    main --> web
    main --> sch
    main --> jobs
    web --> sch
    web --> jobs
    web --> cfg
    sch --> cfg
    sch --> aps
    jobs --> cfg
    jobs --> pl
    jobs --> obpl
```

依赖是单向的：`config.py` 不认识 `schedule.py`/`jobs.py`；`schedule.py` 不认识 `jobs.py`（Scheduler 通过注入的回调发起摘要，见 D5 与「DigestScheduler」小节）；`jobs.py` 不认识 `schedule.py`（只收 `source` 字符串）。这条约束的直接收益是 `schedule.py` 的解析/校验/格式化全是纯函数，可以脱离 HTTP、APScheduler、Ollama 单独做属性测试。

### 术语表组件 → 代码位置

| 需求术语表中的组件 | 代码位置 |
|--------------------|----------|
| ScheduleConfig | `schedule.py::ScheduleConfig`（dataclass） |
| ScheduleValidator | `schedule.py::validate_schedule()` |
| ScheduleFormatter | `schedule.py::to_yaml_section()` / `format_hhmm()` |
| ScheduleConfigLoader | `schedule.py::load_schedule()` / `load_schedule_from_app()` |
| ConfigWriter | `config.py::write_schedule_section()` |
| Scheduler | `schedule.py::DigestScheduler` |
| JobRunner | `jobs.py::JobRunner` + `jobs.py::get_runner()` |
| LastRunRecord | `jobs.py::LastRunRecord` |
| TriggerSource | `jobs.py` 中的字符串字面量 `"manual"` / `"scheduled"` |
| WebConsole | `web.py`（`Handler`、`INDEX_HTML`） |
| CLI | `__main__.py` |

### 线程模型

一个进程内最多存在这些线程，注释里给出对应的既有代码：

| 线程 | 归属 | 说明 |
|------|------|------|
| 主线程 | `serve_web` 的 `server.serve_forever()` 或 `serve_onebot` 的 `asyncio.run` | 阻塞直到 Ctrl+C（现状不变） |
| HTTP 工作线程 | `ThreadingHTTPServer` 每请求一线程 | 现状不变。新增的 `do_PUT` 因此**可能并发**，见 ConfigWriter 的写锁 |
| APScheduler 调度线程 + 执行线程池 | `DigestScheduler` 内部的 `BackgroundScheduler` | 定时触发在执行线程里**同步**跑完整轮摘要（D5） |
| 手动摘要线程 | `JobRunner.trigger_async()` 起的 daemon 线程 | 与现有 `_start_digest_job` 的 `worker` 线程一致 |

跨线程共享的可变状态只有两处，各由一把锁保护：

- `JobRunner._lock`：任务状态机 + LastRunRecord（替代现有 `_job_lock`）。
- `config.py::_write_lock`：`config.yaml` 的读-改-写临界区（新增，防两个并发 PUT 互相覆盖）。

`DigestScheduler` 的状态（当前 `ScheduleConfig` 与已注册 job 规格）由一把 `threading.RLock` 保护，写路径只有 PUT 和启动装配。

---

## 组件与接口

### 1. 时间点表示与解析/格式化

```python
# schedule.py
_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

def parse_hhmm(text: str) -> dt_time | None:
    """'09:00' -> time(9, 0)；不合法返回 None（不抛异常）。"""

def format_hhmm(value: dt_time) -> str:
    """time(9, 0) -> '09:00'（两位补零）。"""
```

设计要点：

- **不用 `datetime.strptime(s, "%H:%M")`**。`strptime` 会接受 `"9:00"`、`"09:0"` 这类非两位形式，破坏需求 2.1 的「两位十进制数字」和需求 2.6 的往返一致（`format(parse("9:00")) == "09:00" != "9:00"`）。正则先把输入收窄到严格两位，再构造 `dt_time(h, m)`。
- 内部一律用 `datetime.time`，**naive**（无 tzinfo），`second == microsecond == 0`。按 A5，naive 即「进程所在机器本地时区」，和现有代码里 `time.localtime` / `time.strftime` 的口径一致。
- 去重 + 升序（需求 2.4）：`tuple(sorted(set(parsed)))`。`datetime.time` 可哈希、可比较，去重与排序都不用自己写比较函数。

### 2. ScheduleValidator

```python
# schedule.py
DEFAULT_INTERVAL_MINUTES = 60
DEFAULT_MISFIRE_GRACE_SECONDS = 300
MODES = ("interval", "daily")
SOURCES = ("onebot", "local")

def validate_schedule(
    raw: Any,
    *,
    qq_uin: str,
    fallback_interval_minutes: int = DEFAULT_INTERVAL_MINUTES,
) -> tuple[ScheduleConfig | None, dict[str, str]]:
    """校验一个「像 schedule 段落」的对象。

    返回 (配置, {}) 或 (None, {字段名: 中文错误信息})。
    对任何输入都不抛异常——包括 None、标量、嵌套列表、非 UTF-8 字符串。
    """
```

- 返回值是 `(配置, 逐字段错误)` 二元组，而不是抛异常。理由：需求 5.4 要求 HTTP 400 返回**逐字段**中文信息，需求 10.1 又要求启动时缺段落不报错；二元组让 Web 与启动两条路径复用同一个函数，且天然满足「校验器对任意输入不抛未捕获异常」这条属性。
- 校验顺序：先类型、再取值范围、最后跨字段（`source == "local"` 且 `qq_uin` 为空 → 需求 9.5）。所有错误一次性收齐后返回，不做短路，这样 UI 能一次显示完。
- `qq_uin` 以**字符串**参数传入（不传 `AppConfig`），使校验器保持纯函数，也避免 `schedule.py` 为了校验去依赖运行期配置对象。
- 缺失字段用默认值补齐；`interval_minutes` 缺失时用 `fallback_interval_minutes`（需求 10.1 用 `onebot.digest_interval_minutes` 兜底）。
- 布尔字段只接受真正的 `bool`，不接受 `"true"` / `1`。理由：YAML 已经把 `true`/`false` 解析成 `bool`，JSON 也是；接受字符串只会掩盖前端 bug。

字段错误信息表（key 即 HTTP 400 响应体 `errors` 的键，也是 UI 里定位输入框的锚点）：

| 字段 key | 触发条件 | 中文信息 |
|----------|----------|----------|
| `mode` | 不属于 {`interval`, `daily`} | `模式必须是 interval 或 daily` |
| `interval_minutes` | 非整数 | `间隔必须是整数分钟` |
| `interval_minutes` | `mode == "interval"` 且 `< 1` | `间隔必须 >= 1 分钟` |
| `times` | 不是字符串列表 | `时间点必须是 HH:MM 字符串列表` |
| `times` | `mode == "daily"` 且为空 | `daily 模式至少需要一个时间点` |
| `times` | 某项不匹配 `HH:MM` | `时间点「{原文}」不是合法的 HH:MM` |
| `source` | 不属于 {`onebot`, `local`} | `数据源必须是 onebot 或 local` |
| `source` | `local` 且 `qq_uin == ""` | `本地扫库源需要先设置 qq_uin` |
| `misfire_grace_seconds` | 非整数 | `misfire_grace_seconds 必须是整数秒` |
| `misfire_grace_seconds` | `< 0` | `misfire_grace_seconds 必须 >= 0` |
| `enabled` / `catch_up` | 非布尔 | `{字段名} 必须是 true 或 false` |

说明：`mode == "interval"` 时**不**校验 `times` 的取值范围（仍校验类型），`mode == "daily"` 时**不**校验 `interval_minutes` 下界。这样用户在 UI 里切换模式不会被另一半表单的历史值卡住；被忽略的那一半照原样持久化，切回来还在。

### 3. ScheduleFormatter

```python
# schedule.py
def to_yaml_section(cfg: ScheduleConfig) -> dict[str, Any]:
    """ScheduleConfig -> 可直接交给 yaml.safe_dump 的纯数据 dict。"""

def to_api_payload(cfg: ScheduleConfig) -> dict[str, Any]:
    """ScheduleConfig -> HTTP 响应用 dict（与 to_yaml_section 同形）。"""
```

- 输出只含 `bool` / `int` / `str` / `list[str]`，没有 `datetime.time`、没有 `Path`。这是往返一致（需求 4.6）和 `json.dumps` 可序列化的前提。
- 键顺序固定为 `enabled, mode, interval_minutes, times, source, misfire_grace_seconds, catch_up`，配合 `yaml.safe_dump(sort_keys=False)` 让写回后的段落顺序稳定、diff 干净。
- `to_api_payload` 与 `to_yaml_section` 同形（目前实现上可以是同一个函数的别名），好处是 UI 表单字段名、JSON 键名、YAML 键名三者完全一致，少一层映射表。

### 4. ScheduleConfigLoader

```python
# schedule.py
def load_schedule(
    raw: Any,
    *,
    qq_uin: str,
    fallback_interval_minutes: int,
) -> tuple[ScheduleConfig, dict[str, str]]:
    """宽容加载：段落缺失 -> 默认配置；段落有误 -> 默认配置 + 错误信息，且 enabled 强制为 False。"""

def load_schedule_from_app(cfg: AppConfig) -> tuple[ScheduleConfig, dict[str, str]]:
    """从 AppConfig.schedule_raw 加载，填好 qq_uin 与 fallback。"""
```

- `raw is None`（无 `schedule` 段落，需求 10.1）→ `ScheduleConfig(enabled=False, mode="interval", interval_minutes=cfg.onebot.digest_interval_minutes, source="onebot", times=(), misfire_grace_seconds=300, catch_up=False)`，错误字典为空。
- `raw` 存在但校验失败 → 返回上面那份默认配置 + 错误字典，并**保持停止状态**。理由：一个手写错的 `schedule` 段落不该让 `python -m qq_digest paths` 或 Web 控制台起不来。错误通过启动日志（红字一行）和 `GET /api/schedule` 的 `config_errors` 暴露给用户。
- 加载与 PUT 共用 `validate_schedule`，只有「失败时怎么办」不同。这样不存在两套解析逻辑漂移的可能。

### 5. ConfigWriter（`config.py`）

```python
# config.py
class ConfigWriteError(RuntimeError):
    """写回 config.yaml 失败，原文件未被改动。"""

_write_lock = threading.Lock()

def write_schedule_section(
    section: dict[str, Any],
    *,
    path: Path | None = None,
) -> Path:
    """把 section 写入 config.yaml 的 schedule 键，其余键原样保留。返回备份文件路径（无备份时返回目标文件路径）。"""
```

写入流程：

```mermaid
sequenceDiagram
    participant W as web.py PUT handler
    participant CW as write_schedule_section
    participant FS as 文件系统

    W->>CW: section(纯 dict)
    CW->>CW: acquire _write_lock
    CW->>FS: 读 config.yaml 文本
    Note over CW: yaml.safe_load -> raw dict<br/>顶层非 mapping 则直接报错
    CW->>CW: raw["schedule"] = section
    CW->>FS: 写 config.yaml.tmp（同目录）+ flush + fsync
    CW->>FS: copy2(config.yaml -> config.yaml.bak)
    CW->>FS: os.replace(config.yaml.tmp, config.yaml)
    CW-->>W: 成功（返回 .bak 路径）
    Note over CW,FS: 任一步异常 -> 删除 .tmp、原文件不动<br/>抛 ConfigWriteError（中文原因）
```

设计要点：

- **在重新解析出的原始 YAML 上做局部替换，绝不从 `AppConfig` 反向生成**。这一条同时满足需求 4.2（保留其它键）和需求 10.8（`scan_interval_minutes`、`onebot.digest_interval_minutes` 取值不变）：`AppConfig.scan_interval_minutes` 可能已被环境变量 `DIGEST_INTERVAL_MINUTES` 覆盖，`PathsConfig` 里的值已经是 `Path` 对象且被解析成绝对路径，任何「从 AppConfig 反序列化回 YAML」的做法都会把这些派生值写进文件。
- 备份放在 `os.replace` **之前**、临时文件写好**之后**：这样「备份存在」蕴含「新内容已完整落盘」，且备份失败时目标文件还没被动过。备份路径用 `path.with_name(path.name + ".bak")`——注意不能用 `with_suffix(".bak")`，那会得到 `config.bak`（`with_suffix` 替换最后一个后缀），与需求 4.4 要求的 `config.yaml.bak` 不符。
- `os.replace` 在 Windows 上走 `MoveFileEx(MOVEFILE_REPLACE_EXISTING)`，同卷内是原子替换（需求 4.3）。已知失败场景：目标文件正被另一进程以不含 `FILE_SHARE_DELETE` 的方式打开（例如某些编辑器锁文件、杀软扫描）时会抛 `PermissionError`。此时临时文件被清理、原文件保持不变，向上抛 `ConfigWriteError("写回 config.yaml 失败：{原因}")`（需求 4.5）。
- 文件不存在（需求 4.7）：`raw = {}`，跳过备份，直接写出只含 `schedule` 段落的新文件。
- `yaml.safe_dump(raw, allow_unicode=True, sort_keys=False, default_flow_style=False)`：`allow_unicode` 保住中文注释以外的中文值（如群名白名单）不被转义成 `\uXXXX`；`sort_keys=False` 保住既有键顺序。
- **已知取舍（A7）**：`safe_load` → `safe_dump` 往返会丢掉 `config.yaml` 里的全部注释和空行，被注释掉的 `# http_port: 8083` 这类「文档性配置」也会消失。缓解只有 `.bak` 备份 + UI 上的一行提示。若评审要求保留注释，需改用 `ruamel.yaml`（新增依赖），本设计不做。
- `_write_lock` 是模块级锁：`ThreadingHTTPServer` 每请求一线程，两个并发 PUT 若同时读-改-写会丢掉其中一次修改。锁放在 writer 内部，调用方不需要知道。

### 6. JobRunner（`jobs.py`）

现有 `web.py` 里的模块级 `_job` / `_job_lock` / `_start_digest_job` 收敛成一个类，另外保留一个进程级单例访问器（D4）：

```python
# jobs.py
JobTrigger = str   # "manual" | "scheduled"
JobSource = str    # "onebot" | "local"

@dataclass(frozen=True)
class LastRunRecord:
    finished_at: str          # "%Y-%m-%d %H:%M:%S"，本地时区
    trigger: JobTrigger
    source: JobSource
    ok: bool
    report: str | None = None
    error: str | None = None

class JobRunner:
    def __init__(
        self,
        cfg: AppConfig,
        *,
        pipelines: Mapping[str, Callable[[AppConfig], Path | None]] | None = None,
    ) -> None:
        """pipelines 默认 {"onebot": run_onebot_once, "local": run_once}；测试注入假实现。"""

    def snapshot(self) -> dict[str, Any]:
        """给 /api/status 与 /api/schedule 用的状态快照（含既有 job 字段）。"""

    def trigger_async(self, *, source: JobSource, trigger: JobTrigger = "manual") -> dict[str, Any]:
        """抢闸门成功则起 daemon 线程并返回 {"ok": True}；否则 {"ok": False, "error": "已有总结任务进行中"}。"""

    def run_blocking(self, *, source: JobSource, trigger: JobTrigger = "scheduled") -> LastRunRecord | None:
        """在调用线程内跑完一轮；闸门被占则返回 None 并记一次 skip。"""

def get_runner(cfg: AppConfig) -> JobRunner:
    """进程级单例；首次调用时用 cfg 构造，后续调用忽略 cfg 直接返回同一实例。"""
```

状态机（`state` 取值沿用现有 `idle`/`running`/`done`/`error`，前端 `updateJob()` 不用改）：

```mermaid
stateDiagram-v2
    [*] --> idle
    idle --> running : _begin() 抢到闸门
    done --> running : _begin()
    error --> running : _begin()
    running --> done : 流水线返回
    running --> error : 流水线抛异常
    running --> running : 再次触发被拒<br/>（manual→409 / scheduled→记 skip）
```

设计要点：

- **单飞闸门只有一处**：`_begin(trigger, source)` 在 `_lock` 内检查 `state == "running"`，是则返回 `False`，否则原子地写入 `running` + 触发来源。`trigger_async` 与 `run_blocking` 都必须先过 `_begin`，因此需求 7.2（任一时刻最多一个 DigestRun）不依赖调用方自觉。
- **两个入口的分工（D5）**：手动触发必须立刻返回（浏览器等着 202），所以 `trigger_async` 沿用现有「起 daemon 线程」写法；定时触发由 `run_blocking` 在 APScheduler 执行线程里同步跑完，这样 `coalesce` 与 `misfire_grace_time` 才对着「一轮摘要的真实耗时」生效——如果定时回调也立刻返回，APScheduler 会认为任务瞬间完成，积压合并与错过判定都失去意义。
- **跳过不污染运行中状态**（需求 7.3）：被拒的定时触发只更新 `_skipped_count` / `_last_skipped_at` / `_last_skipped_reason = "跳过（已有任务进行中）"`，不碰 `state`、`message`、`started_at`。快照里以独立字段暴露。
- **LastRunRecord 覆盖语义**（需求 8.5）：每轮结束（成功或失败）都整体替换 `_last_run`，因此一次成功会自然覆盖先前的失败信息。
- **失败不外溢**（需求 8.1、8.3）：`run_blocking` 内部 `try/except Exception`，写 `state="error"` + 记录 + `console.print(f"[red]{trigger} 总结失败：{e}[/red]")`，然后**正常返回**。异常不回抛给 APScheduler，`EVENT_JOB_ERROR` 不会触发，触发计划不受影响（需求 8.2）。
- **数据源分派**（需求 9.2、9.3、9.7）：`pipelines[source](cfg)`。手动与定时走同一张表、同一个 `source` 取值（来自当前 `ScheduleConfig.source`），所以 Web 按钮的行为会随定时数据源设置一起变——这是需求 9.7 明确要的，但也是一处**行为变化**：今天的「开始总结」按钮硬编码 `run_onebot_once`，改动后若用户把 `schedule.source` 设为 `local`，按钮会走本地解密扫库路径。UI 上因此在按钮旁显示当前数据源。
- **停止调度不打断在跑的轮次**（需求 3.4）：`DigestScheduler` 只移除触发器，从不接触 `JobRunner` 状态，正在跑的线程自然跑完。

对既有调用点的影响：

| 现有代码 | 改动后 |
|----------|--------|
| `web.py::_status_payload` 里 `with _job_lock: job = dict(_job)` | `job = runner.snapshot()["job"]`，`/api/status` 的 `job` 字段键名与取值全部保持不变（`state`/`message`/`started_at`/`finished_at`/`report`/`error`），新增字段以**追加**方式给出 |
| `web.py::_start_digest_job(cfg)` | 删除；`do_POST /api/digest` 改调 `runner.trigger_async(source=current_source, trigger="manual")`，返回码 202 / 409 与错误文案不变（需求 7.4） |
| `INDEX_HTML::updateJob()` | 不改 |
| `__main__.py::_run_onebot` 里的 `digest_job()` 闭包 | 删除；改由 `DigestScheduler` 调 `runner.run_blocking(...)`。`--digest-now` 改为 `runner.trigger_async(source=..., trigger="manual")`（保持「启动即跑一轮且不阻塞接入」的现状） |
| `__main__.py::main` 里 `serve` 的 `job()` 闭包 | **不改**（D6，`serve` 不接入 JobRunner） |

### 7. DigestScheduler（`schedule.py`）

```python
# schedule.py
JOB_PREFIX = "sched-digest:"

class DigestScheduler:
    def __init__(
        self,
        cfg: ScheduleConfig,
        *,
        fire: Callable[[str], None],     # 注入：lambda source: runner.run_blocking(source=source)
        errors: dict[str, str] | None = None,
    ) -> None: ...

    def start(self) -> None:
        """启动底层 BackgroundScheduler；cfg.enabled 为真时注册触发器，并按需补跑（需求 11.5）。"""

    def apply(self, cfg: ScheduleConfig) -> None:
        """按新配置重建触发器；失败抛 SchedulerError 且保持原计划不变（需求 3.7、8.4）。"""

    def shutdown(self) -> None: ...

    @property
    def running(self) -> bool:
        """是否已注册摘要触发器（= 需求里的「已启用」）。"""

    def next_run_at(self) -> datetime | None:
        """所有摘要 job 中最早的 next_run_time（需求 6.7）；未启用返回 None。"""

    def snapshot(self) -> dict[str, Any]:
        """config / running / next_run_at / next_run_text / config_errors。"""
```

**触发器与 job id**

| 模式 | job id | 触发器 |
|------|--------|--------|
| `interval` | `sched-digest:interval` | `IntervalTrigger(minutes=cfg.interval_minutes)` |
| `daily` | `sched-digest:daily:09:00` | `CronTrigger(hour=9, minute=0)` |

id 由「模式 + 时间点的 `HH:MM` 规范形式」确定性派生。配合校验器已经做过去重+排序（需求 2.4），同一计划时刻只能生成同一个 id，`replace_existing=True` 会覆盖而不是新增，因此需求 3.7（重建后同一计划时刻只有一个触发器）由**命名本身**保证，不依赖清理逻辑正确。

与既有 job id 的关系：老的 `digest`（`serve` 的 `BlockingScheduler`）和 `onebot-digest`（`onebot serve --with-digest` 的 `BackgroundScheduler`）都在**各自独立的 scheduler 实例**里，且前缀不同，不可能冲突。按 D7，`--with-digest` 路径改由本类接管后 `onebot-digest` 这个 id 不再出现。

**重建流程（先构建后替换）**

```mermaid
flowchart TD
    A["apply(new_cfg)"] --> B["按 new_cfg 生成 desired 规格列表<br/>(job_id, trigger, source)"]
    B --> C{"构造 Trigger 对象<br/>是否抛异常?"}
    C -- 是 --> X["抛 SchedulerError<br/>已注册 job 一个都没动"]
    C -- 否 --> D["移除所有 id 以 sched-digest: 开头的 job"]
    D --> E["逐个 add_job(replace_existing=True)"]
    E --> F{"add_job 抛异常?"}
    F -- 是 --> G["回滚：按 self._applied 重建旧 job"] --> X
    F -- 否 --> H["self._applied = desired<br/>self._cfg = new_cfg"]
```

所有 `Trigger` 对象在动任何已注册 job **之前**先构造完（`IntervalTrigger` / `CronTrigger` 的参数校验发生在构造期），把失败窗口压到最小；`add_job` 阶段仍可能失败（例如线程池已关闭），此时用 `self._applied`（上一次成功的规格列表）重建旧触发器完成回滚。这满足需求 8.4：注册失败时返回中文原因且先前计划不变。

**APScheduler 参数映射**

| ScheduleConfig | APScheduler | 说明 |
|----------------|-------------|------|
| `misfire_grace_seconds` | `misfire_grace_time=max(1, n)` | 需求 11.2、11.3。0 抬到 1 秒（D8） |
| —— | `coalesce=True` | 需求 11.4：积压的多个计划时刻合并成一次 |
| —— | `max_instances=1` | 与 `JobRunner` 的闸门双重保险；同步执行（D5）下这项才有意义 |
| —— | `replace_existing=True` | 见上文 id 派生 |
| 时区 | 不传 `timezone`，用 APScheduler 默认的本地时区 | A5：不引入时区配置项 |

`BackgroundScheduler` 用默认 `ThreadPoolExecutor`；不配置 jobstore（内存即可，配置的持久化由 `config.yaml` 承担，不需要 APScheduler 的 jobstore）。

**错过执行窗口的日志**（需求 11.3）：注册 `EVENT_JOB_MISSED` 监听器，回调里 `console.print("[yellow]已跳过（错过执行窗口）[/yellow] {job_id} 计划时刻 {scheduled_run_time}")`。这条日志由 APScheduler 的事件驱动，而不是自己算延迟，避免与库的判定口径不一致。

**启停语义**（需求 3.1、3.2、3.5、3.6）：启用/停止不是两个独立接口，而是 `apply()` 的两种输入（`enabled` 为真/假）。`enabled=False` 时 desired 规格为空列表 → 移除全部摘要触发器；底层 `BackgroundScheduler` 实例**保持运行**（一个空闲调度线程的代价可以忽略），这样再次启用是毫秒级、不需要重建线程池。幂等性因此是自然结果：重复启用得到同一份 desired 规格，重复停止得到同一个空列表。

**下次执行时间**（需求 6.1、6.2、6.6、6.7）：`min(job.next_run_time for job in 摘要 job if job.next_run_time is not None)`。APScheduler 返回带时区的 `datetime`（默认本地时区），直接 `strftime("%Y-%m-%d %H:%M:%S")` 即需求要求的格式。未启用时返回 `None`，文案 `未启用` 在 `snapshot()` 里生成（服务端产出文案，见 Web API 小节）。

**补跑**（需求 11.5、11.6）：判定抽成纯函数，便于测试：

```python
def catch_up_due(cfg: ScheduleConfig, now: datetime) -> bool:
    """cfg.catch_up 为真且「刚错过一个计划时刻」时返回 True。"""
```

- `mode == "daily"`：取每个时间点在 `now` 之前最近一次的出现（今天的 `t` 若已过，否则昨天的 `t`），若其中最晚的一个与 `now` 的间隔 `<= misfire_grace_seconds`，返回 `True`。
- `mode == "interval"`：间隔模式没有绝对锚点（进程刚启动，没有「上一次计划时刻」的历史），此处约定 `catch_up=True` 即启动后立刻跑一轮，等价于现有 `--run-immediately` / `--digest-now` 的语义。**待评审**：如果希望 interval 模式下 `catch_up` 无效，改成返回 `False` 即可。
- `catch_up=False` → 恒为 `False`，等下一个计划时刻（需求 11.6）。
- 命中时 `start()` 调 `fire`（经 `JobRunner`），且走 `trigger_async` 语义不阻塞启动。

### 8. Web API

新增两个端点，沿用现有 `Handler._json` / `_send` 与 `urlparse(self.path).path` 的路由写法。

**`GET /api/schedule`** → 200

```json
{
  "config": {
    "enabled": true,
    "mode": "daily",
    "interval_minutes": 60,
    "times": ["09:00", "21:00"],
    "source": "onebot",
    "misfire_grace_seconds": 300,
    "catch_up": false
  },
  "running": true,
  "next_run_at": "2026-07-28 09:00:00",
  "next_run_text": "2026-07-28 09:00:00",
  "last_run": {
    "finished_at": "2026-07-27 21:00:42",
    "trigger": "scheduled",
    "source": "onebot",
    "ok": true,
    "report": "data/reports/digest_20260727_210042.md",
    "error": null
  },
  "last_run_text": "2026-07-27 21:00:42 定时 · 成功 · data/reports/digest_20260727_210042.md",
  "last_skipped_at": null,
  "last_skipped_reason": null,
  "config_errors": {},
  "config_path": "C:\\Users\\Administrator\\Projects\\qq-group-digest\\config.yaml",
  "job": { "state": "idle", "message": "就绪", "...": "与 /api/status 的 job 同形" }
}
```

- `next_run_text` / `last_run_text` 由**服务端**生成（`未启用`、`暂无记录`、`定时`/`手动`、`成功`/`失败`）。理由：需求 6.2、6.5 规定的是具体文案，放在 Python 侧才能被单元测试覆盖，也避免中文文案散落在 JS 字符串里。
- `config_errors` 非空表示磁盘上的 `schedule` 段落有误、当前跑的是默认停止配置（见 Loader）。UI 用它显示一条警告。
- `last_run` 为 `null` 表示尚无记录（需求 6.5）。

**`PUT /api/schedule`**

请求体是与 `config` 同形的 JSON 对象，字段可**部分提交**：缺失字段用当前已持久化的取值补齐，再整体校验。这样 UI 的「只切启用开关」不必回传整张表单，也不会因为某个隐藏字段没渲染就把它清成默认值。

响应：

| 状态码 | 触发条件 | 响应体 |
|--------|----------|--------|
| 200 | 校验通过、写盘成功、触发器重建成功 | 与 `GET /api/schedule` 同形（含按新配置算出的 `next_run_at`，需求 6.6） |
| 400 | 请求体不是合法 JSON 对象（需求 5.5） | `{"error": "请求体必须是 JSON 对象"}` |
| 400 | 请求体过大 | `{"error": "请求体过大（上限 64 KiB）"}` |
| 400 | 校验失败（需求 5.4） | `{"error": "定时设置有误", "errors": {"times": "时间点「09:70」不是合法的 HH:MM", "mode": "…"}}` |
| 500 | `ConfigWriteError` | `{"error": "写回 config.yaml 失败：{原因}"}` |
| 500 | `SchedulerError`（需求 8.4） | `{"error": "注册定时触发器失败：{原因}", "config_saved": true}` |

- 400 时**先校验后落盘**，因此磁盘配置与既有触发器都未被动过（需求 5.4）。
- 处理顺序：读体 → 解析 JSON → 合并 → 校验 → `write_schedule_section` → `scheduler.apply()` → 返回快照。写盘成功但 `apply` 失败时用 `config_saved: true` 明确告知「文件已改、运行期计划未变，重启即生效」。
- `PUT` **不**返回 409。摘要正在跑的时候改定时设置是合法操作，重建只影响未来的触发时刻；409 只出现在 `POST /api/digest`（需求 7.4）。

**请求体读取**（现有 handler 完全没有读体逻辑，这是新增的公共方法）

```python
MAX_BODY_BYTES = 64 * 1024

def _read_json_object(self) -> tuple[dict[str, Any] | None, str | None]:
    """返回 (对象, None) 或 (None, 中文错误信息)。"""
```

规则：

- `Content-Length` 缺失或非整数 → `请求体必须是 JSON 对象`（复用需求 5.5 的文案，避免多造一条用户看不懂的协议错）。
- `Content-Length > MAX_BODY_BYTES` → `请求体过大（上限 64 KiB）`，**不读**请求体，响应后设 `self.close_connection = True`（不排空请求体会污染 keep-alive 连接的后续解析）。
- 恰好读 `Content-Length` 个字节（不是 `self.rfile.read()`，那会阻塞到连接关闭）。
- UTF-8 解码失败、`json.loads` 失败、或解析出的不是 `dict` → `请求体必须是 JSON 对象`（需求 5.5）。

**路由接入**

```python
def do_GET(self):
    ...
    if path == "/api/schedule":
        self._json(200, _schedule_payload(cfg))
        return

def do_PUT(self):                       # BaseHTTPRequestHandler 按方法名分派，新增即可
    path = urlparse(self.path).path
    if path == "/api/schedule":
        self._handle_put_schedule()
        return
    self._json(404, {"error": "not found"})
```

`do_POST /api/digest` 保持路径与状态码不变，只把实现换成 `runner.trigger_async(source=scheduler.config.source, trigger="manual")`（需求 9.7）。

`start_web_server()` 签名扩展为关键字可选参数，保持既有调用点（`serve_web`、`onebot serve --web`）可用：

```python
def start_web_server(
    cfg: AppConfig,
    *,
    open_browser: bool = True,
    background: bool = False,
    runner: JobRunner | None = None,          # 新增，默认 get_runner(cfg)
    scheduler: DigestScheduler | None = None, # 新增，默认按 cfg 装配
) -> ThreadingHTTPServer:
```

需求 5.7（只监听 `web.host`）由现有 `ThreadingHTTPServer((cfg.web.host, cfg.web.port), Handler)` 已经满足，本次不改。

### 9. Web UI：「定时设置」卡片

插入位置：统计 `grid` 之后、「时间窗内活跃群」卡片之前。结构沿用现有 `.card` / `.label` / `.btn` / `.status` 类与 CSS 变量，新增三个小类（`.sched-grid`、`.field-err`、`.time-row`），不引入任何库。

```html
<section class="card" id="scheduleCard" style="margin-bottom:18px">
  <div class="label" style="margin-bottom:10px">定时总结</div>

  <div class="sched-grid">
    <label class="field"><input type="checkbox" id="schedEnabled" /> 启用定时总结</label>

    <div class="field">
      <span class="label">定时方式</span>
      <label><input type="radio" name="schedMode" value="interval" /> 每 N 分钟</label>
      <label><input type="radio" name="schedMode" value="daily" /> 每天钟点</label>
      <div class="field-err" id="err-mode"></div>
    </div>

    <div class="field" id="fieldInterval">
      <span class="label">间隔（分钟）</span>
      <input type="number" id="schedInterval" min="1" step="1" />
      <div class="field-err" id="err-interval_minutes"></div>
    </div>

    <div class="field" id="fieldTimes">
      <span class="label">每日时间点</span>
      <div id="schedTimes"><!-- .time-row: <input type="time"> + 删除按钮 --></div>
      <button class="btn secondary" type="button" id="addTimeBtn">添加时间点</button>
      <div class="field-err" id="err-times"></div>
    </div>

    <div class="field">
      <span class="label">数据源</span>
      <select id="schedSource">
        <option value="onebot">OneBot 消息库</option>
        <option value="local">本地解密库</option>
      </select>
      <div class="field-err" id="err-source"></div>
    </div>

    <details class="field">
      <summary>高级</summary>
      <label>错过窗口容忍（秒）<input type="number" id="schedMisfire" min="0" step="1" /></label>
      <div class="field-err" id="err-misfire_grace_seconds"></div>
      <label><input type="checkbox" id="schedCatchUp" /> 启动时若刚错过计划时刻则补跑一次</label>
      <p class="empty">保存会覆盖 config.yaml（注释会丢失），原文件自动备份为 config.yaml.bak。</p>
    </details>
  </div>

  <div class="row" style="margin-top:12px">
    <button class="btn" type="button" id="schedSaveBtn">保存定时设置</button>
    <span class="empty" id="schedNext">下次执行：-</span>
    <span class="empty" id="schedLast">上次执行：-</span>
  </div>
  <div class="status" id="schedMsg"></div>
</section>
```

交互设计：

- **时间点编辑**用原生 `<input type="time">`：默认 `step` 下浏览器回传的正是 `HH:MM`，与后端格式天然对齐；空值行在提交时过滤掉。「添加时间点」追加一行，每行带删除按钮，至少保留一行的约束**不在前端做**——空列表交给后端返回「daily 模式至少需要一个时间点」，保证前后端只有一套规则。
- **模式切换**只切换 `#fieldInterval` / `#fieldTimes` 的 `hidden` 属性，不清空另一半的值（与校验器「忽略但不清除」的策略一致）。
- **校验错误就地展示且保留输入**（需求 5.6）：`saveSchedule()` 捕获 400 后，把 `errors` 按 key 写进 `#err-{key}`，`#schedMsg` 显示 `error` 概要，**不重新拉取 GET、不重置任何输入框**。只有保存成功才用响应体回填表单（此时值与磁盘一致）。
- **只读字段刷新**（D9）：`schedDirty` 标志在任一输入框 `input`/`change` 时置真，保存成功后置假。每 30 秒轮询 `GET /api/schedule`，只更新 `#schedNext` / `#schedLast` / `config_errors` 警告；`schedDirty` 为真时连表单回填一并跳过。现有「不再定时整页 refresh」的注释所要避免的是整页闪动与重复扫库，`/api/schedule` 不碰消息库，代价可以接受。
- 现有 `updateJob()` 与 `pollJob()` 不改动；「开始总结」按钮旁增加一行小字显示当前数据源（因为需求 9.7 让手动触发也跟随 `schedule.source`）。
- `escapeHtml()` 已存在，所有来自后端的文案（错误信息、报告路径）都经它转义后再插入 DOM。

---

## 数据模型

### ScheduleConfig

```python
# schedule.py
from dataclasses import dataclass, field
from datetime import time as dt_time

@dataclass(frozen=True)
class ScheduleConfig:
    enabled: bool = False
    mode: str = "interval"                      # "interval" | "daily"
    interval_minutes: int = 60
    times: tuple[dt_time, ...] = ()             # 已去重、升序、naive、分钟精度
    source: str = "onebot"                      # "onebot" | "local"
    misfire_grace_seconds: int = 300
    catch_up: bool = False
```

两处与项目现有风格的偏离，都是为跨线程共享服务：

- `frozen=True`：配置对象在 HTTP 线程里被替换、在调度线程里被读取。冻结后「替换整个引用」是唯一的写操作，读侧不需要加锁也不会看到半更新的对象。既有 `AppConfig` 等 dataclass 不冻结，是因为它们只在启动时装配一次（`serve` 甚至会就地改 `cfg.scan_interval_minutes`）。
- `times` 用 `tuple` 而非 `list`：配合 `frozen` 才真的不可变，且可哈希，便于在测试里直接比较与做集合运算。

### YAML / JSON / 内部表示对照

| YAML 键（`schedule.*`） | JSON 键 | 内部字段 | 类型 | 默认值 | 备注 |
|---|---|---|---|---|---|
| `enabled` | `enabled` | `enabled` | `bool` | `false` | 需求 10.1：缺段落时为「已停止」 |
| `mode` | `mode` | `mode` | `str` | `interval` | `interval` \| `daily` |
| `interval_minutes` | `interval_minutes` | `interval_minutes` | `int` | `onebot.digest_interval_minutes`（无段落时）/ 60 | 需求 10.1 |
| `times` | `times` | `times` | `list[str]` ↔ `tuple[time, ...]` | `[]` | `HH:MM` ↔ `datetime.time`，两侧都去重升序 |
| `source` | `source` | `source` | `str` | `onebot` | `onebot` \| `local` |
| `misfire_grace_seconds` | `misfire_grace_seconds` | `misfire_grace_seconds` | `int` | `300` | 需求 11.1 |
| `catch_up` | `catch_up` | `catch_up` | `bool` | `false` | 需求 11.5、11.6 |

**时间点的往返链路**（需求 2.6、4.6）：

```
YAML "09:00" --parse_hhmm--> time(9, 0) --format_hhmm--> "09:00" --safe_dump--> YAML "09:00"
```

两个方向都必须是恒等：
- `format_hhmm(parse_hhmm(s)) == s` 对所有合法 `HH:MM` 字符串成立（正则强制两位补零，所以不会出现 `"9:00"` → `"09:00"` 这种漂移）。
- `parse_hhmm(format_hhmm(t)) == t` 对所有分钟精度的 naive `time` 成立。
- 整份配置：`load_schedule(to_yaml_section(cfg))[0] == cfg` 对所有合法 `ScheduleConfig` 成立（`times` 已在构造时去重升序，故 `load` 的规范化是幂等的）。

### AppConfig 的增量

```python
@dataclass
class AppConfig:
    ...
    web: WebConfig = field(default_factory=WebConfig)
    schedule_raw: Any = None        # config.yaml 里 schedule 段落的原始值，未解析
```

`load_config` 只加一行 `schedule_raw=raw.get("schedule")`。不解析、不校验（D2）：`config.py` 保持零兄弟依赖，`schedule` 段落写坏也不影响 `paths`、`once`、`inspect` 等命令。

### JobRunner 状态快照

`snapshot()` 返回的结构（`job` 子对象的键与取值**与现状完全一致**，前端 `updateJob()` 不改）：

```python
{
  "job": {
    "state": "idle" | "running" | "done" | "error",
    "message": str,
    "started_at": str | None,      # "%Y-%m-%d %H:%M:%S"
    "finished_at": str | None,
    "report": str | None,
    "error": str | None,
    "trigger": "manual" | "scheduled" | None,   # 新增
    "source": "onebot" | "local" | None,        # 新增
  },
  "last_run": None | {"finished_at": str, "trigger": str, "source": str,
                      "ok": bool, "report": str | None, "error": str | None},
  "skipped": int,
  "last_skipped_at": str | None,
  "last_skipped_reason": str | None,   # "跳过（已有任务进行中）"
}
```

`/api/status` 继续只取 `snapshot()["job"]` 放在 `job` 键下，其余字段供 `/api/schedule` 使用；旧字段一个不动，新字段只做追加，所以现有前端与任何外部脚本都不会被破坏。

---

## 正确性属性

属性（property）是一条应当在系统所有合法执行上都成立的性质——一句关于「系统应该做什么」的形式化陈述。它是人类可读的验收标准与机器可验证的正确性保证之间的桥梁。

本功能的核心逻辑（时间点解析/格式化、配置校验、YAML 往返、触发器集合派生、补跑判定、单飞闸门）都是纯函数或可注入依赖的小组件，输入空间大且边界密集，适合属性测试。不适合属性测试的部分（APScheduler 自身的错过判定、浏览器 DOM 行为、Web 只监听指定地址）在「测试策略」里改用单例/集成/人工验收，理由见该节。

以下属性由验收标准逐条分析后合并去重得到（合并依据见测试策略末尾的说明）。

### 属性 1：时间点解析与格式化双向往返一致

*对任意*形如 `HH:MM` 的合法时间点字符串 `s`（`HH` ∈ 00–23、`MM` ∈ 00–59，均为两位），`format_hhmm(parse_hhmm(s)) == s`；且*对任意*分钟精度的 naive `datetime.time` 值 `t`，`parse_hhmm(format_hhmm(t)) == t`。

**Validates: Requirements 2.1, 2.5, 2.6**

### 属性 2：时间点集合被规范化为去重升序序列

*对任意*合法时间点字符串列表（允许重复、允许任意顺序），校验通过后的 `ScheduleConfig.times` 与输入解析结果构成的集合相等，且严格单调递增（因此长度等于去重后的元素个数）。

**Validates: Requirements 2.4**

### 属性 3：校验器对任意输入都不抛异常，且拒绝时给出可定位的中文信息

*对任意* JSON 可表达的输入值（含 `None`、标量、列表、嵌套字典、任意字符串），`validate_schedule` 都返回一个二元组而不抛异常，且结果满足：要么 `(配置, {})`，要么 `(None, 非空错误字典)`；当输入包含非法 `mode` 或非法 `source` 时对应错误信息同时包含该字段的全部合法取值；当输入包含非法时间点字符串时错误信息包含该字符串原文；当 `interval_minutes < 1`（`interval` 模式）、`misfire_grace_seconds < 0`、`times` 非字符串列表、`daily` 模式下 `times` 为空、`source == "local"` 且 `qq_uin` 为空时，错误字典包含对应字段且信息与需求规定文案一致。

**Validates: Requirements 1.4, 1.5, 1.6, 2.2, 2.7, 9.4, 9.5, 11.7**

### 属性 4：ScheduleConfig 写入 config.yaml 后读回等价

*对任意*合法 `ScheduleConfig`，经 `to_yaml_section` → `write_schedule_section` 写盘 → `load_config` → `load_schedule` 读回，得到的 `ScheduleConfig` 与写入时的对象相等。

**Validates: Requirements 4.1, 4.6**

### 属性 5：写回只改动 schedule 段落

*对任意*不含 `schedule` 键的 YAML 可表达字典 `other` 与*任意*合法 `ScheduleConfig`，把 `other` 写成 `config.yaml` 后再写入该配置，重新解析所得字典中除 `schedule` 外的每一个键的取值都与 `other` 中对应取值相等（含 `scan_interval_minutes`、`onebot.digest_interval_minutes`、数字型字符串如 `"123456789"`、中文字符串）。

**Validates: Requirements 4.2, 10.8**

### 属性 6：写盘失败时原文件保持不变

*对任意*写入流程中的失败注入点（序列化、写临时文件、备份、原子替换），`write_schedule_section` 抛出 `ConfigWriteError`（信息含中文原因），且 `config.yaml` 的字节内容与调用前完全相同、目录内不残留临时文件。

**Validates: Requirements 4.5**

### 属性 7：触发器集合始终等于配置派生出的期望集合（含幂等与唯一性）

*对任意*合法 `ScheduleConfig` 序列，依次 `apply` 之后，已注册的摘要 job 的 id 集合恰好等于由最后一份配置派生的期望集合——`enabled` 为假时为空集，`interval` 模式为 `{"sched-digest:interval"}`，`daily` 模式为 `{f"sched-digest:daily:{t}" for t in 去重时间点}`；集合内无重复 id，每个 job 的 `coalesce` 为真、`max_instances` 为 1、绑定的数据源等于配置的 `source`；对同一份配置重复 `apply` 不改变该集合及各 job 的触发参数。

**Validates: Requirements 1.2, 1.3, 1.7, 3.1, 3.2, 3.5, 3.6, 3.7, 11.4**

### 属性 8：注册失败时先前的触发计划不变

*对任意*已成功应用的合法配置与*任意*后续配置，若底层调度库在注册阶段抛出异常，则 `apply` 抛出携带中文原因的 `SchedulerError`，且已注册 job 的 id 集合与各自的触发参数、`next_run_time` 与失败前完全一致。

**Validates: Requirements 8.4**

### 属性 9：单飞闸门与跳过语义

*对任意* 2 至 16 次并发触发请求（`manual` 与 `scheduled` 任意混合），流水线的并发执行数峰值为 1；每一次被拒的 `manual` 触发都返回 `{"ok": False, "error": "已有总结任务进行中"}`，每一次被拒的 `scheduled` 触发都使跳过计数加一且跳过原因为「跳过（已有任务进行中）」；被拒期间正在运行轮次的 `state`、`message`、`started_at` 保持不变，摘要 job 的 id 集合与 `next_run_time` 也保持不变。

**Validates: Requirements 7.2, 7.3, 7.4, 7.6**

### 属性 10：数据源分派与触发来源无关

*对任意* `source` ∈ {`onebot`, `local`} 与*任意* `trigger` ∈ {`manual`, `scheduled`} 的组合，恰好只有 `source` 所映射的那一个流水线函数被调用一次，另一个从未被调用。

**Validates: Requirements 9.2, 9.3, 9.7**

### 属性 11：轮次记录自洽且始终反映最后一轮

*对任意*流水线结果序列（每一轮或返回任意报告路径、或抛出携带任意消息的异常），每轮结束后 `LastRunRecord` 都等于该轮的结果：`ok` 为真时 `report` 非空且 `error` 为空、任务状态为 `done`；`ok` 为假时 `error` 包含异常消息原文且任务状态为 `error`；`trigger` 与 `source` 等于该轮发起时的取值；一次成功之后记录中不再保留先前失败的错误信息。

**Validates: Requirements 6.3, 7.5, 8.1, 8.5**

### 属性 12：失败不影响后续调度

*对任意*连续失败次数 N（1 ≤ N ≤ 10），每次失败后摘要 job 的 id 集合保持不变，且第 N+1 次触发仍然调用流水线。

**Validates: Requirements 8.2**

### 属性 13：下次执行时间取最早的计划时刻且格式固定

*对任意*启用的合法配置与*任意*参照时刻，`next_run_at()` 等于按该配置独立计算出的、严格晚于参照时刻的最早计划时刻（`daily` 多时间点时为各时间点下一次出现中的最小者，含跨午夜情形）；其格式化结果匹配 `^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$`。

**Validates: Requirements 6.1, 6.6, 6.7**

### 属性 14：补跑判定只在「刚错过」时为真

*对任意*配置与*任意*参照时刻 `now`：当 `catch_up` 为假时 `catch_up_due(cfg, now)` 恒为假；当 `catch_up` 为真且模式为 `daily` 时，其结果为真当且仅当 `now` 与「各时间点在 `now` 之前最近一次出现中的最晚者」的间隔不超过 `misfire_grace_seconds` 秒。

**Validates: Requirements 11.5, 11.6**

### 属性 15：PUT 合法配置后读回等价

*对任意*合法定时配置的 JSON 表示，`PUT /api/schedule` 返回 200，随后 `GET /api/schedule` 返回的 `config` 与提交内容等价（时间点去重升序后比较），磁盘上 `config.yaml` 的 `schedule` 段落也与之等价，且响应体包含非空的下次执行时间。

**Validates: Requirements 5.2, 5.3**

### 属性 16：非法请求体一律 400 且不落盘

*对任意*请求体（任意字节串、任意 JSON 标量或数组、任意未通过校验的配置对象），`PUT /api/schedule` 返回 400（绝不返回 500 或触发未处理异常）；请求体不是 JSON 对象时错误信息为「请求体必须是 JSON 对象」，配置校验失败时响应体含非空的逐字段 `errors`；两种情形下 `config.yaml` 的字节内容与已注册 job 的 id 集合均保持不变。

**Validates: Requirements 5.4, 5.5**

### 属性 17：无 schedule 段落时的默认值与既有配置语义

*对任意*合法配置字典：不含 `schedule` 段落时加载出的 `ScheduleConfig` 为 `enabled=False`、`mode="interval"`、`source="onebot"`、`misfire_grace_seconds=300`、`interval_minutes == onebot.digest_interval_minutes`；且*对任意*合法 `schedule` 段落，加/不加该段落时 `load_config` 其余字段的结果完全相同；`DIGEST_INTERVAL_MINUTES` 环境变量对 `scan_interval_minutes` 的覆盖在两种情形下都生效。

**Validates: Requirements 10.1, 10.2, 10.3, 11.1**

---

## 错误处理

### 错误分层

| 层 | 错误类型 | 处理方式 | 对用户可见的形式 |
|----|----------|----------|------------------|
| 校验 | 字段不合法 | `validate_schedule` 返回逐字段错误字典，不抛异常 | HTTP 400 + 卡片内逐字段红字 |
| 请求协议 | 请求体非 JSON 对象 / 过大 | handler 直接返回 | HTTP 400 + 卡片顶部一行错误 |
| 持久化 | `ConfigWriteError` | 原文件不变，`.tmp` 清理 | HTTP 500 + `写回 config.yaml 失败：{原因}` |
| 调度注册 | `SchedulerError` | 回滚到先前 job 集合 | HTTP 500 + `注册定时触发器失败：{原因}`，附 `config_saved` |
| 摘要执行 | 流水线任意异常 | `JobRunner` 捕获，写 `state=error` + LastRunRecord + 一行红色日志 | 卡片「上次执行：… 失败 … {错误}」 |
| 启动加载 | 磁盘 `schedule` 段落有误 | 用默认停止配置继续启动，错误进 `config_errors` | 启动日志一行红字 + 卡片顶部警告 |

### 单轮失败不中断调度器（需求 8）

失败被 `JobRunner.run_blocking` 的 `try/except Exception` 完全吞掉后正常返回，因此：

- APScheduler 收不到 `EVENT_JOB_ERROR`，也不会因异常影响任何 job（APScheduler 3.x 从不因执行异常移除 job，但把异常挡在库外仍是更可控的做法）。
- `state` 变为 `error`、`LastRunRecord.ok` 为假、控制台输出 `[red]{定时|手动}总结失败：{e}[/red]`，与现有 `_start_digest_job` 的错误文案风格一致。
- 下一个计划时刻照常触发（属性 12）。
- `KeyboardInterrupt` / `SystemExit` 不属于 `Exception`，不被吞掉，Ctrl+C 行为不变。

### 注册触发器失败保持原计划（需求 8.4）

`apply()` 的「先构建全部触发器、再替换、失败回滚」流程见 DigestScheduler 小节的流程图。回滚依据是 `self._applied`（上一次成功应用的规格列表），不依赖从 APScheduler 反查，因为反查本身可能就是失败原因。

### 错误信息的语言与位置

- 面向用户的信息全部中文，且**只在 Python 侧构造**：校验信息在 `validate_schedule`，状态文案（`未启用`/`暂无记录`/`定时`/`手动`/`成功`/`失败`）在 `snapshot()` 与 `_schedule_payload()`。JS 只做展示与转义，不拼接中文业务语义。这样需求里规定的文案可以被单元测试直接断言。
- 错误字典的键与表单输入框 id 后缀一一对应（`times` ↔ `#err-times`），前端不需要维护映射表。

---

## 测试策略

### 现状与新增设施

项目**目前没有任何测试**：没有 `tests/` 目录，`requirements.txt` 里没有测试依赖，也没有 `pytest.ini` / `pyproject.toml` / `setup.cfg`。因此本功能需要顺带把测试设施建起来，选型按 Python 生态默认：

- 测试框架：**pytest**
- 属性测试库：**hypothesis**（不自己实现随机生成与收缩）
- 依赖放**新增的 `requirements-dev.txt`**，不动 `requirements.txt`——运行期依赖保持 6 个不变，用户升级后无需安装测试依赖。
- 最小配置写进新增的 `pytest.ini`（`testpaths = tests`），不引入 `pyproject.toml` 以免和现有「无打包配置」的现状冲突。

```
tests/
  conftest.py                    # tmp_path 配置工厂、假流水线、freeze-now 辅助
  test_schedule_time.py          # 属性 1、2
  test_schedule_validate.py      # 属性 3
  test_config_writer.py          # 属性 4、5、6 + 4.3/4.4/4.7 单例
  test_scheduler.py              # 属性 7、8、12、13、14 + 11.2/11.3 单例
  test_jobs.py                   # 属性 9、10、11 + 3.4/8.3 单例
  test_web_schedule_api.py       # 属性 15、16 + 5.1/5.7/6.2/6.4/6.5/9.6 单例
  test_config_compat.py          # 属性 17 + 10.4~10.7 装配单例
```

测试全程不接触真实 QQ 数据库、不调用 Ollama、不写项目内 `data/`：所有配置用 `tmp_path` 构造，流水线一律注入假实现（`JobRunner(cfg, pipelines={...})`），HTTP 测试用 `cfg.web.port = 0` 起 `ThreadingHTTPServer` 再从 `server.server_address` 取实际端口。

### 属性测试约定

- 每条属性**只用一个**属性测试实现，配置至少 100 次迭代：`@settings(max_examples=200, deadline=None)`（`deadline=None` 是必要的：涉及临时文件与 HTTP 的用例单次耗时不稳定）。
- 每个属性测试用注释标注来源，格式固定：

```python
# Feature: scheduled-digest, Property 1: 时间点解析与格式化双向往返一致
@settings(max_examples=200, deadline=None)
@given(hour=st.integers(0, 23), minute=st.integers(0, 59))
def test_hhmm_round_trip(hour: int, minute: int) -> None:
    ...
```

- 常用生成器集中在 `conftest.py`：`hhmm_strings()`、`schedule_configs()`（合法配置）、`invalid_sections()`（任意 JSON 值）、`yaml_dicts()`（YAML 可表达的其它键）。`invalid_sections()` 用 `st.recursive` 构造，确保覆盖 `None`、标量、列表、嵌套字典、含 `None` 的列表这些属性 3 关心的形态。
- 边界情形交给生成器覆盖，不单独写用例：单位数小时（`"9:00"`）、越界（`"24:00"`、`"12:60"`）、全角冒号、空串、含空格、`times` 为空列表、`misfire_grace_seconds == 0`、跨午夜的下次执行时间。

### 单元测试 / 集成测试 / 人工验收的分工

属性测试之外，用**少量**示例测试覆盖那些「行为不随输入变化」的验收标准，避免把 100 次迭代浪费在常量断言上：

| 类型 | 覆盖的验收标准 | 做法 |
|------|----------------|------|
| 示例（单例） | 1.1、1.6、2.3、3.4、4.3、4.4、4.7、5.1、6.2、6.4、6.5、8.3、9.1、9.6、10.4、10.5、10.6、10.7、11.3 | 单个断言/单个时序场景；HTML 卡片只断言关键 id 存在 |
| 集成（1 例） | 11.2 | 只断言参数映射 `job.misfire_grace_time == max(1, n)`，不做真实时钟等待 |
| 冒烟（1 例） | 5.7 | 断言 `server.server_address[0] == cfg.web.host` |
| 人工验收 | 5.6 | 浏览器里提交非法时间点，确认错误就地显示且输入未被清空。项目没有前端测试设施（无 Node / 无构建 / 无 jsdom），只为这一条引入不划算；设计上以「保存失败分支不回填、不重新 GET」这一条唯一代码路径来保证 |
| 不测试 | 3.3 | 「已停止时不触发」的可计算等价命题是「摘要 job 集合为空」，已被属性 7 覆盖；不写依赖真实时钟推进的测试 |

明确**不做**属性测试的地方及理由：

- **APScheduler 自身的错过/合并判定**（11.2、11.4 的运行期行为）：那是第三方库的既有行为，且需要操纵真实时钟；我们只测参数映射。
- **浏览器 DOM 与视觉**（5.6、6.4 的展示部分）：无法在当前工具链里自动断言。
- **真实摘要流水线**（`run_once` / `run_onebot_once`）：依赖 QQ 本地库、内存取密钥与 Ollama，100 次迭代不可接受也不必要；本功能只保证「按 `source` 正确分派、异常被正确记录」，流水线自身正确性不在本功能范围内。
- **`config.yaml` 注释保留**：已知不成立（A7），不写会失败的测试，改为在设计与 UI 上写明取舍。

---

## 兼容性与迁移

### 无需用户操作

`schedule` 段落缺失时一切照旧：`ScheduleConfigLoader` 生成 `enabled=False` 的默认配置（属性 17），Web 控制台照常打开、定时卡片显示「未启用」，`serve`、`once`、`onebot once`、`onebot serve` 的行为与升级前逐字一致。

### 各启动路径的行为对照

| 启动命令 | 升级前 | 升级后 |
|----------|--------|--------|
| `once` / `onebot once` / `inspect` / `paths` / `status` | 一次性执行 | 不变 |
| `serve` / `serve --interval N` | `BlockingScheduler` + job `digest`，间隔取 `--interval` → `DIGEST_INTERVAL_MINUTES` → `scan_interval_minutes` | 不变（D6：不读 `schedule` 段落）。若检测到 `schedule` 段落，启动时多打印一行提示 |
| `web` | 只有 Web 服务 | 额外装配 `JobRunner` + `DigestScheduler`；`schedule.enabled` 为真则一并启动调度（需求 10.7），退出时 `shutdown(wait=False)` |
| `onebot serve` | 只接收入库 | 不变 |
| `onebot serve --with-digest` | `BackgroundScheduler` + job `onebot-digest`，固定 `onebot.digest_interval_minutes` | 由 `DigestScheduler` 接管（D7）。有 `schedule` 段落按段落注册（需求 10.5）；无段落按 `digest_interval_minutes` 注册 interval 触发器（需求 10.6）。`--with-digest` 本身作为「启用」信号，覆盖 `schedule.enabled=false` |
| `onebot serve --with-digest --digest-now` | 启动即起线程跑一轮 | 改为 `runner.trigger_async(...)`，语义相同但受单飞闸门保护 |
| `onebot serve --web` | Web + 接收 | Web、调度器、JobRunner 共用同一份实例（同一个闸门） |

### 配置项语义不变

- `scan_interval_minutes`：仍只服务 `serve`，仍可被 `DIGEST_INTERVAL_MINUTES` 覆盖（需求 10.2、10.3）。`load_config` 里那段 `int(os.environ.get("DIGEST_INTERVAL_MINUTES", raw.get("scan_interval_minutes", 1440)))` 不动。
- `onebot.digest_interval_minutes`：仍是 `--with-digest` 的默认周期，并额外承担「无 `schedule` 段落时 `interval_minutes` 的兜底来源」（需求 10.1）。写回 `config.yaml` 时这两个键不会被改写（属性 5）。
- `web.host` / `web.port` / `open_browser`：不变。

### 需要一并更新的文件

- `config.example.yaml`：追加需求附录 A 的 `schedule` 段落（含中文注释），并注明「本段落可被 Web 控制台改写，改写会丢失本文件的注释」。
- `.gitignore`：追加 `config.yaml.bak`（`config.yaml` 本身是入库的，备份文件不应入库）。
- `README.md`：Web 控制台一节补一段定时设置说明与「配置会被写回」的提示。

---

## 安全取舍（对应假设 A6）

**结论：`PUT /api/schedule` 不加鉴权，依赖「只监听 `127.0.0.1`」作为唯一边界。这是用户已确认的取舍。**

风险面：

- 该接口会**改写磁盘上的 `config.yaml`** 并**改变进程的定时行为**，是本项目第一个具备写文件能力的 HTTP 端点。此前 `POST /api/digest` 只能触发一轮摘要。
- 没有鉴权、没有 CSRF 防护、没有同源检查。在默认配置下，能发起请求的主体是「本机上任何能访问 `127.0.0.1:8090` 的进程」，以及**本机浏览器里打开的任意网页**（浏览器允许跨站发起 `PUT`，虽然响应因 CORS 不可读，但副作用已经发生）。
- 写入内容受 `ScheduleValidator` 严格约束（枚举 + 整数范围 + `HH:MM` 正则），不存在把任意键值注入 `config.yaml` 的路径；请求体大小上限 64 KiB。所以最坏后果是定时设置被改、被停用，或反复触发摘要造成本机 Ollama 负载，而不是任意文件写入或代码执行。

**若把 `web.host` 改成 `0.0.0.0`（或任何非回环地址），这个接口必须先加鉴权。** 那种情况下局域网内任何主机都可以停掉用户的定时任务、改写配置文件、并驱动本机模型持续算力消耗。届时至少需要：一个共享密钥（写在 `config.yaml`、请求带 `Authorization` 头）+ 拒绝非本机来源的 `Origin`，或者干脆只在回环上暴露写接口、对外只保留只读接口。本设计不实现这些；如果评审决定现在就要对外监听，需回到需求阶段补一条鉴权需求。

配套的小措施（本设计包含）：

- 默认值不变：`web.host: "127.0.0.1"`（需求 5.7 由现有实现满足）。
- 写入前自动备份 `config.yaml.bak`，误操作可恢复。
- 请求体上限 64 KiB，避免超大请求体占用内存。
- 校验器拒绝一切未知形态的输入，段落内容不透传（只写枚举与整数）。

---

## 需求覆盖对照表

| 需求 | 设计要素 | 属性 |
|------|----------|------|
| 1 定时模式选择 | `ScheduleConfig.mode`；`DigestScheduler` 的 `IntervalTrigger` / `CronTrigger` 派生；`validate_schedule` 的 mode/interval/times 校验 | 3、7 |
| 2 时间点格式校验 | `parse_hhmm` / `format_hhmm`（严格正则，不用 `strptime`）；`times` 去重升序；naive 本地时区 | 1、2、3 |
| 3 运行期启停 | `apply()` 以 `enabled` 为输入的统一路径；job id 确定性派生保证唯一；`BackgroundScheduler` 常驻；停止不触碰 `JobRunner` | 7、9 |
| 4 配置持久化 | `config.py::write_schedule_section`：原始 YAML 局部替换 + 临时文件 + `.bak` + `os.replace` + 失败清理 | 4、5、6 |
| 5 Web 查看与修改 | `GET/PUT /api/schedule`；`_read_json_object`（Content-Length、64 KiB 上限）；`INDEX_HTML` 定时卡片；错误就地展示不回填 | 15、16 |
| 6 下次执行与上次结果 | `DigestScheduler.next_run_at()` 取最早；服务端生成 `next_run_text` / `last_run_text`；`LastRunRecord` | 11、13 |
| 7 共享单任务状态 | `JobRunner._begin()` 单一闸门；`trigger_async`（手动 202/409）与 `run_blocking`（定时同步）；跳过计数独立于运行态 | 9、11 |
| 8 单轮失败不中断 | `run_blocking` 全捕获 + 红字日志；`apply()` 先构建后替换 + 回滚 | 8、11、12 |
| 9 数据源选择 | `pipelines` 分派表；`source` 校验含 `qq_uin` 跨字段规则；手动与定时同源 | 3、10 |
| 10 兼容既有配置与 CLI | `AppConfig.schedule_raw`（不解析）；`serve` 路径不变；`--with-digest` 由 `DigestScheduler` 接管；写回不动既有键 | 5、17 |
| 11 错过执行窗口 | `misfire_grace_time=max(1, n)`、`coalesce=True`；`EVENT_JOB_MISSED` 日志；纯函数 `catch_up_due` | 7、14 |

## 待评审的设计取舍汇总

按影响面从大到小，评审时可直接推翻任意一条：

1. **D6 `serve` 不读 `schedule` 段落**：用户如果在 `config.yaml` 里配了 `mode: daily` 然后运行 `serve`，会得到 interval 行为（只多一行启动提示）。替代方案是让 `serve` 也走 `DigestScheduler`，但那会把「不在范围内」的老路径一起改掉。
2. **D7 `onebot serve --with-digest` 的 job id 改名并接管**：行为等价、且顺带修掉「定时与手动可并发覆盖 `latest.md`」的既有缺陷，但 job id 从 `onebot-digest` 变为 `sched-digest:interval`。
3. **需求 9.7 带来的按钮行为变化**：手动「开始总结」将跟随 `schedule.source`。若用户把数据源设为 `local`，按钮会走本地解密扫库（需要 QQ 在线、需要取密钥），耗时与前置条件都变了。UI 上以按钮旁小字提示当前数据源缓解。
4. **D8 `misfire_grace_seconds = 0` 抬到 1 秒**：受 APScheduler 参数约束。另一种做法是把 0 解释为「不限（`misfire_grace_time=None`）」，但那与需求 11.3 的「超过则跳过」相反，故不采用。
5. **D9 每 30 秒轻量轮询 `/api/schedule`**：与现有「不再定时整页 refresh」的取向有张力，只更新定时卡片的只读字段。若不要轮询，「上次执行结果」需手动点刷新才更新。
6. **`catch_up` 在 `interval` 模式下的含义**：本设计约定为「启动后立刻跑一轮」。若认为该字段只应对 `daily` 生效，改成恒为假即可。
7. **PUT 支持部分字段提交**：缺失字段沿用已持久化的取值。若希望 PUT 是严格全量替换，需要 UI 始终回传完整表单。
8. **`schedule` 段落写坏时的宽容加载**：本设计选择「用默认停止配置继续启动 + 暴露错误」，而不是启动失败。若更希望「配置有误就拒绝启动」，改 Loader 的失败分支即可。
