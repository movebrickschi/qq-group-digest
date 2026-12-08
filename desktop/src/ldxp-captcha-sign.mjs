import { createHash } from "node:crypto";

/**
 * pay.ldxp.cn captcha check signature:
 * ``MD5( MD5(code + ip) + "JING" )`` (hex, lowercase).
 */
export function captchaSign(code, ip) {
  const inner = createHash("md5").update(`${code}${ip}`, "utf8").digest("hex");
  return createHash("md5").update(`${inner}JING`, "utf8").digest("hex");
}
