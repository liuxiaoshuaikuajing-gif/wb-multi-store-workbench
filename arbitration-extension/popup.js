(() => {
  "use strict";

  const PRESETS = {
    self_remove:
      "Здравствуйте!\n\n" +
      "Мы уважаем права интеллектуальной собственности правообладателя. " +
      "По получении уведомления по данному обращению мы незамедлительно обнулили остатки товара на всех складах и перенесли карточку товара в корзину (сняли с продажи).\n" +
      "Товар больше не предлагается к продаже на площадке Wildberries. Просим учесть принятые меры при рассмотрении обращения.\n\n" +
      "说明：我方已核实权利持有人投诉信息，并已第一时间将该涉诉商品在所有仓库清零库存并移入回收站下架停售，请予以审核。",
    lawful_source:
      "Здравствуйте!\n\n" +
      "Заявленный товар был приобретен на законных основаниях у официального поставщика. " +
      "Нарушение исключительных прав правообладателя не допускалось. Подтверждающие закупочные документы готовы к представлению по дополнительному запросу.\n" +
      "Просим рассмотреть настоящие пояснения и отклонить требования заявителя.\n\n" +
      "说明：涉诉商品系我方通过正规渠道合法采购销售，不存在恶意侵权行为，如有需要可进一步提交采购凭证核验。",
    non_infringe:
      "Здравствуйте!\n\n" +
      "Предлагаемый нами товар имеет иной дизайн, маркировку и конструктивные характеристики, не использует охраняемые средства индивидуализации заявителя и не вводит покупателей в заблуждение.\n" +
      "В подтверждение отсутствия нарушений прикладываем пояснения по характеристикам товара. Просим отказать в удовлетворении жалобы.\n\n" +
      "说明：我方在售商品在外观设计、品牌标识及规格参数上与投诉方主张权利对象存在明显差异，不会造成消费者混淆，请求驳回本次投诉。",
  };

  const $ = (id) => document.getElementById(id);
  let loadedStores = [];

  function showNotice(text, tone = "") {
    const el = $("notice");
    el.hidden = false;
    el.className = "notice" + (tone ? " " + tone : "");
    el.textContent = text;
  }

  function cleanBaseUrl(raw) {
    const val = String(raw || "").trim().replace(/\/+$/, "");
    if (!val) throw Error("请填写工作台地址，例如 http://127.0.0.1:18765");
    return val;
  }

  async function api(path, options = {}) {
    const base = cleanBaseUrl($("baseUrl").value);
    const token = String($("apiToken").value || "").trim();
    if (!token) throw Error("请先填写从工作台「侵权投诉」页面生成的插件连接令牌");
    const headers = { Authorization: "Bearer " + token, ...(options.headers || {}) };
    if (options.body && !headers["Content-Type"]) headers["Content-Type"] = "application/json";
    const res = await fetch(base + "/api/" + path, { ...options, headers });
    if (options.binary) {
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw Error(err.error || `请求失败 (${res.status})`);
      }
      return res;
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw Error(data.error || `请求失败 (${res.status})`);
    return data;
  }

  function matchStoreDropdown(detectedName) {
    const sel = $("storeId");
    if (!loadedStores.length) return;
    const raw = String(detectedName || "").trim().toLowerCase();
    if (!raw) return;
    const found =
      loadedStores.find((s) => s.name.toLowerCase() === raw) ||
      loadedStores.find((s) => raw.includes(s.name.toLowerCase()) || s.name.toLowerCase().includes(raw));
    if (found) sel.value = found.id;
  }

  async function loadConnection(quiet = false) {
    try {
      const data = await api("arbitration/status");
      loadedStores = data.stores || [];
      const sel = $("storeId");
      sel.innerHTML = loadedStores.length
        ? loadedStores
            .map(
              (s) =>
                `<option value="${s.id}">${s.name}${s.canWithdraw ? "" : "（仅可导出PDF，不可下架）"}</option>`,
            )
            .join("")
        : '<option value="">当前账号下暂无授权店铺</option>';
      $("connStatus").textContent = `已连接：${data.user || "工作台"}（${loadedStores.length} 店）`;
      $("cfgPanel").open = false;
      matchStoreDropdown($("detectedStore").textContent);
      if (!quiet) showNotice("工作台连接成功，已加载可操作店铺列表。", "good");
    } catch (err) {
      $("connStatus").textContent = "连接失败";
      if (!quiet) showNotice(err.message, "error");
    }
  }

  function applyDetection(data) {
    if (!data) return;
    if (data.storeName) {
      $("detectedStore").textContent = data.storeName;
      matchStoreDropdown(data.storeName);
    } else {
      $("detectedStore").textContent = "未自动识别到店铺名（请在下方手动选店）";
    }
    if (data.caseNo) $("caseNo").value = data.caseNo;
    if (data.nmId) $("nmId").value = data.nmId;
  }

  async function scanActiveTab() {
    try {
      const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
      if (tab && tab.id && /^https:\/\/seller\.wildberries\.(cn|ru)\//i.test(tab.url || "")) {
        const res = await chrome.tabs.sendMessage(tab.id, { type: "wbArbExtract" });
        applyDetection(res);
        return;
      }
    } catch {}
    const cached = await chrome.storage.local.get("wbArbLastCapture");
    if (cached && cached.wbArbLastCapture) applyDetection(cached.wbArbLastCapture);
  }

  async function syncCaseToWorkbench() {
    const storeId = $("storeId").value;
    if (!storeId) throw Error("请先测试连接并选择对应的 WB 店铺");
    const caseNo = $("caseNo").value.trim();
    const nmId = $("nmId").value.trim();
    const replyText = $("replyText").value;
    if (!caseNo) throw Error("请填写或识别 WB 案件编号");
    if (!/^\d+$/.test(nmId)) throw Error("请填写正确的 WB 商品编号（纯数字）");
    return api("arbitration/recognize", {
      method: "POST",
      body: JSON.stringify({
        storeId,
        storeName: $("detectedStore").textContent,
        caseNo,
        nmId,
        replyText,
      }),
    });
  }

  $("btnSaveConn").addEventListener("click", async () => {
    const baseUrl = $("baseUrl").value.trim() || "http://127.0.0.1:18765";
    const apiToken = $("apiToken").value.trim();
    await chrome.storage.local.set({ wbArbBaseUrl: baseUrl, wbArbToken: apiToken });
    await loadConnection(false);
  });

  $("btnScan").addEventListener("click", async () => {
    await scanActiveTab();
    showNotice("已尝试从当前激活的 WB 卖家后台页面重新识别案件和商品编号。");
  });

  $("presetSelect").addEventListener("change", (ev) => {
    const text = PRESETS[ev.target.value];
    if (text) $("replyText").value = text;
  });

  $("btnPdf").addEventListener("click", async () => {
    const btn = $("btnPdf");
    btn.disabled = true;
    try {
      if (!$("replyText").value.trim()) throw Error("请先填写或套用申诉回复正文，再生成 PDF");
      const rec = await syncCaseToWorkbench();
      const qs = new URLSearchParams({ store: rec.store.id, id: String(rec.case.id) });
      const res = await api("arbitration/pdf?" + qs, { binary: true });
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      await chrome.downloads.download({
        url,
        filename: `WB-投诉回复-${rec.case.nm_id}-${rec.case.id}.pdf`,
        saveAs: false,
      });
      setTimeout(() => URL.revokeObjectURL(url), 60000);
      showNotice(`案件 ${rec.case.case_no} 已同步到「${rec.store.name}」并开始下载 PDF 回复。`, "good");
    } catch (err) {
      showNotice(err.message, "error");
    } finally {
      btn.disabled = false;
    }
  });

  $("btnShowWithdraw").addEventListener("click", () => {
    $("confirmNmId").value = "";
    $("withdrawBox").hidden = false;
  });

  $("btnCancelWithdraw").addEventListener("click", () => {
    $("withdrawBox").hidden = true;
  });

  $("btnDoWithdraw").addEventListener("click", async () => {
    const btn = $("btnDoWithdraw");
    btn.disabled = true;
    try {
      const nmId = $("nmId").value.trim();
      const confirm = $("confirmNmId").value.trim();
      if (!nmId || confirm !== nmId) throw Error("确认输入的 WB 商品编号与上方不一致。");
      const rec = await syncCaseToWorkbench();
      if (!rec.canWithdraw) throw Error("所选店铺的 API 令牌缺少内容/库存写入权限，无法自动下架。");
      showNotice("已同步案件，正在清零所有 FBS 仓库库存并移入回收站...");
      const jobRes = await api("arbitration/withdraw", {
        method: "POST",
        body: JSON.stringify({
          store: rec.store.id,
          id: rec.case.id,
          nmId: rec.case.nm_id,
          confirm,
        }),
      });
      for (let i = 0; i < 45; i += 1) {
        await new Promise((r) => setTimeout(r, 1500));
        const st = await api("arbitration/job?id=" + encodeURIComponent(jobRes.jobId));
        if (st.state === "完成") {
          $("withdrawBox").hidden = true;
          showNotice(`「${rec.store.name}」商品 WB ${rec.case.nm_id} 已完成清零并移入回收站：${st.detail}`, "good");
          return;
        }
        if (st.state === "失败") throw Error(st.detail || "清零下架执行失败");
      }
      showNotice("清零下架任务仍在后台运行，请在工作台「侵权投诉」或「操作日志」查看最终结果。");
    } catch (err) {
      showNotice(err.message, "error");
    } finally {
      btn.disabled = false;
    }
  });

  document.addEventListener("DOMContentLoaded", async () => {
    const saved = await chrome.storage.local.get(["wbArbBaseUrl", "wbArbToken"]);
    $("baseUrl").value = saved.wbArbBaseUrl || "http://127.0.0.1:18765";
    $("apiToken").value = saved.wbArbToken || "";
    await scanActiveTab();
    if (saved.wbArbToken) await loadConnection(true);
  });
})();
