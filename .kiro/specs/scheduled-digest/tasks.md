# 实施计划：定时总结（scheduled-digest）

## 概览

实现语言沿用项目现状：**Python 3.10+**（design.md 的组件签名已是 Python，无需再选语言）。

落地顺序按依赖与「每步都能跑测试」组织：

1. 测试设施（pytest + hypothesis，项目此前无测试）
2. `schedule.py` 纯函数层（时间点解析/格式化 → 校验器 → 格式化器 → Loader）
3. `config.py` 的 ConfigWriter（写回能力，此前只读）
4. `jobs.py` 的 JobRunner（单飞闸门，从 `web.py` 收敛）
5. `schedule.py` 的 DigestScheduler（触发器注册/重建 → 下次执行时间/补跑/错过日志）
6. `web.py` 的 API → UI 卡片
7. `__main__.py` 装配 → 示例配置与文档 → 回归核对

约定：

- 任务只做 design.md 已确定的事，包含末尾「待评审的设计取舍汇总」全部 8 条（D6 `serve` 不读 `schedule`、D7 job id 改名接管、9.7 按钮跟随数据源、D8 misfire 抬到 1 秒、D9 30 秒轻量轮询、`catch_up` 在 interval 模式即启动跑一轮、PUT 支持部分字段、段落写坏时宽容加载）。不新增设计决策。
- 运行期依赖不变（`requirements.txt` 保持 6 个包），测试依赖单独放 `requirements-dev.txt`。
- 属性测试统一 `@settings(max_examples=200, deadline=None)`，注释标注格式 `# Feature: scheduled-digest, Property N: <属性标题>`。
- 测试不接触真实 QQ 库、不调 Ollama、不写项目内 `data/`：配置走 `tmp_path`，流水线一律注入假实现，HTTP 用 `cfg.web.port = 0` 起服务再取实际端口。

---

## 任务

- [x] 1. 建立测试设施与依赖清单

  - [x] 1.1 创建 requirements-dev.txt、pytest.ini 与 tests/ 目录
    - 新建 `requirements-dev.txt`：`pytest>=8.0`、`hypothesis>=6.100`（版本下界写法与 `requirements.txt` 一致）
    - **不改动 `requirements.txt`**：运行期依赖保持 cryptography / pyyaml / httpx / apscheduler / rich / websockets 六个
    - 新建 `pytest.ini`：`[pytest]` + `testpaths = tests`；不引入 `pyproject.toml` / `setup.cfg`
    - 新建 `tests/` 目录，文件布局照 design.md「测试策略」一节的清单
    - _需求: —（design.md「测试策略 → 现状与新增设施」）_
    - _属性: —（属性 1–17 的运行前提）_

  - [x] 1.2 创建 tests/conftest.py：共用夹具与 hypothesis 生成器
    - `write_config(tmp_path, mapping) -> Path`：把 dict 写成 YAML 文件并返回路径，供 `load_config(path)` 读
    - `fake_pipelines(...)`：产出 `{"onebot": fn, "local": fn}` 形态的假流水线映射，可配置返回报告路径、抛指定异常、记录调用次数与并发峰值、阻塞到给定 `threading.Event`（供并发属性用）
    - 生成器 `hhmm_strings()`：严格两位 `HH:MM`（由 `st.integers(0,23)` 与 `st.integers(0,59)` 组合，不用自由文本）
    - 生成器 `invalid_sections()`：`st.recursive` 构造任意 JSON 可表达值，覆盖 `None`、标量、列表、嵌套字典、含 `None` 的列表、空串、含空格与全角冒号的字符串
    - 生成器 `yaml_dicts()`：YAML 可表达且**不含 `schedule` 键**的字典，包含 `scan_interval_minutes`、`onebot.digest_interval_minutes`、数字型字符串（如 `"123456789"`）与中文字符串
    - `freeze_now` 辅助：返回固定参照 `datetime`，供 `next_run_at()` / `catch_up_due()` 用例注入
    - _需求: —（design.md「测试策略 → 属性测试约定」）_
    - _属性: —（属性 1–17 的运行前提）_

