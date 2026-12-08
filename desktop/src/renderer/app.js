const message = document.getElementById("message");
const runtimeState = document.getElementById("runtimeState");
const onebotState = document.getElementById("onebotState");
const detail = document.getElementById("detail");
const loginPanel = document.getElementById("loginPanel");
const loginHint = document.getElementById("loginHint");
const qrCode = document.getElementById("qrCode");
const setupPanel = document.getElementById("setupPanel");
const statusPanel = document.getElementById("statusPanel");
const setupError = document.getElementById("setupError");
const accountSelect = document.getElementById("accountSelect");
const qqUin = document.getElementById("qqUin");
const ollamaUrl = document.getElementById("ollamaUrl");
const ollamaModel = document.getElementById("ollamaModel");
const modelOptions = document.getElementById("modelOptions");
const dataSource = document.getElementById("dataSource");
const llmProvider = document.getElementById("llmProvider");
const ollamaFields = document.getElementById("ollamaFields");
const cloudFields = document.getElementById("cloudFields");
const openaiBaseUrl = document.getElementById("openaiBaseUrl");
const openaiApiKey = document.getElementById("openaiApiKey");
const openaiModel = document.getElementById("openaiModel");
const qqCheck = document.getElementById("qqCheck");
const ollamaCheck = document.getElementById("ollamaCheck");
const probeBtn = document.getElementById("probeBtn");
const importBtn = document.getElementById("importBtn");
const completeBtn = document.getElementById("completeBtn");
const recoveryActions = document.getElementById("recoveryActions");
const retryBtn = document.getElementById("retryBtn");
const refreshQrBtn = document.getElementById("refreshQrBtn");
const loginSpinner = document.getElementById("loginSpinner");
const localBanner = document.getElementById("localBanner");
const localBannerText = document.getElementById("localBannerText");
const localRetryBtn = document.getElementById("localRetryBtn");

let latestSetup = null;
let recoveryOperation = null;
let localMode = false;
let accountTouched = false;
let probeSequence = 0;
let codeShown = false;

// Disabling a button only dims it. The spinner is what says the click landed and
// work is still running, which is what stops the user clicking again.
function setPending(button, busy) {
  button.disabled = busy;
  button.classList.toggle("is-busy", busy);
}

function setBusy(busy) {
  setPending(probeBtn, busy);
  setPending(importBtn, busy);
  setPending(completeBtn, busy);
}

function setRecoveryBusy(busy) {
  setPending(retryBtn, busy);
  setPending(refreshQrBtn, busy);
  setPending(localRetryBtn, busy);
}

// In local mode the console covers everything but the banner, so recovery
// progress has to be reported there instead of the status panel.
function reportRecovery(text) {
  message.textContent = text;
  if (localMode) localBannerText.textContent = text;
}

function runRecovery(operation, pendingMessage) {
  if (recoveryOperation) return recoveryOperation;
  const current = (async () => {
    setRecoveryBusy(true);
    detail.textContent = "";
    reportRecovery(pendingMessage);
    try {
      await operation();
    } catch (error) {
      const text = error instanceof Error ? error.message : String(error);
      detail.textContent = text;
      if (localMode) localBannerText.textContent = text;
    } finally {
      setRecoveryBusy(false);
    }
  })();
  recoveryOperation = current;
  current.finally(() => {
    if (recoveryOperation === current) recoveryOperation = null;
  });
  return current;
}

function applyProviderVisibility() {
  // 后端切到云端时藏起本机 Ollama 字段、只留云端字段，反之亦然。
  const cloud = llmProvider.value === "openai";
  ollamaFields.hidden = cloud;
  cloudFields.hidden = !cloud;
}

/**
 * 一行话说清本机 Ollama 的状态。
 *
 * 连不上时分两种说法：程序在就是「没启动」，去打开它即可；找不到程序才是「没装」。
 * 从前这两种都只显示一句「未连接」，而它们要做的事完全不同——选了本地后端却没启动
 * Ollama 的人，后面等着的是一份一个群都没有的空报告。
 */
