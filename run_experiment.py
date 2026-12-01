#!/usr/bin/env python3
"""实验入口:跑两种策略 x 所有候选升级计划,输出对比报告。

用法:
    python3 run_experiment.py [--out out]
"""
from __future__ import annotations

import argparse
import os

from netsim.planner import evaluate
from netsim.report import render_json, render_markdown
from netsim.scenario import (build_flow_trace, build_topology,
                             build_upgrade_tasks, scenario_summary)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="out", help="报告输出目录")
    args = ap.parse_args()

    topo = build_topology()
    flows = build_flow_trace()
    tasks = build_upgrade_tasks()
    scenario = scenario_summary(topo, flows, tasks)

    ev = evaluate(topo, flows, tasks)

    os.makedirs(args.out, exist_ok=True)
    md = render_markdown(ev, scenario)
    js = render_json(ev, scenario)
    with open(os.path.join(args.out, "report.md"), "w", encoding="utf-8") as f:
        f.write(md)
    with open(os.path.join(args.out, "report.json"), "w", encoding="utf-8") as f:
        f.write(js)

    # 终端简报
    print("== 窗口交叠 ==")
    for a, b, s, e in ev["overlaps"]:
        print(f"  {a} × {b}: [{s}, {e})")
    print("\n== 各策略选定计划 ==")
    for s, p in ev["chosen"].items():
        r = ev["runs"][s][p]
        print(f"  [{s}] {p}")
        print(f"    丢失流 {r['flows_lost']}  超配 {r['oversub_ticks']} tick  "
              f"迁移 {r['migrations_total']} 次/{r['migration_bw_total']:.0f} Mbps  "
              f"平均可转发率 {r['forwardable_ratio_mean']:.1%}")
    print(f"\n报告已写入 {args.out}/report.md 与 {args.out}/report.json")


if __name__ == "__main__":
    main()