- [ ] 2. schedule.py 纯函数层：时间点、校验、格式化与加载

  - [~] 2.1 新建 qq_digest/schedule.py，实现 ScheduleConfig 与时间点解析/格式化
    - `ScheduleConfig`：`@dataclass(frozen=True)`，字段与默认值照 design.md「数据模型」：`enabled=False`、`mode="interval"`、`interval_minutes=60`、`times: tuple[dt_time, ...] = ()`、`source="onebot"`、`misfire_grace_seconds=300`、`catch_up=False`
    - 常量：`MODES = ("interval", "daily")`、`SOURCES = ("onebot", "local")`、`DEFAULT_INTERVAL_MINUTES = 60`、`DEFAULT_MISFIRE_GRACE_SECONDS = 300`
    - `_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")`；`parse_hhmm(text) -> dt_time | None`（不合法返回 `None`，不抛异常，**不用 `datetime.strptime`**，避免接受 `"9:00"` / `"09:0"`）；`format_hhmm(value) -> str`（两位补零）
    - 时间一律 naive `datetime.time`，`second == microsecond == 0`
    - 本任务不 import apscheduler，保证纯函数层可单独导入
    - _需求: 2.1, 2.3, 2.5_
    - _属性: 1_

  - [ ]* 2.2 写属性测试：时间点解析与格式化双向往返
    - **属性 1：时间点解析与格式化双向往返一致**
    - 文件 `tests/test_schedule_time.py`；用 hypothesis 实现，双向各一组断言在同一个测试内：`format_hhmm(parse_hhmm(s)) == s`（s 由 `hhmm_strings()` 生成）与 `parse_hhmm(format_hhmm(t)) == t`（t 由 `st.integers(0,23)` × `st.integers(0,59)` 构造）
    - 注释标注 `# Feature: scheduled-digest, Property 1: 时间点解析与格式化双向往返一致`
    - `@settings(max_examples=200, deadline=None)`
    - _需求: 2.1, 2.5, 2.6_
    - _属性: 1_

  - [~] 2.3 实现 validate_schedule（ScheduleValidator）
    - 签名 `validate_schedule(raw, *, qq_uin: str, fallback_interval_minutes: int = DEFAULT_INTERVAL_MINUTES) -> tuple[ScheduleConfig | None, dict[str, str]]`；对任意输入都不抛异常，返回 `(配置, {})` 或 `(None, 逐字段错误)`
    - 错误信息逐字照 design.md「字段错误信息表」11 行，键名即 HTTP 400 响应体 `errors` 的键
    - 校验顺序：类型 → 取值范围 → 跨字段（`source == "local"` 且 `qq_uin == ""`）；**不短路**，一次收齐全部错误
    - `times` 解析后 `tuple(sorted(set(...)))` 去重升序
    - `mode == "interval"` 时只校验 `times` 类型不校验其取值范围；`mode == "daily"` 时不校验 `interval_minutes` 下界；被忽略的一半原样保留
    - 布尔字段只接受真正的 `bool`，不接受 `"true"` / `1`
    - 缺失字段补默认值，`interval_minutes` 缺失时取 `fallback_interval_minutes`
    - _需求: 1.1, 1.4, 1.5, 1.6, 2.1, 2.2, 2.4, 2.7, 9.1, 9.4, 9.5, 11.1, 11.7_
    - _属性: 2, 3_

  - [ ]* 2.4 写属性测试：时间点集合规范化
    - **属性 2：时间点集合被规范化为去重升序序列**
    - 文件 `tests/test_schedule_time.py`；生成器 `st.lists(hhmm_strings(), min_size=1, max_size=12)`（允许重复与任意顺序），断言 `set(cfg.times) == {parse_hhmm(s) for s in raw}` 且 `cfg.times` 严格单调递增、长度等于去重后元素个数
    - 注释标注 `# Feature: scheduled-digest, Property 2: 时间点集合被规范化为去重升序序列`
    - `@settings(max_examples=200, deadline=None)`
    - _需求: 2.4_
    - _属性: 2_

  - [ ]* 2.5 写属性测试：校验器不抛异常且错误可定位
    - **属性 3：校验器对任意输入都不抛异常，且拒绝时给出可定位的中文信息**
    - 文件 `tests/test_schedule_validate.py`；生成器 `invalid_sections()`（conftest）覆盖任意 JSON 值，另用定向生成器覆盖非法 `mode` / 非法 `source` / 非法 `HH:MM` 原文 / `interval_minutes < 1` / `misfire_grace_seconds < 0` / `times` 非字符串列表 / `daily` 空 `times` / `local` + 空 `qq_uin`
    - 断言：始终返回二元组不抛异常；结果非此即彼（`(配置, {})` 或 `(None, 非空错误字典)`）；`mode` / `source` 错误信息含全部合法取值；非法时间点信息含原文；各字段文案与需求规定一致
    - 注释标注 `# Feature: scheduled-digest, Property 3: 校验器对任意输入都不抛异常，且拒绝时给出可定位的中文信息`
    - `@settings(max_examples=200, deadline=None)`
    - _需求: 1.4, 1.5, 1.6, 2.2, 2.7, 9.4, 9.5, 11.7_
    - _属性: 3_

  - [~] 2.6 实现 to_yaml_section 与 to_api_payload（ScheduleFormatter）
    - `to_yaml_section(cfg) -> dict[str, Any]`：只输出 `bool` / `int` / `str` / `list[str]`，`times` 经 `format_hhmm` 转字符串；不出现 `datetime.time` 与 `Path`
    - 键顺序固定 `enabled, mode, interval_minutes, times, source, misfire_grace_seconds, catch_up`，配合后续 `yaml.safe_dump(sort_keys=False)`
    - `to_api_payload(cfg)` 与 `to_yaml_section` 同形（可为同一实现的别名），保证表单字段名 / JSON 键 / YAML 键三者一致
    - _需求: 2.5, 4.1_
    - _属性: 1, 4_

  - [~] 2.7 扩展 AppConfig.schedule_raw 并实现 ScheduleConfigLoader
    - `config.py`：`AppConfig` 新增 `schedule_raw: Any = None`；`load_config` 只加一行 `schedule_raw=raw.get("schedule")`，**不解析不校验**（保持 `config.py` 零兄弟依赖，`scripts/probe_*.py` 不被拖入 apscheduler）
    - `schedule.py`：`load_schedule(raw, *, qq_uin, fallback_interval_minutes) -> tuple[ScheduleConfig, dict[str, str]]`，宽容加载：`raw is None` → 默认配置 + 空错误；校验失败 → 同一份默认配置 + 错误字典，且 `enabled` 强制为 `False`
    - `load_schedule_from_app(cfg: AppConfig)`：填入 `cfg.qq_uin` 与 `cfg.onebot.digest_interval_minutes` 后委托 `load_schedule`
    - 与 PUT 共用 `validate_schedule`，只有失败分支处理不同
    - 校验失败时用 `ui.console` 打一行红字（错误内容同时供 `GET /api/schedule` 的 `config_errors`）
    - _需求: 10.1, 10.2, 10.3_
    - _属性: 17_

  - [ ]* 2.8 写属性测试：无 schedule 段落时的默认值与既有配置语义
    - **属性 17：无 schedule 段落时的默认值与既有配置语义**
    - 文件 `tests/test_config_compat.py`；生成器 `yaml_dicts()`（conftest）+ `write_config` 夹具；断言缺段落时 `enabled=False`、`mode="interval"`、`source="onebot"`、`misfire_grace_seconds=300`、`interval_minutes == onebot.digest_interval_minutes`；加/不加合法 `schedule` 段落时 `load_config` 其余字段完全相同；`monkeypatch.setenv("DIGEST_INTERVAL_MINUTES", ...)` 在两种情形下都覆盖 `scan_interval_minutes`
    - 注释标注 `# Feature: scheduled-digest, Property 17: 无 schedule 段落时的默认值与既有配置语义`
    - `@settings(max_examples=200, deadline=None)`
    - _需求: 10.1, 10.2, 10.3, 11.1_
    - _属性: 17_

  - [ ]* 2.9 写示例测试：模式/数据源常量与固定文案
    - 文件 `tests/test_schedule_validate.py`，单例断言（不做属性测试，行为不随输入变化）
    - 1.1：`MODES == ("interval", "daily")`，两种模式各能通过校验一次
    - 1.6：`daily` + 空 `times` 的错误文案为「daily 模式至少需要一个时间点」
    - 2.3：`parse_hhmm` 结果 `tzinfo is None`，校验器不给时间点附加时区
    - 9.1：`SOURCES == ("onebot", "local")`
    - _需求: 1.1, 1.6, 2.3, 9.1_
    - _属性: —（design.md 测试策略归为示例测试）_

