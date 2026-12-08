// The wizard is the only screen a first-run user sees, and its Ollama fields
// drive what model the digest actually runs on.  Asserting on the source text
// cannot tell whether an event is wired to the right handler, so this loads the
// real renderer module against a hand-built DOM and drives it through events.

import assert from "node:assert/strict";
import test from "node:test";

const ELEMENT_IDS = [
  "message",
  "runtimeState",
  "onebotState",
  "detail",
  "loginPanel",
  "loginHint",
  "qrCode",
  "setupPanel",
  "statusPanel",
  "setupError",
  "accountSelect",
  "qqUin",
  "ollamaUrl",
  "ollamaModel",
  "modelOptions",
  "dataSource",
  "llmProvider",
  "ollamaFields",
  "cloudFields",
  "openaiBaseUrl",
  "openaiApiKey",
  "openaiModel",
  "qqCheck",
  "ollamaCheck",
  "probeBtn",
  "importBtn",
  "completeBtn",
  "recoveryActions",
  "retryBtn",
  "refreshQrBtn",
  "loginSpinner",
  "localBanner",
  "localBannerText",
  "localRetryBtn",
];

class FakeElement {
  #text = "";
  #value = "";

  constructor(tagName = "div") {
    this.tagName = tagName;
    this.children = [];
    this.dataset = {};
    this.hidden = false;
    this.disabled = false;
    this.selectedIndex = -1;
    this.attributes = new Map();
    this.listeners = new Map();
    this.classList = { toggle: (name, on) => this.attributes.set(name, on) };
  }

  get textContent() {
    return this.#text;
  }

  set textContent(value) {
    this.#text = String(value ?? "");
    this.children = [];
    this.selectedIndex = -1;
  }

  get value() {
    return this.#value;
  }

