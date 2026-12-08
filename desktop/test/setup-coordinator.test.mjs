import assert from "node:assert/strict";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import {
  SetupCoordinator,
  SetupCoordinatorError,
  SetupHelperClient,
} from "../src/setup-coordinator.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const fixture = path.join(here, "fixtures", "fake-setup.mjs");

async function coordinator() {
  const directory = await mkdtemp(path.join(os.tmpdir(), "qqdigest-setup-"));
  const capture = path.join(directory, "capture.json");
  const helper = new SetupHelperClient({
    command: process.execPath,
    args: [fixture],
    cwd: here,
    env: { ...process.env, QQD_SETUP_CAPTURE: capture },
    timeoutMs: 2_000,
  });
  return {
    setup: new SetupCoordinator(helper),
    capture,
    cleanup: () => rm(directory, { recursive: true, force: true }),
  };
}

test("setup probe exposes opaque account IDs but no local paths", async (t) => {
  const context = await coordinator();
  t.after(context.cleanup);

  const state = await context.setup.probe();

  assert.equal(state.required, true);
  assert.equal(state.qq.installed, true);
  assert.equal(state.qq.accounts[0].uin, "123456789");
  assert.equal(typeof state.qq.accounts[0].id, "string");
  assert.doesNotMatch(JSON.stringify(state), /Tencent Files|Users\/test/);
});

test("setup commit resolves an opaque account only in Main", async (t) => {
  const context = await coordinator();
  t.after(context.cleanup);
  const state = await context.setup.probe();
  const accountId = state.qq.accounts[0].id;

  const result = await context.setup.commit({
    account_id: accountId,
    qq_uin: "ignored",
    ollama_base_url: "http://127.0.0.1:11434",
    ollama_model: "qwen3:8b",
  });

  assert.deepEqual(result, { created: true, qq_uin: "123456789" });
  const captured = JSON.parse(await readFile(context.capture, "utf8"));
  assert.equal(
    captured.config.tencent_files_dir,
    "C:/Users/test/Documents/Tencent Files",
  );
  assert.equal(captured.config.qq_uin, "123456789");
  await assert.rejects(
    context.setup.commit({ account_id: "forged", qq_uin: "123456789" }),
    /已失效/,
  );
  await assert.rejects(
    context.setup.commit({ qq_uin: "123456789", arbitrary_path: "C:/" }),
    SetupCoordinatorError,
  );
});

test("legacy migration returns counts without reflecting the chosen path", async (t) => {
  const context = await coordinator();
  t.after(context.cleanup);

  const result = await context.setup.migrate("C:/private/legacy-project");

  assert.deepEqual(result, {
    config_copied: true,
    data_files_copied: 3,
    already_present: 1,
    conflicts: ["data/conflict.db"],
  });
  assert.doesNotMatch(JSON.stringify(result), /private|legacy-project/);
});
