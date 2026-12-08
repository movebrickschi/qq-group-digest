"use strict";

const path = require("node:path");
const {
  getCurrentFuseWire,
  FuseVersion,
  FuseV1Options,
} = require("@electron/fuses");

const DISABLED = "0".charCodeAt(0);
const ENABLED = "1".charCodeAt(0);
const expected = new Map([
  [FuseV1Options.RunAsNode, DISABLED],
  [FuseV1Options.EnableCookieEncryption, ENABLED],
  [FuseV1Options.EnableNodeOptionsEnvironmentVariable, DISABLED],
  [FuseV1Options.EnableNodeCliInspectArguments, DISABLED],
  [FuseV1Options.EnableEmbeddedAsarIntegrityValidation, ENABLED],
  [FuseV1Options.OnlyLoadAppFromAsar, ENABLED],
  // Prebuilt Electron ships no browser_v8_context_snapshot.bin, so this fuse
  // must read back as disabled or the packaged app cannot start.
  [FuseV1Options.LoadBrowserProcessSpecificV8Snapshot, DISABLED],
  [FuseV1Options.GrantFileProtocolExtraPrivileges, DISABLED],
]);

async function main() {
  const executable = process.argv[2];
  if (!executable || !path.isAbsolute(executable) || path.extname(executable).toLowerCase() !== ".exe") {
    throw new Error("usage: node verify-fuses.cjs <absolute-electron-exe>");
  }
  const wire = await getCurrentFuseWire(executable);
  if (wire.version !== FuseVersion.V1) {
    throw new Error(`unexpected fuse version: ${wire.version}`);
  }
  const result = {};
  for (const [option, state] of expected) {
    const name = FuseV1Options[option];
    const actual = wire[option];
    if (actual !== state) {
      throw new Error(`${name} fuse mismatch: expected ${state}, got ${actual}`);
    }
    result[name] = state === ENABLED;
  }
  process.stdout.write(`${JSON.stringify(result, null, 2)}\n`);
}

main().catch((error) => {
  process.stderr.write(`${error.message}\n`);
  process.exitCode = 1;
});
