from __future__ import annotations

import os
import shutil
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent

#: 默认配置文件路径。读（``load_config``）与写（``write_schedule_section``）共用这一处
#: 定义，避免两边各写一次 ``ROOT / "config.yaml"`` 之后漂移。
DEFAULT_CONFIG_PATH = ROOT / "config.yaml"


def _default_tencent_files() -> Path:
    """Resolve Documents\\Tencent Files, including relocated Documents folders."""
    personal = None
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        ) as key:
            personal, _ = winreg.QueryValueEx(key, "Personal")
            personal = os.path.expandvars(personal)
    except OSError:
        personal = str(Path.home() / "Documents")

    candidates = [
        Path(personal) / "Tencent Files",
        Path.home() / "Documents" / "Tencent Files",
        Path(r"F:\我的文档\Documents\Tencent Files"),
    ]
    for c in candidates:
        if c.is_dir():
            return c
    return candidates[0]


@dataclass
class OllamaConfig:
    base_url: str = "http://127.0.0.1:11434"
    model: str = "qwen3:8b"
    timeout_seconds: int = 180


#: 摘要后端可选值。``ollama`` 走本机推理（隐私优先、无需联网、群聊不出本机）；
#: ``openai`` 走任意 OpenAI 兼容的云端 API（体积/门槛最低，但群聊内容会离开本机）。
LLM_PROVIDERS = ("ollama", "openai")

#: 云端 API Key 的环境变量兜底名。配置文件里 ``llm.openai.api_key`` 为空时回退到它，
#: 好让用户不必把密钥写进随时可能被同步/备份的 config.yaml（安全规范：不硬编码密钥）。
LLM_API_KEY_ENV = "QQ_DIGEST_LLM_API_KEY"

#: 云端后端缺省地址与模型。默认指向 DeepSeek 的 OpenAI 兼容端点——国内可直连、按量计费、
#: 与 OpenAI 协议一致；用户可在设置里改成通义 / Kimi / OpenAI 等任意兼容服务。
DEFAULT_OPENAI_BASE_URL = "https://api.deepseek.com"
DEFAULT_OPENAI_MODEL = "deepseek-chat"


@dataclass
class OpenAIConfig:
    """OpenAI 兼容云端后端（DeepSeek / 通义 / Kimi / OpenAI 等）。

    ``base_url`` 填服务商根地址即可（结尾带不带 ``/v1`` 都行，摘要层会规整）；
    ``api_key`` 为空时由 :data:`LLM_API_KEY_ENV` 环境变量兜底，避免密钥落进配置文件。
    """

    base_url: str = DEFAULT_OPENAI_BASE_URL
    api_key: str = ""
    model: str = DEFAULT_OPENAI_MODEL
    timeout_seconds: int = 180


@dataclass
class LLMConfig:
    """摘要用的语言模型后端选择。

    ``provider`` 决定实际调用哪一路：``ollama`` 用本机 :class:`OllamaConfig`，
    ``openai`` 用云端 :class:`OpenAIConfig`。两份子配置都常驻，切换后端不丢另一路的
    填写，用户在设置里来回切也不必重填。
    """

    provider: str = "ollama"
    ollama: OllamaConfig = field(default_factory=OllamaConfig)
    openai: OpenAIConfig = field(default_factory=OpenAIConfig)

    @property
    def active_model(self) -> str:
        """当前后端实际使用的模型名，供状态展示。"""
        return self.openai.model if self.provider == "openai" else self.ollama.model

    @property
    def backend_label(self) -> str:
        """当前后端的中文名，供控制台 / 日志展示。"""
        return "云端 API" if self.provider == "openai" else "本地 Ollama"


@dataclass
class PathsConfig:
    decrypted_dir: Path = field(default_factory=lambda: ROOT / "data" / "decrypted")
    reports_dir: Path = field(default_factory=lambda: ROOT / "data" / "reports")
    state_file: Path = field(default_factory=lambda: ROOT / "data" / "state.json")


@dataclass
class DecryptConfig:
    force: bool = False
    databases: list[str] = field(
        default_factory=lambda: ["nt_msg.db", "group_info.db", "profile_info.db"]
    )


@dataclass
class OneBotConfig:
    """NapCat / OneBot v11 bridge settings."""

    enabled: bool = False
    # reverse_ws: NapCat websocketClients → this app
    # ws: this app → NapCat websocketServers
    mode: str = "reverse_ws"
    host: str = "127.0.0.1"
    port: int = 8082
    path: str = "/"
    url: str = "ws://127.0.0.1:3001"
    access_token: str = ""
    enable_http_webhook: bool = False
    http_webhook_path: str = "/onebot/event"
    http_port: int | None = None
    db_path: Path = field(default_factory=lambda: ROOT / "data" / "onebot" / "messages.db")
    digest_interval_minutes: int = 60


