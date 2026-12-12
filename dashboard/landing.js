/* Fore-Sense landing screen: animated intro + role selection (technician / manager OTP). No libraries. */
"use strict";

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const reduced = matchMedia("(prefers-reduced-motion: reduce)").matches;

async function api(path, body) {
  const r = await fetch(path, body ? { method: "POST", headers: { "Content-Type": "application/json" }, credentials: "same-origin", body: JSON.stringify(body) } : { credentials: "same-origin" });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof j.detail === "string" ? j.detail : r.statusText);
  return j;
}

/* ---------------------------------------------------------- animated background: sensor network */
(function network() {
  const cv = $("#bg"), ctx = cv.getContext("2d");
  let W, H, pts = [];
  const mouse = { x: -999, y: -999 };
  function size() {
    const dpr = devicePixelRatio || 1;
    W = innerWidth; H = innerHeight; cv.width = W * dpr; cv.height = H * dpr; cv.style.width = W + "px"; cv.style.height = H + "px";
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    const n = Math.min(90, Math.floor((W * H) / 16000));
    pts = Array.from({ length: n }, () => ({ x: Math.random() * W, y: Math.random() * H, vx: (Math.random() - .5) * .35, vy: (Math.random() - .5) * .35, r: Math.random() * 1.6 + .6, alert: Math.random() < .06 }));
  }
  addEventListener("resize", size);
  addEventListener("pointermove", (e) => { mouse.x = e.clientX; mouse.y = e.clientY; });
  size();
  let t = 0;
  (function frame() {
    t++;
    ctx.clearRect(0, 0, W, H);
    for (const p of pts) {
      p.x += p.vx; p.y += p.vy;
      if (p.x < 0 || p.x > W) p.vx *= -1;
      if (p.y < 0 || p.y > H) p.vy *= -1;
      const dx = p.x - mouse.x, dy = p.y - mouse.y, d = Math.hypot(dx, dy);
      if (d < 120) { p.x += dx / d * 1.2; p.y += dy / d * 1.2; }
    }
    for (let i = 0; i < pts.length; i++) for (let j = i + 1; j < pts.length; j++) {
      const a = pts[i], b = pts[j], d = Math.hypot(a.x - b.x, a.y - b.y);
      if (d < 130) { ctx.strokeStyle = `rgba(54,209,122,${(1 - d / 130) * .22})`; ctx.lineWidth = 1; ctx.beginPath(); ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y); ctx.stroke(); }
    }
    for (const p of pts) {
      const pulse = p.alert ? 2 + Math.sin(t / 12 + p.x) * 1.5 : 0;
      ctx.fillStyle = p.alert ? "rgba(242,179,61,.9)" : "rgba(120,230,170,.75)";
      ctx.beginPath(); ctx.arc(p.x, p.y, p.r + pulse * .6, 0, 7); ctx.fill();
      if (p.alert) { ctx.strokeStyle = `rgba(242,179,61,${.35 - pulse * .05})`; ctx.beginPath(); ctx.arc(p.x, p.y, 6 + pulse * 3, 0, 7); ctx.stroke(); }
    }
    if (!reduced) requestAnimationFrame(frame);
  })();
})();

/* ---------------------------------------------------------- boot-status line (mono) */
(function typed() {
  const words = ["INITIALIZING PREDICTIVE MAINTENANCE", "READING 15 SENSORS × 8 TOOLS", "SCORING 24 H FAILURE RISK",
                 "AUTO-PROTECTION ARMED", "TECHNICIANS ON STANDBY", "SEE THE WARNING SIGNS"];
  const el = $("#typed");
  if (reduced) return;
  let w = 0, i = words[0].length, del = true;
  setTimeout(function tick() {
    const word = words[w];
    i += del ? -1 : 1;
    el.textContent = word.slice(0, i);
    let wait = del ? 18 : 45;
    if (!del && i === word.length) { del = true; wait = 1800; }
    else if (del && i === 0) { del = false; w = (w + 1) % words.length; wait = 250; }
    setTimeout(tick, wait);
  }, 2200);
})();

