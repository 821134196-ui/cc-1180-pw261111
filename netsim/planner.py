"""规划器:发现交叠窗口、找出可延后的任务、评估候选计划、对比策略。

工作流程:
  1. detect_overlaps:找出所有交叠的升级窗口对;
  2. candidate_schedules:对每个交叠对,若其中任务可延后且不超过其
     最晚开始时间,生成一个"延后该任务"的候选计划;
  3. evaluate:对每个(策略 x 计划)组合跑一遍仿真,按
     (丢失流数, 丢失带宽, 超配时长, 迁移量) 字典序选出最优计划。
"""
from __future__ import annotations

from typing import Dict, List, Tuple

from .metrics import summarize
from .model import Flow, Topology, UpgradeTask
from .sim import Simulation

STRATEGIES = {
    "reserved": {"reserve": 0.15, "desc": "预留回退空间(新准入限用 85%)"},
    "reactive": {"reserve": 0.0, "desc": "事后重新规划(准入可用满 100%)"},
}

SWEEP_RESERVES = (0.0, 0.05, 0.1, 0.15, 0.2, 0.25)


def detect_overlaps(tasks: List[UpgradeTask]) -> List[Tuple[UpgradeTask, UpgradeTask]]:
    pairs = []
    for i in range(len(tasks)):
        for j in range(i + 1, len(tasks)):
            a, b = tasks[i], tasks[j]
            if a.start < b.end and b.start < a.end:
                pairs.append((a, b))
    return pairs


def candidate_schedules(tasks: List[UpgradeTask]) -> List[Tuple[str, List[UpgradeTask]]]:
    """返回 [(计划名, 任务列表)]。第一个永远是原计划。"""
    plans: List[Tuple[str, List[UpgradeTask]]] = [("原计划(窗口交叠)", list(tasks))]
    for a, b in detect_overlaps(tasks):
        for first, second in ((a, b), (b, a)):
            if not second.deferrable:
                continue
            new_start = first.end  # 紧接另一个窗口结束之后
            if new_start > second.latest_start:
                continue
            shifted = second.shifted(new_start, new_id=f"{second.id}'")
            plan = [shifted if t.id == second.id else t for t in tasks]
            plans.append((
                f"延后 {second.id}({second.device}) 至 [{new_start}, "
                f"{new_start + second.duration})", plan))
    return plans


def run_one(topo: Topology, flows: List[Flow], tasks: List[UpgradeTask],
            reserve: float, label: str) -> dict:
    sim = Simulation(topo, flows, tasks, reserve=reserve, label=label).run()
    result = summarize(sim)
    result["sim"] = sim  # 供报告渲染时间线等细节
    return result


def _rank_key(r: dict) -> tuple:
    return (r["flows_lost"], r["flows_lost_bw"], r["oversub_ticks"],
            r["migration_bw_total"])


def evaluate(topo: Topology, flows: List[Flow],
             tasks: List[UpgradeTask]) -> dict:
    """评估所有 策略 x 计划 组合,并为每个策略选出最优计划。"""
    plans = candidate_schedules(tasks)
    runs: Dict[str, Dict[str, dict]] = {}   # strategy -> plan_name -> result
    for sname, scfg in STRATEGIES.items():
        runs[sname] = {}
        for pname, ptasks in plans:
            label = f"{sname} | {pname}"
            runs[sname][pname] = run_one(topo, flows, ptasks,
                                         reserve=scfg["reserve"], label=label)

    chosen: Dict[str, str] = {}
    for sname, per_plan in runs.items():
        chosen[sname] = min(per_plan.items(), key=lambda kv: _rank_key(kv[1]))[0]

    # 预留比例扫描:在同一批候选计划上,展示 预留 vs 重规划 的权衡曲线
    sweep: Dict[str, List[dict]] = {}
    for pname, ptasks in plans:
        rows = []
        for r in SWEEP_RESERVES:
            rows.append(run_one(topo, flows, ptasks, reserve=r,
                                label=f"reserve={r:.2f} | {pname}"))
        sweep[pname] = rows

    return {
        "plans": [p for p, _ in plans],
        "overlaps": [(a.id, b.id, max(a.start, b.start), min(a.end, b.end))
                     for a, b in detect_overlaps(tasks)],
        "runs": runs,
        "chosen": chosen,
        "sweep": sweep,
        "strategies": {k: v["desc"] for k, v in STRATEGIES.items()},
    }
