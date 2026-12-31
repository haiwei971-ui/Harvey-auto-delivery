"use strict";
const $ = (s) => document.getElementById(s);
let token = "",
  current,
  task,
  timer,
  revision = 0,
  monitorDirty = false;
const status = {
  empty: "尚未分配",
  invited: "等待激活",
  stale: "邀请失效",
  paused: "已暂停",
  active: "使用中",
  expired: "已到期",
  unreachable: "无法连接",
};
const tasks = {
  invite: "邀请客户",
  reset: "重发邀请",
  pause: "暂停",
  resume: "恢复",
  renew: "续期 30 天",
  activate: "激活工作区",
  maintenance: "进入维护模式",
  end_maintenance: "结束维护模式",
};
const fmt = (t) =>
  t
    ? new Date(t * 1000).toLocaleString("zh-CN", {
        timeZone: "Asia/Shanghai",
        hour12: false,
      })
    : "—";
const node = (tag, text, cls = "") => {
  const e = document.createElement(tag);
  e.className = cls;
  e.textContent = text;
  return e;
};
function error(e) {
  const msg = $("error");
  (document.querySelector("dialog[open]") || document.body).append(msg);
  msg.textContent = e.message;
  msg.hidden = false;
  clearTimeout(timer);
  timer = setTimeout(() => (msg.hidden = true), 4500);
}
async function api(path, method = "GET", data, auth = token) {
  const r = await fetch("/operator/" + path, {
    method,
    cache: "no-store",
    headers: {
      "Content-Type": "application/json",
      Authorization: "Bearer " + auth,
    },
    body: data ? JSON.stringify(data) : undefined,
  });
  if (!r.ok) {
    if (r.status === 401 && token) location.reload();
    const e = Error((await r.json().catch(() => ({}))).detail || "请求未完成");
    e.status = r.status;
    throw e;
  }
  return r.json();
}
function showAction(d, a) {
  current = d;
  task = a;
  $("title").textContent = d.slot + " · " + tasks[a];
  $("text").textContent = {
    invite: "请填写便于识别的备注。此席位将长期绑定同一客户。",
    reset:
      "只可交给原客户。旧密码、邀请码和会话立即失效，实单停发，保留库存与订单。" +
      (d.near_expiry
        ? "席位即将到期，新邀请码最晚可用至 " + fmt(d.until) + "（北京时间）。建议先续期再重发。"
        : "新邀请码最长有效 24 小时。"),
    pause: "立即撤销登录，停止新任务。已提交的平台请求无法撤销。",
    resume: "恢复登录。实单需要客户重新确认后才会自动发货。",
    renew: "当前到期时间 " + fmt(d.until) + "（北京时间）。从原到期时间和当前时间中较晚者起延长 30 天。客户需重新登录，已有邀请码不会延期。",
  }[a];
  $("labelRow").hidden = a !== "invite";
  $("label").required = a === "invite";
  $("label").value = "";
  $("dialog").showModal();
}
async function load() {
  const request = ++revision;
  const stores = $("stores");
  // A refresh must not leave actions attached to the previous expiry or status.
  stores.setAttribute("aria-busy", "true");
  for (const button of stores.querySelectorAll("button")) button.disabled = true;
  try {
    await loadCurrent(request);
  } catch (e) {
    if (request === revision) {
      $("updated").textContent = "更新失败，请刷新后再操作";
      throw e;
    }
  } finally {
    if (request === revision) stores.removeAttribute("aria-busy");
  }
}
async function loadCurrent(request) {
  const [rows, mon] = await Promise.all([
    api("stores"),
    api("monitor").catch(() => null),
  ]);
  if (request !== revision) return;
  if (mon) {
    if (!monitorDirty) {
      $("monChannel").value = mon.channel || "off";
      $("monInterval").value = mon.heartbeat_interval || 60;
    }
    $("monTest").hidden = !mon.configured && !mon.heartbeat_configured;
    $("monClearHb").hidden = !mon.heartbeat_configured;
    const parts = [
      mon.configured ? "告警：" + mon.channel.toUpperCase() : "告警未启用",
      mon.heartbeat_configured
        ? "外部心跳" +
          (mon.heartbeat_ok === false ? "最近一次失败" : mon.heartbeat_last_ok ? "最近确认 " + fmt(mon.heartbeat_last_ok) : "等待确认")
        : "外部心跳未配置",
    ];
    if (mon.pending_alerts) parts.push("待重试 " + mon.pending_alerts + " 项");
    $("monSummary").textContent = parts.join(" · ");
    $("monSummary").className =
      "badge " +
      (mon.active_alerts?.length || mon.heartbeat_ok === false || mon.pending_alerts
        ? "warn"
        : mon.configured || mon.heartbeat_configured
          ? "ok"
          : "");
  }
  const count = (fn) => rows.filter(fn).length;
  $("allocated").textContent =
    count(
      (d) =>
        d.status !== "empty" &&
        d.healthy !== undefined &&
        d.status !== "unreachable",
    ) + " / 5";
  $("active").textContent = count((d) => d.status === "active");
  $("armed").textContent = count((d) => d.automatic);
  const attention = (d) =>
    !d.healthy || d.backup_healthy === false || d.maintenance || d.resource_warnings?.length ||
    ["expired", "stale"].includes(d.status) ||
    (d.status === "active" && !d.online);
  $("issues").textContent = count(attention);
  $("stores").replaceChildren();
  const logs = [];
  for (const d of rows) {
    const row = node("div", "", "row"),
      a = node("div", ""),
      b = node("div", ""),
      c = node("div", ""),
      actions = node("div", "", "buttons");
    a.append(
      node("b", d.label || d.slot),
      node("span", d.label ? d.slot : "内测席位"),
    );
    b.append(
      node(
        "div",
        d.maintenance ? "维护升级中" : status[d.status],
        "badge " +
          (d.maintenance || attention(d)
            ? "warn"
            : d.status === "active"
              ? "ok"
              : ""),
      ),
    );
    if (d.mode)
      b.append(
        node(
          "span",
          !d.healthy
            ? "服务异常"
            : !d.backup_healthy && d.backup_healthy !== undefined
              ? "自动备份异常"
              : d.mode === "mock"
                ? "模拟环境"
                : d.automatic
                  ? "实单发货中"
                  : d.online
                    ? "只读监听"
                    : "等待连接",
        ),
      );
    c.append(node("span", "到期时间"), node("time", fmt(d.until)));
    if (d.near_expiry && d.status !== "expired")
      c.append(node("span", "不足一天，建议先续期", "badge warn"));
    const keys =
      d.maintenance || d.status === "unreachable"
        ? []
        : d.status === "empty"
          ? ["invite"]
          : ["renew", d.paused ? "resume" : "pause", "reset"];
    if (d.status === "expired") b.append(node("span", "请先续期，再重发邀请"));
    else if (d.paused && d.status !== "empty") b.append(node("span", "恢复后可重发邀请"));
    else if (d.status === "invited") b.append(node("span", "邀请截止 " + fmt(d.deadline)));
    for (const key of keys) {
      if (key === "reset" && (d.paused || d.status === "expired")) continue;
      if (key === "resume" && d.status === "expired") continue;
      const btn = node("button", tasks[key], key === "invite" ? "green" : "");
      btn.onclick = () => showAction(d, key);
      actions.append(btn);
    }
    row.append(a, b, c, actions);
    $("stores").append(row);
    for (const [t, event] of d.events || [])
      logs.push([t, d.slot, tasks[event] || event]);
  }
  $("events").replaceChildren(
    ...logs
      .sort((a, b) => b[0] - a[0])
      .slice(0, 8)
      .map(([t, s, v]) => node("li", fmt(t) + "　 ·　" + s + "　 " + v)),
  );
  if (!logs.length)
    $("events").append(node("li", "席位操作记录会显示在这里。"));
  if (!mon) {
    $("monSummary").textContent = "监控设置读取失败，请刷新";
    $("monSummary").className = "badge warn";
  }
  $("monSave").disabled = !mon;
  $("updated").textContent = "更新于 " + fmt(Date.now() / 1000);
}
$("access").onsubmit = async (e) => {
  e.preventDefault();
  try {
    const v = await api("login", "POST", null, $("secret").value.trim());
    token = v.token;
    setTimeout(() => location.reload(), v.expires_in * 1000);
    $("access").hidden = true;
    $("panel").hidden = $("out").hidden = false;
    await load();
  } catch (e) {
    error(e);
  } finally {
    $("secret").value = "";
  }
};
$("out").onclick = async () => {
  try {
    await api("login", "DELETE");
  } finally {
    location.reload();
  }
};
$("reload").onclick = () => load().catch(error);
$("monitorForm").oninput = () => { monitorDirty = true; };
$("monitorForm").onsubmit = async (e) => {
  e.preventDefault();
  $("monSave").disabled = true;
  try {
    await api("monitor", "PUT", {
      channel: $("monChannel").value,
      endpoint: $("monEndpoint").value.trim(),
      heartbeat_url: $("monHeartbeat").value.trim(),
      heartbeat_interval: Number($("monInterval").value),
    });
    monitorDirty = false;
    $("monEndpoint").value = "";
    $("monHeartbeat").value = "";
    await load();
  } catch (err) {
    error(err);
  } finally {
    $("monSave").disabled = false;
  }
};
$("monClearHb").onclick = async () => {
  if (monitorDirty) return error(Error("请先保存或刷新监控设置，再清除外部心跳"));
  $("monClearHb").disabled = true;
  try {
    await api("monitor", "PUT", {
      channel: $("monChannel").value,
      endpoint: "",
      heartbeat_url: "",
      clear_heartbeat: true,
      heartbeat_interval: Number($("monInterval").value) || 60,
    });
    await load();
  } catch (err) {
    error(err);
  } finally {
    $("monClearHb").disabled = false;
  }
};
$("monTest").onclick = async () => {
  $("monTest").disabled = true;
  try {
    if (monitorDirty) throw Error("请先保存监控设置");
    await api("monitor/test", "POST", {});
    await load();
    $("monSummary").textContent += " · 已配置的通道测试通过";
  } catch (err) {
    error(err);
  } finally {
    $("monTest").disabled = false;
  }
};
$("cancel").onclick = () => $("dialog").close();
$("action").onsubmit = async (e) => {
  e.preventDefault();
  if ($("submit").disabled) return;
  $("submit").disabled = true;
  try {
    const res = await api("stores/" + current.slot, "POST", {
      action: task,
      ...(task === "renew" ? { expected_until: current.until } : {}),
      label: $("label").value,
    });
    $("dialog").close();
    if (res.invitation) {
      $("code").textContent = [
        "Harvey Cloud · 0.2.2",
        "工作区 " + current.slot,
        "邀请码 " + res.invitation,
        "邀请码截止（北京时间）" + fmt(res.store.deadline),
        "席位到期（北京时间）" + fmt(res.store.until),
        ...(res.store.deadline === res.store.until
          ? ["邀请码将随席位到期失效，请及时激活。"]
          : []),
        "请打开客户入口，选择「用邀请码激活」。",
      ].join("\n");
      $("issued").showModal();
    }
    await load();
  } catch (e) {
    if (e.status === 409) {
      $("dialog").close();
      await load().catch(() => {});
    }
    error(e);
  } finally {
    $("submit").disabled = false;
  }
};
$("done").onclick = () => $("issued").close();
$("copy").onclick = async () => {
  try {
    await navigator.clipboard.writeText($("code").textContent);
    $("copy").textContent = "已复制";
  } catch {
    error(Error("请手动选中并复制"));
  }
};
$("issued").onclose = () => {
  $("code").textContent = "";
  $("copy").textContent = "复制邀请";
};
setInterval(() => {
  if (token && !document.hidden && !document.querySelector("dialog[open]"))
    load().catch(error);
}, 30000);