/* ---------------------------------------------------------- reveal on scroll + tilt + role spotlight */
const io = new IntersectionObserver((es) => es.forEach((e) => e.isIntersecting && (e.target.classList.add("in"), io.unobserve(e.target))), { threshold: .12 });
$$(".reveal").forEach((el, k) => { el.style.transitionDelay = `${(k % 6) * 80}ms`; io.observe(el); });

const frame = $("#frame");
frame.addEventListener("pointermove", (e) => {
  const r = frame.getBoundingClientRect(), x = (e.clientX - r.left) / r.width - .5, y = (e.clientY - r.top) / r.height - .5;
  frame.style.transform = `rotateY(${x * 14}deg) rotateX(${-y * 12}deg)`;
});
frame.addEventListener("pointerleave", () => (frame.style.transform = ""));

/* hero image: uses dashboard/img/hero.(jpg|png|webp) if present, else the animated chamber */
(async function heroImage() {
  for (const ext of ["png"]) {
    const url = `/static/img/hero.${ext}`;
    const ok = await fetch(url, { method: "HEAD" }).then((r) => r.ok).catch(() => false);
    if (ok) { const img = $("#heroImg"); img.src = url; img.hidden = false; $("#heroSvg").style.display = "none"; return; }
  }
})();

/* ---------------------------------------------------------- live numbers from the fab */
function countTo(el, target, suffix = "", dec = 0) {
  const start = +el.dataset.v || 0, t0 = performance.now(), dur = 1200;
  (function step(now) {
    const k = Math.min(1, (now - t0) / dur), v = start + (target - start) * (1 - Math.pow(1 - k, 3));
    el.textContent = v.toFixed(dec) + suffix;
    if (k < 1) requestAnimationFrame(step); else el.dataset.v = target;
  })(t0);
}
$$("[data-count]").forEach((el) => +el.dataset.count && countTo(el, +el.dataset.count));

async function live() {
  try {
    const [st, k] = await Promise.all([api("/api/status"), api("/api/kpis")]);
    $(".dot").classList.remove("off");
    const anyHigh = st.machines.some((m) => m.risk_level === "high" && m.status !== "down");
    $("#onlineTxt").textContent = anyHigh ? "ATTENTION" : st.summary.medium ? "WATCHING" : "ONLINE";
    $(".tag-online").dataset.state = anyHigh ? "high" : st.summary.medium ? "medium" : "ok";
    const day = Math.floor(st.hour / 24) + 1, hh = String(st.hour % 24).padStart(2, "0");
    $("#liveTxt").textContent = `Live fab · Day ${day} ${hh}:00 · ${st.alerts.critical + st.alerts.warning} active alert(s)`;
    countTo($("#cTools"), st.machines.length);
    countTo($("#cAvail"), 100 * k.availability, "", 1);
    countTo($("#cPrev"), k.failures_prevented);
    const top = st.machines.filter((m) => m.status !== "down").sort((a, b) => b.risk - a.risk)[0];
    if (top) {
      $("#vRisk").textContent = `${top.machine_id} ${(100 * top.risk).toFixed(0)}%`;
      $("#vPart").textContent = top.component.label;
      $("#vRul").textContent = `${Math.round(top.rul_effective)} h`;
    }
    $("#vProt").textContent = `Auto-Protection ${st.protection.global_enabled ? "ON" : "OFF"}`;
  } catch (_) {
    $(".dot").classList.add("off"); $("#liveTxt").textContent = "Fab offline";
  }
}
live(); setInterval(live, 3000);

/* ---------------------------------------------------------- roles */
const ICONS = { plant_manager: "🏭", general_manager: "📊", maintenance_manager: "🛠️", process_engineer: "🧪", shift_supervisor: "🕑" };
const BLURB = {
  plant_manager: "Costs, planner, Auto-Protection & full control of the fab.",
  general_manager: "Business impact, KPIs and savings across the fleet.",
  maintenance_manager: "Crew, work orders and the preventive programme.",
  process_engineer: "Models, drift, sensor data and real-data validation.",
  shift_supervisor: "Live alerts and dispatch for the current shift.",
};
let chosen = null, techId = null;

