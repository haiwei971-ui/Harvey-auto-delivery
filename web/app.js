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
  card: "一单一码",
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
  used: "已绑定",
  unused: "未使用",
};
let token = "",
  state = null,
  view = "home",
  timer,
  jobPage = 0,
  cardPage = 0,
  waiting = false,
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
async function api(path, method = "GET", payload, download = false) {
  const response = await fetch("/api/" + path, {
    method,
    cache: "no-store",
    headers: {
      Authorization: "Bearer " + token,
      "Content-Type": "application/json",
    },
    body: payload === undefined ? undefined : JSON.stringify(payload),
  });
  if (!response.ok) {
    if (response.status === 401 && state) location.reload();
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
    if (button) button.disabled = true;
    try {
      await fn(e);
    } catch (err) {
      toast(err.message || "网络异常", true);
    } finally {
      if (
        button &&
        !["previous", "next", "prevJob", "nextJob"].includes(button.id)
      )
        button.disabled = false;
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
      : ["review", "empty", "failed", "unmapped", "im_only", "held"].includes(
            key,
          )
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
  for (const cells of rows) {
    const tr = node("tr");
    for (const cell of cells) {
      const td = node("td");
      td.append(cell ?? "—");
      tr.append(td);
    }
    body.append(tr);
  }
}
function options(select, products) {
  const selected = select.value;
  select.replaceChildren(
    ...products.map((p) => new Option(p.title + " · " + p.item_id, p.item_id)),
  );
  if (products.some((p) => p.item_id === selected)) select.value = selected;
}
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
  for (const id of ["simulate", "tryReply", "offline"]) show(id, d.mock);
  text("online", d.online ? "在线" : "已暂停");
  text("reason", d.reason);
  text("today", d.today);
  text("pending", d.pending);
  text("stock", d.stock);
  const pools = d.products.filter((p) => p.mode === "card");
  text(
    "shortage",
    pools.filter((p) => p.stock < p.threshold).length + " 个商品低于阈值",
  );
  if (d.web) renderWeb();
  show("banner", !d.online || d.mock || d.web);
  text(
    "banner",
    !d.online
      ? d.reason + "。请在系统设置中重新检测。"
      : d.web
        ? (d.web.enabled
            ? "自动发货已开启，"
            : "只读监听中，不发送消息、不扣库存。可在系统设置开启自动发货。") +
          "最近检查 " +
          fmt(d.web.last_scan) +
          " · 待发货 " +
          d.web.waiting +
          " 笔" +
          (d.web.more ? " · 仅覆盖近期订单，较早的订单请另行核对。" : "")
        : "模拟环境 · 不连接闲鱼。点击“模拟新订单”即可体验一单一码，请勿录入真实凭据。",
  );
  $("stockList").replaceChildren(
    ...pools.map((p) =>
      row(
        p.title,
        p.item_id + " · 阈值 " + p.threshold,
        tag(p.stock + " 张", p.stock < p.threshold ? "warn" : "good"),
      ),
    ),
  );
  if (!pools.length) text("stockList", "尚未添加卡密商品");
  $("alerts").replaceChildren(
    ...d.notices.map((n) =>
      row(n.message, fmt(n.created_at), status(n.status)),
    ),
  );
  if (!d.notices.length) text("alerts", "暂无通知");
}
async function jobs() {
  const list = waiting
    ? await api("pending?offset=" + jobPage * 50)
    : state.jobs;
  $("waiting").classList.toggle("active", waiting);
  $("recent").classList.toggle("active", !waiting);
  show("pageJobs", waiting);
  $("prevJob").disabled = !jobPage;
  $("nextJob").disabled = list.length < 50;
  table(
    "orders",
    list.map((j) => {
      let action = "—";
      if (["review", "unmapped", "im_only", "held"].includes(j.status)) {
        const bindRule = j.status === "unmapped";
        action = button(bindRule ? "绑定并发货" : "核对后归档", async () => {
          if (
            !confirm(
              (bindRule
                ? "按当前商品规则发送此订单？"
                : "已在平台核实送达或手动处理完毕？此操作不会再次发送。") +
                "\n" +
                j.order_id,
            )
          )
            return;
          await api("resolve", "POST", {
            order_id: j.order_id,
            action: bindRule ? "bind" : "confirm",
          });
          await refresh();
        });
      }
      const delay = Math.ceil(j.due - Date.now() / 1000);
      const badge =
        j.status === "queued" && delay > 0
          ? tag("等待 " + delay + " 秒")
          : status(j.status);
      return [
        fmt(j.created_at),
        j.order_id,
        j.item_id,
        modes[j.mode],
        String(j.attempts),
        badge,
        action,
      ];
    }),
    waiting
      ? "暂无待处理记录"
      : "还没有记录" +
          (state.mock ? "，点击右上方的“模拟新订单”开始测试。" : "。"),
  );
}
async function refresh(full = false) {
  const serial = ++sequence;
  const d = await api("dashboard");
  if (serial !== sequence) return;
  state = d;
  dashboard();
  if (view === "home") await jobs();
  if (full) {
    if (view === "products") products();
    if (view === "cards") {
      options($("pool"), state.products);
      await cards();
    }
    if (view === "replies") await replies();
    if (view === "settings") settings();
  }
}
form("auth", async () => {
  token = value("auth", "token");
  await refresh(true);
  $("auth").reset();
  show("login", false);
  show("console", true);
});
bind("logout", () => {
  token = "";
  location.reload();
});
bind("refresh", () => refresh(true));
document.querySelectorAll("[data-view]").forEach((el) =>
  bind(el, async () => {
    view = el.dataset.view;
    document
      .querySelectorAll("section")
      .forEach((s) => (s.hidden = s.id !== view));
    document.querySelectorAll("nav button").forEach((b) => {
      b.classList.toggle("active", b.dataset.view === view);
      if (b.dataset.view === view) text("heading", b.textContent);
    });
    await refresh(true);
  }),
);
bind("waiting", () => {
  waiting = true;
  jobPage = 0;
  return jobs();
});
bind("recent", () => {
  waiting = false;
  return jobs();
});
bind("prevJob", () => {
  jobPage--;
  return jobs();
});
bind("nextJob", () => {
  jobPage++;
  return jobs();
});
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
    item_id,
    buyer_id,
    ...(kind === "paid"
      ? { order_id: reference }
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
  const box = $("risk"),
    parts = field("product", "template").value.split(
      /(微信|QQ|加群|私下交易)/gi,
    );
  box.replaceChildren("检测到引流词，请确认符合平台规则。\n");
  parts.forEach((v, i) => box.append(i % 2 ? node("mark", v) : v));
  box.hidden = parts.length < 2;
  return !box.hidden;
}
bind(field("product", "template"), risk, "input");
bind(
  "product",
  () => {
    field("product", "item_id").readOnly = false;
    show("risk", false);
  },
  "reset",
);
function products() {
  const list = $("productList");
  list.replaceChildren(
    ...state.products.map((p) =>
      row(
        p.title,
        p.item_id + " · " + modes[p.mode],
        tag(p.enabled ? "启用" : "停用", p.enabled ? "good" : ""),
        button("编辑", async () => {
          const info = await api("products/" + p.item_id);
          fill("product", { ...p, ...info });
          field("product", "item_id").readOnly = true;
          risk();
        }),
      ),
    ),
  );
  if (!state.products.length) list.textContent = "请先添加商品";
}
form("product", async () => {
  const p = data("product");
  p.enabled = field("product", "enabled").checked;
  if (
    !field("product", "item_id").readOnly &&
    state.products.some((x) => x.item_id === p.item_id) &&
    !confirm("该商品 ID 已存在，覆盖原规则？")
  )
    return;
  if (risk() && !confirm("模板中存在高风险引流词，确认保存？")) return;
  await api("products", "PUT", p);
  $("product").reset();
  await refresh(true);
  toast("商品已保存");
});
const cardParams = () =>
  "item_id=" +
  encodeURIComponent($("pool").value) +
  "&status=" +
  $("filter").value;
async function cards() {
  const item = $("pool").value,
    rows = item
      ? await api("cards?" + cardParams() + "&offset=" + cardPage * 50)
      : [];
  table(
    "cardRows",
    rows.map((c) => [
      "#" + c.id,
      status(c.status),
      c.order_id,
      c.buyer_id,
      fmt(c.used_at),
    ]),
    "没有匹配的记录",
  );
  $("previous").disabled = !cardPage;
  $("next").disabled = rows.length < 50;
  $("import").disabled = !state.products.some(
    (p) => p.item_id === item && p.mode === "card",
  );
  $("download").disabled = !rows.length;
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
bind("previous", () => {
  cardPage--;
  return cards();
});
bind("next", () => {
  cardPage++;
  return cards();
});
bind("import", () => {
  text(
    "importHint",
    "商品 " + $("pool").value + " · 全库去重，补货后缺货订单将继续发送。",
  );
  $("importModal").showModal();
});
$("importModal").addEventListener("close", () => $("addCards").reset());
form("addCards", async () => {
  const res = await api("cards", "POST", {
    item_id: $("pool").value,
    lines: value("addCards", "lines"),
  });
  $("importModal").close();
  cardPage = 0;
  $("filter").value = "all";
  await refresh(true);
  toast("已导入 " + res.added + " 条，跳过重复 " + res.duplicates + " 条");
});
bind("download", async () => {
  if (!confirm("将导出该商品全部符合筛选条件的明文卡密，请妥善保管。继续？"))
    return;
  const blob = await api(
    "cards/export?" + cardParams(),
    "POST",
    undefined,
    true,
  );
  const a = node("a");
  a.href = URL.createObjectURL(blob);
  a.download = $("pool").value + "-" + $("filter").value + ".txt";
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
  const c = value("prefs", "channel");
  show("endpointLine", c !== "off");
  show("chatLine", c === "telegram");
  text(
    "channelHint",
    {
      off: "仅保留本地通知。保存后清除原渠道凭据。",
      telegram: "请输入 Bot Token 和 Chat ID。",
      bark: "填写含设备 Key 的 HTTPS 地址。",
      wecom: "填写企业微信机器人的完整 Webhook 地址。",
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
function renderWeb() {
  const w = state.web;
  if (!w) return;
  text(
    "webStatus",
    !state.online ? "未连接" : w.enabled ? "自动发货中" : "只读监听",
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
          (w.enabled ? "自动处理起点 " + fmt(w.since) + "。" : ""),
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
  show("arm", state.online && !w.enabled);
  show("disarm", w.enabled);
  const st = { 1: "尚未付款", 2: "待发货", 3: "已发货", 4: "交易完成" };
  $("webOrders").replaceChildren(
    ...(state.online ? w.recent : []).map((r) =>
      row(
        "订单尾号 " + r.tail + " · 商品 " + r.item_id,
        fmt(r.created),
        tag(st[r.state] || "其他状态"),
      ),
    ),
  );
}
for (const [id, enabled] of [
  ["arm", true],
  ["disarm", false],
])
  bind(id, async () => {
    const message = enabled
      ? "确认这些商品适用无需寄件？检查私信权限后，将自动向新订单买家发送实际交付内容，并提交无需寄件。"
      : "停止自动发货？待发、缺货及未绑定订单将转为人工处理。";
    if (!confirm(message)) return;
    try {
      await api("account/automatic/" + enabled, "POST");
      toast(enabled ? "自动发货已开启" : "已停止自动发货");
    } finally {
      await refresh(true);
    }
  });
function settings() {
  show("webInfo", !!state.web);
  $("prefs").reset();
  fill("prefs", state.settings);
  channel();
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
form("prefs", async () => {
  await api("settings", "PUT", data("prefs"));
  await refresh(true);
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
