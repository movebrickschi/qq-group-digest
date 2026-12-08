# 需求文档

## 简介

当前项目只有「每 N 分钟」的间隔式定时，且只能通过 CLI 启动（`serve --interval N`、`onebot serve --with-digest`），定时参数写死在启动那一刻，改动必须重启进程；`config.py::load_config` 只读 YAML，没有任何写回配置的代码路径。

本功能补齐三件事：

1. **按钟点定时**：支持「每天 HH:MM」触发，而不只是「每 N 分钟」。
2. **运行期可管理**：在 Web 控制台查看/修改定时设置并持久化到 `config.yaml`，支持启停而不重启进程，展示下次执行时间与上次执行结果。这需要新增**写配置**的能力（项目此前没有）。
3. **并发安全**：定时触发必须复用 `web.py` 中与手动「开始总结」按钮相同的单任务状态（`_job` / `_job_lock`），避免两轮摘要重叠。

**明确不在本次范围内**（已存在，不重复设计）：`serve --interval N` 的 interval 触发器与 `digest` job、`onebot serve --with-digest` 的 `BackgroundScheduler` 与 `onebot-digest` job、Web 控制台的 `GET /api/status` 与 `POST /api/digest`。本功能在这些既有机制之上叠加，并保持它们的现有行为可用。

---

## 待确认的假设

以下四点原始需求里没有给出结论。为不阻塞流程，先按下列假设写需求，**请在评审时直接纠正**，我会据此修改。

| 编号 | 议题 | 本文档采用的假设 | 取舍理由 |
|------|------|------------------|----------|
| A1 | 单个每日时间 / 多个时间点 / 完整 cron | **多个每日时间点**（`schedule.times` 为 `HH:MM` 字符串列表），不支持完整 cron 表达式 | 多时间点已覆盖「每天 9:00 和 21:00」这类需求；完整 cron 的校验与 Web UI 展示成本高，且用户需求原文是「设置定时时间」，指向钟点而非表达式。若只需单个时间点，把列表长度限制为 1 即可收窄 |
| A2 | 作用于本地扫库路径 / OneBot 路径 / 两者 | **同一时刻只作用于一个数据源**，由 `schedule.source`（`onebot` \| `local`）决定，默认 `onebot` | 两条流水线都会写 `data/reports/latest.md` 与 `data/state.json`，并发跑会互相覆盖。默认 `onebot` 与 Web 控制台现有手动按钮（只调 `run_onebot_once`）保持一致 |
| A3 | 是否需要 Web UI 配置 | **需要**，Web 控制台新增「定时设置」卡片，可查看 / 修改 / 启停 | 原始需求明确提到「能在 Web 控制台查看/修改定时设置并持久化」 |
| A4 | 错过的执行是否补跑 | **默认不补跑**：延迟在 `misfire_grace_seconds`（默认 300 秒）内仍执行，超过则跳过并记日志；另提供 `schedule.catch_up` 开关给需要补跑的场景 | 摘要是回看窗口内的聚合，隔夜补跑一份过期报告价值低且会覆盖 `latest.md` |

附加假设（影响面较小，同样欢迎纠正）：

- **A5 时区**：时间点按运行进程所在机器的本地时区解释，不引入时区配置项。与现有代码里 `time.localtime` / `time.strftime` 的口径一致。
- **A6 安全**：`PUT /api/schedule` 是一个会改写磁盘上 `config.yaml` 的无鉴权接口。Web 控制台默认只监听 `127.0.0.1`，本文档按「维持默认仅本机监听、不加鉴权」写需求。**如果你打算把 `web.host` 改成 `0.0.0.0`，这个接口就必须加鉴权**，请在评审时说明是否现在就要。
- **A7 YAML 注释**：写回 `config.yaml` 会丢失该文件里的注释（`yaml.safe_dump` 不保留注释）。缓解手段是写入前备份为 `config.yaml.bak`。若必须保留注释，需要新增 `ruamel.yaml` 依赖。

---

## 术语表