async function roles() {
  const [me, pos] = await Promise.all([api("/api/me").catch(() => ({ role: "technician" })), api("/api/auth/positions").catch(() => [])]);
  const cards = [`<button class="role reveal in" data-role="technician"><span class="tag">no password</span><span class="em">👷</span><h3>Technician</h3><p>Jobs, sensor readings, alerts and repair steps. Straight in.</p></button>`];
  pos.forEach((p) => cards.push(`<button class="role reveal in ${p.active ? "" : "disabled"}" data-role="${esc(p.id)}" data-title="${esc(p.title)}" data-otp="${p.otp}" ${p.active ? "" : 'aria-disabled="true"'}>
      <span class="tag lock">${!p.active ? "not set up" : p.otp ? "🔐 email code" : "manager"}</span><span class="em">${ICONS[p.id] || "👤"}</span><h3>${esc(p.title)}</h3><p>${esc(BLURB[p.id] || "Manager access with one-time code.")}</p></button>`));
  if (me.role === "admin") cards.unshift(`<button class="role reveal in" data-role="continue"><span class="tag">signed in</span><span class="em">✅</span><h3>Continue as ${esc(me.name)}</h3><p>Your session is still active.</p></button>`);
  $("#roleGrid").innerHTML = cards.join("");
  $$(".role").forEach((b) => {
    b.addEventListener("pointermove", (e) => { const r = b.getBoundingClientRect(); b.style.setProperty("--mx", `${e.clientX - r.left}px`); b.style.setProperty("--my", `${e.clientY - r.top}px`); });
    b.onclick = () => pick(b);
  });
}

function showPanel(id) {
  ["techPanel", "otpPanel"].forEach((p) => ($("#" + p).hidden = p !== id));
  if (id) $("#" + id).scrollIntoView({ behavior: "smooth", block: "center" });
}
$$("[data-back]").forEach((b) => (b.onclick = () => showPanel(null)));

async function pick(b) {
  if (b.classList.contains("disabled")) return;
  const role = b.dataset.role;
  if (role === "continue") return enter("/app");
  if (role === "technician") {
    const techs = await api("/api/technicians").catch(() => []);
    $("#techList").innerHTML = techs.map((t) => `<button class="tchip" data-id="${esc(t.id)}">👷 ${esc(t.name)}<small>${esc(t.level)} · ${esc(t.shift)} shift · bay ${esc(t.bay)}${t.on_shift ? " · on shift" : ""}</small></button>`).join("");
    $$("#techList .tchip").forEach((c) => (c.onclick = () => { techId = techId === c.dataset.id ? null : c.dataset.id; $$("#techList .tchip").forEach((x) => x.classList.toggle("on", x.dataset.id === techId)); }));
    return showPanel("techPanel");
  }
  chosen = { id: role, title: b.dataset.title };
  if (b.dataset.otp !== "true") {  // ADMIN_OTP off: straight in
    try { const u = await api("/api/auth/direct", { position_id: role }); confetti(); toastMsg(`✅ Welcome, ${u.name}!`); setTimeout(() => enter("/app"), 900); }
    catch (e) { toastMsg("⚠️ " + e.message); }
    return;
  }
  $("#otpTitle").textContent = `${ICONS[role] || "🔐"} ${chosen.title} sign-in`;
  $("#otpInfo").textContent = "We'll email a 6-digit code to the address registered for this position. It is valid for 5 minutes.";
  $("#otpBoxes").hidden = true; $("#otpMsg").textContent = ""; $("#otpMsg").className = "msg";
  $("#sendCode").disabled = false; $("#sendCode").textContent = "📨 Send code";
  showPanel("otpPanel");
}