@dataclass
class WebConfig:
    host: str = "127.0.0.1"
    port: int = 8090
    open_browser: bool = True


@dataclass
class SummaryConfig:
    """送进模型的提示词模板。

    空串表示「用内置默认」（``summarize.DEFAULT_PROMPT``），而不是存一份默认全文的
    副本：那样的副本会把用户永久钉在他第一次打开设置页时的那一版措辞上，之后默认
    提示词再改进也与他无关。

    这里刻意不 import ``summarize``——那个模块要 ``from .config import OllamaConfig``，
    真取了默认值就成了循环依赖。配置层只负责「用户写了什么」，「没写时用什么」是
    摘要层的事。
    """

    prompt: str = ""


@dataclass
class AppConfig:
    qq_uin: str = ""
    tencent_files_dir: Path | None = None
    scan_interval_minutes: int = 1440
    lookback_hours: int = 24
    max_messages_per_group: int = 300
    group_whitelist: list[str] = field(default_factory=list)
    min_messages_to_summarize: int = 5
    ollama: OllamaConfig = field(default_factory=OllamaConfig)
    llm: LLMConfig = field(default_factory=LLMConfig)
    paths: PathsConfig = field(default_factory=PathsConfig)
    decrypt: DecryptConfig = field(default_factory=DecryptConfig)
    onebot: OneBotConfig = field(default_factory=OneBotConfig)
    web: WebConfig = field(default_factory=WebConfig)
    summary: SummaryConfig = field(default_factory=SummaryConfig)
    # config.yaml 里 schedule 段落的原始值，**未解析、未校验**（段落缺失时为 None）。
    #
    # 刻意只存原始数据：解析 schedule 需要 ScheduleConfig 与校验器，而它们住在
    # schedule.py（那里会 import apscheduler）。若在此解析，config.py 就不再是依赖图
    # 的叶子，所有 import config 的路径（含 scripts/probe_*.py）都会被拖进 apscheduler。
    # 解析交给 schedule.py::load_schedule_from_app（见 design.md 决策 D2）。
    schedule_raw: Any = None

    def __post_init__(self) -> None:
        """让 ``ollama`` 与 ``llm.ollama`` 始终是同一个对象。

        :func:`load_config` 本来就把顶层 ``ollama`` 段落透传给 ``_load_llm``，两者共享
        一个实例；但直接 ``AppConfig()`` 构造时两个 ``default_factory`` 各造一份，改了
        其中一个另一个不动。设置抽屉保存模型后端时写的是 ``cfg.llm.ollama``，若两者
        分家，读 ``cfg.ollama`` 的那些地方就会一直用着旧地址——而且不会有任何报错。
        """
        if self.llm.ollama is not self.ollama:
            self.llm.ollama = self.ollama

    @property
    def nt_db_dir(self) -> Path:
        base = self.tencent_files_dir or _default_tencent_files()
        return base / self.qq_uin / "nt_qq" / "nt_db"

    @property
    def account_decrypted_dir(self) -> Path:
        return self.paths.decrypted_dir / self.qq_uin


