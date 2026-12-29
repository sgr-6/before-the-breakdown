/* Fore-Sense dashboard: plain JS, no external libraries (works offline). */
"use strict";

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const pct = (x, d = 0) => (x == null ? "–" : (100 * x).toFixed(d) + "%");
const money = (x) => {
  if (x == null) return "–";
  const sign = x < 0 ? "-" : "";
  const a = Math.abs(x);
  if (a >= 1e7) return `${sign}₹${(a / 1e7).toFixed(2).replace(/\.?0+$/, "")} Cr`;
  if (a >= 1e5) return `${sign}₹${(a / 1e5).toFixed(2).replace(/\.?0+$/, "")} L`;
  return `${sign}₹${Math.round(a).toLocaleString("en-IN")}`;
};
const clock = (h) => `Day ${Math.floor(h / 24) + 1} · ${String(h % 24).padStart(2, "0")}:00`;
const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
const COLORS = { low: "--low", medium: "--medium", high: "--high", safe_idle: "--safe", down: "--down" };
let SENSOR_NAME = {}; // filled from the server (15 sensors)
const GROUP_NAME = { chamber: "Chamber", pump: "Vacuum pump", rf: "RF / plasma", chiller: "Chiller & cooling", electrical: "Electrical" };
const TITLES = { overview: "Overview", machine: "Machine detail", anomalies: "Anomalies", alerts: "Alerts", maintenance: "Work orders & crew", protection: "Auto-Protection", assistant: "AI Assistant", planner: "Planner & costs", models: "Models & data", audit: "Audit log" };

const S = { me: null, status: null, view: "overview", machine: null, hours: 96, lastToast: 0, alertsAll: false, woAll: false, chat: [], online: true, techs: [] };

async function api(path, opts = {}) {
  const r = await fetch(path, { credentials: "same-origin", headers: { "Content-Type": "application/json" }, ...opts, body: opts.body ? JSON.stringify(opts.body) : undefined });
  if (!r.ok) {
    let msg = r.statusText;
    try { const j = await r.json(); msg = typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail); } catch (_) { /* not json */ }
    throw new Error(msg);
  }
  return r.headers.get("content-type")?.includes("json") ? r.json() : r.text();
}
const post = (p, body) => api(p, { method: "POST", body: body || {} });

function toast(title, text, severity = "info", ms = 6000) {
  const el = document.createElement("div");
  el.className = `toast ${severity}`;
  el.innerHTML = `<b>${esc(title)}</b><p>${esc(text)}</p>`;
  $("#toasts").prepend(el);
  setTimeout(() => el.remove(), ms);
  while ($("#toasts").children.length > 4) $("#toasts").lastChild.remove();
}

/* Alert sounds, matched to severity (Web Audio, no files needed). Every notification gets its own
   sound; they play one after another, never on top of each other.
   critical: deep air-raid / evacuation siren, ~6 s, repeats every 15 s until an alert is acknowledged
   warning : industrial whoop alarm   ·   info / dispatch: two short beeps   ·   repaired: two steady tones */
let audioCtx, master;
const SOUND = { on: localStorage.getItem("fs_sound") !== "off", queue: [], busyUntil: 0 };
function audio() {
  if (!audioCtx) {
    audioCtx = new AudioContext();
    const comp = audioCtx.createDynamicsCompressor(); // limiter: loud but no crackle
    comp.threshold.value = -6; comp.ratio.value = 12;
    master = audioCtx.createGain(); master.gain.value = 1.6;
    master.connect(comp); comp.connect(audioCtx.destination);
  }
  if (audioCtx.state === "suspended") audioCtx.resume();
  return audioCtx;
}
function tone(freq, start, dur, vol, type = "sine", freqEnd = null) {
  const t0 = audioCtx.currentTime + start, o = audioCtx.createOscillator(), g = audioCtx.createGain();
  o.type = type; o.frequency.setValueAtTime(freq, t0);
  if (freqEnd) o.frequency.linearRampToValueAtTime(freqEnd, t0 + dur); // siren sweep
  o.connect(g); g.connect(master);
  g.gain.setValueAtTime(0.0001, t0); g.gain.exponentialRampToValueAtTime(vol, t0 + 0.02);
  g.gain.setValueAtTime(vol, t0 + Math.max(0.03, dur - 0.05)); g.gain.exponentialRampToValueAtTime(0.0001, t0 + dur);
  o.start(t0); o.stop(t0 + dur + 0.05);
}
/* One continuous siren voice: frequency swept lo -> hi -> lo every `period` seconds, through a
   distortion stage so it sounds harsh like a real alarm horn. */
let drive;
function siren(start, dur, lo, hi, period, vol, shape = "wail") {
  if (!drive) {
    drive = audioCtx.createWaveShaper();
    const c = new Float32Array(1024);
    for (let k = 0; k < 1024; k++) { const x = k / 511.5 - 1; c[k] = Math.tanh(3.5 * x); }
    drive.curve = c; drive.connect(master);
  }
  const t0 = audioCtx.currentTime + start, g = audioCtx.createGain();
  g.connect(drive);
  g.gain.setValueAtTime(0.0001, t0); g.gain.exponentialRampToValueAtTime(vol, t0 + 0.05);
  g.gain.setValueAtTime(vol, t0 + dur - 0.12); g.gain.exponentialRampToValueAtTime(0.0001, t0 + dur);
  for (const [type, detune, v] of [["sawtooth", 0, 1], ["square", 7, 0.6]]) {
    const o = audioCtx.createOscillator(), og = audioCtx.createGain();
    o.type = type; o.detune.value = detune; og.gain.value = v; o.connect(og); og.connect(g);
    o.frequency.setValueAtTime(lo, t0);
    for (let p = t0; p < t0 + dur; p += period) {
      if (shape === "whoop") { // industrial evacuation alarm: rise, then snap back down
        o.frequency.linearRampToValueAtTime(hi, p + period * 0.85); o.frequency.setValueAtTime(lo, p + period);
      } else { // wail / yelp: smooth sweep up and down
        o.frequency.linearRampToValueAtTime(hi, p + period / 2); o.frequency.linearRampToValueAtTime(lo, p + period);
      }
    }
    o.start(t0); o.stop(t0 + dur + 0.05);
  }
}
const SOUNDS = { // kind -> [play(at), length in seconds]
  // critical: deep air-raid / plant-evacuation siren, slow wail up and down, ~6 s, loud and harsh
  critical: [(t) => siren(t, 6.0, 300, 1050, 3.0, 0.95), 6.0],
  // warning: industrial "whoop" alarm, 3 rising sweeps, ~2.4 s
  warning: [(t) => siren(t, 2.4, 380, 900, 0.8, 0.8, "whoop"), 2.4],
  // info: short alert beep pair
  info: [(t) => { tone(880, t, 0.15, 0.5, "square"); tone(880, t + 0.22, 0.15, 0.5, "square"); }, 0.45],
  // all clear: two steady tones
  ok: [(t) => { tone(587, t, 0.22, 0.35, "triangle"); tone(784, t + 0.25, 0.35, 0.35, "triangle"); }, 0.65],
};
function playSound(kind) {
  if (!SOUND.on) return;
  try {
    audio();
    const [play, len] = SOUNDS[kind] || SOUNDS.info;
    const now = audioCtx.currentTime, start = Math.max(0, SOUND.busyUntil - now);
    if (start > 12) return; // don't build up a long backlog
    play(start);
    SOUND.busyUntil = now + start + len + 0.25;
  } catch (_) { /* audio blocked until the user interacts with the page */ }
}
const beep = () => playSound("critical");
setInterval(() => { if (S.status?.alerts?.critical && S.status.alerts.unacknowledged) playSound("critical"); }, 15000);
document.addEventListener("pointerdown", () => { try { audio(); } catch (_) { /* ignore */ } }, { once: true });

/* ------------------------------------------------------------------ canvas charts */
function setupCanvas(cv) {
  const dpr = window.devicePixelRatio || 1, w = cv.clientWidth, h = cv.clientHeight;
  if (cv.width !== w * dpr || cv.height !== h * dpr) { cv.width = w * dpr; cv.height = h * dpr; }
  const ctx = cv.getContext("2d"); ctx.setTransform(dpr, 0, 0, dpr, 0, 0); ctx.clearRect(0, 0, w, h);
  return { ctx, w, h };
}

