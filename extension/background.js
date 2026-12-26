importScripts('workbench/origins.js', 'workbench/background.js', 'workbench/submit.js');

/** WB 类目树（前台公开接口，浏览器环境可用） */
async function getWbCategoryTree() {
  const urls = [
    'https://www.wildberries.ru/getcategorytree?locale=ru',
    'https://www.wildberries.ru/api/v1/getcategorytree?locale=ru',
    'https://www.wildberries.ru/getcategorytree'
  ];
  for (const url of urls) {
    for (let attempt = 0; attempt < 2; attempt++) {
      try {
        const resp = await fetch(url, {
          headers: { 'Accept': 'application/json', 'Accept-Language': 'ru-RU,ru;q=0.9' }
        });
        if (resp.ok) {
          const data = await resp.json();
          if (Array.isArray(data) && data.length) return { ok: true, data };
        }
      } catch (e) { /* 重试下一个 */ }
    }
  }
  return { ok: false, message: 'WB类目树获取失败（网络或地区限制），将改用WB搜索同款匹配类目' };
}

/** WB 搜索同款（按标题关键词），返回候选商品 */
async function searchWbGoods(query, limit = 5) {
  const url = 'https://search.wb.ru/exactmatch/ru/common/v4/search?query=' +
    encodeURIComponent(query) + '&resultset=catalog&limit=' + limit +
    '&dest=-1257786&curr=rub';
  try {
    const resp = await fetch(url, {
      headers: {
        'Accept': 'application/json',
        'Accept-Language': 'ru-RU,ru;q=0.9',
        'Referer': 'https://www.wildberries.ru/',
        'Origin': 'https://www.wildberries.ru'
      }
    });
    if (!resp.ok) return { ok: false, message: 'HTTP ' + resp.status };
    const data = await resp.json();
    const products = data?.data?.products || data?.products || [];
    return {
      ok: true,
      products: products.map(p => ({
        nm_id: p.id,
        name: p.name,
        subject_id: p.subject_id || p.subjectId,
        brand: p.brand,
        price: p.priceU ? Math.round(p.priceU / 100) : (p.salePriceU ? Math.round(p.salePriceU / 100) : null),
        rating: p.rating,
        feedbacks: p.feedbacks
      }))
    };
  } catch (e) {
    return { ok: false, message: e.message };
  }
}

/** WB 商品详情 card.json（与上品帮插件同源）；输入可以是 nmID 或完整商品链接 */
async function getWbCard(input) {
  // 从链接提取 nmID：https://www.wildberries.ru/catalog/12345678/detail.html?...
  let nmId = String(input).trim();
  const urlMatch = nmId.match(/wildberries\.[a-z.]+\/catalog\/(\d+)/i) || nmId.match(/\/catalog\/(\d+)/);
  if (urlMatch) nmId = urlMatch[1];
  if (!/^\d+$/.test(nmId)) return { ok: false, message: '无法识别 WB 商品ID（nmID），请粘贴 wildberries.ru 商品链接或纯数字 nmID' };
  const url = 'https://card.wb.ru/card/v2/detail?appType=1&curr=rub&dest=-1257786&nm=' + nmId;
  try {
    const resp = await fetch(url, {
      headers: {
        'Accept': 'application/json',
        'Accept-Language': 'ru-RU,ru;q=0.9',
        'Referer': 'https://www.wildberries.ru/'
      }
    });
    if (!resp.ok) return { ok: false, message: 'HTTP ' + resp.status + '（card.wb.ru 不可达，你的网络可能限制 WB 接口）' };
    const data = await resp.json();
    const p = (data?.data?.products || data?.products || [])[0];
    if (!p) return { ok: false, message: 'WB 商品不存在: nmID=' + nmId };
    return {
      ok: true,
      card: {
        nm_id: p.id,
        name: p.name,
        subject_id: p.subject_id || p.subjectId,
        subject_root_id: p.subject_root_id || p.subjectParentId,
        subj_name: p.subj_name || ''
      }
    };
  } catch (e) {
    return { ok: false, message: e.message };
  }
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (sender.id !== chrome.runtime.id) return false;
  if (msg?.type === 'deskOpen') {
    WBDesk.open(msg, sender).then(sendResponse, error => sendResponse({ok:false, error:error.message}));
    return true;
  }
  if (sender.url !== WBDesk.pageURL) return false;
  (async () => {
    switch (msg.type) {
      case 'deskSession': return {ok:true, data:await WBDesk.fromPopup({method:'session'}, sender)};
      case 'deskWarehouses': return {ok:true, data:await WBDesk.fromPopup({method:'warehouses'}, sender)};
      case 'deskExchangeRate': return {ok:true, data:await WBDesk.fromPopup({method:'exchange-rate'}, sender)};
      case 'upGoodsWB': return wbSubmit(msg, sender);
      case 'getCategoryTree': return getWbCategoryTree();
      case 'searchWB': return searchWbGoods(msg.query, msg.limit || 5);
      case 'getWbCard': return getWbCard(msg.input || msg.nmId || '');
      default: throw new Error('未知插件操作。');
    }
  })().then(sendResponse, error => sendResponse(error instanceof WBDesk.BatchPause
    ? {ok:false, kind:'paused', stop:true, reopen:error.reopen, uncertain:error.uncertain, message:error.message}
    : {ok:false, kind:'failed', message:error.message}));
  return true;
});
