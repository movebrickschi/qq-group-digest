import { readFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { BrowserWindow, session } from "electron";

import { autoQueryOrders, LOOKUP_PARTITION } from "./ldxp-auto-query.mjs";
import { recognizeCaptchaAnswers } from "./ldxp-captcha-ocr.mjs";
import { isWafBlocked } from "./ldxp-waf.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const injectScriptPath = path.join(here, "ldxp-inject.js");

const LOOKUP_URL = "https://pay.ldxp.cn/order";
const CHROME_USER_AGENT =
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 " +
  "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36";

/**
 * Nothing that talks to the third-party page may wait forever. A renderer that
 * is busy on a WAF challenge simply never answers executeJavaScript, and an
 * unbounded await there freezes the whole lookup — including the poll loops
 * whose own timeouts can only be checked between calls.
 */
const EXEC_TIMEOUT_MS = 8_000;
const NAVIGATION_TIMEOUT_MS = 30_000;
/** Total wall-clock the OCR driver may spend before handing back to the user. */
const UI_DRIVE_BUDGET_MS = 75_000;
/** The SPA needs a moment after did-finish-load before its form exists. */
const PAGE_READY_TIMEOUT_MS = 25_000;
/** How long to wait for the captcha dialog after clicking 查询订单. */
const CAPTCHA_OPEN_TIMEOUT_MS = 12_000;
/** How long a submitted code gets to produce results or a fresh image. */
const ANSWER_TIMEOUT_MS = 8_000;
const CAPTCHA_ROUNDS = 4;
/** After giving up, keep listening this long for the panel's retry button. */
const RETRY_WATCH_MS = 10 * 60 * 1000;
const RETRY_POLL_MS = 800;

let lookupWindow = null;
let cachedInjectScript = null;
/** Serialize auto-query so rapid clicks do not interleave captcha rounds. */
let autoQueryChain = Promise.resolve();
/** Invalidates the background retry watcher when a newer query starts. */
let retryWatchToken = 0;

const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// The lookup window may only ever sit on the order site. Anything else — an ad
// redirect, a payment hand-off, a mistyped link — is refused so the isolated
// window cannot wander off into the open web.
export function isAllowedLookupNavigation(rawUrl) {
  try {
    const url = new URL(rawUrl);
    return (
      url.protocol === "https:" &&
      (url.hostname === "pay.ldxp.cn" || url.hostname.endsWith(".ldxp.cn")) &&
      url.username === "" &&
      url.password === ""
    );
  } catch {
    return false;
  }
}

async function loadInjectScript() {
  if (cachedInjectScript === null) {
    cachedInjectScript = await readFile(injectScriptPath, "utf8");
  }
  return cachedInjectScript;
}

function hardenLookupSession(lookupSession) {
  // Same locked-down posture as the rest of the app: no permissions, no
  // downloads. A third-party page gets to render and nothing more.
  lookupSession.setPermissionRequestHandler((_contents, _permission, callback) => callback(false));
  lookupSession.setPermissionCheckHandler(() => false);
  lookupSession.on("will-download", (event) => event.preventDefault());
  lookupSession.setUserAgent(CHROME_USER_AGENT);
}

function withTimeout(promise, timeoutMs, label) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error(`${label}超时（${timeoutMs}ms）`)), timeoutMs);
    promise.then(
      (value) => {
        clearTimeout(timer);
        resolve(value);
      },
      (error) => {
        clearTimeout(timer);
        reject(error);
      },
    );
  });
}

async function execInLookup(contents, source, timeoutMs = EXEC_TIMEOUT_MS) {
  if (!contents || contents.isDestroyed()) throw new Error("查单窗口已关闭");
  return withTimeout(contents.executeJavaScript(source, true), timeoutMs, "页面脚本");
}

/** Same as execInLookup but never throws — used for best-effort page pokes. */
async function tryExec(contents, source, fallback = null) {
  try {
    return await execInLookup(contents, source);
  } catch {
    return fallback;
  }
}

