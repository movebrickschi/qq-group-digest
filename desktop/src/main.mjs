import { spawn } from "node:child_process";
import { readFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  app,
  BrowserWindow,
  dialog,
  ipcMain,
  protocol,
  session,
  WebContentsView,
} from "electron";

import {
  APP_CONTENT_SECURITY_POLICY,
  isAllowedLoopbackNavigation,
  resolveRendererAsset,
} from "./app-protocol.mjs";
import { RotatingFileLogger, redactText } from "./desktop-logger.mjs";
import {
  assertAllowedRuntimeAction,
  assertLookupContact,
  assertTrustedConsoleIpc,
  assertTrustedIpc,
  IPC_CHANNELS,
} from "./ipc-security.mjs";
import { openLookupWindow } from "./ldxp-lookup.mjs";
import { isRuntimeFullyReady } from "./runtime-readiness.mjs";
import { RUNTIME_ACTIONS, RuntimeSupervisor } from "./runtime-supervisor.mjs";
import { SetupCoordinator, SetupHelperClient } from "./setup-coordinator.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const rendererRoot = path.join(here, "renderer");
// CommonJS on purpose: the shell window is sandboxed, and a sandboxed renderer
// cannot load an ESM preload script.
const preloadPath = path.join(here, "preload.cjs");
// The console view gets its own, deliberately tiny preload — see web-preload.cjs.
const webPreloadPath = path.join(here, "web-preload.cjs");
const appIconPath = path.join(here, "assets", "app-icon.png");
const repositoryRoot = path.resolve(here, "..", "..");

protocol.registerSchemesAsPrivileged([
  {
    scheme: "app",
    privileges: {
      standard: true,
      secure: true,
      supportFetchAPI: false,
      corsEnabled: false,
      stream: true,
    },
  },
]);

const hasSingleInstanceLock = app.requestSingleInstanceLock();
let mainWindow = null;
let webView = null;
// The console's loopback origin, kept for the IPC guard: only a call coming
// from a frame still sitting on this origin may ask for the lookup window.
let webConsoleOrigin = null;
let supervisor = null;
let setupCoordinator = null;
let setupOperation = null;
let runtimeActionOperation = null;
let sidecarStart = null;
let runtimeBootstrap = null;
let webAttachPromise = null;
let desktopLogger = null;
let quitting = false;
let sidecarStopped = false;
// Keep in sync with .local-banner in renderer/app.css; the banner-height parity
// test fails if the reserved strip and the rendered banner ever disagree.
const LOCAL_MODE_BANNER_HEIGHT = 68;
let currentState = {
  state: "starting",
  mode: "napcat",
  ready: false,
  error: null,
  web: { ready: false },
  napcat: {
    state: "created",
    ready: false,
    online: false,
    offline: false,
    self_id: null,
    qr_code: null,
  },
  onebot: { state: "created", ready: false, connected: false },
  scheduler: {},
  jobs: {},
  setup: {
    required: true,
    probing: true,
    error: null,
    qq: { installed: false, running: false, process_count: 0, accounts: [] },
    ollama: {
      reachable: false,
      installed: false,
      base_url: "http://127.0.0.1:11434",
      models: [],
      error: null,
    },
  },
};

function configureStoragePaths() {
  const roamingRoot = path.join(app.getPath("appData"), "QQDigest");
  const localBase = process.env.LOCALAPPDATA;
  if (!localBase || !path.isAbsolute(localBase)) {
    throw new Error("缺少有效的 LOCALAPPDATA");
  }
  const localRoot = path.join(localBase, "QQDigest");
  const logsRoot = path.join(localRoot, "logs");
  app.setPath("userData", roamingRoot);
  app.setPath("sessionData", path.join(localRoot, "chromium"));
  app.setAppLogsPath(logsRoot);
  desktopLogger = new RotatingFileLogger({
    directory: logsRoot,
    filename: "desktop.log",
    maxBytes: 1_048_576,
    backupCount: 3,
  });
}

