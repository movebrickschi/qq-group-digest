import assert from "node:assert/strict";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { RotatingFileLogger } from "../src/desktop-logger.mjs";

import {
  RuntimeSupervisor,
  RuntimeSupervisorError,
} from "../src/runtime-supervisor.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const fixture = path.join(here, "fixtures", "fake-runtime.mjs");

function supervisor(mode = "normal", options = {}) {
  return new RuntimeSupervisor({
    command: process.execPath,
    args: [fixture, mode],
    cwd: here,
    env: { ...process.env },
    readyTimeoutMs: 2_000,
    shutdownTimeoutMs: 500,
    ...options,
  });
}

test("supervisor consumes a fragmented fake runtime and shuts it down", async () => {
  const runtime = supervisor();
  const states = [];
  runtime.on("state", (state) => states.push(state));
  const ready = await runtime.start();

  assert.equal(ready.publicState.state, "running");
  assert.equal(ready.bootstrap.origin, "http://127.0.0.1:45123");
  assert.doesNotMatch(JSON.stringify(ready.publicState), /bootstrap|token|secret/);
  runtime.requestSnapshot();
  await new Promise((resolve) => setTimeout(resolve, 25));
  assert.ok(states.some((state) => state.ready));

  await runtime.stop();
  assert.equal(runtime.child, null);
});

test("supervisor rejects fatal startup and protocol version drift", async () => {
  const fatal = supervisor("fatal");
  await assert.rejects(fatal.start(), /fake startup failed/);
  await fatal.stop();

  const version = supervisor("version");
  await assert.rejects(
    version.start(),
    (error) => error instanceof RuntimeSupervisorError && error.code === "version",
  );
  await version.stop();
});

test("supervisor bounds output and force-terminates an unresponsive runtime", async () => {
  const oversized = supervisor("oversize", { maxLineBytes: 512 });
  await assert.rejects(oversized.start(), /安全上限/);
  await oversized.stop();

  let terminated = false;
  const hanging = supervisor("hang", {
    readyTimeoutMs: 50,
    terminate: (child) => {
      terminated = true;
      return child.kill();
    },
  });
  await assert.rejects(hanging.start(), /启动超时/);
  await hanging.stop();
  assert.equal(terminated, true);
});


test("supervisor performs only allowlisted recovery actions as one in-flight operation", async () => {
  const runtime = supervisor();
  await runtime.start();

  const first = runtime.performAction("retry_napcat");
  const second = runtime.performAction("retry_napcat");
  assert.strictEqual(first, second);
  const result = await first;

  assert.equal(result.jobs.action_count, 1);
  assert.throws(() => runtime.performAction("run_executable"), /不支持/);
  await runtime.stop();
});

test("supervisor publishes a safe error when a ready sidecar exits", async () => {
  const runtime = supervisor("exit-after-ready");
  const states = [];
  runtime.on("state", (state) => states.push(state));
  await runtime.start();
  await new Promise((resolve) => runtime.once("exit", resolve));

  const current = runtime.getPublicState();
  assert.equal(current.state, "error");
  assert.equal(current.ready, false);
  assert.match(current.error, /意外退出/);
  assert.ok(states.some((state) => state.state === "error"));
});

test("supervisor redacts action errors and diagnostics before publication or disk", async () => {
  const directory = await mkdtemp(path.join(os.tmpdir(), "qqdigest-runtime-log-"));
  try {
    const logger = new RotatingFileLogger({ directory, filename: "desktop.log" });
    const diagnostic = supervisor("diagnostic", { logger });
    await diagnostic.start();
    await new Promise((resolve) => setTimeout(resolve, 30));
    await diagnostic.stop();

    const contents = await readFile(path.join(directory, "desktop.log"), "utf8");
    assert.doesNotMatch(contents, /do-not-forward|stderr-canary|cookie-canary/u);
    assert.match(contents, /\[REDACTED\]/u);

    const failing = supervisor("action-error", { logger });
    await failing.start();
    await assert.rejects(failing.performAction("refresh_qr"), /恢复操作失败/);
    assert.doesNotMatch(
      JSON.stringify(failing.getPublicState()),
      /action-canary|credential-canary/u,
    );
    await failing.stop();
  } finally {
    await rm(directory, { recursive: true, force: true });
  }
});
