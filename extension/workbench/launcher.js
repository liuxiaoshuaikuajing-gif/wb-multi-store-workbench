// Chrome match patterns cannot restrict a port. Both ends check the complete origin.
(() => {
  const origin = WBDeskOrigins.normalize(location.href);
  if (!WBDeskOrigins.isAllowed(origin) || window !== window.top) return;
  window.addEventListener('message', async event => {
    if (event.source !== window || event.origin !== origin || !event.data) return;
    if (event.data.type === 'WB_DESK_PING') {
      window.postMessage({ type: 'WB_DESK_READY', version: chrome.runtime.getManifest().version }, origin);
      return;
    }
    if (event.data.type !== 'WB_DESK_OPEN_LISTER') return;
    const { launchToken, shopId, source } = event.data;
    try {
      const result = await chrome.runtime.sendMessage({ type: 'deskOpen', launchToken, shopId, source });
      window.postMessage({ type: 'WB_DESK_LISTER_OPENED', ok: !!result?.ok, error: result?.error }, origin);
    } catch {
      window.postMessage({ type: 'WB_DESK_LISTER_OPENED', ok: false, error: '插件连接已断开，请刷新工作台页面。' }, origin);
    }
  });
})();
