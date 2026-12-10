/* global ui, icon */
(() => {
  const { e, btn } = ui;
  const st = {
    type: "",
    status: "",
    search: "",
    refresh: false,
    items: [],
    modal: null,
  };

  function fmtDate(raw) {
    if (!raw) return "—";
    const d = new Date(raw);
    if (Number.isNaN(d.getTime())) return String(raw);
    return d.toLocaleString("zh-CN", {
      timeZone: "Asia/Shanghai",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    });
  }

  function typeBadge(type) {
    return type === "auto"
      ? ui.badge("自动促销 · auto", "warn")
      : ui.badge("常规促销 · regular", "good");
  }

  function statusBadge(status, label) {
    const tone = status === "active" ? "good" : status === "upcoming" ? "warn" : "";
    return ui.badge(label || status, tone);
  }

  function boostText(ranging) {
    if (!Array.isArray(ranging) || !ranging.length) return "—";
    return ranging
      .map((r) => `≥${Number(r.participationRate || 0)}%→+${Number(r.boost || 0)}%权重`)
      .join(" / ");
  }

  function findItem(storeId, promoId) {
    return st.items.find(
      (x) => String(x.storeId) === String(storeId) && Number(x.promotionId) === Number(promoId),
    );
  }

  function renderMetrics(s) {
    return `<section class="metrics">
      <article class="metric"><span class="tile-icon amber">${icon("alert")}</span><div><small>自动促销（进行中/即将）</small><strong>${e(s.autoActiveOrUpcoming || 0)}</strong><em>共 ${e(s.autoPromos || 0)} 场 · ${e(s.totalStores || 0)} 店</em></div></article>
      <article class="metric"><span class="tile-icon purple">${icon("tag")}</span><div><small>自动促销已参与 / 排除</small><strong>${e(s.autoInAction || 0)} / ${e(s.autoExceptions || 0)}</strong><em>未参与 ${e(s.autoNotInAction || 0)} 件商品</em></div></article>
      <article class="metric"><span class="tile-icon green">${icon("check")}</span><div><small>常规促销（支持直报）</small><strong>${e(s.regularPromos || 0)}</strong><em>支持工作台选品批量加入</em></div></article>
      <article class="metric"><span class="tile-icon">${icon("calendar")}</span><div><small>活动日历总数</small><strong>${e(s.totalPromos || 0)}</strong><em>${s.failedStores ? `另有 ${e(s.failedStores)} 店读取受限` : "近 7 天至未来 60 天"}</em></div></article>
    </section>`;
  }

  function renderTable(items) {
    if (!items.length) {
      return ui.empty("暂无匹配的促销活动", "可放宽筛选条件，或确认店铺令牌已开启「价格与折扣」权限。");
    }
    const rows = items
      .map((item) => {
        const portalBtn = `<a class="btn compact" target="_blank" rel="noopener noreferrer" href="${e(item.portalUrl)}">WB 后台处理 ↗</a>`;
        const ops =
          item.type === "auto"
            ? `<div class="row-actions">${btn("详情/规则", "promoDetail", "info", "compact", `data-store="${e(item.storeId)}" data-promo="${e(item.promotionId)}"`)}${portalBtn}</div>`
            : `<div class="row-actions">${btn("查看商品 / 批量加入", "promoItems", "tag", "compact primary", `data-store="${e(item.storeId)}" data-promo="${e(item.promotionId)}"`)}${btn("详情", "promoDetail", "info", "compact", `data-store="${e(item.storeId)}" data-promo="${e(item.promotionId)}"`)}</div>`;
        return `<tr>
          <td><strong>${e(item.storeName)}</strong></td>
          <td><div><strong>${e(item.name)}</strong></div><div class="tiny mono">活动 ID #${e(item.promotionId)}</div></td>
          <td>${typeBadge(item.type)}<div class="tiny">${statusBadge(item.status, item.statusLabel)}</div></td>
          <td><div class="tiny">起：${e(fmtDate(item.startDateTime))}</div><div class="tiny">止：${e(fmtDate(item.endDateTime))}</div></td>
          <td>
            <div>已参与 <b>${e(item.inActionTotal)}</b> · 可报名 <b>${e(item.notInActionTotal)}</b></div>
            <div class="tiny">排除 ${e(item.exceptionCount)} · 参与率 ${e(item.participationPct)}%</div>
            <div class="tiny">${e(boostText(item.ranging))}</div>
          </td>
          <td>${ops}</td>
        </tr>`;
      })
      .join("");
    return `<div class="table-scroll"><table>
      <thead><tr><th>店铺</th><th>促销活动</th><th>类型 / 状态</th><th>起止时间（北京）</th><th>参与情况与加权</th><th>操作</th></tr></thead>
      <tbody>${rows}</tbody>
    </table></div>`;
  }

  ui.pages.promotions = async () => {
    const formalStores = ui.stores.filter((x) => !x.sandbox);
    if (!formalStores.length) {
      return ui.heading("促销活动") + ui.empty("暂无正式店铺", "促销日历仅适用于正式 WB 店铺，请先在店铺管理接入。");
    }
    if (ui.sid && ui.store()?.sandbox) {
      return ui.heading("促销活动") + ui.empty("沙盒不支持促销接口", "请切换至正式店铺或全部授权店铺查看促销日历。");
    }
    const qs = new URLSearchParams();
    if (ui.sid) qs.set("store", ui.sid);
    if (st.type) qs.set("type", st.type);
    if (st.status) qs.set("status", st.status);
    if (st.search) qs.set("search", st.search);
    if (st.refresh) qs.set("refresh", "1");
    st.refresh = false;
    const data = await ui.api("promotions?" + qs.toString());
    st.items = data.items || [];
    const curStore = ui.sid ? ui.store()?.name : `全部授权正式店（${data.summary?.totalStores || formalStores.length} 家）`;
    const warns = (data.warnings || []).length
      ? `<div class="notice warn">部分店铺读取异常：${e(data.warnings.slice(0, 5).join("；"))}${data.warnings.length > 5 ? ` 等 ${data.warnings.length} 家` : ""}</div>`
      : "";
    const toolbar = `<form class="toolbar" data-submit="promoSearchForm">
      <input name="q" value="${e(st.search)}" placeholder="搜索活动名称、ID 或店铺名" style="min-width:210px">
      <select name="type" data-change="promoFilterChange">
        <option value="" ${!st.type ? "selected" : ""}>全部活动类型</option>
        <option value="auto" ${st.type === "auto" ? "selected" : ""}>仅自动促销 (auto)</option>
        <option value="regular" ${st.type === "regular" ? "selected" : ""}>仅常规促销 (regular)</option>
      </select>
      <select name="status" data-change="promoFilterChange">
        <option value="" ${!st.status ? "selected" : ""}>全部时间状态</option>
        <option value="active" ${st.status === "active" ? "selected" : ""}>进行中</option>
        <option value="upcoming" ${st.status === "upcoming" ? "selected" : ""}>即将开始</option>
        <option value="ended" ${st.status === "ended" ? "selected" : ""}>已结束</option>
      </select>
      <button class="btn compact" type="submit">${icon("search")}筛选</button>
      ${btn("强制刷新日历", "promoRefresh", "refresh", "compact primary")}
    </form>`;
    const notice = `<div class="notice"><strong>API 能力说明：</strong>工作台支持实时拉取多店铺全部促销日历，并可对 <strong>常规促销（regular）</strong> 直接查看商品及批量报名；<strong>平台自动促销（auto）</strong> 因 WB 官方 API 限制（商品清单返回 422 且无退出/最低限价接口），工作台负责监控与风险预警，如需设置排除商品、最低限价或退出自动促销，请点右侧「WB 后台处理 ↗」进入卖家中心。</div>`;
    return (
      ui.heading("促销活动", curStore) +
      renderMetrics(data.summary || {}) +
      notice +
      warns +
      toolbar +
      `<section class="panel"><div class="section-head"><h2>促销活动日历（${e(st.items.length)} 场）</h2></div>${renderTable(st.items)}</section>`
    );
  };

  ui.actions.promoFilterChange = (el) => {
    const f = el.form;
    st.type = f.elements.type.value;
    st.status = f.elements.status.value;
    st.search = f.elements.q.value.trim();
    return ui.refresh();
  };
  ui.actions.promoSearchForm = (form) => {
    st.type = form.elements.type.value;
    st.status = form.elements.status.value;
    st.search = form.elements.q.value.trim();
    return ui.refresh();
  };
  ui.actions.promoRefresh = () => {
    st.refresh = true;
    return ui.refresh();
  };

  ui.actions.promoDetail = (el) => {
    const item = findItem(el.dataset.store, el.dataset.promo);
    if (!item) throw Error("找不到该活动明细，请刷新列表。");
    const adv = (item.advantages || []).map((a) => `<span class="badge good">${e(a)}</span>`).join(" ");
    const rules = (item.ranging || [])
      .map((r) => `<li>活动商品占比 ≥ ${e(r.participationRate)}% 时：搜索加权 +${e(r.boost)}%</li>`)
      .join("");
    ui.modal(
      `${item.name} · ${item.storeName}`,
      `<div class="stack-panels">
        <div>${typeBadge(item.type)} ${statusBadge(item.status, item.statusLabel)} <span class="tiny mono">ID #${e(item.promotionId)}</span></div>
        <p class="tiny">时间：${e(fmtDate(item.startDateTime))} ~ ${e(fmtDate(item.endDateTime))}</p>
        <p class="tiny">已参与 <b>${e(item.inActionTotal)}</b> 件（余量 ${e(item.inActionLeftovers)}） · 未参与 <b>${e(item.notInActionTotal)}</b> 件（余量 ${e(item.notInActionLeftovers)}） · 已排除 <b>${e(item.exceptionCount)}</b> 件 · 参与率 <b>${e(item.participationPct)}%</b></p>
        ${adv ? `<div>${adv}</div>` : ""}
        ${rules ? `<ul style="margin:0;padding-left:18px;font-size:12px">${rules}</ul>` : ""}
        <div class="panel" style="padding:12px;background:var(--bg);white-space:pre-wrap;font-size:12px;max-height:220px;overflow:auto">${e(item.description || "暂无平台活动说明。")}</div>
        <div class="row-actions">
          ${btn("关闭", "close")}
          ${
            item.type === "auto"
              ? `<a class="btn primary" target="_blank" rel="noopener noreferrer" href="${e(item.portalUrl)}">前往 WB 后台处理自动促销 ↗</a>`
              : btn("查看商品 / 批量加入", "promoItems", "tag", "primary", `data-store="${e(item.storeId)}" data-promo="${e(item.promotionId)}"`)
          }
        </div>
      </div>`,
    );
  };

  async function loadPromoItemsModal() {
    const m = st.modal;
    if (!m) return;
    const qs = new URLSearchParams({
      store: m.storeId,
      promotionId: String(m.promotionId),
      inAction: m.inAction ? "1" : "0",
      page: String(m.page),
      pageSize: String(m.pageSize),
      search: m.search,
    });
    const res = await ui.api("promotions/nomenclatures?" + qs.toString());
    m.items = res.items || [];
    m.promotion = res.promotion || {};
    m.hasMore = Boolean(res.hasMore);
    m.total = Number(res.total || 0);
    m.selected = new Set();

    const rowsHtml = m.items.length
      ? m.items
          .map(
            (r) => `<tr>
              <td>${m.inAction ? "" : `<input type="checkbox" class="promo-chk" data-nm="${e(r.nmId)}">`}</td>
              <td><strong>${e(r.vendorCode || "—")}</strong><div class="tiny mono">WB ${e(r.nmId)}</div></td>
              <td>${e(r.price ?? "—")} ${e(r.currency)}<div class="tiny">折扣 ${e(r.discount ?? "—")}%</div></td>
              <td><b>${e(r.planPrice ?? "—")} ${e(r.currency)}</b><div class="tiny">计划折扣 ${e(r.planDiscount ?? "—")}%</div></td>
            </tr>`,
          )
          .join("")
      : `<tr><td colspan="4"><p class="meta" style="text-align:center">当前分类下暂无商品。</p></td></tr>`;

    const actionBar = m.inAction
      ? `<p class="notice warn">WB 官方 API 仅支持通过工作台查看已加入商品与批量新增报名；若需从已参与活动中退出特定商品，请点击右侧前往 WB 卖家后台操作：<a target="_blank" rel="noopener noreferrer" href="${e(findItem(m.storeId, m.promotionId)?.portalUrl || "https://seller.wildberries.cn/promo-calendar")}">打开促销日历 ↗</a></p>`
      : `<div class="toolbar">
          <label style="display:inline-flex;align-items:center;gap:6px;font-size:12px"><input type="checkbox" id="promoUploadNow" ${m.uploadNow ? "checked" : ""}><span>立即生效（取消勾选则在活动开始时自动生效）</span></label>
          ${btn("批量加入勾选商品", "promoJoinSelected", "check", "compact primary")}
          ${btn("一键加入全部未参与商品", "promoJoinAllOpen", "plus", "compact")}
        </div>`;

    ui.modal(
      `${m.promotion.name || "常规促销商品"} · ${m.storeName}`,
      `<div class="stack-panels">
        <div class="tabs">
          <button type="button" class="${!m.inAction ? "on" : ""}" data-act="promoTab" data-in="0">未加入可报名 (${e(m.promotion.notInActionTotal ?? 0)})</button>
          <button type="button" class="${m.inAction ? "on" : ""}" data-act="promoTab" data-in="1">已加入 (${e(m.promotion.inActionTotal ?? 0)})</button>
        </div>
        <form class="toolbar" data-submit="promoItemSearch">
          <input name="q" value="${e(m.search)}" placeholder="按卖家货号或 WB 编号过滤">
          <select name="pageSize" data-change="promoItemPageSize">
            <option value="20" ${m.pageSize === 20 ? "selected" : ""}>20 / 页</option>
            <option value="50" ${m.pageSize === 50 ? "selected" : ""}>50 / 页</option>
            <option value="100" ${m.pageSize === 100 ? "selected" : ""}>100 / 页</option>
          </select>
          <button class="btn compact" type="submit">搜索</button>
        </form>
        ${actionBar}
        <div class="table-scroll" style="max-height:330px">
          <table>
            <thead><tr><th style="width:32px">${m.inAction ? "" : '<input type="checkbox" id="promoCheckAll">'}</th><th>卖家货号 / WB 编号</th><th>现售价与折扣</th><th>活动要求价 / 计划折扣</th></tr></thead>
            <tbody>${rowsHtml}</tbody>
          </table>
        </div>
        <div class="row-actions">
          <span class="tiny">第 ${e(m.page)} 页 · 共约 ${e(m.total)} 件</span>
          ${m.page > 1 ? btn("上一页", "promoPagePrev", "", "compact") : ""}
          ${m.hasMore ? btn("下一页", "promoPageNext", "", "compact") : ""}
          ${btn("关闭", "close")}
        </div>
      </div>`,
    );

    const allChk = document.getElementById("promoCheckAll");
    if (allChk) {
      allChk.onchange = () => {
        document.querySelectorAll(".promo-chk").forEach((c) => {
          c.checked = allChk.checked;
        });
      };
    }
    const nowChk = document.getElementById("promoUploadNow");
    if (nowChk) {
      nowChk.onchange = () => {
        st.modal.uploadNow = nowChk.checked;
      };
    }
  }

  ui.actions.promoItems = async (el) => {
    const storeId = el.dataset.store;
    const promoId = Number(el.dataset.promo);
    const item = findItem(storeId, promoId);
    st.modal = {
      storeId,
      storeName: item?.storeName || storeId,
      promotionId: promoId,
      inAction: false,
      page: 1,
      pageSize: 50,
      search: "",
      uploadNow: true,
      items: [],
      hasMore: false,
      total: 0,
    };
    await loadPromoItemsModal();
  };
  ui.actions.promoTab = (el) => {
    if (!st.modal) return;
    st.modal.inAction = el.dataset.in === "1";
    st.modal.page = 1;
    return loadPromoItemsModal();
  };
  ui.actions.promoItemSearch = (form) => {
    if (!st.modal) return;
    st.modal.search = form.elements.q.value.trim();
    st.modal.pageSize = Number(form.elements.pageSize.value) || 50;
    st.modal.page = 1;
    return loadPromoItemsModal();
  };
  ui.actions.promoItemPageSize = (el) => {
    if (!st.modal) return;
    st.modal.pageSize = Number(el.value) || 50;
    st.modal.page = 1;
    return loadPromoItemsModal();
  };
  ui.actions.promoPagePrev = () => {
    if (!st.modal || st.modal.page <= 1) return;
    st.modal.page -= 1;
    return loadPromoItemsModal();
  };
  ui.actions.promoPageNext = () => {
    if (!st.modal || !st.modal.hasMore) return;
    st.modal.page += 1;
    return loadPromoItemsModal();
  };
  ui.actions.promoJoinSelected = async () => {
    if (!st.modal) return;
    const nmIds = Array.from(document.querySelectorAll(".promo-chk:checked"))
      .map((c) => Number(c.dataset.nm))
      .filter((n) => n > 0);
    if (!nmIds.length) throw Error("请先勾选要加入促销的商品。");
    const job = await ui.api("promotions/join", {
      store: st.modal.storeId,
      promotionId: st.modal.promotionId,
      nmIds,
      uploadNow: st.modal.uploadNow,
    });
    ui.close();
    st.refresh = true;
    await ui.watch(job);
    await ui.refresh();
  };
  ui.actions.promoJoinAllOpen = () => {
    if (!st.modal) return;
    const m = st.modal;
    ui.modal(
      `确认一键加入全部未参与商品 · ${m.storeName}`,
      `<form class="form" data-submit="promoJoinAllSubmit">
        <p class="notice warn">即将把 <strong>${e(m.storeName)}</strong> 在活动 <strong>${e(m.promotion?.name || m.promotionId)}</strong>（#${e(m.promotionId)}）下全部约 <strong>${e(m.promotion?.notInActionTotal ?? m.total)}</strong> 件可报名商品按平台活动折扣要求提交加入（${m.uploadNow ? "立即生效" : "活动开始时生效"}）。</p>
        <label>请输入活动编号 <strong>${e(m.promotionId)}</strong> 确认操作<input name="confirm" required autocomplete="off" placeholder="${e(m.promotionId)}"></label>
        <div class="row-actions">${btn("取消", "close")}<button class="btn primary" type="submit">确认全部加入</button></div>
      </form>`,
    );
  };
  ui.actions.promoJoinAllSubmit = async (form) => {
    if (!st.modal) return;
    const m = st.modal;
    const confirm = form.elements.confirm.value.trim();
    if (confirm !== String(m.promotionId)) throw Error(`请输入活动编号 ${m.promotionId} 以确认。`);
    const job = await ui.api("promotions/join", {
      store: m.storeId,
      promotionId: m.promotionId,
      joinAll: true,
      uploadNow: m.uploadNow,
      confirm,
    });
    ui.close();
    st.refresh = true;
    await ui.watch(job);
    await ui.refresh();
  };
})();
