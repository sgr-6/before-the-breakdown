// Before the Breakdown dashboard: no external libraries, works offline.
const $ = (s) => document.querySelector(s);
const SENSORS = ["temperature", "pressure", "vibration", "rf_power", "gas_flow", "current"];
const SENSOR_LABEL = { temperature: "Temperature °C", pressure: "Pressure mTorr", vibration: "Vibration mm/s",
  rf_power: "RF power W", gas_flow: "Gas flow sccm", current: "Current A" };
const COLORS = { low: "#2ea043", medium: "#d29922", high: "#f85149", down: "#6e7681" };
let selected = null, last = null, busy = false;

async function api(path, body) {
  const opt = body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  const r = await fetch(path, opt);
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw Object.assign(new Error(data.detail || r.statusText), { status: r.status });
  return data;
}
const pct = (p) => `${Math.round(p * 100)}%`;
const money = (v) => "$" + Math.round(v).toLocaleString();
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const lvl = (m) => (m.status === "down" ? "down" : m.risk_level);
const rulText = (r) => (r.median >= r.cap - 0.5 ? `${r.cap}+ h` : `${Math.round(r.median)} h`);

// ---------- fleet + header ----------
function renderStatus(st) {
  last = st;
  $("#hour").textContent = st.hour;
  $("#pause").textContent = st.paused ? "Resume" : "Pause";
  document.querySelectorAll("#speed button").forEach((b) => b.classList.toggle("on", +b.dataset.t === st.tick_seconds));
  const s = st.summary;
  $("#summary").innerHTML = ["high", "medium", "low", "down"].map((k) =>
    `<span class="chip ${k}">${s[k]} ${k === "down" ? "under repair" : k + " risk"}</span>`).join("");
  if (!selected) selected = st.machines[0].machine_id;
  $("#fleet").innerHTML = st.machines.map((m) => {
    const L = lvl(m);
    return `<div class="mcard ${L} ${m.machine_id === selected ? "sel" : ""}" data-id="${m.machine_id}">
      <div class="id">${m.machine_id}<span class="lvl-${L}">${L === "down" ? "REPAIR" : L.toUpperCase()}</span></div>
      <div class="risk lvl-${L}">${m.status === "down" ? m.down_hours_left + " h" : pct(m.risk)}</div>
      <div class="meta">${m.status === "down" ? "back in production soon" : `${m.component.label} · RUL ${rulText(m.rul)}`}</div></div>`;
  }).join("");
  $("#events").innerHTML = st.events.map((e) => `<li class="${e.type}"><span class="h">h${e.hour}</span>${esc(e.text)}</li>`).join("")
    || '<li class="muted">No events yet.</li>';
  renderDetail(st.machines.find((m) => m.machine_id === selected));
}

function renderDetail(m) {
  if (!m) return;
  const L = lvl(m);
  $("#d-title").textContent = m.machine_id;
  $("#d-status").textContent = m.status === "down" ? `under repair · ${m.down_hours_left} h left` : "running";
  $("#d-risk").textContent = pct(m.risk);
  $("#d-risk").className = "big lvl-" + L;
  $("#d-riskbar").style.width = pct(m.risk);
  $("#d-riskbar").style.background = COLORS[L];
  $("#d-rul").textContent = rulText(m.rul);
  $("#d-rulrange").textContent = `80% range ${Math.round(m.rul.lo)}–${m.rul.hi >= m.rul.cap - 0.5 ? m.rul.cap + "+" : Math.round(m.rul.hi)} h (calibrated)`;
  $("#d-part").textContent = m.component.label;
  $("#d-partp").textContent = `${pct(m.component.prob)} confidence` + (m.risk_level === "low" ? " · only meaningful when risk rises" : "");
  $("#d-anom").textContent = pct(m.anomaly);
  const maxImp = Math.max(...m.reasons.map((r) => r.impact), 1e-6);
  $("#d-reasons").innerHTML = m.reasons.length
    ? m.reasons.map((r) => `<li>${esc(r.text)}<span class="imp" style="width:${Math.round(60 * r.impact / maxImp)}px"></span></li>`).join("")
    : `<li class="muted">${m.risk_level === "low" ? "Risk is low: nothing to explain." : "No single dominant signal."}</li>`;
  $("#repair").disabled = m.status === "down";
  $("#repair").textContent = `Repair ${m.component.label} now`;
  hot = new Set(m.reasons.map((r) => r.sensor));
}

