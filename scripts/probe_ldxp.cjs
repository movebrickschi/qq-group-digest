/**
 * 链动小铺商户后台的一次性登录探针。
 *
 * 目的只有一个：把「登录之后，按 QQ 号查订单」这件事在真实浏览器里做一遍，
 * 顺手记下它到底调了哪些接口、传什么参数、回什么结构。有了这份记录，后面才
 * 谈得上写代码去查。
 *
 * 为什么必须是真浏览器：pay.ldxp.cn 整站在阿里云 WAF 的人机校验后面，服务端
 * 直接 GET 只会拿到挑战页。真浏览器过掉挑战之后，WAF 的放行 cookie 和登录会话
 * 一起留在下面这个持久化 profile 里，可以复用。
 *
 * 用法（仓库根目录）：
 *
 *     desktop\node_modules\electron\dist\electron.exe scripts/probe_ldxp.cjs
 *
 * 窗口里扫码登录 → 进订单管理 → 随便按一个买家 QQ 号搜一次 → 关窗口。
 * 结果写在 data/probe/ldxp/ 下（该目录已被 .gitignore 排除）。
 *
 * 本脚本只读不写：不提交表单、不批量请求，就是跟着你的操作旁听。
 */

const fs = require("node:fs");
const path = require("node:path");
const { app, BrowserWindow, session } = require("electron");

const REPO = path.resolve(__dirname, "..");
const OUT_DIR = path.join(REPO, "data", "probe", "ldxp");
const JSONL = path.join(OUT_DIR, "requests.jsonl");
const SUMMARY = path.join(OUT_DIR, "summary.txt");
const START_URL = "https://pay.ldxp.cn/";

// Electron 默认 UA 里带 "Electron/xx"，WAF 见了大概率直接判定为脚本。
const CHROME_UA =
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 " +
  "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36";

// 静态资源没有情报价值，混进来只会把日志淹掉。
const SKIP_TYPES = new Set(["Image", "Font", "Stylesheet", "Media", "Manifest"]);
const SKIP_EXT = /\.(png|jpe?g|gif|webp|svg|ico|css|woff2?|ttf|mp4)(\?|$)/i;

// 响应体可能整段是订单数据（也就是买家信息），截断留个样本够看结构就行。
const BODY_LIMIT = 4000;

fs.mkdirSync(OUT_DIR, { recursive: true });
fs.writeFileSync(JSONL, "");
app.setPath("userData", path.join(OUT_DIR, "profile"));

/** @type {Map<string, any>} requestId → 记录 */
const pending = new Map();
const records = [];

function interesting(url, type) {
  if (!/^https?:/i.test(url)) return false;
  if (SKIP_TYPES.has(type)) return false;
  if (SKIP_EXT.test(url)) return false;
  return true;
}

function append(record) {
  records.push(record);
  fs.appendFileSync(JSONL, JSON.stringify(record) + "\n");
}

function watch(contents) {
  let debugee;
  try {
    contents.debugger.attach("1.3");
    debugee = contents.debugger;
  } catch (error) {
    fs.appendFileSync(SUMMARY, `debugger attach failed: ${error.message}\n`);
    return;
  }

  debugee.on("message", async (_event, method, params) => {
    if (method === "Network.requestWillBeSent") {
      const { request, requestId, type } = params;
      if (!interesting(request.url, type)) return;
      pending.set(requestId, {
        method: request.method,
        url: request.url,
        type,
        postData: (request.postData || "").slice(0, BODY_LIMIT),
      });
      return;
    }

    if (method === "Network.responseReceived") {
      const record = pending.get(params.requestId);
      if (!record) return;
      record.status = params.response.status;
      record.mime = params.response.mimeType;
      return;
    }

    if (method === "Network.loadingFinished") {
      const record = pending.get(params.requestId);
      if (!record) return;
      pending.delete(params.requestId);
      // HTML 整页没必要留，我们要找的是 XHR/fetch 那些返回结构化数据的。
      const wanted = /json|text\/plain|javascript/i.test(record.mime || "");
      if (wanted) {
        try {
          const { body } = await debugee.sendCommand("Network.getResponseBody", {
            requestId: params.requestId,
          });
          record.body = String(body || "").slice(0, BODY_LIMIT);
        } catch (error) {
          record.body = `<取响应体失败: ${error.message}>`;
        }
      }
      append(record);
    }
  });

  debugee.sendCommand("Network.enable").catch(() => {});
}

function writeSummary() {
  const lines = [];
  lines.push(`链动小铺登录探针记录  共 ${records.length} 条请求`);
  lines.push(`完整记录：${JSONL}`);
  lines.push("");

  const byEndpoint = new Map();
  for (const record of records) {
    const parsed = new URL(record.url);
    const key = `${record.method} ${parsed.origin}${parsed.pathname}`;
    const entry = byEndpoint.get(key) || { key, count: 0, sample: record, params: new Set() };
    entry.count += 1;
    for (const name of parsed.searchParams.keys()) entry.params.add(name);
    if (!entry.sample.body && record.body) entry.sample = record;
    byEndpoint.set(key, entry);
  }

  const ranked = [...byEndpoint.values()].sort((a, b) => b.count - a.count);
  const orderish = ranked.filter((e) => /order|trade|pay|search|list|query/i.test(e.key));

  lines.push("== 可能与订单有关的接口 ==");
  for (const entry of orderish.length ? orderish : ranked) {
    lines.push("");
    lines.push(`${entry.key}   ×${entry.count}  [${entry.sample.status} ${entry.sample.mime}]`);
    if (entry.params.size) lines.push(`  query: ${[...entry.params].join(", ")}`);
    if (entry.sample.postData) lines.push(`  post : ${entry.sample.postData.slice(0, 400)}`);
    if (entry.sample.body) lines.push(`  resp : ${entry.sample.body.slice(0, 700)}`);
  }

  lines.push("");
  lines.push("== 全部端点 ==");
  for (const entry of ranked) lines.push(`${String(entry.count).padStart(4)}  ${entry.key}`);

  fs.writeFileSync(SUMMARY, lines.join("\n"), "utf8");
}

app.on("web-contents-created", (_event, contents) => watch(contents));

app.whenReady().then(() => {
  const partition = session.fromPartition("persist:ldxp");
  partition.setUserAgent(CHROME_UA);

  const window = new BrowserWindow({
    width: 1280,
    height: 900,
    title: "链动小铺登录探针 — 扫码登录后进订单页搜一个 QQ 号，然后关闭本窗口",
    webPreferences: { partition: "persist:ldxp", sandbox: true },
  });
  window.setMenuBarVisibility(false);
  window.loadURL(START_URL, { userAgent: CHROME_UA });

  window.on("closed", () => {
    writeSummary();
    app.quit();
  });
});
