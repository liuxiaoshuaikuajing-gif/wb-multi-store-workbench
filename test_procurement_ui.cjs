// node test_procurement_ui.cjs [--browser]  (all HTTP and transactions are local mocks)
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const http = require("node:http");
const exec = require("node:util").promisify(require("node:child_process").execFile);

const user = {id: 8, role: "agent", displayName: "示例代理"};
const link = "https://detail.1688.com/offer/12345678.html";
const pdd = "https://mobile.yangkeduo.com/goods.html?goods_id=123&ps=a%2Bb";
const purchase = {
  url: link, spec: "红色 M", specId: "red", quantity: 1, note: "首批", status: "draft",
  canPay: true, canEdit: true, canRefresh: false, tracking: [],
};
const order = {
  store_id: "storeA", order_id: "9876543210123456789", article: "A", nm_id: "123", chrt_id: "87", store_name: "示例店",
  purchase,
};
const settings = {
  connected: true, canManage: true, canPay: true, signed: true, addressId: "home", hasDefault: true,
  addresses: [{id: "home", label: "示例收货人 · 上海"}, {id: "warehouse", label: "示例仓库 · 广州"}],
};

async function unit() {
  const context = vm.createContext({
    setInterval() {}, // The page also schedules a background work log refresh.
    window: {}, icon: () => "", document: {addEventListener() {}}, URL, URLSearchParams, location: {hash: "#orders"},
  });
  for (const file of ["web/app.js", "web/purchasing.js"]) {
    vm.runInContext(fs.readFileSync(file, "utf8"), context, {filename: file});
    context.ui = context.window.ui;
  }
  const ui = context.ui;
  ui.user = user;
  const shipped = {
    ...purchase, number: "17987654321012345678", status: "shipped", canEdit: false, canPay: false,
    tracking: [{number: "SF123", company: "顺丰"}, {number: "YT333", company: "圆通"}],
    goods: "11.30", freight: "0.00", total: "11.30", note: "<script>危</script>",
  };
  ui.api = async path => {
    if (path === "procurement/settings") return settings;
    return {items: [
      order, {...order, order_id: "2", cost: "11.30", purchase: shipped},
      {...order, order_id: "3", purchase: {...purchase, url: "https://detail.1688.com.evil.com/offer/123.html"}},
      {...order, order_id: "4", purchase: {...purchase, url: "javascript:alert(1)", status: "unknown", canPay: false}},
      {...order, order_id: "5", purchase: {...purchase, reason:"已有采购成本记录，请核实，避免重复采购。",canPay:false}},
      {...order, order_id: "6", purchase: {...purchase, specId:""}},
      {...order, order_id: "7", purchase: {...purchase, number:"12345",status:"unpaid"}},
    ], total: 7, procurement: settings, feishuAlerts: [{scope: "本代理 · 老店铺<script>", count: 3, hint: "请核对表头", canConfigure: true}]};
  };
  const page = await ui.pages.orders();
  assert.match(page, /隐藏已取消.*显示全部.*仅看已取消/s);
  assert.match(page, /每页显示数量.*自定义/s);
  assert.match(page,/拉取采购快递单号.*导出订单/);
  assert.match(page,/1688 待取快递单号.*1688 已有快递单号/);
  assert.equal((page.match(/data-act="buy-quick"/g) || []).length, 7);
  assert.equal((page.match(/data-act="buy-quick"[^>]*disabled/g) || []).length, 6);
  for (const term of ["已发货","已有采购成本记录","请读取并选择商品规格","核对原单付款","请先填写 1688 采购链接","检查免密状态"])
    assert.ok(page.includes(term), "missing " + term);
  assert.match(page, /飞书同步提醒.*查看飞书设置.*老店铺&lt;script&gt;.*3 笔应导入的订单尚未确认写入.*请核对表头/);
  assert.equal(ui.feishuAlerts([]), "");
  for (const term of ["采购链接", "商品规格", "采购单号", "采购成本", "采购快递", "国内快递费", "备注",
      "SF123", "YT333", "17987654321012345678", "¥0.00", 'href="' + link + '"', "1688 采购设置"]) {
    assert.ok(page.includes(term), "missing " + term);
  }
  assert.doesNotMatch(page, /<script>|href="javascript:|href="https:\/\/detail.1688.com.evil|确认采购并免密支付/);
  const previousApi = ui.api;
  ui.api = async () => ({items: [
    {...order,is_canceled:1,purchase:{...purchase,remember:true,batchReady:true}},
    {...order,order_id:"C2",warning:"已取消",purchase:{...purchase,number:"8",status:"unpaid"}},
    {...order,order_id:"C3",purchase:{...purchase,status:"refunded",canRepurchase:true,wbCanceled:true}},
  ],total:3,procurement:settings});
  const canceled = await ui.pages.orders();
  assert.equal((canceled.match(/class="(?:buy-row )?order-canceled"/g)||[]).length,6);
  assert.match(canceled,/WB 订单已取消，请勿采购/);
  assert.doesNotMatch(canceled, /data-act="buy-(?:quick|batch|repurchase)"|核对原单付款/);
  assert.equal((canceled.match(/class="buy-pick"[^>]*disabled/g)||[]).length,3);
  const closed = {...purchase,status:"closed",canPay:false,number:"1234567890123456789",
    canRetryPayment:true,canRefresh:true,revision:7};
  ui.api = async () => ({items:[{...order,purchase:closed},{...order,order_id:"C4",is_canceled:1,purchase:closed}],
    total:2,procurement:settings});
  const closedPage = await ui.pages.orders();
  assert.match(closedPage,/可批量重新支付/);
  assert.match(closedPage,/全选本页可重付订单（1）/);
  assert.match(closedPage,/data-act="buy-batch-retry".*批量重新支付/);
  assert.equal((closedPage.match(/data-act="buy-retry"/g)||[]).length,1);
  assert.doesNotMatch(closedPage,/data-act="buy-(quick|repurchase)"/);
  ui.user = {id: 10, role:"staff",permissions:["orders"]};
  assert.doesNotMatch(await ui.pages.orders(), /data-act="buy-(retry|batch-retry)"|可批量重新支付/);
  ui.user = user;
  const login = "https://mobile.yangkeduo.com/login.html?from=";
  const safe = [pdd, "拼多多"+pdd.replace("goods.html","goods1.html"), login+encodeURIComponent(pdd)];
  const unsafe = ["https://mobile.yangkeduo.com.bad.test/goods.html?goods_id=9",
    login+encodeURIComponent("https://evil.test/goods.html?goods_id=1"),
    login+encodeURIComponent(pdd+"&goods_id=4"),"https://mobile.yangkeduo.com/order.html?order_id=123",
    "https://user@mobile.yangkeduo.com/goods.html?a=1", "https://mobile.yangkeduo.com/redirect?next=1",
    "http://mobile.yangkeduo.com/goods.html?a=1"];
  ui.api = async () => ({
    items: [...safe,...unsafe].map((url,i)=>({...order,order_id:String(i),purchase:{...purchase,url,specId:""}})),
    total:safe.length+unsafe.length, procurement:settings
  });
  const pddPage = await ui.pages.orders();
  assert.match(pddPage, /href="https:\/\/mobile\.yangkeduo\.com\/goods\.html\?goods_id=123&amp;ps=a%2Bb" target="_blank" rel="noopener noreferrer"/);
  assert.equal((pddPage.match(/href="[^"]*yangkeduo/g)||[]).length,safe.length);
  assert.equal((pddPage.match(/拼多多商品 ↗/g)||[]).length,safe.length);
  assert.match(pddPage,/href="https:\/\/mobile\.yangkeduo\.com\/goods\.html\?goods_id=123"/);
  assert.doesNotMatch(pddPage,/href="[^"]*(?:login|order)\.html/);
  assert.match(pddPage, /下单时间（北京）.*\n.*全部时间.*今天.*昨天.*近 7 天.*近 30 天.*自定义时间/);
  ui.api = previousApi;
  ui.user = {id: 9, role: "staff", permissions: ["orders"]};
  const staffPage = await ui.pages.orders();
  assert.doesNotMatch(staffPage, /1688 采购设置|查看飞书设置|检查免密状态|前往签约/);
  assert.match(staffPage, /当前账户无采购付款权限/);
  ui.user = user;
  ui.api = async () => ({schedule_enabled: "1", daily_time: "08:00", cost_interval: "2",
                         purchaseNextRun: "2026-12-20T08:00:00+08:00"});
  const schedule = await ui.pages.settings();
  assert.match(schedule, /每天仅在设定时间自动导入一次.*不会新增订单行.*下次导入（北京）.*08:00/);
  assert.doesNotMatch(schedule, /每 30 分钟自动查漏|更新凭据后，会自动核对/);
  ui.api = async () => ({features: [["orders", "FBS 订单"], ["purchase_pay", "1688 免密付款"]]});
  let editor;
  ui.modal = (title, body) => { editor = body; };
  await ui.actions["user-edit"]({dataset: {}});
  assert.match(editor, /value="orders" checked/);
  assert.match(editor, /value="purchase_pay"/);
  assert.doesNotMatch(editor, /value="purchase_pay"[^>]*checked/);

  // The viewer's time zone may differ from Beijing, especially around midnight.
  vm.runInContext('Date.now = () => Date.parse("2026-12-31T16:01:00Z")', context);
  let query;
  ui.refresh = ui.pages.orders;
  ui.api = async path => {
    query = new URLSearchParams(path.split("?")[1]);
    return {items:[],total:0,procurement:settings};
  };
  await ui.pages.orders();
  for (const [value,from,to] of [["today","2027-01-01","2027-01-01"],["yesterday","2026-12-31","2026-12-31"],
      ["7","2026-12-26","2027-01-01"],["30","2026-12-03","2027-01-01"]]) {
    await ui.actions["proc-search"]({elements:{period:{value},search:{value:" ABC "},status:{value:"正常"}}});
    assert.equal(query.get("startDate"),from);
    assert.equal(query.get("endDate"),to);
    assert.equal(query.get("search"),"ABC");
    assert.equal(query.get("status"),"正常");
  }
}