function sparkline(cv, vals, color, max) {
  const { ctx, w, h } = setupCanvas(cv);
  const v = vals.filter((x) => x != null);
  if (v.length < 2) return;
  const hi = max ?? Math.max(...v), lo = max != null ? 0 : Math.min(...v), span = hi - lo || 1;
  ctx.beginPath();
  vals.forEach((x, i) => { const X = (i / (vals.length - 1)) * w, Y = h - 2 - ((x ?? lo) - lo) / span * (h - 4); i ? ctx.lineTo(X, Y) : ctx.moveTo(X, Y); });
  ctx.strokeStyle = color; ctx.lineWidth = 1.5; ctx.stroke();
  ctx.lineTo(w, h); ctx.lineTo(0, h); ctx.closePath(); ctx.fillStyle = color + "22"; ctx.fill();
}

function gauge(cv, value, label, color) {
  const { ctx, w, h } = setupCanvas(cv);
  const cx = w / 2, cy = h - 12, r = Math.min(w / 2 - 8, h - 20);
  ctx.lineWidth = 10; ctx.lineCap = "round";
  ctx.beginPath(); ctx.arc(cx, cy, r, Math.PI, 2 * Math.PI); ctx.strokeStyle = css("--line"); ctx.stroke();
  ctx.beginPath(); ctx.arc(cx, cy, r, Math.PI, Math.PI + Math.PI * Math.max(0.001, Math.min(1, value))); ctx.strokeStyle = color; ctx.stroke();
  ctx.fillStyle = css("--text"); ctx.font = "600 18px Inter, system-ui"; ctx.textAlign = "center"; ctx.fillText(label, cx, cy - 6);
}

/* line chart with optional learned-normal band and anomaly ribbon */
function lineChart(cv, xs, series, opt = {}) {
  const { ctx, w, h } = setupCanvas(cv);
  const padL = 40, padR = 8, padT = 8, padB = opt.ribbon ? 26 : 18;
  const W = w - padL - padR, H = h - padT - padB;
  let all = [];
  series.forEach((s) => all.push(...s.data.filter((v) => v != null)));
  if (opt.band) all.push(...opt.band.lo, ...opt.band.hi);
  if (!all.length || xs.length < 2) return;
  let lo = opt.min ?? Math.min(...all), hi = opt.max ?? Math.max(...all);
  if (hi - lo < 1e-9) { hi += 1; lo -= 1; }
  const pad = (hi - lo) * 0.08; if (opt.min == null) lo -= pad; if (opt.max == null) hi += pad;
  const X = (i) => padL + (i / (xs.length - 1)) * W, Y = (v) => padT + (1 - (v - lo) / (hi - lo)) * H;
  ctx.font = "10px Inter, system-ui"; ctx.fillStyle = css("--dim"); ctx.strokeStyle = css("--line"); ctx.lineWidth = 1;
  for (let k = 0; k <= 3; k++) {
    const v = lo + ((hi - lo) * k) / 3, y = Y(v);
    ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(w - padR, y); ctx.stroke();
    ctx.textAlign = "right"; ctx.fillText(opt.fmt ? opt.fmt(v) : v.toFixed(Math.abs(hi - lo) < 5 ? 2 : 0), padL - 4, y + 3);
  }
  ctx.textAlign = "center";
  const step = Math.max(1, Math.round(xs.length / 6));
  for (let i = 0; i < xs.length; i += step) ctx.fillText(`h${xs[i]}`, X(i), h - (opt.ribbon ? 14 : 4));
  if (opt.shade) opt.shade.forEach((on, i) => { if (on) { ctx.fillStyle = on === "down" ? "rgba(82,97,91,.35)" : "rgba(60,160,255,.10)"; ctx.fillRect(X(Math.max(0, i - 0.5)), padT, W / (xs.length - 1), H); } });
  if (opt.band) {
    ctx.beginPath();
    opt.band.hi.forEach((v, i) => (i ? ctx.lineTo(X(i), Y(v)) : ctx.moveTo(X(i), Y(v))));
    for (let i = opt.band.lo.length - 1; i >= 0; i--) ctx.lineTo(X(i), Y(opt.band.lo[i]));
    ctx.closePath(); ctx.fillStyle = "rgba(0,171,68,.13)"; ctx.fill();
  }
  series.forEach((s) => {
    ctx.beginPath(); let pen = false;
    s.data.forEach((v, i) => { if (v == null) { pen = false; return; } pen ? ctx.lineTo(X(i), Y(v)) : ctx.moveTo(X(i), Y(v)); pen = true; });
    ctx.strokeStyle = s.color; ctx.lineWidth = s.width || 1.6; ctx.setLineDash(s.dash || []); ctx.stroke(); ctx.setLineDash([]);
  });
  if (opt.ribbon) opt.ribbon.forEach((b, i) => { ctx.fillStyle = b ? css("--red") : css("--line"); ctx.fillRect(X(i) - W / xs.length / 2, h - 8, Math.max(1, W / xs.length - 0.5), 6); });
  if (opt.hline != null) { ctx.strokeStyle = css("--amber"); ctx.setLineDash([4, 4]); ctx.beginPath(); ctx.moveTo(padL, Y(opt.hline)); ctx.lineTo(w - padR, Y(opt.hline)); ctx.stroke(); ctx.setLineDash([]); }
  cv._hover = { X, xs, series, padL, W, unit: opt.unit || "" };
}

function attachHover(cv) {
  if (cv._hooked) return; cv._hooked = true;
  const tip = document.createElement("div");
  tip.style.cssText = "position:fixed;pointer-events:none;background:#0d1512ee;border:1px solid #2f463e;border-radius:6px;padding:6px 8px;font-size:12px;z-index:60;display:none";
  document.body.appendChild(tip);
  cv.addEventListener("mousemove", (e) => {
    const hv = cv._hover; if (!hv) return;
    const r = cv.getBoundingClientRect(), x = e.clientX - r.left;
    const i = Math.round(((x - hv.padL) / hv.W) * (hv.xs.length - 1));
    if (i < 0 || i >= hv.xs.length) { tip.style.display = "none"; return; }
    tip.innerHTML = `<b>h${hv.xs[i]}</b> · ${clock(hv.xs[i])}<br>` + hv.series.map((s) => `<span style="color:${s.color}">●</span> ${esc(s.name)}: ${s.data[i] == null ? "–" : (s.fmt ? s.fmt(s.data[i]) : s.data[i].toFixed(2) + " " + hv.unit)}`).join("<br>");
    tip.style.display = "block"; tip.style.left = e.clientX + 14 + "px"; tip.style.top = e.clientY + 10 + "px";
  });
  cv.addEventListener("mouseleave", () => (tip.style.display = "none"));
}

/* ------------------------------------------------------------------ auth / user */
async function loadMe() {
  S.me = await api("/api/me");
  document.body.classList.toggle("admin", S.me.role === "admin");
  document.body.classList.toggle("no-demo", !S.me.demo_controls);
  renderWho();
}

function renderWho() {
  const m = S.me, w = $("#who");
  if (m.role === "admin") {
    w.innerHTML = `<span class="role admin">PLANT MANAGER</span><div><b>${esc(m.name)}</b></div><div class="muted">${esc(m.email || "")}</div><button class="ghost small" id="logout" style="margin-top:8px">Sign out</button>
      <a href="/" class="muted hint" style="display:block;margin-top:8px">⇄ Switch role</a>`;
    $("#logout").onclick = async () => { await post("/api/auth/logout"); location.href = "/"; };
  } else {
    const opts = S.techs.map((t) => `<option value="${esc(t.id)}" ${m.technician_id === t.id ? "selected" : ""}>${esc(t.name)}</option>`).join("");
    w.innerHTML = `<span class="role">TECHNICIAN</span><div class="muted">Repair &amp; maintenance view</div>
      <select id="iam"><option value="">I am… (optional)</option>${opts}</select>
      <button class="primary small" id="adminIn" style="width:100%">Plant Manager sign-in</button>
      <a href="/" class="muted hint" style="display:block;margin-top:8px">⇄ Switch role</a>`;
    $("#iam").onchange = async (e) => { await post("/api/auth/technician", { technician_id: e.target.value || null }); await loadMe(); };
    $("#adminIn").onclick = openLogin;
  }
}