function safeError(error, fallback = "桌面运行时操作失败") {
  const raw = error instanceof Error ? error.message : String(error ?? "");
  return redactText(raw) || fallback;
}

function logDesktop(details) {
  try {
    desktopLogger?.write(details);
  } catch {
    // Logging is best-effort and must not interrupt startup or shutdown.
  }
}

function sidecarTarget(command) {
  if (app.isPackaged) {
    return {
      command: path.join(process.resourcesPath, "sidecar", "qq-digest.exe"),
      args: [command],
      cwd: process.resourcesPath,
    };
  }
  return {
    command: process.env.QQD_PYTHON || (process.platform === "win32" ? "python" : "python3"),
    args: ["-m", "qq_digest", command],
    cwd: repositoryRoot,
  };
}

function childEnvironment() {
  const env = { ...process.env };
  delete env.NODE_OPTIONS;
  delete env.ELECTRON_RUN_AS_NODE;
  if (!env.QQDIGEST_NAPCAT_ROOT) {
    env.QQDIGEST_NAPCAT_ROOT = app.isPackaged
      ? path.join(process.resourcesPath, "napcat")
      : path.join(repositoryRoot, "build", "napcat-shell");
  }
  return env;
}

function publishState(state) {
  currentState = { ...structuredClone(state), setup: currentState.setup };
  layoutWebView();
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send(IPC_CHANNELS.runtimeState, currentState);
  }
}

function detachWebConsole({ clearBootstrap = false } = {}) {
  const view = webView;
  webView = null;
  webAttachPromise = null;
  if (clearBootstrap) runtimeBootstrap = null;
  if (!view) return;
  try {
    mainWindow?.contentView.removeChildView(view);
  } catch {
    // The window may already be closing.
  }
  try {
    if (!view.webContents.isDestroyed()) view.webContents.close();
  } catch {
    // Closing an already-destroyed WebContents is harmless.
  }
}

function handleRuntimeState(state) {
  const leftLocalMode = currentState.mode === "local" && state.mode !== "local";
  publishState(state);
  if (state.state === "error" && webView) {
    detachWebConsole({ clearBootstrap: false });
  }
  // A successful retry starts NapCat's login, whose QR panel sits behind the
  // console, so hand the window back until the runtime is fully ready again.
  if (leftLocalMode && webView && !isRuntimeFullyReady(state)) {
    detachWebConsole({ clearBootstrap: false });
  }
  if (!runtimeBootstrap || webView || webAttachPromise || !isRuntimeFullyReady(state)) {
    return;
  }
  const operation = attachWebConsole(runtimeBootstrap);
  webAttachPromise = operation;
  operation
    .catch((error) => {
      detachWebConsole({ clearBootstrap: false });
      publishState({
        ...currentState,
        state: "error",
        ready: false,
        error: safeError(error, "Web 控制台加载失败"),
        web: { ready: false },
      });
    })
    .finally(() => {
      if (webAttachPromise === operation) webAttachPromise = null;
    });
}

function publishSetupState(state) {
  currentState = { ...currentState, setup: structuredClone(state) };
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send(IPC_CHANNELS.runtimeState, currentState);
  }
}

function secureSession(targetSession) {
  targetSession.setPermissionRequestHandler((_contents, _permission, callback) => callback(false));
  targetSession.setPermissionCheckHandler(() => false);
  targetSession.on("will-download", (event) => event.preventDefault());
}

function registerAppProtocol(targetSession) {
  targetSession.protocol.handle("app", async (request) => {
    try {
      const asset = resolveRendererAsset(request.url, rendererRoot);
      const body = await readFile(asset.filePath);
      return new Response(body, {
        status: 200,
        headers: {
          "Content-Type": asset.contentType,
          "Content-Security-Policy": APP_CONTENT_SECURITY_POLICY,
          "Cache-Control": "no-store",
          "X-Content-Type-Options": "nosniff",
          "Referrer-Policy": "no-referrer",
        },
      });
    } catch {
      return new Response("Not found", {
        status: 404,
        headers: {
          "Content-Type": "text/plain; charset=utf-8",
          "Cache-Control": "no-store",
        },
      });
    }
  });
}