$("#techGo").onclick = async () => {
  await api("/api/auth/technician", { technician_id: techId }).catch(() => {});
  enter("/app");
};

$("#sendCode").onclick = async () => {
  const btn = $("#sendCode"), msg = $("#otpMsg");
  btn.disabled = true; btn.textContent = "Sending…"; msg.className = "msg"; msg.textContent = "";
  try {
    const r = await api("/api/auth/request-otp", { position_id: chosen.id });
    msg.className = "msg ok";
    msg.textContent = r.channel === "email" ? `📬 Code sent to ${r.sent_to}. Check inbox (and spam).` : (r.email_error ? `⚠️ Email could not be sent: ${r.email_error} 🧪 Demo mode: the code is in the server terminal/log instead.` : `🧪 Demo mode: email is not set up, so the code was printed in the server terminal/log.`);
    $("#otpBoxes").hidden = false; $$("#otpBoxes input").forEach((i) => (i.value = "")); $("#otpBoxes input").focus();
    let s = 30;
    const iv = setInterval(() => { btn.textContent = `Resend in ${s--} s`; if (s < 0) { clearInterval(iv); btn.disabled = false; btn.textContent = "📨 Resend code"; } }, 1000);
  } catch (e) {
    msg.className = "msg err"; msg.textContent = "⚠️ " + e.message; btn.disabled = false; btn.textContent = "📨 Try again";
  }
};

/* 6 one-digit boxes: auto-advance, backspace, paste, auto-submit */
const boxes = $$("#otpBoxes input");
boxes.forEach((inp, k) => {
  inp.addEventListener("input", () => {
    inp.value = inp.value.replace(/\D/g, "").slice(-1);
    if (inp.value && k < 5) boxes[k + 1].focus();
    if (boxes.every((b) => b.value)) verify();
  });
  inp.addEventListener("keydown", (e) => { if (e.key === "Backspace" && !inp.value && k > 0) boxes[k - 1].focus(); });
  inp.addEventListener("paste", (e) => {
    const d = (e.clipboardData.getData("text") || "").replace(/\D/g, "").slice(0, 6);
    if (d.length) { e.preventDefault(); d.split("").forEach((c, i) => (boxes[i].value = c)); boxes[Math.min(d.length, 5)].focus(); if (d.length === 6) verify(); }
  });
});

async function verify() {
  const code = boxes.map((b) => b.value).join(""), msg = $("#otpMsg");
  try {
    const u = await api("/api/auth/verify", { position_id: chosen.id, code });
    msg.className = "msg ok"; msg.textContent = `✅ Welcome, ${u.name}!`;
    confetti(); setTimeout(() => enter("/app"), 1300);
  } catch (e) {
    msg.className = "msg err"; msg.textContent = "⚠️ " + e.message;
    $("#otpBoxes").classList.add("shake"); setTimeout(() => $("#otpBoxes").classList.remove("shake"), 450);
    boxes.forEach((b) => (b.value = "")); boxes[0].focus();
  }
}

function toastMsg(t) {
  let el = $("#lToast");
  if (!el) { el = document.createElement("div"); el.id = "lToast"; document.body.appendChild(el); }
  el.textContent = t; el.className = "show"; clearTimeout(el._t); el._t = setTimeout(() => (el.className = ""), 2600);
}

function confetti() {
  const box = $("#confetti"), set = ["🎉", "✨", "🟢", "⚙️", "🛡️", "💚"];
  for (let i = 0; i < 40; i++) {
    const s = document.createElement("span");
    s.className = "cf"; s.textContent = set[i % set.length];
    s.style.left = Math.random() * 100 + "vw"; s.style.animationDuration = 1.6 + Math.random() * 1.6 + "s"; s.style.animationDelay = Math.random() * .4 + "s";
    box.appendChild(s); setTimeout(() => s.remove(), 3600);
  }
}

function enter(url) {
  document.body.classList.add("leave");
  setTimeout(() => (location.href = url), reduced ? 0 : 550);
}

roles();