function describeOllama(ollama) {
  const models = ollama?.models || [];
  if (ollama?.reachable) {
    return models.length
      ? `已连接 · ${models.length} 个模型`
      : "已连接 · 未发现模型，请先拉取（如 ollama pull qwen2.5:3b）或改用云端 API";
  }
  if (ollama?.installed) {
    return "已安装 · 未启动，请先打开 Ollama（或执行 ollama serve）后重新检测";
  }
  return "未检测到 Ollama · 装好并启动后重新检测，或改用云端 API";
}

function renderSetup(setup) {
  latestSetup = setup || null;
  const required = setup?.required === true;
  setupPanel.hidden = !required;
  statusPanel.hidden = required;
  if (!required) return;

  setupError.textContent = setup.error || "";
  qqCheck.textContent = setup.qq?.installed
    ? setup.qq.running
      ? `已安装 · ${setup.qq.process_count || 1} 个进程`
      : "已安装 · 未运行"
    : "未检测到（仍可继续）";
  ollamaCheck.textContent = describeOllama(setup.ollama);
  if (setup.ollama?.base_url && document.activeElement !== ollamaUrl) {
    ollamaUrl.value = setup.ollama.base_url;
  }

  const previous = accountSelect.value;
  accountSelect.textContent = "";
  const manual = document.createElement("option");
  manual.value = "";
  manual.textContent = "手动输入 QQ 号";
  accountSelect.append(manual);
  for (const account of setup.qq?.accounts || []) {
    const option = document.createElement("option");
    option.value = account.id;
    option.textContent = `${account.uin}${account.has_database ? "（发现本地消息库）" : ""}`;
    option.dataset.uin = account.uin;
    accountSelect.append(option);
  }
  // Only an explicit choice is restored: the manual option's empty value equals
  // the untouched selection, which would otherwise swallow every auto-select and
  // leave the QQ 号 field blank even though accounts were detected.
  if (accountTouched && [...accountSelect.options].some((option) => option.value === previous)) {
    accountSelect.value = previous;
  } else if (accountSelect.options.length > 1) {
    accountSelect.selectedIndex = 1;
    qqUin.value = accountSelect.selectedOptions[0].dataset.uin || "";
  }

  modelOptions.textContent = "";
  for (const name of setup.ollama?.models || []) {
    const option = document.createElement("option");
    option.value = name;
    modelOptions.append(option);
  }
  if (setup.ollama?.models?.length && !setup.ollama.models.includes(ollamaModel.value)) {
    ollamaModel.value = setup.ollama.models[0];
  }
  applyProviderVisibility();
  message.textContent = "完成本机设置后即可开始使用。";
}

function safeQrCode(value) {
  if (typeof value !== "string" || value.length > 900_000) return null;
  if (/^data:image\/(png|jpeg|gif);base64,[A-Za-z0-9+/=\r\n]+$/u.test(value)) {
    return value;
  }
  try {
    const parsed = new URL(value);
    const trustedHost =
      parsed.hostname === "ptlogin2.qq.com" || parsed.hostname.endsWith(".ptlogin2.qq.com");
    return parsed.protocol === "https:" && trustedHost && !parsed.username && !parsed.password && !parsed.port && !parsed.hash
      ? parsed.href
      : null;
  } catch {
    return null;
  }
}

function renderLocalMode(state) {
  localMode = state.mode === "local";
  document.body.classList.toggle("local-mode", localMode);
  localBanner.hidden = !localMode;
  // A retry in flight owns the banner text; overwriting it would drop the only
  // feedback the user can see while the console covers the status panel.
  if (localMode && !recoveryOperation) {
    // The banner is a fixed strip beside the console, so a long reason must be
    // bounded here rather than silently clipped by overflow.
    const reason = state.napcat?.error?.slice(0, 120);
    const advice = "收不到新的群消息；如需摘要，请在控制台「定时设置」把数据源改成「本地解密库」。";
    localBannerText.textContent = reason
      ? `NapCat 未启动：${reason} ${advice}`
      : `NapCat 未启用，${advice}`;
  }
  return localMode;
}

