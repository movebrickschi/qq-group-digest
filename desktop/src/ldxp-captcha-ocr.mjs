/**
 * Warm Python OCR worker (ddddocr) for order-lookup captchas.
 *
 * The third-party page stays sandboxed; only the main process sees image bytes.
 */
import { spawn } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
// Packaged builds keep this script outside the asar (asarUnpack) so a system
// Python can actually open it; map app.asar → app.asar.unpacked when needed.
const workerScript = (() => {
  const packed = path.join(here, "ldxp-captcha-ocr.py");
  if (packed.includes(`${path.sep}app.asar${path.sep}`)) {
    return packed.replace(`${path.sep}app.asar${path.sep}`, `${path.sep}app.asar.unpacked${path.sep}`);
  }
  return packed;
})();

const REQUEST_TIMEOUT_MS = 20_000;
const START_TIMEOUT_MS = 45_000;

let worker = null;
/** @type {Promise<void>|null} */
let readyPromise = null;
let nextId = 1;
/** @type {Map<number, { resolve: Function, reject: Function, timer: NodeJS.Timeout }>} */
const pending = new Map();
/** @type {{ resolve: Function, reject: Function, timer: NodeJS.Timeout }|null} */
let readyWaiter = null;
let stdoutBuffer = "";

function pythonCommand() {
  return process.env.QQD_PYTHON || (process.platform === "win32" ? "python" : "python3");
}

function rejectAll(error) {
  for (const [id, entry] of pending) {
    clearTimeout(entry.timer);
    entry.reject(error);
    pending.delete(id);
  }
  if (readyWaiter) {
    clearTimeout(readyWaiter.timer);
    readyWaiter.reject(error);
    readyWaiter = null;
  }
}

function handleLine(line) {
  let payload;
  try {
    payload = JSON.parse(line);
  } catch {
    return;
  }

  if (payload && payload.ready === true && readyWaiter) {
    const waiter = readyWaiter;
    readyWaiter = null;
    clearTimeout(waiter.timer);
    if (payload.ocr) waiter.resolve();
    else waiter.reject(new Error(payload.error || "ddddocr not available"));
    return;
  }

  const id = payload && payload.id;
  if (typeof id !== "number" || !pending.has(id)) return;
  const entry = pending.get(id);
  pending.delete(id);
  clearTimeout(entry.timer);
  entry.resolve(payload);
}

function attachWorker(child) {
  child.stdout.setEncoding("utf8");
  child.stdout.on("data", (chunk) => {
    stdoutBuffer += chunk;
    let index;
    while ((index = stdoutBuffer.indexOf("\n")) >= 0) {
      const line = stdoutBuffer.slice(0, index).trim();
      stdoutBuffer = stdoutBuffer.slice(index + 1);
      if (line) handleLine(line);
    }
  });
  child.stderr.setEncoding("utf8");
  child.stderr.on("data", () => {
    // Drain stderr; some OCR backends print banners.
  });
  const fail = (error) => {
    if (worker === child) {
      worker = null;
      readyPromise = null;
    }
    rejectAll(error instanceof Error ? error : new Error(String(error)));
  };
  child.on("exit", (code) => fail(new Error(`captcha OCR worker exited (${code})`)));
  child.on("error", fail);
}

function ensureWorker() {
  if (worker && !worker.killed && readyPromise) return readyPromise;

  stdoutBuffer = "";
  const child = spawn(pythonCommand(), [workerScript], {
    stdio: ["pipe", "pipe", "pipe"],
    windowsHide: true,
    env: { ...process.env, PYTHONIOENCODING: "utf-8" },
  });
  worker = child;
  attachWorker(child);

  readyPromise = new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      readyWaiter = null;
      try {
        child.kill();
      } catch {
        // ignore
      }
      reject(new Error("captcha OCR worker start timeout"));
    }, START_TIMEOUT_MS);
    readyWaiter = {
      resolve: () => {
        clearTimeout(timer);
        resolve();
      },
      reject: (error) => {
        clearTimeout(timer);
        reject(error);
      },
      timer,
    };
  });

  return readyPromise;
}

function request(payload, timeoutMs = REQUEST_TIMEOUT_MS) {
  return ensureWorker().then(
    () =>
      new Promise((resolve, reject) => {
        if (!worker || !worker.stdin.writable) {
          reject(new Error("captcha OCR worker not running"));
          return;
        }
        const id = nextId++;
        const timer = setTimeout(() => {
          pending.delete(id);
          reject(new Error("captcha OCR timeout"));
        }, timeoutMs);
        pending.set(id, { resolve, reject, timer });
        try {
          worker.stdin.write(`${JSON.stringify({ ...payload, id })}\n`);
        } catch (error) {
          pending.delete(id);
          clearTimeout(timer);
          reject(error);
        }
      }),
  );
}

/**
 * @param {Buffer|Uint8Array} imageBytes
 * @returns {Promise<string[]>} candidate captcha answers, best-first
 */
export async function recognizeCaptchaAnswers(imageBytes) {
  const image_b64 = Buffer.from(imageBytes).toString("base64");
  const result = await request({ image_b64 });
  if (!result || result.ok !== true) {
    throw new Error((result && result.error) || "captcha OCR failed");
  }
  const answers = Array.isArray(result.answers) ? result.answers.filter(Boolean) : [];
  if (!answers.length) {
    throw new Error(`captcha OCR empty (raw=${result.raw || ""})`);
  }
  return answers;
}

export async function shutdownCaptchaOcr() {
  if (!worker) return;
  try {
    worker.stdin.end();
  } catch {
    // ignore
  }
  try {
    worker.kill();
  } catch {
    // ignore
  }
  worker = null;
  readyPromise = null;
}
