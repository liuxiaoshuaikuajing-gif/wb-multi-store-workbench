(() => {
  "use strict";
  const { e, btn, heading, panel, empty, badge } = ui;
  let state = null;
  let viewRequest = 0;
  const editors = new WeakMap();
  const receipts = new Map();
  const pendingReceipts = new Map();
  const timeLabel = (value) => new Date(value * 1000).toLocaleString("zh-CN", {
    timeZone: "Asia/Shanghai", hour12: false,
  });

  function syncText(sync, now) {
    const parts = [];
    if (sync.retry_at > now) parts.push(`WB 价格限流，${Math.ceil(sync.retry_at - now)} 秒后自动重试`);
    if (sync.stockRetryAt > now) parts.push(`WB 库存限流，显示缓存或空值，${Math.ceil(sync.stockRetryAt - now)} 秒后可回查`);
    if (sync.detail && sync.due > now && sync.retry_at <= now) {
      parts.push(`同步待重试（${Math.ceil(sync.due - now)} 秒）：${sync.detail}`);
    } else if (sync.phase && sync.phase !== "idle") {
      parts.push(({ cards: `正在同步在售和回收站商品（已读取 ${sync.cardPages || 0} 页）`, stocks: "正在同步仓库库存", prices: "正在同步商品价格" })[sync.phase]);
    }
    if (sync.synced_at) parts.push("上次全店同步 " + timeLabel(sync.synced_at));
    return parts.join(" · ");
  }

  function savedPageSize() {
    const n = Number(localStorage.getItem("wb-desk-cat-limit") || 30);
    return [10, 30, 50, 100].includes(n) ? n : 30;
  }

  function savedImgSize() {
    const n = Number(localStorage.getItem("wb-desk-cat-imgsize") || 56);
    return [40, 56, 84, 112].includes(n) ? n : 56;
  }

  function scope() {
    const identity = JSON.stringify([ui.user?.id, ui.sid, ui.store()?.connection_version]);
    if (!state || state.identity !== identity) {
      state = {
        identity,
        userId: ui.user?.id,
        shop: ui.sid,
        search: "",
        trash: false,
        warehouseId: "",
        pageSize: state ? state.pageSize : savedPageSize(),
        imgSize: state ? state.imgSize : savedImgSize(),
        cursor: null,
        cursorStack: [],
        warehouses: [],
        items: [],
        warnings: [],
        nextCursor: null,
        totalMatched: null,
        selected: new Set(),
      };
    }
    return state;
  }

  function formalCheck() {
    const s = ui.store();
    if (!s) return null;
    if (s.readonly) return "当前店铺仅配置了只读令牌，可浏览商品/价格/库存，但不能执行调价、改库存或下架删除。";
    return "";
  }

  function fmtMoney(v, currency) {
    if (v == null || v === "" || !Number.isFinite(Number(v))) return "—";
    const value = Number(v).toLocaleString("zh-CN", { maximumFractionDigits: 2 });
    return /^[A-Z]{3}$/.test(currency) ? value + " " + currency : value + "（币种待核）";
  }

  const waitingStates = new Set(["待同步", "待核实", "部分完成", "价格隔离"]);
  const awaitingReceipt = (job) => !job.finished && waitingStates.has(job.state);
  const quarantine = '<a href="https://seller.wildberries.cn/discount-and-prices/quarantine" target="_blank" rel="noopener noreferrer">打开 WB 价格隔离</a>';
  function resultHtml(job) {
    if (!job) return "";
    return '<div class="notice" role="status">' + badge(job.state, ui.jobTone(job.state)) + ' <strong>' +
      e(job.kind || "商品操作") + '</strong> ' + e(job.detail || "") + (job.state === "价格隔离"
        ? '<div>在 WB 卖家后台进入「价格与折扣 → 价格隔离」，按商品编号核对待审核价格。' + quarantine + '</div>' : "") + '</div>';
  }
  function openEditor(title, html) {
    const main = document.getElementById("main");
    const shown = document.getElementById("catSyncStatus");
    if (main && (main.getAttribute("aria-busy") === "true" || shown?.dataset.store !== ui.sid ||
        Number(shown.dataset.view) !== viewRequest || location.hash !== "#products")) {
      throw Error("请等待当前店铺的商品列表加载完成。");
    }
    ui.modal(title, html);
    const form = document.querySelector("#modalbody form");
    const st = scope();
    editors.set(form, {st, items: selectedItems(st), view: viewRequest});
    return form;
  }
  function editor(form) {
    const edit = editors.get(form);
    if (!edit || edit.st !== scope() || edit.view !== viewRequest || location.hash !== "#products" ||
        !form.isConnected || !document.getElementById("modal")?.open ||
        document.getElementById("main")?.getAttribute("aria-busy") === "true") {
      throw Error("当前店铺或商品列表已变更，请重新打开操作窗口。");
    }
    return edit;
  }
  async function submitCatalog(form, endpoint, payload) {
    const edit = editor(form);
    if (edit.busy) {
      if (edit.uncertain) throw Error("尚未收到任务编号，请在操作日志核对本次提交。");
      return;
    }
    edit.busy = true;
    const st = edit.st;
    let job;
    try {
      job = await ui.api(endpoint, {...payload, store: st.shop});
    } catch (error) {
      if (error.status && error.status < 500) edit.busy = false;
      else {
        edit.uncertain = true;
        throw Error("未收到任务编号。请先在操作日志核对本次提交，再重新打开操作窗口。");
      }
      throw error;
    }
    if (!job?.jobId) {
      edit.uncertain = true;
      throw Error("未收到任务编号，请先在操作日志核对本次提交。");
    }
    if (document.getElementById("modal")?.open && form.isConnected) ui.close();
    const id = job.jobId;
    if (job.enqueued) {
      const receipt = {id,identity:st.identity,kind:"任务 #" + id,state:"待同步",detail:job.detail};
      pendingReceipts.set(id,receipt);
      receipts.set(st.identity,receipt);
      if (scope()===st && location.hash==="#products") {
        const result = document.getElementById("catJobResult");
        if (result) result.innerHTML = resultHtml(receipt);
        await refreshQueue(st);
      }
      return;
    }
    const receipt = {id, identity: st.identity, kind: "商品操作", state: "进行中", detail: "已提交，等待 WB 回执。"};
    receipts.set(st.identity, receipt);
    const samePage = () => location.hash === "#products" && scope().identity === st.identity;
    if (samePage()) {
      const result = document.getElementById("catJobResult");
      if (result) result.innerHTML = resultHtml(receipt);
    }
    let outcome;
    try {
      outcome = await ui.watch(job, {store: st.shop, page: "products", refresh: false});
    } catch {
      outcome = {state: "待核实", kind: "商品操作", detail: "任务已受理，等待重新读取操作结果。"};
    }
    if (!outcome) return;
    Object.assign(receipt, outcome);
    if (awaitingReceipt(receipt)) pendingReceipts.set(id, receipt);
    if (samePage()) await requestReadback(st);
    else if (ui.user?.id === edit.st.userId && location.hash === "#logs" && (!ui.sid || ui.sid === st.shop)) await ui.refresh();
  }

  function productDetailUrl(nmId) {
    const id = typeof nmId === "string" ? nmId.trim() : Number.isSafeInteger(nmId) ? String(nmId) : "";
    return /^[1-9]\d*$/.test(id) && Number.isSafeInteger(Number(id))
      ? "https://www.wildberries.ru/catalog/" + id + "/detail.aspx"
      : "";
  }

  function stockCellHtml(item, st) {
    if (st.trash) return '<span class="meta">回收站中</span>';
    const whMap = Object.fromEntries((st.warehouses || []).map((w) => [String(w.id), w.name]));
    const task = item.listingPending;
    const pending = task && (!st.warehouseId || String(task.warehouse) === st.warehouseId)
      ? `<div class="tiny" title="${e(task.detail)}">${badge(task.stage, "warn")} ${e(whMap[task.warehouse] || task.warehouse)} · 目标 ${e(task.target)} / 规格</div>` : "";
    if (st.warehouseId) {
      return `<strong>${e(item.stocks?.[st.warehouseId] ?? "—")}</strong>` + pending;
    }
    const parts = Object.entries(item.stocks || {})
      .map(([wid, amt]) => `<span class="tiny">${e(whMap[wid] || wid)}：${e(amt ?? "—")}</span>`)
      .join("");
    return `<strong>${e(item.totalStock ?? "—")}</strong>` + (parts ? `<div>${parts}</div>` : "") + pending;
  }

  function selectedItems(st) {
    return (st.items || []).filter((it) => st.selected.has(String(it.nmId)));
  }

  function batchBarHtml(st, readOnly) {
    const count = st.selected.size;
    const allChecked = st.items.length > 0 && st.items.every((it) => st.selected.has(String(it.nmId)));
    if (readOnly) {
      return `<div class="batch-bar"><span class="meta">当前为只读令牌，无法执行批量修改操作</span></div>`;
    }
    if (st.trash) {
      return `<div class="batch-bar">
        <label class="check"><input type="checkbox" data-change="catToggleAll" ${allChecked ? "checked" : ""}><span>全选本页</span></label>
        <span class="meta">已选 <strong>${count}</strong> 个回收站商品</span>
        <div class="row-actions">${btn("批量恢复上架", "catOpenRecover", "refresh", "compact primary", count ? "" : "disabled")}</div>
      </div>`;
    }
    const dis = count ? "" : "disabled";
    return `<div class="batch-bar">
      <label class="check"><input type="checkbox" data-change="catToggleAll" ${allChecked ? "checked" : ""}><span>全选本页（${st.items.length}）</span></label>
      <span class="meta">已选 <strong>${count}</strong> 个商品</span>
      <div class="row-actions">
        ${btn("批量调价", "catOpenPrices", "tag", "compact primary", dis)}
        ${btn("批量改仓库库存", "catOpenStocks", "stack", "compact", dis)}
        ${btn("批量下架删除", "catOpenTrash", "alert", "compact danger", dis)}
        ${count ? btn("清空勾选", "catClearSel", "", "compact") : ""}
      </div>
    </div>`;
  }

  const queueNames = {waiting:"待同步",dispatch:"正在提交",checking:"等待 WB 核实",review:"待复核"};
  function targetText(row) {
    const t = row.target;
    if (t.amount != null) return "仓 " + row.warehouse + (t.chrtId ? " · 规格 " + t.chrtId : "") + " → " + t.amount;
    return [t.price != null ? "原价 → " + t.price + " " + (t.currency || "") : "",
      t.discount != null ? "折扣 → " + t.discount + "%" : ""].filter(Boolean).join(" · ");
  }
  function queueBar(st) {
    const q = st.queue;
    if (!q || st.trash) return "";
    const counter = (name, n) => '<span>' + name + ' <strong>' + e(n) + '</strong></span>';
    return '<section class="panel cat-queue"><div class="row-actions"><strong>同步任务</strong>' +
      counter("待调价", q.price) + counter("待改库存", q.stock) + counter("同步中", q.checking) +
      counter("待复核", q.review) + '<span class="meta" id="queueClock"></span></div>' +
      '<div class="row-actions">' + btn("立即同步", "catFlush", "", "compact primary", q.price + q.stock ? "" : "disabled") +
      btn("查看待同步明细", "catQueue", "", "compact") +
      btn("复核异常商品", "catQueue", "", "compact", 'data-mode="review"') +
      btn("已建卡未入仓 (" + q.initial + ")", "catQueue", "", "compact", 'data-mode="initial"') +
      (q.canSet ? btn("同步时间设置", "catIntervals", "", "compact") : "") +
      '</div><div class="tiny">普通调价 ' + e(q.settings.price) + ' 秒，库存 ' + e(q.settings.stock) +
      ' 秒，满 100 项提前提交。清零、下架优先。' +
      (ui.user?.role === "staff" ? "这里只显示自己的修改。" : "") +
      ' 列表保留 WB 读数，箭头指向待同步目标。</div></section>';
  }
  function queueHint(item, st) {
    if (!st.queue || st.trash) return "";
    const entries = st.queue.items.filter(r => r.nm === item.nmId);
    return entries.slice(0,3).map(r => '<div class="tiny queue-target">' +
      e(queueNames[r.state] + " · " + targetText(r)) + '</div>').join("") +
      (entries.length > 3 ? '<div class="tiny">另有 ' + (entries.length-3) + ' 项，见同步明细</div>' : "");
  }
  function showQueue(st, q) {
    st.queue = q;
    const bar = document.getElementById("catQueueBar");
    if (bar) bar.innerHTML = queueBar(st);
    for (const item of st.items) {
      const cell = document.getElementById("target-" + item.nmId);
      if (cell) cell.innerHTML = queueHint(item, st);
    }
  }
  function queueParams(st) {
    return new URLSearchParams({store:st.shop, ids:st.items.map(r=>r.nmId).join(",")});
  }
  async function refreshQueue(st) {
    st.nextPoll = Date.now() + 3500;
    const q = await ui.api("catalog/queue?mode=rows&" + queueParams(st));
    if (scope() === st && location.hash === "#products") showQueue(st,q);
  }
  async function command(action, data={}, expected=scope()) {
    if (scope()!==expected || location.hash!=="#products") throw Error("店铺已切换，请重新打开。");
    const result = await ui.api("catalog/queue", {action,store:expected.shop,...data});
    if (scope()!==expected) return;
    if (document.getElementById("modal")?.open) ui.close();
    ui.toast(result.detail);
    await refreshQueue(expected);
  }
  ui.actions.catFlush = () => command("flush");
  ui.actions.catQueue = async el => {
    const st = scope(), mode = el.dataset.mode || "items", page = Number(el.dataset.page || 1);
    const q = await ui.api("catalog/queue?" + new URLSearchParams({store:st.shop,mode,page}));
    if (scope()!==st || location.hash!=="#products") return;
    const list = q.items.map(row => '<div class="queue-line"><strong>' + e(row.vendor || ("任务 #" + row.job + " · " + row.name)) +
      '</strong> · ' + e(row.nm ? "WB " + row.nm : "规格 " + row.item) + '<div>' + e(targetText(row)) + '</div>' +
      badge(queueNames[row.state] || row.state, row.state==="review" ? "warn" : "accent") +
      (row.due ? ' <span class="tiny">计划 ' + e(timeLabel(row.due)) + '</span>' : "") +
      (row.state==="waiting" ? btn("撤销","catCancel","","compact danger",'data-id="' + row.id + '"') : "") +
      (row.note ? '<div class="tiny">' + e(row.note) + '</div>' : "") + '</div>').join("");
    const nav = (name,p) => btn(name,"catQueue","","compact",'data-mode="' + mode + '" data-page="' + p + '"');
    const initial = mode==="initial", review = mode==="review";
    ui.modal(initial ? "已建卡未入仓" : review ? "待复核商品" : "同步明细",
      '<div id="queueView" data-identity="' + e(st.identity) + '"><div class="row-actions">' +
      (!initial ? btn("重新核查异常商品","catRecheck","","compact") : "") +
      (page>1 ? nav("上一页",page-1) : "") + '第 ' + page + ' 页 · 共 ' + q.total + ' 项' +
      (page*50<q.total ? nav("下一页",page+1) : "") + '</div>' +
      (initial ? '<p class="help">包含等待图片、价格、库存核验及需复核的商品。可在上架记录查看原因并回查。</p>' :
        '<p class="help">仅待同步的修改可撤销。重新核查只读取 WB，未提交或明确被拒绝的修改需要重新确认。</p>') +
      (list || '<p class="help">当前无记录</p>') + '</div>');
  };
  function queueScope() {
    const st = scope();
    if (document.getElementById("queueView")?.dataset.identity !== st.identity) throw Error("店铺已切换。");
    return st;
  }
  ui.actions.catCancel = el => command("cancel",{id:Number(el.dataset.id)},queueScope());
  ui.actions.catRecheck = () => command("recheck",{},queueScope());
  ui.actions.catIntervals = () => {
    const st = scope(), q = st.queue;
    const fields = {price:"普通调价",stock:"普通改库存",create:"新品建卡",initial:"首次入仓"};
    ui.modal("同步时间设置",'<form class="form" data-submit="catSaveIntervals" id="queueView" data-identity="' + e(st.identity) +
      '"><p class="help">适用于本主体全部店铺的新操作。可选 5 至 600 秒，600 秒为 10 分钟。清零和下架优先，遇 WB 限流按返回时间重试。</p><div class="form-grid">' +
      Object.entries(fields).map(([key,label])=>'<label>' + label + '（秒）<input required type="number" min="5" max="600" step="1" name="' +
        key + '" value="' + e(q.settings[key]) + '"></label>').join("") +
      '</div><p class="help">满 50 件提前建卡。首次入仓按同仓 100 个规格提前提交，仍需核实图片、价格和库存。</p>' +
      '<button type="submit" class="btn primary">保存间隔</button></form>');
  };
  ui.actions.catSaveIntervals = form => command("settings",Object.fromEntries(
    ["price","stock","initial","create"].map(k=>[k,Number(form.elements[k].value)])),queueScope());

  const sourceVariants = item => (item.variants || []).filter(v => /^[1-9]\d*$/.test(v.chrtId));
  function purchaseInfo(item) {
    const variants = sourceVariants(item);
    if (!variants.length) return '<span class="tiny">同步 WB 规格后可填写采购资料</span>';
    const sources = variants.map(v => item.purchaseSources[v.chrtId]).filter(Boolean);
    const single = variants.length === 1 && sources[0];
    const preset = single && (single.url || single.spec) ? single : single?.memory;
    const costs = sources.filter(p => p.cost !== undefined && p.cost !== "" && p.cost !== null)
      .map(p => Number(p.cost)).filter(Number.isFinite);
    const low = Math.min(...costs), high = Math.max(...costs);
    const costLabel = !costs.length ? "" : "成本 ¥" + low.toFixed(2) + (low === high ? "" : "–" + high.toFixed(2));
    const status = !sources.length ? "填写采购资料" : variants.length > 1 ? `采购资料 ${sources.length}/${variants.length}` :
      single.hasMemory && !single.url && !single.spec ? "已记忆采购资料" : "编辑采购资料";
    return `<div class="cat-source-info">
      <button type="button" class="text-btn" data-act="catSource" data-nm="${e(item.nmId)}">${e(status)}</button>
      ${preset?.url ? (ui.purchaseLink ? ui.purchaseLink(preset) : "") : ""}
      ${preset?.spec ? `<span title="${e(preset.spec)}">${e(preset.spec)}</span>` : ""}
      ${costLabel ? `<span class="cat-source-cost" title="含国内运费，每笔 WB 订单 · ${costs.length}/${variants.length} 个规格已填写">${e(costLabel)}</span>` : ""}
    </div>`;
  }

  function sourceFields(item, v) {
    const p = item.purchaseSources[v.chrtId] || {};
    const size = v.techSize && v.techSize !== "0" ? v.techSize : "WB 规格";
    const memory = p.memory;
    const barcode = (v.skus || [])[0];
    return `<fieldset class="cat-source-row" data-variant="${e(v.chrtId)}">
      <legend>${e(size)} <span>· ID ${e(v.chrtId)}${barcode ? " · 条码 " + e(barcode) : ""}</span></legend>
      ${p.locked ? '<span class="help">已有 1688 采购记忆。当前账号可填写成本，链接和规格由有 FBS 订单权限的账号修改。</span>' : ""}
      ${memory ? `<div class="cat-source-memory">1688 已记忆　${ui.purchaseLink ? ui.purchaseLink(memory) : e(memory.url)}
        · ${e(memory.spec)}${memory.quantity > 1 ? " · 共 " + e(memory.quantity) + " 件" : ""}</div>` : ""}
      <div class="cat-source-fields">
        <label>采购链接<input name="url" autocomplete="off" maxlength="1500" ${p.locked ? "disabled" : ""} value="${e(p.url || "")}"
          placeholder="1688 商品链接、商品编号或拼多多商品链接"></label>
        <label>采购规格<input name="spec" autocomplete="off" maxlength="150" ${p.locked ? "disabled" : ""} value="${e(p.spec || "")}"
          placeholder="如 黑色 / 90 cm"></label>
        <label>采购成本（含运费，元）<input name="cost" type="number" inputmode="decimal"
          min="0" max="999999999999.99" step="0.01" placeholder="选填，例 18.50" value="${e(p.cost ?? "")}"></label>
      </div>
      ${memory ? `<label class="check"><input type="checkbox" name="overrideMemory"${p.url || p.spec ? " checked" : ""}>
        新订单改用手填链接和规格。只填写成本可保留原 1688 记忆。</label>` : ""}
    </fieldset>`;
  }

  ui.actions.catSource = el => {
    const st = scope();
    const item = st.items.find(i => String(i.nmId) === el.dataset.nm);
    if (st.trash || !item?.purchaseSources) throw Error("请刷新后重新选择在售商品。");
    const variants = sourceVariants(item);
    const writable = variants.filter(v => !item.purchaseSources[v.chrtId]?.locked);
    const form = openEditor("商品采购资料", `<form id="catSourceForm" class="form" data-submit="catSaveSource">
      <div class="cat-source-heading"><strong>${e(item.title || item.vendorCode || "WB 商品")}</strong>
        <div class="help">${e(ui.store().name)} · 货号 ${e(item.vendorCode || "—")} · WB ${e(item.nmId)}</div>
      </div>
      ${writable.length > 1 ? '<div class="cat-source-tools"><span>按 WB 规格分别填写</span>' +
        btn("用首个链接填充空白链接", "catFillSources", "", "compact") + '</div>' : ""}
      <div class="cat-source-rows">${variants.map(v => sourceFields(item, v)).join("")}</div>
      <div class="help">成本填每笔 WB 订单的采购总额，含国内快递费。新 FBS 订单会按规格带出，预填金额用于估算利润，实际成本以付款或飞书回填为准。<br>
        清空对应字段保存即可移除预填值。已同步的订单保持不变。手填规格仅供核对，1688 付款前仍需选择实际规格。</div>
      <div class="row-actions">${btn("取消","close")}
        <button type="submit" class="btn primary">保存采购资料</button></div>
    </form>`);
    editors.get(form).product = item;
  };

  ui.actions.catFillSources = el => {
    editor(el.form);
    const fields = [...el.form.querySelectorAll('fieldset input[name=url]:enabled')];
    const source = fields.find(f => f.value.trim());
    if (!source) throw Error("请先填写一个采购链接。");
    for (const field of fields) if (!field.value.trim()) field.value = source.value.trim();
  };

  ui.actions.catSaveSource = async form => {
    const edit = editor(form);
    if (edit.saving) return;
    const {st, product} = edit;
    const entries = [];
    for (const row of form.querySelectorAll("fieldset:not(:disabled)")) {
      const chrtId = row.dataset.variant;
      const old = product.purchaseSources[chrtId] || {};
      const url = row.querySelector("[name=url]").value.trim();
      const spec = row.querySelector("[name=spec]").value.trim();
      const cost = row.querySelector("[name=cost]").value.trim();
      if (cost && !/^(?:[0-9]{1,12}(?:\.[0-9]{1,2})?|\.[0-9]{1,2})$/.test(cost))
        throw Error("采购成本请填写非负人民币金额，最多保留两位小数。");
      const selectionChanged = url !== (old.url || "") || spec !== (old.spec || "");
      if (!selectionChanged && cost === (old.cost ?? "")) continue;
      const overrideMemory = Boolean(row.querySelector("[name=overrideMemory]")?.checked);
      if (selectionChanged && (url || spec) && old.hasMemory && !overrideMemory)
        throw Error("请勾选确认该规格的新订单改用手填资料。");
      entries.push({chrtId, url, spec, cost, revision: old.revision || "", overrideMemory});
    }
    if (!entries.length) return ui.close();
    edit.saving = true;
    const controls = [...form.querySelectorAll("input:enabled,button:enabled")];
    controls.forEach(node => node.disabled = true);
    try {
      const result = await ui.api("catalog/purchase", {store: st.shop, nmId: product.nmId,
        connectionVersion: ui.store().connection_version, entries});
      if (st !== scope() || edit.view !== viewRequest || location.hash !== "#products") return;
      if (String(result.nmId) !== String(product.nmId) || !result.purchaseSources)
        throw Error("未能确认保存结果，请刷新商品列表后核对。");
      product.purchaseSources = result.purchaseSources;
      const info = document.getElementById("catSource-" + product.nmId);
      if (info) info.innerHTML = purchaseInfo(product);
      if (form.isConnected && document.querySelector("#modalbody form") === form) ui.close();
      ui.toast("采购资料已保存，后续新订单会按规格带出。");
    } finally {
      edit.saving = false;
      controls.forEach(node => node.disabled = false);
    }
  };

  function renderTable(st, readOnly) {
    if (!st.items.length) {
      return empty(
        st.trash ? "回收站暂无商品" : "暂无匹配的线上商品",
        st.search ? "尝试更换货号、标题关键词或清除筛选。" : "请确认店铺令牌包含商品列表权限。",
      );
    }
    const rowsHtml = st.items
      .map((item) => {
        const checked = st.selected.has(String(item.nmId)) ? "checked" : "";
        const priceTxt =
          item.price != null && item.maxPrice != null && item.price !== item.maxPrice
            ? `${fmtMoney(item.price, item.currency)} ~ ${fmtMoney(item.maxPrice, item.currency)}`
            : fmtMoney(item.price, item.currency);
        const discTxt = item.discount != null ? `${e(item.discount)}%` : "—";
        const netTxt = fmtMoney(item.discountedPrice, item.currency);
        const priceState = item.priceChangeState
          ? '<div class="tiny">' + badge(item.priceChangeState, ui.jobTone(item.priceChangeState)) + ' ' + e(item.priceChangeDetail || "") +
            (item.priceChangeState === "价格隔离" ? ' ' + quarantine : '') + '</div>' : '';
        const acts = readOnly
          ? "—"
          : st.trash
            ? btn("恢复上架", "catRowRecover", "", "compact primary", `data-nm="${e(item.nmId)}"`)
            : btn("调价", "catRowPrices", "", "compact", `data-nm="${e(item.nmId)}"`) +
              btn("调库存", "catRowStocks", "", "compact", `data-nm="${e(item.nmId)}"`) +
              btn("下架", "catRowTrash", "", "compact danger", `data-nm="${e(item.nmId)}"`);
        const label = [item.title, item.vendorCode, "WB " + item.nmId].filter(Boolean).join(" · ");
        const zoomImg = ui.productPhoto(item.photo, ui.sid, item.nmId, "thumb", label);
        const detailUrl = productDetailUrl(item.nmId);
        const detailLink = text => detailUrl
          ? `<a href="${detailUrl}" target="_blank" rel="noopener noreferrer" title="${e(text)} · 在新标签页打开 WB 商品详情">${e(text)}</a>`
          : e(text);
        return `<tr>
          <td><input type="checkbox" data-change="catToggleOne" value="${e(item.nmId)}" ${checked} aria-label="选择商品 ${e(item.nmId)}"></td>
          <td><div class="product">${zoomImg}<div>
            <strong class="ellipsis" title="${e(item.title)}">${detailLink(item.title || item.vendorCode || item.nmId || "—")}</strong>
            <span class="tiny mono">货号 ${e(item.vendorCode || "—")} · ${detailLink("WB " + (item.nmId ?? "—"))} · ${(item.variants || []).length} 规格</span>
            ${!st.trash && item.purchaseSources ? `<div id="catSource-${e(item.nmId)}">${purchaseInfo(item)}</div>` : ""}
            <div id="target-${e(item.nmId)}">${queueHint(item,st)}</div>
          </div></div></td>
          <td class="num" title="${e(item.priceAt ? '价格读取时间 ' + timeLabel(item.priceAt) : '尚未读到价格')}">${e(priceTxt)}${item.priceStale ? '<div class="tiny">缓存 ' + e(timeLabel(item.priceAt)) + '</div>' : ''}</td>
          <td class="num">${item.discount != null ? badge(discTxt, item.discount >= 49 ? "good" : "") : "—"}</td>
          <td class="num"><strong>${e(netTxt)}</strong>${priceState}</td>
          <td title="${e(item.stockAt ? '库存回读时间 ' + timeLabel(item.stockAt) : '尚无库存回读时间')}">${stockCellHtml(item, st)}</td>
          <td><div class="row-actions">${acts}</div></td>
        </tr>`;
      })
      .join("");
    return `<div class="table-scroll"><table>
      <thead><tr><th style="width:36px">选</th><th>商品 / 货号 / WB 编号</th><th>原价</th><th>卖家折扣</th><th>折后售价</th><th>仓库库存</th><th>操作</th></tr></thead>
      <tbody>${rowsHtml}</tbody>
    </table></div>`;
  }

  function busyEditing() {
    const form = document.querySelector('form[data-submit="catSearch"]');
    return document.querySelector("dialog[open]") || (form && form.elements.q.value !== state.search) ||
      document.activeElement?.closest('form[data-submit="catJump"],form[data-submit="catSearch"]');
  }

  async function requestReadback(st) {
    if (scope() !== st) return;
    st.needsReadback = true;
    const root = document.getElementById("catContent");
    if (!root) return ui.refresh();
    if (st.reading || root.inert || busyEditing()) return;
    st.reading = true;
    st.needsReadback = false;
    try {
      const html = await catalogHtml(root);
      if (html) root.outerHTML = html;
      else st.needsReadback = true;
    } catch {
      st.needsReadback = true;
      st.readRetry = Date.now() + 15000;
    } finally {
      st.reading = false;
    }
  }

  ui.pages.products = () => catalogHtml();
  async function catalogHtml(root) {
    const request = root ? viewRequest : ++viewRequest;
    const st = scope();
    if (!ui.sid) return ui.chooseShop();
    const s = ui.store();
    const params = new URLSearchParams({
      store: ui.sid,
      search: st.search,
      limit: String(st.pageSize),
      trash: st.trash ? "1" : "0",
    });
    if (st.cursor) params.set("cursor", JSON.stringify(st.cursor));
    if (st.warehouseId) params.set("warehouseId", st.warehouseId);

    const res = await ui.api("catalog?" + params);
    if (request !== viewRequest || st !== scope() || (res.storeId && String(res.storeId) !== String(st.shop))) return "";
    if (root && (!root.isConnected || root.inert || busyEditing() || location.hash !== "#products")) return "";
    st.sync = res.sync || {};
    st.queue = res.queue;
    st.clockOffset = res.serverTime - Date.now() / 1000;
    st.nextPoll = Date.now() + 5000;
    st.pageRetryAt = res.pageRetryAt || 0;
    st.displayedSync = st.sync.synced_at;
    st.displayedCards = st.sync.cards_at;
    if (!root) st.needsReadback = false;
    st.readRetry = 0;
    st.warehouses = res.warehouses || [];
    st.items = res.items || [];
    st.nextCursor = res.cursor || null;
    st.totalMatched = res.totalMatched ?? null;
    st.indexed = Boolean(res.indexed);
    if (st.indexed) {
      st.cursorStack = [];
      st.cursor = res.offset ? {offset: res.offset} : null;
    }
    st.warnings = res.warnings || [];
    // Keep only selections still on the current page.
    const liveIds = new Set(st.items.map((x) => String(x.nmId)));
    for (const id of [...st.selected]) if (!liveIds.has(id)) st.selected.delete(id);

    const readOnlyNote = formalCheck();
    const whOptions =
      `<option value="">全部 FBS 仓库汇总</option>` +
      st.warehouses
        .map(
          (w) =>
            `<option value="${e(w.id)}" ${String(w.id) === String(st.warehouseId) ? "selected" : ""}>${e(w.name)}</option>`,
        )
        .join("");

    const modeTabs = `<div class="tabs" aria-label="线上商品状态">
      <button type="button" class="${!st.trash ? "on" : ""}" data-act="catView" data-trash="0">在售商品</button>
      <button type="button" class="${st.trash ? "on" : ""}" data-act="catView" data-trash="1">回收站商品</button>
    </div>`;

    const limitOpts = [10, 30, 50, 100]
      .map((n) => `<option value="${n}" ${n === st.pageSize ? "selected" : ""}>${n} 条/页</option>`)
      .join("");
    const imgOpts = [
      [40, "小图 40px"],
      [56, "中图 56px"],
      [84, "大图 84px"],
      [112, "特大 112px"],
    ]
      .map(([n, label]) => `<option value="${n}" ${n === st.imgSize ? "selected" : ""}>${label}</option>`)
      .join("");

    const toolbar = `<form class="toolbar" data-submit="catSearch">
      <label class="search-box"><input type="search" name="q" maxlength="120" placeholder="搜索货号前缀（如 AI-12.7）、商品名或 WB 编号" value="${e(st.search)}"></label>
      ${!st.trash ? `<label class="field-inline"><span>查看仓库</span><select name="warehouseId" data-change="catPickWh">${whOptions}</select></label>` : ""}
      <label class="field-inline"><span>每页显示</span><select name="pageSize" aria-label="每页显示数量" data-change="catPickLimit">${limitOpts}</select></label>
      <label class="field-inline"><span>图片缩放</span><select name="imgSize" aria-label="表格图片大小" data-change="catPickImgSize">${imgOpts}</select></label>
      <button class="btn" type="submit">查询</button>
      ${st.search || st.warehouseId ? btn("重置", "catReset", "", "compact") : ""}
    </form>`;

    const notices =
      (readOnlyNote ? `<div class="notice warn">${e(readOnlyNote)}</div>` : "") +
      (st.warnings.length ? `<div class="notice warn">${e(st.warnings.join("；"))}</div>` : "");

    const matchNote = st.totalMatched != null ? `共匹配 ${st.totalMatched} 个商品 · ` : "";
    const current = st.indexed ? 1 + Math.floor((st.cursor?.offset || 0) / st.pageSize) : st.cursorStack.length + 1;
    const pages = st.indexed ? Math.max(1, Math.ceil(st.totalMatched / st.pageSize)) : null;
    const jump = pages
      ? `<form class="history-jump" data-submit="catJump"><label>跳至 <input name="page" type="number" inputmode="numeric" aria-label="跳转页码" min="1" max="${pages}" value="${current}" required> / ${pages} 页</label>
         <button type="submit" class="btn compact">跳转</button></form>`
      : '<span class="meta">全店索引完成后可按页码跳转</span>';
    const pager =
      current > 1 || st.nextCursor || pages > 1
        ? `<div class="pager">
            ${btn("上一页", "catPrev", "", "compact", current > 1 ? "" : "disabled")}
            <span>${matchNote}第 ${current} 页（本页 ${st.items.length} / ${st.pageSize} 条）</span>
            ${btn("下一页", "catNext", "", "compact", st.nextCursor ? "" : "disabled")}
            ${jump}
          </div>`
        : st.totalMatched != null
          ? `<div class="pager"><span>共匹配 ${st.totalMatched} 个商品（本页 ${st.items.length} 条）</span></div>`
          : "";

    const headActions =
      (!st.trash && !readOnlyNote ? btn("全店调价", "catOpenStorePrices", "tag", "primary") : "") +
      btn("同步商品", "catSync", "refresh", "", 'title="立即从 WB 同步本店商品、价格和库存。已浏览店铺每 6 小时自动同步，缓存保留 60 天。"') +
      btn("刷新列表", "catRefresh", "refresh");

    return (
      `<div id="catContent" style="--cat-img:${e(st.imgSize)}px">` +
      heading("线上商品管理", s ? s.name : "", headActions) +
      modeTabs +
      '<div id="catQueueBar">' + queueBar(st) + '</div>' +
      '<div id="catJobResult">' + resultHtml(receipts.get(st.identity)) + '</div>' +
      `<div class="notice" id="catSyncStatus" data-view="${request}" data-store="${e(st.shop)}">${e(syncText(st.sync, res.serverTime))}</div>` +
      notices +
      panel(
        st.trash ? "回收站商品" : "在售商品列表（点击任意图片可放大自由缩放）",
        toolbar + (pages > 1 ? pager : "") + '<div id="catSelection">' + batchBarHtml(st, Boolean(readOnlyNote)) + '</div>' +
          renderTable(st, Boolean(readOnlyNote)) + pager,
      ) +
      `</div>`
    );
  };

  ui.actions.catRefresh = () => ui.refresh();
  ui.actions.catSync = async (el) => {
    const st = scope();
    el.disabled = true;
    try {
      const res = await ui.api("catalog/sync", { store: st.shop });
      if (st.shop !== ui.sid || state !== st) return;
      st.sync = res.sync;
      st.nextPoll = Date.now();
      ui.toast("已安排本店商品同步，可继续浏览。");
    } finally {
      el.disabled = false;
    }
  };

  // The server owns the cooldown. Countdown ticks never call WB.
  setInterval(async () => {
    const node = document.getElementById("catSyncStatus");
    const st = state;
    if (!node || !st?.sync || document.hidden || st.shop !== ui.sid ||
        Number(node.dataset.view) !== viewRequest || document.getElementById("main")?.getAttribute("aria-busy") === "true") return;
    const now = Date.now() / 1000 + st.clockOffset;
    node.textContent = syncText(st.sync, now);
    const clock = document.getElementById("queueClock");
    if (clock) clock.textContent = st.queue?.due ? (st.queue.due>now ?
      "下批约 " + Math.ceil(st.queue.due-now) + " 秒" : "已到提交时间，等待可用额度") : "";
    if (st.statusBusy) return;
    const editing = busyEditing();
    if (!editing && !st.reading && !(Date.now() < st.readRetry) && ((st.pageRetryAt && now >= st.pageRetryAt) ||
        st.displayedSync !== st.sync.synced_at || st.displayedCards !== st.sync.cards_at || st.needsReadback)) {
      st.pageRetryAt = 0;
      st.statusBusy = true;
      try { await requestReadback(st); } finally { st.statusBusy = false; }
      return;
    }
    if (Date.now() < st.nextPoll) return;
    const receipt = [...pendingReceipts.values()].find(r => r.identity === st.identity);
    st.nextPoll = Date.now() + (receipt || st.queue?.total ? 5000 : st.sync.phase === "idle" ? 20000 : 5000);
    st.statusBusy = true;
    try {
      const res = await ui.api("catalog/status?" + queueParams(st));
      if (!node.isConnected || Number(node.dataset.view) !== viewRequest || st.shop !== ui.sid) return;
      st.sync = res.sync;
      if (res.queue) {
        if (st.queue && st.queue.price + st.queue.stock + st.queue.checking >
            res.queue.price + res.queue.stock + res.queue.checking) st.needsReadback = true;
        showQueue(st,res.queue);
      }
      st.clockOffset = res.serverTime - Date.now() / 1000;
      if (receipt && !editing) {
        // Rotate queued jobs so a long price review cannot hide later stock or price receipts.
        pendingReceipts.delete(receipt.id);
        pendingReceipts.set(receipt.id, receipt);
        const update = await ui.api("job?" + new URLSearchParams({id: receipt.id, store: st.shop}));
        if (!node.isConnected || Number(node.dataset.view) !== viewRequest || st.shop !== ui.sid ||
            document.querySelector("dialog[open]")) return;
        if (!awaitingReceipt(update)) pendingReceipts.delete(receipt.id);
        if (receipt.state !== update.state || receipt.detail !== update.detail) {
          Object.assign(receipt, update);
          receipts.set(st.identity, receipt);
          const box = document.getElementById("catJobResult");
          if (box) box.innerHTML = resultHtml(receipt);
          if (update.finished || update.state==="完成") st.needsReadback = true;
        }
      }
    } catch {
      st.nextPoll = Date.now() + 15000;
    } finally {
      st.statusBusy = false;
    }
  }, 1000);
  ui.actions.catPickLimit = (el) => {
    const n = Number(el.value);
    const st = scope();
    st.pageSize = [10, 30, 50, 100].includes(n) ? n : 30;
    localStorage.setItem("wb-desk-cat-limit", String(st.pageSize));
    st.cursor = null;
    st.cursorStack = [];
    st.selected.clear();
    return ui.refresh();
  };
  ui.actions.catPickImgSize = (el) => {
    const n = Number(el.value);
    const st = scope();
    st.imgSize = [40, 56, 84, 112].includes(n) ? n : 56;
    localStorage.setItem("wb-desk-cat-imgsize", String(st.imgSize));
    const wrap = document.querySelector("[style*='--cat-img']");
    if (wrap) wrap.style.setProperty("--cat-img", st.imgSize + "px");
  };
  ui.actions.catView = (el) => {
    const st = scope();
    st.trash = el.dataset.trash === "1";
    st.cursor = null;
    st.cursorStack = [];
    st.selected.clear();
    return ui.refresh();
  };
  ui.actions.catSearch = (form) => {
    const st = scope();
    st.search = form.elements.q.value.trim();
    st.cursor = null;
    st.cursorStack = [];
    st.selected.clear();
    return ui.refresh();
  };
  ui.actions.catPickWh = (el) => {
    const st = scope();
    st.warehouseId = el.value;
    st.selected.clear();
    return ui.refresh();
  };
  ui.actions.catReset = () => {
    const st = scope();
    st.search = "";
    st.warehouseId = "";
    st.cursor = null;
    st.cursorStack = [];
    st.selected.clear();
    return ui.refresh();
  };
  function goToPage(st, page) {
    if (!st.indexed || !Number.isInteger(page) || page < 1 || page > Math.ceil(st.totalMatched / st.pageSize)) {
      throw Error("请填写当前范围内的有效页码。");
    }
    const offset = (page - 1) * st.pageSize;
    if (offset === (st.cursor?.offset || 0)) return;
    st.cursor = offset ? {offset} : null;
    st.selected.clear();
    return ui.refresh();
  }
  ui.actions.catJump = form => goToPage(scope(), Number(form.elements.page.value));
  ui.actions.catPrev = () => {
    const st = scope();
    if (st.indexed) return goToPage(st, Math.floor((st.cursor?.offset || 0) / st.pageSize));
    if (!st.cursorStack.length) return;
    st.cursor = st.cursorStack.pop();
    st.selected.clear();
    return ui.refresh();
  };
  ui.actions.catNext = () => {
    const st = scope();
    if (!st.nextCursor) return;
    if (st.indexed) return goToPage(st, 2 + Math.floor((st.cursor?.offset || 0) / st.pageSize));
    st.cursorStack.push(st.cursor);
    st.cursor = st.nextCursor;
    st.selected.clear();
    return ui.refresh();
  };
  function updateSelection(st) {
    const bar = document.getElementById("catSelection");
    if (!bar) return;
    bar.innerHTML = batchBarHtml(st, Boolean(formalCheck()));
    const all = bar.querySelector('[data-change="catToggleAll"]');
    if (all) all.indeterminate = st.selected.size > 0 && st.selected.size < st.items.length;
    for (const checkbox of document.querySelectorAll('#catContent [data-change="catToggleOne"]')) {
      checkbox.checked = st.selected.has(checkbox.value);
    }
  }
  ui.actions.catToggleAll = (el) => {
    const st = scope();
    st.items.forEach((it) => {
      if (el.checked) st.selected.add(String(it.nmId));
      else st.selected.delete(String(it.nmId));
    });
    updateSelection(st);
  };
  ui.actions.catToggleOne = (el) => {
    const st = scope();
    if (el.checked) st.selected.add(String(el.value));
    else st.selected.delete(String(el.value));
    updateSelection(st);
  };
  ui.actions.catClearSel = () => {
    const st = scope();
    st.selected.clear();
    updateSelection(st);
  };

  function selectSingleAndRun(el, fn) {
    const st = scope();
    st.selected.clear();
    st.selected.add(String(el.dataset.nm));
    updateSelection(st);
    return fn();
  }

  function calcPricePlan(items, priceMode, priceVal, discMode, discVal) {
    return items.map((it) => {
      const oldP = it.price != null && it.price !== "" ? Number(it.price) : null;
      const oldD = it.discount != null && it.discount !== "" ? Number(it.discount) : null;
      const relative = ["delta", "pct"].includes(priceMode);
      const currency = it.currency || "";
      let newP = oldP;
      if (priceMode === "fixed" && priceVal !== "") newP = Number(priceVal);
      else if (priceMode === "delta" && oldP != null && priceVal !== "") newP = Math.round(oldP + Number(priceVal));
      else if (priceMode === "pct" && oldP != null && priceVal !== "")
        newP = Math.round(oldP * (1 + Number(priceVal) / 100));

      let newD = oldD;
      if (discMode === "fixed" && discVal !== "") newD = Number(discVal);

      const validP = priceMode === "keep" || (priceVal !== "" && /^[A-Z]{3}$/.test(currency) &&
        (!relative || (!it.priceStale && oldP != null && it.maxPrice != null && Number(it.maxPrice) === oldP)) &&
        Number.isInteger(newP) && newP >= 1 && newP <= 9999999);
      const validD = discMode === "keep" || (discVal !== "" && Number.isInteger(newD) && newD >= 0 && newD <= 99);
      const net = newP != null && newD != null ? newP * (100 - newD) / 100 : null;
      return {
        nmId: it.nmId,
        vendorCode: it.vendorCode,
        currency, oldMax: it.maxPrice,
        oldP,
        newP: priceMode === "keep" ? null : newP,
        oldD,
        newD: discMode === "keep" ? null : newD,
        net,
        valid: validP && validD && (priceMode !== "keep" || discMode !== "keep"),
      };
    });
  }

  function refreshPricePreview() {
    const form = document.getElementById("catPriceForm");
    if (!form) return;
    const items = editor(form).items;
    const pMode = form.elements.priceMode.value;
    const pVal = form.elements.priceVal.value.trim();
    const dMode = form.elements.discMode.value;
    const dVal = form.elements.discVal.value.trim();
    form.elements.priceVal.disabled = pMode === "keep";
    form.elements.discVal.disabled = dMode === "keep";
    form.elements.priceVal.required = pMode !== "keep";
    form.elements.discVal.required = dMode !== "keep";
    form.elements.priceVal.step = pMode === "pct" ? "any" : "1";
    const plan = calcPricePlan(items, pMode, pVal, dMode, dVal);
    document.getElementById("catPricePreview").innerHTML = plan
      .slice(0, 30)
      .map(
        (r) =>
          `<tr><td><strong>${e(r.vendorCode || r.nmId)}</strong><span class="tiny mono">WB ${e(r.nmId)}</span></td><td>${e(fmtMoney(r.oldP, r.currency))}${r.oldMax != null && r.oldP !== r.oldMax ? " ~ " + e(fmtMoney(r.oldMax, r.currency)) : ""} → <b>${r.newP != null ? e(fmtMoney(r.newP, r.currency)) : "不改"}</b></td><td>${r.oldD == null ? "—" : e(r.oldD) + "%"} → <b>${r.newD != null ? e(r.newD) + "%" : "不改"}</b></td><td>${r.valid ? e(fmtMoney(r.net, r.currency)) : "—"}</td></tr>`,
      )
      .join("");
  }

  function openPriceModal() {
    const items = selectedItems(scope());
    if (!items.length) throw Error("请先勾选需要调价的商品。");
    openEditor(
      `批量调价（已选 ${items.length} 个商品）`,
      `<form id="catPriceForm" class="form" data-submit="catSubmitPrices">
        <div class="grid-2">
          <label>原价调整方式<select name="priceMode" data-change="catRecalcPrices">
            <option value="keep">保持原价不变</option>
            <option value="fixed">统一设为固定原价（商品币种）</option>
            <option value="delta">现原价增减金额（商品币种，降价填负数）</option>
            <option value="pct">现原价按百分比调整（±%，如 10 或 -15）</option>
          </select></label>
          <label>原价数值<input name="priceVal" type="number" step="1" placeholder="输入金额或百分比" data-change="catRecalcPrices"></label>
        </div>
        <div class="grid-2">
          <label>折扣调整方式<select name="discMode" data-change="catRecalcPrices">
            <option value="keep">保持现折扣不变</option>
            <option value="fixed">统一设为卖家折扣（%）</option>
          </select></label>
          <label>目标折扣（0-99%）<input name="discVal" type="number" min="0" max="99" step="1" placeholder="例如 49" data-change="catRecalcPrices"></label>
        </div>
        <p class="help">确认后加入本店调价队列，通常在 ${e(scope().queue?.settings.price ?? 120)} 秒内合并提交，满 100 件提前发送。大幅调价可能触发 WB 价格隔离。</p>
        <div class="table-scroll" style="max-height:240px"><table><thead><tr><th>货号 / WB</th><th>原价变化</th><th>折扣变化</th><th>预计折后价</th></tr></thead><tbody id="catPricePreview"></tbody></table></div>
        <div class="row-actions">${btn("取消", "close")}<button class="btn primary" type="submit">确认提交批量调价</button></div>
      </form>`,
    );
    const form = document.getElementById("catPriceForm");
    form.addEventListener("input", refreshPricePreview);
    refreshPricePreview();
  }

  ui.actions.catOpenPrices = openPriceModal;
  ui.actions.catRowPrices = (el) => selectSingleAndRun(el, openPriceModal);
  ui.actions.catRecalcPrices = refreshPricePreview;
  ui.actions.catSubmitPrices = async (form) => {
    const items = editor(form).items;
    const pMode = form.elements.priceMode.value;
    const pVal = form.elements.priceVal.value.trim();
    const dMode = form.elements.discMode.value;
    const dVal = form.elements.discVal.value.trim();
    if (pMode === "keep" && dMode === "keep") throw Error("请至少选择修改原价或修改折扣。");
    if (["pct", "delta"].includes(pMode) && items.some(it => it.priceStale || it.price == null)) {
      throw Error("相对调价需要当前原价，请等价格读取成功后再提交。");
    }
    if (["pct", "delta"].includes(pMode) && items.some(it => it.maxPrice == null || Number(it.maxPrice) !== Number(it.price))) {
      throw Error("相对调价需要各规格原价一致，请核对各规格当前价。");
    }
    if (pMode !== "keep" && items.some(it => !/^[A-Z]{3}$/.test(it.currency || ""))) throw Error("请同步商品价格，核实币种后再调原价。");
    if (["fixed", "delta"].includes(pMode) && new Set(items.map(it => it.currency)).size !== 1) throw Error("请按相同币种分批调整金额。");
    if ((pMode !== "keep" && !pVal) || (dMode !== "keep" && !dVal)) throw Error("请填写所选调整方式的目标数值。");
    const plan = calcPricePlan(items, pMode, pVal, dMode, dVal);
    if (plan.some((r) => !r.valid)) throw Error("存在无效的目标价格或折扣（原价须 >= 1，折扣须 0-99）。");
    const payload = plan.map((r) => {
      const row = { nmId: r.nmId };
      if (r.newP != null) row.price = r.newP;
      if (r.newP != null) row.currency = r.currency;
      if (["pct", "delta"].includes(pMode)) {
        row.expectedPrice = r.oldP;
        row.expectedMaxPrice = r.oldMax;
      }
      if (r.newD != null) row.discount = r.newD;
      return row;
    });
    await submitCatalog(form, "catalog/prices", {items: payload});
  };

  function buildStockRows(items, whId, mode, val) {
    const rows = [];
    for (const it of items) {
      for (const v of it.variants || []) {
        if (!v.chrtId) continue;
        const cur = v.stocks?.[whId] ?? null;
        let next = null;
        if (mode === "fixed" && val !== "") next = Number(val);
        else if (mode === "delta" && val !== "" && cur !== null) next = Number(cur) + Number(val);
        rows.push({
          nmId: it.nmId,
          vendorCode: it.vendorCode,
          chrtId: v.chrtId,
          techSize: v.techSize || "均码",
          cur,
          next,
        });
      }
    }
    return rows;
  }

  function refreshStockPreview() {
    const form = document.getElementById("catStockForm");
    if (!form) return;
    const items = editor(form).items;
    const whId = form.elements.warehouseId.value;
    const mode = form.elements.stockMode.value;
    const val = form.elements.stockVal.value.trim();
    form.elements.stockVal.disabled = mode === "per_sku";
    const rows = buildStockRows(items, whId, mode, val);
    document.getElementById("catStockPreview").innerHTML = rows
      .slice(0, mode === "per_sku" ? rows.length : 60)
      .map(
        (r) =>
          `<tr><td><strong>${e(r.vendorCode || r.nmId)}</strong><span class="tiny mono">规格 ${e(r.techSize)} (${e(r.chrtId)})</span></td><td class="num">${e(r.cur ?? "—")}</td><td class="num">${
            mode === "per_sku"
              ? `<input type="number" min="0" max="100000" step="1" name="sku_${e(r.chrtId)}" aria-label="规格 ${e(r.chrtId)} 的目标库存" placeholder="留空不改" style="width:90px">`
              : `<b>${e(r.next ?? "—")}</b>`
          }</td></tr>`,
      )
      .join("");
  }

  function openStockModal() {
    const st = scope();
    const items = selectedItems(st);
    if (!items.length) throw Error("请先勾选需要调整库存的商品。");
    if (!st.warehouses.length) throw Error("该店铺暂无可用的 FBS 仓库。");
    const defaultWh = st.warehouseId || String(st.warehouses[0].id);
    const defaultMode = items.length === 1 ? "per_sku" : "fixed";
    const whOpts = st.warehouses
      .map((w) => `<option value="${e(w.id)}" ${String(w.id) === String(defaultWh) ? "selected" : ""}>${e(w.name)}</option>`)
      .join("");
    openEditor(
      `批量调整仓库库存（已选 ${items.length} 个商品）`,
      `<form id="catStockForm" class="form" data-submit="catSubmitStocks">
        <label>目标 FBS 仓库<select name="warehouseId" required data-change="catRecalcStocks">${whOpts}</select></label>
        <div class="grid-2">
          <label>调整方式<select name="stockMode" data-change="catRecalcStocks">
            <option value="fixed" ${defaultMode === "fixed" ? "selected" : ""}>统一设为固定库存</option>
            <option value="delta">在当前仓库存基础上增减（±数量）</option>
            <option value="per_sku" ${defaultMode === "per_sku" ? "selected" : ""}>按规格单独填写</option>
          </select></label>
          <label>库存目标或增减量<input name="stockVal" type="number" step="1" placeholder="如 50 或 -5" data-change="catRecalcStocks"></label>
        </div>
        <div class="table-scroll" style="max-height:260px"><table><thead><tr><th>货号 / 规格</th><th>该仓现库存</th><th>目标库存</th></tr></thead><tbody id="catStockPreview"></tbody></table></div>
        <p class="help">同仓库存通常在 ${e(st.queue?.settings.stock ?? 30)} 秒内合并提交，满 100 个规格提前发送。清零优先处理。排队期间库存变化会暂停补货并提示复核。</p>
        <div class="row-actions">${btn("取消", "close")}<button class="btn primary" type="submit">确认更新仓库库存</button></div>
      </form>`,
    );
    const form = document.getElementById("catStockForm");
    form.addEventListener("input", () => {
      if (form.elements.stockMode.value !== "per_sku") refreshStockPreview();
    });
    refreshStockPreview();
  }

  ui.actions.catOpenStocks = openStockModal;
  ui.actions.catRowStocks = (el) => selectSingleAndRun(el, openStockModal);
  ui.actions.catRecalcStocks = refreshStockPreview;
  ui.actions.catSubmitStocks = async (form) => {
    const items = editor(form).items;
    const whId = Number(form.elements.warehouseId.value);
    const mode = form.elements.stockMode.value;
    const val = form.elements.stockVal.value.trim();
    if (mode !== "per_sku" && val === "") throw Error("请填写库存目标数值或增减量。");
    const rows = buildStockRows(items, String(whId), mode, val);
    const updates = [];
    for (const r of rows) {
      let amt = r.next;
      if (mode === "per_sku") {
        const inp = form.elements["sku_" + r.chrtId];
        if (!inp || inp.value.trim() === "") continue;
        amt = Number(inp.value);
      }
      if (mode === "delta" && r.cur == null) throw Error("该仓有规格的库存尚未读到。请在列表选择目标仓库并刷新后再增减。");
      if (!Number.isInteger(amt) || amt < 0 || amt > 100000) {
        throw Error("所有规格的目标库存须为 0 至 100,000 的整数。");
      }
      updates.push(mode === "delta" ? {chrtId: r.chrtId, amount: amt, expectedAmount: r.cur} : {chrtId: r.chrtId, amount: amt});
    }
    if (!updates.length) throw Error("请为至少一个有效规格填写目标库存。");
    const extra = scope().queue ? {products:Object.fromEntries(rows.map(r=>[r.chrtId,r.nmId])),
      baseline:Object.fromEntries(rows.map(r=>[r.chrtId,r.cur]))} : {};
    await submitCatalog(form, "catalog/stocks", {warehouseId: whId, updates,...extra});
  };

  function openTrashModal() {
    const items = selectedItems(scope());
    if (!items.length) throw Error("请先勾选需要下架删除的商品。");
    const summary = items
      .slice(0, 12)
      .map((it) => `<li><span class="mono">${e(it.vendorCode || it.nmId)}</span>（WB ${e(it.nmId)}）</li>`)
      .join("");
    openEditor(
      `批量下架并移入回收站（${items.length} 个商品）`,
      `<form class="form" data-submit="catSubmitTrash">
        <div class="notice error">将在 <strong>${e(ui.store().name)}</strong> 把以下商品移入 WB 回收站（若要彻底永久删除，请在 WB 卖家后台回收站中确认）：</div>
        <ul style="margin:0;padding-left:18px;font-size:12px;max-height:150px;overflow:auto">${summary}${items.length > 12 ? `<li>…共 ${items.length} 个商品</li>` : ""}</ul>
        <label class="check"><input type="checkbox" name="zeroStocks" data-change="catTrashStockMode" checked><span>移入回收站前自动清零全部 FBS 仓库库存</span></label>
        <label class="check"><input type="checkbox" name="allowUnlisted"><span>若 WB 连续未返回某个仓库规格，允许跳过该规格继续下架。此前读到有库存的规格仍须确认清零。</span></label>
        <label>请输入选中的商品数量 <strong>${items.length}</strong> 以确认下架<input name="confirm" required inputmode="numeric" autocomplete="off" placeholder="输入 ${items.length}"></label>
        <div class="row-actions">${btn("取消", "close")}<button class="btn danger" type="submit">确认下架并移入回收站</button></div>
      </form>`,
    );
  }

  ui.actions.catOpenTrash = openTrashModal;
  ui.actions.catTrashStockMode = (el) => {
    const allow = el.form.elements.allowUnlisted;
    allow.disabled = !el.checked;
    if (allow.disabled) allow.checked = false;
  };
  ui.actions.catRowTrash = (el) => selectSingleAndRun(el, openTrashModal);
  ui.actions.catSubmitTrash = async (form) => {
    const items = editor(form).items;
    const nmIds = items.map((x) => x.nmId);
    const confirm = form.elements.confirm.value.trim();
    if (confirm !== String(nmIds.length)) throw Error(`请输入正确的商品数量（${nmIds.length}）以确认操作。`);
    await submitCatalog(form, "catalog/trash", {
      nmIds,
      zeroStocks: form.elements.zeroStocks.checked,
      allowUnlisted: form.elements.zeroStocks.checked && form.elements.allowUnlisted.checked,
      confirm,
    });
  };

  function openRecoverModal() {
    const items = selectedItems(scope());
    if (!items.length) throw Error("请先勾选要恢复上架的商品。");
    openEditor(
      `批量从回收站恢复上架（${items.length} 个商品）`,
      `<form class="form" data-submit="catSubmitRecover">
        <p>确认将所选 ${items.length} 个商品从回收站恢复到在售列表吗？恢复后请检查并补充各仓库库存。</p>
        <div class="row-actions">${btn("取消", "close")}<button class="btn primary" type="submit">确认恢复上架</button></div>
      </form>`,
    );
  }

  ui.actions.catOpenRecover = openRecoverModal;
  ui.actions.catRowRecover = (el) => selectSingleAndRun(el, openRecoverModal);
  ui.actions.catSubmitRecover = async (form) => {
    const items = editor(form).items;
    await submitCatalog(form, "catalog/recover", {nmIds: items.map((x) => x.nmId)});
  };

  ui.actions.catOpenStorePrices = () => {
    const s = ui.store();
    if (!s) throw Error("请先选择目标店铺。");
    const form = openEditor(
      `全店调价 · ${s.name}`,
      `<form id="catStorePriceForm" class="form" data-submit="catSubmitStorePrices">
        <p class="notice warn">此操作将扫描并调整 <strong>${e(s.name)}</strong> 全店商品价格或折扣（或按货号/WB编号关键词过滤范围）。请先点击「试算影响范围」核对后再提交。</p>
        <label>货号 / WB 编号范围（留空表示全店全部商品）<input name="search" maxlength="120" placeholder="例如 AI-12. 或留空调全店" value="${e(scope().search)}"></label>
        <div class="grid-2">
          <label>原价调整方式<select name="priceMode" data-change="catStoreModeSync">
            <option value="keep">保持原价不变</option>
            <option value="pct">现原价按百分比调整（±%，如 10 或 -10）</option>
            <option value="delta">现原价增减固定金额（商品币种）</option>
            <option value="fixed">全店统一设为固定原价（商品币种）</option>
          </select></label>
          <label>原价数值<input name="priceVal" type="number" step="1" placeholder="金额或百分比" disabled></label>
        </div>
        <div class="grid-2">
          <label>折扣调整方式<select name="discMode" data-change="catStoreModeSync">
            <option value="keep">保持现折扣不变</option>
            <option value="fixed">统一设为指定折扣（0-99%）</option>
            <option value="delta">现折扣增减百分点（±%）</option>
          </select></label>
          <label>折扣数值<input name="discVal" type="number" step="1" placeholder="例如 49 或 -5" disabled></label>
        </div>
        <div class="row-actions">${btn("第一步：试算预览", "catPreviewStorePrices", "search", "compact primary")}</div>
        <div id="catStorePreviewBox"></div>
        <label>输入 <strong>确认全店调价</strong> 以执行<input name="confirm" required autocomplete="off" placeholder="确认全店调价"></label>
        <div class="row-actions">${btn("取消", "close")}<button class="btn danger" type="submit" disabled>第二步：确认提交全店调价</button></div>
      </form>`,
    );
    form.addEventListener("input", (event) => {
      if (event.target.name === "confirm") return;
      editors.get(form).previewKey = null;
      form.querySelector("button[type=submit]").disabled = true;
      form.querySelector("#catStorePreviewBox").textContent = "";
    });
  };
  ui.actions.catStoreModeSync = (el) => {
    const form = el.form;
    form.elements.priceVal.disabled = form.elements.priceMode.value === "keep";
    form.elements.discVal.disabled = form.elements.discMode.value === "keep";
    form.elements.priceVal.step = form.elements.priceMode.value === "pct" ? "any" : "1";
  };
  function storePriceRule(form) {
    return {search: form.elements.search.value.trim(), priceMode: form.elements.priceMode.value,
      priceVal: form.elements.priceVal.disabled ? "" : form.elements.priceVal.value.trim(),
      discMode: form.elements.discMode.value, discVal: form.elements.discVal.disabled ? "" : form.elements.discVal.value.trim()};
  }
  ui.actions.catPreviewStorePrices = async (el) => {
    const form = el.closest("form");
    const edit = editor(form);
    const rule = storePriceRule(form);
    const key = JSON.stringify(rule);
    edit.previewKey = null;
    form.querySelector("button[type=submit]").disabled = true;
    const res = await ui.api("catalog/store-prices-preview", {store: edit.st.shop, ...rule});
    if (!form.isConnected || !document.getElementById("modal")?.open || edit.st !== scope() ||
        key !== JSON.stringify(storePriceRule(form)) || edit.view !== viewRequest) return;
    const rows = (res.preview || [])
      .map(
        (r) =>
          `<tr><td><strong>${e(r.vendorCode || r.nmId)}</strong><span class="tiny mono">WB ${e(r.nmId)}</span></td><td>${e(fmtMoney(r.oldPrice, r.currency))}${r.oldMaxPrice != null && r.oldMaxPrice !== r.oldPrice ? " ~ " + e(fmtMoney(r.oldMaxPrice, r.currency)) : ""} → <b>${r.newPrice != null ? e(fmtMoney(r.newPrice, r.currency)) : "不改"}</b></td><td>${r.oldDiscount != null ? e(r.oldDiscount) + "%" : "—"} → <b>${r.newDiscount != null ? e(r.newDiscount) + "%" : "不改"}</b></td><td>${e(fmtMoney(r.estimatedNet, r.currency))}</td></tr>`,
      )
      .join("");
    form.querySelector("#catStorePreviewBox").innerHTML =
      `<div class="notice">全店共扫描 <strong>${e(res.scanned)}</strong> 个商品 · 匹配范围 <strong>${e(res.matched)}</strong> 个 · 预计更新 <strong>${e(res.changedCount)}</strong> 个（跳过无变化 ${e(res.skipped)} 个）</div>` +
      (rows
        ? `<div class="table-scroll" style="max-height:200px"><table><thead><tr><th>货号 / WB</th><th>原价变化</th><th>折扣变化</th><th>预计折后价</th></tr></thead><tbody>${rows}</tbody></table></div>`
        : '<p class="meta">当前范围没有需要调整价格或折扣的商品。</p>');
    edit.previewKey = res.changedCount > 0 ? key : null;
    edit.previewToken = res.previewKey;
    form.querySelector("button[type=submit]").disabled = !edit.previewKey;
  };
  ui.actions.catSubmitStorePrices = async (form) => {
    const edit = editor(form);
    const rule = storePriceRule(form);
    if (edit.previewKey !== JSON.stringify(rule)) throw Error("请先针对当前调价规则试算影响范围。");
    if (form.elements.confirm.value.trim() !== "确认全店调价") throw Error("请输入“确认全店调价”。");
    await submitCatalog(form, "catalog/store-prices", {...rule, previewKey: edit.previewToken, confirm: "确认全店调价"});
  };
})();