function createShellSession() {
  const shellSession = session.fromPartition(`qqdigest-shell-${process.pid}`, { cache: false });
  secureSession(shellSession);
  // The shell window loads app://renderer/ from this partition, so the scheme
  // must be handled on this session: the protocol module only serves the
  // default session, which would leave the window blank and never shown.
  registerAppProtocol(shellSession);
  return shellSession;
}

function createMainWindow() {
  const shellSession = createShellSession();
  const window = new BrowserWindow({
    width: 1180,
    height: 780,
    minWidth: 900,
    minHeight: 620,
    show: false,
    title: "QQ 群聊摘要",
    icon: appIconPath,
    backgroundColor: "#0c1017",
    autoHideMenuBar: true,
    webPreferences: {
      preload: preloadPath,
      nodeIntegration: false,
      contextIsolation: true,
      sandbox: true,
      webviewTag: false,
      session: shellSession,
    },
  });
  window.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  window.webContents.on("will-navigate", (event, target) => {
    if (target !== "app://renderer/") event.preventDefault();
  });
  window.webContents.on("will-attach-webview", (event) => event.preventDefault());
  window.once("ready-to-show", () => window.show());
  window.on("closed", () => {
    mainWindow = null;
    webView = null;
    webConsoleOrigin = null;
  });
  window.on("resize", layoutWebView);
  window.loadURL("app://renderer/");
  return window;
}

function layoutWebView() {
  if (!mainWindow || !webView) return;
  const [width, height] = mainWindow.getContentSize();
  // The console would otherwise cover the whole window and hide the only place
  // that says NapCat is off, leaving local mode indistinguishable from normal.
  const top = currentState.mode === "local" ? LOCAL_MODE_BANNER_HEIGHT : 0;
  webView.setBounds({ x: 0, y: top, width, height: Math.max(height - top, 0) });
}

async function attachWebConsole(bootstrap) {
  if (!mainWindow || mainWindow.isDestroyed() || webView) return;
  const webSession = session.fromPartition(`qqdigest-web-${process.pid}`, { cache: false });
  secureSession(webSession);
  const view = new WebContentsView({
    webPreferences: {
      preload: webPreloadPath,
      nodeIntegration: false,
      contextIsolation: true,
      sandbox: true,
      webviewTag: false,
      session: webSession,
    },
  });
  view.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  view.webContents.on("will-navigate", (event, target) => {
    if (!isAllowedLoopbackNavigation(target, bootstrap.origin)) event.preventDefault();
  });
  view.webContents.on("will-redirect", (event, target) => {
    if (!isAllowedLoopbackNavigation(target, bootstrap.origin)) event.preventDefault();
  });
  view.webContents.on("will-attach-webview", (event) => event.preventDefault());
  view.webContents.on("did-fail-load", (_event, code) => {
    if (code === -3) return;
    publishState({
      ...currentState,
      state: "error",
      ready: false,
      error: `Web 控制台加载失败（${code}）`,
      web: { ready: false },
    });
  });
  webView = view;
  webConsoleOrigin = bootstrap.origin;
  mainWindow.contentView.addChildView(view);
  layoutWebView();
  await view.webContents.loadURL(bootstrap.bootstrapUrl);
}