/**
 * 把联系方式 / 预取结果交给页面里的填充脚本。
 */
async function applyLookupState(contents, { contact = null, prefetch = null, autoSubmit = false } = {}) {
  try {
    const script =
      `window.__lookupContact = ${JSON.stringify(contact ? String(contact) : null)};` +
      `window.__lookupPrefetch = ${JSON.stringify(prefetch)};` +
      `window.__lookupAutoSubmit = ${autoSubmit ? "true" : "false"};` +
      'if (typeof window.__lookupApplyPrefetch === "function") window.__lookupApplyPrefetch();' +
      'if (typeof window.__lookupAutofill === "function") window.__lookupAutofill();';
    await execInLookup(contents, script);
  } catch {
    // 填不进去只是少个便利，窗口照样能用，手输一遍就是了。
  }
}

async function injectEnhancements(contents) {
  const script = await loadInjectScript();
  await execInLookup(contents, script);
}

async function waitFor(predicate, { timeoutMs = 15000, intervalMs = 300 } = {}) {
  const started = Date.now();
  while (Date.now() - started < timeoutMs) {
    // eslint-disable-next-line no-await-in-loop
    const value = await predicate();
    if (value) return value;
    // eslint-disable-next-line no-await-in-loop
    await delay(intervalMs);
  }
  return null;
}

async function setStatus(contents, message, kind) {
  await tryExec(
    contents,
    `if (typeof window.__lookupSetStatus === "function")` +
      ` window.__lookupSetStatus(${JSON.stringify(message)}, ${JSON.stringify(kind)});`,
  );
}

async function showManualPanel(contents, message) {
  await tryExec(
    contents,
    `Boolean(window.__lookupShowManualPanel && window.__lookupShowManualPanel(${JSON.stringify(message)}))`,
    false,
  );
}

async function hasOverlay(contents) {
  return Boolean(
    await tryExec(contents, "Boolean(window.__lookupHasOverlay && window.__lookupHasOverlay())", false),
  );
}

async function captchaSnapshot(contents) {
  const snapshot = await tryExec(
    contents,
    'typeof window.__lookupCaptchaState === "function" ? window.__lookupCaptchaState() : { open: false }',
    { open: false },
  );
  return snapshot && typeof snapshot === "object" ? snapshot : { open: false };
}

/**
 * The site's own form has to exist before anything can be driven. did-finish-load
 * fires well before the SPA mounts, and a WAF-blocked bundle never mounts at all
 * — that case used to leave a permanently black window.
 */
async function isOrderPageReady(contents) {
  const ready = await tryExec(
    contents,
    `(() => {
      const root = document.getElementById("app");
      if (!root || root.children.length === 0) return false;
      return Array.from(document.querySelectorAll("input")).some((el) => {
        const rect = el.getBoundingClientRect();
        return rect.width > 40 && /联系|订单|预留|查询/.test(el.placeholder || "");
      });
    })()`,
    false,
  );
  return Boolean(ready);
}

/**
 * Put the window on the order page and make sure it actually rendered.
 *
 * A window already sitting on the order URL is reused only when its DOM is
 * genuinely there; a blank shell gets reloaded instead of being handed to the
 * driver, which is what used to strand the user on a black screen with no way
 * to retry.
 */
async function loadOrderPage(window, { force = false } = {}) {
  if (!window || window.isDestroyed()) return false;
  const url = window.webContents.getURL();
  const onOrderPage = Boolean(url && url.includes("pay.ldxp.cn") && url.includes("order"));

  if (!force && onOrderPage && (await isOrderPageReady(window.webContents))) {
    return true;
  }

  try {
    await withTimeout(
      window.loadURL(LOOKUP_URL, { userAgent: CHROME_USER_AGENT }),
      NAVIGATION_TIMEOUT_MS,
      "订单页加载",
    );
  } catch {
    // A stalled or refused navigation is not fatal on its own — the readiness
    // probe below decides whether there is anything usable on screen.
  }
  if (window.isDestroyed()) return false;

  const ready = await waitFor(() => isOrderPageReady(window.webContents), {
    timeoutMs: PAGE_READY_TIMEOUT_MS,
    intervalMs: 400,
  });
  return Boolean(ready);
}

