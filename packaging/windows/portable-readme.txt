QQ Group Digest 0.1.0 免安装版（Windows x64）
====================================================

这就是安装包里的同一份程序，只是没有安装器：不写注册表、不进 Program Files、
不创建快捷方式。解压到任意可写目录（例如 D:\Apps\ 或桌面），双击运行即可。

启动步骤
--------
1) 双击本文件夹里的「QQ Group Digest.exe」。
   程序清单里声明了需要管理员权限，Windows 会自动弹 UAC，点「是」。
   不需要退出你正在用的 QQ：程序会自己拉起一个被注入的 QQ，和你日常那个并存，
   退出时也只关自己拉起的那一个。

2) 首次运行会进设置向导：
   - 「数据源」：本地扫库（推荐，读你当前登录的 QQ，免第二个号、免扫码）
     或 NapCat 实时接入（需要一个与日常不同的 QQ 号扫码登录，能实时收群消息）
   - 「摘要模型后端」：本地 Ollama（隐私优先，群聊内容不出电脑）
     或云端 API（OpenAI 兼容，填服务商 Key 即可，门槛最低但群聊内容会上传第三方）
   - 选本地 Ollama 时：地址保持 http://127.0.0.1:11434，改地址后失焦会自动重新检测；
     「模型」下拉从本机已拉取的模型里选（没有模型会提示先 ollama pull）
   - 选云端 API 时：填「云端 API 地址」（默认 DeepSeek）、「API Key」和「模型」
   - 「检测到的 QQ 账号」下拉里选你要做摘要的那个账号

3) 数据源选「本地扫库」时：点「保存并继续」后直接进控制台，不用扫码，
   点「开始总结」即可（首次读取 QQ 密钥时 Windows 会弹 UAC，点「是」）。
   数据源选「NapCat 实时」时：点「保存并继续」后程序会拉起 NapCat，窗口里出二维码，
   用手机 QQ 扫码登录。首次登录腾讯会把注入的客户端当新设备，可能要求在手机上确认；
   扫过一次之后会话会存下来。登录后进入控制台，点「开始总结」，或到「定时设置」里配周期。

4) （仅 NapCat 实时）摘要账号必须和你日常在用的那个 QQ 是**不同账号**。
   同一个号被两处登录会被腾讯拒绝，界面上会显示「当前账号已登录,无法重复登录」。
   本地扫库不受此限：它读的就是你日常登录的那个号。

若二维码没出来
--------------
程序不会崩，会降级成本地扫库模式，顶部有一条橙色横幅写明具体原因，
右边有「重试 NapCat」按钮。日志在：
  %LOCALAPPDATA%\QQDigest\logs\desktop.log

数据存放位置（不在本文件夹内）
------------------------------
  配置：%APPDATA%\QQDigest\config.yaml
  数据：%LOCALAPPDATA%\QQDigest\data\      （消息库、报告）
  日志：%LOCALAPPDATA%\QQDigest\logs\
  运行：%LOCALAPPDATA%\QQDigest\runtime\、%LOCALAPPDATA%\QQDigest\napcat\

彻底清理 = 删除本文件夹 + 上面这两个 QQDigest 目录。

前置条件
--------
- Windows 10/11 x64
- 已安装并登录 QQ NT（装在哪个盘都行，程序会自动探测）
- 摘要后端二选一：
  - 已运行 Ollama 并至少拉过一个模型（本机推理，群聊内容不出本机），或
  - 一个云端 OpenAI 兼容 API 的 Key（DeepSeek / 通义 / Kimi / OpenAI 等）

说明
----
- 本程序未做代码签名，SmartScreen 可能提示，选「更多信息」→「仍要运行」。
- NapCat 受其 Limited Redistribution License 约束，仅限非商业使用，
  条款见 resources\licenses\NapCat-LICENSE.txt 与 resources\THIRD_PARTY_NOTICES.md。
