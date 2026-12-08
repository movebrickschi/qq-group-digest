import assert from "node:assert/strict";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import {
  RUNTIME_MESSAGE_PREFIX,
  RuntimeLineParser,
  RuntimeProtocolError,
  toPublicRuntimeState,
  validateBootstrapSnapshot,
  validateRuntimeMessage,
} from "../src/runtime-protocol.mjs";
import {
  isAllowedLoopbackNavigation,
  resolveRendererAsset,
} from "../src/app-protocol.mjs";

const root = path.dirname(fileURLToPath(import.meta.url));

function readyMessage() {
  return {
    protocol_version: 1,
    event: "ready",
    snapshot: {
      state: "running",
      ready: true,
      config_path: "C:/private/config.yaml",
      paths: { local_root: "C:/private/local" },
      web: {
        ready: true,
        origin: "http://127.0.0.1:45123",
        bootstrap_url:
          "http://127.0.0.1:45123/__qqdigest_bootstrap?token=abcdefghijklmnopqrstuvwxyzABCDEFGH_1234",
      },
      onebot: {
        state: "connected",
        ready: true,
        connected: true,
        self_id: "123456789",
        endpoint: "ws://127.0.0.1:40000/",
        received: 2,
        stored: 1,
        skipped: 1,
      },
      scheduler: { running: false },
      jobs: { job: { state: "idle" } },
    },
  };
}

test("parser accepts fragmented protocol lines and redacts diagnostics", () => {
  const parser = new RuntimeLineParser();
  const line = `${RUNTIME_MESSAGE_PREFIX}${JSON.stringify(readyMessage())}\n`;
  assert.deepEqual(parser.push("diagnostic with token=secret\n"), [
    { kind: "diagnostic", text: "diagnostic with token=[REDACTED]" },
  ]);
  assert.deepEqual(parser.push(line.slice(0, 19)), []);
  const entries = parser.push(line.slice(19));
  assert.equal(entries.length, 1);
  assert.equal(entries[0].message.event, "ready");
  assert.deepEqual(parser.finish(), []);
});

test("parser rejects invalid versions, oversized lines, and partial output", () => {
  const parser = new RuntimeLineParser({ maxLineBytes: 256 });
  const bad = `${RUNTIME_MESSAGE_PREFIX}${JSON.stringify({ protocol_version: 2, event: "ready", snapshot: {} })}\n`;
  assert.throws(() => parser.push(bad), RuntimeProtocolError);
  const oversized = new RuntimeLineParser({ maxLineBytes: 128 });
  assert.throws(() => oversized.push("x".repeat(129)), /安全上限/);
  const partial = new RuntimeLineParser();
  partial.push(RUNTIME_MESSAGE_PREFIX);
  assert.throws(() => partial.finish(), /不完整/);
});

test("bootstrap validation is loopback-only and public state strips secrets", () => {
  const message = readyMessage();
  const bootstrap = validateBootstrapSnapshot(message.snapshot);
  assert.equal(bootstrap.origin, "http://127.0.0.1:45123");
  const publicState = toPublicRuntimeState(message.snapshot);
  const serialized = JSON.stringify(publicState);
  assert.equal(publicState.onebot.self_id, "123456789");
  assert.equal(publicState.web.ready, true);
  assert.doesNotMatch(serialized, /bootstrap|token|config_path|local_root|endpoint/);

  message.snapshot.web.bootstrap_url =
    "http://localhost:45123/__qqdigest_bootstrap?token=abcdefghijklmnopqrstuvwxyzABCDEFGH_1234";
  assert.throws(() => validateBootstrapSnapshot(message.snapshot), /越界/);
});

test("app protocol uses an exact asset allowlist and blocks navigation escapes", () => {
  const rendererRoot = path.join(root, "..", "src", "renderer");
  const asset = resolveRendererAsset("app://renderer/app.js", rendererRoot);
  assert.equal(asset.filePath, path.join(rendererRoot, "app.js"));
  assert.equal(asset.contentType, "text/javascript; charset=utf-8");
  for (const value of [
    "app://renderer/../main.mjs",
    "app://attacker/app.js",
    "app://renderer/app.js?x=1",
    "https://renderer/app.js",
  ]) {
    assert.throws(() => resolveRendererAsset(value, rendererRoot));
  }
  assert.equal(
    isAllowedLoopbackNavigation(
      "http://127.0.0.1:45123/api/status",
      "http://127.0.0.1:45123",
    ),
    true,
  );
  assert.equal(
    isAllowedLoopbackNavigation(
      "http://127.0.0.1:45124/",
      "http://127.0.0.1:45123",
    ),
    false,
  );
  assert.equal(
    isAllowedLoopbackNavigation(
      "http://attacker@127.0.0.1:45123/",
      "http://127.0.0.1:45123",
    ),
    false,
  );
});


