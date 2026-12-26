/* global ui, icon */
(() => {
  const { e, btn } = ui;
  const origin = location.origin;
  const extensionVersion = "1.6.1";
  const resultByStore = new Map();
  let launchInProgress = false;
  let queueExpanded = false;
  const stages = [
    "直传排队中", "等待 WB 商品卡", "等待上传媒体", "核验商品媒体", "核验规格价格", "准备初始化库存", "核验仓库库存",
    "上架完成", "同货号已跳过", "建卡失败",
    "上架已受理",
    "待核对商品卡",
    "商品卡已确认",
    "待复核",
    "插件失败",
    "提交中",
    "阶段折扣已生效",
    "已生效",
    "折扣失败",
    "价格审查中",
    "审查需核对",
    "审查已结束",
  ];
  const shopName = (id) => ui.stores.find((store) => String(store.id) === String(id))?.name || String(id);
  const writable = (shop) => shop && !shop.readonly && (Number(shop.scopes) & 10) === 10;
  const targetName = () => ui.store()?.name || "";
  const date = (timestamp) =>
    timestamp
      ? new Date(timestamp * 1000).toLocaleString("zh-CN", {
          timeZone: "Asia/Shanghai",
          month: "2-digit",
          day: "2-digit",
          hour: "2-digit",
          minute: "2-digit",
          hour12: false,
        })
      : "—";
  const attr = (name, value) => "data-" + name + '="' + e(value) + '"';
  function waitFor(messageType, request, milliseconds) {
    return new Promise((resolve, reject) => {
      const finish = () => {
        clearTimeout(timer);
        window.removeEventListener("message", receive);
      };
      const receive = (event) => {
        if (event.source !== window || event.origin !== origin || event.data?.type !== messageType) return;
        finish();
        resolve(event.data);
      };
      const timer = setTimeout(() => {
        finish();
        reject(new Error("Chrome 未响应，请检查插件是否已加载，并刷新工作台页面。"));
      }, milliseconds);
      window.addEventListener("message", receive);
      window.postMessage(request, origin);
    });
  }

  function installInfo(reason = "") {
    const isLocal = ["127.0.0.1", "localhost"].includes(location.hostname);
    const folder = ui.settings?.extensionPath || "项目目录中的 extension 文件夹";
    const remoteTip = isLocal
      ? "<p>在 Chrome 打开 <code>chrome://extensions/</code>，开启「开发者模式」，点击「加载已解压的扩展程序」，选择以下文件夹。</p>" +
        '<p class="connect-path"><code>' +
        e(folder) +
        "</code></p>"
      : "<p>首次在当前电脑使用云端上架时，请先点击下方「下载插件包 (.zip)」并解压到本机任意文件夹（或使用你电脑项目目录中的 <code>extension</code> 文件夹），再在 Chrome 打开 <code>chrome://extensions/</code> 开启「开发者模式」→「加载已解压的扩展程序」选择该文件夹。</p>";
    ui.modal(
      "连接 Chrome 上架插件",
      (reason ? '<p class="error-detail">' + e(reason) + "</p>" : "") +
        remoteTip +
        "<p>已安装的用户请等各店当前批次结束，点击扩展卡片上的「重新加载」，确认版本为 " + extensionVersion +
        "。刷新工作台，在目标店铺打开表格上架。</p>" +
        '<div class="row-actions">' +
        '<a class="btn compact" href="/api/extension/package.zip" download="wb-desk-listing-extension.zip">下载插件包 (.zip)</a>' +
        (isLocal ? btn("复制文件夹路径", "ls-copy", "", "compact") : "") +
        btn("检测插件", "ls-probe", "", "primary") +
        "</div>",
    );
  }

  function pill(stage) {
    const type =
      ["上架完成", "已生效", "阶段折扣已生效"].includes(stage)
        ? "good"
        : stage.includes("失败")
          ? "bad"
          : /待复核|审查/.test(stage)
            ? "warn"
            : "";
    return ui.badge(stage, type);
  }

  const queueHistory = ui.historyList({
    id: "listing-history",
    title: "插件上架记录",
    placeholder: "搜索卖家货号、WB 编号、店铺或回执",
    endpoint: "queue",
    statuses: stages,
    embedded: true,
    renderItems: renderQueue,
  });

  function queuePanel(scope) {
    return `<details class="panel" id="plugin-listings" data-scope="${e(scope)}"${queueExpanded ? " open" : ""}>
      <summary class="section-head"><h2>插件上架记录<span class="queue-switch" aria-hidden="true">
        <span class="when-closed">展开</span><span class="when-open">收起</span>${icon("chev")}
      </span></h2></summary><div class="queue-content"></div></details>`;
  }

  document.addEventListener("toggle", async (event) => {
    const panel = event.target;
    if (panel.id !== "plugin-listings" || !panel.isConnected || panel.dataset.scope !== ui.sid) return;
    queueExpanded = panel.open;
    const content = panel.querySelector(".queue-content");
    if (!panel.open || content.childElementCount) return;
    content.innerHTML = '<div class="panel-body meta" role="status">正在读取上架记录…</div>';
    const html = await queueHistory.load();
    if (panel.isConnected && panel.dataset.scope === ui.sid) content.innerHTML = html;
  }, true);

  function renderQueue(rows, query, status) {
    if (!rows.length) return query || status
      ? ui.empty("没有匹配的上架记录", "可更换关键词、切换状态或清除筛选。")
      : ui.empty("暂无上架记录", "从工作台打开插件并提交商品后，可在此查看回执。");
    return (
      '<div class="table-scroll"><table><thead><tr><th>店铺 / 卖家货号</th><th>WB 商品编号</th><th>状态</th><th>更新时间</th><th>操作</th></tr></thead><tbody>' +
      rows
        .map((r) => {
          const sid = String(r.store_id),
            scope = String(ui.sid || "");
          let action = "—";
          if (!scope) action = btn("查看店铺", "ls-switch", "", "compact", attr("shop", sid));
          else if (["上架已受理", "等待商品卡", "待复核"].includes(r.stage)) {
            action = btn(
              "核对商品卡",
              "ls-recheck",
              "",
              "compact",
              attr("id", r.id) + " " + attr("shop", sid),
            );
          }
          return (
            '<tr><td><strong class="mono">' +
            e(r.vendor) +
            '</strong><div class="meta">' +
            e(shopName(sid)) +
            '</div></td><td class="mono">' +
            e(r.nm || "—") +
            "</td><td>" +
            pill(r.stage) +
            (r.detail ? '<div class="meta log-detail">' + e(r.detail) + "</div>" : "") +
            '</td><td class="meta">' +
            e(date(r.updated)) +
            "</td><td>" +
            action +
            "</td></tr>"
          );
        })
        .join("") +
      "</tbody></table></div>"
    );
  }

  function queueSummary(status) {
    if (!status) return "";
    const c = status.counts;
    const steps = [["排队及建卡", (c.prepare || 0) + (c.card || 0)], ["上传图片", c.media],
      ["核验图片", c.read_media], ["核价", c.price], ["待入仓", c.stock],
      ["库存回读", c.read_stock], ["待复核", status.review]];
    const labels = {media: "图片上传", prices: "核价", stocks: "库存", cards: "商品卡",
      warehouse: "仓库", create: "建卡", subject: "类目", barcode: "条码", draft: "建卡回执"};
    const waiting = Object.entries(status.waits).filter(([, until]) => until > status.serverTime)
      .map(([key, until]) => `<span data-listing-wait="${until}" data-clock="${Date.now() - status.serverTime * 1000}">${e(labels[key] || key)}等待 <b>${until - status.serverTime}</b> 秒</span>`);
    return (steps.some(([, n]) => n) || waiting.length)
      ? '<div class="notice' + (waiting.length ? " warn" : "") + '"><strong>本店上架进度</strong>　' +
        steps.filter(([, n]) => n).map(([label, n]) => label + " " + n).join(" · ") +
        (waiting.length ? "<div>WB 接口受限，" + waiting.join(" · ") + "。到期后按队列继续，请勿重复导入。</div>" : "") +
        '<div class="meta">商品卡出现后，工作台会核验图片和各规格售价，再写入所选 FBS 仓。库存回读一致后才显示「上架完成」。</div></div>' : "";
  }

  let nextQueuePoll = 0;
  window.setInterval(async () => {
    const node = document.getElementById("listingProgress");
    if (!node || document.hidden || !ui.sid || node.dataset.shop !== ui.sid || location.hash !== "#listings") return;
    for (const line of node.querySelectorAll("[data-listing-wait]")) {
      line.querySelector("b").textContent = Math.max(0, Math.ceil(Number(line.dataset.listingWait) - (Date.now() - Number(line.dataset.clock)) / 1000));
    }
    if (Date.now() < nextQueuePoll) return;
    nextQueuePoll = Date.now() + 15000;
    try {
      const data = await ui.api("listing/status");
      if (node.isConnected && node.dataset.shop === ui.sid) node.innerHTML = queueSummary(data);
    } catch { /* Keep the last known status until the next poll. */ }
  }, 1000);

  function workPanel(shop, status) {
    if (!shop)
      return ui.panel(
        "Excel 上架",
        '<div class="panel-body"><p>选择目标店铺后，可从 Ozon 选品表或 WB 采集表上架商品。</p><div class="row-actions">' +
          btn("选择店铺", "ls-choose", "store", "primary") +
          btn("安装插件", "ls-install", "", "") +
          "</div></div>",
      );
    const canList = !shop.sandbox && !shop.readonly && (Number(shop.scopes) & 26) === 26;
    const info = shop.sandbox
      ? "直连上架使用正式店铺的 WB API 令牌。"
      : !canList
        ? "请在店铺管理中配置可写的 WB 令牌，并开启商品内容、价格折扣和 Marketplace 权限。"
        : "选择表格来源后，工作台会使用当前店铺的 WB 令牌上架。";
    return ui.panel(
      "Excel 上架",
      '<div class="panel-body"><p>' +
      e(info) +
        '</p><div id="listingProgress" data-shop="' + e(shop.id) + '" role="status">' + queueSummary(status) +
        '</div><div class="row-actions">' +
        (canList
          ? btn("Ozon 选品上架至 WB", "ls-launch", "box", "", attr("source", "ozon")) +
            btn("WB 采集上架至 WB", "ls-launch", "box", "primary", attr("source", "wb"))
          : "") +
        btn("安装与连接", "ls-install", "", "") +
        '</div><details><summary>使用说明</summary><ol><li>安装新版插件，选择 WB 采集表或 Ozon 选品表。</li><li>导入 Excel，筛选并核对标题、图片、类目。</li><li>选择当前店铺的 FBS 仓库，核对各规格的库存、人民币基础售价和汇率。</li><li>点击「开始上架」。工作台将自动向 WB 建卡并处理媒体和库存。可在「插件上架记录」查看每个货号的进度。</li></ol></details></div>',
    );
  }

  function productsPanel(shop) {
    if (!shop) return "";
    const state = resultByStore.get(String(shop.id));
    const form =
      '<form class="toolbar" data-submit="ls-search"><label class="search-box">' +
      icon("box") +
      '<input name="q" aria-label="搜索 WB 商品卡" placeholder="卖家货号、商品编号或标题" maxlength="150" value="' +
      e(state?.query || "") +
      '"></label><button class="btn" type="submit">查询 WB</button></form>';
    let area = "";
    if (state?.error) area = '<div class="panel-body error-detail">' + e(state.error) + "</div>";
    else if (state?.items) {
      area = state.items.length
        ? '<div class="table-scroll"><table><thead><tr><th>商品</th><th>卖家货号</th><th>WB 商品编号</th></tr></thead><tbody>' +
          state.items
            .map(
              (p) =>
                "<tr><td>" +
                e(p.title || "未命名商品") +
                '</td><td class="mono">' +
                e(p.vendorCode) +
                '</td><td class="mono">' +
                e(p.nmId) +
                "</td></tr>",
            )
            .join("") +
          "</tbody></table></div>" +
          (state.more ? '<p class="footnote">已显示前 50 张卡片。输入完整卖家货号可缩小范围。</p>' : "")
        : ui.empty("未找到商品卡", "可核对货号，或稍后再查刚上架的商品。");
    }
    return ui.panel("WB 商品卡", form + area, "");
  }

  let ruleShops = [];
  let proposed = null;
  let previewState = null;
  const eligible = (s) => writable(s) && s.expires * 1000 > Date.now();
  const selectedIds = (form) =>
    [...form.querySelectorAll('input[name="discountShop"]:checked')].map((el) => el.value);
  function discountTarget(row) {
    if (!row.task && ["待核价", "待下次核价", "已跳过"].includes(row.state)) return "—";
    const target = row.target_discount ?? 49;
    return target === 25 ? "25%（阶段）" : target === 49 ? "49%（最终）" : "—";
  }
  function rulesPanel() {
    const totalPendingReview = ruleShops.reduce((sum, s) => sum + (s.rule?.pendingReview || 0), 0);
    const rows = ruleShops
      .map((s) => {
        const r = s.rule;
        const isOld = s.store_group === "old";
        const status = r.enabled ? ui.badge("已启用", "good") : ui.badge("未启用");
        const lastStats =
          r.last && (r.last.matched || r.last.submitted || r.last.scanned)
            ? ` · 扫${r.last.scanned || 0}/匹${r.last.matched || 0}/提${r.last.submitted || 0}`
            : "";
        const last = r.last
          ? e(r.last.day + " · " + r.last.phase + lastStats) +
            (r.last.detail ? '<div class="meta">' + e(r.last.detail) + "</div>" : "")
          : "—";
        const settings = r.prefixes.length ? e(r.prefixes.join("、")) : "—";
        const input =
          '<input type="checkbox" name="discountShop" data-change="ls-rule-count" data-group="' +
          (isOld ? "old" : "new") +
          '" value="' +
          e(s.id) +
          '" aria-label="选择 ' +
          e(s.name) +
          '"' +
          (eligible(s) ? "" : " disabled") +
          ">";
        const loadBtn =
          r.prefixes.length || r.enabled
            ? btn("载入", "ls-rule-load", "", "compact", attr("shop", s.id))
            : "";
        return (
          '<tr><td><label class="check">' +
          input +
          (isOld ? "[老店] " : "") +
          e(s.name) +
          "</label></td><td>" +
          (eligible(s) ? status : ui.badge("无写权限")) +
          '</td><td class="mono">' +
          settings +
          "</td><td>" +
          (r.prefixes.length || r.enabled ? e(r.time) : "—") +
          '</td><td class="meta">' +
          e(r.nextRun || "—") +
          "</td><td>" +
          last +
          "</td><td>" +
          loadBtn +
          "</td></tr>"
        );
      })
      .join("");
    const releaseBtn = totalPendingReview
      ? btn("批量放行待人工核对（" + totalPendingReview + "）", "ls-release-all", "", "compact")
      : "";
    return ui.panel(
      "每日分步卖家折扣",
      '<form class="panel-body form" data-submit="ls-rule-save"><p>每日按货号前缀核对 WB 后台的卖家折扣。高于 49% 的商品会调回 49%（例如 60% → 49%），等于 49% 的商品直接跳过。低于 25% 的先调至 25%，核实生效后从次日批次再调至 49%。修改前缀或调整当日执行时间后，当日未处理的匹配商品会自动重跑。</p><div class="row-actions">' +
        btn("全选新店", "ls-rule-new", "", "compact") +
        btn("全选老店", "ls-rule-old", "", "compact") +
        btn("全选全部", "ls-rule-all", "", "compact") +
        btn("清空选择", "ls-rule-none", "", "compact") +
        '<span class="meta" data-selection-count>已选 0 家</span></div>' +
        '<div class="table-scroll" style="max-height:280px;overflow:auto"><table><thead><tr><th>目标店铺</th><th>当前规则</th><th>已存前缀</th><th>北京时间</th><th>下次执行</th><th>最近批次</th><th>快捷</th></tr></thead><tbody>' +
        rows +
        '</tbody></table></div><label>卖家货号前缀<textarea name="prefixes" rows="3" placeholder="支持每行一个，或用顿号（、）、逗号、分号分隔多个前缀" maxlength="20000"></textarea>' +
        '<span class="hint">从货号第一个字符开始匹配，区分大小写；可直接粘贴顿号/逗号分隔的前缀，系统会自动拆分。点击表格右侧「载入」可快速带入该店现有配置。</span></label>' +
        '<div class="form-grid"><label>每日执行时间（北京时间）<input type="time" name="runTime" value="14:00" required></label>' +
        '<label class="check"><input type="checkbox" name="enabled" checked>启用每日折扣</label></div>' +
        '<div class="row-actions">' +
        btn("预览匹配商品", "ls-rule-preview", "box") +
        '<button type="submit" class="btn primary">保存到所选店铺</button>' +
        btn("立即执行今日批次", "ls-rule-run-now", "refresh") +
        "</div></form>",
      releaseBtn,
    );
  }
  function reviewPrice(info, side) {
    const price = side === "new" ? (info.newPrice ?? info.effectiveNewBase) : info.oldPrice;
    const discount = info[side + "Discount"];
    if (
      price == null ||
      discount == null ||
      !Number.isFinite(Number(price)) ||
      Number(price) <= 0 ||
      !Number.isInteger(discount) ||
      discount < 0 ||
      discount > 100 ||
      !info.currencyIsoCode4217
    )
      return "—";
    const amount = (n) =>
      e(info.currencyIsoCode4217) +
      " " +
      e(
        n.toLocaleString("zh-CN", {
          minimumFractionDigits: 2,
          maximumFractionDigits: 2,
        }),
      );
    return (
      amount((Number(price) * (100 - discount)) / 100) +
      '<div class="meta">原价 ' +
      amount(Number(price)) +
      " · 卖家折扣 " +
      e(discount) +
      "%</div>"
    );
  }
  function reviewPanel(rows) {
    if (!rows.length)
      return ui.panel(
        "WB 价格审查",
        ui.empty("暂无价格审查记录", "提交每日折扣后，工作台会核对 WB 审查清单和商品实际价格。"),
      );
    const guide =
      '<div class="panel-body"><p>在 WB 后台切换至表中店铺，按商品编号查找，核对新旧价格及本次目标折扣。金额和折扣一致后，勾选商品并点击「应用新价格」。标为「审查需核对」的记录，请先查明差异。工作台会自动回查生效结果。</p></div>';
    const lines = rows
      .map((r) => {
        const info = r.review_info || {};
        const attrs = attr("shop", r.store_id) + " " + attr("nm", r.nm);
        const awaitingReceipt = r.state === "审查需核对" && info.active && r.task && !r.history_checked;
        const status = !r.review_checked ? "待回查" : awaitingReceipt ? "待核任务回执" : r.state;
        const detail = !r.review_checked
          ? "原任务曾进入价格审查，等待 WB 返回当前价格。"
          : awaitingReceipt
            ? "工作台正在分批核对 WB 原调价任务，结果会自动更新。"
            : r.detail;
        return (
          "<tr><td><strong>" +
          e(shopName(r.store_id)) +
          '</strong><div class="meta">' +
          e(r.vendor) +
          '</div><span class="mono">' +
          e(r.nm) +
          '</span><div class="meta">' +
          e(r.day ? "每日批次 " + r.day : "历史折扣任务") +
          " · 目标 " +
          e(discountTarget(r)) +
          "</div></td><td>" +
          reviewPrice(info, "old") +
          "</td><td>" +
          reviewPrice(info, "new") +
          "</td><td>" +
          pill(status) +
          '<div class="meta log-detail">' +
          e(detail) +
          "</div></td><td>" +
          e(r.review_checked ? date(r.review_checked) : "等待读取") +
          '</td><td><div class="row-actions">' +
          btn("复制商品编号", "ls-review-copy", "", "compact", attrs) +
          btn("回查新价格", "ls-review-check", "", "compact", attrs) +
          (r.state === "审查已结束" && writable(ui.stores.find((s) => s.id === r.store_id))
            ? btn("允许次日重试", "ls-release", "", "compact", attrs + ' data-ended="1"')
            : "") +
          "</div></td></tr>"
        );
      })
      .join("");
    const link =
      '<a class="btn compact" href="https://seller.wildberries.cn/discount-and-prices/quarantine" target="_blank" rel="noopener noreferrer">打开 WB 价格审查</a>';
    return ui.panel(
      "WB 价格审查",
      guide +
        '<div class="table-scroll" style="max-height:430px;overflow:auto"><table><thead><tr><th>店铺 / 商品</th><th>审查前折后价</th><th>拟用折后价</th><th>回查状态</th><th>最近回查</th><th>操作</th></tr></thead><tbody>' +
        lines +
        "</tbody></table></div>",
      link,
    );
  }
  let displayedReviews = "";
  let readingReviews = false;
  async function refreshReviewPanel() {
    const panel = document.getElementById("wb-price-reviews");
    if (!panel || document.hidden || readingReviews || panel.contains(document.activeElement)) return;
    const scope = ui.sid;
    readingReviews = true;
    try {
      const rows = await ui.api("discount/reviews");
      const serialized = JSON.stringify(rows);
      if (
        scope !== ui.sid ||
        !panel.isConnected ||
        serialized === displayedReviews ||
        panel.contains(document.activeElement)
      )
        return;
      const scroll = panel.querySelector(".table-scroll");
      const position = [scroll?.scrollLeft || 0, scroll?.scrollTop || 0];
      panel.innerHTML = reviewPanel(rows);
      panel.querySelector(".table-scroll")?.scrollTo(...position);
      displayedReviews = serialized;
    } catch {
      // Keep the last successful read visible until the local service responds again.
    } finally {
      readingReviews = false;
    }
  }
  document.addEventListener("visibilitychange", refreshReviewPanel);
  window.setInterval(refreshReviewPanel, 30000);
  ui.actions["ls-review-copy"] = async (el) => {
    await navigator.clipboard.writeText(el.dataset.nm);
    ui.toast("已复制 WB 商品编号 " + el.dataset.nm);
  };
  ui.actions["ls-review-check"] = async (el) => {
    el.disabled = true;
    try {
      const result = await ui.api("discount/review-check", { store: el.dataset.shop, nmId: el.dataset.nm });
      ui.toast(shopName(el.dataset.shop) + " · " + el.dataset.nm + " · " + result.state);
      await ui.refresh();
    } finally {
      el.disabled = false;
    }
  };
  const discountHistory = ui.historyList({
    id: "discount-history",
    title: "每日折扣执行记录",
    placeholder: "搜索货号、WB 编号、日期或状态",
    endpoint: "discount/results",
    renderItems: discountResults,
  });
  function discountResults(rows, query) {
    if (!rows.length)
      return query
        ? ui.empty("没有匹配的折扣记录", "可更换关键词，或清除搜索查看当前店铺范围内的全部记录。")
        : ui.empty("暂无折扣记录", "每日任务执行后，可以在这里核对商品、WB 回执和实际折扣。");
    const cells = rows
      .map((r) => {
        const action =
          r.state === "待人工核对" && writable(ui.stores.find((s) => s.id === r.store_id))
            ? btn(
                "核对回执",
                "ls-release",
                "",
                "compact",
                attr("shop", r.store_id) + " " + attr("nm", r.nm),
              )
            : "";
        return (
          "<tr><td>" +
          e(shopName(r.store_id)) +
          '</td><td class="mono">' +
          e(r.vendor) +
          "</td><td>" +
          e(r.nm) +
          "</td><td>" +
          e(discountTarget(r)) +
          "</td><td>" +
          pill(r.state) +
          "</td><td>" +
          e(r.day || "升级前") +
          "</td><td>" +
          e(r.detail) +
          "</td><td>" +
          action +
          "</td></tr>"
        );
      })
      .join("");
    return (
      '<div class="table-scroll"><table><thead><tr><th>店铺</th><th>卖家货号</th><th>WB 编号</th><th>本次目标</th><th>状态</th><th>批次日期</th><th>回查结果</th><th>操作</th></tr></thead><tbody>' +
      cells +
      "</tbody></table></div>"
    );
  }
  function readDraft(form) {
    const stores = selectedIds(form);
    if (!stores.length) throw new Error("请先勾选目标店铺。");
    const prefixes = [
      ...new Set(
        form.elements.prefixes.value
          .split(/[\r\n,，、;；]+/)
          .map((v) => v.trim())
          .filter(Boolean),
      ),
    ];
    return { stores, prefixes, time: form.elements.runTime.value, enabled: form.elements.enabled.checked };
  }
  function fillFormFromShop(form, sid) {
    const shop = ruleShops.find((s) => String(s.id) === String(sid));
    if (!shop || !shop.rule) return;
    form.elements.prefixes.value = (shop.rule.prefixes || []).join("\n");
    form.elements.runTime.value = shop.rule.time || "14:00";
    form.elements.enabled.checked = Boolean(shop.rule.enabled || (shop.rule.prefixes || []).length);
  }
  function showCount(form) {
    const ids = selectedIds(form);
    form.querySelector("[data-selection-count]").textContent = "已选 " + ids.length + " 家";
    if (ids.length && !form.elements.prefixes.value.trim()) {
      const sample = ids
        .map((id) => ruleShops.find((s) => String(s.id) === String(id)))
        .find((s) => s?.rule?.prefixes?.length);
      if (sample) fillFormFromShop(form, sample.id);
    }
  }
  ui.actions["ls-rule-count"] = (el) => showCount(el.form);
  ui.actions["ls-rule-load"] = (el) => {
    const form = el.closest("form");
    fillFormFromShop(form, el.dataset.shop);
    ui.toast("已载入 " + shopName(el.dataset.shop) + " 的当前前缀与时间设置。");
  };
  for (const [name, pred] of [
    ["ls-rule-all", () => true],
    ["ls-rule-none", () => false],
    ["ls-rule-new", (c) => c.dataset.group !== "old"],
    ["ls-rule-old", (c) => c.dataset.group === "old"],
  ]) {
    ui.actions[name] = (el) => {
      el.form.querySelectorAll('input[name="discountShop"]:enabled').forEach((c) => {
        c.checked = pred(c);
      });
      showCount(el.form);
    };
  }
  ui.actions["ls-rule-save"] = (form) => {
    proposed = readDraft(form);
    if (proposed.enabled && !proposed.prefixes.length) throw new Error("启用前请至少填写一个货号前缀。");
    ui.modal(
      "确认批量折扣设置",
      "<p>目标店铺（" +
        e(proposed.stores.length) +
        " 家）· " +
        e(proposed.stores.map(shopName).join("、")) +
        "</p><p>货号前缀（共 " +
        e(proposed.prefixes.length) +
        " 个）· " +
        e(proposed.prefixes.join("、") || "留空") +
        "</p><p>" +
        (proposed.enabled
          ? "每天北京时间 " +
            e(proposed.time) +
            " 处理匹配商品，每件每天最多调一次。若今日前缀或时间已更新，当日未处理的匹配商品将按新规则补跑。"
          : "关闭以上店铺的每日折扣任务。") +
        '</p><div class="row-actions">' +
        btn("确认保存", "ls-rule-apply", "", "primary") +
        "</div>",
    );
  };
  ui.actions["ls-rule-apply"] = async (el) => {
    if (!proposed) return;
    el.disabled = true;
    try {
      const r = await ui.api("discount/rules", proposed);
      proposed = null;
      ui.close();
      ui.toast(
        "已保存 " +
          r.count +
          " 家店铺的折扣规则" +
          (r.rescheduled ? "（" + r.rescheduled + " 家已重置今日批次以按新规则补跑）" : "") +
          "。",
      );
      await ui.refresh();
    } finally {
      el.disabled = false;
    }
  };
  let runNowIds = null;
  ui.actions["ls-rule-run-now"] = (el) => {
    const stores = selectedIds(el.form);
    if (!stores.length) throw new Error("请先勾选要立即执行折扣的店铺。");
    runNowIds = stores;
    ui.modal(
      "立即执行今日分步折扣",
      "<p>将为以下 " +
        e(stores.length) +
        " 家店铺立即执行今日前缀折扣扫描与调价：</p><p>" +
        e(stores.map(shopName).join("、")) +
        "</p><p>今日已经处理过的商品会自动跳过，不会重复调价；请确认已先点击「保存到所选店铺」。</p>" +
        '<div class="row-actions">' +
        btn("取消", "close") +
        btn("确认立即执行", "ls-rule-run-now-confirm", "", "primary") +
        "</div>",
    );
  };
  ui.actions["ls-rule-run-now-confirm"] = async (el) => {
    if (!runNowIds) return;
    el.disabled = true;
    try {
      const r = await ui.api("discount/run-now", { stores: runNowIds });
      runNowIds = null;
      ui.close();
      ui.toast("已为 " + r.count + " 家店铺立即启动今日折扣批次，请在下方记录或操作日志查看进度。");
      await ui.refresh();
    } finally {
      el.disabled = false;
    }
  };
  ui.actions["ls-release-all"] = () => {
    ui.modal(
      "批量放行无回执的待人工核对记录",
      "<p>将放行当前范围内所有无 WB 任务号的「待人工核对」记录（例如历史提交超时遗留项），允许下个每日批次重新读取 WB 实际折扣并继续处理。</p>" +
        '<div class="row-actions">' +
        btn("取消", "close") +
        btn("确认批量放行", "ls-release-all-confirm", "", "primary") +
        "</div>",
    );
  };
  ui.actions["ls-release-all-confirm"] = async (el) => {
    el.disabled = true;
    try {
      const r = await ui.api("discount/release-all", {});
      ui.close();
      ui.toast("已批量放行 " + r.released + " 条待核对记录。");
      await ui.refresh();
    } finally {
      el.disabled = false;
    }
  };
  async function previewStore(state, sid) {
    const previous = state.byShop.get(sid);
    try {
      const r = await ui.api("discount/preview", {
        store: sid,
        prefixes: state.draft.prefixes,
        cursor: previous?.cursor || null,
      });
      state.byShop.set(sid, {
        ...r,
        scanned: (previous?.scanned || 0) + r.scanned,
        matched: (previous?.matched || 0) + r.matched,
      });
    } catch (err) {
      state.byShop.set(sid, { ...previous, error: err.message });
    }
  }
  function previewTable(items) {
    if (!items.length) return "";
    const percent = (value) => (Number.isInteger(value) ? e(value) + "%" : "—");
    const rows = items
      .map(
        (item) =>
          '<tr><td class="mono">' +
          e(item.vendor) +
          '</td><td class="mono">' +
          e(item.nmId) +
          "</td><td>" +
          percent(item.currentDiscount) +
          "</td><td>" +
          percent(item.nextDiscount) +
          "</td><td>" +
          e(item.stepNote || "") +
          "</td></tr>",
      )
      .join("");
    return (
      '<div class="table-scroll"><table><thead><tr><th>卖家货号</th><th>WB 编号</th><th>现行折扣</th><th>拟设折扣</th><th>说明</th></tr></thead><tbody>' +
      rows +
      "</tbody></table></div>"
    );
  }
  function showPreview(state) {
    if (previewState !== state) return;
    const parts = state.draft.stores.map((sid) => {
      const r = state.byShop.get(sid);
      return (
        "<h3>" +
        e(shopName(sid)) +
        "</h3>" +
        (r.error
          ? "<p>" + e(r.error) + "</p>"
          : "<p>已扫描 " +
            r.scanned +
            " 张商品卡，匹配 " +
            r.matched +
            " 张。" +
            (!r.cursor ? "目录已读完。" : "") +
            "</p>" +
            previewTable(r.items) +
            (r.cursor ? btn("继续预览此店", "ls-preview-more", "", "compact", attr("shop", sid)) : ""))
      );
    });
    ui.modal(
      "匹配商品预览",
      '<div class="form"><p>前缀 · ' +
        e(state.draft.prefixes.join("、")) +
        "</p>" +
        parts.join("") +
        "</div>",
    );
  }
  ui.actions["ls-rule-preview"] = async (el) => {
    const draft = readDraft(el.form);
    if (!draft.prefixes.length) throw new Error("预览前请填写货号前缀。");
    const state = { draft, byShop: new Map() };
    previewState = state;
    el.disabled = true;
    try {
      await Promise.all(draft.stores.map((sid) => previewStore(state, sid)));
      showPreview(state);
    } finally {
      el.disabled = false;
    }
  };
  ui.actions["ls-preview-more"] = async (el) => {
    const state = previewState;
    if (!state) return;
    el.disabled = true;
    try {
      await previewStore(state, el.dataset.shop);
      showPreview(state);
    } finally {
      el.disabled = false;
    }
  };
  ui.actions["ls-release"] = (el) => {
    const ended = el.dataset.ended === "1";
    ui.modal(
      ended ? "允许下个每日批次重试" : "核对未收到回执的折扣",
      "<p>" +
        e(shopName(el.dataset.shop)) +
        " · WB 商品 " +
        e(el.dataset.nm) +
        "</p><p>" +
        (ended
          ? "最近回查显示审查已结束，本次目标折扣尚未生效。确认后，下个每日批次会按当时的货号规则和实际折扣重新核价。"
          : "请在 WB 价格任务中核对这件商品。若已确认没有待处理的折扣，可允许下个每日批次按最新价格重新判断。") +
        "</p>" +
        btn(
          "已核对，允许下个批次处理",
          "ls-release-save",
          "",
          "primary",
          attr("shop", el.dataset.shop) + " " + attr("nm", el.dataset.nm),
        ),
    );
  };
  ui.actions["ls-release-save"] = async (el) => {
    await ui.api("discount/release", { store: el.dataset.shop, nmId: Number(el.dataset.nm) });
    ui.close();
    ui.toast("已允许下个每日批次按该店的规则重新核价。");
    await ui.refresh();
  };
  ui.pages.listings = async () => {
    const scope = String(ui.sid || "");
    const shop = scope ? ui.store() : null;
    const [discounts, shops, reviews, status] = await Promise.all([
      discountHistory.load(),
      ui.api("discount/rules"),
      ui.api("discount/reviews"),
      shop ? ui.api("listing/status") : null,
    ]);
    nextQueuePoll = Date.now() + 15000;
    ruleShops = shops;
    displayedReviews = JSON.stringify(reviews);
    return (
      ui.heading("商品上架", shop ? "当前店铺 · " + shop.name : "多店铺商品上架与每日卖家折扣。") +
      '<div class="stack-panels">' +
      workPanel(shop, status) +
      '<div id="wb-price-reviews">' +
      reviewPanel(reviews) +
      "</div>" +
      rulesPanel() +
      discounts +
      queuePanel(scope) +
      productsPanel(shop) +
      "</div>"
    );
  };
  ui.actions["ls-install"] = () => installInfo();
  ui.actions["ls-copy"] = async () => {
    if (!ui.settings?.extensionPath) throw new Error("未取得插件安装目录。");
    await navigator.clipboard.writeText(ui.settings.extensionPath);
    ui.toast("已复制插件文件夹路径。");
  };
  ui.actions["ls-probe"] = async () => {
    try {
      const ready = await waitFor("WB_DESK_READY", { type: "WB_DESK_PING" }, 1500);
      if (ready.version !== extensionVersion) {
        installInfo("已连接插件。请按下方步骤重新加载或下载最新版本 " + extensionVersion + "。");
        return;
      }
      ui.close();
      ui.toast("工作台已连接上架插件 " + extensionVersion + "。");
    } catch (error) {
      installInfo(error.message);
    }
  };
  ui.actions["ls-choose"] = () => {
    if (!ui.stores.length) {
      ui.modal("选择店铺", "<p>请先在「店铺管理」中添加 WB 店铺。</p>");
      return;
    }
    ui.modal(
      "选择操作店铺",
      '<form class="form" data-submit="ls-select"><label class="field">WB 店铺<select name="shop" required>' +
        '<option value="">请选择</option>' +
        ui.stores.map((s) => '<option value="' + e(s.id) + '">' + e(s.name) + "</option>").join("") +
        '</select></label><div class="row-actions"><button class="btn primary" type="submit">进入店铺</button></div></form>',
    );
  };
  function switchTo(id) {
    const picker = document.getElementById("shop");
    if (!picker || !id || ![...picker.options].some((o) => o.value === String(id)))
      throw new Error("店铺列表已更新，请刷新重试。");
    picker.value = String(id);
    picker.dispatchEvent(new Event("change", { bubbles: true }));
  }
  ui.actions["ls-select"] = (form) => {
    const id = form.elements.shop.value;
    ui.close();
    switchTo(id);
  };
  ui.actions["ls-switch"] = (el) => switchTo(el.dataset.shop);
  ui.actions["ls-launch"] = async (el) => {
    if (launchInProgress) return;
    const sid = String(ui.sid || "");
    if (!sid) {
      ui.actions["ls-choose"]();
      return;
    }
    launchInProgress = true;
    el.disabled = true;
    try {
      const ready = await waitFor("WB_DESK_READY", { type: "WB_DESK_PING" }, 1500);
      if (ready.version !== extensionVersion) {
        installInfo("此上架方式需要插件 " + extensionVersion + "。请下载新版并解压，加载新版文件夹后刷新工作台。");
        return;
      }
      if (String(ui.sid) !== sid) return;
      const launch = await ui.api("listing/launch", {});
      if (String(launch.shopId) !== sid || String(ui.sid) !== sid)
        throw new Error("当前店铺已切换，请重新打开。");
      const opened = await waitFor(
        "WB_DESK_LISTER_OPENED",
        { ...launch, type: "WB_DESK_OPEN_LISTER", source: el.dataset.source },
        7000,
      );
      if (!opened.ok) throw new Error(opened.error || "无法打开插件。");
      ui.toast("已为" + targetName() + "打开表格上架。");
    } catch (error) {
      installInfo(error.message);
    } finally {
      launchInProgress = false;
      el.disabled = false;
    }
  };
  ui.actions["ls-search"] = async (form) => {
    const sid = String(ui.sid || ""),
      query = form.elements.q.value.trim();
    if (!sid) return;
    const state = { query };
    resultByStore.set(sid, state);
    try {
      const data = await ui.api("products?search=" + encodeURIComponent(query));
      state.items = data.items || [];
      state.more = !!data.cursor;
    } catch (error) {
      state.error = error.message;
    }
    if (String(ui.sid || "") === sid && resultByStore.get(sid) === state) await ui.refresh();
  };
  ui.actions["ls-recheck"] = async (el) => {
    if (String(ui.sid) !== el.dataset.shop) throw new Error("当前店铺已切换。");
    const result = await ui.api("listing/recheck", { id: Number(el.dataset.id) });
    ui.toast(result.message || "商品卡已核对。");
    const panel = document.getElementById("listing-history");
    if (panel && String(ui.sid) === el.dataset.shop) await queueHistory.refresh(panel);
  };
})();
