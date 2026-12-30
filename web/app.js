const COLORS = ["#7fa6d6", "#d0a86a", "#86b89a", "#b597c9", "#c98f9f", "#8fb8c0"];
const TOOL_LABELS = {
  get_state: "读取状态", start_day: "开工", set_available: "设置可用时间", add_task: "新建任务",
  update_task: "修改任务", set_plan: "设置计划", switch_task: "记录切换", get_day_stats: "统计今天",
  end_day: "收工", recent_days: "查看最近几天", add_inbox: "记入收件箱", close_inbox: "处理收件箱",
  upsert_project: "更新项目", read_profile: "读取个人档案", write_profile: "写入个人档案",
  server_status: "查看服务器", scan_projects: "扫描项目", project_activity: "查看项目进展",
  survey_server: "勘察服务器", server_dossier: "读服务器档案",
  next_questions: "取要问的问题", answer_question: "记下回答", add_question: "记一个问题",
  read_remote_file: "读取服务器文件", tmux_tail: "查看 tmux 输出", tmux_send: "向服务器会话发送", list_tmux: "列出 tmux 会话", get_dossier: "读取项目档案",
  write_dossier: "更新项目档案", sync_project: "同步项目档案", search_code: "搜索项目代码",
  search_history: "查过往记录", search_codex: "查 Codex 对话",
  local_list: "查看本机目录", local_read: "读取本机文件", local_search: "搜索本机文件",
  sync_sessions: "更新会话索引", search_sessions: "查本机会话", recent_sessions: "查看最近会话",
  wechat_chats: "查看微信会话", wechat_messages: "读微信消息", qq_chats: "查看 QQ 会话",
  web_search: "联网搜索", feishu_agenda: "查日程", feishu_upcoming: "查近期日程", feishu_search: "搜日程",
};
const WEEK = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];

const $ = (id) => document.getElementById(id);
let S = null;          // 最近一次 /api/state
let colorOf = {};      // 任务 id -> 颜色
let busy = false;

const parse = (s) => new Date(s.replace(" ", "T"));
const pad = (n) => String(n).padStart(2, "0");
const hm = (d) => `${pad(d.getHours())}:${pad(d.getMinutes())}`;
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
function dur(min) {
  min = Math.max(0, Math.round(min));
  const h = Math.floor(min / 60), m = min % 60;
  return h ? `${h} 小时 ${m} 分` : `${m} 分`;
}

async function api(path, body) {
  const r = await fetch(path, body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || data.detail || `请求失败（${r.status}）`);
  return data;
}

// ---------- 状态与渲染 ----------

async function refresh() {
  S = await api("/api/state");
  colorOf = {};
  (S.day?.tasks || []).forEach((t, i) => (colorOf[t.id] = COLORS[i % COLORS.length]));
  renderHeader(); renderThread(); renderNow(); renderPlan(); renderInbox(); renderProjects();
  renderAsks();
  if (!$("model").options.length) {
    for (const m of S.models) {
      // 名称和模型 ID 常常重复，只显示一次
      const shown = m.model && !m.model.includes(m.name) && !m.name.includes(m.model) ? `${m.name} · ${m.model}` : (m.model || m.name);
      $("model").add(new Option(shown, m.name));
    }
    $("model").value = localStorage.getItem("model") || S.default_model;
    syncMcp();
  }
}

function renderHeader() {
  const d = new Date();
  $("date").textContent = `${d.getMonth() + 1} 月 ${d.getDate()} 日 ${WEEK[d.getDay()]}`;
  const day = S.day;
  if (day) {
    const avail = day.day.available_min ? `，计划 ${dur(day.day.available_min)}` : "";
    $("daymeta").textContent = `${hm(parse(day.day.start_ts))} 开工，已工作 ${dur(day.worked_min)}${avail}，切换 ${day.switch_count} 次`;
  } else {
    $("daymeta").textContent = "还没开工";
  }
  $("startBtn").hidden = !!day;
  $("endBtn").hidden = !day;
}

