"use strict";
const $ = (id) => document.getElementById(id);
const field = (id, key) => $(id).elements.namedItem(key);
const value = (id, key) => field(id, key).value.trim();
const show = (id, visible) => {
  $(id).hidden = !visible;
};
const text = (id, content) => {
  $(id).textContent = content;
};
const data = (id) => Object.fromEntries(new FormData($(id)));
const fmt = (t) =>
  t
    ? new Date(t * 1000).toLocaleString("zh-CN", {
        timeZone: "Asia/Shanghai",
        hour12: false,
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      })
    : "—";
const modes = {
  fixed: "固定内容",
  card: "一件一码",
  reply: "自动回复",
  unmapped: "待绑定",
};
const statuses = {
  queued: "等待发送",
  sending: "发送中",
  empty: "缺货",
  review: "待核对",
  held: "未发送 · 人工处理",
  im_ack: "私信已受理 · 核实发货中",
  im_only: "勿重发 · 核对平台发货",
  confirmed: "人工已归档",
  unmapped: "无规则",
  ignored: "未命中",
  sent: "已发送",
  local: "仅本地",
  pending: "推送中",
  failed: "推送失败",
  duplicate: "重复事件，已忽略",
  conflict: "事件信息冲突，已拦截",
  blocked: "已发禁用",
  manual: "手工出库",
  void: "已作废",
  quarantine: "已隔离",
  used: "已绑定",
  unused: "未使用",
};
let workspace = "",
  activating = false;
let token = "",
  state = null,
  view = "home",
  timer,
  jobPage = 0,
  cardPage = 0,
  scope = "all",
  jobsSerial = 0,
  cardsSerial = 0,
  productSerial = 0,
  productRevision = "new",
  dirtyPrefs = false,
  expireTimer,
  searchTimer,
  kind = "paid",
  sequence = 0;
function toast(message, error = false) {
  const box = $("toast");
  (document.querySelector("dialog[open]") || document.body).append(box);
  box.className = error ? "error" : "";
  box.textContent = message;
  box.hidden = false;
  clearTimeout(timer);
  timer = setTimeout(() => show("toast", false), 3600);
}
async function api(
  path,
  method = "GET",
  payload,
  download = false,
  credential = token,
) {
  let proof = "";
  if (credential !== token) {
    proof = (await accountRequest("confirm", { password: credential })).proof;
  }
  const response = await fetch("/api/" + path, {
    method,
    cache: "no-store",
    headers: {
      Authorization: "Bearer " + token,
      "X-Workspace": workspace,
      ...(proof ? { "X-Confirm": proof } : {}),
      "Content-Type": "application/json",
    },
    body: payload === undefined ? undefined : JSON.stringify(payload),
  });
  if (!response.ok) {
    if (response.status === 401 && state && credential === token)
      location.reload();
    const err = await response.json().catch(() => ({}));
    throw new Error(err.detail || "请求失败，状态码 " + response.status);
  }
  return download ? response.blob() : response.json();
}
function bind(el, fn, type = "click") {
  if (typeof el === "string") el = $(el);
  el.addEventListener(type, async (e) => {
    if (type === "submit") e.preventDefault();
    const button =
      type === "submit" ? e.submitter : type === "click" ? el : null;
    if (el.dataset.busy) return;
    el.dataset.busy = "yes";
    if (button) button.disabled = true;
    try {
      await fn(e);
    } catch (err) {
      toast(err.message || "网络异常", true);
    } finally {
      delete el.dataset.busy;
      if (
        button &&
        ![
          "previous",
          "next",
          "prevJob",
          "nextJob",
          "casePrev",
          "caseNext",
        ].includes(button.id)
      )
        button.disabled = button.id === "batchCheck" && !state?.online;
    }
  });
}
function form(id, fn) {
  bind(id, fn, "submit");
}
function node(tag, content, cls = "") {
  const el = document.createElement(tag);
  el.className = cls;
  if (content != null) el.textContent = content;
  return el;
}
function button(label, action) {
  const el = node("button", label);
  bind(el, action);
  return el;
}
function tag(label, cls) {
  return node("span", label, "tag " + (cls || ""));
}
function status(key) {
  return tag(
    statuses[key] || key,
    ["sent", "confirmed", "unused"].includes(key)
      ? "good"
      : [
            "blocked",
            "quarantine",
            "review",
            "empty",
            "failed",
            "unmapped",
            "im_only",
            "held",
          ].includes(key)
        ? "warn"
        : "",
  );
}
function row(title, sub, ...actions) {
  const el = node("div", null, "row"),
    left = node("div", title),
    right = node("div", null, "actions");
  left.append(node("small", sub));
  right.append(...actions);
  el.append(left, right);
  return el;
}
function table(id, rows, empty) {
  const body = $(id);
  body.replaceChildren();
  if (!rows.length) {
    const tr = node("tr"),
      td = node("td", empty);
    td.colSpan = 8;
    tr.append(td);
    body.append(tr);
  }
  const heads = body.closest("table").querySelectorAll("th");
  for (const cells of rows) {
    const tr = node("tr");
    for (const cell of cells) {
      const td = node("td");
      td.dataset.label = heads[tr.children.length].textContent;
      td.append(cell ?? "—");
      tr.append(td);
    }
    body.append(tr);
  }
}
const ref = (p) => p.item_id + (p.sku_id ? ":" + p.sku_id : "");
const parts = (key) => {
  const [item_id, sku_id = ""] = key.split(":");
  return { item_id, sku_id };
};
const itemLabel = (p) => p.item_id + (p.sku_id ? " / " + p.sku_id : "");
function options(select, products) {
  const selected = select.value;
  select.replaceChildren(
    ...products.map((p) => new Option(p.title + " · " + itemLabel(p), ref(p))),
  );
  if (products.some((p) => ref(p) === selected)) select.value = selected;
}
function outsideList(d) {
  const scan = d.web?.untracked_snapshot,
    entries = scan?.orders || [];
  show("pendingOutside", entries.length > 0);
  if (!entries.length) {
    $("outsideRows").replaceChildren();
    $("pendingOutside").open = false;
    return;
  }
  text("outsideTitle", "平台待发但本地未收单 · " + entries.length + " 笔");
  text(
    "outsideHint",
    fmt(scan.at) +
      " 最近同步" +
      (scan.more ? "，仅覆盖近期订单" : "") +
      "。请核实付款、退款和买家会话，切勿直接补发。",
  );
  if (
    $("outsideRows").dataset.stamp === String(scan.at) &&
    $("outsideRows").childElementCount
  )
    return;
  $("outsideRows").dataset.stamp = String(scan.at);
  $("outsideRows").replaceChildren(
    ...entries.map((o) =>
      row(
        "尾号 " + o.tail + " · " + itemLabel(o),
        o.reason,
        tag("核查", "warn"),
      ),
    ),
  );
}
function setMore(open) {
  $("mainNav").classList.toggle("expanded", open);
  $("navMore").setAttribute("aria-expanded", String(open));
  const dest = document.querySelector('nav button[data-view="' + view + '"]');
  const secondary = ["cards", "operations", "replies", "settings"].includes(
    view,
  );
  $("navMore").classList.toggle("active", secondary && !open);
  text(
    "moreLabel",
    open
      ? "收起"
      : secondary
        ? (dest.dataset.view === "replies" ? "回复" : dest.dataset.short) +
          " ···"
        : "更多",
  );
}
$("navMore").addEventListener("click", () =>
  setMore(!$("mainNav").classList.contains("expanded")),
);
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && $("mainNav").classList.contains("expanded")) {
    setMore(false);
    $("navMore").focus();
  }
});
document.addEventListener("click", (e) => {
  if (
    $("mainNav").classList.contains("expanded") &&
    !$("mainNav").contains(e.target)
  )
    setMore(false);
});

// Guidance is derived from the latest dashboard. No automatic writes or
// persistent client-side flags. Every live action navigates to a review page.
function nextStep(d) {
  if (!d.web && !d.mock) return null;
  if (!d.online)
    return [
      "连接检查",
      "核对账号状态",
      "查看系统设置",
      "settings",
      "请检查页面上方的原因。恢复连接前先核对在途订单，避免重复交付。",
    ];
  const active = d.products.filter((p) => p.enabled);
  if (d.mock) {
    const demo = active.find(
      (p) => ref(p) === "demo-card" && p.mode === "card",
    );
    if (!demo || !demo.stock || d.today) return null;
    return [
      "模拟体验",
      "试发第一笔订单",
      "填写模拟订单",
      "demo",
      "选中 demo-card，记下订单号并提交 1 件。显示「已发送」后，演示库存应从 " +
        demo.stock +
        " 张变为 " +
        (demo.stock - 1) +
        " 张。再提交相同订单号，确认库存不再减少。",
    ];
  }
  if (d.web.enabled) return null;
  if (!active.length)
    return [
      "接入 1 / 4",
      "设置商品规则",
      "配置规则",
      "products",
      "从一个商品开始，核对规格、单价和平台金额单位。启用商品后，仍保持只读监听。",
    ];
  if (active.some((p) => p.mode === "card" && !p.stock))
    return [
      "接入 2 / 4",
      "给缺货的规格补货",
      "管理库存",
      "cards",
      "按商品和规格选择卡密池。每行一条，先预览重复项，再确认入库。",
    ];
  if (!d.web.im_checked)
    return [
      "接入 3 / 4",
      "确认私信连接",
      "前往系统设置",
      "settings",
      "点击「仅检测私信连接」。测试不会给买家发消息，也不会消耗卡密。",
    ];
  return [
    "接入 4 / 4",
    "核对实单，再决定是否开启",
    "前往逐单验收",
    "operations",
    "在「逐单验收协议字段」比对商品、规格、件数与实付总额。核对通过后，可在系统设置中单独开启自动发货。",
  ];
}
function renderGuide(d) {
  const step = nextStep(d);
  show("setupGuide", !!step);
  if (!step) return;
  text("guideStep", step[0]);
  text("guideTitle", step[1]);
  text("guideAction", step[2]);
  text("guideHint", step[4]);
}
bind("guideAction", () => {
  const step = nextStep(state);
  if (!step) return;
  if (step[3] !== "demo") return navigate(step[3]);
  simulate("paid");
  field("event", "item_id").value = "demo-card";
  suggestTotal();
});

