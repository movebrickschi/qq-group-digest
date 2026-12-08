// Accessibility + auto-query helpers injected into the lookup window (pay.ldxp.cn).
//
// Three jobs:
// 1. Re-present /shopApi/Order/list results in a screen-reader-friendly overlay
//    (the site's own table is not reachable that way).
// 2. When the main process already solved the captcha out-of-band, show those
//    results immediately; otherwise autofill the contact so the human (or the
//    main-process UI driver) can finish the query.
// 3. When automation gives up, hand control back with a panel the user can
//    actually click — retry, or type the captcha themselves.
//
// Runs in the page's main world via executeJavaScript, so it must be plain,
// self-contained browser JavaScript with no imports.
(() => {
  if (window.__lookupEnhanced) {
    // Script already live (window was reused). Still honour a fresh contact /
    // prefetched result that the main process may have just stashed.
    if (typeof window.__lookupAutofill === "function") window.__lookupAutofill();
    if (typeof window.__lookupApplyPrefetch === "function") window.__lookupApplyPrefetch();
    return;
  }
  window.__lookupEnhanced = true;

  const RESULT_PATH = "/shopApi/Order/list";
  const OVERLAY_ID = "__lookup_overlay";
  const STATUS_ID = "__lookup_status";
  const PANEL_ID = "__lookup_panel";
  /** How far up from the captcha input we are willing to look for its modal. */
  const MODAL_SEARCH_DEPTH = 10;

  function formatTime(seconds) {
    const value = Number(seconds);
    if (!Number.isFinite(value) || value <= 0) return "";
    const date = new Date(value * 1000);
    const pad = (part) => String(part).padStart(2, "0");
    return (
      `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ` +
      `${pad(date.getHours())}:${pad(date.getMinutes())}`
    );
  }

  function styled(tag, styles, text) {
    const element = document.createElement(tag);
    Object.assign(element.style, styles);
    if (text !== undefined) element.textContent = text;
    return element;
  }

  /**
   * Arco keeps closed modals in the DOM, so "does this element exist" says
   * nothing about whether the user can see it. Everything that drives the page
   * has to go through this check or the driver ends up typing into a hidden
   * dialog and waiting forever for a reply.
   */
  function isVisible(element) {
    if (!element || !(element instanceof Element)) return false;
    const rect = element.getBoundingClientRect();
    if (rect.width < 2 || rect.height < 2) return false;
    const style = window.getComputedStyle(element);
    if (style.display === "none" || style.visibility === "hidden") return false;
    return Number(style.opacity || "1") > 0.01;
  }

  function addField(card, label, value) {
    if (value === undefined || value === null || value === "") return;
    const row = styled("div", { margin: "4px 0", fontSize: "18px" });
    const name = styled("span", { color: "#c3ccda" }, `${label}：`);
    row.appendChild(name);
    row.appendChild(document.createTextNode(String(value)));
    card.appendChild(row);
  }

  const GOODS_TYPE_LABELS = {
    card: "卡密商品",
    article: "文章商品",
    resource: "资源商品",
    equity: "权益商品",
  };

  const ORDER_STATUS_LABELS = {
    0: "未付款",
    1: "已付款",
    2: "已关闭",
    3: "已退款",
  };

  function firstNonEmpty(...values) {
    for (const value of values) {
      if (value === undefined || value === null) continue;
      const text = String(value).trim();
      if (text) return text;
    }
    return "";
  }

  /**
   * 列表接口里商品名可能在顶层，也可能塞在 goods 对象里；字段名也不统一。
   * 尽量抠干净，避免整卡只剩订单号、看不出买了啥。
   */
  function resolveGoods(order) {
    const goods =
      order && order.goods && typeof order.goods === "object" ? order.goods : {};
    const name = firstNonEmpty(
      order && order.goods_name,
      goods.goods_name,
      goods.name,
      goods.title,
      order && order.goods_title,
      order && order.product_name,
      order && order.name,
    );
    const typeRaw = firstNonEmpty(goods.goods_type, order && order.goods_type);
    const typeLabel = GOODS_TYPE_LABELS[typeRaw] || typeRaw;
    const key = firstNonEmpty(goods.goods_key, order && order.goods_key, goods.id);
    const sku = firstNonEmpty(
      goods.sku_name,
      goods.spec_name,
      goods.spec,
      order && order.sku_name,
      order && order.spec_name,
    );
    const merchant = firstNonEmpty(
      order && order.shop_name,
      order && order.merchant_name,
      goods.shop_name,
      goods.merchant_name,
    );
    return { name, typeRaw, typeLabel, key, sku, merchant };
  }

  function formatAmount(value) {
    if (value === undefined || value === null || value === "") return "";
    const text = String(value).trim();
    if (!text) return "";
    return text.startsWith("¥") || text.startsWith("￥") ? text : `¥${text}`;
  }

  function setStatus(message, kind) {
    let bar = document.getElementById(STATUS_ID);
    if (!message) {
      if (bar) bar.remove();
      return;
    }
    if (!bar) {
      bar = styled("div", {
        position: "fixed",
        top: "12px",
        left: "50%",
        transform: "translateX(-50%)",
        zIndex: "2147483646",
        maxWidth: "80vw",
        padding: "10px 16px",
        borderRadius: "10px",
        fontSize: "15px",
        fontFamily: "system-ui, -apple-system, Segoe UI, sans-serif",
        boxShadow: "0 8px 24px rgba(0,0,0,.35)",
        pointerEvents: "none",
      });
      bar.id = STATUS_ID;
      bar.setAttribute("role", "status");
      document.documentElement.appendChild(bar);
    }
    bar.textContent = message;
    if (kind === "err") {
      bar.style.background = "#3b1219";
      bar.style.color = "#fecdd3";
      bar.style.border = "1px solid #9f1239";
    } else if (kind === "ok") {
      bar.style.background = "#0f291e";
      bar.style.color = "#bbf7d0";
      bar.style.border = "1px solid #15803d";
    } else {
      bar.style.background = "#152238";
      bar.style.color = "#e2e8f0";
      bar.style.border = "1px solid #334155";
    }
  }

  function clearOverlay() {
    const previous = document.getElementById(OVERLAY_ID);
    if (previous) previous.remove();
    return true;
  }

  function renderOverlay(list, total, meta) {
    clearOverlay();
    removeManualPanel();
    setStatus("");

    // Deliberately not an opaque full-bleed panel: a solid sheet edge-to-edge is
    // indistinguishable from a dead window, which is exactly how a stuck lookup
    // used to read. Letting the site show through the edges keeps it obvious
    // that the page is alive and the result is something laid over it.
    const overlay = styled("div", {
      position: "fixed",
      inset: "0",
      zIndex: "2147483647",
      background: "rgba(6, 10, 17, 0.88)",
      color: "#f4f7fb",
      fontFamily: "system-ui, -apple-system, Segoe UI, sans-serif",
      lineHeight: "1.7",
      padding: "56px 24px 40px",
      overflow: "auto",
    });
    overlay.id = OVERLAY_ID;
    overlay.setAttribute("role", "dialog");
    overlay.setAttribute("aria-modal", "true");
    overlay.setAttribute("aria-label", "订单查询结果");
    overlay.tabIndex = -1;

    const sheet = styled("div", {
      maxWidth: "980px",
      margin: "0 auto",
      background: "#0c1017",
      border: "1px solid #223049",
      borderRadius: "14px",
      padding: "24px",
      boxShadow: "0 24px 60px rgba(0,0,0,.5)",
    });

    const headingText = list.length
      ? `查到 ${total || list.length} 条订单`
      : "没有查到订单";
    const heading = styled("h2", { fontSize: "26px", margin: "0 0 12px" }, headingText);
    sheet.appendChild(heading);

    if (meta && meta.keywords) {
      sheet.appendChild(
        styled(
          "p",
          { margin: "0 0 8px", color: "#93c5fd", fontSize: "16px" },
          `查询条件：${meta.keywords}${meta.auto ? "（自动识别验证码）" : ""}`,
        ),
      );
    }

    const hint = styled(
      "p",
      { margin: "0 0 20px", color: "#c3ccda", fontSize: "17px" },
      list.length
        ? "下面按订单逐条列出。卡密请在对应订单的「订单详情」里查看。"
        : "可以换一个下单时预留的联系方式，或用订单号再查一次。",
    );
    sheet.appendChild(hint);

    for (const order of list) {
      const card = styled("section", {
        border: "1px solid #2b3444",
        borderRadius: "10px",
        padding: "16px",
        margin: "0 0 14px",
        background: "#131b2b",
      });
      const goods = resolveGoods(order);
      const goodsName = goods.name || "（未命名商品）";

      // 标题就是购买商品，下面再用字段再列一遍，读屏和扫一眼都方便。
      card.appendChild(
        styled(
          "div",
          { fontSize: "20px", fontWeight: "700", marginBottom: "10px", color: "#f8fafc" },
          goodsName,
        ),
      );

      const goodsBox = styled("div", {
        border: "1px solid #243044",
        borderRadius: "8px",
        padding: "10px 12px",
        margin: "0 0 12px",
        background: "#0f172a",
      });
      goodsBox.appendChild(
        styled(
          "div",
          {
            fontSize: "13px",
            color: "#93c5fd",
            marginBottom: "6px",
            letterSpacing: "0.04em",
            textTransform: "uppercase",
          },
          "购买商品",
        ),
      );
      goodsBox.appendChild(
        styled(
          "div",
          { fontSize: "18px", fontWeight: "600", marginBottom: "4px", color: "#e2e8f0" },
          goodsName,
        ),
      );
      if (goods.sku) {
        goodsBox.appendChild(
          styled("div", { fontSize: "15px", color: "#cbd5e1", margin: "2px 0" }, `规格：${goods.sku}`),
        );
      }
      if (goods.typeLabel) {
        goodsBox.appendChild(
          styled(
            "div",
            { fontSize: "15px", color: "#cbd5e1", margin: "2px 0" },
            `类型：${goods.typeLabel}`,
          ),
        );
      }
      if (goods.merchant) {
        goodsBox.appendChild(
          styled(
            "div",
            { fontSize: "15px", color: "#cbd5e1", margin: "2px 0" },
            `商家：${goods.merchant}`,
          ),
        );
      }
      if (goods.key) {
        goodsBox.appendChild(
          styled(
            "div",
            { fontSize: "14px", color: "#94a3b8", margin: "2px 0", wordBreak: "break-all" },
            `商品标识：${goods.key}`,
          ),
        );
      }
      card.appendChild(goodsBox);

      addField(card, "订单号", order.trade_no);
      addField(card, "订单状态", ORDER_STATUS_LABELS[order.status] || order.status);
      addField(card, "金额", formatAmount(order.total_amount));
      addField(card, "数量", order.quantity);
      addField(card, "下单时间", formatTime(order.create_time));

      if (order.trade_no) {
        const copy = styled(
          "button",
          {
            marginTop: "10px",
            padding: "8px 16px",
            fontSize: "16px",
            borderRadius: "8px",
            border: "1px solid #3a4658",
            background: "#1f2937",
            color: "#f4f7fb",
            cursor: "pointer",
          },
          "复制订单号",
        );
        copy.type = "button";
        copy.addEventListener("click", () => {
          const done = () => {
            copy.textContent = "已复制订单号";
          };
          const fail = () => {
            copy.textContent = "复制失败，请手动选中订单号";
          };
          if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(String(order.trade_no)).then(done, fail);
          } else {
            fail();
          }
        });
        card.appendChild(copy);
      }
      sheet.appendChild(card);
    }
    overlay.appendChild(sheet);

    const close = styled(
      "button",
      {
        position: "fixed",
        top: "16px",
        right: "16px",
        padding: "10px 18px",
        fontSize: "16px",
        borderRadius: "8px",
        border: "1px solid #3a4658",
        background: "#1f2937",
        color: "#f4f7fb",
        cursor: "pointer",
      },
      "关闭结果（Esc）",
    );
    close.type = "button";
    close.addEventListener("click", () => overlay.remove());
    overlay.addEventListener("keydown", (event) => {
      if (event.key === "Escape") overlay.remove();
    });
    overlay.appendChild(close);

    document.body.appendChild(overlay);
    overlay.focus();
  }

  function handleResult(rawText) {
    let payload;
    try {
      payload = JSON.parse(rawText);
    } catch {
      return;
    }
    // code 1 is the site's success marker; anything else (including the
    // "人机验证失败" the server returns without a valid ticket) is left alone so
    // the page shows its own message.
    if (!payload || payload.code !== 1 || !payload.data) return;
    const list = Array.isArray(payload.data.list) ? payload.data.list : [];
    renderOverlay(list, payload.data.total, { auto: false });
  }

  // axios (which the site uses) sends through XMLHttpRequest, so that is the
  // hook that matters; fetch is wrapped too in case a route ever changes.
  const originalOpen = XMLHttpRequest.prototype.open;
  const originalSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function open(method, url, ...rest) {
    this.__lookupUrl = url;
    return originalOpen.call(this, method, url, ...rest);
  };
  XMLHttpRequest.prototype.send = function send(...args) {
    this.addEventListener("load", () => {
      try {
        const url = String(this.__lookupUrl || this.responseURL || "");
        if (url.includes(RESULT_PATH)) handleResult(this.responseText);
      } catch {
        // A malformed response just leaves the page untouched.
      }
    });
    return originalSend.apply(this, args);
  };

  const originalFetch = window.fetch;
  if (typeof originalFetch === "function") {
    window.fetch = function patchedFetch(...args) {
      return originalFetch.apply(this, args).then((response) => {
        try {
          const request = args[0];
          const url = request && request.url ? request.url : String(request || "");
          if (url.includes(RESULT_PATH)) {
            response
              .clone()
              .text()
              .then(handleResult)
              .catch(() => {});
          }
        } catch {
          // Ignore: the original response is still returned untouched below.
        }
        return response;
      });
    };
  }

  function setNativeValue(input, value) {
    const proto =
      input instanceof HTMLTextAreaElement
        ? HTMLTextAreaElement.prototype
        : HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, "value").set;
    setter.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new Event("change", { bubbles: true }));
  }

  function queryInput() {
    const candidates = Array.from(
      document.querySelectorAll('input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"])'),
    ).filter((el) => isVisible(el) && !/验证码/.test(el.placeholder || ""));
    return (
      candidates.find((el) => /联系|订单|预留|查询/.test(el.placeholder || "")) ||
      candidates[0] ||
      null
    );
  }

  function fillQueryBox(contact) {
    const input = queryInput();
    if (!input) return false;
    setNativeValue(input, String(contact || ""));
    return true;
  }

  function clickQueryButton() {
    const buttons = Array.from(document.querySelectorAll("button")).filter(isVisible);
    const target = buttons.find((btn) => {
      const text = (btn.textContent || "").replace(/\s+/g, "");
      return text.includes("查询订单") || text === "查询";
    });
    if (!target) return false;
    target.click();
    return true;
  }

  /**
   * Locate the *visible* captcha dialog: its input, its image, and the modal box
   * that owns the confirm button. Returns null when no dialog is on screen.
   */
  function captchaModal() {
    const inputs = Array.from(document.querySelectorAll("input")).filter(
      (el) => isVisible(el) && /验证码/.test(el.placeholder || ""),
    );
    for (const input of inputs) {
      let node = input.parentElement;
      let image = null;
      for (let depth = 0; depth < MODAL_SEARCH_DEPTH && node && !image; depth += 1) {
        image = Array.from(node.querySelectorAll("img")).find(
          (el) => isVisible(el) && /captcha/i.test(el.getAttribute("src") || ""),
        );
        if (!image) node = node.parentElement;
      }
      if (!image || !node) continue;
      const root = input.closest(".arco-modal") || node;
      return { root, input, image };
    }
    return null;
  }

  /** Snapshot of the captcha modal for the main-process UI driver. */
  function captchaState() {
    const modal = captchaModal();
    if (!modal) return { open: false, imgSrc: "", imgReady: false, hasInput: false, code: "" };
    return {
      open: true,
      imgSrc: modal.image.getAttribute("src") || "",
      imgReady: Boolean(modal.image.complete && modal.image.naturalWidth > 0),
      hasInput: true,
      code: String(modal.input.value || ""),
    };
  }

  /**
   * Read the captcha straight off the pixels already on screen.
   *
   * Re-fetching the image URL is not an option: the server mints a *new* code on
   * every request, so a re-fetched image is a different captcha than the one the
   * dialog is showing — recognising it can only ever produce a wrong answer.
   * The image is same-origin, so the canvas stays untainted.
   */
  function captchaImageBase64() {
    const modal = captchaModal();
    if (!modal) return null;
    const image = modal.image;
    if (!image.complete || !image.naturalWidth || !image.naturalHeight) return null;
    try {
      const canvas = document.createElement("canvas");
      canvas.width = image.naturalWidth;
      canvas.height = image.naturalHeight;
      const context = canvas.getContext("2d");
      if (!context) return null;
      context.drawImage(image, 0, 0);
      const dataUrl = canvas.toDataURL("image/png");
      const comma = dataUrl.indexOf(",");
      return comma >= 0 ? dataUrl.slice(comma + 1) : null;
    } catch {
      // Tainted canvas (should not happen same-origin) — let the driver retry.
      return null;
    }
  }

  /** Ask the site for a fresh captcha by clicking its image. */
  function refreshCaptcha() {
    const modal = captchaModal();
    if (!modal) return false;
    modal.image.click();
    return true;
  }

  function fillCaptchaAndConfirm(code) {
    const modal = captchaModal();
    if (!modal) return false;
    setNativeValue(modal.input, String(code || ""));

    const buttons = Array.from(modal.root.querySelectorAll("button")).filter(isVisible);
    const confirm =
      buttons.find((btn) => /^(确定|确认|提交|OK)$/i.test((btn.textContent || "").trim())) ||
      buttons.find((btn) => btn.classList.contains("arco-btn-primary")) ||
      null;
    if (confirm) {
      confirm.click();
      return true;
    }
    modal.input.dispatchEvent(
      new KeyboardEvent("keydown", { key: "Enter", code: "Enter", bubbles: true }),
    );
    return true;
  }

  function removeManualPanel() {
    const panel = document.getElementById(PANEL_ID);
    if (panel) panel.remove();
    return true;
  }

  function panelButton(label, primary) {
    const button = styled(
      "button",
      {
        padding: "9px 18px",
        fontSize: "15px",
        borderRadius: "8px",
        border: primary ? "1px solid #2563eb" : "1px solid #3a4658",
        background: primary ? "#2563eb" : "#1f2937",
        color: "#f4f7fb",
        cursor: "pointer",
      },
      label,
    );
    button.type = "button";
    return button;
  }

  /**
   * Automation gave up. Say so somewhere the user can actually click, and put
   * the caret in the captcha box so "type it yourself" is one keystroke away.
   */
  function showManualPanel(message) {
    removeManualPanel();
    setStatus("");

    const panel = styled("div", {
      position: "fixed",
      top: "12px",
      left: "50%",
      transform: "translateX(-50%)",
      zIndex: "2147483646",
      maxWidth: "min(560px, 90vw)",
      padding: "14px 18px",
      borderRadius: "12px",
      background: "#3b1219",
      color: "#fecdd3",
      border: "1px solid #9f1239",
      fontSize: "15px",
      fontFamily: "system-ui, -apple-system, Segoe UI, sans-serif",
      boxShadow: "0 8px 24px rgba(0,0,0,.45)",
    });
    panel.id = PANEL_ID;
    panel.setAttribute("role", "alertdialog");
    panel.setAttribute("aria-label", "验证码自动识别失败");

    panel.appendChild(
      styled("div", { marginBottom: "10px", lineHeight: "1.6" }, String(message || "自动识别验证码没成功。")),
    );

    const actions = styled("div", { display: "flex", gap: "10px", flexWrap: "wrap" });

    const retry = panelButton("重新识别一次", true);
    retry.addEventListener("click", () => {
      window.__lookupRetryRequested = true;
      retry.disabled = true;
      retry.textContent = "正在重新识别…";
    });
    actions.appendChild(retry);

    const manual = panelButton("我自己输验证码", false);
    manual.addEventListener("click", () => {
      removeManualPanel();
      const modal = captchaModal();
      if (modal) {
        modal.input.focus();
        modal.input.select();
      } else {
        clickQueryButton();
        window.setTimeout(() => {
          const opened = captchaModal();
          if (opened) opened.input.focus();
        }, 800);
      }
    });
    actions.appendChild(manual);

    panel.appendChild(actions);
    document.documentElement.appendChild(panel);
    retry.focus();
    return true;
  }

  /** One-shot read of the retry button, polled by the main process. */
  function takeRetryRequest() {
    const requested = Boolean(window.__lookupRetryRequested);
    window.__lookupRetryRequested = false;
    return requested;
  }

  let autofillTimer = null;

  function autofillContact() {
    const contact = window.__lookupContact;
    if (!contact || typeof contact !== "string") return;
    if (autofillTimer) {
      clearInterval(autofillTimer);
      autofillTimer = null;
    }
    const tryFill = () => {
      if (!fillQueryBox(contact)) return false;
      // Auto-submit only when the main process asked for it (API path failed).
      if (window.__lookupAutoSubmit) {
        setTimeout(() => clickQueryButton(), 200);
      }
      return true;
    };
    if (tryFill()) return;
    let attempts = 0;
    autofillTimer = setInterval(() => {
      attempts += 1;
      if (tryFill() || attempts > 30) {
        clearInterval(autofillTimer);
        autofillTimer = null;
      }
    }, 400);
  }

  function applyPrefetch() {
    const prefetch = window.__lookupPrefetch;
    if (!prefetch || typeof prefetch !== "object") return false;
    const list = Array.isArray(prefetch.list) ? prefetch.list : [];
    const total = prefetch.total;
    renderOverlay(list, total, {
      keywords: prefetch.keywords || window.__lookupContact || "",
      auto: true,
    });
    // Consume once so a later navigation does not re-show stale data.
    window.__lookupPrefetch = null;
    return true;
  }

  /** True once the site's own order form is on screen and usable. */
  function pageReady() {
    return Boolean(queryInput() && document.querySelector("button"));
  }

  // Public hooks for the main process (executeJavaScript).
  window.__lookupAutofill = autofillContact;
  window.__lookupApplyPrefetch = applyPrefetch;
  window.__lookupShowResults = function showResults(list, total, meta) {
    renderOverlay(Array.isArray(list) ? list : [], total, meta || { auto: true });
  };
  window.__lookupSetStatus = setStatus;
  window.__lookupCaptchaState = captchaState;
  window.__lookupCaptchaImageBase64 = captchaImageBase64;
  window.__lookupFillCaptcha = fillCaptchaAndConfirm;
  window.__lookupRefreshCaptcha = refreshCaptcha;
  window.__lookupClickQuery = clickQueryButton;
  window.__lookupFillQuery = function fillQuery(contact) {
    return fillQueryBox(contact || window.__lookupContact || "");
  };
  window.__lookupClearOverlay = clearOverlay;
  window.__lookupHasOverlay = function hasOverlay() {
    return Boolean(document.getElementById(OVERLAY_ID));
  };
  window.__lookupShowManualPanel = showManualPanel;
  window.__lookupHideManualPanel = removeManualPanel;
  window.__lookupTakeRetryRequest = takeRetryRequest;
  window.__lookupPageReady = pageReady;

  applyPrefetch();
  autofillContact();
})();
