"""跨模块共享的数据结构（所有模块只依赖本文件，避免互相耦合）。

约定：
    - 时间统一用「模拟天数」表示（自运行开始累计），另有真实时间戳用于延迟统计；
    - 所有指标/审计结果都是可 JSON 序列化的 dataclass 或 dict；
    - 任何模块都不得直接读取压测进程内存，审计只接受只读快照路径。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


# --------------------------------------------------------------------------- #
# 配置与计划
# --------------------------------------------------------------------------- #


@dataclass
class RealSimConfig:
    """一次真实服务长跑的全部配置。"""

    # 服务
    backend_base_url: str = "http://127.0.0.1:8001"
    llm_base_url: str = "http://127.0.0.1:8002"
    llm_model: str = "gemma4-e4b"
    embedding_base_url: str = ""
    vector_host: str = "127.0.0.1"
    vector_port: int = 8090
    sandbox_vector_backend: str = "milvus_lite"
    allow_shared_vector_store: bool = False
    # 专用沙盒 Weaviate（方案 B）：指定后 memory/graph 均指向该实例，生产零污染
    sandbox_weaviate_url: str = ""
    sandbox_weaviate_grpc_port: int = 50062

    # 隔离
    data_root: str = ""
    keep_sandbox: bool = False

    # 规模
    days: int = 365
    stride: int = 1
    agents: int = 1
    workers: int = 1
    burst: int = 0

    # 预算/闸门
    budget_hours: float = 0.0
    max_llm_calls: int = 0
    max_consecutive_failures: int = 20
    request_timeout_s: float = 120.0
    max_retries: int = 2

    # 审计
    audit_every: int = 365
    audit_samples: int = 12
    audit_model: str = ""
    audit_max_calls: int = 0
    audit_dry_run: bool = False

    # 复现
    seed: int = 20261128
    plan_only: bool = False


@dataclass
class ExecutionPlan:
    """干跑输出：不产生任何副作用。"""

    iterations: int
    total_days: int
    stride: int
    checkpoints: List[int]
    audit_cycles: int
    estimated_calls: int
    estimated_llm_calls: int
    estimated_duration_hint: str
    estimated_disk_mb: float
    warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "iterations": self.iterations,
            "total_days": self.total_days,
            "stride": self.stride,
            "checkpoints": self.checkpoints,
            "audit_cycles": self.audit_cycles,
            "estimated_calls": self.estimated_calls,
            "estimated_llm_calls": self.estimated_llm_calls,
            "estimated_duration_hint": self.estimated_duration_hint,
            "estimated_disk_mb": self.estimated_disk_mb,
            "warnings": self.warnings,
        }


# --------------------------------------------------------------------------- #
# 服务与调用
# --------------------------------------------------------------------------- #


@dataclass
class ServiceHandle:
    """真实后端子进程句柄。"""

    base_url: str
    data_root: str
    pid: int
    log_path: str
    process: Any = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "base_url": self.base_url,
            "data_root": self.data_root,
            "pid": self.pid,
            "log_path": self.log_path,
        }


@dataclass
class CallRecord:
    """一次真实调用的画像。"""

    op: str
    method: str
    path: str
    category: str
    day: int
    status: int
    latency_ms: float
    ok: bool
    ttft_ms: Optional[float] = None
    attempts: int = 1
    error_kind: str = ""  # connection / timeout / http_4xx / http_5xx / parse
    detail: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "op": self.op,
            "method": self.method,
            "path": self.path,
            "category": self.category,
            "day": self.day,
            "status": self.status,
            "latency_ms": round(self.latency_ms, 3),
            "ok": self.ok,
            "ttft_ms": None if self.ttft_ms is None else round(self.ttft_ms, 3),
            "attempts": self.attempts,
            "error_kind": self.error_kind,
            "detail": self.detail,
        }


# --------------------------------------------------------------------------- #
# 人格与审计
# --------------------------------------------------------------------------- #


@dataclass
class CycleAuditResult:
    """单个 365 天周期的审计结果（字段与 spec 附录 A.6 对齐）。"""

    cycle: int
    day_range: List[int]
    sampled: Dict[str, int]
    scores: Dict[str, float]
    weighted_score: float
    counts: Dict[str, int]
    programmatic: Dict[str, float]
    evidence: List[Dict[str, Any]]
    verdict: str
    hard_gate: bool
    model: str
    tokens: Dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "cycle": self.cycle,
            "day_range": self.day_range,
            "sampled": self.sampled,
            "scores": self.scores,
            "weighted_score": self.weighted_score,
            "counts": self.counts,
            "programmatic": self.programmatic,
            "evidence": self.evidence,
            "verdict": self.verdict,
            "hard_gate": self.hard_gate,
            "model": self.model,
            "tokens": self.tokens,
        }
