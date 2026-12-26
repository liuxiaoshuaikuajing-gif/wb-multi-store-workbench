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
        claimSearch: "",
        claimPhase: "",
        claimOwner: "",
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
        "可从右上角录入历史案件，或使用仲裁助手登记。",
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
    const tokBanner = state.lastToken
      ? '<div class="notice good"><strong>新连接令牌（请立即复制保存到浏览器插件，仅展示这一次）：</strong><div class="token-box">' +
        e(state.lastToken) +
        "</div>" +
        btn("复制令牌", "svcCopyToken", "", "compact primary") +
        "</div>"
      : "";
    let body =
      '<div class="mini-card">' +
      '<p>仲裁助手可登记历史案件、生成回复 PDF 和查询处置状态。下载后解压，在 Chrome 或 Edge 的扩展管理中加载文件夹，再填入工作台地址和本账号的连接令牌。</p>' +
      '<a class="btn compact" href="/api/rights/plugin.zip" download>下载仲裁助手 ZIP</a>' +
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

  const claimPhases = {manual_processing:"正在处置商品", manual_pdf:"回复 PDF 已生成，待上传 WB", manual_review:"商品处置待核对", checking:"逐件核验", review:"待重新核对", skipped:"已跳过", upload_check:"等待原上传回执",
    uploaded:"附件已上传", sent_check:"回复待核对", confirmed:"WB 已确认"};
  const epochLabel = n => n ? new Date(n*1000).toLocaleString("zh-CN",{timeZone:"Asia/Shanghai",hour12:false}) : "—";
  function automationPanel(data) {
    const configured = data.stores.filter(s => s.providerConfigured);
    if (!configured.length) return "";
    const rows = configured.map(s => {
      const state = !s.providerConfigured ? "待接入授权投诉渠道" : !s.enabled ? "已暂停" : !s.lastCheck ? "等待首次检查" : s.lastCheck>s.lastSuccess ? "上次读取失败" : "已启用";
      const pending = data.claims.filter(c => c.store_id===s.id && !c.phase.startsWith("manual_") && !["skipped","confirmed"].includes(c.phase)).length;
      return `<tr><td>${e(s.name)}<span class="tiny mono">${e(s.sellerSid)}</span></td><td>${e(state)}
        <span class="tiny">${e(s.detail)}</span></td><td>${pending}</td><td>${epochLabel(s.lastSuccess)}</td>
        <td>${btn(s.enabled?"暂停":"启用自动处理","svcToggleAutomation","","compact",
          `data-store="${e(s.id)}" data-enable="${s.enabled?"0":"1"}" ${(!s.enabled && (!s.canWithdraw || !s.providerConfigured))?"disabled":""}`)}</td></tr>`;
    }).join("");
    return panel("已接入的投诉渠道",'<details class="mini-card"><summary>渠道使用说明</summary><p>已配置的渠道可自动读取该商家的新投诉，核验商品后上传附件并向 WB 回复。渠道案件会显示派发和回执状态。</p></details>' +
      '<div class="table-scroll"><table><thead><tr><th>店铺 / WB 身份</th><th>自动处理</th><th>待处理</th><th>最近成功检查</th><th>操作</th></tr></thead><tbody>'+rows+'</tbody></table></div>',"");
  }
  function proofLink(store, claim, attempt, label) {
    if (!attempt) return "";
    const params = new URLSearchParams({store, claimId:claim, attemptId:attempt});
    return '<a class="btn compact" href="/api/arbitration/proof?' + e(params.toString()) + '" download>' + e(label) + '</a>';
  }

  function manualReceipt(state) {
    const receipt = state.manualLast;
    if (!receipt) return "";
    const row = state.automation.claims.find(c => c.store_id===receipt.store && c.claim===receipt.claim) || receipt;
    return `<strong>${e(storeNameById(receipt.store))} · ${e(receipt.claim)}</strong> · ${e(claimPhases[row.phase] || row.phase)}
      <p>${e(row.detail || "")}</p>` +
      (row.phase === "manual_pdf" ? proofLink(receipt.store, receipt.claim, row.attempt, "下载回复 PDF") + '<p>请在 WB 卖家后台打开同一店铺、同一案件，上传回复 PDF 并提交。</p>' : "");
  }

  function manualPanel(state) {
    const stores = state.automation.stores.filter(s => s.canWithdraw);
    const instructions = '<details class="mini-card"><summary>使用说明</summary><ol>' +
      '<li>在 WB 卖家后台打开投诉，将案件编号和全部涉诉 WB 商品编号复制到此处。多个商品可分行或用逗号分隔。</li>' +
      '<li>核对店铺和商品后提交。工作台会在所选店铺逐仓、逐规格清零 FBS 库存，移入回收站并回读核验。已在回收站或未查到的商品会记录实际结果。</li>' +
      '<li>完成后下载本案回复 PDF，到 WB 卖家后台的同一案件上传并提交。关闭本页后，服务器会继续处置，可稍后回来查看。</li></ol></details>';
    if (!stores.length) return panel("手动录入并处置", instructions +
      '<p class="panel-body">当前范围内没有可处置的正式店铺。请检查店铺授权是否有效，以及商品内容和 Marketplace 库存写权限。</p>');
    const selector = ui.sid
      ? '<label>处置店铺<input readonly value="' + e(storeNameById(ui.sid)) + '"><input type="hidden" name="store" value="' + e(ui.sid) + '"></label>'
      : '<label>处置店铺<select name="store" required><option value="">请选择本案所属店铺</option>' +
          stores.map(s=>'<option value="'+e(s.id)+'">'+e(s.name)+'</option>').join("")+'</select></label>';
    return panel("手动录入并处置", instructions + formStart("svcManualClaim") + selector +
      '<div class="form-grid"><label>WB 案件编号<input name="caseNo" required autocomplete="off"></label>' +
      '<label>涉诉 WB 商品编号<textarea name="nmIds" rows="3" required placeholder="每行一个编号，或用逗号分隔，最多 100 个"></textarea></label></div>' +
      '<p class="help">提交后将清零所填商品在本店的 FBS 库存，并将商品移入回收站。生成的回复 PDF 由你上传到 WB。</p>' +
      '<button type="submit" class="btn danger">提交并清零下架</button></form><div id="rightsManualReceipt" class="panel-body" role="status">' +
      manualReceipt(state) + '</div>');
  }

  function autoCaseList(data, legacy, state) {
    const ownerFilter = !ui.sid && ui.isAdmin() && (ui.agents || []).length ? `<select name="owner" aria-label="所属主体"><option value="">全部主体</option>${[["main","主工作台"],...ui.agents.map(a=>[String(a.id),"代理 · "+(a.displayName||a.username)])].map(([id,name])=>
      `<option value="${e(id)}" ${id===state.claimOwner?"selected":""}>${e(name)}</option>`).join("")}</select>` : "";
    const controls = `<form class="toolbar" data-submit="svcFindClaims"><input name="q" placeholder="店铺、案件号或 WB 商品编号" value="${e(state.claimSearch)}">
      ${ownerFilter}<select name="phase" aria-label="案件状态"><option value="">全部状态</option>${Object.entries({...claimPhases,manual:"历史登记"}).map(([key,label])=>
        `<option value="${key}" ${state.claimPhase===key?"selected":""}>${e(label)}</option>`).join("")}</select><button class="btn">查询</button></form>`;
    return controls + '<div id="rightsClaimRows" data-shop="' + e(ui.sid) + '">' + claimRows(data, legacy, state) +
      '</div><p id="rightsPollNote" class="help" role="status"></p>';
  }

  function claimRows(data, legacy, state) {
    const owners = new Map(ui.stores.map(s=>[s.id,String(s.owner_agent_id || "main")]));
    const groups = new Map();
    for (const r of legacy) {
      const key = r.store_id+"|"+r.case_no;
      if (!groups.has(key)) groups.set(key,{store_id:r.store_id,claim:r.case_no,phase:"manual",products:[],manual:[]});
      groups.get(key).manual.push(r);
    }
    for (const c of data.claims) {
      const key=c.store_id+"|"+c.claim;
      groups.set(key,{...c,manual:groups.get(key)?.manual||[]});
    }
    const ordered=[...groups.values()].sort((a,b)=>Number(["confirmed","skipped","manual"].includes(a.phase))-Number(["confirmed","skipped","manual"].includes(b.phase))||(b.updated||0)-(a.updated||0));
    const rows=ordered.filter(c => (!state.claimPhase || c.phase===state.claimPhase) && (!state.claimOwner || owners.get(c.store_id)===state.claimOwner) &&
      [storeNameById(c.store_id),c.claim,...c.products.map(x=>x.nm),...c.manual.map(x=>x.nm_id)].join(" ").toLowerCase().includes(state.claimSearch.toLowerCase()));
    return rows.map(c=>{
      const products=c.products.map(p=>`<li>WB ${e(p.nm)} · ${e(({archived:"已在回收站，FBS 库存核实为零",absent:"在售及回收站均未查到",pending:"等待核实"})[p.state]||p.state)}
        ${p.at?" · "+epochLabel(p.at):""}${p.warehouses?" · 仓库 "+e(p.warehouses.join(", "))+" · 规格 "+e(p.sizes.join(", ")):""}</li>`).join("");
      const manual = c.phase.startsWith("manual_");
      const pdf = (!manual || c.phase==="manual_pdf") ? proofLink(c.store_id,c.claim,c.attempt,manual?"下载回复 PDF":"下载本案核验 PDF") : "";
      const key = JSON.stringify([c.store_id,c.claim]);
      return `<details class="mini-card" data-claim-key="${e(key)}"><summary><strong>${e(storeNameById(c.store_id))} · ${e(c.claim)}</strong> · ${e(claimPhases[c.phase]||"历史登记")} · ${new Set([...c.products.map(p=>String(p.nm)),...c.manual.map(r=>String(r.nm_id))]).size} 件商品</summary>
        <p>${e(c.detail||"")}${c.retry?" · 下次复查 "+epochLabel(c.retry):""}</p>${products?"<ul>"+products+"</ul>":""}${pdf}${c.phase==="manual_pdf"?"<p>请在 WB 卖家后台进入本案，上传回复 PDF 并提交。</p>":""}${c.manual.length?caseRows(c.manual):""}</details>`;
    }).join("") || empty("暂无匹配案件","可在上方录入新案件，或调整查询条件。");
  }
  let claimTimer, claimRequest = 0;
  function rightsRoot(state) {
    const node = document.getElementById("rightsClaimRows");
    return current === state && ui.sid === state.shop && node?.dataset.shop === ui.sid ? node : null;
  }

  function drawClaims(state) {
    const root = rightsRoot(state);
    if (!root) return;
    const opened = new Set([...root.querySelectorAll("details[open][data-claim-key]")].map(el => el.dataset.claimKey));
    root.innerHTML = claimRows(state.automation, state.cases, state);
    for (const el of root.querySelectorAll("details[data-claim-key]")) el.open = opened.has(el.dataset.claimKey);
    const receipt = document.getElementById("rightsManualReceipt");
    if (receipt) receipt.innerHTML = manualReceipt(state);
  }

  function scheduleClaimPoll(state) {
    clearTimeout(claimTimer);
    const waiting = state.automation.claims.some(c => c.phase === "manual_processing");
    if (!waiting) return;
    claimTimer = setTimeout(() => {
      if (!rightsRoot(state)) return;
      if (document.hidden) scheduleClaimPoll(state);
      else refreshClaims(state);
    }, 8000);
  }

  async function refreshClaims(state, includeHistory=false) {
    const root = rightsRoot(state);
    if (!root) return;
    const sequence = ++claimRequest;
    try {
      const [data, records] = await Promise.all([ui.api("rights/automation"), includeHistory ? ui.api("cases") : state.cases]);
      if (sequence !== claimRequest || root !== rightsRoot(state)) return;
      const changed = includeHistory || JSON.stringify(data.claims) !== JSON.stringify(state.automation.claims);
      state.automation = data;
      state.cases = records;
      if (changed) drawClaims(state);
      document.getElementById("rightsPollNote").textContent = "";
    } catch (error) {
      if (sequence !== claimRequest || root !== rightsRoot(state)) return;
      document.getElementById("rightsPollNote").textContent = "进度更新失败，可点击刷新。" + error.message;
    }
    scheduleClaimPoll(state);
  }

  function claimProductIds(raw) {
    const values = raw.trim().split(/[,，、\s]+/).filter(Boolean);
    if (!values.length) throw Error("请填写涉诉 WB 商品编号。");
    const ids = new Set();
    for (const value of values) {
      const n = Number(value);
      if (!/^\d+$/.test(value) || !Number.isSafeInteger(n) || n <= 0)
        throw Error("商品编号须为正整数，请检查「" + value + "」。");
      ids.add(n);
    }
    if (ids.size > 100) throw Error("单个案件最多处置 100 个不同的商品编号。");
    return [...ids];
  }

  ui.actions.svcManualClaim = async form => {
    const state = checkContext(form);
    if (state.submittingManual) return;
    const store = form.elements.store.value;
    if ((ui.sid && ui.sid !== store) || !state.automation.stores.some(s=>s.id===store && s.canWithdraw))
      throw Error("请明确选择有处置权限的正式店铺。");
    const caseNo = form.elements.caseNo.value.trim();
    if (!caseNo || caseNo.length > 140 || /[\x00-\x1f\x7f-\x9f]/.test(caseNo))
      throw Error("案件编号须为 1 至 140 个字符，不能包含控制字符。");
    const nmIds = claimProductIds(form.elements.nmIds.value);
    state.submittingManual = true;
    try {
      const result = await ui.api("rights/manual", {store, caseNo, nmIds});
      if (current !== state || !rightsRoot(state)) return;
      if (result.store !== store || result.claim !== caseNo) throw Error("返回的案件与录入内容不符，请在案件记录中核对。");
      ++claimRequest;
      let attempt = result.attempt || result.attemptId || "";
      if (!attempt && result.pdfUrl) {
        const pdf = new URL(result.pdfUrl, location.origin);
        if (pdf.origin === location.origin && pdf.pathname === "/api/arbitration/proof" &&
            pdf.searchParams.get("store") === store && pdf.searchParams.get("claimId") === caseNo) attempt = pdf.searchParams.get("attemptId") || "";
      }
      state.manualLast = {...result, attempt};
      const prior = state.automation.claims.find(c=>c.store_id===store && c.claim===caseNo);
      const accepted = {...prior, ...result, attempt, store_id:store,
        products:result.products || prior?.products || nmIds.map(nm=>({nm,state:"pending"})),
        retry:result.retryAt || 0, updated:result.updated || Date.now()/1000};
      state.automation.claims = [accepted,...state.automation.claims.filter(c=>c!==prior)];
      drawClaims(state);
      ui.toast(claimPhases[result.phase] || "案件已录入");
      await refreshClaims(state);
    } finally {
      state.submittingManual = false;
    }
  };
  ui.actions.svcRefreshClaims = () => refreshClaims(scope(), true);
  ui.actions.svcFindClaims = form => {
    const state=scope();
    state.claimSearch=form.elements.q.value.trim();state.claimPhase=form.elements.phase.value;
    state.claimOwner=form.elements.owner?.value || "";
    drawClaims(state);
  };
  ui.actions.svcToggleAutomation = async el=>{
    await ui.api("rights/configure",{store:el.dataset.store,enabled:el.dataset.enable==="1"});
    await ui.refresh();
  };
  ui.pages.rights = async () => {
    const state = scope();
    const list = formalStores();
    if (!list.length) return ui.empty("暂无可访问的店铺", "请在店铺管理添加店铺，或联系总账户分配店铺权限。");
    const [casesList, tokData,automation] = await Promise.all([
      ui.api("cases"),
      ui.api("arbitration/tokens").catch(() => ({ needsAdmin: false, tokens: [] })),
      ui.api("rights/automation"),
    ]);
    if (current !== state || ui.sid !== state.shop) return "";
    state.cases = casesList;
    state.automation = automation;
    scheduleClaimPoll(state);
    return heading(
        "侵权投诉",
        ui.sid ? ui.store().name : `全部授权正式店铺（${automation.stores.length} 店）`,
        btn("历史案件登记", "svcEditCase", "plus", "", storeAttr(ui.sid || list[0].id)),
      ) +
      manualPanel(state) +
      panel(
        ui.sid ? "本店案件" : "全部授权店铺案件",
        autoCaseList(automation,state.cases,state),
        btn("刷新", "svcRefreshClaims", "refresh", "compact"),
      ) + automationPanel(automation) + extensionPanel(tokData,state);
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
