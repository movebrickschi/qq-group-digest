import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";

import { captchaSign } from "../src/ldxp-captcha-sign.mjs";
import { recognizeCaptchaAnswers, shutdownCaptchaOcr } from "../src/ldxp-captcha-ocr.mjs";
import { isWafBlocked, isWafResponse, LookupWafError } from "../src/ldxp-waf.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const src = (name) => readFileSync(path.join(here, "..", "src", name), "utf8");

test("captchaSign matches the site's MD5(MD5(code+ip)+JING) scheme", async () => {
  // Spot-check against an independent recomputation so a typo in the salt
  // cannot silently ship.
  const code = "NJ4E";
  const ip = "121.237.95.232";
  const { createHash } = await import("node:crypto");
  const inner = createHash("md5").update(`${code}${ip}`, "utf8").digest("hex");
  const expected = createHash("md5").update(`${inner}JING`, "utf8").digest("hex");
  assert.equal(captchaSign(code, ip), expected);
  assert.match(captchaSign(code, ip), /^[a-f0-9]{32}$/);
});

test("lookup inject exposes auto-query hooks and result overlay entry points", () => {
  const inject = src("ldxp-inject.js");
  assert.match(inject, /__lookupShowResults/);
  assert.match(inject, /__lookupCaptchaState/);
  assert.match(inject, /__lookupFillCaptcha/);
  assert.match(inject, /__lookupCaptchaImageBase64/);
  assert.match(inject, /__lookupAutoSubmit/);
  assert.match(inject, /自动识别验证码/);
  // 订单卡必须把「买了啥」单独摊开，不能只剩订单号。
  assert.match(inject, /function resolveGoods/);
  assert.match(inject, /购买商品/);
  assert.match(inject, /GOODS_TYPE_LABELS/);
  assert.match(inject, /ORDER_STATUS_LABELS/);
});

test("lookup window prefers API auto-query then UI OCR fallback", () => {
  const lookup = src("ldxp-lookup.mjs");
  assert.match(lookup, /autoQueryOrders/);
  assert.match(lookup, /driveUiAutoQuery/);
  assert.match(lookup, /recognizeCaptchaAnswers/);
  assert.match(lookup, /__lookupPrefetch/);
});

test("captcha helpers only act on a dialog that is actually on screen", () => {
  // Arco keeps closed modals mounted, so an existence check reports a captcha
  // dialog that the user cannot see — the driver then waits out every round
  // against a hidden form and reports "自动识别未通过" without ever trying.
  const inject = src("ldxp-inject.js");
  assert.match(inject, /function isVisible/);
  assert.match(inject, /function captchaModal/);
  assert.match(inject, /getComputedStyle/);
  assert.match(inject, /imgReady/);
});