function dashboard() {
  const d = state;
  text(
    "mode",
    d.mock
      ? "MOCK · 模拟"
      : d.web
        ? "LIVE · 网页直连（实验）"
        : "LIVE · 授权网关",
  );
  for (const id of ["simulate", "tryReply", "offline"])
    show(id, d.mock && (id !== "simulate" || view === "home"));
  const c = d.connection;
  text("lastUpdate", "更新于 " + fmt(Date.now() / 1000).slice(-8));
  text("sideStatus", d.online ? "服务在线" : "任务已暂停");
  $("console").classList.toggle("paused", !d.online);
  $("banner").classList.toggle("info", d.online && !d.web?.enabled);
  if (d.mock && !value("product", "fee_unit"))
    field("product", "fee_unit").value = "yuan";

  text("online", d.online ? "在线" : c.retry_at ? "重连中" : "已暂停");
  show("syncBox", !!d.web);
  const unhealthy = d.workers.filter((w) => !w.healthy);
  show("workerAlert", !!unhealthy.length);
  if (unhealthy.length)
    text(
      "workerAlert",
      "后台任务延迟或连续失败 · " +
        unhealthy
          .map(
            (x) =>
              ({
                step: "发货",
                poll: "订单",
                probe: "心跳",
                reconnect: "重连",
                backup_tick: "备份",
                metrics: "资源监测",
                push: "通知",
              })[x.name] || x.name,
          )
          .join("、") +
        "。请核对运行日志。",
    );
  if (d.web) {
    text("heartAt", fmt(c.heartbeat));
    text("syncAt", fmt(c.last_ok));
    text("checkedAt", fmt(c.last_check));
    text("differences", "对账差异 " + d.discrepancies);
    $("differences").classList.toggle("hot", d.discrepancies > 0);
    $("batchCheck").disabled = !d.online || !!$("batchCheck").dataset.busy;
    text(
      "syncHint",
      c.coverage === "gap"
        ? "订单窗口未衔接，已转只读。请先在平台核对遗漏订单。"
        : c.coverage === "stale"
          ? "同步间隔过长或时间异常，已转只读。请核对积压订单。"
          : "批量读取最近至多 100 笔已售订单，更新本地核对结果。不会发私信、扣卡或提交发货。",
    );
  }
  text("reason", d.reason);
  outsideList(d);
  show(
    "resourceAlert",
    d.resource_warnings?.length > 0 && view !== "operations",
  );
  text("resourceText", (d.resource_warnings || []).join(" · "));
  const replyTab = document.querySelector('nav button[data-view="replies"]');
  const replyLabel = d.web ? "回复不可用" : "自动回复";
  if ($("replyNavLabel").textContent !== replyLabel)
    text("replyNavLabel", replyLabel);
  replyTab.dataset.short = d.web ? "回复不可用" : "回复";
  replyTab.setAttribute(
    "aria-label",
    d.web ? "自动回复，网页直连暂不支持" : replyLabel,
  );
  replyTab.title = d.web ? "网页直连不支持售前回复" : "自动回复规则";
  show("careBanner", d.open_cases > 0);
  text("careNumber", "有 " + d.open_cases + " 笔售后或异常订单需要核查");
  text("today", d.today);
  text("pending", d.pending);
  text("stock", d.deliverable_stock ?? d.stock);
  const pools = d.products.filter((p) => p.mode === "card");
  text(
    "shortage",
    pools.filter((p) => p.enabled && p.stock < p.threshold).length +
      " 个启用规格低于阈值",
  );
  show("stopNow", !!d.web?.enabled);
  show("replyHint", !!d.web);
  for (const el of document.querySelectorAll("#reply input, #reply select, #reply button, #reply textarea"))
    el.disabled = !!d.web;
  show("cookieLine", !d.mock);
  show("clear", !d.mock || d.settings.cookie);
  text("attention", "需介入 " + d.attention);
  $("attention").classList.toggle("hot", d.attention > 0);
  $("activity").replaceChildren(...d.activity.map(historyRow));
  if (!d.activity.length) text("activity", "暂无操作记录");
  renderGuide(d);
  if (d.web) renderWeb();
  show("banner", !d.online || (d.mock && view === "home") || d.web);
  text(
    "banner",
    !d.online
      ? d.reason +
          (c.retry_at
            ? "。连续失败 " +
              c.failures +
              " 次 · 预计下次复查 " +
              fmt(c.retry_at) +
              "。" +
              (d.web?.enabled ? "已暂停发货，核验通过后可能自动恢复。" : "")
            : "。请在系统设置中重新检测。")
      : d.web
        ? (d.web.enabled
            ? "自动发货已开启，"
            : "只读监听中，不发送消息、不扣库存。可在系统设置开启自动发货。") +
          "最近检查 " +
          fmt(d.web.last_scan) +
          " · 待发货 " +
          d.web.waiting +
          " 笔。" +
          reviewHint(d.web) +
          (d.web.excluded
            ? " 其中 " + d.web.excluded + " 笔未满足自动发货条件，请批量对账。"
            : "") +
          (d.web.more ? " · 仅覆盖近期订单，较早的订单请另行核对。" : "")
        : "模拟环境仅消耗演示库存，不连接闲鱼。请勿录入真实凭据。",
  );
  $("stockList").replaceChildren(
    ...pools
      .sort((a, b) => a.stock - a.threshold - (b.stock - b.threshold))
      .map((p) =>
        row(
          p.title,
          itemLabel(p) + (p.enabled ? " · 阈值 " + p.threshold : " · 已停用"),
          tag(
            p.stock + " 张",
            !p.enabled ? "" : p.stock < p.threshold ? "warn" : "good",
          ),
          button("补货", () => goCards(ref(p))),
        ),
      ),
  );
  if (!pools.length) text("stockList", "尚未添加卡密商品");
  $("alerts").replaceChildren(
    ...d.notices.map((n) =>
      row(n.message, fmt(n.created_at), status(n.status)),
    ),
  );
  $("alerts").classList.toggle("empty", !d.notices.length);
  if (!d.notices.length) text("alerts", "暂无通知");
}
bind("batchCheck", async () => {
  show("batchResult", true);
  show("missingPanel", false);
  text("batchResult", "正在核对平台订单…");
  try {
    const r = await api("orders/reconcile", "POST");
    show("missingPanel", r.untracked.length > 0);
    text(
      "missingTitle",
      "本次快照有 " +
        r.untracked.length +
        " 笔平台待发货订单未在本地收单，展开核实",
    );
    $("missingRows").replaceChildren(
      ...r.untracked.map((o) =>
        row("订单尾号 " + o.tail + " · 商品 " + itemLabel(o), o.reason),
      ),
    );
    text(
      "batchResult",
      fmt(Date.now() / 1000) +
        " · 平台读取 " +
        r.scanned +
        " 笔，本地核对 " +
        r.compared +
        " 笔。确认发货 " +
        r.resolved +
        " 笔，需介入 " +
        r.flagged +
        " 笔，其中 " +
        r.outside +
        " 笔不在查询范围。" +
        (r.more ? "仍有更早订单，请到平台核查。" : ""),
    );
  } catch (e) {
    text("batchResult", e.message);
    throw e;
  } finally {
    await refresh();
  }
});
const actionNames = {
  "dispatch.receipt_recovered": "已恢复回执记录，请核对订单",
  "cards.manual": "手工出库",
  "cards.void": "卡密作废",
  "web.interrupted": "发货中断，已转只读",
  "network.lost": "网络中断",
  "network.restored": "连接已恢复",
  "sync.gap": "订单窗口未衔接",
  "dispatch.recovered": "发货任务已恢复",
  "sync.stale": "同步时间异常或过久",
  "check.batch": "批量只读对账",
  "check.single": "单笔只读核对",
  "check.outside": "不在查询范围",
  "check.unknown_im": "平台已发货，私信待核实",
  "check.elsewhere": "平台已发货，本地无受理回执",
  "check.closed": "订单已关闭",
  "check.identity": "订单身份冲突",
  "check.refund": "售后异常",
  "check.unverified": "平台证据不足",
  "check.held": "需人工处理",
  "sku.review": "首次出现时无规格规则，需人工核对",
  "web.enabled": "已开启自动发货",
  "web.stopped": "已停止自动发货",
  "product.batch": "批量修改商品",
  "resource.disk.warn": "数据盘空间不足",
  "resource.disk.ok": "数据盘空间已恢复",
  "resource.disk_unknown.warn": "数据盘读数不可用",
  "resource.disk_unknown.ok": "数据盘读数恢复",
  "resource.memory.warn": "常驻内存增长预警",
  "resource.memory.ok": "常驻内存预警已解除",
  "product.saved": "已保存商品",
  "product.disabled": "已停用商品",
  "cards.import": "导入卡密",
  "cards.export.all": "请求导出全部卡密",
  "cards.export.unused": "请求导出未用卡密",
  "cards.export.used": "请求导出已用卡密",
  "reply.saved": "已保存回复规则",
  "reply.removed": "已移除回复规则",
  "settings.saved": "已保存系统设置",
  "account.checked": "已验证登录信息",
  "account.failed": "账号验证失败",
  "account.cleared": "已清除登录信息",
  "manual.confirm": "人工核对归档",
  "manual.bind": "人工绑定规则",
  "preflight.failed": "会话或二次验单失败",
  "terms.mismatch": "实付金额与预期不符",
  "terms.amount": "金额缺失或单位不符",
  "terms.price": "单价缺失",
  "terms.quantity": "超出数量限制",
  "terms.length": "交付内容过长",
  "check.terms": "规格、数量或金额已变化",
  "backup.restored": "已恢复快照并隔离库存",
  "backup.released": "人工核对后解隔离",
  "card.bound": "卡密已绑定",
  conflict: "订单的商品或买家信息冲突",
  "order.mismatch": "订单状态或身份不符",
  "rule.changed": "商品规则已变更",
  "check.pending": "平台状态仍待核实",
  "check.matched": "已核实平台发货",
};
function historyRow(e) {
  const label = e.action.startsWith("case.")
    ? "售后 · " + (caseLabels[e.action.slice(5)] || "状态更新")
    : e.action.startsWith("job.")
      ? statuses[e.action.slice(4)]
      : actionNames[e.action];
  return row(
    (label || e.action) + (e.count ? " · " + e.count + " 条" : ""),
    fmt(e.at) + (e.item_id ? " · 商品 " + e.item_id : ""),
  );
}
const guides = {
  queued: "正在等待延时、速率限制或账号恢复。无需手动补发。",
  sending: "正在发送，结果未定。请勿手动重发。",
  im_ack: "私信已受理，正在核对平台订单。请勿重发。",
  review:
    "发送结果不确定。先检查买家会话和平台订单。已绑定的卡密不会归还库存。",
  im_only:
    "私信已受理，请勿重发。可以只读取已售订单核实发货结果。若仍未发货或查不到，请在闲鱼核对处理。",
  held: "已拦截，自动流程已停止。请在平台核对买家、商品、付款及退款状态，处理完再归档。",
  confirmed: "已由管理员归档，不会自动重发。",
  empty: "库存不足。补货后按新增数量唤醒等待订单，发货前仍会复核直连订单。",
  unmapped:
    "请先到商品页创建或启用相同商品 ID 的规则，再确认绑定。绑定将使该订单进入发货队列。",
  sent: "已完成当前交付流程，系统不会再次发送。",
};
async function detail(orderId) {
  const j = await api("orders/detail?order_id=" + encodeURIComponent(orderId));
  const box = $("detail");
  $("identity").replaceChildren(
    row(
      j.order_id,
      "商品 " + itemLabel(j) + " · 买家 " + j.buyer_id,
      status(j.status),
    ),
    row(
      modes[j.mode] +
        (j.card_ids.length ? " · 卡密 #" + j.card_ids.join("、#") : ""),
      "收单 " + fmt(j.created_at) + " · 已尝试 " + j.attempts + " 次",
    ),
  );
  if (j.mode !== "reply")
    $("identity").append(
      row(
        "购买 " + j.quantity + " 件",
        "实付 " +
          (j.paid_total ? "¥" + j.paid_total : "未核实") +
          " · 应付 " +
          (j.expected_total ? "¥" + j.expected_total : "未定价"),
      ),
    );
  const flagged = j.check?.attention;
  text(
    "guide",
    (flagged
      ? "对账差异 · " + j.check.label + "（" + fmt(j.check.at) + "）\n"
      : "") +
      (flagged && j.status === "sent"
        ? "本地有历史发货记录，请核实平台现状，勿重发。"
        : guides[j.status] || "请核对平台记录"),
  );
  $("timeline").replaceChildren(...j.history.map(historyRow));
  if (!j.history.length) text("timeline", "这笔订单暂无处理记录");
  const actions = $("jobActions");
  actions.replaceChildren();
  if (state.web && j.status === "im_only") {
    actions.append(
      button("只读核对平台发货", async () => {
        const r = await api("orders/recheck", "POST", { order_id: orderId });
        await refresh();
        if (box.open) {
          await detail(orderId);
          toast(
            r.status === "sent" ? "平台已确认发货" : "仍待核实，未重新发送",
          );
        }
      }),
    );
  }
  if (j.status === "empty")
    actions.append(
      button("前往补货", () => {
        box.close();
        return goCards(ref(j));
      }),
    );
  if (
    !j.case &&
    (["review", "unmapped", "im_only", "held"].includes(j.status) ||
      (flagged && j.status === "sent"))
  ) {
    const link = j.status === "unmapped";
    actions.append(
      button(link ? "绑定并发货" : "核对后归档", async () => {
        if (
          !confirm(
            (link
              ? "按当前规则发送此订单？"
              : "已在平台核实送达或手动处理完毕？归档不会再次发送。") +
              "\n" +
              orderId,
          )
        )
          return;
        await api("resolve", "POST", {
          order_id: orderId,
          action: link ? "bind" : "confirm",
        });
        box.close();
        await refresh();
        toast(link ? "已绑定，等待发送" : "已归档");
      }),
    );
  }
  drawCase(j);
  if (!box.open) box.showModal();
}
for (const s of [
  "queued",
  "sending",
  "im_ack",
  "im_only",
  "empty",
  "held",
  "review",
  "unmapped",
  "confirmed",
  "sent",
])
  $("orderStatus").append(new Option(statuses[s], s));