/** Bring the captcha dialog on screen with its image actually decoded. */
async function ensureCaptchaVisible(contents) {
  const alreadyOpen = await waitFor(
    async () => {
      const snapshot = await captchaSnapshot(contents);
      return snapshot.open && snapshot.imgReady ? snapshot : null;
    },
    { timeoutMs: 2500, intervalMs: 300 },
  );
  if (alreadyOpen) return alreadyOpen;

  await tryExec(contents, "Boolean(window.__lookupClickQuery && window.__lookupClickQuery())", false);
  return waitFor(
    async () => {
      const snapshot = await captchaSnapshot(contents);
      return snapshot.open && snapshot.imgReady ? snapshot : null;
    },
    { timeoutMs: CAPTCHA_OPEN_TIMEOUT_MS, intervalMs: 400 },
  );
}

/**
 * Try the OCR candidates for one captcha image.
 *
 * The candidates are spellings of the *same* picture (case variants, arithmetic
 * result), so they are only worth trying while that picture is still the live
 * one. The moment the site swaps in a new image the remaining candidates are
 * answers to a question nobody is asking any more.
 */
async function submitAnswers(contents, answers, imgSrcBefore) {
  for (const code of answers) {
    // eslint-disable-next-line no-await-in-loop
    const filled = await tryExec(
      contents,
      `Boolean(window.__lookupFillCaptcha && window.__lookupFillCaptcha(${JSON.stringify(code)}))`,
      false,
    );
    if (!filled) return { ok: false, error: "验证码输入框不见了" };

    // eslint-disable-next-line no-await-in-loop
    const outcome = await waitFor(
      async () => {
        if (await hasOverlay(contents)) return { ok: true };
        const snapshot = await captchaSnapshot(contents);
        if (!snapshot.open) return { ok: false, closed: true };
        if (snapshot.imgSrc && snapshot.imgSrc !== imgSrcBefore) {
          return { ok: false, rotated: true, error: "验证码填错了，站点换了新图" };
        }
        return null;
      },
      { timeoutMs: ANSWER_TIMEOUT_MS, intervalMs: 300 },
    );

    if (!outcome) continue;
    if (outcome.ok) return outcome;
    if (outcome.rotated) return outcome;
    if (outcome.closed) {
      // Dialog dismissed — results may still be in flight.
      // eslint-disable-next-line no-await-in-loop
      const landed = await waitFor(() => hasOverlay(contents), { timeoutMs: 4000, intervalMs: 300 });
      if (landed) return { ok: true };
      return { ok: false, error: "验证码弹窗关了但没出结果" };
    }
  }
  return { ok: false, error: "识别出的答案都没通过" };
}

/**
 * UI fallback: fill contact, open the captcha dialog, OCR the image that is
 * actually on screen, submit, and rotate the image when it was wrong.
 */
