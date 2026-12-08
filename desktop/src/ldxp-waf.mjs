/**
 * Edge-WAF detection for the pay.ldxp.cn lookup calls.
 *
 * Kept free of Electron imports so the rules can be unit-tested directly: the
 * cost of getting them wrong is a retry storm against a rate limiter that is
 * already unhappy with us.
 */

/**
 * Statuses the edge WAF answers with — usually on an empty body — when it
 * decides a request did not come from a real browser session.
 */
export const WAF_STATUS = Object.freeze(new Set([403, 405, 429, 503, 520, 521, 522]));

/**
 * Raised when the WAF — not the site's own logic — refused the request. The
 * caller should stop retrying headlessly and drive the real page instead,
 * because only a genuine page load can re-earn the clearance cookies.
 */
export class LookupWafError extends Error {
  /** @param {string} message */
  constructor(message) {
    super(message);
    this.name = "LookupWafError";
    this.wafBlocked = true;
  }
}

/**
 * @param {unknown} error
 * @returns {boolean} true when the failure came from the WAF
 */
export function isWafBlocked(error) {
  return Boolean(error && typeof error === "object" && error.wafBlocked === true);
}

/**
 * Decide whether a JSON endpoint's reply was a WAF refusal.
 *
 * A JSON endpoint answering a failure status with an unparseable body is the
 * challenge/blocked page, not an application-level error.
 *
 * @param {{ status: number, ok: boolean, json: unknown }} response
 * @returns {boolean}
 */
export function isWafResponse({ status, ok, json }) {
  if (WAF_STATUS.has(status)) return true;
  return json === null && !ok;
}
