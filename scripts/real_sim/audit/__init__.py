"""独立周期审计包：rubric / sampler / auditor / cycle / aggregate。

对外只暴露三个核心入口：
    - ``run_cycle_audit``：单周期审计（抽样 → 评审 → 落盘）；
    - ``aggregate_cycles``：多周期趋势聚合与总评定；
    - ``freeze_snapshot``：只读冻结一轮审计快照。

``cycle`` 模块内的三个入口用惰性属性暴露：这样 ``python -m scripts.real_sim.audit.cycle``
不会在包初始化阶段就加载同一模块（避免 runpy 的重复导入告警）。

审计进程不读取压测进程内存，也不写回沙盒库。
"""

from __future__ import annotations

from scripts.real_sim.audit.aggregate import aggregate_cycles, render_aggregate_markdown
from scripts.real_sim.audit.auditor import audit_cycle
from scripts.real_sim.audit.rubric import DIMENSIONS, judge_cycle, score_to_points
from scripts.real_sim.audit.sampler import sample_snapshot

__all__ = [
    "DIMENSIONS",
    "aggregate_cycles",
    "audit_async",
    "audit_cycle",
    "freeze_snapshot",
    "judge_cycle",
    "render_aggregate_markdown",
    "run_cycle_audit",
    "sample_snapshot",
    "score_to_points",
]

# 惰性导出：避免包初始化即导入 ``cycle``（CLI 以 ``-m`` 运行时会造成重复导入）
_LAZY_EXPORTS = ("run_cycle_audit", "freeze_snapshot", "audit_async")


def __getattr__(name: str):
    if name in _LAZY_EXPORTS:
        from scripts.real_sim.audit import cycle as _cycle

        return getattr(_cycle, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