- **Scheduler（调度器）**：基于 APScheduler `BackgroundScheduler` 的进程内定时组件，负责按定时配置注册/移除触发器并在到点时发起摘要轮次。
- **ScheduleConfig（定时配置）**：`config.yaml` 中 `schedule` 段落所描述的一组设置，字段草案见附录 A。
- **ScheduleConfigLoader（定时配置加载器）**：把 `config.yaml` 的 `schedule` 段落解析为 ScheduleConfig 的组件；`schedule` 段落缺失时负责生成默认值。
- **ScheduleValidator（定时配置校验器）**：校验 ScheduleConfig 各字段合法性并产出中文错误信息的组件。
- **ScheduleFormatter（定时配置格式化器）**：把 ScheduleConfig 的内部表示（含时间点）格式化为可写入 YAML 的纯数据结构的组件。
- **ConfigWriter（配置写入器）**：把 ScheduleConfig 持久化写回 `config.yaml` 的组件，本项目此前不存在该能力。
- **JobRunner（任务运行器）**：`qq_digest/web.py` 中现有模块级单任务状态（`_job`、`_job_lock`、`_start_digest_job`）扩展后的统一发起入口，手动触发与定时触发都必须经由它。
- **WebConsole（Web 控制台）**：`qq_digest/web.py` 提供的本地 HTTP 服务与内嵌页面。
- **CLI**：`qq_digest/__main__.py` 提供的命令行入口。
- **DigestRun（摘要轮次）**：一次完整的摘要执行，即调用一次 `pipeline.run_once` 或一次 `onebot.pipeline.run_onebot_once`。
- **TriggerSource（触发来源）**：一次 DigestRun 的发起方，取值 `manual`（Web 按钮）或 `scheduled`（Scheduler）。
- **LastRunRecord（上次执行结果）**：最近一次 DigestRun 的结束时间、触发来源与结果（成功并附报告路径 / 失败并附错误信息）。
- **本地扫库源**：`schedule.source` 取 `local` 时使用的数据源，对应 `pipeline.run_once`。
- **OneBot 源**：`schedule.source` 取 `onebot` 时使用的数据源，对应 `onebot.pipeline.run_onebot_once`。

---

## 需求

### 需求 1：定时模式选择（间隔 / 每日钟点）

**用户故事：** 作为使用者，我想在「每 N 分钟」和「每天固定钟点」两种方式之间选择，以便让摘要在我期望的时间产出。

#### 验收标准

1. THE Scheduler SHALL 支持 `interval` 与 `daily` 两种定时模式。
2. WHERE `schedule.mode` 为 `interval`，THE Scheduler SHALL 以 `schedule.interval_minutes` 分钟为周期注册一个间隔触发器。
3. WHERE `schedule.mode` 为 `daily`，THE Scheduler SHALL 为 `schedule.times` 中的每一个时间点各注册一个按本地时区每日触发的钟点触发器。
4. IF `schedule.mode` 的取值不属于集合 {`interval`, `daily`}，THEN THE ScheduleValidator SHALL 拒绝该定时配置并返回包含合法取值列表的中文错误信息。
5. IF `schedule.mode` 为 `interval` 且 `schedule.interval_minutes` 小于 1，THEN THE ScheduleValidator SHALL 拒绝该定时配置并返回错误信息「间隔必须 >= 1 分钟」。
6. IF `schedule.mode` 为 `daily` 且 `schedule.times` 为空列表，THEN THE ScheduleValidator SHALL 拒绝该定时配置并返回错误信息「daily 模式至少需要一个时间点」。
7. WHERE `schedule.mode` 为 `daily`，THE Scheduler SHALL 使所有钟点触发器共用同一个数据源与同一份摘要参数。

### 需求 2：每日时间点的格式校验与错误提示

**用户故事：** 作为使用者，我想在填错时间格式时立刻看到明确提示，以便不会因为一个笔误让定时任务静默不工作。

#### 验收标准

1. THE ScheduleValidator SHALL 只接受形如 `HH:MM` 的时间点字符串，其中 `HH` 为 00 至 23 的两位十进制数字，`MM` 为 00 至 59 的两位十进制数字。
2. IF 任一时间点字符串不符合 `HH:MM` 格式，THEN THE ScheduleValidator SHALL 拒绝整份定时配置，并在错误信息中包含该非法字符串的原文。
3. THE ScheduleValidator SHALL 把每个时间点解释为运行进程所在机器本地时区的时刻。
4. WHEN 时间点列表包含重复值，THE ScheduleValidator SHALL 对时间点去重，并把结果按时刻升序排列。
5. THE ScheduleFormatter SHALL 把内部时间点表示格式化为两位补零的 `HH:MM` 字符串。
6. FOR ALL 合法 `HH:MM` 字符串，先由 ScheduleValidator 解析再由 ScheduleFormatter 格式化 SHALL 得到与输入相同的字符串（往返一致）。
7. IF 时间点字段的类型不是字符串列表，THEN THE ScheduleValidator SHALL 拒绝该定时配置并返回错误信息「时间点必须是 HH:MM 字符串列表」。

### 需求 3：运行期启停，不重启进程

**用户故事：** 作为使用者，我想直接在控制台启用或停止定时总结，以便临时关掉它而不用结束整个进程。

#### 验收标准

