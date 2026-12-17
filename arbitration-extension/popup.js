(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const defaultBase = "http://127.0.0.1:18765";
  let connection = null;
  let stores = [];
  let connectionVersion = 0;
  let busy = false;
  let pollTimer = 0;
  let proofPath = "";
  let lastCase = "";
  const registered = new Set();

  function showNotice(text, tone = "") {
    $("notice").textContent = text;
    $("notice").className = "notice" + (tone ? " " + tone : "");
    $("notice").hidden = !text;
  }

  function readConfig() {
    const base = new URL($("baseUrl").value.trim() || defaultBase);
    const local = ["localhost", "127.0.0.1"].includes(base.hostname);
    if ((base.protocol !== "https:" && !(local && base.protocol === "http:")) ||
        base.username || base.password || base.search || base.hash || base.pathname !== "/") {
      throw Error("请填写工作台 HTTPS 站点地址，本机也可使用 http://127.0.0.1:18765。");
    }
    const token = $("apiToken").value.trim();
    if (!token.startsWith("wba_")) throw Error("请填写从工作台「侵权投诉」生成的插件令牌。");
    return { base: base.origin, token };
  }

  async function api(config, path, options = {}, binary = false) {
    const headers = { Authorization: "Bearer " + config.token };
    if (options.body) headers["Content-Type"] = "application/json";
    const res = await fetch(config.base + "/api/arbitration/" + path, {
      ...options, headers, credentials: "omit", redirect: "error", cache: "no-store",
    });
    if (binary && res.ok && res.headers.get("Content-Type")?.includes("application/pdf")) return res;
    const data = await res.json().catch(() => null);
    if (!res.ok || !data || binary) {
      const error = Error(data?.error || "工作台返回了无效的响应（HTTP " + res.status + "）。");
      error.status = res.status;
      throw error;
    }
    return data;
  }

  function selectedStore() {
    return stores.find((s) => s.id === $("storeId").value);
  }

  function caseNo() {
    return $("caseNo").value.trim();
  }

  function caseKey() {
    return JSON.stringify([$("storeId").value, caseNo()]);
  }

  function articles() {
    return [...new Set($("nmIds").value.trim().split(/[\s,，;；、]+/).filter(Boolean))];
  }

  function validArticles(values) {
    return values.length > 0 && values.length <= 100 &&
      values.every((id) => /^[1-9]\d*$/.test(id) && Number.isSafeInteger(Number(id)));
  }

  function refreshControls() {
    const store = selectedStore();
    const items = articles();
    const known = registered.has(caseKey());
    const valid = validArticles(items);
    const controls = ["baseUrl", "apiToken", "btnSaveConn", "storeId", "caseNo"];
    for (const id of controls) $(id).disabled = busy;
    $("nmIds").disabled = busy || known;
    $("btnSubmit").disabled = busy || !store?.canWithdraw || !caseNo() || !valid || known;
    $("btnCheck").disabled = busy || !store || !caseNo();
    $("btnPdf").hidden = !proofPath;
    $("btnPdf").disabled = busy || !proofPath;
    let summary = "请先选择案件所属店铺。";
    if (store) {
      if (known) summary = "当前店铺为「" + store.name + "」。可按案件编号查看进度。";
      else if (!store.canWithdraw) summary = "「" + store.name + "」缺少有效的内容或 FBS 库存写权限，可查看已有案件。";
      else if (items.length && !valid) summary = "请填写最多 100 个有效的正整数 WB 商品编号。";
      else summary = "登记后将清零「" + store.name + "」" + (items.length ? "这 " + items.length + " 个" : "所填") +
        "商品的全部 FBS 库存，并移入回收站。";
    }
    $("scopeSummary").textContent = summary;
  }

  function clearResult() {
    clearTimeout(pollTimer);
    pollTimer = 0;
    proofPath = "";
    showNotice("");
    refreshControls();
  }

  function clearCase() {
    lastCase = "";
    $("caseNo").value = "";
    $("nmIds").value = "";
    clearResult();
  }

  function resetConnection() {
    connectionVersion++;
    connection = null;
    stores = [];
    registered.clear();
    $("storeId").replaceChildren(new Option("请先测试连接加载店铺", ""));
    $("connStatus").textContent = "未连接工作台";
    clearCase();
  }

  async function loadConnection(save = false) {
    resetConnection();
    const version = connectionVersion;
    try {
      const cfg = readConfig();
      $("connStatus").textContent = "正在连接…";
      const result = await api(cfg, "status");
      if (version !== connectionVersion) return;
      if (!Array.isArray(result.stores)) throw Error("工作台未返回可操作店铺列表。");
      stores = result.stores;
      const first = new Option(stores.length ? "请选择案件所属店铺" : "当前账号下暂无授权店铺", "");
      $("storeId").replaceChildren(first, ...stores.map((s) => new Option(s.name + " · " + s.id, s.id)));
      connection = cfg;
      $("connStatus").textContent = "已连接 " + (result.user || "工作台") + "（" + stores.length + " 店）";
      $("cfgPanel").open = false;
      if (save) {
        await chrome.storage.local.set({ wbArbBaseUrl: cfg.base, wbArbToken: cfg.token });
        if (version === connectionVersion) showNotice("连接成功。请选择案件所属店铺。", "good");
      }
      refreshControls();
    } catch (err) {
      if (version !== connectionVersion) return;
      resetConnection();
      $("connStatus").textContent = "连接失败";
      $("cfgPanel").open = true;
      showNotice(err.message, "error");
    }
  }

  function checkedProof(cfg, result) {
    const url = new URL(result.pdfUrl, cfg.base);
    const p = url.searchParams;
    if (url.origin !== cfg.base || url.pathname !== "/api/arbitration/proof" || url.username || url.password || url.hash ||
        p.getAll("store").length !== 1 || p.get("store") !== result.store ||
        p.getAll("claimId").length !== 1 || p.get("claimId") !== result.claim ||
        p.getAll("attemptId").length !== 1 || !p.get("attemptId") ||
        (result.attempt && p.get("attemptId") !== result.attempt)) {
      throw Error("核验文件的店铺、案件或处置编号不匹配，请在工作台「侵权投诉」核对。");
    }
    return "proof?" + new URLSearchParams({ store: result.store, claimId: result.claim, attemptId: p.get("attemptId") });
  }

  function showCase(cfg, store, claim, result) {
    if (result.store !== store.id || result.claim !== claim) {
      throw Error("工作台返回的店铺或案件与当前选择不一致。");
    }
    registered.add(caseKey());
    proofPath = "";
    const prefix = "「" + store.name + "」案件 " + claim + "：";
    if (result.phase === "manual_pdf") {
      proofPath = checkedProof(cfg, result);
      showNotice(prefix + "已生成核验 PDF。请下载后在 WB 原案件上传并提交回复。", "good");
    } else if (result.phase === "manual_processing") {
      showNotice(prefix + "工作台正在处理，进度将自动刷新。可关闭弹窗。" + (result.detail || ""));
      pollTimer = setTimeout(checkProgress, 8000);
    } else if (result.phase === "manual_review") {
      showNotice(prefix + (result.detail || "处置暂缓，请在工作台「侵权投诉」查看需要核对的项目。"), "error");
    } else {
      throw Error("请在工作台「侵权投诉」查看当前处置阶段。");
    }
  }

  async function withCase(action) {
    const cfg = connection;
    const store = selectedStore();
    const claim = caseNo();
    if (busy || !cfg || !store || !claim) return;
    clearTimeout(pollTimer);
    pollTimer = 0;
    busy = true;
    refreshControls();
    try {
      await action(cfg, store, claim);
    } catch (err) {
      showNotice(err.message, "error");
    } finally {
      busy = false;
      refreshControls();
    }
  }

  function checkProgress() {
    return withCase(async (cfg, store, claim) => {
      proofPath = "";
      const qs = new URLSearchParams({ store: store.id, claimId: claim });
      let result;
      try {
        result = await api(cfg, "manual?" + qs);
      } catch (err) {
        if ([400, 404].includes(err.status) && err.message === "本店没有该登记案件。") {
          registered.delete(caseKey());
          throw Error("工作台未查到本店的这起案件。请核对店铺与案件编号后登记。");
        }
        if (registered.has(caseKey()) && (!err.status || err.status >= 500 || err.status === 429)) {
          pollTimer = setTimeout(checkProgress, 30000);
          throw Error("暂时无法读取进度，30 秒后自动查询。也可在工作台「侵权投诉」查看。" + err.message);
        }
        throw err;
      }
      showCase(cfg, store, claim, result);
    });
  }

  $("btnSaveConn").addEventListener("click", () => loadConnection(true));
  $("baseUrl").addEventListener("input", resetConnection);
  $("apiToken").addEventListener("input", resetConnection);
  $("storeId").addEventListener("change", clearCase);
  $("caseNo").addEventListener("input", () => {
    const key = caseKey();
    if (key !== lastCase && registered.has(lastCase)) $("nmIds").value = "";
    lastCase = key;
    clearResult();
  });
  $("nmIds").addEventListener("input", refreshControls);
  $("btnCheck").addEventListener("click", checkProgress);

  async function submitCase(cfg, store, claim) {
    const nmIds = articles();
    const key = caseKey();
    if (registered.has(key) || !store.canWithdraw || !validArticles(nmIds)) return;
    registered.add(key);
    let result;
    try {
      result = await api(cfg, "manual", {
        method: "POST", body: JSON.stringify({ store: store.id, caseNo: claim, nmIds }),
      });
    } catch (err) {
      if ([400, 401, 403, 404, 422, 429].includes(err.status)) {
        registered.delete(key);
        throw err;
      }
      throw Error("提交结果待核对。请使用「查看进度」查询该案，也可在工作台「侵权投诉」查看。" + err.message);
    }
    showCase(cfg, store, claim, result);
  }

  $("btnSubmit").addEventListener("click", () => {
    if (!$("btnSubmit").disabled) return withCase(submitCase);
  });

  $("btnPdf").addEventListener("click", () => withCase(async (cfg, store, claim) => {
    if (!proofPath) return;
    const res = await api(cfg, proofPath, {}, true);
    const url = URL.createObjectURL(await res.blob());
    const safeClaim = claim.replace(/[^a-zA-Z0-9_-]/g, "_").slice(0, 100);
    try {
      await chrome.downloads.download({ url, filename: "WB-投诉核验-" + safeClaim + ".pdf", saveAs: false });
    } finally {
      setTimeout(() => URL.revokeObjectURL(url), 60000);
    }
    showNotice("「" + store.name + "」案件 " + claim + " 的 PDF 已开始下载。请在 WB 原案件上传并提交回复。", "good");
  }));

  document.addEventListener("DOMContentLoaded", async () => {
    const saved = await chrome.storage.local.get(["wbArbBaseUrl", "wbArbToken"]);
    $("baseUrl").value = saved.wbArbBaseUrl || defaultBase;
    $("apiToken").value = saved.wbArbToken || "";
    await chrome.storage.local.remove("wbArbLastCapture");
    if (saved.wbArbToken) await loadConnection();
  });
})();
