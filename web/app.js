(function () {
  "use strict";
  const $ = (q) => document.querySelector(q);
  const nav = [
    [
      "日常运营",
      [
        ["overview", "运营总览", "home"],
        ["orders", "FBS 订单", "bag"],
        ["listings", "商品上架与折扣", "box"],
        ["products", "线上商品管理", "stack"],
        ["promotions", "促销活动", "tag"],
        ["messages", "评价与提问", "chat"],
        ["rights", "侵权投诉", "shield"],
      ],
    ],
    [
      "工作空间",
      [
        ["stores", "店铺管理", "store"],
        ["users", "子账户与权限", "users"],
        ["agents", "代理商管理", "globe"],
        ["settings", "飞书与定时任务", "sliders"],
        ["logs", "操作日志", "history"],
      ],
    ],
  ];
  const labels = Object.fromEntries(nav.flatMap((x) => x[1]).map((i) => [i[0], i[1]]));
  let seq = 0,
    chart = null,
    chartObserver = null,
    tableSearch = "",
    storeSearch = "",
    range = 30,
    ovStartDate = "",
    ovEndDate = "",
    ovStores = [],
    ovAgentId = "",
    costStartDate = "",
    costEndDate = "",
    costPreset = "",
    balShowDetail = false,
    costViewMode = "day",
    balAutoSyncKey = "",
    pendingBalSync = null,
    current = "",
    adminUsersCache = null,
    agentsCache = null,
    logActorFilter = "",
    logAgentFilter = "",
    jobWatchers = new Map();
  const ui = (window.ui = {
    pages: {},
    actions: {},
    stores: [],
    settings: {},
    user: null,
    features: [],
    branding: null,
    logActors: [],
    agents: [],
    sid: "",
    orderFilter: "",
  });
  ui.isAdmin = () => Boolean(ui.user && ui.user.role === "admin");
  ui.isOwner = () => Boolean(ui.user && (ui.user.role === "admin" || ui.user.role === "agent"));
  ui.can = (feature) => {
    if (!ui.user) return false;
    if (ui.user.role === "admin" || ui.user.role === "agent") return true;
    return Array.isArray(ui.user.permissions) && ui.user.permissions.includes(feature);
  };
  function pageAllowed(id) {
    if (!labels[id]) return false;
    if (id === "agents") return ui.isAdmin();
    if (id === "users") return ui.isOwner();
    return ui.can(id);
  }
  function brandSlugParam() {
    return new URLSearchParams(location.search).get("brand") || "";
  }
  function brandTitle() {
    return (ui.branding && ui.branding.brandName) || "WB Desk";
  }
  function applyBranding(b) {
    ui.branding = b || null;
    const root = document.documentElement;
    if (b && b.accentColor) {
      root.style.setProperty("--purple", b.accentColor);
      root.style.setProperty("--purple-2", b.accentColor);
    } else {
      root.style.removeProperty("--purple");
      root.style.removeProperty("--purple-2");
    }
    const sideBrand = $("#sidebar .brand");
    if (sideBrand) {
      const mark = (b && b.brandMark) || "wb";
      const name = (b && b.brandName) || "WB Desk";
      const sub = (b && b.brandSub) || "多店铺运营工作台";
      sideBrand.innerHTML = `<span class="monogram">${e(mark)}</span><span>${e(name)}<small>${e(sub)}</small></span>`;
    }
    const footDiv = $("#sidebar .side-foot div");
    if (footDiv) {
      const ft = (b && b.footerText) || "多店铺运营空间";
      const sub = (b && b.brandName) || "WB 中国跨境";
      footDiv.innerHTML = `${e(ft)}<small>${e(sub)}</small>`;
    }
  }
  function visibleNav() {
    return nav
      .map(([group, items]) => [group, items.filter(([id]) => pageAllowed(id))])
      .filter(([, items]) => items.length);
  }
  function firstAllowedPage() {
    const groups = visibleNav();
    return groups.length && groups[0][1].length ? groups[0][1][0][0] : "overview";
  }
  ui.e = (v) =>
    String(v == null ? "" : v).replace(
      /[&<>"']/g,
      (x) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[x],
    );
  const e = ui.e;
  ui.store = () => ui.stores.find((x) => x.id === ui.sid);
  ui.btn = (label, action, ico = "", cls = "", attrs = "") =>
    `<button type="button" class="btn ${e(cls)}" data-act="${e(action)}" ${attrs}>${ico ? icon(ico) : ""}${e(label)}</button>`;
  ui.heading = (title, sub = "", actions = "") =>
    `<div class="page-heading"><div><h1>${e(title)}</h1>${sub ? `<div class="sub">${e(sub)}</div>` : ""}</div><div class="heading-actions">${actions}</div></div>`;
  ui.panel = (title, body, action = "") =>
    `<section class="panel"><div class="section-head"><h2>${e(title)}</h2>${action}</div>${body}</section>`;
  ui.empty = (title, detail = "") =>
    `<div class="empty">${icon("inbox")}<p>${e(title)}</p>${detail ? `<p class="help">${e(detail)}</p>` : ""}</div>`;
  ui.badge = (label, type = "") => `<span class="pill ${e(type)}">${e(label)}</span>`;
  ui.historyList = ({ id, title, placeholder, endpoint, renderItems, embedded = false, statuses = [], getParams = null }) => {
    const pageSize = 10;
    let scope, query = "", status = "", page = 1, latest;

    function panel(search, body, total) {
      const count = total == null ? "" : `<span class="meta">共 ${total.toLocaleString("zh-CN")} 条</span>`;
      const filter = statuses.length
        ? `<select name="status" aria-label="上架状态" data-change="${id}-status"><option value="">全部状态</option>${statuses.map((s) =>
            `<option value="${e(s)}"${s === status ? " selected" : ""}>${e(s)}</option>`).join("")}</select>`
        : "";
      return `<section id="${id}" class="${embedded ? "" : "panel "}history-panel" data-scope="${e(scope)}" aria-label="${e(title)}" tabindex="-1">
        ${embedded ? "" : `<div class="section-head"><h2 tabindex="-1">${e(title)}</h2>${count}</div>`}
        <form class="toolbar history-search" role="search" aria-label="搜索${e(title)}" data-submit="${id}-search">
          <label class="search-box">${icon("search")}<input type="search" name="q" maxlength="200" aria-label="搜索${e(title)}" placeholder="${e(placeholder)}" value="${e(search)}"></label>
          ${filter}<button class="btn" type="submit">搜索</button>${search || status ? ui.btn("清除", id + "-clear") : ""}
          ${embedded ? ui.btn("刷新", id + "-retry", "refresh") + count : ""}
        </form>${body}</section>`;
    }

    function pager(data) {
      if (!data.total) return "";
      const pages = Math.ceil(data.total / data.pageSize);
      const n = data.page;
      const link = (label, to) => ui.btn(label, id + "-page", "", "compact",
        `data-page="${to}" ${to < 1 || to > pages ? "disabled" : ""}`);
      const position = pages > 1
        ? `<form class="history-jump" data-submit="${id}-page"><label>第 <input type="number" name="page" value="${n}" min="1" max="${pages}" required aria-label="跳转页码"> / ${pages} 页</label><button class="btn compact" type="submit">跳转</button></form>`
        : "<span>第 1 / 1 页</span>";
      return `<nav class="pager history-pager" aria-label="${e(title)}翻页">${link("上一页", n - 1)}${position}${link("下一页", n + 1)}</nav>`;
    }

    async function load() {
      if (scope !== ui.sid) {
        scope = ui.sid;
        page = 1;
      }
      const search = query;
      const extra = getParams ? getParams() : {};
      const params = new URLSearchParams({ store: scope, page, pageSize, search, ...extra });
      if (status) params.set("status", status);
      const request = ui.api(endpoint + (endpoint.includes("?") ? "&" : "?") + params);
      latest = request;
      try {
        const data = await request;
        if (!Array.isArray(data.items) || !Number.isSafeInteger(data.total)) throw Error("请刷新后重试。");
        if (latest === request) page = data.page;
        return panel(search, renderItems(data.items, search, status) + pager(data), data.total);
      } catch (ex) {
        return panel(search, `<div class="panel-body"><p role="alert" class="error-detail">读取失败：${e(ex.message)}</p>${ui.btn("重试", id + "-retry")}</div>`);
      }
    }

    async function update(el, search, nextPage) {
      const previous = el.closest(".history-panel");
      if (!previous || previous.dataset.scope !== ui.sid) return;
      query = search;
      page = nextPage;
      // A full refresh already rebuilding this page must also see the newest filter.
      if ($("#main").getAttribute("aria-busy") === "true") return ui.refresh();
      previous.setAttribute("aria-busy", "true");
      const result = load();
      const request = latest;
      const html = await result;
      if (latest !== request || !previous.isConnected || previous.dataset.scope !== ui.sid) return;
      const jumpToTop = el.getAttribute("data-act") === id + "-page" || el.getAttribute("data-submit") === id + "-page";
      const scrollToRecords = jumpToTop && previous.getBoundingClientRect().top < 0;
      const restoreFocus = previous.contains(document.activeElement) || document.activeElement === document.body;
      previous.outerHTML = html;
      const next = document.getElementById(id);
      if (restoreFocus && !next.closest("details:not([open])")) {
        const target = jumpToTop ? next.querySelector("h2") || next :
          next.querySelector(el.name === "status" ? 'select[name="status"]' : 'input[name="q"]');
        target.focus({ preventScroll: true });
      }
      if (scrollToRecords) next.scrollIntoView({ block: "start" });
    }

    ui.actions[id + "-search"] = (form) => update(form, form.elements.q.value.trim(), 1);
    ui.actions[id + "-clear"] = (el) => {
      status = "";
      return update(el, "", 1);
    };
    if (statuses.length) {
      ui.actions[id + "-status"] = (el) => {
        status = el.value;
        return update(el, el.form.elements.q.value.trim(), 1);
      };
    }
    ui.actions[id + "-page"] = (el) => update(el, query, Number(el.dataset.page || el.elements.page.value));
    const refresh = (el) => update(el, query, page);
    ui.actions[id + "-retry"] = refresh;
    return { load, refresh };
  };
  function photoButton(url, path, params, cls, label) {
    if (!url || !params.store || !(params.nm || params.order)) {
      return `<span class="${e(cls)} placeholder">${icon("box")}</span>`;
    }
    const src = "/api/" + path + "?" + new URLSearchParams(params);
    return `<button type="button" class="img-zoom-btn" data-act="previewPhoto" data-full="${e(src)}&amp;size=full" data-label="${e(label)}" title="点击查看大图">
      <img class="${e(cls)}" src="${e(src)}&amp;size=thumb" loading="lazy" decoding="async" alt="${e(label)}"></button>`;
  }
  ui.photo = (url, order) =>
    photoButton(url, "order-image", { store: order?.store_id, order: order?.order_id }, "", order?.article || "订单商品图片");
  ui.productPhoto = (url, store, nm, cls = "msg-thumb", label = "") =>
    photoButton(url, "product-image", { store, nm }, cls, label || (nm ? "WB " + nm : "商品图片"));

  ui.actions.previewPhoto = (el) => {
    const dialog = document.createElement("dialog");
    dialog.setAttribute("aria-label", "商品图片预览");
    dialog.innerHTML = `<div class="dialog-head"><h2>${e(el.dataset.label)}</h2>
      <button type="button" class="icon-button" aria-label="关闭" data-dismiss>${icon("x")}</button></div>
      <div class="dialog-content"><div class="img-lightbox-stage"><img src="${e(el.dataset.full)}" alt="商品大图"></div>
      <div class="row-actions"><button type="button" class="btn compact" data-step="-25">缩小</button>
      ${[50, 100, 150, 250].map(n => `<button type="button" class="btn compact" data-level="${n}">${n}%</button>`).join("")}
      <button type="button" class="btn compact" data-step="25">放大</button><output aria-live="polite"></output>
      <button type="button" class="btn" data-dismiss>关闭</button></div></div>`;
    const stage = dialog.querySelector(".img-lightbox-stage");
    let zoom = 100;
    function setZoom(value) {
      zoom = Math.max(40, Math.min(400, value));
      stage.querySelector("img").style.height = Math.round(380 * zoom / 100) + "px";
      dialog.querySelector("output").textContent = zoom + "%";
    }
    dialog.addEventListener("click", (event) => {
      const button = event.target.closest("button");
      if (!button) return;
      if (button.hasAttribute("data-dismiss")) dialog.close();
      else if (button.dataset.level) setZoom(Number(button.dataset.level));
      else if (button.dataset.step) setZoom(zoom + Number(button.dataset.step));
    });
    stage.addEventListener("wheel", (event) => {
      event.preventDefault();
      setZoom(zoom + (event.deltaY < 0 ? 15 : -15));
    }, { passive: false });
    dialog.addEventListener("close", () => dialog.remove(), { once: true });
    document.body.appendChild(dialog);
    setZoom(100);
    dialog.showModal();
  };
  ui.chooseShop = () =>
    `<div class="panel select-prompt"><span class="tile-icon violet">${icon("store")}</span><h2>选择要操作的店铺</h2><p class="meta">当前操作需要指定目标 WB 店铺。</p><select class="field" aria-label="选择操作店铺" data-change="pick-shop">${shopOptions("")}</select></div>`;
  function shopOptions(selected) {
    const allLabel =
      ui.user && ui.user.role !== "admin" && ui.user.storeScope !== "all"
        ? `全部授权店铺（${ui.stores.length}）`
        : "全部正式店铺";
    return (
      `<option value="">${allLabel}</option>` +
      ui.stores
        .map(
          (s) =>
            `<option value="${e(s.id)}" ${s.id === selected ? "selected" : ""}>${s.store_group === "old" ? "[老店] " : ""}${e(s.name)}${s.sandbox ? " · 沙盒" : ""}</option>`,
        )
        .join("")
    );
  }
  ui.api = async (path, body) => {
    const url = new URL("/api/" + path, location.origin);
    if (ui.sid && !url.searchParams.has("store")) url.searchParams.set("store", ui.sid);
    const options =
      body === undefined
        ? { credentials: "same-origin" }
        : {
            method: "POST",
            credentials: "same-origin",
            headers: { "Content-Type": "application/json", "X-Workbench": "1" },
            body: JSON.stringify({ store: ui.sid, ...body }),
          };
    const response = await fetch(url, options);
    let data;
    try {
      data = await response.json();
    } catch {
      throw Error("无法读取服务响应。");
    }
    if (!response.ok) {
      const err = Error(data.error || `请求失败 (${response.status})`);
      err.status = response.status;
      throw err;
    }
    return data;
  };
  ui.toast = (msg, type = "") => {
    const el = document.createElement("div");
    el.className = "toast " + type;
    el.textContent = msg;
    $("#notices").append(el);
    setTimeout(() => el.remove(), type === "error" ? 10000 : 5500);
  };
  ui.modal = (title, html) => {
    const d = $("#modal");
    $("#modalbody").innerHTML =
      `<div class="dialog-head"><h2>${e(title)}</h2><button type="button" class="icon-button" aria-label="关闭" data-act="close">${icon("x")}</button></div><div class="dialog-content">${html}<div class="dialog-error" role="alert"></div></div>`;
    if (!d.open) d.showModal();
  };
  ui.close = () => $("#modal").close();
  ui.actions.close = ui.close;
  ui.navigate = (id) => {
    if (!labels[id] || (ui.user && !pageAllowed(id))) return;
    if (location.hash === "#" + id) ui.refresh();
    else location.hash = id;
  };
  ui.watch = async (res) => {
    const id = res && res.jobId;
    if (!id) return;
    if (jobWatchers.has(id)) return jobWatchers.get(id);
    ui.toast("任务已开始，可在操作日志查看进度。");
    const done = (async () => {
      let wait = 1200;
      for (;;) {
        await new Promise((r) => setTimeout(r, wait));
        const d = await ui.api("job?id=" + id);
        if (d.state !== "进行中") {
          if (d.state === "完成") ui.toast(d.kind + "已完成");
          else ui.toast(d.kind + "：" + d.detail, "error");
          ui.refresh();
          return d;
        }
        wait = Math.min(wait + 600, 7000);
      }
    })();
    jobWatchers.set(id, done);
    try {
      return await done;
    } finally {
      jobWatchers.delete(id);
    }
  };
  function money(v) {
    return v == null || v === ""
      ? "—"
      : Number(v).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }
  function at(t) {
    return t
      ? new Date(t * 1000).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false })
      : "尚未同步";
  }
  const dateText = () =>
    new Intl.DateTimeFormat("zh-CN", {
      timeZone: "Asia/Shanghai",
      year: "numeric",
      month: "long",
      day: "numeric",
      weekday: "long",
    }).format(new Date());
  function stat(label, value, note, ico, tone, prefix = "") {
    return `<article class="stat"><div class="stat-head"><span>${e(label)}</span><span class="tile-icon ${tone}">${icon(ico)}</span></div><div class="stat-value"><span class="stat-unit">${e(prefix)}</span>${e(value)}</div><div class="stat-note">${e(note)}</div></article>`;
  }
  function todo(label, n, ico, tone, go, filter) {
    return `<button class="todo" data-act="goto" data-page="${go}" data-filter="${e(filter || "")}"><span class="tile-icon ${tone}">${icon(ico)}</span><span class="todo-label">${e(label)}</span><b>${e(n)}</b>${icon("chev")}</button>`;
  }
  function statusTone(s) {
    return s === "预警" || s === "已取消" || s === "已拒收" || s === "已退货"
      ? "bad"
      : s === "正常" || s === "已签收"
        ? "good"
        : s === "待填成本" || s === "取货点待取货"
          ? "warn"
          : "";
  }
  function ovScopedFormalStores() {
    const formal = ui.stores.filter((s) => !s.sandbox);
    if (!ui.isAdmin() || !ovAgentId || ovAgentId === "all") return formal;
    if (ovAgentId === "main") return formal.filter((s) => !s.owner_agent_id);
    return formal.filter((s) => String(s.owner_agent_id || "") === String(ovAgentId));
  }
  function ovSelectedIds() {
    if (ui.sid) return [ui.sid];
    const valid = new Set(ovScopedFormalStores().map((s) => String(s.id)));
    return ovStores.filter((id) => valid.has(String(id)));
  }
  function ovAgentLabel() {
    if (!ovAgentId || ovAgentId === "all") return "";
    if (ovAgentId === "main") return "主工作台（自己）";
    const ag = (ui.agents || []).find((a) => String(a.id) === String(ovAgentId));
    return ag ? `代理 · ${ag.displayName || ag.username}` : "指定代理";
  }
  function ovScopeLabel(formalCount) {
    const scope = ui.store();
    if (scope) return scope.name;
    const picked = ovSelectedIds();
    const agLabel = ovAgentLabel();
    if (picked.length === 1) {
      const hit = ui.stores.find((s) => String(s.id) === String(picked[0]));
      return hit ? hit.name : "1 家店铺";
    }
    if (picked.length > 1) return `${agLabel ? agLabel + " · " : ""}已选 ${picked.length} 家店铺`;
    if (agLabel) return `${agLabel}（${formalCount} 家）`;
    if (ui.isAdmin() && (ui.agents || []).length) return `全部主体汇总（主工作台 + ${ui.agents.length} 家代理，共 ${formalCount} 家）`;
    return `全部授权店铺（${formalCount} 家）`;
  }
  function homeOrders(rs) {
    if (!rs.length) return ui.empty("该条件下暂无 FBS 订单", "可调整日期范围、切换店铺，或点击“刷新拉取 FBS”。");
    return `<div class="table-scroll"><table><thead><tr><th>商品 / WB 编号</th><th>订单编号</th><th>所属店铺</th><th>卖家售价</th><th>订单状态</th><th>采购状态</th><th>下单时间</th></tr></thead><tbody>${rs.map((o) => `<tr><td><div class="product">${ui.photo(o.image_url, o)}<div><span class="ellipsis" title="${e(o.article)}">${e(o.article || o.nm_id)}</span><span class="tiny">WB ${e(o.nm_id)}</span></div></div></td><td class="mono">${e(o.order_id)}</td><td>${e(o.store_name)}</td><td class="num">${o.seller_price != null ? "¥" + money(o.seller_price) : o.order_amount != null ? "¥" + money(o.order_amount) + " 折算" : "待核价"}</td><td>${ui.badge(o.lifecycleLabel || "在途中", statusTone(o.lifecycleLabel))}</td><td>${ui.badge(o.warning, statusTone(o.warning))}</td><td>${e((o.created_at || "").slice(5, 16).replace("T", " "))}</td></tr>`).join("")}</tbody></table></div>`;
  }
  function statusCardsHtml(stSum) {
    const b = (stSum && stSum.buckets) || {};
    const total = Math.max(1, Number((stSum && stSum.totalCount) || 0));
    const pct = (n) => ((Number(n || 0) * 100) / total).toFixed(1) + "%";
    const defs = [
      ["in_transit", "在途中", "arrow", "blue", `承运/分拣 ${stSum?.transitShipping || 0} 单 · 待发/备货 ${stSum?.transitPreparing || 0} 单`],
      ["ready_for_pickup", "取货点待取货", "store", "amber", `占比 ${pct(b.ready_for_pickup?.count)} · 等待买家自提`],
      ["sold", "已签收", "check", "green", `占比 ${pct(b.sold?.count)} · 买家已签收成交`],
      ["canceled", "已取消", "x", "rose", `占比 ${pct(b.canceled?.count)} · 含下单取消/未发货取消`],
      ["rejected", "已拒收", "alert", "rose", `占比 ${pct(b.rejected?.count)} · 发运后客户拒收`],
      ["returned", "已退货", "refresh", "amber", `占比 ${pct(b.returned?.count)} · 退回/质量退款`],
    ];
    return `<div class="status-grid">${defs
      .map(([key, title, ico, tone, note]) => {
        const item = b[key] || { count: 0, amount: 0 };
        return `<article class="stat status-card"><div class="stat-head"><span>${e(title)}</span><span class="tile-icon ${tone}">${icon(ico)}</span></div><div class="status-main"><strong>${e(Number(item.count || 0).toLocaleString())} <b>单</b></strong><span class="status-amt">¥${e(money(item.amount || 0))}</span></div><div class="stat-note">${e(note)}</div></article>`;
      })
      .join("")}</div>`;
  }
  function statusByStoreHtml(rows) {
    if (!rows || !rows.length) {
      return ui.empty("当前日期范围内暂无分店状态数据", "可扩大日期范围或点击“刷新拉取 FBS”。");
    }
    const cell = (obj) => {
      const n = Number((obj && obj.count) || 0);
      const amt = money((obj && obj.amount) || 0);
      return `<td class="num"><strong>${e(n)}</strong><span class="tiny">¥${e(amt)}</span></td>`;
    };
    return `<div class="table-scroll"><table><thead><tr><th>店铺（点击看单店）</th><th class="num">总订单 / 总额</th><th class="num">在途中</th><th class="num">取货点待取货</th><th class="num">已签收</th><th class="num">已取消</th><th class="num">已拒收</th><th class="num">已退货</th></tr></thead><tbody>${rows
      .map(
        (r) =>
          `<tr><td><button type="button" class="text-btn" data-act="ov-focus-store" data-store="${e(r.storeId)}">${e(r.storeName)}</button></td><td class="num"><strong>${e(r.totalCount)} 单</strong><span class="tiny">¥${e(money(r.totalAmount))}</span></td>${cell(r.in_transit)}${cell(r.ready_for_pickup)}${cell(r.sold)}${cell(r.canceled)}${cell(r.rejected)}${cell(r.returned)}</tr>`,
      )
      .join("")}</tbody></table></div>`;
  }
  function fmtDelta(v) {
    if (v == null) return "—";
    const num = Number(v);
    const sign = num > 0 ? "+" : num < 0 ? "-" : "";
    return `${sign}¥${money(Math.abs(num))}`;
  }
  function deltaToneClass(v) {
    if (v == null) return "delta-muted";
    return Number(v) > 0 ? "delta-up" : Number(v) < 0 ? "delta-down" : "delta-flat";
  }
  function balanceDetailHtml(bal) {
    const rows = (bal && bal.stores) || [];
    if (!rows.length) return ui.empty("暂无正式店铺余额记录");
    return `<div class="table-scroll"><table><thead><tr><th>店铺（点击看单店）</th><th class="num">实时余额</th><th class="num">昨日余额</th><th class="num">相比昨天</th><th class="num">可提现</th><th>更新时间</th></tr></thead><tbody>${rows
      .map((r) => {
        const curStr = r.current != null ? "¥" + money(r.current) : r.hasScope ? "待同步" : "无财务权限";
        const yestStr = r.yesterday != null ? "¥" + money(r.yesterday) : "—";
        const dStr = r.delta != null ? fmtDelta(r.delta) : r.hasToday ? "首日建档" : "—";
        const wdStr = r.forWithdraw != null ? "¥" + money(r.forWithdraw) : "—";
        return `<tr><td><button type="button" class="text-btn" data-act="ov-focus-store" data-store="${e(r.storeId)}">${e(r.storeName)}</button></td><td class="num"><strong>${e(curStr)}</strong></td><td class="num">${e(yestStr)}</td><td class="num"><strong class="${deltaToneClass(r.delta)}">${e(dStr)}</strong></td><td class="num">${e(wdStr)}</td><td class="meta">${r.updatedAt ? e(at(r.updatedAt)) : "未同步"}</td></tr>`;
      })
      .join("")}</tbody></table></div>`;
  }
  function balancePanelHtml(bal, scope) {
    if (scope && scope.sandbox) {
      return ui.panel("店铺账户余额", ui.empty("测试沙盒不提供 WB 财务余额接口", "请切换到正式店铺或全部店铺查看真实余额。"));
    }
    const b = bal || { totalStores: 0, coveredStores: 0, todayStores: 0, comparedStores: 0, totalCurrent: 0, totalForWithdraw: 0, stores: [] };
    let deltaMain = "待同步";
    let deltaClass = "delta-muted";
    let deltaBadge = ui.badge("待同步余额快照");
    let deltaSub = "点击「刷新余额」拉取各店最新账户余额";
    if (b.delta != null) {
      deltaMain = fmtDelta(b.delta);
      deltaClass = deltaToneClass(b.delta);
      deltaBadge =
        b.delta > 0
          ? ui.badge(`较昨日 +¥${money(b.delta)}`, "good")
          : b.delta < 0
            ? ui.badge(`较昨日 -¥${money(Math.abs(b.delta))}`, "bad")
            : ui.badge("较昨日持平 ¥0.00");
      deltaSub = `昨日 ${e(b.yesterdayDate || "")}：¥${money(b.yesterdayTotal)}（已对比 ${b.comparedStores}/${b.totalStores} 家）`;
    } else if (b.todayStores > 0) {
      deltaMain = "暂无昨日对比";
      deltaBadge = ui.badge("今日已建档 · 明日起自动对比");
      deltaSub = "昨日尚无余额快照，今天起系统会自动保留每日余额用于明日对比";
    }
    const curText = b.coveredStores ? `¥${money(b.totalCurrent)}` : b.needsSync ? "正在同步…" : "—";
    const wdText = b.coveredStores ? `¥${money(b.totalForWithdraw)}` : "—";
    const timeNote = b.lastUpdated ? `更新于 ${at(b.lastUpdated)}` : "等待首次同步";
    const cards = `<div class="balance-grid">
      <div class="balance-item">
        <div class="balance-label"><span>当前实时余额</span><span class="tile-icon green">${icon("wallet")}</span></div>
        <div class="balance-val">${e(curText)}</div>
        <div class="balance-sub">覆盖 ${b.coveredStores}/${b.totalStores} 家正式店 · ${e(timeNote)}</div>
      </div>
      <div class="balance-item">
        <div class="balance-label"><span>相比昨天增减</span><span class="tile-icon violet">${icon("chart")}</span></div>
        <div class="balance-val ${deltaClass}">${e(deltaMain)}</div>
        <div class="balance-sub">${deltaSub}</div>
      </div>
      <div class="balance-item">
        <div class="balance-label"><span>当前可提现金额</span><span class="tile-icon blue">${icon("store")}</span></div>
        <div class="balance-val">${e(wdText)}</div>
        <div class="balance-sub">已出账可结汇/提现部分（CNY）</div>
      </div>
    </div>`;
    const headActions =
      deltaBadge +
      ui.btn("刷新余额", "ov-refresh-balance", "refresh", "compact") +
      (b.stores && b.stores.length > 1
        ? ui.btn(balShowDetail ? "收起各店明细" : `各店明细 (${b.stores.length})`, "ov-toggle-balance-detail", "", "compact")
        : "");
    return `<section class="panel balance-panel"><div class="section-head"><div><h2>店铺实时余额</h2></div><div class="row-actions">${headActions}</div></div>${cards}${balShowDetail && b.stores && b.stores.length > 1 ? balanceDetailHtml(b) : ""}</section>`;
  }
  function bjDate(offsetDays = 0) {
    return new Intl.DateTimeFormat("en-CA", {
      timeZone: "Asia/Shanghai",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
    }).format(new Date(Date.now() + offsetDays * 86400000));
  }
  function costPanelHtml(costSum, dr, scopeText) {
    const cs = costSum || {
      totalCost: 0,
      todayCost: 0,
      todayFilled: 0,
      todayOrders: 0,
      filledCount: 0,
      pendingCount: 0,
      warningCount: 0,
      orderCount: 0,
      costRatio: null,
      lastCostSync: null,
      dateRange: null,
      byDay: [],
      byStore: [],
    };
    const cdr = cs.dateRange || dr;
    const isSingleDay = cdr.startDate && cdr.startDate === cdr.endDate;
    const rangeLabel = isSingleDay ? `${cdr.startDate}（单日）` : `${cdr.startDate} ~ ${cdr.endDate}`;
    const canPull = ui.can("orders") || ui.can("settings");
    const syncNote = cs.lastCostSync ? `最近拉取 ${at(cs.lastCostSync)}` : "尚未从飞书回读";
    const ratioBadge = cs.costRatio != null ? ui.badge(`综合成本率 ${cs.costRatio}%`, cs.costRatio >= Number(ui.settings.threshold || 25) ? "bad" : "good") : ui.badge("待核成本率");
    const modeBtn = ui.btn(costViewMode === "day" ? "按店铺查看" : "按日期查看", "ov-toggle-cost-view", "", "compact");
    const pullBtn = canPull ? ui.btn("立即拉取飞书成本", "ov-pull-costs", "refresh", "compact") : "";
    const presetDefs = [
      ["follow", "跟随总览"],
      ["today", "今日"],
      ["yesterday", "昨日"],
      ["7", "近 7 天"],
      ["30", "近 30 天"],
    ];
    const activeMode = costStartDate || costEndDate ? costPreset || "custom" : "follow";
    const presetHtml = presetDefs
      .map(
        ([mode, label]) =>
          `<button type="button" class="${activeMode === mode ? "on" : ""}" data-act="ov-cost-preset" data-mode="${mode}">${label}</button>`,
      )
      .join("");
    const costFilterBar = `<form class="toolbar cost-toolbar" data-submit="ov-apply-cost-date">
      <div class="segment">${presetHtml}</div>
      <label class="field-inline"><span>开始</span><input type="date" name="costStartDate" value="${e(cdr.startDate)}"></label>
      <label class="field-inline"><span>结束</span><input type="date" name="costEndDate" value="${e(cdr.endDate)}"></label>
      <button class="btn compact" type="submit">按日期查看</button>
      ${cdr.custom ? ui.btn("恢复跟随总览", "ov-cost-reset", "", "compact") : ""}
    </form>`;
    const summaryBoxes = `<div class="balance-grid">
      <div class="balance-item">
        <div class="balance-label"><span>${isSingleDay ? "指定日采购成本" : "所选区间采购总成本"}</span><span class="tile-icon rose">${icon("box")}</span></div>
        <div class="balance-val">¥${e(money(cs.totalCost || 0))}</div>
        <div class="balance-sub">${e(rangeLabel)} · 已填 ${cs.filledCount || 0} / ${cs.orderCount || 0} 笔（待填 ${cs.pendingCount || 0} 笔）</div>
      </div>
      <div class="balance-item">
        <div class="balance-label"><span>今日采购成本</span><span class="tile-icon amber">${icon("wallet")}</span></div>
        <div class="balance-val">¥${e(money(cs.todayCost || 0))}</div>
        <div class="balance-sub">今日已填 ${cs.todayFilled || 0} / ${cs.todayOrders || 0} 笔有效单</div>
      </div>
      <div class="balance-item">
        <div class="balance-label"><span>综合采购成本率</span><span class="tile-icon violet">${icon("chart")}</span></div>
        <div class="balance-val">${cs.costRatio != null ? e(cs.costRatio + "%") : "—"}</div>
        <div class="balance-sub">预警 ${cs.warningCount || 0} 笔 · ${e(syncNote)}</div>
      </div>
    </div>`;
    let tableHtml = "";
    if (costViewMode === "store") {
      const sRows = cs.byStore || [];
      tableHtml = sRows.length
        ? `<div class="table-scroll"><table><thead><tr><th>店铺（点击看单店）</th><th class="num">今日成本</th><th class="num">${isSingleDay ? "当日采购成本" : "所选区间总成本"}</th><th class="num">已填 / 有效订单</th><th class="num">对应已核售价</th><th class="num">成本率</th><th class="num">预警</th></tr></thead><tbody>${sRows
            .map(
              (r) =>
                `<tr><td><button type="button" class="text-btn" data-act="ov-focus-store" data-store="${e(r.storeId)}">${e(r.storeName)}</button></td><td class="num">¥${e(money(r.todayCost))}</td><td class="num"><strong>¥${e(money(r.cost))}</strong></td><td class="num">${e(r.filled)} / ${e(r.orders)} <span class="tiny">待填 ${e(r.pending)}</span></td><td class="num">¥${e(money(r.coveredSales))}</td><td class="num">${r.costRatio != null ? e(r.costRatio + "%") : "—"}</td><td class="num">${r.warnings ? ui.badge(r.warnings + " 笔", "bad") : "0"}</td></tr>`,
            )
            .join("")}</tbody></table></div>`
        : ui.empty("该日期范围内暂无分店采购成本数据", "可调整上方日期，或点击“立即拉取飞书成本”。");
    } else {
      const dRows = cs.byDay || [];
      tableHtml = dRows.length
        ? `<div class="table-scroll"><table><thead><tr><th>下单日期（点击查该日）</th><th class="num">有效订单</th><th class="num">已填 / 待填成本</th><th class="num">每日采购总成本</th><th class="num">对应已核售价</th><th class="num">成本率</th><th class="num">超阈值预警</th></tr></thead><tbody>${dRows
            .map(
              (r) =>
                `<tr><td><button type="button" class="text-btn mono" data-act="ov-pick-cost-day" data-day="${e(r.day)}">${e(r.day)}</button></td><td class="num">${e(r.orders)} 单</td><td class="num">${e(r.filled)} / <span class="meta">${e(r.pending)} 待填</span></td><td class="num"><strong>¥${e(money(r.cost))}</strong></td><td class="num">¥${e(money(r.coveredSales))}</td><td class="num">${r.costRatio != null ? e(r.costRatio + "%") : "—"}</td><td class="num">${r.warnings ? ui.badge(r.warnings + " 笔", "bad") : "0"}</td></tr>`,
            )
            .join("")}</tbody></table></div>`
        : ui.empty("该日期范围内暂无采购成本记录", "可选择其他日期范围，或点击“立即拉取飞书成本”。");
    }
    return `<section class="panel balance-panel"><div class="section-head"><div><h2>每日采购成本统计（飞书拉取）</h2><div class="meta">${e(rangeLabel)} · ${e(scopeText)} · ${e(syncNote)}</div></div><div class="row-actions">${ratioBadge}${modeBtn}${pullBtn}</div></div>${costFilterBar}${summaryBoxes}${tableHtml}</section>`;
  }
  function agentSummaryPanelHtml(agentRows, dr) {
    if (!ui.isAdmin() || ui.sid || !agentRows || !agentRows.length) return "";
    const curAgent = ovAgentId || "";
    const totals = agentRows.reduce(
      (acc, r) => {
        acc.storeCount += r.storeCount || 0;
        acc.orders += r.orders || 0;
        acc.todayOrders += r.todayOrders || 0;
        acc.sales += r.sales || 0;
        acc.costTotal += r.costTotal || 0;
        acc.balanceCurrent += r.balanceCurrent || 0;
        if (r.balanceDelta != null) {
          acc.balanceDelta += r.balanceDelta;
          acc.hasDelta = true;
        }
        return acc;
      },
      { storeCount: 0, orders: 0, todayOrders: 0, sales: 0, costTotal: 0, balanceCurrent: 0, balanceDelta: 0, hasDelta: false },
    );
    const bodyRows = agentRows
      .map((r) => {
        const isCurrent = curAgent === r.agentId;
        const deltaHtml =
          r.balanceDelta != null
            ? `<strong class="${deltaToneClass(r.balanceDelta)}">${e(fmtDelta(r.balanceDelta))}</strong>`
            : '<span class="meta">—</span>';
        const actionBtn = isCurrent
          ? ui.btn("恢复全部汇总", "ov-pick-agent-btn", "", "compact", 'data-agent=""')
          : ui.btn("查看总数据", "ov-pick-agent-btn", "", "compact", `data-agent="${e(r.agentId)}"`);
        const disabledTag = r.enabled === false ? " " + ui.badge("停用", "bad") : "";
        return `<tr class="${isCurrent ? "row-active" : ""}"><td><button type="button" class="text-btn" data-act="ov-pick-agent-btn" data-agent="${e(r.agentId)}"><strong>${e(r.label)}</strong></button>${disabledTag}${isCurrent ? " " + ui.badge("当前查看", "accent") : ""}</td><td class="num">${e(r.storeCount)} 家</td><td class="num"><strong>${e(r.orders)}</strong> <span class="tiny">今日 ${e(r.todayOrders)}</span></td><td class="num">¥${e(money(r.sales))}</td><td class="num">¥${e(money(r.costTotal))}</td><td class="num"><strong>¥${e(money(r.balanceCurrent))}</strong></td><td class="num">${deltaHtml}</td><td>${actionBtn}</td></tr>`;
      })
      .join("");
    const totalDeltaHtml = totals.hasDelta ? `<strong class="${deltaToneClass(totals.balanceDelta)}">${e(fmtDelta(totals.balanceDelta))}</strong>` : '<span class="meta">—</span>';
    const totalRow = `<tr class="sum-row"><td><strong>全部主体合计（主工作台 + ${agentRows.length - 1} 家代理）</strong></td><td class="num"><strong>${e(totals.storeCount)} 家</strong></td><td class="num"><strong>${e(totals.orders)}</strong> <span class="tiny">今日 ${e(totals.todayOrders)}</span></td><td class="num"><strong>¥${e(money(totals.sales))}</strong></td><td class="num"><strong>¥${e(money(totals.costTotal))}</strong></td><td class="num"><strong>¥${e(money(totals.balanceCurrent))}</strong></td><td class="num">${totalDeltaHtml}</td><td>${curAgent ? ui.btn("查看全部汇总", "ov-pick-agent-btn", "", "compact", 'data-agent=""') : ui.badge("已汇总", "good")}</td></tr>`;
    return `<section class="panel balance-panel"><div class="section-head"><div><h2>各主体运营汇总（主工作台与代理）</h2><div class="meta">${e(dr.startDate)} ~ ${e(dr.endDate)} · 点击任意主体可切换上方运营总览至该主体全部店铺数据</div></div><div class="row-actions">${curAgent ? ui.btn("恢复全部汇总", "ov-pick-agent-btn", "", "compact", 'data-agent=""') : ui.badge("全部主体汇总中", "accent")}</div></div><div class="table-scroll"><table><thead><tr><th>数据主体</th><th class="num">正式店铺</th><th class="num">有效订单（今日）</th><th class="num">已核价销售额</th><th class="num">区间采购成本</th><th class="num">实时余额</th><th class="num">相比昨天</th><th>切换查看</th></tr></thead><tbody>${bodyRows}${totalRow}</tbody></table></div></section>`;
  }
  ui.pages.overview = async () => {
    const pickedStores = ui.sid ? [] : ovSelectedIds();
    const qs = new URLSearchParams();
    if (ovStartDate || ovEndDate) {
      if (ovStartDate) qs.set("startDate", ovStartDate);
      if (ovEndDate) qs.set("endDate", ovEndDate);
    } else {
      qs.set("days", String(range));
    }
    if (costStartDate) qs.set("costStartDate", costStartDate);
    if (costEndDate) qs.set("costEndDate", costEndDate);
    if (!ui.sid && ui.isAdmin() && ovAgentId) qs.set("agentId", ovAgentId);
    if (!ui.sid && pickedStores.length) qs.set("stores", pickedStores.join(","));
    const d = await ui.api("overview?" + qs.toString());
    chart = d.trend;
    const shops = ovScopedFormalStores(),
      scope = ui.store(),
      t = d.today,
      dr = d.dateRange || { startDate: "", endDate: "", days: range },
      per = d.period || { orders: 0, sales: 0, priced: 0 },
      bal = d.balanceSummary || null,
      costSum = d.costSummary || null,
      agentRows = d.agentSummary || null,
      stSum = d.statusSummary || { totalCount: 0, totalAmount: 0, buckets: {} };
    const balTargetIds = ui.sid ? [] : pickedStores.length ? pickedStores : ovAgentId ? shops.map((s) => s.id) : [];
    pendingBalSync =
      bal && bal.needsSync && !(scope && scope.sandbox)
        ? {
            key: `${bal.todayDate}:${ovAgentId || "all"}:${ui.sid || pickedStores.join(",") || "all"}`,
            payload: ui.sid
              ? { store: ui.sid, force: false }
              : balTargetIds.length
                ? { stores: balTargetIds, force: false }
                : { force: false },
          }
        : null;
    const scopeText = ovScopeLabel(shops.length);
    const activeCount = scope ? 1 : pickedStores.length || shops.length;
    const grid =
      stat("区间 FBS 订单", per.orders.toLocaleString(), `${dr.startDate} ~ ${dr.endDate} · 今日 ${t.orders} 单`, "bag", "violet") +
      stat("区间已核价销售额", money(per.sales), `${per.priced} / ${per.orders} 笔已核价 · 今日 ¥${money(t.sales)}`, "wallet", "green", "¥") +
      stat("区间采购总成本", money((costSum && costSum.totalCost) || 0), `今日 ¥${money((costSum && costSum.todayCost) || 0)} · 已填 ${(costSum && costSum.filledCount) || 0}/${(costSum && costSum.orderCount) || 0} 笔`, "box", "rose", "¥") +
      stat("采购成本预警", d.warnings, `成本占售价 ≥ ${ui.settings.threshold}%（待填 ${d.pending}）`, "alert", "amber") +
      stat(
        "当前统计店铺",
        activeCount,
        scope
          ? scope.sandbox
            ? "WB 测试沙盒"
            : scope.readonly
              ? "读取权限"
              : "读写权限"
          : pickedStores.length
            ? `已勾选 ${pickedStores.length} 家（全店共 ${shops.length} 家）`
            : `${shops.filter((s) => !s.readonly).length} 家读写 · ${shops.filter((s) => s.readonly).length} 家只读`,
        "store",
        "blue",
      );
    const todos = [
      ui.can("orders") ? todo("待填采购成本", d.pending, "edit", "blue", "orders", "待填成本") : "",
      ui.can("orders") ? todo("采购成本预警", d.warnings, "alert", "amber", "orders", "预警") : "",
      ui.can("listings") ? todo("待处理卖家折扣", d.queue, "tag", "violet", "listings") : "",
      ui.can("rights") ? todo("待处理侵权投诉", d.cases, "shield", "rose", "rights") : "",
    ]
      .filter(Boolean)
      .join("");
    const presetButtons = [
      [1, "今日"],
      [7, "近 7 天"],
      [14, "近 14 天"],
      [30, "近 30 天"],
    ]
      .map(
        ([v, label]) =>
          `<button type="button" class="${!ovStartDate && !ovEndDate && v === range ? "on" : ""}" data-act="range" data-n="${v}">${label}</button>`,
      )
      .join("");
    const agentSelectHtml =
      ui.isAdmin() && !ui.sid && (ui.agents || []).length
        ? `<label class="field-inline"><span>数据主体</span><select name="ovAgent" data-change="ov-pick-agent"><option value="" ${!ovAgentId ? "selected" : ""}>全部汇总（主工作台 + 代理）</option><option value="main" ${ovAgentId === "main" ? "selected" : ""}>主工作台（自己）</option>${(ui.agents || []).map((a) => `<option value="${e(a.id)}" ${String(ovAgentId) === String(a.id) ? "selected" : ""}>代理 · ${e(a.displayName || a.username)}</option>`).join("")}</select></label>`
        : "";
    const filterBar = `<form class="toolbar ov-toolbar" data-submit="ov-apply-date">
      <div class="segment">${presetButtons}</div>
      <label class="field-inline"><span>开始</span><input type="date" name="startDate" value="${e(dr.startDate)}"></label>
      <label class="field-inline"><span>结束</span><input type="date" name="endDate" value="${e(dr.endDate)}"></label>
      <button class="btn compact" type="submit">按日期查看</button>
      ${agentSelectHtml}
      ${!ui.sid ? ui.btn(`多选店铺 (${pickedStores.length ? pickedStores.length + " 家" : "全部"})`, "ov-pick-stores", "store", "compact") : ""}
      ${(pickedStores.length || ovAgentId) && !ui.sid ? ui.btn("恢复全部汇总", "ov-clear-stores", "", "compact") : ""}
    </form>`;
    return (
      ui.heading(
        "运营总览",
        dateText() + "  ·  " + scopeText,
        ui.can("orders") ? ui.btn("刷新拉取 FBS", "home-sync", "refresh", "primary") : "",
      ) +
      filterBar +
      `<div class="stats stats-5">${grid}</div>` +
      agentSummaryPanelHtml(agentRows, dr) +
      balancePanelHtml(bal, scope) +
      costPanelHtml(costSum, dr, scopeText) +
      ui.panel(
        `近 ${dr.days} 天订单履约状态统计（共 ${Number(stSum.totalCount || 0).toLocaleString()} 单 · 合计 ¥${money(stSum.totalAmount || 0)}）`,
        statusCardsHtml(stSum) + statusByStoreHtml(d.statusByStore || []),
        `<span class="meta">${e(dr.startDate)} ~ ${e(dr.endDate)} · ${e(scopeText)}</span>`,
      ) +
      `<div class="dash-grid"><section class="panel"><div class="section-head"><div><h2>FBS 订单趋势</h2><div class="meta">${e(dr.startDate)} ~ ${e(dr.endDate)} 共 ${per.orders.toLocaleString()} 笔有效订单</div></div></div><div class="chart-wrap"><div class="legend"><i></i>有效新增订单</div><div class="chart-box"><canvas id="trend" role="img" aria-label="${e(dr.startDate)}至${e(dr.endDate)}每日订单趋势"></canvas></div></div></section>` +
      `<section class="panel"><div class="section-head"><h2>待处理事项</h2>${icon("list")}</div><div class="todo-list">${todos || '<p class="meta">当前权限范围内暂无待办快捷入口。</p>'}</div></section></div>` +
      ui.panel(
        `当前范围最新 FBS 订单（${dr.startDate} ~ ${dr.endDate}）`,
        homeOrders(d.recent),
        ui.can("orders") ? `<button class="text-btn" data-act="goto" data-page="orders">全部订单 ${icon("arrow")}</button>` : "",
      ) +
      `<div class="footnote">${icon("clock")} 最近读取订单：${e(at(d.lastSync))}（北京时间）</div>`
    );
  };
  function drawChart() {
    const cv = $("#trend");
    if (!cv || !chart || !chart.length) return;
    const width = cv.clientWidth,
      height = cv.clientHeight;
    if (width < 10) return;
    const dp = window.devicePixelRatio || 1;
    cv.width = Math.round(width * dp);
    cv.height = Math.round(height * dp);
    const c = cv.getContext("2d");
    c.scale(dp, dp);
    const l = 32,
      r = 18,
      top = 12,
      b = 27,
      w = width - l - r,
      h = height - top - b;
    const max = Math.max(4, ...chart.map((q) => q.orders));
    const step = Math.max(1, Math.ceil(max / 4));
    const maximum = step * 4;
    const pos = chart.map((q, i) => [
      l + (w * i) / Math.max(1, chart.length - 1),
      top + h * (1 - q.orders / maximum),
    ]);
    c.font = '10px "Segoe UI",sans-serif';
    c.textBaseline = "middle";
    for (let i = 0; i <= 4; i++) {
      const y = top + (h * i) / 4;
      c.strokeStyle = "#e9e7ef";
      c.setLineDash([3, 4]);
      c.beginPath();
      c.moveTo(l, y);
      c.lineTo(width - r, y);
      c.stroke();
      c.fillStyle = "#817987";
      c.textAlign = "right";
      c.fillText(String(maximum - i * step), l - 9, y);
    }
    c.setLineDash([]);
    function line() {
      c.moveTo(...pos[0]);
      for (let i = 1; i < pos.length; i++) c.lineTo(...pos[i]);
    }
    const gr = c.createLinearGradient(0, top, 0, height - b);
    gr.addColorStop(0, "rgba(170,107,210,.25)");
    gr.addColorStop(1, "rgba(182,133,215,.025)");
    c.beginPath();
    line();
    c.lineTo(width - r, height - b);
    c.lineTo(l, height - b);
    c.closePath();
    c.fillStyle = gr;
    c.fill();
    c.beginPath();
    line();
    c.strokeStyle = "#9b5dc4";
    c.lineWidth = 2.4;
    c.lineJoin = "round";
    c.stroke();
    if (chart.length <= 14)
      for (const [x, y] of pos) {
        c.beginPath();
        c.arc(x, y, 3, 0, 2 * Math.PI);
        c.fillStyle = "#fff";
        c.fill();
        c.strokeStyle = "#9b5dc4";
        c.lineWidth = 1.5;
        c.stroke();
      }
    c.textAlign = "center";
    c.fillStyle = "#817987";
    const skip = Math.ceil(chart.length / 7);
    chart.forEach((q, i) => {
      if ((i % skip === 0 && i < chart.length - 1) || i === chart.length - 1)
        c.fillText(q.day.slice(5).replace("-", "/"), pos[i][0], height - 11);
    });
  }
  ui.pages.stores = async () => {
    const all = ui.stores.filter(
      (x) =>
        (!ui.sid || x.id === ui.sid) &&
        (!storeSearch || x.name.toLowerCase().includes(storeSearch.toLowerCase())),
    );
    const showOwner = ui.isAdmin() && ui.stores.some((s) => s.ownerAgentName);
    return (
      ui.heading(
        "店铺管理",
        "管理中国内地和中国香港注册的 WB 跨境店铺",
        ui.btn("添加店铺", "add-store", "plus", "primary"),
      ) +
      `<form class="toolbar" data-submit="store-search"><label class="search-box">${icon("search")}<input name="q" aria-label="搜索店铺" placeholder="搜索店铺名称" value="${e(storeSearch)}"></label>${ui.btn("搜索", "store-search", "search")}</form>` +
      ui.panel(
        `已接入店铺（${all.length}）`,
        all.length
          ? `<div class="table-scroll"><table><thead><tr><th>店铺名称</th>${showOwner ? "<th>归属主体</th>" : ""}<th>分组</th><th>环境</th><th>令牌权限</th><th>有效期至</th><th>连接验证</th><th>操作</th></tr></thead><tbody>${all.map((s) => {
              const target = `data-id="${e(s.id)}"`;
              const isOld = s.store_group === "old";
              const nextGroup = isOld ? "new" : "old";
              const ownerCell = showOwner
                ? `<td>${s.ownerAgentName ? ui.badge("代理 · " + s.ownerAgentName, "accent") : '<span class="meta">主工作台</span>'}</td>`
                : "";
              const actions = ui.btn("验证", "check-store", "link", "compact", target) +
                (s.sandbox ? "" : ui.btn(isOld ? "转新店" : "转老店", "toggle-store-group", "", "compact", `${target} data-group="${nextGroup}"`)) +
                ui.btn("进入店铺", "enter-shop", "", "compact", target) +
                ui.btn("删除", "remove-store", "", "compact danger", `${target} aria-label="删除店铺 ${e(s.name)}"`);
              return `<tr><td><span class="name-icon">${e(s.name.slice(0, 1))}</span><b>${e(s.name)}</b></td>${ownerCell}<td>${s.sandbox ? "—" : ui.badge(isOld ? "老店铺" : "新店铺", isOld ? "warn" : "accent")}</td><td>${s.sandbox ? "测试沙盒" : "中国跨境"}</td><td>${ui.badge(s.readonly ? "只读" : "读写", s.readonly ? "" : "good")}</td><td>${e(new Date(s.expires * 1000).toLocaleDateString("zh-CN"))}</td><td class="meta">${s.checked ? e(at(s.checked)) : "待验证"}</td><td><div class="row-actions">${actions}</div></td></tr>`;
            }).join("")}</tbody></table></div>`
          : ui.empty("没有匹配的店铺"),
      )
    );
  };
  ui.actions["store-search"] = (el) => {
    storeSearch = (el.closest("form") || el).elements.q.value.trim();
    return ui.refresh();
  };
  ui.actions["add-store"] = () =>
    ui.modal(
      "添加或更新 WB 店铺",
      `<form class="form" data-submit="save-store"><label>店铺名称<input name="name" maxlength="100" placeholder="可留空，使用 WB 返回的名称"></label><label>所属分组（决定订单写入哪份飞书表）<select name="group"><option value="new">新店铺（主采购表）</option><option value="old">老店铺（老店铺采购表）</option></select></label><label>WB API 令牌<input type="password" name="token" required autocomplete="off" spellcheck="false" placeholder="粘贴店铺令牌"></label><p class="help">支持中国内地和中国香港的跨境店铺，以及 WB 测试沙盒。更新同一店铺时，新令牌会替换旧令牌。</p><div class="row-actions">${ui.btn("取消", "close")}<button class="btn primary">验证并保存</button></div></form>`,
    );
  ui.actions["save-store"] = async (f) => {
    const b = Object.fromEntries(new FormData(f));
    await ui.api("stores/add", b);
    ui.close();
    ui.toast("店铺凭据已验证并保存");
    await ui.refresh();
  };
  ui.actions["toggle-store-group"] = async (el) => {
    const group = el.dataset.group;
    await ui.api("stores/group", { store: el.dataset.id, group });
    ui.toast("已切换为" + (group === "old" ? "老店铺" : "新店铺"));
    await ui.refresh();
  };
  ui.actions["check-store"] = async (el) => {
    const r = await ui.api("stores/check", { store: el.dataset.id });
    ui.toast(r.message);
    await ui.refresh();
  };
  const removingStores = new Set();
  ui.actions["remove-store"] = (el) => {
    const store = ui.stores.find((s) => s.id === el.dataset.id);
    if (!store) throw Error("店铺列表已变更，请刷新后再试。");
    if (removingStores.has(store.id)) return;
    let target = `data-id="${e(store.id)}"`;
    if (store.connection_version !== undefined) {
      if (!Number.isSafeInteger(store.connection_version) || store.connection_version < 1)
        throw Error("无法读取店铺接入版本，请刷新后再试。");
      target += ` data-version="${store.connection_version}"`;
    }
    ui.modal(
      "从工作台删除店铺",
      `<p>确认删除<strong>「${e(store.name)}」</strong>的接入吗？</p><p>工作台将移除本机保存的店铺令牌，并停止为该店启动定时任务。历史业务记录和飞书采购表会保留。</p><div class="row-actions">${ui.btn("取消", "close")}${ui.btn("确认删除", "confirm-remove-store", "", "danger", target)}</div>`,
    );
  };
  ui.actions["confirm-remove-store"] = async (el) => {
    const store = ui.stores.find((s) => s.id === el.dataset.id);
    if (!store) throw Error("店铺列表已变更，请刷新后再试。");
    if (removingStores.has(store.id)) return;
    removingStores.add(store.id);
    try {
      const body = { store: store.id, confirmation: store.id };
      if (el.dataset.version !== undefined) body.version = Number(el.dataset.version);
      await ui.api("stores/remove", body);
      if (ui.sid === store.id) setShop("");
      if (el.isConnected && $("#modal").open) ui.close();
      ui.toast(`已从工作台删除「${store.name}」`);
      await ui.refresh();
    } finally {
      removingStores.delete(store.id);
    }
  };
  ui.actions["enter-shop"] = async (el) => {
    setShop(el.dataset.id);
    ui.navigate(pageAllowed("overview") ? "overview" : firstAllowedPage());
  };

  ui.pages.users = async () => {
    if (!ui.isOwner()) throw Error("仅总账户或代理主账户可管理子账户与权限。");
    const data = await ui.api("users");
    adminUsersCache = data;
    const featMap = Object.fromEntries(data.features || []);
    const storeMap = Object.fromEntries((data.stores || []).map((s) => [s.id, s.name]));
    const isRootAdmin = ui.isAdmin();
    const banner = ui.user && ui.user.bootstrap
      ? `<div class="notice"><strong>当前尚未设置工作台登录密码</strong>（仅允许本机免密过渡访问）。如要部署给同事联网使用，请先初始化总账户账号与密码，再创建同事子账户。${ui.btn("初始化总账户", "open-setup-admin", "shield", "compact primary")}</div>`
      : "";
    const rows = (data.users || [])
      .map((u) => {
        const isAdm = u.role === "admin";
        const permHtml = isAdm
          ? ui.badge("全部功能（总账户）", "good")
          : (u.permissions || []).length
            ? u.permissions.map((k) => ui.badge(featMap[k] || k)).join(" ")
            : '<span class="meta">未勾选功能</span>';
        const storeHtml = isAdm || u.storeScope === "all"
          ? ui.badge("全部店铺", "accent")
          : (u.allowedStores || []).length
            ? `${ui.badge(`指定 ${u.allowedStores.length} 店`)}<span class="tiny" title="${e(u.allowedStores.map((id) => storeMap[id] || id).join("、"))}">${e(u.allowedStores.slice(0, 3).map((id) => storeMap[id] || id).join("、"))}${u.allowedStores.length > 3 ? "…" : ""}</span>`
            : ui.badge("未分配店铺", "warn");
        const ownerCell = isRootAdmin
          ? `<td>${u.parentName ? ui.badge("代理 · " + u.parentName, "accent") : '<span class="meta">主工作台</span>'}</td>`
          : "";
        const acts =
          ui.btn("编辑权限", "user-edit", "", "compact", `data-id="${e(u.id)}"`) +
          (u.id !== ui.user.id
            ? ui.btn(u.enabled ? "停用" : "启用", "user-toggle", "", "compact", `data-id="${e(u.id)}"`) +
              (!isAdm ? ui.btn("删除", "user-delete", "", "compact danger", `data-id="${e(u.id)}"`) : "")
            : "");
        return `<tr><td><strong>${e(u.displayName)}</strong><span class="tiny mono">@${e(u.username)}</span></td>${ownerCell}<td>${ui.badge(isAdm ? "总账户" : "同事子账户", isAdm ? "accent" : "")}</td><td>${ui.badge(u.enabled ? "已启用" : "已停用", u.enabled ? "good" : "bad")}</td><td>${storeHtml}</td><td><div class="msg-badges">${permHtml}</div></td><td><div class="row-actions">${acts}</div></td></tr>`;
      })
      .join("");
    const subTitle = isRootAdmin
      ? "由总账户统一创建同事账号，分配可访问的 WB 店铺与工作台功能模块"
      : "管理您名下的同事子账户，分配您的代理店铺与工作台功能权限";
    return (
      ui.heading(
        "子账户与权限",
        subTitle,
        ui.btn("新增同事子账户", "user-edit", "plus", "primary"),
      ) +
      banner +
      ui.panel(
        `账号列表（${(data.users || []).length}）`,
        rows
          ? `<div class="table-scroll"><table><thead><tr><th>账号 / 姓名</th>${isRootAdmin ? "<th>所属主体</th>" : ""}<th>角色</th><th>状态</th><th>店铺范围</th><th>功能权限</th><th>操作</th></tr></thead><tbody>${rows}</tbody></table></div>`
          : ui.empty("暂无已配置账号", "点击右上角「新增同事子账户」，即可开始多同事权限分配。"),
      )
    );
  };
  ui.actions["user-edit"] = async (el) => {
    const data = adminUsersCache || (await ui.api("users"));
    adminUsersCache = data;
    const uid = el.dataset.id ? Number(el.dataset.id) : null;
    const existing = uid ? (data.users || []).find((u) => u.id === uid) : null;
    const u = existing || {
      id: "",
      username: "",
      displayName: "",
      role: "staff",
      parentId: null,
      storeScope: "selected",
      allowedStores: [],
      permissions: ["overview", "orders", "listings", "messages", "rights", "logs"],
      enabled: true,
    };
    const isAdm = u.role === "admin";
    const featChecks = (data.features || [])
      .map(
        ([k, label]) =>
          `<label class="check"><input type="checkbox" name="permissions" value="${e(k)}" ${(u.permissions || []).includes(k) ? "checked" : ""}><span>${e(label)}</span></label>`,
      )
      .join("");
    const availableStores = (data.stores || []).filter((s) =>
      ui.isAdmin() ? (u.parentId ? s.owner_agent_id === u.parentId : !s.owner_agent_id) : true,
    );
    const storeChecks = availableStores
      .map(
        (s) =>
          `<label class="check"><input type="checkbox" name="allowedStores" value="${e(s.id)}" ${(u.allowedStores || []).includes(s.id) ? "checked" : ""}><span>${s.store_group === "old" ? "[老店] " : ""}${e(s.name)}</span></label>`,
      )
      .join("");
    const parentPicker =
      !existing && ui.isAdmin() && (data.agents || []).length
        ? `<label>归属主体<select name="parentId"><option value="">平台主工作台</option>${(data.agents || [])
            .map((a) => `<option value="${e(a.id)}">代理 · ${e(a.displayName)} (@${e(a.username)})</option>`)
            .join("")}</select></label>`
        : "";
    ui.modal(
      existing ? `编辑账号 · ${u.username}` : "新增同事子账户",
      `<form class="form" data-submit="user-save" data-id="${e(u.id)}">
        <label>登录用户名<input name="username" required minlength="2" maxlength="50" ${existing ? "readonly" : ""} value="${e(u.username)}" placeholder="如 zhangsan"></label>
        <label>显示姓名<input name="displayName" maxlength="60" value="${e(u.displayName)}" placeholder="如 张三（客服/运营）"></label>
        <label>${existing ? "重置密码（留空则不修改）" : "初始密码（至少 6 位）"}<input type="password" name="password" ${existing ? "" : "required"} minlength="6" maxlength="128" autocomplete="new-password"></label>
        ${parentPicker}
        ${existing ? `<label class="check"><input type="checkbox" name="enabled" ${u.enabled ? "checked" : ""}><span>允许该账号登录使用</span></label>` : ""}
        ${
          isAdm
            ? '<p class="notice">总账户默认拥有全部店铺与全部功能管理权限。</p>'
            : `<label>功能权限范围</label><div class="perm-grid">${featChecks}</div>
               <label>店铺分配范围<select name="storeScope" data-change="user-scope-toggle"><option value="selected" ${u.storeScope !== "all" ? "selected" : ""}>仅允许勾选的指定店铺</option><option value="all" ${u.storeScope === "all" ? "selected" : ""}>全部已接入店铺</option></select></label>
               <div id="userStorePick" ${u.storeScope === "all" ? "hidden" : ""}><div class="row-actions">${ui.btn("全选", "user-pick-stores", "", "compact", 'data-mode="all"')}${ui.btn("全不选", "user-pick-stores", "", "compact", 'data-mode="none"')}</div><div class="store-pick-box">${storeChecks || '<span class="meta">当前主体暂未接入店铺</span>'}</div></div>`
        }
        <div class="row-actions">${ui.btn("取消", "close")}<button class="btn primary" type="submit">保存账号</button></div>
      </form>`,
    );
  };
  ui.actions["user-scope-toggle"] = (el) => {
    const box = $("#userStorePick");
    if (box) box.hidden = el.value === "all";
  };
  ui.actions["user-pick-stores"] = (el) => {
    const form = el.closest("form");
    const check = el.dataset.mode === "all";
    form.querySelectorAll('input[name="allowedStores"]').forEach((n) => (n.checked = check));
  };
  ui.actions["user-save"] = async (form) => {
    const fd = new FormData(form);
    const payload = {
      id: form.dataset.id ? Number(form.dataset.id) : undefined,
      username: String(fd.get("username") || "").trim(),
      displayName: String(fd.get("displayName") || "").trim(),
      permissions: fd.getAll("permissions"),
      storeScope: String(fd.get("storeScope") || "selected"),
      allowedStores: fd.getAll("allowedStores"),
    };
    if (form.elements.parentId && form.elements.parentId.value) {
      payload.parentId = Number(form.elements.parentId.value);
    }
    const pw = String(fd.get("password") || "");
    if (pw) payload.password = pw;
    if (form.elements.enabled) payload.enabled = form.elements.enabled.checked;
    await ui.api("users/save", payload);
    adminUsersCache = null;
    ui.close();
    ui.toast(form.dataset.id ? "账号权限已更新" : "子账户已创建");
    await ui.refresh();
  };
  ui.actions["user-toggle"] = async (el) => {
    const data = adminUsersCache || (await ui.api("users"));
    const target = (data.users || []).find((u) => u.id === Number(el.dataset.id));
    if (!target) throw Error("找不到该账号");
    await ui.api("users/save", { id: target.id, enabled: !target.enabled });
    adminUsersCache = null;
    ui.toast(target.enabled ? "已停用该账号" : "已启用该账号");
    await ui.refresh();
  };
  ui.actions["user-delete"] = (el) => {
    ui.modal(
      "删除同事子账户",
      `<p>确认删除该子账户吗？删除后该同事的登录会话与仲裁插件令牌将立即失效。</p><div class="row-actions">${ui.btn("取消", "close")}${ui.btn("确认删除", "user-confirm-delete", "", "danger", `data-id="${e(el.dataset.id)}"`)}</div>`,
    );
  };
  ui.actions["user-confirm-delete"] = async (el) => {
    await ui.api("users/delete", { id: Number(el.dataset.id) });
    adminUsersCache = null;
    ui.close();
    ui.toast("子账户已删除");
    await ui.refresh();
  };

  ui.pages.agents = async () => {
    if (!ui.isAdmin()) throw Error("仅总账户可管理代理商与贴牌。");
    const data = await ui.api("agents");
    agentsCache = data.agents || [];
    const totalStores = agentsCache.reduce((a, x) => a + (x.stats?.stores || 0), 0);
    const totalOrders = agentsCache.reduce((a, x) => a + (x.stats?.orders || 0), 0);
    const activeCount = agentsCache.filter((a) => a.enabled).length;
    const summary = `<div class="stats">
      ${stat("代理账户总数", agentsCache.length, `${activeCount} 个已启用`, "globe", "violet")}
      ${stat("代理名下店铺", totalStores, "独立数据与飞书配置", "store", "blue")}
      ${stat("代理有效订单", totalOrders, "总账户可随时巡检数据", "bag", "green")}
    </div>`;
    const rows = agentsCache
      .map((a) => {
        const b = a.branding || {};
        const colorDot = b.accentColor
          ? `<span style="display:inline-block;width:12px;height:12px;border-radius:3px;vertical-align:middle;margin-right:4px;background:${e(b.accentColor)}"></span>`
          : "";
        const slugUrl = b.slug ? `${location.origin}/?brand=${encodeURIComponent(b.slug)}` : "";
        const brandHtml = b.brandName
          ? `<div>${colorDot}<strong>${e(b.brandName)}</strong>${b.brandMark ? ` <span class="tiny mono">[${e(b.brandMark)}]</span>` : ""}</div>` +
            `<div class="tiny">${b.domain ? `域名 ${e(b.domain)}` : ""}${slugUrl ? ` ${ui.btn("复制贴牌链接", "agent-copy-url", "", "compact", `data-url="${e(slugUrl)}"`)}` : ""}</div>`
          : '<span class="meta">使用默认 WB Desk 标识</span>';
        const statsHtml = `<div class="msg-badges">${ui.badge(`店铺 ${a.stats?.stores || 0}`, "blue")}${ui.badge(`子账户 ${a.stats?.staff || 0}`)}${ui.badge(`订单 ${a.stats?.orders || 0}`, "good")}${ui.badge(`侵权 ${a.stats?.cases || 0}`)}</div>`;
        const acts =
          ui.btn("查看数据", "agent-inspect", "", "compact primary", `data-id="${e(a.id)}"`) +
          ui.btn("贴牌 / 编辑", "agent-edit", "", "compact", `data-id="${e(a.id)}"`) +
          ui.btn(a.enabled ? "停用" : "启用", "agent-toggle", "", "compact", `data-id="${e(a.id)}"`) +
          ui.btn("删除", "agent-delete", "", "compact danger", `data-id="${e(a.id)}"`);
        return `<tr><td><strong>${e(a.displayName)}</strong><span class="tiny mono">@${e(a.username)}</span></td><td>${brandHtml}</td><td>${statsHtml}</td><td>${ui.badge(a.enabled ? "已启用" : "已停用", a.enabled ? "good" : "bad")}</td><td><div class="row-actions">${acts}</div></td></tr>`;
      })
      .join("");
    return (
      ui.heading(
        "代理商管理",
        "开通代理独立主账户、分配品牌贴牌标识/专属域名，并实时汇总查看所有代理数据",
        ui.btn("开通代理账户", "agent-edit", "plus", "primary"),
      ) +
      summary +
      ui.panel(
        `代理账户列表（${agentsCache.length}）`,
        rows
          ? `<div class="table-scroll"><table><thead><tr><th>代理账户</th><th>贴牌设置（White-Label）</th><th>名下数据汇总</th><th>状态</th><th>操作</th></tr></thead><tbody>${rows}</tbody></table></div>`
          : ui.empty("暂未开通代理账户", "点击右上角「开通代理账户」，即可为合作伙伴创建拥有主账户全部功能、独立飞书配置及定制品牌贴牌的独立空间。"),
      )
    );
  };
  ui.actions["agent-copy-url"] = async (el) => {
    await navigator.clipboard.writeText(el.dataset.url);
    ui.toast("代理专属贴牌登录链接已复制到剪贴板");
  };
  ui.actions["agent-edit"] = async (el) => {
    const list = agentsCache || (await ui.api("agents")).agents || [];
    const aid = el.dataset.id ? Number(el.dataset.id) : null;
    const existing = aid ? list.find((a) => a.id === aid) : null;
    const a = existing || { id: "", username: "", displayName: "", enabled: true, branding: {} };
    const b = a.branding || {};
    ui.modal(
      existing ? `编辑代理与贴牌 · ${a.username}` : "开通代理商账户与贴牌",
      `<form class="form" data-submit="agent-save" data-id="${e(a.id)}">
        <div class="grid-2">
          <label>代理登录用户名<input name="username" required minlength="2" maxlength="50" ${existing ? "readonly" : ""} value="${e(a.username)}" placeholder="如 agent_zhang"></label>
          <label>代理姓名 / 公司<input name="displayName" maxlength="60" value="${e(a.displayName)}" placeholder="如 星海跨境代理"></label>
        </div>
        <label>${existing ? "重置登录密码（留空不改）" : "初始密码（至少 6 位）"}<input type="password" name="password" ${existing ? "" : "required"} minlength="6" maxlength="128" autocomplete="new-password"></label>
        ${existing ? `<label class="check"><input type="checkbox" name="enabled" ${a.enabled ? "checked" : ""}><span>允许该代理及名下子账户登录</span></label>` : ""}
        <div class="notice"><strong>品牌贴牌设置（White-Label）</strong>：该代理及名下子账户登录后，系统标题、Logo、底部标识与主题色将自动切换为此定制品牌；配置专属标识或域名后，登录页也会提前展示贴牌界面。</div>
        <div class="grid-2">
          <label>贴牌品牌名称<input name="brandName" maxlength="40" value="${e(b.brandName || "")}" placeholder="如 星海跨境工作台"></label>
          <label>副标题<input name="brandSub" maxlength="60" value="${e(b.brandSub || "")}" placeholder="如 专属多店铺运营系统"></label>
        </div>
        <div class="grid-2">
          <label>左上角图标简称（1-4字）<input name="brandMark" maxlength="4" value="${e(b.brandMark || "")}" placeholder="如 XH"></label>
          <label>主题品牌色<input name="accentColor" type="color" value="${e(b.accentColor || "#6b2db3")}" style="height:38px;padding:2px"></label>
        </div>
        <div class="grid-2">
          <label>专属链接标识（slug，英文数字）<input name="slug" maxlength="32" pattern="[a-z0-9-]+" value="${e(b.slug || "")}" placeholder="如 xinghai（访问 ?brand=xinghai）"></label>
          <label>专属域名（可选）<input name="domain" maxlength="120" value="${e(b.domain || "")}" placeholder="如 wb.agent-domain.com"></label>
        </div>
        <label>侧栏底部标语<input name="footerText" maxlength="60" value="${e(b.footerText || "")}" placeholder="如 星海运营空间"></label>
        <div class="row-actions">${ui.btn("取消", "close")}<button class="btn primary" type="submit">保存代理及贴牌</button></div>
      </form>`,
    );
  };
  ui.actions["agent-save"] = async (form) => {
    const fd = new FormData(form);
    const payload = {
      id: form.dataset.id ? Number(form.dataset.id) : undefined,
      username: String(fd.get("username") || "").trim(),
      displayName: String(fd.get("displayName") || "").trim(),
      brandName: String(fd.get("brandName") || "").trim(),
      brandSub: String(fd.get("brandSub") || "").trim(),
      brandMark: String(fd.get("brandMark") || "").trim(),
      accentColor: String(fd.get("accentColor") || "").trim(),
      slug: String(fd.get("slug") || "").trim().toLowerCase(),
      domain: String(fd.get("domain") || "").trim().toLowerCase(),
      footerText: String(fd.get("footerText") || "").trim(),
    };
    const pw = String(fd.get("password") || "");
    if (pw) payload.password = pw;
    if (form.elements.enabled) payload.enabled = form.elements.enabled.checked;
    await ui.api("agents/save", payload);
    agentsCache = null;
    ui.close();
    ui.toast("代理账户与贴牌设置已保存");
    await ui.refresh();
  };
  ui.actions["agent-inspect"] = async (el) => {
    const d = await ui.api("agents/detail?id=" + encodeURIComponent(el.dataset.id));
    const a = d.agent;
    const storeList = (d.stores || [])
      .map(
        (s) =>
          `<tr><td><strong>${e(s.name)}</strong></td><td>${s.store_group === "old" ? "老店铺" : "新店铺"}</td><td>${ui.badge(s.readonly ? "只读" : "读写", s.readonly ? "" : "good")}</td><td>${ui.btn("查看该店", "agent-open-shop", "", "compact", `data-id="${e(s.id)}"`)}</td></tr>`,
      )
      .join("");
    const staffList = (d.staff || [])
      .map((u) => `<li>${e(u.displayName)} (@${e(u.username)}) — ${u.enabled ? "启用" : "停用"}</li>`)
      .join("");
    ui.modal(
      `代理数据总览 · ${a.displayName}`,
      `<div class="msg-badges" style="margin-bottom:10px">${ui.badge(`店铺 ${d.stats.stores}`, "blue")}${ui.badge(`子账户 ${d.stats.staff}`)}${ui.badge(`有效订单 ${d.stats.orders}`, "good")}${ui.badge(`侵权案件 ${d.stats.cases}`)}</div>
      <div class="mini-card"><strong>名下店铺列表</strong>${
        storeList
          ? `<div class="table-scroll" style="max-height:200px"><table><thead><tr><th>店铺名</th><th>分组</th><th>权限</th><th>跳转</th></tr></thead><tbody>${storeList}</tbody></table></div>`
          : '<p class="meta">该代理尚未接入店铺</p>'
      }</div>
      <div class="mini-card"><strong>名下子账户（${d.staff.length}）</strong>${staffList ? `<ul style="margin:6px 0 0 18px;font-size:12px">${staffList}</ul>` : '<p class="meta">暂无子账户</p>'}</div>
      <div class="row-actions">${ui.btn("查看该代理操作日志", "agent-goto-logs", "history", "primary", `data-id="${e(a.id)}"`)}${ui.btn("关闭", "close")}</div>`,
    );
  };
  ui.actions["agent-open-shop"] = (el) => {
    ui.close();
    setShop(el.dataset.id);
    ui.navigate("overview");
  };
  ui.actions["agent-goto-logs"] = (el) => {
    ui.close();
    logAgentFilter = String(el.dataset.id || "");
    logActorFilter = "";
    ui.navigate("logs");
  };
  ui.actions["agent-toggle"] = async (el) => {
    const list = agentsCache || (await ui.api("agents")).agents || [];
    const target = list.find((a) => a.id === Number(el.dataset.id));
    if (!target) throw Error("找不到该代理账户");
    await ui.api("agents/save", { id: target.id, enabled: !target.enabled });
    agentsCache = null;
    ui.toast(target.enabled ? "已停用该代理及名下子账户" : "已启用该代理账户");
    await ui.refresh();
  };
  ui.actions["agent-delete"] = (el) => {
    ui.modal(
      "删除代理商账户",
      `<p>确认删除该代理账户及其名下空子账户、贴牌配置吗？（若该代理名下仍有活跃店铺，请先移除或停用该代理。）</p><div class="row-actions">${ui.btn("取消", "close")}${ui.btn("确认删除", "agent-confirm-delete", "", "danger", `data-id="${e(el.dataset.id)}"`)}</div>`,
    );
  };
  ui.actions["agent-confirm-delete"] = async (el) => {
    await ui.api("agents/delete", { id: Number(el.dataset.id) });
    agentsCache = null;
    ui.close();
    ui.toast("代理账户已删除");
    await ui.refresh();
  };
  ui.actions["open-setup-admin"] = () => {
    ui.modal(
      "初始化总账户密码",
      `<form class="form" data-submit="auth-setup-modal">
        <p class="help">设置总账户密码后，访问工作台将启用账号密码登录验证，您也可以创建同事子账户并分配店铺和权限。</p>
        <label>总账户用户名<input name="username" required minlength="2" maxlength="50" value="admin"></label>
        <label>显示名称<input name="displayName" maxlength="60" value="总管理员"></label>
        <label>登录密码（至少 6 位）<input type="password" name="password" required minlength="6" maxlength="128" autocomplete="new-password"></label>
        <label>确认密码<input type="password" name="confirm" required minlength="6" maxlength="128" autocomplete="new-password"></label>
        <div class="row-actions">${ui.btn("取消", "close")}<button class="btn primary" type="submit">创建并启用总账户</button></div>
      </form>`,
    );
  };
  ui.actions["auth-setup-modal"] = async (form) => {
    const fd = new FormData(form);
    const pw = String(fd.get("password") || "");
    if (pw !== String(fd.get("confirm") || "")) throw Error("两次输入的密码不一致。");
    const res = await ui.api("auth/setup", {
      username: String(fd.get("username") || "").trim(),
      displayName: String(fd.get("displayName") || "").trim(),
      password: pw,
    });
    ui.user = res.user;
    adminUsersCache = null;
    ui.close();
    ui.toast("总账户已初始化并自动登录");
    await ui.refresh();
  };
  ui.actions["open-password"] = () => {
    ui.modal(
      "修改登录密码",
      `<form class="form" data-submit="auth-change-pw">
        <label>当前密码<input type="password" name="oldPassword" required autocomplete="current-password"></label>
        <label>新密码（至少 6 位）<input type="password" name="newPassword" required minlength="6" maxlength="128" autocomplete="new-password"></label>
        <label>确认新密码<input type="password" name="confirm" required minlength="6" maxlength="128" autocomplete="new-password"></label>
        <div class="row-actions">${ui.btn("取消", "close")}<button class="btn primary" type="submit">保存新密码</button></div>
      </form>`,
    );
  };
  ui.actions["auth-change-pw"] = async (form) => {
    const fd = new FormData(form);
    const nw = String(fd.get("newPassword") || "");
    if (nw !== String(fd.get("confirm") || "")) throw Error("两次输入的新密码不一致。");
    await ui.api("auth/password", { oldPassword: String(fd.get("oldPassword") || ""), newPassword: nw });
    ui.close();
    ui.toast("登录密码已修改");
  };
  ui.actions["auth-logout"] = async () => {
    await ui.api("auth/logout", {});
    ui.user = null;
    adminUsersCache = null;
    await ui.refresh();
  };
  ui.actions["auth-login-submit"] = async (form) => {
    const fd = new FormData(form);
    const res = await ui.api("auth/login", {
      username: String(fd.get("username") || "").trim(),
      password: String(fd.get("password") || ""),
    });
    ui.user = res.user;
    ui.toast("欢迎回来，" + res.user.displayName);
    await ui.refresh();
  };
  ui.actions["auth-setup-gate"] = async (form) => {
    const fd = new FormData(form);
    const pw = String(fd.get("password") || "");
    if (pw !== String(fd.get("confirm") || "")) throw Error("两次输入的密码不一致。");
    const res = await ui.api("auth/setup", {
      username: String(fd.get("username") || "").trim(),
      displayName: String(fd.get("displayName") || "").trim(),
      password: pw,
    });
    ui.user = res.user;
    ui.toast("总账户已创建并登录");
    await ui.refresh();
  };
  const roleNames = { admin: "总账户", agent: "代理", staff: "子账户", system: "系统" };
  function actorCell(x) {
    if (!x.actor_name) return '<span class="meta">系统任务</span>';
    const roleLabel = roleNames[x.actor_role] || "";
    const tone = x.actor_role === "staff" ? "accent" : x.actor_role === "agent" ? "good" : "";
    return `<span>${e(x.actor_name)}</span>${roleLabel ? " " + ui.badge(roleLabel, tone) : ""}`;
  }
  const logSections = {
    events: {
      label: "操作记录",
      title: "操作记录（含子账户与代理操作）",
      placeholder: "搜索操作人、动作、结果、店铺或日期",
      headers: ["时间", "操作人员", "店铺", "操作", "结果明细"],
      row: (x) => `<td>${e(at(x.at))}</td><td>${actorCell(x)}</td><td>${e(x.store_name || x.store_id || "工作台")}</td><td>${e(x.action)}</td><td class="log-detail ${x.level === "error" ? "error-detail" : ""}">${e(x.detail || "已完成")}</td>`,
    },
    jobs: {
      label: "后台任务",
      title: "后台任务（全部店铺）",
      placeholder: "搜索发起人、任务、状态、结果或日期",
      headers: ["任务", "发起人", "状态", "开始时间", "结果"],
      row: (x) => `<td>${e(x.kind)}</td><td>${x.actor_name ? e(x.actor_name) : '<span class="meta">系统</span>'}</td><td>${ui.badge(x.state, x.state === "完成" ? "good" : x.state === "失败" ? "bad" : "accent")}</td><td>${e(at(x.created))}</td><td class="log-detail">${e(x.detail || (x.state === "进行中" ? "正在运行" : "—"))}</td>`,
    },
    issues: {
      label: "同步异常",
      title: "需要复查的同步记录",
      placeholder: "搜索店铺、环节、记录或原因",
      headers: ["店铺", "环节", "记录", "原因"],
      row: (x) => `<td>${e(x.store_name || x.store_id || "工作台")}</td><td>${e(x.stage)}</td><td>${e(x.item)}</td><td class="log-detail">${e(x.message)}</td>`,
    },
  };
  let logSection = "events";
  for (const [section, config] of Object.entries(logSections)) {
    config.list = ui.historyList({
      id: "log-" + section,
      title: config.title,
      placeholder: config.placeholder,
      endpoint: "logs?section=" + section,
      getParams() {
        const out = {};
        if (logActorFilter) out.actor = logActorFilter;
        if (logAgentFilter) out.agentId = logAgentFilter;
        return out;
      },
      renderItems(rows, query) {
        if (!rows.length) return ui.empty(query ? "没有匹配的记录" : "暂无" + config.label);
        const headers = config.headers.map((label) => `<th scope="col">${e(label)}</th>`).join("");
        return `<div class="table-scroll"><table><thead><tr>${headers}</tr></thead><tbody>${rows.map((r) => `<tr>${config.row(r)}</tr>`).join("")}</tbody></table></div>`;
      },
    });
  }
  ui.actions["log-section"] = (el) => {
    if (!Object.hasOwn(logSections, el.dataset.section) || logSection === el.dataset.section) return;
    logSection = el.dataset.section;
    return ui.refresh();
  };
  ui.actions["log-filter-actor"] = (el) => {
    logActorFilter = el.value;
    return ui.refresh();
  };
  ui.actions["log-filter-agent"] = (el) => {
    logAgentFilter = el.value;
    return ui.refresh();
  };
  ui.pages.logs = async () => {
    const section = logSection;
    const tabs = Object.entries(logSections).map(([key, config]) =>
      `<button type="button" class="${key === section ? "on" : ""}" data-act="log-section" data-section="${key}" aria-pressed="${key === section}">${e(config.label)}</button>`,
    ).join("");
    let filterBar = "";
    if (ui.isOwner() && section !== "issues") {
      const actorOpts = [
        `<option value="" ${!logActorFilter ? "selected" : ""}>全部操作账号</option>`,
        `<option value="staff" ${logActorFilter === "staff" ? "selected" : ""}>仅看子账户工作日志</option>`,
        ...(ui.isAdmin() ? [`<option value="agent" ${logActorFilter === "agent" ? "selected" : ""}>仅看代理操作日志</option>`] : []),
        ...(ui.logActors || []).map(
          (a) =>
            `<option value="${e(a.id)}" ${String(logActorFilter) === String(a.id) ? "selected" : ""}>${e(a.displayName)} (@${e(a.username)} · ${roleNames[a.role] || a.role})</option>`,
        ),
      ].join("");
      const agentOpts =
        ui.isAdmin() && (ui.agents || []).length
          ? `<label class="field-inline"><span>所属主体</span><select data-change="log-filter-agent"><option value="" ${!logAgentFilter ? "selected" : ""}>全部主体</option><option value="main" ${logAgentFilter === "main" ? "selected" : ""}>仅主工作台</option>${(ui.agents || []).map((ag) => `<option value="${e(ag.id)}" ${String(logAgentFilter) === String(ag.id) ? "selected" : ""}>代理 · ${e(ag.displayName)}</option>`).join("")}</select></label>`
          : "";
      filterBar = `<div class="toolbar"><label class="field-inline"><span>操作人筛选</span><select data-change="log-filter-actor">${actorOpts}</select></label>${agentOpts}</div>`;
    }
    return ui.heading("操作日志", "", ui.btn("刷新", "refresh", "refresh")) +
      `<div class="tabs" role="group" aria-label="日志类型">${tabs}</div>` +
      filterBar +
      await logSections[section].list.load();
  };
  ui.actions.goto = (el) => {
    if ("filter" in el.dataset || el.dataset.page === "orders") ui.orderFilter = el.dataset.filter || "";
    ui.navigate(el.dataset.page);
  };
  ui.actions.range = (el) => {
    range = Number(el.dataset.n) || 30;
    ovStartDate = "";
    ovEndDate = "";
    return ui.refresh();
  };
  ui.actions["ov-apply-date"] = (form) => {
    const s = form.elements.startDate.value.trim();
    const en = form.elements.endDate.value.trim();
    if (!s || !en) throw Error("请选择完整的开始和结束日期。");
    if (s > en) throw Error("开始日期不能晚于结束日期。");
    ovStartDate = s;
    ovEndDate = en;
    return ui.refresh();
  };
  ui.actions["ov-clear-stores"] = () => {
    ovStores = [];
    ovAgentId = "";
    return ui.refresh();
  };
  ui.actions["ov-pick-agent"] = (el) => {
    ovAgentId = el.value || "";
    ovStores = [];
    return ui.refresh();
  };
  ui.actions["ov-pick-agent-btn"] = (el) => {
    ovAgentId = el.dataset.agent || "";
    ovStores = [];
    return ui.refresh();
  };
  ui.actions["ov-focus-store"] = (el) => {
    setShop(el.dataset.store || "");
    return ui.refresh();
  };
  ui.actions["ov-toggle-balance-detail"] = () => {
    balShowDetail = !balShowDetail;
    return ui.refresh();
  };
  ui.actions["ov-toggle-cost-view"] = () => {
    costViewMode = costViewMode === "day" ? "store" : "day";
    return ui.refresh();
  };
  ui.actions["ov-cost-preset"] = (el) => {
    const mode = el.dataset.mode || "follow";
    costPreset = mode === "follow" ? "" : mode;
    if (mode === "follow") {
      costStartDate = "";
      costEndDate = "";
    } else if (mode === "today") {
      costStartDate = bjDate(0);
      costEndDate = costStartDate;
    } else if (mode === "yesterday") {
      costStartDate = bjDate(-1);
      costEndDate = costStartDate;
    } else {
      const span = Math.max(1, Number(mode) || 7);
      costEndDate = bjDate(0);
      costStartDate = bjDate(-(span - 1));
    }
    return ui.refresh();
  };
  ui.actions["ov-apply-cost-date"] = (form) => {
    const s = form.elements.costStartDate.value.trim();
    const en = form.elements.costEndDate.value.trim();
    if (!s && !en) throw Error("请选择要查看的采购成本日期。");
    const startVal = s || en;
    const endVal = en || s;
    if (startVal > endVal) throw Error("开始日期不能晚于结束日期。");
    costStartDate = startVal;
    costEndDate = endVal;
    costPreset = "custom";
    return ui.refresh();
  };
  ui.actions["ov-cost-reset"] = () => {
    costStartDate = "";
    costEndDate = "";
    costPreset = "";
    return ui.refresh();
  };
  ui.actions["ov-pick-cost-day"] = (el) => {
    const day = (el.dataset.day || "").trim();
    if (!day) return;
    costStartDate = day;
    costEndDate = day;
    costPreset = "custom";
    costViewMode = "store";
    return ui.refresh();
  };
  function ovTargetStoresForAction() {
    if (ui.sid) return { store: ui.sid };
    const picked = ovSelectedIds();
    if (picked.length) return { stores: picked };
    if (ovAgentId) {
      const scoped = ovScopedFormalStores().map((s) => s.id);
      return { stores: scoped, empty: !scoped.length };
    }
    return {};
  }
  ui.actions["ov-pull-costs"] = async () => {
    const scopeArg = ovTargetStoresForAction();
    if (scopeArg.empty) {
      ui.toast("该主体名下暂无已接入的正式店铺");
      return;
    }
    const jobRes = await ui.api("feishu/costs", scopeArg);
    await ui.watch(jobRes);
    await ui.refresh();
  };
  ui.actions["ov-refresh-balance"] = async () => {
    const scopeArg = ovTargetStoresForAction();
    if (scopeArg.empty) {
      ui.toast("该主体名下暂无已接入的正式店铺");
      return;
    }
    const payload = { ...scopeArg, force: true };
    const res = await ui.api("balances/refresh", payload);
    if (res.updated > 0) {
      ui.toast(`已刷新 ${res.updated} 家店铺余额` + (res.errors && res.errors.length ? `（${res.errors.length} 家失败）` : ""));
    } else if (res.skippedCooldown > 0) {
      ui.toast("店铺余额刚刷新过（WB 限制每店每 60 秒 1 次），已显示最新缓存");
    } else if (res.errors && res.errors.length) {
      ui.toast("余额刷新受限：" + (res.errors[0].message || "请稍后重试"), "error");
    } else {
      ui.toast("当前范围内暂无可查询余额的正式店铺");
    }
    await ui.refresh();
  };
  ui.actions["ov-pick-stores"] = () => {
    const formal = ovScopedFormalStores();
    const chosen = new Set(ovSelectedIds());
    const boxes = formal
      .map(
        (s) =>
          `<label class="check"><input type="checkbox" name="sid" value="${e(s.id)}" ${chosen.has(String(s.id)) ? "checked" : ""}><span>${s.ownerAgentName && !ovAgentId ? `[${e(s.ownerAgentName)}] ` : s.store_group === "old" ? "[老] " : ""}${e(s.name)}</span></label>`,
      )
      .join("");
    ui.modal(
      "选择运营总览查看的店铺（支持单店 / 多店）",
      `<form id="ovStorePickForm" class="form" data-submit="ov-save-stores">
        <div class="row-actions">${ui.btn("全选", "ov-pick-all", "", "compact")}${ui.btn("清空（默认全部）", "ov-pick-none", "", "compact")}</div>
        <div class="store-pick-box">${boxes || '<p class="meta">当前主体名下暂无正式店铺</p>'}</div>
        <div class="row-actions">${ui.btn("取消", "close")}<button class="btn primary" type="submit">确定筛选</button></div>
      </form>`,
    );
  };
  ui.actions["ov-pick-all"] = () => {
    document.querySelectorAll("#ovStorePickForm input[name=sid]").forEach((c) => {
      c.checked = true;
    });
  };
  ui.actions["ov-pick-none"] = () => {
    document.querySelectorAll("#ovStorePickForm input[name=sid]").forEach((c) => {
      c.checked = false;
    });
  };
  ui.actions["ov-save-stores"] = (form) => {
    const picked = Array.from(form.querySelectorAll("input[name=sid]:checked")).map((c) => c.value);
    ovStores = picked.length === ovScopedFormalStores().length ? [] : picked;
    ui.close();
    return ui.refresh();
  };
  ui.actions["home-sync"] = async () => {
    const scopeArg = ovTargetStoresForAction();
    if (scopeArg.empty) {
      ui.toast("该主体名下暂无已接入的正式店铺");
      return;
    }
    let syncDays = Math.max(30, Number(range) || 30);
    if (ovStartDate) {
      const diff = Math.ceil((Date.now() - new Date(ovStartDate + "T00:00:00+08:00").getTime()) / 86400000) + 1;
      if (Number.isFinite(diff) && diff > syncDays) syncDays = Math.min(89, diff);
    }
    const payload = scopeArg.stores ? { export: false, stores: scopeArg.stores, days: syncDays } : { export: false, days: syncDays };
    const result = await ui.api("sync", payload);
    try {
      await ui.watch(result);
      await ui.refresh();
    } catch (x) {
      ui.toast(x.message, "error");
    }
  };
  ui.actions.refresh = () => ui.refresh();
  function setShop(id) {
    ui.sid = id;
    if (id) ovStores = [];
    localStorage.setItem("wb-desk-shop", id);
    $("#shop").value = id;
  }
  ui.actions["pick-shop"] = (el) => {
    setShop(el.value);
    return ui.refresh();
  };
  function renderUserChip() {
    const chip = $("#userChip");
    if (!chip) return;
    if (!ui.user) {
      chip.innerHTML = "";
      return;
    }
    if (ui.user.bootstrap) {
      chip.innerHTML = `<span class="user-chip"><b>本机过渡总账户</b>${ui.btn("初始化密码", "open-setup-admin", "", "compact primary")}</span>`;
      return;
    }
    const roleText = ui.user.role === "admin" ? "总账户" : ui.user.role === "agent" ? "代理主账户" : "子账户";
    chip.innerHTML = `<span class="user-chip"><b>${e(ui.user.displayName)}</b><span>${roleText}</span>${ui.btn("改密", "open-password", "", "compact")}${ui.btn("退出", "auth-logout", "logout", "compact")}</span>`;
  }
  function showAuthGate(sess) {
    applyBranding(sess.branding);
    const gate = $("#authGate"),
      shell = $(".shell");
    shell.hidden = true;
    shell.style.display = "none";
    gate.hidden = false;
    gate.style.display = "grid";
    const b = sess.branding || {};
    const mark = b.brandMark || "wb";
    const name = b.brandName || "WB Desk";
    const sub = b.brandSub || "多店铺运营工作台";
    document.title = (sess.needsSetup ? "初始化总账户" : "登录") + " · " + name;
    gate.innerHTML = sess.needsSetup
      ? `<div class="auth-card"><div class="brand"><span class="monogram">${e(mark)}</span><span>${e(name)}<small>${e(sub)}</small></span></div><h1>初始化总账户</h1><p class="help">首次启用账号登录认证，请创建管理员总账户密码。后续可在工作台内创建同事子账户与代理账户。</p><form class="form" data-submit="auth-setup-gate"><label>总账户用户名<input name="username" required minlength="2" maxlength="50" value="admin"></label><label>显示名称<input name="displayName" maxlength="60" value="总管理员"></label><label>设置密码（至少 6 位）<input type="password" name="password" required minlength="6" maxlength="128" autocomplete="new-password"></label><label>确认密码<input type="password" name="confirm" required minlength="6" maxlength="128" autocomplete="new-password"></label><div class="row-actions"><button class="btn primary" type="submit">创建总账户并进入</button></div></form></div>`
      : `<div class="auth-card"><div class="brand"><span class="monogram">${e(mark)}</span><span>${e(name)}<small>${e(sub)}</small></span></div><h1>登录工作台</h1><p class="help">请输入总账户、代理账户或同事子账户密码。登录后的店铺与功能权限由所属主账户分配。</p><form class="form" data-submit="auth-login-submit"><label>用户名<input name="username" required autocomplete="username"></label><label>密码<input type="password" name="password" required autocomplete="current-password"></label><div class="row-actions"><button class="btn primary" type="submit">登录进入工作台</button></div></form></div>`;
  }
  function showWorkspace() {
    const gate = $("#authGate"),
      shell = $(".shell");
    gate.hidden = true;
    gate.style.display = "none";
    gate.innerHTML = "";
    shell.hidden = false;
    shell.style.display = "";
  }
  async function render() {
    const generation = ++seq;
    const requested = location.hash.slice(1) || "overview";
    document.body.classList.remove("nav-open");
    const main = $("#main");
    main.setAttribute("aria-busy", "true");
    try {
      const bSlug = brandSlugParam();
      let initial;
      try {
        initial = await ui.api(bSlug ? "init?brand=" + encodeURIComponent(bSlug) : "init");
      } catch (err) {
        if (err && err.status === 401) {
          const sess = await ui.api(bSlug ? "auth/session?brand=" + encodeURIComponent(bSlug) : "auth/session");
          if (generation !== seq) return;
          ui.user = null;
          showAuthGate(sess);
          return;
        }
        throw err;
      }
      if (generation !== seq) return;
      showWorkspace();
      ui.stores = initial.stores;
      ui.settings = initial.settings;
      ui.user = initial.user;
      ui.features = initial.features || [];
      ui.logActors = initial.logActors || [];
      ui.agents = initial.agents || [];
      applyBranding(initial.branding);
      renderUserChip();
      const key = pageAllowed(requested) ? requested : firstAllowedPage();
      current = key;
      $("#crumb").textContent = labels[key];
      document.title = labels[key] + " · " + brandTitle();
      $("#nav").innerHTML = visibleNav()
        .map(
          ([title, items]) =>
            `<div class="nav-label">${title}</div>${items.map(([id, label, ico]) => `<a href="#${id}" class="nav-item ${key === id ? "active" : ""}" ${key === id ? 'aria-current="page"' : ""}>${icon(ico)}<span>${label}</span></a>`).join("")}`,
        )
        .join("");
      const actBtn = $("#activity");
      if (actBtn) actBtn.style.display = ui.can("logs") ? "" : "none";
      if (ui.sid && !ui.stores.some((x) => x.id === ui.sid)) setShop("");
      $("#shop").innerHTML = shopOptions(ui.sid);
      if (main.dataset.page !== key) main.innerHTML = `<div class="loading">正在读取${e(labels[key])}…</div>`;
      main.dataset.page = key;
      const html = await ui.pages[key]();
      if (generation !== seq) return;
      main.innerHTML = html;
      if (chartObserver) {
        chartObserver.disconnect();
        chartObserver = null;
      }
      if (key === "overview" && $("#trend")) {
        drawChart();
        chartObserver = new ResizeObserver(drawChart);
        chartObserver.observe($("#trend"));
      }
      if (key === "overview" && pendingBalSync && balAutoSyncKey !== pendingBalSync.key) {
        const job = pendingBalSync;
        balAutoSyncKey = job.key;
        ui.api("balances/refresh", job.payload)
          .then((res) => {
            if (res && res.updated > 0 && current === "overview") ui.refresh();
          })
          .catch(() => {});
      }
    } catch (ex) {
      if (generation === seq) {
        showWorkspace();
        main.innerHTML =
          ui.heading(labels[current] || "WB Desk") +
          `<div class="notice error">读取失败：${e(ex.message)}</div>${ui.btn("重试", "refresh", "refresh")}`;
      }
    } finally {
      if (generation === seq) main.removeAttribute("aria-busy");
    }
  }
  ui.refresh = render;
  async function dispatch(ev, attr) {
    const el = ev.target.closest("[" + attr + "]");
    if (!el) return;
    const fn = ui.actions[el.getAttribute(attr)];
    if (!fn) return;
    if (attr === "data-submit" || attr === "data-act") ev.preventDefault();
    const control = el.tagName === "FORM" ? el.querySelector("button[type=submit],button:not([type])") : el;
    if (control && control.tagName === "BUTTON") control.disabled = true;
    try {
      await fn(el, ev);
    } catch (ex) {
      if ($("#modal").open && $("#modal .dialog-error")) $("#modal .dialog-error").textContent = ex.message;
      ui.toast(ex.message || "操作失败", "error");
    } finally {
      if (control && control.tagName === "BUTTON") control.disabled = false;
    }
  }
  document.addEventListener("click", (ev) => dispatch(ev, "data-act"));
  document.addEventListener("change", (ev) => dispatch(ev, "data-change"));
  document.addEventListener("submit", (ev) => dispatch(ev, "data-submit"));
  document.addEventListener(
    "error",
    (ev) => {
      if (ev.target.tagName === "IMG" && ev.target.closest("main")) {
        const p = document.createElement("span");
        p.className = "placeholder";
        p.innerHTML = icon("box");
        ev.target.replaceWith(p);
      }
    },
    true,
  );
  document.addEventListener("DOMContentLoaded", () => {
    document.querySelectorAll("[data-icon]").forEach((n) => (n.innerHTML = icon(n.dataset.icon)));
    ui.sid = localStorage.getItem("wb-desk-shop") || "";
    $("#shop").addEventListener("change", (ev) => {
      setShop(ev.target.value);
      ui.refresh();
    });
    $("#activity").onclick = () => ui.navigate("logs");
    $("#menu").onclick = () => document.body.classList.toggle("nav-open");
    document.addEventListener("click", (ev) => {
      if (document.body.classList.contains("nav-open") && !ev.target.closest("#sidebar,#menu"))
        document.body.classList.remove("nav-open");
    });
    window.addEventListener("hashchange", ui.refresh);
    ui.refresh();
  });
})();