async function startSidecar() {
  if (sidecarStart) return sidecarStart;
  sidecarStopped = false;
  let instance = null;
  const operation = (async () => {
    const target = sidecarTarget("desktop-runtime");
    instance = new RuntimeSupervisor({
      ...target,
      env: childEnvironment(),
      spawn,
      readyTimeoutMs: 30_000,
      shutdownTimeoutMs: 10_000,
      logger: desktopLogger,
    });
    supervisor = instance;
    instance.on("state", handleRuntimeState);
    instance.on("exit", () => {
      if (supervisor !== instance || quitting) return;
      sidecarStart = null;
      detachWebConsole({ clearBootstrap: true });
    });
    const ready = await instance.start();
    runtimeBootstrap = ready.bootstrap;
    handleRuntimeState(ready.publicState);
    logDesktop({
      level: "info",
      component: "main",
      action: "start-sidecar",
      result: "ready",
    });
    return ready;
  })();
  sidecarStart = operation;
  try {
    return await operation;
  } catch (error) {
    if (sidecarStart === operation) sidecarStart = null;
    detachWebConsole({ clearBootstrap: true });
    try {
      await instance?.stop();
    } catch {
      // RuntimeSupervisor already applies its bounded termination path.
    }
    if (supervisor === instance) supervisor = null;
    const message = safeError(error, "本机 runtime 启动失败");
    publishState({
      ...currentState,
      state: "error",
      ready: false,
      error: message,
      web: { ready: false },
    });
    logDesktop({
      level: "error",
      component: "main",
      action: "start-sidecar",
      result: "failed",
      errorCode: "sidecar-start",
      message,
    });
    throw new Error(message);
  }
}

async function stopSidecar() {
  if (sidecarStopped) return;
  sidecarStopped = true;
  await supervisor?.stop();
  detachWebConsole({ clearBootstrap: true });
}

async function runSetupExclusive(operation) {
  if (setupOperation) throw new Error("已有首次设置操作正在进行");
  setupOperation = operation();
  try {
    return await setupOperation;
  } finally {
    setupOperation = null;
  }
}

async function runRuntimeAction(action) {
  assertAllowedRuntimeAction(action, RUNTIME_ACTIONS);
  if (runtimeActionOperation) return runtimeActionOperation;
  const operation = (async () => {
    if (!supervisor?.child) {
      sidecarStart = null;
      supervisor = null;
      detachWebConsole({ clearBootstrap: true });
      await startSidecar();
      if (action === "retry_napcat") return structuredClone(currentState);
    }
    const state = await supervisor.performAction(action);
    return structuredClone(state);
  })();
  runtimeActionOperation = operation;
  try {
    const result = await operation;
    logDesktop({
      level: "info",
      component: "main",
      action,
      result: "complete",
    });
    return result;
  } catch (error) {
    const message = safeError(error, "runtime 恢复操作失败");
    publishState({
      ...currentState,
      state: "error",
      ready: false,
      error: message,
      web: { ready: false },
    });
    logDesktop({
      level: "error",
      component: "main",
      action,
      result: "failed",
      errorCode: "runtime-action",
      message,
    });
    throw new Error(message);
  } finally {
    if (runtimeActionOperation === operation) runtimeActionOperation = null;
  }
}