async function jobs(snapshot = null) {
  const seq = ++jobsSerial;
  const query = new URLSearchParams({
    scope,
    q: $("orderQuery").value.trim(),
    status: $("orderStatus").value,
    offset: String(jobPage * 50),
  });
  const res =
    snapshot &&
    scope === "all" &&
    !jobPage &&
    !query.get("q") &&
    query.get("status") === "all"
      ? snapshot
      : await api("orders?" + query);
  if (seq !== jobsSerial || view !== "home") return;
  for (const [id, k] of [
    ["recent", "all"],
    ["waiting", "pending"],
    ["attention", "attention"],
    ["differences", "differences"],
  ]) {
    $(id).classList.toggle("active", scope === k);
    $(id).setAttribute("aria-pressed", String(scope === k));
  }
  show("pageJobs", jobPage > 0 || res.has_more);
  text("jobLabel", "第 " + (jobPage + 1) + " 页");
  $("prevJob").disabled = !jobPage;
  $("nextJob").disabled = !res.has_more;
  table(
    "orders",
    res.jobs.map((j) => {
      const delay = Math.ceil(j.due - Date.now() / 1000);
      const badge =
        j.status === "queued" && delay > 0
          ? tag("等待 " + delay + " 秒")
          : status(j.status);
      return [
        fmt(j.created_at),
        j.order_id,
        itemLabel(j),
        modes[j.mode] + (j.mode === "reply" ? "" : " × " + j.quantity),
        String(j.attempts),
        j.check ? tag(j.check.label, "warn") : badge,
        button("详情", () => detail(j.order_id)),
      ];
    }),
    scope === "all" &&
      !$("orderQuery").value &&
      $("orderStatus").value === "all" &&
      state.mock
      ? "暂无记录，点击“模拟新订单”开始测试。"
      : "没有符合当前条件的记录",
  );
}
async function refresh(full = false) {
  const serial = ++sequence;
  const d = await api(
    view === "products" ? "dashboard?catalog=true" : "dashboard",
  );
  if (serial !== sequence) return;
  state = d;
  dashboard();
  if (view === "home") await jobs(d);
  if (full) {
    if (view === "products") filterRules();
    if (view === "sales") await sales();
    if (view === "care") await cases();
    if (view === "cards") {
      options($("pool"), state.products);
      await cards();
    }
    if (view === "replies") await replies();
    if (view === "settings") settings();
    if (view === "operations") await operations();
  }
}
async function accountRequest(route, payload) {
  const res = await fetch("/cloud/" + route, {
    method: "POST",
    cache: "no-store",
    headers: {
      "Content-Type": "application/json",
      "X-Workspace": workspace,
      ...(token ? { Authorization: "Bearer " + token } : {}),
    },
    body: JSON.stringify(payload),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || "服务暂不可用");
  return data;
}
bind("switchAccess", () => {
  activating = !activating;
  for (const id of ["inviteField", "repeatField"]) show(id, activating);
  for (const key of ["repeat", "invitation", "token"])
    field("auth", key).value = "";
  for (const key of ["repeat", "invitation"])
    field("auth", key).required = activating;
  field("auth", "token").autocomplete = activating
    ? "new-password"
    : "current-password";
  text("welcome", activating ? "激活工作区" : "登录工作区");
  text("pwdLabel", activating ? "设置密码" : "登录密码");
  text("enter", activating ? "激活并登录" : "进入工作台");
  text(
    "switchAccess",
    activating ? "已有账号？返回登录" : "首次使用或重置密码？用邀请码激活",
  );
  text(
    "accessHint",
    activating
      ? "邀请码仅用一次，最长有效 24 小时，随席位到期失效。"
      : "请输入运营人员分配的编号和你的密码。",
  );
});
form("auth", async () => {
  workspace = value("auth", "slot").toUpperCase();
  const password = field("auth", "token").value;
  if (activating && password !== field("auth", "repeat").value)
    throw new Error("两次输入密码不一致");
  const session = await accountRequest("login", {
    password,
    invitation: activating ? value("auth", "invitation") : "",
  });
  $("auth").reset();
  text("workID", session.slot + " · 内测至 " + fmt(session.until).slice(0, 5));
  token = session.token;
  clearTimeout(expireTimer);
  expireTimer = setTimeout(() => location.reload(), session.expires_in * 1000);
  await refresh(true);
  show("login", false);
  show("console", true);
});
bind("logout", async () => {
  try {
    await api("session", "DELETE");
  } finally {
    token = "";
    location.reload();
  }
});
function verifyAdmin(reason) {
  const modal = $("verifyModal"),
    form = $("verify");
  text("verifyHint", reason);
  form.reset();
  return new Promise((resolve) => {
    form.onsubmit = (e) => {
      e.preventDefault();
      const master = value("verify", "admin");
      form.reset();
      resolve(master);
      modal.close();
    };
    modal.addEventListener(
      "close",
      () => {
        form.onsubmit = null;
        form.reset();
        resolve("");
      },
      { once: true },
    );
    modal.showModal();
  });
}
bind("refresh", () => refresh(true));
async function navigate(target) {
  view = target;
  productSerial++;
  show("toast", false);
  document.documentElement.scrollTop = 0;
  if (target !== "operations") {
    clearSample();
    $("accept").reset();
    $("verdict").replaceChildren();
  }

  document
    .querySelectorAll("section")
    .forEach((s) => (s.hidden = s.id !== view));
  document.querySelectorAll("nav button").forEach((b) => {
    b.classList.toggle("active", b.dataset.view === view);
    if (b.dataset.view === view) {
      text("heading", view === "replies" ? "自动回复" : b.textContent.trim());
      b.setAttribute("aria-current", "page");
    } else b.removeAttribute("aria-current");
  });
  setMore(false);
  await refresh(true);
}
document
  .querySelectorAll("[data-view]")
  .forEach((el) => bind(el, () => navigate(el.dataset.view)));
async function goCards(item) {
  options($("pool"), state.products);
  $("pool").value = item;
  cardPage = 0;
  $("filter").value = "all";
  await navigate("cards");
  if (view === "cards" && $("pool").value === item && !$("import").disabled)
    $("import").click();
}
for (const [id, k] of [
  ["recent", "all"],
  ["waiting", "pending"],
  ["attention", "attention"],
  ["differences", "differences"],
  ["resetQuery", "all"],
])
  bind(id, () => {
    scope = k;
    jobPage = 0;
    $("orderStatus").value = "all";
    if (id === "resetQuery") $("orderQuery").value = "";
    return jobs();
  });
bind(
  "orderStatus",
  () => {
    jobPage = 0;
    scope = "all";
    return jobs();
  },
  "change",
);
$("orderQuery").addEventListener("input", () => {
  clearTimeout(searchTimer);
  jobsSerial++;
  jobPage = 0;
  searchTimer = setTimeout(
    () => jobs().catch((e) => toast(e.message, true)),
    250,
  );
});
for (const [id, step] of [
  ["prevJob", -1],
  ["nextJob", 1],
]) {
  bind(id, async () => {
    const before = jobPage;
    jobPage = Math.max(0, jobPage + step);
    try {
      await jobs();
    } catch (err) {
      jobPage = before;
      $(id).disabled = false;
      throw err;
    }
  });
}
function suggestTotal() {
  const p = state.products.find((x) => ref(x) === value("event", "item_id"));
  const qty = Number(value("event", "quantity"));
  const total = p?.unit_price ? Number(p.unit_price.replace(".", "")) * qty : 0;
  field("event", "paid_amount").value =
    total && Number.isSafeInteger(total)
      ? p.fee_unit === "fen"
        ? String(total)
        : (total / 100).toFixed(2)
      : "";
  text(
    "amountUnit",
    p?.fee_unit === "fen" ? "平台实付（分）" : "平台实付（元）",
  );
}
field("event", "item_id").addEventListener("change", suggestTotal);
field("event", "quantity").addEventListener("input", suggestTotal);
function simulate(type) {
  kind = type;
  $("event").reset();
  options(
    field("event", "item_id"),
    state.products.filter((p) => p.enabled),
  );
  if (!value("event", "item_id")) return toast("请先启用一件商品", true);
  field("event", "reference").value =
    (type === "paid" ? "ORD-" : "MSG-") +
    Date.now() +
    "-" +
    Math.floor(Math.random() * 1000);
  text("eventTitle", type === "paid" ? "模拟新订单" : "模拟买家消息");
  show("messageLine", type !== "paid");
  show("amountLine", type === "paid");
  suggestTotal();
  $("modal").showModal();
}
bind("simulate", () => simulate("paid"));
bind("tryReply", () => simulate("message"));
document
  .querySelectorAll("[data-close]")
  .forEach((b) => bind(b, () => b.closest("dialog").close()));
form("event", async () => {
  const { reference, item_id, buyer_id, text } = data("event");
  const payload = {
    kind,
    item_id: parts(item_id).item_id,
    buyer_id,
    ...(kind === "paid"
      ? {
          order_id: reference,
          sku_id: parts(item_id).sku_id,
          quantity: Number(value("event", "quantity")),
          paid_amount: value("event", "paid_amount"),
        }
      : { message_id: reference, text }),
  };
  const { result } = await api("mock/event", "POST", payload);
  $("modal").close();
  toast(result === "queued" ? "已收单，等待发送" : statuses[result] || result);
  await refresh();
});
function fill(id, record) {
  for (const [k, v] of Object.entries(record)) {
    const el = field(id, k);
    if (!el) continue;
    if (el.type === "checkbox") el.checked = v;
    else el.value = v;
  }
}
function risk() {
  const raw = value("product", "template"),
    card = value("product", "mode") === "card";
  const valid = raw.split("{card}").length === (card ? 2 : 1);
  text(
    "previewHint",
    valid
      ? "买家将看到 · 仅示例"
      : card
        ? "卡密模板须包含一个 {card}"
        : "固定内容不能包含 {card}",
  );
  const limit = field("product", "max_qty");
  limit.readOnly = !card;
  if (!card) limit.value = "1";
  const qty = Math.max(1, Math.min(10, Math.floor(Number(limit.value) || 1)));
  const price = value("product", "unit_price");
  const validPrice =
    /^(0|[1-9][0-9]{0,10})([.][0-9]{1,2})?$/.test(price) && Number(price) > 0;
  const total = validPrice ? Math.round(Number(price) * 100) * qty : 0;
  const unit = value("product", "fee_unit");
  text(
    "calcHint",
    total && unit
      ? "购买 " +
          qty +
          " 件，应付 ¥" +
          (total / 100).toFixed(2) +
          " · totalFee 应为 " +
          (unit === "fen" ? total + " 分" : (total / 100).toFixed(2) + " 元")
      : "按实付总额精确核验。直连、网关、有规格或多件商品均需填写正数单价。",
  );
  text(
    "preview",
    raw
      .replaceAll(
        "{card}",
        Array.from({ length: qty }, (_, i) => "DEMO-" + (1234 + i)).join("\n"),
      )
      .replaceAll("{qty}", String(qty))
      .replaceAll("{sku}", value("product", "sku_id")) || "请填写发货模板",
  );
  field("product", "template").setCustomValidity(
    valid ? "" : $("previewHint").textContent,
  );
  const box = $("risk"),
    parts = field("product", "template").value.split(
      /(微信|QQ|加群|私下交易)/gi,
    );
  box.replaceChildren("检测到引流词，请确认符合平台规则。\n");
  parts.forEach((v, i) => box.append(i % 2 ? node("mark", v) : v));
  box.hidden = parts.length < 2;
  return !box.hidden;
}
$("product").addEventListener("input", risk, true);
field("product", "mode").addEventListener("change", () => {
  const el = field("product", "template"),
    card = value("product", "mode") === "card";
  if (!card && el.value === el.defaultValue) el.value = "";
  if (card && !el.value) el.value = el.defaultValue;
  risk();
});
risk();
bind(
  "product",
  () => {
    field("product", "item_id").readOnly = false;
    field("product", "sku_id").readOnly = false;
    productRevision = "new";
    text("editorHeading", "新建商品");
    productDirty = false;
    productSerial++;
    queueMicrotask(() => {
      if (state?.mock) field("product", "fee_unit").value = "yuan";
      risk();
    });
    show("risk", false);
  },
  "reset",
);
let visibleRules = [],
  editingBatch = [],
  productDirty = false;
const selectedRules = new Map();
function selectionState() {
  const n = selectedRules.size;
  $("editBatch").disabled = !n;
  text("editBatch", n ? "批量修改 · " + n : "批量修改");
  const count = visibleRules.filter((p) => selectedRules.has(ref(p))).length;
  $("allRules").checked = !!count && count === visibleRules.length;
  $("allRules").indeterminate = count > 0 && count < visibleRules.length;
  $("allRules").disabled = !visibleRules.length || visibleRules.length > 100;
}
function selectRule(p, checked) {
  if (checked && selectedRules.size >= 100 && !selectedRules.has(ref(p))) {
    toast("一次最多选择 100 个规格", true);
    return false;
  }
  if (checked) selectedRules.set(ref(p), p);
  else selectedRules.delete(ref(p));
  selectionState();
  return true;
}
$("allRules").addEventListener("change", () => {
  const checked = $("allRules").checked;
  selectedRules.clear();
  if (checked) for (const p of visibleRules) selectedRules.set(ref(p), p);
  products();
});
async function editRule(p, copy = false) {
  if (productDirty && !confirm("当前表单还未保存，放弃这些修改？")) return;
  const seq = ++productSerial;
  const info = await api("products/" + p.item_id + "?sku_id=" + p.sku_id);
  if (seq !== productSerial || view !== "products") return;
  productRevision = copy ? "new" : info.revision;
  fill("product", copy ? { ...info, sku_id: "", enabled: false } : info);
  if (!state.mock && !info.unit_price) field("product", "fee_unit").value = "";
  field("product", "item_id").readOnly = !copy;
  field("product", "sku_id").readOnly = !copy;
  productDirty = copy;
  text("editorHeading", copy ? "复制为新规则" : "编辑商品");
  $("product").scrollIntoView?.({ block: "start" });
  if (copy) {
    field("product", "sku_id").focus({ preventScroll: true });
    toast("请指定新商品或 SKU。副本默认停用，不会复制卡密。");
  }
  risk();
}
function ruleLine(p) {
  const entry = node("div", null, "ruleLine");
  const pick = node("input");
  pick.type = "checkbox";
  pick.checked = selectedRules.has(ref(p));
  pick.setAttribute("aria-label", "选择 " + itemLabel(p));
  pick.addEventListener("change", () => {
    if (!selectRule(p, pick.checked)) pick.checked = false;
  });
  const label = node("label", null, "rulePick");
  label.append(pick);
  const body = node("div", null, "ruleBody");
  const tags = node("div", null, "ruleTags");
  tags.append(
    tag(p.enabled ? "启用" : "停用", p.enabled ? "good" : ""),
    tag(p.sku_id ? "SKU " + p.sku_id : "无规格"),
  );
  if (p.mode === "card")
    tags.append(
      tag(
        "剩 " + p.stock + " 张",
        p.enabled && p.stock < p.threshold ? "warn" : "",
      ),
    );
  const note = [
    modes[p.mode],
    p.unit_price
      ? "¥" + p.unit_price + " × 最多 " + p.max_qty + " 件"
      : "未定价",
    p.unit_cost ? "成本 ¥" + p.unit_cost : "成本未填",
  ].join(" · ");
  body.append(node("strong", p.title), tags, node("small", note));
  const controls = node("div", null, "ruleActions");
  controls.append(
    button("编辑", () => editRule(p)),
    button("复制", () => editRule(p, true)),
  );
  if (p.mode === "card") controls.append(button("补货", () => goCards(ref(p))));
  entry.append(label, body, controls);
  return entry;
}
function products() {
  const list = $("productList");
  const term = $("productQuery").value.trim().toLowerCase(),
    kind = $("productFilter").value;
  visibleRules = state.products.filter(
    (p) =>
      (itemLabel(p) + " " + p.title).toLowerCase().includes(term) &&
      (kind === "all" ||
        (kind === "low" &&
          p.enabled &&
          p.mode === "card" &&
          p.stock < p.threshold) ||
        (kind === "active" && p.enabled) ||
        (kind === "inactive" && !p.enabled)),
  );
  const groups = new Map();
  for (const p of visibleRules) {
    if (!groups.has(p.item_id)) groups.set(p.item_id, []);
    groups.get(p.item_id).push(p);
  }
  text(
    "catalogCount",
    groups.size + " 个商品 · " + visibleRules.length + " 条规则",
  );
  list.replaceChildren();
  for (const [item, group] of groups) {
    const block = node("div", null, "productGroup");
    const top = node("div", null, "groupTop");
    top.append(
      node("span", "ID " + item),
      node("span", group.length + " 条规则"),
    );
    block.append(top, ...group.map(ruleLine));
    list.append(block);
  }
  if (!visibleRules.length)
    list.textContent = state.products.length
      ? "未找到相关商品"
      : "请先添加商品";
  selectionState();
}
function filterRules() {
  selectedRules.clear();
  products();
}
$("productQuery").addEventListener("input", filterRules);
$("productFilter").addEventListener("change", filterRules);
$("product").addEventListener("input", () => {
  productDirty = true;
  productSerial++;
});
$("editBatch").addEventListener("click", () => {
  const rules = [...selectedRules.values()];
  if (!rules.length) return;
  editingBatch = rules;
  $("batchForm").reset();
  const hasFixed = rules.some((p) => p.mode === "fixed");
  field("batchForm", "threshold").disabled = hasFixed;
  text(
    "batchHint",
    "已选 " +
      rules.length +
      " 条规则。" +
      (hasFixed ? "包含固定内容商品，仅可修改单位成本。" : ""),
  );
  $("batchSelection").replaceChildren(
    ...rules.map((p) => node("div", p.title + " · " + itemLabel(p))),
  );
  $("ruleBatch").showModal();
});
form("batchForm", async () => {
  const payload = {
    rules: editingBatch.map(({ item_id, sku_id, revision }) => ({
      item_id,
      sku_id,
      revision,
    })),
  };
  if (value("batchForm", "unit_cost"))
    payload.unit_cost = value("batchForm", "unit_cost");
  if (
    !field("batchForm", "threshold").disabled &&
    value("batchForm", "threshold")
  )
    payload.threshold = Number(value("batchForm", "threshold"));
  if (payload.threshold === undefined && payload.unit_cost === undefined)
    return toast("请填写要修改的成本或阈值", true);
  const auth = state.web?.enabled
    ? await verifyAdmin(
        "自动发货已开启，确认修改 " + payload.rules.length + " 条规则？",
      )
    : token;
  if (!auth || !$("ruleBatch").open) return;
  const r = await api("products/batch", "PUT", payload, false, auth);
  $("ruleBatch").close();
  if (editingBatch.some((p) => p.revision === productRevision) && !productDirty)
    $("product").reset();
  selectedRules.clear();
  await refresh(true);
  toast("已更新 " + r.updated + " 条规则");
});
form("product", async () => {
  const p = data("product");
  p.enabled = field("product", "enabled").checked;
  p.revision = productRevision;
  if (risk() && !confirm("模板中存在高风险引流词，确认保存？")) return;
  const auth = state.web?.enabled
    ? await verifyAdmin(
        "正在自动发货，确认修改商品 " +
          itemLabel(p) +
          " ？排队中的直连订单会复核规则。",
      )
    : token;
  if (!auth) return;
  await api("products", "PUT", p, false, auth);
  $("product").reset();
  await refresh(true);
  toast("商品已保存");
});
const cardParams = () =>
  "item_id=" +
  encodeURIComponent(parts($("pool").value).item_id) +
  "&sku_id=" +
  encodeURIComponent(parts($("pool").value).sku_id) +
  "&status=" +
  $("filter").value;
async function cards() {
  const seq = ++cardsSerial,
    item = $("pool").value,
    rows = item
      ? await api("cards?" + cardParams() + "&limit=51&offset=" + cardPage * 50)
      : [];
  if (seq !== cardsSerial) return;
  const rule = state.products.find((p) => ref(p) === item);
  text(
    "poolSummary",
    rule?.mode === "card"
      ? (rule.enabled ? "已启用" : "已停用") +
          " · 未使用 " +
          rule.stock +
          " 张 · 阈值 " +
          rule.threshold
      : "请选择卡密商品",
  );
  table(
    "cardRows",
    rows
      .slice(0, 50)
      .map((c) => [
        "#" + c.id,
        status(c.status),
        c.order_id,
        c.buyer_id,
        fmt(c.used_at),
        c.status === "unused" || c.status === "manual"
          ? button(c.status === "manual" ? "核对出库" : "出库或作废",
              () => withdraw(item, c))
          : "—",
      ]),
    "没有匹配的记录",
  );
  $("previous").disabled = !cardPage;
  $("next").disabled = rows.length <= 50;
  $("import").disabled = !state.products.some(
    (p) => ref(p) === item && p.mode === "card",
  );
  $("byCode").disabled = !item;
  $("download").disabled = $("filter").value === "quarantine" || !rows.length;
}
for (const id of ["pool", "filter"])
  bind(
    id,
    () => {
      cardPage = 0;
      return cards();
    },
    "change",
  );
for (const [id, step] of [
  ["previous", -1],
  ["next", 1],
]) {
  bind(id, async () => {
    const before = cardPage;
    cardPage = Math.max(0, cardPage + step);
    try {
      await cards();
    } catch (err) {
      cardPage = before;
      $(id).disabled = false;
      throw err;
    }
  });
}
bind("import", () => {
  text(
    "importHint",
    "商品 " + $("pool").value + " · 全库去重，补货后缺货订单将继续发送。",
  );
  $("importModal").showModal();
});
$("importModal").addEventListener("close", () => $("addCards").reset());
bind(
  "cardFile",
  async () => {
    const file = $("cardFile").files[0];
    if (!file) return;
    if (file.size > 4 * 1024 * 1024) throw Error("文件过大，请分批导入");
    const contents = new TextDecoder("utf-8", { fatal: true }).decode(
      await file.arrayBuffer(),
    );
    if ($("importModal").open && file === $("cardFile").files[0])
      field("addCards", "lines").value = contents;
  },
  "change",
);
form("addCards", async () => {
  const payload = {
    ...parts($("pool").value),
    lines: value("addCards", "lines"),
  };
  const r = await api("cards/preview", "POST", payload);
  if (!$("importModal").open || payload.lines !== value("addCards", "lines"))
    return;
  const summary =
    "商品 " +
    itemLabel(payload) +
    " · 共 " +
    r.total +
    " 条\n预计新增 " +
    r.new +
    " 条，文件内重复 " +
    r.in_file +
    " 条，库中已有 " +
    r.in_db +
    " 条。";
  if (!r.new) return toast("没有新卡密，已跳过重复 " + r.total + " 条");
  if (
    !confirm(
      summary +
        "\n当前缺货 " +
        r.waiting +
        " 单，补货后可能自动发货。确认导入？",
    )
  )
    return;
  const res = await api("cards", "POST", payload);
  $("importModal").close();
  cardPage = 0;
  $("filter").value = "all";
  await refresh(true);
  toast("已导入 " + res.added + " 条，跳过重复 " + res.duplicates + " 条");
});
let withdrawal;
function withdrawalMode() {
  const manual = value("withdrawForm", "action") === "manual";
  show("withdrawOrderLine", manual);
  field("withdrawForm", "order_id").required = manual;
  text("withdrawHint", withdrawal?.review
    ? "只核对已出库的卡密，不再扣减库存。"
    : manual
      ? "仅限一单一码。验证后永久移出自动库存并显示卡密，不会向平台发送消息。"
      : "作废后无法恢复、导出或重新导入这张卡密。");
}
function withdraw(item, card = {}) {
  if (!item) return;
  withdrawal = { item, id: card.id, review: card.status === "manual" };
  $("withdrawForm").reset();
  text("withdrawTarget", "商品 " + itemLabel(parts(item)) + (card.id ? " · #" + card.id : ""));
  show("withdrawCodeLine", !card.id);
  field("withdrawForm", "code").required = !card.id;
  field("withdrawForm", "order_id").value = card.order_id || "";
  field("withdrawForm", "order_id").readOnly = withdrawal.review;
  field("withdrawForm", "action").disabled = withdrawal.review;
  withdrawalMode();
  $("withdrawModal").showModal();
}
bind("byCode", () => withdraw($("pool").value));
bind(field("withdrawForm", "action"), withdrawalMode, "change");
$("withdrawModal").addEventListener("close", () => $("withdrawForm").reset());
$("withdrawReceipt").addEventListener("close", () => {
  $("receiptCode").value = "";
  text("receiptHint", "");
});
form("withdrawForm", async () => {
  const { item, id, review } = withdrawal;
  const action = value("withdrawForm", "action");
  const payload = { ...parts(item), action };
  if (id) payload.card_id = id;
  else payload.code = value("withdrawForm", "code");
  if (action === "manual") payload.order_id = value("withdrawForm", "order_id");
  $("withdrawModal").close();
  const reason = review ? "核对原出库记录" : action === "manual" ? "确认手工出库" : "确认永久作废";
  const auth = await verifyAdmin(reason + " · 商品 " + item +
    (id ? " · #" + id : " · 按完整卡密匹配") + (payload.order_id ? " · 订单 " + payload.order_id : ""));
  if (!auth) return;
  const result = await api("cards/withdraw", "POST", payload, false, auth);
  if (result.action === "manual") {
    text("receiptHint", (result.duplicate ? "此前已出库，请勿重复交付" : "已出库") +
      " · #" + result.card_id + " · 订单 " + payload.order_id);
    $("receiptCode").value = result.code;
    $("withdrawReceipt").showModal();
  } else toast(result.duplicate ? "此前已作废" : "卡密已永久作废");
  await refresh(true);
});
bind("download", async () => {
  const params = cardParams(),
    item = $("pool").value,
    filter = $("filter").value;
  const admin = await verifyAdmin(
    "将下载商品 " +
      item +
      " 的" +
      (filter === "all" ? "全部" : statuses[filter]) +
      "明文卡密。请妥善保管文件。",
  );
  if (!admin) return;
  const blob = await api(
    "cards/export?" + params,
    "POST",
    undefined,
    true,
    admin,
  );
  const a = node("a");
  a.href = URL.createObjectURL(blob);
  a.download = item.replace(":", "-") + "-" + filter + ".txt";
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 3000);
});
async function replies() {
  const rules = await api("replies");
  $("replyList").replaceChildren(
    ...rules.map((r) =>
      row(
        r.keyword +
          " · " +
          (r.match === "exact" ? "精确" : "包含") +
          (r.enabled ? "" : " · 停用"),
        r.answer,
        button("编辑", () => fill("reply", r)),
        button("删除", async () => {
          if (confirm("删除此规则？")) {
            await api("replies/" + r.id, "DELETE");
            $("reply").reset();
            await replies();
          }
        }),
      ),
    ),
  );
  if (state.web) for (const el of $("replyList").querySelectorAll("button")) el.disabled = true;
  if (!rules.length) text("replyList", "暂无规则");
}
form("reply", async () => {
  const r = data("reply");
  r.id = Number(r.id) || null;
  r.enabled = field("reply", "enabled").checked;
  await api("replies", "PUT", r);
  $("reply").reset();
  await replies();
  toast("规则已保存");
});
function channel() {
  const sel = field("prefs", "channel");
  for (const opt of sel.options) {
    if (opt.value !== "off") {
      opt.disabled = Boolean(workspace && (state?.mock || !["bark", "wecom"].includes(opt.value)));
    }
  }
  if (workspace && state?.mock && sel.value !== "off") sel.value = "off";
  const c = value("prefs", "channel");
  show("endpointLine", c !== "off");
  show("chatLine", c === "telegram");
  show(
    "test",
    Boolean(
      state?.settings?.configured &&
        state?.settings?.channel !== "off" &&
        c === state.settings.channel &&
        !dirtyPrefs,
    ),
  );
  text(
    "channelHint",
    workspace && state?.mock
      ? "模拟工作区仅保留站内通知；开通实单席位后可配置 Bark 或企业微信脱敏异常告警。"
      : {
          off: "仅保留本地通知。保存后清除原渠道凭据。",
          telegram: "请输入 Bot Token 和 Chat ID。",
          bark: "填写 https://api.day.app/<设备Key>，仅推送脱敏异常与恢复摘要。",
          wecom: "填写企业微信机器人的完整 Webhook 地址（qyapi.weixin.qq.com）。",
          webhook: "公网 HTTPS 443，接收 JSON 文本字段 text。",
        }[c],
  );
}
bind("imTest", async () => {
  try {
    await api("account/test-im", "POST");
    toast("私信连接成功，未发送消息");
  } finally {
    await refresh(true);
  }
});
function reviewHint(web) {
  return web.review_count
    ? "另有 " + web.review_count + " 笔状态待核对，不自动处理。"
    : "";
}
function renderWeb() {
  const w = state.web;
  if (!w) return;
  text(
    "webStatus",
    !state.online
      ? state.connection.retry_at
        ? "重连中"
        : "未连接"
      : w.enabled
        ? "自动发货中"
        : "只读监听",
  );
  text(
    "webScan",
    !state.online
      ? "请先完成登录态和已售订单查询。"
      : "卖家 " +
          w.seller +
          " · 最近检查 " +
          fmt(w.last_scan) +
          " · 已查 " +
          w.scanned +
          " 笔，待发货 " +
          w.waiting +
          " 笔。" +
          (w.zero_verified ? "已复核第二页。" : "") +
          reviewHint(w) +
          (w.enabled ? "自动处理起点 " + fmt(w.since) + "。" : ""),
  );
  const active = state.products.filter((p) => p.enabled),
    empty = active.filter((p) => p.mode === "card" && !p.stock);
  text(
    "readiness",
    [
      !state.online
        ? "请先检测登录状态"
        : !active.length
          ? "下一步 · 添加并启用商品"
          : !w.im_checked
            ? "下一步 · 检测私信连接"
            : w.enabled
              ? "正在处理符合条件的新订单"
              : "请核对商品和库存后再开启",
      "已启用 " +
        active.length +
        " 个商品 · " +
        empty.length +
        " 个缺货 · " +
        (state.settings.configured ? "已配置通知" : "仅本地通知"),
      state.online && w.excluded
        ? "有 " + w.excluded + " 笔待发货订单不符合自动处理条件，请到平台核对。"
        : "",
    ]
      .filter(Boolean)
      .join("\n"),
  );
  show("imTest", state.online);
  text(
    "imHint",
    w.im_checked
      ? "私信上次连接成功 " +
          fmt(w.im_checked) +
          "。连接测试不会向买家发送消息。"
      : "仅检测私信注册，不创建会话，不向买家发消息。",
  );
  show("arm", state.online && !w.enabled && active.length > 0);
  show("disarm", w.enabled);
  const st = { 1: "尚未付款", 2: "待发货", 3: "已发货", 4: "交易完成" };
  $("webOrders").replaceChildren(
    ...(state.online ? w.recent : []).map((r) =>
      row(
        "订单尾号 " + r.tail + " · 商品 " + r.item_id,
        fmt(r.created) +
          (r.state === "2" && r.excluded ? " · " + r.excluded : ""),
        r.needs_review
          ? tag("待核对 · 状态码 " + r.state, "warn")
          : tag(st[r.state] || "其他状态"),
      ),
    ),
  );
}
for (const [id, enabled] of [
  ["arm", true],
  ["disarm", false],
  ["stopNow", false],
])
  bind(id, async () => {
    const message = enabled
      ? "确认这些商品适用无需寄件？检查私信权限后，将自动向新订单买家发送实际交付内容，并提交无需寄件。"
      : "停止自动发货？待发、缺货及未绑定订单将转为人工处理。";
    const auth = enabled ? await verifyAdmin(message) : token;
    if (!auth || (!enabled && !confirm(message + "已提交的平台请求无法撤回。")))
      return;
    try {
      await api("account/automatic/" + enabled, "POST", undefined, false, auth);
      toast(enabled ? "自动发货已开启" : "已停止自动发货");
    } finally {
      await refresh(true);
    }
  });
