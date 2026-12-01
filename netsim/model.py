"""数据模型:设备、链路、流、升级任务与拓扑。

约束模型(对应需求"每条路径同时受带宽和单设备表项限制"):
  - 每条链路有带宽上限(Mbps),路径上所有链路剩余带宽必须 >= 流需求;
  - 每台交换机有流表项上限,路径上每台设备剩余表项必须 >= 流占用表项数。
两者同时满足,流才能被接纳。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

EPS = 1e-9


@dataclass(frozen=True)
class Device:
    id: str
    role: str  # 'host' | 'leaf' | 'spine'
    table_capacity: int  # 流表项上限;host 不装表项,给 0


@dataclass(frozen=True)
class Link:
    id: str
    a: str  # 端点设备 id
    b: str
    bw_capacity: float  # Mbps(双向共享,聚合口径)


@dataclass(frozen=True)
class Flow:
    id: str
    src: str  # 主机 id
    dst: str
    bw: float            # 带宽需求 Mbps
    entries: int         # 在路径每台设备上占用的表项数
    start: int           # 到达时刻(tick)
    duration: int        # 持续 tick 数(被接纳后)
    priority: int        # 越大越重要,资源竞争时优先
    deferrable: bool     # 是否可延后
    max_defer: int       # 最多可延后多少 tick,超过则丢弃


@dataclass(frozen=True)
class UpgradeTask:
    """一次设备升级窗口 [start, end),窗口内设备离线。"""
    id: str
    device: str
    start: int
    end: int
    deferrable: bool     # 该升级任务本身是否可延后
    latest_start: int    # 若可延后,最晚开始时刻

    @property
    def duration(self) -> int:
        return self.end - self.start

    def shifted(self, new_start: int, new_id: Optional[str] = None) -> "UpgradeTask":
        return UpgradeTask(
            id=new_id or self.id,
            device=self.device,
            start=new_start,
            end=new_start + self.duration,
            deferrable=self.deferrable,
            latest_start=self.latest_start,
        )


@dataclass(frozen=True)
class Path:
    devices: Tuple[str, ...]  # 含端点主机
    links: Tuple[str, ...]


class Topology:
    def __init__(self, devices: List[Device], links: List[Link]):
        self.devices: Dict[str, Device] = {d.id: d for d in devices}
        self.links: Dict[str, Link] = {l.id: l for l in links}
        self._adj: Dict[str, List[Tuple[str, str]]] = {d.id: [] for d in devices}
        self._link_between: Dict[frozenset, str] = {}
        for l in links:
            self._adj[l.a].append((l.b, l.id))
            self._adj[l.b].append((l.a, l.id))
            self._link_between[frozenset((l.a, l.b))] = l.id

    def link_between(self, a: str, b: str) -> Optional[str]:
        return self._link_between.get(frozenset((a, b)))

    def candidate_paths(self, src: str, dst: str, k: int = 4, max_hops: int = 6) -> List[Path]:
        """BFS 枚举简单路径,按跳数升序取前 k 条。"""
        if src == dst:
            return [Path(devices=(src,), links=())]
        results: List[Path] = []
        # (current, visited devices, used links)
        queue: List[Tuple[str, Tuple[str, ...], Tuple[str, ...]]] = [(src, (src,), ())]
        while queue and len(results) < k:
            cur, devs, lnks = queue.pop(0)
            if len(devs) - 1 >= max_hops:
                continue
            for nxt, lid in self._adj[cur]:
                if nxt in devs:
                    continue
                nd, nl = devs + (nxt,), lnks + (lid,)
                if nxt == dst:
                    results.append(Path(devices=nd, links=nl))
                    if len(results) >= k:
                        break
                else:
                    queue.append((nxt, nd, nl))
        results.sort(key=lambda p: len(p.devices))
        return results[:k]

    def switch_devices(self, path: Path) -> List[str]:
        return [d for d in path.devices if self.devices[d].role != "host"]
