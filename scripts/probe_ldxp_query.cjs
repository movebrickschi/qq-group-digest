/**
 * 链动小铺「买家自助查单」接口的无界面探测。
 *
 * 跟 probe_ldxp.cjs 的区别：那个是旁听人工操作，这个全程无人值守——窗口不显示，
 * 页面自己加载、自己填、自己点查询，拿到接口后自己退出。目的就是回答一件事：
 * 不弹页面、纯后台跑，这个查询到底成不成立。
 *
 * 为什么还是要 Electron 而不是 requests：pay.ldxp.cn 整站在阿里云 WAF 后面，
 * 服务端直接发请求只会拿到人机校验页。真浏览器过掉校验后，放行 cookie 落在下面
 * 这个持久化 profile 里，后续查询都在这个已放行的上下文里发。窗口不可见不影响
 * 渲染进程正常跑，所以「无界面」和「过 WAF」并不冲突。
 *
 * 用法（仓库根目录）：
 *
 *     desktop\node_modules\electron\dist\electron.exe scripts/probe_ldxp_query.cjs --value=10000
 *
 * --value 默认用一个查不到的号，先摸清返回结构，不去碰真实买家数据。
 */

const fs = require("node:fs");
const path = require("node:path");
const { app, BrowserWindow, session } = require("electron");

const REPO = path.resolve(__dirname, "..");
const OUT_DIR = path.join(REPO, "data", "probe", "ldxp");
const REPORT = path.join(OUT_DIR, "query-api.txt");
const HOME_URL = "https://pay.ldxp.cn/";
const ORDER_URL = "https://pay.ldxp.cn/order";

const CHROME_UA =
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 " +
  "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36";

const argOf = (name, fallback) => {
  const hit = process.argv.find((a) => a.startsWith(`--${name}=`));
  return hit ? hit.slice(name.length + 3) : fallback;
};

const TEST_VALUE = argOf("value", "10000");
// 无人值守就必须有兜底：WAF 卡住、页面改版、按钮找不到，都不能让进程赖着不走。
const HARD_TIMEOUT_MS = Number(argOf("timeout", "120000"));
const BODY_LIMIT = 8000;

fs.mkdirSync(OUT_DIR, { recursive: true });
app.setPath("userData", path.join(OUT_DIR, "profile"));

const captured = [];
const pending = new Map();
const lines = [];

function say(text) {
  lines.push(text);
  process.stdout.write(text + "\n");
}

function watch(contents) {
  let debugee;
  try {
    contents.debugger.attach("1.3");
    debugee = contents.debugger;
  } catch (error) {
    say(`debugger attach failed: ${error.message}`);
    return;
  }

  debugee.on("message", async (_event, method, params) => {
    if (method === "Network.requestWillBeSent") {
      const { request, requestId, type } = params;
      // XHR/fetch 是情报本体；Document 得留着，页面空白时全靠它的状态码断因果。
      if (type !== "XHR" && type !== "Fetch" && type !== "Document") return;
      pending.set(requestId, {
        type,
        method: request.method,
        url: request.url,
        headers: request.headers,
        postData: (request.postData || "").slice(0, BODY_LIMIT),
      });
      return;
    }

    if (method === "Network.responseReceived") {
      const record = pending.get(params.requestId);
      if (record) {
        record.status = params.response.status;
        record.mime = params.response.mimeType;
      }
      return;
    }

    if (method === "Network.loadingFinished") {
      const record = pending.get(params.requestId);
      if (!record) return;
      pending.delete(params.requestId);
      try {
        const { body } = await debugee.sendCommand("Network.getResponseBody", {
          requestId: params.requestId,
        });
        record.body = String(body || "").slice(0, BODY_LIMIT);
      } catch (error) {
        record.body = `<取响应体失败: ${error.message}>`;
      }
      captured.push(record);
    }
  });

  debugee.sendCommand("Network.enable").catch(() => {});
}

/** 在页面里跑：把前端 JS 全下下来，扒出它引用过的接口路径。 */
const DISCOVER = `(async () => {
  const seen = new Set();
  const urls = [...new Set(
    performance.getEntriesByType('resource')
      .map(e => e.name)
      .filter(n => /\\.js(\\?|$)/.test(n) && n.startsWith(location.origin))
  )];
  for (const u of urls) {
    let text;
    try { text = await (await fetch(u)).text(); } catch (e) { continue; }
    for (const m of text.matchAll(/["'\`](\\/?(?:shopApi|merchantApi|index\\/Api)\\/[A-Za-z0-9_\\-\\/]+)["'\`]/g)) seen.add(m[1]);
    for (const m of text.matchAll(/baseURL\\s*[:=]\\s*["'\`]([^"'\`]{1,60})["'\`]/g)) seen.add('baseURL= ' + m[1]);
    for (const m of text.matchAll(/url\\s*:\\s*["'\`](\\/[A-Za-z0-9_\\-\\/]{2,60})["'\`]/g)) seen.add('url= ' + m[1]);
  }
  return [...seen].sort();
})()`;

