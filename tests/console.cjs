const { JSDOM } = require("jsdom"),
  assert = require("node:assert/strict"),
  fs = require("node:fs");
const base = "http://127.0.0.1:" + process.argv[2];
const dom = new JSDOM(fs.readFileSync("web/index.html", "utf8"), {
  url: base,
  runScripts: "outside-only",
  pretendToBeVisual: true,
});
const w = dom.window,
  d = w.document;
const $ = (id) => d.getElementById(id),
  sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const until = async (fn, ms = 4000) => {
  let i = 0;
  while (!fn()) {
    if ((i += 50) > ms)
      throw Error("timeout " + fn + " " + $("toast").textContent);
    await sleep(50);
  }
};
const calls = [];
w.fetch = (path, opts) => {
  assert(path.startsWith("/api/"));
  assert(!path.includes(process.env.TEST_TOKEN));
  if (
    path !== "/api/session" &&
    path !== "/api/account/automatic/true" &&
    !(path === "/api/backups" && opts.method === "POST") &&
    !path.endsWith("/verify")
  )
    assert(opts.headers.Authorization !== "Bearer " + process.env.TEST_TOKEN);
  calls.push(path);
  return fetch(base + path, opts);
};
w.HTMLDialogElement.prototype.showModal = function () {
  this.open = true;
};
w.HTMLDialogElement.prototype.close = function () {
  this.open = false;
  this.dispatchEvent(new w.Event("close"));
};
w.confirm = () => true;
w.eval(fs.readFileSync("web/app.js", "utf8"));
const view = (id) =>
  d.querySelector("nav button[data-view=" + id + "]").click();
