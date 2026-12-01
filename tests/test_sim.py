"""netsim 单元测试:用小拓扑精确验证准入、迁移、延后、回滚与指标。

运行:python3 -m unittest discover -s tests -v
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from netsim.model import Device, Flow, Link, Topology, UpgradeTask
from netsim.sim import Simulation
from netsim.metrics import summarize, _merge_periods
from netsim.planner import candidate_schedules, detect_overlaps, evaluate
from netsim.scenario import (build_flow_trace, build_topology,
                             build_upgrade_tasks)


def two_spine_topo(spine_table=4, leaf_table=4, link_bw=100.0, host_bw=1000.0):
    """H1-L1, H2-L2;L1/L2 各上连 S1、S2。链路添加顺序保证 S1 路径优先。

    host 链路默认足够宽,约束只来自 leaf<->spine 链路与设备表项。
    """
    devices = [Device("S1", "spine", spine_table), Device("S2", "spine", spine_table),
               Device("L1", "leaf", leaf_table), Device("L2", "leaf", leaf_table),
               Device("H1", "host", 0), Device("H2", "host", 0)]
    links = [Link("L1-S1", "L1", "S1", link_bw), Link("L1-S2", "L1", "S2", link_bw),
             Link("L2-S1", "L2", "S1", link_bw), Link("L2-S2", "L2", "S2", link_bw),
             Link("H1-L1", "H1", "L1", host_bw), Link("H2-L2", "H2", "L2", host_bw)]
    return Topology(devices, links)


def flow(fid, bw=40.0, start=0, duration=100, priority=1,
         deferrable=False, max_defer=0):
    return Flow(id=fid, src="H1", dst="H2", bw=bw, entries=1, start=start,
                duration=duration, priority=priority, deferrable=deferrable,
                max_defer=max_defer)


class TestTopology(unittest.TestCase):
    def test_candidate_paths_two_spines(self):
        topo = two_spine_topo()
        paths = topo.candidate_paths("H1", "H2", k=8)
        self.assertEqual(len(paths), 2)  # 经 S1 / 经 S2 各一条
        spines = {tuple(d for d in p.devices if d.startswith("S")) for p in paths}
        self.assertEqual(spines, {("S1",), ("S2",)})

    def test_full_scenario_path_count(self):
        topo = build_topology()
        flows = build_flow_trace()
        paths = topo.candidate_paths(flows[0].src, flows[0].dst, k=12)
        # 双归 + 3 spine:2 源leaf x 3 spine x 2 目的leaf = 12
        self.assertEqual(len(paths), 12)


class TestAdmission(unittest.TestCase):
    def test_bandwidth_limit(self):
        topo = two_spine_topo(link_bw=100.0)
        flows = [flow("F1", 60), flow("F2", 60), flow("F3", 60)]
        sim = Simulation(topo, flows, []).run()
        m = summarize(sim)
        # 每条 spine 路径的两段链路各 100M,一段只能装一条 60M 流;
        # 两条路径共放 2 条,第 3 条无处可走
        self.assertEqual(m["flows_lost"], 1)
        self.assertEqual(m["lost_by_reason"], {"no-capacity": 1})

    def test_table_limit(self):
        topo = two_spine_topo(spine_table=1, link_bw=1000.0)
        flows = [flow("F1", 30), flow("F2", 30), flow("F3", 30)]
        sim = Simulation(topo, flows, []).run()
        m = summarize(sim)
        # 每台 spine 只能装 1 条流,第 3 条无表项
        self.assertEqual(m["flows_lost"], 1)

    def test_reserve_throttles_new_admission(self):
        topo = two_spine_topo(link_bw=100.0)
        flows = [flow("F1", 40), flow("F2", 40), flow("F3", 40), flow("F4", 40)]
        # reserve=0:两条路径打满 4x40=160 -> 全接纳
        m0 = summarize(Simulation(topo, flows, [], reserve=0.0).run())
        self.assertEqual(m0["flows_lost"], 0)
        # reserve=0.5:每条路径准入上限 50 -> 只放 2 条
        m5 = summarize(Simulation(topo, flows, [], reserve=0.5).run())
        self.assertEqual(m5["flows_lost"], 2)

    def test_packet_replay_invariants(self):
        """包回放:全程容量不变量成立(sim 内部断言),且丢包只发生在有等待/丢流的 tick。"""
        topo = two_spine_topo(link_bw=100.0)
        flows = [flow("F1", 60), flow("F2", 60), flow("F3", 60)]
        sim = Simulation(topo, flows, []).run()  # 断言不炸即通过
        for s in sim.samples:
            if s["drop_pkts"] > 0:
                self.assertTrue(s["waiting"] > 0 or s["oversubscribed"])
        self.assertGreater(sum(s["fwd_pkts"] for s in sim.samples), 0)


class TestMigrationAndRollback(unittest.TestCase):
    def test_migration_on_upgrade_and_rollback(self):
        topo = two_spine_topo(link_bw=100.0)
        f1 = flow("F1", 60, duration=100)
        task = UpgradeTask("T", "S1", start=10, end=20,
                           deferrable=False, latest_start=10)
        sim = Simulation(topo, [f1], [task]).run()
        rt = sim.rt["F1"]
        # 初始走 S1 路径(负载相同取先者)
        self.assertIn("S1", rt.original_path.devices)
        # t=10 迁移到 S2 路径
        mig = [m for m in sim.migrations if m.reason == "upgrade-start"]
        self.assertEqual(len(mig), 1)
        self.assertIn("S2", mig[0].to_path)
        # t=20 回滚到 S1 原路径
        rb = [m for m in sim.migrations if m.reason == "rollback"]
        self.assertEqual(len(rb), 1)
        self.assertIn("S1", rb[0].to_path)
        # 回滚报告:实际可转发 1 条
        self.assertEqual(len(sim.rollbacks), 1)
        self.assertEqual(sim.rollbacks[0].forwardable, 1)
        self.assertEqual(sim.rollbacks[0].moved_back, 1)

    def test_recompetition_on_migration(self):
        """迁移落点上已有流时重新竞争:容量不够则迁移失败,原有流不受影响。"""
        topo = two_spine_topo(link_bw=100.0)
        # F1 先到走 S1 路径;F2 走 S2 路径(各占 60M)
        f1 = flow("F1", 60, priority=1)
        f2 = flow("F2", 60, priority=1)
        task = UpgradeTask("T", "S1", start=10, end=20,
                           deferrable=False, latest_start=10)
        sim = Simulation(topo, [f1, f2], [task]).run()
        # t=10 时 F1 要迁到 S2 路径,但 L2-S2/L1-S2 已被 F2 占 60M,
        # 再加 60M 超 100M -> 迁移失败,F1 不可延后 -> 丢失
        self.assertEqual(sim.rt["F1"].state, "lost")
        self.assertEqual(sim.rt["F1"].lost_reason, "device-offline")
        # F2 全程未受影响
        self.assertEqual(sim.rt["F2"].state, "done")
        m = summarize(sim)
        self.assertEqual(m["flows_lost"], 1)

    def test_deferrable_flow_survives_window(self):
        topo = two_spine_topo(spine_table=1, link_bw=1000.0)
        # 两台 spine 各 1 表项;F1、F2 占满;F3 可延后
        f1 = flow("F1", 30, duration=15)
        f2 = flow("F2", 30, duration=15)
        f3 = flow("F3", 30, start=0, duration=10, deferrable=True, max_defer=20)
        sim = Simulation(topo, [f1, f2, f3], []).run()
        rt3 = sim.rt["F3"]
        self.assertEqual(rt3.state, "done")
        self.assertGreater(rt3.defer_used, 0)  # 确实等过
        self.assertGreaterEqual(rt3.admitted_at, 15)  # F1/F2 结束后才进

    def test_defer_exceeded_lost(self):
        topo = two_spine_topo(spine_table=1, link_bw=1000.0)
        f1 = flow("F1", 30, duration=100)
        f2 = flow("F2", 30, duration=100)
        f3 = flow("F3", 30, deferrable=True, max_defer=2)
        sim = Simulation(topo, [f1, f2, f3], []).run()
        self.assertEqual(sim.rt["F3"].state, "lost")
        self.assertEqual(sim.rt["F3"].lost_reason, "defer-exceeded")

    def test_rollback_stayed_when_recompetition_lost(self):
        """回滚时原路径被窗口期新接纳的流占掉 -> 留在应急路径(stayed)。"""
        devices = [Device("S1", "spine", 4), Device("S2", "spine", 4),
                   Device("L1A", "leaf", 1), Device("L1B", "leaf", 1),
                   Device("L2", "leaf", 4),
                   Device("H1", "host", 0), Device("H2", "host", 0)]
        links = [Link("H1-L1A", "H1", "L1A", 1000.0),
                 Link("H1-L1B", "H1", "L1B", 1000.0),
                 Link("L1A-S1", "L1A", "S1", 1000.0),
                 Link("L1A-S2", "L1A", "S2", 60.0),   # 太窄,F1 迁移时走不了
                 Link("L1B-S1", "L1B", "S1", 1000.0),
                 Link("L1B-S2", "L1B", "S2", 1000.0),
                 Link("L2-S1", "L2", "S1", 1000.0),
                 Link("L2-S2", "L2", "S2", 1000.0),
                 Link("H2-L2", "H2", "L2", 1000.0)]
        topo = Topology(devices, links)
        f1 = flow("F1", 100, duration=100)               # 原路径 L1A-S1
        f2 = flow("F2", 30, start=11, duration=100)      # 窗口期占 L1A 表项
        task = UpgradeTask("T", "S1", start=10, end=20,
                           deferrable=False, latest_start=10)
        sim = Simulation(topo, [f1, f2], [task]).run()
        rt1 = sim.rt["F1"]
        self.assertIn("L1A", rt1.original_path.devices)  # 原路径经 L1A
        # F1 只在 t=10 迁移过一次(到 L1B 路径),没有发生回滚迁移
        mig = [m for m in sim.migrations if m.flow_id == "F1"]
        self.assertEqual([m.reason for m in mig], ["upgrade-start"])
        self.assertIn("L1B", mig[0].to_path)
        self.assertEqual(sim.rollbacks[0].moved_back, 0)
        self.assertEqual(sim.rollbacks[0].stayed, 1)
        self.assertEqual(sim.rollbacks[0].forwardable, 2)  # 两条都可转发


class TestMetrics(unittest.TestCase):
    def test_merge_periods(self):
        self.assertEqual(_merge_periods([]), [])
        self.assertEqual(_merge_periods([3]), [(3, 4)])
        self.assertEqual(_merge_periods([1, 2, 3, 7, 8]), [(1, 4), (7, 9)])

    def test_oversubscription_recorded(self):
        topo = two_spine_topo(link_bw=100.0)
        # 3x60M 需求 vs 2x100M 路径:第三条等待 -> 持续超配
        flows = [flow("F1", 60, duration=10), flow("F2", 60, duration=10),
                 flow("F3", 60, duration=10, deferrable=True, max_defer=8)]
        sim = Simulation(topo, flows, []).run()
        m = summarize(sim)
        self.assertGreater(m["oversub_ticks"], 0)
        self.assertTrue(m["oversub_periods"])
        # 超配时段应在 [0, 10) 内(流存续期)
        for p in m["oversub_periods"]:
            self.assertGreaterEqual(p["start"], 0)
            self.assertLessEqual(p["end"], 11)


class TestPlanner(unittest.TestCase):
    def test_overlap_detection_and_candidates(self):
        tasks = build_upgrade_tasks()
        overlaps = detect_overlaps(tasks)
        self.assertEqual(len(overlaps), 1)
        a, b = overlaps[0]
        self.assertEqual({a.id, b.id}, {"T1", "T2"})
        plans = candidate_schedules(tasks)
        self.assertEqual(len(plans), 2)  # 原计划 + 延后 T2
        name, plan = plans[1]
        t2 = [t for t in plan if t.device == "L2A"][0]
        self.assertEqual(t2.start, 60)   # 紧接 T1 窗口之后
        self.assertLessEqual(t2.start, t2.latest_start)

    def test_evaluate_chooses_better_plan(self):
        topo = build_topology()
        flows = build_flow_trace()
        tasks = build_upgrade_tasks()
        ev = evaluate(topo, flows, tasks)
        # 两种策略都应选择延后计划(交叠被解开)
        for s, chosen in ev["chosen"].items():
            self.assertIn("延后", chosen)
        # 每个策略的选定计划丢失流数应不超过原计划
        for s, per_plan in ev["runs"].items():
            plans = list(per_plan.values())
            self.assertLessEqual(plans[1]["flows_lost"], plans[0]["flows_lost"])


class TestIntegration(unittest.TestCase):
    def test_full_scenario_runs_clean(self):
        topo = build_topology()
        flows = build_flow_trace()
        tasks = build_upgrade_tasks()
        for reserve in (0.0, 0.15):
            sim = Simulation(topo, flows, tasks, reserve=reserve).run()
            m = summarize(sim)
            # 基线健康检查:大部分流最终完成
            self.assertGreater(m["flows_done"], 60)
            self.assertGreater(m["migrations_total"], 0)
            self.assertTrue(m["rollbacks"])
            # 包级账目守恒:转发+丢弃 > 0
            self.assertGreater(m["packets_forwarded"], 0)

    def test_baseline_no_upgrades_no_loss(self):
        topo = build_topology()
        flows = build_flow_trace()
        m = summarize(Simulation(topo, flows, [], reserve=0.0).run())
        self.assertEqual(m["flows_lost"], 0)
        self.assertEqual(m["oversub_ticks"], 0)


if __name__ == "__main__":
    unittest.main()