function settings() {
  show("webInfo", !!state.web);
  if (!dirtyPrefs) {
    $("prefs").reset();
    fill("prefs", state.settings);
    channel();
  }
  text(
    "cookieHint",
    state.mock
      ? "模拟模式无需真实 Cookie。使用模拟掉线测试暂停和告警。"
      : state.web
        ? "仅填写你本人有权使用的闲鱼网页会话。保存后先核对脱敏账号和最近订单。" +
          (state.settings.cookie ? "已加密保存。" : "尚未配置。")
        : "仅在可信自有网关中使用。" +
          (state.settings.cookie ? "已配置 Cookie。" : "尚未配置 Cookie。"),
  );
}
bind(
  field("prefs", "channel"),
  () => {
    field("prefs", "endpoint").value = "";
    field("prefs", "chat_id").value = "";
    channel();
  },
  "change",
);
$("prefs").addEventListener("input", () => {
  dirtyPrefs = true;
});
form("prefs", async () => {
  const payload = data("prefs");
  const auth =
    workspace && (payload.channel !== "off" || state.settings.configured)
      ? await verifyAdmin(
          payload.channel === "off"
            ? "确认关闭手机告警？关闭后只保留站内通知。"
            : "确认启用或更新手机告警？仅发送脱敏异常与恢复摘要。",
        )
      : token;
  if (!auth) return;
  await api("settings", "PUT", payload, false, auth);
  dirtyPrefs = false;
  await refresh(true);
  settings();
  toast("设置已保存");
});
bind("test", async () => {
  await api("notify/test", "POST");
  toast("通知渠道已确认");
});
async function account(cookie) {
  $("account").reset();
  const res = await api("account", "POST", { cookie });
  await refresh();
  settings();
  toast(res.reason, !res.online);
}
form("account", () => account(value("account", "cookie") || null));
bind("clear", () => {
  if (confirm("清除已保存的 Cookie？")) return account("");
});
bind("offline", async () => {
  await api("mock/offline", "POST");
  await refresh();
  toast("模拟掉线，任务已暂停");
});
setInterval(async () => {
  if (
    !state ||
    document.hidden ||
    (view !== "home" && !(view === "settings" && state.web)) ||
    document.querySelector("dialog[open]")
  )
    return;
  try {
    await refresh();
  } catch {
    show("banner", true);
    text("banner", "无法刷新，请检查连接。当前显示上次数据。");
    text("online", "连接中断");
  }
}, 2500);