- [~] 3. 检查点 — 纯函数层测试全绿
  - 确保所有测试通过，有疑问就问用户。

- [ ] 4. config.py 的 ConfigWriter：写回 config.yaml

  - [~] 4.1 实现 write_schedule_section 与 ConfigWriteError
    - `config.py` 新增 `class ConfigWriteError(RuntimeError)`、模块级 `_write_lock = threading.Lock()`、`write_schedule_section(section: dict[str, Any], *, path: Path | None = None) -> Path`
    - 接口只收**纯 dict**，不认识 `ScheduleConfig`（避免反向依赖）
    - 流程：加锁 → 读文本 → `yaml.safe_load` 得 raw（顶层非 mapping 直接报错）→ `raw["schedule"] = section` → 写同目录 `.tmp`（`flush` + `os.fsync`）→ `shutil.copy2` 备份 → `os.replace` 原子替换
    - 备份路径用 `path.with_name(path.name + ".bak")`（**不能用 `with_suffix(".bak")`**，那会得到 `config.bak`）
    - 序列化参数 `yaml.safe_dump(raw, allow_unicode=True, sort_keys=False, default_flow_style=False)`
    - 绝不从 `AppConfig` 反向生成 YAML（`scan_interval_minutes` 可能已被环境变量覆盖、`PathsConfig` 已是绝对 `Path`）
    - 文件不存在：`raw = {}`，跳过备份，写出只含 `schedule` 段落的新文件
    - 任一步异常：删除 `.tmp`、原文件不动，抛 `ConfigWriteError("写回 config.yaml 失败：{原因}")`
    - 返回值：有备份时返回 `.bak` 路径，无备份时返回目标文件路径
    - _需求: 4.1, 4.2, 4.3, 4.4, 4.5, 4.7, 10.8_
    - _属性: 4, 5, 6_

  - [ ]* 4.2 补 schedule_configs() 生成器并写属性测试：写盘读回等价
    - 先在 `tests/conftest.py` 增加生成器 `schedule_configs()`：产出合法 `ScheduleConfig`（`times` 由 `hhmm_strings()` 列表解析后去重升序，`mode`/`source` 从常量取样，`interval_minutes >= 1`，`misfire_grace_seconds >= 0`）
    - **属性 4：ScheduleConfig 写入 config.yaml 后读回等价**
    - 文件 `tests/test_config_writer.py`；链路 `to_yaml_section` → `write_schedule_section(path=tmp_path/"config.yaml")` → `load_config(path)` → `load_schedule_from_app`，断言得到的 `ScheduleConfig` 与写入对象相等
    - 注释标注 `# Feature: scheduled-digest, Property 4: ScheduleConfig 写入 config.yaml 后读回等价`
    - `@settings(max_examples=200, deadline=None)`
    - _需求: 4.1, 4.6_
    - _属性: 4_

  - [ ]* 4.3 写属性测试：写回只改动 schedule 段落
    - **属性 5：写回只改动 schedule 段落**
    - 文件 `tests/test_config_writer.py`；生成器 `yaml_dicts()` × `schedule_configs()`；先把 `other` 写成 `config.yaml`，再写入配置，重新 `yaml.safe_load` 后逐键比较除 `schedule` 外全部取值（含 `scan_interval_minutes`、`onebot.digest_interval_minutes`、数字型字符串、中文值）
    - 注释标注 `# Feature: scheduled-digest, Property 5: 写回只改动 schedule 段落`
    - `@settings(max_examples=200, deadline=None)`
    - _需求: 4.2, 10.8_
    - _属性: 5_

  - [ ]* 4.4 写属性测试：写盘失败时原文件不变
    - **属性 6：写盘失败时原文件保持不变**
    - 文件 `tests/test_config_writer.py`；生成器 `st.sampled_from(("dump", "write_tmp", "backup", "replace"))` × `schedule_configs()`，用 `monkeypatch` 在对应注入点抛异常
    - 断言：抛 `ConfigWriteError` 且信息含中文原因；`config.yaml` 字节内容与调用前完全一致；目录内无残留 `.tmp`
    - 注释标注 `# Feature: scheduled-digest, Property 6: 写盘失败时原文件保持不变`
    - `@settings(max_examples=200, deadline=None)`
    - _需求: 4.5_
    - _属性: 6_

  - [ ]* 4.5 写示例测试：原子替换、备份与新建文件
    - 文件 `tests/test_config_writer.py`，单例断言
    - 4.3：写入过程中确实创建过同目录临时文件且最终由 `os.replace` 落地（可 monkeypatch `os.replace` 记录调用参数）
    - 4.4：备份文件名恰为 `config.yaml.bak`，内容等于写入前的原文件字节
    - 4.7：目标文件不存在时创建成功，且新文件只含 `schedule` 顶层键
    - _需求: 4.3, 4.4, 4.7_
    - _属性: —（design.md 测试策略归为示例测试）_