async function openLogin() {
  const pos = await api("/api/auth/positions");
  $("#pos").innerHTML = pos.map((p) => `<option value="${esc(p.id)}" ${p.active ? "" : "disabled"}>${esc(p.title)}${p.active ? "" : " (not set up)"}</option>`).join("");
  $("#otpBox").hidden = true; $("#loginMsg").textContent = ""; $("#otp").value = "";
  S.adminOtp = pos.length ? pos[0].otp : true;
  $("#sendOtp").textContent = S.adminOtp ? "Send code" : "Sign in";
  $("#loginIntro").textContent = S.adminOtp ? "A one-time code is emailed to the Plant Manager's registered address."
    : "Sign in to the Plant Manager dashboard.";
  $("#login").showModal();
}
$("#sendOtp").onclick = async () => {
  if (!S.adminOtp) {
    try {
      await post("/api/auth/direct", { position_id: $("#pos").value });
      $("#login").close(); await loadMe(); toast("Signed in", `Welcome, ${S.me.name}.`, "info"); render();
    } catch (e) { $("#loginMsg").textContent = e.message; }
    return;
  }
  $("#sendOtp").disabled = true; $("#loginMsg").textContent = "Sending…";
  try {
    const r = await post("/api/auth/request-otp", { position_id: $("#pos").value });
    $("#loginMsg").textContent = r.channel === "email" ? `Code sent to ${r.sent_to}. Check inbox and spam.`
      : r.email_error ? `Email could not be sent: ${r.email_error} Demo mode: the code is in the server terminal/log.`
      : "Demo mode: email is not set up, so the code is in the server terminal/log."; $("#otpBox").hidden = false; $("#otp").focus();
  } catch (e) { $("#loginMsg").textContent = e.message; }
  setTimeout(() => ($("#sendOtp").disabled = false), 30000);
};
$("#verifyOtp").onclick = async () => {
  try {
    await post("/api/auth/verify", { position_id: $("#pos").value, code: $("#otp").value.trim() });
    $("#login").close(); await loadMe(); toast("Signed in", `Welcome, ${S.me.name}.`, "info"); render();
  } catch (e) { $("#loginMsg").textContent = e.message; }
};
$("#otp").addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); $("#verifyOtp").click(); } });

/* ------------------------------------------------------------------ navigation */
function go(view) {
  if (["planner", "models", "audit"].includes(view) && S.me?.role !== "admin") view = "overview";
  S.view = view;
  $$("#nav a").forEach((a) => a.classList.toggle("active", a.dataset.view === view));
  $$(".view").forEach((v) => (v.hidden = v.id !== `v-${view}`));
  $("#viewTitle").textContent = TITLES[view];
  location.hash = view === "machine" && S.machine ? `machine/${S.machine}` : view;
  render(true);
}
$$("#nav a").forEach((a) => (a.onclick = () => go(a.dataset.view)));
$("#bell").onclick = () => go("alerts");
function muteLabel() { $("#mute").textContent = SOUND.on ? "🔊" : "🔇"; }
$("#mute").onclick = () => { SOUND.on = !SOUND.on; localStorage.setItem("fs_sound", SOUND.on ? "on" : "off"); muteLabel(); if (SOUND.on) playSound("info"); };
muteLabel();
function openMachine(mid) { S.machine = mid; go("machine"); }

/* ------------------------------------------------------------------ polling */
async function poll() {
  try {
    const st = await api("/api/status");
    S.status = st; S.online = true;
    if (!S.machine) S.machine = st.machines[0]?.machine_id;
    header(st); handleToasts(st.toasts);
  } catch (_) { S.online = false; $("#liveDot").className = "dot off"; $("#liveTxt").textContent = "Disconnected"; }
}

function header(st) {
  $("#clock").textContent = `${clock(st.hour)} (h${st.hour})`;
  $("#liveDot").className = "dot" + (st.paused ? " paused" : "");
  $("#liveTxt").textContent = st.paused ? "Paused" : "Live";
  const src = $("#srcBadge");
  if (src) {
    const liveFeed = st.data_source === "live";
    src.textContent = liveFeed ? "LIVE FEED" : "SIMULATOR";
    src.className = "pill " + (liveFeed ? "medium" : "muted");
    src.title = liveFeed ? "External readings via POST /api/ingest or watched files" : "Built-in fab simulator";
  }
  $("#pause").textContent = st.paused ? "▶" : "❚❚";
  $$("#speed button").forEach((b) => b.classList.toggle("on", +b.dataset.t === st.tick_seconds));
  const a = st.alerts;
  $("#navAlerts").textContent = a.critical + a.warning || "";
  $("#bellN").textContent = a.unacknowledged || "";
  $("#navWo").textContent = st.work_orders_active || "";
  const crit = st.machines.filter((m) => m.risk_level === "high" && m.status !== "down");
  const prot = st.machines.filter((m) => m.protection.engaged);
  const b = $("#banner");
  if (crit.length || a.critical) {
    b.hidden = false;
    b.innerHTML = `<span>⚠</span><span><b>${a.critical} critical alert(s).</b> ${crit.map((m) => `${esc(m.machine_id)} ${pct(m.risk)} (${esc(m.component.label)})`).join(", ") || ""}${prot.length ? ` · Auto-Protection active on ${prot.map((m) => esc(m.machine_id)).join(", ")}` : ""}</span><button class="small ghost" style="margin-left:auto">View alerts</button>`;
    $("button", b).onclick = () => go("alerts");
  } else b.hidden = true;
}

function handleToasts(list) {
  const fresh = list.filter((t) => t.seq > S.lastToast).reverse();
  if (S.lastToast === 0) { S.lastToast = Math.max(0, ...list.map((t) => t.seq)); return; }
  const worst = fresh.length ? "any" : null;
  const order = { critical: 0, warning: 1, info: 2 };
  [...fresh].sort((a, b) => (order[a.severity] ?? 3) - (order[b.severity] ?? 3)).forEach((t) => playSound(t.severity)); // every alert sounds, worst first
  fresh.forEach((t) => {
    toast(t.title, t.text, t.severity);
    if (t.severity === "critical") {
      if (window.Notification && Notification.permission === "granted") new Notification(t.title, { body: t.text, tag: String(t.seq) });
    }
  });
  if (!worst && S.status?.events?.[0]?.hour === S.status.hour && ["repaired"].includes(S.status.events[0].type) && S._okHour !== S.status.hour) { S._okHour = S.status.hour; playSound("ok"); }
  if (fresh.length) S.lastToast = fresh[fresh.length - 1].seq;
}

/* ------------------------------------------------------------------ views */
let rendering = false;
let renderAgain = null; // a render requested while one was running (e.g. user switched screen)
async function render(force) {
  if (!S.status) return;
  if (rendering) { renderAgain = renderAgain || !!force; return; }
  rendering = true;
  const view = S.view;
  try {
    const fn = { overview: vOverview, machine: vMachine, anomalies: vAnomalies, alerts: vAlerts, maintenance: vMaint, protection: vProt, assistant: vAssistant, planner: vPlanner, models: vModels, audit: vAudit }[view];
    await fn(force);
  } catch (e) { console.error(e); } finally {
    rendering = false;
    if (renderAgain !== null || S.view !== view) { const f = renderAgain || S.view !== view; renderAgain = null; render(f); }
  }
}

const riskHist = {}; // machine -> recent risks for sparklines
function trackRisk(st) {
  st.machines.forEach((m) => { const a = (riskHist[m.machine_id] = riskHist[m.machine_id] || []); if (!a.length || a[a.length - 1].h !== st.hour) a.push({ h: st.hour, r: m.risk }); if (a.length > 60) a.shift(); });
}
const kpiHist = { avail: [], alerts: [], risk: [] };