async function browser() {
  const exportFields = JSON.parse((await exec(process.platform==="win32" ? "python" : "python3",["-B","-c",
    "import json,order_export; print(json.dumps(order_export.options()))"])).stdout);
  const calls = [];
  let record = {...purchase};
  let mismatch = true;
  let batchRows;
  let interruptBatch = false;
  let account = {...settings, connected: false, signed: false, addresses: [], addressId: "",hasDefault:false};
  const preview = {
    buyMode:"auto", flow:"general",
    previewId: "p-test", addressId: "warehouse", addressLabel: settings.addresses[1].label,
    total: "26.00", goods: "22.00", freight: "4.00", spec: "蓝色 L", specId: "blue", url: link, quantity: 2, title: "样品",
  };
  const api = {
    "orders/export-fields": () => exportFields,
    "orders/export": () => null,
    "orders/tracking-preview": b => ({eligible:(b.paidFrom ? 1 : 2) + (b.includeTracked ? 1 : 0),
      missing:b.paidFrom ? 1 : 2, existing:1, busy:0, unbound:0}),
    "orders/tracking": () => ({jobId:42}),
    job: () => ({state:"完成",kind:"拉取采购快递单号",detail:"新增快递单号 1 个"}),
    init: () => ({user, settings: {}, stores: [{id: "storeA", name: "示例店"}]}),
    orders: () => ({items: batchRows || [{...order, purchase: record}], total: batchRows?.length || 1, procurement: account}),
    "procurement/settings": () => account,
    "procurement/connect-official": b => account = {...settings,appKey:b.appKey,official:true,sourceMode:b.sourceMode,todayCalls:{trade:3}},
    "procurement/source-mode": b => account = {...account, sourceMode:b.sourceMode},
    "procurement/sign-status": () => account = {...account, signed:true},
    "procurement/address": body => account = {...account, addressId: body.addressId},
    "procurement/source": () => ({title: preview.title, offerId: "12345678", sourceLabel:"1688 官方 · 已购商家",
      specs: [{specId: "blue", spec: preview.spec, price: "11.00", stock: 20}]}),
    "procurement/save": body => record = {...record, ...body},
    "procurement/repurchase": () => record = {...purchase, spec: "", specId:"", history: [record]},
    "procurement/preview": () => mismatch ? {...preview, specId: "another-sku"} : preview,
    "procurement/pay": () => record = {...record, status: "unknown", canPay: false, canRefresh: true,
      error: "请核对订单", number: "1234567890123456789"},
    "procurement/refresh": () => record = {...record, ...preview, error: "", status: "paid", canPay: false},
    "procurement/batch-preview": b => ({...preview, previewId: "quote-"+b.orderId,
      flow:b.orderId === "103" ? "saleproxy" : "general",
      specId:b.orderId === "104" ? "unexpected" : "blue"}),
    "procurement/batch-confirm": b => ({count:b.items.length,total:b.total,batchId:"test-run"}),
    "procurement/batch-pay": b => interruptBatch ? {status:"unknown",error:"付款结果待核实"} :
      {number:"buy-"+b.orderId,status:"paid",total:"26.00"},
  };
  const server = http.createServer(async (req, res) => {
    const route = new URL(req.url, "http://127.0.0.1").pathname.slice(1) || "index.html";
    if (/^(index\.html|styles\.css|icons\.js|app\.js|purchasing\.js|favicon\.svg)$/.test(route)) {
      res.setHeader("Content-Type", ({html:"text/html", css:"text/css", js:"application/javascript", svg:"image/svg+xml"})[route.split(".")[1]] + "; charset=utf-8");
      return res.end(fs.readFileSync("web/" + route));
    }
    const path = route.slice(4);
    if (!route.startsWith("api/") || !Object.hasOwn(api, path)) return res.writeHead(404).end();
    let data = "";
    for await (const chunk of req) data += chunk;
    const body = JSON.parse(data || "{}");
    calls.push({path, body});
    if (path === "orders/export") {
      res.setHeader("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet");
      return res.end(Buffer.from("PK-mock-download"));
    }
    res.setHeader("Content-Type", "application/json");
    if (path === "procurement/connect-official" && calls.filter(c => c.path === path).length === 1)
      return res.writeHead(400).end(JSON.stringify({error:"地址簿读取失败，测试重试"}));
    if (path === "procurement/source" && calls.filter(c => c.path === path).length === 1)
      return res.writeHead(400).end(JSON.stringify({error:"商品规格接口暂时不可用"}));
    res.end(JSON.stringify(api[path](body, new URL(req.url, "http://127.0.0.1").searchParams)));
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  const cli = process.env.AGENT_BROWSER_CLI || (process.platform === "win32"
    ? process.env.APPDATA + "/npm/node_modules/agent-browser/bin/agent-browser-win32-x64.exe" : "agent-browser");
  const session = "proc-test-" + process.pid;
  const run = async (...args) => (await exec(cli, ["--session", session, ...args], {timeout: 20000})).stdout;
  const act = name => run("click", '[data-act="buy-' + name + '"]');
  const wait = name => run("wait", '[data-act="buy-' + name + '"]');
  try {
    await run("open", "http://127.0.0.1:" + server.address().port + "/#orders");
    await wait("settings");
    await run("wait", '[data-act="buy-quick"]:disabled');
    await run("wait", "--text", "请先绑定 1688 买家账号");
    await act("settings");
    await run("wait", '[data-submit="buy-official"]');
    await run("fill", "#modal [name=appKey]", "1234567");
    await run("check","[data-submit=buy-official] [name=confirm]");
    for (let attempt=0; attempt<2; attempt++) {
      await run("fill","#modal [name=appSecret]","test-official-secret");
      await run("fill","#modal [name=accessToken]","test-official-token");
      await run("click","[data-submit=buy-official] button[type=submit]");
      if (attempt===0) {
        await run("wait", "--text", "地址簿读取失败，测试重试");
        assert.equal((await run("get","value","#modal [name=accessToken]")).trim(),"");
      }
    }
    await run("wait", '[data-submit="buy-address"]');
    const attempts = calls.filter(c => c.path === "procurement/connect-official");
    assert.equal(attempts.length, 2);
    assert.deepEqual(attempts[1].body, attempts[0].body);
    assert.doesNotMatch(await run("get", "html", "#modal"), /test-(key|session|secret)/);
    assert.match(await run("get", "html", "#modal"), /https:\/\/tradeconfig\.1688\.com\/foundation\/withhold_manage\.htm/);
    await run("wait", "--text", "1688 官方已启用");
    await act("check");
    await run("wait", "--text", "已确认免密签约");
    assert.equal(calls.filter(c => c.path === "procurement/sign-status").length, 1);
    await run("select", "#modal select[name=addressId]", "warehouse");
    await run("click", '[data-submit="buy-address"] button[type=submit]');
    await run("wait", "--text", "默认地址已保存");
    assert.equal(calls.find(c => c.path === "procurement/address").body.addressId, "warehouse");
    assert.equal(Number(await run("get","count","#modal [name=session], #modal [name=secret], #modal [name=key]")),0);
    assert.equal(Number(await run("get","count","[data-submit=buy-source-mode] option")),2);
    if (process.env.AOP_SHOT) await run("screenshot",process.env.AOP_SHOT);
    assert.doesNotMatch(await run("get","html","#modal"),/test-official-secret|test-official-token/);
    await run("select","[data-submit=buy-source-mode] [name=sourceMode]","cross");
    await run("click","[data-submit=buy-source-mode] button[type=submit]");
    await run("wait","--text","规格读取方式已更新");
    assert.equal(account.sourceMode,"cross");
    await run("click", "#modal .dialog-head button");
    await run("wait", "#modal [name=appSecret]", "--state", "detached");
    assert.equal(Number(await run("get", "count", "#modal [name=accessToken]")), 0);
    await act("edit");
    await wait("source");
    await run("fill", "#modal [name=url]", link+" ");
    await run("fill", "#modal [name=spec]", "蓝色 大码");
    await act("source");
    await run("wait","#buySourceHelp a");
    assert.equal((await run("get","attr","#buySourceHelp a","href")).trim(),link);
    assert.equal(calls.filter(c=>c.path==="procurement/pay").length,0);
    await act("source");
    await run("wait", '#modal select[name=specId] option[value=blue]', "--state", "attached");
    assert.equal((await run("is","visible","#buySourceHelp")).trim(),"false");
    assert.match(await run("get","text","#buySpecReference"), /蓝色 大码/);
    assert.match(await run("get","text","#buySample"),/1688 官方 · 已购商家/);
    await run("select", "#modal select[name=specId]", "blue");
    await run("fill", "#modal [name=quantity]", "2");
    await run("select", "#modal select[name=addressId]", "warehouse");
    await act("preview");
    await run("wait", "--text", "请重新打开订单核对");
    assert.equal(Number(await run("get", "count", '[data-act="buy-pay"]')), 0);
    mismatch = false;
    await run("click", "#modal .dialog-head button");
    await act("check-list");
    await run("wait","--text","已确认免密签约");
    await run("wait",'#main:not([aria-busy="true"])');
    await run("wait", '[data-act="buy-quick"]:enabled');
    await act("quick");
    await wait("pay");
    assert.equal(calls.filter(c => c.path === "procurement/save").length, 1);
    const quick = calls.filter(c => c.path === "procurement/preview").at(-1);
    assert.deepEqual(quick.body, {store:"storeA",orderId:order.order_id,quick:true,addressId:"warehouse",
      specId:"blue",spec:"蓝色 L",url:link,quantity:2,buyMode:"auto"});
    const summary = await run("get", "text", "#modal");
    for (const term of ["¥26.00", "¥22.00", "¥4.00", "示例仓库", "蓝色 L", "9876543210123456789"]) {
      assert.ok(summary.includes(term), term + " missing in " + summary);
    }
    assert.equal(record.specId, "blue");
    assert.equal(record.quantity, 2);
    assert.equal(calls.find(c => c.path === "procurement/preview").body.addressId, "warehouse");
    assert.equal(calls.filter(c => c.path === "procurement/pay").length, 0);
    await run("eval", `const pay=document.querySelector('[data-act="buy-pay"]'); pay.click(); pay.click()`);
    await run("wait", "--text", "请核对订单");
    assert.equal(await run("get", "count", '[data-act="buy-pay"]').then(Number), 0);
    assert.equal(await run("get", "count", '[data-act="buy-preview"]').then(Number), 0);
    const payments = calls.filter(c => c.path === "procurement/pay");
    assert.equal(payments.length, 1);
    assert.deepEqual(payments[0].body, {store: "storeA", orderId: order.order_id, previewId: "p-test",
      confirm: true, total: "26.00", flow:"general"});
    await run("click", '#modal [data-act="buy-refresh"]');
    await run("wait", "#buyDialog .pill.good");
    await run("wait", '#main:not([aria-busy="true"])');
    assert.equal(calls.filter(c => c.path === "procurement/pay").length, 1);
    assert.equal(calls.filter(c => c.path === "procurement/refresh").length, 1);
    assert.equal(calls.filter(c => c.path === "procurement/preview").length, 2);
    await run("click", "#modal .dialog-head button");
    const original = {...record,status:"closed",canRetryPayment:true,revision:8,canPay:false,number:"8123456789012345678"};
    record = original;
    api["procurement/retry-preview"] = () => ({...preview,previewId:"reprice",number:original.number,
      retryOf:original.number,retryRevision:8,duplicateClose:true,goods:"22.00",freight:"5.00",total:"27.00"});
    api["procurement/retry-pay"] = () => record = {...original,canRetryPayment:false,status:"paid",
      total:"27.00",freight:"5.00",history:[{...original,paidAmount:"0.00"}],number:"9123456789012345678"};
    const retries = verb => calls.filter(c=>c.path==="procurement/retry-"+verb);
    await run("reload");
    await wait("retry");
    await act("retry");
    await run("wait","--text","确认重新支付");
    await run("wait",'[data-act="buy-pay"]:disabled');
    assert.match(await run("get","text","#modal"),/已关闭.*重复下单.*原单应付合计.*26.00.*新单应付合计.*27.00/s);
    assert.equal(retries("pay").length,0);
    if (process.env.RETRY_SCREENSHOT) await run("screenshot",process.env.RETRY_SCREENSHOT);
    await act("back");
    await wait("retry-detail");
    assert.equal(record.number,original.number);
    await act("retry-detail");
    await run("wait","[name=retryChecked]");
    await run("check","[name=retryChecked]");
    await run("wait",'[data-act="buy-pay"]:enabled');
    assert.equal(retries("preview").length,2);
    assert.deepEqual(retries("preview")[1].body,{store:"storeA",orderId:order.order_id,
      number:original.number,revision:8});
    await run("eval", `const confirmNew=document.querySelector('[data-act="buy-pay"]');confirmNew.click();confirmNew.click()`);
    await run("wait","--text","9123456789012345678");
    assert.equal(retries("pay").length,1);
    assert.deepEqual(retries("pay")[0].body,{store:"storeA",orderId:order.order_id,
      previewId:"reprice",confirm:true,total:"27.00",flow:"general",
      retryOf:original.number,retryRevision:8,notBought:true});
    assert.match(await run("get","text","#modal .buy-history summary"), /已关闭未付款.*0.00.*8123456789012345678/);
    assert.doesNotMatch(await run("get","text","#modal"),/已全额退款/);
    await run("click","#modal .dialog-head button");
    record = {...original,number:"1234567890123456789",canRetryPayment:false};
    record = {...record, status:"refunded", spec:"红色 M", specId:"red", canRepurchase:true, revision:12};
    await run("reload");
    await wait("repurchase");
    await act("repurchase");
    await wait("repurchase-confirm");
    await act("repurchase-confirm");
    await run("wait","--text","请先确认尚未另行采购");
    assert.equal(calls.filter(c => c.path === "procurement/repurchase").length, 0);
    await run("check","#modal [name=notBought]");
    await act("repurchase-confirm");
    await wait("source");
    assert.deepEqual(calls.filter(c=>c.path === "procurement/repurchase").map(c=>c.body),
      [{store:"storeA", orderId:order.order_id, number:"1234567890123456789", revision:12, confirm:true}]);
    assert.match(await run("get","text","#modal .buy-history summary"),/已全额退款.*1234567890123456789/);
    await run("click","#modal .buy-history summary");
    assert.match(await run("get","text","#modal .buy-history"), /红色 M/);
    await run("click","#modal .buy-history summary");
    await act("preview");
    await run("wait","--text","请先读取 1688 商品并选择具体规格");
    await act("source");
    await run("wait", "#modal select[name=specId]");
    assert.equal((await run("get","value","#modal select[name=specId]")).trim(),"");
    await run("select", "#modal select[name=specId]", "blue");
    await run("fill", "#modal [name=quantity]", "2");
    if (process.env.REBUY_SCREENSHOT) await run("screenshot",process.env.REBUY_SCREENSHOT);
    await act("preview");
    await wait("pay");
    assert.match(await run("get","text","#modal"), /蓝色 L.*确认采购并免密支付/s);
    assert.equal(calls.filter(c => c.path === "procurement/pay").length, 1);
    await run("click","#modal .dialog-head button");
    const ready = {...purchase,spec:"蓝色 L",specId:"blue",quantity:2,remember:true,batchReady:true};
    batchRows = [101,102,103,104,105,106].map(id => ({...order,order_id:String(id),
      purchase:id === 105 ? {...ready,remember:false,batchReady:false} :
        id === 106 ? {...ready,reason:"已有采购成本记录",canPay:false} : ready}));
    const batchCalls = action => calls.filter(c => c.path === "procurement/batch-"+action).map(c=>c.body);
    await run("reload");
    await wait("batch");
    assert.equal(Number(await run("get","count",".buy-pick:disabled")),2);
    await run("wait",'[data-act="buy-batch"]:disabled');
    await run("click",'[data-change="buy-all"]');
    await run("wait","--text","已选 4 笔");
    await act("batch");
    await wait("batch-pay");
    assert.equal(batchCalls("confirm").length,0);
    assert.equal(batchCalls("pay").length,0);
    assert.equal(batchCalls("preview").length,4);
    assert.match(await run("get","text","#batchDialog"), /1 笔核价失败/);
    assert.match(await run("get","text","#batchDialog"), /一件代发/);
    await run("wait","--text","确认 3 笔并免密支付 ¥78.00");
    await run("click",'[data-change="buy-include"][data-index="1"]');
    await run("wait","--text","确认 2 笔并免密支付 ¥52.00");
    assert.match(await run("get","text","#batchDialog"), /运费 ¥8.00/);
    await run("eval", `const batch=document.querySelector('[data-act="buy-batch-pay"]'); batch.click(); batch.click()`);
    await run("wait","--text","已核实实付 ¥52.00");
    assert.equal(batchCalls("confirm").length,1);
    assert.equal(batchCalls("confirm")[0].total,"52.00");
    assert.equal(batchCalls("confirm")[0].addressId,"warehouse");
    assert.deepEqual(batchCalls("confirm")[0].items.map(x=>x.orderId),["101","103"]);
    assert.deepEqual(batchCalls("confirm")[0].items.map(x=>x.flow),["general","saleproxy"]);
    assert.deepEqual(batchCalls("pay").map(x=>x.flow),["general","saleproxy"]);
    assert.deepEqual(batchCalls("pay").map(x=>x.orderId),["101","103"]);
    assert.ok(batchCalls("pay").every(x=>x.confirm && x.batchId==="test-run" && x.total==="26.00"));
    await run("click", "#modal .dialog-head button");
    interruptBatch = true;
    await run("wait",'[data-act="buy-batch"]:disabled');
    await run("click",'[data-change="buy-all"]');
    await act("batch");
    await wait("batch-pay");
    await act("batch-pay");
    await run("wait","--text","已停止，未提交");
    assert.equal(batchCalls("pay").length,3);
    await run("click","#modal .dialog-head button");
    const regularOrders=api.orders;
    const closeRows = [201,202,203,204,205].map((id,i) => ({...order,order_id:String(id),
      article:"DPX-"+id,warehouse_name:"合肥仓库",is_canceled:id===204?1:0,
      purchase:id===205 ? ready : {...original,revision:id,number:"5100000000000000"+id,
        canRetryPayment:id!==204,remember:false,flow:i===1?"saleproxy":"general"}}));
    api.orders=(_,params)=>{
      const items=params.get("status")==="可批量重新支付"?closeRows.slice(0,3):closeRows;
      return {items,total:items.length,procurement:account};
    };
    api["procurement/batch-retry-preview"]=b=>({...preview,number:b.number,previewId:"closed-"+b.orderId,
      retryOf:b.orderId==="203"?"mismatch":b.number,retryRevision:b.revision,
      addressId:b.orderId==="201"?"home":"warehouse",addressLabel:b.orderId==="201"?"示例上海地址":"示例广州地址",
      flow:b.orderId==="202"?"saleproxy":"general",duplicateClose:b.orderId==="202"});
    api["procurement/batch-retry-confirm"]=b=>({count:b.items.length,total:b.total,batchId:"retry-ticket"});
    let unknownPayment=false;
    api["procurement/batch-retry-pay"]=b=>unknownPayment ? {status:"unknown",error:"尚未核实扣款"} :
      {status:"paid",number:"NEW"+b.orderId,total:b.total};
    const retryCalls = action=>batchCalls("retry-"+action);
    await run("reload");
    await wait("batch-retry");
    await run("wait",'[data-act=buy-batch-retry]:disabled');
    await run("check","[data-change=buy-all]");
    assert.equal(Number(await run("get","count",".buy-pick[data-kind=new]:checked")),1);
    assert.equal(Number(await run("get","count",".buy-pick[data-kind=retry]:checked")),0);
    await run("uncheck","[data-change=buy-all]");
    await run("check","[data-change=buy-retry-all]");
    await run("wait","--text","已选 3 笔");
    assert.equal(Number(await run("get","count",".buy-pick[data-kind=new]:checked")),0);
    assert.equal(Number(await run("get","count",".buy-pick[data-kind=retry]:disabled")),1);
    await run("select","select[name=status]","可批量重新支付");
    await run("wait",'[data-act=buy-batch]',"--state","detached");
    await run("wait",'[data-act=buy-batch-retry]:disabled');
    await run("check","[data-change=buy-retry-all]");
    if (process.env.BATCH_RETRY_LIST) {
      await run("set","viewport","1500","990");
      await run("screenshot",process.env.BATCH_RETRY_LIST);
    }
    await act("batch-retry");
    await run("wait","--text","确认新建 1 笔并免密支付 ¥26.00");
    await run("wait","[name=batchRetryChecked]");
    assert.equal(retryCalls("preview").length,3);
    assert.equal(retryCalls("pay").length,0);
    assert.equal(retryCalls("confirm").length,0);
    assert.equal(Number(await run("get","count",'[data-change=buy-include]:checked')),1);
    const reviewText = await run("get","text","#batchDialog");
    for (const word of ["1 笔核价失败","重复下单","示例上海地址","示例广州地址","一件代发","关闭原单"])
      assert.ok(reviewText.includes(word),word);
    if (process.env.BATCH_RETRY_CONFIRM) await run("screenshot",process.env.BATCH_RETRY_CONFIRM);
    await run("check","[name=batchRetryChecked]");
    await run("wait",'[data-act=buy-batch-pay]:enabled');
    await run("check",'[data-change=buy-include][data-index="1"]');
    await run("wait","--text","确认新建 2 笔并免密支付 ¥52.00");
    await run("wait",'[data-act=buy-batch-pay]:disabled');
    await run("check","[name=batchRetryChecked]");
    await run("eval", `const retryBtn=document.querySelector('[data-act="buy-batch-pay"]');retryBtn.click();retryBtn.click()`);
    await run("wait","--text","已核实实付 ¥52.00");
    assert.equal(retryCalls("confirm").length,1);
    assert.equal(retryCalls("confirm")[0].notBought,true);
    assert.equal(retryCalls("confirm")[0].total,"52.00");
    assert.deepEqual(retryCalls("confirm")[0].items.map(x=>x.confirmDuplicate),[false,true]);
    assert.deepEqual(retryCalls("pay").map(x=>x.orderId),["201","202"]);
    assert.deepEqual(retryCalls("pay").map(x=>x.addressId),["home","warehouse"]);
    assert.ok(retryCalls("pay").every(x=>x.batchId==="retry-ticket" && x.retryOf==="5100000000000000"+x.orderId &&
      x.retryRevision===Number(x.orderId) && x.notBought && x.confirm));
    assert.equal(batchCalls("pay").length,3);
    await run("click","#modal .dialog-head button");
    unknownPayment=true;
    await run("wait",'[data-act=buy-batch-retry]:disabled');
    await run("check","[data-change=buy-retry-all]");
    await act("batch-retry");
    await run("wait","[name=batchRetryChecked]");
    await run("check",'[data-change=buy-include][data-index="1"]');
    await run("check","[name=batchRetryChecked]");
    await act("batch-pay");
    await run("wait","--text","已停止，未提交");
    assert.equal(retryCalls("pay").length,3);
    await run("click","#modal .dialog-head button");
    api.orders=regularOrders;
    batchRows = null;
    record = {...purchase,remember:true,batchReady:true};
    const beforePdd = calls.length;
    await run("reload");
    await wait("edit");
    await act("edit");
    await run("wait","#buyUrl");
    await run("fill","#buyUrl",pdd);
    await run("wait","#buyPdd");
    assert.equal((await run("get","attr","#buyPdd","href")).trim(),pdd);
    for (const el of ["[name=addressId]","[name=remember]","[name=buyMode]",'[data-act="buy-preview"]','[data-act="buy-source"]'])
      assert.match(await run("is","visible","#modal "+el),/false/);
    await run("fill","#modal [name=spec]","白色");
    if (process.env.FBS_PDD_SCREENSHOT) await run("screenshot",process.env.FBS_PDD_SCREENSHOT);
    await run("click",'[data-submit="buy-save"] button[type=submit]');
    await run("wait",'.buy-strip a[href*="yangkeduo"]');
    assert.equal(record.specId,"");
    assert.equal(record.remember,false);
    assert.equal(record.spec,"白色");
    assert.equal((await run("get","attr",'.buy-strip a[href*="yangkeduo"]',"href")).trim(),pdd);
    assert.equal(Number(await run("get","count",'[data-act="buy-quick"],.buy-pick:enabled')),0);
    await act("edit");
    await run("wait","#buyUrl");
    await run("fill","#buyUrl",link);
    await wait("source");
    await run("wait",'[data-act="buy-preview"]:enabled');
    await run("click","#modal .dialog-head button");
    assert.deepEqual(calls.slice(beforePdd).filter(c=>c.path.startsWith("procurement/") && c.path!=="procurement/settings")
      .map(c=>c.path),["procurement/save"]);
    record = {...purchase,buyMode:"auto"};
    api["procurement/source"] = () => ({title:"示例商品",offerId:"12345678",minOrder:2,
      specs:[{spec:"红色 M",specId:"red",stock:23}]});
    const shipQuote = () => ({...preview,...record,quantity:1,goods:"2.10",freight:"1.90",total:"4.00",flow:"saleproxy"});
    api["procurement/preview"] = shipQuote;
    await run("reload");
    await wait("edit");
    await act("edit");
    await wait("source");
    await act("source");
    await run("wait","--text","普通批发参考起批量 2 件");
    assert.equal((await run("get","value","[name=buyMode]")).trim(),"auto");
    if (process.env.SHIP_EDITOR) await run("screenshot",process.env.SHIP_EDITOR);
    await act("preview");
    await wait("pay");
    assert.match(await run("get","text","#modal"),/未达到批发起批要求.*一件代发.*红色 M × 1.*¥2.10.*¥1.90.*¥4.00/s);
    if (process.env.SHIP_PREVIEW) await run("screenshot",process.env.SHIP_PREVIEW);
    await act("back");
    await run("wait","[name=buyMode]");
    await run("select","[name=buyMode]","saleproxy");
    await run("check","[name=remember]");
    api["procurement/preview"] = () => ({...shipQuote(),flow:"general"});
    await act("preview");
    await run("wait","--text","下单方式发生变化");
    assert.equal(Number(await run("get","count","[data-act=buy-pay]")),0);
    assert.equal(record.buyMode,"saleproxy");
    assert.equal(record.quantity,1);
    api["procurement/preview"] = shipQuote;
    await act("preview");
    await wait("pay");
    assert.equal(calls.filter(c=>c.path==="procurement/preview").at(-1).body.buyMode,"saleproxy");
    assert.equal(calls.filter(c=>c.path==="procurement/pay").length,1);
    await run("click","#modal .dialog-head button");
    record = {...purchase, quantity:2};
    const variants = [{specId:"red",spec:"红色 M",stock:10,price:"11.00"},
      {specId:"blue",spec:"蓝色 L",stock:3,price:"12.00"},
      {specId:"white",spec:"白色 L",stock:0,price:"12.00"},
      ...["灰色","黑色","黄色","橙色","紫色"].map((color,i) =>
        ({specId:"spec"+i,spec:color+" M",stock:i+1,price:"10.00"}))];
    api["procurement/source"] = () => ({title:"纯棉圆领短袖",offerId:"12345678",specs:variants});
    const multiQuote = () => ({...preview, ...record, flow:"saleproxy",total:"62.00",goods:"58.00",freight:"4.00"});
    api["procurement/preview"] = multiQuote;
    await run("reload");
    await wait("edit");
    await act("edit");
    await wait("multi");
    await act("multi");
    await run("wait","--text","已选 1 种 / 2 件");
    assert.equal(Number(await run("get","count",'[value=white].buy-variant-check:disabled')),1);
    await run("fill",".buy-variant-tools [type=search]","蓝色");
    await run("check",".buy-variant-check[value=blue]");
    const blueQty = ".buy-variant:has([value=blue]) .buy-variant-qty";
    await run("fill",blueQty,"4");
    await act("preview");
    await run("wait","--text","可售库存和采购数量");
    await run("fill",blueQty,"3");
    await run("wait","--text","已隐藏 1 种");
    await run("fill",".buy-variant-tools [type=search]","");
    await run("check",".buy-variant-only");
    await run("wait","--text","已选 2 种 / 5 件");
    await run("check","#modal [name=remember]");
    if (process.env.MULTISKU_SCREENSHOT) await run("screenshot",process.env.MULTISKU_SCREENSHOT);
    await act("preview");
    await wait("pay");
    assert.deepEqual(record.lines,[{specId:"red",spec:"红色 M",quantity:2},{specId:"blue",spec:"蓝色 L",quantity:3}]);
    assert.equal(record.quantity,5);
    assert.equal(record.specId,"");
    assert.equal(record.remember,true);
    assert.match(await run("get","text","#modal"), /红色 M\s*× 2.*蓝色 L\s*× 3.*2 种规格，5 件.*¥62.00/s);
    assert.equal(calls.filter(c=>c.path==="procurement/pay").length,1);
    if (process.env.MULTISKU_QUOTE) await run("screenshot",process.env.MULTISKU_QUOTE);
    await act("back");
    await run("wait","--text","已选 2 种 / 5 件");
    await act("source");
    await run("wait",".buy-variant-only");
    assert.equal(Number(await run("get","count",".buy-variant-check:checked")),2);
    await run("click","#modal .dialog-head button");
    await run("wait",'[data-act="buy-quick"]:enabled');
    api["procurement/preview"] = () => ({...multiQuote(),lines:record.lines.map((v,i)=>({...v,quantity:i?2:3}))});
    await act("quick");
    await run("wait","--text","请重新打开订单核对");
    assert.deepEqual(calls.filter(c=>c.path==="procurement/preview").at(-1).body.lines,record.lines);
    assert.equal(Number(await run("get","count",'[data-act="buy-pay"]')),0);
    await run("click","#modal .dialog-head button");
    api["procurement/preview"] = multiQuote;
    await act("quick");
    await wait("pay");
    await act("pay");
    await run("wait","--text","请核对订单");
    assert.equal(calls.filter(c=>c.path==="procurement/pay").length,2);
    assert.equal(calls.filter(c=>c.path==="procurement/pay").at(-1).body.flow,"saleproxy");
    assert.match(await run("get","text","#modal"), /2 种规格，5 件/);
    await run("click","#modal .dialog-head button");
    record = {...record, status:"draft",number:"",error:"",canPay:true,canRefresh:false};
    await run("reload");
    await wait("edit");
    await act("edit");
    await run("wait",".buy-variant-check[value=red]");
    variants[1].stock = 0;
    await act("source");
    await run("wait","--text","有已下架或售罄的规格");
    assert.equal(Number(await run("get","count",".buy-variant-check:checked")),2);
    await run("uncheck",".buy-variant-check[value=blue]");
    await run("wait","--text","已选 1 种 / 2 件");
    await act("single");
    await run("wait","select[name=specId]");
    assert.equal((await run("get","value","#modal select[name=specId]")).trim(),"red");
    assert.equal((await run("get","value","#modal input[name=quantity]")).trim(),"2");
    await act("multi");
    await run("wait",".buy-variant-check[value=red]:checked");
    await run("fill","#buyUrl",pdd);
    await run("wait","#buyPdd");
    assert.equal(Number(await run("get","count",".buy-variant-check")),0);
    assert.match(await run("is","visible",'[data-act="buy-multi"]'),/false/);
    await run("click","#modal .dialog-head button");
    user.role = "staff";
    user.permissions = ["orders"];
    record = {...purchase};
    await run("reload");
    await wait("edit");
    await act("edit");
    await wait("source");
    assert.equal(Number(await run("get", "count", '[data-act="buy-preview"]')), 0);
    assert.equal(Number(await run("get", "count", '[data-act="buy-settings"]')), 0);
    assert.equal(Number(await run("get", "count", '.buy-pick, [data-act="buy-batch"]')), 0);
    assert.equal(Number(await run("get", "count", "#modal [name=addressId]")), 0);
    assert.equal(Number(await run("get", "count", ".order-subjects")), 0);
    user.role = "admin";
    api.init = () => ({user, settings:{threshold:25}, agents:[{id:3,displayName:"西安"},{id:4,displayName:"河北"}],
      stores:[{id:"storeA",name:"示例店",owner_agent_id:null},{id:"storeB",name:"示例代理店",owner_agent_id:3}]});
    const samples = [
      [null, "合肥DPX 130", "主店"], [3, "uni-示例代理店", "西安一店"], [4, "", "河北一店"],
    ].map(([owner_agent_id,warehouse_name,store_name], i) => ({
      ...order, order_id: String(12001 + i), store_id:"store" + "ABC"[i],store_name,owner_agent_id,
      warehouse_id:String(1254000+i),warehouse_name,created_at:"2026-12-18T10:15:00+08:00",
      seller_price:100, cost:"19.20",order_amount:105,currency:"CNY",warning:"正常",ratio:19.2,
      ...(i === 1 ? {cost:null, using_catalog_cost:true, catalog_cost:"19.20"} : {}),
      profit:{amount:["41.40","60.80","-3.20"][i],label:i===1?"预计利润（未减运费）":"预计利润",
        rate:"20",commission:"20.00",shipping:["19.40",null,"64.00"][i],
        rateSource:i===1?"WB 中国站类目基础费率":"同店同货号账单",
        shippingSource:i===1?"":"同店同货号账单",shippingDay:i===1?"":"2026-12-10"},
      purchase:{...purchase,canPay:!i,canEdit:!i,...(i===1?{url:pdd,specId:""}:{})}
    }));
    let currentQuery;
    api.orders = (_,q) => {
      currentQuery=q;
      const picked=q.get("agentIds")?.split(",");
      const items=samples.filter(o=>(!picked || picked.includes(String(o.owner_agent_id || "main")))
        && (!q.get("store") || q.get("store")===o.store_id));
      return {items,total:picked?.length===2?52:items.length,procurement:account};
    };
    await run("reload");
    await run("wait", ".order-subjects");
    await run("wait", "--text", "合肥仓库");
    const beijing = d=>new Date(Date.now() + 8*3600000+d*86400000).toISOString().slice(0,10);
    await run("click",'[data-act=proc-track]');
    await run("wait","--text","本次可拉取 2 笔");
    assert.equal(calls.filter(c=>c.path==="orders/tracking").length,0);
    await run("select","[name=paidPeriod]","yesterday");
    await run("wait","--text","本次可拉取 1 笔");
    await run("check","[name=includeTracked]");
    await run("wait","--text","本次可拉取 2 笔");
    if (process.env.TRACK_SCREENSHOT) await run("screenshot",process.env.TRACK_SCREENSHOT);
    await run("click",'[data-submit=proc-track-run] [type=submit]');
    await run("wait","--text","新增快递单号 1 个");
    const tasks=calls.filter(c=>c.path==="orders/tracking");
    assert.equal(tasks.length,1);
    assert.equal(tasks[0].body.paidFrom,beijing(-1));
    assert.equal(tasks[0].body.paidTo,beijing(-1));
    assert.equal(tasks[0].body.includeTracked,true);
    await run("wait",'#main:not([aria-busy="true"])');
    assert.match(await run("get","text",".fbs-orders"), /出库仓库.*合肥仓库.*合肥DPX 130.*UNI仓库.*仓库 #1254002/s);
    assert.match(await run("get","text",".fbs-orders"), /预计利润.*41\.40.*运费 ¥19\.40.*60\.80.*未减运费.*-3\.20/s);
    assert.equal(Number(await run("get","count",".order-profit.loss")),1);
    assert.equal(Number(await run("get","count",".order-cost-preset")),1);
    await run("click",".order-profit:has(.missing-fee)");
    await run("wait","--text","预计利润明细");
    assert.match(await run("get","text","#modal"), /预填采购成本.*含国内快递费.*19\.20/s);
    assert.match(await run("get","text","#modal"),/WB 佣金（20%）.*WB 中国站类目基础费率.*未扣除.*预计利润（未减运费）.*60\.80/s);
    if (process.env.PROFIT_SHOT) await run("screenshot",process.env.PROFIT_SHOT+".detail.png");
    await run("click",'#modal [data-act="close"]');
    assert.equal(Number(await run("get","count","#modal[open]")),0);
    if (process.env.PROFIT_SHOT) {
      await run("wait",3200);
      await run("screenshot",process.env.PROFIT_SHOT+".png");
    }
    if (process.env.FBS_TEST_SCREENSHOT) await run("screenshot",process.env.FBS_TEST_SCREENSHOT);
    const pick = async id => {
      await run("click", '[data-subject="'+id+'"]');
      await run("wait",'[data-subject="'+id+'"][aria-pressed=true]');
    };
    await pick("3");
    assert.equal(Number(await run("get","count","[data-act=proc-track]")),0);
    assert.equal(currentQuery.get("agentIds"), "3");
    assert.doesNotMatch(await run("get","text",".fbs-orders"), /主店|河北一店/);
    assert.equal(Number(await run("get","count",'[data-act="buy-batch"]')),0);
    await pick("4");
    assert.equal(currentQuery.get("agentIds"), "3,4");
    await run("select",'select[name=period]',"7");
    await run("wait","--text",beijing(-6)+" 至 "+beijing(0));
    assert.equal(currentQuery.get("startDate"),beijing(-6));
    assert.equal(currentQuery.get("endDate"),beijing(0));
    await run("select",'select[name=period]',"custom");
    await run("fill",'[name=startDate]',"2026-12-18T09:10");
    await run("fill",'[name=endDate]',"2026-12-18T09:09");
    await run("click",'[data-submit=proc-search] button[type=submit]');
    await run("wait","--text","下单开始时间不能晚于结束时间");
    assert.equal(currentQuery.get("startDate"),beijing(-6));
    await run("fill",'[name=endDate]',"2026-12-18T18:30");
    await run("click",'[data-submit=proc-search] button[type=submit]');
    await run("wait","--text","2026-12-18 09:10 至 2026-12-18 18:30");
    assert.equal(currentQuery.get("offset"),"0");
    if (process.env.FBS_TEST_SCREENSHOT) {
      await run("wait",".toast.error","--state","detached");
      await run("screenshot",process.env.FBS_TEST_SCREENSHOT);
    }
    await run("click",'[data-act="proc-next"]');
    await run("wait", "--text","51–52 / 52");
    assert.equal(currentQuery.get("offset"),"50");
    assert.equal(currentQuery.get("agentIds"),"3,4");
    await run("click","[data-act=proc-export]");
    await run("wait",".order-export");
    await run("click","[data-preset=none]");
    await run("wait",".order-export button[type=submit]:disabled");
    await run("click","[data-preset=logistics]");
    await run("check","[name=shipmentDate]");
    await run("wait",".order-export button[type=submit]:enabled");
    assert.match(await run("get","text",".order-export"),/全部筛选结果（52 笔）/);
    if (process.env.EXPORT_SCREENSHOT) await run("screenshot",process.env.EXPORT_SCREENSHOT);
    await run("click","[data-preset=none]");
    await run("check",'[name=column][value=order_id]');
    await run("check",'[name=column][value=tracking]');
    await run("eval","window.fbsFile='';HTMLAnchorElement.prototype.click=function(){window.fbsFile=this.download;}");
    await run("click",".order-export button[type=submit]");
    await run("wait","--text","Excel 已生成");
    assert.match(await run("eval","window.fbsFile"),/FBS订单-.*xlsx/);
    const download = calls.filter(c=>c.path==="orders/export").at(-1).body;
    assert.equal(download.scope,"matches");
    assert.equal(download.cancelMode,"hide");
    assert.equal(download.shipmentDate,beijing(-1));
    assert.equal(download.agentIds,"3,4");
    assert.equal(download.startDate,"2026-12-18T09:10");
    assert.deepEqual(download.columns,["order_id","tracking"]);
    await run("click","[data-act=proc-export]");
    await run("wait",".order-export");
    assert.equal(Number(await run("get","count","[name=column]:checked")),2);
    await run("select","[name=scope]","page");
    await run("click",".order-export button[type=submit]");
    await run("wait",".order-export","--state","detached");
    const onePage=calls.filter(c=>c.path==="orders/export").at(-1).body;
    assert.equal(onePage.scope,"page");
    assert.equal(onePage.shipmentDate,undefined);
    assert.equal(onePage.offset,"50");
    assert.equal(onePage.pageSize,"50");
    assert.equal(currentQuery.get("startDate"),"2026-12-18T09:10");
    assert.equal(currentQuery.get("endDate"),"2026-12-18T18:30");
    await run("click",'[data-act="proc-clear"]');
    await run("wait", '[data-subject=""][aria-pressed=true]');
    assert.equal(currentQuery.has("agentIds"),false);
    assert.equal(currentQuery.has("startDate") || currentQuery.has("endDate"),false);
    assert.equal(currentQuery.get("offset"),"0");
    await pick("main");
    assert.equal(currentQuery.get("agentIds"),"main");
    await run("select", "#shop", "storeB");
    await run("wait", '[data-act="proc-all-stores"]');
    assert.equal(currentQuery.get("store"),"storeB");
    assert.equal(currentQuery.has("agentIds"),false);
    await run("click", '[data-act="proc-all-stores"]');
    await run("wait", '[data-subject=""][aria-pressed=true]');
    assert.equal(currentQuery.has("store"),false);
    const rows = Array.from({length:67}, (_,i) => {
      const stopped = [1,3,5].includes(i);
      return {...samples[0], order_id:String(7101000+i),article:"DPX-"+(1001+i), is_canceled:stopped?1:0,
        warning:stopped?"已取消":"正常", purchase:{...purchase,remember:true,batchReady:true,
          ...(i===3?{number:"765432109876543210",status:"unpaid",canRefresh:true}:{}),
          ...(i===5?{status:"refunded",canRepurchase:true}:{}),
        }};
    });
    api.orders = (_,q) => {
      currentQuery=q;
      const mode=q.get("cancelMode"), size=Number(q.get("pageSize")), start=Number(q.get("offset"));
      const filtered=rows.filter(x=>mode==="all" || (mode==="only")===Boolean(x.is_canceled));
      return {items:filtered.slice(start,start+size),total:filtered.length,procurement:account};
    };
    await run("reload");
    await run("wait","--text","1–50 / 64");
    assert.equal(currentQuery.get("cancelMode"),"hide");
    const mode = async value=>{
      await run("click",'[data-mode="'+value+'"]');
      await run("wait",'[data-mode="'+value+'"][aria-pressed="true"]');
    };
    await run("select","select[name=pageSize]","20");
    await run("wait","--text","1–20 / 64");
    await run("click","[data-act=proc-next]");
    await run("wait","--text","21–40 / 64");
    await run("select","select[name=pageSize]","custom");
    await run("fill","input[name=customSize]","17");
    await run("click","[data-submit=proc-page-size] button[type=submit]");
    await run("wait","--text","1–17 / 64");
    await run("reload");
    await run("wait","--text","1–17 / 64");
    assert.equal(currentQuery.get("pageSize"),"17");
    await mode("all");
    await run("wait","--text","1–17 / 67");
    assert.equal(Number(await run("get","count","tr.order-canceled")),6);
    assert.equal(Number(await run("get","count","tr.order-canceled .buy-pick:enabled")),0);
    assert.equal(Number(await run("get","count","tr.order-canceled [data-act=buy-quick],tr.order-canceled [data-act=buy-repurchase]")),0);
    if (process.env.FBS_CANCEL_SCREENSHOT) {
      await run("set","viewport","1520","1000");
      await run("screenshot",process.env.FBS_CANCEL_SCREENSHOT);
    }
    await run("click","tr.buy-row.order-canceled:nth-child(4) [data-act=buy-edit]");
    await run("wait",".order-stop-notice");
    assert.equal(Number(await run("get","count","#buyDialog [data-act=buy-preview],#buyDialog [data-act=buy-again],#buyUrl")),0);
    await run("click","#modal .dialog-head button");
    await mode("only");
    await run("wait","--text","1–3 / 3");
    assert.equal(Number(await run("get","count",".buy-batch-bar")),0);
    await run("click","[data-act=proc-export]");
    await run("wait",".order-export");
    await run("click",".order-export button[type=submit]");
    await run("wait",".order-export","--state","detached");
    const cancelDownload=calls.filter(c=>c.path==="orders/export").at(-1).body;
    assert.equal(cancelDownload.cancelMode,"only");
    assert.equal(cancelDownload.pageSize,"17");
    await run("click","[data-act=proc-clear]");
    await run("wait","--text","1–17 / 64");
    await run("select","select[name=pageSize]","100");
    await run("wait","--text","1–64 / 64");
    await run("click","[data-change=buy-all]");
    assert.equal(Number(await run("get","count",".buy-pick:checked")),50);
    assert.equal(calls.filter(c=>c.path==="procurement/pay").length,2);
    api.orders=(_,q)=>{
      currentQuery=q;
      const sheetReview={group:"old",month:"2026-12",row:380,fields:[
        {label:"采购链接",sheet:"1688 商品 12345678",local:"1688 商品 87654321"},
        {label:"采购规格",sheet:"图片规格",local:"颜色:蓝色 / 尺码:L"}]};
      const item={...rows[0],purchase:{...purchase,sheetReview,reason:"已有采购成本记录"}};
      return {items:[item],total:1,procurement:account};
    };
    await run("select","select[name=status]","飞书待核对");
    await wait("review");
    assert.equal(currentQuery.get("status"),"飞书待核对");
    await act("review");
    await run("wait",".order-review-grid");
    assert.match(await run("get","text",".order-review"),/老店铺采购表.*380.*飞书原值.*图片规格.*蓝色/s);
    if (process.env.REVIEW_SCREENSHOT) await run("screenshot",process.env.REVIEW_SCREENSHOT);
    await run("click","#modal .dialog-head button");
    await run("click","[data-act=proc-export]");
    await run("wait","[data-preset=review]");
    await run("click","[data-preset=review]");
    assert.equal(Number(await run("get","count",'[name=column][value^=review_]:checked')),4);
    await run("click",".order-export button[type=submit]");
    await run("wait",".order-export","--state","detached");
    const reviewExport=calls.filter(c=>c.path==="orders/export").at(-1).body;
    assert.equal(reviewExport.status,"飞书待核对");
    assert.ok(reviewExport.columns.includes("review_sheet") && reviewExport.columns.includes("review_local"));
  } catch (error) {
    if (process.env.MULTISKU_SCREENSHOT) await run("screenshot",process.env.MULTISKU_SCREENSHOT+".error.png").catch(()=>{});
    throw error;
  } finally {
    await run("close").catch(() => {});
    server.close();
  }
}

unit().then(() => process.argv.includes("--browser") && browser())
  .then(() => console.log("采购页面测试通过（全部使用模拟接口）"))
  .catch(err => {console.error(err); process.exitCode = 1;});