// ---------- charts ----------
let hot = new Set();
function setupSensorCharts() {
  $("#sensor-charts").innerHTML = SENSORS.map((s) =>
    `<div class="chart" id="ch-${s}"><span>${SENSOR_LABEL[s]} <b id="v-${s}"></b></span><canvas id="c-${s}" height="70"></canvas></div>`).join("");
}

function line(canvas, series, opts = {}) {
  const dpr = window.devicePixelRatio || 1;
  const w = canvas.clientWidth, h = canvas.clientHeight || +canvas.getAttribute("height");
  canvas.width = w * dpr; canvas.height = h * dpr;
  const ctx = canvas.getContext("2d");
  ctx.scale(dpr, dpr);
  ctx.clearRect(0, 0, w, h);
  const all = series.flatMap((s) => s.data.filter((v) => v != null));
  if (all.length < 2) return;
  let lo = opts.min ?? Math.min(...all), hi = opts.max ?? Math.max(...all);
  if (hi - lo < 1e-9) { hi += 1; lo -= 1; }
  const pad = 3, n = Math.max(...series.map((s) => s.data.length));
  const X = (i) => pad + (i / Math.max(n - 1, 1)) * (w - 2 * pad);
  const Y = (v) => h - pad - ((v - lo) / (hi - lo)) * (h - 2 * pad);
  if (opts.bands) for (const b of opts.bands) {
    ctx.fillStyle = b.color; ctx.fillRect(0, Y(b.to), w, Y(b.from) - Y(b.to));
  }
  if (opts.shade) { // grey bars where machine was down
    ctx.fillStyle = "rgba(110,118,129,.25)";
    opts.shade.forEach((d, i) => { if (d) ctx.fillRect(X(i) - 2, 0, 4, h); });
  }
  for (const s of series) {
    ctx.strokeStyle = s.color; ctx.lineWidth = s.width || 1.5; ctx.beginPath();
    s.data.forEach((v, i) => { if (v == null) return; i ? ctx.lineTo(X(i), Y(v)) : ctx.moveTo(X(i), Y(v)); });
    ctx.stroke();
  }
}

async function refreshCharts() {
  if (!selected) return;
  const h = await api(`/api/history/${selected}?hours=96`);
  for (const s of SENSORS) {
    const d = h.sensors[s];
    $(`#ch-${s}`).classList.toggle("hot", hot.has(s));
    $(`#v-${s}`).textContent = d.length ? d[d.length - 1].toFixed(s === "vibration" ? 2 : 1) : "";
    line($(`#c-${s}`), [{ data: d, color: hot.has(s) ? "#d29922" : "#58a6ff" }]);
  }
  const risk = h.risk.map((r) => r.risk);
  const cap = last ? last.machines[0].rul.cap : 300;
  line($("#c-risk"), [
    { data: risk, color: "#f85149", width: 2 },
    { data: h.risk.map((r) => r.rul / cap), color: "#8b98a8", width: 1 },
  ], { min: 0, max: 1, shade: h.risk.map((r) => r.down),
       bands: [{ from: 0.5, to: 1, color: "rgba(248,81,73,.07)" }, { from: 0.2, to: 0.5, color: "rgba(210,153,34,.06)" }] });
}

// ---------- side panels ----------
async function runPlan() {
  const p = await api("/api/plan", { shutdown_in_hours: +$("#p-shut").value, technicians: +$("#p-tech").value });
  if (!p.decisions.length) { $("#plan").innerHTML = '<span class="muted">No machine is at meaningful risk before the shutdown. Nothing to do.</span>'; return; }
  $("#plan").classList.remove("muted");
  $("#plan").innerHTML = `
    <div>Expected saving vs run-to-failure <div class="save">${money(p.expected_saving)}</div>
    <span class="muted">plan ${money(p.expected_cost_plan)} vs ${money(p.expected_cost_run_to_failure)} if these parts break unplanned</span></div>
    <table><tr><th>Tool</th><th>Part</th><th>P(fail)</th><th>Action</th></tr>
    ${p.decisions.map((d) => `<tr><td>${d.machine_id}</td><td>${d.component_label}</td><td>${pct(d.p_fail_before_shutdown)}</td>
      <td>${d.action === "fix_now" ? `<span class="tag fix">REPAIR ${d.start_in_hours ? "in " + d.start_in_hours + " h" : "NOW"}</span>` : '<span class="tag wait">WAIT FOR SHUTDOWN</span>'}</td></tr>
      <tr><td colspan="4" class="why">${esc(d.why)}</td></tr>`).join("")}</table>
    <div class="why" style="margin-top:6px">Unplanned failure ${money(p.costs.unplanned)} · planned repair ${money(p.costs.planned_now)} · part at shutdown ${money(p.costs.at_shutdown)}. ${esc(p.note)}</div>`;
}

