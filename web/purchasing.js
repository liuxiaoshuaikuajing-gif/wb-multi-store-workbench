/* Procurement and integration settings share the shell's store selection and API client. */
(() => {
  const e = (value) => ui.e(value == null ? "" : String(value));
  const state = { search: "", offset: 0, lastScope: null, lastFilter: null };
  const states = ["", "预警", "待填成本", "待核售价", "待核成本", "正常", "已取消"];
  const classFor = { 预警: "bad", 正常: "good", 待填成本: "warn", 待核售价: "warn", 待核成本: "warn", 已取消: "" };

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

  function costAction(order) {
    if (order.sheet_managed)
      return (
        externalSheet(ui.settings, "飞书填成本", true, order.store_group === "old" ? "old" : "new") ||
        '<button class="text-btn" type="button" data-act="proc-go-settings">采购表设置</button>'
      );
    if (order.is_canceled) return '<span class="muted">客户已取消，已跳过飞书</span>';
    return '<span class="muted">尚未导入飞书</span>';
  }

  function orderRow(order) {
    const date = String(order.created_at || "")
      .slice(0, 19)
      .replace("T", " ");
    const price =
      order.seller_price == null ? '<span class="muted">待核价</span>' : e(money(order.seller_price));
    const cost = order.cost_invalid ? '<span class="error-detail">待核成本</span>' : e(money(order.cost));
    const ratio =
      order.ratio == null
        ? "—"
        : e(Number(order.ratio).toLocaleString("zh-CN", { maximumFractionDigits: 4 }) + "%");
    return (
      '<tr><td><div class="product">' +
      ui.photo(order.image_url, order) +
      '<div><strong class="ellipsis" title="' +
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
      "</span></td>" +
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
      ui.badge(order.warning, classFor[order.warning] || "") +
      "</td><td>" +
      costAction(order) +
      "</td></tr>"
    );
  }

  function jobButton(label, action, icon, primary = false) {
    return ui.btn(label, action, icon, primary ? "primary" : "");
  }

  ui.pages.orders = async () => {
    const filter = states.includes(ui.orderFilter) ? ui.orderFilter : "";
    if (state.lastScope !== ui.sid || state.lastFilter !== filter) state.offset = 0;
    state.lastScope = ui.sid;
    state.lastFilter = filter;
    const q = new URLSearchParams({ search: state.search, status: filter, offset: String(state.offset) });
    let result = await ui.api("orders?" + q);
    if (!result.items.length && result.total > 0 && state.offset >= result.total) {
      state.offset = Math.floor((result.total - 1) / 50) * 50;
      q.set("offset", String(state.offset));
      result = await ui.api("orders?" + q);
    }
    const actions =
      jobButton("同步到本地", "proc-sync-local", "refresh") +
      jobButton("全量导入飞书", "proc-sync-export", "download", true);
    const tools =
      '<form class="toolbar" data-submit="proc-search"><label class="search-box">' +
      '<input aria-label="搜索订单" name="search" type="search" value="' +
      e(state.search) +
      '" placeholder="搜索订单号、货号或店铺"></label><button class="btn" type="submit">搜索</button>' +
      '<select aria-label="按采购状态筛选" data-change="proc-filter">' +
      states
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
      "</select>" +
      (state.search || filter
        ? '<button type="button" class="text-btn" data-act="proc-clear">清除筛选</button>'
        : "") +
      "</form>";
    const table = result.items.length
      ? '<div class="table-scroll"><table><thead><tr>' +
        [
          "商品",
          "订单 / 店铺",
          "下单时间",
          "卖家售价",
          "订单折算额",
          "采购成本",
          "成本占比",
          "采购状态",
          "操作",
        ]
          .map((t) => "<th>" + t + "</th>")
          .join("") +
        "</tr></thead><tbody>" +
        result.items.map(orderRow).join("") +
        "</tbody></table></div>"
      : ui.empty(
          state.search || filter ? "没有符合条件的订单" : "暂无 FBS 订单",
          state.search || filter
            ? "可调整搜索词或采购状态。"
            : "同步店铺订单后即可查看商品、售价和采购成本。",
        );
    const pager = result.total
      ? '<div class="pager"><span>' +
        e(state.offset + 1) +
        "–" +
        e(Math.min(state.offset + 50, result.total)) +
        " / " +
        e(result.total) +
        '</span><button type="button" class="btn compact" data-act="proc-prev"' +
        (state.offset === 0 ? " disabled" : "") +
        '>上一页</button><button type="button" class="btn compact" data-act="proc-next"' +
        (state.offset + 50 >= result.total ? " disabled" : "") +
        ">下一页</button></div>"
      : "";
    const cutoff = Number(ui.settings.threshold || 25);
    const links =
      '<div class="row-actions">' +
      externalSheet(ui.settings, "新店铺采购表", true, "new") +
      externalSheet(ui.settings, "老店铺采购表", true, "old") +
      "</div>";
    return (
      ui.heading("订单与采购", "FBS 订单 · 成本达到人民币卖家折后售价的 " + e(cutoff) + "% 时预警", actions) +
      tools +
      ui.panel("采购明细", table + pager, links)
    );
  };

  ui.actions["proc-search"] = async (form) => {
    state.search = String(new FormData(form).get("search") || "").trim();
    state.offset = 0;
    await ui.refresh();
  };
  ui.actions["proc-clear"] = async () => {
    state.search = "";
    state.offset = 0;
    ui.orderFilter = "";
    await ui.refresh();
  };
  ui.actions["proc-filter"] = async (el) => {
    ui.orderFilter = el.value;
    state.offset = 0;
    await ui.refresh();
  };
  ui.actions["proc-prev"] = async () => {
    state.offset = Math.max(0, state.offset - 50);
    await ui.refresh();
  };
  ui.actions["proc-next"] = async () => {
    state.offset += 50;
    await ui.refresh();
  };
  ui.actions["proc-go-settings"] = () => {
    location.hash = "settings";
  };
  ui.actions["proc-sync-local"] = async () => ui.watch(await ui.api("sync", { export: false }));
  ui.actions["proc-recheck-prices"] = async () => ui.watch(await ui.api("orders/recheck-prices", {}));
  ui.actions["proc-sync-export"] = async () => ui.watch(await ui.api("sync", { export: true }));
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
      '<p class="help">自建飞书应用授权必看：① 在飞书开放平台开启权限 <code>sheets:spreadsheet</code>（若链接含 <code>/wiki/</code> 还须开启 <code>wiki:wiki:readonly</code>），并点击「创建版本并发布」后生效；② 在目标飞书表格右上角「添加文档应用」里将该应用设为「可编辑」。</p></div>';
    const schedule =
      '<div class="panel-body form"><label class="check"><input name="schedule_enabled" type="checkbox"' +
      (settings.schedule_enabled === "1" ? " checked" : "") +
      '>启用每日订单导入、每 30 分钟自动查漏与成本轮询</label><div class="form-grid">' +
      '<label>每日导入时间（北京时间）<input type="time" name="daily_time" required value="' +
      e(settings.daily_time || "09:00") +
      '"></label>' +
      '<label>成本轮询间隔（分钟）<input type="number" min="1" max="1440" step="1" name="cost_interval" required value="' +
      e(settings.cost_interval || "1") +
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
      '<p class="help">首次导入时点过后，工作台每 30 分钟检查当前主体的正式店铺，拉取新增 FBS 订单并比对采购表。缺少的有效订单会补入对应分组和月份，再按北京时间下单时间从早到晚排列。老店铺同时遵循上方设置的起始日期。</p>' +
      (lastReconcile
        ? '<p class="help">最近查漏（北京） ' + e(lastReconcile) + '　' + e(settings.purchaseReconcileDetail) + '</p>'
        : settings.schedule_enabled === "1" ? '<p class="help">等待首次自动查漏。</p>' : '') +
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
    ui.toast("设置已保存");
    await ui.refresh();
  };
})();
