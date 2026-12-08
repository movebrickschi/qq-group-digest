import path from "node:path";

const ASSETS = new Map([
  ["/", ["index.html", "text/html; charset=utf-8"]],
  ["/index.html", ["index.html", "text/html; charset=utf-8"]],
  ["/app.js", ["app.js", "text/javascript; charset=utf-8"]],
  ["/app.css", ["app.css", "text/css; charset=utf-8"]],
]);

// Must stay identical to the meta policy in renderer/index.html: both apply to
// the same document and the browser enforces their intersection, so a stricter
// directive here silently overrides what the document declares. The login QR is
// an inline PNG the sidecar rasterises from NapCat's deep link, hence data:.
export const APP_CONTENT_SECURITY_POLICY = [
  "default-src 'none'",
  "base-uri 'none'",
  "object-src 'none'",
  "frame-ancestors 'none'",
  "img-src 'self' data: https://ptlogin2.qq.com https://*.ptlogin2.qq.com",
  "style-src 'self'",
  "script-src 'self'",
  "connect-src 'none'",
  "form-action 'none'",
].join("; ");

export function resolveRendererAsset(rawUrl, rendererRoot) {
  let url;
  try {
    url = new URL(rawUrl);
  } catch {
    throw new Error("无效 app URL");
  }
  if (
    url.protocol !== "app:" ||
    url.hostname !== "renderer" ||
    url.username !== "" ||
    url.password !== "" ||
    url.port !== "" ||
    url.search !== "" ||
    url.hash !== ""
  ) {
    throw new Error("app URL 越界");
  }
  const asset = ASSETS.get(url.pathname);
  if (!asset) throw new Error("app 资源不存在");
  const root = path.resolve(rendererRoot);
  const filePath = path.resolve(root, asset[0]);
  if (filePath !== root && !filePath.startsWith(`${root}${path.sep}`)) {
    throw new Error("app 资源路径越界");
  }
  return { filePath, contentType: asset[1] };
}

export function isAllowedLoopbackNavigation(rawUrl, expectedOrigin) {
  try {
    const url = new URL(rawUrl);
    return (
      url.protocol === "http:" &&
      url.hostname === "127.0.0.1" &&
      url.username === "" &&
      url.password === "" &&
      url.origin === expectedOrigin
    );
  } catch {
    return false;
  }
}
