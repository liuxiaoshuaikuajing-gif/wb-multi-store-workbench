const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

function workbench() {
  const nodes = new Map();
  const context = vm.createContext({
    window: {}, icon: () => "", URL, URLSearchParams, console, Date,
    location: {hash: "#products"}, setTimeout: queueMicrotask, setInterval() {},
    localStorage: {getItem() { return null; }},
    document: {
      addEventListener() {}, getElementById: id => nodes.get(id),
      querySelector: selector => nodes.get(selector.replace(/^#/, "")),
    },
  });
  for (const file of ["web/app.js", "web/products.js"]) {
    vm.runInContext(fs.readFileSync(file, "utf8"), context, {filename: file});
    context.ui = context.window.ui;
  }
  const ui = context.ui;
  ui.sid = "A";
  ui.user = {id: 8, role: "staff"};
  ui.stores = [{id: "A", name: "one", connection_version: 1}, {id: "B", name: "two"}];
  ui.productPhoto = () => "";
  return {ui, context, nodes};
}

async function run() {
  const {ui, context, nodes} = workbench();
  let n = 0;
  const messages = [];
  ui.toast = (label, tone) => messages.push({label, tone});
  ui.refresh = () => { n++; };
  ui.api = async () => ({kind: "商品调价", state: "价格隔离", detail: "1 件等待核实"});
  await ui.watch({jobId: 9}, {store: "A", page: "products", refresh: false});
  assert.match(messages.at(-1).label, /价格隔离/);
  assert.equal(messages.at(-1).tone, "warn");
  assert.equal(n, 0);
  ui.api = async () => {
    ui.sid = "B";
    context.location.hash = "#orders";
    return {state: "部分完成", kind: "更新库存", detail: "1 件成功，1 件失败"};
  };
  await ui.watch({jobId: 10}, {store: "A", page: "products"});
  assert.equal(n, 0, "a job in store A must not refresh another page or store");
  ui.sid = "A";
  context.location.hash = "#products";
  const product = {nmId: 17, price: 123, maxPrice: 123, currency: "RUB", priceAt: 1000,
    discount: null, discountedPrice: 123, variants: [], stocks: {}, totalStock: null};
  ui.api = async () => ({sync: {}, serverTime: 1000, items: [product], warehouses: []});
  const html = await ui.pages.products();
  assert.match(html, /RUB|₽/);
  assert.doesNotMatch(html, /¥123/);
  const offsets = [];
  ui.api = async path => {
    const params = new URL(path,"http://localhost/").searchParams;
    const offset = JSON.parse(params.get("cursor") || "{}").offset || 0;
    offsets.push(offset);
    return {indexed:true,offset,totalMatched:91,cursor:offset<90?{offset:offset+30}:null,
      items:[product],warehouses:[],sync:{},serverTime:1000};
  };
  const indexed = await ui.pages.products();
  assert.match(indexed,/data-submit="catJump"/);
  assert.match(indexed,/max="4"/);
  ui.actions.catToggleOne({value:"17",checked:true});
  ui.actions.catToggleAll({checked:true});
  ui.actions.catClearSel();
  assert.equal(n,0,"local selection cannot start a list refresh");
  assert.throws(()=>ui.actions.catJump({elements:{page:{value:"5"}}}),/页码/);
  ui.actions.catJump({elements:{page:{value:"4"}}});
  assert.match(await ui.pages.products(), /第 4 页/);
  ui.actions.catPrev();
  assert.match(await ui.pages.products(), /第 3 页/);
  ui.actions.catNext();
  await ui.pages.products();
  assert.deepEqual(offsets, [0,90,60,90]);
  ui.actions.catReset();
  n=0;

  const dialog = {open: true};
  nodes.set("modal", dialog);
  const box = {innerHTML: ""};
  nodes.set("catPricePreview", box);
  nodes.set("catStockPreview", box);
  const input = value => ({value});
  let form;
  ui.modal = (_title, html) => {
    const id = /<form id="(\w+)"/.exec(html)?.[1];
    form = {isConnected: true, addEventListener() {}, elements: {
      priceMode: input("keep"), priceVal: input(""), discMode: input("keep"), discVal: input(""),
      warehouseId: input("9"), stockMode: input("per_sku"), stockVal: input(""),
    }};
    nodes.set("modalbody form", form);
    nodes.set(id, form);
    dialog.open = true;
  };
  ui.close = () => {dialog.open = false;};
  const page = {sync: {}, serverTime: 1000, items: [product], warehouses: [{id: 9, name: "仓库"}]};
  product.variants = Array.from({length: 64}, (_, i) => ({chrtId: i + 1, stocks: {9: i ? 3 : null}}));
  ui.api = async () => page;
  await ui.pages.products();
  const row = {dataset: {nm: "17"}};
  ui.actions.catRowPrices(row);
  form.elements.discMode.value = "fixed";
  assert.doesNotMatch(box.innerHTML, /0% →/);
  await assert.rejects(ui.actions.catSubmitPrices(form), /填写/);
  form.elements.discVal.value = "49";
  ui.sid = "B";
  await assert.rejects(ui.actions.catSubmitPrices(form), /店铺或商品列表/);
  ui.sid = "A";
  await ui.pages.products();
  ui.actions.catRowStocks(row);
  assert.match(box.innerHTML, /name="sku_64"/);
  await assert.rejects(ui.actions.catSubmitStocks(form), /至少一个/);
  form.elements.stockMode.value = "delta";
  form.elements.stockVal.value = "-1";
  await assert.rejects(ui.actions.catSubmitStocks(form), /库存尚未读到/);
  form.elements.stockMode.value = "per_sku";
  form.elements.sku_64 = input("0");
  const sent = [];
  let release;
  ui.api = (path, body) => {
    sent.push({path, body});
    return new Promise(resolve => {release = resolve;});
  };
  ui.watch = async () => ({id: 11, state: "部分完成", detail: "1 个规格待核实"});
  const first = ui.actions.catSubmitStocks(form);
  await ui.actions.catSubmitStocks(form);
  assert.equal(sent.length, 1);
  assert.deepEqual(JSON.parse(JSON.stringify(sent[0].body)),
    {store: "A", warehouseId: 9, updates: [{chrtId: 64, amount: 0}]});
  release({jobId: 11});
  await first;
  assert.equal(n, 1);

  ui.actions["log-section"]({dataset: {section: "jobs"}});
  const base = {created: 1, state: "完成"};
  const jobs = [
    {...base, kind: "批量下架删除商品", detail: "已将 3 个商品移入回收站（已确认在回收站 0 个；下架前已清零 3 个商品的全仓库存）。"},
    {...base, kind: "批量调价", detail: "已向「店铺」提交 2 个商品的批量调价（跳过未变更 0 个，任务号 123）。"},
    {...base, kind: "批量调价", detail: "已回读当前原价，2 个商品生效。"},
  ];
  ui.api = async () => ({items: jobs, page: 1, total: 3, pageSize: 10});
  const logs = await ui.pages.logs();
  assert.match(logs, /历史未核实/);
  assert.match(logs, /历史已提交/);
  assert.match(logs, /可能已随后在 WB 生效/);
  assert.match(logs, /pill good">完成/);
}
async function browser() {
  const exec = require("node:util").promisify(require("node:child_process").execFile);
  const http = require("node:http");
  const calls = [];
  let waiting = true;
  let productOnly = false;
  const actions = [];
  const sources = {};
  const saved = [];
  const server = http.createServer((req,res)=>{
    const url = new URL(req.url, "http://127.0.0.1");
    const path = url.pathname.slice(1) || "index.html";
    if (/^(index\.html|styles\.css|icons\.js|app\.js|purchasing\.js|listings\.js|products\.js|favicon\.svg)$/.test(path)) {
      const types = {html:"text/html",css:"text/css",js:"application/javascript",svg:"image/svg+xml"};
      res.setHeader("Content-Type",types[path.split(".")[1]]+"; charset=utf-8");
      return res.end(fs.readFileSync("web/"+path));
    }
    const reply = data=>{res.setHeader("Content-Type","application/json");res.end(JSON.stringify(data));};
    if (path==="api/init") return reply({user:productOnly ? {id:26,role:"staff",permissions:["products"],displayName:"商品子账户"} : {id:1,role:"agent",displayName:"测试"},
      settings:{},stores:[{id:"A",name:"测试店 A",connection_version:3},{id:"B",name:"测试店 B",connection_version:1}]});
    const now = Math.floor(Date.now()/1000);
    const queue = {price:waiting?1:0,stock:0,initial:1,review:0,checking:0,total:waiting?1:0,due:now+30,
      canSet:true,settings:{price:120,stock:30,create:30,initial:15},
      items:waiting?[{id:42,job:123,nm:1000,state:"waiting",target:{price:120,currency:"CNY"},name:"甲"}]:[]};
    if (path==="api/catalog/status") return reply({sync:{phase:"idle"},serverTime:now,queue});
    if (path==="api/catalog/purchase") {
      let raw="";
      req.on("data",data=>{raw+=data;});
      req.on("end",()=>{
        const body=JSON.parse(raw);
        saved.push(body);
        for(const v of body.entries) sources[v.chrtId]={...v,revision:"saved"};
        reply({nmId:String(body.nmId),purchaseSources:sources});
      });
      return;
    }
    if (path==="api/catalog/queue") {
      if (req.method==="GET") return reply(queue);
      let raw="";
      req.on("data",data=>{raw+=data;});
      req.on("end",()=>{
        const data=JSON.parse(raw);
        actions.push(data);
        if(data.action==="cancel") waiting=false;
        reply({detail:"已处理"});
      });
      return;
    }
    if (path==="api/catalog") {
      const offset = JSON.parse(url.searchParams.get("cursor") || "{}").offset || 0;
      const storeId = url.searchParams.get("store");
      calls.push([storeId,offset]);
      const nmId = (storeId==="A" ? 1000 : 2000)+offset;
      return reply({storeId,indexed:true,totalMatched:93,offset,serverTime:now,sync:{phase:"idle"},queue,
        cursor:offset<90?{offset:offset+30}:null,warehouses:[{id:11,name:"合肥"}],
        items:[{nmId,title:"商品 "+nmId,price:99,maxPrice:99,currency:"CNY",discount:10,discountedPrice:89.1,
          vendorCode:"M-12-24",purchaseSources:nmId===1000?sources:{},
          stocks:{11:5},totalStock:5,variants:nmId===1000 ?
            [{chrtId:1001,techSize:"M",skus:["123456789"],stocks:{11:3}},{chrtId:1002,techSize:"L",stocks:{11:2}}] :
            [{chrtId:nmId+1,stocks:{11:5}}]}]});
    }
    if (path==="api/catalog/prices") return reply({jobId:777});
    if (path==="api/job") return reply({id:777,state:"完成",detail:"回执已确认",kind:"调价"});
    if (path==="api/discount/reviews") return reply([]);
    if (path==="api/discount/rules") return reply([]);
    if (path==="api/listing/status") return reply({counts:{media:9},waits:{media:now+600},serverTime:now});
    if (path.startsWith("api/discount")) return reply({items:[],page:1,total:0,pageSize:10});
    res.writeHead(404).end();
  });
  await new Promise(resolve=>server.listen(0,"127.0.0.1",resolve));
  const cli = process.env.AGENT_BROWSER_CLI || (process.platform==="win32"
    ? process.env.APPDATA+"/npm/node_modules/agent-browser/bin/agent-browser-win32-x64.exe":"agent-browser");
  const run = async (...args)=>(await exec(cli,["--session","catalog-test-"+process.pid,...args],{timeout:22000})).stdout;
  const click = act=>run("click",'[data-act="'+act+'"]');
  try {
    await run("open","http://127.0.0.1:"+server.address().port+"/#products");
    await run("wait","#shop option[value=A]","--state","attached");
    await run("select","#shop","A");
    await run("wait",'[data-act=catRowPrices][data-nm="1000"]');
    assert.match(await run("get","text","#target-1000"),/120 CNY/);
    await click("catIntervals");
    await run("fill","#queueView [name=price]","600");
    await run("click","#queueView button[type=submit]");
    await run("wait","250");
    assert.equal((await run("is","visible","#queueView")).trim(),"false",(await run("get","text","#modalbody"))+JSON.stringify(actions));
    assert.equal(actions[0].price,600);
    await run("click",'[data-act="catQueue"]:not([data-mode])');
    await run("wait",'[data-act="catCancel"]');
    await click("catCancel");
    await run("wait","250");
    assert.equal((await run("is","visible","#queueView")).trim(),"false",(await run("get","text","#modalbody"))+JSON.stringify(actions));
    assert.deepEqual(actions[1],{action:"cancel",store:"A",id:42});
    await run("check",'[data-change="catToggleOne"]');
    await click("catSource");
    await run("wait","#catSourceForm");
    const url="https://detail.1688.com/offer/555777999000.html";
    await run("fill",'[data-variant="1001"] [name=url]',url);
    await click("catFillSources");
    await run("fill",'[data-variant="1001"] [name=spec]',"青色 M");
    await run("fill",'[data-variant="1002"] [name=spec]',"青色 L");
    await run("fill",'[data-variant="1001"] [name=cost]',"18.50");
    await run("fill",'[data-variant="1002"] [name=cost]',"21.90");
    if(process.env.SOURCE_SHOT) await run("screenshot", process.env.SOURCE_SHOT);
    await run("click","#catSourceForm button[type=submit]");
    await run("wait","--text","采购资料 2/2");
    assert.deepEqual(saved[0],{store:"A",nmId:1000,connectionVersion:3,entries:[
      {chrtId:"1001",url,spec:"青色 M",cost:"18.50",revision:"",overrideMemory:false},
      {chrtId:"1002",url,spec:"青色 L",cost:"21.90",revision:"",overrideMemory:false}]});
    assert.match(await run("get","text","#catSource-1000"), /成本 ¥18\.50–21\.90/);
    assert.equal((await run("is","checked",'[data-change="catToggleOne"]')).trim(),"true");
    await click("catSource");
    assert.equal((await run("get","value",'[data-variant="1002"] [name=spec]')).trim(),"青色 L");
    assert.equal((await run("get","value",'[data-variant="1002"] [name=cost]')).trim(),"21.90");
    await run("press","Escape");
    await click("catOpenPrices");
    await run("wait","#catPriceForm");
    await run("press","Escape");
    assert.equal(calls.length,1);
    const jump='#catContent form[data-submit="catSearch"] + .pager';
    await run("fill",jump+" input","4");
    await run("click",jump+' button[type=submit]');
    await run("wait",'[data-act=catRowPrices][data-nm="1090"]');
    await click("catRowPrices");
    await run("select","#catPriceForm [name=priceMode]","fixed");
    await run("fill","#catPriceForm [name=priceVal]","101");
    await run("click","#catPriceForm button[type=submit]");
    await run("wait","#modal:not([open])","--state","attached");
    await click("catRowStocks");
    await run("wait","#catStockForm");
    await run("wait","1800");
    assert.equal(calls.length,2,"receipt must not replace the table under an open editor");
    await run("press","Escape");
    await run("wait","#catJobResult .pill.good");
    assert.deepEqual(calls,[["A",0],["A",90],["A",90]]);
    await run("select","#shop","B");
    await run("wait",'[data-act=catRowPrices][data-nm="2000"]');
    assert.doesNotMatch(await run("get","text","#main"),/回执已确认|请等待当前店铺/);
    await run("click",'a[href="#listings"]');
    await run("wait","--text","图片上传等待");
    productOnly = true;
    sources[1001]={hasMemory:true,locked:true,url:"",spec:"",cost:"",revision:"restricted"};
    for (const suffix of ["", "#overview"]) {
      const home = "http://127.0.0.1:"+server.address().port+"/?brand=shop"+(suffix ? "2" : "1")+suffix;
      await run("open",home);
      await run("wait","#shop option[value=A]","--state","attached");
      await run("select","#shop","A");
      await run("wait",'[data-act="catRowPrices"][data-nm="1000"]');
      if (!suffix) {
        await click("catSource");
        await run("wait","#catSourceForm");
        assert.equal(Number(await run("get","count",'[data-variant="1001"] input:disabled')),2);
        await run("fill",'[data-variant="1001"] [name=cost]',"12.34");
        await run("click","#catSourceForm button[type=submit]");
        await run("wait","#modal:not([open])","--state","attached");
        assert.deepEqual(saved[1].entries,[{chrtId:"1001",url:"",spec:"",cost:"12.34",revision:"restricted",overrideMemory:false}]);
      }
      await click("catRowPrices");
      assert.doesNotMatch(await run("get","text","body"),/请等待当前店铺/);
      assert.match((await run("get","url")).trim(), /\?brand=shop[12]#products$/);
      await run("wait","#catPriceForm");
      await run("press","Escape");
      await click("catRowStocks");
      await run("wait","#catStockForm");
      await run("press","Escape");
    }
  } finally {
    await run("close").catch(()=>{});
    server.close();
  }
}
run().then(()=>process.argv.includes("--browser") && browser()).then(() => console.log("PASS product UI selection, jump, receipts, scoped refresh, currency, stock inputs, duplicate submit and historical jobs")).catch(e => {
  console.error(e);
  process.exitCode = 1;
});
