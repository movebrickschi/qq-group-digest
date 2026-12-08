"use strict";
// This file must stay CommonJS and self-contained. The shell window runs with
// sandbox: true, and sandboxed preload scripts are CommonJS only with a
// polyfilled require limited to a few built-ins: an ESM preload fails to load
// with "Cannot use import statement outside a module", and requiring a local
// module such as ./ipc-security.mjs is not available either. The channel names
// below therefore mirror IPC_CHANNELS in ipc-security.mjs; the
// preload-channel-parity test keeps the two in sync.
const { contextBridge, ipcRenderer } = require("electron");

const CHANNELS = Object.freeze({
  runtimeState: "runtime:state",
  runtimeGetState: "runtime:get-state",
  runtimeAction: "runtime:action",
  setupProbe: "setup:probe",
  setupCommit: "setup:commit",
  setupChooseLegacy: "setup:choose-legacy",
});

const api = Object.freeze({
  getRuntimeState: () => ipcRenderer.invoke(CHANNELS.runtimeGetState),
  subscribeRuntimeState: (listener) => {
    if (typeof listener !== "function") throw new TypeError("listener 必须是函数");
    const wrapped = (_event, state) => listener(state);
    ipcRenderer.on(CHANNELS.runtimeState, wrapped);
    return () => ipcRenderer.removeListener(CHANNELS.runtimeState, wrapped);
  },
  retryNapCat: () => ipcRenderer.invoke(CHANNELS.runtimeAction, "retry_napcat"),
  refreshQr: () => ipcRenderer.invoke(CHANNELS.runtimeAction, "refresh_qr"),
  restartNapCat: () => ipcRenderer.invoke(CHANNELS.runtimeAction, "restart_napcat"),
  refreshSetup: (ollamaBaseUrl) =>
    ipcRenderer.invoke(CHANNELS.setupProbe, String(ollamaBaseUrl || "")),
  completeSetup: (config) => ipcRenderer.invoke(CHANNELS.setupCommit, config),
  importLegacyData: () => ipcRenderer.invoke(CHANNELS.setupChooseLegacy),
});

contextBridge.exposeInMainWorld("qqDigest", api);
