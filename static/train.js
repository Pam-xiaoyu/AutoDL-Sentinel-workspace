/* 训练工作台前端。

- 训练任务：实例自动连接（SSH 信息来自 AutoDL 实例列表，不需要手输密码）
- 文件：SFTP 浏览 / 上传 / 下载 / 删除
 - 结果回传：云端 runs 增量同步回本地回传目录
- 与 Sentinel 共用本地服务：接口前缀 /api/train，POST 带 X-Grab-Panel 头
- 界面仅中文；抢卡工作台支持中英切换
*/

"use strict";

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => [...document.querySelectorAll(sel)];

const S = {
  tasks: [],
  instances: [],
  filesPath: "/",
  filesOffset: 0,
  filesLimit: 500,
  filesTotal: 0,
  syncJobId: null,
  syncTimer: null,
  pollTimer: null,
  lastState: null,
};

/* ---------- 基础 ---------- */

async function trainApi(path, opts) {
  const o = Object.assign({ headers: {} }, opts || {});
  o.headers = Object.assign({ "X-Grab-Panel": "1" }, o.headers || {});
  const res = await fetch(path, o);
  let data = null;
  try { data = await res.json(); } catch (e) { /* 空响应 */ }
  if (!res.ok) {
    const msg = (data && typeof data.detail === "string") ? data.detail
      : (data && data.error) ? data.error : `HTTP ${res.status}`;
    throw new Error(msg);
  }
  return data || {};
}

async function post(path, body) {
  return trainApi(path, { method: "POST", headers: { "Content-Type": "application/json" },
                      body: JSON.stringify(body) });
}

function toast(msg, cls) {
  const box = $("#tToasts");
  if (!box) return;
  const el = document.createElement("div");
  el.className = "t-toast " + (cls || "");
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => el.remove(), 6000);
}

function fmtBytes(n) {
  if (n == null) return "—";
  if (n < 1024) return n + " B";
  if (n < 1024 ** 2) return (n / 1024).toFixed(1) + " KB";
  if (n < 1024 ** 3) return (n / 1024 ** 2).toFixed(1) + " MB";
  return (n / 1024 ** 3).toFixed(2) + " GB";
}

function fmtTime(ts) {
  if (!ts) return "—";
  const d = new Date(ts * 1000);
  return d.toLocaleString("zh-CN", { hour12: false });
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"]/g, (ch) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[ch]));
}

/* ---------- 视图切换 ---------- */

const TRAIN_VIEWS = { trainTasks: "tasks", trainFiles: "files", trainSync: "sync" };

function showTrainView(view) {
  const rent = $("#viewRent");
  const train = $("#trainMain");
  if (!rent || !train) return;
  rent.hidden = true;
  train.hidden = false;
  $$("#trainMain .train-view").forEach((v) => v.classList.toggle("active", v.dataset.view === view));
  $$(".sidebar .nav-item").forEach((a) => {
    a.classList.toggle("active", a.dataset.view === view);
    const dot = a.querySelector(".nav-dot");
    if (dot) dot.hidden = !(a.dataset.view === view);
  });
  const bc = $(".breadcrumb strong");
  const titles = { tasks: "训练任务", files: "文件", sync: "结果回传" };
  if (bc) bc.textContent = titles[view] || view;
  if (view === "files") refreshFiles();
  if (view === "sync") loadSyncList();
  if (view === "tasks") { pollOnce(); loadInstances(); }
}

function showRentView() {
  const rent = $("#viewRent");
  const train = $("#trainMain");
  if (rent) rent.hidden = false;
  if (train) train.hidden = true;
  $$(".sidebar .nav-item").forEach((a) => {
    a.classList.toggle("active", a.getAttribute("href") === "#workspace");
    const dot = a.querySelector(".nav-dot");
    if (dot) dot.hidden = true;
  });
  const bc = $(".breadcrumb strong");
  if (bc) bc.textContent = t("任务工作台");
}

/* 导航统一走 hash：点击只改 hash，hashchange 里切视图，避免请求发两遍。
   抢卡页的小节锚点（#sourceSection 等）不拦截，让浏览器照常滚动。 */
