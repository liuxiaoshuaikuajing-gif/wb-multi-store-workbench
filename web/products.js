(() => {
  "use strict";
  const { e, btn, heading, panel, empty, badge } = ui;
  let state = null;
  let viewRequest = 0;
  const timeLabel = (value) => new Date(value * 1000).toLocaleString("zh-CN", {
    timeZone: "Asia/Shanghai", hour12: false,
  });

  function syncText(sync, now) {
    const parts = [];
    if (sync.retry_at > now) parts.push(`WB 价格限流，${Math.ceil(sync.retry_at - now)} 秒后自动重试`);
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
    if (!state || state.shop !== ui.sid) {
      state = {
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

  function fmtMoney(v) {
    return v == null || v === "" ? "—" : "¥" + Number(v).toLocaleString("zh-CN", { maximumFractionDigits: 2 });
  }

  function productDetailUrl(nmId) {
    const id = typeof nmId === "string" ? nmId.trim() : Number.isSafeInteger(nmId) ? String(nmId) : "";
    return /^[1-9]\d*$/.test(id) && Number.isSafeInteger(Number(id))
      ? "https://www.wildberries.ru/catalog/" + id + "/detail.aspx"
      : "";
  }

  function stockCellHtml(item, st) {
    if (st.trash) return '<span class="meta">回收站中</span>';
    if (st.warehouseId) {
      return `<strong>${e(item.stocks?.[st.warehouseId] ?? "—")}</strong>`;
    }
    const whMap = Object.fromEntries((st.warehouses || []).map((w) => [String(w.id), w.name]));
    const parts = Object.entries(item.stocks || {})
      .map(([wid, amt]) => `<span class="tiny">${e(whMap[wid] || wid)}：${e(amt ?? "—")}</span>`)
      .join("");
    return `<strong>${e(item.totalStock ?? "—")}</strong>` + (parts ? `<div>${parts}</div>` : "");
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
            ? `${fmtMoney(item.price)} ~ ${fmtMoney(item.maxPrice)}`
            : fmtMoney(item.price);
        const discTxt = item.discount != null ? `${e(item.discount)}%` : "—";
        const netTxt = fmtMoney(item.discountedPrice);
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
          </div></div></td>
          <td class="num" title="${e(item.priceAt ? '价格读取时间 ' + timeLabel(item.priceAt) : '尚未读到价格')}">${e(priceTxt)}${item.priceStale ? '<div class="tiny">缓存 ' + e(timeLabel(item.priceAt)) + '</div>' : ''}</td>
          <td class="num">${item.discount != null ? badge(discTxt, item.discount >= 49 ? "good" : "") : "—"}</td>
          <td class="num"><strong>${e(netTxt)}</strong></td>
          <td>${stockCellHtml(item, st)}</td>
          <td><div class="row-actions">${acts}</div></td>
        </tr>`;
      })
      .join("");
    return `<div class="table-scroll"><table>
      <thead><tr><th style="width:36px">选</th><th>商品 / 货号 / WB 编号</th><th>原价</th><th>卖家折扣</th><th>折后售价</th><th>仓库库存</th><th>操作</th></tr></thead>
      <tbody>${rowsHtml}</tbody>
    </table></div>`;
  }

  ui.pages.products = async () => {
    const request = ++viewRequest;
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
    if (request !== viewRequest || st.shop !== ui.sid) return "";
    st.sync = res.sync || {};
    st.clockOffset = res.serverTime - Date.now() / 1000;
    st.nextPoll = Date.now() + 5000;
    st.pageRetryAt = res.pageRetryAt || 0;
    st.displayedSync = st.sync.synced_at;
    st.displayedCards = st.sync.cards_at;
    st.warehouses = res.warehouses || [];
    st.items = res.items || [];
    st.nextCursor = res.cursor || null;
    st.totalMatched = res.totalMatched ?? null;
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
    const pager =
      st.cursorStack.length || st.nextCursor
        ? `<div class="pager">
            ${btn("上一页", "catPrev", "", "compact", st.cursorStack.length ? "" : "disabled")}
            <span>${matchNote}第 ${1 + st.cursorStack.length} 页（本页 ${st.items.length} / ${st.pageSize} 条）</span>
            ${btn("下一页", "catNext", "", "compact", st.nextCursor ? "" : "disabled")}
          </div>`
        : st.totalMatched != null
          ? `<div class="pager"><span>共匹配 ${st.totalMatched} 个商品（本页 ${st.items.length} 条）</span></div>`
          : "";

    const headActions =
      (!st.trash && !readOnlyNote ? btn("全店调价", "catOpenStorePrices", "tag", "primary") : "") +
      btn("同步商品", "catSync", "refresh", "", 'title="立即从 WB 同步本店商品、价格和库存。已浏览店铺每 6 小时自动同步，缓存保留 60 天。"') +
      btn("刷新列表", "catRefresh", "refresh");

    return (
      `<div style="--cat-img:${e(st.imgSize)}px">` +
      heading("线上商品管理", s ? s.name : "", headActions) +
      modeTabs +
      `<div class="notice" id="catSyncStatus" data-view="${request}">${e(syncText(st.sync, res.serverTime))}</div>` +
      notices +
      panel(
        st.trash ? "回收站商品" : "在售商品列表（点击任意图片可放大自由缩放）",
        toolbar + batchBarHtml(st, Boolean(readOnlyNote)) + renderTable(st, Boolean(readOnlyNote)) + pager,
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
    if (st.statusBusy) return;
    const form = document.querySelector('form[data-submit="catSearch"]');
    const editing = document.querySelector("dialog[open]") || (form && form.elements.q.value !== st.search);
    if (!editing && ((st.pageRetryAt && now >= st.pageRetryAt) ||
        st.displayedSync !== st.sync.synced_at || st.displayedCards !== st.sync.cards_at)) {
      st.pageRetryAt = 0;
      st.statusBusy = true;
      try { await ui.refresh(); } finally { st.statusBusy = false; }
      return;
    }
    if (Date.now() < st.nextPoll) return;
    st.nextPoll = Date.now() + (st.sync.phase === "idle" ? 60000 : 5000);
    st.statusBusy = true;
    try {
      const res = await ui.api("catalog/status?store=" + encodeURIComponent(st.shop));
      if (!node.isConnected || Number(node.dataset.view) !== viewRequest || st.shop !== ui.sid) return;
      st.sync = res.sync;
      st.clockOffset = res.serverTime - Date.now() / 1000;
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
  ui.actions.catPrev = () => {
    const st = scope();
    if (!st.cursorStack.length) return;
    st.cursor = st.cursorStack.pop();
    st.selected.clear();
    return ui.refresh();
  };
  ui.actions.catNext = () => {
    const st = scope();
    if (!st.nextCursor) return;
    st.cursorStack.push(st.cursor);
    st.cursor = st.nextCursor;
    st.selected.clear();
    return ui.refresh();
  };
  ui.actions.catToggleAll = (el) => {
    const st = scope();
    st.items.forEach((it) => {
      if (el.checked) st.selected.add(String(it.nmId));
      else st.selected.delete(String(it.nmId));
    });
    return ui.refresh();
  };
  ui.actions.catToggleOne = (el) => {
    const st = scope();
    if (el.checked) st.selected.add(String(el.value));
    else st.selected.delete(String(el.value));
    return ui.refresh();
  };
  ui.actions.catClearSel = () => {
    scope().selected.clear();
    return ui.refresh();
  };

  function selectSingleAndRun(el, fn) {
    const st = scope();
    st.selected.clear();
    st.selected.add(String(el.dataset.nm));
    return fn();
  }

  function calcPricePlan(items, priceMode, priceVal, discMode, discVal) {
    return items.map((it) => {
      const oldP = it.price != null ? Number(it.price) : null;
      const oldD = it.discount != null ? Number(it.discount) : 0;
      let newP = oldP;
      if (priceMode === "fixed" && priceVal !== "") newP = Math.round(Number(priceVal));
      else if (priceMode === "delta" && oldP != null && priceVal !== "") newP = Math.round(oldP + Number(priceVal));
      else if (priceMode === "pct" && oldP != null && priceVal !== "")
        newP = Math.round(oldP * (1 + Number(priceVal) / 100));

      let newD = oldD;
      if (discMode === "fixed" && discVal !== "") newD = Math.round(Number(discVal));

      const validP = priceMode === "keep" || (newP != null && Number.isFinite(newP) && newP >= 1 && newP <= 9999999);
      const validD = discMode === "keep" || (Number.isInteger(newD) && newD >= 0 && newD <= 99);
      const net = newP != null ? ((newP * (100 - newD)) / 100).toFixed(2) : "—";
      return {
        nmId: it.nmId,
        vendorCode: it.vendorCode,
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
    const items = selectedItems(scope());
    const pMode = form.elements.priceMode.value;
    const pVal = form.elements.priceVal.value.trim();
    const dMode = form.elements.discMode.value;
    const dVal = form.elements.discVal.value.trim();
    form.elements.priceVal.disabled = pMode === "keep";
    form.elements.discVal.disabled = dMode === "keep";
    const plan = calcPricePlan(items, pMode, pVal, dMode, dVal);
    document.getElementById("catPricePreview").innerHTML = plan
      .slice(0, 30)
      .map(
        (r) =>
          `<tr><td><strong>${e(r.vendorCode || r.nmId)}</strong><span class="tiny mono">WB ${e(r.nmId)}</span></td><td>${fmtMoney(r.oldP)} → <b>${r.newP != null ? fmtMoney(r.newP) : "不改"}</b></td><td>${e(r.oldD)}% → <b>${r.newD != null ? e(r.newD) + "%" : "不改"}</b></td><td>${r.valid ? "¥" + e(r.net) : badge("参数无效", "bad")}</td></tr>`,
      )
      .join("");
  }

  function openPriceModal() {
    const items = selectedItems(scope());
    if (!items.length) throw Error("请先勾选需要调价的商品。");
    ui.modal(
      `批量调价（已选 ${items.length} 个商品）`,
      `<form id="catPriceForm" class="form" data-submit="catSubmitPrices">
        <div class="grid-2">
          <label>原价调整方式<select name="priceMode" data-change="catRecalcPrices">
            <option value="keep">保持原价不变</option>
            <option value="fixed">统一设为固定原价（¥）</option>
            <option value="delta">现原价增减金额（±¥，降价写负数）</option>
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
        <p class="help">提交后将通过 WB 价格接口批量下发，注意较大幅度调价可能触发 WB 价格审查。</p>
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
    const items = selectedItems(scope());
    const pMode = form.elements.priceMode.value;
    const pVal = form.elements.priceVal.value.trim();
    const dMode = form.elements.discMode.value;
    const dVal = form.elements.discVal.value.trim();
    if (pMode === "keep" && dMode === "keep") throw Error("请至少选择修改原价或修改折扣。");
    if (["pct", "delta"].includes(pMode) && items.some(it => it.priceStale || it.price == null)) {
      throw Error("相对调价需要当前原价，请等价格读取成功后再提交。");
    }
    const plan = calcPricePlan(items, pMode, pVal, dMode, dVal);
    if (plan.some((r) => !r.valid)) throw Error("存在无效的目标价格或折扣（原价须 >= 1，折扣须 0-99）。");
    const payload = plan.map((r) => {
      const row = { nmId: r.nmId };
      if (r.newP != null) row.price = r.newP;
      if (r.newD != null) row.discount = r.newD;
      return row;
    });
    const job = await ui.api("catalog/prices", { store: ui.sid, items: payload });
    ui.close();
    await ui.watch(job);
    await ui.refresh();
  };

  function buildStockRows(items, whId, mode, val) {
    const rows = [];
    for (const it of items) {
      for (const v of it.variants || []) {
        if (!v.chrtId) continue;
        const cur = v.stocks?.[whId] ?? null;
        let next = cur;
        if (mode === "fixed" && val !== "") next = Math.max(0, Math.round(Number(val)));
        else if (mode === "delta" && val !== "" && cur !== null) next = Math.max(0, Math.round(cur + Number(val)));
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
    const st = scope();
    const items = selectedItems(st);
    const whId = form.elements.warehouseId.value;
    const mode = form.elements.stockMode.value;
    const val = form.elements.stockVal.value.trim();
    form.elements.stockVal.disabled = mode === "per_sku";
    const rows = buildStockRows(items, whId, mode, val);
    document.getElementById("catStockPreview").innerHTML = rows
      .slice(0, 60)
      .map(
        (r) =>
          `<tr><td><strong>${e(r.vendorCode || r.nmId)}</strong><span class="tiny mono">规格 ${e(r.techSize)} (${e(r.chrtId)})</span></td><td class="num">${e(r.cur ?? "—")}</td><td class="num">${
            mode === "per_sku"
              ? `<input type="number" min="0" max="100000" step="1" name="sku_${e(r.chrtId)}" value="${e(r.cur ?? "")}" style="width:90px">`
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
    ui.modal(
      `批量调整仓库库存（已选 ${items.length} 个商品）`,
      `<form id="catStockForm" class="form" data-submit="catSubmitStocks">
        <label>目标 FBS 仓库<select name="warehouseId" required data-change="catRecalcStocks">${whOpts}</select></label>
        <div class="grid-2">
          <label>调整方式<select name="stockMode" data-change="catRecalcStocks">
            <option value="fixed" ${defaultMode === "fixed" ? "selected" : ""}>统一设为固定库存</option>
            <option value="delta">在当前仓库存基础上增减（±数量）</option>
            <option value="per_sku" ${defaultMode === "per_sku" ? "selected" : ""}>按规格单独填写</option>
          </select></label>
          <label>调整数值（0 ~ 100000）<input name="stockVal" type="number" step="1" placeholder="如 50 或 -5" data-change="catRecalcStocks"></label>
        </div>
        <div class="table-scroll" style="max-height:260px"><table><thead><tr><th>货号 / 规格</th><th>该仓现库存</th><th>目标库存</th></tr></thead><tbody id="catStockPreview"></tbody></table></div>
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
    const items = selectedItems(scope());
    const whId = Number(form.elements.warehouseId.value);
    const mode = form.elements.stockMode.value;
    const val = form.elements.stockVal.value.trim();
    if (mode !== "per_sku" && val === "") throw Error("请填写库存目标数值或增减量。");
    const rows = buildStockRows(items, String(whId), mode, val);
    const updates = rows.map((r) => {
      let amt = r.next;
      if (mode === "per_sku") {
        const inp = form.elements["sku_" + r.chrtId];
        amt = inp ? (inp.value.trim() ? Number(inp.value) : null) : r.cur;
      }
      if (!Number.isInteger(amt) || amt < 0 || amt > 100000) {
        throw Error("所有规格的目标库存须为 0 至 100,000 的整数。");
      }
      return { chrtId: r.chrtId, amount: amt };
    });
    if (!updates.length) throw Error("选中商品没有可更新的有效规格（chrtId）。");
    const job = await ui.api("catalog/stocks", { store: ui.sid, warehouseId: whId, updates });
    ui.close();
    await ui.watch(job);
    await ui.refresh();
  };

  function openTrashModal() {
    const items = selectedItems(scope());
    if (!items.length) throw Error("请先勾选需要下架删除的商品。");
    const summary = items
      .slice(0, 12)
      .map((it) => `<li><span class="mono">${e(it.vendorCode || it.nmId)}</span>（WB ${e(it.nmId)}）</li>`)
      .join("");
    ui.modal(
      `批量下架并移入回收站（${items.length} 个商品）`,
      `<form class="form" data-submit="catSubmitTrash">
        <div class="notice error">将在 <strong>${e(ui.store().name)}</strong> 把以下商品移入 WB 回收站（若要彻底永久删除，请在 WB 卖家后台回收站中确认）：</div>
        <ul style="margin:0;padding-left:18px;font-size:12px;max-height:150px;overflow:auto">${summary}${items.length > 12 ? `<li>…共 ${items.length} 个商品</li>` : ""}</ul>
        <label class="check"><input type="checkbox" name="zeroStocks" checked><span>移入回收站前自动清零全部 FBS 仓库库存（强烈建议，避免买家继续下单）</span></label>
        <label>请输入选中的商品数量 <strong>${items.length}</strong> 以确认下架<input name="confirm" required inputmode="numeric" autocomplete="off" placeholder="输入 ${items.length}"></label>
        <div class="row-actions">${btn("取消", "close")}<button class="btn danger" type="submit">确认下架并移入回收站</button></div>
      </form>`,
    );
  }

  ui.actions.catOpenTrash = openTrashModal;
  ui.actions.catRowTrash = (el) => selectSingleAndRun(el, openTrashModal);
  ui.actions.catSubmitTrash = async (form) => {
    const items = selectedItems(scope());
    const nmIds = items.map((x) => x.nmId);
    const confirm = form.elements.confirm.value.trim();
    if (confirm !== String(nmIds.length)) throw Error(`请输入正确的商品数量（${nmIds.length}）以确认操作。`);
    const job = await ui.api("catalog/trash", {
      store: ui.sid,
      nmIds,
      zeroStocks: form.elements.zeroStocks.checked,
      confirm,
    });
    ui.close();
    await ui.watch(job);
    await ui.refresh();
  };

  function openRecoverModal() {
    const items = selectedItems(scope());
    if (!items.length) throw Error("请先勾选要恢复上架的商品。");
    ui.modal(
      `批量从回收站恢复上架（${items.length} 个商品）`,
      `<form class="form" data-submit="catSubmitRecover">
        <p>确认将所选 ${items.length} 个商品从回收站恢复到在售列表吗？恢复后请检查并补充各仓库库存。</p>
        <div class="row-actions">${btn("取消", "close")}<button class="btn primary" type="submit">确认恢复上架</button></div>
      </form>`,
    );
  }

  ui.actions.catOpenRecover = openRecoverModal;
  ui.actions.catRowRecover = (el) => selectSingleAndRun(el, openRecoverModal);
  ui.actions.catSubmitRecover = async () => {
    const items = selectedItems(scope());
    const job = await ui.api("catalog/recover", { store: ui.sid, nmIds: items.map((x) => x.nmId) });
    ui.close();
    await ui.watch(job);
    await ui.refresh();
  };

  ui.actions.catOpenStorePrices = () => {
    const s = ui.store();
    if (!s) throw Error("请先选择目标店铺。");
    ui.modal(
      `全店调价 · ${s.name}`,
      `<form id="catStorePriceForm" class="form" data-submit="catSubmitStorePrices">
        <p class="notice warn">此操作将扫描并调整 <strong>${e(s.name)}</strong> 全店商品价格或折扣（或按货号/WB编号关键词过滤范围）。请先点击「试算影响范围」核对后再提交。</p>
        <label>货号 / WB 编号范围（留空表示全店全部商品）<input name="search" maxlength="120" placeholder="例如 AI-12. 或留空调全店" value="${e(scope().search)}"></label>
        <div class="grid-2">
          <label>原价调整方式<select name="priceMode" data-change="catStoreModeSync">
            <option value="keep">保持原价不变</option>
            <option value="pct">现原价按百分比调整（±%，如 10 或 -10）</option>
            <option value="delta">现原价增减固定金额（±¥）</option>
            <option value="fixed">全店统一设为固定原价（¥）</option>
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
        <div class="row-actions">${btn("取消", "close")}<button class="btn danger" type="submit">第二步：确认提交全店调价</button></div>
      </form>`,
    );
  };
  ui.actions.catStoreModeSync = (el) => {
    const form = el.form;
    form.elements.priceVal.disabled = form.elements.priceMode.value === "keep";
    form.elements.discVal.disabled = form.elements.discMode.value === "keep";
  };
  ui.actions.catPreviewStorePrices = async (el) => {
    const form = el.closest("form");
    const res = await ui.api("catalog/store-prices-preview", {
      store: ui.sid,
      search: form.elements.search.value.trim(),
      priceMode: form.elements.priceMode.value,
      priceVal: form.elements.priceVal.value.trim(),
      discMode: form.elements.discMode.value,
      discVal: form.elements.discVal.value.trim(),
    });
    const rows = (res.preview || [])
      .map(
        (r) =>
          `<tr><td><strong>${e(r.vendorCode || r.nmId)}</strong><span class="tiny mono">WB ${e(r.nmId)}</span></td><td>${fmtMoney(r.oldPrice)} → <b>${r.newPrice != null ? fmtMoney(r.newPrice) : "不改"}</b></td><td>${r.oldDiscount != null ? e(r.oldDiscount) + "%" : "—"} → <b>${r.newDiscount != null ? e(r.newDiscount) + "%" : "不改"}</b></td><td>${r.estimatedNet != null ? "¥" + e(r.estimatedNet) : "—"}</td></tr>`,
      )
      .join("");
    document.getElementById("catStorePreviewBox").innerHTML =
      `<div class="notice good">全店共扫描 <strong>${e(res.scanned)}</strong> 个商品 · 匹配范围 <strong>${e(res.matched)}</strong> 个 · 预计更新 <strong>${e(res.changedCount)}</strong> 个（跳过无变化 ${e(res.skipped)} 个）</div>` +
      (rows
        ? `<div class="table-scroll" style="max-height:200px"><table><thead><tr><th>货号 / WB</th><th>原价变化</th><th>折扣变化</th><th>预计折后价</th></tr></thead><tbody>${rows}</tbody></table></div>`
        : '<p class="meta">当前范围没有需要调整价格或折扣的商品。</p>');
  };
  ui.actions.catSubmitStorePrices = async (form) => {
    const job = await ui.api("catalog/store-prices", {
      store: ui.sid,
      search: form.elements.search.value.trim(),
      priceMode: form.elements.priceMode.value,
      priceVal: form.elements.priceVal.value.trim(),
      discMode: form.elements.discMode.value,
      discVal: form.elements.discVal.value.trim(),
      confirm: form.elements.confirm.value.trim(),
    });
    ui.close();
    await ui.watch(job);
    await ui.refresh();
  };
})();
