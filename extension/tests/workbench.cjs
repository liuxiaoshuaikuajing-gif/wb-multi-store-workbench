// Offline integration test. All Chrome APIs, HTTP handlers and stores live in this process.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const zlib = require('node:zlib');
const root = path.resolve(__dirname, '..');
const read = name => fs.readFileSync(path.join(root, name), 'utf8');
const origin = 'http://127.0.0.1:18765';
const cloudOrigin = 'http://203.0.113.10';
const domainOrigin = 'https://wb.example.com';
const wwwDomainOrigin = 'https://www.wb.example.com';
const extensionId = 'abcdefghijklmnopabcdefghijklmnop';
const extURL = 'chrome-extension://' + extensionId + '/';
const vendor = 'SPB-0017';
const requests = [];
const reports = new Map();
const knownAccounts = new Map(['A','B'].map(shopId => ['launch-' + shopId, {shopId, shopName:'模拟 ' + shopId, route:'wb-direct'}]));
let onPublish = null;
let disconnect = false;
let getQuote = () => response(200,{rate:13,date:'2026-12-15',source:'测试源',note:'最近公布汇率。'});
let lastTab = null;
let nextTabId = 9;
let sendToWorker;
function storage() {
  const store = {};
  return {
    async get(k, cb) { const value=k == null ? {...store} : {[k]:store[k]}; if (cb) cb(value); return value; },
    async set(o, cb) { Object.assign(store,o); if (cb) cb(); },
    async remove(k) { delete store[k]; }
  };
}
const local = storage(), session = storage();
const response = (status,data) => ({status,ok:status>=200&&status<300,json:async()=>data,text:async()=>JSON.stringify(data)});
async function transport(raw,opt) {
  const url = new URL(raw);
  const body = JSON.parse(opt.body);
  requests.push({url,body});
  if (url.origin === origin || url.origin === cloudOrigin || url.origin === domainOrigin || url.origin === wwwDomainOrigin) {
    assert.equal(opt.redirect,'error');
    const target = knownAccounts.get(opt.headers.Authorization.replace('Bearer ',''));
    if (!target || target.shopId!==body.shopId) return response(403,{error:'扩展连接已过期或目标店铺不匹配，请从工作台重新打开。'});
    const method = url.pathname.split('/').pop();
    if (method === 'session') return response(200,{...target});
    if (method === 'warehouses') return response(200,{warehouses:[{id:target.shopId==='A'?201:202, name:'WB FBS'}]});
    if (method === 'exchange-rate') return getQuote();
    if (method === 'legacyReceipt') return response(200,{matched:body.attemptId === 'old-B'});
    if (method === 'result') {
      assert.equal(body.attemptId,'old-B');
      return response(200,{ok:true});
    }
    if (method === 'publish') {
      const key = target.shopId + ':' + body.goods.offer_id;
      if (body.warehouseId !== (target.shopId==='A'?201:202)) return response(400,{error:'仓库不属于此店铺'});
      const prior = reports.get(key);
      reports.set(key,'accepted');
      if (onPublish) { const fn=onPublish; onPublish=null; fn(); }
      if (disconnect) { disconnect=false; throw Error('回执传输中断'); }
      return response(200,{kind:prior?'skip':'accepted',message:'工作台已记录',listingId:1});
    }
    throw Error(url.pathname);
  }
  throw Error('Unexpected HTTP request '+url);
}
const chromeWorker = {
  storage:{session,local},
  runtime:{id:extensionId,getURL:p=>extURL+p,getManifest:()=>JSON.parse(read('manifest.json')),onMessage:{addListener:fn=>{sendToWorker=fn;}}},
  tabs:{onRemoved:{addListener(){}},create:async()=>({id:nextTabId++}),update:async(id,{url})=>{lastTab={id,url};}}
};
const worker=vm.createContext({chrome:chromeWorker,URL,fetch:transport,console,TextEncoder,btoa});
worker.self=worker;
worker.importScripts=(...files)=>files.forEach(f=>vm.runInContext(read(f),worker,{filename:f}));
vm.runInContext(read('background.js'),worker,{filename:'background.js'});
function message(msg,sender) {
  return new Promise(resolve=>{
    const keep=sendToWorker(msg,{id:extensionId,...sender},resolve);
    if(!keep)resolve(null);
  });
}
class Element {
  constructor(){this.value='';this.checked=false;this.style={};this.options=[];this.children=[];this.dataset={};this.textContent='';}
  get text(){return this.textContent;}
  set innerHTML(html){this.options=Array.from(html.matchAll(/<option value="([^"]*)"[^>]*>([^<]*)<\/option>/g),m=>({value:m[1],text:m[2],dataset:{}}));if(this.options.length)this.value=this.options[0].value;this.children=[];}
  get selectedOptions(){return this.options.filter(o=>o.value===this.value);}
  replaceChildren(...nodes){this.children=nodes;this.options=nodes;this.value=nodes[0]?.value||'';}
  appendChild(el){this.children.push(el);}
  append(...els){this.children.push(...els);}
}
async function run() {
  const launch={type:'deskOpen',launchToken:'launch-B',shopId:'B'};
  const content={frameId:0,tab:{id:5},url:origin+'/'};
  assert.equal((await message(launch,{...content,url:'http://127.0.0.1:9999/'})).ok,false);
  assert.equal((await message(launch,{...content,url:'https://evil.invalid/'})).ok,false);
  assert.equal((await message(launch,{...content,url:'https://evil.wb.example.com/'})).ok,false);
  // Cloud server IP and HTTPS domain origins work alongside localhost and bind strictly to their origin.
  const cloudLaunch = {type:'deskOpen',launchToken:'launch-B',shopId:'B'};
  for (const allowedOrigin of [cloudOrigin, domainOrigin, wwwDomainOrigin]) {
    const beforeCloud = requests.length;
    assert.equal((await message(cloudLaunch,{...content,url:allowedOrigin+'/'} )).ok,true);
    assert.ok(requests.slice(beforeCloud).some(x=>x.url.origin===allowedOrigin&&x.url.pathname==='/api/extension/session'));
  }
  assert.equal(await message({type:'getToken'},content),null);
  assert.equal((await message({...launch,shopId:'A'},content)).ok,false);
  assert.equal((await message(launch,content)).ok,true);
  assert.equal(lastTab.url,extURL+'popup/popup.html');
  const sender={url:lastTab.url,tab:{id:lastTab.id},frameId:0};
  const oldKey = 'desk-result:B:OLD:old-B';
  const elsewhere = 'desk-result:B:OTHER:old-elsewhere';
  await local.set({[oldKey]:{clientId:'102', vendorCode:'OLD', status:'accepted', attemptId:'old-B'},
    [elsewhere]:{vendorCode:'OTHER', clientId:'different', status:'failed', attemptId:'old-elsewhere'}});
  const elements=new Map();
  const document={getElementById(id){if(!elements.has(id))elements.set(id,new Element());return elements.get(id);}, createElement(){return new Element();}};
  const ui=vm.createContext({document,console,TextDecoder,TextEncoder,btoa,atob,setTimeout:(cb,ms)=>setTimeout(cb,ms===2000?0:ms),chrome:{
    runtime:{getManifest:chromeWorker.runtime.getManifest,sendMessage:m=>message(m,sender)},
    storage:{local}
  }});
  ui.window=ui;
  for(const [,file] of read('popup/popup.html').matchAll(/<script src="([^"]+)"><\/script>/g)){
    vm.runInContext(read(path.join('popup',file)),ui,{filename:file});
  }
  await new Promise(setImmediate);
  const {dom,state,validate,buildGoods}=ui.__wbLister;
  assert.equal((await local.get(oldKey))[oldKey],undefined);
  assert.ok((await local.get(elsewhere))[elsewhere]);
  assert.ok(requests.every(r=>r.body.clientId!=='different'));
  assert.equal(state.desk.shopId,'B'); assert.equal(state.desk.route,'wb-direct');
  assert.equal(dom.shopSelect.value,'B'); assert.equal(dom.shopSelect.disabled,true); assert.equal(dom.warehouseId.value,'202');
  assert.equal(dom.exchangeRate.value,'13');
  assert.match(elements.get('exchangeRateHint').textContent,/测试源.*2026-12-15.*最近公布汇率/);
  dom.priceMode.value='rate';dom.priceValue.value='100';dom.stockInput.value='7';dom.slider.value='25';dom.offerPrefix.value='SPB';
  const x=ui.XLSX;
  const books=x.utils.book_new();
  const headers=['商品ID','商品名称','商品类目','销售价格','商品图片','退货取消率','WB货号'];
  const sample=[headers,['0017','Игрушечная машинка','玩具车',1300,'https://example.invalid/first.jpg',4,'']];
  x.utils.book_append_sheet(books,x.utils.aoa_to_sheet(sample),'测试');
  const bytes=x.write(books,{type:'array',bookType:'xlsx'});
  await dom.fileInput.onchange({target:{files:[{name:'fixture.xlsx',arrayBuffer:async()=>bytes}]}});
  assert.equal(state.products.length,1);assert.deepEqual(Array.from(validate().problems),[]);
  const item=state.prepared[0], goods=buildGoods(item);
  const msg={type:'upGoodsWB',goods,shopId:'B',warehouseId:202,stock:7};
  // Identity, warehouse, duplicate rows and overlong source IDs are validated before any request.
  item.product.productId='';assert.ok(validate().problems.length);item.product.productId='X'.repeat(51);
  assert.ok(validate().problems.length);item.product.vendorCode='SHORT';assert.equal(validate().problems.length,0);
  item.product.productId='0017';item.product.vendorCode='';
  state.prepared.push(item);assert.ok(validate().problems.some(p=>p.includes('重复')));state.prepared.pop();
  state.prepared.push({...item,product:{...item.product,vendorCode:'OTHER'}});
  assert.ok(validate().problems.some(p=>p.includes('重复选择源商品')));state.prepared.pop();
  dom.warehouseId.value='201';assert.ok(validate().problems.some(p=>p.includes('不属于')));dom.warehouseId.value='202';
  const beforeForgery = requests.length;
  assert.equal((await message({...msg,shopId:'A'},sender)).kind,'paused');
  assert.equal(requests.length,beforeForgery);
  assert.equal((await message({...msg,warehouseId:201},sender)).kind,'failed');
  reports.set('A:'+vendor,'accepted');
  await dom.btnUp.onclick();
  let payload=requests.filter(x=>x.url.pathname.endsWith('/publish')).at(-1).body;
  assert.equal(payload.goods.offer_id,vendor); assert.equal(payload.goods.sizes_table[0].price,100);
  assert.equal(payload.goods.old_price,undefined); assert.equal(payload.goods.currency_code,'CNY');
  assert.equal(payload.shopId,'B'); assert.equal(payload.warehouseId,202);
  assert.equal((await message(msg,sender)).kind,'skip');
  const altered = {...msg, goods:{...goods, offer_id:'DISCONNECTED'}};
  disconnect=true;
  assert.equal((await message(altered,sender)).kind,'paused');
  assert.equal((await message(altered,sender)).kind,'skip');
  const codes = ['SHARED','NEXT','TAIL'];
  const fixtures = codes.map(code=>({...item,product:{...item.product,productId:code,vendorCode:code}}));
  state.prepared = fixtures;
  onPublish = () => dom.btnUp.onclick();
  await dom.btnUp.onclick();
  assert.equal(reports.get('B:SHARED'),'accepted');
  assert.equal(reports.has('B:NEXT'),false);
  assert.match(dom.logArea.children.at(-1).textContent,/已受理 1.*尚未处理 2/);
  assert.equal((await message({...launch,launchToken:'launch-A',shopId:'A'},content)).ok,true);
  const senderA = {url:lastTab.url,tab:{id:lastTab.id},frameId:0};
  assert.equal((await message({...msg,shopId:'A',warehouseId:201, goods:buildGoods(fixtures[0])},senderA)).kind,'accepted');
  onPublish=()=>knownAccounts.delete('launch-B');
  await dom.btnUp.onclick();
  assert.equal(dom.btnUp.disabled,true); assert.equal(reports.has('B:TAIL'),false);
  assert.equal((await message({...msg,shopId:'A',warehouseId:201},senderA)).kind,'skip');
  knownAccounts.set('renewed-B',{shopId:'B',shopName:'模拟 B',route:'wb-direct'});
  assert.equal((await message({...launch,launchToken:'renewed-B'},content)).ok,true);
  sender.tab.id = lastTab.id;
  // Store presets restore the target warehouse and original currency settings.
  document.getElementById('presetName').value='常用';
  await elements.get('savePreset').onclick();
  dom.exchangeRate.value='20'; dom.configSelect.value='常用'; dom.configSelect.onchange();
  assert.equal(dom.exchangeRate.value,'13');
  // Currency failures leave a converted price unavailable, and never block fixed CNY pricing.
  getQuote = () => response(503,{error:'测试源离线'});
  dom.exchangeRate.value=''; dom.exchangeRate.oninput();
  await elements.get('refreshRate').onclick();
  assert.equal(dom.exchangeRate.value,''); assert.match(elements.get('exchangeRateHint').textContent,/手动填写/);
  assert.equal(ui.__wbLister.calcPrice(item.product).price,0);
  dom.priceMode.value='fixed'; assert.equal(ui.__wbLister.calcPrice(item.product).price,100); dom.priceMode.value='rate';
  for (const choose of ['manual','preset']) {
    let release;
    getQuote = () => new Promise(resolve => { release = resolve; });
    const pending = elements.get('refreshRate').onclick();
    await new Promise(setImmediate);
    if (choose==='manual') { dom.exchangeRate.value='12'; dom.exchangeRate.oninput(); }
    else dom.configSelect.onchange();
    release(response(200,{rate:99,date:'2026-12-15',source:'测试源'}));
    await pending;
    assert.equal(dom.exchangeRate.value, choose==='manual' ? '12' : '13');
  }
  // A WB launch uses the same store binding and preview/submit entry points as Ozon.
  const wbLaunch = {...launch, launchToken:'renewed-B', source:'wb'};
  assert.equal((await message(wbLaunch,content)).ok,true);
  sender.tab.id = lastTab.id;
  state.desk = (await message({type:'deskSession'},sender)).data;
  assert.equal(state.desk.source,'wb');
  const importSheet = async sheet => {
    const book = x.utils.book_new();
    x.utils.book_append_sheet(book,x.utils.aoa_to_sheet(sheet),'Sheet1');
    const bytes = x.write(book,{type:'array',bookType:'xlsx'});
    await dom.fileInput.onchange({target:{files:[{name:'WB.xlsx',arrayBuffer:async()=>bytes}]}});
  };
  const primary = 'https://basket-45.wbcontent.net/vol1/part2/123/images/big/1.webp';
  const base = {goods_id:'123',nm_id:123,subject_root_id:7,subject_id:125,name:'Кукла',
    price:1300,images:[primary,primary.replace('1.webp','2.webp')],description:'Описание',
    dimensions:{length:20,width:14,height:5},weight:0.7,video:'https://example.invalid/p.mp4',
    sizes_table:[{techSize:'S',wbSize:'42',price:'1 300 ₽'},{techSize:'M',wbSize:'44',price:'2 600 ₽'}],
    options:[{name:'Цвет',value:'синий'}],goods_source_url:'https://www.wildberries.ru/catalog/123/detail.aspx'};
  const sibling = {...base,goods_id:'124',nm_id:124,price:3900,images:[primary.replace('/123/','/124/')],
    dimensions:{length:30,width:12,height:8},weight:0.9,sizes_table:[{techSize:'0',price:'3900 ₽'}]};
  const packed = zlib.deflateSync(JSON.stringify({collect_type:'WB',currency_code:'RUB',
    goods_arr:[sibling,base],missing_sku_ids:[999]}),{level:9}).toString('base64');
  const wbHeaders = ['商品ID','SKU 数量','商品名称','商品类目','商品价格（₽）','包装重量（kg）','formData_2','formData'];
  const wbRow = ['123',2,'Кукла','Куклы',1300,0.7,packed.slice(50),packed.slice(0,50)];
  await importSheet([wbHeaders,wbRow]);
  assert.equal(state.prepared.length,1);
  assert.equal(state.prepared[0].product.productId,'123');
  assert.equal(dom.fileInfo.textContent.includes('含同款共 2 个 SKU'),true);
  dom.allWbSkus.checked=true;
  await dom.allWbSkus.onchange();
  assert.equal(state.prepared.length,2);
  assert.deepEqual(Array.from(validate().problems),[]);
  const second = buildGoods(state.prepared[0]);
  assert.equal(second.primary_image,sibling.images[0]);assert.equal(second.price,300);
  assert.equal(second.formData.length,30);assert.equal(second.formData.weightBrutto,'0.9');
  dom.chkAll.checked=false;dom.chkAll.onchange();
  assert.equal(validate().selected.length,0);
  state.prepared[1].selected=true;
  dom.stockInput.value='1e-1';
  assert.ok(validate().problems.some(msg=>msg.includes('库存须为正整数')));
  dom.stockInput.value='1e2';
  assert.deepEqual(Array.from(validate().problems),[]);
  await dom.btnUp.onclick();
  assert.equal(reports.get('B:SPB-123'),'accepted');
  assert.equal(reports.has('B:SPB-124'),false);
  const wbBody = requests.filter(r=>r.url.pathname.endsWith('/publish')).at(-1).body;
  const wbGoods = wbBody.goods;
  assert.equal(wbBody.shopId,'B');assert.equal(wbBody.warehouseId,202);assert.equal(wbBody.stock,100);
  assert.equal(wbGoods.offer_id,'SPB-123');assert.equal(wbGoods.primary_image,primary);
  assert.deepEqual(wbGoods.images,base.images.slice(1));assert.equal(wbGoods.video,base.video);
  assert.equal(wbGoods.formData.description,base.description);assert.deepEqual(wbGoods.options,base.options);
  assert.deepEqual(wbGoods.formData.subject_id,[7,125]);assert.equal(wbGoods.formData.length,20);
  assert.equal(wbGoods.formData.weightBrutto,'0.7');assert.equal(wbGoods.currency_code,'CNY');
  assert.deepEqual(wbGoods.sizes_table,[{techSize:'S',wbSize:'42',price:100,skus:[]},{techSize:'M',wbSize:'44',price:200,skus:[]}]);
  dom.priceMode.value='fixed';dom.priceValue.value='159';
  assert.ok(buildGoods(state.prepared[1]).sizes_table.every(s=>s.price===159));
  await importSheet([wbHeaders,[...wbRow.slice(0,-2),'','broken']]);
  assert.match(dom.fileInfo.textContent,/第 2 行/);assert.equal(validate().selected.length,0);
  await importSheet(sample);
  assert.match(dom.fileInfo.textContent,/WB 商品采集表/);
  state.desk.source='ozon';
  await importSheet([wbHeaders,wbRow]);
  assert.match(dom.fileInfo.textContent,/WB 采集上架至 WB/);
  assert.ok(requests.every(r=>[origin, cloudOrigin, domainOrigin, wwwDomainOrigin].includes(r.url.origin)));
  console.log('PASS: direct store publishing, WB/Ozon XLSX, presets, warehouse ownership, currency, per-size prices, deduplication and retry. All HTTP mocked.');
}
run().catch(error=>{console.error(error);process.exitCode=1;});

