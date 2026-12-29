"""Maintenance assistant: OpenRouter LLM with tool calling over the live system.

The model never sees made-up data: it answers by calling tools that read the live
simulator, the models, the alert engine, the technician dispatcher, the planner and
the datasets. It can also act: schedule repairs / preventive work and (Plant Manager only)
toggle Auto-Protection.

Reliability:
  * several OpenRouter API keys are rotated; a key that is rate-limited (429) or out of
    credit (402) cools down, an invalid key (401) is disabled
  * several models are tried in order
  * if no key works (or no internet), an offline rule-based assistant answers the common
    questions (current / past readings, status, costs, scheduling) so the demo never breaks
Role-aware: technicians get no cost / planning / manager tools.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time

import httpx

from pdm.config import settings
from pdm.data.simulator import COMPONENT_LABELS, COMPONENTS, SENSOR_UNITS, SENSORS
from pdm.money import inr

log = logging.getLogger("pdm.chat")

SYSTEM = """You are the maintenance assistant of a semiconductor fab's plasma-etch tool fleet
(tools ETCH-01 ... ETCH-08; parts: vacuum pump, RF generator, chiller). Each tool has 15 sensors:
chamber temperature / pressure, process gas flow, tool current, pump vibration, foreline pressure, throttle
valve position, pump body temperature, RF forward / reflected power, wafer DC bias, plasma emission (OES),
chiller coolant flow / supply temperature, backside helium pressure. Time is in simulated hours ("h").

Rules:
- ALWAYS use the tools to get data. Never invent readings, risks, costs or names.
- Be concise and concrete: machine IDs, numbers with units, the likely part, the reasons.
- When the user asks to schedule / book / order a repair or maintenance, call schedule_work and
  report the work order ID, the technician and when they arrive.
- When asked about cost, call estimate_repair_cost (if the tool is not available, say costs are
  visible to the Plant Manager only).
- All costs are in Indian rupees. Always show them with ₹, using lakh (L) and crore (Cr) for
  large amounts; never use dollars or a $ sign.
- For a work order draft use headings: Work order, Machine, Suspected part, Priority, Evidence,
  Recommended action, Safety notes, Parts, Estimated downtime.
- The user's role is {role}. {role_note}"""

ROLE_NOTES = {
    "admin": "The Plant Manager may see costs, plans and change Auto-Protection.",
    "technician": "Technicians do not see costs or plans and cannot change Auto-Protection; "
                  "help them diagnose and repair.",
}

_M = {"type": "string", "description": "Machine id like ETCH-03"}
TOOLS = [
    ("get_fleet_status", "Current status of every machine: risk, likely part, remaining life, alerts.", {}, None),
    ("get_machine_details", "Full live details of one machine: readings vs setpoints, risk, RUL range, "
     "reasons, protection state, data quality, active work orders.", {"machine_id": _M}, None),
    ("get_sensor_value", "A sensor reading now or N hours ago.",
     {"machine_id": _M, "sensor": {"type": "string", "enum": SENSORS},
      "hours_ago": {"type": "number", "description": "0 = latest"}}, None),
    ("get_sensor_history", "Statistics and trend of a sensor over the last N hours.",
     {"machine_id": _M, "sensor": {"type": "string", "enum": SENSORS}, "hours": {"type": "number"}}, None),
    ("list_alerts", "Active alerts (hazards, failure risk, fleet, sensor health, drift).",
     {"include_resolved": {"type": "boolean"}}, None),
    ("get_preventive_plan", "Preventive measures and solutions for a machine before it fails.",
     {"machine_id": _M}, None),
    ("schedule_work", "Create a work order and dispatch the best technician.",
     {"machine_id": _M, "component": {"type": "string", "enum": COMPONENTS},
      "kind": {"type": "string", "enum": ["repair", "preventive", "inspection"]},
      "action_id": {"type": "string", "description": "optional playbook action id"},
      "priority": {"type": "integer", "enum": [1, 2, 3]},
      "start_in_hours": {"type": "number"}}, None),
    ("list_work_orders", "Work orders and their status.", {"active_only": {"type": "boolean"}}, None),
    ("list_technicians", "Technicians, skills, shift and current status.", {}, None),
    ("get_kpis", "Fleet KPIs: availability, failures, failures prevented, MTBF, MTTR.", {}, None),
    ("get_model_info", "Model versions, accuracy on simulator and real data, drift.", {}, None),
    ("get_dataset_info", "What datasets exist (simulator history, AI4I 2020, SECOM, Lam 9600 etch, PHM 2018) "
     "and their key statistics.", {"dataset": {"type": "string"}}, None),
    ("get_auto_protection_log", "Auto-Protection (self-healing) state and action log.", {"machine_id": _M}, None),
    ("estimate_repair_cost", "Expected cost of repairing now vs waiting for the planned shutdown vs run to "
     "failure.", {"machine_id": _M, "component": {"type": "string", "enum": COMPONENTS},
                  "shutdown_in_hours": {"type": "number"}}, "admin"),
    ("get_maintenance_plan", "Optimised fleet repair plan with expected saving.",
     {"shutdown_in_hours": {"type": "number"}, "technicians": {"type": "integer"}}, "admin"),
    ("set_auto_protection", "Enable / disable Auto-Protection for one machine or the whole fleet.",
     {"enabled": {"type": "boolean"}, "machine_id": _M}, "admin"),
]
REQUIRED = {"get_machine_details": ["machine_id"], "get_sensor_value": ["machine_id", "sensor"],
            "get_sensor_history": ["machine_id", "sensor"], "get_preventive_plan": ["machine_id"],
            "schedule_work": ["machine_id"], "estimate_repair_cost": ["machine_id"],
            "set_auto_protection": ["enabled"]}


