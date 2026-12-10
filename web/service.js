(() => {
  "use strict";
  const { e, btn, heading, panel, empty, badge } = ui;
  let current;

  const CASE_PRESETS = [
    {
      id: "self_remove",
      name: "已完成涉诉商品下架处理（中俄双语）",
      text:
        "Здравствуйте!\n\n" +
        "Мы уважаем права интеллектуальной собственности правообладателя. " +
        "По получении уведомления по данному обращению мы незамедлительно обнулили остатки товара на всех складах и перенесли карточку товара в корзину (сняли с продажи).\n" +
        "Товар больше не предлагается к продаже на площадке Wildberries. Просим учесть принятые меры при рассмотрении обращения.\n\n" +
        "说明：我方已核实权利持有人投诉信息，并已第一时间将该涉诉商品在所有仓库清零库存并移入回收站下架停售，请予以审核。",
    },
    {
      id: "lawful_source",
      name: "合法采购与正规供货说明（中俄双语）",
      text:
        "Здравствуйте!\n\n" +
        "Заявленный товар был приобретен на законных основаниях у официального поставщика. " +
        "Нарушение исключительных прав правообладателя не допускалось. Подтверждающие закупочные документы готовы к представлению по дополнительному запросу.\n" +
        "Просим рассмотреть настоящие пояснения и отклонить требования заявителя.\n\n" +
        "说明：涉诉商品系我方通过正规渠道合法采购销售，不存在恶意侵权行为，如有需要可进一步提交采购凭证核验。",
    },
    {
      id: "non_infringe",
      name: "品牌/外观存在明显差异申诉（中俄双语）",
      text:
        "Здравствуйте!\n\n" +
        "Предлагаемый нами товар имеет иной дизайн, маркировку и конструктивные характеристики, не использует охраняемые средства индивидуализации заявителя и не вводит покупателей в заблуждение.\n" +
        "В подтверждение отсутствия нарушений прикладываем пояснения по характеристикам товара. Просим отказать в удовлетворении жалобы.\n\n" +
        "说明：我方在售商品在外观设计、品牌标识及规格参数上与投诉方主张权利对象存在明显差异，不会造成消费者混淆，请求驳回本次投诉。",
    },
  ];

  function scope() {
    if (!current || current.shop !== ui.sid) {
      current = {
        shop: ui.sid,
        tab: "feedback",
        answered: false,
        page: 1,
        pageSize: 30,
        search: "",
        rating: "",
        forceRefresh: false,
        cfgShop: current && current.cfgShop ? current.cfgShop : "",
        messages: [],
        templates: [],
        cases: [],
        lastToken: "",
      };
    }
    return current;
  }

  function formalStores() {
    const formal = ui.stores.filter((s) => !s.sandbox);
    return formal.length ? formal : ui.stores;
  }

  function cfgStoreId(state) {
    if (ui.sid) return ui.sid;
    const list = formalStores();
    if (!list.length) return "";
    if (!state.cfgShop || !list.some((s) => s.id === state.cfgShop)) state.cfgShop = list[0].id;
    return state.cfgShop;
  }

  function storeNameById(sid) {
    const found = ui.stores.find((s) => s.id === sid);
    return found ? found.name : sid || "未知店铺";
  }

  function storeAttr(sid = ui.sid) {
    return 'data-shop="' + e(ui.sid) + '" data-store="' + e(sid) + '"';
  }

  function checkContext(node) {
    if (node.dataset.shop !== undefined && String(node.dataset.shop) !== String(ui.sid)) {
      throw Error("店铺筛选已切换，请重新打开。");
    }
    return scope();
  }

  function find(rows, id, storeId = "") {
    const row = rows.find(
      (item) =>
        String(item.id) === String(id) &&
        (!storeId || String(item.storeId || item.store_id || "") === String(storeId)),
    );
    if (!row) throw Error("列表已更新，请刷新后重新选择。");
    return row;
  }

  function rowBtn(text, action, id, cls = "compact", sid = "") {
    return btn(text, action, "", cls, storeAttr(sid) + ' data-id="' + e(id) + '"');
  }

  function formStart(action, id = "", sid = "") {
    return (
      '<form class="form" data-submit="' +
      action +
      '" ' +
      storeAttr(sid) +
      ' data-id="' +
      e(id) +
      '">'
    );
  }

  function submit(label, danger = false) {
    return (
      '<div class="row-actions">' +
      btn("取消", "close") +
      '<button class="btn ' +
      (danger ? "danger" : "primary") +
      '" type="submit">' +
      e(label) +
      "</button></div></form>"
    );
  }

  function msgKind(k) {
    return k === "feedback" ? "商品评价" : "买家提问";
  }

  function date(value) {
    if (!value) return "";
    const at = new Date(value);
    if (Number.isNaN(at.getTime())) return String(value);
    return new Intl.DateTimeFormat("zh-CN", {
      timeZone: "Asia/Shanghai",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    }).format(at);
  }

  function tabs(selectedTab) {
    return (
      '<div class="tabs" aria-label="客户消息视图">' +
      [
        ["feedback", "商品评价"],
        ["question", "买家提问"],
        ["templates", "回复模板"],
        ["schedule", "定时巡视"],
      ]
        .map(
          ([k, label]) =>
            '<button class="' +
            (selectedTab === k ? "on" : "") +
            '" data-act="svcTab" data-tab="' +
            k +
            '" ' +
            storeAttr() +
            ' aria-pressed="' +
            (selectedTab === k) +
            '">' +
            label +
            "</button>",
        )
        .join("") +
      "</div>"
    );
  }

  function cfgStoreSelector(selectedId) {
    if (ui.sid) return "";
    const list = formalStores();
    return (
      '<div class="toolbar"><label class="field-inline"><span>配置目标店铺</span><select class="field" aria-label="配置目标店铺" data-change="svcPickCfgShop">' +
      list
        .map(
          (s) =>
            '<option value="' +
            e(s.id) +
            '" ' +
            (s.id === selectedId ? "selected" : "") +
            ">" +
            (s.store_group === "old" ? "[老店] " : "") +
            e(s.name) +
            "</option>",
        )
        .join("") +
      "</select></label></div>"
    );
  }

  function templateRows(rows, sid) {
    if (!rows.length) return empty("该店铺还没有回复模板", "新建一条评价或提问模板，回复时即可选用。");
    return rows
      .map(
        (row) =>
          '<div class="mini-card"><div class="line"><strong>' +
          e(row.name) +
          "</strong>" +
          badge(msgKind(row.kind)) +
          "</div><p>" +
          e(row.text) +
          '</p><div class="row-actions">' +
          rowBtn("编辑", "svcEditTemplate", row.id, "compact", sid) +
          rowBtn("删除", "svcRemoveTemplate", row.id, "compact", sid) +
          "</div></div>",
      )
      .join("");
  }

  function safeExtUrl(raw) {
    try {
      const u = new URL(raw);
      return u.protocol === "https:" ? u.toString() : "";
    } catch {
      return "";
    }
  }

  function messageRows(rows, answered) {
    if (!rows.length) return empty(answered ? "暂无已回复消息" : "暂无待回复消息");
    return rows
      .map((row) => {
        const content = [row.text, row.pros && "优点 · " + row.pros, row.cons && "不足 · " + row.cons]
          .filter(Boolean)
          .join("\n");
        const title = row.title || (row.nmId ? "商品 " + row.nmId : msgKind(row.kind));
        const ratingTone =
          row.rating && row.rating <= 2 ? "bad" : row.rating === 3 ? "warn" : row.rating ? "good" : "";
        const badges = [
          row.storeName ? badge(row.storeName, "accent") : "",
          row.nmId ? badge("WB " + row.nmId) : "",
          row.article ? badge("货号 " + row.article) : "",
          row.size ? badge("尺码 " + row.size) : "",
          row.color ? badge("颜色 " + row.color) : "",
          row.rating ? badge(row.rating + " 星", ratingTone) : "",
        ]
          .filter(Boolean)
          .join("");
        const photos = Array.isArray(row.buyerPhotos)
          ? row.buyerPhotos
              .map((p) => {
                const full = safeExtUrl(p && p.full);
                const mini = safeExtUrl((p && p.mini) || full);
                if (!full || !mini) return "";
                return (
                  '<a href="' +
                  e(full) +
                  '" target="_blank" rel="noopener noreferrer" title="点击查看大图"><img src="' +
                  e(mini) +
                  '" loading="lazy" referrerpolicy="no-referrer" alt="买家图片"></a>'
                );
              })
              .filter(Boolean)
              .join("")
          : "";
        const reply = row.answer ? '<p class="notice">店铺回复<br>' + e(row.answer) + "</p>" : "";
        const canReply = !answered && !row.answer && !row.readonly;
        const thumb = ui.productPhoto(row.imageUrl, row.storeId, row.nmId, "msg-thumb");
        return (
          '<article class="msg-card">' +
          thumb +
          '<div class="msg-body"><div class="msg-head"><div><strong>' +
          e(title) +
          '</strong><div class="msg-badges">' +
          badges +
          '<span class="meta">' +
          e(date(row.date)) +
          "</span></div></div>" +
          (canReply ? rowBtn("回复", "svcReply", row.id, "compact primary", row.storeId) : "") +
          "</div><p>" +
          e(content || "买家未填写文字") +
          "</p>" +
          (photos ? '<div class="buyer-photos">' + photos + "</div>" : "") +
          reply +
          "</div></article>"
        );
      })
      .join("");
  }

  function storeChipsHtml(storeCounts, totalUnanswered) {
    if (ui.sid) {
      return (
        '<div class="store-chips">' +
        '<button type="button" class="chip-btn" data-act="svcPickShop" data-id="">← 返回全部授权店铺汇总</button>' +
        '<span class="chip-btn on">' +
        e(storeNameById(ui.sid)) +
        " (" +
        e(totalUnanswered || 0) +
        ")</span></div>"
      );
    }
    if (!storeCounts || !storeCounts.length) return "";
    return (
      '<div class="store-chips" aria-label="按店铺筛选">' +
      '<button type="button" class="chip-btn on" data-act="svcPickShop" data-id="">全部汇总 (' +
      e(totalUnanswered || 0) +
      ")</button>" +
      storeCounts
        .map(
          (c) =>
            '<button type="button" class="chip-btn" data-act="svcPickShop" data-id="' +
            e(c.storeId) +
            '">' +
            e(c.storeName) +
            " (" +
            e(c.unanswered) +
            ")</button>",
        )
        .join("") +
      "</div>"
    );
  }

  function errorBox(err) {
    return (
      '<div class="panel-body"><div class="notice error" role="alert">' +
      e(err.message || String(err)) +
      "</div></div>"
    );
  }

  ui.pages.messages = async () => {
    const state = scope();
    const list = formalStores();
    if (!list.length) return ui.empty("暂无可访问的店铺", "请在店铺管理添加店铺，或联系总账户分配店铺权限。");
    const scopeName = ui.sid ? ui.store().name : `全部授权正式店铺（${list.length} 店汇总）`;
    const head = heading("评价与提问", scopeName, btn("刷新", "svcRefresh", "refresh"));
    const selectedTab = state.tab;

    if (selectedTab === "schedule") {
      const targetSid = cfgStoreId(state);
      const q = "?store=" + encodeURIComponent(targetSid);
      const [schedule, templates] = await Promise.all([ui.api("customer/schedule" + q), ui.api("templates" + q)]);
      state.schedule = schedule;
      state.templates = templates;
      return (
        head +
        tabs(selectedTab) +
        cfgStoreSelector(targetSid) +
        ["question", "feedback"].map((k) => scheduleCard(k, schedule.types[k], targetSid)).join("")
      );
    }
    if (selectedTab === "templates") {
      const targetSid = cfgStoreId(state);
      const newTemplate = btn("新建模板", "svcEditTemplate", "plus", "primary", storeAttr(targetSid));
      const rows = await ui.api("templates?store=" + encodeURIComponent(targetSid));
      state.templates = rows;
      return (
        head +
        tabs(selectedTab) +
        cfgStoreSelector(targetSid) +
        panel(storeNameById(targetSid) + " · 回复模板", templateRows(rows, targetSid), newTemplate)
      );
    }

    const filters =
      '<div class="segment" aria-label="回复状态">' +
      [
        ["0", "待回复"],
        ["1", "已回复"],
      ]
        .map(
          ([k, label]) =>
            '<button data-act="svcAnswered" data-value="' +
            k +
            '" ' +
            storeAttr() +
            ' aria-pressed="' +
            (state.answered === (k === "1")) +
            '" class="' +
            (state.answered === (k === "1") ? "on" : "") +
            '">' +
            label +
            "</button>",
        )
        .join("") +
      "</div>";

    const ratingSelect =
      selectedTab === "feedback"
        ? '<select name="rating" aria-label="评分筛选" data-change="svcRating" ' +
          storeAttr() +
          '><option value="">全部星级</option>' +
          [5, 4, 3, 2, 1]
            .map(
              (n) =>
                '<option value="' + n + '" ' + (String(state.rating) === String(n) ? "selected" : "") + ">" + n + " 星</option>",
            )
            .join("") +
          "</select>"
        : "";

    const searchBar =
      '<form class="toolbar" data-submit="svcSearch" ' +
      storeAttr() +
      '><label class="search-box">' +
      ui.e("") +
      '<input type="search" name="q" maxlength="120" aria-label="搜索评价与提问" placeholder="搜索店铺名、货号、商品名称、WB 编号或买家内容" value="' +
      e(state.search) +
      '"></label>' +
      ratingSelect +
      '<button class="btn" type="submit">搜索</button>' +
      (state.search || state.rating ? btn("清除", "svcClearSearch", "", "", storeAttr()) : "") +
      "</form>";

    let content;
    try {
      const params = new URLSearchParams({
        kind: selectedTab,
        answered: state.answered ? "1" : "0",
        page: String(state.page),
        pageSize: String(state.pageSize),
      });
      if (state.search) params.set("search", state.search);
      if (selectedTab === "feedback" && state.rating) params.set("rating", state.rating);
      if (state.forceRefresh) {
        params.set("refresh", "1");
        state.forceRefresh = false;
      }
      const response = await ui.api("messages?" + params);
      state.messages = response.items || [];
      state.page = response.page || 1;
      const total = response.total || 0;
      const pages = Math.max(1, Math.ceil(total / (response.pageSize || state.pageSize)));
      const errBanner =
        response.errors && response.errors.length
          ? '<div class="notice warn">部分店铺读取受限：' +
            e(response.errors.map((x) => `${x.storeName}（${x.error}）`).join("；")) +
            "</div>"
          : "";
      content =
        storeChipsHtml(response.storeCounts, response.unanswered) +
        searchBar +
        errBanner +
        messageRows(state.messages, state.answered);
      if (total > 0) {
        content +=
          '<div class="pager">' +
          btn("上一页", "svcPrev", "", "compact", storeAttr() + (state.page <= 1 ? " disabled" : "")) +
          "<span>第 " +
          e(state.page) +
          " / " +
          e(pages) +
          " 页（共 " +
          e(total) +
          " 条）</span>" +
          btn("下一页", "svcNext", "", "compact", storeAttr() + (state.page >= pages ? " disabled" : "")) +
          "</div>";
      }
    } catch (err) {
      state.forceRefresh = false;
      content = searchBar + errorBox(err);
    }
    return head + tabs(selectedTab) + panel(msgKind(selectedTab), content, filters);
  };

  ui.actions.svcRefresh = () => {
    scope().forceRefresh = true;
    return ui.refresh();
  };
  ui.actions.svcPickShop = (el) => {
    const sel = document.getElementById("shop");
    if (sel) {
      sel.value = el.dataset.id || "";
      sel.dispatchEvent(new Event("change"));
    }
  };
  ui.actions.svcPickCfgShop = (el) => {
    scope().cfgShop = el.value;
    return ui.refresh();
  };
  ui.actions.svcTab = (el) => {
    const state = checkContext(el);
    state.tab = el.dataset.tab;
    state.page = 1;
    state.messages = [];
    return ui.refresh();
  };
  ui.actions.svcAnswered = (el) => {
    const state = checkContext(el);
    state.answered = el.dataset.value === "1";
    state.page = 1;
    return ui.refresh();
  };
  ui.actions.svcSearch = (form) => {
    const state = checkContext(form);
    state.search = form.elements.q.value.trim();
    state.page = 1;
    return ui.refresh();
  };
  ui.actions.svcRating = (el) => {
    const state = checkContext(el);
    state.rating = el.value;
    state.page = 1;
    return ui.refresh();
  };
  ui.actions.svcClearSearch = (el) => {
    const state = checkContext(el);
    state.search = "";
    state.rating = "";
    state.page = 1;
    return ui.refresh();
  };
  ui.actions.svcPrev = (el) => {
    const state = checkContext(el);
    state.page = Math.max(1, state.page - 1);
    return ui.refresh();
  };
  ui.actions.svcNext = (el) => {
    const state = checkContext(el);
    state.page += 1;
    return ui.refresh();
  };

  ui.actions.svcEditTemplate = (el) => {
    const state = checkContext(el);
    const sid = el.dataset.store || cfgStoreId(state);
    const item = el.dataset.id
      ? find(state.templates, el.dataset.id)
      : { id: "", kind: "feedback", name: "", text: "" };
    const options = ["feedback", "question"]
      .map(
        (k) =>
          '<option value="' + k + '" ' + (item.kind === k ? "selected" : "") + ">" + msgKind(k) + "</option>",
      )
      .join("");
    ui.modal(
      item.id ? "编辑回复模板" : "新建回复模板",
      formStart("svcSaveTemplate", item.id, sid) +
        '<p class="help">所属店铺：' +
        e(storeNameById(sid)) +
        "</p>" +
        '<label>适用消息<select name="kind">' +
        options +
        "</select></label>" +
        '<label>模板名称<input name="name" maxlength="100" required value="' +
        e(item.name) +
        '"></label>' +
        '<label>回复内容<textarea name="text" minlength="2" maxlength="5000" rows="6" required>' +
        e(item.text) +
        "</textarea></label>" +
        submit("保存模板"),
    );
  };
  ui.actions.svcSaveTemplate = async (form) => {
    checkContext(form);
    const body = Object.fromEntries(new FormData(form));
    body.store = form.dataset.store;
    if (form.dataset.id) body.id = form.dataset.id;
    await ui.api("templates/save", body);
    ui.close();
    ui.toast("回复模板已保存");
    await ui.refresh();
  };
  ui.actions.svcRemoveTemplate = (el) => {
    const row = find(checkContext(el).templates, el.dataset.id);
    const sid = el.dataset.store;
    ui.modal(
      "删除回复模板",
      formStart("svcDeleteTemplate", row.id, sid) +
        "<p>从 " +
        e(storeNameById(sid)) +
        " 删除「" +
        e(row.name) +
        "」？</p>" +
        submit("确认删除", true),
    );
  };
  ui.actions.svcDeleteTemplate = async (form) => {
    checkContext(form);
    await ui.api("templates/delete", { store: form.dataset.store, id: form.dataset.id });
    ui.close();
    ui.toast("模板已删除");
    await ui.refresh();
  };

  ui.actions.svcReply = async (el) => {
    const state = checkContext(el);
    const sid = el.dataset.store;
    const row = find(state.messages, el.dataset.id, sid);
    state.templates = await ui.api("templates?store=" + encodeURIComponent(sid));
    const opts = state.templates
      .filter((t) => t.kind === row.kind)
      .map((t) => '<option value="' + e(t.id) + '">' + e(t.name) + "</option>")
      .join("");
    ui.modal(
      "回复" + msgKind(row.kind),
      formStart("svcSendReply", row.id, sid) +
        '<div class="msg-card" style="padding:0 0 10px;border:0">' +
        ui.productPhoto(row.imageUrl, row.storeId, row.nmId, "msg-thumb") +
        '<div class="msg-body"><strong>' +
        e(row.title || msgKind(row.kind)) +
        '</strong><span class="meta">' +
        e(row.storeName) +
        (row.article ? " · 货号 " + e(row.article) : "") +
        (row.nmId ? " · WB " + e(row.nmId) : "") +
        "</span><p>" +
        e([row.text, row.pros, row.cons].filter(Boolean).join("\n") || "买家未填写文字") +
        "</p></div></div>" +
        '<label>回复模板<select data-change="svcInsertTemplate" ' +
        storeAttr(sid) +
        '><option value="">手动填写</option>' +
        opts +
        "</select></label>" +
        '<label>回复内容<textarea rows="6" minlength="2" maxlength="5000" name="text" required></textarea></label>' +
        '<span class="hint">将通过 ' +
        e(row.storeName || storeNameById(sid)) +
        " 的 API 发送回复，并立即在列表生效。</span>" +
        submit("确认发送回复"),
    );
  };
  ui.actions.svcInsertTemplate = (el) => {
    const state = checkContext(el);
    if (el.value) el.form.elements.text.value = find(state.templates, el.value).text;
  };
  ui.actions.svcSendReply = async (form) => {
    const state = checkContext(form);
    const sid = form.dataset.store;
    const row = find(state.messages, form.dataset.id, sid);
    const result = await ui.api("messages/reply", {
      store: sid,
      kind: row.kind,
      messageId: row.id,
      text: form.elements.text.value,
    });
    ui.close();
    ui.toast(result.detail);
    await ui.refresh();
  };

  const receiptNames = {
    sending: "提交中",
    applied: "已核对",
    pending: "待 WB 审核或读回",
    review: "待人工核对",
    other: "已有其他回复",
  };
  function forKind(kind, sid) {
    return storeAttr(sid) + ' data-kind="' + e(kind) + '"';
  }
  function scheduleCard(kind, value, sid) {
    const actions = btn("配置规则", "svcPolicy", "", "compact primary", forKind(kind, sid));
    const details =
      '<div class="mini-card"><div class="line"><strong>每 ' +
      e(value.minutes) +
      " 分钟</strong>" +
      badge(value.enabled ? "已启用" : "已暂停", value.enabled ? "good" : "") +
      "</div><p>" +
      e(value.rules.length) +
      " 条规则 · " +
      (value.include_existing ? "含历史未回复消息" : "仅处理启用后的新消息") +
      "</p>" +
      (value.last_at
        ? '<p class="meta">上次巡视 ' + e(date(value.last_at * 1000)) + " · " + e(value.last_result) + "</p>"
        : "") +
      '<div class="row-actions">' +
      btn("试匹配已保存规则", "svcPreview", "", "compact", forKind(kind, sid)) +
      (value.enabled ? btn("暂停巡视", "svcPause", "", "compact", forKind(kind, sid)) : "") +
      "</div></div>";
    const inbox = value.unresolved.length
      ? '<div class="mini-card"><strong>待核对回复</strong>' +
        '<p class="help">可在 <a href="https://seller.wildberries.ru/" target="_blank" rel="noopener noreferrer">WB 卖家后台</a> 按消息编号核对审核状态。若需手动回复，可在后台发送后回此核对。</p>' +
        value.unresolved
          .map(
            (r) =>
              '<div class="line"><span class="mono">' +
              e(r.message_id) +
              "</span>" +
              badge(receiptNames[r.state] || r.state, "warn") +
              (r.state === "sending"
                ? ""
                : btn(
                    "核对 WB 回复",
                    "svcVerifyReply",
                    "",
                    "compact",
                    forKind(kind, sid) + ' data-id="' + e(r.message_id) + '"',
                  )) +
              '</div><p class="meta">' +
              e(r.detail) +
              "</p>",
          )
          .join("") +
        "</div>"
      : "";
    const recent = value.receipts.filter((r) => r.state === "applied" || r.state === "other").slice(0, 4);
    const history = recent.length
      ? '<div class="mini-card"><strong>近期回复</strong>' +
        recent
          .map(
            (r) =>
              '<p class="meta">' +
              e(date(r.updated * 1000)) +
              " · " +
              e(r.source) +
              " · " +
              e(r.message_id) +
              " · " +
              e(receiptNames[r.state]) +
              "</p>",
          )
          .join("") +
        "</div>"
      : "";
    return panel(msgKind(kind) + "巡视", details + inbox + history, actions);
  }
  function ruleFields(kind, rule, templates, sid) {
    const options = templates
      .filter((t) => t.kind === kind)
      .map(
        (t) =>
          '<option value="' +
          e(t.id) +
          '" ' +
          (Number(t.id) === Number(rule.templateId) ? "selected" : "") +
          ">" +
          e(t.name) +
          "</option>",
      )
      .join("");
    const stars =
      kind === "feedback"
        ? '<div class="row-actions">' +
          [1, 2, 3, 4, 5]
            .map(
              (n) =>
                '<label class="check"><input name="stars" value="' +
                n +
                '" type="checkbox" ' +
                (rule.stars.includes(n) ? "checked" : "") +
                ">" +
                n +
                " 星</label>",
            )
            .join("") +
          "</div>"
        : "";
    return (
      '<div class="mini-card" data-rule><label>回复模板<select name="templateId" required>' +
      '<option value="">选择' +
      msgKind(kind) +
      "模板</option>" +
      options +
      "</select></label>" +
      stars +
      '<label>任一关键词<input name="keywords" value="' +
      e(rule.keywords.join("，")) +
      '" placeholder="用逗号分隔，留空匹配全部"></label><div class="row-actions">' +
      ["上移", "下移", "移除"]
        .map((name, i) => btn(name, "svcRuleEdit", "", "compact", forKind(kind, sid) + ' data-op="' + i + '"'))
        .join("") +
      "</div></div>"
    );
  }
  ui.actions.svcPolicy = (el) => {
    const s = checkContext(el),
      sid = el.dataset.store,
      kind = el.dataset.kind,
      value = s.schedule.types[kind];
    const toggle =
      '<label class="check"><input type="checkbox" name="enabled" ' +
      (value.enabled ? "checked " : "") +
      (!s.schedule.canSend ? "disabled " : "") +
      '>启用自动回复</label><label>巡视频率（分钟）<input type="number" min="1" max="1440" required name="minutes" value="' +
      e(value.minutes) +
      '"></label><label class="check"><input name="includeExisting" type="checkbox" ' +
      (value.include_existing ? "checked" : "") +
      ">同时处理启用前的历史未回复消息</label>";
    ui.modal(
      msgKind(kind) + "自动回复 · " + storeNameById(sid),
      '<form class="form" data-submit="svcSavePolicy" ' +
        forKind(kind, sid) +
        ' data-revision="' +
        e(value.revision) +
        '">' +
        toggle +
        '<p class="hint">默认从启用时的新消息开始巡视。按下列顺序匹配，第一个命中的模板将从本店自动发送。</p>' +
        (!s.schedule.canSend ? '<p class="notice">启用自动回复需要客户沟通接口的有效写权限。</p>' : "") +
        "<div data-rules>" +
        value.rules.map((r) => ruleFields(kind, r, s.templates, sid)).join("") +
        "</div>" +
        btn("添加规则", "svcAddRule", "plus", "compact", forKind(kind, sid)) +
        submit("保存巡视设置"),
    );
  };
  ui.actions.svcAddRule = (el) => {
    const s = checkContext(el),
      sid = el.dataset.store,
      kind = el.dataset.kind;
    el.form.querySelector("[data-rules]").insertAdjacentHTML(
      "beforeend",
      ruleFields(
        kind,
        { templateId: null, stars: kind === "feedback" ? [1, 2, 3, 4, 5] : [], keywords: [] },
        s.templates,
        sid,
      ),
    );
  };
  ui.actions.svcRuleEdit = (el) => {
    checkContext(el);
    const row = el.closest("[data-rule]");
    if (el.dataset.op === "0" && row.previousElementSibling) row.previousElementSibling.before(row);
    if (el.dataset.op === "1" && row.nextElementSibling) row.nextElementSibling.after(row);
    if (el.dataset.op === "2") row.remove();
  };
  ui.actions.svcSavePolicy = async (form) => {
    checkContext(form);
    const rules = [...form.querySelectorAll("[data-rule]")].map((node) => ({
      templateId: node.querySelector("select").value,
      keywords: node.querySelector("[name=keywords]").value.split(/[,，\n]/).map((w) => w.trim()).filter(Boolean),
      stars: [...node.querySelectorAll("[name=stars]:checked")].map((input) => Number(input.value)),
    }));
    await ui.api("customer/schedule", {
      store: form.dataset.store,
      kind: form.dataset.kind,
      revision: form.dataset.revision,
      minutes: form.elements.minutes.value,
      enabled: form.elements.enabled.checked && !form.elements.enabled.disabled,
      includeExisting: form.elements.includeExisting.checked,
      rules,
    });
    ui.close();
    ui.toast("巡视设置已保存");
    await ui.refresh();
  };
  ui.actions.svcPause = async (el) => {
    const s = checkContext(el),
      kind = el.dataset.kind;
    await ui.api("customer/schedule", {
      store: el.dataset.store,
      kind,
      revision: s.schedule.types[kind].revision,
      pauseOnly: true,
    });
    ui.toast("已暂停该类消息的自动回复");
    await ui.refresh();
  };
  ui.actions.svcPreview = async (el) => {
    checkContext(el);
    const result = await ui.api("customer/preview", { store: el.dataset.store, kind: el.dataset.kind });
    const list = result.matches
      .map(
        (r) =>
          '<div class="mini-card"><strong>' +
          e(r.template) +
          "</strong><p>" +
          e(r.text || "买家未填写文字") +
          (r.rating ? " · " + e(r.rating) + " 星" : "") +
          '</p><p class="notice">' +
          e(r.reply) +
          "</p></div>",
      )
      .join("");
    ui.modal(
      "规则匹配预览",
      '<p class="help">只读试算最近 ' +
        e(result.inspected) +
        " 条未回复消息（含历史），命中 " +
        e(result.matches.length) +
        " 条。</p>" +
        list,
    );
  };
  ui.actions.svcVerifyReply = async (el) => {
    checkContext(el);
    const result = await ui.api("customer/verify", {
      store: el.dataset.store,
      kind: el.dataset.kind,
      messageId: el.dataset.id,
    });
    ui.toast(result.detail);
    await ui.refresh();
  };

  const caseStates = {
    open: ["待处理", ""],
    checking: ["正在核对库存", "accent"],
    stock_unverified: ["库存待核实", "warn"],
    zero_verified: ["库存已清零", "accent"],
    trash_unverified: ["回收站待核实", "warn"],
    trash_stock_unverified: ["已在回收站，库存待核实", "warn"],
    trashed: ["已移入回收站", "good"],
  };
  function caseRows(rows) {
    if (!rows.length)
      return empty(
        "暂无投诉案件",
        "可通过「WB 数字仲裁浏览器插件」在另一浏览器一键识别投诉页面同步至此，或点击右上角手动录入。",
      );
    return (
      '<div class="table-scroll"><table><thead><tr><th>商品 / 案件编号</th><th>所属店铺</th><th>仲裁回复</th><th>商品处置</th>' +
      "<th>最近更新（北京时间）</th><th>操作</th></tr></thead><tbody>" +
      rows
        .map((row) => {
          const [label, type] = caseStates[row.status] || ["待核实", "warn"];
          const sid = row.store_id || ui.sid;
          const pdf = row.reply_text && row.reply_text.trim() ? rowBtn("下载 PDF", "svcDownload", row.id, "compact", sid) : "";
          const canWithdraw = !row.readonly && row.status !== "trashed";
          const submission = row.submitted_at
            ? badge("已登记提交", "good") + '<span class="tiny">' + e(date(row.submitted_at)) + "</span>"
            : badge("待登记提交", "");
          return (
            '<tr><td><div class="product">' +
            ui.productPhoto(row.imageUrl, sid, row.nm_id, "thumb") +
            "<div><strong>" +
            e(row.case_no) +
            '</strong><span class="tiny mono">WB ' +
            e(row.nm_id) +
            "</span></div></div></td><td>" +
            badge(row.store_name || storeNameById(sid), "accent") +
            "</td><td>" +
            submission +
            "</td><td>" +
            badge(label, type) +
            (row.detail ? '<span class="tiny">' + e(row.detail) + "</span>" : "") +
            '</td><td class="num">' +
            e(date(row.updated_at)) +
            '</td><td><div class="row-actions">' +
            rowBtn("编辑回复", "svcEditCase", row.id, "compact", sid) +
            pdf +
            rowBtn(row.submitted_at ? "撤销登记" : "登记提交", "svcSubmission", row.id, "compact", sid) +
            (canWithdraw ? rowBtn("清零下架", "svcWithdraw", row.id, "compact danger", sid) : "") +
            "</div></td></tr>"
          );
        })
        .join("") +
      "</tbody></table></div>"
    );
  }

  function extensionPanel(tokData, state) {
    const extPath = ui.settings.arbitrationExtensionPath || "";
    const tokBanner = state.lastToken
      ? '<div class="notice good"><strong>新连接令牌（请立即复制保存到浏览器插件，仅展示这一次）：</strong><div class="token-box">' +
        e(state.lastToken) +
        "</div>" +
        btn("复制令牌", "svcCopyToken", "", "compact primary") +
        "</div>"
      : "";
    let body =
      '<div class="mini-card">' +
      '<p>WB 官方暂未开放权利持有人数字仲裁接口，无法直接从接口读取投诉单。搭配独立插件文件夹 <span class="mono">' +
      e(extPath) +
      "</span>，同事可在另一浏览器多店铺切换 WB 卖家后台页面，点击「识别当前投诉」自动同步案件并下载中俄双语回复 PDF，必要时一键清零下架涉诉商品。</p>" +
      tokBanner;
    if (tokData.needsAdmin) {
      body +=
        '<p class="notice warn">当前处于本机未设密码过渡模式，请先初始化总账户密码后再为插件签发专属令牌。</p>' +
        '<div class="row-actions">' +
        btn("初始化总账户", "open-setup-admin", "shield", "compact primary") +
        "</div>";
    } else {
      const listHtml =
        tokData.tokens && tokData.tokens.length
          ? '<p class="meta">已签发 ' +
            e(tokData.tokens.length) +
            " 个插件令牌（最近创建：" +
            e(date(tokData.tokens[0].created * 1000)) +
            "）</p>"
          : '<p class="meta">当前尚未生成插件连接令牌</p>';
      body +=
        listHtml +
        '<form class="toolbar" data-submit="svcCreateArbToken"><input name="label" maxlength="60" placeholder="备注（如：仲裁电脑 Chrome）"><button class="btn primary compact" type="submit">生成插件连接令牌</button>' +
        (tokData.tokens && tokData.tokens.length ? btn("撤销全部旧令牌", "svcRevokeArbTokens", "", "compact") : "") +
        "</form>";
    }
    body += "</div>";
    return panel("WB 数字仲裁浏览器插件", body);
  }

  ui.pages.rights = async () => {
    const state = scope();
    const list = formalStores();
    if (!list.length) return ui.empty("暂无可访问的店铺", "请在店铺管理添加店铺，或联系总账户分配店铺权限。");
    const [casesList, tokData] = await Promise.all([
      ui.api("cases"),
      ui.api("arbitration/tokens").catch(() => ({ needsAdmin: false, tokens: [] })),
    ]);
    state.cases = casesList;
    const guide =
      '<div class="notice">1. 在另一浏览器打开 WB 卖家后台「权利持有人 → 数字仲裁」用插件识别案件，或在下方手动录入。2. 编辑中俄双语申诉内容并导出 PDF，在原案件上传提交后点击「登记提交」。3. 需紧急下架时点击「清零下架」，工作台将通过 WB 库存与回收站接口自动完成全仓清零与回收站核对。 ' +
      '<a target="_blank" rel="noopener noreferrer" href="https://seller.wildberries.ru/instructions/ch/ch/material/digital-arbitration-china">WB 数字仲裁说明 ↗</a></div>';
    return (
      heading(
        "侵权投诉",
        ui.sid ? ui.store().name : `全部授权店铺案件汇总（${list.length} 店）`,
        btn("录入案件", "svcEditCase", "plus", "primary", storeAttr(ui.sid || list[0].id)),
      ) +
      guide +
      extensionPanel(tokData, state) +
      panel(
        ui.sid ? "本店案件" : `全部授权店铺案件（${state.cases.length}）`,
        caseRows(state.cases),
        btn("刷新", "svcRefresh", "refresh", "compact"),
      )
    );
  };

  ui.actions.svcCopyToken = async () => {
    const tok = scope().lastToken;
    if (!tok) return;
    await navigator.clipboard.writeText(tok);
    ui.toast("连接令牌已复制到剪贴板");
  };
  ui.actions.svcCreateArbToken = async (form) => {
    const label = String(form.elements.label.value || "").trim() || "WB 仲裁浏览器插件";
    const res = await ui.api("arbitration/token", { label });
    scope().lastToken = res.token;
    ui.toast("已生成新插件连接令牌，请复制到仲裁插件设置中");
    await ui.refresh();
  };
  ui.actions.svcRevokeArbTokens = async () => {
    await ui.api("arbitration/tokens/revoke", {});
    scope().lastToken = "";
    ui.toast("已撤销所有旧版插件连接令牌");
    await ui.refresh();
  };

  ui.actions.svcEditCase = (el) => {
    const state = checkContext(el);
    const rowSid = el.dataset.store || ui.sid || formalStores()[0]?.id || "";
    const item = el.dataset.id
      ? find(state.cases, el.dataset.id, rowSid)
      : { id: "", store_id: rowSid, case_no: "", nm_id: "", reply_text: "" };
    const locked = item.id ? "readonly" : "";
    const storePicker = item.id
      ? '<p class="help">所属店铺：' +
        e(item.store_name || storeNameById(rowSid)) +
        "</p>"
      : '<label>所属店铺<select name="store" required>' +
        formalStores()
          .map(
            (s) =>
              '<option value="' +
              e(s.id) +
              '" ' +
              (s.id === rowSid ? "selected" : "") +
              ">" +
              e(s.name) +
              "</option>",
          )
          .join("") +
        "</select></label>";
    const presetOpts = CASE_PRESETS.map((p) => '<option value="' + e(p.id) + '">' + e(p.name) + "</option>").join("");
    ui.modal(
      item.id ? "编辑案件回复" : "录入投诉案件",
      formStart("svcSaveCase", item.id, rowSid) +
        storePicker +
        '<label>WB 案件编号<input name="caseNo" maxlength="140" required ' +
        locked +
        ' value="' +
        e(item.case_no) +
        '"></label><label>涉诉 WB 商品编号<input name="nmId" inputmode="numeric" pattern="[0-9]+" required ' +
        locked +
        ' value="' +
        e(item.nm_id) +
        '"></label><label>快速套用回复模板<select data-change="svcInsertCasePreset"><option value="">选择模板自动填充（可再修改）</option>' +
        presetOpts +
        '</select></label><label>回复正文（支持中俄双语自动生成 PDF）<textarea name="text" maxlength="50000" rows="9">' +
        e(item.reply_text || "") +
        "</textarea></label>" +
        submit("保存案件"),
    );
  };
  ui.actions.svcInsertCasePreset = (el) => {
    const p = CASE_PRESETS.find((x) => x.id === el.value);
    if (p) el.form.elements.text.value = p.text;
  };
  ui.actions.svcSaveCase = async (form) => {
    checkContext(form);
    const body = Object.fromEntries(new FormData(form));
    if (!body.store) body.store = form.dataset.store;
    if (form.dataset.id) body.id = form.dataset.id;
    await ui.api("cases/save", body);
    ui.close();
    ui.toast("案件已保存");
    await ui.refresh();
  };
  ui.actions.svcSubmission = (el) => {
    const sid = el.dataset.store;
    const row = find(checkContext(el).cases, el.dataset.id, sid);
    const submitted = !row.submitted_at;
    ui.modal(
      submitted ? "登记仲裁回复已提交" : "撤销本地提交登记",
      formStart("svcSetSubmission", row.id, sid) +
        "<p>" +
        e(row.store_name || storeNameById(sid)) +
        " · " +
        e(row.case_no) +
        " · WB " +
        e(row.nm_id) +
        "</p>" +
        (submitted
          ? "<p>请在 WB 数字仲裁后台确认该案件的回复已提交，再登记到工作台。</p>"
          : "<p>该案件将恢复为「待登记提交」。此操作只更新本地工作台记录。</p>") +
        '<input type="hidden" name="submitted" value="' +
        (submitted ? "1" : "0") +
        '">' +
        submit(submitted ? "我已在 WB 后台提交" : "确认撤销登记"),
    );
  };
  ui.actions.svcSetSubmission = async (form) => {
    const sid = form.dataset.store;
    const row = find(checkContext(form).cases, form.dataset.id, sid);
    const submitted = form.elements.submitted.value === "1";
    await ui.api("cases/submission", { store: sid, id: row.id, submitted });
    ui.close();
    ui.toast(submitted ? "已登记仲裁回复提交时间" : "已撤销本地提交登记");
    await ui.refresh();
  };
  ui.actions.svcDownload = async (el) => {
    const sid = el.dataset.store;
    const row = find(checkContext(el).cases, el.dataset.id, sid);
    const qs = new URLSearchParams({ store: sid, id: String(row.id) });
    const res = await fetch("/api/case-pdf?" + qs, { credentials: "same-origin" });
    if (!res.ok) {
      const error = await res.json().catch(() => ({}));
      throw Error(error.error || error.message || "无法生成案件 PDF");
    }
    if (!(res.headers.get("content-type") || "").includes("application/pdf")) throw Error("未收到 PDF 文件");
    const url = URL.createObjectURL(await res.blob());
    const a = document.createElement("a");
    a.href = url;
    a.download = "WB-投诉回复-" + row.nm_id + "-" + row.id + ".pdf";
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  };
  ui.actions.svcWithdraw = (el) => {
    const sid = el.dataset.store;
    const row = find(checkContext(el).cases, el.dataset.id, sid);
    ui.modal(
      "确认清零并下架",
      formStart("svcConfirmWithdraw", row.id, sid) +
        '<div class="notice error"><strong>' +
        e(row.store_name || storeNameById(sid)) +
        " · WB " +
        e(row.nm_id) +
        "</strong><br>" +
        "将把该商品所有规格在全部 FBS 仓的库存设为 0，逐项核对后移入回收站。</div><p>案件 " +
        e(row.case_no) +
        '</p><label>输入完整的 WB 商品编号以确认<input name="confirm" required inputmode="numeric" pattern="[0-9]+" autocomplete="off"></label>' +
        submit("执行清零并下架", true),
    );
  };
  ui.actions.svcConfirmWithdraw = async (form) => {
    const sid = form.dataset.store;
    const row = find(checkContext(form).cases, form.dataset.id, sid);
    const confirm = form.elements.confirm.value;
    if (confirm !== String(row.nm_id)) throw Error("输入的商品编号与案件不符。");
    const job = await ui.api("cases/withdraw", { store: sid, id: row.id, nmId: row.nm_id, confirm });
    ui.close();
    await ui.watch(job);
    await ui.refresh();
  };
})();
