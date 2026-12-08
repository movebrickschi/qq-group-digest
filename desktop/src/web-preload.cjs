"use strict";
// Preload for the embedded web console. Same CommonJS / self-contained rule as
// preload.cjs: that view is sandboxed too, so an ESM preload never loads and a
// local require is not available. The channel name mirrors IPC_CHANNELS in
// ipc-security.mjs; the preload-channel-parity test keeps the two in sync.
//
// The console is a page served by the local sidecar rather than our own
// renderer, so it gets exactly one capability — ask for the order-lookup
// window — and no handle on ipcRenderer to reach anything else with.
const { contextBridge, ipcRenderer } = require("electron");

const CHANNELS = Object.freeze({
  lookupOpenFromConsole: "lookup:open-from-console",
});

// contact 是可选的预填联系方式（QQ 号或 QQ 邮箱）。主进程按白名单校验后才会用，
// 这里不做判断，免得两处规则各说各话。
const api = Object.freeze({
  openOrderLookup: (contact) =>
    ipcRenderer.invoke(CHANNELS.lookupOpenFromConsole, contact ?? null),
});

contextBridge.exposeInMainWorld("qqDigestDesktop", api);