async function vOverview() {
  const st = S.status;
  const k = await api("/api/kpis");
  const ms = st.machines, up = ms.filter((m) => m.status !== "down");
  const meanRisk = up.reduce((a, m) => a + m.risk, 0) / Math.max(1, up.length);
  const health = 1 - meanRisk;
  if (!kpiHist.last || kpiHist.last !== st.hour) {
    kpiHist.avail.push(k.availability); kpiHist.alerts.push(st.alerts.critical + st.alerts.warning); kpiHist.risk.push(meanRisk);
    Object.values(kpiHist).forEach((a) => Array.isArray(a) && a.length > 60 && a.shift()); kpiHist.last = st.hour;
  }
  const tiles = [
    ["Fleet availability", pct(k.availability, 1), `${k.downtime_hours.unplanned} h unplanned · ${k.downtime_hours.planned} h planned down`, k.availability > 0.95 ? "ok" : "warn", kpiHist.avail, css("--green2")],
    ["Tools at risk", `${st.summary.high} high · ${st.summary.medium} med`, `${st.summary.safe_idle} in safe idle · ${st.summary.down} down`, st.summary.high ? "crit" : st.summary.medium ? "warn" : "ok", kpiHist.risk, css("--amber")],
    ["Active alerts", st.alerts.critical + st.alerts.warning, `${st.alerts.critical} critical · ${st.alerts.unacknowledged} unacknowledged`, st.alerts.critical ? "crit" : st.alerts.warning ? "warn" : "ok", kpiHist.alerts, css("--red")],
    ["Failures prevented", k.failures_prevented, `${k.unplanned_failures} unplanned failure(s)`, "ok"],
    ["Open work orders", st.work_orders_active, `${k.work_orders_completed} completed`, ""],
    ["Auto-Protection", st.protection.global_enabled ? "ON" : "OFF", `${k.auto_protection_engagements} engagement(s)`, st.protection.global_enabled ? "ok" : "warn"],
  ];
  if (S.me.role === "admin") tiles.push(["Cost avoided", money(k.cost_avoided), `failures cost ${money(k.cost_of_failures)}`, "ok"]);
  $("#tiles").innerHTML = tiles.map((t, i) => `<div class="tile ${t[3]}"><div class="lbl">${t[0]}</div><div class="val">${esc(t[1])}</div><div class="sub">${esc(t[2])}</div>${t[4] ? `<canvas id="sp${i}"></canvas>` : ""}</div>`).join("");
  tiles.forEach((t, i) => t[4] && sparkline($(`#sp${i}`), t[4], t[5]));

  $("#hexes").innerHTML = ms.map((m) => {
    const cls = m.status === "down" ? "down" : m.status === "safe_idle" ? "safe_idle" : m.risk_level;
    return `<div class="hex ${cls} ${m.protection.engaged ? "prot" : ""}" data-m="${m.machine_id}" title="${esc(m.machine_id)}: ${pct(m.risk)} risk, ${esc(m.component.label)}">
      <b>${m.machine_id.replace("ETCH-", "E")}</b><span>${m.status === "down" ? "DOWN" : pct(m.risk)}</span><small>${m.status === "down" ? m.down_hours_left + " h" : esc(m.component.label.split(" ").pop())}</small></div>`;
  }).join("");
  $$("#hexes .hex").forEach((h) => (h.onpointerdown = () => openMachine(h.dataset.m)));

  const meanAnom = up.reduce((a, m) => a + m.mspc, 0) / Math.max(1, up.length);
  $("#gauges").innerHTML = `<div class="gauge"><canvas id="g1"></canvas><div class="lbl">Fleet health</div></div><div class="gauge"><canvas id="g2"></canvas><div class="lbl">Availability</div></div><div class="gauge"><canvas id="g3"></canvas><div class="lbl">Anomaly level</div></div>`;
  gauge($("#g1"), health, pct(health), health > 0.8 ? css("--green") : health > 0.6 ? css("--amber") : css("--red"));
  gauge($("#g2"), k.availability, pct(k.availability), css("--blue"));
  gauge($("#g3"), meanAnom, pct(meanAnom), meanAnom > 0.9 ? css("--red") : css("--violet"));

  const al = await api("/api/alerts?include_resolved=true");
  const cnt = {};
  al.alerts.forEach((a) => a.machine_id && (cnt[a.machine_id] = (cnt[a.machine_id] || 0) + 1));
  const top = Object.entries(cnt).sort((a, b) => b[1] - a[1]).slice(0, 5), mx = Math.max(1, ...top.map((t) => t[1]));
  $("#mostAlerts").innerHTML = top.length ? top.map(([m, n]) => `<div class="b"><span>${m}</span><div><i style="width:${(100 * n) / mx}%"></i></div><span>${n}</span></div>`).join("") : `<p class="muted">No alerts yet.</p>`;

  trackRisk(st);
  $("#nodeTable").innerHTML = `<tr><th>Tool</th><th>Status</th><th>Risk 24 h</th><th>Trend</th><th>Likely part</th><th>Remaining life</th><th>Process</th><th>Alerts</th><th>Work order</th></tr>` +
    ms.map((m) => {
      const n = al.alerts.filter((a) => a.machine_id === m.machine_id && a.status !== "resolved").length;
      return `<tr class="click" data-m="${m.machine_id}"><td><b>${m.machine_id}</b></td>
      <td><span class="badge ${m.status}">${m.status.replace("_", " ")}</span>${m.protection.engaged ? ' <span class="badge info">⛨ protected</span>' : ""}</td>
      <td><span class="riskbar"><i style="width:${100 * m.risk}%;background:${css(COLORS[m.risk_level])}"></i></span>${pct(m.risk)} <span class="badge ${m.risk_level}">${m.risk_level}</span></td>
      <td><canvas data-spark="${m.machine_id}"></canvas></td>
      <td>${esc(m.component.label)} <span class="muted">${pct(m.component.prob)}</span></td>
      <td>${Math.round(m.rul_effective)} h <span class="muted">(${Math.round(m.rul.lo)}–${Math.round(m.rul.hi)})</span></td>
      <td class="muted">${esc(m.process.lot_status)} · ${m.process.wafers_processed} wafers</td>
      <td>${n ? `<span class="badge warning">${n}</span>` : ""}${m.data_quality.length ? ' <span class="badge" title="sensor issue">sensor</span>' : ""}</td>
      <td>${m.work_orders.map(esc).join(", ")}</td></tr>`;
    }).join("");
  $$("#nodeTable tr.click").forEach((r) => (r.onpointerdown = () => openMachine(r.dataset.m)));
  $$("#nodeTable canvas").forEach((c) => sparkline(c, (riskHist[c.dataset.spark] || []).map((x) => x.r), css("--amber"), 1));

  $("#events").innerHTML = st.events.slice(0, 40).map((e) => `<li class="${e.type}"><span class="h">h${e.hour}</span><span>${esc(e.text)}</span></li>`).join("") || `<li class="muted">Waiting for events…</li>`;
}