  set value(next) {
    this.#value = String(next ?? "");
    const index = this.children.findIndex((child) => child.value === this.#value);
    if (index !== -1) this.selectedIndex = index;
  }

  get options() {
    return this.children;
  }

  get selectedOptions() {
    const option = this.children[this.selectedIndex];
    return option ? [option] : [];
  }

  append(child) {
    this.children.push(child);
    if (this.selectedIndex === -1) this.selectedIndex = 0;
  }

  removeAttribute(name) {
    this.attributes.delete(name);
    delete this[name];
  }

  addEventListener(type, handler) {
    const handlers = this.listeners.get(type) || [];
    handlers.push(handler);
    this.listeners.set(type, handlers);
  }

  // Returns the handlers' promises so a test can await an async listener.
  dispatch(type) {
    const handlers = this.listeners.get(type) || [];
    return Promise.all(handlers.map((handler) => handler({ type, target: this })));
  }
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function probeResult(models, baseUrl = "http://127.0.0.1:11434") {
  return {
    required: true,
    qq: { installed: true, running: false, accounts: [] },
    ollama: { reachable: true, base_url: baseUrl, models, error: null },
  };
}

function runtimeState(overrides = {}) {
  return {
    state: "waiting_login",
    mode: "napcat",
    ready: false,
    error: null,
    web: { ready: true },
    setup: { required: false },
    napcat: { state: "qr_required", online: false, offline: false, qr_code: null },
    onebot: { connected: false, ready: true },
    ...overrides,
  };
}

const elements = new Map(ELEMENT_IDS.map((id) => [id, new FakeElement()]));
const refreshCalls = [];
let nextRefresh = () => Promise.resolve(probeResult([]));
let publishRuntimeState = () => {};

globalThis.document = {
  activeElement: null,
  body: new FakeElement("body"),
  getElementById: (id) => elements.get(id) ?? null,
  createElement: (tagName) => new FakeElement(tagName),
};
globalThis.window = {
  qqDigest: {
    getRuntimeState: () => new Promise(() => {}),
    subscribeRuntimeState: (listener) => {
      publishRuntimeState = listener;
    },
    refreshSetup: (baseUrl) => {
      refreshCalls.push(baseUrl);
      return nextRefresh(baseUrl);
    },
    completeSetup: async () => {},
    importLegacyData: async () => ({ canceled: true }),
    retryNapCat: async () => {},
    refreshQr: async () => {},
  },
};

await import("../src/renderer/app.js");

const ollamaUrl = elements.get("ollamaUrl");
const ollamaModel = elements.get("ollamaModel");
const modelOptions = elements.get("modelOptions");
const ollamaCheck = elements.get("ollamaCheck");
const probeBtn = elements.get("probeBtn");

test("committing a new Ollama address re-probes it for models", async () => {
  refreshCalls.length = 0;
  nextRefresh = async (baseUrl) => probeResult(["llama3:8b", "qwen3:14b"], baseUrl);
  ollamaUrl.value = "http://127.0.0.1:22000";

  await ollamaUrl.dispatch("change");

  assert.deepEqual(refreshCalls, ["http://127.0.0.1:22000"]);
  assert.deepEqual(
    modelOptions.children.map((option) => option.value),
    ["llama3:8b", "qwen3:14b"],
  );
  assert.equal(ollamaCheck.textContent, "已连接 · 2 个模型");
  // The previously selected model does not exist on the new endpoint.
  assert.equal(ollamaModel.value, "llama3:8b");
});

test("a slow probe never overwrites the newest address's models", async () => {
  refreshCalls.length = 0;
  const slow = deferred();
  const fast = deferred();
  nextRefresh = (baseUrl) =>
    baseUrl.endsWith(":30000") ? slow.promise : fast.promise;

  ollamaUrl.value = "http://127.0.0.1:30000";
  const first = ollamaUrl.dispatch("change");
  ollamaUrl.value = "http://127.0.0.1:40000";
  const second = ollamaUrl.dispatch("change");

  fast.resolve(probeResult(["fast:1b"], "http://127.0.0.1:40000"));
  await second;
  slow.resolve(probeResult(["stale:1b"], "http://127.0.0.1:30000"));
  await first;

  assert.deepEqual(refreshCalls, [
    "http://127.0.0.1:30000",
    "http://127.0.0.1:40000",
  ]);
  assert.deepEqual(
    modelOptions.children.map((option) => option.value),
    ["fast:1b"],
    "落后的探测结果不能覆盖最新地址的模型列表",
  );
});

test("the manual re-detect button shares the same probe path", async () => {
  refreshCalls.length = 0;
  nextRefresh = async (baseUrl) => probeResult(["only:1b"], baseUrl);
  ollamaUrl.value = "http://127.0.0.1:11434";

  await probeBtn.dispatch("click");

  assert.deepEqual(refreshCalls, ["http://127.0.0.1:11434"]);
  assert.equal(probeBtn.disabled, false, "探测结束后必须解除禁用");
});

// 连不上时「装了没启动」和「压根没装」要用户做的事完全不同：一个是去点开它，另一个
// 是去装。只说一句「未连接」，用户下一步该干嘛全靠猜——而选了本地后端却没启动 Ollama
// 的人，等着他的是一份一个群都没有的空报告。
test("a stopped Ollama is told apart from a missing one", async () => {
  nextRefresh = async (baseUrl) => ({
    required: true,
    qq: { installed: true, running: false, accounts: [] },
    ollama: {
      reachable: false,
      installed: true,
      base_url: baseUrl,
      models: [],
      error: "无法连接 Ollama（ConnectError）",
    },
  });
  ollamaUrl.value = "http://127.0.0.1:11434";

  await ollamaUrl.dispatch("change");

  assert.match(ollamaCheck.textContent, /已安装 · 未启动/);
  assert.match(ollamaCheck.textContent, /ollama serve/);
});

test("an Ollama that was never installed says so instead of just 未连接", async () => {
  nextRefresh = async (baseUrl) => ({
    required: true,
    qq: { installed: true, running: false, accounts: [] },
    ollama: {
      reachable: false,
      installed: false,
      base_url: baseUrl,
      models: [],
      error: "无法连接 Ollama（ConnectError）",
    },
  });
  ollamaUrl.value = "http://127.0.0.1:11434";

  await ollamaUrl.dispatch("change");

  assert.match(ollamaCheck.textContent, /未检测到 Ollama/);
});

test("a failed probe reports the reason and leaves the wizard usable", async () => {
  refreshCalls.length = 0;
  nextRefresh = async () => {
    throw new Error("无法连接 Ollama（ConnectError）");
  };
  ollamaUrl.value = "http://127.0.0.1:59999";

  await ollamaUrl.dispatch("change");

  assert.equal(
    elements.get("setupError").textContent,
    "无法连接 Ollama（ConnectError）",
  );
  assert.equal(elements.get("completeBtn").disabled, false);
});

test("the code gives way to a spinner once the scan is being confirmed", () => {
  const spinner = elements.get("loginSpinner");
  const qrCode = elements.get("qrCode");
  const loginHint = elements.get("loginHint");

  publishRuntimeState(
    runtimeState({
      napcat: {
        state: "qr_required",
        online: false,
        offline: false,
        qr_code: "data:image/png;base64,aGVsbG8=",
      },
    }),
  );
  assert.equal(qrCode.hidden, false);
  assert.equal(spinner.hidden, true, "有码可扫时不应转圈");

  // NapCat cannot report the scan itself, so the code disappearing is the only
  // signal that the phone got through. Without motion here the window looks
  // frozen and the user scans again.
  publishRuntimeState(runtimeState({ state: "waiting_onebot" }));
  assert.equal(qrCode.hidden, true);
  assert.equal(spinner.hidden, false);
  assert.match(loginHint.textContent, /已扫码/);
});

test("startup before any code appears spins without claiming a scan", () => {
  const spinner = elements.get("loginSpinner");
  const loginHint = elements.get("loginHint");

  publishRuntimeState(runtimeState({ state: "starting", napcat: {} }));

  assert.equal(spinner.hidden, false);
  assert.doesNotMatch(loginHint.textContent, /已扫码/);
});

test("an offline QQ stops the spinner so the retry reads as actionable", () => {
  const spinner = elements.get("loginSpinner");

  publishRuntimeState(
    runtimeState({
      state: "error",
      napcat: { state: "offline", online: false, offline: true, qr_code: null },
    }),
  );

  assert.equal(spinner.hidden, true, "已经失败就不该继续转圈");
  assert.equal(elements.get("retryBtn").hidden, false);
});

test("buttons carry a busy marker while their operation is in flight", async () => {
  const completeBtn = elements.get("completeBtn");
  const pending = deferred();
  window.qqDigest.completeSetup = () => pending.promise;

  const click = completeBtn.dispatch("click");
  assert.equal(completeBtn.disabled, true);
  // Disabled alone only dims the button; the marker is what animates.
  assert.equal(completeBtn.attributes.get("is-busy"), true);

  pending.resolve();
  await click;
  assert.equal(completeBtn.disabled, false);
  assert.equal(completeBtn.attributes.get("is-busy"), false);
});

test("choosing the cloud backend sends the key and data-source fields", async () => {
  const dataSource = elements.get("dataSource");
  const llmProvider = elements.get("llmProvider");
  const completeBtn = elements.get("completeBtn");

  let captured = null;
  window.qqDigest.completeSetup = async (payload) => {
    captured = payload;
  };
  elements.get("qqUin").value = "123456789";
  dataSource.value = "onebot";
  llmProvider.value = "openai";
  elements.get("openaiApiKey").value = "sk-test-key";
  elements.get("openaiModel").value = "deepseek-chat";

  await completeBtn.dispatch("click");

  assert.equal(captured.data_source, "onebot");
  assert.equal(captured.llm_provider, "openai");
  assert.equal(captured.openai_api_key, "sk-test-key");
  assert.equal(captured.openai_model, "deepseek-chat");
});

test("the ollama backend omits cloud fields from the commit payload", async () => {
  const llmProvider = elements.get("llmProvider");
  const completeBtn = elements.get("completeBtn");

  let captured = null;
  window.qqDigest.completeSetup = async (payload) => {
    captured = payload;
  };
  elements.get("qqUin").value = "123456789";
  llmProvider.value = "ollama";

  await completeBtn.dispatch("click");

  assert.equal(captured.llm_provider, "ollama");
  assert.equal("openai_api_key" in captured, false);
});
