/**
 * Automatic order lookup against pay.ldxp.cn:
 * captchaStart → OCR → captchaCheck(ticket) → Order/list.
 *
 * Uses the same persistent Electron session partition as the lookup window so
 * any WAF cookies already cleared in that window are reused.
 */
import { session } from "electron";

import { recognizeCaptchaAnswers } from "./ldxp-captcha-ocr.mjs";
import { captchaSign } from "./ldxp-captcha-sign.mjs";
import { isWafBlocked, isWafResponse, LookupWafError, WAF_STATUS } from "./ldxp-waf.mjs";

export { captchaSign, isWafBlocked, LookupWafError };

export const LOOKUP_PARTITION = "persist:order-lookup";
const ORIGIN = "https://pay.ldxp.cn";
const CAPTCHA_START = `${ORIGIN}/shopApi/Common/captchaStart`;
const ORDER_LIST = `${ORIGIN}/shopApi/Order/list`;

const CHROME_USER_AGENT =
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 " +
  "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36";

const MAX_ROUNDS = 4;
/** Hammering a WAF that just refused us only deepens the rate limit. */
const WAF_TOLERANCE = 2;
const WAF_BACKOFF_MS = 1500;
const RETRY_BACKOFF_MS = 400;
/**
 * A WAF under load answers by holding the connection open rather than closing
 * it, so every call needs its own deadline — and the whole attempt needs one
 * too, because the user is staring at a window while this runs.
 */
const REQUEST_TIMEOUT_MS = 12_000;
const TOTAL_BUDGET_MS = 45_000;

const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function lookupSession() {
  return session.fromPartition(LOOKUP_PARTITION);
}

async function sessionJson(lookupSession, url, { method = "GET", body = null } = {}) {
  const headers = {
    Accept: "application/json, text/plain, */*",
    "User-Agent": CHROME_USER_AGENT,
    Referer: `${ORIGIN}/order`,
    Origin: ORIGIN,
  };
  const init = { method, headers, signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS) };
  if (body !== null) {
    headers["Content-Type"] = "application/json";
    init.body = typeof body === "string" ? body : JSON.stringify(body);
  }
  const response = await lookupSession.fetch(url, init);
  const text = await response.text();
  let json = null;
  try {
    json = JSON.parse(text);
  } catch {
    json = null;
  }
  const blocked = isWafResponse({ status: response.status, ok: response.ok, json });
  return { ok: response.ok, status: response.status, json, text, response, blocked };
}

async function sessionBytes(lookupSession, url) {
  const response = await lookupSession.fetch(url, {
    method: "GET",
    headers: {
      Accept: "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
      "User-Agent": CHROME_USER_AGENT,
      Referer: `${ORIGIN}/order`,
    },
    signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
  });
  if (!response.ok) {
    if (WAF_STATUS.has(response.status)) {
      throw new LookupWafError(`验证码图片被拦截 HTTP ${response.status}`);
    }
    throw new Error(`captcha image HTTP ${response.status}`);
  }
  const buffer = Buffer.from(await response.arrayBuffer());
  if (!buffer.length) throw new Error("captcha image empty");
  return buffer;
}

/**
 * @param {string} keywords contact / order no
 * @param {{ maxRounds?: number }} [options]
 * @returns {Promise<{ keywords: string, list: any[], total: number, ticket: string }>}
 */
export async function autoQueryOrders(keywords, options = {}) {
  const contact = String(keywords || "").trim();
  if (!contact) throw new Error("查单联系方式为空");

  const maxRounds = options.maxRounds ?? MAX_ROUNDS;
  const budgetMs = options.budgetMs ?? TOTAL_BUDGET_MS;
  const deadline = Date.now() + budgetMs;
  const ses = lookupSession();
  let lastError = null;
  let wafHits = 0;

  /** Give up headlessly once the WAF has said no twice — the UI path can still win. */
  const noteWafHit = (message) => {
    wafHits += 1;
    lastError = new LookupWafError(message);
    if (wafHits >= WAF_TOLERANCE) throw lastError;
  };

  for (let round = 0; round < maxRounds; round += 1) {
    if (Date.now() >= deadline) {
      lastError = lastError || new Error("自动查单超时");
      break;
    }
    if (round > 0) {
      // eslint-disable-next-line no-await-in-loop
      await delay(wafHits > 0 ? WAF_BACKOFF_MS : RETRY_BACKOFF_MS * round);
    }

    try {
      // eslint-disable-next-line no-await-in-loop
      const started = await sessionJson(ses, CAPTCHA_START, {
        method: "POST",
        body: { code: "" },
      });
      if (started.blocked) {
        noteWafHit(`验证码接口被拦截 HTTP ${started.status}`);
        continue;
      }
      if (!started.json || started.json.code !== 1 || !started.json.data) {
        lastError = new Error(
          `验证码初始化失败: ${(started.json && started.json.msg) || started.status}`,
        );
        continue;
      }
      const { img_url: imgUrl, check_url: checkUrl, ip } = started.json.data;
      if (!imgUrl || !checkUrl || !ip) {
        lastError = new Error("验证码接口返回不完整");
        continue;
      }

      // The server mints a new code on every image request, so whatever comes
      // back here is authoritative — recognise it and answer immediately.
      // eslint-disable-next-line no-await-in-loop
      const image = await sessionBytes(ses, imgUrl);
      // eslint-disable-next-line no-await-in-loop
      const answers = await recognizeCaptchaAnswers(image);

      let ticket = null;
      for (const code of answers) {
        const signed = captchaSign(code, ip);
        // eslint-disable-next-line no-await-in-loop
        const checked = await sessionJson(ses, checkUrl, {
          method: "POST",
          body: { code, sign: signed },
        });
        if (checked.blocked) {
          noteWafHit(`验证码校验被拦截 HTTP ${checked.status}`);
          break;
        }
        if (checked.json && checked.json.code === 1 && checked.json.data?.ticket) {
          ticket = String(checked.json.data.ticket);
          break;
        }
      }
      if (!ticket) {
        lastError = lastError || new Error("验证码识别未通过，重试中");
        continue;
      }

      // eslint-disable-next-line no-await-in-loop
      const listed = await sessionJson(ses, ORDER_LIST, {
        method: "POST",
        body: {
          status: 999,
          current: 1,
          pageSize: 20,
          total: 0,
          keywords: contact,
          ticket,
        },
      });
      if (listed.blocked) {
        noteWafHit(`订单接口被拦截 HTTP ${listed.status}`);
        continue;
      }
      if (!listed.json || listed.json.code !== 1 || !listed.json.data) {
        lastError = new Error(
          `订单查询失败: ${(listed.json && listed.json.msg) || listed.status}`,
        );
        // Ticket may be single-use; start over with a fresh captcha.
        continue;
      }
      const list = Array.isArray(listed.json.data.list) ? listed.json.data.list : [];
      const total = Number(listed.json.data.total) || list.length;
      return { keywords: contact, list, total, ticket };
    } catch (error) {
      if (isWafBlocked(error)) throw error;
      lastError = error instanceof Error ? error : new Error(String(error));
    }
  }

  throw lastError || new Error("自动查单失败");
}