def tool_specs(role: str) -> list[dict]:
    out = []
    for name, desc, props, need in TOOLS:
        if need == "admin" and role != "admin":
            continue
        out.append({"type": "function", "function": {
            "name": name, "description": desc,
            "parameters": {"type": "object", "properties": props, "required": REQUIRED.get(name, [])}}})
    return out


class KeyPool:
    """Round-robin over API keys with cool-down for rate-limited keys."""

    def __init__(self, keys: list[str]):
        self.keys = list(keys)
        self.i = 0
        self.cool: dict[str, float] = {}
        self.dead: set[str] = set()
        self.lock = threading.Lock()

    def available(self) -> list[str]:
        now = time.time()
        with self.lock:
            n = len(self.keys)
            order = [self.keys[(self.i + k) % n] for k in range(n)] if n else []
            self.i = (self.i + 1) % max(n, 1)
        return [k for k in order if k not in self.dead and self.cool.get(k, 0) <= now]

    def penalise(self, key: str, status: int):
        if status == 401:
            self.dead.add(key)
        else:
            self.cool[key] = time.time() + (60 if status == 429 else 600)

    def status(self) -> dict:
        now = time.time()
        return {"keys": len(self.keys), "dead": len(self.dead),
                "cooling": sum(1 for k, t in self.cool.items() if t > now)}


POOL = KeyPool(settings.openrouter_keys)


class LLMUnavailable(RuntimeError):
    pass


def _call_openrouter(messages, tools) -> tuple[dict, str]:
    last_err = "no API keys configured"
    for model in settings.openrouter_models:
        for key in POOL.available():
            try:
                r = httpx.post(settings.openrouter_url, timeout=60, headers={
                    "Authorization": f"Bearer {key}", "HTTP-Referer": "https://github.com/sgr-6/before-the-breakdown",
                    "X-Title": "Fore-Sense"},
                    json={"model": model, "messages": messages, "tools": tools, "temperature": 0.2})
            except httpx.HTTPError as e:
                last_err = f"network error ({type(e).__name__})"
                raise LLMUnavailable(last_err) from e  # no internet: don't burn through keys
            if r.status_code == 200:
                data = r.json()
                if data.get("choices"):
                    return data["choices"][0]["message"], model
                last_err = f"{model}: empty response"
                continue
            last_err = f"{model}: HTTP {r.status_code}"
            log.warning("OpenRouter %s %s", last_err, r.text[:160])
            body = r.text.lower()
            model_busy = r.status_code == 429 and ("provider returned error" in body or "upstream" in body)
            if model_busy:
                break  # the free model itself is overloaded: same for every key, try the next model
            if r.status_code in (401, 402, 429):
                POOL.penalise(key, r.status_code)  # this key is invalid / out of credit / over its quota
                continue
            break  # other 4xx/5xx for this model: try next model
    raise LLMUnavailable(last_err)