test("captcha image is read off the rendered pixels, never re-fetched", () => {
  // The endpoint mints a fresh code on every image request, so re-fetching the
  // src yields a different captcha than the one on screen — guaranteeing a
  // wrong answer. Reading the decoded <img> through a canvas is the only way
  // to OCR the picture the dialog is holding.
  const inject = src("ldxp-inject.js");
  const body = inject.slice(inject.indexOf("function captchaImageBase64"));
  const fnEnd = body.indexOf("\n  }");
  const fn = body.slice(0, fnEnd);
  assert.match(fn, /createElement\("canvas"\)/);
  assert.match(fn, /drawImage/);
  assert.doesNotMatch(fn, /fetch\(/);
});

test("giving up hands the user a clickable retry, not a dead-end toast", () => {
  const inject = src("ldxp-inject.js");
  assert.match(inject, /__lookupShowManualPanel/);
  assert.match(inject, /__lookupTakeRetryRequest/);
  assert.match(inject, /重新识别一次/);
  assert.match(inject, /我自己输验证码/);

  const lookup = src("ldxp-lookup.mjs");
  assert.match(lookup, /watchManualRetry/);
  assert.match(lookup, /showManualPanel/);
});

test("a reused window is only trusted when the order form really rendered", () => {
  // The old code short-circuited on the URL alone, so a blank page (or a stale
  // full-screen result overlay) was handed straight to the driver and the user
  // stared at a black window with no way to retry.
  const lookup = src("ldxp-lookup.mjs");
  assert.match(lookup, /function isOrderPageReady/);
  assert.match(lookup, /force = false/);
  assert.match(lookup, /__lookupClearOverlay/);
  assert.match(lookup, /did-fail-load/);
});

test("WAF refusals are recognised instead of being retried into the ground", () => {
  assert.equal(isWafResponse({ status: 520, ok: false, json: null }), true);
  assert.equal(isWafResponse({ status: 403, ok: false, json: null }), true);
  assert.equal(isWafResponse({ status: 429, ok: false, json: null }), true);
  // Non-JSON body on a failing JSON endpoint is the challenge page.
  assert.equal(isWafResponse({ status: 500, ok: false, json: null }), true);
  // A real application error still parses as JSON and must stay retryable.
  assert.equal(isWafResponse({ status: 200, ok: true, json: { code: 0, msg: "人机验证失败" } }), false);
  assert.equal(isWafResponse({ status: 200, ok: true, json: null }), false);

  assert.equal(isWafBlocked(new LookupWafError("blocked")), true);
  assert.equal(isWafBlocked(new Error("plain")), false);
  assert.equal(isWafBlocked(null), false);
});

test("every call into the page or the site is deadline-bounded", () => {
  // A renderer busy on a WAF challenge never answers executeJavaScript, and a
  // throttled endpoint holds the socket open instead of refusing. Either one,
  // awaited bare, freezes the whole lookup — the poll loops above can only
  // check their own timeouts between calls, so they never get the chance.
  const lookup = src("ldxp-lookup.mjs");
  assert.match(lookup, /function withTimeout/);
  assert.match(lookup, /withTimeout\(contents\.executeJavaScript/);
  assert.match(lookup, /NAVIGATION_TIMEOUT_MS/);
  assert.match(lookup, /UI_DRIVE_BUDGET_MS/);
  // Exactly one call site, and it is the wrapped one above.
  assert.equal((lookup.match(/\.executeJavaScript\(/g) || []).length, 1);

  const query = src("ldxp-auto-query.mjs");
  assert.equal((query.match(/AbortSignal\.timeout\(REQUEST_TIMEOUT_MS\)/g) || []).length, 2);
  assert.equal((query.match(/lookupSession\.fetch/g) || []).length, 2);
  assert.match(query, /TOTAL_BUDGET_MS/);
});

test("auto-query backs off and bails out once the WAF keeps refusing", () => {
  const query = src("ldxp-auto-query.mjs");
  assert.match(query, /WAF_TOLERANCE/);
  assert.match(query, /WAF_BACKOFF_MS/);
  assert.match(query, /isWafResponse/);
  assert.match(query, /if \(isWafBlocked\(error\)\) throw error;/);
});

test("OCR worker classifies a saved captcha sample when ddddocr is installed", async (t) => {
  // Prefer a fixture captured under data/probe so the suite does not depend on
  // the remote WAF being in a good mood.
  const sample = path.join(
    here,
    "..",
    "..",
    "data",
    "probe",
    "ldxp",
    "samples",
    "captcha_00.png",
  );
  let image;
  try {
    image = readFileSync(sample);
  } catch {
    t.skip(`missing fixture ${sample}`);
    return;
  }
  if (!image.length || image[0] !== 0x89) {
    t.skip("fixture is not a PNG");
    return;
  }

  try {
    const answers = await recognizeCaptchaAnswers(image);
    assert.ok(Array.isArray(answers) && answers.length > 0);
    assert.ok(answers.every((item) => typeof item === "string" && item.length > 0));
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    if (/ddddocr|OCR worker|python|unavailable/i.test(message)) {
      t.skip(message);
      return;
    }
    throw error;
  } finally {
    await shutdownCaptchaOcr();
  }
});
