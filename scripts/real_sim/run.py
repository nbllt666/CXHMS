"""真实服务百年模拟入口（编排层）。

用法::

    python scripts/real_sim/run.py --plan-only --days 38325 --stride 30 --audit-every 365
    python scripts/real_sim/run.py --audit-dry-run [--snapshot <dir>]
    python scripts/real_sim/run.py --dry-integration --days 2 --stride 1 --audit-every 2 --audit-dry-run
    python scripts/real_sim/run.py --confirm-real-run --days 365 --stride 1

四种运行模式（``main`` 的路由顺序即优先级）：

1. ``--plan-only``：打印执行计划 + 离线静态检查，退出码 0，**零副作用**
   （不建目录、不启动服务、不发请求）；
2. ``--dry-integration``：不启动真实服务，运行期用空实现替换 ``service`` / ``journeys`` /
   ``RealClient`` / ``ExternalClock``（与 pytest monkeypatch 同类做法，退出时还原），
   跑最小编排验证检查点、熔断与报告落盘，产物默认写入 ``.trae/tmp/dry_integration/``；
3. ``--audit-dry-run``（单独使用）：不启动后端，只对 ``--snapshot`` 或 fixtures 合成快照做
   dry-run 周期审计 + 多周期聚合；
4. ``--confirm-real-run``：真正启动后端子进程跑真实长跑。**没有该开关一律不启动服务**。

真实执行路径（``run_real``）的接线约定见该函数 docstring；所有被调用模块的签名均按其
真实实现接线，本文件不臆造参数。
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import shutil
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional, Tuple

_REPO_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scripts.real_sim import state as state_module  # noqa: E402（需先补 sys.path）
from scripts.real_sim import user_agent as user_agent_module  # noqa: E402

EXIT_OK = 0
EXIT_INVALID_ARGS = 2
# 真实长跑未确认：沿用既有「未执行」退出码 2
EXIT_NOT_WIRED = 2
EXIT_PREFLIGHT_FAILED = 3
EXIT_RUN_ERROR = 4

# 干跑 / 审计演练的固定临时目录（可重复覆盖）
DRY_INTEGRATION_DIR = os.path.join(_REPO_ROOT, ".trae", "tmp", "dry_integration")
AUDIT_DRY_RUN_DIR = os.path.join(_REPO_ROOT, ".trae", "tmp", "audit_dry_run")
# 审计 dry-run 叠加的离线评审样本（作为「模型输出」参与完整校验与算分）
FIXTURE_SCORES = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "audit", "fixtures", "dry_run_scores.json"
)

# 计入 LLM 调用预算的调用类别（与 client.py 的 category 口径一致）
LLM_CATEGORIES = ("chat", "chat_stream")

# 面板指标快照只统计最近窗口的调用，避免上百万次调用时每轮全量排序
METRICS_WINDOW = 2000

# 日内进度落盘节流：每 N 个对话轮刷新一次 state/metrics。
# 300 轮/日时一轮要跑几十分钟，只在轮边界落盘会让面板「整天不动」。
STATE_FLUSH_TURNS = 20


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #


def _log(level: str, message: str) -> None:
    """按 AC 范式终端规范输出带时间戳与级别的单行日志。

    Args:
        level: ``INFO`` / ``ERROR`` / ``WARN``。
        message: 日志正文。
    """
    print(f"[{datetime.now().strftime('%H:%M:%S')}] [{level}] {message}")


def _load_framework() -> Tuple[Any, Any, Any]:
    """延迟导入框架模块，缺失时给出可读提示。

    Returns:
        ``(config 模块, plan 模块, preflight 模块)``。

    Raises:
        SystemExit: 任一模块导入失败时以退出码 2 结束并打印中文提示。
    """
    try:
        from scripts.real_sim import config as config_module
        from scripts.real_sim import plan as plan_module
        from scripts.real_sim import preflight as preflight_module
    except ImportError as exc:
        print(
            f"[ERROR] 无法加载 real_sim 框架模块：{exc}\n"
            "        请确认 scripts/real_sim/ 下存在 config.py / plan.py / preflight.py，"
            "并从仓库根目录运行本脚本。"
        )
        raise SystemExit(EXIT_INVALID_ARGS) from None
    return config_module, plan_module, preflight_module


def _load_runtime() -> SimpleNamespace:
    """延迟导入运行期模块（plan-only 不必加载 service / client / journeys）。

    Returns:
        持有各模块对象与两个审计入口的命名空间；模块对象在运行期才取属性，
        因此外部 monkeypatch（如测试替换 ``service.start_backend``）可以直接生效。

    Raises:
        SystemExit: 运行期依赖缺失时以退出码 2 结束并打印中文提示。
    """
    try:
        from scripts.real_sim import client, clock, journeys_real, memory_shaping, metrics
        from scripts.real_sim import persona_consistency, plan, preflight, report, service
        from scripts.real_sim.audit import aggregate as audit_aggregate
        from scripts.real_sim.audit import cycle as audit_cycle
        from scripts.sandbox_longterm.persona import Persona
    except ImportError as exc:
        print(
            f"[ERROR] 无法加载 real_sim 运行期模块：{exc}\n"
            "        请确认 scripts/real_sim/ 与 scripts/sandbox_longterm/ 完整，"
            "并已安装 httpx。"
        )
        raise SystemExit(EXIT_INVALID_ARGS) from None

    return SimpleNamespace(
        service=service,
        clock=clock,
        client=client,
        journeys=journeys_real,
        metrics=metrics,
        plan=plan,
        preflight=preflight,
        persona_consistency=persona_consistency,
        memory_shaping=memory_shaping,
        report=report,
        Persona=Persona,
        freeze_snapshot=audit_cycle.freeze_snapshot,
        run_cycle_audit=audit_cycle.run_cycle_audit,
        aggregate_cycles=audit_aggregate.aggregate_cycles,
    )


def _build_parser(config_module: Any) -> argparse.ArgumentParser:
    """构造 CLI 解析器：公共参数来自 ``config.add_common_args``，本文件只补运行模式开关。

    Args:
        config_module: ``scripts.real_sim.config`` 模块。

    Returns:
        注册完参数的 ``ArgumentParser``。
    """
    parser = argparse.ArgumentParser(
        description="CXHMS 真实服务百年模拟（计划 / 审计演练 / 干跑接线 / 真实长跑）"
    )
    config_module.add_common_args(parser)
    parser.add_argument(
        "--dry-integration",
        action="store_true",
        help="干跑接线：不启动真实后端，用空实现替换 service/journeys/client/clock 验证编排逻辑",
    )
    parser.add_argument(
        "--confirm-real-run",
        action="store_true",
        help="显式确认启动真实后端子进程（缺省不启动，等于默认安全）",
    )
    parser.add_argument(
        "--snapshot",
        default="",
        help="审计 dry-run 读取的快照目录（留空则用 audit/fixtures 合成一个最小快照）",
    )
    return parser


def _apply_run_mode(config: Any, args: argparse.Namespace) -> None:
    """把「运行模式」附加到配置对象，并在干跑时收敛沙盒与审计口径。

    ``RealSimConfig`` 没有运行模式字段（不修改数据类契约），因此以运行期属性承载；
    这与 ``plan.build_plan`` 用 ``getattr(config, "fast", False)`` 的既有做法一致。

    Args:
        config: ``build_config`` 产出的配置对象（就地修改）。
        args: CLI 命名空间。
    """
    config.dry_integration = bool(getattr(args, "dry_integration", False))
    config.confirm_real_run = bool(getattr(args, "confirm_real_run", False))

    if not config.dry_integration:
        return

    if not str(getattr(args, "data_root", "") or "").strip():
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        config.data_root = os.path.join(DRY_INTEGRATION_DIR, stamp)
    if not config.audit_dry_run:
        # 干跑必须零网络：审计一律走离线样本
        config.audit_dry_run = True
        _log("INFO", "干跑模式：审计强制 dry-run（零 LLM 调用）")


def _meta_of(config: Any) -> Dict[str, Any]:
    """把配置对象转为报告用的 ``meta`` 块（全字段 + 开始时间）。"""
    meta = dataclasses.asdict(config)
    meta["started_at"] = datetime.now().isoformat(timespec="seconds")
    return meta


def _apply_resume(config: Any) -> Optional[str]:
    """把 ``--resume`` 的断点参数并入配置（天数 / 步长 / 续跑起点）。

    断点文件由 :class:`scripts.real_sim.state.StateStore` 维护，位置取
    ``--state-dir`` 或 ``<data_root>/run``；因此续跑必须让 ``--data-root``
    指向上次运行的沙盒（或显式给 ``--state-dir``）。

    Args:
        config: 已校验配置（就地修改 ``days`` / ``stride`` / ``resume_iteration``）。

    Returns:
        中文错误描述；成功返回 ``None``。
    """
    if not bool(getattr(config, "resume", False)):
        return None
    state_dir = _state_dir_of(config)
    state = state_module.StateStore(state_dir).load_state() if state_dir else None
    if state is None:
        return (
            "断点续跑失败：未找到 state.json。请用 --data-root 指向上次运行的沙盒目录"
            "（或 --state-dir 指向其 run/ 目录）"
        )
    if state.target_days:
        config.days = int(state.target_days)
    if state.stride:
        config.stride = int(state.stride)
    config.resume_iteration = int(state.iteration)
    recorded = state.params or {}
    mismatches = [
        f"{key}: 断点 {recorded.get(key)} → 本次 {getattr(config, key, None)}"
        for key in ("turns_per_day", "probe_every", "user_agent", "hybrid_every")
        if recorded.get(key) is not None
        and str(recorded.get(key)) != str(getattr(config, key, None))
    ]
    if mismatches:
        _log("WARN", "续跑参数与断点不一致（按本次 CLI 生效）：" + "；".join(mismatches))
    _log(
        "INFO",
        f"断点续跑：第 {state.iteration} 轮 / 第 {state.day} 天（状态 {state.status}），"
        f"状态目录 {state_dir}",
    )
    return None


# --------------------------------------------------------------------------- #
# 模式 3：审计 dry-run（不启动后端）
# --------------------------------------------------------------------------- #


def _stage_snapshot(source: str, target: str) -> str:
    """把源快照复制到临时目录（可重复覆盖），避免审计产物写回用户目录。

    Args:
        source: 源快照目录。
        target: 目标目录（已存在时先删除）。

    Returns:
        目标目录绝对路径。
    """
    if os.path.isdir(target):
        shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(source, target)
    return target


def _build_fixture_snapshot(target_dir: str) -> str:
    """用 ``audit/fixtures/dry_run_scores.json`` 反推一个最小快照（每次覆盖写入）。

    评审样本里的 ``message_id`` / ``memory_id`` / ``day`` 正是「评审员看到的证据」，
    据此合成最小 ``export.json``，即可在没有任何真实库的情况下跑通
    ``sample_snapshot → audit_cycle → aggregate_cycles`` 全链路。

    Args:
        target_dir: 快照输出目录。

    Returns:
        快照目录绝对路径。
    """
    with open(FIXTURE_SCORES, "r", encoding="utf-8") as handle:
        fixture = json.load(handle) or {}
    evidence = [item for item in fixture.get("evidence") or [] if isinstance(item, dict)]

    base = datetime(2026, 1, 1)
    messages: List[Dict[str, Any]] = []
    memories: List[Dict[str, Any]] = []
    days: List[int] = []
    for index, item in enumerate(evidence, start=1):
        day = int(item.get("day") or index)
        days.append(day)
        messages.append(
            {
                "id": item.get("message_id") or f"dry-msg-{index:04d}",
                "session_id": "agent-default",
                "role": "user" if index % 2 else "assistant",
                "content": f"第 {day} 天抽样对话（fixture 占位，用于打通审计链路）",
                "content_type": "text",
                "day": day,
                "created_at": (base + timedelta(days=day)).isoformat(),
            }
        )
        memory_id = item.get("memory_id")
        if memory_id:
            memories.append(
                {
                    "id": memory_id,
                    "content": f"fixture 记忆 {memory_id}",
                    "importance": 4,
                    "created_at": (base + timedelta(days=day)).isoformat(),
                    "archived_at": None,
                    "day": day,
                }
            )

    payload = {
        "cycle": 1,
        "day_range": [min(days or [1]), max(days or [1])],
        "db_files": [],
        "messages": messages,
        "memories": memories,
        "summaries": [],
    }
    if os.path.isdir(target_dir):
        shutil.rmtree(target_dir, ignore_errors=True)
    os.makedirs(target_dir, exist_ok=True)
    with open(os.path.join(target_dir, "export.json"), "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    return target_dir


def run_audit_dry_run(config: Any, snapshot_dir: Optional[str] = None) -> int:
    """审计 dry-run 独立路径：不启动后端、不创建沙盒、不发真实 LLM 请求。

    ``audit.cycle.run_cycle_audit(snapshot_dir, config)`` 没有 ``dry_run`` 形参，
    dry-run 由 ``config.audit_dry_run`` 决定，故此处把该字段置 True 后调用（不臆造参数）。

    Args:
        config: 已校验的配置对象（就地置 ``audit_dry_run=True``）。
        snapshot_dir: 用户提供的快照目录；为空时用 fixtures 合成最小快照。

    Returns:
        进程退出码：0 表示审计链路跑通，2 表示快照目录非法，4 表示审计执行失败。
    """
    started = time.perf_counter()
    try:
        from scripts.real_sim.audit import aggregate as audit_aggregate
        from scripts.real_sim.audit import cycle as audit_cycle
    except ImportError as exc:
        _log("ERROR", f"无法加载审计模块：{exc}")
        return EXIT_INVALID_ARGS

    os.makedirs(AUDIT_DRY_RUN_DIR, exist_ok=True)
    if snapshot_dir:
        source = os.path.abspath(snapshot_dir)
        if not os.path.isdir(source):
            _log("ERROR", f"--snapshot 目录不存在：{source}")
            return EXIT_INVALID_ARGS
        target = _stage_snapshot(source, os.path.join(AUDIT_DRY_RUN_DIR, "imported_snapshot"))
        origin = f"用户快照 {source}"
    else:
        target = _build_fixture_snapshot(os.path.join(AUDIT_DRY_RUN_DIR, "fixture_snapshot"))
        origin = f"fixtures 合成快照（{os.path.basename(FIXTURE_SCORES)}）"

    config.audit_dry_run = True
    try:
        result = audit_cycle.run_cycle_audit(target, config)
    except Exception as exc:
        _log("ERROR", f"审计 dry-run 失败：{type(exc).__name__}: {exc}")
        return EXIT_RUN_ERROR

    aggregate = audit_aggregate.aggregate_cycles([result])
    print("")
    print("【审计 dry-run 摘要（未启动后端、未调用真实模型）】")
    print("=" * 72)
    print(f"快照来源        {origin}")
    print(f"快照目录        {target}")
    print(f"周期 / 天数区间  第 {result.cycle} 周期 / {result.day_range[0]}–{result.day_range[1]}")
    print(
        f"抽样           对话 {result.sampled.get('dialogues')} 段 / "
        f"记忆 {result.sampled.get('memories')} 条 / 摘要 {result.sampled.get('summaries')} 条"
    )
    print(f"评审模型        {result.model}")
    print(
        f"周期结论        {result.verdict}（加权 {result.weighted_score}，"
        f"硬闸门 {'触发' if result.hard_gate else '未触发'}）"
    )
    print(
        f"聚合总评定      {aggregate.get('verdict')}"
        f"（周期数 {aggregate.get('cycles')}，漂移告警 {aggregate.get('drift_alert')}）"
    )
    print(f"产物            audit_cycle_{result.cycle}.json / audit_cycle_{result.cycle}.md")
    print("=" * 72)
    elapsed = time.perf_counter() - started
    _log("INFO", f"审计 dry-run 完成，耗时 {elapsed:.2f}s")
    return EXIT_OK


# --------------------------------------------------------------------------- #
# 模式 2/4：真实编排（干跑接线 / 确认后真实长跑）
# --------------------------------------------------------------------------- #


class _DryClient:
    """干跑替身客户端：接口与 ``RealClient`` 同名，不发起任何网络请求。"""

    def __init__(self, config: Any, transport: Any = None) -> None:
        self.config = config
        self.records: List[Any] = []

    def request(
        self,
        op: str,
        method: str,
        path: str,
        category: str = "general",
        day: int = 0,
        json_body: Any = None,
        params: Any = None,
        ok_codes: Any = (),
        retries: Optional[int] = None,
    ) -> Any:
        """返回空响应（状态码 0，空 JSON），让指标层按「无数据」处理而不是抛异常。"""
        return SimpleNamespace(status_code=0, text="", json=lambda: {})

    def chat(self, message: str, agent_id: str = "default", day: int = 0) -> str:
        """干跑不产生对话文本。"""
        return ""

    def stream_chat(self, message: str, agent_id: str = "default", day: int = 0) -> Dict[str, Any]:
        """干跑不产生 SSE 事件。"""
        return {
            "events": 0,
            "content": "",
            "content_len": 0,
            "ttft_ms": None,
            "latency_ms": 0.0,
            "status": 0,
            "ok": False,
            "detail": "dry-integration",
        }

    def ws_ping(self, agent_id: str = "default", day: int = 0, timeout_s: float = 5.0) -> bool:
        """干跑不建立 WebSocket。"""
        return False

    def failures(self) -> List[Any]:
        """无调用即无失败。"""
        return []

    def summary(self) -> Dict[str, Any]:
        """与 ``RealClient.summary`` 同结构的空汇总。"""
        empty = {"count": 0, "ok": 0, "fail": 0, "success_rate": 0.0, "errors": {}}
        return {"overall": dict(empty), "by_category": {}}

    def close(self) -> None:
        """无连接可关。"""


def _dry_advance(self: Any, days: int) -> Dict[str, Any]:
    """干跑时间推进：只累加 ``elapsed_days``，不回拨任何 SQLite。"""
    if days <= 0:
        return {"errors": []}
    self.elapsed_days = int(getattr(self, "elapsed_days", 0)) + int(days)
    return {"errors": [], "dry_integration": True}


def _dry_prepare_sandbox(config: Any, repo_root: Optional[str] = None) -> str:
    """干跑沙盒：只创建 ``data`` / ``logs`` / ``audit_snapshots``，不从真实仓库复制种子。"""
    root = str(getattr(config, "data_root", "") or "").strip()
    sandbox_root = (
        os.path.abspath(root) if root else tempfile.mkdtemp(prefix="cxhms_real_sim_dry_")
    )
    for sub in ("data", "logs", "audit_snapshots"):
        os.makedirs(os.path.join(sandbox_root, sub), exist_ok=True)
    return sandbox_root


def _dry_start_backend(config: Any, sandbox_root: str) -> Any:
    """干跑句柄：不创建子进程，pid 记为 0。"""
    from scripts.real_sim.contracts import ServiceHandle

    return ServiceHandle(
        base_url=str(getattr(config, "backend_base_url", "")),
        data_root=os.path.join(sandbox_root, "data"),
        pid=0,
        log_path="",
        process=None,
    )


def _dry_stop_backend(handle: Any, timeout_s: float = 30.0) -> Dict[str, Any]:
    """干跑停止：无进程可停。"""
    return {
        "pid": 0,
        "stopped": False,
        "already_exited": True,
        "forced_kill": False,
        "returncode": None,
        "dry_integration": True,
    }


def _dry_snapshot_real_data(repo_root: str) -> Dict[str, Any]:
    """干跑不读取真实 ``data/``。"""
    return {"repo_root": repo_root, "files": {}, "dry_integration": True}


def _dry_restore_real_data(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """干跑无可还原内容。"""
    return {"dry_integration": True, "changed": False}


def _dry_sample_resources(handle: Any) -> Dict[str, Any]:
    """干跑无进程可采样。"""
    return {"cpu_percent": None, "rss_mb": None, "note": "干跑模式不采样进程资源"}


def _dry_cleanup_sandbox(sandbox_root: str, keep: bool = False) -> Dict[str, Any]:
    """干跑保留沙盒，便于人工检查报告与检查点产物。"""
    return {
        "path": sandbox_root,
        "kept": True,
        "removed": False,
        "errors": [],
        "dry_integration": True,
    }


def _dry_journey(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    """干跑旅程：不产生任何调用，返回同结构空统计。"""
    return {"steps": 0, "ok": 0, "failed": 0, "dry_integration": True}


def _owner_module(owner: Any) -> str:
    """取「宿主」的定义模块名：模块取 ``__name__``，类取 ``__module__``。"""
    if isinstance(owner, type):
        return str(getattr(owner, "__module__", "") or "")
    return str(getattr(owner, "__name__", "") or "")


def _is_genuine(owner: Any, current: Any) -> bool:
    """判断当前属性是否仍指向宿主模块里的真实实现。

    真实实现（函数/类/方法）的 ``__module__`` 就是宿主模块；干跑替身定义在本文件，
    外部（如测试 monkeypatch）注入的替身定义在别处。据此可以只替换「还没被替换过」的入口，
    让测试注入的替身优先生效，避免编排层覆盖调用方的注入。
    """
    if current is None:
        return True
    return str(getattr(current, "__module__", "") or "") == _owner_module(owner)


@contextmanager
def _dry_environment(runtime: SimpleNamespace) -> Iterator[None]:
    """以空实现临时替换 service / journeys / client / clock（退出时逐项还原）。

    替换走「模块对象属性」这一与 pytest monkeypatch 相同的路径，因此运行期通过
    ``runtime.service.start_backend`` 之类取用的调用点会自动命中替身；只替换仍指向真实实现
    的入口（已由调用方注入的替身保持不动），退出时还原为进入前的值。
    """
    swaps: List[Tuple[Any, str, Any]] = [
        (runtime.service, "prepare_sandbox", _dry_prepare_sandbox),
        (runtime.service, "start_backend", _dry_start_backend),
        (runtime.service, "stop_backend", _dry_stop_backend),
        (runtime.service, "snapshot_real_data", _dry_snapshot_real_data),
        (runtime.service, "restore_real_data", _dry_restore_real_data),
        (runtime.service, "sample_resources", _dry_sample_resources),
        (runtime.service, "cleanup_sandbox", _dry_cleanup_sandbox),
        (runtime.journeys, "morning", _dry_journey),
        (runtime.journeys, "noon", _dry_journey),
        (runtime.journeys, "evening", _dry_journey),
        (runtime.journeys, "weekly_maintenance", _dry_journey),
        (runtime.client, "RealClient", _DryClient),
        (runtime.clock.ExternalClock, "advance", _dry_advance),
    ]
    applied: List[Tuple[Any, str, Any]] = []
    for owner, name, replacement in swaps:
        current = getattr(owner, name, None)
        if not _is_genuine(owner, current):
            continue
        applied.append((owner, name, current))
        setattr(owner, name, replacement)
    try:
        yield
    finally:
        for owner, name, original in applied:
            setattr(owner, name, original)


RECALL_PROBE_LIMIT = 5


def _probe_recall(
    client: Any, message: str, agent_id: str = "default", day: int = 0
) -> Optional[List[Dict[str, Any]]]:
    """用用户原话做一次关键词召回探测，返回 top-k 记忆（失败返回 ``None``）。

    返回 ``None`` 表示「没有采集到召回」，供 ``reference_metrics`` 判为证据不足，
    不得用空列表冒充「召回了 0 条」。
    """
    try:
        resp = client.request(
            "memory.recall_probe",
            "POST",
            "/api/memories/search",
            "memory_search",
            day,
            json_body={"query": message, "limit": RECALL_PROBE_LIMIT, "agent_id": agent_id},
            retries=0,
        )
    except Exception:
        return None
    if resp is None or getattr(resp, "status_code", 0) != 200:
        return None
    try:
        payload = resp.json()
    except Exception:
        return None
    items = payload.get("memories") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return None
    recalled: List[Dict[str, Any]] = []
    for item in items[:RECALL_PROBE_LIMIT]:
        if isinstance(item, dict):
            metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
            recalled.append(
                {
                    "content": str(item.get("content") or ""),
                    "topic": metadata.get("topic") or item.get("topic"),
                }
            )
        elif isinstance(item, str):
            recalled.append({"content": item})
    return recalled


def _instrument_replies(client: Any, probe_every: int = 1) -> List[Dict[str, Any]]:
    """包装 ``chat`` / ``stream_chat`` 收集回复文本与对应的 top-k 召回。

    旅程只回传统计而不回传文本，这里在编排层做只读采集，不改动 client / journeys 实现；
    每条回复附带 ``recalled``（召回探测结果，失败为 ``None``），供记忆引用类指标使用。

    Args:
        client: ``RealClient`` 或等价替身。
        probe_every: 每多少轮对话做一次召回探针（默认 1；高强度档可调大，
            避免 300 轮/日时探针调用量与原对话量等量）。

    Returns:
        回复记录列表 ``[{"text", "day", "source", "recalled"}]``（持续追加）。
    """
    replies: List[Dict[str, Any]] = []
    every = max(1, int(probe_every or 1))
    counter = {"replies": 0}

    def wrap_sync(original: Any) -> Any:
        def wrapper(message: str, agent_id: str = "default", day: int = 0) -> str:
            # 先取召回再对话：避免本轮对话把用户原话写入记忆后「自证式」命中
            recalled = (
                _probe_recall(client, message, agent_id, day)
                if counter["replies"] % every == 0
                else None
            )
            text = original(message, agent_id, day)
            counter["replies"] += 1
            if text:
                replies.append(
                    {
                        "text": str(text),
                        "day": day,
                        "source": "chat",
                        "recalled": recalled,
                    }
                )
            return text

        return wrapper

    def wrap_stream(original: Any) -> Any:
        def wrapper(message: str, agent_id: str = "default", day: int = 0) -> Dict[str, Any]:
            recalled = (
                _probe_recall(client, message, agent_id, day)
                if (counter["replies"]) % every == 0
                else None
            )
            result = original(message, agent_id, day)
            counter["replies"] += 1
            if isinstance(result, dict) and result.get("content"):
                replies.append(
                    {
                        "text": str(result["content"]),
                        "day": day,
                        "source": "chat_stream",
                        "recalled": recalled,
                    }
                )
            return result

        return wrapper

    for name, wrapper_factory in (("chat", wrap_sync), ("stream_chat", wrap_stream)):
        original = getattr(client, name, None)
        if callable(original):
            try:
                setattr(client, name, wrapper_factory(original))
            except Exception:  # 只读替身不允许赋值时放弃采集，不影响主流程
                continue
    return replies


def _llm_calls_used(client: Any) -> int:
    """按类别统计已发生的 LLM 调用次数（用于 ``--max-llm-calls`` 闸门）。"""
    total = 0
    for record in getattr(client, "records", None) or []:
        category = getattr(record, "category", None)
        if category is None and isinstance(record, dict):
            category = record.get("category")
        if str(category) in LLM_CATEGORIES:
            total += 1
    return total


def _abort_reason(
    config: Any,
    client: Any,
    consecutive_failures: int,
    started: float,
    extra_llm_calls: int = 0,
) -> str:
    """判定是否触发预算/熔断闸门。

    Args:
        config: 真实长跑配置（读取 ``budget_hours`` / ``max_llm_calls`` /
            ``max_consecutive_failures``）。
        client: 当前客户端（统计 LLM 调用次数）。
        consecutive_failures: 当前连续失败轮数。
        started: 运行起始的 ``time.perf_counter()`` 值。
        extra_llm_calls: 被测服务之外的 LLM 调用（用户侧 agent 自身消耗），
            一并计入 ``max_llm_calls`` 闸门，避免「越像真人越容易打爆预算」被漏算。

    Returns:
        中文熔断原因；未触发时返回空串。
    """
    budget_hours = float(getattr(config, "budget_hours", 0.0) or 0.0)
    if budget_hours > 0:
        elapsed_hours = (time.perf_counter() - started) / 3600.0
        if elapsed_hours > budget_hours:
            return f"真实耗时 {elapsed_hours:.3f} 小时超过预算 {budget_hours} 小时"

    max_calls = int(getattr(config, "max_llm_calls", 0) or 0)
    if max_calls > 0:
        used = _llm_calls_used(client) + max(0, int(extra_llm_calls or 0))
        if used > max_calls:
            return f"LLM 调用 {used} 次（含用户 agent）超过上限 {max_calls} 次"

    limit = int(getattr(config, "max_consecutive_failures", 0) or 0)
    if limit > 0 and consecutive_failures >= limit:
        return f"连续 {consecutive_failures} 轮失败，达到上限 {limit} 轮"
    return ""


def _collect_checkpoint(
    runtime: SimpleNamespace,
    client: Any,
    handle: Any,
    day: int,
    truth: List[Dict[str, Any]],
    run_errors: List[str],
    target_day: Optional[int] = None,
) -> Dict[str, Any]:
    """采集一个检查点：衰减一致性 / 召回质量 / 上下文摘要 / 库体积。

    单项失败只登记 ``run_errors`` 并把该键置 ``None``，不中断长跑。

    ``target_day`` 是计划检查点日，``day`` 是实际采集日（``stride>1`` 时多个计划点会
    落到同一次推进上）；两者都记录，避免报告里出现多个同名检查点。
    """
    checkpoint: Dict[str, Any] = {
        "day": int(day),
        "collected_day": int(day),
        "target_day": int(day if target_day is None else target_day),
    }
    collectors = (
        ("decay", lambda: runtime.metrics.decay_conformance(client, day, truth)),
        ("recall", lambda: runtime.metrics.recall_report(client, day, truth)),
        ("context", lambda: runtime.metrics.context_report(client, day)),
        ("storage", lambda: runtime.metrics.db_growth(handle.data_root)),
    )
    for key, collector in collectors:
        try:
            checkpoint[key] = collector()
        except Exception as exc:
            checkpoint[key] = None
            run_errors.append(
                f"day={day} 指标 {key} 采集失败: {type(exc).__name__}: {exc}"
            )
    return checkpoint


def _run_cycle_audit(
    runtime: SimpleNamespace,
    config: Any,
    sandbox_root: str,
    handle: Any,
    cycle: int,
    day_range: List[int],
    results: Dict[str, Any],
) -> None:
    """冻结一轮快照并做周期审计；任何异常只登记 ``audit_degraded``，不阻断长跑。

    dry-run 由 ``config.audit_dry_run`` 交由 ``run_cycle_audit`` 内部决定（不传额外参数）。
    """
    try:
        snapshot_dir = runtime.freeze_snapshot(
            handle.data_root,
            os.path.join(sandbox_root, "audit_snapshots"),
            cycle,
            day_range,
        )
        result = runtime.run_cycle_audit(snapshot_dir, config)
    except Exception as exc:
        detail = f"cycle={cycle} 审计失败（audit_degraded）: {type(exc).__name__}: {exc}"
        results["audit_degraded"].append(detail)
        _log("WARN", detail)
        return

    results["audit"]["cycles"].append(result.to_dict())
    results["audit"]["files"].append(
        os.path.join(snapshot_dir, f"audit_cycle_{cycle}.json")
    )
    _log(
        "INFO",
        f"第 {cycle} 周期审计完成：{result.verdict}"
        f"（加权 {result.weighted_score}，硬闸门 {'触发' if result.hard_gate else '未触发'}）",
    )


def _state_dir_of(config: Any) -> str:
    """状态目录：优先 ``--state-dir``，否则 ``<data_root>/run``（只算路径）。"""
    explicit = str(getattr(config, "state_dir", "") or "").strip()
    if explicit:
        return os.path.abspath(explicit)
    return state_module.default_state_dir(str(getattr(config, "data_root", "") or ""))


def _build_run_state(config: Any, state_dir: str) -> state_module.RunState:
    """构造初始断点；生效参数放进 ``params``，续跑与面板都以此为准。"""
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return state_module.RunState(
        run_id=f"rs-{stamp}",
        status=state_module.STATUS_RUNNING,
        started_at=datetime.now().isoformat(timespec="seconds"),
        target_days=int(getattr(config, "days", 0) or 0),
        stride=int(getattr(config, "stride", 1) or 1),
        turns_per_day=int(getattr(config, "turns_per_day", 0) or 0),
        params={
            "data_root": str(getattr(config, "data_root", "") or ""),
            "state_dir": state_dir,
            "days": int(getattr(config, "days", 0) or 0),
            "stride": int(getattr(config, "stride", 1) or 1),
            "audit_every": int(getattr(config, "audit_every", 0) or 0),
            "turns_per_day": int(getattr(config, "turns_per_day", 0) or 0),
            "user_agent": str(getattr(config, "user_agent", "") or ""),
            "hybrid_every": int(getattr(config, "hybrid_every", 0) or 0),
            "probe_every": int(getattr(config, "probe_every", 1) or 1),
            "max_llm_calls": int(getattr(config, "max_llm_calls", 0) or 0),
            "budget_hours": float(getattr(config, "budget_hours", 0.0) or 0.0),
            "seed": int(getattr(config, "seed", 0) or 0),
        },
    )


def _metrics_snapshot(
    runtime: SimpleNamespace,
    records: List[Any],
    results: Dict[str, Any],
    state: state_module.RunState,
) -> Dict[str, Any]:
    """面板指标快照：总量取断点计数，延迟/错误只用最近窗口（避免全量排序）。"""
    window = records[-METRICS_WINDOW:]
    snapshot: Dict[str, Any] = {
        "status": state.status,
        "iteration": state.iteration,
        "day": state.day,
        "calls": state.calls,
        "turns": state.turns,
        "llm_calls": state.llm_calls,
        "failures": state.fail,
        "updated_at": state.updated_at,
        "window": len(window),
    }
    try:
        latency = runtime.metrics.latency_summary(window)
        snapshot["overall"] = latency.get("overall") or {}
        snapshot["by_category"] = latency.get("by_category") or {}
    except Exception:
        snapshot["overall"] = {}
        snapshot["by_category"] = {}
    try:
        errors = runtime.metrics.error_breakdown(window)
        snapshot["errors"] = errors.get("by_error_kind") or {}
    except Exception:
        snapshot["errors"] = {}
    cycles = (results.get("audit") or {}).get("cycles") or []
    snapshot["audit"] = {
        "cycles": len(cycles),
        "last_verdict": str((cycles[-1] or {}).get("verdict") or "") if cycles else "",
        "degraded": len(results.get("audit_degraded") or []),
    }
    return snapshot


class _RunControl:
    """编排侧控制面：轮询暂停/停止、按轮落盘断点与证据、优雅收尾。

    ``poll()`` 在收到 ``pause`` 时**阻塞**等待 ``resume`` / ``stop``，因此既能在
    轮次边界调用，也能作为旅程的 ``on_turn`` 回调在对话轮内调用。
    """

    def __init__(
        self,
        store: state_module.StateStore,
        watcher: state_module.ControlWatcher,
        state: state_module.RunState,
        agent: Any = None,
        pause_poll_s: float = 1.0,
    ) -> None:
        self.store = store
        self.watcher = watcher
        self.state = state
        self.agent = agent
        self.pause_poll_s = max(0.05, float(pause_poll_s or 1.0))
        self.record_cursor = 0
        self.truth_cursor = 0
        self.pauses = 0
        self.stop_requested = False
        # 续跑基线：本次进程只累加新增量，面板/报告仍显示跨进程的真实累计值
        self.base_calls = int(state.calls)
        self.base_ok = int(state.ok)
        self.base_fail = int(state.fail)
        self.base_llm = int(state.llm_calls)
        self.base_agent_llm = int(state.agent_llm_calls)
        self.base_agent_failures = int(state.agent_failures)

    def poll(self) -> str:
        """处理一条控制指令；返回 ``stop`` 或空串（``pause`` 在内部阻塞处理）。"""
        command = self.watcher.poll()
        if command == state_module.COMMAND_PAUSE:
            return self._pause()
        if command == state_module.COMMAND_STOP:
            self.stop_requested = True
            return "stop"
        return ""

    def _pause(self) -> str:
        """挂起主流程，直到收到 ``resume``（返回空串）或 ``stop``（返回 ``stop``）。"""
        self.pauses += 1
        self.state.status = state_module.STATUS_PAUSED
        self.store.save_state(self.state)
        _log("INFO", "控制面：已暂停（仪表盘点「继续」或「停止」后可恢复）")
        while True:
            command = self.watcher.poll()
            if command == state_module.COMMAND_RESUME:
                self.state.status = state_module.STATUS_RUNNING
                self.store.save_state(self.state)
                _log("INFO", "控制面：已继续")
                return ""
            if command == state_module.COMMAND_STOP:
                self.stop_requested = True
                return "stop"
            time.sleep(self.pause_poll_s)

    def sync(
        self,
        *,
        iteration: int,
        day: int,
        turns: int,
        client: Any,
        truth: List[Dict[str, Any]],
        runtime: SimpleNamespace,
        results: Dict[str, Any],
        checkpoint_index: Optional[int] = None,
        audit_cycle: Optional[int] = None,
    ) -> None:
        """更新断点计数、追加新增调用/真值、写面板指标快照。

        计数以**本次进程的 records** 为增量、以构造时的断点为基线累加，
        所以续跑后面板与报告仍显示跨进程的真实总量。
        """
        records = list(getattr(client, "records", None) or [])
        ok_now = sum(1 for record in records if getattr(record, "ok", False))
        self.state.iteration = int(iteration)
        self.state.day = int(day)
        self.state.turns = int(turns)
        self.state.calls = self.base_calls + len(records)
        self.state.ok = self.base_ok + ok_now
        self.state.fail = self.base_fail + (len(records) - ok_now)
        self.state.llm_calls = self.base_llm + _llm_calls_used(client)
        self.state.agent_llm_calls = self.base_agent_llm + int(
            getattr(self.agent, "llm_calls", 0) or 0
        )
        self.state.agent_failures = self.base_agent_failures + int(
            getattr(self.agent, "failures", 0) or 0
        )
        if checkpoint_index is not None:
            self.state.checkpoint_index = int(checkpoint_index)
        if audit_cycle is not None:
            self.state.audit_cycle = int(audit_cycle)
        new_records = [
            record.to_dict()
            for record in records[self.record_cursor:]
            if hasattr(record, "to_dict")
        ]
        self.store.append_calls(new_records)
        self.record_cursor = len(records)
        self.store.append_truth(truth[self.truth_cursor:])
        self.truth_cursor = len(truth)
        self.store.save_state(self.state)
        self.store.write_metrics(_metrics_snapshot(runtime, records, results, self.state))

    def finish(self, status: str, reason: str = "") -> None:
        """落盘终态（完成 / 停止 / 熔断 / 异常），供续跑与面板判定。"""
        self.state.status = status or state_module.STATUS_STOPPED
        if reason:
            self.state.abort_reason = reason
        self.store.save_state(self.state)
        # 面板指标快照是上一轮写的，这里同步终态，避免面板停留在 running
        metrics = self.store.read_metrics()
        if metrics:
            metrics["status"] = self.state.status
            metrics["updated_at"] = self.state.updated_at
            self.store.write_metrics(metrics)


def _drive(
    runtime: SimpleNamespace,
    config: Any,
    plan: Any,
    client: Any,
    persona: Any,
    handle: Any,
    sandbox_root: str,
    results: Dict[str, Any],
    started: float,
    control: Optional[_RunControl] = None,
    user_agent: Any = None,
) -> List[Dict[str, Any]]:
    """主循环：按 ``--stride`` 推进模拟日，采集检查点、周期审计并执行熔断/控制面判定。

    与控制面的关系：
        - 每轮开始与每个对话轮开始都会 ``control.poll()``（暂停阻塞、停止返回 ``stop``）；
        - 停止通过 ``RunStopped`` 从旅程内部冒泡到本函数，以 ``stopped`` 状态优雅收尾，
          不推进时钟，因此续跑会重做当天（调用可重复，记忆真值由去重与真值文件保持一致）。

    Args:
        runtime: 运行期模块命名空间。
        config: 真实长跑配置（``resume_iteration`` 为断点续跑起点）。
        plan: ``plan.build_plan`` 的执行计划（提供轮次与检查点集合）。
        client: 调用器（真实或替身）。
        persona: 人格实例（``Persona``）。
        handle: 后端句柄（提供沙盒 ``data/`` 路径）。
        sandbox_root: 沙盒根目录。
        results: 结果字典（就地填充）。
        started: 运行起始 ``time.perf_counter()``。
        control: 控制面（``None`` 表示不落盘、不可暂停，用于纯干跑单测）。
        user_agent: 对话发起方（``scripted`` / ``llm`` / ``hybrid``）。

    Returns:
        记忆真值列表 ``truth``（供衰减/召回口径比对）。
    """
    days = int(config.days)
    stride = int(config.stride)
    audit_every = int(config.audit_every)
    run_errors: List[str] = results["run_errors"]
    bodies = ("morning", "noon", "evening")
    targets = list(plan.checkpoints)

    clock = runtime.clock.ExternalClock(handle.data_root)
    start_iteration = max(0, int(getattr(config, "resume_iteration", 0) or 0))
    if start_iteration > 0:
        clock.elapsed_days = min(start_iteration * stride, days)
        _log("INFO", f"断点续跑：从第 {start_iteration} 轮（约第 {clock.elapsed_days} 天）继续")
        recorded_day = int(getattr(control.state, "day", 0) or 0) if control else 0
        # 末段 stride 被 days 裁剪时 iteration×stride 会大于 days，已完成时不提示
        if (
            recorded_day
            and recorded_day != clock.elapsed_days
            and start_iteration < int(plan.iterations)
        ):
            _log(
                "WARN",
                f"断点天数与推算不一致（state.day={recorded_day}，"
                f"iteration×stride={clock.elapsed_days}），以推算值为准",
            )

    truth: List[Dict[str, Any]] = (
        control.store.load_truth() if (control is not None and start_iteration) else []
    )
    if control is not None:
        control.truth_cursor = len(truth)
    total_turns = int(control.state.turns) if control is not None else 0

    # 续跑水位：已完成检查点与审计周期不重采、不重跑（避免覆盖既有周期快照）
    target_index = int(getattr(control.state, "checkpoint_index", 0) or 0) if control else 0
    cycle = int(getattr(control.state, "audit_cycle", 0) or 0) if control else 0
    next_audit = (cycle + 1) * audit_every if audit_every > 0 else 0
    consecutive_failures = 0

    progress = {
        "iteration": start_iteration,
        "day": int(getattr(clock, "elapsed_days", 0)),
        "turns": total_turns,
        "pending": 0,
    }
    round_turns = {"value": 0}

    def _flush_progress() -> None:
        """按节流把日内进度写入断点与面板（失败只登记，不打断长跑）。"""
        if control is None:
            return
        try:
            control.sync(
                iteration=progress["iteration"],
                day=progress["day"],
                turns=progress["turns"],
                client=client,
                truth=truth,
                runtime=runtime,
                results=results,
                checkpoint_index=target_index,
                audit_cycle=cycle,
            )
        except Exception as exc:
            run_errors.append(f"日内进度落盘失败: {type(exc).__name__}: {exc}")

    def on_turn() -> str:
        """轮内回调：节流落盘 + 控制面轮询（暂停阻塞后继续，停止返回 ``stop``）。"""
        if control is None:
            return ""
        progress["pending"] += 1
        if progress["pending"] >= STATE_FLUSH_TURNS:
            progress["pending"] = 0
            _flush_progress()
        reason = control.poll()
        if reason:
            return reason
        round_turns["value"] += 1
        progress["turns"] += 1
        return ""

    for index in range(start_iteration, int(plan.iterations)):
        day = index * stride
        progress["iteration"] = index
        progress["day"] = day
        round_turns["value"] = 0
        if control is not None and control.poll() == "stop":
            return _stop_drive(
                control,
                results,
                index,
                int(clock.elapsed_days),
                total_turns,
                truth,
                client,
                runtime,
            )

        history: List[Dict[str, str]] = []
        day_turns = 0
        failed = 0
        stopped = False
        for name in bodies:
            try:
                stats = getattr(runtime.journeys, name)(
                    client,
                    persona,
                    config,
                    day,
                    truth,
                    user_agent=user_agent,
                    history=history,
                    on_turn=on_turn,
                )
                if isinstance(stats, dict):
                    day_turns += int(stats.get("chat_turns") or 0)
            except state_module.RunStopped:
                stopped = True
                break
            except Exception as exc:
                failed += 1
                run_errors.append(
                    f"day={day} 段={name} 异常: {type(exc).__name__}: {exc}"
                )
        # 有控制面时以轮内回调计数为准（与真实 journey 的 on_turn 一一对应）；
        # 纯 dry/无控制面时回落到 journey 返回的 chat_turns
        total_turns += round_turns["value"] if control is not None else day_turns
        if stopped:
            return _stop_drive(
                control,
                results,
                index,
                int(clock.elapsed_days),
                total_turns,
                truth,
                client,
                runtime,
            )

        if (index + 1) % 7 == 0:
            try:
                runtime.journeys.weekly_maintenance(client, config, day, truth)
            except Exception as exc:
                failed += 1
                run_errors.append(
                    f"day={day} 周维护异常: {type(exc).__name__}: {exc}"
                )

        results["rounds"] = int(results.get("rounds") or 0) + 1
        consecutive_failures = consecutive_failures + 1 if failed else 0

        reason = _abort_reason(
            config,
            client,
            consecutive_failures,
            started,
            extra_llm_calls=int(getattr(user_agent, "llm_calls", 0) or 0),
        )
        if reason:
            results["status"] = "aborted_by_budget"
            results["abort_reason"] = reason
            _log("WARN", f"预算/熔断触发，提前结束：{reason}")
            if control is not None:
                control.sync(
                    iteration=index + 1,
                    day=int(clock.elapsed_days),
                    turns=total_turns,
                    client=client,
                    truth=truth,
                    runtime=runtime,
                    results=results,
                    checkpoint_index=target_index,
                    audit_cycle=cycle,
                )
            return truth

        step = min(stride, days - int(getattr(clock, "elapsed_days", 0)))
        if step <= 0:
            break
        advance_stats = clock.advance(step) or {}
        advance_errors = list(advance_stats.get("errors") or [])
        if advance_errors:
            results["clock_degraded"] = True
            results["clock_error_count"] = int(results.get("clock_error_count") or 0) + len(
                advance_errors
            )
            for detail in advance_errors:
                if len(results.setdefault("clock_errors", [])) >= 50:
                    break
                results["clock_errors"].append(f"第{day}天推进后: {detail}")
        elapsed = int(getattr(clock, "elapsed_days", 0))

        while target_index < len(targets) and elapsed >= targets[target_index]:
            results["checkpoints"].append(
                _collect_checkpoint(
                    runtime,
                    client,
                    handle,
                    elapsed,
                    truth,
                    run_errors,
                    targets[target_index],
                )
            )
            target_index += 1

        while audit_every > 0 and next_audit <= days and elapsed >= next_audit:
            cycle += 1
            _run_cycle_audit(
                runtime,
                config,
                sandbox_root,
                handle,
                cycle,
                [max(1, next_audit - audit_every + 1), next_audit],
                results,
            )
            next_audit += audit_every

        if control is not None:
            control.sync(
                iteration=index + 1,
                day=elapsed,
                turns=total_turns,
                client=client,
                truth=truth,
                runtime=runtime,
                results=results,
                checkpoint_index=target_index,
                audit_cycle=cycle,
            )

    return truth


def _stop_drive(
    control: Optional[_RunControl],
    results: Dict[str, Any],
    iteration: int,
    day: int,
    turns: int,
    truth: List[Dict[str, Any]],
    client: Any = None,
    runtime: Optional[SimpleNamespace] = None,
) -> List[Dict[str, Any]]:
    """控制面要求停止时的统一收尾：先补落证据与断点，再标记 ``stopped`` 并返回真值。"""
    results["status"] = "stopped"
    results["abort_reason"] = "控制面要求停止"
    _log("WARN", f"控制面：已在第 {day} 天（已完成 {iteration} 轮）停止，可用 --resume 续跑")
    if control is not None:
        control.state.iteration = int(iteration)
        control.state.day = int(day)
        control.state.turns = int(turns)
        if client is not None and runtime is not None:
            try:
                control.sync(
                    iteration=iteration,
                    day=day,
                    turns=turns,
                    client=client,
                    truth=truth,
                    runtime=runtime,
                    results=results,
                )
            except Exception as exc:
                results["run_errors"].append(
                    f"停止时落盘失败: {type(exc).__name__}: {exc}"
                )
        control.store.save_state(control.state)
    return truth


def _persona_metrics(
    runtime: SimpleNamespace,
    replies: List[Dict[str, Any]],
    run_errors: List[str],
    seed: int = 0,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """计算人格一致性与记忆塑造指标（空语料时如实标记证据不足）。

    Returns:
        ``(persona 块, shaping 块)``。
    """
    try:
        profile = runtime.persona_consistency.load_profile()
    except Exception as exc:
        run_errors.append(f"人格档案加载失败: {type(exc).__name__}: {exc}")
        return {}, {}

    persona: Dict[str, Any] = {}
    shaping: Dict[str, Any] = {}
    try:
        mentions = runtime.persona_consistency.extract_mentions(replies, profile)
        persona["stability"] = runtime.persona_consistency.fact_stability(mentions, profile)
        persona["voice"] = runtime.persona_consistency.voice_features(replies, profile)
    except Exception as exc:
        run_errors.append(f"人格一致性指标失败: {type(exc).__name__}: {exc}")
    try:
        recalled = [reply.get("recalled") for reply in replies]
        reference = runtime.memory_shaping.reference_metrics(replies, recalled, profile)
        series = reference.get("cited_series") or []
        if series:
            low, high = runtime.persona_consistency.bootstrap_ci(
                series, seed=int(seed or 0)
            )
            reference["reference_rate_ci95"] = [low, high]
        shaping["reference"] = reference
        shaping["personalization"] = runtime.memory_shaping.personalization_rate(replies)
        shaping["conflicts"] = runtime.memory_shaping.conflict_events(replies, profile)
    except Exception as exc:
        run_errors.append(f"记忆塑造指标失败: {type(exc).__name__}: {exc}")
    return persona, shaping


def _finalize(
    runtime: SimpleNamespace,
    results: Dict[str, Any],
    client: Any,
    replies: List[Dict[str, Any]],
) -> None:
    """收敛统计口径：延迟 / 错误 / token、检查点视图、人格与塑造、周期聚合。"""
    run_errors: List[str] = results["run_errors"]
    records = list(getattr(client, "records", None) or []) if client is not None else []
    results["calls"] = records
    for key, func in (
        ("latency", lambda: runtime.metrics.latency_summary(records)),
        ("errors", lambda: runtime.metrics.error_breakdown(records)),
        ("tokens", lambda: runtime.metrics.token_estimate(records)),
    ):
        try:
            results[key] = func()
        except Exception as exc:
            results[key] = {}
            run_errors.append(f"指标 {key} 汇总失败: {type(exc).__name__}: {exc}")

    checkpoints = results["checkpoints"]
    results["recall"] = [item["recall"] for item in checkpoints if item.get("recall")]
    results["decay"] = [item["decay"] for item in checkpoints if item.get("decay")]
    results["context"] = [item["context"] for item in checkpoints if item.get("context")]
    if checkpoints:
        results["storage"] = {
            "growth": checkpoints[-1].get("storage"),
            "checkpoints": len(checkpoints),
        }

    persona, shaping = _persona_metrics(
        runtime, replies, run_errors, seed=int((results.get("meta") or {}).get("seed") or 0)
    )
    results["persona"] = persona
    results["shaping"] = shaping

    cycles = results["audit"]["cycles"]
    try:
        results["audit"]["trend"] = (
            runtime.aggregate_cycles(cycles)
            if cycles
            else {"cycles": 0, "verdict": "N/A（本次无审计周期）"}
        )
    except Exception as exc:
        results["audit"]["trend"] = {}
        run_errors.append(f"周期聚合失败: {type(exc).__name__}: {exc}")


def _write_report(
    runtime: SimpleNamespace,
    results: Dict[str, Any],
    sandbox_root: str,
    keep_sandbox: bool,
    resume: bool = False,
) -> Dict[str, str]:
    """写 ``report.md`` / ``metrics.json``（在清理之后调用，报告内可包含清理结果）。

    沙盒保留时写入 ``<sandbox>/report/``；续跑时改写到
    ``<sandbox>/report_resume_<时间戳>/``，避免覆盖上一次运行的报告。
    沙盒会被删除时改写到仓库临时目录 ``.trae/tmp/real_sim_reports/<时间戳>/``，
    避免交付物随沙盒一起消失。

    Args:
        runtime: 运行期模块命名空间。
        results: 结果字典。
        sandbox_root: 沙盒根目录。
        keep_sandbox: 沙盒是否保留。
        resume: 是否为断点续跑（是则报告单独成目录）。

    Returns:
        ``report.write_report`` 的返回值；失败时返回空字典。
    """
    if keep_sandbox:
        if resume:
            target = os.path.join(
                sandbox_root, "report_resume_" + datetime.now().strftime("%Y%m%d_%H%M%S")
            )
        else:
            target = os.path.join(sandbox_root, "report")
    else:
        target = os.path.join(
            _REPO_ROOT,
            ".trae",
            "tmp",
            "real_sim_reports",
            datetime.now().strftime("%Y%m%d_%H%M%S"),
        )
    try:
        return runtime.report.write_report(results, target)
    except Exception as exc:
        results["run_errors"].append(f"报告写入失败: {type(exc).__name__}: {exc}")
        return {}


def _should_keep_sandbox(keep_sandbox: bool, status: str) -> bool:
    """沙盒保留判定：显式保留，或状态非正常完成。

    断点默认在 ``<data_root>/run/``，删掉沙盒就无法 ``--resume``；因此
    ``stopped`` / ``aborted_by_budget`` / ``error`` 一律保留（``completed`` 仍尊重显式开关）。

    Args:
        keep_sandbox: 用户是否显式要求保留（``--keep-sandbox`` 或干跑）。
        status: 本次运行终态。

    Returns:
        是否保留沙盒。
    """
    if keep_sandbox:
        return True
    return str(status) in ("stopped", "aborted_by_budget", "error")


def _execute(config: Any, runtime: SimpleNamespace, dry: bool) -> Dict[str, Any]:
    """编排主体：预检 → 沙盒 → 快照 → 起服务 → 主循环 → 收敛 → 报告 → 停服/还原/清理。

    副作用由 ``try/finally`` 保证：无论中途是否异常，都会停后端、还原真实数据、清理沙盒。

    Args:
        config: 真实长跑配置。
        runtime: 运行期模块命名空间。
        dry: 是否干跑接线模式。

    Returns:
        ``results`` 字典（供测试断言与报告渲染）。
    """
    started = time.perf_counter()
    plan = runtime.plan.build_plan(config)

    results: Dict[str, Any] = {
        "meta": _meta_of(config),
        "mode": "dry_integration" if dry else "real",
        "status": "running",
        "rounds": 0,
        "plan": plan.to_dict(),
        "checkpoints": [],
        "decay": [],
        "recall": [],
        "context": [],
        "storage": {},
        "calls": [],
        "audit": {"cycles": [], "trend": {}, "files": []},
        "audit_degraded": [],
        "clock_errors": [],
        "clock_error_count": 0,
        "clock_degraded": False,
        "run_errors": [],
    }

    # 干跑模式只做离线静态检查（零网络）；真实模式做 httpx 轻量判活
    checks = (
        runtime.preflight.static_check(config, require_vector_dependency=False)
        if dry
        else runtime.preflight.check_services(config)
    )
    results["preflight"] = checks
    try:
        runtime.preflight.assert_ready(checks)
    except RuntimeError as exc:
        results["status"] = "preflight_failed"
        results["abort_reason"] = str(exc)
        _log("ERROR", f"前置检查未通过，未创建沙盒：{exc}")
        return results

    keep_sandbox = bool(dry or getattr(config, "keep_sandbox", False))
    sandbox_root = ""
    snapshot: Dict[str, Any] = {}
    handle: Any = None
    client: Any = None
    replies: List[Dict[str, Any]] = []
    dashboard: Any = None
    control: Optional[_RunControl] = None

    try:
        sandbox_root = runtime.service.prepare_sandbox(config, repo_root=_REPO_ROOT)
        results["meta"]["sandbox_root"] = sandbox_root

        # 断点/控制面/面板：状态目录与沙盒同源，续跑时沿用同一份 state.json
        state_dir = _state_dir_of(config)
        store = state_module.StateStore(state_dir)
        store.ensure()
        resumed = store.load_state() if bool(getattr(config, "resume", False)) else None
        state = resumed if resumed is not None else _build_run_state(config, state_dir)
        state.status = state_module.STATUS_RUNNING
        store.write_info({"run_id": state.run_id, **state.params})
        results["meta"]["state_dir"] = state_dir
        _log("INFO", f"状态目录：{state_dir}（断点 {state.iteration} 轮）")
        port = int(getattr(config, "dashboard_port", 0) or 0)
        if port > 0:
            from scripts.real_sim.dashboard import start_dashboard

            dashboard = start_dashboard(state_dir, port=port)
            if dashboard is None:
                _log("WARN", f"仪表盘端口 {port} 启动失败，长跑继续（无面板）")
            else:
                results["dashboard"] = dashboard.url
                _log("INFO", f"仪表盘：{dashboard.url}（只读状态，可暂停 / 继续 / 停止）")
        backend = str(getattr(config, "sandbox_vector_backend", "") or "milvus_lite")
        shared = bool(getattr(config, "allow_shared_vector_store", False)) and backend in (
            "weaviate",
            "qdrant",
            "milvus",
        )
        banner = f"沙盒向量后端 {backend}；数据根 {os.path.join(sandbox_root, 'data')}"
        dedicated = str(getattr(config, "sandbox_weaviate_url", "") or "").strip()
        if dedicated:
            banner += f"；专用沙盒 Weaviate {dedicated}（collection 加 Sandbox 后缀）"
        elif shared:
            banner += "；已授权共享向量库，collection 加 Sandbox 后缀（仍写入共享实例）"
        _log("INFO", banner)
        snapshot = runtime.service.snapshot_real_data(_REPO_ROOT)
        handle = runtime.service.start_backend(config, sandbox_root)
        results["meta"]["backend"] = (
            handle.to_dict() if hasattr(handle, "to_dict") else {"pid": getattr(handle, "pid", 0)}
        )
        client = runtime.client.RealClient(config)
        persona = runtime.Persona(seed=int(config.seed))
        if dry:
            # 干跑必须零网络：把用户侧 agent 强制收敛为脚本实现
            user_agent = user_agent_module.ScriptedUserAgent(seed=int(config.seed))
            if str(getattr(config, "user_agent", "scripted")) != "scripted":
                _log("INFO", "干跑模式：用户侧 agent 强制为 scripted（保持零网络）")
        else:
            user_agent = user_agent_module.build_user_agent(config)
        watcher = state_module.ControlWatcher(store)
        control = _RunControl(
            store,
            watcher,
            state,
            user_agent,
            pause_poll_s=float(getattr(config, "pause_poll_s", 1.0) or 1.0),
        )
        store.save_state(state)
        agent_kind = str(getattr(user_agent, "name", "unknown"))
        if agent_kind != user_agent_module.USER_AGENT_SCRIPTED:
            _log("INFO", f"用户侧 agent：{agent_kind}（会额外产生模型调用，计入 agent_llm_calls）")
        replies = _instrument_replies(
            client, probe_every=int(getattr(config, "probe_every", 1) or 1)
        )

        try:
            truth = _drive(
                runtime,
                config,
                plan,
                client,
                persona,
                handle,
                sandbox_root,
                results,
                started,
                control=control,
                user_agent=user_agent,
            )
            results["truth"] = {"memories": len(truth)}
        finally:
            _finalize(runtime, results, client, replies)

        results["resources"] = dict(runtime.service.sample_resources(handle) or {})
        if results["status"] == "running":
            results["status"] = "completed"
    except KeyboardInterrupt:  # Ctrl+C：保留断点，允许 --resume 续跑
        results["status"] = "stopped"
        results["abort_reason"] = "用户中断（Ctrl+C），可用 --resume 续跑"
        _log("WARN", "收到 Ctrl+C：保留断点与沙盒，可用 --resume 续跑")
    except Exception as exc:  # 起服务/主流程异常：记录并进入清理
        results["status"] = "error"
        results["run_errors"].append(f"编排异常: {type(exc).__name__}: {exc}")
        _log("ERROR", f"编排异常：{type(exc).__name__}: {exc}")
    finally:
        if control is not None:
            try:
                control.finish(
                    str(results.get("status") or state_module.STATUS_STOPPED),
                    str(results.get("abort_reason") or ""),
                )
            except Exception as exc:
                results["run_errors"].append(
                    f"断点落盘失败: {type(exc).__name__}: {exc}"
                )
        if dashboard is not None:
            try:
                from scripts.real_sim.dashboard import stop_dashboard

                stop_dashboard(dashboard)
            except Exception:
                dashboard = None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
        if handle is not None:
            results["stop"] = runtime.service.stop_backend(handle)
        results["protection"] = (
            runtime.service.restore_real_data(snapshot)
            if snapshot
            else {"skipped": "真实数据快照未建立，跳过还原"}
        )
        resources = dict(results.get("resources") or {})
        resources["elapsed_s"] = round(time.perf_counter() - started, 2)
        results["resources"] = resources
        if sandbox_root:
            status = str(results.get("status") or "")
            effective_keep = _should_keep_sandbox(keep_sandbox, status)
            if effective_keep and not keep_sandbox:
                _log("WARN", "沙盒与断点已保留（状态非正常完成，便于 --resume 续跑）")
                results["sandbox_retained"] = True
            results["cleanup"] = runtime.service.cleanup_sandbox(
                sandbox_root, keep=effective_keep
            )
            results["report"] = _write_report(
                runtime,
                results,
                sandbox_root,
                effective_keep,
                resume=bool(getattr(config, "resume", False)),
            )

    return results


def run_real(config: Any) -> Dict[str, Any]:
    """真实编排入口：干跑接线模式或（显式确认后的）真实长跑。

    流程与接线口径：
        1. 预检 ``check_services`` → ``assert_ready``（干跑模式改走 ``static_check``，零网络）；
        2. ``prepare_sandbox`` → ``snapshot_real_data`` → ``start_backend``，
           以 ``try/finally`` 保证 ``stop_backend`` + ``restore_real_data`` + ``cleanup_sandbox``；
        3. 主循环 ``iterations = ceil(days / stride)``，每轮 ``morning`` / ``noon`` / ``evening``，
           每 7 轮一次 ``weekly_maintenance``，每轮结束 ``ExternalClock.advance(step)``；
        4. 检查点取 ``plan.build_plan(config).checkpoints``，用指针 while 触发，
           指标写入 ``results["checkpoints"]``；
        5. 每跨 ``audit_every`` 天：``freeze_snapshot`` → ``run_cycle_audit``，
           异常只记 ``audit_degraded``；
        6. 预算/熔断：``budget_hours`` / ``max_llm_calls`` / ``max_consecutive_failures``
           任一触发即置 ``results["status"] = "aborted_by_budget"`` 并跳出；
        7. 收尾：``latency_summary`` / ``error_breakdown`` / ``token_estimate``、
           人格与塑造指标、``aggregate_cycles``、``sample_resources``、
           ``write_report`` 写入 ``<sandbox>/report/``。

    Args:
        config: 已校验的 ``RealSimConfig``（干跑模式由 ``_apply_run_mode`` 置
            ``dry_integration=True``）。

    Returns:
        ``results`` 字典。
    """
    dry = bool(getattr(config, "dry_integration", False))
    runtime = _load_runtime()
    if not dry:
        return _execute(config, runtime, dry=False)
    with _dry_environment(runtime):
        return _execute(config, runtime, dry=True)


# --------------------------------------------------------------------------- #
# 终端摘要与退出码
# --------------------------------------------------------------------------- #


def _print_run_summary(results: Dict[str, Any]) -> None:
    """打印编排结果的中文摘要（状态、检查点、审计、报告路径）。"""
    mode = "干跑接线" if results.get("mode") == "dry_integration" else "真实长跑"
    status = str(results.get("status") or "")
    print("")
    print(f"【编排结果：{mode}】")
    print("=" * 72)
    print(f"运行状态        {status}")
    print(f"完成轮次        {results.get('rounds')} 轮")
    state_dir = (results.get("meta") or {}).get("state_dir")
    if state_dir:
        print(f"断点/控制面     {os.path.join(state_dir, 'state.json')}")
    if results.get("dashboard"):
        print(f"仪表盘          {results.get('dashboard')}")
    print(f"检查点          {len(results.get('checkpoints') or [])} 个")
    for checkpoint in results.get("checkpoints") or []:
        decay = checkpoint.get("decay") or {}
        storage = checkpoint.get("storage") or {}
        print(
            f"  - day {checkpoint.get('day')}: "
            f"衰减最大误差 {decay.get('max_abs_error', '未采集')}，"
            f"库体积 {storage.get('total_bytes', '未采集')} 字节"
        )
    cycles = results.get("audit", {}).get("cycles") or []
    print(f"审计周期        {len(cycles)} 个")
    for cycle in cycles:
        print(
            f"  - 第 {cycle.get('cycle')} 周期：{cycle.get('verdict')}"
            f"（加权 {cycle.get('weighted_score')}）"
        )
    trend = (results.get("audit") or {}).get("trend") or {}
    if trend.get("verdict"):
        print(f"聚合总评定      {trend.get('verdict')}")
    if results.get("abort_reason"):
        print(f"熔断/阻断原因   {results.get('abort_reason')}")
    for detail in results.get("audit_degraded") or []:
        print(f"审计降级        {detail}")
    if results.get("clock_error_count"):
        flag = "（clock_degraded：时间推进证据不完整）" if results.get("clock_degraded") else ""
        print(
            f"时钟回拨异常    {results.get('clock_error_count')} 次{flag}"
            "（详见 metrics.json 的 clock_errors）"
        )
    report = results.get("report") or {}
    if report.get("report_md"):
        print(f"报告            {report.get('report_md')}")
        print(f"指标            {report.get('metrics_json')}")
    errors = results.get("run_errors") or []
    if errors:
        print(f"运行期问题      {len(errors)} 条（详见 metrics.json 的 run_errors）")
    print("=" * 72)


def _exit_code_of(results: Dict[str, Any]) -> int:
    """按运行状态给出退出码：前置失败 3，编排异常 4，其余（含熔断）0。"""
    status = str(results.get("status") or "")
    if status == "preflight_failed":
        return EXIT_PREFLIGHT_FAILED
    if status == "error":
        return EXIT_RUN_ERROR
    return EXIT_OK


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #


def main(argv: Optional[List[str]] = None) -> int:
    """入口函数：解析参数并按 plan-only / dry-integration / audit-dry-run / 真实长跑分流。

    Args:
        argv: 命令行参数列表，默认取 ``sys.argv[1:]``。

    Returns:
        进程退出码：0 成功；2 参数非法或真实长跑未确认；3 前置检查失败；4 编排异常。
    """
    started = time.perf_counter()
    config_module, plan_module, preflight_module = _load_framework()

    parser = _build_parser(config_module)
    args = parser.parse_args(argv)

    try:
        config = config_module.build_config(args)
    except ValueError as exc:
        _log("ERROR", f"参数校验失败：{exc}")
        return EXIT_INVALID_ARGS

    _apply_run_mode(config, args)
    resume_error = _apply_resume(config)
    if resume_error:
        _log("ERROR", resume_error)
        return EXIT_INVALID_ARGS
    if str(getattr(args, "snapshot", "") or "").strip() and not getattr(
        args, "audit_dry_run", False
    ):
        _log("WARN", "--snapshot 仅在 --audit-dry-run 路径下生效，本次忽略")
    _log(
        "INFO",
        f"配置就绪：days={config.days} stride={config.stride} "
        f"audit_every={config.audit_every} data_root={config.data_root}",
    )

    plan = plan_module.build_plan(config)
    print("")
    print(plan_module.format_plan(plan))
    print("")

    if config.plan_only:
        return _run_plan_only(config, preflight_module, started)

    if config.dry_integration:
        results = run_real(config)
        _print_run_summary(results)
        return _exit_code_of(results)

    if getattr(args, "audit_dry_run", False):
        return run_audit_dry_run(config, str(getattr(args, "snapshot", "") or "") or None)

    if getattr(args, "confirm_real_run", False):
        results = run_real(config)
        _print_run_summary(results)
        return _exit_code_of(results)

    _log(
        "ERROR",
        "真实长跑需显式 --confirm-real-run：未启动后端、未创建沙盒、未发送任何请求。",
    )
    print(
        "        可选路径：\n"
        "          python scripts/real_sim/run.py --plan-only          查看计划（零副作用）\n"
        "          python scripts/real_sim/run.py --audit-dry-run      只演练审计链路\n"
        "          python scripts/real_sim/run.py --dry-integration    空实现验证编排（2 个模拟日）\n"
        "          python scripts/real_sim/run.py --confirm-real-run   真正启动后端跑长跑"
    )
    return EXIT_NOT_WIRED


def _run_plan_only(config: Any, preflight_module: Any, started: float) -> int:
    """``--plan-only`` 分支：离线静态检查 + 中文表格，保持零副作用。

    Args:
        config: 真实长跑配置。
        preflight_module: ``scripts.real_sim.preflight`` 模块。
        started: 入口起始 ``time.perf_counter()``。

    Returns:
        退出码 0（静态检查未通过也按既有约定返回 0，只打 WARN）。
    """
    static_results = preflight_module.static_check(
        config, require_vector_dependency=False
    )
    print(preflight_module.format_checks(static_results, title="【静态检查（离线，不联网）】"))
    print("")

    failed = [item for item in static_results if not item["ok"]]
    if failed:
        _log("WARN", f"静态检查有 {len(failed)} 项未通过，详见上表；plan-only 仍按约定返回 0")
    else:
        _log("INFO", "静态检查全部通过")

    elapsed = time.perf_counter() - started
    _log("INFO", f"plan-only 完成，未创建任何目录/文件，耗时 {elapsed:.2f}s")
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