function renderThread() {
  const track = $("track"), axis = $("axis");
  track.innerHTML = ""; axis.innerHTML = "";
  const day = S.day;
  if (!day) {
    track.innerHTML = `<div class="empty">开工后，这里会画出今天每段时间花在了哪件事上</div>`;
    return;
  }
  const t0 = parse(day.day.start_ts).getTime();
  const now = Date.now();
  const plannedEnd = day.day.available_min ? t0 + day.day.available_min * 60000 : 0;
  const t1 = Math.max(now, plannedEnd, t0 + 3 * 3600000);
  const x = (t) => ((t - t0) / (t1 - t0)) * 100;

  if (plannedEnd > now) {
    track.insertAdjacentHTML("beforeend", `<div class="planned" style="left:${x(now)}%;width:${x(plannedEnd) - x(now)}%"></div>`);
  }
  for (const s of day.segments) {
    if (s.task == null) continue;
    const a = parse(s.start).getTime(), b = s.open ? now : parse(s.end).getTime();
    const el = document.createElement("div");
    el.className = "seg" + (s.open ? " open" : "");
    el.style.cssText = `left:${x(a)}%;width:${Math.max(x(b) - x(a), 0.2)}%;background:${colorOf[s.task] || COLORS[0]}`;
    const t = day.tasks.find((t) => t.id === s.task);
    el.dataset.tip = `<b>${esc(t?.title)}</b><br>${hm(new Date(a))} 到 ${hm(new Date(b))}，${dur((b - a) / 60000)}`;
    track.append(el);
  }
  for (const e of day.events) {
    if (!(e.kind === "switch" || e.kind === "pause") || e.from_task == null) continue;
    const el = document.createElement("div");
    el.className = `mark ${e.kind === "pause" ? "pause" : "r-" + (e.reason || "none")}`;
    el.style.left = x(parse(e.ts).getTime()) + "%";
    const from = day.tasks.find((t) => t.id === e.from_task);
    el.dataset.tip = `<b>${hm(parse(e.ts))} ${e.kind === "pause" ? "暂停" : "切换"}</b>（${esc(e.reason || "未记原因")}）<br>`
      + `${esc(from?.title)}<br>停在：${esc(e.stop_at || "未填")}<br>下一步：${esc(e.next_step || "未填")}`
      + (e.reason_text ? `<br>原话：${esc(e.reason_text)}` : "");
    track.append(el);
  }
  track.insertAdjacentHTML("beforeend", `<div class="now-line" style="left:${x(now)}%"></div>`);

  const step = (t1 - t0) > 10 * 3600000 ? 2 : 1;
  const first = new Date(t0); first.setMinutes(0, 0, 0);
  for (let t = first.getTime() + 3600000; t < t1; t += step * 3600000) {
    axis.insertAdjacentHTML("beforeend", `<span style="left:${x(t)}%">${pad(new Date(t).getHours())}:00</span>`);
  }
}

function tickTimer() {
  const el = $("timer");
  if (el && S?.day?.since) {
    const sec = Math.max(0, Math.floor((Date.now() - parse(S.day.since).getTime()) / 1000));
    el.textContent = `${pad(Math.floor(sec / 3600))}:${pad(Math.floor(sec / 60) % 60)}:${pad(sec % 60)}`;
  }
}

function renderNow() {
  const box = $("now"), day = S.day;
  box.className = "now";
  if (!day) {
    box.classList.add("idle");
    const draft = S.last_day?.tomorrow ? `<div class="draft">上次收工时写的计划：\n${esc(S.last_day.tomorrow)}</div>` : "";
    const hint = S.onboarded ? "还没开工" : "第一次使用，开工时助手会先了解你的项目和习惯";
    box.innerHTML = `<p class="title">${hint}</p>${draft}<div class="btns"><button id="nowStart">开工</button></div>`;
    $("nowStart").onclick = () => send("开工");
    return;
  }
  const cur = day.current;
  if (!cur) {
    box.classList.add("idle");
    box.innerHTML = `<p class="title">休息中</p><div class="sub">从今日计划里选一件继续</div>
      <div class="timer" id="timer"></div>`;
    tickTimer();
    return;
  }
  const spent = day.tasks.find((t) => t.id === cur.id)?.spent_min || 0;
  const est = cur.estimate_min ? `，估 ${dur(cur.estimate_min)}` : "";
  const resume = cur.stop_at || cur.next_step
    ? `<div class="resume">上次停在：<b>${esc(cur.stop_at || "未记")}</b><br>下一步：<b>${esc(cur.next_step || "未记")}</b></div>` : "";
  box.innerHTML = `
    <p class="proj" style="color:${colorOf[cur.id]}">${esc(cur.project || "无项目")}</p>
    <p class="title">${esc(cur.title)}</p>
    <div class="timer" id="timer"></div>
    <div class="sub">今天在这件事上共 ${dur(spent)}${est}</div>
    ${resume}
    <div class="btns"><button id="switchBtn">切换</button><button class="ghost" id="pauseBtn">暂停</button><button class="ghost" id="doneBtn">完成</button></div>`;
  tickTimer();
  $("switchBtn").onclick = () => openSwitch();
  $("pauseBtn").onclick = () => openSwitch(null, "pause");
  $("doneBtn").onclick = () => openSwitch(undefined, "done");
}

function renderPlan() {
  const ul = $("plan"); ul.innerHTML = "";
  const day = S.day;
  const tasks = day ? day.tasks : [];
  if (!tasks.length) {
    ul.innerHTML = `<li class="emptyline">${day ? "还没有计划，可以让助手帮你拟，或者新建任务" : "开工后在这里列出今天要推进的 2 到 3 件事"}</li>`;
    return;
  }
  for (const t of tasks) {
    const li = document.createElement("li");
    if (t.status === "done") li.classList.add("done");
    if (day.current?.id === t.id) li.classList.add("current");
    const est = t.estimate_min ? ` / ${dur(t.estimate_min)}` : "";
    li.innerHTML = `<span class="bar" style="background:${colorOf[t.id]}"></span>
      <div><div class="t">${esc(t.title)}</div><div class="p">${esc(t.project || "")}${t.planned ? "" : "，计划外"}</div></div>
      <div class="m">${dur(t.spent_min)}${est}</div>`;
    li.tabIndex = 0;
    const go = () => { if (day.current?.id !== t.id && t.status !== "done") openSwitch(t.id); };
    li.onclick = go;
    li.onkeydown = (e) => e.key === "Enter" && go();
    ul.append(li);
  }
}

