const csrfMeta = document.querySelector('meta[name="qqdigest-csrf"]');
const csrfToken = csrfMeta ? csrfMeta.content : "";

async function secureFetch(path, opts = {}) {
  const options = { ...opts };
  const method = String(options.method || "GET").toUpperCase();
  if (method !== "GET" && method !== "HEAD") {
    const headers = new Headers(options.headers || {});
    headers.set("X-CSRF-Token", csrfToken);
    options.headers = headers;
  }
  return fetch(path, options);
}

async function api(path, opts) {
  const res = await secureFetch(path, opts);
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || res.statusText);
  return data;
}

/**
 * 忙碌态标记：禁用只是把按钮变淡，转圈才说明这一下点进去了、活儿还在跑，
 * 用户也就不会再点第二次。
 */
function setPending(el, busy) {
  if (!el) return;
  el.disabled = busy;
  el.classList.toggle("is-busy", busy);
}

/** 包一层：整段操作期间保持忙碌态，无论成功失败都恢复 */
async function withPending(el, operation) {
  setPending(el, true);
  try {
    return await operation();
  } finally {
    setPending(el, false);
  }
}

function fmtTime(ms) {
  if (!ms) return "-";
  const d = new Date(ms);
  return d.toLocaleString();
}

function renderGroups(groups) {
  const el = document.getElementById("groupTable");
  const tabMeta = document.getElementById("groupsTabMeta");
  const count = groups ? groups.length : 0;
  tabMeta.textContent = count ? `${count} 个群有消息` : "当前无活跃群";
  if (!count) {
    el.innerHTML = '<p class="empty">时间窗内暂无消息。请确认 onebot serve 已连接 NapCat。</p>';
    return;
  }
  const rows = groups.map(g => `
    <tr>
      <td>${escapeHtml(g.group_name)}</td>
      <td>${escapeHtml(String(g.group_id))}</td>
      <td>${g.count}</td>
      <td>${escapeHtml(fmtTime(g.latest_timestamp_ms))}</td>
    </tr>`).join("");
  el.innerHTML = `
    <table>
      <thead><tr><th>群名</th><th>群号</th><th>消息数</th><th>最新</th></tr></thead>
      <tbody>${rows}</tbody>
    </table>`;
}

