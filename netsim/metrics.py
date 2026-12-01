"""指标聚合:超配时段、迁移量、可转发率、丢流与延后统计。"""
from __future__ import annotations

from collections import defaultdict
from typing import Dict, List

from .sim import Simulation


def _merge_periods(ticks: List[int]) -> List[tuple]:
    """把离散的超配 tick 合并成 [start, end) 时段。"""
    if not ticks:
        return []
    ticks = sorted(ticks)
    periods = []
    s = p = ticks[0]
    for t in ticks[1:]:
        if t == p + 1:
            p = t
        else:
            periods.append((s, p + 1))
            s = p = t
    periods.append((s, p + 1))
    return periods


def summarize(sim: Simulation) -> dict:
    rts = list(sim.rt.values())
    lost = [r for r in rts if r.state == "lost"]
    deferred = [r for r in rts if r.defer_used > 0]
    done = [r for r in rts if r.state == "done"]
    active_end = [r for r in rts if r.state == "active"]

    # ---- 超配时段(全局 + 按资源)----
    any_oversub = [s["tick"] for s in sim.samples if s["oversubscribed"]]
    global_periods = _merge_periods(any_oversub)

    per_resource_ticks: Dict[str, List[int]] = defaultdict(list)
    per_resource_peak: Dict[str, float] = defaultdict(float)
    for s in sim.samples:
        for res in s["oversubscribed"]:
            per_resource_ticks[res].append(s["tick"])
            if res in sim.topo.links:
                cap = sim.topo.links[res].bw_capacity
                ratio = (s["used_bw"].get(res, 0.0)
                         + s["pending_bw"].get(res, 0.0)) / cap
            else:
                cap = sim.topo.devices[res].table_capacity
                ratio = (s["used_entries"].get(res, 0)
                         + s["pending_entries"].get(res, 0)) / max(cap, 1)
            per_resource_peak[res] = max(per_resource_peak[res], ratio)

    resource_periods = []
    for res, ticks in sorted(per_resource_ticks.items()):
        for (a, b) in _merge_periods(ticks):
            resource_periods.append({
                "resource": res, "start": a, "end": b,
                "peak_ratio": round(per_resource_peak[res], 3),
            })
    resource_periods.sort(key=lambda p: (p["start"], p["resource"]))

    # ---- 迁移量 ----
    mig_by_reason: Dict[str, dict] = defaultdict(lambda: {"count": 0, "bw": 0.0})
    for m in sim.migrations:
        mig_by_reason[m.reason]["count"] += 1
        mig_by_reason[m.reason]["bw"] += m.bw
    total_mig_bw = sum(m.bw for m in sim.migrations)

    # ---- 可转发性 ----
    demand_ticks = [s for s in sim.samples if s["active"] + s["waiting"] > 0]
    fwd_ratio_ticks = [
        s["active"] / (s["active"] + s["waiting"]) for s in demand_ticks
    ]
    fwd_bw = sum(s["forwardable_bw"] for s in sim.samples)
    dem_bw = sum(s["demand_bw"] for s in sim.samples)
    fwd_pkts = sum(s["fwd_pkts"] for s in sim.samples)
    drop_pkts = sum(s["drop_pkts"] for s in sim.samples)

    lost_by_reason: Dict[str, int] = defaultdict(int)
    lost_by_priority: Dict[int, int] = defaultdict(int)
    for r in lost:
        lost_by_reason[r.lost_reason or "?"] += 1
        lost_by_priority[r.flow.priority] += 1

    return {
        "label": sim.label,
        "reserve": sim.reserve,
        "horizon": sim.horizon,
        "flows_total": len(rts),
        "flows_done": len(done),
        "flows_active_at_end": len(active_end),
        "flows_lost": len(lost),
        "flows_lost_bw": round(sum(r.flow.bw for r in lost), 1),
        "lost_by_reason": dict(lost_by_reason),
        "lost_by_priority": {str(k): v for k, v in sorted(lost_by_priority.items())},
        "flows_deferred": len(deferred),
        "defer_ticks_total": sum(r.defer_used for r in deferred),
        "defer_ticks_max": max((r.defer_used for r in deferred), default=0),
        "migrations_total": len(sim.migrations),
        "migration_bw_total": round(total_mig_bw, 1),
        "migrations_by_reason": {k: {"count": v["count"], "bw": round(v["bw"], 1)}
                                 for k, v in mig_by_reason.items()},
        "oversub_ticks": len(any_oversub),
        "oversub_periods": [{"start": a, "end": b} for a, b in global_periods],
        "oversub_by_resource": resource_periods,
        "forwardable_ratio_mean": (round(sum(fwd_ratio_ticks) / len(fwd_ratio_ticks), 4)
                                   if fwd_ratio_ticks else 1.0),
        "forwardable_ratio_min": (round(min(fwd_ratio_ticks), 4)
                                  if fwd_ratio_ticks else 1.0),
        "goodput_bw_ratio": round(fwd_bw / dem_bw, 4) if dem_bw > 0 else 1.0,
        "packets_forwarded": fwd_pkts,
        "packets_dropped": drop_pkts,
        "packet_loss_ratio": (round(drop_pkts / (fwd_pkts + drop_pkts), 4)
                              if fwd_pkts + drop_pkts > 0 else 0.0),
        "rollbacks": [
            {"tick": r.tick, "device": r.device, "moved_back": r.moved_back,
             "stayed": r.stayed, "forwardable": r.forwardable,
             "waiting": r.waiting}
            for r in sim.rollbacks
        ],
    }
