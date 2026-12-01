"""仿真引擎:小包回放器 + 准入/迁移/延后/回滚。

工作方式(对应"用拓扑和小规模包回放器模拟交换设备升级"):
  - 输入一条流轨迹(trace),按 tick 回放;
  - 每个 tick 依次处理:流结束释放 -> 设备窗口结束(回滚迁移计划)
    -> 设备进入升级窗口(强制迁移) -> 新流到达 -> 延后流重试;
  - 最后做"包回放"校验:统计本 tick 实际可转发的流与带宽,
    并断言每条链路/每台设备的占用不超容量(回放器的不变量校验)。

策略差异只在一个参数 reserve(预留回退空间比例):
  - reserve = 0   : 事后重新规划(反应式),准入可用满 100% 容量;
  - reserve = r>0 : 预留回退空间,新准入只许用到 (1-r),
                    迁移/回滚不受限(可用满 100%),为故障时留出退路。
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .model import EPS, Flow, Path, Topology, UpgradeTask

PKT_MB = 10.0  # 包回放粒度:每 tick 每 10Mbps 记 1 个"包"


@dataclass
class FlowRT:
    flow: Flow
    state: str = "future"  # future|waiting|active|done|lost
    path: Optional[Path] = None
    original_path: Optional[Path] = None  # 首次接纳时的路径,回滚时要回到这里
    admitted_at: Optional[int] = None
    ends_at: Optional[int] = None
    defer_used: int = 0
    migrations: int = 0
    lost_reason: Optional[str] = None


@dataclass
class Migration:
    tick: int
    flow_id: str
    reason: str  # 'upgrade-start' | 'rollback'
    bw: float
    from_path: Tuple[str, ...]
    to_path: Tuple[str, ...]


@dataclass
class RollbackReport:
    """撤销应急迁移计划(设备窗口结束)后的实际可转发情况。"""
    tick: int
    device: str
    moved_back: int
    stayed: int            # 想回但回不去(资源被新占用者抢走,重新竞争失败)
    forwardable: int       # 回滚完成后实际可转发的流数
    waiting: int           # 仍在等待(被延后)的流数


class Simulation:
    def __init__(
        self,
        topo: Topology,
        flows: List[Flow],
        tasks: List[UpgradeTask],
        reserve: float = 0.0,
        label: str = "",
        max_paths: int = 8,
    ):
        self.topo = topo
        self.reserve = reserve
        self.label = label or f"reserve={reserve:.2f}"
        self.tasks = list(tasks)
        self.rt: Dict[str, FlowRT] = {f.id: FlowRT(f) for f in flows}
        self.paths: Dict[str, List[Path]] = {
            f.id: topo.candidate_paths(f.src, f.dst, k=max_paths) for f in flows
        }
        # 设备 -> [(start, end, task_id)]
        self.windows: Dict[str, List[Tuple[int, int, str]]] = defaultdict(list)
        for t in self.tasks:
            self.windows[t.device].append((t.start, t.end, t.id))

        self.used_bw: Dict[str, float] = defaultdict(float)
        self.used_entries: Dict[str, int] = defaultdict(int)

        last_flow = max(
            (f.start + f.max_defer + f.duration for f in flows), default=0
        )
        last_task = max((t.end for t in self.tasks), default=0)
        self.horizon = max(last_flow, last_task) + 5

        # 指标
        self.migrations: List[Migration] = []
        self.rollbacks: List[RollbackReport] = []
        self.samples: List[dict] = []
        self.lost_events: List[Tuple[int, str, str]] = []  # (tick, flow, reason)
        self.defer_events: List[Tuple[int, str]] = []

    # ---------- 基础工具 ----------

    def _online(self, dev: str, t: int) -> bool:
        return all(not (s <= t < e) for s, e, _ in self.windows.get(dev, ()))

    def _occupy(self, rt: FlowRT, path: Path) -> None:
        f = rt.flow
        for lid in path.links:
            self.used_bw[lid] += f.bw
        for d in self.topo.switch_devices(path):
            self.used_entries[d] += f.entries
        rt.path = path
        if rt.original_path is None:
            rt.original_path = path

    def _release(self, rt: FlowRT) -> None:
        if rt.path is None:
            return
        f = rt.flow
        for lid in rt.path.links:
            self.used_bw[lid] -= f.bw
        for d in self.topo.switch_devices(rt.path):
            self.used_entries[d] -= f.entries
        rt.path = None

    def _path_fits(self, f: Flow, path: Path, t: int, cap_mult: float) -> bool:
        if not all(self._online(d, t) for d in path.devices):
            return False
        for lid in path.links:
            cap = self.topo.links[lid].bw_capacity * cap_mult
            if self.used_bw[lid] + f.bw > cap + EPS:
                return False
        for d in self.topo.switch_devices(path):
            dev = self.topo.devices[d]
            if self.used_entries[d] + f.entries > dev.table_capacity * cap_mult + EPS:
                return False
        return True

    def _path_score(self, path: Path, cap_mult: float) -> float:
        """负载均衡打分:路径上最紧资源的使用率,越小越好。"""
        worst = 0.0
        for lid in path.links:
            cap = self.topo.links[lid].bw_capacity * cap_mult
            worst = max(worst, self.used_bw[lid] / cap if cap > 0 else 1.0)
        for d in self.topo.switch_devices(path):
            cap = self.topo.devices[d].table_capacity * cap_mult
            worst = max(worst, self.used_entries[d] / cap if cap > 0 else 1.0)
        return worst

    def _try_place(self, rt: FlowRT, t: int, cap_mult: float) -> Optional[Path]:
        f = rt.flow
        cands = [p for p in self.paths[f.id] if self._path_fits(f, p, t, cap_mult)]
        if not cands:
            return None
        chosen = min(cands, key=lambda p: self._path_score(p, cap_mult))
        self._occupy(rt, chosen)
        return chosen

    def _admit(self, rt: FlowRT, t: int, cap_mult: float) -> bool:
        if self._try_place(rt, t, cap_mult) is None:
            return False
        rt.state = "active"
        rt.admitted_at = t
        rt.ends_at = t + rt.flow.duration
        return True

    def _to_waiting_or_lost(self, rt: FlowRT, t: int, reason: str) -> None:
        f = rt.flow
        if f.deferrable and rt.defer_used < f.max_defer:
            rt.state = "waiting"
            self.defer_events.append((t, f.id))
        else:
            rt.state = "lost"
            rt.lost_reason = reason
            self.lost_events.append((t, f.id, reason))

    # ---------- tick 各阶段 ----------

    def _departures(self, t: int) -> None:
        for rt in self.rt.values():
            if rt.state == "active" and rt.ends_at == t:
                self._release(rt)
                rt.state = "done"

    def _go_offline(self, t: int) -> None:
        """设备进入升级窗口:其上所有流被强制迁移(改变上行路径,重新竞争)。"""
        victims = [d for d, ws in self.windows.items() if any(s == t for s, _, _ in ws)]
        for dev in victims:
            affected = [rt for rt in self.rt.values()
                        if rt.state == "active" and rt.path and dev in rt.path.devices]
            # 重新竞争:优先级高者先选路
            affected.sort(key=lambda r: (-r.flow.priority, r.flow.start, r.flow.id))
            for rt in affected:
                old = rt.path
                self._release(rt)
                # 迁移不受预留限制,可用满容量
                new = self._try_place(rt, t, cap_mult=1.0)
                if new is not None:
                    rt.migrations += 1
                    self.migrations.append(Migration(
                        tick=t, flow_id=rt.flow.id, reason="upgrade-start",
                        bw=rt.flow.bw,
                        from_path=old.devices, to_path=new.devices))
                else:
                    self._to_waiting_or_lost(rt, t, "device-offline")

    def _come_online(self, t: int) -> None:
        """设备窗口结束:撤销应急迁移计划(回滚),并记录实际可转发的流。"""
        back = [d for d, ws in self.windows.items() if any(e == t for _, e, _ in ws)]
        for dev in back:
            moved = stayed = 0
            cands = [rt for rt in self.rt.values()
                     if rt.state == "active" and rt.path and rt.original_path
                     and dev in rt.original_path.devices
                     and dev not in rt.path.devices]
            cands.sort(key=lambda r: (-r.flow.priority, r.flow.start, r.flow.id))
            for rt in cands:
                old = rt.path
                self._release(rt)
                # 回滚也是迁移,可用满容量;只尝试原路径,
                # 回不去就留在原地(资源被窗口期新接纳的流占掉,重新竞争失败)
                if self._path_fits(rt.flow, rt.original_path, t, 1.0):
                    self._occupy(rt, rt.original_path)
                    moved += 1
                    rt.migrations += 1
                    self.migrations.append(Migration(
                        tick=t, flow_id=rt.flow.id, reason="rollback",
                        bw=rt.flow.bw,
                        from_path=old.devices, to_path=rt.original_path.devices))
                else:
                    self._occupy(rt, old)
                    stayed += 1
            self.rollbacks.append(RollbackReport(
                tick=t, device=dev, moved_back=moved, stayed=stayed,
                forwardable=sum(1 for r in self.rt.values() if r.state == "active"),
                waiting=sum(1 for r in self.rt.values() if r.state == "waiting")))

    def _arrivals(self, t: int) -> None:
        new = [rt for rt in self.rt.values()
               if rt.state == "future" and rt.flow.start == t]
        new.sort(key=lambda r: (-r.flow.priority, r.flow.id))
        for rt in new:
            if not self._admit(rt, t, cap_mult=1.0 - self.reserve):
                self._to_waiting_or_lost(rt, t, "no-capacity")

    def _retry_waiting(self, t: int) -> None:
        waiting = [rt for rt in self.rt.values() if rt.state == "waiting"]
        waiting.sort(key=lambda r: (-r.flow.priority, r.flow.start, r.flow.id))
        for rt in waiting:
            if self._admit(rt, t, cap_mult=1.0 - self.reserve):
                continue
            rt.defer_used += 1
            if rt.defer_used > rt.flow.max_defer:
                rt.state = "lost"
                rt.lost_reason = "defer-exceeded"
                self.lost_events.append((t, rt.flow.id, "defer-exceeded"))

    # ---------- 包回放与采样 ----------

    def _replay_and_sample(self, t: int) -> None:
        """小规模包回放:按当前放行计划转发一个 tick 的包。

        - 校验不变量:任何链路/设备的占用不得超过容量(回放器兜底);
        - 统计实际可转发的流数与带宽、被丢弃的包(等待中/刚丢失的流)。
        """
        active = [rt for rt in self.rt.values() if rt.state == "active"]
        waiting = [rt for rt in self.rt.values() if rt.state == "waiting"]

        # 不变量校验(包回放器的核心职责:计划必须真的可转发)
        for lid, link in self.topo.links.items():
            assert self.used_bw[lid] <= link.bw_capacity + EPS, (
                f"tick {t}: link {lid} 超载 {self.used_bw[lid]} > {link.bw_capacity}")
        for did, dev in self.topo.devices.items():
            if dev.role == "host":
                continue
            assert self.used_entries[did] <= dev.table_capacity, (
                f"tick {t}: device {did} 表项超配 "
                f"{self.used_entries[did]} > {dev.table_capacity}")

        fwd_pkts = sum(round(rt.flow.bw / PKT_MB) for rt in active)
        drop_pkts = sum(round(rt.flow.bw / PKT_MB) for rt in waiting)
        drop_pkts += sum(round(self.rt[fid].flow.bw / PKT_MB)
                         for (tt, fid, _) in self.lost_events if tt == t)

        # 等待中的流 + 本 tick 刚丢弃的流,把需求记到其首选可用路径上,
        # 用于识别超配资源(否则非延后流在到达即丢时不留下超配痕迹)
        pending_bw: Dict[str, float] = defaultdict(float)
        pending_entries: Dict[str, int] = defaultdict(int)
        unmet = [rt for rt in waiting]
        unmet += [self.rt[fid] for (tt, fid, _) in self.lost_events if tt == t]
        for rt in unmet:
            cands = self.paths[rt.flow.id]
            usable = [p for p in cands
                      if all(self._online(d, t) for d in p.devices)]
            p = usable[0] if usable else cands[0]
            for lid in p.links:
                pending_bw[lid] += rt.flow.bw
            for d in self.topo.switch_devices(p):
                pending_entries[d] += rt.flow.entries

        oversub = []
        for lid, link in self.topo.links.items():
            if self.used_bw[lid] + pending_bw[lid] > link.bw_capacity + EPS:
                oversub.append(lid)
        for did, dev in self.topo.devices.items():
            if dev.role == "host":
                continue
            if self.used_entries[did] + pending_entries[did] > dev.table_capacity:
                oversub.append(did)

        self.samples.append({
            "tick": t,
            "active": len(active),
            "waiting": len(waiting),
            "forwardable_bw": sum(rt.flow.bw for rt in active),
            "demand_bw": sum(rt.flow.bw for rt in active + waiting),
            "fwd_pkts": fwd_pkts,
            "drop_pkts": drop_pkts,
            "used_bw": dict(self.used_bw),
            "used_entries": dict(self.used_entries),
            "pending_bw": dict(pending_bw),
            "pending_entries": dict(pending_entries),
            "oversubscribed": sorted(oversub),
            "offline": sorted(d for d in self.windows if not self._online(d, t)),
        })

    # ---------- 主循环 ----------

    def run(self) -> "Simulation":
        for t in range(self.horizon):
            self._departures(t)
            self._come_online(t)   # 同一 tick 先恢复容量,再处理新的离线
            self._go_offline(t)
            self._arrivals(t)
            self._retry_waiting(t)
            self._replay_and_sample(t)
        return self