async function ask(workOrder) {
  const out = $("#a-out");
  out.className = "answer muted"; out.textContent = "Thinking…";
  try {
    const r = await api("/api/ask", { question: $("#a-q").value, work_order: workOrder,
      machine_id: $("#a-ctx").checked ? selected : null });
    out.className = "answer"; out.textContent = r.answer + `\n\n(${r.model})`;
  } catch (e) {
    out.className = "answer err";
    out.textContent = e.status === 503 ? e.message : "Error: " + e.message;
  }
}

async function refreshDrift() {
  const d = await api("/api/drift");
  $("#drift").innerHTML = d.features.length ? d.features.map((f) =>
    `<li><span>${esc(f.text)}</span><span class="${f.drifted ? "flag" : "muted"}">KS ${f.ks.toFixed(2)}${f.drifted ? " · drift" : ""}</span></li>`).join("")
    : '<li class="muted">Collecting live data…</li>';
}

async function loadMetrics() {
  const m = await api("/api/metrics");
  const s = m.simulator, f = s.failure_24h, r = s.rule_baseline;
  let html = `<table><tr><th>Simulator (time split)</th><th>PR-AUC</th><th>ROC-AUC</th><th>Recall</th></tr>
    <tr><td>LightGBM 24 h risk</td><td>${f.pr_auc.toFixed(2)}</td><td>${f.roc_auc.toFixed(2)}</td><td>${f.recall.toFixed(2)}</td></tr>
    <tr><td>Threshold rule baseline</td><td>${r.pr_auc.toFixed(2)}</td><td>${r.roc_auc.toFixed(2)}</td><td>${r.recall.toFixed(2)}</td></tr></table>
    <div class="note">RUL 80% interval coverage ${pct(s.rul.coverage_conformal)} (conformal; raw quantiles ${pct(s.rul.coverage_raw)}). Part ID accuracy ${pct(s.component.accuracy_last_24h)}.</div>`;
  if (m.real) {
    html += `<table style="margin-top:8px"><tr><th>Real data</th><th>PR-AUC</th><th>ROC-AUC</th><th>Base</th></tr>
      ${m.real.table.filter((t) => !t.dataset_model.includes("random")).map((t) =>
        `<tr><td>${esc(t.dataset_model)}</td><td>${t["PR-AUC"].toFixed(2)}</td><td>${t["ROC-AUC"].toFixed(2)}</td><td>${t.pos_rate.toFixed(2)}</td></tr>`).join("")}</table>`;
  }
  html += '<div class="note">Simulator scores are optimistic; real-data scores are the honest ones. "Base" = PR-AUC of random guessing.</div>';
  $("#metrics").innerHTML = html;
}

// ---------- wiring ----------
$("#fleet").addEventListener("pointerdown", (e) => { // pointerdown: cards are re-rendered every second
  const c = e.target.closest(".mcard"); if (!c) return;
  selected = c.dataset.id; if (last) renderStatus(last); refreshCharts();
});
document.querySelectorAll("[data-break]").forEach((b) => b.addEventListener("click", async () => {
  await api("/api/inject", { machine_id: selected, component: b.dataset.break }); tick();
}));
$("#repair").addEventListener("click", async () => { await api("/api/repair", { machine_id: selected }); tick(); });
$("#p-run").addEventListener("click", runPlan);
$("#a-ask").addEventListener("click", () => ask(false));
$("#a-wo").addEventListener("click", () => ask(true));
document.querySelectorAll("#speed button").forEach((b) => b.addEventListener("click", () => api("/api/speed", { tick_seconds: +b.dataset.t }).then(tick)));
$("#step").addEventListener("click", () => api("/api/step", {}).then(tick));
$("#pause").addEventListener("click", () => api("/api/speed", { paused: !(last && last.paused) }).then(tick));

async function tick() {
  if (busy) return; busy = true;
  try { renderStatus(await api("/api/status")); await refreshCharts(); }
  catch (e) { $("#hour").textContent = "offline"; }
  finally { busy = false; }
}
setupSensorCharts();
tick(); refreshDrift().catch(() => {});
loadMetrics().catch(() => setTimeout(() => loadMetrics().catch(() => {}), 3000));
setInterval(tick, 1000);
setInterval(() => refreshDrift().catch(() => {}), 5000);
window.addEventListener("resize", refreshCharts);
