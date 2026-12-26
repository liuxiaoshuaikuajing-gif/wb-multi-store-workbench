/* Procurement and integration settings share the shell's store selection and API client. */
(() => {
  const e = (value) => ui.e(value == null ? "" : String(value));
  const state = { search: "", offset: 0, lastScope: null, lastFilter: null, subjects: [], range: {},
    pageSize: 50, cancelMode: "hide" };
  const cancelChoices = [["hide", "隐藏已取消"], ["all", "显示全部"], ["only", "仅看已取消"]];
  const batchLimit = 50;
  const batchFilter = "可批量采购";
  const retryFilter = "可批量重新支付";
  const reviewFilter = "飞书待核对";
  const states = ["", batchFilter, retryFilter, reviewFilter, "预警", "预填成本", "待填成本", "待核售价", "待核成本", "正常",
    "1688 待付款", "1688 待核实", "1688 已付款待发货", "1688 已发货", "1688 已完成", "1688 已退款或关闭",
    "1688 待取快递单号", "1688 已有快递单号"];
  const classFor = { 预警: "bad", 正常: "good", 待填成本: "warn", 待核售价: "warn", 待核成本: "warn", 已取消: "bad" };
  const canceledOrder = o => !!(Number(o.is_canceled) || o.purchase?.wbCanceled ||
    o.lifecycleStatus === "canceled" || o.warning === "已取消");
  const cancelNotice = p => p?.number ? "WB 订单已取消，请核对原采购单" : "WB 订单已取消，请勿采购";

  ui.feishuAlerts = (alerts = []) => {
    if (!alerts.length) return "";
    const rows = alerts.map((a) => {
      const pending = a.count ? e(a.count) + " 笔应导入的订单尚未确认写入。" : "";
      return "<p><strong>" + e(a.scope) + "</strong>　" + pending + e(a.hint) + "</p>";
    });
    const settings = alerts.some((a) => a.canConfigure) && ui.can("settings")
      ? '<button type="button" class="text-btn" data-act="proc-go-settings">查看飞书设置</button>' : "";
    return '<section class="notice error" role="alert"><strong>飞书同步提醒</strong>　' +
      settings + rows.join("") + "</section>";
  };

  function money(value, code = "CNY") {
    if (value == null || value === "" || !Number.isFinite(Number(value))) return "—";
    const amount = Number(value).toLocaleString("zh-CN", {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
    return code === "CNY" ? "¥" + amount : amount + (code ? " " + code : "");
  }

  function sheetLink(settings, group = "new") {
    try {
      const isOld = group === "old";
      const business = isOld ? settings.feishuOldBusinessUrl : settings.feishuBusinessUrl;
      const base = isOld ? settings.feishu_old_url : settings.feishu_url;
      const sheetId = isOld ? settings.feishu_old_sheet_id : settings.feishu_sheet_id;
      const raw = business || base;
      if (!raw) return "";
      const target = new URL(raw);
      if (
        target.protocol !== "https:" ||
        !target.hostname.endsWith(".feishu.cn") ||
        target.username ||
        target.password
      )
        return "";
      if (!business && settings.feishu_monthly !== "1") {
        if (!sheetId) return "";
        target.search = "";
        target.searchParams.set("sheet", sheetId);
      }
      return target.href;
    } catch (_) {
      return "";
    }
  }

  function externalSheet(settings, label, compact = false, group = "new") {
    const href = sheetLink(settings, group);
    return href
      ? '<a class="' +
          (compact ? "text-btn" : "btn") +
          '" target="_blank" rel="noopener noreferrer" href="' +
          e(href) +
          '">' +
          e(label) +
          "</a>"
      : "";
  }

  function subjectName(owner) {
    if (owner == null || owner === "main") return "主账户";
    const a = ui.agents.find(x => String(x.id) === String(owner));
    const name = a?.displayName || a?.username;
    return name ? (/代理$/.test(name) ? name : name + "代理") : "代理 #" + owner;
  }

  function subjectPicker() {
    if (!ui.isAdmin() || !ui.agents.length) return "";
    if (ui.sid) return `<div class="order-subjects">当前店铺 · ${e(subjectName(ui.store()?.owner_agent_id))}
      <button class="text-btn" type="button" data-act="proc-all-stores">切回全部店铺，按主体筛选</button></div>`;
    const button = (value, label) => {
      const active = value ? state.subjects.includes(value) : !state.subjects.length;
      return `<button type="button" data-act="proc-subject" data-subject="${e(value)}"
        aria-pressed="${active}">${e(label)}</button>`;
    };
    return `<div class="order-subjects" role="group" aria-label="按订单主体多选筛选">
      <span>订单主体 <small>可多选</small></span>
      ${button("", "全部主体")}${button("main", "主账户")}
      ${ui.agents.map(a => button(String(a.id), subjectName(a.id))).join("")}</div>`;
  }

  function warehouse(order) {
    const raw = String(order.warehouse_name || "").trim();
    const id = String(order.warehouse_id || "").trim();
    if (!raw) return id ? "仓库 #" + id : "未返回仓库";
    return raw;
  }

  function warehouseCell(order) {
    const name = warehouse(order);
    const area = name.match(/合肥|郑州/);
    const uni = /(?:^|[^a-z0-9])uni(?:$|[^a-z0-9])/i.test(name);
    const label = area && !uni ? area[0] + "仓库" : uni && !area ? "UNI仓库" : name;
    const title = name + (order.warehouse_name && order.warehouse_id ? " · ID " + order.warehouse_id : "");
    return `<td class="order-warehouse" title="${e(title)}"><strong>${e(label)}</strong>${
      label !== name ? '<span class="tiny">' + e(name) + '</span>' : ""}</td>`;
  }

  function costAction(order) {
    const p = order.purchase;
    if (canceledOrder(order) && (!p || p.status === "draft"))
      return '<span class="order-stop">停止采购</span>';
    if (p?.status === "draft" && p.history?.length)
      return ui.badge("待重新采购", "warn");
    if (p && p.status && p.status !== "draft")
      return ui.badge(statusLabel(p.status), statusTone(p.status));
    if (order.sheet_managed && ui.isAdmin() && order.owner_agent_id != null)
      return '<span class="muted">已导入代理采购表</span>';
    if (order.sheet_managed)
      return (
        externalSheet(ui.settings, "飞书填成本", true, order.store_group === "old" ? "old" : "new") ||
        '<button class="text-btn" type="button" data-act="proc-go-settings">采购表设置</button>'
      );
    return '<span class="muted">尚未导入飞书</span>';
  }

  function profitCell(order) {
    const p = order.profit;
    if (!p || p.label === "不适用") return '<td class="muted">—</td>';
    const ready = p.amount != null;
    const note = !ready ? "" : p.shipping == null ? "未减运费" : "运费 " + money(p.shipping);
    const tone = !ready ? "pending" : Number(p.amount) < 0 ? "loss" : Number(p.amount) > 0 ? "gain" : "";
    return `<td><button type="button" class="order-profit ${tone}" data-act="order-profit"
      data-order="${e(orderKey(order))}" title="${e(p.label)} · 查看计算明细">
      <span>${e(ready ? money(p.amount) : p.label)}</span>${note ?
        `<small class="${p.shipping == null ? 'missing-fee' : ''}">${e(note)}</small>` : ""}
      </button></td>`;
  }

  ui.actions["order-profit"] = el => {
    const o = state.orders?.get(el.dataset.order);
    if (!o?.profit) return ui.toast("订单列表已更新，请重新选择订单。");
    const p = o.profit;
    const source = (name, day) => [name, day].filter(Boolean).join(" · ");
    const line = (name, amount, note) => `<div><dt>${e(name)}${note ? `<small>${e(note)}</small>` : ""}</dt>
        <dd>${e(amount)}</dd></div>`;
    const rate = p.rate == null ? "WB 佣金" : "WB 佣金（" + Number(p.rate) + "%）";
    ui.modal("预计利润明细", `<div class="profit-summary">
      <strong>${e(o.article || o.nm_id)}</strong><div class="tiny">${e(o.store_name)} · WB 订单 ${e(o.order_id)}</div>
      <dl>
        ${line("卖家折后售价", money(o.seller_price))}
        ${o.using_catalog_cost ? line("预填采购成本", money(o.catalog_cost), "来自商品资料，含国内快递费，待确认实付")
          : line("采购成本", o.cost_invalid ? "待核成本" : money(o.cost), "已含国内快递费")}
        ${line(rate, money(p.commission), source(p.rateSource, p.rateDay) || "等待有效费率")}
        ${line("WB 配送费", p.shipping == null ? "未扣除" : money(p.shipping),
          source(p.shippingSource, p.shippingDay) || "暂无可用的同货号配送账单")}
        ${line(p.label, money(p.amount))}
      </dl>
      ${p.reason ? `<p class="help">${e(p.reason)}</p>` : ""}
      <p class="help">预计利润 = 卖家折后售价 − 采购成本 − WB 佣金 − WB 配送费。优先采用本单账单，其次参考同店同货号最近的有效账单，同规格优先。新货号按同店同类目近期一致的费率或 WB 类目基础费率估算佣金。</p>
      <p class="help">账单每日自动更新。标注「未减运费」的金额还需扣除 WB 配送费。未计入广告、仓储、税费等其他费用。</p>
    </div>`);
  };

  function orderRow(order, account) {
    const canceled = canceledOrder(order);
    const date = String(order.created_at || "")
      .slice(0, 19)
      .replace("T", " ");
    const price =
      order.seller_price == null ? '<span class="muted">待核价</span>' : e(money(order.seller_price));
    const cost = order.cost_invalid ? '<span class="error-detail">待核成本</span>' : order.using_catalog_cost
      ? e(money(order.catalog_cost)) + '<span class="tiny order-cost-preset" title="来自商品资料，实际成本以 1688 付款或飞书回填为准">预填成本</span>'
      : e(money(order.cost));
    const ratio =
      order.ratio == null
        ? "—"
        : e(Number(order.ratio).toLocaleString("zh-CN", { maximumFractionDigits: 4 }) + "%");
    return (
      (canceled ? '<tr class="order-canceled">' : '<tr>') + '<td><div class="product">' +
      batchCheckbox(order, account) +
      ui.photo(order.image_url, order) +
      '<div>' + (canceled ? '<span class="order-stop-tag">已取消</span>' : "") +
      '<strong class="ellipsis" title="' +
      e(order.article) +
      '">' +
      e(order.article || order.nm_id || "商品") +
      '</strong><span class="tiny">WB ' +
      e(order.nm_id || "—") +
      "</span></div></div></td>" +
      "<td>" +
      e(order.order_id) +
      '<span class="tiny">' +
      e(order.store_name) +
      "</span>" +
      (ui.isAdmin() ? '<span class="order-subject-name">' + e(subjectName(order.owner_agent_id)) + "</span>" : "") +
      "</td>" +
      warehouseCell(order) +
      "<td>" +
      e(date.slice(0, 10)) +
      '<span class="tiny">' +
      e(date.slice(11)) +
      "</span></td>" +
      "<td>" +
      price +
      "</td><td>" +
      e(money(order.order_amount, order.currency)) +
      "</td>" +
      "<td>" +
      cost +
      "</td><td>" +
      ratio +
      "</td><td>" +
      ui.badge(canceled ? "已取消" : order.warning, canceled ? "bad" : classFor[order.warning] || "") +
      "</td>" + profitCell(order) + "<td>" +
      costAction(order) + (order.purchase?.sheetReview ?
        `<button type="button" class="order-review-flag" data-act="buy-review" data-order="${e(orderKey(order))}">飞书待核对</button>` : "") +
      "</td></tr>" + purchaseRow(order, account)
    );
  }

  function statusLabel(status) {
    return ({
      draft: "待采购", creating: "建单中", unpaid: "待付款", paying: "付款核实中", unknown: "待核实",
      paid: "已付款", shipped: "已发货", closed: "已关闭", refunded: "已退款", finished: "已完成",
    })[status] || "待核实";
  }

  function statusTone(status) {
    return ["paid", "shipped", "finished"].includes(status) ? "good"
      : ["unpaid", "unknown", "paying", "creating"].includes(status) ? "warn" : "";
  }

  function trustedUrl(raw, domain) {
    try {
      const url = new URL(raw);
      if (url.protocol === "https:" && !url.username && !url.password && !url.port &&
        (url.hostname === domain || url.hostname.endsWith("." + domain))) return url.href;
    } catch (_) { /* keep unrecognized imported values as text */ }
    return "";
  }

  const pddGoods = /^https:\/\/mobile\.yangkeduo\.com(?::443)?\/goods(?:[0-9]*|_detail)\.html\?[^\s\\#]+(?:#[^\s\\]*)?$/i;
  function pddLink(raw) {
    const value = String(raw || "").trim().replace(/^拼多多\s*[:：]?\s*/, "");
    if (pddGoods.test(value)) return trustedUrl(value, "mobile.yangkeduo.com");
    // Only extract an unambiguous product ID. Never open an imported login/redirect page.
    if (/^https:\/\/mobile\.yangkeduo\.com(?::443)?\/login\.html\?/i.test(value)) {
      const targets = new URL(value).searchParams.getAll("from");
      if (targets.length === 1 && pddGoods.test(targets[0])) {
        const ids = new URL(targets[0]).searchParams.getAll("goods_id");
        if (ids.length === 1 && /^[1-9][0-9]{0,24}$/.test(ids[0]))
          return "https://mobile.yangkeduo.com/goods.html?goods_id=" + ids[0];
      }
    }
    return "";
  }

  function sourceLink(p) {
    const pdd = pddLink(p.url);
    const href = pdd || trustedUrl(p.url, "1688.com");
    return href
      ? `<a class="text-btn" href="${e(href)}" target="_blank" rel="noopener noreferrer" title="${e(pdd || p.title || href)}">${pdd ? "拼多多商品" : "1688 商品"} ↗</a>`
      : e(p.url || "—");
  }
  ui.purchaseLink = sourceLink;

  const trackingText = p => (p.tracking || []).map(t => [t.company, t.number, t.shippedAt && "发货 " + t.shippedAt]
    .filter(Boolean).join(" ")).join(" / ");
  const orderKey = o => JSON.stringify([String(o.store_id), String(o.order_id)]);
  const hasLines = p => Array.isArray(p.lines) && p.lines.length > 1;
  const hasSpec = p => Boolean(p.specId || hasLines(p));
  const buyModes = {auto:"自动选择", general:"普通批发", saleproxy:"一件代发"};
  const modeOf = p => p.buyMode || "auto";
  const modeLabel = p => buyModes[p.flow || modeOf(p)] || "待核实";
  function modeEditor(p) {
    return `<div class="buy-mode">
      <label>1688 下单方式<select name="buyMode" data-change="buy-mode">${Object.entries(buyModes).map(([k,label]) =>
        `<option value="${k}"${modeOf(p) === k ? " selected" : ""}>${label}</option>`).join("")}</select></label>
      <div class="help"><strong id="buyMinimum"></strong><span id="buyModeHelp"></span></div>
    </div>`;
  }
  function updateModeHelp(node) {
    const value = node.querySelector("[name=buyMode]").value;
    node.querySelector("#buyModeHelp").textContent = {
      auto:"先按普通批发核价。未达到起批要求时，按原数量尝试一件代发。",
      general:"仅按普通批发核价。数量不足时不会自动增加件数。",
      saleproxy:"仅按一件代发核价，仍寄往本单所选地址。代发资格和含运费总额以 1688 核价为准。"
    }[value];
  }
  ui.actions["buy-mode"] = el => updateModeHelp(el.form);
  const selection = p => ({url: p.url, specId: p.specId, spec: p.spec, quantity: p.quantity, buyMode:modeOf(p),
    ...(hasLines(p) ? {lines:p.lines} : {})});
  const sameLines = (a, b) => (a.lines || []).length === (b.lines || []).length &&
    (a.lines || []).every((line, i) => line.specId === b.lines[i].specId &&
      line.quantity === b.lines[i].quantity && line.spec === b.lines[i].spec);
  const specText = p => hasLines(p) ? p.lines.map(s => s.spec + " × " + s.quantity).join("；")
    : p.spec ? p.spec + " × " + (p.quantity || 1) : "";
  function specDetails(p) {
    if (!hasLines(p)) return e(specText(p) || "—");
    return `<span class="buy-lines">${p.lines.map(s =>
      `<span><span>${e(s.spec)}</span><b>× ${e(s.quantity)}</b></span>`).join("")}
      <strong>共 ${p.lines.length} 种规格，${e(p.quantity)} 件</strong></span>`;
  }

  function paymentBlock(p, s) {
    if (p.wbCanceled) return cancelNotice(p);
    if (p.reason) return p.reason;
    if (!["draft", "unpaid"].includes(p.status)) return "采购单" + statusLabel(p.status) + "，请查看原单。";
    if (!p.canEdit) return "请由店铺所属账户操作。";
    if (!ui.can("purchase_pay") || !s.canPay) return "当前账户无采购付款权限。";
    if (!p.canPay) return "该订单暂不可付款，请同步后核对。";
    if (!s.connected) return "请先绑定 1688 买家账号。";
    if (s.signingIssue) return "免密状态待核实，请由主账户检查。";
    if (!s.signed) return "免密未就绪，请签约后检查状态。";
    return "";
  }

  function quickBlock(p, s) {
    if (pddLink(p.url)) return "请在拼多多完成采购。";
    if (p.status === "unpaid") return "已有待付款采购单，请核对原单。";
    return paymentBlock(p, s) || (p.number ? "已有采购单号，请核对原单。"
      : !trustedUrl(p.url, "1688.com") ? "请先填写 1688 采购链接。"
      : !hasSpec(p) || !p.spec ? "请读取并选择商品规格。"
      : !s.hasDefault ? "请先选择本单地址或设置默认地址。" : "");
  }

  function canBatch(s) {
    return Boolean(s.canPay && ui.can("purchase_pay"));
  }

  function canRetryClosed(p, s) {
    return p.status === "closed" && p.canRetryPayment && !p.wbCanceled && !!p.number && canBatch(s);
  }

  function batchBlock(o, s, retry = false) {
    const p = o.purchase;
    if (canceledOrder(o)) return cancelNotice(p);
    if (!p || !canBatch(s)) return "无批量采购权限。";
    if (retry) {
      if (!canRetryClosed(p, s)) return p.reason || "原采购单不符合重新支付条件。";
      if (!s.connected || !s.signed) return "请检查原买家账号授权和免密签约。";
      return "";
    }
    if (p.history?.length && p.status === "draft") return "重新采购须单独核对并确认付款。";
    if (p.sheetReview) return "请先单独核对飞书采购差异。";
    return quickBlock(p, s) || (!p.remember ? "请在采购资料中勾选记忆并保存。"
      : !p.batchReady ? "与当前采购记忆不符，请重新核对。" : "");
  }

  function batchCheckbox(o, s) {
    if (!canBatch(s)) return "";
    const retry = o.purchase?.status === "closed";
    const reason = batchBlock(o, s, retry);
    return `<input class="buy-pick" type="checkbox" data-change="buy-pick" data-order="${e(orderKey(o))}"
      data-kind="${retry ? "retry" : "new"}" aria-label="${retry ? "选择重新支付订单" : "选择订单"} ${e(o.order_id)}"
      title="${e(reason || (retry ? "加入批量重新支付" : "加入批量采购"))}"${reason ? " disabled" : ""}>`;
  }

  function batchToolbar(items, s) {
    if (!canBatch(s) || !items.length || items.every(canceledOrder)) return "";
    const n = items.filter(o => !batchBlock(o, s)).length;
    const retries = items.filter(o => !batchBlock(o,s,true)).length;
    const label = n > batchLimit ? `选中前 ${batchLimit} 笔（本页可采购 ${n} 笔）` : `全选本页可采购订单（${n}）`;
    const regular = !n && retries ? "" : `<div class="buy-batch-bar">
      <label><input type="checkbox" data-change="buy-all"${n ? "" : " disabled"}>${label}</label>
      <span class="help">仅限已记忆链接、规格和数量的订单，使用默认地址。${n > batchLimit ? `每批最多 ${batchLimit} 笔。` : ""}</span>
      <strong id="buySelected" aria-live="polite">已选 0 笔</strong>
      ${ui.btn("批量一键采购", "buy-batch", "", "primary", "disabled")}
    </div>`;
    const retryLabel = retries > batchLimit ? `选中前 ${batchLimit} 笔（本页可重付 ${retries} 笔）` :
      `全选本页可重付订单（${retries}）`;
    const retryBar = !retries ? "" : `<div class="buy-batch-bar buy-retry-bar">
      <label><input type="checkbox" data-change="buy-retry-all" data-kind="retry">${retryLabel}</label>
      <span class="help">逐笔核验关闭原单，沿用各自地址和规格。确认新报价后才会建单付款。</span>
      <strong id="retrySelected" aria-live="polite">已选 0 笔</strong>
      ${ui.btn("批量重新支付","buy-batch-retry","","primary","disabled")}
    </div>`;
    return `<div class="buy-batch-tools">${regular}${retryBar}</div>`;
  }

  function pickedBoxes(retry) {
    return [...document.querySelectorAll(`#main .buy-pick[data-kind="${retry ? "retry" : "new"}"]:not(:disabled)`)];
  }
  ui.actions["buy-retry-all"] = ui.actions["buy-all"] = ui.actions["buy-pick"] = el => {
    const retry = el.dataset.kind === "retry";
    const boxes = pickedBoxes(retry);
    const all = document.querySelector(retry ? '#main [data-change="buy-retry-all"]' : '#main [data-change="buy-all"]');
    if (!all) return;
    if (el.checked && pickedBoxes(!retry).some(box => box.checked)) {
      el.checked = false;
      ui.toast("普通采购和重新支付请分批勾选，请先取消另一组的勾选。", "warn");
      return;
    }
    if (el === all) boxes.forEach((box,i) => { box.checked = all.checked && i < batchLimit; });
    if (el !== all && el.checked && boxes.filter(box => box.checked).length > batchLimit) {
      el.checked = false;
      ui.toast(`每批最多采购 ${batchLimit} 笔，请分批处理。`, "warn");
    }
    const n = boxes.filter(box => box.checked).length;
    all.checked = !!n && n === Math.min(batchLimit, boxes.length);
    all.indeterminate = n > 0 && !all.checked;
    document.querySelector(retry ? "#retrySelected" : "#buySelected").textContent = "已选 " + n + " 笔";
    document.querySelector(retry ? '#main [data-act="buy-batch-retry"]' : '#main [data-act="buy-batch"]').disabled = !n;
  };

  function purchaseRow(o, account) {
    const p = o.purchase;
    if (!p) return "";
    const canceled = canceledOrder(o);
    const field = (name, value, html) => `<div><dt>${e(name)}</dt><dd title="${e(value)}">${html || e(value || "—")}</dd></div>`;
    const block = paymentBlock(p, account);
    const reason = quickBlock(p, account);
    const pdd = pddLink(p.url);
    const action = canceled ? "采购详情" : p.status === "unpaid" && !block ? "核对原单付款" :
      p.status !== "draft" || !p.canEdit || p.reason ? "采购详情" :
      pdd ? "采购资料" :
      !trustedUrl(p.url, "1688.com") ? "填写链接" : !hasSpec(p) ? "选择规格" :
      !block && !account.hasDefault ? "选择地址" : "采购资料";
    const attrs = `data-order="${e(orderKey(o))}"`;
    const again = p.canRepurchase && canBatch(account);
    const retry = canRetryClosed(p, account);
    const primary = pdd || canceled ? "" : retry ? ui.btn("重新支付", "buy-retry", "", "compact primary", attrs)
      : again ? ui.btn("重新采购", "buy-repurchase", "", "compact primary", attrs)
      : ui.btn("一键采购", "buy-quick", "", "compact primary", attrs + (reason ? ` disabled title="${e(reason)}"` : ""));
    return `<tr class="buy-row${canceled ? " order-canceled" : ""}"><td colspan="11"><div class="buy-strip">
      <dl>${field((p.flow || p.buyMode) === "saleproxy" ? "采购链接 · 一件代发" : "采购链接", p.url, canceled ? "" : sourceLink(p))}
      ${field(hasLines(p) ? `商品规格（${p.lines.length} 种 / ${p.quantity} 件）` : "商品规格", specText(p))}
      ${field("采购单号", p.number)}
      ${field("采购快递", trackingText(p))}
      ${field("国内快递费", money(p.freight))}
      ${field("备注", p.note)}</dl>
      <div class="buy-actions">
        <div>${ui.btn(action, "buy-edit", "", "compact", attrs)}${primary}</div>
        <span>${e(canceled ? cancelNotice(p) : retry ? "先核对原单及新报价，确认后才建单" :
          again ? "先核验全额退款，再重新选规格" : p.reason || reason || batchBlock(o, account) || "已记忆 · 可批量采购")}</span>
      </div>
    </div></td></tr>`;
  }

  const buyApi = (path, body) => ui.api("procurement/" + path, body);
  const orderRef = o => ({store: o.store_id, orderId: o.order_id});

  function addresses(settings, name) {
    const items = settings.addresses || [];
    const options = items.map(a => `<option value="${e(a.id)}"${a.id === settings.addressId ? " selected" : ""}>${e(a.label)}</option>`);
    if (!items.some(a => a.id === settings.addressId))
      options.unshift(`<option value="">${items.length ? "请选择收货地址" : "暂无地址，请在 1688 添加后重新拉取"}</option>`);
    return `<label>${name}<select required name="addressId">${options.join("")}</select></label>`;
  }

  function accountName() {
    const owner = ui.isAdmin() ? "主账户" : ui.user.role === "agent" ? "当前代理" : "所属主账户";
    return owner + "绑定的 1688 账号";
  }

  function buyModal(title, html) {
    const dialog = document.querySelector("#modal");
    if (!dialog.open) dialog.addEventListener("close", () => {
      if (dialog.open) return;
      active = null;
      // The shared dialog normally keeps its HTML when closed. Discard the address and credential fields.
      if (dialog.querySelector(".buy-form")) dialog.querySelector("#modalbody").replaceChildren();
    }, {once: true});
    ui.modal(title, html);
    dialog.scrollTop = 0;
    dialog.querySelector(".dialog-head button").focus({preventScroll: true});
  }

  function signTools(s, dialog = false) {
    if (!s.connected || !s.canManage || !ui.isOwner()) return "";
    const label = s.signed ? "免密已签约" : s.signingIssue ? "免密状态待核实" : "免密未就绪";
    const hint = s.signed ? "一键采购会先显示含运费总额，确认后才会下单付款。"
      : s.signingIssue ? "未能确认唯一可用的免密协议，请检查买家授权和免密查询权限后重试。"
      : "请使用已绑定的 1688 买家账号签约，完成后返回检查免密状态。";
    return `<div class="buy-sign">
      ${ui.badge(label, s.signed ? "good" : "warn")}
      <span class="help">${e(hint)}</span>
      <div class="row-actions">${ui.btn("检查免密状态", dialog ? "buy-check" : "buy-check-list", "refresh", "compact")}
      ${!s.signed || dialog ? `<a class="btn compact" href="https://tradeconfig.1688.com/foundation/withhold_manage.htm"
        target="_blank" rel="noopener noreferrer">${s.signed ? "管理签约" : "前往签约"} ↗</a>` : ""}</div>
    </div>`;
  }

  function officialSettings(s) {
    const usage = s.todayCalls || {};
    const officialCount = (usage.product || 0) + (usage.trade || 0);
    const sourceSelect = `<label>商品规格读取<select name="sourceMode">
      <option value="simple" ${s.sourceMode === "simple" ? "selected" : ""}>买家自用版 · 已购商家商品</option>
      <option value="cross" ${s.sourceMode === "cross" ? "selected" : ""}>跨境商详 · 仅限另有跨境商详权限的应用</option>
    </select></label>`;
    const hint = `<div class="help">买家自用版查询已购商家的商品需有增值额度，跨境商详需单独授权。官方未返回规格时，可打开 1688 商品核对并手填记录，不能直接付款。</div>`;
    return `<section class="buy-official">
      ${s.official ? `<form class="form" data-submit="buy-source-mode">
        <div class="help">官方应用 ${e(s.appKey)} · 本工作台今日请求（北京）<br>
        官方 ${e(officialCount)} 次（含规格 ${e(usage.product || 0)} 次）。实际额度以平台为准。</div>
        ${sourceSelect}${hint}
        <div class="row-actions"><button type="submit" class="btn compact">保存规格读取方式</button></div>
      </form>` : ""}
      <details ${!s.official ? "open" : ""}><summary>${s.official ? "更新 1688 官方授权" : "接入 1688 官方接口"}</summary>
        <form class="form" data-submit="buy-official" autocomplete="off">
          <label>官方 AppKey<input name="appKey" required maxlength="64" autocomplete="off" value="${e(s.appKey || "")}"></label>
          <label>官方 AppSecret<input type="password" name="appSecret" maxlength="2048" required autocomplete="new-password" placeholder="填写当前有效的应用密钥"></label>
          <label>官方 AccessToken<input type="password" name="accessToken" maxlength="2048" required autocomplete="new-password" placeholder="生产环境配置 → 授权配置 → 已授权 token"></label>
          ${sourceSelect}${hint}
          <label class="check"><input type="checkbox" required name="confirm">已确认使用本企业自己的 1688 买家账号和有效凭据</label>
          <div class="help">仅核验地址、免密签约和已有采购单，不建单、不付款。验证失败保留原设置，成功后需重新核价。</div>
          <div class="row-actions"><button class="btn primary" type="submit">验证并启用官方接口</button></div>
        </form>
      </details>
    </section>`;
  }

  function settingsDialog(s, notice = "") {
    if (!s.canManage) throw Error("请由主账户或代理主账户设置 1688 授权。");
    buyModal("1688 采购设置", `<div class="form buy-form">
      ${notice ? `<div role="status" class="notice">${e(notice)}</div>` : ""}
      <div>${ui.badge(s.connected ? "1688 官方已启用" : "未绑定", s.connected ? "good" : "")}
      <div class="help">${e(accountName())}负责本主体店铺的采购付款。子账户需单独授予付款权限。</div></div>
      ${signTools(s, true)}
      ${officialSettings(s)}
      ${s.connected ? `<form class="form" data-submit="buy-address">
        ${addresses(s, "默认收货地址")}
        <span class="help">${e((s.addresses || []).find(a => a.id === s.addressId)?.label || "请选择并保存默认地址。")}</span>
        <div class="row-actions">${ui.btn("重新拉取地址", "buy-addresses", "refresh")}
        <button type="submit" class="btn primary">保存默认地址</button></div></form>
      ` : ""}
    </div>`);
  }

  ui.actions["buy-settings"] = async () => {
    const request = state.openRequest = {};
    const uid = ui.user.id;
    const s = await buyApi("settings");
    if (state.openRequest === request && ui.user?.id === uid && location.hash === "#orders") settingsDialog(s);
  };
  async function updateSettings(form, path, body) {
    const box = form.closest(".buy-form") || form.closest(".buy-sign");
    if (box.inert) return;
    const uid = ui.user.id;
    box.inert = true;
    box.setAttribute("aria-busy", "true");
    try {
      const s = await buyApi(path, body);
      if (uid !== ui.user?.id || location.hash !== "#orders") return;
      const notice = path === "connect-official" ? "官方授权验证通过，已启用。请核对默认收货地址。"
        : path === "source-mode" ? "规格读取方式已更新"
        : path === "sign-status" ? (s.signed ? "已确认免密签约" : s.signingIssue ? "暂未核实免密签约" : "未检测到可用的免密协议")
        : path === "address" ? "默认地址已保存" : "已更新 1688 采购设置";
      if (form.isConnected && box.matches(".buy-form") && document.querySelector("#modal").open) settingsDialog(s, notice);
      else ui.toast(notice);
      await ui.refresh();
    } finally {
      box.inert = false;
      box.removeAttribute("aria-busy");
    }
  }
  ui.actions["buy-official"] = form => {
    const fields = form.elements;
    const body = {appKey:fields.appKey.value.trim(), appSecret:fields.appSecret.value.trim(),
      accessToken:fields.accessToken.value.trim(), sourceMode:fields.sourceMode.value, confirm:fields.confirm.checked};
    fields.appSecret.value = fields.accessToken.value = "";
    return updateSettings(form, "connect-official", body);
  };
  ui.actions["buy-source-mode"] = form => updateSettings(form, "source-mode", {sourceMode:form.elements.sourceMode.value});
  ui.actions["buy-addresses"] = button => updateSettings(button.form, "addresses", {});
  ui.actions["buy-check-list"] = ui.actions["buy-check"] = button => updateSettings(button, "sign-status", {});
  ui.actions["buy-address"] = form => updateSettings(form, "address", {addressId: form.elements.addressId.value});

  // Bind every action to the specific dialog and WB order that produced it.
  let active;
  function showBuy(ctx, title, body) {
    buyModal(title, `<div class="form buy-form" id="buyDialog">
      <div class="buy-order"><strong>${e(ctx.order.article || ctx.order.nm_id)}</strong>
      <span>${e(ctx.order.store_name)} · WB 订单 ${e(ctx.order.order_id)}</span>
      <span>出库仓库　${e(warehouse(ctx.order))}</span>
      <span>WB 规格 ID ${e(ctx.order.chrt_id || "—")}</span></div>${body}</div>`);
    active = {...ctx, busy: false, node: document.querySelector("#buyDialog")};
  }
  function currentBuy(ctx) {
    return active === ctx && ctx.node.isConnected && document.querySelector("#modal").open &&
      ctx.uid === ui.user?.id && ctx.sid === ui.sid && location.hash === "#orders";
  }
  async function withBuy(el, fn) {
    const ctx = active;
    if (!ctx || !currentBuy(ctx) || !ctx.node.contains(el) || ctx.busy) return;
    ctx.busy = true;
    ctx.node.inert = true;
    ctx.node.setAttribute("aria-busy", "true");
    document.querySelector("#modal .dialog-error").textContent = "";
    try {
      return await fn(ctx);
    } finally {
      ctx.busy = false;
      ctx.node.inert = false;
      ctx.node.removeAttribute("aria-busy");
    }
  }

  function itemSummary(item) {
    const img = trustedUrl(item.image, "alicdn.com") || trustedUrl(item.image, "1688.com");
    if (!item.title && !img && !item.sourceLabel) return "";
    return `<div class="product buy-sample">${img ? `<img src="${e(img)}" referrerpolicy="no-referrer" alt="采购商品">` : ""}
      <div><strong>${e(item.title)}</strong>${item.sourceLabel ? `<div class="help">规格来源 · ${e(item.sourceLabel)}</div>` : ""}</div></div>`;
  }

  function specEditor(p, source) {
    const variants = source?.specs || (p.specId ? [p] : []);
    if (!variants.length)
      return `<label>商品规格<input name="spec" maxlength="150" value="${e(p.spec)}" placeholder="手填规格仅用于记录，采购前请读取并选择规格"></label>`;
    const options = variants.map(v => {
      const stock = v.stock == null ? "" : " · 库存 " + v.stock;
      const price = v.price ? " · " + money(v.price) : "";
      return `<option value="${e(v.specId)}" data-label="${e(v.spec)}"${v.specId === p.specId ? " selected" : ""}>${e(v.spec + price + stock)}</option>`;
    }).join("");
    return `<label>商品规格<select name="specId" data-change="buy-spec"><option value="">请选择 1688 商品规格</option>${options}</select></label>`;
  }

  function singleEditor(p, source) {
    return `<div class="buy-choice">${specEditor(p, source)}
      <label>采购数量<input name="quantity" type="number" min="1" max="9999" step="1" required value="${e(p.quantity ?? 1)}"></label></div>`;
  }

  function multiEditor(lines, source) {
    const chosen = new Map(lines.map(s => [s.specId, s]));
    const variants = source?.specs || lines;
    const fresh = new Map(variants.map(s => [s.specId, s]));
    // Keep missing selections visible until the operator explicitly removes them.
    const items = [...lines.map(s => fresh.get(s.specId) || s), ...variants.filter(s => !chosen.has(s.specId))];
    const rows = items.map(v => {
      const selected = chosen.get(v.specId);
      const unavailable = !fresh.has(v.specId) || v.stock === 0;
      const image = trustedUrl(v.image, "alicdn.com") || trustedUrl(v.image, "1688.com");
      const info = [v.price && money(v.price), !fresh.has(v.specId) ? "规格已下架" :
        v.stock === 0 ? "已售罄" : v.stock != null ? "库存 " + v.stock : ""].filter(Boolean);
      return `<div class="buy-variant${unavailable ? " unavailable" : ""}">
        <label><input type="checkbox" class="buy-variant-check" value="${e(v.specId)}" data-label="${e(v.spec)}"
          ${selected ? "checked" : unavailable ? "disabled" : ""}>
          ${image ? `<img src="${e(image)}" loading="lazy" referrerpolicy="no-referrer" alt="">` : ""}
          <span>${e(v.spec)}${info.length ? `<small>${e(info.join(" · "))}</small>` : ""}</span>
        </label>
        <input type="number" class="buy-variant-qty" min="1" max="${e(Math.min(9999, v.stock ?? 9999))}" step="1" required
          aria-label="${e(v.spec)} 采购数量" value="${e(selected?.quantity ?? 1)}"${!selected || unavailable ? " disabled" : ""}>
      </div>`;
    }).join("");
    return `<section class="buy-multi" aria-label="多规格采购">
      <div class="buy-multi-head"><strong>勾选商品规格</strong><span aria-live="polite"></span>
        <button type="button" class="text-btn" data-act="buy-single">切回单规格</button></div>
      ${!source ? '<span class="help">当前显示已选规格，点击「读取规格」可添加其他规格或更新库存。</span>' : ""}
      ${items.length > 6 ? `<div class="buy-variant-tools"><input type="search" aria-label="搜索规格" placeholder="搜索颜色、尺码等规格">
        <label class="check"><input type="checkbox" class="buy-variant-only">只看已选</label></div>` : ""}
      <div class="buy-variants">${rows}<div class="help" hidden>没有符合条件的规格</div></div>
      <span class="buy-stock-warning error-detail" role="alert"></span>
    </section>`;
  }

  function updateMulti(node) {
    const area = node.querySelector(".buy-multi");
    const term = area.querySelector("[type=search]")?.value.trim().toLowerCase() || "";
    const only = area.querySelector(".buy-variant-only")?.checked;
    let n = 0, total = 0, hidden = 0, matched = 0, warning = "";
    for (const row of area.querySelectorAll(".buy-variant")) {
      const box = row.querySelector(".buy-variant-check");
      row.hidden = !!((only && !box.checked) || !box.dataset.label.toLowerCase().includes(term));
      if (!row.hidden) matched++;
      if (!box.checked) continue;
      n++;
      if (row.hidden) hidden++;
      const qty = row.querySelector(".buy-variant-qty");
      if (qty.disabled) warning = "有已下架或售罄的规格，请取消勾选。";
      else if (!qty.validity.valid) warning = "请检查各规格数量，不能超过库存或 9999 件。";
      else total += Number(qty.value);
    }
    area.querySelector(".buy-variants > .help").hidden = !!matched;
    area.querySelector(".buy-stock-warning").textContent = warning;
    area.querySelector("[aria-live]").textContent = `已选 ${n} 种${warning ? "" : " / " + total + " 件"}${hidden ? "（已隐藏 " + hidden + " 种）" : ""}`;
  }

  function chosenLines(node, validate = true) {
    return [...node.querySelectorAll(".buy-variant-check:checked")].map(box => {
      const qty = box.closest(".buy-variant").querySelector(".buy-variant-qty");
      if (validate && (qty.disabled || !qty.validity.valid))
        throw Error(`请检查「${box.dataset.label}」的可售库存和采购数量。`);
      return {specId: box.value, spec: box.dataset.label, quantity: qty.value === "" ? "" : Number(qty.value)};
    });
  }

  function purchaseDetails(p, canceled = false) {
    return `<div>${canceled && p.status === "draft" ? "" : ui.badge(statusLabel(p.status), statusTone(p.status))}
      ${p.error ? `<div class="error-detail" role="alert">${e(p.error)}</div>` : ""}</div>
      ${itemSummary(p)}
      <dl class="buy-details">
        <dt>采购链接</dt><dd>${canceled ? e(p.url || "—") : sourceLink(p)}</dd>
        ${p.flow || (p.number && p.specId && !pddLink(p.url)) ? `<dt>下单方式</dt><dd>${e(p.flow ? modeLabel(p) : "普通批发")}</dd>` : ""}
        <dt>商品规格</dt><dd>${specDetails(p)}</dd>
        <dt>采购单号</dt><dd>${e(p.number || "—")}</dd>
        <dt>商品金额</dt><dd>${e(money(p.goods))}</dd>
        <dt>国内快递费</dt><dd>${e(money(p.freight))}</dd>
        <dt>${p.status === "closed" ? "原应付合计" : "含运费合计"}</dt><dd>${e(money(p.total))}</dd>
        <dt>采购快递</dt><dd>${e(trackingText(p) || "—")}</dd>
      </dl>`;
  }

  function purchaseHistory(p) {
    return (p.history || []).map(old => `<details class="buy-history">
      <summary>${old.status === "closed" ? "已关闭未付款 · 实付 ¥0.00" : "已全额退款 · " + e(money(old.total))} · 原单 ${e(old.number)}</summary>
      ${purchaseDetails(old)}
      ${old.note ? `<span class="help">原单备注　${e(old.note)}</span>` : ""}
    </details>`).join("");
  }

  function showRepurchase(ctx) {
    const p = ctx.purchase;
    if (canceledOrder(ctx.order) || p.wbCanceled) throw Error(cancelNotice(p));
    if (!p.canRepurchase || !canBatch(ctx.settings)) throw Error("请刷新订单后核对退款状态及采购权限。");
    showBuy(ctx, "退款后重新采购", `
      <dl class="buy-details">
        <dt>原采购单号</dt><dd>${e(p.number)}</dd>
        <dt>原商品规格</dt><dd>${specDetails(p)}</dd>
        <dt>原单含运费合计</dt><dd><strong>${e(money(p.total))}</strong></dd>
      </dl>
      <div>将核验 1688 原单已关闭并全额退款、WB 订单仍待履约。通过后保留原单，清除原单成本和匹配的规格记忆。</div>
      <div class="help">可沿用或更换商品链接。重新选择规格、核对地址和金额并确认付款后，才会创建新采购单。</div>
      <label class="check"><input type="checkbox" name="notBought">我已确认这笔 WB 订单尚未另行采购</label>
      <div class="row-actions">${ui.btn("返回原单", "buy-back")}
        ${ui.btn("核验退款并重新选品", "buy-repurchase-confirm", "", "primary")}</div>`);
  }

  function sheetReviewPanel(p) {
    const review = p.sheetReview;
    if (!review?.fields?.length) return "";
    const book = review.group === "old" ? "老店铺采购表" : "新店铺采购表";
    return `<section class="order-review" aria-label="飞书采购差异">
      <div><strong>飞书待核对</strong>　${e(book)} ${e(review.month)} · 上次核对第 ${e(review.row)} 行</div>
      <div class="order-review-grid"><b>字段</b><b>飞书原值</b><b>工作台记录</b>
        ${review.fields.map(v=>`<span>${e(v.label)}</span><span>${e(v.sheet)}</span><span>${e(v.local)}</span>`).join("")}
      </div>
      <div class="help">已保留双方记录。请按 WB 订单号核对原行，更正后工作台会在下次回读时复核。</div>
      ${externalSheet(ui.settings,"打开"+book+" ↗",true,review.group)}
    </section>`;
  }

  function showEditor(ctx) {
    const {purchase: p, settings: s} = ctx;
    const canceled = canceledOrder(ctx.order) || p.wbCanceled;
    const edit = !canceled && p.canEdit && p.status === "draft";
    const canNote = p.canEdit && (!canceled || p.status !== "draft");
    const guidance = canceled ? "" : paymentBlock(p, s);
    const payable = !canceled && !guidance && (edit || p.status === "unpaid");
    const note = canNote ? `<label>内部备注<textarea name="note" maxlength="500" rows="2" placeholder="随采购资料同步到飞书，不发送给厂家">${e(p.note)}</textarea></label>`
      : `<div class="help">内部备注　${e(p.note || "—")}</div>`;
    const replacement = edit && p.history?.length;
    showBuy({...ctx, preview: null, source: null}, replacement ? "重新采购" : edit ? "采购资料" : "采购详情", `
      ${canceled ? `<div class="order-stop-notice" role="alert">${e(cancelNotice(p))}。${p.number ? "工作台不会自动取消原采购单或退款。" : ""}</div>` : ""}
      ${sheetReviewPanel(p)}
      ${purchaseHistory(p)}
      ${replacement && !hasSpec(p) ? '<div class="help">请核对或更换采购链接，点击「读取规格」重新选择。原单已保留，尚未创建新订单。</div>' : ""}
      <form class="form" data-submit="buy-save">
        ${ctx.order.using_catalog_cost ? `<div class="help">商品预填采购成本　<strong>${e(money(ctx.order.catalog_cost))}</strong>（含国内运费）。请按本次核价金额确认付款。</div>` : ""}
        ${edit ? `<div><label for="buyUrl">采购链接</label><div class="buy-link">
          <input id="buyUrl" name="url" maxlength="1500" value="${e(p.url)}" placeholder="粘贴 1688 或拼多多商品链接">
          ${s.connected ? `<span class="buy-source-buttons">${ui.btn("读取规格", "buy-source")}${ui.btn("多规格采购", "buy-multi")}</span>` : ""}
          <a class="btn" id="buyPdd" target="_blank" rel="noopener noreferrer">打开拼多多 ↗</a></div>
          <span class="help buy-pdd-hint">拼多多链接仅用于跳转。可手填规格并保存到本单，付款请在拼多多完成。</span></div>
          <div id="buySample">${itemSummary(p)}</div>
          <div id="buySourceHelp" class="help" hidden></div>
          ${modeEditor(p)}
          <div id="buySpecReference" class="help" hidden></div>
          <div id="buySpecs">${hasLines(p) ? multiEditor(p.lines) : singleEditor(p)}</div>
          ${ctx.order.chrt_id && ctx.order.nm_id ? `<label class="check"><input type="checkbox" name="remember"${p.remember ? " checked" : ""}>记忆采购资料，同店同 WB 规格沿用链接、规格、数量和下单方式，可批量采购${p.catalogRevision ? "。勾选保存后将替代商品页的手填链接和规格，预填成本保留" : ""}</label>` : ""}
          ${payable ? addresses(s, "本单收货地址") : ""}` : purchaseDetails(p, canceled)}
        ${note}
        ${!canceled && p.status === "closed" ? `<div class="help">${e(canRetryClosed(p,s)
          ? "重新支付会先检查原单是否未付款、WB 是否仍待履约，并按原规格和地址重新核价。"
          : p.reason || "请由本店铺所属主体有付款权限的账号核对原单。")}</div>` : ""}
        ${guidance && (edit || p.status === "unpaid") ? `<span class="help${p.reason ? "" : " buy-1688-hint"}">${e(guidance)}</span>` : ""}
        ${payable && edit ? '<span class="help buy-1688-hint">选择规格、数量和收货地址后，点击「一键采购」保存资料并核对金额。确认付款后才会下单。</span>' : ""}
        <div class="row-actions">
          ${p.canRefresh ? ui.btn("同步订单与物流", "buy-refresh", "refresh") : ""}
          ${canNote ? `<button type="submit" class="btn" formnovalidate>${edit ? "保存资料" : "保存备注"}</button>` : ""}
          ${!canceled && p.canRepurchase && canBatch(s) ? ui.btn("重新采购", "buy-again", "", "primary") : ""}
          ${!canceled && canRetryClosed(p,s) ? ui.btn("重新支付", "buy-retry-detail", "", "primary") : ""}
          ${payable ? ui.btn(edit ? "一键采购 · 核对金额" : "核对原单付款", "buy-preview", "", "primary") : ""}
        </div>
      </form>`);
    if (edit) {
      const node = active.node;
      const input = node.querySelector("[name=url]");
      const manageLink = () => {
        const href = pddLink(input.value);
        const jump = node.querySelector("#buyPdd");
        node.classList.toggle("buy-pdd", !!href);
        if (href) jump.href = href;
        else jump.removeAttribute("href");
        const spec = node.querySelector("[name=spec]");
        if (spec) spec.placeholder = href ? "手填颜色、尺码等规格" : "手填规格仅用于记录，采购前请读取并选择规格";
        if (href) node.querySelector("[name=buyMode]").value = "auto";
        updateModeHelp(node);
        for (const control of node.querySelectorAll("[name=addressId], [name=remember], [name=buyMode], [data-act=buy-source], [data-act=buy-multi], [data-act=buy-preview]"))
          control.disabled = !!href;
      };
      manageLink();
      node.querySelector("#buySpecs").addEventListener("keydown", event => {
        if (event.key === "Enter" && event.target.matches("[type=search]")) event.preventDefault();
      });
      node.querySelector("#buySpecs").addEventListener("input", event => {
        if (!node.querySelector(".buy-multi")) return;
        document.querySelector("#modal .dialog-error").textContent = "";
        const target = event.target;
        if (target.matches(".buy-variant-check")) {
          const row = target.closest(".buy-variant");
          row.querySelector(".buy-variant-qty").disabled = !target.checked || row.classList.contains("unavailable");
          if (row.classList.contains("unavailable")) target.disabled = true;
        }
        updateMulti(node);
      });
      if (hasLines(p)) updateMulti(node);
      input.addEventListener("input", () => {
        if (active.node !== node) return;
        active.source = null;
        node.querySelector("#buySample").innerHTML = "";
        node.querySelector("#buySourceHelp").hidden = true;
        node.querySelector("#buyMinimum").textContent = "";
        node.querySelector("#buySpecReference").hidden = true;
        if (node.querySelector("[name=specId], .buy-multi")) node.querySelector("#buySpecs").innerHTML = singleEditor({});
        const remember = node.querySelector("[name=remember]");
        if (remember) remember.checked = false;
        manageLink();
      });
    }
  }

  async function previewClosed(ctx) {
    const p = ctx.purchase;
    if (canceledOrder(ctx.order) || !canRetryClosed(p, ctx.settings))
      throw Error("请刷新订单后核对采购单状态和付款权限。");
    showBuy(ctx, "重新支付", '<div role="status">正在核验关闭原单、WB 履约状态和最新含运费报价，尚未建单…</div>');
    const pending = active;
    try {
      const v = await buyApi("retry-preview", {...orderRef(ctx.order), number:p.number, revision:p.revision});
      if (currentBuy(pending)) showPreview(pending,v);
    } catch (error) {
      if (!currentBuy(pending)) return;
      showEditor(pending);
      throw error;
    }
  }

  async function openPurchase(el, quick, repurchase = false) {
    const request = state.openRequest = {};
    const order = state.orders?.get(el.dataset.order);
    if (!order?.purchase || state.rowsOwner !== ui.user?.id) throw Error("订单已更新，请重新打开。");
    const ctx = {order, purchase: order.purchase, sid: ui.sid, uid: ui.user.id};
    ctx.settings = await buyApi("settings");
    if (state.openRequest !== request || !el.isConnected || ctx.uid !== ui.user?.id ||
        ctx.sid !== ui.sid || location.hash !== "#orders") return;
    const p = ctx.purchase;
    const addressId = ctx.settings.addressId;
    if (canceledOrder(order)) return showEditor(ctx);
    if (el.dataset.act === "buy-retry") return previewClosed(ctx);
    if (repurchase) return showRepurchase(ctx);
    if (!quick || p.sheetReview || quickBlock(p, ctx.settings) || !ctx.settings.addresses?.some(a => a.id === addressId)) {
      showEditor(ctx);
      return;
    }
    showBuy(ctx, "一键采购", `${itemSummary(p)}<span>${specDetails(p)}</span>
      <div role="status">正在核对规格、收货地址和含运费总额，尚未下单…</div>`);
    const pending = active;
    try {
      const v = await buyApi("preview", {...orderRef(order), quick: true, addressId, ...selection(p)});
      if (currentBuy(pending)) showPreview(pending, v);
    } catch (error) {
      if (!currentBuy(pending)) return;
      showEditor(pending);
      throw error;
    }
  }
  ui.actions["buy-review"] = ui.actions["buy-edit"] = el => openPurchase(el, false);
  ui.actions["buy-retry"] = el => openPurchase(el, false);
  ui.actions["buy-retry-detail"] = el => withBuy(el, ctx => {
    if (el.form.elements.note?.value.trim() !== ctx.purchase.note)
      throw Error("原单备注已修改，请先保存备注。");
    return previewClosed(ctx);
  });
  ui.actions["buy-repurchase"] = el => openPurchase(el, false, true);
  ui.actions["buy-again"] = el => withBuy(el, ctx => {
    if (el.form.elements.note?.value.trim() !== ctx.purchase.note)
      throw Error("原单备注已修改，请先保存备注。");
    showRepurchase(ctx);
  });
  ui.actions["buy-repurchase-confirm"] = el => withBuy(el, async ctx => {
    if (!ctx.node.querySelector("[name=notBought]").checked) throw Error("请先确认尚未另行采购。");
    const p = ctx.purchase;
    const result = await buyApi("repurchase", {...orderRef(ctx.order), number: p.number,
      revision: p.revision, confirm: true});
    if (currentBuy(ctx)) showEditor({...ctx, purchase: result});
    await ui.refresh();
  });
  ui.actions["buy-quick"] = el => openPurchase(el, true);
  ui.actions["buy-multi"] = ui.actions["buy-source"] = el => withBuy(el, async ctx => {
    const fields = el.form.elements;
    const url = fields.url.value.trim();
    if (!url) throw Error("请先填写 1688 商品链接。");
    const switching = el.dataset.act === "buy-multi";
    const multi = !!ctx.node.querySelector(".buy-multi");
    const current = {specId: fields.specId?.value || "", spec: fields.specId?.selectedOptions[0]?.dataset.label,
      quantity: fields.quantity?.value || ""};
    const lines = multi ? chosenLines(ctx.node, false) : current.specId ? [current] : [];
    const help = ctx.node.querySelector("#buySourceHelp");
    help.hidden = true;
    let source;
    try {
      source = switching && ctx.source ? ctx.source : await buyApi("source", {...orderRef(ctx.order), url});
    } catch (error) {
      if (!currentBuy(ctx)) return;
      const id = /^(?:https?:\/\/(?:[a-z0-9-]+\.)*1688\.com\/offer\/)?([1-9][0-9]{0,24})(?:\.html)?\/?(?:[?#].*)?$/i.exec(url)?.[1];
      if (id) {
        help.innerHTML = `<a class="text-btn" href="https://detail.1688.com/offer/${id}.html" target="_blank" rel="noopener noreferrer">打开 1688 商品核对规格 ↗</a>
          <div>本次只读取规格，没有下单。可先手填规格并保存。若已在平台采购，请在飞书登记原单号和实际成本，避免重复采购。</div>`;
        help.hidden = false;
      }
      throw error;
    }
    if (!currentBuy(ctx)) return;
    if (!source.specs?.length) throw Error("未查到可选规格，请核对商品链接。");
    ctx.source = source;
    if (fields.spec) {
      const reference = ctx.node.querySelector("#buySpecReference");
      const value = fields.spec.value.trim();
      reference.textContent = value ? "采购规格参考　" + value : "";
      reference.hidden = !value;
    }
    ctx.node.querySelector("#buySample").innerHTML = itemSummary(source);
    ctx.node.querySelector("#buyMinimum").textContent = source.minOrder > 1 ? `普通批发参考起批量 ${source.minOrder} 件。` : "";
    ctx.node.querySelector("#buySpecs").innerHTML = switching || multi ? multiEditor(lines, source) : singleEditor(current, source);
    if (switching || multi) updateMulti(ctx.node);
  });
  ui.actions["buy-single"] = el => withBuy(el, ctx => {
    const lines = chosenLines(ctx.node);
    if (lines.length > 1) throw Error("请先取消多余的勾选，仅保留一个规格。");
    ctx.node.querySelector("#buySpecs").innerHTML = singleEditor(lines[0] || {}, ctx.source);
    ctx.node.querySelector("#buySample").innerHTML = itemSummary(ctx.source || ctx.purchase);
  });
  ui.actions["buy-spec"] = el => withBuy(el, ctx => {
    if (!ctx.source) return;
    const selected = ctx.source.specs.find(v => v.specId === el.value);
    ctx.node.querySelector("#buySample").innerHTML = itemSummary({...ctx.source, image: selected?.image || ctx.source.image});
  });

  function draftBody(ctx, form) {
    const fields = form.elements;
    const body = {...orderRef(ctx.order), note: fields.note.value.trim()};
    if (ctx.purchase.status !== "draft") return body;
    const data = {...body, url: fields.url.value.trim(), buyMode: fields.buyMode.value,
      remember: Boolean(fields.remember?.checked && !fields.remember.disabled)};
    if (ctx.purchase.catalogRevision) data.catalogRevision = ctx.purchase.catalogRevision;
    if (hasLines(ctx.purchase)) data.lines = [];
    if (form.querySelector(".buy-multi")) {
      const lines = chosenLines(form);
      if (!lines.length) throw Error("请勾选至少一个商品规格。");
      if (lines.length === 1) return {...data, ...lines[0]};
      return {...data, lines, specId: "", spec: specText({lines}), quantity: lines.reduce((sum,s) => sum + s.quantity, 0)};
    }
    if (!fields.quantity.checkValidity()) throw Error("采购数量应为 1 至 9999 之间的整数。");
    data.specId = fields.specId?.value || "";
    data.spec = fields.specId?.selectedOptions[0]?.dataset.label || fields.spec?.value.trim() || "";
    data.quantity = Number(fields.quantity.value);
    if (data.remember && !data.specId) throw Error("请先选择具体规格，才能为后续订单记住采购信息。");
    return data;
  }
  ui.actions["buy-save"] = form => withBuy(form, async ctx => {
    let body = draftBody(ctx, form);
    if (modeOf(body) === modeOf(ctx.purchase) && sameLines(body, ctx.purchase) &&
        ["url", "spec", "specId", "quantity", "remember"].every(key => body[key] === ctx.purchase[key]))
      body = {...orderRef(ctx.order), note: body.note};
    await buyApi("save", body);
    if (currentBuy(ctx)) ui.close();
    ui.toast("采购资料已保存");
    await ui.refresh();
  });

  const cents = value => Math.round(Number(value) * 100);
  function verifyPreview(ctx, v) {
    if (!v.previewId || !v.addressLabel || !v.spec || !v.quantity || !(Number(v.total) > 0) ||
        [v.total, v.goods, v.freight].some(amount => !/^\d+(\.\d{1,2})?$/.test(String(amount)) || !Number.isSafeInteger(cents(amount))) ||
        cents(v.total) !== cents(v.freight) + cents(v.goods))
      throw Error("未取得完整采购明细，请重新核对。");
    const mode = modeOf(ctx.purchase);
    if (ctx.purchase.status === "closed" ? !v.retryOf || v.retryOf !== ctx.purchase.number ||
        v.retryRevision !== ctx.purchase.revision || !v.addressId : !!v.retryOf)
      throw Error("原采购单已变化，请重新核对。");
    if (modeOf(v) !== mode || !["general","saleproxy"].includes(v.flow) ||
        (mode !== "auto" && mode !== v.flow) || (ctx.purchase.flow && ctx.purchase.flow !== v.flow))
      throw Error("下单方式发生变化，请重新核对。");
    if (String(v.number || "") !== String(ctx.purchase.number || "") || v.spec !== ctx.purchase.spec ||
        Number(v.quantity) !== Number(ctx.purchase.quantity) || v.url !== ctx.purchase.url ||
        v.specId !== ctx.purchase.specId || !sameLines(v, ctx.purchase) ||
        (ctx.purchase.status === "draft" && v.addressId !== ctx.settings.addressId))
      throw Error("商品、规格、数量、采购单号或收货地址发生变化，请重新打开订单核对。");
  }

  function showPreview(ctx, v) {
    verifyPreview(ctx, v);
    const retry = !!v.retryOf;
    const payLabel = retry ? "确认新建并免密支付 " : v.number ? "确认原单免密支付 " : "确认采购并免密支付 ";
    showBuy({...ctx, preview: v}, retry ? "确认重新支付" : "确认 1688 采购", `
      ${retry ? `<div class="buy-retry-notice">
        <strong>原单 ${e(v.retryOf)} 已关闭，实付 ¥0.00</strong>
        ${v.duplicateClose ? '<span>1688 关闭原因为「重复下单」，请先检查是否已有其他采购单。</span>' : ""}
        <span>将保留原单，按下方最新报价新建一笔 1688 采购单。</span></div>` : ""}
      ${itemSummary(v)}
      ${v.flow === "saleproxy" && !retry ? `<div class="buy-dropship-note">${modeOf(v) === "auto" ? "本单未达到批发起批要求，已按一件代发核价。" : "本单使用一件代发。"}请核对规格、收货地址及运费。</div>` : ""}
      <dl class="buy-details">
        <dt>下单方式</dt><dd><strong>${e(modeLabel(v))}</strong></dd>
        <dt>采购链接</dt><dd>${sourceLink(v)}</dd>
        ${retry ? `<dt>原单应付合计</dt><dd>${e(money(ctx.purchase.total))}</dd>` :
          v.number ? `<dt>已有采购单</dt><dd>${e(v.number)}</dd>` : ""}
        <dt>商品规格</dt><dd>${specDetails(v)}</dd>
        <dt>收货地址</dt><dd>${e(v.addressLabel)}</dd>
        <dt>商品金额</dt><dd>${e(money(v.goods))}</dd>
        <dt>国内快递费</dt><dd>${e(money(v.freight))}</dd>
        <dt>${retry ? "新单应付合计" : "实付合计"}</dt><dd><strong class="buy-total">${e(money(v.total))}</strong></dd>
      </dl>
      <div class="help">确认后将由${e(accountName())}免密付款。${v.number && !retry ? "将支付这笔已有采购单。" : "若建单后金额发生变化，会暂停付款并请你重新确认。"}</div>
      ${retry ? '<label class="check"><input type="checkbox" name="retryChecked" data-change="buy-retry-check">我已核对原单未扣款，且这笔 WB 订单没有另行采购</label>' : ""}
      <div class="row-actions buy-confirm-actions">${ui.btn("返回核对", "buy-back")}
      ${ui.btn(payLabel + money(v.total), "buy-pay", "", "primary", retry ? "disabled" : "")}</div>`);
  }
  ui.actions["buy-retry-check"] = el => {
    if (active?.preview?.retryOf && currentBuy(active) && active.node.contains(el))
      active.node.querySelector("[data-act=buy-pay]").disabled = !el.checked;
  };
  ui.actions["buy-preview"] = el => withBuy(el, async ctx => {
    if (canceledOrder(ctx.order) || ctx.purchase.wbCanceled) throw Error(cancelNotice(ctx.purchase));
    const form = el.form;
    const addressId = form.elements.addressId?.value || "";
    if (ctx.purchase.status === "draft") {
      const body = draftBody(ctx, form);
      if (!body.url || !hasSpec(body)) throw Error("请先读取 1688 商品并选择具体规格。");
      if (!addressId) throw Error("请选择本单收货地址。");
      ctx.purchase = await buyApi("save", body);
      ctx.settings = {...ctx.settings, addressId};
      if (!currentBuy(ctx)) return;
      ui.refresh();
      if (modeOf(body) !== modeOf(ctx.purchase) || !sameLines(body, ctx.purchase) ||
          body.specId !== ctx.purchase.specId || body.spec !== ctx.purchase.spec ||
          body.quantity !== ctx.purchase.quantity)
        throw Error("商品规格或数量发生变化，请重新读取规格后核对。");
    } else if (form.elements.note && form.elements.note.value.trim() !== ctx.purchase.note) {
      ctx.purchase = await buyApi("save", draftBody(ctx, form));
      if (!currentBuy(ctx)) return;
      ui.refresh();
    }
    const v = await buyApi("preview", {...orderRef(ctx.order), addressId, buyMode:modeOf(ctx.purchase)});
    if (currentBuy(ctx)) showPreview(ctx, v);
  });
  ui.actions["buy-back"] = el => withBuy(el, showEditor);
  ui.actions["buy-pay"] = el => withBuy(el, async ctx => {
    if (canceledOrder(ctx.order) || ctx.purchase.wbCanceled) throw Error(cancelNotice(ctx.purchase));
    const v = ctx.preview;
    if (!v) return;
    const retry = !!v.retryOf;
    if (retry && (!canRetryClosed(ctx.purchase,ctx.settings) || !ctx.node.querySelector("[name=retryChecked]")?.checked))
      throw Error("请先确认原单未扣款且没有另行采购。");
    ctx.preview = null;
    ctx.node.innerHTML = '<div role="status">正在核实付款结果，请勿重复提交。</div>';
    let result;
    try {
      result = await buyApi(retry ? "retry-pay" : "pay", {...orderRef(ctx.order), previewId: v.previewId,
        confirm: true, total: v.total, flow:v.flow,
        ...(retry ? {retryOf:v.retryOf, retryRevision:v.retryRevision, notBought:true} : {})});
    } catch (error) {
      if (currentBuy(ctx)) showBuy(ctx, "请核实采购状态", `<div role="alert">${e(error.message)}</div>
        <span class="help">请先同步采购状态并核对 1688 买家订单，避免重复扣款。</span>
        <div class="row-actions">${ui.btn("同步订单与物流", "buy-refresh", "refresh")}</div>`);
    }
    if (result && currentBuy(ctx)) showEditor({...ctx, purchase: result});
    await ui.refresh();
  });
  ui.actions["buy-refresh"] = el => withBuy(el, async ctx => {
    const note = el.form?.elements.note?.value;
    const result = await buyApi("refresh", orderRef(ctx.order));
    if (currentBuy(ctx)) {
      showEditor({...ctx, purchase: result});
      const editor = active.node.querySelector("[name=note]");
      if (editor && note != null && note !== ctx.purchase.note) editor.value = note;
    }
    await ui.refresh();
  });

  // All rows come from the current rendered page. The dialog owns an immutable
  // selection of WB orders, unaffected by subsequent list refreshes.
  function batchRow(entry, index, phase, retry) {
    const {order: o, quote: q, message, tone, number} = entry;
    const p = o.purchase;
    const choose = phase === "review" && q;
    return `<tr${q?.duplicateClose ? ' class="batch-duplicate"' : ""}>
      <td>${choose ? `<input type="checkbox" data-change="buy-include" data-index="${index}" aria-label="付款订单 ${e(o.order_id)}"${entry.include ? " checked" : ""}>` : index+1}</td>
      <td><strong>${e(o.store_name)}</strong><span class="tiny">出库仓库　${e(warehouse(o))}</span><span class="tiny">WB ${e(o.order_id)}</span>${e(o.article || o.nm_id)}
        ${retry ? `<span class="tiny">关闭原单 ${e(p.number)}</span>` : ""}</td>
      <td>${sourceLink(p)} ${e(q?.title || p.title)}<span class="tiny">${specDetails(p)}</span>
        <span class="tiny${q?.flow === "saleproxy" ? " buy-dropship-label" : ""}">下单方式　${e(modeLabel(q || p))}</span>
        ${retry && q ? `<span class="tiny batch-retry-address">收货　${e(q.addressLabel)}</span>` : ""}</td>
      <td class="num">${e(money(q?.goods))}<span class="tiny">运费 ${e(money(q?.freight))}</span></td>
      <td class="num"><strong>${e(money(q?.total))}</strong>${retry ? `<span class="tiny">原应付 ${e(money(p.total))}</span>` : ""}</td>
      <td class="batch-state ${tone || ""}">${q?.duplicateClose ? '<strong class="batch-duplicate-flag">原单标记为重复下单</strong>' : ""}
        ${e(message)}${number ? `<span class="tiny">${retry ? "新采购单" : "采购单"} ${e(number)}</span>` : ""}</td>
    </tr>`;
  }
  function batchSelection(ctx) {
    const entries = ctx.entries.filter(x => x.quote && x.include);
    const sum = key => entries.reduce((n, x) => n + cents(x.quote[key]), 0);
    const total = sum("total");
    if (!Number.isSafeInteger(total) || total !== sum("goods") + sum("freight"))
      throw Error("批量金额无法核对，请减少勾选数量。");
    return {entries, total: (total / 100).toFixed(2), freight: sum("freight") / 100};
  }
  function drawBatch(ctx) {
    const {node, entries, phase, retry} = ctx;
    const reviewing = phase === "review";
    const paying = phase === "pay";
    const ended = phase === "done";
    const failed = entries.filter(x => x.previewFailed).length;
    const duplicates = entries.filter(x => x.quote?.duplicateClose && !x.include).length;
    const paid = entries.filter(x => x.paid);
    const selection = batchSelection(ctx);
    const n = selection.entries.length;
    const count = entries.filter(x => x.completed).length;
    const progress = reviewing ? `勾选付款 ${n} 笔 · 运费 ${money(selection.freight)} · 含运费合计 ${money(selection.total)}`
      : ended ? `已付款 ${paid.length} 笔 · 已核实实付 ${money(paid.reduce((sum, x) => sum + cents(x.quote.total), 0) / 100)} · 其余 ${entries.length-paid.length} 笔请查看明细`
      : paying ? `已处理 ${count} / ${n} 笔 · 已付款 ${paid.length} 笔`
      : `正在核对 ${entries.filter(x => x.quote || x.previewFailed).length} / ${entries.length} 笔，尚未下单`;
    const hint = reviewing ? "按 WB 订单分别建单。每笔报价有效期 5 分钟，过期或金额、地址有变化的订单需重新核对。"
      : paying ? "请保持页面打开。停止或关闭后，不再提交后续订单，已发出的请求仍会处理。"
      : ended ? (paid.length === entries.length ? "各笔采购单号和含运费成本已分别记录。" : "请在采购详情中同步待核实或待付款的原单，避免重复采购。")
      : "正在读取 1688 商品规格、库存及运费，关闭可取消后续核价。";
    const previous = node.querySelector(".table-scroll");
    const top = previous?.scrollTop || 0, left = previous?.scrollLeft || 0;
    const header = retry ? `<div class="buy-order"><strong>${e(accountName())} · 沿用各笔原单的地址、规格及数量</strong>
      <span>仅处理已确认关闭、未付款且未发货的采购单。保留原单，按所选新报价分别建单付款。</span></div>` :
      `<div class="buy-order"><strong>${e(accountName())} · 默认收货地址</strong><span>${e(ctx.address)}</span></div>`;
    const button = retry ? `确认新建 ${n} 笔并免密支付 ${money(selection.total)}` : `确认 ${n} 笔并免密支付 ${money(selection.total)}`;
    node.innerHTML = `${header}
      <div class="table-scroll"><table><thead><tr><th>${reviewing ? "付款" : "序号"}</th>
      <th>店铺 / 订单 / 货号</th><th>1688 商品 / 规格${retry ? " / 收货地址" : ""}</th><th>货款 / 运费</th><th>${retry ? "新应付" : "含运费"}</th><th>处理结果</th>
      </tr></thead><tbody>${entries.map((x,i) => batchRow(x,i,phase,retry)).join("")}</tbody></table></div>
      ${failed ? `<span class="error-detail">${failed} 笔核价失败，已排除，不会付款。</span>` : ""}
      ${retry && reviewing && duplicates ? `<div class="batch-duplicate-tip">${duplicates} 笔原单标记为「重复下单」，暂未勾选。请先检查是否已有其他采购单，再逐笔勾选。</div>` : ""}
      <strong class="batch-progress" role="status">${e(progress)}</strong>
      <span class="help">${e(hint)}</span>
      ${retry && reviewing && n ? '<label class="check"><input name="batchRetryChecked" type="checkbox" data-change="buy-retry-ack">我已核对所选原单均未扣款，且对应的 WB 订单没有另行采购</label>' : ""}
      <div class="row-actions">
        ${paying ? ui.btn(ctx.stopped ? "正在停止…" : "停止后续采购", "buy-stop") :
          ui.btn(ended ? "完成" : "关闭", "close")}
        ${reviewing && n ? ui.btn(button, "buy-batch-pay", "", "primary", retry ? "disabled" : "") : ""}
      </div>`;
    node.querySelector(".table-scroll").scrollTo(left, top);
  }

  ui.actions["buy-batch-retry"] = ui.actions["buy-batch"] = async el => {
    const scope = orderSelection();
    const retry = el.dataset.act === "buy-batch-retry";
    const selected = pickedBoxes(retry).filter(box => box.checked).map(box => state.orders.get(box.dataset.order));
    if (!selected.length || selected.length > batchLimit || new Set(selected).size !== selected.length ||
        selected.some(o => !o || batchBlock(o, state.account,retry))) throw Error("请重新勾选本页符合条件的订单。");
    const request = state.openRequest = {};
    const uid = ui.user.id, sid = ui.sid;
    const settings = await buyApi("settings");
    if (state.openRequest !== request || uid !== ui.user?.id || sid !== ui.sid || !el.isConnected ||
        location.hash !== "#orders") return;
    orderSelection(scope);
    const address = settings.addresses?.find(a => a.id === settings.addressId)?.label;
    if ((!retry && !address) || selected.some(o => batchBlock(o, settings,retry)))
      throw Error(retry ? "请检查原买家账号、付款权限和免密签约。" : "请检查 1688 付款权限、免密签约和默认收货地址。");
    buyModal(retry ? "批量重新支付" : "批量一键采购", '<div class="buy-form form buy-batch" id="batchDialog"></div>');
    const ctx = active = {uid, sid, settings, address, retry, node: document.querySelector("#batchDialog"),
      phase: "preview", entries: selected.map(order => ({order, message: "等待核价"}))};
    drawBatch(ctx);
    const queue = [...ctx.entries];
    async function previewNext() {
      while (queue.length && currentBuy(ctx)) {
        const entry = queue.shift();
        const {order} = entry, p = order.purchase;
        entry.message = "核价中";
        drawBatch(ctx);
        try {
          const q = retry
            ? await buyApi("batch-retry-preview", {...orderRef(order), number:p.number, revision:p.revision})
            : await buyApi("batch-preview", {...orderRef(order), addressId: settings.addressId, ...selection(p)});
          verifyPreview({settings, purchase: p}, q);
          if (!retry && q.addressLabel !== address) throw Error("默认地址已变化，请刷新后重新核对。");
          const check = retry && q.duplicateClose;
          Object.assign(entry, {quote:q, include:!check, message:check ? "请核实后勾选" : "核价通过", tone:check ? "warn" : "ok"});
        } catch (error) {
          Object.assign(entry, {message: error.message, tone: "warn", previewFailed: true});
        }
      }
    }
    await Promise.all([previewNext(), previewNext()]);
    if (!currentBuy(ctx)) return;
    ctx.phase = "review";
    drawBatch(ctx);
  };
  ui.actions["buy-include"] = el => {
    const ctx = active;
    if (!ctx || ctx.phase !== "review" || !currentBuy(ctx) || !ctx.node.contains(el)) return;
    const entry = ctx.entries[Number(el.dataset.index)];
    if (!entry?.quote) return;
    entry.include = el.checked;
    entry.message = el.checked ? "核价通过" : "不参与付款";
    entry.tone = el.checked ? "ok" : "warn";
    drawBatch(ctx);
    ctx.node.querySelector(`[data-index="${el.dataset.index}"]`)?.focus({preventScroll:true});
  };
  ui.actions["buy-retry-ack"] = el => {
    const ctx = active;
    if (ctx?.retry && ctx.phase === "review" && currentBuy(ctx) && ctx.node.contains(el))
      ctx.node.querySelector("[data-act=buy-batch-pay]").disabled = !el.checked;
  };
  ui.actions["buy-stop"] = el => {
    const ctx = active;
    if (!ctx || ctx.phase !== "pay" || !currentBuy(ctx) || !ctx.node.contains(el)) return;
    ctx.stopped = true;
    drawBatch(ctx);
  };
  ui.actions["buy-batch-pay"] = async el => {
    const ctx = active;
    if (!ctx || ctx.phase !== "review" || !currentBuy(ctx) || !ctx.node.contains(el)) return;
    const {entries, total} = batchSelection(ctx);
    if (!entries.length) return;
    const retry = ctx.retry;
    if (retry && !ctx.node.querySelector("[name=batchRetryChecked]")?.checked)
      throw Error("请先确认所选原单均未扣款且没有另行采购。");
    const items = entries.map(({order,quote:q}) => ({...orderRef(order),previewId:q.previewId,total:q.total,flow:q.flow,
      ...(retry ? {retryOf:q.retryOf,retryRevision:q.retryRevision,addressId:q.addressId,
        confirmDuplicate:q.duplicateClose === true} : {})}));
    ctx.phase = "pay";
    for (const row of entries) row.message = "等待提交";
    drawBatch(ctx);
    try {
      const ticket = await buyApi(retry ? "batch-retry-confirm" : "batch-confirm",
        {items,total,confirm:true,...(retry ? {notBought:true} : {addressId:ctx.settings.addressId})});
      if (!ticket.batchId || ticket.count !== items.length || ticket.total !== total)
        throw Error("批量确认信息不一致，请重新核价。");
      for (const [i, row] of entries.entries()) {
        if (!currentBuy(ctx) || ctx.stopped) break;
        row.message = "正在提交，请勿重复操作";
        drawBatch(ctx);
        try {
          const result = await buyApi(retry ? "batch-retry-pay" : "batch-pay",
            {...items[i],confirm:true,batchId:ticket.batchId,...(retry ? {notBought:true} : {})});
          if (retry && result.number && result.number === row.quote.retryOf) throw Error("返回的采购单号与原单重复。");
          row.number = result.number;
          row.paid = !!result.number && ["paid","shipped","finished"].includes(result.status)
            && result.total === row.quote.total;
          row.message = row.paid ? "已付款" : result.error || statusLabel(result.status) + "，请核实原单";
          row.tone = row.paid ? "ok" : "warn";
          if (!row.paid && result.status !== "unpaid") ctx.stopped = true;
        } catch (error) {
          row.tone = "warn";
          row.message = error.message || "付款结果待核实";
          if (error.status !== 400) {
            row.message += "，请同步原单核实，勿重复付款。";
            ctx.stopped = true;
          }
        }
        row.completed = true;
      }
    } catch (error) {
      ctx.issue = error.message || "批量确认未通过，请重新核价。";
    } finally {
      for (const row of entries) {
        if (!row.completed) Object.assign(row, {message:ctx.issue || "已停止，未提交", tone:"warn"});
      }
      ctx.phase = "done";
      if (currentBuy(ctx)) drawBatch(ctx);
      if (ctx.uid === ui.user?.id && location.hash === "#orders") await ui.refresh();
    }
  };

  function jobButton(label, action, icon, primary = false) {
    return ui.btn(label, action, icon, primary ? "primary" : "");
  }

  const periods = [["", "全部时间"], ["today", "今天"], ["yesterday", "昨天"],
    ["7", "近 7 天"], ["30", "近 30 天"], ["custom", "自定义时间"]];

  function timeFilter() {
    const {period = "", startDate = "", endDate = ""} = state.range;
    const custom = period === "custom";
    const options = periods.map(([id, label]) =>
      `<option value="${id}"${period === id ? " selected" : ""}>${label}</option>`).join("");
    const start = startDate.includes("T") ? startDate : (startDate || ui.bjDate()) + "T00:00";
    const end = endDate.includes("T") ? endDate : (endDate || ui.bjDate()) + "T23:59";
    return `<label class="field-inline"><span>下单时间（北京）</span>
      <select name="period" data-change="proc-period">${options}</select></label>
      <fieldset class="order-range" aria-label="自定义下单时间" ${custom ? "" : "hidden disabled"}>
        <label>从 <input type="datetime-local" name="startDate" aria-label="开始时间" required value="${e(start)}"></label>
        <label>至 <input type="datetime-local" name="endDate" aria-label="结束时间" required value="${e(end)}"></label>
      </fieldset>`;
  }

  function selectedRange(fields) {
    const period = fields.period.value;
    if (!period) return {};
    if (period === "custom") {
      const startDate = fields.startDate.value, endDate = fields.endDate.value;
      if (!startDate || !endDate) throw Error("请选择下单开始和结束时间。");
      if (startDate > endDate) throw Error("下单开始时间不能晚于结束时间。");
      return {period, startDate, endDate};
    }
    const endDate = ui.bjDate(period === "yesterday" ? -1 : 0);
    const startDate = period === "7" || period === "30" ? ui.bjDate(1 - Number(period)) : endDate;
    return {period, startDate, endDate};
  }

  const pageSizes = [10, 20, 50, 100, 200, 500];
  const validSize = n => Number.isInteger(n) && n >= 1 && n <= 500;
  const pageSizeKey = uid => "wb-fbs-page-size:" + uid;
  function savedPageSize(uid) {
    try {
      const n = Number(localStorage.getItem(pageSizeKey(uid)));
      if (validSize(n)) return n;
    } catch (_) { /* Storage is optional. */ }
    return 50;
  }

  function orderDisplayTools() {
    const custom = !pageSizes.includes(state.pageSize);
    return `<div class="order-display-tools">
      <div role="group" aria-label="取消订单筛选" class="order-visibility">
        ${cancelChoices.map(([mode, label]) =>
          `<button type="button" data-act="proc-cancel-mode" data-mode="${mode}"
            aria-pressed="${state.cancelMode === mode}">${label}</button>`).join("")}
      </div>
      <form class="order-page-size" data-submit="proc-page-size">
        <label class="field-inline">每页显示
          <select class="field" name="pageSize" data-change="proc-size-choice" aria-label="每页显示数量">
            ${pageSizes.map(n => `<option value="${n}"${state.pageSize === n ? " selected" : ""}>${n} 条/页</option>`).join("")}
            <option value="custom"${custom ? " selected" : ""}>自定义</option>
          </select>
        </label>
        <fieldset${custom ? "" : " hidden disabled"}>
          <input class="field" type="number" name="customSize" aria-label="自定义每页条数"
            title="每页可显示 1 至 500 条订单" min="1" max="500" step="1" required value="${state.pageSize}">
          <button class="btn compact" type="submit">应用</button>
        </fieldset>
      </form>
    </div>`;
  }

  ui.pages.orders = async () => {
    const request = state.request = {};
    const uid = ui.user?.id;
    const sid = ui.sid;
    if (state.viewer !== uid) {
      state.viewer = uid;
      state.pageSize = savedPageSize(uid);
      state.cancelMode = "hide";
      state.offset = 0;
      state.search = "";
      state.subjects = [];
      state.range = {};
    }
    if (ui.sid || !ui.isAdmin()) state.subjects = [];
    const onlyAgents = ui.isAdmin() && (ui.sid ? ui.store()?.owner_agent_id != null
      : state.subjects.length > 0 && !state.subjects.includes("main"));
    if (ui.orderFilter === "已取消") {
      state.cancelMode = "only";
      ui.orderFilter = "";
    }
    const choices = states.filter(s => (![batchFilter,retryFilter].includes(s) || (!onlyAgents && ui.can("purchase_pay"))) &&
      (!onlyAgents || s !== reviewFilter) &&
      (state.cancelMode !== "only" || !s || s===reviewFilter || s.startsWith("1688 ")));
    if (!choices.includes(ui.orderFilter)) ui.orderFilter = "";
    const filter = choices.includes(ui.orderFilter) ? ui.orderFilter : "";
    if (state.lastScope !== ui.sid || state.lastFilter !== filter) state.offset = 0;
    state.lastScope = ui.sid;
    state.lastFilter = filter;
    const {pageSize, cancelMode} = state;
    const q = new URLSearchParams({ search: state.search, status: filter, offset: String(state.offset),
      pageSize: String(pageSize), cancelMode });
    const subjects = state.subjects.join(",");
    if (subjects) q.set("agentIds", subjects);
    const {startDate, endDate} = state.range;
    if (startDate) q.set("startDate", startDate);
    if (endDate) q.set("endDate", endDate);
    const filtered = Boolean(state.search || filter || subjects || startDate || cancelMode !== "hide");
    let result = await ui.api("orders?" + q);
    if (request === state.request && !result.items.length && result.total > 0 && state.offset >= result.total) {
      state.offset = Math.floor((result.total - 1) / pageSize) * pageSize;
      q.set("offset", String(state.offset));
      result = await ui.api("orders?" + q);
    }
    const account = onlyAgents ? {} : result.procurement || {};
    if (request === state.request && uid === ui.user?.id && sid === ui.sid) {
      state.rowsOwner = uid;
      state.rowsScope = ui.sid;
      state.rowsSubjects = subjects;
      state.account = account;
      state.orders = new Map(result.items.map(o => [orderKey(o), o]));
      state.orderSelection = {uid, sid, query: {store: sid, ...Object.fromEntries(q)},
        total: result.total, shown: result.items.length};
    }
    const actions =
      (!onlyAgents && ui.isOwner() && ui.user?.id ? jobButton("1688 采购设置", "buy-settings", "sliders") : "") +
      jobButton("同步到本地", "proc-sync-local", "refresh") +
      (!onlyAgents && ui.user?.id ? jobButton("拉取采购快递单号", "proc-track", "box") : "") +
      jobButton("导出订单", "proc-export", "file") +
      jobButton("全量导入飞书", "proc-sync-export", "download", true);
    const tools =
      '<form class="toolbar" data-submit="proc-search"><label class="search-box">' +
      '<input aria-label="搜索订单" name="search" type="search" value="' +
      e(state.search) +
      '" placeholder="订单、货号、店铺、仓库或运单"></label>' +
      '<select name="status" aria-label="按采购状态筛选" data-change="proc-filter">' +
      choices
        .map(
          (s) =>
            '<option value="' +
            e(s) +
            '"' +
            (s === filter ? " selected" : "") +
            ">" +
            e(s || "全部采购状态") +
            "</option>",
        )
        .join("") +
      "</select>" + timeFilter() +
      '<button class="btn" type="submit">查询</button>' +
      (filtered
        ? '<button type="button" class="text-btn" data-act="proc-clear">清除筛选</button>'
        : "") +
      "</form>";
    const table = result.items.length
      ? '<div class="table-scroll"><table class="fbs-orders"><thead><tr>' +
        [
          "商品",
          "订单 / 店铺",
          "出库仓库",
          "下单时间",
          "卖家售价",
          "订单折算额",
          "采购成本（含运费）",
          "成本占比",
          "成本状态",
          "预计利润",
          "采购 / 飞书",
        ]
          .map((t) => "<th>" + t + "</th>")
          .join("") +
        "</tr></thead><tbody>" +
        result.items.map(o => orderRow(o, account)).join("") +
        "</tbody></table></div>"
      : ui.empty(
          filter === reviewFilter ? "当前范围没有待核对的飞书采购差异" :
          filter === retryFilter ? "暂无可批量重新支付的订单" :
          filter === batchFilter ? "暂无可批量采购订单" : filtered ? "没有符合条件的订单" : "暂无 FBS 订单",
          cancelMode === "only" ? "当前范围没有已取消订单，可切换「显示全部」或调整筛选条件。" :
          filter === retryFilter ? "只显示本主体可核验的已关闭采购单，WB 订单需仍待履约。请检查免密签约、筛选条件和原采购记录。" :
          startDate ? "可调整下单时间或清除筛选。" :
          filter === batchFilter ? "请确认免密签约和默认地址，在待采购订单中选择 1688 规格并勾选记忆后保存。" : subjects
            ? "可切换订单主体或清除筛选。" : cancelMode === "hide" ? "已隐藏取消订单，可切换「显示全部」或调整筛选条件。"
            : state.search || filter ? "可调整搜索词或采购状态。"
            : "同步店铺订单后即可查看商品、售价和采购成本。",
        );
    const pager = result.total
      ? '<div class="pager"><span>' +
        e(state.offset + 1) +
        "–" +
        e(Math.min(state.offset + pageSize, result.total)) +
        " / " +
        e(result.total) +
        '</span><button type="button" class="btn compact" data-act="proc-prev"' +
        (state.offset === 0 ? " disabled" : "") +
        '>上一页</button><button type="button" class="btn compact" data-act="proc-next"' +
        (state.offset + pageSize >= result.total ? " disabled" : "") +
        ">下一页</button></div>"
      : "";
    const cutoff = Number(ui.settings.threshold || 25);
    const sheetOwner = ui.isAdmin() && ui.agents.length ? "主账户 · " : "";
    const links = onlyAgents ? "" :
      '<div class="row-actions">' +
      externalSheet(ui.settings, sheetOwner + "新店铺采购表", true, "new") +
      externalSheet(ui.settings, sheetOwner + "老店铺采购表", true, "old") +
      "</div>";
    const rangeLabel = startDate ? " · " + [startDate, ...(startDate === endDate ? [] : [endDate])]
      .map(v => e(v.replace("T", " "))).join(" 至 ") : "";
    return (
      ui.heading("订单与采购", ui.isAdmin() && ui.agents.length
        ? "FBS 订单 · 按各主体设置的采购成本阈值预警" : "FBS 订单 · 成本达到人民币卖家折后售价的 " + e(cutoff) + "% 时预警", actions) +
      ui.feishuAlerts(result.feishuAlerts) +
      (onlyAgents ? "" : signTools(account)) +
      subjectPicker() +
      tools +
      orderDisplayTools() +
      batchToolbar(result.items, account) +
      ui.panel("采购明细 · " + e(result.total.toLocaleString("zh-CN")) + " 笔" + rangeLabel, table + pager, links)
    );
  };

  // Bind tools to the last rendered result, not to unsaved edits in the search form.
  function orderSelection(scope = state.orderSelection) {
    if (!scope || scope !== state.orderSelection || scope.uid !== ui.user?.id || scope.sid !== ui.sid ||
        scope.query.agentIds !== (state.subjects.join(",") || undefined) || location.hash !== "#orders" ||
        document.querySelector("#main").getAttribute("aria-busy") === "true")
      throw Error("订单筛选范围已变化，请刷新后重新打开。");
    return scope;
  }

  function scopeLabel({query: q, sid}) {
    const subject = sid ? ui.store()?.name :
      q.agentIds ? q.agentIds.split(",").map(subjectName).join("、") : "全部正式店铺";
    const time = q.startDate && [q.startDate, ...(q.startDate === q.endDate ? [] : [q.endDate])]
      .map(d => d.replace("T", " ")).join(" 至 ");
    const mode = cancelChoices.find(([id]) => id === q.cancelMode)?.[1];
    return [subject, mode, time && "WB 下单 " + time, q.status, q.search && "搜索「" + q.search + "」"].filter(Boolean).join(" · ");
  }

  const toolsContext = new WeakMap();
  ui.actions["proc-track"] = async () => {
    const scope = orderSelection();
    const yesterday = ui.bjDate(-1);
    buyModal("拉取采购快递单号", `<form class="form buy-form order-tracking" data-submit="proc-track-run">
      <div class="buy-order"><strong>当前筛选 · 包含全部页</strong><span>${e(scopeLabel(scope))}</span>
        <span>仅查询${e(accountName())}已付款的采购单，含已发货和已完成订单。</span></div>
      <label>1688 采购付款日期（北京）
        <select name="paidPeriod"><option value="">全部采购日期</option>
          <option value="yesterday">昨天采购（${yesterday}）</option><option value="today">今天采购</option>
          <option value="7">近 7 天采购</option><option value="custom">自定义日期</option></select></label>
      <fieldset class="order-paid-range" hidden disabled>
        <label>从<input type="date" name="paidFrom" required value="${yesterday}"></label>
        <label>至<input type="date" name="paidTo" required value="${yesterday}"></label>
      </fieldset>
      <label class="check"><input type="checkbox" name="includeTracked"${scope.query.status === "1688 已有快递单号" ? " checked" : ""}>同时更新已有单号的订单，补查拆包或补发的快递</label>
      <div class="order-track-count" role="status" aria-live="polite"></div>
      <div class="help">要整理昨天发货的快递，请保留「全部采购日期」，避免漏掉更早的采购单。拉取后可在「导出订单」中仅导出昨日发货的包裹。</div>
      <div class="row-actions">${ui.btn("取消", "close")}<button class="btn primary" type="submit" disabled>开始拉取</button></div>
    </form>`);
    const form = document.querySelector(".order-tracking");
    const ctx = {scope};
    toolsContext.set(form, ctx);
    form.addEventListener("change", () => previewTracking(form, ctx));
    await previewTracking(form, ctx);
  };

  async function previewTracking(form, ctx) {
    const id = ctx.request = {};
    const fields = form.elements;
    const range = form.querySelector("fieldset");
    const button = form.querySelector('[type="submit"]');
    const info = form.querySelector(".order-track-count");
    const period = fields.paidPeriod.value;
    range.hidden = range.disabled = period !== "custom";
    const body = {...ctx.scope.query, includeTracked: fields.includeTracked.checked};
    button.disabled = true;
    ctx.body = null;
    info.textContent = "正在核对可查询的采购单…";
    try {
      orderSelection(ctx.scope);
      if (period === "custom") {
        body.paidFrom = fields.paidFrom.value;
        body.paidTo = fields.paidTo.value;
        if (!body.paidFrom || !body.paidTo || body.paidFrom > body.paidTo)
          throw Error("请选择有效的采购付款日期范围。");
      } else if (period) {
        body.paidTo = ui.bjDate(period === "yesterday" ? -1 : 0);
        body.paidFrom = period === "7" ? ui.bjDate(-6) : body.paidTo;
      }
      const counts = await ui.api("orders/tracking-preview", body);
      if (ctx.request !== id || !form.isConnected) return;
      const excluded = [counts.unbound && `${counts.unbound} 笔需核对原买家授权`,
        counts.busy && `${counts.busy} 笔正在同步`].filter(Boolean).join("，");
      info.innerHTML = `<strong>本次可拉取 ${e(counts.eligible)} 笔</strong>
        <span>待取单号 ${e(counts.missing)} 笔 · 已有单号 ${e(counts.existing)} 笔</span>
        ${counts.undated && !body.includeTracked ? `<span>其中 ${e(counts.undated)} 笔已有单号但缺发货时间，可勾选上方选项补查。</span>` : ""}
        ${excluded ? `<span class="error-detail">已排除 ${e(excluded)}</span>` : ""}`;
      ctx.body = counts.eligible > 0 ? body : null;
      button.disabled = !ctx.body;
    } catch (err) {
      if (ctx.request === id) info.textContent = err.message;
    }
  }

  ui.actions["proc-track-run"] = async form => {
    const ctx = toolsContext.get(form);
    if (!ctx?.body || ctx.busy) return;
    orderSelection(ctx.scope);
    ctx.busy = true;
    form.inert = true;
    try {
      const task = await ui.api("orders/tracking", ctx.body);
      if (form.isConnected && document.querySelector("#modal").open) ui.close();
      await ui.watch(task, {store:ctx.scope.sid, page:"orders"});
    } finally {
      ctx.busy = false;
      form.inert = false;
    }
  };

  ui.actions["proc-export"] = async () => {
    const scope = orderSelection();
    if (!scope.total) throw Error("当前筛选没有可导出的订单。");
    const options = await ui.api("orders/export-fields");
    orderSelection(scope);
    const key = "wb-order-fields:" + scope.uid;
    let preset = options.common;
    try {
      const saved = JSON.parse(localStorage.getItem(key) || "null");
      if (Array.isArray(saved) && saved.length) preset = saved;
    } catch (_) { /* Storage may be unavailable in private windows. */ }
    const groups = options.groups.map(g => `<fieldset><legend>${e(g.title)}</legend><div>
      ${g.fields.map(([k, label]) => `<label class="check"><input type="checkbox" name="column" value="${e(k)}"
        ${preset.includes(k) ? "checked" : ""}>${e(label)}</label>`).join("")}</div></fieldset>`).join("");
    buyModal("导出 FBS 订单", `<form class="buy-form form order-export" data-submit="proc-download">
      <div class="export-scope"><div><strong>导出范围</strong><div class="help">${e(scopeLabel(scope))}</div></div>
        <select name="scope" aria-label="导出范围"><option value="matches">全部筛选结果（${e(scope.total)} 笔）</option>
        <option value="page">当前页（${e(scope.shown)} 笔）</option></select></div>
      <div class="export-actions"><strong>选择导出字段</strong>
        ${[["common","常用字段"],["logistics","物流清单"],["review","飞书核对"],["all","全选"],["none","清空"]]
          .map(([id,label]) => `<button class="btn compact" type="button" data-preset="${id}">${label}</button>`).join("")}
      </div>
      <div class="export-fields">${groups}</div>
      <label class="check" title="只保留 1688 明确返回昨日发货时间的包裹，同单其他包裹不会导出。">
        <input type="checkbox" name="shipmentDate" value="${ui.bjDate(-1)}">仅导出昨日发货的包裹（北京 ${ui.bjDate(-1)}，不含发货时间未知的包裹）</label>
      <div class="export-bottom"><span role="status" aria-live="polite"></span>
        <div class="row-actions">${ui.btn("取消", "close")}<button type="submit" class="btn primary">导出 Excel</button></div></div>
    </form>`);
    const form = document.querySelector(".order-export");
    const checks = [...form.querySelectorAll("[name=column]")];
    toolsContext.set(form, {scope, key, checks});
    function update() {
      const n = checks.filter(el => el.checked).length;
      form.querySelector("[role=status]").textContent = `已选 ${n} / ${checks.length} 项`;
      form.querySelector("[type=submit]").disabled = !n;
    }
    form.addEventListener("change", update);
    form.addEventListener("click", ev => {
      const id = ev.target.dataset.preset;
      if (!id) return;
      checks.forEach(box => { box.checked = id === "all" || !!options[id]?.includes(box.value); });
      update();
    });
    update();
  };

  ui.actions["proc-download"] = async form => {
    const ctx = toolsContext.get(form);
    if (!ctx || ctx.busy) return;
    const scope = orderSelection(ctx.scope);
    const columns = ctx.checks.filter(el => el.checked).map(el => el.value);
    if (!columns.length) throw Error("请至少选择一项导出字段。");
    const button = form.querySelector("[type=submit]");
    ctx.busy = true;
    form.inert = true;
    button.textContent = "生成中…";
    try {
      const shipmentDate = form.elements.shipmentDate;
      const file = await ui.api("orders/export", {...scope.query, columns, scope: form.elements.scope.value,
        ...(shipmentDate.checked ? {shipmentDate:shipmentDate.value} : {})});
      if (!form.isConnected || !document.querySelector("#modal").open || scope.uid !== ui.user?.id || scope.sid !== ui.sid) return;
      const a = document.createElement("a");
      a.download = "FBS订单-" + ui.bjDate() + ".xlsx";
      const href = a.href = URL.createObjectURL(file);
      document.body.append(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(href), 30000);
      try { localStorage.setItem(ctx.key, JSON.stringify(columns)); } catch (_) { /* Optional preference. */ }
      ui.close();
      ui.toast("Excel 已生成，已开始下载。");
    } finally {
      button.textContent = "导出 Excel";
      form.inert = false;
      ctx.busy = false;
    }
  };

  ui.actions["proc-all-stores"] = () => ui.actions["pick-shop"]({value: ""});
  ui.actions["proc-subject"] = async (el) => {
    if (!ui.isAdmin() || ui.sid) return;
    const id = el.dataset.subject;
    state.subjects = !id ? [] : state.subjects.includes(id)
      ? state.subjects.filter(value => value !== id) : [...state.subjects, id];
    state.offset = 0;
    await ui.refresh();
  };
  ui.actions["proc-search"] = async (form) => {
    state.range = selectedRange(form.elements);
    state.search = form.elements.search.value.trim();
    ui.orderFilter = form.elements.status.value;
    state.offset = 0;
    await ui.refresh();
  };
  ui.actions["proc-clear"] = async () => {
    state.search = "";
    state.cancelMode = "hide";
    state.subjects = [];
    state.range = {};
    state.offset = 0;
    ui.orderFilter = "";
    await ui.refresh();
  };
  ui.actions["proc-cancel-mode"] = async el => {
    const mode = el.dataset.mode;
    if (mode === state.cancelMode || !cancelChoices.some(([id]) => mode === id)) return;
    state.cancelMode = mode;
    state.offset = 0;
    await ui.refresh();
  };
  ui.actions["proc-size-choice"] = el => {
    const fieldset = el.form.querySelector("fieldset");
    fieldset.disabled = fieldset.hidden = el.value !== "custom";
    if (fieldset.hidden) return ui.actions["proc-page-size"](el.form);
    const input = el.form.elements.customSize;
    input.focus();
    input.select();
  };
  ui.actions["proc-page-size"] = async form => {
    const fields = form.elements;
    const size = fields.pageSize.value === "custom" ? Number(fields.customSize.value) : Number(fields.pageSize.value);
    if (!validSize(size)) throw Error("每页显示数量须为 1 至 500 之间的整数。");
    if (size === state.pageSize) return;
    state.pageSize = size;
    state.offset = 0;
    try { localStorage.setItem(pageSizeKey(ui.user?.id), String(size)); } catch (_) { /* Use the current session. */ }
    await ui.refresh();
  };
  ui.actions["proc-filter"] = el => ui.actions["proc-search"](el.form);
  ui.actions["proc-period"] = el => {
    const group = el.form.querySelector(".order-range");
    group.hidden = group.disabled = el.value !== "custom";
    if (group.hidden) return ui.actions["proc-search"](el.form);
    el.form.elements.startDate.focus();
  };
  ui.actions["proc-prev"] = async () => {
    state.offset = Math.max(0, state.offset - state.pageSize);
    await ui.refresh();
  };
  ui.actions["proc-next"] = async () => {
    state.offset += state.pageSize;
    await ui.refresh();
  };
  ui.actions["proc-go-settings"] = () => {
    location.hash = "settings";
  };
  async function syncOrders(sendToSheet) {
    const body = {export: sendToSheet};
    if (location.hash === "#orders") {
      if (state.rowsOwner !== ui.user?.id || state.rowsScope !== ui.sid || state.rowsSubjects !== state.subjects.join(","))
        throw Error("正在切换订单范围，请稍后再同步。");
      if (state.rowsSubjects) body.agentIds = state.rowsSubjects;
    }
    return ui.watch(await ui.api("sync", body));
  }
  ui.actions["proc-sync-local"] = () => syncOrders(false);
  ui.actions["proc-recheck-prices"] = async () => ui.watch(await ui.api("orders/recheck-prices", {}));
  ui.actions["proc-sync-export"] = () => syncOrders(true);
  ui.actions["proc-poll-costs"] = async () => ui.watch(await ui.api("feishu/costs", {}));
  ui.actions["proc-prepare-sheet"] = async (el) => {
    const group = el?.dataset?.group || "new";
    await ui.api("feishu/prepare", { group });
    ui.toast((group === "old" ? "老店铺" : "新店铺") + "飞书采购表已就绪");
    await ui.refresh();
  };
  ui.actions["proc-check-sheet"] = async (el) => {
    const group = el?.dataset?.group || "new";
    const result = await ui.api("feishu/check", { group });
    ui.toast(result.message);
  };

  ui.pages.settings = async () => {
    const settings = await ui.api("settings");
    ui.settings = settings;
    const beijingTime = (value) => {
      if (!value) return "";
      const date = new Date(value);
      if (!Number.isFinite(date.getTime())) return "";
      return date.toLocaleString("zh-CN", {
        timeZone: "Asia/Shanghai", hour12: false, year: "numeric",
        month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
      });
    };
    const nextRun = beijingTime(settings.purchaseNextRun);
    const costNextRun = beijingTime(settings.costNextRun);
    const costLastSync = beijingTime(settings.costLastSync * 1000);
    const lastReconcile = beijingTime(settings.purchaseReconcileLastAt * 1000);
    const since = beijingTime(settings.purchaseSince);
    const oldSinceDate = String(settings.feishu_old_since || "").slice(0, 10);
    const access =
      '<div class="panel-body form">' +
      '<label class="check"><input name="feishu_monthly" type="checkbox"' +
      (settings.feishu_monthly === "1" ? " checked" : "") +
      '>按月自动新建 Sheet 页（如 2026-12、2027-01，按北京时间下单月份归类）</label>' +
      '<label>新店铺电子表格链接<input type="url" name="feishu_url" required value="' +
      e(settings.feishu_url) +
      '" placeholder="https://企业.feishu.cn/wiki/…"></label>' +
      '<label>老店铺电子表格链接<input type="url" name="feishu_old_url" value="' +
      e(settings.feishu_old_url || "") +
      '" placeholder="https://企业.feishu.cn/sheets/…（老店铺分组订单写入此表）"></label>' +
      '<label>老店铺订单起始日期（北京）<input type="date" name="feishu_old_since" value="' +
      e(oldSinceDate) +
      '"><span class="hint">设置后，老店铺仅将此日期及之后的订单写入老店铺采购表，避免回填更早的旧单。</span></label>' +
      '<label>飞书 App ID<input type="text" name="feishuApp" value="' +
      e(settings.feishuApp) +
      '" placeholder="cli_…" autocomplete="off"></label>' +
      '<label>飞书 App Secret<input type="password" name="feishuSecret" placeholder="' +
      (settings.feishuConnected ? "已保存，留空保留当前凭据" : "输入应用密钥") +
      '" autocomplete="new-password"></label>' +
      '<p class="help">保存前会验证 App ID 与 App Secret。验证失败将保留原设置。更新凭据不会立即导入订单。</p>' +
      '<p class="help">自建飞书应用授权必看：① 在飞书开放平台开启权限 <code>sheets:spreadsheet</code>（若链接含 <code>/wiki/</code> 还须开启 <code>wiki:wiki:readonly</code>），并点击「创建版本并发布」后生效；② 在目标飞书表格右上角「添加文档应用」里将该应用设为「可编辑」。</p></div>';
    const schedule =
      '<div class="panel-body form"><label class="check"><input name="schedule_enabled" type="checkbox"' +
      (settings.schedule_enabled === "1" ? " checked" : "") +
      '>启用每日定时导入飞书和采购成本轮询</label><div class="form-grid">' +
      '<label>每日导入时间（北京时间）<input type="time" name="daily_time" required value="' +
      e(settings.daily_time || "09:00") +
      '"></label>' +
      '<label>成本轮询间隔（分钟）<input type="number" min="1" max="1440" step="1" name="cost_interval" required value="' +
      e(settings.cost_interval || "30") +
      '"></label></div>' +
      '<label class="check"><input name="cost_schedule_enabled" type="checkbox"' +
      (settings.cost_schedule_enabled === "1" ? " checked" : "") +
      '>启用每日采购成本定时拉取（汇总到运营总览）</label>' +
      '<label>每日成本拉取时间（北京时间）<input type="time" name="cost_daily_time" required value="' +
      e(settings.cost_daily_time || "22:00") +
      '"><span class="hint">按设定时间自动从飞书采购表拉取最新成本，汇总并展示到「运营总览」每日采购成本统计中。</span></label>' +
      '<label>成本预警阈值（%）<input type="number" min="0" max="1000" step="any" name="threshold" required value="' +
      e(settings.threshold || "25") +
      '"><span class="hint">采购成本 ÷ 下单时人民币卖家折后价，达到阈值即预警，飞书整行标红。售价未核实时，订单显示待核价。</span></label>' +
      '<p class="help">每日将新增 FBS 订单的单号、人民币卖家折后售价、商品图片和北京时间写入飞书。采购人员在飞书填写采购成本，工作台自动拉取到「运营总览」并标记超阈值预警。</p>' +
      '<p class="help">每天仅在设定时间自动导入一次，同时查漏补单，按下单时间排序。老店铺遵循上方起始日期。错过或失败的订单留到下次定时导入，急需时可点「全量导入飞书」。</p>' +
      '<p class="help">其他时段刷新 WB 订单只更新工作台。成本轮询和每日成本拉取仅处理飞书已有的订单，不会新增订单行。</p>' +
      (lastReconcile
        ? '<p class="help">最近核对（北京） ' + e(lastReconcile) + '　' + e(settings.purchaseReconcileDetail) + '</p>'
        : settings.schedule_enabled === "1" ? '<p class="help">等待首次定时导入。</p>' : '') +
      (nextRun ? '<p class="help">下次导入（北京） ' + e(nextRun) + "</p>" : "") +
      (costNextRun ? '<p class="help">下次每日成本拉取（北京） ' + e(costNextRun) + "</p>" : "") +
      (costLastSync
        ? '<p class="help">最近成本拉取 ' + e(costLastSync) + (settings.costLastDetail ? "（" + e(settings.costLastDetail) + "）" : "") + "</p>"
        : "") +
      (since
        ? '<p class="help">自动导入下单时间自 ' + e(since) +
          "（北京）起的订单。已导出的订单会补齐后续取得的售价和图片。</p>"
        : '<p class="help">首次按设定时间运行，从上一个每日导入时点开始收单。</p>') +
      "</div>";
    const manual =
      '<div class="panel-body row-actions">' +
      jobButton("同步到本地", "proc-sync-local", "refresh") +
      jobButton("重查待核售价", "proc-recheck-prices", "refresh") +
      jobButton("全量导入飞书", "proc-sync-export", "download") +
      jobButton("回读飞书采购成本", "proc-poll-costs", "wallet") +
      (externalSheet(settings, "打开新店铺采购表", false, "new") || jobButton("准备新店铺表", "proc-prepare-sheet", "file")) +
      (settings.feishu_old_url
        ? externalSheet(settings, "打开老店铺采购表", false, "old") ||
          ui.btn("准备老店铺表", "proc-prepare-sheet", "file", "", 'data-group="old"')
        : "") +
      '</div><p class="panel-body help">全量导入会按店铺分组分别写入新店铺、老店铺采购表，并按北京时间下单时间从早到晚排列。按月模式下，工作台会按订单月份建 Sheet。回读成本同时自动补齐新核准的待核售价。</p>';
    const checkBtns =
      '<div class="row-actions">' +
      ui.btn("验证新店表", "proc-check-sheet", "link", "compact", 'data-group="new"') +
      (settings.feishu_old_url
        ? ui.btn("验证老店表", "proc-check-sheet", "link", "compact", 'data-group="old"')
        : "") +
      "</div>";
    return (
      ui.heading("工作台设置", "飞书采购表、定时同步与成本预警") +
      '<form class="stack-panels settings-form" data-submit="proc-save-settings"><div class="two-col">' +
      ui.panel("飞书电子表格", access, checkBtns) +
      '<div class="set-col">' +
      ui.panel("同步与预警", schedule) +
      "</div></div>" +
      '<div class="row-actions"><button type="submit" class="btn primary">保存设置</button></div></form>' +
      '<div class="settings-form" style="margin-top:18px">' +
      ui.panel("手动同步", manual) +
      "</div>"
    );
  };

  ui.actions["proc-save-settings"] = async (form) => {
    const data = new FormData(form);
    const body = {};
    for (const name of ["feishu_url", "feishu_old_url", "feishu_old_since", "daily_time", "cost_daily_time", "cost_interval", "threshold"]) {
      body[name] = String(data.get(name) || "").trim();
    }
    body.schedule_enabled = data.has("schedule_enabled") ? "1" : "0";
    body.cost_schedule_enabled = data.has("cost_schedule_enabled") ? "1" : "0";
    body.feishu_monthly = data.has("feishu_monthly") ? "1" : "0";
    const app = String(data.get("feishuApp") || "").trim();
    const secret = String(data.get("feishuSecret") || "").trim();
    if (secret || app !== String(ui.settings.feishuApp || "")) {
      if (!app || !secret) throw new Error("更换飞书应用时，请同时填写 App ID 和 App Secret。");
      body.feishuApp = app;
      body.feishuSecret = secret;
    }
    ui.settings = await ui.api("settings", body);
    form.elements.feishuSecret.value = "";
    ui.toast(secret ? "飞书应用鉴权通过，设置已保存" : "设置已保存");
    await ui.refresh();
  };
})();
