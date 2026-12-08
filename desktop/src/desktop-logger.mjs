import {
  appendFileSync,
  existsSync,
  lstatSync,
  mkdirSync,
  renameSync,
  rmSync,
  statSync,
} from "node:fs";
import path from "node:path";

const REDACTED = "[REDACTED]";
const SENSITIVE_NAME =
  "(?:authorization|proxy-authorization|credential|cookie|set-cookie|" +
  "access[_-]?token|token|secret|password|passwd|qrcode|qr[_-]?code|uin|self[_-]?id|" +
  "[A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|CREDENTIAL|COOKIE|QRCODE|QR_CODE|UIN)[A-Z0-9_]*)";
const sensitiveAssignment = new RegExp(
  `(\\b${SENSITIVE_NAME}\\b\\s*[:=]\\s*)(?:\"[^\"]*\"|'[^']*'|[^\\s,;\\]\\}]+)`,
  "giu",
);
const sensitiveField = /^(?:authorization|proxy-authorization|credential|cookie|set-cookie|access[_-]?token|token|secret|password|passwd|qrcode|qr[_-]?code|uin|self[_-]?id)$/iu;

export function redactText(input, { maxLength = 2_000 } = {}) {
  if (!Number.isSafeInteger(maxLength) || maxLength < 32) {
    throw new TypeError("maxLength 必须是至少 32 的整数");
  }
  let value = String(input ?? "").replaceAll("\0", "");
  value = value.replace(
    /data:image\/(?:png|jpeg|gif|webp);base64,[A-Za-z0-9+/=_\r\n-]+/giu,
    `data:image/${REDACTED}`,
  );
  value = value.replace(/\bBearer\s+[^\s,;]+/giu, `Bearer ${REDACTED}`);
  value = value.replace(/\b(?:https?|wss?):\/\/[^\s<>"']+/giu, (url) => {
    const query = url.indexOf("?");
    if (query < 0) return url;
    const match = url.match(/[.),;\]}]+$/u);
    const trailing = match?.[0] ?? "";
    const clean = trailing ? url.slice(0, -trailing.length) : url;
    return `${clean.slice(0, clean.indexOf("?"))}?${REDACTED}${trailing}`;
  });
  value = value.replace(sensitiveAssignment, (_match, prefix) => `${prefix}${REDACTED}`);
  return value.replace(/\s+/gu, " ").trim().slice(0, maxLength);
}

function stableValue(value, maxLength = 500) {
  return redactText(value, { maxLength }).replaceAll("\n", " ").replaceAll("\r", " ");
}

export class RotatingFileLogger {
  constructor({
    directory,
    filename = "desktop.log",
    maxBytes = 1_048_576,
    backupCount = 3,
    clock = () => new Date(),
  }) {
    if (typeof directory !== "string" || !path.isAbsolute(directory)) {
      throw new TypeError("日志目录必须是绝对路径");
    }
    if (path.basename(filename) !== filename || filename.length === 0) {
      throw new TypeError("日志文件名无效");
    }
    if (!Number.isSafeInteger(maxBytes) || maxBytes < 128) {
      throw new TypeError("日志轮转大小无效");
    }
    if (!Number.isSafeInteger(backupCount) || backupCount < 1 || backupCount > 20) {
      throw new TypeError("日志保留数量无效");
    }
    if (existsSync(directory) && lstatSync(directory).isSymbolicLink()) {
      throw new Error("日志目录不能是符号链接");
    }
    mkdirSync(directory, { recursive: true });
    if (lstatSync(directory).isSymbolicLink() || !lstatSync(directory).isDirectory()) {
      throw new Error("日志目录无效");
    }
    this.filePath = path.join(directory, filename);
    this.maxBytes = maxBytes;
    this.backupCount = backupCount;
    this.clock = clock;
  }

  write(details = {}) {
    const level = ["debug", "info", "warn", "error"].includes(details.level)
      ? details.level
      : "info";
    const fields = [`time=${this.clock().toISOString()}`, `level=${level}`];
    if (typeof details.component === "string") {
      fields.push(`component=${stableValue(details.component, 80)}`);
    }
    if (typeof details.action === "string") {
      fields.push(`action=${stableValue(details.action, 80)}`);
    }
    if (Number.isSafeInteger(details.attempt) && details.attempt >= 0) {
      fields.push(`attempt=${details.attempt}`);
    }
    if (typeof details.result === "string") {
      fields.push(`result=${stableValue(details.result, 80)}`);
    }
    if (typeof details.errorCode === "string") {
      fields.push(`error_code=${stableValue(details.errorCode, 80)}`);
    }
    if (typeof details.message === "string") {
      fields.push(`message=${stableValue(details.message)}`);
    }
    const line = `${fields.join(" ")}\n`;
    this.#rotateIfNeeded(Buffer.byteLength(line, "utf8"));
    appendFileSync(this.filePath, line, { encoding: "utf8", mode: 0o600 });
  }

  #rotateIfNeeded(incomingBytes) {
    if (!existsSync(this.filePath)) return;
    const currentBytes = statSync(this.filePath).size;
    if (currentBytes === 0 || currentBytes + incomingBytes <= this.maxBytes) return;
    const oldest = `${this.filePath}.${this.backupCount}`;
    rmSync(oldest, { force: true });
    for (let index = this.backupCount - 1; index >= 1; index -= 1) {
      const source = `${this.filePath}.${index}`;
      const destination = `${this.filePath}.${index + 1}`;
      if (!existsSync(source)) continue;
      rmSync(destination, { force: true });
      renameSync(source, destination);
    }
    const first = `${this.filePath}.1`;
    rmSync(first, { force: true });
    renameSync(this.filePath, first);
  }
}

export function safeDiagnosticFields(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) return {};
  const result = {};
  for (const [key, item] of Object.entries(value)) {
    if (sensitiveField.test(key)) result[key] = REDACTED;
    else if (typeof item === "string") result[key] = redactText(item);
  }
  return result;
}
