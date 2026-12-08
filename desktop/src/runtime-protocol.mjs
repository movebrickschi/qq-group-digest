import { TextDecoder } from "node:util";

import { redactText } from "./desktop-logger.mjs";

export const RUNTIME_PROTOCOL_VERSION = 1;
export const RUNTIME_MESSAGE_PREFIX = "QQDIGEST_RUNTIME ";
export const DEFAULT_MAX_LINE_BYTES = 1024 * 1024;

const EVENTS = new Set(["ready", "snapshot", "error", "fatal", "stopped"]);
const decoder = new TextDecoder("utf-8", { fatal: true });

export class RuntimeProtocolError extends Error {
  constructor(code, message) {
    super(message);
    this.name = "RuntimeProtocolError";
    this.code = code;
  }
}

function record(value, label) {
  if (value === null || typeof value !== "object" || Array.isArray(value)) {
    throw new RuntimeProtocolError("schema", `${label} 必须是对象`);
  }
  return value;
}

export function validateRuntimeMessage(value) {
  const message = record(value, "runtime 消息");
  if (message.protocol_version !== RUNTIME_PROTOCOL_VERSION) {
    throw new RuntimeProtocolError(
      "version",
      `不支持的 runtime 协议版本：${String(message.protocol_version)}`,
    );
  }
  if (typeof message.event !== "string" || !EVENTS.has(message.event)) {
    throw new RuntimeProtocolError("event", "runtime 事件类型无效");
  }
  if (["ready", "snapshot", "stopped"].includes(message.event)) {
    record(message.snapshot, "runtime 快照");
  }
  if (["error", "fatal"].includes(message.event) && typeof message.error !== "string") {
    throw new RuntimeProtocolError("schema", "runtime 错误消息无效");
  }
  return message;
}

export function validateBootstrapSnapshot(value) {
  const snapshot = record(value, "runtime 快照");
  const web = record(snapshot.web, "Web 状态");
  if (web.ready !== true) {
    throw new RuntimeProtocolError("not-ready", "runtime Web 控制面尚未就绪");
  }
  if (typeof web.origin !== "string" || typeof web.bootstrap_url !== "string") {
    throw new RuntimeProtocolError("schema", "runtime 未提供 Web 启动地址");
  }
  let origin;
  let bootstrap;
  try {
    origin = new URL(web.origin);
    bootstrap = new URL(web.bootstrap_url);
  } catch {
    throw new RuntimeProtocolError("url", "runtime Web 地址无效");
  }
  const validOrigin =
    origin.protocol === "http:" &&
    origin.hostname === "127.0.0.1" &&
    origin.port !== "" &&
    origin.username === "" &&
    origin.password === "" &&
    origin.pathname === "/" &&
    origin.search === "" &&
    origin.hash === "";
  const tokens = bootstrap.searchParams.getAll("token");
  const validBootstrap =
    bootstrap.origin === origin.origin &&
    bootstrap.protocol === "http:" &&
    bootstrap.hostname === "127.0.0.1" &&
    bootstrap.username === "" &&
    bootstrap.password === "" &&
    bootstrap.pathname === "/__qqdigest_bootstrap" &&
    [...bootstrap.searchParams.keys()].every((key) => key === "token") &&
    tokens.length === 1 &&
    /^[A-Za-z0-9_-]{32,}$/.test(tokens[0]) &&
    bootstrap.hash === "";
  if (!validOrigin || !validBootstrap) {
    throw new RuntimeProtocolError("url", "runtime Web 启动地址越界");
  }
  return { origin: origin.origin, bootstrapUrl: bootstrap.href };
}

function safeString(value) {
  return typeof value === "string" ? value.slice(0, 2000) : null;
}

function safeError(value) {
  return typeof value === "string"
    ? redactText(value, { maxLength: 2_000 })
    : null;
}

function safeImageUrl(value, kind) {
  if (typeof value !== "string" || value.length > 900_000) return null;
  if (kind === "qr" && /^data:image\/(png|jpeg|gif);base64,[A-Za-z0-9+/=\r\n]+$/u.test(value)) {
    return value;
  }
  let parsed;
  try {
    parsed = new URL(value);
  } catch {
    return null;
  }
  if (
    parsed.protocol !== "https:" ||
    parsed.username !== "" ||
    parsed.password !== "" ||
    parsed.port !== "" ||
    parsed.hash !== ""
  ) {
    return null;
  }
  if (kind === "qr") {
    return parsed.hostname === "ptlogin2.qq.com" || parsed.hostname.endsWith(".ptlogin2.qq.com")
      ? parsed.href
      : null;
  }
  return parsed.hostname === "qlogo.cn" || parsed.hostname.endsWith(".qlogo.cn")
    ? parsed.href
    : null;
}