/** 在页面里跑：抓一份 DOM 快照，填表失败时靠它判断是页面变了还是选择器错了。 */
const SNAPSHOT = `(() => ({
  href: location.href,
  title: document.title,
  readyState: document.readyState,
  resources: performance.getEntriesByType('resource').length,
  html: document.documentElement.outerHTML.slice(0, 1500),
  inputs: [...document.querySelectorAll('input')].map(i => ({
    placeholder: i.placeholder, type: i.type, cls: i.className,
  })),
  buttons: [...document.querySelectorAll('button')].map(b => (b.innerText || '').trim()).filter(Boolean),
  tabs: [...document.querySelectorAll('[role="tab"], .arco-radio, .arco-tabs-tab')].map(t => (t.innerText || '').trim()).filter(Boolean),
}))()`;

/** 在页面里跑：填进查询框并点「查询」。Vue 收的是原生 input 事件，不能只改 value。 */
const submitScript = (value) => `(() => {
  const input = document.querySelector('input');
  if (!input) return { ok: false, why: '页面上找不到输入框' };
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
  setter.call(input, ${JSON.stringify(value)});
  input.dispatchEvent(new Event('input', { bubbles: true }));
  input.dispatchEvent(new Event('change', { bubbles: true }));

  const button = [...document.querySelectorAll('button')]
    .find(b => /查\\s*询|搜\\s*索/.test(b.innerText || ''));
  if (!button) return { ok: false, why: '找不到查询按钮', buttons: [...document.querySelectorAll('button')].map(b => b.innerText) };
  button.click();
  return { ok: true, filled: input.value, clicked: (button.innerText || '').trim() };
})()`;

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function finish(code) {
  const report = [];
  report.push(`链动小铺买家自助查单 · 无界面探测`);
  report.push(`查询值：${TEST_VALUE}`);
  report.push("");
  report.push(...lines);
  report.push("");
  report.push(`== 本轮捕获的请求（${captured.length} 条）==`);
  for (const record of captured) {
    report.push("");
    report.push(`[${record.type}] ${record.method} ${record.url}  [${record.status} ${record.mime}]`);
    if (record.postData) report.push(`  post : ${record.postData}`);
    if (record.body) report.push(`  resp : ${record.body}`);
  }
  fs.writeFileSync(REPORT, report.join("\n"), "utf8");
  process.stdout.write(`\n报告：${REPORT}\n`);
  app.exit(code);
}

app.on("web-contents-created", (_event, contents) => watch(contents));

app.whenReady().then(async () => {
  const timer = setTimeout(() => {
    say(`!! 超过 ${HARD_TIMEOUT_MS}ms 仍未跑完，强制退出`);
    finish(1);
  }, HARD_TIMEOUT_MS);

  const partition = session.fromPartition("persist:ldxp");
  partition.setUserAgent(CHROME_UA);

  const window = new BrowserWindow({
    show: false,
    width: 1280,
    height: 900,
    // 隐藏窗口默认会被 Chromium 当作后台页节流，定时器和渲染都被压到几乎不跑，
    // Vue 挂不上、请求发不出，看起来就像页面是空的。无界面跑必须关掉它。
    webPreferences: { partition: "persist:ldxp", sandbox: true, backgroundThrottling: false },
  });

  const settle = async (probe) => {
    let snapshot;
    for (let i = 0; i < 10; i += 1) {
      await sleep(2000);
      snapshot = await window.webContents.executeJavaScript(SNAPSHOT);
      if (probe(snapshot)) break;
    }
    return snapshot;
  };

  try {
    // 直接深链 /order 会拿到一个空 body，先走首页——真人就是这么进来的，
    // WAF 的放行也是在首页那一跳发生的。
    await window.loadURL(HOME_URL, { userAgent: CHROME_UA });
    const home = await settle((s) => s.resources > 0);
    say("== 首页快照 ==");
    say(JSON.stringify({ ...home, html: home.html.slice(0, 400) }, null, 2));

    await window.loadURL(ORDER_URL, { userAgent: CHROME_UA });
    const snapshot = await settle((s) => s.inputs.length > 0);

    say("");
    say("== 订单页快照 ==");
    say(JSON.stringify(snapshot, null, 2));

    const paths = await window.webContents.executeJavaScript(DISCOVER);
    say("");
    say(`== 前端 JS 里出现过的接口路径（${paths.length} 条）==`);
    for (const item of paths) say(`  ${item}`);

    const before = captured.length;
    const submitted = await window.webContents.executeJavaScript(submitScript(TEST_VALUE));
    say("");
    say(`== 自动提交 ==`);
    say(JSON.stringify(submitted));

    await sleep(6000);
    say(`提交后新增 ${captured.length - before} 条 XHR`);
  } catch (error) {
    say(`!! 出错：${error.message}`);
  }

  clearTimeout(timer);
  finish(0);
});
