const WBDesk = (() => {
  const defaultOrigin = 'http://127.0.0.1:18765';
  const storage = chrome.storage.session;
  const pageURL = chrome.runtime.getURL('popup/popup.html');

  class BatchPause extends Error {
    constructor(message, reopen = false, uncertain = false) {
      super(message);
      this.reopen = reopen;
      this.uncertain = uncertain;
    }
  }

  async function request(session, method, data = {}) {
    const base = WBDeskOrigins.isAllowed(session?.deskOrigin) ? session.deskOrigin : defaultOrigin;
    let response;
    try {
      response = await fetch(base + '/api/extension/' + method, {
        method: 'POST', redirect: 'error', credentials: 'omit', cache: 'no-store',
        headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + session.launchToken },
        body: JSON.stringify({ ...data, shopId: session.shopId })
      });
    } catch {
      throw new BatchPause('无法连接工作台服务器，请核对该店上架记录。', false, method === 'publish');
    }
    if (!response.ok) {
      const problem = await response.json().catch(() => ({}));
      const reopen = response.status === 401 || response.status === 403;
      const fallback = reopen ? '工作台上架授权已失效，请从该店重新打开。' : '工作台返回 HTTP ' + response.status;
      const message = typeof problem?.error === 'string' && problem.error ? problem.error : fallback;
      if (method === 'publish' && [400, 422].includes(response.status)) throw new Error(message);
      throw new BatchPause(message, reopen, method === 'publish' && response.status >= 500);
    }
    try {
      return await response.json();
    } catch {
      throw new BatchPause('工作台返回的结果无法读取，请核对该店上架记录。', false, method === 'publish');
    }
  }

  const keyForTab = tabId => 'desk-session-' + tabId;
  async function sessionFor(sender) {
    if (!Number.isInteger(sender.tab?.id) || sender.url !== pageURL) return null;
    const key = keyForTab(sender.tab.id);
    return (await storage.get(key))[key] || null;
  }

  async function open(msg, sender) {
    const deskOrigin = WBDeskOrigins.normalize(sender.url);
    if (sender.frameId !== 0 || !sender.tab || !WBDeskOrigins.isAllowed(deskOrigin) ||
        typeof msg.launchToken !== 'string' || !msg.launchToken || msg.launchToken.length > 512 ||
        !['string', 'number'].includes(typeof msg.shopId)) throw new Error('无效的工作台启动请求。');
    const source = msg.source === 'wb' ? 'wb' : 'ozon';
    const session = { shopId: String(msg.shopId), launchToken: msg.launchToken, deskOrigin, source };
    const target = await request(session, 'session');
    if (String(target.shopId) !== session.shopId) throw new Error('工作台店铺与本次授权不一致。');
    if (target.route !== 'wb-direct') throw new Error('请更新工作台后重新打开 WB 直连上架。');
    // Navigate only after the session is attached. No credential in URLs, web storage or logs.
    const tab = await chrome.tabs.create({ url: 'about:blank' });
    const key = keyForTab(tab.id);
    try {
      await storage.set({ [key]: session });
      await chrome.tabs.update(tab.id, { url: pageURL });
    } catch (error) {
      await storage.remove(key);
      throw error;
    }
    return { ok: true };
  }

  // Older plugin versions saved completed receipts without a server origin. Only
  // deliver one after this server identifies its original store, SKU and random attempt.
  async function syncLegacyReceipts(session) {
    const storage = chrome.storage.local;
    const records = await storage.get(null);
    const prefix = 'desk-result:' + encodeURIComponent(session.shopId) + ':';
    let pending = 0;
    for (const [key, record] of Object.entries(records)) {
      if (!key.startsWith(prefix)) continue;
      if (!record?.vendorCode || !record.attemptId) { pending++; continue; }
      if (key !== prefix + encodeURIComponent(record.vendorCode) + ':' + encodeURIComponent(record.attemptId)) {
        pending++; continue;
      }
      try {
        const identity = {vendorCode:record.vendorCode, attemptId:record.attemptId};
        const match = await request(session, 'legacyReceipt', identity);
        if (!match.matched) { pending++; continue; }
        const result = await request(session, 'result', {...identity, clientId:record.clientId,
          status:record.status, detail:record.detail});
        if (result.ok) await storage.remove(key);
        else pending++;
      } catch { pending++; }
    }
    return pending;
  }

  async function fromPopup(msg, sender) {
    const session = await sessionFor(sender);
    if (!session) throw new BatchPause('请在工作台选择店铺后点击表格上架。', true);
    if (msg.method === 'session') {
      const target = await request(session, 'session');
      if (target.route !== 'wb-direct' || String(target.shopId) !== session.shopId)
        throw new BatchPause('工作台上架授权已变更，请从该店重新打开。', true);
      const pendingReceipts = await syncLegacyReceipts(session);
      return {...target, source:session.source, deskOrigin:session.deskOrigin, pendingReceipts};
    }
    if (msg.method === 'warehouses') return request(session, 'warehouses');
    if (msg.method === 'exchange-rate') return request(session, 'exchange-rate');
    if (msg.method === 'publish') {
      if (String(msg.shopId) !== session.shopId) throw new BatchPause('店铺与本次授权不一致。', true);
      return request(session, 'publish', {goods:msg.goods, warehouseId:msg.warehouseId, stock:msg.stock});
    }
    throw new Error('未知工作台接口。');
  }

  chrome.tabs.onRemoved.addListener(tabId => { storage.remove(keyForTab(tabId)).catch(() => {}); });
  return { open, fromPopup, sessionFor, pageURL, BatchPause };
})();