- [ ] 5. jobs.py 的 JobRunner：统一单飞闸门

  - [~] 5.1 新建 qq_digest/jobs.py，实现 LastRunRecord、JobRunner 与 get_runner
    - `LastRunRecord`：`@dataclass(frozen=True)`，字段 `finished_at`（`%Y-%m-%d %H:%M:%S` 本地时区）、`trigger`、`source`、`ok`、`report`、`error`
    - `JobRunner.__init__(cfg, *, pipelines=None)`：默认 `{"onebot": run_onebot_once, "local": run_once}`，测试可注入假实现
    - `_begin(trigger, source) -> bool`：在 `_lock` 内检查 `state == "running"`，是则返回 `False`；否则原子写入 `running` + 触发来源 + `started_at`
    - `trigger_async(*, source, trigger="manual")`：过闸门后起 daemon 线程（沿用现有 `_start_digest_job` 的写法），返回 `{"ok": True}` 或 `{"ok": False, "error": "已有总结任务进行中"}`
    - `run_blocking(*, source, trigger="scheduled")`：在调用线程内同步跑完整轮（D5），闸门被占则返回 `None` 并记一次跳过
    - 跳过只更新 `_skipped_count` / `_last_skipped_at` / `_last_skipped_reason = "跳过（已有任务进行中）"`，**不碰** `state` / `message` / `started_at`
    - 全捕获 `try/except Exception`：写 `state="error"` + `LastRunRecord(ok=False, error=str(e))` + `console.print(f"[red]{定时|手动}总结失败：{e}[/red]")`，然后正常返回（异常不回抛给调度库）；`KeyboardInterrupt` / `SystemExit` 不吞
    - `snapshot()`：结构照 design.md「JobRunner 状态快照」——`job` 子对象保留现有六个键（`state`/`message`/`started_at`/`finished_at`/`report`/`error`）并**追加** `trigger` / `source`，同级给出 `last_run` / `skipped` / `last_skipped_at` / `last_skipped_reason`
    - `get_runner(cfg)`：进程级单例，首次用 `cfg` 构造，后续忽略 `cfg`
    - 数据源分派 `pipelines[source](cfg)`，手动与定时共用同一张表
    - _需求: 6.3, 7.2, 7.3, 7.4, 7.5, 8.1, 8.3, 8.5, 9.2, 9.3, 9.7_
    - _属性: 9, 10, 11_

  - [ ]* 5.2 写属性测试：数据源分派与触发来源无关
    - **属性 10：数据源分派与触发来源无关**
    - 文件 `tests/test_jobs.py`；生成器 `st.sampled_from(SOURCES)` × `st.sampled_from(("manual", "scheduled"))`，流水线用 conftest 的 `fake_pipelines()` 计数
    - 断言：只有 `source` 映射的那一个函数被调用恰好一次，另一个调用次数为 0（`manual` 用 `trigger_async` 并 `join` 线程，`scheduled` 用 `run_blocking`）
    - 注释标注 `# Feature: scheduled-digest, Property 10: 数据源分派与触发来源无关`
    - `@settings(max_examples=200, deadline=None)`
    - _需求: 9.2, 9.3, 9.7_
    - _属性: 10_

  - [ ]* 5.3 写属性测试：轮次记录自洽且反映最后一轮
    - **属性 11：轮次记录自洽且始终反映最后一轮**
    - 文件 `tests/test_jobs.py`；生成器为结果序列 `st.lists(st.one_of(报告路径, 异常消息), min_size=1, max_size=8)`，由 `fake_pipelines()` 依次返回/抛出
    - 断言：每轮结束后 `LastRunRecord` 与该轮结果一致（`ok=True` → `report` 非空、`error` 为空、`state == "done"`；`ok=False` → `error` 含异常消息原文、`state == "error"`）；`trigger`/`source` 等于发起取值；一次成功后记录中不再含先前失败信息
    - 注释标注 `# Feature: scheduled-digest, Property 11: 轮次记录自洽且始终反映最后一轮`
    - `@settings(max_examples=200, deadline=None)`
    - _需求: 6.3, 7.5, 8.1, 8.5_
    - _属性: 11_

  - [ ]* 5.4 写示例测试：失败日志输出
    - 文件 `tests/test_jobs.py`，单例断言
    - 8.3：一轮失败后控制台输出一行含错误信息的日志（用 `capsys` 或注入 `console`），且 `run_blocking` 正常返回未抛异常
    - _需求: 8.3_
    - _属性: —（design.md 测试策略归为示例测试）_

- [~] 6. 检查点 — 写回与闸门测试全绿
  - 确保所有测试通过，有疑问就问用户。

- [ ] 7. DigestScheduler：触发器注册、重建与启停

  - [~] 7.1 在 schedule.py 实现 SchedulerError 与 DigestScheduler
    - `JOB_PREFIX = "sched-digest:"`；`class SchedulerError(RuntimeError)`
    - `DigestScheduler(cfg, *, fire: Callable[[str], None], errors=None)`：`fire` 注入（如 `lambda source: runner.run_blocking(source=source)`），本类**不 import jobs.py**
    - `start()` / `shutdown()` / `running` 属性；内部持 `BackgroundScheduler` 与一把 `threading.RLock`
    - job id 确定性派生：`interval` → `sched-digest:interval`；`daily` → `sched-digest:daily:{HH:MM}`（时间点用 `format_hhmm` 规范形式），唯一性由命名保证
    - `apply(cfg)` 按 design.md 流程图：先按新配置生成 desired 规格并**构造完所有 Trigger 对象** → 移除全部 `sched-digest:` 前缀 job → 逐个 `add_job(replace_existing=True)` → 失败时按 `self._applied` 重建旧 job 并抛 `SchedulerError("注册定时触发器失败：{原因}")`
    - `add_job` 参数映射：`coalesce=True`、`max_instances=1`、`misfire_grace_time=max(1, cfg.misfire_grace_seconds)`（D8）、不传 `timezone`（用库默认本地时区）
    - `enabled=False` 时 desired 为空列表（移除全部摘要触发器），底层 `BackgroundScheduler` 保持运行；启停与幂等由此自然成立
    - 停止只移除触发器，**不接触 JobRunner 状态**
    - _需求: 1.2, 1.3, 1.7, 3.1, 3.2, 3.3, 3.5, 3.6, 3.7, 7.1, 8.4, 11.2, 11.4_
    - _属性: 7, 8_

  - [ ]* 7.2 写属性测试：触发器集合等于配置派生的期望集合
    - **属性 7：触发器集合始终等于配置派生出的期望集合（含幂等与唯一性）**
    - 文件 `tests/test_scheduler.py`；生成器 `st.lists(schedule_configs(), min_size=1, max_size=5)` 依次 `apply`，再对最后一份配置重复 `apply` 一次
    - 断言：job id 集合恰等于期望集合（停用为空集 / `{"sched-digest:interval"}` / `{f"sched-digest:daily:{t}"}`）；无重复 id；每个 job 的 `coalesce is True`、`max_instances == 1`、绑定的 source 等于配置 `source`；重复 `apply` 不改变集合与触发参数
    - 注释标注 `# Feature: scheduled-digest, Property 7: 触发器集合始终等于配置派生出的期望集合`
    - `@settings(max_examples=200, deadline=None)`
    - _需求: 1.2, 1.3, 1.7, 3.1, 3.2, 3.3, 3.5, 3.6, 3.7, 11.4_
    - _属性: 7_

  - [ ]* 7.3 写属性测试：注册失败时先前计划不变
    - **属性 8：注册失败时先前的触发计划不变**
    - 文件 `tests/test_scheduler.py`；先 `apply` 一份合法配置，再用 `monkeypatch` 让底层 `add_job` 在第 k 次抛异常后 `apply` 后续配置
    - 断言：抛 `SchedulerError` 且信息含中文原因；job id 集合、各自触发参数与 `next_run_time` 与失败前完全一致
    - 注释标注 `# Feature: scheduled-digest, Property 8: 注册失败时先前的触发计划不变`
    - `@settings(max_examples=200, deadline=None)`
    - _需求: 8.4_
    - _属性: 8_

  - [ ]* 7.4 写属性测试：单飞闸门与跳过语义
    - **属性 9：单飞闸门与跳过语义**
    - 文件 `tests/test_jobs.py`（该属性含调度侧子句，需 DigestScheduler 就位后才能一次写完，故排在本阶段）
    - 生成器 `st.lists(st.sampled_from(("manual", "scheduled")), min_size=2, max_size=16)`；流水线用 `fake_pipelines()` 的阻塞模式统计并发峰值
    - 断言：并发执行数峰值为 1；被拒 `manual` 返回 `{"ok": False, "error": "已有总结任务进行中"}`；被拒 `scheduled` 使跳过计数加一且原因为「跳过（已有任务进行中）」；被拒期间运行中轮次的 `state`/`message`/`started_at` 不变，摘要 job 的 id 集合与 `next_run_time` 不变
    - 注释标注 `# Feature: scheduled-digest, Property 9: 单飞闸门与跳过语义`
    - `@settings(max_examples=200, deadline=None)`
    - _需求: 7.2, 7.3, 7.4, 7.6_
    - _属性: 9_

  - [ ]* 7.5 写属性测试：失败不影响后续调度
    - **属性 12：失败不影响后续调度**
    - 文件 `tests/test_scheduler.py`；生成器 `st.integers(min_value=1, max_value=10)` 作为连续失败次数 N，流水线前 N 次抛异常、第 N+1 次成功
    - 断言：每次失败后摘要 job 的 id 集合不变；第 N+1 次触发仍调用流水线
    - 注释标注 `# Feature: scheduled-digest, Property 12: 失败不影响后续调度`
    - `@settings(max_examples=200, deadline=None)`
    - _需求: 8.2_
    - _属性: 12_

  - [ ]* 7.6 写示例测试：停止调度不打断在跑的轮次
    - 文件 `tests/test_jobs.py`，单例断言
    - 3.4：一轮 `run_blocking` 在后台线程阻塞中时 `apply(enabled=False)`，断言该轮仍跑到结束并写入 `LastRunRecord`，且摘要 job 集合已清空
    - _需求: 3.4_
    - _属性: —（design.md 测试策略归为示例测试）_

