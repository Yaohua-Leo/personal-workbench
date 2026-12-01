/* =====================================================================
   本地 AI 工作台 — frontend controller (vanilla JS, no build step)
   API contracts are unchanged; this file only renders and calls /api/*.
   ===================================================================== */
"use strict";

const state = {
  selectedCreatorId: null,
  wechatRunning: false,
  schedulerRunning: false,
  pollTimer: null,
  settingsLoaded: false,
  kpiSnapshot: {},
  topicChart: null,
  profilesCache: {},
  postsCache: {},
  view: "overview",
  lastStatus: null,
  lastJobs: [],
  lastWatcher: {},
  myName: "",
  // jobId -> { banner, label, onDone(job), lastText } for jobs started from this page
  watchedJobs: {},
  pollFailures: 0,
};

const $ = (id) => document.getElementById(id);
const reduceMotion = () => window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;

/* ---------------------------------------------------------------- utils */
function escapeHtml(text) {
  return String(text ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

/** Only allow http(s) links in hrefs (feed/crawler data is untrusted). */
function safeUrl(url) {
  const raw = String(url || "").trim();
  if (!raw) return "";
  try {
    const u = new URL(raw);
    return (u.protocol === "http:" || u.protocol === "https:") && u.hostname ? u.href : "";
  } catch {
    return "";
  }
}

function splitCsv(text) {
  return String(text || "")
    .split(/[,，]/)
    .map((s) => s.trim())
    .filter(Boolean);
}

function fmtNum(n) {
  const v = Number(n || 0);
  if (v >= 10000) return `${(v / 10000).toFixed(v >= 100000 ? 0 : 1)}w`;
  return v.toLocaleString("zh-CN");
}

function fmtTime(iso) {
  if (!iso) return "";
  const d = new Date(String(iso).replace(" ", "T"));
  if (Number.isNaN(d.getTime())) return String(iso);
  const pad = (x) => String(x).padStart(2, "0");
  const now = new Date();
  const sameDay = d.toDateString() === now.toDateString();
  const hm = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  return sameDay ? `今天 ${hm}` : `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hm}`;
}

function hueOf(text) {
  let h = 0;
  for (const ch of String(text || "")) h = (h * 31 + ch.codePointAt(0)) % 360;
  return h;
}

function initialOf(text) {
  const t = String(text || "?").trim();
  return escapeHtml(Array.from(t)[0] || "?").toUpperCase();
}

function highlight(text, q) {
  const safe = escapeHtml(text);
  const needle = escapeHtml(q || "").trim();
  if (!needle) return safe;
  return safe.split(needle).join(`<mark>${needle}</mark>`);
}

function refreshIcons() {
  if (window.lucide?.createIcons) {
    try {
      window.lucide.createIcons();
    } catch {
      /* icons are decorative */
    }
  }
}

function renderMarkdownSafe(mdText) {
  const raw = String(mdText || "");
  if (window.marked?.parse && window.DOMPurify?.sanitize) {
    return window.DOMPurify.sanitize(window.marked.parse(raw));
  }
  return `<pre>${escapeHtml(raw)}</pre>`;
}

/** Replace innerHTML only when markup changed, so polling doesn't replay entrance animations. */
function setHtml(target, html) {
  const el = typeof target === "string" ? $(target) : target;
  if (!el || el._wbHtml === html) return false;
  el._wbHtml = html;
  el.innerHTML = html;
  return true;
}

function empty(icon, text) {
  return `<div class="empty"><div class="empty-icon"><i data-lucide="${icon}"></i></div><div>${text}</div></div>`;
}

function skeletonList(n = 3) {
  return Array.from({ length: n })
    .map(
      () =>
        `<div class="sk-block"><div class="skeleton sk-line w30"></div><div class="skeleton sk-line w80"></div><div class="skeleton sk-line w60"></div></div>`
    )
    .join("");
}

const API_TOKEN = document.querySelector('meta[name="wb-token"]')?.content || "";

async function apiJson(url, options = {}) {
  const { headers, ...rest } = options;
  const resp = await fetch(url, {
    credentials: "same-origin",
    ...rest,
    headers: { "Content-Type": "application/json", "X-Workbench-Token": API_TOKEN, ...(headers || {}) },
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    const detail = Array.isArray(data.detail)
      ? data.detail.map((d) => d.msg || JSON.stringify(d)).join("; ")
      : data.detail;
    throw new Error(detail || `请求失败 (${resp.status})`);
  }
  return data;
}

/* ------------------------------------------------------ feedback & motion */
function toast(message, kind = "ok", life = 4200) {
  const stack = $("toast-stack");
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.style.setProperty("--life", `${life}ms`);
  const icon = kind === "error" ? "circle-alert" : kind === "info" ? "loader" : "circle-check";
  el.innerHTML = `<i data-lucide="${icon}"></i><div>${escapeHtml(message)}</div>`;
  stack.appendChild(el);
  refreshIcons();
  const kill = () => {
    el.classList.add("out");
    setTimeout(() => el.remove(), 340);
  };
  const timer = setTimeout(kill, life);
  el.addEventListener("click", () => {
    clearTimeout(timer);
    kill();
  });
  while (stack.children.length > 4) stack.firstElementChild.remove();
}

/**
 * Inline banner for the view's context. kind: "ok" | "error" | "info".
 * Back-compat: a boolean third argument means isError.
 */
function showBanner(elId, message, kind = "ok") {
  if (kind === true) kind = "error";
  if (kind === false) kind = "ok";
  const el = $(elId);
  if (!el) return toast(message, kind);
  el.textContent = message;
  el.classList.remove("hidden", "error", "info");
  if (kind !== "ok") el.classList.add(kind);
  // restart the entrance animation
  el.style.animation = "none";
  void el.offsetWidth;
  el.style.animation = "";
  // If the banner lives in a hidden view, surface it as a toast too.
  if (!el.closest(".view")?.classList.contains("active") && kind !== "info") toast(message.split("\n")[0], kind);
  if (kind === "ok") {
    clearTimeout(el._hideTimer);
    el._hideTimer = setTimeout(() => el.classList.add("hidden"), 9000);
  }
}

async function withLoading(btn, fn) {
  if (!btn) return fn();
  if (btn.classList.contains("loading")) return undefined;
  btn.classList.add("loading");
  btn.setAttribute("aria-busy", "true");
  try {
    return await fn();
  } finally {
    btn.classList.remove("loading");
    btn.removeAttribute("aria-busy");
  }
}

function countUp(el, from, to, duration = 900) {
  if (reduceMotion() || from === to) {
    el.textContent = fmtNum(to);
    return;
  }
  const start = performance.now();
  const ease = (t) => 1 - Math.pow(1 - t, 4);
  const step = (now) => {
    const t = Math.min(1, (now - start) / duration);
    el.textContent = fmtNum(Math.round(from + (to - from) * ease(t)));
    if (t < 1) requestAnimationFrame(step);
  };
  requestAnimationFrame(step);
}

function initMotion() {
  // Ripple on buttons
  document.addEventListener("pointerdown", (ev) => {
    const btn = ev.target.closest(".btn, .platform-chip, .preset-chip");
    if (!btn || reduceMotion()) return;
    const rect = btn.getBoundingClientRect();
    const size = Math.max(rect.width, rect.height);
    const r = document.createElement("span");
    r.className = "ripple";
    r.style.width = r.style.height = `${size}px`;
    r.style.left = `${ev.clientX - rect.left - size / 2}px`;
    r.style.top = `${ev.clientY - rect.top - size / 2}px`;
    btn.appendChild(r);
    setTimeout(() => r.remove(), 700);
  });

  // Spotlight border on cards + ambient cursor glow
  const glow = $("cursor-glow");
  let gx = -9999;
  let gy = -9999;
  let raf = 0;
  document.addEventListener("pointermove", (ev) => {
    const card = ev.target.closest?.(".card, .kpi");
    if (card) {
      const rect = card.getBoundingClientRect();
      card.style.setProperty("--mx", `${ev.clientX - rect.left}px`);
      card.style.setProperty("--my", `${ev.clientY - rect.top}px`);
    }
    gx = ev.clientX;
    gy = ev.clientY;
    if (!raf && !reduceMotion()) {
      raf = requestAnimationFrame(() => {
        raf = 0;
        glow.style.transform = `translate3d(${gx - 260}px, ${gy - 260}px, 0)`;
      });
    }
  });

  // Topbar hairline on scroll
  const topbar = document.querySelector(".topbar");
  window.addEventListener(
    "scroll",
    () => topbar.classList.toggle("scrolled", window.scrollY > 8),
    { passive: true }
  );
}

/* ------------------------------------------------------------ navigation */
const VIEW_TITLES = { overview: "总览", wechat: "微信情报", creators: "博主策略", jobs: "任务中心" };

function moveNavIndicator() {
  const active = document.querySelector(".nav-item.active");
  const ind = $("nav-indicator");
  if (!active || !ind) return;
  const navRect = $("nav").getBoundingClientRect();
  const r = active.getBoundingClientRect();
  const horizontal = window.matchMedia("(max-width: 860px)").matches;
  if (horizontal) {
    ind.style.width = `${r.width}px`;
    ind.style.right = "auto";
    ind.style.transform = `translateX(${r.left - navRect.left}px)`;
  } else {
    ind.style.width = "";
    ind.style.right = "0";
    ind.style.transform = `translateY(${r.top - navRect.top}px)`;
  }
}

function switchView(name, { push = true } = {}) {
  if (!VIEW_TITLES[name]) name = "overview";
  const apply = () => {
    document.querySelectorAll(".view").forEach((v) => {
      const on = v.id === `view-${name}`;
      v.classList.toggle("active", on);
      v.classList.remove("entering");
      if (on && !document.startViewTransition) {
        void v.offsetWidth;
        v.classList.add("entering");
      }
    });
    document.querySelectorAll(".nav-item").forEach((n) => n.classList.toggle("active", n.dataset.view === name));
    $("view-title").textContent = VIEW_TITLES[name];
    state.view = name;
    moveNavIndicator();
    requestAnimationFrame(() => document.querySelectorAll(`#view-${name} .tabs`).forEach(moveTabIndicator));
    if (name === "creators" && state.topicChart) state.topicChart.resize();
  };
  if (push && location.hash !== `#${name}`) history.replaceState(null, "", `#${name}`);
  window.scrollTo({ top: 0, behavior: reduceMotion() ? "auto" : "smooth" });
  if (document.startViewTransition && !reduceMotion() && state.view !== name) {
    document.startViewTransition(apply);
  } else {
    apply();
  }
}

function initNav() {
  $("nav").addEventListener("click", (ev) => {
    const item = ev.target.closest(".nav-item");
    if (item) switchView(item.dataset.view);
  });
  document.addEventListener("click", (ev) => {
    const g = ev.target.closest("[data-goto]");
    if (g) switchView(g.dataset.goto);
  });
  window.addEventListener("resize", () => {
    moveNavIndicator();
    document.querySelectorAll(".tabs").forEach(moveTabIndicator);
  });
  const initial = location.hash.replace("#", "");
  switchView(VIEW_TITLES[initial] ? initial : "overview", { push: false });
}

function moveTabIndicator(group) {
  const active = group.querySelector(".tab.active");
  const ind = group.querySelector(".tabs-indicator");
  if (!active || !ind) return;
  ind.style.width = `${active.offsetWidth}px`;
  ind.style.transform = `translateX(${active.offsetLeft}px)`;
}

function initTabs() {
  document.querySelectorAll(".tabs").forEach((group) => {
    group.addEventListener("click", (ev) => {
      const btn = ev.target.closest(".tab");
      if (!btn || btn.classList.contains("active")) return;
      const tabs = Array.from(group.querySelectorAll(".tab"));
      const prevIdx = tabs.findIndex((b) => b.classList.contains("active"));
      const nextIdx = tabs.indexOf(btn);
      tabs.forEach((b) => {
        b.classList.toggle("active", b === btn);
        b.setAttribute("aria-selected", String(b === btn));
      });
      moveTabIndicator(group);
      const host = document.querySelector(`[data-tab-host="${group.dataset.tabGroup}"]`);
      host.querySelectorAll(".tab-pane").forEach((pane) => {
        const on = pane.id === `tab-${btn.dataset.tab}`;
        pane.classList.toggle("active", on);
        pane.classList.remove("entering");
        if (on) {
          pane.style.setProperty("--dir", nextIdx > prevIdx ? "18px" : "-18px");
          void pane.offsetWidth;
          pane.classList.add("entering");
        }
      });
    });
    moveTabIndicator(group);
  });
}

/* --------------------------------------------------------------- overlays */
function openOverlay(id) {
  const el = $(id);
  el.classList.remove("hidden", "closing");
  el.setAttribute("aria-hidden", "false");
  refreshIcons();
}

function closeOverlay(id) {
  const el = $(id);
  if (el.classList.contains("hidden")) return;
  if (reduceMotion()) {
    el.classList.add("hidden");
  } else {
    el.classList.add("closing");
    setTimeout(() => {
      el.classList.add("hidden");
      el.classList.remove("closing");
    }, 210);
  }
  el.setAttribute("aria-hidden", "true");
}

/* --------------------------------------------------------------- overview */
function tickClock() {
  const now = new Date();
  const pad = (x) => String(x).padStart(2, "0");
  $("hero-clock").textContent = `${pad(now.getHours())}:${pad(now.getMinutes())}`;
  $("hero-clock-sec").textContent = `:${pad(now.getSeconds())}`;
  const h = now.getHours();
  const greet = h < 5 ? "夜深了" : h < 11 ? "早上好" : h < 13 ? "中午好" : h < 18 ? "下午好" : "晚上好";
  $("hero-greeting").textContent = greet;
  const wk = ["日", "一", "二", "三", "四", "五", "六"][now.getDay()];
  $("hero-date").textContent = `${now.getFullYear()} 年 ${now.getMonth() + 1} 月 ${now.getDate()} 日 · 星期${wk}`;
}

function renderHeroSub() {
  const s = state.lastStatus?.stats || {};
  const pending = Number(s.wechat_messages_pending || 0);
  const running = state.lastJobs.filter((j) => j.status === "running").length;
  const parts = [];
  parts.push(pending ? `${pending} 条微信消息待总结` : "微信消息已全部处理");
  if (running) parts.push(`${running} 个后台任务运行中`);
  parts.push(state.wechatRunning ? "监听运行中" : "监听未启动");
  $("hero-sub").textContent = parts.join(" · ");
}

/* ------------------------------------------------------------ status/KPI */
function syncServiceButtons(watcher, scheduler) {
  state.wechatRunning = Boolean(watcher && watcher.running);
  state.schedulerRunning = Boolean(scheduler && scheduler.running);
  state.lastWatcher = watcher || {};

  const sw = $("btn-watch-toggle");
  sw.setAttribute("aria-checked", String(state.wechatRunning));
  $("watcher-beacon").classList.toggle("live", state.wechatRunning);
  $("watcher-state").textContent = state.wechatRunning
    ? `运行中 · ${(watcher.chats || []).join("、") || "—"} · 已收 ${watcher.message_count ?? 0} 条`
    : "未启动";

  const left = $("btn-watch-toggle-left");
  left.className = `btn ${state.wechatRunning ? "btn-danger" : "btn-ghost"}`;
  setHtml(left, `<i data-lucide="${state.wechatRunning ? "square" : "radio"}"></i><span>${state.wechatRunning ? "停止实时监听" : "启动实时监听"}</span>`);

  const sched = $("btn-sched-toggle");
  sched.setAttribute("aria-checked", String(state.schedulerRunning));
  $("sched-beacon").classList.toggle("live", state.schedulerRunning);
  $("sched-jobs-count").textContent = state.schedulerRunning ? `${(scheduler.jobs || []).length} 个任务` : "未启动";

  $("runtime-beacon").classList.toggle("live", state.wechatRunning || state.schedulerRunning);
  refreshIcons();
}

const KPI_ITEMS = [
  { key: "wechat_messages_pending", label: "待总结微信", icon: "inbox", accent: true },
  { key: "wechat_messages", label: "微信总消息", icon: "message-circle" },
  { key: "wechat_hourly_digests", label: "每小时简报", icon: "file-text" },
  { key: "creators", label: "追踪博主", icon: "users" },
  { key: "creator_posts", label: "收录作品", icon: "film" },
  { key: "post_analyses", label: "已拆解作品", icon: "sparkles" },
  { key: "creator_profiles", label: "博主画像", icon: "pie-chart" },
];

function renderKpiSkeleton() {
  setHtml("stats-bar", KPI_ITEMS.map(() => `<div class="skeleton sk-kpi"></div>`).join(""));
}

function renderStatsBento(s) {
  const bar = $("stats-bar");
  if (!bar.querySelector(".kpi")) {
    bar.innerHTML = KPI_ITEMS.map(
      (it, i) => `
      <div class="kpi ${it.accent ? "accent" : ""}" style="--i:${i}">
        <div class="kpi-top"><span>${escapeHtml(it.label)}</span><i data-lucide="${it.icon}"></i></div>
        <div class="kpi-value" id="kpi-${it.key}">0</div>
        <span class="kpi-spark"></span>
      </div>`
    ).join("");
    refreshIcons();
  }
  for (const it of KPI_ITEMS) {
    const el = $(`kpi-${it.key}`);
    if (!el) continue;
    const prev = state.kpiSnapshot[it.key];
    const target = Number(s[it.key] ?? 0);
    state.kpiSnapshot[it.key] = target;
    if (prev === undefined) {
      countUp(el, 0, target, 1100 + KPI_ITEMS.indexOf(it) * 60);
    } else if (prev !== target) {
      countUp(el, prev, target, 600);
      const tile = el.closest(".kpi");
      tile.classList.remove("bump");
      void tile.offsetWidth;
      tile.classList.add("bump");
    }
  }
  const pending = Number(s.wechat_messages_pending || 0);
  const badge = $("nav-badge-wechat");
  badge.textContent = pending > 99 ? "99+" : String(pending);
  badge.classList.toggle("hidden", !pending);
}

async function loadStatus() {
  const data = await apiJson("/api/status");
  state.lastStatus = data;
  const s = data.stats || {};
  $("config-subtitle").textContent = `${data.llm_model || "未设模型"} · 监听：${(data.listen_chats || []).join("、") || "未配置"}`;

  $("llm-status-dot").classList.toggle("ok", Boolean(data.llm_key_configured));
  $("llm-pill-label").textContent = `${data.llm_model || "未设模型"}${data.llm_key_configured ? "" : "（未填 Key）"}`;

  state.myName = (data.my_names || [])[0] || "";
  $("hero-name").textContent = state.myName || "欢迎回来";

  if (!state.settingsLoaded) {
    $("input-listen-chats").value = (data.listen_chats || []).join(", ");
    $("input-my-names").value = (data.my_names || []).join(", ");
    state.settingsLoaded = true;
  }

  syncServiceButtons(data.wechat_watcher, data.scheduler);
  renderStatsBento(s);
  renderHeroSub();
}

/* ------------------------------------------------------------------ jobs */
const JOB_STATUS = {
  queued: ["排队中", "accent"],
  running: ["运行中", "accent"],
  canceling: ["终止中", "amber"],
  succeeded: ["已完成", "emerald"],
  failed: ["失败", "rose"],
  canceled: ["已终止", "amber"],
  interrupted: ["已中断", "amber"],
};
const ACTIVE_JOB = new Set(["queued", "running", "canceling"]);
const isActiveJob = (j) => ACTIVE_JOB.has(j?.status);

const JOB_KIND = {
  crawl: ["采集", "radar"],
  transcribe: ["批量转写", "captions"],
  transcribe_post: ["视频转写", "captions"],
  digest: ["微信简报", "sparkles"],
  analyze: ["单篇拆解", "scan-text"],
  profile: ["博主画像", "user-round-search"],
};

function jobProgress(j) {
  const p = j.progress || {};
  const total = Number(p.total || 0);
  const current = Math.min(Number(p.current || 0), total || Infinity);
  const pct = total > 0 ? Math.round((current / total) * 100) : null;
  return { total, current, pct, text: p.text || "" };
}

function jobProgressText(j) {
  const { total, current, pct, text } = jobProgress(j);
  if (text) return pct !== null ? `${text} · ${pct}%` : text;
  return total > 0 ? `${current}/${total}` : "";
}

function jobResultSummary(j) {
  const r = j.result || {};
  if (!Object.keys(r).length) return "";
  switch (j.kind) {
    case "digest":
      return r.skipped ? `无需生成（待处理 ${r.total_pending ?? 0} 条）` : `简报 #${r.digest_id} · 有效 ${r.kept_count} 条 · 强提醒 ${(r.high_priority || []).length} 条`;
    case "analyze":
      return r.cached ? "命中缓存（未重复调用模型）" : `Hook：${r.title_hook || "—"}`;
    case "profile":
      return `画像 · ${r.creator_name || ""} · 样本 ${r.window_post_count ?? 0} 篇`;
    case "transcribe":
      return `检查 ${r.checked ?? 0} · 处理 ${r.processed ?? r.checked ?? 0} · 成功 ${r.transcribed ?? 0}${(r.errors || []).length ? ` · 失败 ${(r.errors || []).length}` : ""}${r.canceled ? " · 已取消剩余" : ""}`;
    case "transcribe_post":
      return `来源 ${r.source || "—"} · ${r.chars ?? 0} 字`;
    default:
      return JSON.stringify(r).slice(0, 240);
  }
}

function jobCard(j, i, { compact = false } = {}) {
  const [label, tone] = JOB_STATUS[j.status] || [j.status, ""];
  const [kindLabel, kindIcon] = JOB_KIND[j.kind] || [j.kind, "cog"];
  const active = isActiveJob(j);
  const logs = (j.logs || []).slice(compact ? -3 : -8);
  const summary = jobResultSummary(j);
  const prog = jobProgress(j);
  const cancellable = j.cancellable ?? j.status === "running";
  const chip = j.status === "failed" ? "tint-rose" : active ? "tint-iris" : j.status === "succeeded" ? "tint-emerald" : "tint-amber";
  const bar = active
    ? prog.pct === null
      ? '<div class="progress"></div>'
      : `<div class="progress determinate" role="progressbar" aria-valuenow="${prog.pct}" aria-valuemin="0" aria-valuemax="100"><span style="width:${prog.pct}%"></span></div>`
    : "";
  return `
    <div class="item job ${active ? "is-active" : ""}" style="--i:${i}" data-job-id="${escapeHtml(j.job_id)}" data-status="${escapeHtml(j.status)}">
      <div class="job-head">
        <div class="icon-chip ${chip}"><i data-lucide="${kindIcon}"></i></div>
        <div class="job-title" title="${escapeHtml(j.title)}">${escapeHtml(j.title)}</div>
        <span class="badge ${tone}">${escapeHtml(label)}</span>
        ${cancellable && compact ? `<button class="icon-btn job-cancel-mini" type="button" title="终止任务" aria-label="终止任务" data-action="cancel-job" data-id="${escapeHtml(j.job_id)}"><i data-lucide="circle-stop"></i></button>` : ""}
      </div>
      <div class="item-meta" style="margin-top:6px"><span>#${escapeHtml(j.job_id)} · ${escapeHtml(kindLabel)}</span><span class="t">${escapeHtml(fmtTime(j.started_at))}</span></div>
      ${bar}
      ${active ? `<div class="job-progress-text"${prog.text || prog.pct !== null ? "" : " hidden"}><span>${escapeHtml(prog.text || "")}</span><b>${prog.pct !== null ? `${prog.current}/${prog.total} · ${prog.pct}%` : ""}</b></div>` : ""}
      ${j.error ? `<div class="job-error">${escapeHtml(j.error)}</div>` : ""}
      ${summary && !active ? `<div class="job-result">${escapeHtml(summary)}</div>` : ""}
      ${logs.length ? `<pre class="terminal">${logs.map((l, k) => `<span class="term-line" style="--i:${k}">${escapeHtml(l)}</span>`).join("")}${active ? '<span class="cursor"></span>' : ""}</pre>` : ""}
      ${cancellable && !compact ? `<div class="btn-row mt"><button class="btn btn-danger btn-sm" type="button" data-action="cancel-job" data-id="${escapeHtml(j.job_id)}"><i data-lucide="square"></i><span>终止任务</span></button></div>` : ""}
    </div>`;
}

/** Structural key of a job card: when unchanged, polling patches progress/logs in place. */
function jobShapeKey(j, compact) {
  const p = jobProgress(j);
  return [j.job_id, j.status, j.error, jobResultSummary(j), j.cancellable ?? "", p.pct === null ? "i" : "d", compact ? "c" : ""].join("\u0001");
}

function patchJobCard(card, j, compact) {
  const prog = jobProgress(j);
  const bar = card.querySelector(".progress.determinate > span");
  if (bar && prog.pct !== null) {
    bar.style.width = `${prog.pct}%`;
    bar.parentElement.setAttribute("aria-valuenow", String(prog.pct));
  }
  const pt = card.querySelector(".job-progress-text");
  if (pt) {
    pt.hidden = !(prog.text || prog.pct !== null);
    pt.querySelector("span").textContent = prog.text || "";
    pt.querySelector("b").textContent = prog.pct !== null ? `${prog.current}/${prog.total} · ${prog.pct}%` : "";
  }
  const term = card.querySelector(".terminal");
  const logs = (j.logs || []).slice(compact ? -3 : -8);
  if (term && term._wbLogs !== logs.join("\n")) {
    const prev = new Set((term._wbLogs || "").split("\n"));
    term._wbLogs = logs.join("\n");
    // Lines already on screen don't animate again; only new ones slide in.
    term.innerHTML =
      logs.map((l, k) => `<span class="term-line" style="--i:${k}${prev.has(l) ? ";animation:none" : ""}">${escapeHtml(l)}</span>`).join("") +
      (isActiveJob(j) ? '<span class="cursor"></span>' : "");
  }
}

function renderJobList(containerId, list, { compact = false, emptyHtml }) {
  const el = $(containerId);
  if (!el) return;
  if (!list.length) {
    el._wbJobKey = null;
    setHtml(el, emptyHtml);
    return;
  }
  // A card gains/loses its terminal when logs appear, so log presence is part of the shape.
  const key = list.map((j) => jobShapeKey(j, compact) + ((j.logs || []).length ? "L" : "")).join("\u0002");
  const sameShape = el._wbJobKey === key && el.querySelectorAll("[data-job-id]").length === list.length;
  if (!sameShape) {
    el._wbJobKey = key;
    setHtml(el, list.map((j, i) => jobCard(j, i, { compact })).join(""));
    list.forEach((j) => {
      const t = el.querySelector(`[data-job-id="${CSS.escape(j.job_id)}"] .terminal`);
      if (t) t._wbLogs = (j.logs || []).slice(compact ? -3 : -8).join("\n");
    });
    return;
  }
  list.forEach((j) => {
    const card = el.querySelector(`[data-job-id="${CSS.escape(j.job_id)}"]`);
    if (card) patchJobCard(card, j, compact);
  });
}

/** Quietly update an inline banner's text without replaying its entrance animation. */
function updateBannerQuiet(elId, message, kind = "info") {
  const el = $(elId);
  if (!el) return;
  if (el.classList.contains("hidden") || !el.classList.contains(kind)) return showBanner(elId, message, kind);
  if (el.textContent !== message) el.textContent = message;
}

/** Start a background job via POST {background:true} and follow it until it finishes. */
async function startBackgroundJob(url, body, { banner, label, onDone }) {
  const job = await apiJson(url, { method: "POST", body: JSON.stringify({ ...body, background: true }) });
  if (!job || !job.job_id) {
    // Endpoint answered synchronously (e.g. older server) - treat as finished result.
    if (onDone) await onDone({ status: "succeeded", result: job || {} });
    return job;
  }
  state.watchedJobs[job.job_id] = { banner, label, onDone, lastText: "" };
  const tag = job.deduplicated ? "已在后台运行中" : "已转入后台";
  showBanner(banner, `${label}${tag}（任务 #${job.job_id}），可在「任务中心」查看进度或终止。`, "info");
  toast(`${label}${tag} · #${job.job_id}`, "info", 2600);
  await loadRuntimeJobs();
  return job;
}

async function settleWatchedJobs(jobs) {
  const ids = Object.keys(state.watchedJobs);
  if (!ids.length) return;
  for (const id of ids) {
    const w = state.watchedJobs[id];
    let job = jobs.find((j) => j.job_id === id);
    if (!job) {
      try {
        job = await apiJson(`/api/jobs/${encodeURIComponent(id)}`);
      } catch {
        continue;
      }
    }
    if (isActiveJob(job)) {
      const text = jobProgressText(job);
      const msg = `${w.label}进行中（#${id}）${text ? `：${text}` : "…"}`;
      if (msg !== w.lastText) {
        w.lastText = msg;
        updateBannerQuiet(w.banner, msg, "info");
      }
      continue;
    }
    delete state.watchedJobs[id];
    if (job.status === "succeeded") {
      try {
        if (w.onDone) await w.onDone(job);
      } catch (err) {
        showBanner(w.banner, err.message, "error");
      }
    } else if (job.status === "canceled") {
      showBanner(w.banner, `${w.label}已终止（#${id}）。${jobResultSummary(job)}`, "ok");
      toast(`${w.label}已终止`, "ok");
    } else {
      showBanner(w.banner, `${w.label}失败（#${id}）：${job.error || job.status}`, "error");
    }
  }
}

function activeJobFor(kind, paramKey, value) {
  return (state.lastJobs || []).find((j) => j.kind === kind && isActiveJob(j) && Number((j.params || {})[paramKey]) === Number(value));
}

async function loadRuntimeJobs() {
  const data = await apiJson("/api/jobs");
  state.pollFailures = 0;
  const jobs = data.jobs || [];
  const watcher = data.wechat_watcher || {};
  const scheduler = data.scheduler || {};
  state.lastJobs = jobs;
  syncServiceButtons(watcher, scheduler);

  const runningJobs = jobs.filter(isActiveJob);
  const wasBusy = state.hadActiveJobs;
  state.hadActiveJobs = runningJobs.length > 0;
  $("runtime-summary").textContent =
    `微信监听：${watcher.running ? `运行中（${(watcher.chats || []).join("、")} · 已收 ${watcher.message_count} 条）` : watcher.external ? `已在其他窗口运行（PID ${watcher.external.pid}）` : "未启动"}` +
    ` ｜ 定时调度：${scheduler.running ? `运行中（${(scheduler.jobs || []).length} 任务）` : scheduler.external ? `已在其他窗口运行（PID ${scheduler.external.pid}）` : "未启动"}` +
    ` ｜ 后台任务：${runningJobs.length} 运行中 / ${jobs.length} 历史`;

  const nb = $("nav-badge-jobs");
  nb.textContent = String(runningJobs.length);
  nb.classList.toggle("hidden", !runningJobs.length);

  renderJobList("jobs-list", jobs.slice(0, 8), {
    emptyHtml: empty("list-video", "暂无后台任务记录。采集、转写、AI 简报、单篇拆解与博主画像都会在这里显示进度。"),
  });
  renderJobList("overview-jobs", [...runningJobs, ...jobs.filter((j) => !isActiveJob(j))].slice(0, 3), {
    compact: true,
    emptyHtml: empty("coffee", "一切安静 · 没有正在运行的任务"),
  });

  const logs = watcher.recent_logs || [];
  setHtml("watcher-logs-text", logs.length
    ? logs.slice(-15).map((l, k) => `<span class="term-line" style="--i:${k}">${escapeHtml(l)}</span>`).join("") + (watcher.running ? '<span class="cursor"></span>' : "")
    : `<span class="subtle">${watcher.running ? "等待新消息…" : "监听未启动。启动后这里会实时滚动显示收到的消息。"}</span>${watcher.running ? '<span class="cursor"></span>' : ""}`);

  refreshIcons();
  renderHeroSub();
  syncPostJobButtons();

  await settleWatchedJobs(jobs);

  if (runningJobs.length > 0 || watcher.running || Object.keys(state.watchedJobs).length) {
    scheduleJobPolling();
  } else {
    if (state.pollTimer) {
      clearTimeout(state.pollTimer);
      state.pollTimer = null;
    }
    if (wasBusy) await Promise.allSettled([loadStatus(), loadCreators(), loadPostsAndProfiles(), loadWechatMessages()]);
  }
}

/** Reflect running analyze / transcribe jobs on the matching post buttons (survives re-render). */
function syncPostJobButtons() {
  document.querySelectorAll('[data-action="analyze"], [data-action="transcribe"]').forEach((btn) => {
    const kind = btn.dataset.action === "analyze" ? "analyze" : "transcribe_post";
    const busy = Boolean(activeJobFor(kind, "post_id", btn.dataset.id));
    btn.classList.toggle("loading", busy);
    btn.toggleAttribute("aria-busy", busy);
    btn.disabled = busy;
  });
}

function scheduleJobPolling() {
  if (state.pollTimer) return;
  const delay = state.pollFailures ? Math.min(2500 * Math.pow(2, state.pollFailures), 30000) : 2500;
  state.pollTimer = setTimeout(async () => {
    state.pollTimer = null;
    try {
      await loadRuntimeJobs();
    } catch {
      state.pollFailures += 1;
      const stillNeeded =
        state.wechatRunning ||
        (state.lastJobs || []).some(isActiveJob) ||
        Object.keys(state.watchedJobs).length > 0;
      if (stillNeeded) scheduleJobPolling();
    }
  }, delay);
}

async function doCancelJob(jobId, btn) {
  await withLoading(btn, async () => {
    try {
      await apiJson(`/api/jobs/${encodeURIComponent(jobId)}/cancel`, { method: "POST" });
      toast(`已发送终止请求：#${jobId}`);
      await loadRuntimeJobs();
    } catch (err) {
      toast(err.message, "error");
    }
  });
}
window.handleCancelJob = (jobId) => doCancelJob(jobId);

/* --------------------------------------------------------------- digests */
function alertCard(a, i) {
  return `
    <div class="item alert-item" style="--i:${i}">
      <div class="item-meta"><span><strong>${escapeHtml(a.sender)}</strong><span class="badge">${escapeHtml(a.chat_name)}</span></span><span class="t">${escapeHtml(a.time || fmtTime(a.hour_end) || "")}</span></div>
      <div class="item-body">${escapeHtml(a.reason)}：<span class="action">${escapeHtml(a.action_item)}</span></div>
      ${a.deadline ? `<div class="deadline"><i data-lucide="alarm-clock"></i>截止 ${escapeHtml(a.deadline)}</div>` : ""}
    </div>`;
}

function digestCard(d, i) {
  const sums = (d.summaries || [])
    .map(
      (s) => `<div class="summary-row"><span class="badge accent">${escapeHtml(s.chat_name)}${s.message_count != null ? ` · ${escapeHtml(s.message_count)}` : ""}</span><span>${escapeHtml(s.summary)}</span></div>`
    )
    .join("");
  return `
    <div class="item" style="--i:${i}">
      <div class="item-meta"><span><i data-lucide="clock" style="width:13px;height:13px"></i>${escapeHtml(fmtTime(d.hour_start))} → ${escapeHtml(fmtTime(d.hour_end))}</span><span>分析 ${escapeHtml(d.message_count)} 条</span></div>
      ${sums || '<div class="item-body muted">无会话摘要</div>'}
      ${d.markdown_path ? `<div class="archive"><i data-lucide="archive"></i>${escapeHtml(d.markdown_path)}</div>` : ""}
    </div>`;
}

async function loadDigests() {
  const data = await apiJson("/api/digests?limit=20");
  const digests = data.digests || [];
  const pending = data.pending_messages || [];

  const alerts = [];
  for (const d of digests) {
    for (const hp of d.high_priority || []) alerts.push({ ...hp, hour_end: d.hour_end });
  }

  $("alerts-count").textContent = String(alerts.length);
  setHtml("alerts-list", alerts.length
    ? alerts.slice(0, 10).map(alertCard).join("")
    : empty("bell-off", "暂无高优先级强提醒"));
  setHtml("overview-alerts", alerts.length
    ? alerts.slice(0, 3).map(alertCard).join("")
    : empty("bell-off", "暂无需要你立即处理的事项"));

  setHtml("digests-list", digests.length
    ? digests.map(digestCard).join("")
    : empty("calendar-clock", "尚未生成每小时简报，点击“立即生成 AI 简报”即可触发。"));

  if (digests.length) {
    const d = digests[0];
    $("overview-digest-meta").textContent = `${fmtTime(d.hour_start)} → ${fmtTime(d.hour_end)} · ${d.message_count} 条`;
    setHtml("overview-digest",
      (d.summaries || [])
        .map(
          (s, i) => `<div class="item" style="--i:${i};margin-bottom:8px"><div class="summary-row" style="margin-top:0"><span class="badge accent">${escapeHtml(s.chat_name)}</span><span>${escapeHtml(s.summary)}</span></div></div>`
        )
        .join("") || empty("file-text", "该时段无会话摘要"));
  } else {
    $("overview-digest-meta").textContent = "";
    setHtml("overview-digest", empty("sparkles", "还没有简报 · 在“快捷操作”里点“生成简报”试试"));
  }

  $("pending-count").textContent = String(pending.length);
  refreshIcons();
}

async function loadWechatMessages() {
  const chatName = $("msg-filter-chat").value;
  const includeSum = $("msg-include-summarized").checked;
  const qs = new URLSearchParams({ chat_name: chatName, include_summarized: String(includeSum), limit: "80" });
  const data = await apiJson(`/api/wechat/messages?${qs.toString()}`);
  const select = $("msg-filter-chat");
  const currentVal = select.value;
  select.innerHTML = ['<option value="">全部会话</option>']
    .concat((data.chat_names || []).map((n) => `<option value="${escapeHtml(n)}">${escapeHtml(n)}</option>`))
    .join("");
  select.value = currentVal;

  const msgs = data.messages || [];
  setHtml("pending-list", msgs.length
    ? msgs
        .map((m, i) => {
          const tag = m.summarized === 0 ? ["待总结", "amber"] : m.summarized === 1 ? ["已总结", "emerald"] : ["已去噪", ""];
          return `
            <div class="msg" style="--i:${i}">
              <div class="avatar" style="--h:${hueOf(m.sender)}">${initialOf(m.sender)}</div>
              <div>
                <div class="msg-head"><strong>${escapeHtml(m.sender)}</strong><span>${escapeHtml(m.chat_name)}</span><span class="badge ${tag[1]}">${tag[0]}</span><span class="t" title="${escapeHtml(m.received_at)}">${escapeHtml(fmtTime(m.received_at))}</span></div>
                <div class="msg-text">${escapeHtml(m.content)}</div>
              </div>
            </div>`;
        })
        .join("")
    : empty("inbox", "当前条件下暂无本地微信消息。"));
  refreshIcons();
}

/* -------------------------------------------------------------- creators */
async function loadCreators() {
  const data = await apiJson("/api/creators");
  const creators = data.creators || [];
  const select = $("creator-select");
  select.innerHTML = ['<option value="">全部博主</option>']
    .concat(
      creators.map(
        (c) => `<option value="${escapeHtml(c.id)}">[${escapeHtml(c.platform)}] ${escapeHtml(c.name)}（${escapeHtml(c.post_count ?? 0)} 篇）</option>`
      )
    )
    .join("");
  if (state.selectedCreatorId) select.value = String(state.selectedCreatorId);

  const rssCreators = creators.filter((c) => c.fetch_mode === "rsshub" || c.fetch_mode === "wewe_rss");
  setHtml("rss-creators-list", rssCreators.length
    ? rssCreators
        .map(
          (c, i) => `
          <div class="item" style="--i:${i}">
            <div class="item-meta"><span><span class="badge accent">${escapeHtml(c.fetch_mode)}</span><strong style="color:var(--text)">${escapeHtml(c.name)}</strong>${escapeHtml(c.post_count ?? 0)} 篇</span><span class="t">${escapeHtml(c.last_fetched_at ? fmtTime(c.last_fetched_at) : "未同步")}</span></div>
            <div class="archive"><i data-lucide="link"></i>${escapeHtml(c.profile_url)}</div>
          </div>`
        )
        .join("")
    : empty("rss", "尚未添加 RSSHub / WeWe-RSS 订阅源。"));
  refreshIcons();
}

function cssVar(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}

const CHART_PALETTE = ["--accent", "--accent-2", "--emerald", "--amber", "--rose"];
const CHART_EXTRA = ["#c4a7ff", "#7dd3fc", "#f0abfc", "#fcd34d"];

function chartColors(n) {
  const base = CHART_PALETTE.map(cssVar).concat(CHART_EXTRA);
  return Array.from({ length: n }, (_, i) => base[i % base.length]);
}

function renderTopicChart(topicDistribution) {
  const canvas = $("topic-chart");
  if (state.topicChart) {
    state.topicChart.destroy();
    state.topicChart = null;
  }
  if (!canvas || !window.Chart) return;
  const entries = Object.entries(topicDistribution || {});
  if (!entries.length) return;
  const colors = chartColors(entries.length);
  state.topicChart = new window.Chart(canvas, {
    type: "doughnut",
    data: {
      labels: entries.map(([k]) => k),
      datasets: [
        {
          data: entries.map(([, v]) => Number(v) || 1),
          backgroundColor: colors,
          borderColor: cssVar("--bg") || "#07080b",
          borderWidth: 3,
          borderRadius: 6,
          hoverOffset: 10,
          spacing: 2,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      cutout: "72%",
      animation: reduceMotion() ? false : { animateRotate: true, animateScale: true, duration: 1200, easing: "easeOutQuart" },
      plugins: {
        legend: { display: false },
        tooltip: {
          backgroundColor: cssVar("--surface-solid"),
          titleColor: cssVar("--text"),
          bodyColor: cssVar("--text-2"),
          borderColor: cssVar("--border-strong"),
          borderWidth: 1,
          padding: 10,
          cornerRadius: 10,
        },
      },
    },
  });
}

function postCard(p, i) {
  state.postsCache[p.id] = p;
  const hasAnalysis = Boolean(p.analysis_id);
  const isVideo = p.media_type === "video" || p.media_type === "short_video";
  let painPoints = [];
  try {
    painPoints = JSON.parse(p.comment_pain_points_json || "[]");
  } catch {
    painPoints = [];
  }
  const href = safeUrl(p.post_url);
  return `
    <div class="item post" style="--i:${i}">
      <div class="item-meta"><span><span class="badge accent">${escapeHtml(p.platform)}</span>${escapeHtml(p.creator_name)}${isVideo ? '<span class="badge">视频</span>' : ""}</span><span class="t">${escapeHtml(fmtTime(p.published_at || p.fetched_at))}</span></div>
      <div class="post-title">${escapeHtml(p.title || p.post_uid)}</div>
      ${p.content ? `<div class="post-excerpt">${escapeHtml((p.content || "").slice(0, 220))}</div>` : ""}
      <div class="metrics">
        <span title="点赞"><i data-lucide="heart"></i>${fmtNum(p.likes_count)}</span>
        <span title="评论"><i data-lucide="message-circle"></i>${fmtNum(p.comments_count)}</span>
        <span title="收藏"><i data-lucide="star"></i>${fmtNum(p.collects_count)}</span>
        ${p.transcript ? `<span class="transcript-flag"><i data-lucide="captions"></i>转写 ${escapeHtml(p.transcript.length)} 字</span>` : ""}
      </div>
      ${
        hasAnalysis
          ? `<div class="analysis">
              <div><b>Hook</b><span>${escapeHtml(p.title_hook)}</span></div>
              <div><b>论点</b><span>${escapeHtml(p.core_thesis)}</span></div>
              <div><b>结构</b><span>${escapeHtml(p.narrative_structure)}</span></div>
              <div><b>情绪</b><span>${escapeHtml(p.emotional_value)}</span></div>
              ${painPoints.length ? `<div><b>评论痛点</b><span>${escapeHtml(painPoints.join("；"))}</span></div>` : ""}
            </div>`
          : ""
      }
      <div class="post-actions">
        ${href ? `<a class="btn btn-ghost btn-sm" href="${escapeHtml(href)}" target="_blank" rel="noopener noreferrer"><i data-lucide="external-link"></i><span>原文</span></a>` : ""}
        ${isVideo ? `<button class="btn btn-ghost btn-sm" type="button" data-action="transcribe" data-id="${Number(p.id)}" data-force="${Boolean(p.transcript)}"><i data-lucide="captions"></i><span>${p.transcript ? "重新转写" : "字幕 / 转写"}</span></button>` : ""}
        <button class="btn btn-primary btn-sm" type="button" data-action="analyze" data-id="${Number(p.id)}" data-force="${hasAnalysis}"><i data-lucide="scan-text"></i><span>${hasAnalysis ? "重新拆解" : "单篇拆解"}</span></button>
        ${p.analysis_markdown ? `<button class="btn btn-ghost btn-sm" type="button" data-action="post-md" data-id="${Number(p.id)}"><i data-lucide="book-open"></i><span>完整报告</span></button>` : ""}
      </div>
    </div>`;
}

async function loadPostsAndProfiles() {
  const q = state.selectedCreatorId ? `?creator_id=${encodeURIComponent(state.selectedCreatorId)}` : "";
  const data = await apiJson(`/api/posts${q}`);
  const posts = data.posts || [];
  const profiles = data.profiles || [];
  state.profilesCache = {};
  state.postsCache = {};

  const profileEl = $("profile-view");
  if (profiles.length) {
    const p = profiles[0];
    state.profilesCache[p.id] = p;
    const dist = Object.entries(p.topic_distribution || {});
    const colors = chartColors(dist.length);
    const total = dist.reduce((acc, [, v]) => acc + (Number(v) || 0), 0);
    const changed = setHtml(profileEl, `
      <div class="profile ${dist.length ? "" : "no-chart"}">
        ${dist.length ? `<div class="chart-box"><canvas id="topic-chart"></canvas><div class="chart-center"><div><b>${escapeHtml(dist.length)}</b><span>选题类别</span></div></div></div>` : ""}
        <div>
          <div class="item-meta"><span><span class="profile-name" style="color:var(--text)">${escapeHtml(p.creator_name)}</span><span class="badge accent">${escapeHtml(p.platform)}</span><span class="badge">样本 ${escapeHtml(p.window_post_count)} 篇</span></span><span class="t">${escapeHtml(fmtTime(p.created_at))}</span></div>
          <div class="legend">${dist
            .map(([k, v], i) => `<span style="--i:${i};--c:${colors[i]}"><i></i>${escapeHtml(k)} <b style="color:var(--text)">${total ? Math.round(((Number(v) || 0) / total) * 100) : 0}%</b></span>`)
            .join("") || '<span class="subtle">无选题标签</span>'}</div>
          <div class="kv">
            <div><b>发布节奏</b><span>${escapeHtml(p.posting_cadence)}</span></div>
            <div><b>爆款差异</b><span>${escapeHtml(p.hit_vs_flop_insights)}</span></div>
          </div>
          ${p.full_markdown ? `<div class="btn-row mt"><button class="btn btn-ghost btn-sm" type="button" data-action="profile-md" data-id="${Number(p.id)}"><i data-lucide="book-open"></i><span>阅读完整画像报告</span></button></div>` : ""}
        </div>
      </div>`);
    if (changed || !state.topicChart) requestAnimationFrame(() => renderTopicChart(p.topic_distribution));
  } else {
    if (state.topicChart) {
      state.topicChart.destroy();
      state.topicChart = null;
    }
    setHtml(profileEl, empty("pie-chart", "选择一位博主后，设置样本数并点击“生成深度画像”。"));
  }

  $("posts-count").textContent = String(posts.length);
  setHtml("posts-list", posts.length
    ? posts.map(postCard).join("")
    : `<div style="grid-column:1/-1">${empty("layers", "暂无作品记录，可切换到“采集博主”或“RSS 订阅”标签页添加目标。")}</div>`);
  refreshIcons();
  syncPostJobButtons();
}

function openMarkdownModal(title, mdText) {
  $("md-modal-title").textContent = title;
  setHtml("md-modal-body", renderMarkdownSafe(mdText));
  openOverlay("md-modal");
}

window.openProfileMarkdown = function (profileId) {
  const p = state.profilesCache[profileId];
  if (p) openMarkdownModal(`博主纵向画像 — ${p.creator_name}`, p.full_markdown);
};
window.openPostMarkdown = function (postId) {
  const p = state.postsCache[postId];
  if (p) openMarkdownModal(`单篇拆解 — ${p.title || p.post_uid}`, p.analysis_markdown);
};

async function doTranscribe(postId, force = false, btn = null) {
  await withLoading(btn, async () => {
    try {
      await startBackgroundJob(`/api/posts/${postId}/transcribe`, { force: Boolean(force) }, {
        banner: "creator-feedback",
        label: `作品 #${postId} 视频转写`,
        onDone: async (job) => {
          const res = job.result || {};
          showBanner("creator-feedback", `转写完成（来源：${res.source}，共 ${res.chars} 字）`);
          toast(`作品 #${postId} 转写完成`);
          await loadPostsAndProfiles();
        },
      });
    } catch (err) {
      showBanner("creator-feedback", err.message, "error");
    }
  });
  syncPostJobButtons();
}

async function doAnalyzePost(postId, force, btn) {
  await withLoading(btn, async () => {
    try {
      await startBackgroundJob(`/api/posts/${postId}/analyze`, { force }, {
        banner: "creator-feedback",
        label: `作品 #${postId} 单篇拆解`,
        onDone: async (job) => {
          const cached = job.result && job.result.cached;
          showBanner("creator-feedback", cached ? `作品 #${postId} 已有拆解结果（命中缓存）。` : `作品 #${postId} 拆解完成并已归档 Markdown。`);
          toast(`作品 #${postId} 拆解完成`);
          await Promise.all([loadStatus(), loadPostsAndProfiles()]);
        },
      });
    } catch (err) {
      showBanner("creator-feedback", err.message, "error");
    }
  });
  syncPostJobButtons();
}
window.handleTranscribe = (id, force = false) => doTranscribe(id, force);
window.handleAnalyzePost = (id, force) => doAnalyzePost(id, force);

/* delegated actions for dynamically rendered buttons */
document.addEventListener("click", (ev) => {
  const btn = ev.target.closest("[data-action]");
  if (!btn) return;
  const id = btn.dataset.id;
  switch (btn.dataset.action) {
    case "transcribe":
      doTranscribe(Number(id), btn.dataset.force === "true", btn);
      break;
    case "analyze":
      doAnalyzePost(Number(id), btn.dataset.force === "true", btn);
      break;
    case "post-md":
      window.openPostMarkdown(Number(id));
      break;
    case "profile-md":
      window.openProfileMarkdown(Number(id));
      break;
    case "cancel-job":
      doCancelJob(id, btn);
      break;
    default:
      break;
  }
});

/* ------------------------------------------------------------ LLM modal */
async function openLlmModal() {
  try {
    const cfg = await apiJson("/api/settings/llm");
    $("llm-base-url").value = cfg.base_url || "";
    $("llm-model").value = cfg.model || "";
    $("llm-api-key").value = "";
    $("llm-key-status").textContent = cfg.api_key_configured ? `已配置 ${cfg.api_key_masked}` : "未配置";
    $("llm-modal-feedback").classList.add("hidden");
    openOverlay("llm-modal");
    setTimeout(() => $("llm-base-url").focus(), 60);
  } catch (err) {
    toast(err.message, "error");
  }
}

/* ------------------------------------------------------------- refresh */
async function refreshAll() {
  // allSettled: one failing panel (e.g. flaky network) must not blank the others.
  const results = await Promise.allSettled([loadStatus(), loadDigests(), loadWechatMessages(), loadCreators(), loadPostsAndProfiles(), loadRuntimeJobs()]);
  const failed = results.find((r) => r.status === "rejected");
  if (failed) throw failed.reason;
}

/* ------------------------------------------------------- service toggles */
async function runWeChatCheck(btn) {
  await withLoading(btn, async () => {
    try {
      showBanner("wechat-feedback", "正在检测 PC 微信进程与 wxauto4 连接…", "info");
      const res = await apiJson("/api/wechat/check", { method: "POST" });
      if (res.wxauto_connected) {
        showBanner(
          "wechat-feedback",
          `微信连接正常！当前账号：${res.nickname || "已登录"}，检测到会话 ${res.session_count} 个（版本 ${(res.detected_versions || []).join(", ")}）`
        );
      } else {
        showBanner("wechat-feedback", `微信未连接：${res.error}`, "error");
      }
      if (state.view === "overview") toast(res.wxauto_connected ? "微信连接正常" : `微信未连接：${res.error}`, res.wxauto_connected ? "ok" : "error");
    } catch (err) {
      showBanner("wechat-feedback", err.message, "error");
    }
  });
}

async function toggleWeChatWatcher(ev) {
  const sw = $("btn-watch-toggle");
  sw.classList.add("busy");
  try {
    if (state.wechatRunning) {
      await apiJson("/api/wechat/watch/stop", { method: "POST" });
      showBanner("wechat-feedback", "已停止微信实时监听。");
      if (state.view === "overview") toast("已停止微信实时监听");
    } else {
      const chats = splitCsv($("input-listen-chats").value);
      await apiJson("/api/wechat/watch/start", { method: "POST", body: JSON.stringify({ chats }) });
      showBanner("wechat-feedback", `微信实时监听已启动：${chats.join(", ")}`);
      if (state.view === "overview") toast(`微信实时监听已启动：${chats.join("、") || "默认会话"}`);
    }
    await loadRuntimeJobs();
  } catch (err) {
    showBanner("wechat-feedback", err.message, "error");
    if (state.view === "overview") toast(err.message, "error");
  } finally {
    sw.classList.remove("busy");
  }
}

async function toggleScheduler() {
  const sw = $("btn-sched-toggle");
  sw.classList.add("busy");
  try {
    if (state.schedulerRunning) {
      await apiJson("/api/scheduler/stop", { method: "POST" });
      toast("已停止 APScheduler 定时调度");
    } else {
      await apiJson("/api/scheduler/start", { method: "POST", body: JSON.stringify({ digest_minute: 0, sync_minutes: 15 }) });
      toast("定时调度已启动（整点生成简报 + 每 15 分钟同步媒体源）");
    }
    await loadRuntimeJobs();
  } catch (err) {
    toast(err.message, "error");
  } finally {
    sw.classList.remove("busy");
  }
}

/* ---------------------------------------------------------------- digest */
async function runDigest(dryRun, btn) {
  await withLoading(btn, async () => {
    try {
      const since = $("digest-since").value;
      const until = $("digest-until").value;
      const chats = splitCsv($("digest-chats").value);
      const include_summarized = $("digest-include-summarized").checked;
      if (!dryRun) {
        await startBackgroundJob("/api/digests/run", { dry_run: false, notify: false, since, until, chats, include_summarized }, {
          banner: "wechat-feedback",
          label: "微信 AI 简报",
          onDone: async (job) => {
            const res = job.result || {};
            if (res.skipped) {
              showBanner("wechat-feedback", `所选范围无有效消息（已清理 ${res.noise_count} 条噪音）。`);
              toast("所选范围无有效消息");
            } else {
              showBanner("wechat-feedback", `简报 #${res.digest_id} 已生成（强提醒 ${(res.high_priority || []).length} 条）。`);
              toast(`简报 #${res.digest_id} 已生成 · 强提醒 ${(res.high_priority || []).length} 条`);
            }
            await Promise.all([loadStatus(), loadDigests(), loadWechatMessages()]);
          },
        });
        return;
      }
      showBanner("wechat-feedback", "正在去噪预览…", "info");
      const res = await apiJson("/api/digests/run", {
        method: "POST",
        body: JSON.stringify({ dry_run: true, notify: false, since, until, chats, include_summarized }),
      });
      if (dryRun) {
        $("wechat-feedback").classList.add("hidden");
        setHtml("digest-preview-stats", `
          <div><b>${escapeHtml(res.total_pending)}</b><span>命中消息</span></div>
          <div><b>${escapeHtml(res.noise_count)}</b><span>过滤噪音</span></div>
          <div><b style="color:var(--accent)">${escapeHtml(res.kept_count)}</b><span>有效消息</span></div>`);
        $("digest-preview-text").textContent = res.grouped_text || "（无有效内容）";
        const card = $("digest-preview");
        card.classList.remove("hidden");
        card.style.animation = "none";
        void card.offsetWidth;
        card.style.animation = "";
        refreshIcons();
      } else if (res.skipped) {
        showBanner("wechat-feedback", `所选范围无有效消息（已清理 ${res.noise_count} 条噪音）。`);
        toast("所选范围无有效消息");
      } else {
        showBanner("wechat-feedback", `简报 #${res.digest_id} 已生成（强提醒 ${res.high_priority.length} 条）。`);
        toast(`简报 #${res.digest_id} 已生成 · 强提醒 ${res.high_priority.length} 条`);
        await Promise.all([loadStatus(), loadDigests(), loadWechatMessages()]);
      }
    } catch (err) {
      showBanner("wechat-feedback", err.message, "error");
      if (state.view === "overview") toast(err.message, "error");
    }
  });
}

/* ---------------------------------------------------------------- search */
function openSearch() {
  openOverlay("search-overlay");
  setTimeout(() => $("search-input").focus(), 30);
}

async function runSearch() {
  const q = $("search-input").value.trim();
  if (!q) return;
  const body = $("search-results-body");
  body.innerHTML = skeletonList(3);
  $("search-meta").textContent = "检索中…";
  try {
    const res = await apiJson(`/api/search?q=${encodeURIComponent(q)}`);
    const wc = res.wechat_messages || [];
    const posts = res.creator_posts || [];
    $("btn-clear-search").classList.remove("hidden");
    $("search-meta").textContent = `微信命中 ${wc.length} 条 · 作品命中 ${posts.length} 条`;
    let i = 0;
    const wcHtml = wc
      .map(
        (m) => `<div class="hit" style="--i:${i++}"><div class="icon-chip tint-emerald"><i data-lucide="message-circle"></i></div><div><div class="hit-meta"><span>${escapeHtml(m.chat_name)}</span><span>${escapeHtml(m.sender)}</span><span>${escapeHtml(fmtTime(m.received_at))}</span></div><div class="hit-text">${highlight(m.content, q)}</div></div></div>`
      )
      .join("");
    const postHtml = posts
      .map(
        (p) => `<div class="hit" style="--i:${i++}"><div class="icon-chip tint-iris"><i data-lucide="film"></i></div><div><div class="hit-meta"><span>${escapeHtml(p.platform)}</span><span>${escapeHtml(p.creator_name)}</span><span>${escapeHtml(fmtTime(p.published_at))}</span></div><div class="hit-text"><strong>${highlight(p.title, q)}</strong></div><div class="hit-text subtle">${highlight((p.content || "").slice(0, 140), q)}</div></div></div>`
      )
      .join("");
    body.innerHTML =
      (wcHtml ? `<div class="palette-group">微信消息</div>${wcHtml}` : "") +
      (postHtml ? `<div class="palette-group">博主作品</div>${postHtml}` : "") ||
      empty("search-x", `没有找到与“${escapeHtml(q)}”相关的内容`);
    refreshIcons();
  } catch (err) {
    body.innerHTML = empty("circle-alert", escapeHtml(err.message));
    $("search-meta").textContent = "检索失败";
    refreshIcons();
  }
}

/* ---------------------------------------------------------------- theme */
function initTheme() {
  $("btn-theme-toggle").addEventListener("click", () => {
    const next = document.documentElement.dataset.theme === "light" ? "dark" : "light";
    const apply = () => {
      document.documentElement.dataset.theme = next;
      try {
        localStorage.setItem("wb-theme", next);
      } catch {
        /* private mode */
      }
      if (state.profilesCache && Object.keys(state.profilesCache).length) {
        const p = Object.values(state.profilesCache)[0];
        renderTopicChart(p.topic_distribution);
      }
    };
    if (document.startViewTransition && !reduceMotion()) document.startViewTransition(apply);
    else apply();
  });
}

/* --------------------------------------------------------- event wiring */
function bind(id, evt, fn) {
  const el = $(id);
  if (el) el.addEventListener(evt, fn);
}

function initBindings() {
  bind("btn-open-llm-modal", "click", openLlmModal);
  bind("btn-close-llm-modal", "click", () => closeOverlay("llm-modal"));
  bind("btn-close-md-modal", "click", () => closeOverlay("md-modal"));
  bind("btn-open-search", "click", openSearch);
  for (const id of ["llm-modal", "md-modal", "search-overlay"]) {
    bind(id, "click", (ev) => {
      if (ev.target.id === id) closeOverlay(id);
    });
  }

  document.querySelectorAll(".preset-chip").forEach((chip, i) => {
    chip.style.setProperty("--i", i);
    chip.addEventListener("click", () => {
      $("llm-base-url").value = chip.dataset.url || "";
      $("llm-model").value = chip.dataset.model || "";
      showBanner("llm-modal-feedback", `已填入 ${chip.textContent} 预设（记得填写或确认 API Key 后保存）。`);
    });
  });

  bind("btn-toggle-key-vis", "click", () => {
    const input = $("llm-api-key");
    input.type = input.type === "password" ? "text" : "password";
    setHtml("btn-toggle-key-vis", `<i data-lucide="${input.type === "password" ? "eye" : "eye-off"}"></i>`);
    refreshIcons();
  });

  bind("btn-test-llm", "click", (ev) =>
    withLoading(ev.currentTarget, async () => {
      try {
        showBanner("llm-modal-feedback", "正在发送连通性探针请求，请稍候…", "info");
        const res = await apiJson("/api/settings/llm/test", {
          method: "POST",
          body: JSON.stringify({
            base_url: $("llm-base-url").value.trim(),
            model: $("llm-model").value.trim(),
            api_key: $("llm-api-key").value.trim(),
          }),
        });
        showBanner("llm-modal-feedback", `连通成功！模型 ${res.model} 响应耗时 ${res.latency_ms} ms，回复：“${res.reply}”`);
      } catch (err) {
        showBanner("llm-modal-feedback", err.message, "error");
      }
    })
  );

  bind("llm-settings-form", "submit", async (ev) => {
    ev.preventDefault();
    const btn = ev.currentTarget.querySelector('[type="submit"]');
    await withLoading(btn, async () => {
      try {
        const res = await apiJson("/api/settings/llm", {
          method: "PUT",
          body: JSON.stringify({
            base_url: $("llm-base-url").value.trim(),
            model: $("llm-model").value.trim(),
            api_key: $("llm-api-key").value.trim(),
          }),
        });
        $("llm-api-key").value = "";
        $("llm-key-status").textContent = res.api_key_configured ? `已配置 ${res.api_key_masked}` : "未配置";
        showBanner("llm-modal-feedback", `模型配置已保存并立即生效（${res.model} @ ${res.base_url}）。`);
        await loadStatus();
      } catch (err) {
        showBanner("llm-modal-feedback", err.message, "error");
      }
    });
  });

  bind("btn-wechat-check", "click", (ev) => runWeChatCheck(ev.currentTarget));
  bind("btn-wechat-check-left", "click", (ev) => runWeChatCheck(ev.currentTarget));
  bind("btn-watch-toggle", "click", toggleWeChatWatcher);
  bind("btn-watch-toggle-left", "click", toggleWeChatWatcher);
  bind("btn-sched-toggle", "click", toggleScheduler);
  bind("btn-refresh-all", "click", async (ev) => {
    const b = ev.currentTarget;
    b.classList.add("spinning");
    try {
      await refreshAll();
      toast("已刷新全部数据");
    } catch (err) {
      toast(err.message, "error");
    } finally {
      setTimeout(() => b.classList.remove("spinning"), 400);
    }
  });

  bind("btn-toggle-digest-opts", "click", (ev) => {
    const c = $("digest-advanced-opts");
    c.classList.toggle("open");
    ev.currentTarget.setAttribute("aria-expanded", String(c.classList.contains("open")));
  });
  bind("btn-close-preview", "click", () => $("digest-preview").classList.add("hidden"));

  bind("btn-save-wechat-cfg", "click", (ev) =>
    withLoading(ev.currentTarget, async () => {
      try {
        const res = await apiJson("/api/settings/wechat", {
          method: "PUT",
          body: JSON.stringify({ listen_chats: $("input-listen-chats").value, my_names: $("input-my-names").value }),
        });
        showBanner("wechat-feedback", `监控配置已保存到 .env：监听 [${res.listen_chats.join(", ")}]，昵称 [${res.my_names.join(", ")}]`);
        await loadStatus();
      } catch (err) {
        showBanner("wechat-feedback", err.message, "error");
      }
    })
  );

  bind("btn-load-sessions", "click", (ev) =>
    withLoading(ev.currentTarget, async () => {
      try {
        const res = await apiJson("/api/wechat/sessions");
        const picker = $("sessions-picker");
        picker.classList.remove("hidden");
        const current = splitCsv($("input-listen-chats").value);
        picker.innerHTML = (res.sessions || []).length
          ? res.sessions
              .slice(0, 30)
              .map(
                (s, i) => `<button type="button" class="session-chip ${current.includes(s.name) ? "added" : ""}" style="--i:${i}" data-name="${escapeHtml(s.name)}">${current.includes(s.name) ? "✓" : "+"} ${escapeHtml(s.name)}</button>`
              )
              .join("")
          : `<span class="subtle">未读取到侧边栏会话</span>`;
      } catch (err) {
        showBanner("wechat-feedback", err.message, "error");
      }
    })
  );
  bind("sessions-picker", "click", (ev) => {
    const btn = ev.target.closest(".session-chip");
    if (!btn) return;
    const name = btn.getAttribute("data-name");
    const input = $("input-listen-chats");
    const current = splitCsv(input.value);
    if (name && !current.includes(name)) {
      current.push(name);
      input.value = current.join(", ");
      btn.classList.add("added");
      btn.textContent = `✓ ${name}`;
    }
  });

  bind("btn-pull-history", "click", (ev) =>
    withLoading(ev.currentTarget, async () => {
      try {
        const rawChats = $("pull-chats").value || $("input-listen-chats").value;
        const chats = splitCsv(rawChats);
        const load_times = Number($("pull-load-times").value || 0);
        const exact = $("pull-exact").checked;
        showBanner("wechat-feedback", "正在从 PC 微信拉取当前及历史消息，请保持微信窗口可见…", "info");
        const res = await apiJson("/api/wechat/pull", { method: "POST", body: JSON.stringify({ chats, load_times, exact }) });
        showBanner("wechat-feedback", `拉取完成：扫描 ${res.total_seen} 条消息，新增入库 ${res.total_inserted} 条（${JSON.stringify(res.per_chat)}）`);
        await Promise.all([loadStatus(), loadDigests(), loadWechatMessages()]);
      } catch (err) {
        showBanner("wechat-feedback", err.message, "error");
      }
    })
  );

  bind("btn-digest-dry", "click", (ev) => runDigest(true, ev.currentTarget));
  bind("btn-digest-run", "click", (ev) => runDigest(false, ev.currentTarget));
  bind("btn-quick-digest", "click", (ev) => runDigest(false, ev.currentTarget));
  bind("btn-load-messages", "click", (ev) => withLoading(ev.currentTarget, loadWechatMessages));
  bind("msg-filter-chat", "change", loadWechatMessages);
  bind("msg-include-summarized", "change", loadWechatMessages);

  bind("platform-pills", "click", (ev) => {
    const chip = ev.target.closest(".platform-chip");
    if (!chip) return;
    document.querySelectorAll(".platform-chip").forEach((c) => c.classList.remove("active"));
    chip.classList.add("active");
    $("crawl-platform").value = chip.dataset.platform;
  });
  bind("crawl-login", "change", (ev) => {
    $("crawl-cookie-wrap").classList.toggle("open", ev.target.value === "cookie");
  });

  bind("crawl-form", "submit", async (ev) => {
    ev.preventDefault();
    const btn = ev.currentTarget.querySelector('[type="submit"]');
    await withLoading(btn, async () => {
      try {
        const payload = {
          platform: $("crawl-platform").value,
          crawler_type: $("crawl-type").value,
          target: $("crawl-target").value.trim(),
          login_type: $("crawl-login").value,
          cookies: $("crawl-cookies").value.trim(),
          max_notes: Number($("crawl-max-notes").value || 15),
        };
        const job = await apiJson("/api/crawl", { method: "POST", body: JSON.stringify(payload) });
        showBanner("creator-feedback", `已启动采集任务 #${job.job_id}！若桌面弹出扫码窗口，请扫码登录；可在“任务中心”查看实时日志。`);
        toast(`采集任务 #${job.job_id} 已启动`);
        state.watchedJobs[job.job_id] = {
          banner: "creator-feedback",
          label: "采集任务",
          lastText: "",
          onDone: async (done) => {
            const r = done.result || {};
            showBanner("creator-feedback", `采集完成并已同步入库（新增/更新作品 ${r.posts_synced ?? 0} 篇）。`);
            toast("采集任务完成");
            await Promise.allSettled([loadStatus(), loadCreators(), loadPostsAndProfiles()]);
          },
        };
        await loadRuntimeJobs();
      } catch (err) {
        showBanner("creator-feedback", err.message, "error");
      }
    });
  });

  bind("btn-batch-transcribe", "click", (ev) =>
    withLoading(ev.currentTarget, async () => {
      try {
        const job = await apiJson("/api/transcribe/batch", {
          method: "POST",
          body: JSON.stringify({ creator_id: state.selectedCreatorId, limit: 10 }),
        });
        showBanner("creator-feedback", `已启动批量视频转写任务 #${job.job_id}，可随时在任务中心终止。`, "info");
        state.watchedJobs[job.job_id] = {
          banner: "creator-feedback",
          label: "批量视频转写",
          lastText: "",
          onDone: async (done) => {
            showBanner("creator-feedback", `批量转写完成：${jobResultSummary(done)}`);
            toast("批量视频转写完成");
            await loadPostsAndProfiles();
          },
        };
        await loadRuntimeJobs();
      } catch (err) {
        showBanner("creator-feedback", err.message, "error");
      }
    })
  );

  bind("btn-sync-media", "click", (ev) =>
    withLoading(ev.currentTarget, async () => {
      try {
        const res = await apiJson("/api/media/sync", { method: "POST" });
        toast(`MediaCrawler 同步完成：博主 ${res.creators_synced}，作品 ${res.posts_synced}`);
        await refreshAll();
      } catch (err) {
        toast(err.message, "error", 6000);
      }
    })
  );

  bind("btn-sync-rss", "click", (ev) =>
    withLoading(ev.currentTarget, async () => {
      try {
        const res = await apiJson("/api/rss/sync", { method: "POST" });
        toast(`RSS 同步完成：检查 ${res.creators_checked} 个源，同步作品 ${res.posts_synced} 篇`);
        await refreshAll();
      } catch (err) {
        toast(err.message, "error", 6000);
      }
    })
  );

  bind("rss-form", "submit", async (ev) => {
    ev.preventDefault();
    const form = ev.currentTarget;
    const btn = form.querySelector('[type="submit"]');
    await withLoading(btn, async () => {
      try {
        const name = $("rss-name").value.trim();
        const feed_url = $("rss-url").value.trim();
        const fetch_mode = $("rss-mode").value;
        const res = await apiJson("/api/creators/rss", { method: "POST", body: JSON.stringify({ name, feed_url, fetch_mode }) });
        state.selectedCreatorId = res.creator_id;
        form.reset();
        showBanner("creator-feedback", `已添加订阅源：${name}（点击“快捷操作 → RSS”拉取文章）`);
        await refreshAll();
      } catch (err) {
        showBanner("creator-feedback", err.message, "error");
      }
    });
  });

  bind("creator-select", "change", async (ev) => {
    state.selectedCreatorId = ev.target.value ? Number(ev.target.value) : null;
    $("posts-list").innerHTML = `<div style="grid-column:1/-1">${skeletonList(2)}</div>`;
    $("posts-list")._wbHtml = null;
    await loadPostsAndProfiles().catch((err) => showBanner("creator-feedback", err.message, "error"));
  });

  bind("btn-build-profile", "click", (ev) => {
    if (!state.selectedCreatorId) {
      showBanner("creator-feedback", "请先选择一位要诊断的自媒体博主。", "error");
      return;
    }
    withLoading(ev.currentTarget, async () => {
      try {
        const window_size = Number($("profile-window-size").value || 30);
        await startBackgroundJob(`/api/creators/${state.selectedCreatorId}/profile`, { window_size, analyze_missing: true }, {
          banner: "creator-feedback",
          label: `最近 ${window_size} 篇作品的博主画像`,
          onDone: async (job) => {
            const res = job.result || {};
            showBanner("creator-feedback", `博主「${res.creator_name}」画像已生成并归档至 ${res.markdown_path}`);
            toast(`博主「${res.creator_name}」画像已生成`);
            await Promise.all([loadStatus(), loadPostsAndProfiles()]);
          },
        });
      } catch (err) {
        showBanner("creator-feedback", err.message, "error");
      }
    });
  });

  bind("search-input", "keydown", (ev) => {
    if (ev.key === "Enter") runSearch();
  });
  bind("btn-clear-search", "click", () => {
    $("search-input").value = "";
    setHtml("search-results-body", "");
    $("search-meta").textContent = "输入关键词后按 Enter（≥3 字走 trigram 索引）";
    $("btn-clear-search").classList.add("hidden");
    $("search-input").focus();
  });

  document.addEventListener("keydown", (ev) => {
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "k") {
      ev.preventDefault();
      openSearch();
    }
    if (ev.key === "Escape") {
      closeOverlay("search-overlay");
      closeOverlay("llm-modal");
      closeOverlay("md-modal");
    }
    // Alt+1..4 jumps between views
    if (ev.altKey && /^[1-4]$/.test(ev.key)) {
      ev.preventDefault();
      switchView(["overview", "wechat", "creators", "jobs"][Number(ev.key) - 1]);
    }
  });

  // Keep things fresh while the tab is visible (cheap endpoint).
  setInterval(() => {
    if (document.visibilityState === "visible") loadStatus().catch(() => {});
  }, 30000);
}

/* ----------------------------------------------------------------- boot */
function renderSkeletons() {
  renderKpiSkeleton();
  for (const id of ["alerts-list", "digests-list", "overview-alerts", "overview-jobs", "jobs-list", "rss-creators-list"]) {
    $(id).innerHTML = skeletonList(id.startsWith("overview") ? 2 : 3);
    $(id)._wbHtml = null;
  }
  setHtml("overview-digest", skeletonList(2));
  setHtml("pending-list", skeletonList(4));
  setHtml("posts-list", `<div style="grid-column:1/-1">${skeletonList(2)}</div>`);
  setHtml("profile-view", `<div class="profile"><div class="skeleton" style="height:200px;border-radius:50%;width:200px;margin:auto"></div><div>${skeletonList(2)}</div></div>`);
}

function boot() {
  renderSkeletons();
  initMotion();
  initTheme();
  initTabs();
  initNav();
  initBindings();
  tickClock();
  setInterval(tickClock, 1000);
  refreshIcons();
  refreshAll()
    .catch((err) => toast(`加载失败：${err.message}`, "error", 8000))
    .finally(() => document.body.classList.remove("is-booting"));
}

if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
else boot();
