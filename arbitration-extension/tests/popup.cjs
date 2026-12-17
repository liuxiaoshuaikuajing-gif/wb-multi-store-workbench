const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const dir = path.join(__dirname, "..");
const html = readFileSync(path.join(dir, "popup.html"), "utf8");
const script = new vm.Script(readFileSync(path.join(dir, "popup.js"), "utf8"));
const shops = [
  { id: "wb-1", name: "Home", canWithdraw: true },
  { id: "wb-2", name: "Home Plus", canWithdraw: true },
];
const pending = { store: "wb-1", claim: "10001", phase: "manual_processing", detail: "" };
const ready = {
  ...pending, phase: "manual_pdf", attempt: "abc123",
  pdfUrl: "/api/arbitration/proof?store=wb-1&claimId=10001&attemptId=abc123",
};

function popup(handler = () => pending) {
  class Element {
    constructor() {
      this.events = {};
      this.value = "";
    }
    addEventListener(event, callback) { this.events[event] = callback; }
    dispatch(event) { return this.events[event](); }
    replaceChildren(...options) { this.value = options[0].value; this.options = options; }
  }
  class Option {
    constructor(text, value) { this.text = text; this.value = value; }
  }
  const document = new Element();
  const els = Object.fromEntries([...html.matchAll(/ id="(\w+)"/g)].map((m) => [m[1], new Element()]));
  document.getElementById = (id) => { assert.ok(els[id], "popup.html missing " + id); return els[id]; };
  const calls = [];
  const downloads = [];
  const timers = new Map();
  let nextTimer = 0;
  const storage = {
    get: async () => ({ wbArbToken: "wba_example" }), remove: async () => {}, set: async () => {},
  };
  const fetch = async (input, options) => {
    const url = new URL(input);
    const body = options.body ? JSON.parse(options.body) : undefined;
    calls.push({ url, options, body });
    const data = url.pathname.endsWith("/status") ? { stores: shops } : await handler(url, body);
    if (data instanceof Response) return data;
    return Response.json(data);
  };
  script.runInNewContext({
    document, Option, URL, URLSearchParams, fetch,
    setTimeout(fn) { timers.set(++nextTimer, fn); return nextTimer; },
    clearTimeout(id) { timers.delete(id); },
    chrome: { storage: { local: storage }, downloads: { download: async (opts) => downloads.push(opts) } },
  });
  async function select(id) { els.storeId.value = id; await els.storeId.dispatch("change"); }
  async function init() { await document.dispatch("DOMContentLoaded"); }
  function fill(caseNo = "10001", nmIds = "10，20\n10") {
    els.caseNo.value = caseNo;
    els.caseNo.dispatch("input");
    els.nmIds.value = nmIds;
    els.nmIds.dispatch("input");
  }
  return { els, calls, downloads, timers, init, select, fill };
}

test("one explicit submission sends all unique articles and follow-up checks are read-only", async () => {
  const p = popup((url, body) => {
    assert.equal(url.pathname, "/api/arbitration/manual");
    if (body) assert.deepEqual(body, { store: "wb-1", caseNo: "10001", nmIds: ["10", "20"] });
    return body ? pending : ready;
  });
  await p.init();
  assert.equal(p.els.storeId.value, "");
  assert.equal(p.els.btnSubmit.disabled, true);
  await p.select("wb-1");
  p.fill();
  await p.els.btnSubmit.dispatch("click");
  await p.els.btnSubmit.dispatch("click");
  assert.equal(p.calls.filter((c) => c.body).length, 1);
  assert.equal(p.els.btnSubmit.disabled, true);
  assert.equal(p.timers.size, 1);
  await p.els.btnCheck.dispatch("click");
  assert.equal(p.calls.at(-1).url.searchParams.get("claimId"), "10001");
  assert.equal(p.calls.at(-1).url.searchParams.get("store"), "wb-1");
  assert.equal(p.els.btnPdf.hidden, false);
  assert.equal(p.timers.size, 0);
  await p.select("wb-2");
  assert.equal(p.els.caseNo.value, "");
  assert.equal(p.els.nmIds.value, "");
  assert.equal(p.els.btnPdf.hidden, true);
});