- [ ] 8. 下次执行时间、补跑与错过窗口处理

  - [~] 8.1 实现 next_run_at() 与 DigestScheduler.snapshot()
    - `next_run_at()`：取所有摘要 job 中最早的非空 `next_run_time`；未启用返回 `None`
    - `snapshot()`：返回 `config`（`to_api_payload`）、`running`、`next_run_at`、`next_run_text`、`config_errors`
    - 文案在 Python 侧生成：启用时 `strftime("%Y-%m-%d %H:%M:%S")`，未启用时 `未启用`
    - _需求: 6.1, 6.2, 6.6, 6.7_
    - _属性: 13_

  - [ ]* 8.2 写属性测试：下次执行时间取最早计划时刻
    - **属性 13：下次执行时间取最早的计划时刻且格式固定**
    - 文件 `tests/test_scheduler.py`；生成器为「启用的合法配置」（`schedule_configs()` 过滤 `enabled=True`）× `st.datetimes()` 参照时刻（用 conftest 的 `freeze_now` 注入）
    - 断言：结果等于按配置独立算出的、严格晚于参照时刻的最早计划时刻（`daily` 多时间点取各自下一次出现的最小者，含跨午夜）；格式化结果匹配 `^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$`
    - 注释标注 `# Feature: scheduled-digest, Property 13: 下次执行时间取最早的计划时刻且格式固定`
    - `@settings(max_examples=200, deadline=None)`
    - _需求: 6.1, 6.6, 6.7_
    - _属性: 13_

  - [~] 8.3 实现 catch_up_due() 纯函数并接入 start()
    - `catch_up_due(cfg: ScheduleConfig, now: datetime) -> bool`：`catch_up` 为假恒返回 `False`
    - `daily`：取每个时间点在 `now` 之前最近一次的出现（今天已过则今天、否则昨天），若其中最晚者与 `now` 的间隔 `<= misfire_grace_seconds` 则 `True`
    - `interval`：按 design.md 约定（`catch_up=True` 即启动后立刻跑一轮，等价于现有 `--run-immediately` / `--digest-now` 语义）
    - `start()` 中命中则经 `fire` 发起一轮，且走不阻塞启动的路径
    - _需求: 11.5, 11.6_
    - _属性: 14_

  - [ ]* 8.4 写属性测试：补跑判定只在「刚错过」时为真
    - **属性 14：补跑判定只在「刚错过」时为真**
    - 文件 `tests/test_scheduler.py`；生成器 `schedule_configs()` × `st.datetimes()`
    - 断言：`catch_up` 为假时恒为假；`catch_up` 为真且 `daily` 时，结果为真当且仅当 `now` 与「各时间点在 `now` 之前最近一次出现中的最晚者」的间隔不超过 `misfire_grace_seconds` 秒
    - 注释标注 `# Feature: scheduled-digest, Property 14: 补跑判定只在「刚错过」时为真`
    - `@settings(max_examples=200, deadline=None)`
    - _需求: 11.5, 11.6_
    - _属性: 14_

  - [~] 8.5 注册 EVENT_JOB_MISSED 监听器输出错过日志
    - 用 APScheduler 的事件机制（不自己算延迟），回调打印 `[yellow]已跳过（错过执行窗口）[/yellow] {job_id} 计划时刻 {scheduled_run_time}`
    - _需求: 11.3_
    - _属性: —（design.md 明确不对库自身的错过判定做属性测试）_

  - [ ]* 8.6 写集成/示例测试：misfire 参数映射与错过日志
    - 文件 `tests/test_scheduler.py`，单例断言，不做真实时钟等待
    - 11.2（集成 1 例）：只断言 `job.misfire_grace_time == max(1, cfg.misfire_grace_seconds)`，含 `misfire_grace_seconds == 0` 抬到 1 的用例
    - 11.3：手动向 scheduler 派发一个 `EVENT_JOB_MISSED` 事件，断言输出含「已跳过（错过执行窗口）」
    - _需求: 11.2, 11.3_
    - _属性: —（design.md 测试策略归为集成/示例测试）_