def load_config(
    path: Path | None = None,
    *,
    path_base: Path | None = None,
) -> AppConfig:
    """Load configuration with an injectable base for relative data paths.

    Existing CLI/Web callers omit ``path_base`` and keep resolving relative paths
    from the repository root. The desktop sidecar passes ``DesktopPaths.local_root``
    so both defaults and values such as ``data/reports`` land under LocalAppData,
    while ``config.yaml`` itself can remain under Roaming AppData.
    """
    cfg_path = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    base_root = ROOT if path_base is None else Path(path_base)
    if not base_root.is_absolute():
        raise ValueError(f"path_base 必须是绝对路径：{base_root}")
    data_root = base_root / "data"

    raw: dict[str, Any] = {}
    if cfg_path.is_file():
        with cfg_path.open(encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}

    ollama_raw = raw.get("ollama") or {}
    llm_raw = raw.get("llm") or {}
    paths_raw = raw.get("paths") or {}
    decrypt_raw = raw.get("decrypt") or {}
    onebot_raw = raw.get("onebot") or {}
    web_raw = raw.get("web") or {}
    summary_raw = raw.get("summary") or {}

    paths = PathsConfig(
        decrypted_dir=_as_path(
            paths_raw.get("decrypted_dir"),
            data_root / "decrypted",
            base=base_root,
        ),
        reports_dir=_as_path(
            paths_raw.get("reports_dir"),
            data_root / "reports",
            base=base_root,
        ),
        state_file=_as_path(
            paths_raw.get("state_file"),
            data_root / "state.json",
            base=base_root,
        ),
    )
    ollama = OllamaConfig(
        base_url=str(ollama_raw.get("base_url", "http://127.0.0.1:11434")),
        model=str(ollama_raw.get("model", "qwen3:8b")),
        timeout_seconds=int(ollama_raw.get("timeout_seconds", 180)),
    )
    llm = _load_llm(llm_raw, ollama)
    decrypt = DecryptConfig(
        force=bool(decrypt_raw.get("force", False)),
        databases=list(decrypt_raw.get("databases") or DecryptConfig().databases),
    )
    http_port_raw = onebot_raw.get("http_port")
    onebot = OneBotConfig(
        enabled=bool(onebot_raw.get("enabled", False)),
        mode=str(onebot_raw.get("mode", "reverse_ws")),
        host=str(onebot_raw.get("host", "127.0.0.1")),
        port=int(onebot_raw.get("port", 8082)),
        path=str(onebot_raw.get("path", "/")),
        url=str(onebot_raw.get("url", "ws://127.0.0.1:3001")),
        access_token=str(onebot_raw.get("access_token", "")),
        enable_http_webhook=bool(onebot_raw.get("enable_http_webhook", False)),
        http_webhook_path=str(onebot_raw.get("http_webhook_path", "/onebot/event")),
        http_port=int(http_port_raw) if http_port_raw is not None else None,
        db_path=_as_path(
            onebot_raw.get("db_path"),
            data_root / "onebot" / "messages.db",
            base=base_root,
        ),
        digest_interval_minutes=int(onebot_raw.get("digest_interval_minutes", 60)),
    )
    web = WebConfig(
        host=str(web_raw.get("host", "127.0.0.1")),
        port=int(web_raw.get("port", 8090)),
        open_browser=bool(web_raw.get("open_browser", True)),
    )
    # 段落写成 `summary:` 却不带 prompt（或写成 null）时取空串，与整段缺失同义。
    summary = SummaryConfig(prompt=str(summary_raw.get("prompt") or ""))

    tencent = raw.get("tencent_files_dir")
    interval = int(
        os.environ.get(
            "DIGEST_INTERVAL_MINUTES",
            raw.get("scan_interval_minutes", 1440),
        )
    )

    return AppConfig(
        qq_uin=str(raw.get("qq_uin", "")),
        tencent_files_dir=Path(tencent) if tencent else None,
        scan_interval_minutes=interval,
        lookback_hours=int(raw.get("lookback_hours", 24)),
        max_messages_per_group=int(raw.get("max_messages_per_group", 300)),
        group_whitelist=[str(x) for x in (raw.get("group_whitelist") or [])],
        min_messages_to_summarize=int(raw.get("min_messages_to_summarize", 5)),
        ollama=ollama,
        llm=llm,
        paths=paths,
        decrypt=decrypt,
        onebot=onebot,
        web=web,
        summary=summary,
        schedule_raw=raw.get("schedule"),
    )


def _as_path(value: Any, default: Path, *, base: Path = ROOT) -> Path:
    if not value:
        return default
    path = Path(str(value))
    return path if path.is_absolute() else base / path


def _load_llm(llm_raw: dict[str, Any], ollama: OllamaConfig) -> LLMConfig:
    """从 ``llm`` 段落构造 :class:`LLMConfig`；本机 ollama 仍复用顶层 ``ollama`` 段落。

    这样既不新增第二处 ollama 配置（免得两处漂移），又让云端后端有独立的
    ``llm.openai`` 段落。``provider`` 非法或缺省一律回落 ``ollama``——摘要是核心功能，
    宁可退回默认本地后端，也不让一个拼错的值把整轮总结卡死。

    云端 API Key 优先取配置值，为空则回退环境变量 :data:`LLM_API_KEY_ENV`。
    """
    provider = str(llm_raw.get("provider") or "ollama").strip().lower()
    if provider not in LLM_PROVIDERS:
        provider = "ollama"
    openai_raw = llm_raw.get("openai") or {}
    api_key = str(openai_raw.get("api_key") or "").strip()
    if not api_key:
        api_key = os.environ.get(LLM_API_KEY_ENV, "").strip()
    openai_cfg = OpenAIConfig(
        base_url=str(openai_raw.get("base_url") or DEFAULT_OPENAI_BASE_URL).strip(),
        api_key=api_key,
        model=str(openai_raw.get("model") or DEFAULT_OPENAI_MODEL).strip(),
        timeout_seconds=int(openai_raw.get("timeout_seconds", 180)),
    )
    return LLMConfig(provider=provider, ollama=ollama, openai=openai_cfg)