1. WHEN WebConsole 收到启用请求且定时任务当前处于「已停止」状态，THE Scheduler SHALL 在同一进程内注册触发器并把状态置为「已启用」。
2. WHEN WebConsole 收到停止请求且定时任务当前处于「已启用」状态，THE Scheduler SHALL 在同一进程内移除全部摘要触发器并把状态置为「已停止」。
3. WHILE 定时任务处于「已停止」状态，THE Scheduler SHALL 不因任何计划时刻到达而发起 DigestRun。
4. WHEN 定时任务被停止且此刻有一个 DigestRun 正在运行，THE JobRunner SHALL 让该 DigestRun 继续执行至结束。
5. IF 收到启用请求时定时任务已处于「已启用」状态，THEN THE Scheduler SHALL 保持既有触发器不变并返回当前状态（幂等）。
6. IF 收到停止请求时定时任务已处于「已停止」状态，THEN THE Scheduler SHALL 保持当前状态不变并返回当前状态（幂等）。
7. WHEN 一份通过校验的定时配置被保存，THE Scheduler SHALL 按新配置重建触发器，且重建后同一计划时刻只存在一个触发器。

### 需求 4：定时配置持久化

**用户故事：** 作为使用者，我想让改好的定时设置在重启后依然有效，以便不必每次开机重新设置。

#### 验收标准

1. WHEN WebConsole 保存一份通过校验的定时配置，THE ConfigWriter SHALL 把该配置写入 `config.yaml` 的 `schedule` 段落。
2. THE ConfigWriter SHALL 保留 `config.yaml` 中 `schedule` 段落以外的所有键及其取值。
3. WHEN ConfigWriter 写入 `config.yaml`，THE ConfigWriter SHALL 先写入同目录下的临时文件，再以原子替换的方式覆盖目标文件。
4. WHEN ConfigWriter 即将覆盖 `config.yaml`，THE ConfigWriter SHALL 先把原文件内容复制到 `config.yaml.bak`。
5. IF 写入 `config.yaml` 过程中发生异常，THEN THE ConfigWriter SHALL 保持原文件内容不变，并向调用方返回包含失败原因的中文错误信息。
6. WHEN ScheduleConfigLoader 读取由 ConfigWriter 写出的 `config.yaml`，THE ScheduleConfigLoader SHALL 得到与写入时等价的 ScheduleConfig（往返一致）。
7. IF `config.yaml` 不存在，THEN THE ConfigWriter SHALL 创建该文件并只写入 `schedule` 段落。

### 需求 5：Web 控制台查看与修改定时设置

**用户故事：** 作为使用者，我想在已有的 Web 控制台里就能看到并改掉定时设置，以便不用去编辑 YAML 文件。

#### 验收标准

1. WHEN 用户打开 WebConsole 首页，THE WebConsole SHALL 显示定时设置卡片，卡片内包含启用状态、定时模式、间隔分钟数、每日时间点列表与数据源。
2. WHEN WebConsole 收到 `GET /api/schedule` 请求，THE WebConsole SHALL 返回当前定时配置、启用状态、下次执行时间与 LastRunRecord。
3. WHEN WebConsole 收到 `PUT /api/schedule` 且请求体通过 ScheduleValidator 校验，THE WebConsole SHALL 持久化配置、重建触发器，并返回 HTTP 200 与更新后的定时状态。
4. IF WebConsole 收到 `PUT /api/schedule` 且请求体未通过 ScheduleValidator 校验，THEN THE WebConsole SHALL 返回 HTTP 400 与逐字段的中文错误信息，并保持已持久化的配置与既有触发器不变。
5. IF `PUT /api/schedule` 的请求体不是合法 JSON 对象，THEN THE WebConsole SHALL 返回 HTTP 400 与错误信息「请求体必须是 JSON 对象」。
6. WHEN 用户在定时设置卡片中提交未通过校验的内容，THE WebConsole SHALL 在卡片内显示返回的错误信息，并保留用户已输入的内容。
7. THE WebConsole SHALL 只监听 `web.host` 配置项指定的地址。

### 需求 6：下次执行时间与上次执行结果

**用户故事：** 作为使用者，我想知道下一次什么时候跑、上一次跑成没跑成，以便判断定时是否真的在工作。

#### 验收标准