async function vMachine() {
  const st = S.status, mid = S.machine, m = st.machines.find((x) => x.machine_id === mid);
  if (!m) return;
  $("#mtabs").innerHTML = st.machines.map((x) => `<button class="${x.machine_id === mid ? "on" : ""}" data-m="${x.machine_id}"><span class="d" style="background:${css(COLORS[x.status === "running" ? x.risk_level : x.status])}"></span>${x.machine_id}</button>`).join("");
  $$("#mtabs button").forEach((b) => (b.onclick = () => openMachine(b.dataset.m)));
  const [hist, prev] = await Promise.all([api(`/api/history/${mid}?hours=${S.hours}`), api(`/api/preventive/${mid}`)]);
  const r = m.rul, cap = r.cap, p = m.process, prot = m.protection;
  const comps = Object.entries(m.component.all).sort((a, b) => b[1] - a[1]);
  $("#mHead").innerHTML = `
    <div class="card"><div class="card-h"><h3>${mid}</h3><span class="badge ${m.status}">${m.status.replace("_", " ")}</span>${prot.engaged ? '<span class="badge info">⛨ Auto-Protection engaged</span>' : ""}</div>
      <div class="big" style="color:${css(COLORS[m.risk_level])}">${pct(m.risk)}</div><div class="muted">chance of failure within 24 h · <span class="badge ${m.risk_level}">${m.risk_level}</span> · anomaly ${pct(m.mspc)}</div>
      <h4>Why</h4>${m.reasons.length ? `<ul class="reasons">${m.reasons.map((x) => `<li>${esc(x.text)}</li>`).join("")}</ul>` : '<p class="muted">No strong warning signs.</p>'}
      ${m.data_quality.length ? `<h4>Sensor health</h4><ul class="reasons">${m.data_quality.map((d) => `<li style="color:var(--amber)">${esc(d.text)}</li>`).join("")}</ul>` : ""}
    </div>
    <div class="card"><div class="card-h"><h3>Remaining useful life</h3></div>
      <div class="big">${Math.round(m.rul_effective)} h</div><div class="muted">80 % range ${Math.round(r.lo)}–${Math.round(r.hi)} h${p.mode === "safe_idle" ? ` · extended by safe idle (was ${Math.round(r.median)} h)` : ""}</div>
      <div class="rulbar"><div class="rng" style="left:${(100 * r.lo) / cap}%;width:${(100 * (r.hi - r.lo)) / cap}%"></div><div class="med" style="left:${Math.min(99, (100 * r.median) / cap)}%"></div></div>
      <div class="muted hint">0 h ──────── ${cap} h (model horizon)</div>
      <h4>Likely failing part</h4>${comps.map(([c, v]) => `<div class="comp"><span>${esc({ pump: "Vacuum pump", rf_generator: "RF generator", chiller: "Chiller" }[c])}</span><div><i style="width:${100 * v}%"></i></div><span>${pct(v)}</span></div>`).join("")}
    </div>
    <div class="card"><div class="card-h"><h3>Process state</h3></div>
      <div class="kv"><span>Lot</span><span>${esc(p.lot_id)} · <b>${esc(p.lot_status)}</b></span><span>Wafers processed</span><span>${p.wafers_processed}</span>
      <span>Motor / pump RPM</span><span>${p.rpm_pct} %</span><span>Heater + RF power</span><span>${p.heater_pct} %</span><span>Chiller flow</span><span>${p.chiller_pct} %</span><span>Gas valves</span><span>${esc(p.gas_valve)}</span>
      <span>Last reading</span><span>h${m.last_reading_hour}</span><span>Work orders</span><span>${m.work_orders.map(esc).join(", ") || "none"}</span></div>
      <div class="row"><button class="danger" id="repairNow">Repair now (P1)</button><a class="ghost" href="/api/export/${mid}.csv" download><button class="ghost">Export CSV</button></a>
      ${S.me.role === "admin" && prot.engaged ? '<button class="ghost" id="relProt">Release protection</button>' : ""}</div>
    </div>`;
  $("#repairNow").onclick = async () => { try { const w = await post("/api/repair", { machine_id: mid }); toast(`${w.id} created`, `${w.title} · ${w.technician_name || "queued"}`, "info"); } catch (e) { toast("Failed", e.message, "warning"); } };
  if ($("#relProt")) $("#relProt").onclick = async () => { await post("/api/mitigation/release", { machine_id: mid }); toast("Released", `${mid} back to production`, "info"); };

  $("#prevStage").innerHTML = `<span class="stage ${prev.stage}">${prev.stage}</span>${prev.act_within_hours != null ? ` · act within ~${Math.round(prev.act_within_hours)} h` : ""}`;
  $("#prevent").innerHTML = `<p>${esc(prev.summary)}</p>
    ${prev.hints.length ? `<h4>What the signals point to</h4><ul class="plain">${prev.hints.map((h) => `<li>${esc(h)}</li>`).join("")}</ul>` : ""}
    <div class="actions">${prev.actions.map((a) => `<div class="act"><div class="t"><b>${esc(a.title)}</b><span><span class="stage ${a.stage}">${a.stage}</span> <button class="small primary" data-act="${a.id}">Schedule</button></span></div>
      <p>${esc(a.detail)}</p><p>${a.duration_h} h${a.stops_tool ? " · tool stops" : " · tool keeps running"}${a.cost != null ? " · " + money(a.cost) : ""}</p></div>`).join("") || '<p class="muted">Nothing needed now. Keep normal monitoring.</p>'}</div>
    <details><summary class="muted">Root causes, safety &amp; parts</summary><h4>Common root causes</h4><ul class="plain">${prev.root_causes.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>
      <h4>Safety</h4><ul class="plain">${prev.safety.map((x) => `<li>${esc(x)}</li>`).join("")}</ul><h4>Parts</h4><ul class="plain">${prev.parts.map((x) => `<li>${esc(x)}</li>`).join("")}</ul></details>`;
  $$("#prevent [data-act]").forEach((b) => (b.onclick = async () => {
    try { const w = await post("/api/workorders", { machine_id: mid, action_id: b.dataset.act, kind: "preventive" }); toast(`${w.id} scheduled`, `${w.title} → ${w.technician_name || "queued"}`, "info"); } catch (e) { toast("Failed", e.message, "warning"); }
  }));

  const rk = hist.risk, xs = rk.map((x) => x.hour);
  const rc = $("#riskChart");
  lineChart(rc, xs, [
    { name: "risk 24 h", data: rk.map((x) => x.risk), color: css("--red"), fmt: (v) => pct(v) },
    { name: "anomaly (MSPC)", data: rk.map((x) => x.mspc), color: css("--violet"), dash: [3, 3], fmt: (v) => pct(v) },
    { name: "RUL / cap", data: rk.map((x) => Math.min(1, x.rul_eff / cap)), color: css("--blue"), fmt: (v) => Math.round(v * cap) + " h" },
  ], { min: 0, max: 1, fmt: (v) => pct(v), shade: rk.map((x) => (x.down ? "down" : x.mode === "safe_idle" ? "safe" : 0)) });
  attachHover(rc);

  const box = $("#sensorCharts");
  SENSOR_NAME = hist.labels;
  if (!box.children.length) {
    const order = ["chamber", "pump", "rf", "chiller", "electrical"];
    const keys = Object.keys(SENSOR_NAME).sort((a, b) => order.indexOf(hist.groups[a]) - order.indexOf(hist.groups[b]));
    box.innerHTML = keys.map((s) => `<div class="sensor" data-g="${hist.groups[s]}"><div class="sh"><span>${esc(SENSOR_NAME[s])} <span class="badge">${GROUP_NAME[hist.groups[s]]}</span></span><b id="sv-${s}"></b></div><canvas id="sc-${s}"></canvas></div>`).join("");
  }
  Object.keys(SENSOR_NAME).forEach((s) => {
    const v = m.sensors[s], u = hist.units[s], bits = hist.anomaly_bits[s];
    const out = bits.slice(-6).some((b) => b);
    $(`#sv-${s}`).innerHTML = `${v == null ? '<span style="color:var(--amber)">no data</span>' : v.toFixed(2) + " " + esc(u)} <span class="muted">sp ${m.setpoints[s].toFixed(1)}</span> ${out ? '<span class="badge critical">anomalous</span>' : ""}`;
    const cv = $(`#sc-${s}`);
    const GC = { chamber: "--amber", pump: "--violet", rf: "--pink", chiller: "--cyan", electrical: "--blue" };
    lineChart(cv, hist.hour, [{ name: SENSOR_NAME[s], data: hist.sensors[s], color: out ? css("--red") : css(GC[hist.groups[s]] || "--green2") }, { name: "setpoint", data: hist.setpoints[s], color: css("--dim"), dash: [4, 4], width: 1 }],
      { band: hist.band[s], ribbon: bits, unit: u });
    attachHover(cv);
  });
}
$$("#win button").forEach((b) => (b.onclick = () => { S.hours = +b.dataset.h; $$("#win button").forEach((x) => x.classList.toggle("on", x === b)); render(true); }));

async function vAnomalies(force) {
  const st = S.status;
  if (!force && st.hour % 2) return;
  const hs = await Promise.all(st.machines.map((m) => api(`/api/history/${m.machine_id}?hours=96`)));
  $("#heat").innerHTML = hs.map((h) => {
    const n = h.hour.length;
    const cells = h.hour.map((hr, i) => {
      const nS = Object.keys(h.anomaly_bits).length;
      const frac = Object.values(h.anomaly_bits).reduce((a, b) => a + b[i], 0) / nS;
      const down = h.risk.find((x) => x.hour === hr)?.down;
      const col = down ? css("--down") : frac === 0 ? "#183027" : frac < 0.15 ? "#8a6a12" : frac < 0.35 ? "#c2410c" : "#e5484d";
      return `<div class="c" style="background:${col}" title="h${hr}: ${Math.round(frac * nS)} of ${nS} sensors outside normal${down ? " (down)" : ""}"></div>`;
    }).join("");
    return `<div class="hrow"><span class="n"><a data-m="${h.machine_id}">${h.machine_id}</a></span><div class="cells">${cells}</div></div>`;
  }).join("") + `<div class="hint" style="margin-top:8px">← h${hs[0]?.hour[0]} · now h${st.hour} → · grey = down for repair</div>`;
  $$("#heat a").forEach((a) => (a.onclick = () => openMachine(a.dataset.m)));
  const d = await api("/api/drift");
  $("#driftTbl").innerHTML = `<tr><th>Feature</th><th>KS statistic</th><th>p-value</th><th></th></tr>` + d.features.map((f) => `<tr><td>${esc(f.text)}</td><td>${f.ks.toFixed(3)}</td><td>${f.p_value.toExponential(1)}</td><td>${f.drifted ? '<span class="badge warning">drifted</span>' : '<span class="badge ok">stable</span>'}</td></tr>`).join("");
}

