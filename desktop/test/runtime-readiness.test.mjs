import assert from "node:assert/strict";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { isRuntimeFullyReady } from "../src/runtime-readiness.mjs";
import {
  toPublicRuntimeState,
  validateBootstrapSnapshot,
} from "../src/runtime-protocol.mjs";
import { RuntimeSupervisor } from "../src/runtime-supervisor.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const fixture = path.join(here, "fixtures", "fake-gated-runtime.mjs");

function waitingSnapshot() {
  return {
    state: "qr_required",
    ready: false,
    error: null,
    web: {
      ready: true,
      origin: "http://127.0.0.1:45123",
      bootstrap_url:
        "http://127.0.0.1:45123/__qqdigest_bootstrap?token=abcdefghijklmnopqrstuvwxyzABCDEFGH_1234",
    },
    napcat: {
      state: "qr_required",
      ready: false,
      online: false,
      offline: false,
      self_id: null,
      nickname: null,
      avatar_url: null,
      qr_code: "https://ssl.ptlogin2.qq.com/ptqrshow?k=qr-only",
      error: null,
      process: { owned: true, running: true, pid: 5151 },
      credential: "must-not-cross",
    },
    onebot: {
      state: "listening",
      ready: true,
      connected: false,
      self_id: null,
    },
    scheduler: {},
    jobs: {},
  };
}

test("bootstrap can be retained by Main while account readiness stays false", () => {
  const snapshot = waitingSnapshot();
  const bootstrap = validateBootstrapSnapshot(snapshot);
  assert.equal(bootstrap.origin, "http://127.0.0.1:45123");

  const publicState = toPublicRuntimeState(snapshot);
  assert.equal(publicState.ready, false);
  assert.equal(publicState.napcat.state, "qr_required");
  assert.equal(publicState.napcat.qr_code, snapshot.napcat.qr_code);
  assert.doesNotMatch(JSON.stringify(publicState), /credential|5151|bootstrap_url/);
  assert.equal(isRuntimeFullyReady(publicState), false);

  const ready = structuredClone(publicState);
  ready.state = "running";
  ready.ready = true;
  ready.napcat.online = true;
  ready.napcat.self_id = "123456789";
  ready.onebot.connected = true;
  ready.onebot.self_id = "123456789";
  assert.equal(isRuntimeFullyReady(ready), true);

  ready.onebot.self_id = "987654321";
  assert.equal(isRuntimeFullyReady(ready), false);
});

test("local mode mounts the console without any NapCat identity", () => {
  const snapshot = waitingSnapshot();
  snapshot.state = "running";
  snapshot.mode = "local";
  snapshot.ready = true;
  snapshot.napcat = {
    state: "disabled",
    ready: false,
    online: false,
    offline: false,
    self_id: null,
    error: "内置 NapCat 只适配 QQ 9.9.22-40990，本机 QQ 是 9.9.31.49738。",
  };

  const publicState = toPublicRuntimeState(snapshot);
  assert.equal(publicState.mode, "local");
  assert.equal(publicState.napcat.state, "disabled");
  assert.match(publicState.napcat.error, /9\.9\.31\.49738/);
  assert.equal(isRuntimeFullyReady(publicState), true);

  // A runtime that never reached running must stay gated even in local mode.
  assert.equal(
    isRuntimeFullyReady({ ...publicState, state: "starting", ready: false }),
    false,
  );
  assert.equal(
    isRuntimeFullyReady({ ...publicState, web: { ready: false } }),
    false,
  );
});

test("an unknown mode keeps the stricter NapCat readiness gate", () => {
  const snapshot = waitingSnapshot();
  snapshot.state = "running";
  snapshot.ready = true;
  snapshot.mode = "LOCAL";

  const publicState = toPublicRuntimeState(snapshot);
  assert.equal(publicState.mode, "napcat");
  assert.equal(isRuntimeFullyReady(publicState), false);
});

test("supervisor polls gated runtime until NapCat and OneBot are ready", async () => {
  const runtime = new RuntimeSupervisor({
    command: process.execPath,
    args: [fixture],
    cwd: here,
    env: { ...process.env },
    readyTimeoutMs: 2_000,
    shutdownTimeoutMs: 500,
    snapshotPollMs: 20,
  });
  const states = [];
  runtime.on("state", (state) => states.push(state));

  const started = await runtime.start();
  assert.equal(started.publicState.ready, false);
  assert.equal(started.publicState.napcat.state, "qr_required");

  const deadline = Date.now() + 1_000;
  while (!runtime.getPublicState().ready && Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
  const ready = runtime.getPublicState();
  assert.equal(isRuntimeFullyReady(ready), true);
  assert.ok(states.some((state) => state.napcat?.state === "qr_required"));
  assert.ok(states.some((state) => state.ready));

  await runtime.stop();
});