1. WHILE 定时任务处于「已启用」状态，THE WebConsole SHALL 以 `YYYY-MM-DD HH:MM:SS` 格式显示下一次触发的本地时间。
2. WHILE 定时任务处于「已停止」状态，THE WebConsole SHALL 把下次执行时间显示为「未启用」。
3. WHEN 一个 DigestRun 结束，THE JobRunner SHALL 记录该轮次的结束时间、TriggerSource 与结果，其中结果为「成功并附报告路径」或「失败并附错误信息」。
4. THE WebConsole SHALL 在定时设置卡片中显示 LastRunRecord 的结束时间、TriggerSource 与结果。
5. WHERE 尚无任何 DigestRun 记录，THE WebConsole SHALL 把上次执行结果显示为「暂无记录」。
6. WHEN 定时配置被保存并重建触发器，THE WebConsole SHALL 在响应体中返回按新配置计算出的下次执行时间。
7. WHERE `schedule.mode` 为 `daily` 且注册了多个时间点，THE Scheduler SHALL 把最早到达的那个计划时刻作为下次执行时间。

### 需求 7：定时触发与手动触发共享单任务状态

**用户故事：** 作为使用者，我想让定时触发和手动点击共用同一个任务闸门，以便两轮摘要不会同时跑、不会互相覆盖报告。

#### 验收标准

1. WHEN 一个计划时刻到达，THE Scheduler SHALL 经由 JobRunner 发起 DigestRun，而不直接调用摘要流水线函数。
2. THE JobRunner SHALL 在任一时刻最多执行一个 DigestRun。
3. IF 计划时刻到达时 JobRunner 状态为 `running`，THEN THE JobRunner SHALL 跳过本次触发、把本次触发记录为「跳过（已有任务进行中）」，并保留正在运行轮次的状态。
4. IF 手动触发请求到达时 JobRunner 状态为 `running`，THEN THE WebConsole SHALL 返回 HTTP 409 与错误信息「已有总结任务进行中」。
5. WHEN 一个 DigestRun 开始，THE JobRunner SHALL 把该轮次的 TriggerSource 记录为 `manual` 或 `scheduled`。
6. WHEN 一次定时触发被跳过，THE Scheduler SHALL 保持既有触发计划不变，使下一个计划时刻仍然触发。

### 需求 8：单轮失败不中断调度器

**用户故事：** 作为使用者，我想让某一次总结失败之后定时任务照旧运行，以便一次模型超时不会让后面几天全都不跑。

#### 验收标准

1. IF 某个 DigestRun 抛出异常，THEN THE JobRunner SHALL 捕获该异常、把任务状态置为 `error`，并把错误信息写入 LastRunRecord。
2. WHILE 定时任务处于「已启用」状态，THE Scheduler SHALL 在任意一次 DigestRun 失败后继续按计划发起后续轮次。
3. WHEN 一个 DigestRun 失败，THE JobRunner SHALL 向控制台输出一行包含错误信息的日志。
4. IF Scheduler 在注册触发器时收到底层调度库抛出的异常，THEN THE Scheduler SHALL 返回包含原因的中文错误信息并保持先前的触发计划不变。
5. WHEN 一个 DigestRun 成功结束，THE JobRunner SHALL 用本次成功结果覆盖 LastRunRecord 中先前的失败信息。

### 需求 9：定时任务的数据源选择

**用户故事：** 作为使用者，我想指定定时任务读哪一份数据（本地解密库还是 OneBot 消息库），以便和我实际在用的接入方式对齐。

#### 验收标准

1. THE ScheduleConfig SHALL 包含数据源字段 `schedule.source`，其取值属于集合 {`onebot`, `local`}。
2. WHERE `schedule.source` 为 `onebot`，THE JobRunner SHALL 调用 OneBot 源摘要流水线 `run_onebot_once`。
3. WHERE `schedule.source` 为 `local`，THE JobRunner SHALL 调用本地扫库源摘要流水线 `run_once`。
4. IF `schedule.source` 的取值不属于集合 {`onebot`, `local`}，THEN THE ScheduleValidator SHALL 拒绝该定时配置并返回包含合法取值列表的中文错误信息。
5. IF `schedule.source` 为 `local` 且 `qq_uin` 为空字符串，THEN THE ScheduleValidator SHALL 拒绝启用定时任务并返回错误信息「本地扫库源需要先设置 qq_uin」。
6. THE WebConsole SHALL 在定时设置卡片中显示当前数据源。
7. WHEN 手动触发的 DigestRun 发起，THE JobRunner SHALL 使用与定时触发相同的 `schedule.source` 取值选择摘要流水线。

### 需求 10：与既有配置项和 CLI 行为的兼容

**用户故事：** 作为现有用户，我想让我已经在用的命令和配置继续按原样工作，以便升级后不需要改任何东西。

#### 验收标准

