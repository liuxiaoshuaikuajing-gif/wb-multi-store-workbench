/**
 * WB智能上架助手 - popup 主逻辑
 * 流程：导入表格 → 退货取消率过滤（阈值可调）→ 标题60字符优化 → 类目匹配 → WB 店铺直连上架
 */

(function () {
  'use strict';

  // ============ 状态 ============
  const state = {
    products: [],        // 原始商品
    filterResults: [],   // 过滤结果 [{product, passed, reasons}]
    prepared: [],        // 上架准备 [{product, title, cat, passed}]（与 filterResults 对齐）
    configList: [],      // 当前本机店铺配置
    desk: null,
    uploading: false,
    stopped: false
  };

  // ============ DOM ============
  const $ = id => document.getElementById(id);
  const dom = {
    deskStatus: $('deskStatus'), deskShopName: $('deskShopName'),
    loginStatus: $('loginStatus'), fileInput: $('fileInput'), btnImport: $('btnImport'),
    fileInfo: $('fileInfo'), filterSec: $('filterSec'),
    slider: $('returnRateSlider'), sliderVal: $('returnRateVal'),
    chkDeal: $('chkDealRate'), dealVal: $('dealRateVal'),
    chkRating: $('chkRating'), ratingVal: $('ratingVal'),
    chkSales: $('chkSales'), salesVal: $('salesVal'),
    filterStat: $('filterStat'),
    previewSec: $('previewSec'), previewBody: $('previewBody'), chkAll: $('chkAll'),
    chkAiFallback: $('chkAiFallback'), btnAiFix: $('btnAiFix'), chkSkipDup: $('chkSkipDup'),
    configSec: $('configSec'), shopSelect: $('shopSelect'), configSelect: $('configSelect'),
    warehouseId: $('warehouseId'), stockInput: $('stockInput'),
    priceMode: $('priceMode'), priceValue: $('priceValue'), pricePreview: $('pricePreview'),
    exchangeRate: $('exchangeRate'),
    defaultLength: $('defaultLength'), defaultWidth: $('defaultWidth'), defaultHeight: $('defaultHeight'),
    referencePercent: $('referencePercent'),
    allWbSkus: $('allWbSkus'),
    offerPrefix: $('offerPrefix'),
    btnUp: $('btnUp'), btnExport: $('btnExport'), btnReset: $('btnReset'),
    logSec: $('logSec'), logArea: $('logArea'),
    progressWrap: $('progressWrap'), progressBar: $('progressBar')
  };

  // ============ 日志 ============
  function log(msg, cls) {
    const line = document.createElement('div');
    if (cls) line.className = cls;
    const t = new Date().toTimeString().slice(0, 8);
    line.textContent = `[${t}] ${msg}`;
    dom.logArea.appendChild(line);
    dom.logArea.scrollTop = dom.logArea.scrollHeight;
  }
  function showLog() { dom.logSec.hidden = false; }

  // ============ 消息发送 ============
  function sendMsg(msg) {
    return chrome.runtime.sendMessage(msg).then(reply => {
      if (!reply) throw new Error('插件后台未返回结果。');
      return reply;
    });
  }

  function option(value, label) {
    const element = document.createElement('option');
    element.value = String(value);
    element.textContent = label;
    return element;
  }

  const presetFields = ['warehouseId', 'stockInput', 'priceMode', 'priceValue', 'exchangeRate', 'offerPrefix',
    'defaultLength', 'defaultWidth', 'defaultHeight', 'referencePercent'];
  const presetKey = () => 'wb-direct-presets:' + state.desk.deskOrigin + ':' + state.desk.shopId;
  let rateRevision = 0;
  async function loadExchangeRate() {
    const revision = ++rateRevision;
    const hint = $('exchangeRateHint');
    const button = $('refreshRate');
    button.hidden = false;
    button.disabled = true;
    hint.textContent = '正在读取人民币兑卢布汇率…';
    try {
      const response = await sendMsg({type:'deskExchangeRate'});
      const quote = response.data;
      if (!response.ok) throw new Error(response.message || '汇率服务暂不可用。');
      if (!Number.isFinite(quote?.rate) || quote.rate <= 0 || !/^\d{4}-\d{2}-\d{2}$/.test(quote.date) || !quote.source)
        throw new Error('工作台未返回有效汇率及日期。');
      if (revision !== rateRevision) return;
      dom.exchangeRate.value = String(quote.rate);
      hint.textContent = quote.source + ' · ' + quote.date + ' · 1 CNY = ' + quote.rate + ' RUB。' + (quote.note || '');
      updatePricePreview();
    } catch (error) {
      if (revision !== rateRevision) return;
      hint.textContent = error.message + (dom.exchangeRate.value ? ' 已保留当前汇率，可重新获取。' : ' 请选择本店配置、手动填写汇率或使用固定人民币售价。');
    } finally {
      button.disabled = false;
    }
  }
  $('refreshRate').onclick = loadExchangeRate;
  function renderPresets() {
    dom.configSelect.replaceChildren(option('', '手动设置'), ...state.configList.map(c => option(c.name, c.name)));
  }
  dom.configSelect.onchange = () => applyConfig(dom.configSelect.value);
  $('savePreset').onclick = async () => {
    if (!state.desk) return;
    const name = $('presetName').value.trim();
    if (!name) { $('presetName').focus(); return; }
    const values = Object.fromEntries(presetFields.map(key => [key, dom[key].value]));
    const key = presetKey();
    try {
      const stored = (await chrome.storage.local.get(key))[key] || [];
      const list = stored.filter(c => c.name !== name).concat({name, values});
      await chrome.storage.local.set({[key]: list});
      state.configList = list;
      renderPresets();
      dom.configSelect.value = name;
      log('已保存本机店铺配置「' + name + '」。', 'l-ok');
    } catch (error) { log('配置保存失败：' + error.message, 'l-err'); }
  };

  async function init() {
    dom.btnUp.disabled = true;
    dom.shopSelect.disabled = true;
    const version = document.querySelector?.('.hd-title .ver');
    if (version) version.textContent = 'v' + chrome.runtime.getManifest().version;
    try {
      const response = await sendMsg({type:'deskSession'});
      if (!response.ok) throw new Error(response.message);
      state.desk = response.data;
      void loadExchangeRate();
      const shopId = String(state.desk.shopId);
      const name = state.desk.shopName || shopId;
      dom.shopSelect.replaceChildren(option(shopId, name));
      dom.deskShopName.textContent = '目标店铺 · ' + name;
      dom.loginStatus.textContent = 'WB 店铺直连';
      dom.loginStatus.className = 'login-status ok';
      $('sourceHint').textContent = state.desk.source === 'wb'
        ? '选择含 formData 的 WB 采集表。默认导入每行的代表商品，可在预览中展开同款 SKU。'
        : '选择 Ozon / MPSTATS 选品表，保留原有筛选与定价规则。';
      const result = await sendMsg({type:'deskWarehouses'});
      if (!result.ok) throw new Error(result.message || '读取 WB 仓库失败。');
      const warehouses = (result.data.warehouses || []).filter(w => Number.isSafeInteger(Number(w.id)) && Number(w.id) > 0)
        .map(w => ({id:String(w.id), name:w.name || String(w.id)}));
      state.shopWarehouses = {[shopId]: warehouses};
      dom.warehouseId.replaceChildren(...(warehouses.length ? warehouses.map(w => option(w.id, w.name)) : [option('', '没有可用仓库')]));
      dom.btnUp.disabled = !warehouses.length;
      dom.deskStatus.textContent = warehouses.length ? '使用此店铺的 WB 授权提交。进度可在工作台的「插件上架记录」查看。' : '当前店铺没有可用的 FBS 仓库。';
      if (state.desk.pendingReceipts) dom.deskStatus.textContent += ' 本机还有旧版回执待核对，请在原工作台查看相应店铺的历史上架记录。';
      const key = presetKey();
      state.configList = (await chrome.storage.local.get(key))[key] || [];
    } catch (error) {
      dom.deskStatus.textContent = error.message;
      dom.loginStatus.textContent = state.desk ? '请检查店铺连接' : '本机预览';
    } finally {
      renderPresets();
      dom.btnImport.disabled = false;
    }
  }

  // ============ ① 导入表格 ============
  dom.btnImport.onclick = () => dom.fileInput.click();
  dom.fileInput.onchange = async e => {
    const file = e.target.files[0];
    if (!file || state.uploading) return;
    dom.btnReset.onclick();
    dom.btnImport.disabled = true;
    dom.fileInfo.textContent = file.name + ' 解析中…';
    try {
      const result = await TableParser.parseFile(file, state.desk?.source);
      state.products = result.products;
      const wb = result.source === 'wb';
      state.wb = wb;
      $('wbScope').hidden = !wb;
      dom.allWbSkus.checked = false;
      $('returnFilter').hidden = wb && result.colMap.returnRate === undefined;
      $('dealFilter').hidden = wb && result.colMap.dealRate === undefined;
      dom.fileInfo.textContent = wb
        ? `${file.name} · ${result.totalRows} 个代表商品 · 含同款共 ${result.products.length} 个 SKU`
        : `${file.name} · ${result.products.length} 个商品`;
      dom.filterSec.hidden = false;
      dom.previewSec.hidden = false;
      dom.configSec.hidden = false;
      showLog();
      log(`表格解析成功：${result.products.length} 个商品，识别 ${Object.keys(result.colMap).length} 个字段`, 'l-ok');
      if (wb) {
        if (result.missingSkus) log(`原表另有 ${result.missingSkus} 个 SKU 缺少采集明细，已排除。`, 'l-warn');
        await refreshAll();
        return;
      }
      const miss = [];
      if (result.colMap.returnRate === undefined) miss.push('退货取消率');
      if (result.colMap.categoryCn === undefined) miss.push('商品类目');
      if (miss.length) log('警告：未识别到列：' + miss.join('、') + '（请检查表头格式）', 'l-warn');
      // v1.3.0：提示简介/多图/视频等扩展列命中情况（决定描述与图片是否完整）
      const es = result.extraStat || {};
      log(`扩展列命中：简介 ${es.desc || 0} 条 · 多图 ${es.multiImg || 0} 条 · 视频 ${es.video || 0} 条 · 富文本 ${es.rich || 0} 条`, (es.desc || es.multiImg) ? 'l-ok' : 'l-warn');
      if (!es.desc) log('提示：未识别到「简介/d1」列，商品描述将留空（不会再拿标题当描述）', 'l-warn');
      if (!es.multiImg) log('提示：未识别到「i1 全部图片」列，将只用「商品图片」单张主图上传（可能出现图片缺失）', 'l-warn');
      // v1.4.6：图片数量体检（"只上了一个主图"的根因就是表里没有 i1，必须提前讲清楚）
      imgHealthLog(result.products);
      await refreshAll();
    } catch (err) {
      dom.btnReset.onclick();
      dom.fileInfo.textContent = '解析失败：' + err.message;
      showLog();
      log('表格解析失败：' + err.message, 'l-err');
    } finally {
      dom.btnImport.disabled = false;
    }
  };

  // ============ ② 过滤 ============
  function getFilterSettings() {
    return {
      returnRate: parseFloat(dom.slider.value),
      dealRate: !$('dealFilter').hidden && dom.chkDeal.checked ? parseFloat(dom.dealVal.value) : 0,
      rating: dom.chkRating.checked ? parseFloat(dom.ratingVal.value) : 0,
      minSales: dom.chkSales.checked ? parseInt(dom.salesVal.value) : 0
    };
  }

  dom.slider.oninput = () => { dom.sliderVal.textContent = dom.slider.value + '%'; refreshAll(); };
  dom.allWbSkus.onchange = refreshAll;
  [dom.chkDeal, dom.chkRating, dom.chkSales].forEach(c => c.onchange = refreshAll);
  [dom.dealVal, dom.ratingVal, dom.salesVal].forEach(c => c.onchange = refreshAll);
  // 价格调整：变更即时刷新预览
  dom.priceMode.onchange = updatePricePreview;
  dom.priceValue.oninput = updatePricePreview;
  dom.referencePercent.oninput = updatePricePreview;
  dom.exchangeRate.oninput = () => {
    rateRevision++;
    $('exchangeRateHint').textContent = dom.exchangeRate.value ? '使用手动填写的汇率。' : '请输入汇率或点击「使用最新汇率」。';
    updatePricePreview();
  };

  // v1.4.0：类目自动匹配辅助控件
  // - 勾选「低置信用 同类商品重匹配」后，每次刷新自动修复；这里即时触发一次
  if (dom.chkAiFallback) {
    dom.chkAiFallback.onchange = () => {
      if (dom.chkAiFallback.checked && state.prepared.length) {
        log('已开启「低置信类目用 WB 同类商品重匹配」，后续刷新会自动处理', 'l-info');
        aiFixLowConfidence();
      }
    };
  }
  // - 「立即同类商品重匹配」按钮：不管开关，手动跑一次（只对低置信/未匹配的生效）
  if (dom.btnAiFix) {
    dom.btnAiFix.onclick = async () => {
      if (!state.prepared.length) { log('请先导入表格', 'l-warn'); return; }
      const targets = state.prepared.filter(i => i.passed && (!i.cat.subjectId || i.cat.confidence === 'low'));
      if (!targets.length) { log('没有低置信/未匹配的类目，无需重新匹配', 'l-ok'); return; }
      dom.btnAiFix.disabled = true;
      dom.btnAiFix.textContent = '匹配中…';
      try {
        await aiFixLowConfidence();
      } finally {
        dom.btnAiFix.disabled = false;
        dom.btnAiFix.textContent = '立即同类商品重匹配';
      }
    };
  }

  // ============ 价格设置预览 ============
  function updatePricePreview() {
    if (!dom.pricePreview) return;
    for (const cell of dom.previewBody.querySelectorAll?.('[data-price-row]') || []) {
      const item = state.prepared[Number(cell.dataset.priceRow)];
      if (item) showRowPrice(cell, item.product);
    }
    const passed = state.prepared.filter(i => i.passed);
    if (!passed.length) { dom.pricePreview.textContent = ''; return; }
    const mode = dom.priceMode.value;
    const val = dom.priceValue.value;
    const rate = dom.exchangeRate.value || '—';
    // 表格是卢布，WB上架是人民币：非 fixed 模式都要 ÷汇率 换算
    const rateTxt = mode === 'fixed' ? '' : ` · 汇率1¥=${rate}₽`;
    const modeTxt = mode === 'rate' ? `倍率 ${val || 100}%` : mode === 'add' ? `加价 ${val || 0}₽` : `统一售价 ${val || 0}¥`;
    const parts = passed.slice(0, 3).map(i => {
      const { price, oldPrice } = calcPrice(i.product);
      return `${i.product.price != null ? i.product.price : '?'}₽→${price ? price + '¥' : '无效'}${oldPrice ? '(参考价' + oldPrice + '¥)' : ''}`;
    });
    dom.pricePreview.textContent = `当前：${modeTxt}${rateTxt}（WB 基础售价，人民币）· ${parts.join('  ')}${passed.length > 3 ? '  …' : ''}`;
  }

  function applyConfig(name) {
    const config = state.configList.find(c => c.name === name);
    if (!config) return;
    for (const key of presetFields) {
      if (key === 'exchangeRate' && !config.values.exchangeRate) continue;
      if (key in config.values) dom[key].value = config.values[key];
    }
    if (config.values.exchangeRate) {
      rateRevision++;
      $('exchangeRateHint').textContent = '使用本店配置「' + name + '」保存的汇率。';
    }
    const warehouses = state.shopWarehouses?.[state.desk.shopId] || [];
    if (!warehouses.some(w => w.id === dom.warehouseId.value)) {
      dom.warehouseId.value = '';
      log('保存的仓库已不可用，请从当前店铺重新选择。', 'l-warn');
    }
    $('presetName').value = name;
    updatePricePreview();
  }

  const mappingKey = p => p.source === 'wb' ? 'WB:' + (p.subjectId || p.categoryCn) : CategoryMapper.normalizeCn(p.categoryCn);
  async function autoMatchCategory(product, wbMappings) {
    if (product.source === 'wb') {
      const custom = wbMappings?.[mappingKey(product)];
      if (custom?.subjectId && custom.subjectId !== custom.subjectRootId) return { ...custom, status: 'custom', confidence: 'high' };
      const { subjectId, subjectRootId } = product;
      if (Number.isSafeInteger(subjectId) && Number.isSafeInteger(subjectRootId) &&
          subjectId > 0 && subjectRootId > 0 && subjectId !== subjectRootId) {
        return { status: 'wb', subjectId, subjectRootId, path: product.categoryCn, confidence: 'high', source: 'WB 源商品卡' };
      }
      return { status: 'manual', message: '源商品缺少有效 WB 类目，请选择二级类目。' };
    }
    // 1. 用户已确认过的映射最优先（key 用 Ozon 中文类目，保证同类目商品沿用）
    try {
      const c = await CategoryMapper.match(product.categoryCn);
      if (c && c.status === 'custom' && c.subjectId) {
        // v1.4.4：subject_id = 一级类目 id 时 WB 必拒（bad request，2026-10-21 上品帮官方通道实测
        // 一批 subject_id=[7,7]（玩具=一级）全部「请求为未成功bad request」）。这里直接弃用坏映射，
        // 落回自动匹配引擎，避免同类目商品被一条坏记忆全部带沟里。
        if (c.subjectRootId && String(c.subjectId) === String(c.subjectRootId)) {
          log(`⚠ 已记住的类目「${product.categoryCn}」是一级类目（subject_id=${c.subjectId}=root），WB 会拒收，已忽略并重新匹配`, 'l-warn');
        } else {
          return Object.assign({}, c, { confidence: 'high', score: 100, source: '已记住的映射' });
        }
      }
    } catch (e) { /* 忽略，走自动匹配 */ }

    // 2. 自动匹配引擎（Ozon类目 + 中文名 + 俄文词典）
    const r = AutoCategory.match({
      categoryCn: product.categoryCn,
      nameCn: product.nameCn,
      nameRu: product.nameRu
    });
    if (r && r.subjectId) return r;

    // 3. 兜底：旧匹配器（精确命中）
    try {
      const c2 = await CategoryMapper.match(product.categoryCn);
      if (c2 && c2.subjectId) return Object.assign({}, c2, { confidence: 'high', score: 100 });
    } catch (e) { /* ignore */ }
    return { status: 'manual', confidence: 'low', score: 0, message: '无可用类目信息', candidates: [] };
  }

  async function similarCategories(query) {
    const result = await sendMsg({type:'searchWB', query, limit:10});
    if (!result.ok) throw new Error(result.message || '无法读取 WB 同类商品。');
    CategoryMapper.buildIndex();
    const counts = new Map();
    for (const product of result.products) {
      const id = Number(product.subject_id);
      if (id > 0) counts.set(id, (counts.get(id) || 0) + 1);
    }
    return Array.from(counts).sort((a,b) => b[1] - a[1]).map(([id]) => CategoryMapper._flat.find(c => c.subjectID === id))
      .filter(c => c && c.rootId !== c.subjectID)
      .map(c => ({subjectId:c.subjectID, subjectRootId:c.rootId, path:c.rootName + ' / ' + c.name}));
  }
  async function aiFixLowConfidence() {
    const targets = state.prepared.filter(i => i.passed && (!i.cat.subjectId || i.cat.confidence === 'low'));
    if (!targets.length) return;
    let fixed = 0;
    for (const item of targets.slice(0, 50)) {   // 限制 50 条，避免积分/时间失控
      try {
        const list = await similarCategories(item.product.nameRu);
        if (list && list.length) {
          item.cat = {
            status: 'ai', subjectId: list[0].subjectId, subjectRootId: list[0].subjectRootId,
            path: list[0].path, confidence: 'mid', score: 60,
            source: 'WB 同类商品', candidates: list
          };
          // 记住映射，同类目商品后续直接沿用
          await CategoryMapper.setCustom(mappingKey(item.product), {
            subjectId: list[0].subjectId, subjectRootId: list[0].subjectRootId, path: list[0].path
          });
          fixed++;
        }
      } catch (e) { /* 单条失败不影响整体 */ }
    }
    if (fixed) {
      log(`同类商品匹配修正 ${fixed} 个低置信类目`, 'l-ok');
      renderTable();
    }
  }

  // ============ 主刷新：过滤 + 标题优化 + 类目匹配 + 渲染 ============
  let refreshVersion = 0;
  async function refreshAll() {
    if (!state.products.length) return;
    const version = ++refreshVersion;
    // 1. 过滤
    const products = state.wb && !dom.allWbSkus.checked ? state.products.filter(p => p.representative) : state.products;
    state.filterResults = FilterEngine.apply(products, getFilterSettings());
    const stat = FilterEngine.summarize(state.filterResults);
    dom.filterStat.innerHTML = `共 <b>${stat.total}</b> 个商品 · 通过 <b>${stat.passed}</b> · 已屏蔽 <span class="blocked"><b>${stat.blocked}</b></span>` +
      (state.wb ? '（评分、月销量取自表格所在行）' : `（阈值：退货取消率 > ${dom.slider.value}% 自动屏蔽）`);

    // 2. 标题优化 + 类目自动匹配（仅对通过的商品）
    // v1.4.0：不再逐个手动点类目。用 Ozon中文类目 + 中文名 + 俄文标题词典 三路信号
    // 在 WB 全量类目库（6924）里自动打分选出 subject，全部商品都带出类目，可直接上架。
    const filtered = state.filterResults;
    state.prepared = [];
    const prepared = [];
    const wbMappings = state.wb ? await CategoryMapper.getCustomMap() : null;
    for (const r of filtered) {
      if (version !== refreshVersion) return;
      const t = TitleOptimizer.optimize(r.product.nameRu);
      let cat = { status: 'blocked', message: '已屏蔽' };
      if (r.passed) cat = await autoMatchCategory(r.product, wbMappings);
      prepared.push({ ...r, title: t, cat, selected: r.passed });
    }
    if (version !== refreshVersion) return;
    state.prepared = prepared;
    dom.chkAll.checked = stat.passed > 0;
    dom.chkAll.indeterminate = false;
    renderTable();

    // 自动匹配结果统计
    const passed = state.prepared.filter(i => i.passed);
    const nHigh = passed.filter(i => i.cat.confidence === 'high').length;
    const nMid = passed.filter(i => i.cat.confidence === 'mid').length;
    const nLow = passed.filter(i => i.cat.confidence === 'low').length;
    const nManual = passed.filter(i => !i.cat.subjectId).length;
    if (passed.length) {
      log(`类目自动匹配完成：高置信 ${nHigh} · 中 ${nMid} · 低 ${nLow}${nManual ? ' · 未匹配 ' + nManual : ''}（全部已自动带出类目，点徽章可人工修改）`, nLow || nManual ? 'l-warn' : 'l-ok');
    }
    // 低置信可选 同类商品匹配（默认关闭，避免消耗 AI 积分）
    if ((nLow || nManual) && dom.chkAiFallback && dom.chkAiFallback.checked) {
      log('已开启「低置信类目用 WB 同类商品重匹配」，正在处理…', 'l-info');
      await aiFixLowConfidence();
    }
    updatePricePreview();
  }

  // ============ ③ 渲染商品表格 ============
  function showRowPrice(cell, product) {
    const yuan = amount => amount > 0 ? '¥' + amount : '无效';
    if (product.source !== 'wb' || product.sizes.length < 2) {
      cell.textContent = yuan(calcPrice(product).price);
      return;
    }
    const prices = product.sizes.map(size => calcPrice(product, size.price).price);
    const details = document.createElement('details');
    const summary = document.createElement('summary');
    summary.textContent = prices.every(Boolean) ? yuan(Math.min(...prices)) + ' – ' + yuan(Math.max(...prices)) : '规格售价无效';
    details.appendChild(summary);
    product.sizes.forEach((size, index) => {
      const line = document.createElement('div');
      line.textContent = [size.techSize, size.wbSize].filter(Boolean).join(' / ') + ' · ' + yuan(prices[index]);
      details.appendChild(line);
    });
    cell.replaceChildren(details);
  }

  function renderTable() {
    dom.previewBody.innerHTML = '';
    state.prepared.forEach((item, idx) => {
      const p = item.product;
      const tr = document.createElement('tr');
      if (!item.passed) tr.className = 'blocked';

      // 复选框
      const tdChk = document.createElement('td');
      const chk = document.createElement('input');
      chk.type = 'checkbox';
      chk.checked = item.selected;
      chk.disabled = !item.passed;
      chk.onchange = () => {
        item.selected = chk.checked;
        const eligible = state.prepared.filter(i => i.passed);
        dom.chkAll.checked = eligible.every(i => i.selected);
        dom.chkAll.indeterminate = !dom.chkAll.checked && eligible.some(i => i.selected);
      };
      tdChk.appendChild(chk);

      // 标题（优化后）
      const tdTitle = document.createElement('td');
      const titleSpan = document.createElement('span');
      titleSpan.className = 't-title';
      titleSpan.textContent = item.title.title || p.nameRu;
      titleSpan.title = `原文(${p.nameRu.length}字符)：${p.nameRu}`;
      tdTitle.appendChild(titleSpan);
      if (p.source === 'wb') {
        const detail = document.createElement('div');
        detail.className = 'hint';
        detail.textContent = `WB ${p.productId} · ${p.price ?? '—'} ₽ · ${p.sizes.length} 个尺码`;
        tdTitle.appendChild(detail);
      }
      if (item.passed) {
        tdTitle.ondblclick = () => {
          const input = document.createElement('input');
          input.className = 't-title-edit';
          input.value = item.title.title;
          tdTitle.replaceChild(input, titleSpan);
          input.focus();
          const save = () => {
            let v = input.value.trim();
            if (v.length > 60) { log(`标题「${v.slice(0, 20)}…」超60字符，已截断`, 'l-warn'); v = v.slice(0, 60); }
            item.title = { title: v, original: p.nameRu, truncated: v !== p.nameRu, strategy: 'manual' };
            renderTable();
          };
          input.onblur = save;
          input.onkeydown = ev => { if (ev.key === 'Enter') input.blur(); };
        };
      }

      // 字符数徽章
      const tdLen = document.createElement('td');
      const len = item.title.title.length;
      const badge = document.createElement('span');
      badge.className = 'badge ' + (len <= 60 ? 'ok' : 'over');
      badge.textContent = len + '';
      tdLen.appendChild(badge);

      // 类目
      const tdCat = document.createElement('td');
      const catBadge = document.createElement('span');
      if (!item.passed) {
        catBadge.className = 'badge';
        catBadge.textContent = '—';
      } else if (item.cat.subjectId) {
        // v1.4.0：按来源+置信度着色 —— 蓝=同类商品 / 绿=高 / 黄=中 / 橙=低（都可点开人工改）
        const conf = item.cat.confidence || 'mid';
        const cls = item.cat.status === 'ai' ? 'cat-ai'
          : (conf === 'high' ? 'cat-ok' : (conf === 'mid' ? 'cat-fuzzy' : 'cat-manual'));
        catBadge.className = 'badge ' + cls;
        const label = item.cat.status === 'custom' ? '已映射' : (item.cat.status === 'ai' ? '同类商品' : '自动');
        catBadge.textContent = item.cat.status === 'wb' ? 'WB 原类目' : `${label}(${conf === 'high' ? '高' : conf === 'mid' ? '中' : '低'})`;
        catBadge.title = `WB类目: ${item.cat.path || ''}\nsubject_id=${item.cat.subjectId} · subject_root_id=${item.cat.subjectRootId || item.cat.subjectId}\n匹配分 ${item.cat.score || '-'} · ${item.cat.source || ''}\n候选：${(item.cat.candidates || []).slice(0, 5).map(c => c.path).join(' / ')}\n点击可人工修改`;
        catBadge.onclick = () => editCategory(idx);
      } else {
        catBadge.className = 'badge cat-manual';
        catBadge.textContent = '待匹配';
        catBadge.title = `中文类目：${item.product.categoryCn || '无'}\n${item.cat.message || ''}\n点击：同类商品 / 搜索WB类目库 / 粘贴WB商品链接 / 手填 subject_id`;
        catBadge.onclick = () => editCategory(idx);
      }
      tdCat.appendChild(catBadge);

      // 退货取消率
      const tdRate = document.createElement('td');
      tdRate.textContent = p.returnRate === null ? '-' : p.returnRate + '%';
      tdRate.style.color = !item.passed ? '#b91c1c' : '';

      // 状态
      const tdSt = document.createElement('td');
      tdSt.innerHTML = item.passed
        ? '<span class="st-pass">通过</span>'
        : '<span class="st-block">屏蔽</span>';
      tdSt.title = item.reasons.join('；');

      // v1.4.6：图片张数（一眼看出"是不是只有 1 张主图"）
      const nImg = (Array.isArray(p.imagesAll) && p.imagesAll.length) ? p.imagesAll.length : (p.imageUrl ? 1 : 0);
      const tdImg = document.createElement('td');
      const imgBadge = document.createElement('span');
      imgBadge.className = 'badge ' + (nImg > 1 ? 'ok' : 'cat-manual');
      imgBadge.textContent = nImg + '张';
      imgBadge.title = nImg > 1
        ? `将上传 ${nImg} 张（主图 + ${nImg - 1} 张附加图）\n主图：${p.primaryImage || p.imageUrl || ''}`
        : (p.source === 'wb' ? '源商品明细中的图片数：' + nImg : '只有 1 张主图。请检查采集表的 i1 图片列。');
      tdImg.appendChild(imgBadge);

      const tdPrice = document.createElement('td');
      tdPrice.dataset.priceRow = String(idx);
      showRowPrice(tdPrice, p);
      tr.append(tdChk, tdTitle, tdLen, tdCat, tdRate, tdPrice, tdSt, tdImg);
      dom.previewBody.appendChild(tr);
    });
  }

  dom.chkAll.onchange = () => {
    for (const item of state.prepared) item.selected = item.passed && dom.chkAll.checked;
    dom.chkAll.indeterminate = false;
    renderTable();
  };

  /** 类目匹配面板：同类商品 / 全量类目库搜索 / WB链接获取 / 手动填写 */
  async function editCategory(idx) {
    const item = state.prepared[idx];
    const p = item.product;
    const cnName = p.categoryCn || '';
    const aiName = p.nameRu || p.nameCn || cnName; // 同类商品推荐按商品标题（ERP 同款逻辑用商品名）

    // 移除旧面板
    const old = document.getElementById('catPanel');
    if (old) old.remove();

    const panel = document.createElement('div');
    panel.id = 'catPanel';
    panel.className = 'cat-panel';
    panel.innerHTML = `
      <div class="cat-panel-hd">
        <span>类目匹配</span>
        <button class="cat-close" id="catClose">✕</button>
      </div>
      <div class="cat-panel-body">
        <div class="cat-prod" id="catProduct"></div>
        <div class="cat-prod" id="catSource"></div>

        <div class="cat-sec-title">方式〇：按商品标题查询 WB 同类商品的类目</div>
        <div class="cat-search-row">
          <input type="text" id="catAiInput" placeholder="商品标题（默认取本商品标题）">
          <button class="btn btn-primary" id="catAiBtn">同类商品推荐</button>
        </div>
        <div class="cat-candidates" id="catAiCandidates"></div>

        <div class="cat-sec-title">方式一：输入中文，搜 WB 全量类目库（点选后应用）</div>
        <div class="cat-search-row">
          <input type="text" id="catSearchInput" placeholder="输入中文类目关键词，如：汽车脚垫/面霜/玩具">
        </div>
        <div class="cat-candidates" id="catCandidates"></div>

        <div class="cat-sec-title">方式二：粘贴 WB 同类商品链接，自动获取 subject_id</div>
        <div class="cat-search-row">
          <input type="text" id="catWbUrl" placeholder="https://www.wildberries.ru/catalog/12345678/detail.html">
          <button class="btn btn-primary" id="catFetchBtn">获取</button>
        </div>
        <div class="cat-fetch-result" id="catFetchResult"></div>

        <div class="cat-sec-title">方式三：手动填写</div>
        <div class="cat-search-row">
          <input type="number" id="catManualId" placeholder="WB subject_id（卖家后台可查）" style="flex:1">
          <button class="btn" id="catManualBtn">确定</button>
        </div>
        <div class="cat-hint">选定后会记住此类目映射，表格里同类目商品自动沿用。本地类目库可离线搜索。</div>
      </div>
    `;
    document.body.appendChild(panel);
    $('catProduct').textContent = '商品：' + aiName.slice(0, 40);
    $('catSource').textContent = '表格类目：' + (cnName || '（无）') + (item.cat.path ? ' · 当前：' + item.cat.path : '');
    $('catAiInput').value = aiName.slice(0, 80);
    $('catSearchInput').value = cnName;

    const closePanel = () => panel.remove();
    document.getElementById('catClose').onclick = closePanel;

    /** 应用选中的类目（记住映射 + 刷新） */
    const applyCategory = async (c, sourceLabel) => {
      await CategoryMapper.setCustom(mappingKey(p), {
        subjectId: c.subjectId,
        subjectRootId: c.subjectRootId || null,
        path: c.path || '',
        viaSearch: sourceLabel || 'search'
      });
      log(`类目「${cnName || aiName}」→ ${c.path}（subject_id=${c.subjectId}）已记住`, 'l-ok');
      closePanel();
      for (const row of state.prepared) {
        if (row.passed && mappingKey(row.product) === mappingKey(p)) {
          row.cat = { ...c, status: 'custom', confidence: 'high' };
        }
      }
      renderTable();
    };

    /** 渲染候选列表（点击即应用，自带 subject_id） */
    const renderList = (box, list, sourceLabel) => {
      if (!list.length) {
        box.innerHTML = '<div class="cat-empty">无匹配类目，换个关键词或用其他方式</div>';
        return;
      }
      box.innerHTML = list.map((c, i) =>
        `<div class="cat-cand" data-i="${i}" title="subject_id=${c.subjectId}"><span class="cat-cand-cn">${c.path}</span><span class="cat-cand-ru">${c.score ? '匹配度 ' + c.score : ''}</span></div>`
      ).join('');
      box.querySelectorAll('.cat-cand').forEach(el => {
        el.onclick = async () => {
          box.querySelectorAll('.cat-cand').forEach(x => x.classList.remove('sel'));
          el.classList.add('sel');
          await applyCategory(list[+el.dataset.i], sourceLabel);
        };
      });
    };

    const aiBox = document.getElementById('catAiCandidates');
    document.getElementById('catAiBtn').onclick = async () => {
      const name = document.getElementById('catAiInput').value.trim();
      if (!name) { aiBox.textContent = '请先填写商品标题'; return; }
      aiBox.textContent = '正在查询 WB 同类商品…';
      try {
        const list = await similarCategories(name);
        renderList(aiBox, list, 'similar');
      } catch (error) { aiBox.textContent = '查询失败：' + error.message + '。也可在下方搜索本地类目库。'; }
    };

    // --- 方式一：中文搜索全量类目库 ---
    const searchInput = document.getElementById('catSearchInput');
    const candBox = document.getElementById('catCandidates');
    const renderCandidates = kw => {
      const list = CategoryMapper.search(kw);
      renderList(candBox, list, 'search');
    };
    searchInput.oninput = () => renderCandidates(searchInput.value);
    renderCandidates(searchInput.value);

    // --- 方式二：WB 链接获取 ---
    document.getElementById('catFetchBtn').onclick = async () => {
      const url = document.getElementById('catWbUrl').value.trim();
      const resultBox = document.getElementById('catFetchResult');
      if (!url) { resultBox.textContent = '请先粘贴 WB 商品链接'; return; }
      resultBox.textContent = '正在获取…';
      const r = await sendMsg({ type: 'getWbCard', input: url });
      if (r && r.ok && r.card && r.card.subject_id) {
        const c = r.card;
        CategoryMapper.buildIndex();
        const leaf = CategoryMapper._flat.find(item => item.subjectID === Number(c.subject_id));
        const parent = leaf?.rootId || Number(c.subject_root_id);
        if (!(parent > 0) || parent === Number(c.subject_id)) { resultBox.textContent = '未识别到具体二级类目，请搜索本地类目库。'; return; }
        const path = leaf ? leaf.rootName + ' / ' + leaf.name : c.subj_name || c.name;
        const button = document.createElement('button');
        button.className = 'btn btn-primary';
        button.textContent = '用此类目并记住映射';
        button.onclick = () => applyCategory({subjectId:Number(c.subject_id), subjectRootId:parent, path}, 'wblink');
        resultBox.replaceChildren(document.createTextNode(path + ' · subject_id=' + c.subject_id + ' '), button);
      } else {
        resultBox.textContent = '✗ 获取失败：' + ((r && r.message) || '未知错误') + '。card.wb.ru 不可达时请用方式一搜索或方式三手动填写';
      }
    };

    // --- 方式三：手动填写 ---
    document.getElementById('catManualBtn').onclick = async () => {
      const sid = parseInt(document.getElementById('catManualId').value);
      if (isNaN(sid) || sid <= 0) { log('无效的 subject_id', 'l-err'); return; }
      // v1.4.4：禁止填一级类目 id（WB 必拒 bad request，实测 2026-10-21 上品帮官方通道整批失败）
      const asRoot = (typeof WB_TREE !== 'undefined' ? WB_TREE : []).find(r => r.id === sid);
      const asLeaf = (typeof CategoryMapper !== 'undefined') &&
        CategoryMapper.pathBySubjectId(sid);
      if (asRoot && !asLeaf) {
        log(`✗ subject_id=${sid} 是一级类目「${asRoot.name}」。WB 只接受二级类目，填了会被拒（bad request）。` +
          `请在「${asRoot.name}」下选一个具体类目（如 87=玩具车、123=遥控玩具）`, 'l-err');
        return;
      }
      const leaf = CategoryMapper._flat.find(c => c.subjectID === sid);
      await applyCategory({subjectId:sid, subjectRootId:leaf?.rootId || null,
        path:leaf ? leaf.rootName + ' / ' + leaf.name : 'WB subject_id=' + sid}, 'manual');
    };
  }

  // ============ ④ 上架 ============
  dom.btnUp.onclick = uploadAll;
  dom.btnExport.onclick = exportJson;
  dom.btnReset.onclick = () => {
    ++refreshVersion;
    state.products = []; state.prepared = []; state.filterResults = [];
    dom.fileInput.value = '';
    dom.fileInfo.textContent = '';
    dom.filterSec.hidden = true; dom.previewSec.hidden = true;
    dom.configSec.hidden = true; dom.logSec.hidden = true;
    dom.logArea.innerHTML = '';
  };

  function calcPrice(p, rubPrice = p.price) {
    const mode = dom.priceMode.value;
    const rate = parseFloat(dom.exchangeRate.value);
    const val = parseFloat(dom.priceValue.value);
    if (!(Number.isFinite(rubPrice) && rubPrice > 0 && Number.isFinite(val)) ||
        (mode !== 'fixed' && !(Number.isFinite(rate) && rate > 0))) return {price:0, oldPrice:0, note:'售价或汇率无效'};
    let raw;
    if (mode === 'fixed') raw = val;
    else if (mode === 'rate') raw = rubPrice * val / 100 / rate;
    else raw = (rubPrice + val) / rate;
    const rounded = Math.round(raw);
    if (!Number.isSafeInteger(rounded) || rounded <= 0) return {price:0, oldPrice:0, note:'售价无效'};
    const price = Math.max(4, rounded);
    const original = rate > 0 ? Math.round(rubPrice / rate) : 0;
    const percent = Number(dom.referencePercent.value);
    const reference = percent > 100 ? Math.round(price * Math.min(percent, 250) / 100)
      : original > price ? original : Math.round(price * 1.1);
    return {price, oldPrice:Math.max(price + 1, reference), note:''};
  }

  function vendorCodeFor(product) {
    const prefix = (dom.offerPrefix.value || 'SPB').trim();
    return product.vendorCode || (product.productId ? prefix + '-' + product.productId : '');
  }

  function buildGoods(item) {
    const p = item.product;
    const { price: myPrice, oldPrice } = calcPrice(p);
    // 尺寸：表格 mm → WB cm；官方字段为 formData.length/width/height（厘米）
    const dim = {
      width: p.packWidth ? +(p.packWidth / 10).toFixed(1) : Number(dom.defaultWidth.value || 10),
      height: p.packHeight ? +(p.packHeight / 10).toFixed(1) : Number(dom.defaultHeight.value || 10),
      length: p.packLength ? +(p.packLength / 10).toFixed(1) : Number(dom.defaultLength.value || 10)
    };
    // 重量：表格 g → kg（官方 formData.weightBrutto 为字符串，单位千克）
    const weightKg = p.packWeight ? String(+(p.packWeight / 1000).toFixed(3)) : '0.1';
    // v1.4.3 修复「上架后没有主图 / WB 主图变成原链接第二张图」
    // 根因（2026-10-19 用 Ozon 原链接逐张核对确认）：
    //   采集表「商品图片」列 = 画廊第 1 张（主图），i1 压缩列 = 画廊第 2 张起（**不含主图**）。
    //   例：画廊 = [14522720425(主图), 14522714264, 14522712508 …]
    //       i1   = [14522714264, 14522712508 …]   ← 首张已不是主图
    //   之前拿 i1[0] 当主图 → WB 主图 = 原链接第二张图，真正的主图整张丢失；旧版还把主图
    //   重复塞进 images[0]，于是「前两张完全一致」。
    // 正确做法：主图只取「商品图片」列，i1 全部作为附加图，去重后 [0] 为主图。
    // 同时把 wc500/c600 之类缩略图尺寸段还原成全尺寸（WB 主图要求 ≥700×900）。
    const norm = u => (typeof TableParser !== 'undefined' && TableParser.normalizeImageUrl)
      ? TableParser.normalizeImageUrl(u)
      : String(u == null ? '' : u).trim();
    let gallery = [];
    const addImg = u => {
      const v = norm(u);
      if (/^https?:\/\//i.test(v) && gallery.indexOf(v) === -1) gallery.push(v);
    };
    addImg(p.imageUrl);                                     // 主图列（第 1 优先）
    (Array.isArray(p.imagesAll) ? p.imagesAll : []).forEach(addImg); // i1 附加图
    addImg(p.primaryImage);                                 // 兜底
    // WB 单卡片图片上限 30 张；上品帮自家 ERP 实测一条带 15 张（主图+14 附加），
    // 这里按 30 上限取，尽量不丢源图。
    gallery = gallery.slice(0, 30);
    const primaryImage = gallery[0] || '';
    // V2 契约：images = 附加图（不含主图），服务端渲染 [primary_image, ...images]
    const images = gallery.slice(1);
    // v1.3.0：描述用采集表「简介」列（d1），不再把标题当描述
    const description = (p.description || '').trim();
    // 视频（v1 列），官方 goods.video 为字符串 URL
    const videoUrl = (p.videoUrl || '').trim();
    const offerId = vendorCodeFor(p);
    // subject_id: [一级类目root, 二级类目subject]（官方放 formData 内）
    const sidRoot = item.cat.subjectRootId;
    const sidSub = item.cat.subjectId;

    const g = {
      images,
      primary_image: primaryImage,
      price: myPrice,
      offer_id: offerId,
      goods_id: String(p.productId || ''),
      video: videoUrl,
      old_price: oldPrice,
      rowkey: Date.now(),
      firstProduct: true,
      // 官方结构：sizes_table 元素 = { price(数字), skus: [] }（无 techSize/wbSize）
      sizes_table: [{ price: myPrice || 0, skus: [] }],
      currency_code: 'CNY',
      formData: {
        name: item.title.title,
        description: description,               // 简介（d1），不再用标题
        weightBrutto: weightKg,
        subject_id: sidRoot ? [sidRoot, sidSub] : [sidSub],
        length: dim.length,
        width: dim.width,
        height: dim.height
      }
    };
    if (p.source === 'wb') {
      g.goods_source_url = p.productUrl;
      if (item.cat.subjectId === p.subjectId) g.options = p.options;
      if (p.sizes.length) {
        g.sizes_table = p.sizes.map(s => ({
          techSize: s.techSize, wbSize: s.wbSize, skus: [],
          price: p.sizes.length === 1 ? myPrice : calcPrice(p, s.price).price
        }));
      }
    }
    // 富文本详情（r1）：官方 upProductData 里对应 richContent 字段
    if (p.richContent) g.richContent = p.richContent;
    // 兼容保留：诊断与日志读取 g.name / g.stock 用
    g.name = item.title.title;
    g.stock = Number(dom.stockInput.value);
    return g;
  }

  /**
   * v1.4.6 图片数量体检：上架前把"每个商品到底会传几张图"讲清楚
   * 背景：用户反馈"全部上架成功了但是只上了一个主图" —— 根因是表没有 i1 多图列，
   * 插件只能拿「商品图片」单张。以前只在导入时轻描淡写一句，用户没注意到。
   * @returns {{total, multi, single, avg, max}}
   */
  function imgStat(products) {
    const list = products || [];
    let multi = 0, single = 0, sum = 0, max = 0, cnHost = 0, imgTotal = 0;
    for (const p of list) {
      const n = (Array.isArray(p.imagesAll) && p.imagesAll.length ? p.imagesAll.length : (p.imageUrl ? 1 : 0));
      if (n > 1) multi++; else single++;
      sum += n; if (n > max) max = n;
      // v1.4.7：统计仍带 .cn 高风险域名的链接数（normalizeImageUrl 应该已经改写干净）
      const urls = (Array.isArray(p.imagesAll) && p.imagesAll.length ? p.imagesAll : [p.imageUrl]).filter(Boolean);
      for (const u of urls) { imgTotal++; if (/ozonstatic\.cn\//i.test(String(u))) cnHost++; }
    }
    return { total: list.length, multi, single, avg: list.length ? +(sum / list.length).toFixed(1) : 0, max, cnHost, imgTotal };
  }

  function logImgStat(products, tag) {
    const s = imgStat(products);
    if (!s.total) return s;
    log(`${tag}图片统计：共 ${s.total} 个商品 · 平均 ${s.avg} 张/件 · 最多 ${s.max} 张 · 多图 ${s.multi} 个 · 仅主图 ${s.single} 个`,
      s.single > s.multi ? 'l-warn' : 'l-info');
    if (s.single === s.total || s.max <= 1) {
      log('⚠ 所有商品都只有 1 张主图！上架到 WB 也只会显示 1 张图。' +
        '原因：本表没有「i1 全部图片」列（通常是从选品表/榜单导出的）。' +
        '如需多图，请使用带有 i1 附加图片列的表格重新导入。', 'l-warn');
    }
    return s;
  }

  function imgHealthLog(products) { return logImgStat(products, ''); }

  /** 上架前校验 */
  function validate() {
    const problems = [];
    const selected = state.prepared.filter(i => i.passed && i.selected);
    if (!selected.length) problems.push('没有选中可上架的商品');
    if (!dom.shopSelect.value) problems.push('请先选择 WB 店铺');
    if (!dom.warehouseId.value) problems.push('请选择仓库');
    // v1.3.0：仓库必须属于所选店铺（不匹配时 WB 添加库存失败 → 库存 0）
    const whList = (state.shopWarehouses && state.shopWarehouses[dom.shopSelect.value]) || [];
    if (whList.length && dom.warehouseId.value) {
      const okWh = whList.some(w => w.id === String(dom.warehouseId.value));
      if (!okWh) {
        problems.push(`仓库 ${dom.warehouseId.value} 不属于店铺「${dom.shopSelect.selectedOptions[0].text}」，会导致库存添加失败（库存0）。请在仓库下拉里重选`);
      }
    }
    if (state.desk?.route !== 'wb-direct' || String(state.desk.shopId) !== String(dom.shopSelect.value)) problems.push('请从目标店铺重新打开 WB 直连上架。');
    if (!whList.length) problems.push('尚未取得此店铺的仓库清单。');
    if (!Number.isSafeInteger(Number(dom.stockInput.value)) || Number(dom.stockInput.value) <= 0) problems.push('库存须为正整数。');
    if ([dom.defaultLength, dom.defaultWidth, dom.defaultHeight].some(field => field.value && !(Number(field.value) > 0)))
      problems.push('默认包装尺寸须大于零。');
    if (dom.referencePercent.value && !(Number(dom.referencePercent.value) > 100 && Number(dom.referencePercent.value) <= 250))
      problems.push('参考价倍率应大于 100% 且不超过 250%。');
    const vendorCodes = new Set();
    const sourceIds = new Set();
    for (const item of selected) {
      const p = item.product;
      const code = vendorCodeFor(p);
      if (p.unsafeProductId) problems.push('第 ' + p.rowIndex + ' 行的长数字货号可能被 Excel 舍入，请用文本单元格重新导入。');
      if (!p.productId) problems.push('第 ' + p.rowIndex + ' 行缺少稳定的商品ID或SKU。');
      if (p.productId && sourceIds.has(p.productId)) problems.push('本批重复选择源商品 ID ' + p.productId + '。请保留要上架的一行，或为不同规格填写各自的 SKU。');
      sourceIds.add(p.productId);
      if (!code || code.length > 50 || /[\x00-\x1f\x7f]/.test(code)) problems.push('第 ' + p.rowIndex + ' 行货号无效，请在表格的「WB货号」列填入最多 50 个字符。');
      if (code && vendorCodes.has(code)) problems.push('表格中存在重复的 WB 货号：' + code);
      vendorCodes.add(code);
      if (!item.title.title.trim()) problems.push('第 ' + p.rowIndex + ' 行缺少商品标题。');
      if (item.title.title.length > 60) problems.push(`「${item.title.title.slice(0, 15)}…」标题超60字符`);
      if (!item.cat.subjectId) problems.push(`「${item.product.nameCn || item.product.nameRu.slice(0, 15)}」类目未匹配`);
      // v1.4.4：subject_id = 一级类目 id 时 WB 必拒（bad request → 卡片建不成 → 库存/图片全失败）
      if (item.cat.subjectRootId && String(item.cat.subjectId) === String(item.cat.subjectRootId)) {
        problems.push(`「${item.product.nameCn || item.product.nameRu.slice(0, 15)}」类目是一级类目（subject_id=${item.cat.subjectId}），WB 会拒收。请点类目徽章改成具体二级类目`);
      }
      if (!item.product.imageUrl) problems.push(`「${item.product.nameCn || item.product.nameRu.slice(0, 15)}」无图片`);
      if (!calcPrice(p).price) problems.push(`「${item.product.nameCn || item.product.nameRu.slice(0, 15)}」缺少有效售价或定价设置`);
      if (p.source === 'wb') {
        const validPrice = price => Number.isSafeInteger(price) && price > 0;
        if (!validPrice(calcPrice(p).price) || (p.sizes.length > 1 && p.sizes.some(s => !validPrice(calcPrice(p, s.price).price)))) {
          problems.push('WB ' + p.productId + ' 的商品或尺码售价无效，请核对卢布价格和定价设置。');
        }
      }
    }
    return { problems, selected };
  }

  async function uploadAll() {
    if (state.uploading) return;
    const { problems, selected } = validate();
    if (problems.length) {
      showLog();
      problems.slice(0, 8).forEach(p => log('校验失败：' + p, 'l-err'));
      if (problems.length > 8) log(`…共 ${problems.length} 个问题`, 'l-err');
      return;
    }

    const shopId = dom.shopSelect.value;
    const warehouseId = dom.warehouseId.value;
    // Snapshot the approved rows and settings before the first asynchronous operation.
    const batch = selected.map(buildGoods);
    state.uploading = true;
    state.stopped = false;
    dom.btnUp.textContent = '停止后续提交';
    dom.btnUp.onclick = () => { state.stopped = true; };
    dom.progressWrap.hidden = false;
    dom.progressBar.style.width = '0%';
    showLog();
    let accepted = 0, skipped = 0, failed = 0, review = 0;
    try {
      for (let i = 0; i < batch.length && !state.stopped; i++) {
        const goods = batch[i];
        try {
          const result = await sendMsg({type:'upGoodsWB', goods, shopId, warehouseId:Number(warehouseId), stock:goods.stock});
          if (result.kind === 'paused') {
            if (result.uncertain) review++;
            log('批次已暂停。' + goods.offer_id + ' · ' + result.message, 'l-err');
          } else {
            if (result.kind === 'accepted') accepted++;
            else if (result.kind === 'skip') skipped++;
            else if (result.kind === 'uncertain' || result.kind === 'review') review++;
            else failed++;
            log(goods.offer_id + ' · ' + (result.message || '提交结果未知，请核对工作台。'), result.kind === 'accepted' ? 'l-ok' : 'l-warn');
          }
          if (result.stop) {
            if (result.reopen) {
              dom.btnUp.disabled = true;
              dom.deskStatus.textContent = result.message;
            }
            log('恢复后可按原店铺、原表格和原货号前缀再次上架。已受理的货号会跳过，待核实的货号请先在工作台核对。', 'l-warn');
            break;
          }
        } catch (error) {
          review++;
          log(goods.offer_id + ' · ' + error.message + '，请核对工作台后再试。', 'l-err');
          break;
        } finally {
          dom.progressBar.style.width = ((accepted + skipped + failed + review) / batch.length * 100).toFixed(1) + '%';
        }
      }
    } finally {
      state.uploading = false;
      dom.btnUp.onclick = uploadAll;
      dom.btnUp.textContent = '开始上架';
      const remaining = batch.length - accepted - skipped - failed - review;
      log('本批次已受理 ' + accepted + '，已跳过 ' + skipped + '，失败 ' + failed + '，待核实 ' + review + '，尚未处理 ' + remaining + '。');
    }
  }

  // ============ 导出 JSON ============
  function exportJson() {
    const { selected } = validate();
    if (!selected.length) { log('没有可导出的商品', 'l-err'); return; }
    const data = selected.map(item => buildGoods(item));
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = 'wb_upgoods_' + new Date().toISOString().slice(0, 10) + '.json';
    a.click();
    log(`已导出 ${data.length} 条上架数据 JSON`, 'l-ok');
  }

  init();

  // 测试钩子：供自动化测试调用内部函数（生产环境无副作用）
  if (typeof window !== 'undefined') {
    window.__wbLister = {
      calcPrice, buildGoods, updatePricePreview, applyConfig, state, dom, validate,
      autoMatchCategory, aiFixLowConfidence, refreshAll, renderTable,
      AutoCategory: (typeof AutoCategory !== 'undefined') ? AutoCategory : null
    };
  }
})();