function renderInbox() {
  const ul = $("inbox"); ul.innerHTML = "";
  $("inboxCount").textContent = S.inbox.length ? `${S.inbox.length} 条` : "";
  for (const i of S.inbox) {
    const li = document.createElement("li");
    li.innerHTML = `<time>${i.ts.slice(11, 16)}</time><span>${esc(i.text)}</span><button class="link" title="处理掉">处理</button>`;
    li.querySelector("button").onclick = async () => { await api(`/api/inbox/${i.id}/close`, {}); refresh(); };
    ul.append(li);
  }
}

async function renderAsks() {
  // 有输入焦点或已有内容时跳过，避免清掉用户正在填写的答案
  if ($("asks").contains(document.activeElement)) return;
  if ([...$("asks").querySelectorAll("input")].some(i => i.value.trim())) return;
  let d;
  try { d = await api("/api/questions"); } catch { return; }
  const box = $("askBlock"), ul = $("asks");
  ul.innerHTML = "";
  $("askCount").textContent = d.total || "";
  box.hidden = !d.items.length;
  for (const q of d.items) {
    const li = document.createElement("li");
    const p = document.createElement("p");
    p.innerHTML = esc(q.text).replace(/`([^`]+)`/g, "<code>$1</code>");
    const choices = document.createElement("div");
    choices.className = "choices";
    const status = document.createElement("p");
    status.className = "askstatus";
    const send = async (v, node) => {
      if (!v) return;
      if (node) node.disabled = true;
      status.textContent = `正在记录：${v}`;
      try {
        const r = await api(`/api/questions/${q.id}/answer`, { text: v });
        status.textContent = `已记下 · ${r.result || ""}`;
        li.classList.add("done");
        setTimeout(renderAsks, 1200);
      } catch (err) {
        if (node) node.disabled = false;
        status.textContent = `没记上：${err.message}`;
        li.classList.add("failed");
      }
    };
    const picked = new Set();
    for (const o of q.options || []) {
      const b = document.createElement("button");
      b.type = "button"; b.className = "choice"; b.textContent = o;
      if (q.multi) {
        b.onclick = () => {
          if (picked.has(o)) { picked.delete(o); b.classList.remove("on"); }
          else { picked.add(o); b.classList.add("on"); }
        };
      } else {
        b.onclick = () => send(o, b);
      }
      choices.append(b);
    }
    li.append(p, choices, status);
    if (q.multi) {
      const ok = document.createElement("button");
      ok.type = "button"; ok.className = "choice submit"; ok.textContent = "记下";
      ok.onclick = () => send([...picked].join("、"), ok);
      li.append(ok);
    }
    const form = document.createElement("form");
    form.innerHTML = '<input placeholder="都不合适？自己写">';
    form.onsubmit = async (e) => {
      e.preventDefault();
      const v = form.querySelector("input").value.trim();
      if (!v) return;
      form.querySelector("input").disabled = true;
      await send(v);
    };
    li.append(form);
    ul.append(li);
  }
}

function syncText(p) {
  const j = p.job;
  if (j?.state === "running") return { cls: "run", text: j.msg };
  if (j?.state === "error") return { cls: "err", text: `更新失败：${j.msg}` };
  if (!p.synced_ts) return { cls: "", text: p.server ? "还没建档" : "没有设置服务器路径" };
  return { cls: "", text: `档案同步于 ${p.synced_ts.slice(5, 16)}` };
}

function renderProjects() {
  // 右侧不再列项目，只把项目名喂给新建任务的补全
  $("projectList").innerHTML = S.projects.map((p) => `<option value="${esc(p.name)}">`).join("");
}

async function syncProject(id, full) {
  try { await api(`/api/project/${id}/sync`, { full }); } catch (e) { alert(e.message); }
  refresh();
}

let dossierId = null;
async function openDossier(id) {
  dossierId = id;
  const d = await api(`/api/project/${id}/dossier`);
  const st = syncText(d);
  $("dossierTitle").textContent = d.name;
  $("dossierMeta").textContent = `${d.server ? d.server + ":" + d.path : "没有设置服务器路径"}，${st.text}`;
  $("dossierView").innerHTML = md(d.content);
  $("dossierText").value = d.content;
  $("dossierView").hidden = false; $("dossierText").hidden = true;
  $("dossierEdit").textContent = "编辑";
  $("dossierRebuild").hidden = !d.server;
  if (!$("dossierDlg").open) $("dossierDlg").showModal();
}

$("dossierEdit").onclick = async () => {
  if ($("dossierText").hidden) {
    $("dossierView").hidden = true; $("dossierText").hidden = false;
    $("dossierEdit").textContent = "保存"; $("dossierText").focus();
    return;
  }
  try {
    await api(`/api/project/${dossierId}/dossier`, { content: $("dossierText").value });
    openDossier(dossierId);
  } catch (e) { alert(e.message); }
};
$("dossierClose").onclick = () => $("dossierDlg").close();
$("dossierRebuild").onclick = async () => {
  if (!confirm("重新通读会花几分钟，期间档案按新读到的内容重写，旧版本会备份。继续吗？")) return;
  await syncProject(dossierId, true);
  $("dossierDlg").close();
};

function durSec(s) {
  if (s < 3600) return `${Math.round(s / 60)} 分钟`;
  if (s < 86400) return `${Math.floor(s / 3600)} 小时${Math.round((s % 3600) / 60) ? ` ${Math.round((s % 3600) / 60)} 分` : ""}`;
  return `${Math.floor(s / 86400)} 天${Math.round((s % 86400) / 3600) ? ` ${Math.round((s % 86400) / 3600)} 小时` : ""}`;
}

function renderRunning(list) {
  const ul = $("running"); ul.innerHTML = "";
  const rows = [];
  for (const s of list) {
    if (!s.ok) continue;
    for (const t of s.tasks || []) rows.push({ ...t, server: s.server });
  }
  if (!rows.length) {
    const bad = list.filter((s) => !s.ok).map((s) => s.server);
    ul.innerHTML = `<li class="emptyline">${bad.length ? `读不出：${esc(bad.join("、"))}` : "没有在跑的任务"}</li>`;
    return;
  }
  const short = (p) => p.split("/").filter(Boolean).slice(-2).join("/");
  for (const r of rows.slice(0, 10)) {
    const gpus = r.gpu.length ? `GPU ${r.gpu.join("、")}` : "CPU";
    const util = r.gpu.length ? ` · 利用率 ${r.util || 0}%` : "";
    const mem = r.mem ? ` · ${Math.round(r.mem / 1024)}G 显存` : "";
    const li = document.createElement("li");
    li.innerHTML = `<div class="rname"><span class="sw" style="background:${r.color}"></span>${esc(r.name)}
        <span class="cmd">${gpus}</span></div>
      <small title="${esc(r.cmd)}">${esc(r.server)} · ${esc(short(r.cwd))}</small>
      <small class="ago">${durSec(r.elapsed)}${util}${mem}</small>`;
    ul.append(li);
  }
}

async function renderServers(fresh = false) {
  const box = $("servers");
  if (!box.children.length) box.innerHTML = `<p class="count">连接中</p>`;
  let list;
  try { list = await api(`/api/servers${fresh ? "?fresh=true" : ""}`); } catch (e) { box.innerHTML = `<p class="err">${esc(e.message)}</p>`; return; }
  renderRunning(list);
  box.innerHTML = list.map((s) => {
    if (!s.ok) return `<div class="server"><div class="name">${esc(s.server)}</div><p class="err">${esc(s.error)}</p></div>`;
    const gpusData = s.task_gpus && s.task_gpus.length ? s.task_gpus : s.gpus;
    // 占着显存但没在算（比如别人的 vLLM 挂着）也算在用，不然会显示成空卡
    const inUse = (g) => g.util > 10 || g.mem > g.total * 0.05;
    const busyN = gpusData.filter(inUse).length;
    const segsOf = (g) => (g.segs && g.segs.length ? g.segs : [{ color: "var(--faint)", mem_gb: (g.mem || 0) / 1024, mem_frac: g.total ? (g.mem || 0) / g.total : 0, util_frac: (g.util || 0) / 100 }]);
    const gpus = gpusData.map((g) => {
      const memBars = segsOf(g).map((x) =>
        `<div style="background:${x.color};opacity:.55;height:${(x.mem_frac * (g.mem / g.total)) * 100}%"></div>`).join("");
      const utilBars = segsOf(g).map((x) =>
        `<div style="background:${x.color};height:${x.util_frac * 100}%"></div>`).join("");
      const tip = segsOf(g).map((x) => {
        const u = x.util_frac ? ` ${Math.round(x.util_frac * 100)}%` : "";
        return `${x.mem_gb != null ? `${x.mem_gb}G` : ""}${u}`.trim();
      }).filter(Boolean).join(" + ");
      return `<div class="gpu" title="GPU ${g.index}：利用率 ${g.util}%，显存 ${Math.round(g.mem / 1024)}/${Math.round(g.total / 1024)} GB（${tip}）">
        <div class="mem stack">${memBars}</div><div class="util stack">${utilBars}</div></div>`;
    }).join("");
    const short = (p) => p.split("/").filter(Boolean).slice(-2).join("/");
    return `<div class="server"><div class="name">${esc(s.server)}<small>${busyN ? `${busyN}/${gpusData.length} 张卡在用` : `全部 ${gpusData.length} 张空闲`}</small></div>
      <div class="gpus" data-server="${esc(s.server)}" title="点击查看每张卡上的进程">${gpus}</div>
      <div class="legend">底色是显存，中间细条是利用率 · <button class="link nvitop-open" data-server="${esc(s.server)}">明细</button> · <button class="link disk-toggle" data-server="${esc(s.server)}">磁盘</button></div>
      <div class="disk-section" data-server="${esc(s.server)}" style="display:none"><div class="disk-content"></div></div></div>`;
  }).join("");
  box.querySelectorAll(".gpus, .nvitop-open").forEach((el) => (el.onclick = () => openNvitop(el.dataset.server)));
  box.querySelectorAll(".disk-toggle").forEach((btn) => {
    btn.onclick = (e) => {
      e.stopPropagation();
      toggleDisk(btn.dataset.server);
    };
  });
  restoreDiskSections(box);
}

let gpuServer = null;
const gpuCache = {};
const gb = (mib) => (mib >= 1024 ? `${(mib / 1024).toFixed(1)}G` : `${mib}M`);
function shortCmd(c) {
  // 去掉解释器路径，只留脚本和前几个参数
  const parts = c.split(/\s+/).filter(Boolean);
  const i = parts.findIndex((x) => /\.(py|sh)$/.test(x) || x === "-m");
  const keep = i >= 0 ? parts.slice(i === parts.indexOf("-m") ? i + 1 : i) : parts;
  return keep.map((x) => (x.includes("/") ? x.split("/").filter(Boolean).slice(-2).join("/") : x)).join(" ").slice(0, 90);
}

function renderGpus(r) {
  const rows = r.gpus.map((g) => {
    const memPct = Math.round((g.mem / g.total) * 100);
    const idle = !g.procs.length;
    const head = `<tr class="g${idle ? " idle" : ""}"><td class="gi">GPU ${g.index}</td>
      <td><span class="bar"><span style="width:${g.util}%"></span></span>${g.util}%</td>
      <td><span class="bar mem"><span style="width:${memPct}%"></span></span>${gb(g.mem)} / ${gb(g.total)}</td>
      <td class="faint">${g.temp != null ? `${g.temp}°C` : ""}</td>
      <td class="faint" colspan="2">${idle ? "空闲" : g.name}</td></tr>`;
    const procs = g.procs.map((p) => `<tr class="p">
      <td></td>
      <td>${p.sm != null ? `<span class="bar"><span style="width:${p.sm}%"></span></span>SM ${p.sm}%` : ""}</td>
      <td>${gb(p.mem)}</td>
      <td class="faint">${p.etimes ? durSec(p.etimes) : ""}</td>
      <td>${p.color ? `<span class="sw" style="background:${p.color}"></span>${esc(p.task)}` : `<span class="faint">${esc(p.user)}</span>`}</td>
      <td class="cmd" title="${esc(p.cmd)}">${esc(shortCmd(p.cmd))}</td></tr>`).join("");
    return head + procs;
  }).join("");
  return `<table class="gputab">${rows}</table>`;
}

async function openNvitop(server) {
  gpuServer = server;
  $("gpuTitle").textContent = `${server} · GPU`;
  if (!$("gpuDlg").open) $("gpuDlg").showModal();
  // 先显示缓存，再后台刷新
  if (gpuCache[server]) {
    const c = gpuCache[server];
    $("gpuView").innerHTML = renderGpus(c.data);
    $("gpuMeta").textContent = `${c.ts} 的快照（${c.age}前）· 彩色是你的任务，灰字是别人的进程`;
  } else {
    $("gpuView").innerHTML = "";
    $("gpuMeta").textContent = "读取中";
  }
  try {
    const r = await api(`/api/gpus/${encodeURIComponent(server)}`);
    if (gpuServer !== server) return;
    gpuCache[server] = { data: r, ts: r.ts, age: "0 秒" };
    $("gpuView").innerHTML = renderGpus(r);
    $("gpuMeta").textContent = `${r.ts} 的快照 · 彩色是你的任务，灰字是别人的进程`;
  } catch (e) {
    if (gpuServer !== server) return;
    if (!gpuCache[server]) $("gpuView").innerHTML = "";
    $("gpuMeta").textContent = `读不到：${e.message}`;
  }
}
$("gpuRefresh").onclick = () => gpuServer && openNvitop(gpuServer);
$("gpuClose").onclick = () => $("gpuDlg").close();

// ---------- 磁盘用量 ----------

const diskCache = {};
const diskLastRefresh = {};
const diskOpen = {};
const diskTimers = {};

async function toggleDisk(server) {
  const section = document.querySelector(`.disk-section[data-server="${server}"]`);
  if (!section) return;
  diskOpen[server] = !diskOpen[server];
  if (diskOpen[server]) {
    section.style.display = "block";
    if (diskCache[server]) renderDisk(server, diskCache[server]);
    await refreshDisk(server);
  } else {
    section.style.display = "none";
  }
}

function restoreDiskSections(box) {
  // 服务器列表每 30 秒重建一次，这里把用户展开着的磁盘区按缓存内容恢复，不闪没了
  box.querySelectorAll(".disk-section").forEach((section) => {
    const server = section.dataset.server;
    if (!diskOpen[server]) return;
    section.style.display = "block";
    if (diskCache[server]) renderDisk(server, diskCache[server]);
  });
}

async function refreshDisk(server) {
  const now = Date.now();
  const last = diskLastRefresh[server] || 0;
  if (now - last < 30000 && diskCache[server]) {
    renderDisk(server, diskCache[server]);
    return;
  }

  const content = document.querySelector(`.disk-section[data-server="${server}"] .disk-content`);
  if (!content) return;
  // 有旧数据就留着，只在页眉标“更新中”，不闪成空白
  if (diskCache[server]) renderDisk(server, diskCache[server], true);
  else content.innerHTML = `<p class="faint">读取中...</p>`;

  try {
    const data = await api(`/api/disk/${encodeURIComponent(server)}`);
    diskCache[server] = data;
    diskLastRefresh[server] = now;
    renderDisk(server, data);
    if (data.pending) {
      clearTimeout(diskTimers[server]);
      diskTimers[server] = setTimeout(() => { diskLastRefresh[server] = 0; refreshDisk(server); }, 15000);
    }
  } catch (e) {
    if (!diskCache[server]) content.innerHTML = `<p class="err">${esc(e.message)}</p>`;
  }
}

function renderDisk(server, data, refreshing = false) {
  const content = document.querySelector(`.disk-section[data-server="${server}"] .disk-content`);
  if (!content) return;

  if (!data.ok) {
    content.innerHTML = `<p class="err">${esc(data.error)}</p>`;
    return;
  }
  if (!Array.isArray(data.disks)) {
    content.innerHTML = `<p class="err">数据格式不对，刷新一下页面</p>`;
    return;
  }
  const ts = data.checked ? new Date(data.checked * 1000) : null;
  const hm = ts ? `${String(ts.getHours()).padStart(2, "0")}:${String(ts.getMinutes()).padStart(2, "0")}` : "";
  const sameDay = ts && ts.toDateString() === new Date().toDateString();
  const snap = ts ? `${sameDay ? "" : `${ts.getMonth() + 1}-${ts.getDate()} `}${hm}` : "";
  const hasData = (data.disks || []).some((d) => d.total_gb != null || d.users?.length || d.projects?.length);
  let status;
  if (data.pending) {
    status = hasData
      ? `当前显示的是 ${snap} 的旧快照，正在后台扫描最新数据，完成后会自动更新`
      : "正在扫描磁盘用量（大盘可能要几十分钟），完成后会自动显示";
  } else {
    status = `快照 ${snap}${refreshing ? "，更新中" : ""}`;
  }
  const head = `<div class="disk-header"><span class="faint">${status}</span>
    <button class="link" onclick="refreshDisk('${esc(server)}')">刷新</button></div>`;

  if (data.pending && !hasData) {
    content.innerHTML = head;
    return;
  }

  const blocks = (data.disks || []).map((d) => {
    const pct = d.total_gb ? Math.round((d.used_gb / d.total_gb) * 100) : 0;
    const cap = d.total_gb != null
      ? `${d.used_gb} / ${d.total_gb} G（${pct}%，剩 ${d.free_gb} G）`
      : "容量未知";
    const userRows = d.users.map((u) =>
      `<tr><td>${esc(u.user)}</td><td class="num">${u.size_gb}G</td></tr>`).join("");
    const projRows = d.projects.map((p) =>
      `<tr><td>${esc(p.project)}</td><td class="num">${p.size_gb}G</td></tr>`).join("");
    return `<div class="disk-block">
      <div class="disk-cap"><span>${esc(d.mount)}</span><span class="faint">${cap}</span></div>
      <div class="disk-bar"><span style="width:${Math.min(pct, 100)}%"></span></div>
      <div class="disk-tables">
        <div class="disk-table"><p class="disk-title">各用户占用</p>
          <table class="disk-data">${userRows || '<tr><td class="faint" colspan="2">无数据</td></tr>'}</table></div>
        <div class="disk-table"><p class="disk-title">我的项目</p>
          <table class="disk-data">${projRows || '<tr><td class="faint" colspan="2">无数据</td></tr>'}</table></div>
      </div></div>`;
  }).join("");

  content.innerHTML = head + blocks;
}

$("gpuRefresh").onclick = () => gpuServer && openNvitop(gpuServer);
$("gpuClose").onclick = () => $("gpuDlg").close();

// ---------- 工作线悬停提示 ----------

$("track").addEventListener("mousemove", (e) => {
  const el = e.target.closest("[data-tip]"), tip = $("tip");
  if (!el) { tip.hidden = true; return; }
  tip.innerHTML = el.dataset.tip; tip.hidden = false;
  const box = $("track").parentElement.getBoundingClientRect();
  tip.style.left = Math.min(e.clientX - box.left + 12, box.width - 330) + "px";
  tip.style.top = "38px";
});
$("track").addEventListener("mouseleave", () => ($("tip").hidden = true));

// ---------- 切换 ----------

let switchMode = "switch";
function openSwitch(target, mode = "switch") {
  switchMode = mode;
  const f = $("switchForm"); f.reset();
  const sel = $("switchTarget"); sel.innerHTML = "";
  const day = S.day, cur = day?.current?.id;
  const seen = new Set();
  const add = (t, label) => { if (t.id !== cur && !seen.has(t.id) && t.status !== "done") { seen.add(t.id); sel.add(new Option(label, t.id)); } };
  (day?.tasks || []).filter((t) => t.planned).forEach((t) => add(t, `${t.title}（${t.project || "无项目"}）`));
  S.open_tasks.forEach((t) => add(t, `计划外：${t.title}（${t.project || "无项目"}）`));
  sel.add(new Option("不切到任何任务（休息）", ""));
  $("switchTitle").textContent = { switch: "切换", pause: "暂停", done: "完成并切换" }[mode];
  if (target !== undefined) sel.value = target ?? "";
  if (mode === "pause") sel.value = "";
  $("reasons").querySelectorAll("label").forEach((l) => l.remove());
  for (const r of S.reasons) {
    $("reasons").insertAdjacentHTML("beforeend", `<label><input type="radio" name="reason" value="${r}"><span>${r}</span></label>`);
  }
  if (mode === "done") $("reasons").querySelector('input[value="完成"]').checked = true;
  if (!cur) { f.stop_at.closest("label").hidden = true; f.next_step.closest("label").hidden = true; $("reasons").hidden = true; }
  else { f.stop_at.closest("label").hidden = false; f.next_step.closest("label").hidden = false; $("reasons").hidden = false; }
  $("switchDlg").showModal();
  (cur ? f.stop_at : sel).focus();
}

$("cancelSwitch").onclick = () => $("switchDlg").close();
$("switchForm").onsubmit = async (e) => {
  e.preventDefault();
  const f = e.target;
  const body = {
    to_task: f.to_task.value === "" ? null : Number(f.to_task.value),
    stop_at: f.stop_at.value.trim(), next_step: f.next_step.value.trim(),
    reason: f.reason?.value || "", reason_text: f.reason_text.value.trim(),
  };
  try {
    await api("/api/switch", body);
    $("switchDlg").close();
    await refresh(); loadMessages();
  } catch (err) { alert(err.message); }
};

// ---------- 任务与收件箱 ----------

$("addTaskBtn").onclick = () => { $("newTask").hidden = false; $("newTask").title.focus(); };
$("cancelTask").onclick = () => ($("newTask").hidden = true);
$("newTask").onsubmit = async (e) => {
  e.preventDefault();
  const f = e.target;
  try {
    await api("/api/task", {
      title: f.title.value.trim(), project: f.project.value.trim() || null, done_when: f.done_when.value.trim(),
      estimate_min: f.estimate_min.value ? Number(f.estimate_min.value) : null, plan: f.plan.checked && !!S.day,
    });
    f.reset(); f.hidden = true; refresh();
  } catch (err) { alert(err.message); }
};
$("inboxForm").onsubmit = async (e) => {
  e.preventDefault();
  const v = $("inboxInput").value.trim();
  if (!v) return;
  await api("/api/inbox", { text: v });
  $("inboxInput").value = ""; refresh();
};

// ---------- 对话 ----------

function md(src) {
  const blocks = esc(src).split(/```/);
  return blocks.map((b, i) => {
    if (i % 2) return `<pre><code>${b.replace(/^\w*\n/, "")}</code></pre>`;
    const inline = (s) => s.replace(/`([^`]+)`/g, "<code>$1</code>").replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>");
    const out = []; let list = null;
    let table = null;
    const flushTable = () => {
      if (!table) return;
      const [hd, ...rows] = table;
      out.push(`<table><thead><tr>${hd.map((c) => `<th>${inline(c)}</th>`).join("")}</tr></thead><tbody>`
        + rows.map((r) => `<tr>${r.map((c) => `<td>${inline(c)}</td>`).join("")}</tr>`).join("") + "</tbody></table>");
      table = null;
    };
    for (const line of b.split("\n")) {
      if (/^\s*\|.*\|\s*$/.test(line)) {
        if (list) { out.push(`</${list}>`); list = null; }
        if (/^\s*\|[\s:|-]+\|\s*$/.test(line)) continue; // 表头分隔行
        (table ||= []).push(line.trim().slice(1, -1).split("|").map((c) => c.trim()));
        continue;
      }
      flushTable();
      const m = line.match(/^\s*(?:([-*])|(\d+)\.)\s+(.*)/);
      if (m) {
        const tag = m[1] ? "ul" : "ol";
        if (list !== tag) { if (list) out.push(`</${list}>`); out.push(`<${tag}>`); list = tag; }
        out.push(`<li>${inline(m[3])}</li>`); continue;
      }
      if (list) { out.push(`</${list}>`); list = null; }
      const h = line.match(/^#{1,4}\s+(.*)/);
      if (/^#\s/.test(line) && out.length === 0) continue; // 档案的一级标题已在对话框标题里
      if (h) out.push(`<h4>${inline(h[1])}</h4>`);
      else if (line.trim()) out.push(`<p>${inline(line)}</p>`);
    }
    flushTable();
    if (list) out.push(`</${list}>`);
    return out.join("");
  }).join("");
}

function msgEl(m) {
  const el = document.createElement("div");
  el.className = `msg ${m.role}`;
  // 内容先填进 body，回溯按钮加在外面，免得被 innerHTML 冲掉
  const body = document.createElement("div");
  body.className = "body";
  if (m.role === "assistant") {
    body.innerHTML = md(m.content);
    const calls = m.meta ? JSON.parse(m.meta) : m.tools || [];
    if (calls.length) {
      const names = [];
      for (const c of calls) { const n = TOOL_LABELS[c.name] || c.name; if (!names.some((x) => x.n === n)) names.push({ n, err: c.error }); }
      body.insertAdjacentHTML("beforeend", `<div class="tools">${names.map((x) => `<span class="${x.err ? "err" : ""}">${esc(x.n)}</span>`).join("")}</div>`);
    }
  } else {
    body.textContent = m.content;
  }
  el.append(body);
  if (m.id) {
    const rw = document.createElement("button");
    rw.className = "rewind"; rw.type = "button"; rw.title = "回到这条之前，之后的消息都会删掉";
    rw.textContent = "↺";
    rw.onclick = async () => {
      const all = await api("/api/messages");
      const n = all.filter((x) => x.id >= m.id).length;
      if (!confirm(`回到这条之前？之后 ${n} 条消息会删掉（个人档案里的记忆保留）。`)) return;
      await api("/api/rewind", { message_id: m.id });
      loadMessages();
    };
    el.append(rw);
  }
  return el;
}

function ctxDivider() {
  const d = document.createElement("div");
  d.className = "ctxline";
  d.textContent = "新对话：下面的话不带上面的上下文";
  return d;
}

async function loadMessages() {
  const [msgs, ctx] = await Promise.all([api("/api/messages"), api("/api/context").catch(() => ({ after_id: 0 }))]);
  const log = $("log"); log.innerHTML = "";
  if (!msgs.length) {
    log.innerHTML = `<div class="welcome">点“开工”，或者直接说你现在在做什么。切换、想法、收工都可以在这里随口说。</div>`;
    return;
  }
  let drawn = false;
  msgs.forEach((m) => {
    if (!drawn && ctx.after_id && m.id > ctx.after_id) { log.append(ctxDivider()); drawn = true; }
    log.append(msgEl(m));
  });
  if (!drawn && ctx.after_id && msgs.length && msgs[msgs.length - 1].id <= ctx.after_id) log.append(ctxDivider());
  log.scrollTop = log.scrollHeight;
}

$("newChat").onclick = async () => {
  await api("/api/context/new", {});
  loadMessages();
  $("input").focus();
};

async function send(text) {
  text = text.trim();
  if (!text || busy) return;
  busy = true;
  const sendBtn = $("send");
  sendBtn.type = "button"; sendBtn.textContent = "停止";
  sendBtn.onclick = () => api("/api/chat/stop", {}).catch(() => {});
  const log = $("log");
  log.querySelector(".welcome")?.remove();
  log.append(msgEl({ role: "user", content: text }));
  // 流式显示：先放一个占位，收到文字和工具调用就边收边画
  const live = document.createElement("div");
  live.className = "msg assistant";
  const body = document.createElement("div");
  body.className = "body";
  const hint = document.createElement("div");
  hint.className = "msg pending"; hint.textContent = "助手在处理";
  const toolsEl = document.createElement("div");
  toolsEl.className = "tools";
  live.append(body, toolsEl); log.append(live, hint);
  log.scrollTop = log.scrollHeight;
  let acc = "", final = null;
  const toolNames = new Map();
  const drawTools = () => {
    toolsEl.innerHTML = [...toolNames].map(([n, st]) => `<span class="${st === "err" ? "err" : ""}">${esc(TOOL_LABELS[n] || n)}${st === "run" ? "…" : ""}</span>`).join("");
  };
  const onEvent = (e) => {
    if (e.type === "text") { acc += e.delta; body.innerHTML = md(acc); hint.remove(); }
    else if (e.type === "tool") { toolNames.set(e.name, "run"); drawTools(); }
    else if (e.type === "tool_done") { toolNames.set(e.name, e.error ? "err" : "ok"); drawTools(); }
    else if (e.type === "done") final = e;
    log.scrollTop = log.scrollHeight;
  };
  try {
    const resp = await fetch("/api/chat/stream", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text, model: $("model").value, effort: $("effort").value, use_mcp: $("useMcp").checked }),
    });
    if (!resp.ok) throw new Error(`请求失败（${resp.status}）`);
    const reader = resp.body.getReader();
    const dec = new TextDecoder();
    let buf = "";
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let i;
      while ((i = buf.indexOf("\n\n")) >= 0) {
        const chunk = buf.slice(0, i); buf = buf.slice(i + 2);
        if (chunk.startsWith("data: ")) onEvent(JSON.parse(chunk.slice(6)));
      }
    }
    if (!final) throw new Error("连接中断");
    live.replaceWith(msgEl({ role: "assistant", content: final.reply, tools: final.tools }));
  } catch (e) {
    live.replaceWith(msgEl({ role: "assistant", content: acc ? `${acc}\n\n（出错：${e.message}）` : `出错了：${e.message}` }));
  }
  hint.remove();
  log.scrollTop = log.scrollHeight;
  busy = false;
  sendBtn.type = "submit"; sendBtn.textContent = "发送"; sendBtn.onclick = null;
  refresh();
}

$("composer").onsubmit = (e) => { e.preventDefault(); const v = $("input").value; $("input").value = ""; send(v); };
$("input").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); $("composer").requestSubmit(); }
});
$("startBtn").onclick = () => send("开工");
$("endBtn").onclick = () => send("收工");
function syncMcp() { $("mcpWrap").hidden = !/gemini/i.test($("model").value); }
$("useMcp").checked = localStorage.getItem("useMcp") !== "0";
$("useMcp").onchange = () => localStorage.setItem("useMcp", $("useMcp").checked ? "1" : "0");
$("model").onchange = () => { localStorage.setItem("model", $("model").value); syncMcp(); };
$("effort").value = localStorage.getItem("effort") || "";
$("effort").onchange = () => localStorage.setItem("effort", $("effort").value);
$("refreshModels").onclick = async () => {
  const b = $("refreshModels"); b.disabled = true; b.textContent = "…";
  try {
    const r = await api("/api/models/refresh", {});
    localStorage.removeItem("model");
    $("model").options.length = 0;
    await refresh();
    b.title = `已更新，共 ${r.count} 个模型`;
    b.textContent = "✓";
    setTimeout(() => (b.textContent = "↻"), 2000);
  } catch (e) { b.title = "刷新失败"; b.textContent = "✕"; setTimeout(() => (b.textContent = "↻"), 2000); }
  b.disabled = false;
};
$("refreshServers").onclick = () => renderServers(true);

// ---------- 启动 ----------

refresh().then(loadMessages);
renderServers();
setInterval(tickTimer, 1000);
setInterval(() => { if (!busy) refresh(); }, 30000);
// 有档案在后台更新时，更频繁地刷新进度
setInterval(() => { if (!busy && S?.projects.some((p) => p.job?.state === "running")) refresh(); }, 4000);
setInterval(() => renderServers(), 30000);
