import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const desktopRoot = path.join(here, "..");

async function packageJson() {
  return JSON.parse(await readFile(path.join(desktopRoot, "package.json"), "utf8"));
}

test("electron-builder packages only NSIS x64 and fixed offline resources", async () => {
  const pkg = await packageJson();
  assert.equal(pkg.devDependencies["@electron/fuses"], "1.8.0");
  assert.equal(pkg.devDependencies.electron, "35.7.5");
  assert.equal(pkg.devDependencies["electron-builder"], "26.0.12");
  assert.equal(pkg.scripts.dist, "electron-builder --win nsis --x64");
  assert.equal(pkg.build.asar, true);
  assert.equal(pkg.build.afterPack, "scripts/after-pack.cjs");
  assert.deepEqual(pkg.build.win.target, [{ target: "nsis", arch: ["x64"] }]);
  assert.equal(pkg.build.win.requestedExecutionLevel, "requireAdministrator");
  assert.equal(pkg.build.nsis.perMachine, true);
  assert.equal(pkg.build.nsis.oneClick, false);

  const resources = new Map(pkg.build.extraResources.map((item) => [item.to, item.from]));
  assert.equal(resources.get("sidecar"), "../build/sidecar/qq-digest");
  assert.equal(resources.get("napcat"), "../build/napcat-shell");
  assert.equal(resources.get("napcat/node_modules"), "../build/napcat-shell/node_modules");
  assert.equal(resources.get("THIRD_PARTY_NOTICES.md"), "../THIRD_PARTY_NOTICES.md");
  assert.equal(resources.get("licenses/QQ-Group-Digest-LICENSE.txt"), "../LICENSE");
  assert.equal(resources.get("licenses/NapCat-LICENSE.txt"), "../third_party/napcat/LICENSE");
  assert.equal(resources.get("release-metadata"), "../build/release-metadata");
  assert.equal(pkg.build.publish, null);
});

test("the installer and the exe carry the app icon at every size Windows asks for", async () => {
  const pkg = await packageJson();
  assert.equal(pkg.build.win.icon, "build/icon.ico");

  const ico = await readFile(path.join(desktopRoot, "build", "icon.ico"));
  assert.equal(ico.readUInt16LE(0), 0, "ICO reserved field");
  assert.equal(ico.readUInt16LE(2), 1, "ICO image type");
  const declared = new Set();
  for (let index = 0; index < ico.readUInt16LE(4); index += 1) {
    const width = ico[6 + index * 16];
    declared.add(width === 0 ? 256 : width);
  }
  // A missing size is not a missing icon: Windows scales the nearest one it
  // finds, and that fallback is where taskbar icons pick up their fringes.
  for (const size of [16, 20, 24, 32, 48, 256]) {
    assert.ok(declared.has(size), `icon.ico has no ${size}px entry`);
  }
});

test("the window names itself so Windows groups it under the installed shortcut", async () => {
  const main = await readFile(path.join(desktopRoot, "src", "main.mjs"), "utf8");
  const pkg = await packageJson();
  // Without a matching AppUserModelID the taskbar treats the running window as
  // a stranger to the shortcut: it pins the wrong entry and drops the icon.
  assert.match(main, new RegExp(`setAppUserModelId\\("${pkg.build.appId}"\\)`));
  // Packaging alone leaves `pnpm start` on the default Electron icon.
  assert.match(main, /icon: appIconPath/);

  const png = await readFile(path.join(desktopRoot, "src", "assets", "app-icon.png"));
  assert.equal(png.subarray(1, 4).toString("ascii"), "PNG");
});

test("afterPack disables dangerous Electron fuses and enables ASAR integrity", async () => {
  const hook = await readFile(path.join(desktopRoot, "scripts", "after-pack.cjs"), "utf8");
  assert.match(hook, /FuseVersion\.V1/);
  assert.match(hook, /RunAsNode\]: false/);
  assert.match(hook, /EnableNodeOptionsEnvironmentVariable\]: false/);
  assert.match(hook, /EnableNodeCliInspectArguments\]: false/);
  assert.match(hook, /EnableCookieEncryption\]: true/);
  assert.match(hook, /EnableEmbeddedAsarIntegrityValidation\]: true/);
  assert.match(hook, /OnlyLoadAppFromAsar\]: true/);
  assert.match(hook, /GrantFileProtocolExtraPrivileges\]: false/);
  assert.match(hook, /strictlyRequireAllFuses: true/);
});

test("afterPack keeps the browser-specific V8 snapshot fuse off for prebuilt Electron", async () => {
  const hook = await readFile(path.join(desktopRoot, "scripts", "after-pack.cjs"), "utf8");
  const verifier = await readFile(path.join(desktopRoot, "scripts", "verify-fuses.cjs"), "utf8");
  assert.match(hook, /LoadBrowserProcessSpecificV8Snapshot\]: false/);
  assert.match(verifier, /LoadBrowserProcessSpecificV8Snapshot, DISABLED/);
});
