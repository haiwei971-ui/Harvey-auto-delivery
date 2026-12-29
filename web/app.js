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
  quarantine: "已隔离",
  used: "已绑定",
  unused: "未使用",
};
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
  const response = await fetch("/api/" + path, {
    method,
    cache: "no-store",
    headers: {
      Authorization: "Bearer " + credential,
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
        !["previous", "next", "prevJob", "nextJob"].includes(button.id)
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
  text("today", d.today);
  text("pending", d.pending);
  text("stock", d.stock);
  const pools = d.products.filter((p) => p.mode === "card");
  text(
    "shortage",
    pools.filter((p) => p.stock < p.threshold).length + " 个商品低于阈值",
  );
  show("stopNow", !!d.web?.enabled);
  show("replyHint", !!d.web);
  show("cookieLine", !d.mock);
  show("clear", !d.mock || d.settings.cookie);
  text("attention", "需介入 " + d.attention);
  $("attention").classList.toggle("hot", d.attention > 0);
  $("activity").replaceChildren(...d.activity.map(historyRow));
  if (!d.activity.length) text("activity", "暂无操作记录");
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
          (d.web.more ? " · 仅覆盖近期订单，较早的订单请另行核对。" : "")
        : "模拟环境仅消耗演示库存，不连接闲鱼。请勿录入真实凭据。",
  );
  $("stockList").replaceChildren(
    ...pools
      .sort((a, b) => a.stock - a.threshold - (b.stock - b.threshold))
      .map((p) =>
        row(
          p.title,
          itemLabel(p) + " · 阈值 " + p.threshold,
          tag(p.stock + " 张", p.stock < p.threshold ? "warn" : "good"),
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
        row("订单尾号 " + o.tail + " · 商品 " + o.item_id, o.reason),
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
  "web.interrupted": "发货中断，已转只读",
  "network.lost": "网络中断",
  "network.restored": "连接已恢复",
  "sync.gap": "订单窗口未衔接",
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
  "web.enabled": "已开启自动发货",
  "web.stopped": "已停止自动发货",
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
  const label = e.action.startsWith("job.")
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
    ["review", "unmapped", "im_only", "held"].includes(j.status) ||
    (flagged && j.status === "sent")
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
  const d = await api("dashboard");
  if (serial !== sequence) return;
  state = d;
  dashboard();
  if (view === "home") await jobs(d);
  if (full) {
    if (view === "products") products();
    if (view === "cards") {
      options($("pool"), state.products);
      await cards();
    }
    if (view === "replies") await replies();
    if (view === "settings") settings();
    if (view === "operations") await operations();
  }
}
form("auth", async () => {
  const admin = value("auth", "token");
  $("auth").reset();
  const session = await api("session", "POST", undefined, false, admin);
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
  show("toast", false);
  document.documentElement.scrollTop = 0;
  if (target !== "operations") clearSample();

  document
    .querySelectorAll("section")
    .forEach((s) => (s.hidden = s.id !== view));
  document.querySelectorAll("nav button").forEach((b) => {
    b.classList.toggle("active", b.dataset.view === view);
    if (b.dataset.view === view) {
      text("heading", b.textContent.trim());
      b.setAttribute("aria-current", "page");
    } else b.removeAttribute("aria-current");
  });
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
    productSerial++;
    queueMicrotask(() => {
      if (state?.mock) field("product", "fee_unit").value = "yuan";
      risk();
    });
    show("risk", false);
  },
  "reset",
);
function products() {
  const list = $("productList");
  const term = $("productQuery").value.trim().toLowerCase(),
    kind = $("productFilter").value;
  const matches = state.products.filter(
    (p) =>
      (itemLabel(p) + " " + p.title).toLowerCase().includes(term) &&
      (kind === "all" ||
        (kind === "low" && p.mode === "card" && p.stock < p.threshold) ||
        (kind === "active" && p.enabled) ||
        (kind === "inactive" && !p.enabled)),
  );
  list.replaceChildren(
    ...matches.map((p) =>
      row(
        p.title,
        itemLabel(p) +
          (p.unit_price ? " · ¥" + p.unit_price + " × 最多 " + p.max_qty : "") +
          " · " +
          modes[p.mode] +
          (p.mode === "card" ? " · 剩 " + p.stock + " 张" : ""),
        tag(p.enabled ? "启用" : "停用", p.enabled ? "good" : ""),
        button("编辑", async () => {
          const seq = ++productSerial;
          const info = await api(
            "products/" + p.item_id + "?sku_id=" + p.sku_id,
          );
          if (seq !== productSerial) return;
          productRevision = info.revision;
          fill("product", { ...p, ...info });
          if (!state.mock && !info.unit_price)
            field("product", "fee_unit").value = "";
          field("product", "item_id").readOnly = true;
          field("product", "sku_id").readOnly = true;
          $("product").scrollIntoView?.({ block: "nearest" });
          risk();
        }),
      ),
    ),
  );
  if (!matches.length)
    list.textContent = state.products.length
      ? "未找到相关商品"
      : "请先添加商品";
}
$("productQuery").addEventListener("input", products);
$("productFilter").addEventListener("change", products);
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
      ]),
    "没有匹配的记录",
  );
  $("previous").disabled = !cardPage;
  $("next").disabled = rows.length <= 50;
  $("import").disabled = !state.products.some(
    (p) => ref(p) === item && p.mode === "card",
  );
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
  await api("settings", "PUT", data("prefs"));
  dirtyPrefs = false;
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

let showAllFiles = false;
function clearSample() {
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
    box.append(node("p", "平台总数为零但返回了订单，已复核第二页为空且无下页。"));
  for (const [why, n] of Object.entries(r.reasons))
    box.append(
      row(why, "", tag(n + " 笔", why === "字段与规则相符" ? "good" : "warn")),
    );
  const list = node("details", null, "fold");
  list.append(node("summary", "字段类型与前 10 笔判定"));
  for (const v of r.detail)
    list.append(
      row(
        "第 " + v.row + " 笔 · " + v.spec +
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
  const master = await verifyAdmin(
    (download ? "下载加密快照" : "校验快照") +
      " · " +
      fmt(file.at) +
      "。原始密钥需单独保管。",
  );
  if (!master) return;
  const r = await api(
    "backups/" + file.name + "/" + action,
    "POST",
    undefined,
    download,
    master,
  );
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
      "/backups/。完整步骤请查看项目 docs/recovery.md。",
  );
  const files = showAllFiles ? b.files : b.files.slice(0, 5);
  $("backupList").replaceChildren(
    ...files.map((file) =>
      row(
        backupNames[file.kind] + " · " + fmt(file.at),
        (file.size / 1024).toFixed(1) + " KB · " + file.name,
        button("校验", () => fileAction(file, "verify")),
        button("下载", () => fileAction(file, "download")),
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
    "备份当前数据库。下载后请把加密文件与原密钥分开保存。",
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
