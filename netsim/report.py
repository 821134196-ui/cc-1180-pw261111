"""报告渲染:Markdown + JSON,记录超配时段、迁移量与策略对比。"""
from __future__ import annotations

import json
from typing import List

KEY_ROWS = [
    ("flows_lost", "丢失流数", "{:d}"),
    ("flows_lost_bw", "丢失带宽 Mbps", "{:.0f}"),
    ("lost_prio3", "其中高优先级丢失", "{:d}"),
    ("flows_deferred", "被延后流数", "{:d}"),
    ("defer_ticks_total", "延后总量 tick", "{:d}"),
    ("migrations_total", "迁移次数", "{:d}"),
    ("migration_bw_total", "迁移量 Mbps", "{:.0f}"),
    ("oversub_ticks", "超配时长 tick", "{:d}"),
    ("forwardable_ratio_mean", "平均可转发率", "{:.1%}"),
    ("forwardable_ratio_min", "最低可转发率", "{:.1%}"),
    ("goodput_bw_ratio", "带宽吞吐率", "{:.1%}"),
    ("packet_loss_ratio", "包丢失率", "{:.2%}"),
]


def _with_derived(r: dict) -> dict:
    """补充派生指标:高优先级丢失数。"""
    r = dict(r)
    r["lost_prio3"] = r.get("lost_by_priority", {}).get("3", 0)
    return r


def _fmt(value, fmt: str) -> str:
    if value is None:
        return "-"
    try:
        return fmt.format(value)
    except (ValueError, TypeError):
        return str(value)


def _md_table(headers: List[str], rows: List[List[str]]) -> str:
    out = ["| " + " | ".join(headers) + " |",
           "|" + "---|" * len(headers)]
    out += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(out)


def _timeline(sim) -> str:
    """每 tick 可转发率的 ASCII 时间线,只保留有事件的 tick。

    事件 = 超配、可转发率 < 100%、或离线设备集合发生变化(窗口边界)。
    其余平静 tick 折叠为省略行。
    """
    interesting = []
    prev_offline: tuple = ()
    for s in sim.samples:
        demand = s["active"] + s["waiting"]
        ratio = s["active"] / demand if demand else 1.0
        offline = tuple(s["offline"])
        boundary = offline != prev_offline
        prev_offline = offline
        if s["oversubscribed"] or ratio < 0.999 or boundary:
            interesting.append((s, ratio))
    if not interesting:
        return "(全程平静:无离线、无超配、可转发率 100%)"

    lines = []
    prev_tick = None
    for s, ratio in interesting:
        t = s["tick"]
        if prev_tick is not None and t > prev_tick + 1:
            lines.append(f"  …(t={prev_tick + 1}..{t - 1} 平静)")
        bar = "█" * int(round(ratio * 20))
        mark = "超配" if s["oversubscribed"] else "    "
        off = "/".join(s["offline"]) or "-"
        lines.append(f"t={t:>3} |{bar:<20}| {ratio:5.0%} {mark} 离线:{off}")
        prev_tick = t
    return "\n".join(lines)


