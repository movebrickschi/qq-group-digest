import { isAllowedLoopbackNavigation } from "./app-protocol.mjs";

export const TRUSTED_RENDERER_URL = "app://renderer/";

export const IPC_CHANNELS = Object.freeze({
  runtimeState: "runtime:state",
  runtimeGetState: "runtime:get-state",
  runtimeAction: "runtime:action",
  setupProbe: "setup:probe",
  setupCommit: "setup:commit",
  setupChooseLegacy: "setup:choose-legacy",
  // Opens the isolated order-lookup window, asked for by the embedded web
  // console — the only screen that offers the lookup. The guard is specific to
  // that caller: the console lives in its own view and its frame URL is the
  // sidecar's loopback origin, never app://renderer/.
  lookupOpenFromConsole: "lookup:open-from-console",
});

export const IPC_INVOKE_CHANNELS = Object.freeze([
  IPC_CHANNELS.runtimeGetState,
  IPC_CHANNELS.runtimeAction,
  IPC_CHANNELS.setupProbe,
  IPC_CHANNELS.setupCommit,
  IPC_CHANNELS.setupChooseLegacy,
  IPC_CHANNELS.lookupOpenFromConsole,
]);

export function assertTrustedIpc(event, trustedWindow) {
  if (
    !trustedWindow ||
    trustedWindow.isDestroyed() ||
    !event ||
    event.sender !== trustedWindow.webContents ||
    event.senderFrame?.url !== TRUSTED_RENDERER_URL
  ) {
    throw new Error("拒绝不可信 IPC 调用");
  }
}

/**
 * 只认「当前这个 Web 控制台视图」发来的调用：发送者必须是那个视图本身，
 * 发起帧必须还停在 sidecar 的 loopback 源上。视图被销毁、换了源、或换成别的
 * webContents，都当不可信拒掉。
 */
export function assertTrustedConsoleIpc(event, consoleView, expectedOrigin) {
  const contents = consoleView?.webContents;
  if (
    !contents ||
    contents.isDestroyed?.() ||
    !event ||
    event.sender !== contents ||
    !expectedOrigin ||
    !isAllowedLoopbackNavigation(event.senderFrame?.url, expectedOrigin)
  ) {
    throw new Error("拒绝不可信 IPC 调用");
  }
}

const QQ_NUMBER = /^[1-9][0-9]{4,10}$/;
const QQ_MAIL_SUFFIX = "@qq.com";

/**
 * 控制台只能请求「拿某个 QQ 号去查单」，不能请求「往第三方页面的输入框里打任意字」。
 * 放行的只有 QQ 号本身和它拼出来的 QQ 邮箱两种形态；``null`` 表示不预填。
 */
export function assertLookupContact(value) {
  if (value === undefined || value === null) return null;
  if (typeof value === "string") {
    const digits = value.endsWith(QQ_MAIL_SUFFIX)
      ? value.slice(0, -QQ_MAIL_SUFFIX.length)
      : value;
    if (QQ_NUMBER.test(digits)) return value;
  }
  throw new Error("不支持的查单联系方式");
}

export function assertAllowedRuntimeAction(action, allowedActions) {
  if (
    typeof action !== "string" ||
    !allowedActions ||
    typeof allowedActions.has !== "function" ||
    !allowedActions.has(action)
  ) {
    throw new Error("不支持的 runtime 恢复操作");
  }
  return action;
}
