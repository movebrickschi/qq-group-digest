import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { APP_CONTENT_SECURITY_POLICY } from "../src/app-protocol.mjs";
import {
  assertAllowedRuntimeAction,
  assertLookupContact,
  assertTrustedConsoleIpc,
  assertTrustedIpc,
  IPC_CHANNELS,
  IPC_INVOKE_CHANNELS,
  TRUSTED_RENDERER_URL,
} from "../src/ipc-security.mjs";
import { RUNTIME_ACTIONS } from "../src/runtime-supervisor.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const sourceRoot = path.join(here, "..", "src");

function parsePolicy(policy) {
  return Object.fromEntries(
    policy
      .split(";")
      .map((part) => part.trim())
      .filter(Boolean)
      .map((part) => {
        const [name, ...values] = part.split(/\s+/u);
        return [name, values.join(" ")];
      }),
  );
}

test("Electron shell keeps Node out of both renderer processes", async () => {
  const main = await readFile(path.join(sourceRoot, "main.mjs"), "utf8");
  const preload = await readFile(path.join(sourceRoot, "preload.cjs"), "utf8");
  assert.match(main, /requestSingleInstanceLock\(\)/);
  assert.match(main, /nodeIntegration:\s*false/g);
  assert.match(main, /contextIsolation:\s*true/g);
  assert.match(main, /sandbox:\s*true/g);
  assert.match(main, /setWindowOpenHandler/);
  assert.match(main, /setPermissionRequestHandler/);
  assert.match(main, /protocol\.handle\("app"/);
  // The app scheme must be served from the window's own partition session; the
  // protocol module only serves the default session, which leaves the shell
  // window blank and never shown.
  assert.match(main, /\.protocol\.handle\("app"/);
  assert.doesNotMatch(main, /^\s*protocol\.handle\("app"/m);
  assert.match(main, /assertTrustedIpc/);
  assert.match(main, /isRuntimeFullyReady/);
  assert.doesNotMatch(main, /attachWebConsole\(ready\.bootstrap\)/);
  assert.match(main, /dialog\.showOpenDialog/);
  assert.doesNotMatch(preload, /bootstrap|token|spawn|exec|readFile|showOpenDialog/);
  assert.doesNotMatch(preload, /exposeInMainWorld\([^,]+,\s*ipcRenderer/);
});


test("recovery UI exposes only fixed trusted actions and redacted rotating logs", async () => {
  const main = await readFile(path.join(sourceRoot, "main.mjs"), "utf8");
  const preload = await readFile(path.join(sourceRoot, "preload.cjs"), "utf8");
  const renderer = await readFile(path.join(sourceRoot, "renderer", "app.js"), "utf8");
  const html = await readFile(path.join(sourceRoot, "renderer", "index.html"), "utf8");

  assert.match(main, /RotatingFileLogger/);
  assert.match(main, /ipcMain\.handle\(IPC_CHANNELS\.runtimeAction/);
  assert.match(main, /assertTrustedIpc\(event, mainWindow\)/);
  assert.match(main, /assertAllowedRuntimeAction\(action, RUNTIME_ACTIONS\)/);
  assert.match(preload, /retryNapCat/);
  assert.match(preload, /refreshQr/);
  assert.match(preload, /restartNapCat/);
  assert.doesNotMatch(preload, /runExecutable|argv|environment|filePath/);
  assert.match(renderer, /window\.qqDigest\.retryNapCat\(\)/);
  assert.match(renderer, /window\.qqDigest\.refreshQr\(\)/);
  assert.match(renderer, /textContent/);
  assert.match(html, /id="retryBtn"/);
  assert.match(html, /id="refreshQrBtn"/);
});


test("IPC guard enforces exact channels, sender, frame URL, and action schema", () => {
  assert.deepEqual(IPC_INVOKE_CHANNELS, [
    "runtime:get-state",
    "runtime:action",
    "setup:probe",
    "setup:commit",
    "setup:choose-legacy",
    "lookup:open-from-console",
  ]);
  assert.deepEqual(Object.values(IPC_CHANNELS).sort(), [
    "lookup:open-from-console",
    "runtime:action",
    "runtime:get-state",
    "runtime:state",
    "setup:choose-legacy",
    "setup:commit",
    "setup:probe",
  ]);
  assert.equal(new Set(Object.values(IPC_CHANNELS)).size, 7);
  assert.equal(Object.isFrozen(IPC_CHANNELS), true);

  const webContents = {};
  const trustedWindow = { isDestroyed: () => false, webContents };
  const validEvent = {
    sender: webContents,
    senderFrame: { url: TRUSTED_RENDERER_URL },
  };
  assert.doesNotThrow(() => assertTrustedIpc(validEvent, trustedWindow));

  for (const [event, window] of [
    [validEvent, null],
    [validEvent, { isDestroyed: () => true, webContents }],
    [{ ...validEvent, sender: {} }, trustedWindow],
    [{ sender: webContents }, trustedWindow],
    [{ ...validEvent, senderFrame: { url: "app://renderer/index.html" } }, trustedWindow],
    [{ ...validEvent, senderFrame: { url: "app://renderer.evil/" } }, trustedWindow],
    [{ ...validEvent, senderFrame: { url: "https://renderer/" } }, trustedWindow],
  ]) {
    assert.throws(() => assertTrustedIpc(event, window), /不可信 IPC/);
  }

  for (const action of RUNTIME_ACTIONS) {
    assert.equal(assertAllowedRuntimeAction(action, RUNTIME_ACTIONS), action);
  }
  for (const action of [null, 1, {}, "", "retry_napcat ", "open_file", "__proto__"]) {
    assert.throws(
      () => assertAllowedRuntimeAction(action, RUNTIME_ACTIONS),
      /不支持的 runtime 恢复操作/,
    );
  }
});


test("sandboxed preload stays CommonJS and self-contained", async () => {
  const main = await readFile(path.join(sourceRoot, "main.mjs"), "utf8");
  // Both views are sandboxed: neither can load an ESM preload, and the
  // polyfilled require cannot resolve local modules, so a preload must not
  // import anything but electron.
  assert.match(main, /preload\.cjs/);
  assert.doesNotMatch(main, /preload\.mjs/);
  for (const name of ["preload.cjs", "web-preload.cjs"]) {
    const preload = await readFile(path.join(sourceRoot, name), "utf8");
    assert.doesNotMatch(preload, /^\s*import\s/m, name);
    assert.doesNotMatch(preload, /require\((?!"electron"\))/, name);
    assert.match(preload, /require\("electron"\)/, name);
  }
});


test("the console preload grants one capability and nothing else", async () => {
  const main = await readFile(path.join(sourceRoot, "main.mjs"), "utf8");
  const preload = await readFile(path.join(sourceRoot, "web-preload.cjs"), "utf8");

  // The console is a page served by the sidecar, not our own renderer. Anything
  // beyond "ask for the lookup window" would hand a local HTTP server a way
  // into the shell.
  const exposed = [...preload.matchAll(/^\s{2}(\w+):/gm)].map((match) => match[1]);
  assert.deepEqual(exposed, ["lookupOpenFromConsole", "openOrderLookup"]);
  assert.doesNotMatch(preload, /bootstrap|token|spawn|exec|readFile|showOpenDialog/);
  assert.doesNotMatch(preload, /exposeInMainWorld\([^,]+,\s*ipcRenderer/);
  assert.match(preload, /exposeInMainWorld\("qqDigestDesktop"/);

  // The console view must keep every other hardening flag it had before it
  // gained a preload, and its channel must be guarded by the console-specific
  // check rather than the shell one.
  assert.match(main, /preload:\s*webPreloadPath/);
  assert.match(
    main,
    /ipcMain\.handle\(IPC_CHANNELS\.lookupOpenFromConsole[\s\S]{0,120}assertTrustedConsoleIpc\(event, webView, webConsoleOrigin\)/,
  );
  // The console now sends a contact to prefill. Handing that string straight to
  // the third-party page would widen the one capability into "type anything you
  // like into somebody else's form", so it goes through the whitelist first.
  assert.match(main, /openLookup\(assertLookupContact\(contact\)\)/);
});


test("the prefilled contact may only be a QQ number or the mail built from it", () => {
  // 不带 = 不预填。控制台「打开订单查询」不选账号时就是这种。
  assert.equal(assertLookupContact(undefined), null);
  assert.equal(assertLookupContact(null), null);

  for (const value of ["10000", "800820820", "12345678901", "800820820@qq.com"]) {
    assert.equal(assertLookupContact(value), value);
  }

  for (const value of [
    "",
    "1234", // 短于五位就不是 QQ 号
    "0123456", // QQ 号不以 0 打头
    "123456789012", // 长过十一位
    " 800820820",
    "800820820 ",
    "800820820@QQ.COM", // 大小写按原样比，不做归一
    "800820820@gmail.com",
    "800820820@qq.com.evil.cn",
    "800820820@qq.com@qq.com",
    "abc@qq.com",
    "@qq.com",
    "800820820 or 1=1",
    "<script>alert(1)</script>",
    800820820,
    {},
    ["800820820"],
  ]) {
    assert.throws(() => assertLookupContact(value), /不支持的查单联系方式/);
  }
});


test("console IPC guard pins both the sender view and its loopback origin", () => {
  const origin = "http://127.0.0.1:51872";
  const webContents = { isDestroyed: () => false };
  const consoleView = { webContents };
  const validEvent = { sender: webContents, senderFrame: { url: `${origin}/` } };

  assert.doesNotThrow(() => assertTrustedConsoleIpc(validEvent, consoleView, origin));
  assert.doesNotThrow(() =>
    assertTrustedConsoleIpc(
      { ...validEvent, senderFrame: { url: `${origin}/index.html` } },
      consoleView,
      origin,
    ),
  );

  for (const [event, view, expected] of [
    [validEvent, null, origin],
    [validEvent, { webContents: { isDestroyed: () => true } }, origin],
    [validEvent, { webContents: {} }, origin],
    [validEvent, consoleView, null],
    // A console still on loopback but on somebody else's port is somebody
    // else's server.
    [validEvent, consoleView, "http://127.0.0.1:51873"],
    [{ ...validEvent, sender: {} }, consoleView, origin],
    [{ sender: webContents }, consoleView, origin],
    [{ ...validEvent, senderFrame: { url: "https://pay.ldxp.cn/order" } }, consoleView, origin],
    [{ ...validEvent, senderFrame: { url: `${origin}.evil/` } }, consoleView, origin],
    [{ ...validEvent, senderFrame: { url: "app://renderer/" } }, consoleView, origin],
    [{ ...validEvent, senderFrame: { url: "http://localhost:51872/" } }, consoleView, origin],
  ]) {
    assert.throws(() => assertTrustedConsoleIpc(event, view, expected), /不可信 IPC/);
  }
});

test("served CSP header and document policy agree on the login QR sources", async () => {
  const html = await readFile(path.join(sourceRoot, "renderer", "index.html"), "utf8");
  const tag = /<meta http-equiv="Content-Security-Policy"[^>]*>/u.exec(html);
  assert.ok(tag, "renderer must declare a document policy");
  const declared = /content="([^"]*)"/u.exec(tag[0]);
  assert.ok(declared, "document policy must carry a content attribute");

  // Both policies apply to the same document and the browser enforces their
  // intersection, so a directive the header keeps stricter silently overrides
  // what the document asks for. img-src without data: is what blanked the login
  // QR: the sidecar rasterises NapCat's deep link into an inline PNG.
  const header = parsePolicy(APP_CONTENT_SECURITY_POLICY);
  assert.deepEqual(header, parsePolicy(declared[1]));
  assert.match(header["img-src"], /(^|\s)data:(\s|$)/u);
  assert.match(header["img-src"], /https:\/\/ptlogin2\.qq\.com/u);
});

async function declaredChannels(name) {
  const preload = await readFile(path.join(sourceRoot, name), "utf8");
  const block = /const CHANNELS = Object\.freeze\(\{([\s\S]*?)\}\);/.exec(preload);
  assert.ok(block, `${name} must declare a frozen CHANNELS map`);
  return Object.fromEntries(
    [...block[1].matchAll(/(\w+):\s*"([^"]+)"/g)].map((match) => [match[1], match[2]]),
  );
}

test("preload channel names match ipc-security", async () => {
  const shell = await declaredChannels("preload.cjs");
  const console = await declaredChannels("web-preload.cjs");

  // The two preloads partition IPC_CHANNELS: everything is reachable from
  // exactly one of them, and the console's share is the single lookup channel.
  assert.deepEqual(console, {
    lookupOpenFromConsole: IPC_CHANNELS.lookupOpenFromConsole,
  });
  assert.deepEqual({ ...shell, ...console }, { ...IPC_CHANNELS });
  assert.equal(
    Object.keys(shell).length + Object.keys(console).length,
    Object.keys(IPC_CHANNELS).length,
  );
  for (const channel of IPC_INVOKE_CHANNELS) {
    assert.ok(
      Object.values(shell).includes(channel) || Object.values(console).includes(channel),
      channel,
    );
  }
});
