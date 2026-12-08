# QQ Group Digest

定时读取 Windows PC QQ（NTQQ）本地加密数据库，按群生成中文摘要。不登录非官方协议，不向群里发消息。

项目代码采用 [MIT 许可证](LICENSE)，外部组件的条款见 [第三方声明](THIRD_PARTY_NOTICES.md)。

## 原理

1. QQ 保持官方客户端登录
2. 本工具只读复制本地 `nt_msg.db` 等文件
3. 必要时从 QQ 进程内存读取数据库密钥（`ReadProcessMemory`，无注入）
4. 解密到项目 `data/decrypted/`
5. 过滤噪声后，调用本地 Ollama 或云端 API 按群总结
6. 输出 Markdown 报告到 `data/reports/`

## 准备

- 已安装并登录 [QQ NT](https://im.qq.com/)
- 摘要后端二选一：
  - 本地 [Ollama](https://ollama.com/)（隐私优先，群聊不出本机），拉取模型，例如 `ollama pull qwen3:8b` 或更轻的 `ollama pull qwen2.5:3b`
  - 或云端 OpenAI 兼容 API（DeepSeek / 通义 / Kimi / OpenAI 等），无需本地模型，只需一个 API Key
- Python 3.10+

```powershell
python -m pip install -r requirements.txt
Copy-Item config.example.yaml config.yaml
```

编辑 `config.yaml`：

- `qq_uin`：填写 `Tencent Files` 下的 QQ 账号文件夹名
- `scan_interval_minutes`：扫库间隔，单位分钟（`1440`=每天，`60`=每小时）
- `lookback_hours`：每次回看多少小时消息
- `ollama.model`：本地模型名

## 使用

查看路径是否正确：

```powershell
python -m qq_digest paths
```

调试：解密并查看表结构：

```powershell
python -m qq_digest inspect
```

立刻总结一次：

```powershell
python -m qq_digest once
```

按间隔自动扫库（启动后立即跑一轮）：

```powershell
python -m qq_digest serve --run-immediately
```

临时指定间隔（例如每 2 小时）：

```powershell
python -m qq_digest serve --interval 120 --run-immediately
```

最新报告：

- `data/reports/latest.md`
- `data/reports/digest_YYYYMMDD_HHMMSS.md`

## NapCat / OneBot 接入（可选）

本地扫库与 OneBot **可并存**。OneBot 适合实时收群消息；本地扫库不依赖协议端。

### 1. 启动本项目接收端

默认模式 `reverse_ws`：本程序监听，NapCat 连过来。

```powershell
python -m qq_digest onebot serve
```

同时定时总结（间隔见 `onebot.digest_interval_minutes`）：

```powershell
python -m qq_digest onebot serve --with-digest --digest-now
```

只从已入库消息总结一轮：

```powershell
python -m qq_digest onebot once
python -m qq_digest onebot status
```

### 2. 配置 NapCat（反向 WebSocket，推荐）

在 NapCat 网络配置里增加 `websocketClients`，指向本机监听地址（默认 `ws://127.0.0.1:8082`）：

```json
{
  "network": {
    "websocketClients": [
      {
        "name": "qq-group-digest",
        "enable": true,
        "url": "ws://127.0.0.1:8082",
        "messagePostFormat": "array",
        "reportSelfMessage": false,
        "reconnectInterval": 5000,
        "token": "",
        "heartInterval": 30000
      }
    ]
  }
}
```

若设置了 `token`，请与 `config.yaml` 里 `onebot.access_token` 一致。

### 3. 或者正向 WebSocket（连 NapCat 已开的 WS 服务）

若 NapCat 已开启 `websocketServers`（例如 `ws://127.0.0.1:3001`），改配置：

```yaml
onebot:
  mode: ws
  url: "ws://127.0.0.1:3001"
  access_token: ""   # 与 NapCat token 一致
```

再执行：

```powershell
python -m qq_digest onebot serve
```

消息写入 `data/onebot/messages.db`，摘要仍输出到 `data/reports/`。

### 4. 固定源码与完整发布根（桌面版依赖）

[按第三方依赖说明](third_party/README.md)取得 NapCatQQ `v4.18.13` 源码并放入本地的 `third_party/napcat/`。离线完整性清单位于 `third_party/napcat.lock.json`。本地扫库和接入已运行的 OneBot 服务可直接使用，无需构建这份快照。

```powershell
python scripts/verify_napcat_source.py
python scripts/build_napcat.py --verify-only
```

完整构建严格要求 Node.js `20.19.5` 与 pnpm `9.15.9`。脚本先校验源码，再复制到临时目录构建，使用固定的 pnpm 锁文件安装生产依赖并验证发布根。构建产物保存在 `build/napcat-shell/`。

```powershell
nvm use 20.19.5
corepack enable pnpm
corepack prepare pnpm@9.15.9 --activate
python scripts/build_napcat.py
```

发布根包含 `NapCatWinBootMain.exe`、`NapCatWinBootHook.dll` 与 `napcat.mjs`。NapCat 仅可用于非商业用途，适用条款及归属见 [第三方声明](THIRD_PARTY_NOTICES.md)。

## Windows 桌面版发布

桌面版仅支持 Windows 10/11 x64，使用 Electron `35.7.5`、PyInstaller `6.21.0` one-folder 和 electron-builder `26.0.12` NSIS；QQ 由用户单独安装，摘要后端可选本机 Ollama 或云端 API，安装包不下载或捆绑它们。完整工具链与 Python 闭包分别固定在 `packaging/windows/release-toolchain.json`、`requirements-runtime.lock` 和 `requirements-build.lock`。

先按[第三方依赖说明](third_party/README.md)准备 NapCat 源码，再在 Windows x64、Python `3.12.6`、Node `20.19.5` 环境执行：

```powershell
nvm use 20.19.5
corepack enable pnpm
corepack prepare pnpm@9.15.9 --activate
python scripts/build_release.py
```

发布脚本会创建隔离的 `build/release-venv/`，依次构建 sidecar、完整 NapCat 根、CycloneDX SBOM/许可清单，执行 Electron 测试与语法检查，生成 NSIS x64，并从最终 EXE 回读 Electron fuses。关键布局如下：

- `resources/sidecar/qq-digest.exe`：PyInstaller one-folder sidecar；
- `resources/napcat/`：固定且完整的 NapCat 发布根；
- `resources/release-metadata/`：SBOM、许可清单、工具链锁与构建来源；
- `desktop/release/QQ-Group-Digest-Setup-0.1.0-x64.exe`：NSIS 安装器；
- `desktop/release/release-manifest.json` 与 `SHA256SUMS.txt`：制品状态与 SHA-256。

构建脚本将安装器标记为 **unsigned**。Windows 和端到端验收项目记录实际执行结果，未执行的项目标记为 `not-run`。

构建完成后，可在管理员 PowerShell 中运行隔离的 Windows 11 验收。脚本只安装到 `build/windows-validation/<run-id>/install`，连续执行静默安装与重复安装，验证已安装资源和 sidecar，以隔离的 `APPDATA`/`LOCALAPPDATA` 启动应用、发送 `WM_CLOSE`、扫描秘密 canary，并静默卸载：

```powershell
python scripts/run_windows_validation.py
```

真实结果写入 `desktop/release/windows-validation-report.json`，并作为带 SHA-256 的制品加入 `release-manifest.json` / `SHA256SUMS.txt`。Windows 10、交互式安装、真实 QQ 扫码/快速登录、OneBot 断线和不可用的 Ollama 仍会明确记录为 `not-run`。

## Web 控制台（点击总结）

打开本地页面，查看入库状态并一键总结：

```powershell
python -m qq_digest web
```

浏览器访问：`http://127.0.0.1:8090/`

也可在接收消息的同时打开页面：

```powershell
python -m qq_digest onebot serve --web
```

页面上点击「开始总结」即可；报告显示在页面下方，同时写入 `data/reports/latest.md`。

页面标题旁的「当前账号」徽章显示 `config.yaml` 里的 `qq_uin`，用来确认这一屏的消息、活跃群和摘要属于哪个 QQ；换过账号后不必去翻配置文件。没配 `qq_uin` 时徽章显示为「未设置账号」并转成警示色——此时本地解密扫库源也无法使用。

### 设置抽屉

所有配置都收在标题旁的「设置」按钮里：点开是从右侧滑出的抽屉，左边一列分类，右边只显示选中的那一节。主页面只留看数据和跑总结。抽屉可以按 Esc 或点左侧遮罩关掉，上次停在哪一类下次打开还在那一类。

| 分类 | 改的是 | 接口 |
| --- | --- | --- |
| 定时总结 | `schedule` 段落 | `GET/PUT /api/schedule` |
| 总结提示词 | `summary.prompt` | `GET/PUT /api/prompt` |
| 摘要范围 | `lookback_hours`、`max_messages_per_group`、`min_messages_to_summarize` | `GET/PUT /api/summary-scope` |
| 模型后端 | `llm` 与 `ollama` 两段 | `GET/PUT /api/llm` |
| 关于 | 只读：版本、账号、各目录落点 | `GET /api/about` |

每一类都是独立保存、独立校验：填错只拒绝当前这一类，磁盘和其它几类都不受影响。改动写回 `config.yaml` 后当场生效，不用重启进程。

磁盘上的配置有毛病时（例如手改坏了 `schedule` 段落），「设置」按钮和左侧对应分类上都会亮一颗红点——不然抽屉关着、或者停在别的分类上时，这类错误在页面上一点痕迹都没有。

### 定时设置

抽屉里的「定时总结」一节可以查看和修改定时规则，点「保存定时设置」后当场生效，不用重启进程：

- 「定时方式」：`每 N 分钟`（间隔）或 `每天钟点`（每天固定时间触发）
- 「每日时间点」：`每天钟点` 模式下可加多个 `HH:MM`（严格两位，本地时区），例如 `09:00` 与 `21:00`；至少要有一个
- 「数据源」：`OneBot 消息库`（读 `data/onebot/messages.db`）或 `本地解密库`（解密并扫本地 QQ 库）
- 「下次执行」：已启用时显示 `YYYY-MM-DD HH:MM:SS`（多个时间点取最早到达的那个），未启用显示「未启用」
- 「上次执行」：最近一轮的结束时间、触发来源（`定时` / `手动`）与结果（成功附报告路径 / 失败附错误信息），还没跑过时显示「暂无记录」

保存会写回 `config.yaml` 的 `schedule` 段落。写回用的是 YAML 序列化，**该文件里的注释和空行会丢失**；写入前原文件自动备份为 `config.yaml.bak`（该备份不入库）。`schedule` 以外的键原样保留，`scan_interval_minutes` 与 `onebot.digest_interval_minutes` 不会被改写。填错内容（例如 `09:70`）会被拒绝并在对应输入框下方提示，此时磁盘配置与正在生效的定时计划都不变。

定时触发与页面上的「开始总结」共用同一个任务闸门，同一时刻只跑一轮：已有任务在跑时，手动点击返回「已有总结任务进行中」，定时触发跳过本次并等下一个计划时刻；某一轮失败也不会影响后续触发。手动「开始总结」跟随 `schedule.source`，所以数据源设成 `本地解密库` 时按钮走的是本地解密扫库路径（按钮旁的小字会显示当前数据源）。

接口层面对应 `GET /api/schedule`（当前设置、下次执行时间、上次执行结果）与 `PUT /api/schedule`（保存设置）。Web 控制台仅允许绑定 `127.0.0.1`，并使用一次性引导链接建立 `HttpOnly; SameSite=Strict` 会话；所有请求都要求该会话，写操作还要求精确同源 `Origin` 与 CSRF token。

### 总结提示词

抽屉里的「总结提示词」一节可以改写送进模型的那段指令，点「保存提示词」后当场生效，下一轮总结（手动或定时）就按新的来，不用重启进程。

可用占位符三个：`{messages}`（本群聊天记录，**必填**）、`{group_name}`、`{group_id}`。要让模型输出字面量花括号（例如让它回 JSON），写成 `{{` 和 `}}`。

保存前会先校验，不通过就整条拒绝、磁盘和运行中的配置都不动，原因逐条列在编辑框上方：

- 少了 `{messages}` —— 模型收不到任何聊天记录，只会照着指令凭空编一份摘要，而结果看上去和真的一样
- 写了 `{topic}` 这类不存在的占位符 —— 展开时会抛错，不拦下就要等到下一次定时执行才逐群失败
- 花括号不成对，或超出 4000 字上限

「恢复默认」等同于清空：`config.yaml` 里存的是空串，实际用内置默认提示词，日后版本改进了默认措辞也会自动跟上。所以编辑框里如果和默认逐字相同，保存下去的仍是「用默认」，而不是一份自己的副本。

保存写回 `config.yaml` 的 `summary` 段落，与 `schedule` 同一套写法（其余键原样保留、先备份为 `config.yaml.bak`、注释会丢失）。接口是 `GET /api/prompt` 与 `PUT /api/prompt`。

### 摘要范围

抽屉里的「摘要范围」一节改三个数：回看窗口（1–720 小时）、每个群最多送入模型的条数（1–5000）、少于多少条就跳过这个群（0–1000）。上下界由后端给出，输入框的 `min` / `max` 跟着走，页面和校验器不会各说一套。

回看窗口同时也是页面顶部「库内消息 / 涉及群数」、活跃群和账号榜的统计窗口，所以保存后这几处会立即重算。越界或填了非整数会就地拒绝，错误显示在对应输入框下方，磁盘和运行中的配置都不动。只提交改过的字段，没碰过的沿用已保存的值。

接口是 `GET /api/summary-scope` 与 `PUT /api/summary-scope`。

### 模型后端

抽屉里的「模型后端」一节可以在本机 Ollama 与 OpenAI 兼容云端之间切换，并改各自的地址、模型和超时（5–1800 秒）。两套参数常驻，来回切不用重填。保存同时写回 `ollama` 与 `llm` 两个段落——本机后端复用顶层 `ollama` 段落，只写一个会出现「地址改了却没生效」。

关于云端 API Key：

- 页面**从不**显示已保存的 Key，只说它存不存在、存在哪儿。输入框留空就是「保持不变」，要换直接填新的，要删得显式勾「清除已保存的 API Key」——否则改一次模型名就会顺手把密钥抹掉
- Key 为空时可以用环境变量 `QQ_DIGEST_LLM_API_KEY` 兜底，这种情况页面会写明当前用的是环境变量，且保存时不会把它固化进 `config.yaml`
- 选云端后端却既没有已存的 Key、环境变量里也没有，保存会被拒绝，免得等到下一轮总结才 401
- Ollama 地址只接受本机回环（`127.0.0.1` / `localhost`）：它没有鉴权，指向局域网等于把一个开放推理端点当成自己的

接口是 `GET /api/llm` 与 `PUT /api/llm`。响应体里没有密钥本身，只有 `api_key_set` / `api_key_from_env` 两个布尔值。

#### 本机 Ollama 自检

选了本地后端而 Ollama 没装、没启动、或者模型没拉过时，此前唯一的现象是「总结出来是空的」——逐群请求全失败，报告照样生成，只是一个群都没有。现在这三种情况都会被当场说清楚：

- 打开设置抽屉、切换到本地后端、或点「检测 Ollama」时，会探一次 `/api/tags`，结果显示在按钮下面。连不上时按机器上找不找得到 `ollama` 程序，分成「没装」和「装了没启动」两种说法；服务在但模型没拉过，会给出可直接照抄的 `ollama pull <模型>`，并把本机已有的模型填进模型输入框的候选列表
- 每一轮总结（手动、定时、CLI 的 `once`）在解密 / 扫库**之前**先做同一次自检，不通就直接判本轮失败，原因显示在控制台的状态行上，而不是交一份空报告。CLI 下只打印一行红字并以退出码 `2` 结束
- 检测端点是 `POST /api/llm/health`，接受表单里还没保存的地址与模型（同样只允许本机回环），只读，不写盘也不改运行中的配置

### 关于

只读的一页：版本号、当前账号、生效中的后端与模型、控制台地址，以及配置文件、报告目录、解密库目录、OneBot 消息库在这台机器上的实际路径。这些路径不做成可改的——改它们要连数据一起搬，得停下来手动做。

接口是 `GET /api/about`。

## 配置说明

| 项 | 含义 |
|----|------|
| `scan_interval_minutes` | 自动扫库周期（分钟） |
| `lookback_hours` | 总结时间窗 |
| `group_whitelist` | 只总结这些群号；空=全部 |
| `min_messages_to_summarize` | 有效消息少于此数则跳过 |
| `decrypt.force` | 每次强制重解密 |
| `onebot.mode` | `reverse_ws` 或 `ws` |
| `onebot.port` / `onebot.url` | 反向监听端口 / 正向 NapCat WS 地址 |
| `onebot.access_token` | 与 NapCat token 一致 |
| `onebot.digest_interval_minutes` | `onebot serve --with-digest` 的总结周期；也是缺少 `schedule` 段落时 `schedule.interval_minutes` 的兜底来源 |
| `schedule.enabled` | 是否启用定时总结（`web` 启动时按此决定；`onebot serve --with-digest` 本身即视为启用） |
| `schedule.mode` | `interval`（每 N 分钟）或 `daily`（每天钟点） |
| `schedule.interval_minutes` | `mode: interval` 的周期（分钟，>= 1） |
| `schedule.times` | `mode: daily` 的每日时间点列表，`HH:MM` 两位，本地时区；自动去重并按时刻排序 |
| `schedule.source` | `onebot` 读 OneBot 消息库；`local` 解密并扫本地 QQ 库（需要 `qq_uin`） |
| `schedule.misfire_grace_seconds` | 计划时刻迟到多少秒以内仍然执行，超过则跳过（默认 `300`；填 `0` 实际按 1 秒处理） |
| `schedule.catch_up` | 进程启动时若刚错过一个计划时刻是否补跑一次；`interval` 模式下等同于「启动即跑一轮」 |
| `summary.prompt` | 送进模型的提示词模板；留空=用内置默认。占位符 `{messages}`（必填）、`{group_name}`、`{group_id}`，字面量花括号写 `{{` `}}` |
| `llm.provider` | 摘要后端：`ollama` 本机推理 / `openai` OpenAI 兼容云端 |
| `llm.openai.base_url` | 云端服务商根地址（如 `https://api.deepseek.com`；结尾带不带 `/v1` 都行） |
| `llm.openai.api_key` | 云端 API Key；留空则读环境变量 `QQ_DIGEST_LLM_API_KEY` |
| `llm.openai.model` | 云端模型名（如 `deepseek-chat`） |

`schedule` 段落只对 `web` 与 `onebot serve --with-digest` 生效。`serve` 子命令**不读** `schedule` 段落，它的周期仍按 `--interval` → `DIGEST_INTERVAL_MINUTES` → `scan_interval_minutes` 决定。缺少 `schedule` 段落时定时总结默认停用，间隔取 `onebot.digest_interval_minutes`；段落写错也不会让进程起不来，此时定时保持停止，终端与页面上都会给出提示。

也可用环境变量覆盖间隔：

```powershell
$env:DIGEST_INTERVAL_MINUTES = "180"
python -m qq_digest serve --run-immediately
```

## 注意

- 总结前请保持 QQ 已登录；取密钥时如权限不足，可尝试「以管理员运行」终端
- 解密缓存命中后，只有本地库更新才会重解密
- QQ 大版本升级可能导致表结构变化；若摘要为空，先跑 `inspect` 把输出发回来以便适配
- 密钥与明文库仅保存在本机 `data/` 下，请勿上传
