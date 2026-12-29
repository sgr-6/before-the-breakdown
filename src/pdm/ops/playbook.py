"""Preventive measures and solutions, given BEFORE a part fails.

For each wearing part: what usually causes the symptoms, what to do at each stage
(early warning vs urgent), safety notes and parts. Each action has a duration, a
cost and an effect on the simulated part:
  restore  fraction of the part's lifetime given back (cleaning, lubrication, re-tuning)
  replace  full replacement (health back to 100 %)
Stages are chosen from the model's output:
  watch    risk low but trend/anomaly unusual          -> inspection
  early    risk medium or RUL < 120 h                   -> preventive maintenance
  urgent   risk high (24 h failure warning) or RUL < 24 h -> protect + replace
"""

from __future__ import annotations

PLAYBOOK = {
    "pump": {
        "label": "Vacuum pump",
        "symptoms": "Chamber pressure creeping up, pump vibration and current draw rising.",
        "root_causes": [
            "Bearing wear (vibration grows, especially at high RPM)",
            "Process by-product deposits in the pump / foreline (pressure creep)",
            "Degraded pump oil or purge-gas flow",
            "Loose mounts amplifying vibration",
        ],
        "actions": [
            {"id": "pump_inspect", "stage": "watch", "title": "Vibration spectrum check on pump bearings",
             "detail": "Record vibration spectrum; compare bearing frequencies with baseline.",
             "duration_h": 1, "cost": 15000, "stops_tool": False, "restore": 0.0},
            {"id": "pump_oil", "stage": "early", "title": "Change pump oil and verify purge-gas flow",
             "detail": "Drain and refill oil, replace oil filter, confirm N2 purge flow within spec.",
             "duration_h": 2, "cost": 45000, "stops_tool": True, "restore": 0.25},
            {"id": "pump_foreline", "stage": "early", "title": "Clean foreline and exhaust deposits",
             "detail": "Remove by-product build-up that raises base pressure; leak-check after.",
             "duration_h": 3, "cost": 85000, "stops_tool": True, "restore": 0.2},
            {"id": "pump_replace", "stage": "urgent", "title": "Swap vacuum pump with a rebuilt spare",
             "detail": "Hot-swap with spare pump; pump-down and leak-check; return failed unit for rebuild.",
             "duration_h": 4, "cost": 850000, "stops_tool": True, "replace": True},
        ],
        "safety": ["Lock-out / tag-out before opening the pump enclosure",
                   "Pump oil and by-products may be toxic: gloves and goggles",
                   "Let the pump cool down before touching the housing"],
        "parts": ["Rebuilt dry pump (spare)", "Pump oil + filter", "Foreline seals / O-rings"],
    },
    "rf_generator": {
        "label": "RF generator",
        "symptoms": "Delivered RF power dropping, current draw and chamber temperature rising.",
        "root_causes": [
            "Match network drifting out of tune (high reflected power)",
            "Overheating from clogged cooling fans / filters",
            "Worn RF cable or connector (arcing, heating)",
            "Ageing power amplifier stage",
        ],
        "actions": [
            {"id": "rf_inspect", "stage": "watch", "title": "Check reflected power and match tuning",
             "detail": "Log forward / reflected power over a recipe; re-tune match network if reflected > spec.",
             "duration_h": 1, "cost": 12000, "stops_tool": False, "restore": 0.0},
            {"id": "rf_cooling", "stage": "early", "title": "Clean generator cooling fans and filters",
             "detail": "Replace air filters, verify fan speed and coolant to the generator.",
             "duration_h": 1, "cost": 25000, "stops_tool": True, "restore": 0.2},
            {"id": "rf_cables", "stage": "early", "title": "Inspect RF cables / connectors and recalibrate",
             "detail": "Check for discolouration or arcing, torque connectors, recalibrate power sensor.",
             "duration_h": 2, "cost": 75000, "stops_tool": True, "restore": 0.25},
            {"id": "rf_replace", "stage": "urgent", "title": "Replace RF generator module",
             "detail": "Swap generator, run power calibration and a qualification wafer.",
             "duration_h": 3, "cost": 1800000, "stops_tool": True, "replace": True},
        ],
        "safety": ["High voltage: lock-out / tag-out and verify zero energy",
                   "RF burns: never open the generator while RF is on",
                   "Wait for capacitors to discharge"],
        "parts": ["RF generator module (spare)", "Air filters", "RF connectors / cable"],
    },
    "chiller": {
        "label": "Chiller",
        "symptoms": "Chamber temperature rising above setpoint, gas-flow control less stable.",
        "root_causes": [
            "Low coolant level or a slow leak",
            "Fouled heat exchanger / condenser fins",
            "Weak circulation pump (low coolant flow)",
            "Chiller setpoint or control-loop drift",
        ],
        "actions": [
            {"id": "chiller_inspect", "stage": "watch", "title": "Check coolant level, flow and setpoint",
             "detail": "Verify coolant level, flow rate and supply/return temperatures against spec.",
             "duration_h": 1, "cost": 8000, "stops_tool": False, "restore": 0.0},
            {"id": "chiller_clean", "stage": "early", "title": "Clean heat exchanger and condenser fins",
             "detail": "Remove dust / scale, check fan; restores cooling capacity.",
             "duration_h": 2, "cost": 35000, "stops_tool": True, "restore": 0.25},
            {"id": "chiller_coolant", "stage": "early", "title": "Top up coolant and fix leaks at fittings",
             "detail": "Pressure-test lines, replace leaking fittings / O-rings, refill coolant.",
             "duration_h": 2, "cost": 45000, "stops_tool": True, "restore": 0.2},
            {"id": "chiller_replace", "stage": "urgent", "title": "Replace chiller circulation pump / unit",
             "detail": "Swap the failing circulation pump or the chiller unit; bleed air; verify flow.",
             "duration_h": 3, "cost": 900000, "stops_tool": True, "replace": True},
        ],
        "safety": ["Coolant may be hot or under pressure: depressurise first",
                   "Spill kit ready (glycol coolant)",
                   "Lock-out / tag-out the chiller power"],
        "parts": ["Circulation pump (spare)", "Coolant", "Fittings / O-rings"],
    },
}