function escapeHtml(s) {
  return String(s)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

/** 「12 分钟前」这种。按最新排序时，绝对时间要挨个换算才知道谁更近。 */
function fmtAgo(ms) {
  if (!ms) return "-";
  const minutes = Math.round((Date.now() - ms) / 60000);
  if (minutes < 1) return "刚刚";
  if (minutes < 60) return `${minutes} 分钟前`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} 小时前`;
  return `${Math.floor(hours / 24)} 天前`;
}

/**
 * 报告体积。历史条目的第二行原来是文件名，而文件名就是标题时间戳换个写法，
 * 等于同一条信息写两遍；体积至少能看出哪天的摘要厚、哪天的薄。
 *
 * @param {number} bytes `/api/reports` 里的 `size_bytes`。
 * @returns {string} 「38 KB」这类文案；入参不是非负数字时返回空串。
 */
function fmtSize(bytes) {
  if (!Number.isFinite(bytes) || bytes < 0) return "";
  if (bytes < 1024) return `${bytes} B`;
  const kib = bytes / 1024;
  if (kib < 1024) return `${kib.toFixed(kib < 10 ? 1 : 0)} KB`;
  return `${(kib / 1024).toFixed(1)} MB`;
}

const SENDER_SORTS = ["count", "latest"];
/** 只有长得像 QQ 号的 sender_id 才拿得去查单；本地扫库那条路会存 u_xxx 这种 uid。 */
const QQ_NUMBER = /^[1-9][0-9]{4,10}$/;
let senderSort = "count";
let sendersRequested = false;

/** 桌面壳注入的桥；浏览器里直接打开控制台时没有这个对象。 */
function lookupBridge() {
  const bridge = window.qqDigestDesktop;
  return bridge && typeof bridge.openOrderLookup === "function" ? bridge : null;
}

function renderSenders(payload) {
  const el = document.getElementById("accountsTable");
  const tabMeta = document.getElementById("accountsTabMeta");
  const count = document.getElementById("accountsCount");
  const hint = document.getElementById("accountsWindowHint");
  const senders = (payload && payload.senders) || [];
  const canPick = Boolean(lookupBridge());
  hint.textContent =
    `最近 ${payload.lookback_hours} 小时内发过言的账号，跨所有群统计。` +
    (canPick ? "点 QQ 号可以直接拿去查订单。" : "");
  count.textContent = senders.length ? `共 ${senders.length} 人` : "";
  tabMeta.textContent = senders.length ? `${senders.length} 人发过言` : "窗口内无人发言";
  if (!senders.length) {
    el.innerHTML = '<p class="empty">时间窗内没有消息，自然也排不出账号。</p>';
    return;
  }
  const rows = senders.map((s, index) => `
    <tr>
      <td class="rank-index">${index + 1}</td>
      <td>
        <span class="sender-name">${escapeHtml(s.sender_name)}</span>
        ${renderSenderId(String(s.sender_id), canPick)}
      </td>
      <td>${s.count}</td>
      <td>${s.group_count}</td>
      <td title="${escapeHtml(fmtTime(s.latest_timestamp_ms))}">${escapeHtml(fmtAgo(s.latest_timestamp_ms))}</td>
    </tr>`).join("");
  el.innerHTML = `
    <table>
      <thead><tr><th>#</th><th>账号</th><th>消息数</th><th>群数</th><th>最近发言</th></tr></thead>
      <tbody>${rows}</tbody>
    </table>`;
}

function renderSenderId(senderId, canPick) {
  const shown = escapeHtml(senderId);
  if (!canPick || !QQ_NUMBER.test(senderId)) {
    return `<span class="sender-id">${shown}</span>`;
  }
  return `<button class="sender-id sender-pick" type="button" data-qq="${shown}" title="用这个号查订单">${shown}</button>`;
}

async function loadSenders() {
  sendersRequested = true;
  const el = document.getElementById("accountsTable");
  try {
    renderSenders(await api(`/api/senders?sort=${encodeURIComponent(senderSort)}`));
  } catch (e) {
    document.getElementById("accountsTabMeta").textContent = "账号榜加载失败";
    el.innerHTML = `<p class="status err">${escapeHtml(e.message)}</p>`;
  }
}

/** 首次进入这一页时才拉数据；之后靠排序切换和「刷新」按钮更新。 */
function ensureSendersLoaded() {
  if (sendersRequested) return;
  loadSenders();
}

function bindAccountsPanel() {
  const options = Array.from(document.querySelectorAll("[data-sender-sort]"));
  for (const option of options) {
    option.onclick = () => {
      const next = option.dataset.senderSort;
      if (!SENDER_SORTS.includes(next) || next === senderSort) return;
      senderSort = next;
      for (const other of options) {
        const active = other === option;
        other.classList.toggle("active", active);
        other.setAttribute("aria-pressed", active ? "true" : "false");
      }
      loadSenders();
    };
  }
  // 表格每次排序、刷新都整块重画，所以事件挂在容器上而不是逐行绑。
  document.getElementById("accountsTable").onclick = (ev) => {
    const pick = ev.target.closest("[data-qq]");
    if (pick) lookupByAccount(pick.dataset.qq);
  };
}

/**
 * 下单时预留的联系方式可能是 QQ 号，也可能是 QQ 邮箱，只有用户自己知道是哪个，
 * 所以点完先问一句，再把选中的那个填进查单窗口。
 */
function askWhichContact(qq) {
  const dialog = document.getElementById("contactDialog");
  const mail = `${qq}@qq.com`;
  document.getElementById("contactDialogSubject").textContent =
    `账号 ${qq}。下单时预留的是哪个，就用哪个查。`;
  document.getElementById("contactPickQq").textContent = `QQ 账号 ${qq}`;
  document.getElementById("contactPickMail").textContent = `QQ 邮箱 ${mail}`;
  return new Promise((resolve) => {
    dialog.onclose = () => {
      // Esc 关闭不会走 submit，returnValue 保持提前清掉的空串，正好当作取消。
      const picked = dialog.returnValue;
      resolve(picked === "qq" ? qq : picked === "mail" ? mail : null);
    };
    dialog.returnValue = "";
    dialog.showModal();
  });
}

async function lookupByAccount(qq) {
  const bridge = lookupBridge();
  if (!bridge) return;
  const contact = await askWhichContact(qq);
  if (!contact) return;
  const hint = document.getElementById("orderLookupHint");
  hint.className = "status run";
  hint.textContent = `正在用 ${contact} 自动识别验证码并查询订单…`;
  try {
    const result = await bridge.openOrderLookup(contact);
    const mode = result && result.mode;
    if (mode === "auto" || mode === "ui-auto") {
      const n = result.total != null ? result.total : result.listLength;
      hint.className = "status ok";
      hint.textContent =
        n != null
          ? `已自动查完 ${contact}：${n} 条订单（验证码已自动识别）。`
          : `已自动查完 ${contact}（验证码已自动识别）。`;
      return;
    }
    if (result && result.ok === false) {
      hint.className = "status err";
      hint.textContent =
        `自动识别未完全成功，已打开查单窗口并填入 ${contact}。` +
        (result.error ? `（${result.error}）` : "请手动输入验证码后查询。");
      return;
    }
    hint.className = "status ok";
    hint.textContent = `已填入 ${contact}。如未自动出结果，请在查单窗口完成验证码。`;
  } catch (e) {
    hint.className = "status err";
    hint.textContent = e.message || "查单窗口打开失败";
  }
}

/**
 * 查单窗口是桌面壳开的原生窗口，只有桌面版注入的这个桥能触发；
 * 浏览器直接打开控制台时没有这个对象，按钮就明说用不了，而不是点了没反应。
 */
function bindOrderLookup() {
  const btn = document.getElementById("orderLookupBtn");
  const hint = document.getElementById("orderLookupHint");
  const bridge = lookupBridge();
  if (!bridge) {
    btn.disabled = true;
    hint.className = "status";
    hint.textContent = "这个入口只在桌面版窗口里能用。";
    return;
  }
  btn.onclick = () => withPending(btn, async () => {
    hint.className = "status";
    hint.textContent = "正在打开查单窗口…";
    try {
      await bridge.openOrderLookup();
      hint.className = "status ok";
      hint.textContent = "查单窗口已打开。从账号榜点 QQ 号可自动识别验证码并查单。";
    } catch (e) {
      hint.className = "status err";
      hint.textContent = e.message || "查单窗口打开失败";
    }
  });
}

/** 只剩看数据的三页；改配置的都进了设置抽屉。 */
const WORKSPACE_TABS = ["digest", "groups", "accounts"];
const WORKSPACE_TAB_STORAGE_KEY = "qq-digest-workspace-tab";

function activateWorkspaceTab(name, { focus = false, remember = true } = {}) {
  const selected = WORKSPACE_TABS.includes(name) ? name : "digest";
  for (const button of document.querySelectorAll("[data-workspace-tab]")) {
    const active = button.dataset.workspaceTab === selected;
    button.classList.toggle("active", active);
    button.setAttribute("aria-selected", active ? "true" : "false");
    button.tabIndex = active ? 0 : -1;
    if (active && focus) button.focus();
  }
  for (const panel of document.querySelectorAll("[data-workspace-panel]")) {
    panel.hidden = panel.dataset.workspacePanel !== selected;
  }
  if (remember) {
    try {
      localStorage.setItem(WORKSPACE_TAB_STORAGE_KEY, selected);
    } catch (e) {
      // 隐私模式或禁用存储不影响页签本身。
    }
  }
  // 账号榜要扫一遍消息库，进到这一页再查，别让别的页签也跟着等。
  if (selected === "accounts") ensureSendersLoaded();
}

function bindWorkspaceTabs() {
  const buttons = Array.from(document.querySelectorAll("[data-workspace-tab]"));
  for (const [index, button] of buttons.entries()) {
    button.onclick = () => activateWorkspaceTab(button.dataset.workspaceTab);
    button.onkeydown = (ev) => {
      let nextIndex = null;
      if (ev.key === "ArrowRight") nextIndex = (index + 1) % buttons.length;
      if (ev.key === "ArrowLeft") nextIndex = (index - 1 + buttons.length) % buttons.length;
      if (ev.key === "Home") nextIndex = 0;
      if (ev.key === "End") nextIndex = buttons.length - 1;
      if (nextIndex === null) return;
      ev.preventDefault();
      activateWorkspaceTab(buttons[nextIndex].dataset.workspaceTab, { focus: true });
    };
  }

  let initial = "digest";
  try {
    const remembered = localStorage.getItem(WORKSPACE_TAB_STORAGE_KEY);
    if (WORKSPACE_TABS.includes(remembered)) initial = remembered;
  } catch (e) {
    // 无法读取存储时使用默认页签。
  }
  activateWorkspaceTab(initial, { remember: false });
}

// --------------------------------------------------------------------------- //
// 设置抽屉
// --------------------------------------------------------------------------- //

/** 抽屉里的设置分区；每加一节配置就往这里登记一个名字。 */
const SETTINGS_SECTIONS = ["schedule", "prompt", "scope", "llm", "about"];
/** 落盘配置有问题的分区。抽屉关着时这些错在页面上看不见，得汇总到入口按钮上。 */
const settingsSectionErrors = new Set();
/** 动画被环境整个禁掉时 animationend 永远不来，关不上的抽屉比没动画难受得多。 */
const SETTINGS_CLOSE_FALLBACK_MS = 400;
const SETTINGS_TAB_STORAGE_KEY = "qq-digest-settings-tab";

function settingsEl(id) {
  return document.getElementById(id);
}

/**
 * 切到某个设置分类。
 *
 * @param {string} name `data-settings-tab` 的值。
 * @param {{focus?: boolean, remember?: boolean}} options `focus` 供方向键导航时移焦。
 */
function activateSettingsTab(name, { focus = false, remember = true } = {}) {
  const selected = SETTINGS_SECTIONS.includes(name) ? name : SETTINGS_SECTIONS[0];
  for (const button of document.querySelectorAll("[data-settings-tab]")) {
    const active = button.dataset.settingsTab === selected;
    button.classList.toggle("active", active);
    button.setAttribute("aria-selected", active ? "true" : "false");
    button.tabIndex = active ? 0 : -1;
    if (active && focus) button.focus();
  }
  for (const panel of document.querySelectorAll("[data-settings-panel]")) {
    panel.hidden = panel.dataset.settingsPanel !== selected;
  }
  if (remember) {
    try {
      localStorage.setItem(SETTINGS_TAB_STORAGE_KEY, selected);
    } catch (e) {
      // 隐私模式或禁用存储不影响分类切换本身。
    }
  }
}

function bindSettingsNav() {
  const buttons = Array.from(document.querySelectorAll("[data-settings-tab]"));
  for (const [index, button] of buttons.entries()) {
    button.onclick = () => activateSettingsTab(button.dataset.settingsTab);
    button.onkeydown = (ev) => {
      let nextIndex = null;
      // 竖排列表，上下键才是这里的「下一个」；左右键留给浏览器做光标移动。
      if (ev.key === "ArrowDown") nextIndex = (index + 1) % buttons.length;
      if (ev.key === "ArrowUp") nextIndex = (index - 1 + buttons.length) % buttons.length;
      if (ev.key === "Home") nextIndex = 0;
      if (ev.key === "End") nextIndex = buttons.length - 1;
      if (nextIndex === null) return;
      ev.preventDefault();
      activateSettingsTab(buttons[nextIndex].dataset.settingsTab, { focus: true });
    };
  }

  let initial = SETTINGS_SECTIONS[0];
  try {
    const remembered = localStorage.getItem(SETTINGS_TAB_STORAGE_KEY);
    if (SETTINGS_SECTIONS.includes(remembered)) initial = remembered;
  } catch (e) {
    // 无法读取存储时用第一个分类。
  }
  activateSettingsTab(initial, { remember: false });
}

/**
 * 标记某个设置分区的配置是否有误。
 *
 * @param {string} section `data-settings-section` 的值，须在 SETTINGS_SECTIONS 内。
 * @param {boolean} hasError 磁盘上的配置是否有误（不含用户这次填错——那种错误
 *   用户正看着表单，不必再往入口按钮上挂红点）。
 */
function setSettingsSectionError(section, hasError) {
  if (!SETTINGS_SECTIONS.includes(section)) return;
  const el = document.querySelector(`[data-settings-section="${section}"]`);
  if (el) el.classList.toggle("has-error", hasError);
  const tab = document.querySelector(`[data-settings-tab="${section}"]`);
  const tabDot = tab ? tab.querySelector(".settings-nav-alert") : null;
  if (tabDot) tabDot.hidden = !hasError;
  if (hasError) settingsSectionErrors.add(section);
  else settingsSectionErrors.delete(section);
  const dot = settingsEl("settingsAlert");
  const text = settingsEl("settingsAlertText");
  const count = settingsSectionErrors.size;
  dot.hidden = count === 0;
  // 红点对读屏用户是不存在的，同样的意思得有一份文字。
  text.textContent = count ? `，${count} 项设置有误` : "";
}

function openSettings() {
  const drawer = settingsEl("settingsDrawer");
  if (drawer.open) return;
  drawer.classList.remove("is-closing");
  drawer.showModal();
  settingsEl("settingsBtn").setAttribute("aria-expanded", "true");
  // 抽屉关着的这段时间里下次执行时间早就走了；用户没动过表单才回填。
  loadSchedule({ fillForm: !schedDirty }).catch(() => {});
  // 这两类没有轮询，每次打开都重新对一遍磁盘；正在编辑的表单不动。
  loadScope({ fillForm: !scopeDirty }).catch(() => {
    setSettingsSectionError("scope", true);
    settingsEl("scopeSectionMeta").textContent = "摘要范围加载失败";
  });
  loadLlm({ fillForm: !llmDirty }).catch(() => {
    setSettingsSectionError("llm", true);
    settingsEl("llmSectionMeta").textContent = "模型后端加载失败";
  });
  loadAbout().catch(() => {});
}

function closeSettings() {
  const drawer = settingsEl("settingsDrawer");
  if (!drawer.open || drawer.classList.contains("is-closing")) return;
  drawer.classList.add("is-closing");
  const finish = () => {
    drawer.removeEventListener("animationend", onEnd);
    drawer.classList.remove("is-closing");
    if (drawer.open) drawer.close();
  };
  const onEnd = (event) => {
    // 抽屉里的时间点行、折叠块都有自己的动画，animationend 会一路冒泡上来。
    if (event.target !== drawer) return;
    finish();
  };
  drawer.addEventListener("animationend", onEnd);
  setTimeout(finish, SETTINGS_CLOSE_FALLBACK_MS);
}

function bindSettingsDrawer() {
  const drawer = settingsEl("settingsDrawer");
  settingsEl("settingsBtn").onclick = () => openSettings();
  settingsEl("settingsCloseBtn").onclick = () => closeSettings();
  drawer.addEventListener("cancel", (event) => {
    // Esc 的默认动作是立刻 close()，离场动画就没了。
    event.preventDefault();
    closeSettings();
  });
  drawer.addEventListener("click", (event) => {
    // backdrop 上的点击，target 就是 dialog 本身；抽屉矩形之外才算点在遮罩上。
    if (event.target !== drawer) return;
    const rect = drawer.getBoundingClientRect();
    const inside =
      event.clientX >= rect.left &&
      event.clientX <= rect.right &&
      event.clientY >= rect.top &&
      event.clientY <= rect.bottom;
    if (!inside) closeSettings();
  });
  drawer.addEventListener("close", () => {
    drawer.classList.remove("is-closing");
    settingsEl("settingsBtn").setAttribute("aria-expanded", "false");
  });
}

let lastReportKey = null;
let displayedReportId = null;
let selectedReportId = null;
let historyReports = [];
let lastGroupsKey = null;
/** 日期组的展开状态（day → 是否展开）。列表每次刷新整块重画，用户折过、
    展过的天全记在这里，重画后保持原样，不被打回默认。 */
const historyDayOpen = new Map();
/** 用户手动展开的章节标题；切换报告时会清空，刷新当前报告时保留 */
const openReportTitles = new Set();

function bindReportToggle() {
  const body = document.getElementById("reportBody");
  body.onclick = (ev) => {
    const summary = ev.target.closest("details.group > summary");
    if (!summary) return;
    const details = summary.parentElement;
    // click 时 open 尚未翻转，下一帧读取最终状态
    queueMicrotask(() => {
      const title = summary.textContent;
      if (details.open) openReportTitles.add(title);
      else openReportTitles.delete(title);
    });
  };
}

function restoreOpenReportSections() {
  const body = document.getElementById("reportBody");
  for (const details of body.querySelectorAll("details.group")) {
    const summary = details.querySelector("summary");
    if (!summary) continue;
    const title = summary.textContent;
    if (openReportTitles.has(title) || details.open) {
      details.open = true;
      openReportTitles.add(title);
    }
  }
}

function positionReport({ revealOnSmallScreen = false } = {}) {
  const body = document.getElementById("reportBody");
  body.scrollTop = 0;
  if (revealOnSmallScreen && window.matchMedia("(max-width: 720px)").matches) {
    requestAnimationFrame(() => {
      document.getElementById("reportPanel").scrollIntoView({
        behavior: "smooth",
        block: "start",
      });
    });
  }
}

function applyReport(data, { force = false, reportId = null } = {}) {
  const updated = data.report_updated_at || "";
  const version = data.report_version || updated;
  const reportKey = `${reportId || "latest"}:${version}`;
  if (!force && reportKey === lastReportKey) return;

  if (displayedReportId !== reportId) openReportTitles.clear();
  const title = document.getElementById("reportTitle");
  const meta = document.getElementById("reportMeta");
  const body = document.getElementById("reportBody");
  title.textContent = reportId ? "历史报告" : "最新报告";
  const metaParts = [updated, reportId].filter(Boolean);
  meta.textContent = metaParts.length ? `· ${metaParts.join(" · ")}` : "";
  if (data.report_html) {
    body.innerHTML = `<div class="report">${data.report_html}</div>`;
    restoreOpenReportSections();
  } else {
    body.replaceChildren(emptyReportPlaceholder());
  }
  displayedReportId = reportId;
  lastReportKey = reportKey;
  positionReport();
}

/**
 * 空报告占位。原来只有一行「点击「开始总结」生成」，按钮却在屏幕另一角的 hero 上；
 * 行动按钮直接放进人正盯着的这块面板，忙碌态经 setDigestPending 与 hero 那颗同步。
 *
 * @returns {HTMLElement} 塞进 #reportBody 的占位节点。
 */
function emptyReportPlaceholder() {
  const wrap = document.createElement("div");
  wrap.className = "report-empty";
  const text = document.createElement("p");
  text.className = "empty";
  text.textContent = "暂无报告。生成第一份群聊摘要：";
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "btn";
  btn.id = "reportEmptyDigestBtn";
  btn.textContent = "开始总结";
  btn.onclick = () => startDigest();
  wrap.append(text, btn);
  return wrap;
}

/**
 * 「开始总结」有两个触发点：hero 常驻一颗，空报告占位里可能还有一颗。
 * 忙碌态必须一起变，否则任务跑着，占位里那颗还能再点出一个 409。
 *
 * @param {boolean} busy 置真进入忙碌态（禁用 + 转圈），置假恢复。
 */
function setDigestPending(busy) {
  setPending(document.getElementById("digestBtn"), busy);
  setPending(document.getElementById("reportEmptyDigestBtn"), busy);
}

/** 垃圾桶图标：与页面其余描边图标同一套 1.7 线宽语言。 */
const TRASH_ICON_SVG =
  '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">' +
  '<path d="M4.5 7h15M9.6 7V5.4a1.3 1.3 0 0 1 1.3-1.3h2.2a1.3 1.3 0 0 1 1.3 1.3V7m-8 0 .7 11.7a1.7 1.7 0 0 0 1.7 1.6h6.4a1.7 1.7 0 0 0 1.7-1.6L17.6 7" />' +
  '<path d="M10.3 10.6v6.2M13.7 10.6v6.2" />' +
  "</svg>";

/**
 * 删除确认。报告是磁盘上的文件，删了就没了，所有删除入口都先经这里停一下手。
 *
 * @param {string} body 说明这次要删什么的一句话。
 * @param {string} confirmLabel 确认按钮文案（「删除这份」/「全部删除」）。
 * @returns {Promise<boolean>} 点了确认为 true；取消、Esc 都算 false。
 */
function confirmDanger(body, confirmLabel) {
  const dialog = document.getElementById("confirmDialog");
  document.getElementById("confirmDialogBody").textContent = body;
  document.getElementById("confirmDialogAccept").textContent = confirmLabel;
  return new Promise((resolve) => {
    dialog.onclose = () => {
      // Esc 关闭不走 submit，returnValue 保持提前清掉的空串，正好当作取消。
      resolve(dialog.returnValue === "confirm");
    };
    dialog.returnValue = "";
    dialog.showModal();
  });
}

/** 删除失败落在全局状态行：出错的条目可能已经随重画消失，没有别处可挂。 */
function showDeleteError(message) {
  const status = document.getElementById("jobStatus");
  status.className = "status err";
  status.textContent = message || "删除失败";
}

/**
 * 逐份删除报告，然后整体刷新。
 * 删的是最新一份时服务端会同步改写 latest.md，所以删完必须强刷报告区，
 * 否则「最新报告」可能还挂着刚删掉的内容。
 *
 * @param {string[]} reportIds 报告文件名列表（`/api/reports` 的 `id`）。
 */
async function deleteReports(reportIds) {
  for (const reportId of reportIds) {
    await api(`/api/reports/${encodeURIComponent(reportId)}`, {
      method: "DELETE",
    });
    if (selectedReportId === reportId) selectedReportId = null;
  }
  await refresh({ forceReport: true });
}

function renderHistory(reports) {
  historyReports = reports || [];
  const list = document.getElementById("historyList");
  const count = document.getElementById("historyCount");
  const latestButton = document.getElementById("latestReportBtn");
  const digestTab = document.getElementById("tab-digest");
  const tabMeta = document.getElementById("digestTabMeta");
  count.textContent = historyReports.length ? `· ${historyReports.length} 份` : "";
  if (!digestTab.classList.contains("is-running") && !digestTab.classList.contains("has-error")) {
    tabMeta.textContent = historyReports.length
      ? `${historyReports.length} 份历史记录`
      : "暂无历史记录";
  }
  latestButton.hidden = !selectedReportId;
  list.textContent = "";

  if (!historyReports.length) {
    list.innerHTML = '<p class="empty">暂无历史总结。</p>';
    return;
  }

  // 两百多份记录平铺成流水，标题全是时间戳，找某一天只能干滚。列表本来就按
  // 时间倒序，日期一变就起一个 <details> 日期组：summary 既是吸顶分隔头（sticky
  // 的包含块就是本组，滚过这一天自然被下一天顶走），又是折叠开关。
  // generated_at 固定是「YYYY-MM-DD HH:MM:SS」（web.py 的 _report_metadata）。
  const dayOf = (report) =>
    (report.generated_at || report.updated_at || "").slice(0, 10);
  const dayCounts = new Map();
  for (const report of historyReports) {
    const day = dayOf(report);
    dayCounts.set(day, (dayCounts.get(day) || 0) + 1);
  }
  // 用户没动过的天按这个默认展开：正在看的那份所在的天；没选中就是最新一天。
  // 其余收起，两百多份才不会一进来全铺开。
  const activeReport = selectedReportId
    ? historyReports.find(report => report.id === selectedReportId)
    : historyReports[0];
  const activeDay = activeReport ? dayOf(activeReport) : "";

  let currentDay = null;
  let dayItems = null;
  // 错峰入场的序号要把日期头也数进去，否则头和它下面第一条同时弹出来。
  let staggerIndex = 0;
  for (const [index, report] of historyReports.entries()) {
    const day = dayOf(report);
    if (day && day !== currentDay) {
      currentDay = day;
      const group = document.createElement("details");
      group.className = "history-day-group";
      group.open = historyDayOpen.has(day)
        ? historyDayOpen.get(day)
        : day === activeDay;
      group.ontoggle = () => historyDayOpen.set(day, group.open);
      const heading = document.createElement("summary");
      heading.className = "history-day";
      heading.style.setProperty("--stagger-i", String(staggerIndex));
      staggerIndex += 1;
      const headingLabel = document.createElement("span");
      headingLabel.className = "history-day-label";
      headingLabel.textContent = `${day} · ${dayCounts.get(day)} 份`;
      const dayRemove = document.createElement("button");
      dayRemove.type = "button";
      dayRemove.className = "history-day-delete icon-btn ghost";
      dayRemove.title = `删除 ${day} 的全部报告`;
      dayRemove.setAttribute(
        "aria-label",
        `删除 ${day} 的全部 ${dayCounts.get(day)} 份报告`,
      );
      dayRemove.innerHTML = TRASH_ICON_SVG;
      dayRemove.onclick = async (ev) => {
        // summary 上的点击默认翻折叠；这颗按钮只管删除，不能顺手把组也翻了。
        ev.preventDefault();
        ev.stopPropagation();
        const dayIds = historyReports
          .filter(entry => dayOf(entry) === day)
          .map(entry => entry.id);
        const confirmed = await confirmDanger(
          `删除 ${day} 的全部 ${dayIds.length} 份报告？文件会从磁盘移除，不可恢复。`,
          "全部删除",
        );
        if (!confirmed) return;
        try {
          await withPending(dayRemove, () => deleteReports(dayIds));
        } catch (e) {
          showDeleteError(e.message);
        }
      };
      heading.append(headingLabel, dayRemove);
      dayItems = document.createElement("div");
      dayItems.className = "history-day-items";
      group.append(heading, dayItems);
      list.append(group);
    }

    // 条目是 div：主体是选择按钮，右缘还有一颗独立的删除按钮，按钮不能套按钮。
    const item = document.createElement("div");
    item.className = "history-item";
    // 逐项错峰入场的序号；CSP 禁 inline style，走 CSSOM 写自定义属性。
    item.style.setProperty("--stagger-i", String(staggerIndex));
    staggerIndex += 1;
    const active = selectedReportId
      ? selectedReportId === report.id
      : index === 0;
    if (active) item.classList.add("active");

    const generatedAt = report.generated_at || report.updated_at || "";
    const select = document.createElement("button");
    select.type = "button";
    select.className = "history-item-select";
    select.setAttribute("aria-pressed", active ? "true" : "false");
    // 文件名从第二行退到悬停提示：要去磁盘上找那个 md 的人仍然查得到。
    select.title = [generatedAt, report.id].filter(Boolean).join(" · ");
    const main = document.createElement("span");
    main.className = "history-item-main";
    const title = document.createElement("span");
    title.className = "history-item-title";
    // 日期进了分隔头，条目标题只留时分秒，一列扫下来不再是重复的年月日。
    title.textContent = generatedAt.slice(11) || report.id;
    const meta = document.createElement("span");
    meta.className = "history-item-meta";
    meta.textContent = fmtSize(report.size_bytes) || report.id;
    main.append(title, meta);
    select.append(main);

    if (index === 0) {
      const badge = document.createElement("span");
      badge.className = "history-badge";
      badge.textContent = "最新";
      select.append(badge);
    }
    select.onclick = () => showHistoryReport(report.id);

    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "history-item-delete icon-btn ghost";
    remove.title = "删除这份报告";
    remove.setAttribute("aria-label", `删除 ${generatedAt || report.id} 的报告`);
    remove.innerHTML = TRASH_ICON_SVG;
    remove.onclick = async () => {
      const confirmed = await confirmDanger(
        `删除 ${generatedAt || report.id} 这份报告？文件会从磁盘移除，不可恢复。`,
        "删除这份",
      );
      if (!confirmed) return;
      try {
        await withPending(remove, () => deleteReports([report.id]));
      } catch (e) {
        showDeleteError(e.message);
      }
    };

    item.append(select, remove);
    // 时间戳缺失到连日期都切不出来时没有组可进，直接挂在列表上兜底。
    (dayItems || list).append(item);
  }
}

function showHistoryError(message) {
  const list = document.getElementById("historyList");
  document.getElementById("digestTabMeta").textContent = "历史记录加载失败";
  list.innerHTML = `<p class="status err">${escapeHtml(message)}</p>`;
}

async function loadHistory() {
  const data = await api("/api/reports");
  const reports = data.reports || [];
  if (selectedReportId && !reports.some(report => report.id === selectedReportId)) {
    selectedReportId = null;
  }
  renderHistory(reports);
  return data;
}

async function showHistoryReport(reportId) {
  selectedReportId = reportId;
  renderHistory(historyReports);
  const body = document.getElementById("reportBody");
  body.innerHTML = '<p class="empty">正在加载历史报告…</p>';
  positionReport({ revealOnSmallScreen: true });
  try {
    const data = await api(`/api/reports/${encodeURIComponent(reportId)}`);
    applyReport(data, { force: true, reportId });
  } catch (e) {
    document.getElementById("reportTitle").textContent = "历史报告";
    document.getElementById("reportMeta").textContent = `· ${reportId}`;
    body.innerHTML = `<p class="status err">${escapeHtml(e.message)}</p>`;
  }
}

async function showLatestReport() {
  selectedReportId = null;
  renderHistory(historyReports);
  const body = document.getElementById("reportBody");
  body.innerHTML = '<p class="empty">正在加载最新报告…</p>';
  positionReport({ revealOnSmallScreen: true });
  try {
    const data = await api("/api/status");
    applyReport(data, { force: true });
    updateJob(data.job);
  } catch (e) {
    document.getElementById("reportTitle").textContent = "最新报告";
    document.getElementById("reportMeta").textContent = "";
    body.innerHTML = `<p class="status err">${escapeHtml(e.message)}</p>`;
  }
}

/** 统计数字：值真的变了才弹跳一下，轮询回填同值不打扰。 */
function setStatValue(id, value) {
  const el = document.getElementById(id);
  const text = String(value);
  if (el.textContent === text) return;
  el.textContent = text;
  el.classList.remove("pop");
  // 强制一次 reflow，同名动画才能从头重放。
  void el.offsetWidth;
  el.classList.add("pop");
}

/**
 * hero 上那枚账号徽章。库里的消息、生成的摘要都不带账号信息，换过号的人只能靠这里
 * 认出眼前这一屏是谁的。
 *
 * @param {string|undefined} uin `/api/status` 的 `qq_uin`，即 config.yaml 里配的账号。
 */
function updateAccount(uin) {
  const badge = document.getElementById("accountBadge");
  const value = document.getElementById("accountUin");
  if (!badge || !value) return;
  const account = typeof uin === "string" ? uin.trim() : "";
  badge.classList.toggle("is-unset", !account);
  // 值来自 config.yaml，是用户手写的任意文本，所以只写 textContent 不拼 HTML。
  value.textContent = account || "未设置账号";
  badge.title = account
    ? `当前账号 ${account}（config.yaml 的 qq_uin）`
    : "config.yaml 里还没设置 qq_uin，本地扫库源无法使用";
}

/** 「开始总结」旁那行小字：当前摘要后端与模型，来自 /api/status。 */
function updateBackend(data) {
  const el = document.getElementById("digestBackend");
  if (!el) return;
  const backend = typeof data.llm_backend === "string" ? data.llm_backend : "";
  const model = typeof data.llm_model === "string" ? data.llm_model : "";
  el.textContent = backend
    ? model
      ? `后端：${backend}（${model}）`
      : `后端：${backend}`
    : "后端：-";
}

async function refresh({ forceReport = false } = {}) {
  const data = await api("/api/status");
  updateAccount(data.qq_uin);
  updateBackend(data);
  setStatValue("statMessages", data.messages);
  setStatValue("statGroups", data.groups);
  setStatValue("statLookback", data.lookback_hours + "h");
  const groupsKey = JSON.stringify(data.active_groups || []);
  if (groupsKey !== lastGroupsKey) {
    renderGroups(data.active_groups);
    lastGroupsKey = groupsKey;
  }
  // 查看旧报告时，刷新状态或自动总结完成都不抢走用户正在看的内容。
  if (!selectedReportId) applyReport(data, { force: forceReport });
  updateJob(data.job);
  try {
    await loadHistory();
  } catch (e) {
    showHistoryError(e.message);
  }
  // hero 那颗按钮叫「全部刷新」，就得名副其实：账号榜只要拉过一次，
  // 也跟着一起刷（loadSenders 失败会自己画进表格，不用这里兜）。
  if (sendersRequested) await loadSenders();
}

function updateJob(job) {
  const el = document.getElementById("jobStatus");
  const btn = document.getElementById("digestBtn");
  const tab = document.getElementById("tab-digest");
  const tabMeta = document.getElementById("digestTabMeta");
  if (!job) return;
  tab.classList.toggle("is-running", job.state === "running");
  tab.classList.toggle("has-error", job.state === "error");
  if (job.state === "running") {
    tabMeta.textContent = "正在生成摘要…";
    el.className = "status run";
    el.textContent = job.message || "正在总结…";
    setDigestPending(true);
    btn.textContent = "总结中…";
  } else if (job.state === "error") {
    tabMeta.textContent = "最近一次总结失败";
    el.className = "status err";
    el.textContent = job.message || "总结失败";
    setDigestPending(false);
    btn.textContent = "开始总结";
  } else if (job.state === "done") {
    el.className = "status ok";
    el.textContent = job.message || "总结完成";
    setDigestPending(false);
    btn.textContent = "开始总结";
  } else {
    el.className = "status";
    el.textContent = job.message || "就绪";
    setDigestPending(false);
    btn.textContent = "开始总结";
  }
}

async function startDigest() {
  activateWorkspaceTab("digest");
  setDigestPending(true);
  // 摘要要跑几十秒，第一次轮询回来之前状态区还是空的，先说一句。
  const status = document.getElementById("jobStatus");
  status.className = "status run";
  status.textContent = "正在提交总结任务…";
  try {
    await api("/api/digest", { method: "POST" });
    pollJob();
  } catch (e) {
    status.className = "status err";
    status.textContent = e.message;
    setDigestPending(false);
  }
}

let pollTimer = null;
function pollJob() {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(async () => {
    try {
      const data = await api("/api/status");
      updateJob(data.job);
      if (data.job && data.job.state !== "running") {
        clearInterval(pollTimer);
        pollTimer = null;
        await refresh();
      }
    } catch (e) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }, 1200);
}

/* ---------------- 定时设置卡片（design.md「9. Web UI」的交互设计） ---------------- */

/** 用户动过表单就置真：轮询回填不得覆盖他正在编辑的内容（D9） */
let schedDirty = false;
let schedPollTimer = null;
const SCHED_POLL_MS = 30000;

function schedEl(id) {
  return document.getElementById(id);
}

/** 当前选中的定时方式；一个都没选中时按 interval 处理 */
function schedSelectedMode() {
  const checked = document.querySelector('#scheduleCard input[name="schedMode"]:checked');
  return checked ? checked.value : "interval";
}

/** 只切 hidden，不清空另一半的值（与校验器「忽略但不清除」一致） */
function applySchedModeVisibility() {
  const mode = schedSelectedMode();
  schedEl("fieldInterval").hidden = mode !== "interval";
  schedEl("fieldTimes").hidden = mode !== "daily";
}

/** onebot / local → 下拉框里那两个中文选项，文案只在 HTML 里存一份 */
function sourceLabel(source) {
  const select = schedEl("schedSource");
  if (!select || !source) return "-";
  for (const opt of select.options) {
    if (opt.value === source) return opt.textContent.trim();
  }
  return String(source);
}

/** 「开始总结」旁那行小字（需求 9.6、9.7）；元素还没插入时静默跳过 */
function updateDigestSource(source) {
  const el = schedEl("digestSource");
  if (!el) return;
  el.innerHTML = "数据源：" + escapeHtml(sourceLabel(source));
}

function addTimeRow(value) {
  const row = document.createElement("div");
  row.className = "time-row";
  const input = document.createElement("input");
  input.type = "time";
  input.value = value || "";
  input.setAttribute("aria-label", "时间点");
  const del = document.createElement("button");
  del.type = "button";
  del.className = "btn secondary";
  del.textContent = "删除";
  del.setAttribute("aria-label", "删除该时间点");
  del.onclick = () => {
    schedDirty = true;
    // 离场动画播完再摘 DOM；读取时间点时 .leaving 行已被排除，保存不受影响。
    if (row.classList.contains("leaving")) return;
    row.classList.add("leaving");
    const detach = () => row.remove();
    row.addEventListener("animationend", detach, { once: true });
    // 动画被环境禁用时兜底移除；对已摘除节点再调 remove() 是无害的。
    setTimeout(detach, 400);
  };
  row.append(input, del);
  schedEl("schedTimes").append(row);
  return input;
}

/** 提交时过滤空值；不在前端限制最少一行，空列表交后端给「daily 模式至少需要一个时间点」 */
function readTimeRows() {
  return Array.from(
    document.querySelectorAll('#schedTimes .time-row:not(.leaving) input[type="time"]'),
  )
    .map(el => el.value.trim())
    .filter(Boolean);
}

function renderTimeRows(times) {
  schedEl("schedTimes").textContent = "";
  for (const t of times || []) addTimeRow(t);
}

function clearScheduleErrors() {
  for (const el of document.querySelectorAll("#scheduleCard .field-err")) {
    el.textContent = "";
  }
  const msg = schedEl("schedMsg");
  msg.className = "status";
  msg.textContent = "";
}

/**
 * 400 的逐字段错误就地展示（需求 5.6）：errors 的键就是字段名。
 * 没有对应输入框的键（段落级 schedule 等）并进 #schedMsg 概要，不静默丢弃。
 */
function showScheduleErrors(summary, errors, extraNote) {
  const extras = [];
  for (const [key, text] of Object.entries(errors || {})) {
    const el = schedEl("err-" + key);
    if (el) el.innerHTML = escapeHtml(text);
    else extras.push(key + "：" + text);
  }
  const parts = [summary, ...extras];
  if (extraNote) parts.push(extraNote);
  const msg = schedEl("schedMsg");
  msg.className = "status err";
  msg.innerHTML = escapeHtml(parts.filter(Boolean).join("；"));
}

/** 只读字段与磁盘配置告警：轮询也只碰这些（D9） */
function updateScheduleReadonly(data) {
  schedEl("schedNext").innerHTML = "下次执行：" + escapeHtml(data.next_run_text || "-");
  schedEl("schedLast").innerHTML = "上次执行：" + escapeHtml(data.last_run_text || "-");
  const warn = schedEl("schedWarn");
  const sectionMeta = schedEl("scheduleSectionMeta");
  const errors = data.config_errors || {};
  const items = Object.entries(errors).map(([key, text]) => key + "：" + text);
  setSettingsSectionError("schedule", items.length > 0);
  if (items.length) {
    sectionMeta.textContent = "配置有误，定时已暂停";
    warn.hidden = false;
    warn.innerHTML = escapeHtml(
      "config.yaml 的 schedule 段落有误，定时总结当前是停的：" + items.join("；")
    );
  } else {
    // 只说启没启用：下次执行的时间就在这一节里，标题上再写一遍是同一句话说两次。
    sectionMeta.textContent = data.config && data.config.enabled ? "已启用" : "已停用";
    warn.hidden = true;
    warn.textContent = "";
  }
}

function fillScheduleForm(config) {
  if (!config) return;
  const mode = config.mode === "daily" ? "daily" : "interval";
  schedEl("schedEnabled").checked = !!config.enabled;
  for (const radio of document.querySelectorAll('#scheduleCard input[name="schedMode"]')) {
    radio.checked = radio.value === mode;
  }
  schedEl("schedInterval").value = config.interval_minutes;
  renderTimeRows(config.times);
  schedEl("schedSource").value = config.source;
  schedEl("schedMisfire").value = config.misfire_grace_seconds;
  schedEl("schedCatchUp").checked = !!config.catch_up;
  applySchedModeVisibility();
}

async function loadSchedule({ fillForm = true } = {}) {
  const data = await api("/api/schedule");
  updateScheduleReadonly(data);
  updateDigestSource(data.config && data.config.source);
  if (fillForm) fillScheduleForm(data.config);
  return data;
}

/** 空的数字输入不提交：后端支持部分字段，缺的键用已持久化的取值补齐 */
function schedNumber(id) {
  const raw = schedEl(id).value.trim();
  return raw === "" ? null : Number(raw);
}

/**
 * 保存：PUT /api/schedule。
 * 失败时只写错误、不重新 GET、不重置任何输入框（需求 5.6）；
 * 只有成功才用响应体回填表单（此刻值与磁盘一致）。
 * 这里不走 api()：它把 400 响应体的 errors 丢掉了，而我们要逐字段展示。
 */
async function saveSchedule() {
  const btn = schedEl("schedSaveBtn");
  const msg = schedEl("schedMsg");
  const body = {
    enabled: schedEl("schedEnabled").checked,
    mode: schedSelectedMode(),
    times: readTimeRows(),
    source: schedEl("schedSource").value,
    catch_up: schedEl("schedCatchUp").checked,
  };
  const interval = schedNumber("schedInterval");
  if (interval !== null) body.interval_minutes = interval;
  const misfire = schedNumber("schedMisfire");
  if (misfire !== null) body.misfire_grace_seconds = misfire;

  clearScheduleErrors();
  setPending(btn, true);
  msg.className = "status run";
  msg.textContent = "正在保存…";
  try {
    const res = await secureFetch("/api/schedule", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    let data = {};
    try {
      data = await res.json();
    } catch (e) {
      data = {};
    }
    if (!res.ok) {
      // config_saved：文件已改、运行期计划未变，重启即生效
      showScheduleErrors(
        data.error || res.statusText,
        data.errors,
        data.config_saved ? "配置已写入 config.yaml，重启后生效" : ""
      );
      return;
    }
    schedDirty = false;
    fillScheduleForm(data.config);
    updateScheduleReadonly(data);
    updateDigestSource(data.config && data.config.source);
    msg.className = "status ok";
    msg.textContent = "已保存";
  } catch (e) {
    showScheduleErrors(e.message, null, "");
  } finally {
    setPending(btn, false);
  }
}

function bindScheduleCard() {
  const card = document.getElementById("scheduleCard");
  const markDirty = () => {
    schedDirty = true;
  };
  card.addEventListener("input", markDirty);
  card.addEventListener("change", markDirty);
  for (const radio of card.querySelectorAll('input[name="schedMode"]')) {
    radio.addEventListener("change", applySchedModeVisibility);
  }
  schedEl("addTimeBtn").onclick = () => {
    addTimeRow("").focus();
    schedDirty = true;
  };
  schedEl("schedSaveBtn").onclick = () => saveSchedule();
}

// --------------------------------------------------------------------------- //
// 总结提示词
// --------------------------------------------------------------------------- //

/** 内置默认提示词全文，由 GET /api/prompt 带回；「恢复默认」要拿它回填编辑框 */
let promptDefault = "";
/** 已落盘的那一份。编辑框随时在变，判断「有没有没存的改动」要跟它比 */
let promptSaved = "";
let promptMaxChars = 0;

function promptEl(id) {
  return document.getElementById(id);
}

/**
 * 编辑框里是不是就是内置默认那份。
 * 保存空串即恢复默认，所以「与默认逐字相同」和「清空」是同一种状态，
 * 页面上要说成同一句话，否则用户会以为自己刚才多存了一份副本。
 */
function promptIsDefault(text) {
  const value = text.trim();
  return value === "" || value === promptDefault.trim();
}

/**
 * 编辑框状态与字数。
 * 只说编辑框里现在是什么，不动页签上的说明——那句讲的是已经存下来的配置，
 * 敲几个字还没保存就跟着变，从别的页签看过来就是假的。
 */
function updatePromptMeta() {
  const text = promptEl("promptText").value;
  const isDefault = promptIsDefault(text);
  const saved = promptSaved.trim() || promptDefault.trim();
  promptEl("promptState").textContent =
    text.trim() !== saved
      ? "有未保存的改动"
      : isDefault
        ? "当前：内置默认提示词"
        : "当前：自定义提示词";
  promptEl("promptCount").textContent = promptMaxChars
    ? `${text.trim().length} / ${promptMaxChars} 字`
    : `${text.trim().length} 字`;
}

function clearPromptErrors() {
  const box = promptEl("promptErrors");
  box.hidden = true;
  box.textContent = "";
  const msg = promptEl("promptMsg");
  msg.className = "status";
  msg.textContent = "";
}

/** 400 的 errors 是一串独立原因，逐条列出来才知道要改哪儿 */
function showPromptErrors(summary, errors) {
  const box = promptEl("promptErrors");
  const items = Array.isArray(errors) ? errors : [];
  box.hidden = false;
  box.innerHTML = items.length
    ? escapeHtml(summary) +
      "<ul>" +
      items.map(text => `<li>${escapeHtml(text)}</li>`).join("") +
      "</ul>"
    : escapeHtml(summary);
  const msg = promptEl("promptMsg");
  msg.className = "status";
  msg.textContent = "";
}

function fillPrompt(data) {
  promptDefault = data.default_prompt || "";
  promptSaved = data.prompt || "";
  promptMaxChars = data.max_chars || 0;
  // 空的 prompt 回填默认全文而不是留一个空框：用户要在现有措辞上改，
  // 而不是对着空白从头写。保存时若原样未动，提交的仍是「用默认」。
  promptEl("promptText").value = data.prompt || promptDefault;
  promptEl("promptSectionMeta").textContent = data.is_default ? "内置默认" : "已自定义";
  updatePromptMeta();
  const broken = Boolean(data.errors && data.errors.length);
  setSettingsSectionError("prompt", broken);
  if (broken) {
    showPromptErrors("config.yaml 里的提示词有误，当前这轮会直接失败：", data.errors);
  }
}

async function loadPrompt() {
  fillPrompt(await api("/api/prompt"));
}

/**
 * 保存：PUT /api/prompt。
 * 与保存定时设置同理，这里不走 api()——它会把 400 响应体里的 errors 丢掉。
 */
async function savePrompt(text) {
  const btn = promptEl("promptSaveBtn");
  const msg = promptEl("promptMsg");
  clearPromptErrors();
  msg.className = "status run";
  msg.textContent = "正在保存…";
  try {
    const res = await secureFetch("/api/prompt", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ prompt: text }),
    });
    let data = {};
    try {
      data = await res.json();
    } catch (e) {
      data = {};
    }
    if (!res.ok) {
      showPromptErrors(data.error || res.statusText, data.errors);
      return;
    }
    fillPrompt(data);
    msg.className = "status ok";
    msg.textContent = data.is_default
      ? "已恢复内置默认提示词"
      : "已保存，下一轮总结即按新提示词执行";
  } catch (e) {
    showPromptErrors(e.message, null);
  } finally {
    setPending(btn, false);
  }
}

function bindPromptCard() {
  const text = promptEl("promptText");
  text.addEventListener("input", updatePromptMeta);
  const saveBtn = promptEl("promptSaveBtn");
  saveBtn.onclick = () =>
    withPending(saveBtn, () =>
      // 与默认逐字相同时提交空串，别把默认存成一份自己的副本。
      savePrompt(promptIsDefault(text.value) ? "" : text.value),
    );
  const resetBtn = promptEl("promptResetBtn");
  resetBtn.onclick = () => withPending(resetBtn, () => savePrompt(""));
}

// --------------------------------------------------------------------------- //
// 逐字段错误
// --------------------------------------------------------------------------- //

/**
 * 把 400 响应里的 errors 摊到各自的输入框下面。
 *
 * @param {HTMLElement} root 只在这一节里找 `#err-<字段名>`，找不到的键并进概要——
 *   静默丢弃会让用户对着一个「保存失败」却看不到任何原因。
 */
function showFieldErrors(root, messageEl, summary, errors) {
  const extras = [];
  for (const [key, text] of Object.entries(errors || {})) {
    const el = document.getElementById("err-" + key);
    if (el && root.contains(el)) {
      el.textContent = text;
      // 模型后端一次只显示当前后端那一组字段，另一组仍会被校验。错误落进收起来的
      // 那一组等于没写，页面上只剩一句「模型后端设置有误」，无从下手。
      if (el.closest("[hidden]")) extras.push(text);
    } else {
      // 页面上压根没有这个字段：带上键名，至少还能照着它去翻配置。
      extras.push(`${key}：${text}`);
    }
  }
  messageEl.className = "status err";
  messageEl.textContent = [summary, ...extras].filter(Boolean).join("；");
}

function clearFieldErrors(root, messageEl) {
  for (const el of root.querySelectorAll(".field-err")) el.textContent = "";
  messageEl.className = "status";
  messageEl.textContent = "";
}

/**
 * 保存类请求的公共部分：不走 api()，因为它把 400 响应体里的 errors 丢掉了，
 * 而那正是要逐字段展示的东西。
 */
async function putJson(path, body) {
  return sendJson("PUT", path, body);
}

/** 与 putJson 同构；检测类接口是 POST（要带请求体，且经 CSRF 校验）。 */
async function postJson(path, body) {
  return sendJson("POST", path, body);
}

async function sendJson(method, path, body) {
  const res = await secureFetch(path, {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  let data = {};
  try {
    data = await res.json();
  } catch (e) {
    data = {};
  }
  return { ok: res.ok, status: res.status, statusText: res.statusText, data };
}

// --------------------------------------------------------------------------- //
// 摘要范围
// --------------------------------------------------------------------------- //

/** 用户动过表单就置真：打开抽屉时的重新对账不得覆盖他正在编辑的内容 */
let scopeDirty = false;

function fillScope(data) {
  document.getElementById("scopeLookback").value = data.lookback_hours;
  document.getElementById("scopeMaxMessages").value = data.max_messages_per_group;
  document.getElementById("scopeMinMessages").value = data.min_messages_to_summarize;
  applyScopeBounds(data.limits);
}

/** 上下界由后端给，输入框的 min/max 跟着走，别让页面和校验器各说一套。 */
function applyScopeBounds(limits) {
  if (!limits) return;
  const fields = {
    lookback_hours: "scopeLookback",
    max_messages_per_group: "scopeMaxMessages",
    min_messages_to_summarize: "scopeMinMessages",
  };
  for (const [key, id] of Object.entries(fields)) {
    const bound = limits[key];
    const el = document.getElementById(id);
    if (!bound || !el) continue;
    el.min = String(bound.min);
    el.max = String(bound.max);
  }
}

function updateScopeMeta(data) {
  document.getElementById("scopeSectionMeta").textContent =
    `回看 ${data.lookback_hours} 小时 · 每群 ${data.max_messages_per_group} 条`;
}

async function loadScope({ fillForm = true } = {}) {
  const data = await api("/api/summary-scope");
  updateScopeMeta(data);
  setSettingsSectionError("scope", false);
  if (fillForm) fillScope(data);
  return data;
}

/** 空输入不提交，交给后端用已持久化的值补齐（与定时设置同一套约定） */
function fieldNumber(id) {
  const raw = document.getElementById(id).value.trim();
  return raw === "" ? null : Number(raw);
}

async function saveScope() {
  const card = document.getElementById("scopeCard");
  const msg = document.getElementById("scopeMsg");
  const body = {};
  const fields = {
    lookback_hours: "scopeLookback",
    max_messages_per_group: "scopeMaxMessages",
    min_messages_to_summarize: "scopeMinMessages",
  };
  for (const [key, id] of Object.entries(fields)) {
    const value = fieldNumber(id);
    if (value !== null) body[key] = value;
  }

  clearFieldErrors(card, msg);
  msg.className = "status run";
  msg.textContent = "正在保存…";
  let result;
  try {
    result = await putJson("/api/summary-scope", body);
  } catch (e) {
    // sidecar 重启中或连接被拒时 fetch 直接 reject。不接住的话状态行会永远停在
    // 「正在保存…」，用户根本不知道这次到底存没存进去。
    showFieldErrors(card, msg, e.message, null);
    return;
  }
  const { ok, statusText, data } = result;
  if (!ok) {
    showFieldErrors(card, msg, data.error || statusText, data.errors);
    return;
  }
  scopeDirty = false;
  fillScope(data);
  updateScopeMeta(data);
  msg.className = "status ok";
  msg.textContent = "已保存，下一轮总结按新范围来";
  // 页面顶上那三个统计卡按同一个窗口算，这里一改它们就过期了。
  refresh().catch(() => {});
}

function bindScopeCard() {
  const card = document.getElementById("scopeCard");
  const markDirty = () => {
    scopeDirty = true;
  };
  card.addEventListener("input", markDirty);
  card.addEventListener("change", markDirty);
  const saveBtn = document.getElementById("scopeSaveBtn");
  saveBtn.onclick = () => withPending(saveBtn, () => saveScope());
}

// --------------------------------------------------------------------------- //
// 模型后端
// --------------------------------------------------------------------------- //

let llmDirty = false;

/** 只显示当前后端那一组字段；另一组的值仍留在表单里，来回切不用重填。 */
function applyProviderVisibility() {
  const provider = document.getElementById("llmProvider").value;
  document.getElementById("llmOllamaFields").hidden = provider !== "ollama";
  document.getElementById("llmCloudFields").hidden = provider !== "openai";
}

/**
 * 密钥那一栏永远是空的——后端从不回传明文。所以要用文字说清现在到底有没有 Key、
 * 存在哪儿，否则用户没法判断这个空框是「还没配」还是「配了但看不见」。
 */
function updateKeyState(openai) {
  const hint = document.getElementById("llmKeyState");
  const clear = document.getElementById("llmKeyClear");
  const input = document.getElementById("llmCloudKey");
  if (openai.api_key_set) {
    hint.textContent = "已保存一个 Key。留空即保持不变，要换就直接填新的。";
    input.placeholder = "留空则不修改";
    clear.disabled = false;
  } else if (openai.api_key_from_env) {
    hint.textContent = `配置文件里没有 Key，当前用的是环境变量 ${openai.api_key_env}。`;
    input.placeholder = "填了就写进 config.yaml";
    clear.disabled = true;
  } else {
    hint.textContent = "还没有 Key。选云端后端前必须先填一个。";
    input.placeholder = "例如 sk-…";
    clear.disabled = true;
  }
  clear.checked = false;
}

function fillLlm(data) {
  document.getElementById("llmProvider").value = data.provider;
  document.getElementById("llmOllamaUrl").value = data.ollama.base_url;
  document.getElementById("llmOllamaModel").value = data.ollama.model;
  document.getElementById("llmOllamaTimeout").value = data.ollama.timeout_seconds;
  document.getElementById("llmCloudUrl").value = data.openai.base_url;
  document.getElementById("llmCloudModel").value = data.openai.model;
  document.getElementById("llmCloudTimeout").value = data.openai.timeout_seconds;
  document.getElementById("llmCloudKey").value = "";
  updateKeyState(data.openai);
  applyProviderVisibility();
}

function updateLlmMeta(data) {
  document.getElementById("llmSectionMeta").textContent =
    `${data.backend_label} · ${data.active_model}`;
}

/** 探测回来的模型名做成候选项：模型没拉过时，用户下一步就是从这里挑一个已有的。 */
function fillModelOptions(models) {
  const list = document.getElementById("llmModelOptions");
  list.textContent = "";
  for (const name of models || []) {
    const option = document.createElement("option");
    option.value = name;
    list.append(option);
  }
}

function renderLlmProbe(health) {
  const msg = document.getElementById("llmProbeMsg");
  msg.className = health.ok ? "status ok" : "status err";
  msg.textContent = health.summary || health.detail || "";
  fillModelOptions(health.models);
}

/**
 * 检测表单里那份本地后端配置。
 *
 * 送的是**表单当前值**而不是已保存的值：改完地址第一件想知道的就是新地址通不通，
 * 逼用户先保存再检测等于把顺序颠倒过来。检测本身不写盘，也不改运行中的配置。
 */
async function probeLlm() {
  const card = document.getElementById("llmCard");
  const msg = document.getElementById("llmProbeMsg");
  msg.className = "status run";
  msg.textContent = "正在检测…";
  const body = {
    provider: document.getElementById("llmProvider").value,
    ollama: {
      base_url: document.getElementById("llmOllamaUrl").value.trim(),
      model: document.getElementById("llmOllamaModel").value.trim(),
    },
  };
  let result;
  try {
    result = await postJson("/api/llm/health", body);
  } catch (e) {
    msg.className = "status err";
    msg.textContent = e.message;
    return;
  }
  const { ok, statusText, data } = result;
  if (!ok) {
    showFieldErrors(card, msg, data.error || statusText, data.errors);
    return;
  }
  renderLlmProbe(data);
}

/**
 * 选了本地后端就自动检测一次。
 *
 * 这一下是整个功能的重点：Ollama 没启动时，用户此前唯一的线索是「总结出来是空的」。
 * 打开设置就能看见一行「连不上本地 Ollama……请先启动」，问题当场就定位了。
 * 云端后端不自动检测——那一路没有本地服务可探，只看有没有 Key，保存时已经拦过。
 */
function autoProbeLlm(provider) {
  if (provider !== "ollama") {
    const msg = document.getElementById("llmProbeMsg");
    msg.className = "status";
    msg.textContent = "";
    return;
  }
  probeLlm().catch(() => {});
}

async function loadLlm({ fillForm = true } = {}) {
  const data = await api("/api/llm");
  updateLlmMeta(data);
  setSettingsSectionError("llm", false);
  if (fillForm) fillLlm(data);
  autoProbeLlm(data.provider);
  return data;
}

async function saveLlm() {
  const card = document.getElementById("llmCard");
  const msg = document.getElementById("llmMsg");
  const keyInput = document.getElementById("llmCloudKey");
  const body = {
    provider: document.getElementById("llmProvider").value,
    ollama: {
      base_url: document.getElementById("llmOllamaUrl").value.trim(),
      model: document.getElementById("llmOllamaModel").value.trim(),
    },
    openai: {
      base_url: document.getElementById("llmCloudUrl").value.trim(),
      model: document.getElementById("llmCloudModel").value.trim(),
    },
  };
  // 超时留空与摘要范围同义：不提交，沿用已存的值。Number("") 是 0，直接送出去
  // 只会换回一句「需在 5 到 1800 秒之间」。
  const ollamaTimeout = fieldNumber("llmOllamaTimeout");
  if (ollamaTimeout !== null) body.ollama.timeout_seconds = ollamaTimeout;
  const cloudTimeout = fieldNumber("llmCloudTimeout");
  if (cloudTimeout !== null) body.openai.timeout_seconds = cloudTimeout;
  const key = keyInput.value.trim();
  // 留空 = 不动已存的那份。清除是另一个动作，必须显式勾。
  if (key) body.openai.api_key = key;
  if (document.getElementById("llmKeyClear").checked) {
    body.openai.api_key_clear = true;
  }

  clearFieldErrors(card, msg);
  msg.className = "status run";
  msg.textContent = "正在保存…";
  let result;
  try {
    result = await putJson("/api/llm", body);
  } catch (e) {
    showFieldErrors(card, msg, e.message, null);
    return;
  }
  const { ok, statusText, data } = result;
  if (!ok) {
    showFieldErrors(card, msg, data.error || statusText, data.errors);
    return;
  }
  llmDirty = false;
  // 明文密钥没有理由在 DOM 里多留一秒；后端已经收下了。
  keyInput.value = "";
  fillLlm(data);
  updateLlmMeta(data);
  msg.className = "status ok";
  msg.textContent = "已保存，下一轮总结走新后端";
  // 存完立刻复检：刚存下的这套配置到底能不能用，此刻说比等下一轮总结失败了再说有用。
  autoProbeLlm(data.provider);
  refresh().catch(() => {});
}

function bindLlmCard() {
  const card = document.getElementById("llmCard");
  const markDirty = () => {
    llmDirty = true;
  };
  card.addEventListener("input", markDirty);
  card.addEventListener("change", markDirty);
  document.getElementById("llmProvider").addEventListener("change", () => {
    applyProviderVisibility();
    autoProbeLlm(document.getElementById("llmProvider").value);
  });
  const saveBtn = document.getElementById("llmSaveBtn");
  saveBtn.onclick = () => withPending(saveBtn, () => saveLlm());
  const probeBtn = document.getElementById("llmProbeBtn");
  probeBtn.onclick = () => withPending(probeBtn, () => probeLlm());
}

// --------------------------------------------------------------------------- //
// 关于
// --------------------------------------------------------------------------- //

function fillAbout(data) {
  const text = {
    aboutVersion: data.version ? `v${data.version}` : "-",
    aboutAccount: data.qq_uin || "未设置账号",
    aboutBackend: `${data.backend_label} · ${data.active_model}`,
    aboutWeb: data.web.url,
    aboutConfigPath: data.config_path,
    aboutReportsDir: data.paths.reports_dir,
    aboutDecryptedDir: data.paths.decrypted_dir,
    aboutOnebotDb: data.paths.onebot_db,
  };
  for (const [id, value] of Object.entries(text)) {
    document.getElementById(id).textContent = value || "-";
  }
  document.getElementById("aboutSectionMeta").textContent = data.version
    ? `v${data.version}`
    : "";
}

async function loadAbout() {
  const msg = document.getElementById("aboutMsg");
  try {
    fillAbout(await api("/api/about"));
    setSettingsSectionError("about", false);
    msg.className = "status";
    msg.textContent = "";
  } catch (e) {
    setSettingsSectionError("about", true);
    document.getElementById("aboutSectionMeta").textContent = "加载失败";
    msg.className = "status err";
    msg.textContent = e.message;
    throw e;
  }
}

/** 30 秒轻量轮询（/api/schedule 不碰消息库）；用户在编辑时连回填一并跳过 */
function startSchedulePolling() {
  if (schedPollTimer) clearInterval(schedPollTimer);
  schedPollTimer = setInterval(() => {
    loadSchedule({ fillForm: !schedDirty }).catch(() => {});
  }, SCHED_POLL_MS);
}

bindAccountsPanel();
bindOrderLookup();
bindWorkspaceTabs();
bindReportToggle();
const refreshBtn = document.getElementById("refreshBtn");
const latestReportBtn = document.getElementById("latestReportBtn");
refreshBtn.onclick = () =>
  withPending(refreshBtn, () => refresh({ forceReport: true })).catch(console.error);
latestReportBtn.onclick = () => withPending(latestReportBtn, () => showLatestReport());
document.getElementById("digestBtn").onclick = () => startDigest();
refresh({ forceReport: true }).catch(err => {
  document.getElementById("jobStatus").className = "status err";
  document.getElementById("jobStatus").textContent = err.message;
});
// 不再定时整页 refresh；仅手动「刷新」或总结任务结束后更新

bindSettingsDrawer();
bindSettingsNav();
bindScopeCard();
bindLlmCard();
bindScheduleCard();
applySchedModeVisibility();
loadSchedule().catch(err => {
  const msg = document.getElementById("schedMsg");
  setSettingsSectionError("schedule", true);
  document.getElementById("scheduleSectionMeta").textContent = "定时状态加载失败";
  msg.className = "status err";
  msg.innerHTML = escapeHtml(err.message);
});
startSchedulePolling();

bindPromptCard();
loadPrompt().catch(err => {
  setSettingsSectionError("prompt", true);
  document.getElementById("promptSectionMeta").textContent = "提示词加载失败";
  showPromptErrors(err.message, null);
});

// --------------------------------------------------------------------------- //
// 动效增强：纯视觉层，不参与任何状态逻辑
// --------------------------------------------------------------------------- //

/** 会泛起涟漪的可点元素；纯文字链接（sender-pick）不在内，波纹会显得突兀。 */
const RIPPLE_HOSTS = ".btn, .workspace-tab, .sort-option, .history-item";

/** 点击涟漪：CSP 禁 inline style，坐标与尺寸经 CSSOM 写入自定义属性。 */
function bindRippleEffect() {
  document.addEventListener("pointerdown", (event) => {
    const origin = event.target instanceof Element ? event.target : null;
    const host = origin ? origin.closest(RIPPLE_HOSTS) : null;
    if (!host || host.disabled) return;
    const rect = host.getBoundingClientRect();
    const size = Math.hypot(rect.width, rect.height) * 2;
    const ripple = document.createElement("span");
    ripple.className = "ripple";
    ripple.style.setProperty("--ripple-x", `${event.clientX - rect.left}px`);
    ripple.style.setProperty("--ripple-y", `${event.clientY - rect.top}px`);
    ripple.style.setProperty("--ripple-size", `${size}px`);
    ripple.addEventListener("animationend", () => ripple.remove(), { once: true });
    host.append(ripple);
    // 动画被环境整个禁掉时 animationend 永远不来（扩展里一条 animation: none
    // 就够了），这个页面一开一整天，没有兜底就会一次点击攒一个节点。
    setTimeout(() => ripple.remove(), 1000);
  });
}

/** 状态类文字被脚本改写时打一个轻脉冲；文本没变（轮询回填同值）不重放，页面才不闪。 */
function bindStatusPulse() {
  const targets = document.querySelectorAll(
    ".status, .tab-meta, .settings-section-meta, #accountUin, #digestSource, #digestBackend, #schedNext, #schedLast, #promptState, #promptCount",
  );
  const lastText = new WeakMap();
  const observer = new MutationObserver((mutations) => {
    const touched = new Set();
    for (const mutation of mutations) {
      const node = mutation.target;
      const host = node.nodeType === Node.TEXT_NODE ? node.parentElement : node;
      if (host) touched.add(host);
    }
    for (const el of touched) {
      const text = el.textContent;
      if (lastText.get(el) === text) continue;
      lastText.set(el, text);
      el.classList.remove("flash");
      // 强制一次 reflow，同名动画才能从头重放。
      void el.offsetWidth;
      el.classList.add("flash");
    }
  });
  for (const el of targets) {
    lastText.set(el, el.textContent);
    observer.observe(el, { childList: true, characterData: true, subtree: true });
  }
}

bindRippleEffect();
bindStatusPulse();