- [~] 9. 检查点 — 调度层测试全绿
  - 确保所有测试通过，有疑问就问用户。

- [ ] 10. Web API：/api/schedule 与既有端点重构

  - [~] 10.1 实现请求体读取与 do_PUT 路由
    - `MAX_BODY_BYTES = 64 * 1024`；`Handler._read_json_object() -> tuple[dict | None, str | None]`
    - `Content-Length` 缺失或非整数 → `请求体必须是 JSON 对象`；超过上限 → `请求体过大（上限 64 KiB）` 且**不读体**、响应后置 `self.close_connection = True`
    - 恰好读 `Content-Length` 个字节（不用 `self.rfile.read()`）；UTF-8 解码失败 / `json.loads` 失败 / 结果非 `dict` → `请求体必须是 JSON 对象`
    - 新增 `do_PUT`：`urlparse(self.path).path == "/api/schedule"` 分派，其余 404，沿用现有 `_json` / `_send`
    - _需求: 5.5_
    - _属性: 16_

  - [~] 10.2 实现 _schedule_payload 与 GET /api/schedule
    - 响应体字段照 design.md「Web API」示例：`config`、`running`、`next_run_at`、`next_run_text`、`last_run`、`last_run_text`、`last_skipped_at`、`last_skipped_reason`、`config_errors`、`config_path`、`job`
    - 文案全部在 Python 侧生成：`未启用`、`暂无记录`、`定时` / `手动`、`成功` / `失败`；`last_run` 为 `null` 表示尚无记录
    - `do_GET` 增加 `/api/schedule` 分支
    - _需求: 5.2, 6.1, 6.2, 6.4, 6.5_
    - _属性: 15_

  - [~] 10.3 实现 PUT /api/schedule 处理链
    - 顺序：读体 → 解析 JSON → **与已持久化配置合并**（支持部分字段提交）→ `validate_schedule` → `write_schedule_section` → `scheduler.apply()` → 返回快照
    - 状态码：200（含按新配置算出的 `next_run_at`）；400 非 JSON 对象 / 请求体过大 / 校验失败（`{"error": "定时设置有误", "errors": {...}}`）；500 `ConfigWriteError` → `写回 config.yaml 失败：{原因}`；500 `SchedulerError` → `注册定时触发器失败：{原因}` 且附 `config_saved: true`
    - 400 时先校验后落盘，磁盘配置与既有触发器都不动；PUT **不返回 409**
    - _需求: 3.7, 5.3, 5.4, 6.6, 8.4_
    - _属性: 15, 16_

  - [~] 10.4 重构 _status_payload / POST /api/digest 并扩展 start_web_server 签名
    - `_status_payload`：`with _job_lock: job = dict(_job)` 改为 `job = runner.snapshot()["job"]`；`job` 字段键名与取值保持不变，新字段只做追加
    - 删除模块级 `_job` / `_job_lock` / `_start_digest_job`
    - `do_POST /api/digest` 改调 `runner.trigger_async(source=scheduler.config.source, trigger="manual")`，路径与 202 / 409 状态码、错误文案「已有总结任务进行中」不变
    - `start_web_server(cfg, *, open_browser=True, background=False, runner=None, scheduler=None)`：新增两个关键字参数，默认 `get_runner(cfg)` 与按 `cfg` 装配的 `DigestScheduler`，保持 `serve_web` 与 `onebot serve --web` 现有调用点可用
    - `serve_web` 退出时 `scheduler.shutdown(wait=False)`
    - _需求: 7.1, 7.4, 9.7, 10.7_
    - _属性: 9, 10_

  - [ ]* 10.5 写属性测试：PUT 合法配置后读回等价
    - **属性 15：PUT 合法配置后读回等价**
    - 文件 `tests/test_web_schedule_api.py`；生成器 `schedule_configs()` → `to_api_payload` 作为请求体；服务用 `cfg.web.port = 0` 起 `ThreadingHTTPServer` 后从 `server.server_address` 取端口，流水线注入假实现
    - 断言：`PUT` 返回 200；随后 `GET /api/schedule` 的 `config` 与提交内容等价（时间点去重升序后比较）；磁盘 `config.yaml` 的 `schedule` 段落等价；响应含非空下次执行时间
    - 注释标注 `# Feature: scheduled-digest, Property 15: PUT 合法配置后读回等价`
    - `@settings(max_examples=200, deadline=None)`
    - _需求: 5.2, 5.3_
    - _属性: 15_

  - [ ]* 10.6 写属性测试：非法请求体一律 400 且不落盘
    - **属性 16：非法请求体一律 400 且不落盘**
    - 文件 `tests/test_web_schedule_api.py`；生成器 `st.one_of(st.binary(), JSON 标量与数组, invalid_sections())`
    - 断言：一律 400（绝不 500、无未处理异常）；非 JSON 对象时错误为「请求体必须是 JSON 对象」；校验失败时含非空逐字段 `errors`；两种情形下 `config.yaml` 字节内容与已注册 job id 集合都不变
    - 注释标注 `# Feature: scheduled-digest, Property 16: 非法请求体一律 400 且不落盘`
    - `@settings(max_examples=200, deadline=None)`
    - _需求: 5.4, 5.5_
    - _属性: 16_

  - [ ]* 10.7 写示例/冒烟测试：监听地址与只读文案
    - 文件 `tests/test_web_schedule_api.py`，单例断言
    - 5.7（冒烟 1 例）：`server.server_address[0] == cfg.web.host`
    - 6.2：未启用时 `next_run_text == "未启用"`
    - 6.4：`last_run_text` 含结束时间、触发来源（`定时` / `手动`）与结果（`成功` / `失败`，成功时附报告路径）
    - 6.5：尚无记录时 `last_run is None` 且 `last_run_text == "暂无记录"`
    - _需求: 5.7, 6.2, 6.4, 6.5_
    - _属性: —（design.md 测试策略归为示例/冒烟测试）_