let showAllFiles = false;
let acceptanceSerial = 0;
function clearVerdict() {
  acceptanceSerial++;
  $("verdict").replaceChildren();
}
function clearSample() {
  clearVerdict();
  $("sample").value = "";
  $("sampleResult").replaceChildren();
}
function renderReport(id, r, offline = false) {
  const box = $(id);
  if (!r) {
    box.replaceChildren(
      node("p", "暂无已售快照。可展开下方样本分析，先检查字段与规则。"),
    );
    return;
  }
  const title = node("div", null, "bar");
  title.append(
    node("h3", offline ? "样本分析" : "最近已售快照"),
    tag(r.total + " 笔 · " + fmt(r.at)),
  );
  box.replaceChildren(title);
  if (offline)
    box.append(
      node("p", "样本未核实当前卖家、启用时间、库存和私信，结果仅供排查。"),
    );
  if (r.failure) box.append(node("p", r.failure, "sample warn"));
  if (r.zero_verified)
    box.append(
      node("p", "平台总数为零但返回了订单，已复核第二页为空且无下页。"),
    );
  for (const [why, n] of Object.entries(r.reasons))
    box.append(
      row(why, "", tag(n + " 笔", why === "字段与规则相符" ? "good" : "warn")),
    );
  const list = node("details", null, "fold");
  list.append(node("summary", "字段类型与前 10 笔判定"));
  for (const v of r.detail)
    list.append(
      row(
        "第 " +
          v.row +
          " 笔 · " +
          v.spec +
          (v.status ? " · 状态码 " + v.status : ""),
        v.reason,
      ),
    );
  for (const [name, counts] of Object.entries(r.fields))
    list.append(
      row(
        name,
        Object.entries(counts)
          .map(([k, n]) => k + " " + n)
          .join(" · ") || "—",
      ),
    );
  box.append(list);
}
bind("reportFile", async () => {
  const d = await api("diagnostics");
  const a = node("a");
  a.href = URL.createObjectURL(
    new Blob([JSON.stringify(d, null, 2)], { type: "application/json" }),
  );
  a.download = "harvey-diagnostics.json";
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 3000);
});
function drawDiagnostics(d) {
  show("reportFile", d.direct);
  showRuntime(d.runtime);
  $("liveChoice").disabled = !d.direct || !d.online || !!state.web?.enabled;
  $("inspect").hidden = !d.direct || !d.online;
  text(
    "diagHint",
    d.direct
      ? "私信状态 · " +
          d.im +
          "。只读检查不收单、不发消息，异常时会按连接策略暂停任务。"
      : "当前模式不连接闲鱼网页端。可以先用样本检查字段和金额。",
  );
  const workerNames = {
    step: "发货",
    probe: "心跳",
    reconnect: "重连",
    push: "推送",
    poll: "轮询",
    backup_tick: "备份",
    metrics: "资源监测",
  };
  $("workers").replaceChildren(
    ...d.workers.map((w) =>
      tag(
        (workerNames[w.name] || w.name) + (w.healthy ? "正常" : "异常"),
        w.healthy ? "good" : "warn",
      ),
    ),
  );
  renderReport("snapshot", d.snapshot);
  $("trace").replaceChildren(
    ...d.trace.map((t) =>
      row(
        t.stage + " · " + t.outcome,
        fmt(t.at) + " · " + t.ms + " ms",
        tag(t.http ? "HTTP " + t.http : "无响应"),
      ),
    ),
  );
  if (!d.trace.length) text("trace", "暂无记录");
}
const backupNames = {
  manual: "手动备份",
  auto: "自动备份",
  rollback: "恢复前快照",
  upgrade: "升级前快照",
};
async function fileAction(file, action) {
  const download = action === "download";
  const remove = action === "remove";
  if (remove && !window.confirm("请确认已下载并保存 " + file.name + "。永久删除该手动快照？")) return;
  const master = await verifyAdmin(
    (remove ? "永久删除该手动快照" : download ? "下载加密快照" : "校验快照") +
      " · " +
      fmt(file.at) +
      "。恢复须由运营人员使用对应密钥操作。",
  );
  if (!master) return;
  const r = await api(
    "backups/" + file.name + "/" + action,
    "POST",
    undefined,
    download,
    master,
  );
  if (remove) return backups();
  if (!download) {
    text(
      "backupHint",
      "校验通过 · " +
        fmt(file.at) +
        " · " +
        r.orders +
        " 条订单与消息，" +
        r.cards +
        " 张卡密" +
        (r.legacy ? " · 旧版库" : ""),
    );
    return;
  }
  const a = node("a");
  a.download = file.name;
  a.href = URL.createObjectURL(r);
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 3000);
}
async function backups() {
  const b = await api("backups");
  text(
    "backupHint",
    b.files.length +
      " 份快照 · 当前隔离 " +
      b.quarantine +
      " 张卡密" +
      (b.files.length ? " · 最近 " + fmt(b.files[0].at) : ""),
  );
  text(
    "recoveryPath",
    "快照目录为数据卷下的 " +
      b.mode +
      "/backups/。请联系运营人员按 Cloud 运维手册中的单席位流程恢复。",
  );
  const files = showAllFiles ? b.files : b.files.slice(0, 5);
  $("backupList").replaceChildren(
    ...files.map((file) =>
      row(
        backupNames[file.kind] + " · " + fmt(file.at),
        (file.size / 1024).toFixed(1) + " KB · " + file.name,
        button("校验", () => fileAction(file, "verify")),
        button("下载", () => fileAction(file, "download")),
        ...(file.kind === "manual" && file !== b.files.find((row) => row.kind === "manual")
          ? [button("删除", () => fileAction(file, "remove"))] : []),
      ),
    ),
  );
  show("moreBackups", b.files.length > 5);
  text("moreBackups", showAllFiles ? "收起" : "显示全部备份");
}
async function operations() {
  await Promise.all([api("diagnostics").then(drawDiagnostics), backups()]);
}
bind("inspect", async () => {
  try {
    drawDiagnostics(await api("diagnostics/probe", "POST"));
    toast("只读检查完成");
  } finally {
    await refresh(true);
  }
});
bind("backupNow", async () => {
  const master = await verifyAdmin(
    "备份当前数据库。请妥善保管下载的加密文件，恢复时联系运营人员。",
  );
  if (!master) return;
  await api("backups", "POST", undefined, false, master);
  await backups();
  toast("已加密备份并验证完整性");
});
bind("moreBackups", async () => {
  showAllFiles = !showAllFiles;
  await backups();
});
bind("clearSample", clearSample);
bind("demoSample", () => {
  clearSample();
  $("sample").value = JSON.stringify(
    {
      items: [
        {
          bizOrderId: "100001",
          auctionId: "900001",
          buyerId: "600001",
          skuId: "9901",
          buyAmount: 2,
          totalFee: "17.00",
          currency: "CNY",
          orderStatus: 2,
          orderStatusMsg: "等待卖家发货",
          fastRefund: false,
          createTime: Date.now(),
        },
      ],
      nextPage: false,
    },
    null,
    2,
  );
});
bind("analyze", async () => {
  const sample = $("sample").value.trim();
  if (!sample) return toast("请先填入已脱敏的单页样本", true);
  clearSample();
  const r = await api("diagnostics/analyze", "POST", { sample });
  if (view === "operations") renderReport("sampleResult", r, true);
});