# --------------------------------------------------------------------------- #
# ConfigWriter（design.md「组件与接口 → 5. ConfigWriter」）
# --------------------------------------------------------------------------- #
#
# 本项目此前只读配置。写回能力服务 Web 控制台上的两个用例：保存定时设置（需求 4）
# 与保存总结提示词。接口刻意收得很窄——按段落整体替换，且只收**纯 dict**：
#
# - 不 import ScheduleConfig（它住在 schedule.py，那里会 import apscheduler）。
#   config.py 保持依赖图的叶子，scripts/probe_*.py 等路径不会被拖进调度库。
# - 不从 AppConfig 反向生成 YAML。AppConfig.scan_interval_minutes 可能已被环境变量
#   DIGEST_INTERVAL_MINUTES 覆盖，PathsConfig 里的值已经是解析成绝对路径的 Path，
#   任何「反序列化回 YAML」的做法都会把这些派生值写进文件。写回一律在**重新
#   safe_load 出来的原始 dict** 上做局部替换（需求 4.2 与 10.8 由此同时成立）。
#
# 已知取舍（requirements.md A7）：safe_load → safe_dump 的往返会丢掉 config.yaml 里
# 的注释与空行。缓解手段只有覆盖前的 .bak 备份。


class ConfigWriteError(RuntimeError):
    """写回 ``config.yaml`` 失败，原文件未被改动（需求 4.5）。"""


# config.yaml 的读-改-写临界区。ThreadingHTTPServer 每请求一线程，两个并发的
# PUT /api/schedule 若同时读-改-写，后写的那次带着改前的快照落盘，会丢掉另一次修改。
# 锁放在 writer 内部，调用方不需要知道它存在。
_write_lock = threading.Lock()

#: ``schedule`` 段落在 ``config.yaml`` 顶层的键名。
SCHEDULE_KEY = "schedule"

#: ``summary`` 段落（总结提示词）在 ``config.yaml`` 顶层的键名。
SUMMARY_KEY = "summary"


def read_config_values(
    keys: Iterable[str],
    *,
    path: Path | None = None,
) -> dict[str, Any]:
    """读出 ``config.yaml`` 里若干顶层键的**原始**值（未经 :func:`load_config` 加工）。

    :param keys: 要取的顶层键名。
    :param path: 源文件，默认 :data:`DEFAULT_CONFIG_PATH`。
    :return: 只含实际存在的键；文件不存在、为空或顶层不是映射时是空 dict。

    存在的意义是「写回前先看清磁盘上现在是什么」。:class:`AppConfig` 不能拿来当这个
    依据：它的值可能来自环境变量兜底（``llm.openai.api_key`` 就是），也可能已经被解析
    成 ``Path``，照它写回去会把派生值固化进文件，甚至把一个本来只存在于环境变量里的
    密钥落到盘上。
    """
    cfg_path = path or DEFAULT_CONFIG_PATH
    if not cfg_path.is_file():
        return {}
    try:
        raw = _read_raw_mapping(cfg_path)
    except ConfigWriteError:
        # 顶层不是映射：这里是只读路径，交给随后的写入去报错更合适。
        return {}
    return {key: raw[key] for key in keys if key in raw}