async function vAlerts() {
  const r = await api(`/api/alerts?include_resolved=${S.alertsAll}`);
  $("#alertList").innerHTML = r.alerts.map((a) => `<div class="alert ${a.severity} ${a.status}">
      <div><div class="t"><span class="badge ${a.severity}">${a.severity}</span> <span class="badge">${esc(a.category)}</span> ${esc(a.machine_id || "Fleet")} · ${esc(a.title)}</div>
      <div class="m">${esc(a.message)}</div><div class="a">➜ ${esc(a.action)}</div>
      <div class="meta">raised h${a.raised_hour} · updated h${a.updated_hour}${a.acked_by ? ` · acknowledged by ${esc(a.acked_by)}` : ""}${a.resolved_hour != null ? ` · resolved h${a.resolved_hour}` : ""}</div></div>
      <div>${a.status === "active" ? `<button class="small" data-ack="${a.id}">Acknowledge</button>` : `<span class="badge">${a.status}</span>`}
      ${a.machine_id ? `<button class="small ghost" data-m="${a.machine_id}">Open</button>` : ""}</div></div>`).join("") || '<p class="muted">No alerts. All tools inside their limits.</p>';
  $$("#alertList [data-ack]").forEach((b) => (b.onclick = async () => { await post(`/api/alerts/${b.dataset.ack}/ack`); render(true); }));
  $$("#alertList [data-m]").forEach((b) => (b.onclick = () => openMachine(b.dataset.m)));
  $("#notifyBtn").hidden = !window.Notification || Notification.permission === "granted";
}
$$("#alertFilter button").forEach((b) => (b.onclick = () => { S.alertsAll = b.dataset.f === "all"; $$("#alertFilter button").forEach((x) => x.classList.toggle("on", x === b)); render(true); }));
$("#notifyBtn").onclick = () => Notification.requestPermission().then(() => render(true));

async function vMaint() {
  const [techs, wos] = await Promise.all([api("/api/technicians"), api(`/api/workorders?active_only=${!S.woAll}`)]);
  S.techs = techs;
  const h = S.status.hour;
  $("#adToggle").checked = S.status.auto_dispatch; $("#adToggle").disabled = S.me.role !== "admin";
  $("#adTxt").textContent = S.status.auto_dispatch ? "Auto-dispatch ON: technicians requested automatically" : "Auto-dispatch OFF";
  $("#shiftTxt").textContent = `${clock(h)} · ${h % 24 >= 6 && h % 24 < 18 ? "day" : "night"} shift on duty`;
  $("#techs").innerHTML = techs.map((t) => {
    const wo = wos.find((w) => w.id === t.current_wo);
    return `<div class="tech"><div class="nm"><span><span class="av">${esc(t.name.split(" ").map((x) => x[0]).join(""))}</span><b>${esc(t.name)}</b></span><span class="badge ${t.display_status}">${t.display_status.replace("_", " ")}</span></div>
      <small>${esc(t.level)} · ${esc(t.shift)} shift · bay ${esc(t.bay)} · ${esc(t.phone)}</small>
      <small>Skills: ${t.skills.map((s) => ({ pump: "pump", rf_generator: "RF", chiller: "chiller" }[s])).join(", ")}</small>
      <small>${wo ? `Now: <b>${esc(wo.id)}</b> ${esc(wo.machine_id)} · ${esc(wo.title)}` : t.queue.length ? "" : "No job"}${t.queue.length ? ` · ${t.queue.length} queued` : ""} · ${t.completed} done</small></div>`;
  }).join("");
  if (!$("#woMachine").options.length) $("#woMachine").innerHTML = S.status.machines.map((m) => `<option>${m.machine_id}</option>`).join("");
  const admin = S.me.role === "admin";
  $("#woTbl").innerHTML = `<tr><th>ID</th><th>Priority</th><th>Tool</th><th>Job</th><th>Technician</th><th>Status</th><th>ETA / progress</th>${admin ? "<th>Est. cost</th>" : ""}<th>Source</th><th></th></tr>` +
    wos.map((w) => `<tr><td><b>${w.id}</b></td><td><span class="badge P${w.priority}">${esc(w.priority_label)}</span></td><td>${w.machine_id}</td>
      <td>${esc(w.title)}<div class="muted hint">${esc(w.component_label)} · ${w.duration_h} h${w.stops_tool ? " · tool stops" : ""}</div></td>
      <td>${esc(w.technician_name || "—")}${w.called_in ? ' <span class="badge warning">called in</span>' : ""}<div class="muted hint">${esc(w.dispatch_reason)}</div></td>
      <td><span class="badge ${w.status}">${w.status.replace("_", " ")}</span></td>
      <td>${w.status === "in_progress" ? `<span class="prog"><i style="width:${100 * w.progress}%"></i></span> ${pct(w.progress)}` : w.eta_hour != null && w.status !== "completed" ? `arrives h${Math.round(w.eta_hour)}` : w.completed_hour != null ? `done h${w.completed_hour}` : "—"}</td>
      ${admin ? `<td>${money(w.est_cost)}</td>` : ""}<td class="muted">${esc(w.source)}</td>
      <td>${["assigned", "en_route"].includes(w.status) ? `<button class="small" data-wo="${w.id}" data-a="start">Start</button>` : ""}${["assigned", "en_route", "in_progress"].includes(w.status) ? `<button class="small primary" data-wo="${w.id}" data-a="complete">Done</button>` : ""}${admin && !["completed", "cancelled"].includes(w.status) ? `<button class="small ghost" data-wo="${w.id}" data-a="cancel">Cancel</button>` : ""}</td></tr>`).join("");
  $$("#woTbl [data-wo]").forEach((b) => (b.onclick = async () => { try { await post(`/api/workorders/${b.dataset.wo}`, { action: b.dataset.a }); render(true); } catch (e) { toast("Failed", e.message, "warning"); } }));
}
$("#adToggle").onchange = async (e) => { try { await post("/api/auto-dispatch", { enabled: e.target.checked }); await poll(); } catch (err) { toast("Not allowed", err.message, "warning"); } render(true); };
$$("#woFilter button").forEach((b) => (b.onclick = () => { S.woAll = b.dataset.f === "all"; $("#adToggle").onchange = async (e) => { try { await post("/api/auto-dispatch", { enabled: e.target.checked }); await poll(); } catch (err) { toast("Not allowed", err.message, "warning"); } render(true); };
$$("#woFilter button").forEach((x) => x.classList.toggle("on", x === b)); render(true); }));
$("#woForm").onsubmit = async (e) => {
  e.preventDefault();
  const f = Object.fromEntries(new FormData(e.target));
  const body = { machine_id: f.machine_id, kind: f.kind, component: f.component || null, priority: f.priority ? +f.priority : null };
  try { const w = await post("/api/workorders", body); toast(`${w.id} created`, `${w.title} → ${w.technician_name || "queued (no qualified technician on shift)"}`, "info"); render(true); } catch (err) { toast("Failed", err.message, "warning"); }
};