function registerIpcHandlers() {
  ipcMain.handle(IPC_CHANNELS.runtimeGetState, (event) => {
    assertTrustedIpc(event, mainWindow);
    return structuredClone(currentState);
  });
  ipcMain.handle(IPC_CHANNELS.runtimeAction, (event, action) => {
    assertTrustedIpc(event, mainWindow);
    assertAllowedRuntimeAction(action, RUNTIME_ACTIONS);
    return runRuntimeAction(action);
  });
  ipcMain.handle(IPC_CHANNELS.setupProbe, (event, baseUrl) => {
    assertTrustedIpc(event, mainWindow);
    return runSetupExclusive(async () => {
      const state = await setupCoordinator.probe(baseUrl);
      publishSetupState(state);
      return state;
    });
  });
  ipcMain.handle(IPC_CHANNELS.setupCommit, (event, config) => {
    assertTrustedIpc(event, mainWindow);
    return runSetupExclusive(async () => {
      const result = await setupCoordinator.commit(config);
      publishSetupState(setupCoordinator.getPublicState());
      await startSidecar();
      return result;
    });
  });
  ipcMain.handle(IPC_CHANNELS.setupChooseLegacy, (event) => {
    assertTrustedIpc(event, mainWindow);
    return runSetupExclusive(async () => {
      const selection = await dialog.showOpenDialog(mainWindow, {
        title: "选择旧版 QQ Group Digest 项目目录",
        properties: ["openDirectory", "dontAddToRecent"],
      });
      if (selection.canceled || selection.filePaths.length !== 1) {
        return { canceled: true };
      }
      const migration = await setupCoordinator.migrate(selection.filePaths[0]);
      const state = await setupCoordinator.probe();
      publishSetupState(state);
      if (!state.required) await startSidecar();
      return { canceled: false, migration };
    });
  });
  // 查单只从控制台页面发起。控制台可以带一个联系方式过来（账号榜上点某个 QQ 号），
  // 但它是 sidecar 提供的页面，所以那个值必须过白名单才敢送进第三方页面。
  ipcMain.handle(IPC_CHANNELS.lookupOpenFromConsole, async (event, contact) => {
    assertTrustedConsoleIpc(event, webView, webConsoleOrigin);
    return openLookup(assertLookupContact(contact));
  });
}

async function openLookup(contact = null) {
  try {
    // The console renders the outcome (auto-solved / needs the captcha typed by
    // hand / why it failed), so the result has to survive the IPC hop.
    const result = await openLookupWindow(mainWindow, { iconPath: appIconPath, contact });
    return {
      mode: String(result?.mode || "manual"),
      ok: result?.ok !== false,
      total: typeof result?.total === "number" ? result.total : null,
      listLength: typeof result?.listLength === "number" ? result.listLength : null,
      error: result?.error ? String(result.error) : null,
    };
  } catch (error) {
    const message = safeError(error, "订单查询窗口打开失败");
    logDesktop({
      level: "error",
      component: "main",
      action: "open-lookup",
      result: "failed",
      errorCode: "lookup-open",
      message,
    });
    throw new Error(message);
  }
}

async function initializeSetup() {
  const target = sidecarTarget("desktop-setup");
  const helper = new SetupHelperClient({
    ...target,
    env: childEnvironment(),
    spawn,
    timeoutMs: 10_000,
  });
  setupCoordinator = new SetupCoordinator(helper);
  let state;
  try {
    state = await setupCoordinator.probe();
  } catch (error) {
    publishSetupState({
      ...setupCoordinator.getPublicState(),
      required: true,
      error: safeError(error, "首次设置检测失败"),
    });
    return;
  }
  publishSetupState(state);
  if (state.required) return;
  // A runtime that fails to start is not an unfinished first-run setup. Sending
  // the user back to the wizard would strand them: the config already exists, so
  // committing it again fails and the status panel's retry stays hidden.
  // startSidecar already publishes the error state the recovery actions need.
  await startSidecar().catch(() => {});
}

if (!hasSingleInstanceLock) {
  app.quit();
} else {
  // Must match build.appId: Windows keys the taskbar button to this id, and an
  // unset one makes the running window a stranger to the installed shortcut --
  // a second, iconless button appears instead of lighting up the pinned one.
  app.setAppUserModelId("com.qqdigest.desktop");
  configureStoragePaths();
  app.on("second-instance", () => {
    if (!mainWindow) return;
    if (mainWindow.isMinimized()) mainWindow.restore();
    mainWindow.show();
    mainWindow.focus();
  });
  app.on("before-quit", (event) => {
    if (sidecarStopped) return;
    event.preventDefault();
    if (quitting) return;
    quitting = true;
    stopSidecar()
      .catch(() => {})
      .finally(() => app.quit());
  });
  app.on("window-all-closed", () => app.quit());
  app.whenReady().then(async () => {
    mainWindow = createMainWindow();
    registerIpcHandlers();
    await initializeSetup();
  });
}