test("parser rejects invalid UTF-8, malformed JSON, and strict schema violations", () => {
  const invalidUtf8 = new RuntimeLineParser();
  assert.throws(
    () => invalidUtf8.push(Buffer.from([0xff, 0x0a])),
    (error) => error instanceof RuntimeProtocolError && error.code === "utf8",
  );

  const malformed = new RuntimeLineParser();
  assert.throws(
    () => malformed.push(`${RUNTIME_MESSAGE_PREFIX}{]\n`),
    (error) => error instanceof RuntimeProtocolError && error.code === "json",
  );

  for (const value of [null, [], "message", 1]) {
    assert.throws(
      () => validateRuntimeMessage(value),
      (error) => error instanceof RuntimeProtocolError && error.code === "schema",
    );
  }
  for (const value of [
    { protocol_version: 1, event: "unknown" },
    { protocol_version: 1, event: "ready" },
    { protocol_version: 1, event: "snapshot", snapshot: [] },
    { protocol_version: 1, event: "error", error: { message: "secret" } },
    { protocol_version: 1, event: "fatal" },
  ]) {
    assert.throws(() => validateRuntimeMessage(value), RuntimeProtocolError);
  }
});

test("parser enforces byte boundaries for terminated, fragmented, and CRLF lines", () => {
  const exact = new RuntimeLineParser({ maxLineBytes: 128 });
  const entries = exact.push(Buffer.concat([Buffer.alloc(128, 0x61), Buffer.from("\r\n")]));
  assert.equal(entries.length, 1);
  assert.equal(entries[0].kind, "diagnostic");

  const terminated = new RuntimeLineParser({ maxLineBytes: 128 });
  assert.throws(
    () => terminated.push(Buffer.concat([Buffer.alloc(129, 0x61), Buffer.from("\n")])),
    (error) => error instanceof RuntimeProtocolError && error.code === "line-too-large",
  );

  const fragmented = new RuntimeLineParser({ maxLineBytes: 128 });
  assert.deepEqual(fragmented.push(Buffer.alloc(100, 0x61)), []);
  assert.throws(
    () => fragmented.push(Buffer.alloc(29, 0x61)),
    (error) => error instanceof RuntimeProtocolError && error.code === "line-too-large",
  );
});

test("bootstrap and app URLs reject ambiguous queries and encoded traversal", () => {
  const snapshot = readyMessage().snapshot;
  const base = "http://127.0.0.1:45123/__qqdigest_bootstrap";
  for (const url of [
    base,
    `${base}?token=abcdefghijklmnopqrstuvwxyzABCDEFGH_1234&token=duplicate`,
    `${base}?token=abcdefghijklmnopqrstuvwxyzABCDEFGH_1234&next=/`,
    `${base}?token=short`,
    `${base}?token=abcdefghijklmnopqrstuvwxyzABCDEFGH_1234#fragment`,
    `http://attacker@127.0.0.1:45123/__qqdigest_bootstrap?token=abcdefghijklmnopqrstuvwxyzABCDEFGH_1234`,
  ]) {
    snapshot.web.bootstrap_url = url;
    assert.throws(() => validateBootstrapSnapshot(snapshot), /越界/);
  }

  const rendererRoot = path.join(root, "..", "src", "renderer");
  for (const value of [
    "app://renderer/%2e%2e/main.mjs",
    "app://renderer/%252e%252e/main.mjs",
    "app://renderer/..\\main.mjs",
    "app://renderer/app.js%00.css",
    "app://renderer//app.js",
    "app://renderer/app.js#fragment",
  ]) {
    assert.throws(() => resolveRendererAsset(value, rendererRoot));
  }
});

test("public runtime state redacts error canaries but preserves only trusted QR data", () => {
  const snapshot = readyMessage().snapshot;
  snapshot.error = "Bearer root-canary token=state-token-canary";
  snapshot.napcat = {
    state: "qr_required",
    error: "Credential=napcat-canary https://127.0.0.1/?token=url-canary",
    qr_code: "data:image/png;base64,cXItY2FuYXJ5",
    webui_token: "must-never-forward",
  };
  snapshot.onebot.error = "Cookie=sid=cookie-canary";
  const publicState = toPublicRuntimeState(snapshot);
  const serialized = JSON.stringify(publicState);
  for (const canary of [
    "root-canary",
    "state-token-canary",
    "napcat-canary",
    "url-canary",
    "cookie-canary",
    "must-never-forward",
  ]) {
    assert.doesNotMatch(serialized, new RegExp(canary, "u"));
  }
  assert.equal(publicState.napcat.qr_code, "data:image/png;base64,cXItY2FuYXJ5");
});