test("reopen using only store and case number then download authenticated proof", async () => {
  const p = popup((url) => url.pathname.endsWith("/proof")
    ? new Response(new Blob(["%PDF-1.7"], { type: "application/pdf" })) : ready);
  await p.init(); await p.select("wb-1"); p.fill("10001", "");
  await p.els.btnCheck.dispatch("click");
  await p.els.btnPdf.dispatch("click");
  assert.equal(p.calls.filter((c) => c.body).length, 0);
  assert.equal(p.calls.at(-1).url.pathname, "/api/arbitration/proof");
  assert.equal(p.calls.at(-1).options.headers.Authorization, "Bearer wba_example");
  assert.equal(p.downloads.length, 1);
});

test("reject foreign origin, different case and ambiguous proof URLs", async () => {
  for (const data of [
    { ...ready, store: "wb-2" },
    { ...ready, claim: "10002" },
    { ...ready, pdfUrl: "https://foreign.invalid" + ready.pdfUrl },
    { ...ready, pdfUrl: ready.pdfUrl + "&store=wb-2" },
    { ...ready, pdfUrl: ready.pdfUrl.replace("abc123", "xyz") },
  ]) {
    const p = popup(() => data);
    await p.init(); await p.select("wb-1"); p.fill();
    await p.els.btnCheck.dispatch("click");
    await p.els.btnPdf.dispatch("click");
    assert.equal(p.downloads.length, 0);
    assert.equal(p.calls.length, 2);
    assert.equal(p.els.btnPdf.hidden, true);
  }
});

test("bad IDs and more than 100 distinct article numbers never start a job", async () => {
  const p = popup();
  await p.init(); await p.select("wb-1");
  for (const text of ["", "123 -9", "123 https://some.invalid/456", Array.from({ length: 101 }, (_, n) => n + 1).join(",")]) {
    p.fill("10001", text);
    await p.els.btnSubmit.dispatch("click");
  }
  assert.equal(p.calls.length, 1);
});

test("if a submit response gets lost, only look up the existing case", async () => {
  const p = popup((_url, body) => { if (body) throw new Error("offline"); return ready; });
  await p.init(); await p.select("wb-1"); p.fill();
  await p.els.btnSubmit.dispatch("click");
  await p.els.btnSubmit.dispatch("click");
  await p.els.btnCheck.dispatch("click");
  assert.equal(p.calls.filter((c) => c.body).length, 1);
  assert.equal(p.els.btnPdf.hidden, false);
});

test("manual_review shows the returned reason and has no download or write retry", async () => {
  const p = popup(() => ({ ...pending, phase: "manual_review", detail: "需核对店铺连接" }));
  await p.init(); await p.select("wb-1"); p.fill();
  await p.els.btnCheck.dispatch("click");
  assert.match(p.els.notice.textContent, /需核对店铺连接/);
  assert.equal(p.els.btnPdf.hidden, true);
  assert.equal(p.els.btnSubmit.disabled, true);
});

test("a lost submit can be explicitly retried only after an authoritative missing-case result", async () => {
  const p = popup((_url, body) => {
    if (body) throw Error("offline");
    return Response.json({ error: "本店没有该登记案件。" }, { status: 400 });
  });
  await p.init(); await p.select("wb-1"); p.fill();
  await p.els.btnSubmit.dispatch("click");
  assert.equal(p.els.btnSubmit.disabled, true);
  await p.els.btnCheck.dispatch("click");
  assert.equal(p.els.btnSubmit.disabled, false);
  assert.equal(p.calls.filter((c) => c.body).length, 1);
});

test("changing the workbench origin invalidates the shop selection", async () => {
  const p = popup();
  await p.init(); await p.select("wb-1");
  p.els.baseUrl.value = "http://not-a-local-workbench.invalid";
  await p.els.baseUrl.dispatch("input"); await p.els.btnSaveConn.dispatch("click");
  assert.equal(p.calls.length, 1);
  assert.equal(p.els.storeId.value, "");
  assert.equal(p.els.btnSubmit.disabled, true);
});