async function driveUiAutoQuery(contents, contact, { rounds = CAPTCHA_ROUNDS, budgetMs = UI_DRIVE_BUDGET_MS } = {}) {
  const deadline = Date.now() + budgetMs;
  try {
    await injectEnhancements(contents);
  } catch {
    // Injection can lose a race with a navigation; the checks below still hold.
  }
  await applyLookupState(contents, { contact, autoSubmit: false });
  await tryExec(contents, "window.__lookupClearOverlay && window.__lookupClearOverlay();");
  await tryExec(contents, "window.__lookupHideManualPanel && window.__lookupHideManualPanel();");
  await setStatus(contents, "正在自动识别验证码并查询…", "run");

  const filled = await waitFor(
    () =>
      tryExec(contents, `Boolean(window.__lookupFillQuery && window.__lookupFillQuery(${JSON.stringify(contact)}))`, false),
    { timeoutMs: PAGE_READY_TIMEOUT_MS, intervalMs: 400 },
  );
  if (!filled) {
    return { mode: "manual", ok: false, error: "订单页没加载出查询框" };
  }

  let lastError = "";
  for (let round = 0; round < rounds; round += 1) {
    if (Date.now() >= deadline) {
      lastError = lastError || "识别超时";
      break;
    }
    // eslint-disable-next-line no-await-in-loop
    if (await hasOverlay(contents)) return { mode: "ui-auto", ok: true };

    // Say which attempt this is: a silent 30-second stare reads as "nothing is
    // happening", which is how a working retry loop still feels broken.
    // eslint-disable-next-line no-await-in-loop
    await setStatus(contents, `正在自动识别验证码（第 ${round + 1}/${rounds} 次）…`, "run");

    // eslint-disable-next-line no-await-in-loop
    const visible = await ensureCaptchaVisible(contents);
    if (!visible) {
      // eslint-disable-next-line no-await-in-loop
      if (await hasOverlay(contents)) return { mode: "ui-auto", ok: true };
      lastError = "验证码弹窗没打开";
      continue;
    }

    // eslint-disable-next-line no-await-in-loop
    const imageB64 = await tryExec(
      contents,
      'typeof window.__lookupCaptchaImageBase64 === "function" ? window.__lookupCaptchaImageBase64() : null',
      null,
    );
    if (!imageB64) {
      lastError = "读不到验证码图片";
      // eslint-disable-next-line no-await-in-loop
      await tryExec(contents, "window.__lookupRefreshCaptcha && window.__lookupRefreshCaptcha();");
      // eslint-disable-next-line no-await-in-loop
      await delay(1200);
      continue;
    }

    let answers = [];
    try {
      // eslint-disable-next-line no-await-in-loop
      answers = await recognizeCaptchaAnswers(Buffer.from(String(imageB64), "base64"));
    } catch (error) {
      lastError = error instanceof Error ? error.message : String(error);
      // eslint-disable-next-line no-await-in-loop
      await tryExec(contents, "window.__lookupRefreshCaptcha && window.__lookupRefreshCaptcha();");
      // eslint-disable-next-line no-await-in-loop
      await delay(1200);
      continue;
    }

    // eslint-disable-next-line no-await-in-loop
    const outcome = await submitAnswers(contents, answers, visible.imgSrc);
    if (outcome.ok) return { mode: "ui-auto", ok: true };
    lastError = outcome.error || lastError || "验证码没通过";

    if (round < rounds - 1 && Date.now() < deadline) {
      // eslint-disable-next-line no-await-in-loop
      await tryExec(contents, "window.__lookupRefreshCaptcha && window.__lookupRefreshCaptcha();");
      // eslint-disable-next-line no-await-in-loop
      await delay(1200);
    }
  }

  return { mode: "manual", ok: false, error: lastError || "验证码识别没通过" };
}

/**
 * Keep the window responsive after automation gives up: the failure panel's
 * retry button sets a flag, and this poll turns it into another OCR attempt.
 * Runs detached so it never blocks the IPC call that opened the window.
 */
function watchManualRetry(window, contact, token) {
  const deadline = Date.now() + RETRY_WATCH_MS;

  const tick = async () => {
    if (token !== retryWatchToken) return;
    if (!window || window.isDestroyed()) return;

    const requested = await tryExec(
      window.webContents,
      "Boolean(window.__lookupTakeRetryRequest && window.__lookupTakeRetryRequest())",
      false,
    );

    if (requested) {
      const result = await driveUiAutoQuery(window.webContents, contact).catch((error) => ({
        ok: false,
        error: error instanceof Error ? error.message : String(error),
      }));
      if (token !== retryWatchToken || window.isDestroyed()) return;
      if (result.ok) {
        await setStatus(window.webContents, "", null);
        return;
      }
      await showManualPanel(
        window.webContents,
        `又没识别出来（${result.error || "原因不明"}）。可以再点一次重新识别，或者自己输验证码后点确定。`,
      );
    }

    if (Date.now() < deadline) setTimeout(tick, RETRY_POLL_MS);
  };

  setTimeout(tick, RETRY_POLL_MS);
}

