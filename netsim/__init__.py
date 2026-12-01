"""netsim:交换设备升级仿真(拓扑 + 小包回放器)。"""
from .model import Device, Flow, Link, Path, Topology, UpgradeTask
from .sim import Simulation
from .metrics import summarize
from .planner import evaluate, candidate_schedules, detect_overlaps, STRATEGIES

__all__ = [
    "Device", "Flow", "Link", "Path", "Topology", "UpgradeTask",
    "Simulation", "summarize",
    "evaluate", "candidate_schedules", "detect_overlaps", "STRATEGIES",
]