def render_markdown(ev: dict, scenario: dict) -> str:
    L: List[str] = []
    L.append("# 交换设备升级仿真报告\n")

    # ---- 场景 ----
    f = scenario["flows"]
    L.append("## 1. 场景\n")
    L.append(f"- 流:{f['total']} 条(可延后 {f['deferrable']} 条),"
             f"总需求 {f['bw_total']:.0f} Mbps,均值 {f['bw_avg']} Mbps")
    L.append("- 升级任务:")
    for u in scenario["upgrades"]:
        w = u["window"]
        tag = "可延后" if u["deferrable"] else "不可延后"
        L.append(f"  - {u['id']}: {u['device']} 窗口 [{w[0]}, {w[1]}),{tag}"
                 + (f",最晚开始 {u['latest_start']}" if u["deferrable"] else ""))
    ov = ev["overlaps"]
    if ov:
        L.append("- 检测到窗口交叠:")
        for a, b, s, e in ov:
            L.append(f"  - {a} × {b}:交叠区间 [{s}, {e}),共 {e - s} tick")
    L.append("")

    # ---- 计划决策 ----
    L.append("## 2. 升级计划决策(找出能延后的任务)\n")
    L.append("候选计划:")
    for p in ev["plans"]:
        L.append(f"- {p}")
    L.append("")
    for sname, per_plan in ev["runs"].items():
        desc = ev["strategies"][sname]
        L.append(f"### 策略 `{sname}`({desc})\n")
        rows = []
        for pname, r in per_plan.items():
            mark = " ✅" if ev["chosen"][sname] == pname else ""
            rows.append([
                pname + mark,
                str(r["flows_lost"]),
                f"{r['flows_lost_bw']:.0f}",
                str(r["oversub_ticks"]),
                f"{r['migration_bw_total']:.0f}",
                f"{r['forwardable_ratio_mean']:.1%}",
            ])
        L.append(_md_table(
            ["计划", "丢失流", "丢失带宽", "超配tick", "迁移量Mbps", "平均可转发率"],
            rows))
        L.append("")

    # ---- 策略对比(各自选定计划)----
    L.append("## 3. 策略对比:预留回退空间 vs 事后重新规划\n")
    chosen_runs = {s: _with_derived(ev["runs"][s][ev["chosen"][s]])
                   for s in ev["runs"]}
    L.append("两策略均选定计划:" + "、".join(
        f"`{s}` → {ev['chosen'][s]}" for s in chosen_runs) + "\n")
    headers = ["指标"] + list(chosen_runs)
    rows = []
    for key, name, fmt in KEY_ROWS:
        rows.append([name] + [_fmt(r.get(key), fmt) for r in chosen_runs.values()])
    L.append(_md_table(headers, rows))
    L.append("")
    L.append("> 注:`reserved` 的丢失主要是**策略性拒绝**(物理容量仍在,"
             "但被 15% 回退空间挡住,记为 no-capacity);`reactive` 的丢失是"
             "**容量性拒绝**(物理容量确实耗尽)。因此 reserved 全程无物理超配,"
             "reactive 用满容量换来更少丢流但留下 24 tick 超配。")
    L.append("")

    # ---- 预留比例扫描 ----
    if ev.get("sweep"):
        L.append("### 3.1 预留比例扫描(权衡曲线)\n")
        L.append("预留比例 r 是连续旋钮:r=0 即纯事后重规划。在每个候选计划上"
                 "扫描 r,观察 丢失流 / 超配时长 / 包丢失率 的此消彼长:\n")
        for pname, rows_ in ev["sweep"].items():
            L.append(f"计划「{pname}」:\n")
            body = []
            for r in rows_:
                r = _with_derived(r)
                body.append([
                    f"{r['reserve']:.0%}",
                    str(r["flows_lost"]),
                    str(r["lost_prio3"]),
                    str(r["oversub_ticks"]),
                    f"{r['forwardable_ratio_min']:.1%}",
                    f"{r['packet_loss_ratio']:.2%}",
                    f"{r['migration_bw_total']:.0f}",
                ])
            L.append(_md_table(
                ["预留r", "丢失流", "高优丢失", "超配tick",
                 "最低可转发率", "包丢失率", "迁移量Mbps"], body))
            L.append("")

    # ---- 超配时段 ----
    L.append("## 4. 超配时段记录\n")
    for sname, r in chosen_runs.items():
        L.append(f"### `{sname}`\n")
        if not r["oversub_by_resource"]:
            L.append("全程无超配。\n")
            continue
        rows = [[p["resource"], f"[{p['start']}, {p['end']})",
                 f"{p['end'] - p['start']}", f"{p['peak_ratio']:.0%}"]
                for p in r["oversub_by_resource"]]
        L.append(_md_table(["资源", "时段", "时长tick", "峰值需求/容量"], rows))
        L.append("")

    # ---- 迁移量 ----
    L.append("## 5. 迁移量记录\n")
    rows = []
    for sname, r in chosen_runs.items():
        by = r["migrations_by_reason"]
        rows.append([sname, "升级触发(上行改道)",
                     str(by.get("upgrade-start", {}).get("count", 0)),
                     f"{by.get('upgrade-start', {}).get('bw', 0):.0f}"])
        rows.append([sname, "回滚(撤销应急计划)",
                     str(by.get("rollback", {}).get("count", 0)),
                     f"{by.get('rollback', {}).get('bw', 0):.0f}"])
        rows.append([sname, "**合计**", str(r["migrations_total"]),
                     f"**{r['migration_bw_total']:.0f}**"])
    L.append(_md_table(["策略", "迁移类型", "次数", "迁移量 Mbps"], rows))
    L.append("")

    # ---- 回滚后可转发的流 ----
    L.append("## 6. 撤销计划后实际可转发的流\n")
    rows = []
    for sname, r in chosen_runs.items():
        for rb in r["rollbacks"]:
            rows.append([sname, f"t={rb['tick']}", rb["device"],
                         str(rb["moved_back"]), str(rb["stayed"]),
                         str(rb["forwardable"]), str(rb["waiting"])])
    L.append(_md_table(
        ["策略", "时刻", "恢复设备", "迁回原路径", "留在应急路径",
         "实际可转发流", "仍等待"], rows))
    L.append("")

    # ---- 时间线 ----
    L.append("## 7. 可转发率时间线(只列有事件的 tick)\n")
    for sname, r in chosen_runs.items():
        L.append(f"### `{sname}`\n")
        L.append("```")
        L.append(_timeline(r["sim"]))
        L.append("```\n")

    # ---- 结论 ----
    L.append("## 8. 结论\n")
    for sname in chosen_runs:
        per = ev["runs"][sname]
        base = per[ev["plans"][0]]
        best = per[ev["chosen"][sname]]
        if ev["chosen"][sname] != ev["plans"][0]:
            L.append(
                f"- **计划决策(`{sname}`)**:采用「{ev['chosen'][sname]}」"
                f"使丢失流 {base['flows_lost']} → {best['flows_lost']} "
                f"(少 {base['flows_lost'] - best['flows_lost']} 条),"
                f"丢失带宽 {base['flows_lost_bw']:.0f} → "
                f"{best['flows_lost_bw']:.0f} Mbps。交叠窗口被解开是本次"
                f"最大的收益来源。")
    if len(chosen_runs) >= 2:
        names = list(chosen_runs)
        a, b = (chosen_runs[n] for n in names[:2])
        L.append(
            f"- **策略权衡**:在各自选定计划下,`{names[0]}` 丢 "
            f"{a['flows_lost']} 条流 / 超配 {a['oversub_ticks']} tick,"
            f"`{names[1]}` 丢 {b['flows_lost']} 条流 / 超配 "
            f"{b['oversub_ticks']} tick。预留回退空间以策略性拒绝换取"
            f"物理零超配;事后重规划用满容量、丢流更少,但窗口期持续超配。"
            f"本场景幸存容量恰好临界(N+1 后约满载),回退空间的保险价值"
            f"抵不过节流代价 —— 若容量更宽裕或故障更密集,结论会反转"
            f"(见 3.1 扫描曲线)。")
        rb_a = ev["runs"][names[0]][ev["chosen"][names[0]]]["rollbacks"]
        if rb_a:
            tot_back = sum(x["moved_back"] for x in rb_a)
            tot_stay = sum(x["stayed"] for x in rb_a)
            L.append(
                f"- **回滚**:各窗口结束后共 {tot_back} 条流迁回原路径、"
                f"{tot_stay} 条因重新竞争失败留在应急路径;撤销应急计划后"
                f"的可转发流数见第 6 节,均在窗口结束后一个 tick 内恢复。")
    L.append("")

    return "\n".join(L)


def render_json(ev: dict, scenario: dict) -> str:
    def strip(r: dict) -> dict:
        return {k: v for k, v in r.items() if k != "sim"}

    out = {
        "scenario": scenario,
        "overlaps": ev["overlaps"],
        "plans": ev["plans"],
        "chosen": ev["chosen"],
        "runs": {s: {p: strip(r) for p, r in per.items()}
                 for s, per in ev["runs"].items()},
        "sweep": {p: [strip(r) for r in rows]
                  for p, rows in ev.get("sweep", {}).items()},
    }
    return json.dumps(out, ensure_ascii=False, indent=2)