function render(state) {
  renderSetup(state.setup);
  renderLocalMode(state);
  const labels = {
    starting: "启动中",
    waiting_webui: "等待 NapCat",
    waiting_login: "等待登录",
    quick_login: "正在恢复会话",
    qr_required: "等待扫码",
    waiting_onebot: "正在连接 OneBot",
    identity_mismatch: "账号不匹配",
    running: "运行中",
    stopping: "正在停止",
    stopped: "已停止",
    error: "启动失败",
  };
  runtimeState.textContent = localMode
    ? "本地扫库模式"
    : labels[state.state] || state.state || "未知";
  const napcat = state.napcat || {};
  const onebot = state.onebot || {};
  onebotState.textContent = localMode
    ? "未启用"
    : napcat.online
      ? onebot.connected
        ? `已连接${onebot.self_id ? `（${onebot.self_id}）` : ""}`
        : "QQ 已登录，正在连接 OneBot"
      : napcat.offline
        ? "QQ 已离线"
        : onebot.ready
          ? "监听中，等待 QQ 登录"
          : "等待中";
  detail.textContent = state.error || (localMode ? "" : napcat.error) || onebot.error || "";
  if (state.setup?.required) return;

  const qr = localMode ? null : safeQrCode(napcat.qr_code);
  loginPanel.hidden = localMode || state.ready === true;
  qrCode.hidden = !qr;
  if (qr) qrCode.src = qr;
  else qrCode.removeAttribute("src");
  const stalled = state.state === "error" || napcat.offline === true;
  // NapCat reports no "scanned, awaiting confirmation" state, so the code
  // disappearing is the only signal the phone got through. A restart, a finished
  // login, or a failure all end that window.
  if (qr) codeShown = true;
  else if (stalled || state.ready === true || state.state === "starting") {
    codeShown = false;
  }
  const working = !loginPanel.hidden && !qr && !stalled;
  loginSpinner.hidden = !working;
  loginHint.textContent = napcat.offline
    ? "QQ 已掉线，请检查网络或重新启动登录。"
    : qr
      ? "请使用手机 QQ 扫描二维码。"
      : napcat.state === "quick_login"
        ? "正在恢复本机 QQ 会话…"
        : working && codeShown
          ? "已扫码，正在确认登录…请在手机上完成确认，不用重复扫。"
          : "正在启动 NapCat 并检查登录状态…";
  const canRetry = !localMode && (state.state === "error" || napcat.offline === true);
  const canRefreshQr = !localMode && napcat.state === "qr_required";
  retryBtn.hidden = !canRetry;
  refreshQrBtn.hidden = !canRefreshQr;
  recoveryActions.hidden = !canRetry && !canRefreshQr;
  message.textContent = state.ready
    ? localMode
      ? "控制台已就绪，数据源请选择「本地解密库」。"
      : "服务已就绪，正在打开控制台…"
    : state.state === "error"
      ? "本机服务未能启动。"
      : napcat.state === "qr_required"
        ? "请扫码登录 QQ，登录完成后将自动进入控制台。"
        : "正在启动本机服务…";
}

accountSelect.addEventListener("change", () => {
  accountTouched = true;
  const uin = accountSelect.selectedOptions[0]?.dataset.uin;
  if (uin) qqUin.value = uin;
});

async function probeSetup() {
  // Two addresses can be in flight at once, and the slower one is not always the
  // older one; only the newest probe may touch the fields.
  const sequence = ++probeSequence;
  setBusy(true);
  setupError.textContent = "";
  try {
    const setup = await window.qqDigest.refreshSetup(ollamaUrl.value);
    if (sequence === probeSequence) renderSetup(setup);
  } catch (error) {
    if (sequence === probeSequence) {
      setupError.textContent = error instanceof Error ? error.message : String(error);
    }
  } finally {
    if (sequence === probeSequence) setBusy(false);
  }
}

probeBtn.addEventListener("click", probeSetup);
llmProvider.addEventListener("change", applyProviderVisibility);
// The model list describes one endpoint. Leaving it in place after the address
// changes offers models the new Ollama may not have, and the wizard would save
// one of them.
ollamaUrl.addEventListener("change", probeSetup);

importBtn.addEventListener("click", async () => {
  setBusy(true);
  setupError.textContent = "";
  try {
    const result = await window.qqDigest.importLegacyData();
    if (!result.canceled) {
      const migration = result.migration;
      setupError.textContent = migration.conflicts.length
        ? `已导入 ${migration.data_files_copied} 个文件；${migration.conflicts.length} 个冲突未覆盖。`
        : `已导入 ${migration.data_files_copied} 个数据文件。`;
    }
  } catch (error) {
    setupError.textContent = error instanceof Error ? error.message : String(error);
  } finally {
    setBusy(false);
  }
});