def write_config_values(
    values: Mapping[str, Any],
    *,
    path: Path | None = None,
) -> Path:
    """把若干顶层键一次性写回 ``config.yaml``，其余键原样保留。

    :param values: 顶层键 → 值。值必须是可直接 ``yaml.safe_dump`` 的纯数据
        （``bool`` / ``int`` / ``str`` / ``list`` / ``dict``），一般由
        ``schedule.to_yaml_section()`` 之类产出。本函数不认识任何业务对象，也不做
        业务校验——校验是调用方在写盘**之前**的责任（需求 5.4 要求校验失败时磁盘
        不被动过）。
    :param path: 目标文件，默认 :data:`DEFAULT_CONFIG_PATH`。
    :return: 有备份时返回 ``.bak`` 路径，无备份（原文件不存在）时返回目标文件路径。
    :raises ConfigWriteError: 任一步失败。此时目标文件内容与调用前完全相同，
        临时文件已被清理。

    一次能写多个键，是因为有些设置天然跨段落：模型后端同时落在顶层 ``ollama`` 和
    ``llm`` 两段，分两次写就会出现「地址已改、后端还没切」的中间态，中途失败更是直接
    留下一份自相矛盾的配置。

    写入顺序（需求 4.3、4.4）：

    1. 读现有文本并 ``yaml.safe_load``，在结果上逐键赋值。``dict`` 保序，因此已存在的
       键是原地替换、位置不变；不存在时追加到末尾。
    2. 写同目录临时文件，``flush()`` + ``os.fsync()`` 确保内容真的落盘。
    3. ``shutil.copy2`` 备份为 ``config.yaml.bak``。
    4. ``os.replace`` 原子替换目标文件。

    备份夹在「临时文件写好」之后、「替换」之前不是随意排的：这样「备份存在」蕴含
    「新内容已完整落盘」，而备份自身失败时目标文件还一个字节都没被动过。

    ``os.replace`` 在 Windows 上走 ``MoveFileEx(MOVEFILE_REPLACE_EXISTING)``，同卷内
    是原子替换。已知失败场景：目标文件正被另一进程以不含 ``FILE_SHARE_DELETE`` 的方式
    打开（编辑器锁文件、杀软扫描）时抛 ``PermissionError``；该异常同样被收敛成
    :class:`ConfigWriteError`，原文件保持不变。
    """
    cfg_path = path or DEFAULT_CONFIG_PATH
    tmp_path = cfg_path.with_name(cfg_path.name + ".tmp")
    # 用 with_name 拼后缀，不能用 with_suffix(".bak")——后者替换最后一个后缀，
    # 会得到 config.bak，与需求 4.4 要求的 config.yaml.bak 不符。
    backup_path = cfg_path.with_name(cfg_path.name + ".bak")

    with _write_lock:
        existed = False
        try:
            # 需求 4.7：文件不存在时从空映射起手，跳过备份，写出只含新键的新文件。
            existed = cfg_path.is_file()
            raw = _read_raw_mapping(cfg_path) if existed else {}
            raw.update(values)

            text = yaml.safe_dump(
                raw,
                allow_unicode=True,  # 中文值按原样写出，不转义成 \uXXXX
                sort_keys=False,  # 保住既有键顺序，diff 才干净
                default_flow_style=False,
            )
            _write_tmp(tmp_path, text)

            if existed:
                shutil.copy2(cfg_path, backup_path)
            os.replace(tmp_path, cfg_path)
        except ConfigWriteError:
            # 已经带好中文原因（顶层不是映射），不再套一层前缀。
            _discard(tmp_path)
            raise
        except Exception as exc:
            _discard(tmp_path)
            raise ConfigWriteError(f"写回 config.yaml 失败：{exc}") from exc

    return backup_path if existed else cfg_path


def write_config_section(
    key: str,
    section: dict[str, Any],
    *,
    path: Path | None = None,
) -> Path:
    """把 ``section`` 写入 ``config.yaml`` 的 ``key`` 键，见 :func:`write_config_values`。"""
    return write_config_values({key: section}, path=path)


def write_schedule_section(
    section: dict[str, Any],
    *,
    path: Path | None = None,
) -> Path:
    """把 ``section`` 写入 ``schedule`` 段落，见 :func:`write_config_values`。"""
    return write_config_values({SCHEDULE_KEY: section}, path=path)


def _write_tmp(tmp_path: Path, text: str) -> None:
    """把 ``text`` 写进同目录临时文件，并确保内容真的落到设备。

    ``flush()`` 只是把内容交给操作系统缓冲，``os.fsync`` 才落盘。少了这一步，
    「备份存在即新内容已完整落盘」这条不变量在断电或崩溃时就不成立了。
    """
    with tmp_path.open("w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())


def _read_raw_mapping(cfg_path: Path) -> dict[str, Any]:
    """读出目标文件现有内容。空文件视为空映射；顶层不是映射则拒绝写入。

    顶层非映射（例如整个文件是一个列表）时不能写：``raw["schedule"] = section`` 要么
    抛类型错误，要么把原内容整段丢掉。这里提前拒绝，让原文件保持不变。
    """
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    if raw is None:  # 空文件 / 只有注释
        return {}
    if not isinstance(raw, dict):
        raise ConfigWriteError(
            f"写回 config.yaml 失败：{cfg_path.name} 顶层不是键值映射"
            f"（实际为 {type(raw).__name__}）"
        )
    return raw


def _discard(tmp_path: Path) -> None:
    """删除写失败留下的临时文件。清理自身的异常不能盖住真正的失败原因。"""
    try:
        tmp_path.unlink(missing_ok=True)
    except OSError:
        pass