- [ ] 11. Web UI：定时设置卡片

  - [~] 11.1 在 INDEX_HTML 插入定时设置卡片与样式
    - 插入位置：统计 `grid` 之后、「时间窗内活跃群」卡片之前；结构与 id 照 design.md 的 HTML 片段（`scheduleCard`、`schedEnabled`、`schedMode` 单选、`fieldInterval`/`schedInterval`、`fieldTimes`/`schedTimes`/`addTimeBtn`、`schedSource`、`schedMisfire`、`schedCatchUp`、`schedSaveBtn`、`schedNext`、`schedLast`、`schedMsg`，以及 `err-{字段名}` 容器）
    - 复用现有 `.card` / `.label` / `.btn` / `.status` 类与 CSS 变量，新增 `.sched-grid` / `.field-err` / `.time-row` 三个小类
    - 高级区内写明「保存会覆盖 config.yaml（注释会丢失），原文件自动备份为 config.yaml.bak」
    - 不引入任何前端库
    - _需求: 5.1, 9.6_
    - _属性: —（DOM 展示，design.md 明确不做属性测试）_

  - [~] 11.2 实现定时卡片的 JS 交互
    - `loadSchedule()`：`GET /api/schedule` 回填表单与只读字段（`#schedNext` / `#schedLast`）、`config_errors` 非空时在卡片顶部显示警告
    - 时间点行编辑：原生 `<input type="time">`，「添加时间点」追加 `.time-row`（带删除按钮），提交时过滤空值；**不在前端限制最少一行**（空列表交后端返回「daily 模式至少需要一个时间点」）
    - 模式切换只切 `#fieldInterval` / `#fieldTimes` 的 `hidden`，不清空另一半的值
    - `saveSchedule()`：`PUT /api/schedule`；捕获 400 后把 `errors` 按 key 写进 `#err-{key}`、`#schedMsg` 显示概要，**不重新 GET、不重置任何输入框**；仅保存成功时用响应体回填表单
    - `schedDirty` 标志：任一输入 `input`/`change` 置真，保存成功置假；每 30 秒轮询 `GET /api/schedule`，只更新 `#schedNext` / `#schedLast` / 警告，`schedDirty` 为真时连回填一并跳过（D9）
    - 所有来自后端的文案经既有 `escapeHtml()` 转义后插入 DOM
    - 不改动现有 `updateJob()` / `pollJob()` / `refresh()` 的既有逻辑
    - _需求: 5.1, 5.3, 5.4, 5.6, 6.1, 6.2, 6.4, 6.5_
    - _属性: —（DOM 交互，design.md 明确不做属性测试）_

  - [~] 11.3 在「开始总结」按钮旁显示当前数据源
    - 因需求 9.7 让手动触发跟随 `schedule.source`，按钮旁加一行小字显示当前数据源（`OneBot 消息库` / `本地解密库`），由 `loadSchedule()` 一并更新
    - _需求: 9.6, 9.7_
    - _属性: —（DOM 展示）_

  - [ ]* 11.4 写示例测试：卡片关键 id 存在
    - 文件 `tests/test_web_schedule_api.py`，单例断言（只断言关键 id 存在，不做 DOM 行为测试）
    - 5.1：`INDEX_HTML` 含 `scheduleCard`、`schedEnabled`、`schedMode`、`schedInterval`、`schedTimes`、`schedSource`
    - 9.6：`schedSource` 选项含 `onebot` 与 `local`
    - _需求: 5.1, 9.6_
    - _属性: —（design.md 测试策略归为示例测试）_

- [ ] 12. CLI 装配

  - [~] 12.1 web 子命令接入 JobRunner 与 DigestScheduler
    - `serve_web` / `web` 路径装配 `get_runner(cfg)` 与 `DigestScheduler(load_schedule_from_app(cfg))`，`fire` 注入 `runner.run_blocking`
    - `schedule.enabled` 为真时随 Web 服务一同 `start()`，退出时 `shutdown(wait=False)`
    - _需求: 10.7_
    - _属性: —（装配，用示例测试覆盖）_

  - [~] 12.2 onebot serve --with-digest 由 DigestScheduler 接管
    - 删除 `_run_onebot` 里的 `digest_job()` 闭包与手写 `BackgroundScheduler`（job id `onebot-digest` 不再出现，D7）
    - 有 `schedule` 段落 → 按段落注册；无段落 → 按 `onebot.digest_interval_minutes` 注册 interval 触发器；`--with-digest` 本身作为启用信号，覆盖 `schedule.enabled=false`
    - `--digest-now` 改为 `runner.trigger_async(source=..., trigger="manual")`
    - `--web` 时 Web、调度器、JobRunner 共用同一份实例（同一个闸门）
    - `finally` 中的 `scheduler.shutdown(wait=False)` 与 `web_server.shutdown()` 行为保持
    - _需求: 10.5, 10.6_
    - _属性: —（装配，用示例测试覆盖）_

  - [~] 12.3 serve 子命令保持原行为并加一行提示
    - `serve` 的 `BlockingScheduler` + job id `digest` + `--interval` 优先级（`--interval` → `DIGEST_INTERVAL_MINUTES` → `scan_interval_minutes`）**完全不改**，不读 `schedule` 段落（D6）
    - 仅在检测到 `config.yaml` 存在 `schedule` 段落时，启动时多打印一行提示，引导改用 `web` / `onebot serve`
    - _需求: 10.4_
    - _属性: —（装配，用示例测试覆盖）_

  - [ ]* 12.4 写示例测试：各启动路径的装配
    - 文件 `tests/test_config_compat.py`，单例断言，不真正起 WS / 不连 NapCat（`monkeypatch` 掉 `serve_onebot` 与 `serve_forever`）
    - 10.4：`serve --interval N` 走 `run_once` 且间隔取 N，`schedule` 段落不影响它
    - 10.5：`onebot serve --with-digest` 且有 `schedule` 段落 → 按段落派生 job 集合
    - 10.6：`onebot serve --with-digest` 且无段落 → 单个 interval job，周期为 `onebot.digest_interval_minutes`
    - 10.7：`web` 且 `schedule.enabled` 为真 → 调度器随 Web 启动
    - _需求: 10.4, 10.5, 10.6, 10.7_
    - _属性: —（design.md 测试策略归为示例测试）_