async function vProt() {
  const r = await api("/api/mitigation"), st = S.status;
  const tg = $("#protToggle");
  tg.checked = r.global_enabled; tg.disabled = S.me.role !== "admin";
  $("#protTxt").textContent = r.global_enabled ? "Auto-Protection ON" : "Auto-Protection OFF";
  if (!$("#anomMachine").options.length) $("#anomMachine").innerHTML = st.machines.map((m) => `<option>${m.machine_id}</option>`).join("");
  $("#protCards").innerHTML = st.machines.map((m) => {
    const p = r.machines[m.machine_id];
    if (!p.engaged) return `<div class="pc"><div class="card-h"><h3>${m.machine_id}</h3><span class="badge ${m.status}">${m.status.replace("_", " ")}</span>
      ${S.me.role === "admin" ? `<label class="switch" style="margin-left:auto" title="Auto-Protection for this tool"><input type="checkbox" data-mp="${m.machine_id}" ${p.machine_enabled ? "checked" : ""}><span></span></label>` : ""}</div>
      <div class="muted">Monitoring · risk ${pct(m.risk)} · ${Math.round(m.rul.median)} h to predicted breakdown${p.machine_enabled ? "" : " · <b style='color:var(--amber)'>protection disabled</b>"}</div></div>`;
    const since = st.hour - p.engaged_hour;
    const left = Math.max(0, m.rul_effective);
    return `<div class="pc engaged"><div class="card-h"><h3>${m.machine_id}</h3><span class="badge info">⛨ protected ${since} h</span></div>
      <div class="muted">${esc(p.trigger)}</div>
      <div class="count"><s>${Math.round(p.rul_before)}h</s> → <b>${Math.round(p.rul_after)}h</b></div>
      <div class="muted">time before critical breakdown (now ~${Math.round(left)} h left at safe idle)</div>
      <div class="act-st"><span>Lot</span><b>${esc(m.process.lot_status)}</b><span>RPM</span><b>${m.process.rpm_pct} %</b><span>Heater / RF</span><b>${m.process.heater_pct} %</b><span>Chiller</span><b>${m.process.chiller_pct} %</b><span>Gas valves</span><b>${esc(m.process.gas_valve)}</b><span>Work order</span><b>${esc(p.work_order || "–")}</b></div>
      ${p.telemetry_file && S.me.role === "admin" ? `<a href="/api/telemetry/${encodeURIComponent(p.telemetry_file.split("/").pop())}">Download telemetry</a>` : `<span class="muted hint">${esc(p.telemetry_file || "")}</span>`}
      ${S.me.role === "admin" ? `<div class="row"><button class="small ghost" data-rel="${m.machine_id}">Release now</button></div>` : ""}</div>`;
  }).join("");
  $$("#protCards [data-mp]").forEach((c) => (c.onchange = () => post("/api/mitigation", { enabled: c.checked, machine_id: c.dataset.mp })));
  $$("#protCards [data-rel]").forEach((b) => (b.onclick = () => post("/api/mitigation/release", { machine_id: b.dataset.rel }).then(() => render(true))));
  $("#protLog").innerHTML = r.log.map((e) => `<li class="${e.kind}"><span class="h">${e.clock}</span><span class="h">${e.wall}</span><span>${esc(e.text)}</span></li>`).join("") || '<li class="muted">No actions yet. Try "Simulate anomaly".</li>';
}
$("#protToggle").onchange = async (e) => { try { await post("/api/mitigation", { enabled: e.target.checked }); } catch (err) { toast("Not allowed", err.message, "warning"); } render(true); };
$$("[data-anom]").forEach((b) => (b.onclick = async () => {
  const mid = $("#anomMachine").value;
  try { await post("/api/simulate-anomaly", { machine_id: mid, kind: b.dataset.anom }); toast("Anomaly simulated", `${mid}: ${b.textContent.trim()}. Watch the action log.`, "warning"); } catch (e) { toast("Failed", e.message, "warning"); }
}));
$("#injBtn").onclick = async () => {
  const mid = $("#anomMachine").value;
  try { await post("/api/inject", { machine_id: mid, component: $("#injComp").value }); toast("Gradual fault started", `${mid} will fail in ~30 h unless maintained.`, "warning"); } catch (e) { toast("Failed", e.message, "warning"); }
};

/* assistant */
const CHIPS = ["Which tool needs attention first?", "What is the current temperature of ETCH-03?", "Vibration of ETCH-05 10 hours ago", "Schedule repair for the riskiest tool", "Which technicians are free?", "Cost to repair ETCH-02 now vs at shutdown", "Draft a work order for ETCH-04", "How accurate are the models on real data?"];
async function vAssistant(force) {
  if (!force) return;
  const s = await api("/api/assistant/status");
  $("#llmStatus").textContent = s.configured ? `OpenRouter · ${s.keys} key(s)${s.cooling ? `, ${s.cooling} cooling down` : ""} · ${s.models[0]}` : "Offline assistant (add OPENROUTER_API_KEYS in .env for the AI model)";
  $("#chips").innerHTML = CHIPS.filter((c) => S.me.role === "admin" || !c.startsWith("Cost")).map((c) => `<button class="ghost">${esc(c)}</button>`).join("");
  $$("#chips button").forEach((b) => (b.onclick = () => { $("#chatIn").value = b.textContent; $("#chatForm").requestSubmit(); }));
  drawChat();
}
/* tiny, safe markdown: text is escaped first, then **bold**, `code`, headings, bullet lists and tables */
function md(text) {
  const inline = (t) => esc(t).replace(/\*\*(.+?)\*\*/g, "<b>$1</b>").replace(/`([^`]+)`/g, "<code>$1</code>");
  const out = []; let table = null, list = false;
  const flush = () => { if (table) { out.push(`<table class="tbl md">${table.join("")}</table>`); table = null; } if (list) { out.push("</ul>"); list = false; } };
  for (const line of String(text).split("\n")) {
    const l = line.trim();
    if (/^\|.*\|$/.test(l)) {
      if (/^\|[\s:|-]+\|$/.test(l)) continue; // separator row
      if (list) { out.push("</ul>"); list = false; }
      const cells = l.slice(1, -1).split("|").map((c) => inline(c.trim()));
      const tag = table ? "td" : "th"; table = table || [];
      table.push(`<tr>${cells.map((c) => `<${tag}>${c}</${tag}>`).join("")}</tr>`);
    } else if (/^[-*•]\s+/.test(l)) {
      if (table) flush();
      if (!list) { out.push("<ul>"); list = true; }
      out.push(`<li>${inline(l.replace(/^[-*•]\s+/, ""))}</li>`);
    } else {
      flush();
      if (/^#{1,4}\s/.test(l)) out.push(`<h4>${inline(l.replace(/^#+\s/, ""))}</h4>`);
      else if (l) out.push(`<p>${inline(l)}</p>`);
    }
  }
  flush();
  return out.join("");
}
function drawChat() {
  $("#chatLog").innerHTML = S.chat.map((m) => `<div class="msg ${m.role === "user" ? "user" : "bot"}">${m.role === "user" ? esc(m.content) : md(m.content)}${m.meta ? `<div class="meta">${esc(m.meta)}</div>` : ""}</div>`).join("") || '<p class="muted">Ask about any tool, sensor reading (now or hours ago), alerts, technicians, costs, models or datasets. The assistant can also schedule repairs.</p>';
  $("#chatLog").scrollTop = 1e9;
}
$("#chatForm").onsubmit = async (e) => {
  e.preventDefault();
  const q = $("#chatIn").value.trim(); if (!q) return;
  $("#chatIn").value = "";
  const history = S.chat.map(({ role, content }) => ({ role, content }));
  S.chat.push({ role: "user", content: q }, { role: "assistant", content: "Thinking…" }); drawChat();
  try {
    const r = await post("/api/ask", { question: q, history, machine_id: S.view === "machine" ? S.machine : null });
    const acts = r.actions?.length ? ` · used: ${[...new Set(r.actions.map((a) => a.tool))].join(", ")}` : "";
    S.chat[S.chat.length - 1] = { role: "assistant", content: r.answer || "(no answer)", meta: `${r.model}${acts}${r.note ? " · " + r.note : ""}` };
  } catch (err) { S.chat[S.chat.length - 1] = { role: "assistant", content: "Error: " + err.message }; }
  drawChat();
};

