(() => {
  "use strict";

  function cleanText(raw) {
    return String(raw || "")
      .replace(/\s+/g, " ")
      .trim();
  }

  function detectStoreName() {
    const selectors = [
      '[data-testid*="supplier" i]',
      '[data-testid*="seller" i]',
      '[class*="SupplierSelect" i]',
      '[class*="supplier-name" i]',
      '[class*="Header" i] [class*="name" i]',
      'header button[aria-haspopup]',
    ];
    for (const sel of selectors) {
      const nodes = document.querySelectorAll(sel);
      for (const el of nodes) {
        const txt = cleanText(el.textContent);
        if (txt && txt.length >= 2 && txt.length <= 60 && !/wildberries|seller|菜单|退出|выход/i.test(txt)) {
          return txt;
        }
      }
    }
    try {
      for (let i = 0; i < localStorage.length; i += 1) {
        const key = localStorage.key(i) || "";
        if (!/supplier|seller|shop/i.test(key)) continue;
        const val = localStorage.getItem(key) || "";
        if (val.startsWith("{")) {
          const parsed = JSON.parse(val);
          const candidate = parsed.supplierName || parsed.name || parsed.tradeMark || "";
          if (candidate && candidate.length >= 2 && candidate.length <= 60) return cleanText(candidate);
        }
      }
    } catch {}
    return "";
  }

  function detectCaseNo(bodyText) {
    const url = new URL(location.href);
    for (const key of ["claimId", "caseId", "appealId", "requestId", "id", "number"]) {
      const v = cleanText(url.searchParams.get(key));
      if (v && v.length >= 3 && v.length <= 80) return v;
    }
    const pathMatch = url.pathname.match(/\/(?:digital-arbitration|arbitration|claims?|appeals?)\/([A-Za-z0-9_-]{3,80})/i);
    if (pathMatch) return pathMatch[1];

    const patterns = [
      /(?:案件编号|申诉编号|仲裁编号|投诉编号|案件号)\s*[:：#№]?\s*([A-Za-z0-9][A-Za-z0-9_-]{2,60})/,
      /(?:Обращение|Претензия|Заявка|Дело|Номер\s+обращения)\s*(?:№|#)?\s*([A-Za-z0-9][A-Za-z0-9_-]{2,60})/i,
      /(?:Case|Appeal|Claim)\s*(?:ID|No|#)?\s*[:：#]?\s*([A-Za-z0-9][A-Za-z0-9_-]{2,60})/i,
    ];
    for (const re of patterns) {
      const m = bodyText.match(re);
      if (m && m[1]) return cleanText(m[1]);
    }
    return "";
  }

  function detectNmId(bodyText) {
    const url = new URL(location.href);
    for (const key of ["nmId", "nmid", "nm", "nomenclature", "articleId"]) {
      const v = cleanText(url.searchParams.get(key));
      if (/^\d{5,12}$/.test(v)) return v;
    }
    const links = document.querySelectorAll('a[href*="/catalog/"]');
    for (const a of links) {
      const m = String(a.getAttribute("href") || "").match(/\/catalog\/(\d{5,12})/);
      if (m) return m[1];
    }
    const patterns = [
      /(?:Артикул\s*WB|Номенклатура|Артикул)\s*[:：#№]?\s*(\d{5,12})/i,
      /(?:WB\s*(?:商品)?编号|商品\s*ID|nmId|nm_id)\s*[:：#]?\s*(\d{5,12})/i,
      /\b(\d{7,11})\b/,
    ];
    for (const re of patterns) {
      const m = bodyText.match(re);
      if (m && m[1]) return m[1];
    }
    return "";
  }

  function extractArbitrationContext() {
    const root = document.querySelector("main") || document.body;
    const bodyText = cleanText(root ? root.innerText : "");
    const data = {
      url: location.href,
      title: document.title || "",
      storeName: detectStoreName(),
      caseNo: detectCaseNo(bodyText),
      nmId: detectNmId(bodyText),
      capturedAt: Date.now(),
    };
    try {
      chrome.storage.local.set({ wbArbLastCapture: data });
    } catch {}
    return data;
  }

  function ensureQuickButton() {
    if (document.getElementById("wb-desk-arb-fab")) return;
    if (!/arbitrat|copyright|rightholder|claim|dispute|数字仲裁|权利持有人/i.test(location.href + " " + document.title)) {
      return;
    }
    const btn = document.createElement("button");
    btn.id = "wb-desk-arb-fab";
    btn.type = "button";
    btn.textContent = "WB Desk 识别当前投诉";
    Object.assign(btn.style, {
      position: "fixed",
      right: "20px",
      bottom: "20px",
      zIndex: "2147483640",
      background: "#6b2db3",
      color: "#fff",
      border: "none",
      borderRadius: "999px",
      padding: "10px 16px",
      fontSize: "13px",
      fontWeight: "600",
      boxShadow: "0 8px 24px rgba(28, 17, 48, 0.25)",
      cursor: "pointer",
      fontFamily: "system-ui, sans-serif",
    });
    btn.addEventListener("click", () => {
      const res = extractArbitrationContext();
      btn.textContent =
        res.caseNo || res.nmId
          ? `已捕获（${res.caseNo || "请填案件号"} / ${res.nmId || "请填WB编号"}），请点右上角插件`
          : "已抓取页面信息，请点右上角插件确认";
      setTimeout(() => {
        btn.textContent = "WB Desk 识别当前投诉";
      }, 4500);
    });
    document.body.appendChild(btn);
  }

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (msg && msg.type === "wbArbExtract") {
      sendResponse(extractArbitrationContext());
      return true;
    }
    return false;
  });

  ensureQuickButton();
  let lastUrl = location.href;
  const observer = new MutationObserver(() => {
    if (location.href !== lastUrl) {
      lastUrl = location.href;
      ensureQuickButton();
    }
  });
  observer.observe(document.documentElement, { childList: true, subtree: true });
})();