- [ ] 13. 示例配置、.gitignore 与 README

  - [~] 13.1 config.example.yaml 追加 schedule 段落
    - 内容照 requirements.md 附录 A（含中文注释），键顺序与 `to_yaml_section` 一致
    - 段落顶部注明「本段落可被 Web 控制台改写，改写会丢失本文件的注释」
    - 放在 `web` 段落之后，与现有注释风格一致
    - _需求: 10.1, 11.1_
    - _属性: —（示例配置）_

  - [~] 13.2 .gitignore 追加 config.yaml.bak
    - 追加一行 `config.yaml.bak`（`config.yaml` 本身仍入库，备份文件不入库）
    - _需求: 4.4_
    - _属性: —（构建配置）_

  - [~] 13.3 README 补定时设置说明与配置写回提示
    - 「Web 控制台」一节增加定时设置说明：两种模式、每日时间点、数据源、下次执行时间与上次执行结果
    - 明确提示：保存定时设置会写回 `config.yaml`（注释会丢失），原文件自动备份为 `config.yaml.bak`
    - 「配置说明」表格补 `schedule.*` 各键；说明 `serve` 不读 `schedule` 段落（D6）、手动「开始总结」跟随 `schedule.source`（需求 9.7）
    - _需求: 4.4, 5.1, 9.6, 10.4_
    - _属性: —（文档）_

- [~] 14. 人工验收检查项（**非编码任务，不由编码代理执行**）
  - 需求 5.6：在浏览器里提交非法时间点（如 `09:70`），确认错误就地显示在对应字段下方、且用户已输入的内容未被清空
  - 项目没有前端测试设施（无 Node / 无构建 / 无 jsdom），design.md 已把这一条定为人工验收；代码侧的保证是「保存失败分支不回填、不重新 GET」这一条唯一路径（任务 11.2）
  - 此项不写代码、不写测试，仅在实现完成后由人工在浏览器确认

- [ ] 15. 端到端接线与回归检查

  - [~] 15.1 逐项核对既有契约未被破坏
    - `/api/status` 的 `job` 字段：键集合仍为 `state`/`message`/`started_at`/`finished_at`/`report`/`error`（`trigger`/`source` 只做追加），取值语义与文案（`就绪`、`正在总结，请稍候…`、`总结完成：{报告}`、`总结失败：{e}`）不变
    - `INDEX_HTML` 的 `updateJob()` / `pollJob()` / `refresh()` / `applyReport()` / `escapeHtml()` 未被改动
    - `once`、`onebot once`、`onebot status`、`inspect`、`paths`、`serve`、`serve --interval N`、`onebot serve`（不带 `--with-digest`）行为与升级前逐字一致
    - `requirements.txt` 未被改动；`scan_interval_minutes`、`onebot.digest_interval_minutes` 与 `DIGEST_INTERVAL_MINUTES` 语义未变
    - 发现偏差就改回，不调整 design.md
    - _需求: 10.2, 10.3, 10.4_
    - _属性: —（回归核对）_

  - [ ]* 15.2 写回归测试锁住既有契约
    - 文件 `tests/test_web_schedule_api.py`，单例断言
    - 断言 `/api/status` 响应的 `job` 键集合包含且仅新增 `trigger`/`source`；断言 `INDEX_HTML` 中 `updateJob(` 与 `pollJob(` 仍存在且引用的元素 id（`jobStatus`、`digestBtn`）未变
    - 断言 `POST /api/digest` 在空闲时返回 202、`running` 时返回 409 且错误文案为「已有总结任务进行中」
    - _需求: 7.4, 10.2_
    - _属性: —（回归测试）_

  - [~] 15.3 运行全量测试并清理
    - 运行 `python -m pytest`（单次执行，不用 watch 模式），确认全绿
    - 确认测试过程未在项目内 `data/` 下留下文件、未生成多余 `config.yaml.bak`
    - 有失败或疑问就问用户，不擅自放宽属性
    - _需求: —（最终检查点）_
    - _属性: —（属性 1–17 全部）_

---

## 说明

- 带 `*` 的子任务是测试类任务，可跳过以更快出 MVP；核心实现子任务不带 `*`。
- 每条正确性属性只用一个属性测试实现，统一 `@settings(max_examples=200, deadline=None)`，注释标注 `# Feature: scheduled-digest, Property N: <标题>`。
- design.md 明确不做属性测试的部分（APScheduler 自身的错过/合并判定、浏览器 DOM 与视觉、真实摘要流水线、`config.yaml` 注释保留）在本计划中只安排示例/集成/冒烟测试或不安排测试，对应任务已在 `_属性:` 行注明。
- 需求 3.3（已停止时不触发）不单独安排测试：其可计算等价命题「摘要 job 集合为空」已被属性 7 覆盖。
- 任务 14 是人工验收项，不是编码任务，也不进入下方依赖图。
- 检查点（任务 3、6、9）用于分段验证，同样不进入依赖图。

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.2"] },
    { "id": 1, "tasks": ["2.1"] },
    { "id": 2, "tasks": ["2.2", "2.3"] },
    { "id": 3, "tasks": ["2.4", "2.5"] },
    { "id": 4, "tasks": ["2.6", "2.9"] },
    { "id": 5, "tasks": ["2.7"] },
    { "id": 6, "tasks": ["2.8", "4.1"] },
    { "id": 7, "tasks": ["4.2"] },
    { "id": 8, "tasks": ["4.3", "5.1"] },
    { "id": 9, "tasks": ["4.4", "5.2"] },
    { "id": 10, "tasks": ["4.5", "5.3"] },
    { "id": 11, "tasks": ["5.4", "7.1"] },
    { "id": 12, "tasks": ["7.2"] },
    { "id": 13, "tasks": ["7.3", "8.1"] },
    { "id": 14, "tasks": ["7.4", "8.2"] },
    { "id": 15, "tasks": ["7.5", "8.3"] },
    { "id": 16, "tasks": ["7.6", "8.4"] },
    { "id": 17, "tasks": ["8.5"] },
    { "id": 18, "tasks": ["8.6"] },
    { "id": 19, "tasks": ["10.1"] },
    { "id": 20, "tasks": ["10.2"] },
    { "id": 21, "tasks": ["10.3"] },
    { "id": 22, "tasks": ["10.4"] },
    { "id": 23, "tasks": ["10.5", "11.1"] },
    { "id": 24, "tasks": ["10.6", "11.2"] },
    { "id": 25, "tasks": ["10.7", "11.3"] },
    { "id": 26, "tasks": ["11.4", "12.1"] },
    { "id": 27, "tasks": ["12.2", "13.1", "13.2", "13.3"] },
    { "id": 28, "tasks": ["12.3"] },
    { "id": 29, "tasks": ["12.4"] },
    { "id": 30, "tasks": ["15.1"] },
    { "id": 31, "tasks": ["15.2"] },
    { "id": 32, "tasks": ["15.3"] }
  ]
}
```