function ensureLookupWindow(parentWindow, iconPath) {
  if (lookupWindow && !lookupWindow.isDestroyed()) {
    if (lookupWindow.isMinimized()) lookupWindow.restore();
    lookupWindow.focus();
    return lookupWindow;
  }

  const lookupSession = session.fromPartition(LOOKUP_PARTITION);
  hardenLookupSession(lookupSession);

  const window = new BrowserWindow({
    width: 1100,
    height: 820,
    minWidth: 820,
    minHeight: 600,
    title: "订单查询",
    icon: iconPath,
    backgroundColor: "#0c1017",
    autoHideMenuBar: true,
    parent: parentWindow && !parentWindow.isDestroyed() ? parentWindow : undefined,
    webPreferences: {
      // Deliberately no preload: the third-party page must never reach our IPC
      // surface or any Node capability. It runs fully sandboxed and isolated.
      nodeIntegration: false,
      contextIsolation: true,
      sandbox: true,
      webviewTag: false,
      spellcheck: false,
      session: lookupSession,
    },
  });

  window.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  window.webContents.on("will-navigate", (event, target) => {
    if (!isAllowedLookupNavigation(target)) event.preventDefault();
  });
  window.webContents.on("will-redirect", (event, target) => {
    if (!isAllowedLookupNavigation(target)) event.preventDefault();
  });
  window.webContents.on("will-attach-webview", (event) => event.preventDefault());

  window.webContents.on("did-fail-load", async (_event, code, description, url, isMainFrame) => {
    // -3 is the aborted-by-us code every blocked navigation produces.
    if (code === -3 || !isMainFrame || window.isDestroyed()) return;
    try {
      await injectEnhancements(window.webContents);
      await showManualPanel(
        window.webContents,
        `订单页没能打开（${description || code}）。检查网络后，在窗口里按 F5 重新加载，或者关掉窗口重来。`,
      );
    } catch {
      // Nothing left to draw on; the window itself still tells the user.
    }
    void url;
  });

  window.webContents.on("did-finish-load", async () => {
    try {
      await injectEnhancements(window.webContents);
      // Re-apply any state stashed for this navigation.
      const contact = window.__pendingContact || null;
      const prefetch = window.__pendingPrefetch || null;
      const autoSubmit = Boolean(window.__pendingAutoSubmit);
      await applyLookupState(window.webContents, { contact, prefetch, autoSubmit });
    } catch {
      // A failed injection only means the page keeps its default form; the user
      // can still operate it by hand.
    }
  });

  window.on("closed", () => {
    lookupWindow = null;
    retryWatchToken += 1;
  });

  lookupWindow = window;
  return window;
}

/**
 * Open the isolated order-lookup window.
 *
 * When ``contact`` is provided, try fully-automatic captcha solve + order list
 * first; on success the overlay shows results immediately. On failure, fall
 * back to UI-driven solve, then finally to manual captcha entry — with a panel
 * that offers a retry instead of a dead-end message.
 *
 * @returns {Promise<{ mode: string, ok: boolean, total?: number, listLength?: number, error?: string }>}
 */
export async function openLookupWindow(parentWindow, { iconPath, contact = null } = {}) {
  const job = autoQueryChain.then(() => openLookupWindowNow(parentWindow, { iconPath, contact }));
  // Keep the chain alive even when a job fails.
  autoQueryChain = job.then(
    () => undefined,
    () => undefined,
  );
  return job;
}