async function vPlanner(force) {
  if (force) $("#planForm").requestSubmit();
  const k = await api("/api/kpis");
  $("#kpiTiles").innerHTML = [["Cost avoided", money(k.cost_avoided)], ["Cost of failures", money(k.cost_of_failures)], ["Failures prevented", k.failures_prevented], ["Unplanned failures", k.unplanned_failures],
    ["Detection rate", k.detection_rate == null ? "–" : pct(k.detection_rate)], ["MTBF", k.mtbf_hours == null ? "–" : Math.round(k.mtbf_hours) + " h"]].map((t) => `<div class="tile"><div class="lbl">${t[0]}</div><div class="val">${esc(t[1])}</div></div>`).join("");
}
$("#planForm").onsubmit = async (e) => {
  e.preventDefault();
  const f = Object.fromEntries(new FormData(e.target));
  try {
    const p = await post("/api/plan", { shutdown_in_hours: +f.shutdown_in_hours, technicians: +f.technicians });
    $("#planOut").innerHTML = `<div class="tiles" style="margin:12px 0"><div class="tile ok"><div class="lbl">Expected saving</div><div class="val">${money(p.expected_saving)}</div></div>
      <div class="tile"><div class="lbl">Plan expected cost</div><div class="val">${money(p.expected_cost_plan)}</div></div><div class="tile crit"><div class="lbl">Run to failure</div><div class="val">${money(p.expected_cost_run_to_failure)}</div></div></div>
      <table class="tbl plan-tbl"><tr><th>Tool</th><th>Part</th><th>Risk 24 h</th><th>P(fail before shutdown)</th><th>Decision</th><th>Fix now</th><th>Wait</th><th>Why</th><th></th></tr>
      ${p.decisions.map((d) => `<tr><td>${d.machine_id}</td><td>${esc(d.component_label)}</td><td>${pct(d.risk_24h)}</td><td>${pct(d.p_fail_before_shutdown)}</td>
        <td class="${d.action === "fix_now" ? "fix" : ""}">${d.action === "fix_now" ? `Repair ${d.start_in_hours ? "in " + d.start_in_hours + " h" : "now"}` : "Wait for shutdown"}</td><td>${money(d.cost_if_fix_now)}</td><td>${money(d.cost_if_wait)}</td><td class="muted">${esc(d.why)}</td>
        <td>${d.action === "fix_now" ? `<button class="small primary" data-pm="${d.machine_id}" data-pc="${d.component}" data-ps="${d.start_in_hours || 0}">Dispatch</button>` : ""}</td></tr>`).join("") || '<tr><td colspan="9" class="muted">No tool at meaningful risk before the shutdown.</td></tr>'}</table>`;
    $$("#planOut [data-pm]").forEach((b) => (b.onclick = async () => { const w = await post("/api/workorders", { machine_id: b.dataset.pm, component: b.dataset.pc, kind: "repair", start_in_hours: +b.dataset.ps }); toast(`${w.id} created`, `${w.title} → ${w.technician_name || "queued"}`, "info"); }));
  } catch (err) { $("#planOut").innerHTML = `<p class="muted">${esc(err.message)}</p>`; }
};

async function vModels(force) {
  if (!force) return;
  const m = await api("/api/metrics");
  const row = (n, x) => `<tr><td>${n}</td><td>${x ? x.pr_auc.toFixed(3) : "–"}</td><td>${x ? x.roc_auc.toFixed(3) : "–"}</td><td>${x?.precision != null ? x.precision.toFixed(2) : "–"}</td><td>${x?.recall != null ? x.recall.toFixed(2) : "–"}</td></tr>`;
  $("#modelOut").innerHTML = `<p class="muted">Version ${m.version} · trained ${esc(m.trained_at || "")} · time-based split with a ${m.split?.purge_hours ?? 24} h purge gap (no look-ahead leakage)</p>
    <div class="metric-grid"><div class="mbox"><h4>Failure within 24 h (test period)</h4><table class="tbl"><tr><th>Model</th><th>PR-AUC</th><th>ROC-AUC</th><th>Prec.</th><th>Recall</th></tr>
      ${row("LightGBM (live)", m.failure_24h)}${row("Random Forest", m.random_forest)}${row("Rule: |z| of 6 h deviation", m.rule_baseline)}${row("PCA T²+SPE (unsupervised)", m.mspc)}</table>
      <p class="hint">Calibration: ${esc(m.failure_24h.calibration || "")}, Brier ${m.failure_24h.brier?.toFixed(3)}</p></div>
    <div class="mbox"><h4>Remaining life &amp; part</h4><div class="kv"><span>RUL error (MAE)</span><span>${m.rul.mae_hours.toFixed(1)} h (last 72 h: ${m.rul.mae_hours_last_72h.toFixed(1)} h)</span>
      <span>80 % interval coverage</span><span>${pct(m.rul.coverage_conformal, 1)} (raw ${pct(m.rul.coverage_raw, 1)})</span><span>Interval width</span><span>${Math.round(m.rul.mean_width_hours)} h</span>
      <span>Part accuracy</span><span>${pct(m.component.accuracy_last_24h, 1)} (macro-F1 ${m.component.macro_f1_last_24h.toFixed(3)})</span></div></div>
    <div class="mbox"><h4>Model registry</h4><table class="tbl"><tr><th>v</th><th>trained</th><th>PR-AUC</th><th>note</th></tr>${m.registry.slice().reverse().map((r) => `<tr><td>${r.version}</td><td class="hint">${esc((r.trained_at || "").slice(0, 16))}</td><td>${r.pr_auc?.toFixed(3) ?? "–"}</td><td class="hint">${esc(r.note || "")}</td></tr>`).join("")}</table></div></div>`;
  const real = m.real_data;
  const lam = real.details["Lam 9600 etch"];
  $("#realOut").innerHTML = `<table class="tbl"><tr><th>Dataset / model</th><th>rows</th><th>positives</th><th>PR-AUC</th><th>ROC-AUC</th><th>recall @ P≥0.5</th></tr>
    ${real.results.map((r) => `<tr><td>${esc(r.dataset_model)}</td><td>${r.n?.toLocaleString?.() ?? ""}</td><td>${pct(r.pos_rate, 1)}</td><td>${r["PR-AUC"]?.toFixed(3) ?? "–"}</td><td>${r["ROC-AUC"]?.toFixed(3) ?? "–"}</td><td>${r["recall@P>=0.5"] != null ? pct(r["recall@P>=0.5"]) : "–"}</td></tr>`).join("")}</table>
    ${lam ? `<div class="mbox" style="margin-top:12px"><h4>Lam 9600 plasma etcher (real fab tool)</h4><pre class="hint" style="white-space:pre-wrap">${esc(JSON.stringify({ "PCA T2+SPE": lam["PCA T2+SPE"], IsolationForest: lam.IsolationForest }, null, 1))}</pre></div>` : ""}`;
}
$("#retrain").onclick = async () => { try { const r = await post("/api/models/retrain"); toast("Retraining", r.message, "info"); } catch (e) { toast("Retrain", e.message, "warning"); } };

async function vAudit() {
  const a = await api("/api/audit?limit=200");
  $("#auditTbl").innerHTML = `<tr><th>Time</th><th>Sim hour</th><th>Who</th><th>Role</th><th>Action</th><th>Detail</th></tr>` + a.map((x) => `<tr><td class="hint">${esc(x.ts)}</td><td>${x.sim_hour ?? ""}</td><td>${esc(x.actor)}</td><td>${esc(x.role === "admin" ? "Plant Manager" : x.role)}</td><td>${esc(x.action)}</td><td class="muted">${esc(x.detail)}</td></tr>`).join("");
}

/* ------------------------------------------------------------------ header controls */
$$("#speed button").forEach((b) => (b.onclick = () => post("/api/speed", { tick_seconds: +b.dataset.t, paused: false }).then(poll)));
$("#pause").onclick = () => post("/api/speed", { paused: !S.status?.paused }).then(poll);
$("#step").onclick = () => post("/api/step?hours=1").then(async () => { await poll(); render(true); });

/* ------------------------------------------------------------------ boot */
async function boot() {
  await loadMe();
  try { S.techs = await api("/api/technicians"); renderWho(); } catch (_) { /* ignore */ }
  await poll();
  const [v, mid] = (location.hash.slice(1) || "overview").split("/");
  if (mid) S.machine = mid;
  go(TITLES[v] ? v : "overview");
  let lastHour = -1;
  setInterval(async () => {
    await poll();
    if (S.status && S.status.hour !== lastHour) { lastHour = S.status.hour; render(); }
  }, 1000);
  window.addEventListener("resize", () => render(true));
  window.addEventListener("hashchange", () => {
    const [hv, hm] = location.hash.slice(1).split("/");
    const newMachine = hm && hm !== S.machine;
    if (newMachine) S.machine = hm;
    if (TITLES[hv] && (hv !== S.view || newMachine)) go(hv);
  });
}
boot();