(async () => {
  d.querySelector("input[name=token]").value = process.env.TEST_TOKEN;
  $("auth").requestSubmit();
  await until(() => !$("console").hidden);
  assert.equal(d.querySelector("input[name=token]").value, "");
  if (process.argv[3] === "mock") {
    assert.equal($("stock").textContent, "5");
    assert(!$("setupGuide").hidden);
    assert($("guideHint").textContent.includes("5 张变为 4 张"));
    $("guideAction").click();
    assert($("modal").open);
    assert.equal(d.querySelector("#event select").value, "demo-card");
    let t = Date.now();
    $("event").requestSubmit();
    await until(() => !$("modal").open);
    await until(() => $("orders").textContent.includes("等待"));
    console.log("UI accepted", $("orders").textContent);
    await until(() => $("orders").textContent.includes("已发送"), 13000);
    assert.equal($("stock").textContent, "4");
    assert($("setupGuide").hidden);
    assert($("alerts").textContent.includes("库存不足"));
    console.log(
      "UI completed",
      Date.now() - t,
      $("orders").textContent,
      $("alerts").textContent,
    );

    $("orders").querySelector("button").click();
    await until(() => $("detail").open);
    assert($("identity").textContent.includes("卡密 #1"));
    assert($("timeline").textContent.includes("卡密已绑定"));
    assert(!$("detail").textContent.includes("DEMO-ONLY"));
    $("detail").close();
    $("orderQuery").value = "missing";
    $("orderQuery").dispatchEvent(new w.Event("input"));
    await until(() => $("orders").textContent.includes("没有符合"));
    $("resetQuery").click();
    await until(() => $("orders").textContent.includes("已发送"));
    view("cards");
    await until(() => $("cardRows").textContent.includes("已绑定"));
    $("download").click();
    await until(() => $("verifyModal").open);
    d.querySelector("#verify input").value = "discard-me";
    $("verifyModal").close();
    assert.equal(d.querySelector("#verify input").value, "");
    assert(!calls.some((p) => p.startsWith("/api/cards/export")));
    $("import").click();
    d.querySelector("#addCards textarea").value = "test001\ntest001";
    $("addCards").requestSubmit();
    await until(() => $("toast").textContent.includes("跳过重复 1"));
    assert.equal($("stock").textContent, "5");
    assert(
      calls.indexOf("/api/cards/preview") >= 0 &&
        calls.indexOf("/api/cards/preview") < calls.indexOf("/api/cards"),
    );
    view("products");
    await until(() => $("productList").querySelector("button"));
    $("productList").querySelector("button").click();
    await until(() => d.querySelector("#product input").readOnly);
    let template = d.querySelector("#product textarea");
    template.value = "<img src=x> 微信 QQ 私下交易 加群 {card}";
    template.dispatchEvent(new w.Event("input"));
    assert.equal($("risk").querySelectorAll("mark").length, 4);
    assert.equal($("risk").querySelectorAll("img").length, 0);
    assert.equal($("preview").querySelectorAll("img").length, 0);
    assert($("preview").textContent.includes("DEMO-1234"));
    $("product").reset();
    await until(() => !d.querySelector("#product input").readOnly);
    const productField = (k) => d.querySelector("#product [name=" + k + "]");
    productField("item_id").value = "900001";
    productField("sku_id").value = "9901";
    productField("title").value = "单一规格";
    productField("unit_price").value = "8.50";
    productField("max_qty").value = "2";
    productField("max_qty").dispatchEvent(new w.Event("input"));
    assert($("calcHint").textContent.includes("17.00"));
    $("product").requestSubmit();
    await until(() => $("productList").textContent.includes("9901"));
    view("operations");
    await until(() => $("backupList").textContent.includes("自动备份"));
    $("demoSample").click();
    $("analyze").click();
    await until(() => $("sampleResult").textContent.includes("字段与规则相符"));
    assert.equal($("sample").value, "");
    $("demoCheck").click();
    $("accept").requestSubmit();
    await until(() => $("verdict").textContent.includes("已核对字段一致"));
    assert($("resources").textContent.includes("常驻内存"));
    $("backupNow").click();
    await until(() => $("verifyModal").open);
    d.querySelector("#verify input").value = process.env.TEST_TOKEN;
    $("verify").requestSubmit();
    await until(() => $("backupList").textContent.includes("手动备份"));
    $("backupList").querySelector("button").click();
    await until(() => $("verifyModal").open);
    d.querySelector("#verify input").value = process.env.TEST_TOKEN;
    $("verify").requestSubmit();
    await until(() => $("backupHint").textContent.includes("校验通过"));
    view("home");
    await until(() => !$("simulate").hidden);
    $("simulate").click();
    d.querySelector("#event select").value = "900001:9901";
    const qty = d.querySelector("#event input[name=quantity]");
    qty.value = 2;
    qty.dispatchEvent(new w.Event("input"));
    const amount = d.querySelector("#event input[name=paid_amount]");
    assert.equal(amount.value, "17.00");
    amount.value = "16.99";
    $("event").requestSubmit();
    await until(() => $("orders").textContent.includes("人工处理"));
    assert.equal($("stock").textContent, "5");
    $("orders").querySelector("button").click();
    await until(() => $("detail").open);
    d.querySelector("#decision textarea").value = "核实金额异常";
    $("decision").requestSubmit();
    await until(() => $("caseEntries").textContent.includes("核实金额异常"));
    $("detail").close();
    view("care");
    await until(() => $("caseList").textContent.includes("处理中"));
    view("sales");
    await until(() => $("rankings").textContent.includes("demo-card"));
    assert.equal($("profit").textContent, "—");
    assert.equal($("consumed").textContent, "1 张");
    console.log(
      "UI PASS SKU, totals, aftercare, sales, acceptance, diagnostics and backup",
    );
    view("replies");
    await until(() => $("replyList").textContent.includes("怎么发货"));
    $("tryReply").click();
    $("event").requestSubmit();
    await until(() => !$("modal").open);
    view("settings");
    await until(() => d.querySelector("input[name=delay_max]").value === "8");
    $("offline").click();
    await until(() => $("online").textContent === "已暂停");
    $("account").requestSubmit();
    await until(() => $("online").textContent === "在线");
    console.log("UI PASS import, risk, reply, disconnect, resume");
  } else {
    assert.equal($("stock").textContent, "0");
    assert($("simulate").hidden);
    assert.equal($("guideTitle").textContent, "核对账号状态");
    assert.equal($("replyNavLabel").textContent, "回复不可用");
    view("settings");
    await until(() => !$("webInfo").hidden);
    const cf = d.querySelector("#account input[name=cookie]");
    cf.value = "unb=123456789; _m_h5_tk=test-only_001; session=fake-cookie";
    $("account").requestSubmit();
    await until(() => $("webStatus").textContent === "只读监听");
    assert($("webScan").textContent.includes("••••6789"));
    assert($("webOrders").textContent.includes("8901"));
    assert($("webOrders").textContent.includes("待核对 · 状态码 12"));
    assert($("webScan").textContent.includes("另有 1 笔状态待核对"));
    assert($("banner").textContent.includes("不自动处理"));
    assert.equal(cf.value, "");
    assert.equal($("guideTitle").textContent, "设置商品规则");
    assert($("disarm").hidden);
    view("operations");
    await until(() => $("snapshot").textContent.includes("状态码 12"));
    assert(!$("snapshot").textContent.includes("private-label"));
    assert(!$("snapshot").textContent.includes("52006007"));
    view("home");
    await until(() => !$("syncBox").hidden);
    $("batchCheck").click();
    await until(() => !$("missingPanel").hidden);
    assert($("missingRows").textContent.includes("8901"));
    assert(!$("missingRows").textContent.includes("12345678912345678901"));
    assert($("batchResult").textContent.includes("本地核对 0 笔"));
    $("differences").click();
    await until(() => $("differences").getAttribute("aria-pressed") === "true");
    view("settings");
    await until(() => !$("settings").hidden);
    $("imTest").click();
    await until(() => $("imHint").textContent.includes("上次连接成功"));
    console.log(
      "UI phase 1 PASS",
      $("webScan").textContent,
      $("imHint").textContent,
    );
    view("products");
    await until(() => !$("products").hidden);
    d.querySelector("#product input[name=item_id]").value = "55522211";
    d.querySelector("#product input[name=title]").value = "授权码";
    d.querySelector("#product input[name=unit_price]").value = "8.50";
    d.querySelector("#product select[name=fee_unit]").value = "yuan";
    $("product").requestSubmit();
    await until(() => $("productList").textContent.includes("授权码"));
    view("settings");
    await until(() => !$("arm").hidden);
    $("arm").click();
    await until(() => $("verifyModal").open);
    d.querySelector("#verify input").value = process.env.TEST_TOKEN;
    $("verify").requestSubmit();
    await until(() => !$("disarm").hidden);
    assert.equal($("webStatus").textContent, "自动发货中");
    assert(!$("stopNow").hidden);
    assert($("setupGuide").hidden);
    $("stopNow").click();
    await until(() => $("webStatus").textContent === "只读监听");
    $("clear").click();
    await until(() => $("webStatus").textContent === "未连接");
    console.log("UI phase 2 PASS: enable / disarm / clear session");
  }
  w.close();
})().catch((e) => {
  console.error(e);
  w.close();
  process.exitCode = 1;
});