export function toPublicRuntimeState(value) {
  const snapshot = record(value, "runtime 快照");
  const web = snapshot.web && typeof snapshot.web === "object" ? snapshot.web : {};
  const onebot =
    snapshot.onebot && typeof snapshot.onebot === "object" ? snapshot.onebot : {};
  const napcat =
    snapshot.napcat && typeof snapshot.napcat === "object" ? snapshot.napcat : {};
  const scheduler =
    snapshot.scheduler && typeof snapshot.scheduler === "object"
      ? snapshot.scheduler
      : {};
  const jobs = snapshot.jobs && typeof snapshot.jobs === "object" ? snapshot.jobs : {};
  return JSON.parse(
    JSON.stringify({
      state: safeString(snapshot.state) ?? "unknown",
      // Anything but an explicit local mode keeps the stricter NapCat readiness.
      mode: snapshot.mode === "local" ? "local" : "napcat",
      ready: snapshot.ready === true,
      error: safeError(snapshot.error),
      web: { ready: web.ready === true },
      napcat: {
        state: safeString(napcat.state) ?? "unknown",
        ready: napcat.ready === true,
        online: napcat.online === true,
        offline: napcat.offline === true,
        self_id: safeString(napcat.self_id),
        nickname: safeString(napcat.nickname),
        avatar_url: safeImageUrl(napcat.avatar_url, "avatar"),
        qr_code: safeImageUrl(napcat.qr_code, "qr"),
        error: safeError(napcat.error),
      },
      onebot: {
        state: safeString(onebot.state) ?? "unknown",
        ready: onebot.ready === true,
        connected: onebot.connected === true,
        mode: safeString(onebot.mode),
        self_id: safeString(onebot.self_id),
        error: safeError(onebot.error),
        received: Number.isSafeInteger(onebot.received) ? onebot.received : 0,
        stored: Number.isSafeInteger(onebot.stored) ? onebot.stored : 0,
        skipped: Number.isSafeInteger(onebot.skipped) ? onebot.skipped : 0,
      },
      scheduler,
      jobs,
    }),
  );
}

export class RuntimeLineParser {
  #buffer = Buffer.alloc(0);

  constructor({ maxLineBytes = DEFAULT_MAX_LINE_BYTES } = {}) {
    if (!Number.isSafeInteger(maxLineBytes) || maxLineBytes < 128) {
      throw new TypeError("maxLineBytes 必须是至少 128 的整数");
    }
    this.maxLineBytes = maxLineBytes;
  }

  push(chunk) {
    const incoming = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
    this.#buffer = Buffer.concat([this.#buffer, incoming]);
    const entries = [];
    while (true) {
      const newline = this.#buffer.indexOf(0x0a);
      if (newline < 0) break;
      let line = this.#buffer.subarray(0, newline);
      this.#buffer = this.#buffer.subarray(newline + 1);
      if (line.length > 0 && line[line.length - 1] === 0x0d) {
        line = line.subarray(0, -1);
      }
      entries.push(this.#parseLine(line));
    }
    if (this.#buffer.length > this.maxLineBytes) {
      throw new RuntimeProtocolError("line-too-large", "runtime 输出行超过安全上限");
    }
    return entries;
  }

  finish() {
    if (this.#buffer.length === 0) return [];
    const line = this.#buffer;
    this.#buffer = Buffer.alloc(0);
    if (line.every((byte) => byte === 0x20 || byte === 0x09 || byte === 0x0d)) {
      return [];
    }
    throw new RuntimeProtocolError("partial-line", "runtime 退出时留下不完整输出");
  }

  #parseLine(line) {
    if (line.length > this.maxLineBytes) {
      throw new RuntimeProtocolError("line-too-large", "runtime 输出行超过安全上限");
    }
    let text;
    try {
      text = decoder.decode(line);
    } catch {
      throw new RuntimeProtocolError("utf8", "runtime 输出不是有效 UTF-8");
    }
    if (!text.startsWith(RUNTIME_MESSAGE_PREFIX)) {
      return { kind: "diagnostic", text: redactText(text) };
    }
    let value;
    try {
      value = JSON.parse(text.slice(RUNTIME_MESSAGE_PREFIX.length));
    } catch {
      throw new RuntimeProtocolError("json", "runtime 协议行不是有效 JSON");
    }
    return { kind: "message", message: validateRuntimeMessage(value) };
  }
}
