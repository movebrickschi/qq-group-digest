"use strict";

const path = require("node:path");
const {
  flipFuses,
  FuseVersion,
  FuseV1Options,
} = require("@electron/fuses");

module.exports = async function hardenElectronAfterPack(context) {
  if (context.electronPlatformName !== "win32" || context.arch !== 1) {
    throw new Error("QQ Digest release supports only Windows x64");
  }
  const executable = path.join(
    context.appOutDir,
    `${context.packager.appInfo.productFilename}.exe`,
  );
  await flipFuses(executable, {
    version: FuseVersion.V1,
    [FuseV1Options.RunAsNode]: false,
    [FuseV1Options.EnableCookieEncryption]: true,
    [FuseV1Options.EnableNodeOptionsEnvironmentVariable]: false,
    [FuseV1Options.EnableNodeCliInspectArguments]: false,
    [FuseV1Options.EnableEmbeddedAsarIntegrityValidation]: true,
    [FuseV1Options.OnlyLoadAppFromAsar]: true,
    // Must stay false: this fuse makes the browser process load its V8 snapshot
    // from browser_v8_context_snapshot.bin, which the prebuilt Electron
    // distribution does not ship. Enabling it aborts startup with
    // "Error loading V8 startup snapshot file" (exit 0x80000003).
    [FuseV1Options.LoadBrowserProcessSpecificV8Snapshot]: false,
    [FuseV1Options.GrantFileProtocolExtraPrivileges]: false,
    strictlyRequireAllFuses: true,
  });
};