1. IF `config.yaml` 中不存在 `schedule` 段落，THEN THE ScheduleConfigLoader SHALL 生成一份默认 ScheduleConfig，其中启用状态为「已停止」、模式为 `interval`、数据源为 `onebot`、间隔取 `onebot.digest_interval_minutes` 的取值。
2. THE ScheduleConfigLoader SHALL 保持 `scan_interval_minutes` 与 `onebot.digest_interval_minutes` 两个既有配置项的现有语义不变。
3. THE ScheduleConfigLoader SHALL 保持环境变量 `DIGEST_INTERVAL_MINUTES` 对 `scan_interval_minutes` 的覆盖语义不变。
4. WHEN 用户执行 `serve --interval N`，THE CLI SHALL 按 N 分钟间隔调用 `run_once`，且该取值优先于 `schedule` 段落。
5. WHERE 启动命令为 `onebot serve --with-digest` 且 `config.yaml` 中存在 `schedule` 段落，THE Scheduler SHALL 按该 `schedule` 段落注册触发器。
6. WHERE 启动命令为 `onebot serve --with-digest` 且 `config.yaml` 中不存在 `schedule` 段落，THE Scheduler SHALL 按 `onebot.digest_interval_minutes` 分钟间隔注册触发器。
7. WHERE 启动命令为 `web` 且 `schedule.enabled` 为真，THE Scheduler SHALL 随 Web 服务一同启动。
8. WHEN ConfigWriter 保存定时配置，THE ConfigWriter SHALL 只改写 `schedule` 段落，并保持 `scan_interval_minutes` 与 `onebot.digest_interval_minutes` 的取值不变。

### 需求 11：错过执行窗口的处理

**用户故事：** 作为使用者，我想知道机器休眠或进程晚启动时定时任务会怎么处理，以便不会莫名其妙多出或少掉一份报告。

#### 验收标准

1. THE ScheduleConfig SHALL 包含字段 `schedule.misfire_grace_seconds`，其默认取值为 300。
2. IF 某个计划时刻的实际到达时间晚于计划时间且延迟不超过 `schedule.misfire_grace_seconds` 秒，THEN THE Scheduler SHALL 发起该次 DigestRun。
3. IF 某个计划时刻的实际到达时间晚于计划时间且延迟超过 `schedule.misfire_grace_seconds` 秒，THEN THE Scheduler SHALL 跳过该次触发并输出一行「已跳过（错过执行窗口）」日志。
4. THE Scheduler SHALL 对每个摘要触发器启用合并（coalesce），使同一触发器被积压的多个计划时刻合并为一次 DigestRun。
5. WHERE `schedule.catch_up` 为真且进程启动时刻距最近一个已过去的计划时刻不超过 `schedule.misfire_grace_seconds` 秒，THE Scheduler SHALL 在启动后立即发起一次 DigestRun。
6. WHERE `schedule.catch_up` 为假，THE Scheduler SHALL 在进程启动后等待下一个计划时刻再发起 DigestRun。
7. IF `schedule.misfire_grace_seconds` 小于 0，THEN THE ScheduleValidator SHALL 拒绝该定时配置并返回错误信息「misfire_grace_seconds 必须 >= 0」。

---

## 附录 A：`schedule` 配置段落字段草案

字段名与默认值供评审，最终形态在设计阶段确定。

```yaml
# 定时总结（本功能新增）。可在 Web 控制台查看/修改，改动会写回本文件
schedule:
  # 是否启用定时总结
  enabled: false
  # interval：每 N 分钟；daily：每天固定钟点
  mode: interval
  # mode=interval 时生效
  interval_minutes: 60
  # mode=daily 时生效，本地时区，HH:MM
  times:
    - "09:00"
    - "21:00"
  # onebot：读 OneBot 消息库；local：解密并扫本地 QQ 库
  source: onebot
  # 计划时刻迟到多少秒以内仍然执行，超过则跳过
  misfire_grace_seconds: 300
  # 进程启动时，若刚错过一个计划时刻是否补跑一次
  catch_up: false
```

## 附录 B：需求与既有代码的对应关系

| 需求 | 涉及的现有文件 | 变更性质 |
|------|----------------|----------|
| 1、2、3、11 | 新增调度模块 | 新增 |
| 4 | `qq_digest/config.py` | 新增写能力（此前只读） |
| 5、6 | `qq_digest/web.py`（`INDEX_HTML`、`do_GET`、`do_POST`） | 扩展 |
| 7、8 | `qq_digest/web.py`（`_job`、`_job_lock`、`_start_digest_job`） | 重构为可复用入口 |
| 9 | `qq_digest/pipeline.py`、`qq_digest/onebot/pipeline.py` | 只调用，不改动 |
| 10 | `qq_digest/__main__.py` | 扩展，保持既有行为 |
