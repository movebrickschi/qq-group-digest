import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const sourceRoot = path.join(here, "..", "src");

async function initializeSetupSource() {
  const main = await readFile(path.join(sourceRoot, "main.mjs"), "utf8");
  const match = /async function initializeSetup\(\) \{[\s\S]*?\n\}/.exec(main);
  assert.ok(match, "main.mjs must declare initializeSetup");
  return match[0];
}

test("a failed runtime start never reopens the first-run wizard", async () => {
  const source = await initializeSetupSource();
  // Reopening the wizard after the config exists is a dead end: committing it
  // again fails with 桌面配置已存在 and the status panel's retry stays hidden.
  const lastRequiredTrue = source.lastIndexOf("required: true");
  const firstStartSidecar = source.indexOf("startSidecar()");
  assert.notEqual(lastRequiredTrue, -1);
  assert.notEqual(firstStartSidecar, -1);
  assert.ok(
    lastRequiredTrue < firstStartSidecar,
    "只有 setup 探测失败才能置 required: true",
  );
  assert.match(source, /startSidecar\(\)\.catch\(/);
});

test("a failed setup probe keeps the wizard with a bounded reason", async () => {
  const source = await initializeSetupSource();
  const probeCatch = /catch \(error\) \{[\s\S]*?\n  \}/.exec(source);
  assert.ok(probeCatch, "initializeSetup must handle a failing setup probe");
  assert.match(probeCatch[0], /required: true/);
  assert.match(probeCatch[0], /safeError\(error, "首次设置检测失败"\)/);
  assert.doesNotMatch(probeCatch[0], /startSidecar/);
});

test("renderer keeps recovery actions reachable outside the wizard", async () => {
  const renderer = await readFile(path.join(sourceRoot, "renderer", "app.js"), "utf8");
  assert.match(renderer, /setupPanel\.hidden = !required/);
  assert.match(renderer, /statusPanel\.hidden = required/);
  assert.match(renderer, /const canRetry = !localMode &&/);
});

test("local mode banner stays visible beside the mounted console", async () => {
  const main = await readFile(path.join(sourceRoot, "main.mjs"), "utf8");
  const css = await readFile(path.join(sourceRoot, "renderer", "app.css"), "utf8");
  const html = await readFile(path.join(sourceRoot, "renderer", "index.html"), "utf8");
  const renderer = await readFile(path.join(sourceRoot, "renderer", "app.js"), "utf8");

  const reserved = /const LOCAL_MODE_BANNER_HEIGHT = (\d+);/.exec(main);
  const rendered = /\.local-banner \{[^}]*height: (\d+)px;/.exec(css);
  assert.ok(reserved, "main.mjs must declare the reserved strip height");
  assert.ok(rendered, "app.css must declare the banner height");
  assert.equal(
    reserved[1],
    rendered[1],
    "预留高度与横幅高度必须一致，否则控制台会盖住提示",
  );

  assert.match(main, /currentState\.mode === "local" \? LOCAL_MODE_BANNER_HEIGHT : 0/);
  assert.match(html, /id="localBanner"/);
  // Local mode leaves the OneBot source permanently empty, so the banner has to
  // name the source the user must switch to.
  assert.match(renderer, /本地解密库/);
});

test("the wizard preselects a detected QQ account", async () => {
  const renderer = await readFile(path.join(sourceRoot, "renderer", "app.js"), "utf8");
  // The manual option carries an empty value, which equals the untouched
  // selection; restoring it unconditionally leaves QQ 号 blank on first run.
  assert.match(renderer, /accountTouched && \[\.\.\.accountSelect\.options\]/);
  assert.match(renderer, /accountTouched = true/);
  assert.match(renderer, /accountSelect\.selectedIndex = 1/);
});

test("local mode keeps the NapCat retry reachable inside the banner", async () => {
  const html = await readFile(path.join(sourceRoot, "renderer", "index.html"), "utf8");
  const renderer = await readFile(path.join(sourceRoot, "renderer", "app.js"), "utf8");
  const main = await readFile(path.join(sourceRoot, "main.mjs"), "utf8");

  // The status panel's own retry button sits behind the console in local mode.
  const banner = /<div id="localBanner"[\s\S]*?<\/div>/.exec(html);
  assert.ok(banner, "index.html must declare the local mode banner");
  assert.match(banner[0], /id="localRetryBtn"/);
  assert.match(renderer, /localRetryBtn\.addEventListener\("click", retryNapCat\)/);
  assert.match(renderer, /setPending\(localRetryBtn, busy\)/);
  assert.match(renderer, /if \(localMode\) localBannerText\.textContent/);

  // Leaving local mode uncovers the QR panel the retry hands the user to.
  assert.match(main, /leftLocalMode && webView && !isRuntimeFullyReady\(state\)/);
});
