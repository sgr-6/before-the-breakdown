"""Maintenance planner: fix now vs wait for the next planned shutdown.

Every worn part has to be replaced eventually. The question is *when*:
  * fix now (or in a slot before the shutdown): planned repair, costs extra downtime + part
  * wait for the planned shutdown: downtime is already scheduled, so only the part,
    but if the part fails first we pay the unplanned-failure cost
  * run to failure (baseline): the part fails unplanned

OR-Tools CP-SAT assigns each at-risk machine to a repair slot (or to the shutdown)
with limited technicians per slot, minimising total expected cost.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field

from ortools.sat.python import cp_model

from pdm.models.inference import fail_prob_within
from pdm.money import inr

PART_COSTS = {
    "pump": 850_000.0,
    "rf_generator": 1_800_000.0,
    "chiller": 900_000.0,
}
DEFAULT_PART_COST = 1_200_000.0


@dataclass
class Costs:
    downtime_per_hour: float = 1_200_000.0  # lost wafer output of one etch tool, ₹/h
    unplanned_hours: float = 12.0  # diagnose + get parts + requalify after a surprise failure
    scrap_cost: float = 3_500_000.0  # wafers in the chamber when it fails
    planned_hours: float = 4.0  # planned swap, parts staged
    part_costs: dict[str, float] = field(default_factory=lambda: dict(PART_COSTS))
    fallback_part_cost: float = DEFAULT_PART_COST

    def part_cost_for(self, component: str | None = None) -> float:
        return self.part_costs.get(component or "", self.fallback_part_cost)

    def unplanned_for(self, part_cost: float) -> float:
        return self.unplanned_hours * self.downtime_per_hour + self.scrap_cost + part_cost

    def planned_now_for(self, part_cost: float) -> float:
        return self.planned_hours * self.downtime_per_hour + part_cost

    @property
    def unplanned(self) -> float:
        return self.unplanned_for(self.fallback_part_cost)

    @property
    def planned_now(self) -> float:
        return self.planned_now_for(self.fallback_part_cost)

    @property
    def at_shutdown(self) -> float:
        return self.fallback_part_cost


def plan(scores: list[dict], shutdown_in_hours: float = 72.0, technicians: int = 1,
         slot_hours: int = 6, min_risk: float = 0.1, costs: Costs | None = None) -> dict:
    """Return per-machine decisions, schedule and cost comparison."""
    costs = costs or Costs()
    cand = [s for s in scores if fail_prob_within(s, shutdown_in_hours) >= min_risk]
    slots = list(range(0, int(shutdown_in_hours), slot_hours))  # repair start times (h from now)

    m = cp_model.CpModel()
    x, wait, cost_terms = {}, {}, []
    exp_cost = {}
    for s in cand:
        mid = s["machine_id"]
        part_cost = costs.part_cost_for(s["component"]["name"])
        unplanned = costs.unplanned_for(part_cost)
        planned_now = costs.planned_now_for(part_cost)
        for t in slots:
            # Risk of failing before the technician gets to it, then planned cost.
            pf = fail_prob_within(s, t) if t > 0 else 0.0
            c = pf * unplanned + (1 - pf) * planned_now
            x[mid, t] = m.NewBoolVar(f"x_{mid}_{t}")
            exp_cost[mid, t] = c
            cost_terms.append(int(c) * x[mid, t])
        pw = fail_prob_within(s, shutdown_in_hours)
        cw = pw * unplanned + (1 - pw) * part_cost
        wait[mid] = m.NewBoolVar(f"wait_{mid}")
        exp_cost[mid, "wait"] = cw
        cost_terms.append(int(cw) * wait[mid])
        m.AddExactlyOne([x[mid, t] for t in slots] + [wait[mid]])
    for t in slots:
        m.Add(sum(x[s["machine_id"], t] for s in cand) <= technicians)
    m.Minimize(sum(cost_terms))

    decisions = []
    if cand:
        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = 2.0
        solver.parameters.num_workers = 4
        status = solver.Solve(m)
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            raise RuntimeError("planner found no solution")
        for s in cand:
            mid = s["machine_id"]
            pw = fail_prob_within(s, shutdown_in_hours)
            chosen = next((t for t in slots if solver.Value(x[mid, t])), None)
            key = chosen if chosen is not None else "wait"
            run_to_failure = costs.unplanned_for(costs.part_cost_for(s["component"]["name"]))
            decisions.append({
                "machine_id": mid,
                "component": s["component"]["name"],
                "component_label": s["component"]["label"],
                "risk_24h": s["risk"],
                "p_fail_before_shutdown": pw,
                "action": "fix_now" if chosen is not None else "wait_for_shutdown",
                "start_in_hours": chosen,
                "expected_cost": exp_cost[mid, key],
                "cost_if_wait": exp_cost[mid, "wait"],
                "cost_if_fix_now": exp_cost[mid, slots[0]],
                "run_to_failure_cost": run_to_failure,
                "why": _why(chosen, pw, exp_cost[mid, slots[0]], exp_cost[mid, "wait"], shutdown_in_hours),
            })
    decisions.sort(key=lambda d: (d["action"] != "fix_now", d["start_in_hours"] or 0, -d["risk_24h"]))
    plan_cost = sum(d["expected_cost"] for d in decisions)
    rtf = sum(d["run_to_failure_cost"] for d in decisions)
    return {
        "shutdown_in_hours": shutdown_in_hours, "technicians": technicians, "slot_hours": slot_hours,
        "currency": "INR",
        "costs": {**asdict(costs), "unplanned": costs.unplanned, "planned_now": costs.planned_now,
                  "at_shutdown": costs.at_shutdown},
        "decisions": decisions,
        "expected_cost_plan": plan_cost,
        "expected_cost_run_to_failure": rtf,
        "expected_saving": rtf - plan_cost,
        "note": "All costs are in Indian rupees. Compared with letting the listed parts run until they "
                f"break. Healthy machines (P(fail before shutdown) < {min_risk:.0%}) are left for routine "
                "maintenance.",
    }


def _why(chosen, pw, c_now, c_wait, H) -> str:
    if chosen is None:
        return (f"{pw:.0%} chance of failing in the next {H:.0f} h; waiting for the planned shutdown "
                f"costs {inr(c_wait)} expected vs {inr(c_now)} to stop now.")
    when = "now" if chosen == 0 else f"in {chosen} h (technician busy before that)"
    return (f"{pw:.0%} chance of failing before the shutdown; expected cost of waiting {inr(c_wait)} "
            f"vs {inr(c_now)} for a planned repair, so repair {when}.")