SENSOR_HINTS = {
    "temperature": "Chamber temperature is drifting: check chiller coolant level / flow first, then heater control.",
    "pressure": "Chamber pressure is creeping: check pump and foreline for deposits or leaks.",
    "vibration": "Vibration is rising: inspect pump bearings and mounts before it damages the pump.",
    "rf_power": "RF power is dropping: check match tuning, reflected power and RF cabling.",
    "gas_flow": "Gas flow is unstable: check MFC calibration and chiller-related temperature effects.",
    "current": "Current draw is rising: a motor or generator is working harder; find which one.",
    "reflected_power": "Reflected RF power is rising: the match network or RF cable is degrading.",
    "dc_bias": "Wafer DC bias is drifting: RF delivery to the plasma is changing (generator / match).",
    "oes_intensity": "Plasma emission is weakening: less power reaches the plasma; check RF chain and window.",
    "foreline_pressure": "Foreline pressure is rising: the dry pump is losing capacity or the line is clogging.",
    "throttle_valve": "Throttle valve opens wider to hold pressure: the pump is getting weaker.",
    "pump_temp": "Pump body is heating up: bearing wear or poor cooling water flow.",
    "coolant_flow": "Coolant flow is dropping: filter, leak or circulation pump in the chiller.",
    "coolant_temp": "Chiller supply temperature is rising: refrigeration capacity is dropping.",
    "he_pressure": "Backside helium pressure is changing: wafer cooling / chuck sealing is degrading.",
}

ACTIONS_BY_ID = {a["id"]: (comp, a) for comp, p in PLAYBOOK.items() for a in p["actions"]}


def stage_for(score: dict) -> str:
    rul = score["rul"]["median"]
    if score["risk_level"] == "high" or rul < 24:
        return "urgent"
    if score["risk_level"] == "medium" or rul < 120:
        return "early"
    if score.get("anomaly", 0) > 0.95 or score.get("mspc", 0) > 0.99:
        return "watch"
    return "none"


def recommend(score: dict) -> dict:
    """Preventive plan for one machine from its live model output."""
    comp = score["component"]["name"]
    stage = stage_for(score)
    p = PLAYBOOK[comp]
    order = {"watch": ["watch"], "early": ["early", "watch"], "urgent": ["urgent", "early"]}.get(stage, [])
    actions = [a for st in order for a in p["actions"] if a["stage"] == st]
    hints = []
    for r in score.get("reasons", []):
        h = SENSOR_HINTS.get(r.get("sensor"))
        if h and h not in hints:
            hints.append(h)
    rul = score["rul"]
    deadline = None
    if stage in ("early", "urgent"):
        deadline = max(0.0, rul["lo"])  # act before the optimistic end of the 80 % range is reached
    return {
        "machine_id": score["machine_id"], "component": comp, "component_label": p["label"],
        "stage": stage, "act_within_hours": deadline,
        "summary": _summary(stage, p["label"], deadline),
        "symptoms": p["symptoms"], "root_causes": p["root_causes"], "hints": hints,
        "actions": actions, "safety": p["safety"], "parts": p["parts"],
    }


def _summary(stage, label, deadline):
    if stage == "urgent":
        return (f"Failure likely within 24 h. Protect the tool now (safe idle / hold lot) and replace the "
                f"{label.lower()} at the earliest slot.")
    if stage == "early":
        return (f"Early wear on the {label.lower()}. Do preventive maintenance within "
                f"{deadline:.0f} h to avoid an unplanned breakdown.")
    if stage == "watch":
        return f"Unusual behaviour. Inspect the {label.lower()} at the next convenient stop."
    return "No preventive action needed now. Keep routine maintenance."