async function openLookupWindowNow(parentWindow, { iconPath, contact = null } = {}) {
  const window = ensureLookupWindow(parentWindow, iconPath);
  const contactValue = contact ? String(contact) : null;
  // Any watcher from a previous query is stale the moment a new one starts.
  retryWatchToken += 1;
  const token = retryWatchToken;

  // Path A: no contact — just open the page for manual use.
  if (!contactValue) {
    window.__pendingContact = null;
    window.__pendingPrefetch = null;
    window.__pendingAutoSubmit = false;
    await loadOrderPage(window);
    try {
      await injectEnhancements(window.webContents);
      await applyLookupState(window.webContents, {});
    } catch {
      // ignore
    }
    return { mode: "manual", ok: true };
  }

  // A stale result overlay from the previous lookup is opaque and full-screen —
  // leaving it up is exactly what made the window look dead.
  await tryExec(window.webContents, "window.__lookupClearOverlay && window.__lookupClearOverlay();");
  await tryExec(window.webContents, "window.__lookupHideManualPanel && window.__lookupHideManualPanel();");

  // Load the page first: the site's WAF hands out its clearance cookies to a
  // real page load, and the headless API path below rides on that same session.
  window.__pendingContact = contactValue;
  window.__pendingPrefetch = null;
  window.__pendingAutoSubmit = false;
  const pageReady = await loadOrderPage(window);

  // Path B: API auto-query (no captcha UI).
  try {
    const result = await autoQueryOrders(contactValue);
    const prefetch = {
      list: result.list,
      total: result.total,
      keywords: result.keywords,
    };
    window.__pendingPrefetch = prefetch;
    try {
      await injectEnhancements(window.webContents);
      await applyLookupState(window.webContents, {
        contact: contactValue,
        prefetch,
        autoSubmit: false,
      });
      await execInLookup(
        window.webContents,
        `window.__lookupShowResults(${JSON.stringify(result.list)}, ${JSON.stringify(result.total)}, ${JSON.stringify({
          keywords: contactValue,
          auto: true,
        })});`,
      );
    } catch {
      // Prefetch on next load still works via __pendingPrefetch.
    }
    return {
      mode: "auto",
      ok: true,
      total: result.total,
      listLength: result.list.length,
    };
  } catch (apiError) {
    const rawMessage = apiError instanceof Error ? apiError.message : String(apiError);
    // A WAF refusal says nothing about the page — the browser context still has
    // the fingerprint the headless fetch lacked, so the UI path is the way out.
    const apiMessage = isWafBlocked(apiError) ? `站点限流拦下了自动查单（${rawMessage}）` : rawMessage;

    if (!pageReady) {
      // Nothing to drive: the page never rendered.
      await tryExec(window.webContents, "window.__lookupClearOverlay && window.__lookupClearOverlay();");
      await showManualPanel(
        window.webContents,
        "订单页没能正常加载，可能是站点在限流。在窗口里按 F5 重新加载后再查一次。",
      );
      return { mode: "manual", ok: false, error: `订单页未就绪：${apiMessage}` };
    }

    // Path C: drive the page captcha UI with OCR.
    window.__pendingAutoSubmit = false;
    try {
      const uiResult = await driveUiAutoQuery(window.webContents, contactValue);
      if (uiResult.ok) return uiResult;

      await showManualPanel(
        window.webContents,
        `自动识别验证码没成功（${uiResult.error || apiMessage}）。可以点「重新识别一次」，或者自己输验证码后点确定。`,
      );
      watchManualRetry(window, contactValue, token);
      return { mode: "manual", ok: false, error: uiResult.error || apiMessage };
    } catch (uiError) {
      const uiMessage = uiError instanceof Error ? uiError.message : String(uiError);
      await applyLookupState(window.webContents, { contact: contactValue, autoSubmit: false });
      await showManualPanel(
        window.webContents,
        `自动识别出错了（${uiMessage}）。可以点「重新识别一次」，或者自己输验证码后点确定。`,
      );
      watchManualRetry(window, contactValue, token);
      return { mode: "manual", ok: false, error: uiMessage };
    }
  }
}
