"""实验场景:双归 leaf-spine 拓扑 + 流轨迹 + 两个交叠的升级窗口。

拓扑(3 机架,主机双归到两台 leaf,3 台 spine 构成 N+1):
          S1         S2         S3        <- 三台 spine,流表各 26 项
         /| \\      /| \\      /| \\
      L1A L1B L2A L2B L3A L3B            <- 每机架两台 leaf,流表各 30 项
       | \\ / |  | \\ / |  | \\ / |
      H11 H12  H21 H22  H31 H32         <- 每台主机双归到本机架两台 leaf

跨机架的流有 2(源 leaf) x 3(spine) x 2(目的 leaf) = 12 条候选路径。
一台 spine 升级时,其流改走其余两台,与上面的原有流重新竞争 ——
"改变上行路径会使原来可跑的流重新竞争"。三 spine 形态下,正常期
每台 spine 利用率约 2/3,单台退出后余下两台刚好接近满载:这正是
"预留回退空间"与"事后重新规划"两种策略分出高下的容量形态。

升级窗口:
  T1: S1 固件升级   [30, 60)  不可延后(安全补丁)
  T2: L2A 内存扩容  [45, 75)  可延后,最晚 60 开始 -> 与原计划交叠 [45, 60)

容量标定:基线(无升级)下两种策略都几乎零丢失;S1 窗口内余下两台
spine 的表项与带宽同时吃紧,两条约束都起作用。
"""
from __future__ import annotations

import random
from typing import List

from .model import Device, Flow, Link, Topology, UpgradeTask

SPINES = ("S1", "S2", "S3")
SPINE_TABLE = 26
LEAF_TABLE = 30
UPLINK_BW = 1800.0   # leaf<->spine
HOST_BW = 2000.0     # host<->leaf(每条双归链路)
RACKS = (1, 2, 3)
LEAF_SIDES = ("A", "B")


def build_topology() -> Topology:
    devices: List[Device] = []
    links: List[Link] = []

    for s in SPINES:
        devices.append(Device(id=s, role="spine", table_capacity=SPINE_TABLE))
    for i in RACKS:
        for side in LEAF_SIDES:
            leaf = f"L{i}{side}"
            devices.append(Device(id=leaf, role="leaf", table_capacity=LEAF_TABLE))
            for s in SPINES:
                links.append(Link(id=f"{leaf}-{s}", a=leaf, b=s,
                                  bw_capacity=UPLINK_BW))
        for j in (1, 2):
            host = f"H{i}{j}"
            devices.append(Device(id=host, role="host", table_capacity=0))
            for side in LEAF_SIDES:
                leaf = f"L{i}{side}"
                links.append(Link(id=f"{host}-{leaf}", a=host, b=leaf,
                                  bw_capacity=HOST_BW))
    return Topology(devices, links)


def build_upgrade_tasks() -> List[UpgradeTask]:
    return [
        UpgradeTask(id="T1", device="S1", start=30, end=60,
                    deferrable=False, latest_start=30),
        UpgradeTask(id="T2", device="L2A", start=45, end=75,
                    deferrable=True, latest_start=60),
    ]


def build_flow_trace(seed: int = 20261180) -> List[Flow]:
    """生成确定性流轨迹:全部跨机架(必经 spine),混合优先级与可延后性。"""
    rng = random.Random(seed)
    racks = {i: (f"H{i}1", f"H{i}2") for i in RACKS}
    flows: List[Flow] = []
    fid = 0
    # 每个有序机架对一批流,保证 spine 链路双向都有压力
    for src_rack in RACKS:
        for dst_rack in RACKS:
            if src_rack == dst_rack:
                continue
            n = 16  # 每对 16 条 -> 共 96 条
            for _ in range(n):
                fid += 1
                src = rng.choice(racks[src_rack])
                dst = rng.choice(racks[dst_rack])
                bw = rng.choice((40.0, 60.0, 80.0, 100.0, 120.0, 160.0))
                start = rng.randint(0, 80)
                duration = rng.randint(25, 60)
                priority = rng.choices((1, 2, 3), weights=(3, 4, 3))[0]
                deferrable = rng.random() < 0.45
                max_defer = rng.randint(20, 40) if deferrable else 0
                flows.append(Flow(
                    id=f"F{fid:02d}", src=src, dst=dst, bw=bw, entries=1,
                    start=start, duration=duration, priority=priority,
                    deferrable=deferrable, max_defer=max_defer,
                ))
    flows.sort(key=lambda f: (f.start, f.id))
    return flows


def scenario_summary(topo: Topology, flows: List[Flow],
                     tasks: List[UpgradeTask]) -> dict:
    return {
        "devices": {d.id: {"role": d.role, "table": d.table_capacity}
                    for d in topo.devices.values()},
        "links": {l.id: l.bw_capacity for l in topo.links.values()},
        "flows": {
            "total": len(flows),
            "deferrable": sum(1 for f in flows if f.deferrable),
            "bw_total": sum(f.bw for f in flows),
            "bw_avg": round(sum(f.bw for f in flows) / len(flows), 1),
        },
        "upgrades": [
            {"id": t.id, "device": t.device, "window": [t.start, t.end],
             "deferrable": t.deferrable, "latest_start": t.latest_start}
            for t in tasks
        ],
    }