// Use integer amounts returned by the server for accounting. Chart coordinates are display only.
const yuan = (n) => (n == null ? "—" : "¥" + n);
let series = [],
  casePage = 0,
  caseVersion = 0,
  caseOrder = "",
  caseSerial = 0,
  chartSerial = 0;
const caseLabels = {
  investigate: "开始核查",
  resolve: "完成核查",
  record_refund: "登记累计退款",
  reopen: "重新核查",
  refunding: "退款处理中",
  refund_reported: "平台提示退款成功",
  unclear: "售后证据不完整",
  terms: "规格或金额异常",
  identity: "身份冲突",
  unknown_im: "私信待查",
  elsewhere: "平台已有发货记录",
  closed: "交易关闭",
};
function drawCase(j) {
  const c = j.case;
  caseOrder = j.order_id;
  caseVersion = c?.version || 0;
  text(
    "refundHint",
    "实付 " +
      yuan(j.paid_total) +
      "，已有退款 " +
      yuan(c?.refund || "0.00") +
      "。填写退款后的累计金额，保存后不支持调减。",
  );
  $("caseBox").hidden =
    j.mode === "reply" || ["sending", "im_ack"].includes(j.status);
  $("caseBox").open = !!c || view === "care";
  const choices = !c
    ? ["investigate"]
    : c.state === "resolved"
      ? ["reopen"]
      : [
          ...(c.state === "open" ? ["investigate"] : []),
          ...(j.paid_total &&
          j.paid_total === j.expected_total &&
          Number(j.paid_total) > Number(c.refund)
            ? ["record_refund"]
            : []),
          "resolve",
        ];
  if (c?.state === "working" && choices.includes("record_refund"))
    choices.reverse();
  $("decision").reset();
  field("decision", "action").replaceChildren(
    ...choices.map((k) => new Option(caseLabels[k], k)),
  );
  refundLine();
  $("caseCurrent").replaceChildren(
    ...(c
      ? [
          row(
            c.reason,
            "累计退款 " + yuan(c.refund),
            tag(c.label, c.state === "resolved" ? "good" : "warn"),
          ),
        ]
      : []),
  );
  $("caseEntries").replaceChildren(
    ...(c?.entries || []).map((x) =>
      row(
        x.action + " · " + fmt(x.at),
        x.memo || "系统记录",
        tag(yuan(x.refund)),
      ),
    ),
  );
}
function refundLine() {
  const yes = value("decision", "action") === "record_refund";
  show("refundLine", yes);
  show("refundHint", yes);
  field("decision", "refund").required = yes;
  if (!yes) field("decision", "refund").value = "";
}
field("decision", "action").addEventListener("change", refundLine);
$("detail").addEventListener("close", () => {
  $("decision").reset();
  $("caseEntries").replaceChildren();
  caseOrder = "";
});
form("decision", async () => {
  const input = data("decision"),
    id = caseOrder;
  if (
    !id ||
    !confirm(
      caseLabels[input.action] +
        " · " +
        id +
        (input.refund ? " · 累计 ¥" + input.refund : "") +
        "？仅登记本地处理结果，不发起平台退款。",
    )
  )
    return;
  await api("aftercare", "POST", {
    order_id: id,
    version: caseVersion,
    ...input,
  });
  if ($("detail").open && id === caseOrder) await detail(id);
  await refresh(true);
  toast("核查记录已保存");
});
async function cases() {
  const seq = ++caseSerial;
  const r = await api(
    "aftercare?status=" + $("caseFilter").value + "&offset=" + casePage * 50,
  );
  if (seq !== caseSerial) return;
  if (!r.cases.length && casePage) {
    casePage--;
    return cases();
  }
  $("caseList").replaceChildren(
    ...r.cases.map((j) =>
      row(
        j.case.reason + " · " + itemLabel(j),
        j.order_id +
          " · " +
          fmt(j.case.updated_at) +
          "\n实付 " +
          yuan(j.paid_total || null) +
          " · 登记退款 " +
          yuan(j.case.refund),
        tag(j.case.label, j.case.state === "resolved" ? "good" : "warn"),
        button("详情", () => detail(j.order_id)),
      ),
    ),
  );
  if (!r.cases.length) text("caseList", "当前没有符合条件的订单");
  $("casePrev").disabled = !casePage;
  $("caseNext").disabled = !r.more;
}
bind(
  "caseFilter",
  async () => {
    casePage = 0;
    await cases();
  },
  "change",
);
bind("casePrev", async () => {
  casePage--;
  await cases();
});
bind("caseNext", async () => {
  casePage++;
  await cases();
});
function svgNode(type, attrs) {
  const n = document.createElementNS("http://www.w3.org/2000/svg", type);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
  return n;
}
function plot(id, values, index = -1) {
  const div = $(id);
  const w = Math.max(220, div.clientWidth || 500),
    h = id === "trend" ? 170 : 95;
  const max = Math.max(...values, 0);
  if (!max) {
    div.replaceChildren(node("small", "所选范围暂无此项数据"));
    return;
  }
  const svg = svgNode("svg", {
    viewBox: "0 0 " + w + " " + h,
    preserveAspectRatio: "none",
    "aria-hidden": "true",
  });
  const scale = (n) =>
    n >= 100000000
      ? Number((n / 100000000).toFixed(1)) + "亿"
      : n >= 10000
        ? Number((n / 10000).toFixed(1)) + "万"
        : String(Number(n.toFixed(2)));
  const gutter = 15 + 7 * Math.max(scale(max).length, scale(max / 2).length),
    step = (w - gutter) / values.length,
    inner = h - 22;
  for (let i = 0; i <= 4; i++) {
    const y = 11 + (inner * i) / 4;
    if (
      i === 0 ||
      i === 4 ||
      (i === 2 &&
        max >= 2 &&
        (id !== "trend" ||
          !["orders", "consumed"].includes($("trendType").value) ||
          max % 2 === 0))
    ) {
      const label = svgNode("text", {
        x: gutter - 8,
        y: y + 4,
        "text-anchor": "end",
        fill: "#526f70",
        "font-size": 11,
      });
      label.textContent = scale((max * (4 - i)) / 4);
      svg.append(label);
    }
    svg.append(
      svgNode("line", {
        x1: gutter,
        x2: w,
        y1: y,
        y2: y,
        stroke: "#dae6e2",
        "stroke-dasharray": "4 5",
      }),
    );
  }
  const width = Math.min(54, step * 0.7);
  values.forEach((v, i) => {
    const height = Math.max(2, (inner * v) / max);
    const rect = svgNode("rect", {
      x: gutter + step * i + (step - width) / 2,
      y: 11 + inner - height,
      width,
      height,
      rx: Math.min(width / 4, 6),
      fill: i === index ? "#0e6755" : v ? "#8acbb8" : "#cbd9d7",
    });
    const title = svgNode("title", {});
    title.textContent = index >= 0 ? series[i].date + " · " + v : v + " MiB";
    rect.append(title);
    svg.append(rect);
  });
  if (index >= 0)
    svg.addEventListener("click", (e) => {
      const box = svg.getBoundingClientRect();
      const x = ((e.clientX - box.left) * w) / box.width - gutter;
      if (x < 0) return;
      $("dayPicker").value = Math.min(values.length - 1, Math.floor(x / step));
      trend();
    });
  div.replaceChildren(svg);
}
function trend() {
  if (!series.length) return;
  const key = $("trendType").value,
    i = Number($("dayPicker").value),
    day = series[i];
  plot(
    "trend",
    series.map((d) => Number(d[key])),
    i,
  );
  text(
    "dayDetail",
    day.date +
      " · " +
      day.orders +
      " 单 / " +
      day.units +
      " 件 · 净销售额 " +
      yuan(day.net) +
      " · 登记退款 " +
      yuan(day.refunds) +
      " · 消耗 " +
      day.consumed +
      " 张卡密",
  );
}
async function sales() {
  const seq = ++chartSerial,
    d = await api("analytics?days=" + $("salesRange").value);
  if (seq !== chartSerial) return;
  const t = d.totals;
  for (const field of ["net", "gross", "profit"]) text(field, yuan(t[field]));
  text("salesCount", t.orders + " 笔已发货 · " + t.units + " 件");
  text("returns", "累计退款 " + yuan(t.refunds));
  text("cost", "已知成本 " + yuan(t.cost));
  text("consumed", t.consumed + " 张");
  show("incomplete", t.missing_price + t.missing_cost > 0);
  text(
    "incomplete",
    t.missing_price +
      " 笔缺少核价记录，" +
      t.missing_cost +
      " 笔缺少成本。金额只含已核价订单，本期毛利暂不显示。",
  );
  series = d.daily;
  $("dayPicker").max = series.length - 1;
  $("dayPicker").value = series.length - 1;
  text("fromDay", series[0].date);
  text("lastDay", series.at(-1).date);
  trend();
  table(
    "rankings",
    d.ranking.map((p) => [
      p.title + " · " + itemLabel(p),
      String(p.units),
      yuan(p.gross),
      yuan(p.refunds),
      yuan(p.net),
      yuan(p.profit),
      String(p.consumed),
    ]),
    "暂无已发货或消耗记录",
  );
}
bind("salesRange", sales, "change");
$("trendType").addEventListener("change", trend);
$("dayPicker").addEventListener("input", trend);
const mib = (n) => (n == null ? "暂无数据" : (n / 1048576).toFixed(1) + " MiB");
let lastRuntime;
$("resourceHistory").addEventListener("toggle", () => {
  if ($("resourceHistory").open && lastRuntime) showRuntime(lastRuntime);
});
setInterval(async () => {
  if (
    view !== "operations" ||
    !state ||
    document.hidden ||
    document.querySelector("dialog[open]")
  )
    return;
  try {
    const d = await api("diagnostics");
    if (view === "operations") showRuntime(d.runtime);
  } catch {
    if (view === "operations")
      text("monitorStamp", "刷新失败 · 当前为上次记录");
  }
}, 60000);
function showRuntime(r) {
  lastRuntime = r;
  const s = r.sample;
  text(
    "monitorStamp",
    "已运行 " +
      Math.floor(r.uptime / 3600) +
      " 小时 " +
      (Math.floor(r.uptime / 60) % 60) +
      " 分 · " +
      fmt(s.at),
  );
  $("resources").replaceChildren(
    ...[
      ["常驻内存", mib(s.rss)],
      ["相对启动时", mib(r.rss_delta)],
      ["数据盘可用", mib(s.free)],
      ["数据库 / WAL", mib(s.db) + " / " + mib(s.wal)],
      ["文件描述符", s.fds ?? "—"],
    ].map(([k, v]) => {
      const n = node("div");
      n.append(node("small", k), node("strong", v));
      return n;
    }),
  );
  show("healthWarnings", r.warnings.length > 0);
  text("healthWarnings", r.warnings.join(" · "));
  text(
    "thresholds",
    "每分钟采样，图中显示最近 60 次。保留窗口峰值 " +
      mib(r.peak) +
      "。可用空间低于 " +
      mib(r.disk_warn) +
      " 或常驻内存连续 3 次较启动增长至少 " +
      mib(r.rss_warn) +
      " 会预警。",
  );
  plot(
    "rssPlot",
    r.recent.map((x) =>
      x.rss == null ? 0 : Number((x.rss / 1048576).toFixed(2)),
    ),
  );
}
bind("demoCheck", () => {
  $("demoSample").click();
  fill("accept", {
    source: "sample",
    tail: "0001",
    item_id: "900001",
    sku_id: "9901",
    quantity: 2,
    total: "17.00",
    fee_unit: "yuan",
    phase: "waiting",
  });
  $("verdict").replaceChildren();
  toast("已载入下方脱敏样本和对应的订单值");
});
$("accept").addEventListener("input", clearVerdict);
$("sample").addEventListener("input", clearVerdict);
form("accept", async () => {
  const p = data("accept");
  p.quantity = Number(p.quantity);
  if (p.source === "sample") {
    p.sample = $("sample").value.trim();
    if (!p.sample) {
      $("replay").open = true;
      return toast("先填入下方脱敏样本或载入演示单", true);
    }
  }
  if (p.source === "sample") clearSample();
  clearVerdict();
  const seq = acceptanceSerial;
  const r = await api("diagnostics/validate", "POST", p);
  if (view !== "operations" || seq !== acceptanceSerial) return;
  $("verdict").replaceChildren(
    node(
      "p",
      (r.passed ? "已核对字段一致" : "存在未通过项") +
        " · " +
        r.seller_link +
        "。" +
        r.unit_hint,
      "sample",
    ),
    ...Object.entries(r.checks).map(([k, ok]) =>
      row(k, "", tag(ok ? "一致" : "请核查", ok ? "good" : "warn")),
    ),
  );
});