function applyHash() {
  const v = location.hash.replace(/^#/, "");
  if (TRAIN_VIEWS[v]) showTrainView(TRAIN_VIEWS[v]);
  else showRentView();
}

$$(".sidebar .nav-item[data-view]").forEach((a) => {
  a.addEventListener("click", (e) => {
    e.preventDefault();
    const target = a.getAttribute("href");
    if (location.hash === target) applyHash();
    else location.hash = target;
  });
});

window.addEventListener("hashchange", () => { applyHash(); if (trainActive()) pollOnce(); });

/* ---------- 我的实例（来自 AutoDL 登录会话） ---------- */

async function loadInstances() {
  const box = $("#tInstances");
  if (!box) return;
  try {
    const data = await trainApi("/api/train/instances");
    S.instances = data.instances || [];
    if (!S.instances.length) {
      box.innerHTML = '<p class="hint">没有实例。到 AutoDL 控制台租一台，或用上方「打开 AutoDL 登录」和抢卡功能。</p>';
      return;
    }
    box.innerHTML = S.instances.map((it) => `
      <div class="t-instance ${it.connected ? "active" : ""}">
        <div class="t-instance-main">
          <b>${esc(it.name || it.id)}</b>
          <span class="t-instance-meta">${esc(it.gpu || "GPU")} · ${esc(it.status || "未知状态")}</span>
          <span class="t-instance-meta">${esc(it.host || "（无 SSH 信息）")}:${it.port || 22}</span>
        </div>
        ${it.connected
          ? '<span class="t-badge on">已连接</span>'
          : `<button type="button" class="button button-small primary" data-connect="${esc(it.id)}" ${it.has_ssh ? "" : "disabled title=\"实例没有 SSH 信息（可能未开机）\""}>连接并查看训练</button>`}
      </div>`).join("");
    $$("#tInstances [data-connect]").forEach((b) => {
      b.addEventListener("click", () => connectInstance(b.dataset.connect));
    });
  } catch (e) {
    box.innerHTML = `<p class="hint">读取实例列表失败：${esc(e.message)}</p>`;
  }
}

async function connectInstance(id, retried = false) {
  const inst = S.instances.find((i) => i.id === id) || {};
  toast("连接中…");
  try {
    await post("/api/train/connect", { id });
    toast("已连接", "ok");
    await loadInstances();
    await pollOnce();
  } catch (e) {
    if (!retried && (e.message || "").includes("服务器身份变了")) {
      const ok = window.confirm(
        "这台服务器的主机指纹与上次不同（实例可能重开或重新租用）。\n" +
        "确认这是你自己的实例后，点「确定」会忘掉旧指纹并重连一次。");
      if (ok) {
        try { await post("/api/train/forget_fingerprint", { host: inst.host, port: inst.port }); }
        catch (_) { /* 忘指纹失败就让它再报一次 */ }
        toast("已更新指纹，重新连接…");
        return connectInstance(id, true);
      }
    }
    toast(e.message, "err");
    await loadInstances();
  }
}

const refreshInstancesBtn = $("#tRefreshInstances");
if (refreshInstancesBtn) refreshInstancesBtn.addEventListener("click", loadInstances);
const openLoginBtn = $("#tOpenLogin");
if (openLoginBtn) openLoginBtn.addEventListener("click", async () => {
  try {
    await post("/api/login", {});
    toast("已打开专用浏览器，登录后会看到实例列表", "ok");
    await loadInstances();
  } catch (e) { toast(e.message, "err"); }
});

/* ---------- 状态与概览 ---------- */

async function loadState() {
  try {
    const st = await trainApi("/api/train/state");
    S.lastState = st;
    const connected = st.connected;
    const inst = st.instance || {};
    const stateEl = $("#tConnState");
    if (stateEl) {
      stateEl.textContent = connected
        ? `${inst.name || inst.host} · ${inst.host}:${inst.port}`
        : "未连接实例";
    }
    const prof = st.profile || {};
    const profEl = $("#tProfile");
    if (profEl) {
      profEl.textContent = `当前项目：${esc(prof.name || "default")} · 云端 ${esc(prof.cloud_runs_dir || "—")} · 本地 ${esc(prof.local_runs_dir || "—")}`;
      profEl.hidden = false;
    }
  } catch (e) {
    /* 状态接口短暂失败不打断页面 */
  }
}

function renderChips(ov) {
  const chips = [];
  const banner = $("#tBanner");
  if (banner) {
    if (ov.error) {
      banner.textContent = ov.error;
      banner.hidden = false;
    } else {
      banner.hidden = true;
    }
  }
  if (ov.error) {
    const el0 = $("#tChips");
    if (el0) el0.innerHTML = "";
    return;
  }
  if (ov.gpus && ov.gpus.length) {
    ov.gpus.forEach((g) => {
      const mem = g.mem_used_mb != null && g.mem_total_mb
        ? ` ${Math.round(g.mem_used_mb)}/${Math.round(g.mem_total_mb)}MB` : "";
      chips.push(`<span class="chip">GPU ${esc(g.name)}${mem} 利用率 ${g.util ?? "?"}%</span>`);
    });
  } else {
    chips.push(`<span class="chip">未检测到 GPU（可能是无卡模式开机）</span>`);
  }
  if (ov.disk) {
    chips.push(`<span class="chip">磁盘 ${ov.disk.used_gb}/${ov.disk.total_gb} GB，剩 ${ov.disk.free_gb} GB</span>`);
  }
  if (ov.cpu && ov.cpu.cores) {
    chips.push(`<span class="chip">CPU ${ov.cpu.cores} 核${ov.cpu.load ? " 负载 " + ov.cpu.load.join("/") : ""}</span>`);
  }
  if (ov.mem) chips.push(`<span class="chip">内存 ${ov.mem.used_gb}/${ov.mem.total_gb} GB</span>`);
  const el = $("#tChips");
  if (el) el.innerHTML = chips.join("");
}

/* ---------- 任务表 ---------- */

const STATUS_LABEL = {
  done: "已完成", running: "训练中", running_val: "验证中", running_test: "测试评测中",
  recheck: "复测中", running_fallback: "运行中", error: "出错", interrupted: "中断",
  pending: "未开始", unknown: "读取失败",
};

function renderTasks(ov) {
  const body = $("#tTaskBody");
  if (!body) return;
  S.tasks = ov.tasks || [];
  const running = S.tasks.filter((t) => t.status && t.status.startsWith("running")).length
    + S.tasks.filter((t) => t.status === "recheck").length;
  const done = S.tasks.filter((t) => t.status === "done").length;
  const procs = ov.procs || [];
  const nTrain = procs.filter((p) => (p.cmd || "").includes("scripts.train")).length;
  const nEval = procs.filter((p) => (p.cmd || "").includes("scripts.eval_net")).length;
  const allDone = S.tasks.length > 0 && S.tasks.every((t) => t.status === "done");
  let tail = ov.runs_truncated ? "（只显示前 300 个目录）" : "";
  if (nTrain + nEval) {
    tail += `，后台进程：train×${nTrain} eval×${nEval}`;
  } else if (allDone) {
    tail += "，没有后台进程（可以到控制台手动关机）";
  }
  const sum = $("#tTaskSummary");
  if (sum) sum.textContent = `${S.tasks.length} 个实验，已完成 ${done} 个，${running} 个在跑${tail}`;
  const lr = $("#tLastRefresh");
  if (lr) lr.textContent = "刷新于 " + new Date().toLocaleTimeString("zh-CN", { hour12: false });
  const errEl = $("#tTaskError");
  if (errEl) errEl.textContent = ov.error || "";
  const emptyEl = $("#tTaskEmpty");
  if (emptyEl) emptyEl.classList.toggle("hidden", S.tasks.length > 0);

  body.innerHTML = S.tasks.map((t) => {
    const prog = t.progress;
    let progHtml = '<span class="hint">—</span>';
    if (prog) {
      const stepTxt = (t.status.startsWith("running") && prog.step != null && prog.steps)
        ? ` · ${prog.step}/${prog.steps} 步` : "";
      progHtml = `<div class="t-pbar"><div style="width:${prog.pct}%"></div></div>
        <span class="hint">${prog.epoch}/${prog.epochs} 轮${stepTxt}</span>`;
    }
    const eta = t.eta && t.eta.text
      ? (t.eta.kind === "none" ? `<span class="hint">${esc(t.eta.text)}</span>` : esc(t.eta.text))
      : '<span class="hint">—</span>';
    const cls = ["running", "running_val", "running_test", "recheck"].includes(t.status) ? " running" : "";
    return `<tr class="clickable${cls}" data-run="${esc(t.name)}">
      <td>${esc(t.name)}</td>
      <td>${esc(t.model || "—")}</td>
      <td>${t.fold ? "f" + t.fold : esc(t.split || "—")}</td>
      <td>${t.seed ?? "—"}</td>
      <td><span class="t-badge ${t.status}">${STATUS_LABEL[t.status] || t.status}</span>
        ${t.note ? `<div class="hint">${esc(t.note)}</div>` : ""}</td>
      <td>${progHtml}</td>
      <td class="num">${t.loss != null ? Number(t.loss).toFixed(4) : "—"}</td>
      <td class="num">${t.val_hit2 != null ? Number(t.val_hit2).toFixed(3) : "—"}</td>
      <td>${eta}</td>
    </tr>`;
  }).join("") || "";
  $$("#tTaskBody tr[data-run]").forEach((tr) =>
    tr.addEventListener("click", () => showDetail(tr.dataset.run)));
}

/* ---------- 任务详情 ---------- */

async function showDetail(name) {
  let d;
  try { d = await trainApi("/api/train/tasks/" + encodeURIComponent(name)); }
  catch (e) { toast(e.message, "err"); return; }
  $("#tModalTitle").textContent = name;
  const cfg = d.config || {};
  const tr = d.row || {};
  $("#tModalMeta").innerHTML = `<table>
    <tr><td>模型</td><td><b>${esc(cfg.model || "—")}</b></td><td>划分</td><td><b>${esc(cfg.split || "—")}${cfg.fold ? " 折" + cfg.fold : ""}</b></td>
        <td>种子</td><td><b>${cfg.seed ?? "—"}</b></td><td>参数</td><td><b>${cfg.params_m ? cfg.params_m + " M" : "—"}</b></td></tr>
    <tr><td>状态</td><td><b>${STATUS_LABEL[tr.status] || tr.status}</b></td>
        <td>心跳</td><td>${d.status_json ? `有（${d.status_age_s}s 前）` : "无"}</td>
        <td>进程</td><td>${tr.pid ? "PID " + tr.pid : "无"}</td>
        <td>文件</td><td>${d.files_total} 个</td></tr>
  </table>` + (tr.note ? `<p class="hint">${esc(tr.note)}</p>` : "");
  $("#tModalEta").innerHTML = `<b>预计完成：</b>${d.row.eta && d.row.eta.text ? esc(d.row.eta.text) : "—"}`;
  const m = d.metrics;
  $("#tModalMetrics").innerHTML = m && m.overall ? `
    <b>测试指标（${esc(m.split || "")}）：</b>
    MAE ${m.overall.mae?.toFixed(2)} px · hit@2 ${(m.overall["hit@2"] ?? 0).toFixed(3)} ·
    hit@3 ${(m.overall["hit@3"] ?? 0).toFixed(3)} · detect ${(m.overall.detect_rate ?? 0).toFixed(3)} ·
    false ${(m.overall.false_rate ?? 0).toFixed(3)}` : `<span class="hint">还没有测试评测（metrics.json）。</span>`;

  const rows = d.log_rows || [];
  const charts = $("#tCharts");
  charts.innerHTML = "";
  const mk = (key, label, color, fmt) => {
    const pts = rows.filter((r) => r[key] != null).map((r) => [r.epoch, r[key]]);
    const div = document.createElement("div");
    charts.appendChild(div);
    drawChart(div, [{ name: label, color, points: pts }], fmt);
  };
  if (rows.length) {
    mk("train_loss", "train_loss", "#5b7a1c", (v) => v.toFixed(4));
    mk("val_hit@2", "val hit@2", "#2f7d69", (v) => v.toFixed(3));
    mk("val_mae", "val MAE (px)", "#b07a1e", (v) => v.toFixed(2));
  } else {
    charts.innerHTML = '<p class="hint">没有 train_log.csv，画不了曲线。</p>';
  }

  $("#tModalFiles").innerHTML = (d.files || []).map((f) => {
    return `<tr><td>${esc(f.path.replace(/\\/g, "/"))}</td>
      <td>${fmtBytes(f.size)}</td>
      <td><a href="/api/train/files/download?path=${encodeURIComponent(f.path)}">下载</a></td></tr>`;
  }).join("") || '<tr><td class="hint">（空）</td></tr>';

  $("#tModal").hidden = false;
}

const modalClose = $("#tModalClose");
if (modalClose) modalClose.addEventListener("click", () => { $("#tModal").hidden = true; });
const modal = $("#tModal");
if (modal) modal.addEventListener("click", (e) => { if (e.target === modal) modal.hidden = true; });

/* ---------- SVG 折线图（不引外部库） ---------- */

function drawChart(el, series, fmtVal) {
  const W = 900, H = 180, PL = 46, PR = 12, PT = 10, PB = 22;
  const pts = series.flatMap((s) => s.points);
  if (!pts.length) { el.innerHTML = ""; return; }
  const xs = pts.map((p) => p[0]), ys = pts.map((p) => p[1]);
  let x0 = Math.min(...xs), x1 = Math.max(...xs);
  let y0 = Math.min(...ys), y1 = Math.max(...ys);
  if (x0 === x1) x1 = x0 + 1;
  if (y0 === y1) { y1 = y0 + 1e-6; y0 -= 1e-6; }
  const padY = (y1 - y0) * 0.08;
  y0 -= padY; y1 += padY;
  const X = (v) => PL + (v - x0) / (x1 - x0) * (W - PL - PR);
  const Y = (v) => PT + (y1 - v) / (y1 - y0) * (H - PT - PB);
  let grid = "";
  for (let i = 0; i <= 4; i++) {
    const yv = y0 + (y1 - y0) * i / 4;
    grid += `<line x1="${PL}" y1="${Y(yv)}" x2="${W - PR}" y2="${Y(yv)}" stroke="#e4e8ec"/>
      <text x="${PL - 6}" y="${Y(yv) + 4}" fill="#98a0a6" font-size="10" text-anchor="end">${fmtVal(yv)}</text>`;
  }
  const step = Math.max(1, Math.round((x1 - x0) / 8));
  for (let xv = Math.ceil(x0); xv <= x1; xv += step) {
    grid += `<text x="${X(xv)}" y="${H - 6}" fill="#98a0a6" font-size="10" text-anchor="middle">
      ${Math.round(xv)}</text>`;
  }
  const lines = series.map((s) => {
    const d = s.points.map((p, i) => `${i ? "L" : "M"}${X(p[0]).toFixed(1)},${Y(p[1]).toFixed(1)}`).join("");
    return `<path d="${d}" fill="none" stroke="${s.color}" stroke-width="1.6"/>
      <rect x="${PL + 2}" y="${PT + series.indexOf(s) * 16}" width="10" height="3" fill="${s.color}"/>
      <text x="${PL + 16}" y="${PT + series.indexOf(s) * 16 + 5}" fill="#98a0a6" font-size="11">${esc(s.name)}</text>`;
  }).join("");

  el.innerHTML = `<svg viewBox="0 0 ${W} ${H}" style="width:100%;background:#fafbfc;border:1px solid #e8ebee;border-radius:10px;margin:6px 0">
    ${grid}${lines}</svg>`;
}

/* ---------- 文件页 ---------- */

async function refreshFiles() {
  try {
    const fs = await trainApi(`/api/train/files?path=${encodeURIComponent(S.filesPath)}&offset=${S.filesOffset}&limit=${S.filesLimit}`);
    S.filesTotal = fs.total;
    renderFiles(fs);
  } catch (e) {
    S.filesTotal = 0;
    renderFiles({ path: S.filesPath || "/", entries: [], offset: 0, total: 0 });
    if (!S.lastState || S.lastState.connected) toast("列目录失败：" + e.message, "err");
  }
}

function renderFiles(fs) {
  const parts = fs.path.split("/").filter(Boolean);
  let acc = "";
  const crumbs = [`<a data-p="/">/</a>`];
  parts.forEach((p) => {
    acc += "/" + p;
    crumbs.push(`<a data-p="${esc(acc)}">${esc(p)}</a>`, `<span class="sep">/</span>`);
  });
  $("#tCrumbs").innerHTML = crumbs.join("");

  $("#tFileBody").innerHTML = fs.entries.map((e) => {
    const full = fs.path === "/" ? "/" + e.name : fs.path + "/" + e.name;
    return `<tr>
      <td><input type="checkbox" class="fsel" data-p="${esc(full)}"></td>
      <td>${e.is_dir ? `<a class="dir-link" data-p="${esc(full)}">📁 ${esc(e.name)}</a>`
                     : "📄 " + esc(e.name)}</td>
      <td class="num">${e.is_dir ? "—" : fmtBytes(e.size)}</td>
      <td>${fmtTime(e.mtime)}</td>
      <td>
        ${!e.is_dir ? `<a href="/api/train/files/download?path=${encodeURIComponent(full)}">下载</a>`
                    : `<a href="/api/train/files/download_dir?path=${encodeURIComponent(full)}">下载 tar.gz</a>`}
        <a class="dir-link" data-rename="${esc(full)}" data-is-dir="${e.is_dir}">改名</a>
      </td>
    </tr>`;
  }).join("");
  if (!fs.entries.length) {
    $("#tFileBody").innerHTML = '<tr class="empty-row"><td colspan="5" class="empty">这个目录是空的，或还没有连接实例。</td></tr>';
  }
  $("#tFilePageInfo").textContent = fs.total
    ? `共 ${fs.total} 项，当前显示 ${fs.offset + 1}–${fs.offset + fs.entries.length}`
    : "未连接或目录为空";

  $$("#tFileBody .dir-link[data-p]").forEach((a) =>
    a.addEventListener("click", () => { S.filesPath = a.dataset.p; S.filesOffset = 0; refreshFiles(); }));
  $$("#tFileBody [data-rename]").forEach((a) =>
    a.addEventListener("click", () => renamePrompt(a.dataset.rename, a.dataset.isDir === "true")));
  $$("#tCrumbs a").forEach((a) =>
    a.addEventListener("click", () => { S.filesPath = a.dataset.p; S.filesOffset = 0; refreshFiles(); }));
}

$("#tUp").addEventListener("click", () => {
  const parts = S.filesPath.split("/").filter(Boolean);
  parts.pop();
  S.filesPath = "/" + parts.join("/");
  S.filesOffset = 0;
  refreshFiles();
});
$("#tRefreshFiles").addEventListener("click", refreshFiles);
$("#tPrevPage").addEventListener("click", () => {
  if (S.filesOffset >= S.filesLimit) { S.filesOffset -= S.filesLimit; refreshFiles(); }
});
$("#tNextPage").addEventListener("click", () => {
  if (S.filesOffset + S.filesLimit < S.filesTotal) { S.filesOffset += S.filesLimit; refreshFiles(); }
});

$("#tAllowDelete").addEventListener("change", async (e) => {
  if (e.target.checked && !window.confirm("打开后就能在服务器上删文件、改名字。\n删除每次都会再确认一次。确定打开？")) {
    e.target.checked = false;
    return;
  }
  try {
    await post("/api/train/files/delete_allowed", { value: e.target.checked });
  } catch (err) { toast(err.message, "err"); }
});

$("#tMkdir").addEventListener("click", async () => {
  const name = prompt("新文件夹名：");
  if (!name) return;
  try {
    await post("/api/train/files/mkdir", { path: S.filesPath, name });
    refreshFiles();
  } catch (e) { toast(e.message, "err"); }
});

async function renamePrompt(p, isDir) {
  const name = p.split(/[\\/]/).pop();
  const newName = prompt("改成什么名字？", name);
  if (!newName || newName === name) return;
  try {
    await post("/api/train/files/rename", { path: p, new_name: newName });
    refreshFiles();
  } catch (e) { toast(e.message, "err"); }
}

$("#tDeleteSel").addEventListener("click", async () => {
  const sel = $$("#tFileBody .fsel:checked").map((c) => c.dataset.p);
  if (!sel.length) { toast("先勾选要删除的项", "err"); return; }
  if (!window.confirm(`确定删除 ${sel.length} 项？\n` + sel.slice(0, 6).join("\n") +
      (sel.length > 6 ? `\n…共 ${sel.length} 项` : "") + "\n\n删除后无法恢复！")) return;
  try {
    const r = await post("/api/train/files/delete", { paths: sel });
    toast(`已删除 ${r.deleted} 项（${r.files} 个文件，${fmtBytes(r.bytes)}）`, "ok");
    refreshFiles();
  } catch (e) { toast(e.message, "err"); }
});

$("#tUploadPathBtn").addEventListener("click", async () => {
  const p = $("#tUploadPath").value.trim();
  if (!p) { toast("填一个本地文件路径", "err"); return; }
  try {
    const r = await post("/api/train/files/upload_url", { local_path: p, remote_dir: S.filesPath });
    watchUpload(r.job_id, p.split(/[\\/]/).pop());
  } catch (e) { toast(e.message, "err"); }
});

$("#tFileInput").addEventListener("change", async (e) => {
  const files = [...e.target.files];
  for (const f of files) {
    const fd = new FormData();
    fd.append("remote_dir", S.filesPath);
    fd.append("file", f);
    try {
      const r = await trainApi("/api/train/files/upload", { method: "POST", body: fd });
      toast(`已上传 ${r.name}`, "ok");
    } catch (err) { toast(`上传 ${f.name} 失败：` + err.message, "err"); }
  }
  e.target.value = "";
  refreshFiles();
});

function watchUpload(jobId, name) {
  const box = $("#tUploadProgress");
  const el = document.createElement("div");
  el.className = "upl";
  box.appendChild(el);
  const t = setInterval(async () => {
    try {
      const j = await trainApi("/api/train/jobs/" + jobId);
      if (j.status === "error") { el.textContent = `${name} 失败：${j.error}`; clearInterval(t); return; }
      const pct = j.total ? `（${Math.round(j.done / j.total * 100)}%）` : "";
      el.textContent = `${name} ${fmtBytes(j.done)}${pct}`;
      if (j.status === "done") {
        el.textContent = `${name} 完成（${fmtBytes(j.total || j.done)}）`;
        clearInterval(t);
        refreshFiles();
        setTimeout(() => el.remove(), 4000);
      }
    } catch (e) { clearInterval(t); }
  }, 800);
}

/* ---------- 回传页 ---------- */

async function loadSyncList() {
  try {
    const data = await trainApi("/api/train/sync/list");
    const items = data.items || [];
    const sum = $("#tSyncSummary");
    if (sum) {
      const total = items.length;
      const cloudDone = items.filter((it) => it.has_metrics).length;
      const localDone = items.filter((it) => it.local_done).length;
      sum.textContent = total
        ? `${total} 个实验，云端已完成 ${cloudDone} 个，本地已有 ${localDone} 个`
        : "云端还没有 runs 目录";
    }
    if (!items.length) {
      $("#tSyncBody").innerHTML = '<tr class="empty-row"><td colspan="5" class="empty">云端还没有 runs 目录。</td></tr>';
      return;
    }
    $("#tSyncBody").innerHTML = items.map((it) => `
      <tr>
        <td><input type="checkbox" class="ssel" data-n="${esc(it.name)}" ${it.has_metrics && !it.local_done ? "checked" : ""}></td>
        <td>${esc(it.name)}</td>
        <td>${it.has_metrics ? '<span class="t-badge done">已完成</span>' : '<span class="t-badge pending">未完成</span>'}</td>
        <td>${it.local_done ? '<span class="t-badge done">本地已有</span>'
            : it.local_has ? '<span class="t-badge interrupted">本地部分</span>' : "—"}</td>
        <td><a href="/api/train/sync/download_tar?run=${encodeURIComponent(it.name)}">下载 tar.gz</a></td>
      </tr>`).join("");
  } catch (e) {
    $("#tSyncBody").innerHTML = `<tr class="empty-row"><td colspan="5" class="empty">${esc(e.message)}</td></tr>`;
  }
}

/* 页面刷新后恢复回传进度：JOBS 在后端进程内存里，刷新页面只丢了页面这一份引用；
   这里向后端要最近的任务，如果还在跑就接着轮询并显示进度。 */
async function recoverSyncJob() {
  try {
    const data = await trainApi("/api/train/sync/jobs");
    const items = data.items || [];
    if (!items.length) return;
    const latest = items[0];
    S.syncJobId = latest.job_id;
    $("#tSyncJob").hidden = false;
    renderSyncJob(latest);
    if (latest.status === "running" || latest.status === "paused") watchSyncJob();
    else if (latest.status === "pausing") watchSyncJob();
  } catch (e) { /* 没有任务或后端不支持时静默 */ }
}

const tSyncLoad = $("#tSyncLoad");
if (tSyncLoad) tSyncLoad.addEventListener("click", () => { loadSyncList(); recoverSyncJob(); });
const tSyncRun = $("#tSyncRun");
if (tSyncRun) tSyncRun.addEventListener("click", async () => {
  const runs = $$("#tSyncBody .ssel:checked").map((c) => c.dataset.n);
  if (!runs.length) { toast("先勾选要回传的 run", "err"); return; }
  try {
    const r = await post("/api/train/sync/run", { runs, include_best: $("#tIncludeBest").checked });
    S.syncJobId = r.job_id;
    $("#tSyncJob").hidden = false;
    watchSyncJob();
  } catch (e) { toast(e.message, "err"); }
});
/* 暂停/继续：后端只在文件之间停下，正在下载的那个文件会写完再停，
   所以暂停最多等一个文件下完；再点继续从断点接着跑。 */
const tSyncPause = $("#tSyncPause");
if (tSyncPause) tSyncPause.addEventListener("click", async () => {
  if (!S.syncJobId) return;
  try {
    const r = await post("/api/train/sync/pause/" + S.syncJobId, {});
    if (r && r.status) renderSyncJob(r);
    if (r && (r.status === "running" || r.status === "paused")) watchSyncJob();
  } catch (e) { toast(e.message, "err"); }
});

function renderSyncJob(j) {
  const box = $("#tSyncJob");
  if (!box) return;
  const pct = j.bytes_total ? Math.round(j.bytes_done / j.bytes_total * 100) : 0;
  const label = j.status === "error" ? "出错" : j.status === "done" ? "完成"
    : j.status === "paused" ? "已暂停" : "回传中";
  box.innerHTML = `<b>${label} ${pct}%</b> — ${j.files_done}/${j.files_total} 个文件，跳过 ${j.skipped}，${fmtBytes(j.bytes_done)}/${fmtBytes(j.bytes_total)}
    ${j.current ? "，当前 " + esc(j.current) : ""}
    <pre>${esc((j.log || []).slice(-12).join("\\n"))}</pre>
    ${j.mismatch && j.mismatch.length ? `<div class="train-banner">${j.mismatch.map(esc).join("<br>")}</div>` : ""}
    ${j.error ? `<div class="train-banner">${esc(j.error)}</div>` : ""}`;
  const btn = $("#tSyncPause");
  if (btn) {
    const active = j.status === "running" || j.status === "paused" || j.status === "pausing";
    btn.hidden = !active;
    btn.textContent = j.status === "running" ? "暂停回传" : (j.status === "paused" ? "继续回传" : "暂停中…");
    btn.disabled = j.status === "pausing";
  }
}

function watchSyncJob() {
  if (S.syncTimer) clearInterval(S.syncTimer);   // 连点"回传所选"时不叠加轮询
  const t = setInterval(async () => {
    if (!S.syncJobId) { clearInterval(t); return; }
    try {
      const j = await trainApi("/api/train/sync/job/" + S.syncJobId);
      renderSyncJob(j);
      if (j.status === "done" || j.status === "error") {
        clearInterval(t);
        toast(j.status === "done" ? "回传完成" : "回传出错：" + (j.error || ""), j.status === "done" ? "ok" : "err");
        loadSyncList();
      }
    } catch (e) { clearInterval(t); }
  }, 1000);
  S.syncTimer = t;
}

/* ---------- 轮询 ---------- */

function trainActive() {
  const main = $("#trainMain");
  return !!main && !main.hidden;
}

async function pollOnce() {
  // 远端完整探测比较重：只在训练视图可见时轮询
  if (document.hidden || !trainActive()) return;
  try {
    const ov = await trainApi("/api/train/tasks");
    if (!ov.error) {
      renderTasks(ov);
      renderChips(ov);
    } else {
      if (ov.tasks && ov.tasks.length) renderTasks(ov);
      else renderTasks({ tasks: [], error: ov.error });
      renderChips({ error: ov.error });
    }
  } catch (e) { /* 网络闪断，下轮再试 */ }
  loadState();
  if (!S.syncJobId) recoverSyncJob();
}

function startPolling() {
  if (S.pollTimer) clearInterval(S.pollTimer);
  S.pollTimer = setInterval(pollOnce, 5000);
}

/* ---------- 启动 ---------- */

applyHash();
loadInstances();
loadState().then(startPolling);
pollOnce();
recoverSyncJob();
