import assert from "node:assert/strict";
import { mkdtemp, readFile, readdir, rm } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import { RotatingFileLogger, redactText } from "../src/desktop-logger.mjs";

const canaries = [
  "bearer-canary",
  "credential-canary",
  "cookie-canary",
  "token-canary",
  "url-canary",
  "qr-canary",
  "env-canary",
  "png-canary",
];

test("desktop redaction removes credentials, URL queries, QR and data URIs", () => {
  const value = redactText(
    "Authorization: Bearer bearer-canary Credential=credential-canary " +
      "Cookie=sid=cookie-canary token=token-canary " +
      "https://127.0.0.1/start?token=url-canary qrcode=qr-canary " +
      "NAPCAT_WEBUI_SECRET_KEY=env-canary data:image/png;base64,png-canary",
  );
  for (const canary of canaries) assert.doesNotMatch(value, new RegExp(canary, "u"));
  assert.match(value, /\[REDACTED\]/u);
});

test("desktop logger rotates bounded files and redacts before disk", async () => {
  const directory = await mkdtemp(path.join(os.tmpdir(), "qqdigest-log-"));
  try {
    const logger = new RotatingFileLogger({
      directory,
      filename: "desktop.log",
      maxBytes: 240,
      backupCount: 2,
      clock: () => new Date("2025-01-01T00:00:00.000Z"),
    });
    for (let index = 0; index < 30; index += 1) {
      logger.write({
        level: "error",
        component: "runtime",
        action: "stderr",
        attempt: index,
        result: "failed",
        errorCode: "sidecar",
        message: `Bearer bearer-canary token=token-canary ${"x".repeat(50)}`,
      });
    }

    const files = (await readdir(directory)).filter((name) => name.startsWith("desktop.log"));
    assert.ok(files.length >= 1 && files.length <= 3);
    const contents = (
      await Promise.all(files.map((name) => readFile(path.join(directory, name), "utf8")))
    ).join("\n");
    assert.doesNotMatch(contents, /bearer-canary|token-canary/u);
    assert.match(contents, /\[REDACTED\]/u);
    assert.doesNotMatch(contents, /config_path|bootstrap_url|process\.env/u);
  } finally {
    await rm(directory, { recursive: true, force: true, maxRetries: 5, retryDelay: 50 });
  }
});

test("desktop logger accepts only stable diagnostic fields", async () => {
  const directory = await mkdtemp(path.join(os.tmpdir(), "qqdigest-log-fields-"));
  try {
    const logger = new RotatingFileLogger({ directory, filename: "desktop.log" });
    logger.write({
      level: "info",
      component: "main",
      action: "start",
      result: "ok",
      environment: "env-canary",
      snapshot: "token-canary",
    });
    const contents = await readFile(path.join(directory, "desktop.log"), "utf8");
    assert.doesNotMatch(contents, /environment|snapshot|env-canary|token-canary/u);
    assert.match(contents, /component=main action=start result=ok/u);
  } finally {
    await rm(directory, { recursive: true, force: true, maxRetries: 5, retryDelay: 50 });
  }
});