def ask(svc, user: dict, question: str, history: list[dict] | None = None, machine_id: str | None = None) -> dict:
    role = user["role"]
    role_label = "Plant Manager" if role == "admin" else "Technician"
    q = question.strip() or "Give me a short status of the fleet."
    if machine_id:
        q += f"\n(The user is looking at {machine_id}.)"
    tools = tool_specs(role)
    messages = [{"role": "system", "content": SYSTEM.format(role=role_label, role_note=ROLE_NOTES[role])}]
    for m in (history or [])[-10:]:
        if m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str):
            messages.append({"role": m["role"], "content": m["content"][:4000]})
    messages.append({"role": "user", "content": q})
    actions = []
    try:
        for _ in range(6):
            msg, model = _call_openrouter(messages, tools)
            calls = msg.get("tool_calls") or []
            if not calls:
                return {"answer": (msg.get("content") or "").strip(), "model": model, "mode": "online",
                        "actions": actions}
            messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
            for c in calls:
                name = c["function"]["name"]
                try:
                    args = json.loads(c["function"].get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                result = run_tool(svc, user, name, args)
                actions.append({"tool": name, "args": args})
                messages.append({"role": "tool", "tool_call_id": c.get("id", name), "name": name,
                                 "content": json.dumps(result, default=float)[:12000]})
        return {"answer": "I needed too many steps for that. Please ask a narrower question.",
                "model": model, "mode": "online", "actions": actions}
    except LLMUnavailable as e:
        ans = offline_answer(svc, user, question, machine_id)
        ans["note"] = f"AI model unavailable ({e}); answered by the offline assistant."
        return ans


# ---------------------------------------------------------------------------- tools
def run_tool(svc, user: dict, name: str, args: dict):
    spec = next((t for t in TOOLS if t[0] == name), None)
    if spec is None:
        return {"error": f"unknown tool {name}"}
    if spec[3] == "admin" and user["role"] != "admin":
        return {"error": "This needs a Plant Manager sign-in."}
    try:
        return _TOOL_IMPL[name](svc, user, **{k: v for k, v in args.items() if v is not None})
    except KeyError as e:
        return {"error": f"unknown machine or item {e}"}
    except (ValueError, TypeError) as e:
        return {"error": str(e)}


def _mid(x: str) -> str:
    m = re.search(r"(\d+)", str(x))
    if not m:
        raise ValueError(f"bad machine id {x}")
    return f"ETCH-{int(m.group(1)):02d}"


def _t_fleet(svc, user):
    return svc.fleet_brief(user)


def _t_machine(svc, user, machine_id):
    return svc.machine_details(_mid(machine_id), user)


def _t_sensor_value(svc, user, machine_id, sensor, hours_ago=0):
    return svc.sensor_value(_mid(machine_id), sensor, float(hours_ago))


def _t_sensor_hist(svc, user, machine_id, sensor, hours=24):
    return svc.sensor_history_stats(_mid(machine_id), sensor, int(hours))


def _t_alerts(svc, user, include_resolved=False):
    return svc.alerts.list(include_closed=bool(include_resolved), limit=20)


def _t_prev(svc, user, machine_id):
    return svc.preventive(_mid(machine_id), user)


def _t_schedule(svc, user, machine_id, component=None, kind="repair", action_id=None, priority=None,
                start_in_hours=0):
    wo = svc.schedule_work(_mid(machine_id), component=component, kind=kind, action_id=action_id,
                           priority=priority, start_in_hours=float(start_in_hours),
                           user=user, source="chatbot")
    d = wo.to_dict()
    if user["role"] != "admin":
        d.pop("est_cost", None)
    return d


def _t_wos(svc, user, active_only=True):
    return svc.work_orders(user, active_only=bool(active_only))[:20]


def _t_techs(svc, user):
    return svc.dispatcher.list_techs(svc.sim.hour)


def _t_kpis(svc, user):
    return svc.kpis(user)


def _t_model(svc, user):
    return svc.model_info()


def _t_dataset(svc, user, dataset="all"):
    return svc.dataset_info(dataset)


def _t_protect_log(svc, user, machine_id=None):
    mid = _mid(machine_id) if machine_id else None
    return {"global_enabled": svc.mitigation.global_enabled,
            "machine": svc.mitigation.snapshot(mid) if mid else None,
            "log": [e for e in svc.mitigation.log if mid is None or e["machine_id"] == mid][:15]}


def _t_cost(svc, user, machine_id, component=None, shutdown_in_hours=72):
    return svc.cost_estimate(_mid(machine_id), component, float(shutdown_in_hours))


def _t_plan(svc, user, shutdown_in_hours=72, technicians=1):
    p = svc.plan(float(shutdown_in_hours), int(technicians))
    return {k: p[k] for k in ("decisions", "expected_cost_plan", "expected_cost_run_to_failure", "expected_saving")}


def _t_set_protect(svc, user, enabled, machine_id=None):
    svc.set_protection(bool(enabled), _mid(machine_id) if machine_id else None, user)
    return {"ok": True, "global_enabled": svc.mitigation.global_enabled}


_TOOL_IMPL = {
    "get_fleet_status": _t_fleet, "get_machine_details": _t_machine, "get_sensor_value": _t_sensor_value,
    "get_sensor_history": _t_sensor_hist, "list_alerts": _t_alerts, "get_preventive_plan": _t_prev,
    "schedule_work": _t_schedule, "list_work_orders": _t_wos, "list_technicians": _t_techs,
    "get_kpis": _t_kpis, "get_model_info": _t_model, "get_dataset_info": _t_dataset,
    "get_auto_protection_log": _t_protect_log, "estimate_repair_cost": _t_cost,
    "get_maintenance_plan": _t_plan, "set_auto_protection": _t_set_protect,
}

# ---------------------------------------------------------------------------- offline assistant
_SENSOR_WORDS = {"reflected": "reflected_power", "dc bias": "dc_bias", "bias": "dc_bias", "oes": "oes_intensity",
                 "emission": "oes_intensity", "foreline": "foreline_pressure", "throttle": "throttle_valve",
                 "pump temp": "pump_temp", "pump temperature": "pump_temp", "coolant flow": "coolant_flow",
                 "coolant temp": "coolant_temp", "coolant temperature": "coolant_temp", "chiller temp": "coolant_temp",
                 "helium": "he_pressure", "he pressure": "he_pressure",
                 "temp": "temperature", "temperature": "temperature", "pressure": "pressure",
                 "vibration": "vibration", "vib": "vibration", "rf": "rf_power", "rf power": "rf_power",
                 "power": "rf_power", "gas": "gas_flow", "gas flow": "gas_flow", "flow": "gas_flow",
                 "current": "current", "amps": "current"}
_COMP_WORDS = {"pump": "pump", "vacuum": "pump", "rf": "rf_generator", "generator": "rf_generator",
               "chiller": "chiller", "cool": "chiller"}


def _find_machine(text, default=None):
    m = re.search(r"(?:etch|machine|tool|m)\s*-?\s*(\d{1,2})\b", text, re.I)
    return f"ETCH-{int(m.group(1)):02d}" if m else default


def _find_sensor(text):
    t = text.lower()
    for w in sorted(_SENSOR_WORDS, key=len, reverse=True):
        if re.search(rf"\b{re.escape(w)}", t):
            if w == "current" and re.search(r"\bcurrent(ly)?\s+(temp|pressure|vib|rf|gas|value|reading|status)", t):
                continue
            return _SENSOR_WORDS[w]
    return None


def offline_answer(svc, user, question: str, machine_id: str | None = None) -> dict:
    q = question.lower()
    mid = _find_machine(question, machine_id)
    ago = re.search(r"(\d+(?:\.\d+)?)\s*(?:h|hr|hrs|hour|hours)\s*ago", q)
    sensor = _find_sensor(q)
    comp = next((c for w, c in _COMP_WORDS.items() if w in q and ("repair" in q or "cost" in q
                                                                 or "schedule" in q or "replace" in q)), None)
    acts = []

    def out(text):
        return {"answer": text, "model": "offline assistant", "mode": "offline", "actions": acts}

    if re.search(r"\b(schedule|book|order|dispatch|send)\b.*\b(repair|maintenance|technician|service|work)", q) \
            or re.search(r"\b(repair|service)\b.*\b(etch|machine|tool)", q) and "cost" not in q:
        if not mid:
            return out("Which machine should I schedule work for? For example: 'schedule repair for ETCH-03'.")
        kind = "preventive" if "prevent" in q or "maintenance" in q else "repair"
        wo = svc.schedule_work(mid, component=comp, kind=kind, user=user, source="chatbot")
        acts.append({"tool": "schedule_work", "args": {"machine_id": mid}})
        who = f"assigned to {wo.technician_name} ({wo.dispatch_reason})" if wo.technician_name else \
            "queued until a qualified technician is free"
        when = f"arriving around h{wo.eta_hour:.0f}" if wo.eta_hour is not None else ""
        cost = f" Estimated cost {inr(wo.est_cost)}." if user["role"] == "admin" else ""
        return out(f"Work order {wo.id} created: {wo.title} on {mid} ({wo.to_dict()['priority_label']}), "
                   f"{who} {when}.{cost}")
    if not mid and re.search(r"\b(first|riskiest|worst|most at risk|attention|priorit)", q):
        live = [m for m in svc.fleet_brief(user)["machines"] if m["status"] != "down"]
        if live:
            mid = max(live, key=lambda m: m["risk"])["machine_id"]
    if "cost" in q or "how much" in q:
        if user["role"] != "admin":
            return out("Repair costs are visible to the Plant Manager only.")
        if not mid:
            return out("Which machine? For example: 'cost to repair ETCH-03'.")
        c = svc.cost_estimate(mid, comp, 72)
        return out(f"{mid} {c['component_label']}: repair now ≈ {inr(c['cost_fix_now'])}; wait for the planned "
                   f"shutdown (72 h) ≈ {inr(c['expected_cost_wait'])} expected ({c['p_fail_before_shutdown']:.0%} "
                   f"chance it fails first); run to failure ≈ {inr(c['cost_run_to_failure'])}. "
                   f"Recommendation: {c['recommendation']}.")
    if sensor and mid:
        v = svc.sensor_value(mid, sensor, float(ago.group(1)) if ago else 0.0)
        if "error" in v:
            return out(v["error"])
        when = "latest" if not ago else f"{ago.group(1)} h ago (h{v['hour']})"
        val = "missing (sensor dropout)" if v["value"] is None else f"{v['value']:.2f} {v['unit']}"
        return out(f"{mid} {sensor.replace('_', ' ')} {when}: {val} (setpoint {v['setpoint']:.2f} {v['unit']}).")
    if "alert" in q or "alarm" in q or "hazard" in q:
        al = svc.alerts.list()[:6]
        if not al:
            return out("No active alerts.")
        return out("Active alerts:\n" + "\n".join(f"- [{a['severity'].upper()}] {a['machine_id'] or 'Fleet'}: "
                                                  f"{a['title']} - {a['message']}" for a in al))
    if "technician" in q or "who is" in q:
        ts = svc.dispatcher.list_techs(svc.sim.hour)
        return out("Technicians:\n" + "\n".join(f"- {t['name']} ({', '.join(t['skills'])}, {t['shift']} shift): "
                                                f"{t['display_status']}" for t in ts))
    if "work order" in q or "job" in q:
        wos = svc.work_orders(user, active_only=True)[:8]
        if not wos:
            return out("No open work orders.")
        return out("Open work orders:\n" + "\n".join(f"- {w['id']} {w['machine_id']} {w['title']}: {w['status']}"
                                                    f" ({w['technician_name'] or 'unassigned'})" for w in wos))
    if "plan" in q and user["role"] == "admin":
        p = svc.plan(72, 1)
        if not p["decisions"]:
            return out("No machine is at meaningful risk before the next shutdown.")
        def what(d):
            if d["action"] != "fix_now":
                return "wait for shutdown"
            return "repair now" if not d["start_in_hours"] else f"repair in {d['start_in_hours']:.0f} h"

        lines = [f"- {d['machine_id']} {d['component_label']}: {what(d)}" for d in p["decisions"]]
        return out(f"Plan (72 h to shutdown, 1 technician), expected saving {inr(p['expected_saving'])}:\n"
                   + "\n".join(lines))
    if mid:
        d = svc.machine_details(mid, user)
        rs = "; ".join(r["text"] for r in d["reasons"]) or "no strong warning signs"
        return out(f"{mid} is {d['status']}: {d['risk']:.0%} failure risk in 24 h ({d['risk_level']}), likely part "
                   f"{d['component']['label']}, remaining life ≈ {d['rul']['median']:.0f} h "
                   f"({d['rul']['lo']:.0f}-{d['rul']['hi']:.0f} h). Reasons: {rs}.")
    fb = svc.fleet_brief(user)
    top = sorted(fb["machines"], key=lambda m: -m["risk"])[:3]
    return out(f"Fleet at h{fb['hour']}: " + ", ".join(f"{m['machine_id']} {m['risk']:.0%} ({m['component']})"
                                                   for m in top)
               + f". Active alerts: {fb['alerts']['critical']} critical, {fb['alerts']['warning']} warning. "
               "Ask me e.g. 'temperature of ETCH-03 10 hours ago', 'schedule repair for ETCH-05', "
               "'cost to repair ETCH-02'.")


def llm_status() -> dict:
    return {"configured": bool(settings.openrouter_keys), "models": settings.openrouter_models, **POOL.status()}


_ = (SENSOR_UNITS, COMPONENT_LABELS)  # re-exported for callers