completeBtn.addEventListener("click", async () => {
  setBusy(true);
  setupError.textContent = "";
  try {
    const provider = llmProvider.value || "ollama";
    const payload = {
      account_id: accountSelect.value || null,
      qq_uin: qqUin.value.trim(),
      data_source: dataSource.value || "local",
      llm_provider: provider,
      ollama_base_url: ollamaUrl.value.trim(),
      ollama_model: ollamaModel.value.trim(),
    };
    if (provider === "openai") {
      payload.openai_base_url = openaiBaseUrl.value.trim();
      payload.openai_api_key = openaiApiKey.value.trim();
      payload.openai_model = openaiModel.value.trim();
    }
    await window.qqDigest.completeSetup(payload);
    message.textContent = "配置已保存，正在启动本机服务…";
  } catch (error) {
    setupError.textContent = error instanceof Error ? error.message : String(error);
  } finally {
    setBusy(false);
  }
});

const retryNapCat = () =>
  runRecovery(() => window.qqDigest.retryNapCat(), "正在重试 NapCat…");

retryBtn.addEventListener("click", retryNapCat);
localRetryBtn.addEventListener("click", retryNapCat);

refreshQrBtn.addEventListener("click", () =>
  runRecovery(
    () => window.qqDigest.refreshQr(),
    "正在刷新 QQ 登录二维码…",
  ),
);

window.qqDigest.getRuntimeState().then(render).catch((error) => {
  detail.textContent = error instanceof Error ? error.message : String(error);
});
window.qqDigest.subscribeRuntimeState(render);

// ---------------------------------------------------------------------------
// 动效增强：纯视觉层，不参与任何状态逻辑。
// 测试用的迷你 DOM 没有 addEventListener / MutationObserver，直接整体跳过。
// ---------------------------------------------------------------------------
function initMotionEnhancements() {
  if (
    typeof MutationObserver !== "function" ||
    typeof document.addEventListener !== "function"
  ) {
    return;
  }

  // 点击涟漪：CSP 禁 inline style，位置与尺寸经 CSSOM 写入自定义属性。
  document.addEventListener("pointerdown", (event) => {
    const origin = event.target instanceof Element ? event.target : null;
    const button = origin ? origin.closest("button") : null;
    if (!button || button.disabled) return;
    const rect = button.getBoundingClientRect();
    const size = Math.hypot(rect.width, rect.height) * 2;
    const ripple = document.createElement("span");
    ripple.className = "ripple";
    ripple.style.setProperty("--ripple-x", `${event.clientX - rect.left}px`);
    ripple.style.setProperty("--ripple-y", `${event.clientY - rect.top}px`);
    ripple.style.setProperty("--ripple-size", `${size}px`);
    ripple.addEventListener("animationend", () => ripple.remove(), { once: true });
    button.append(ripple);
    // 动画被禁用时 animationend 永远不来；这个窗口一开一整天，留一道兜底。
    setTimeout(() => ripple.remove(), 1000);
  });

  // 状态文字被脚本改写时打一个轻脉冲。文本没变（周期性推送同一状态）不重放，
  // 否则页面会一直闪。
  const pulseTargets = [
    message,
    runtimeState,
    onebotState,
    detail,
    loginHint,
    qqCheck,
    ollamaCheck,
    setupError,
    localBannerText,
  ].filter(Boolean);
  const lastText = new WeakMap();
  for (const el of pulseTargets) lastText.set(el, el.textContent);
  const restartFlash = (el) => {
    el.classList.remove("flash");
    // 强制一次 reflow，同名动画才能从头重放。
    void el.offsetWidth;
    el.classList.add("flash");
  };
  const observer = new MutationObserver((mutations) => {
    const touched = new Set();
    for (const mutation of mutations) {
      const node = mutation.target;
      const host = node.nodeType === Node.TEXT_NODE ? node.parentElement : node;
      if (host) touched.add(host);
    }
    for (const el of touched) {
      const text = el.textContent;
      if (lastText.get(el) === text) continue;
      lastText.set(el, text);
      restartFlash(el);
    }
  });
  for (const el of pulseTargets) {
    observer.observe(el, { childList: true, characterData: true, subtree: true });
  }
}

initMotionEnhancements();
