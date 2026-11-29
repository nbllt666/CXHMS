"""长期使用沙盒测试入口。

用法::

    python scripts/sandbox_longterm/run.py --days 30
    python scripts/sandbox_longterm/run.py --days 60 --seed 42

行为：
    1. 以 ``CXHMS_SIMULATION=1`` 启动真实 FastAPI 应用（假 LLM / 假向量库 / 临时目录）；
    2. 按天模拟用户早/中/晚三段活动，每天结束用 ``VirtualClock`` 把时间回拨 1 天；
    3. 在检查点采集召回质量、衰减一致性、上下文摘要、数据体积；
    4. 跑全 GET 路由探测与参数边界矩阵；
    5. 输出 JSON 指标 + Markdown 报告到 ``.trae/documents/test_reports/sandbox_<ts>/``；
    6. 运行前后对真实 ``data/`` 文件做哈希校验，确保零污染。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import sys
import time
import traceback
from datetime import datetime
from typing import Any, Dict, List, Optional

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

os.environ.setdefault("CXHMS_SIMULATION", "1")
# 沙盒内并发压测会同时触发多个向量检索，限制 BLAS 线程数避免 OpenBLAS 申请内存失败
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")

from fastapi.testclient import TestClient  # noqa: E402

from backend.api.app import app  # noqa: E402
from scripts.sandbox_longterm import journeys, metrics, report  # noqa: E402
from scripts.sandbox_longterm.clock import VirtualClock  # noqa: E402
from scripts.sandbox_longterm.latency import LatencyRecorder  # noqa: E402
from scripts.sandbox_longterm.persona import Persona  # noqa: E402

# 真实数据文件：沙盒运行前后做字节级快照，结束后还原并校验
PROTECTED_FILES = [
    "data/agents.json",
    "data/alarms.db",
    "data/tasks.db",
    "data/cxfc_plugins.db",
]

CHECKPOINT_DAYS = {1, 3, 7, 14, 21, 30, 60, 90, 120, 180}
# 跨世纪规模测试的检查点（覆盖 1 天 / 1 周 / 1 月 / 1 年 / 5 年 / 50 年 / 105 年）
FAST_CHECKPOINT_DAYS = {1, 7, 30, 365, 1825, 18250, 38325}
MAX_SUMMARIES_IN_CONTEXT = 10


def _sha256(path: str) -> Optional[str]:
    if not os.path.exists(path):
        return None
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _snapshot_protected() -> Dict[str, Optional[bytes]]:
    snapshot: Dict[str, Optional[bytes]] = {}
    for relative in PROTECTED_FILES:
        path = os.path.join(_ROOT, relative)
        snapshot[relative] = open(path, "rb").read() if os.path.exists(path) else None
    return snapshot


def _restore_protected(snapshot: Dict[str, Optional[bytes]]) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for relative, content in snapshot.items():
        path = os.path.join(_ROOT, relative)
        existed = content is not None
        changed = False
        if existed:
            current = open(path, "rb").read() if os.path.exists(path) else None
            changed = current != content
            if changed:
                with open(path, "wb") as handle:
                    handle.write(content)
        result[relative] = {"existed": existed, "restored": changed}
    return result


def _llm_latency_experiment(client, rec: LatencyRecorder, services) -> List[Dict[str, Any]]:
    """对比「零延迟假 LLM」与「注入 20ms/chunk 延迟」的流式聊天耗时。"""
    llm = services.llm_client
    original = getattr(llm, "response_delay", 0.0)
    samples: List[Dict[str, Any]] = []
    prompt = "请用一句话说明记忆衰减是怎么工作的。"
    try:
        for delay in (0.0, 0.02):
            llm.response_delay = delay
            started = time.perf_counter()
            result = journeys.chat_stream(client, rec, prompt, 0)
            elapsed = (time.perf_counter() - started) * 1000.0
            samples.append(
                {
                    "response_delay": delay,
                    "elapsed_ms": round(elapsed, 2),
                    "events": result["events"],
                    "chars": len(result["content"]),
                }
            )
    finally:
        llm.response_delay = original
    return samples


def run(
    days: int,
    seed: int,
    out_dir: str,
    agents: int = 1,
    llm_delay: float = 0.0,
    burst: int = 0,
    fast: bool = False,
    stride: int = 1,
) -> Dict[str, Any]:
    checkpoint_days = FAST_CHECKPOINT_DAYS if fast else CHECKPOINT_DAYS
    persona = Persona(seed=seed)
    rec = LatencyRecorder()
    truth: List[Dict[str, Any]] = []
    results: Dict[str, Any] = {
        "meta": {
            "started_at": datetime.now().isoformat(timespec="seconds"),
            "simulated_days": days,
            "seed": seed,
            "agents": agents,
            "llm_delay_per_chunk": llm_delay,
            "burst_tasks": burst,
            "fast_mode": fast,
            "day_stride": stride,
            "python": sys.version.split()[0],
            "simulation": bool(os.environ.get("CXHMS_SIMULATION")),
        },
        "checkpoints": [],
        "parameters": [],
        "errors": [],
    }

    with TestClient(app) as client:
        services = app.state.services
        sandbox_dir = app.state._sim_tmpdir
        results["meta"]["sandbox_dir"] = sandbox_dir
        results["meta"]["memory_db"] = str(getattr(services.memory_manager, "db_path", ""))

        # 备份管理器指向沙盒（默认会写真实 backups/ + data/）
        try:
            from backend.core.backup.manager import get_backup_manager

            get_backup_manager(
                backup_dir=os.path.join(sandbox_dir, "backups"), data_dir=sandbox_dir
            )
        except Exception as exc:
            results["errors"].append(f"备份管理器重定向失败: {exc}")

        clock = VirtualClock(sandbox_dir)

        # 注入 LLM 延迟（模拟真实推理耗时，用于端到端延迟对照）
        if llm_delay > 0:
            try:
                services.llm_client.response_delay = llm_delay
            except Exception as exc:
                results["errors"].append(f"LLM 延迟注入失败: {exc}")

        # ---- 阶段 0：功能可用性矩阵 -------------------------------------
        export_artifacts = ("graph_export.dot", "graph_export.graphml", "graph_export.json")
        existed_before = {
            name for name in export_artifacts if os.path.exists(os.path.join(_ROOT, name))
        }
        tested, skipped = journeys.probe_get_routes(client, app, rec)
        # 图导出 GET 会把文件写到工作目录：清理本次新产生的导出产物，避免污染仓库
        for name in export_artifacts:
            path = os.path.join(_ROOT, name)
            if name not in existed_before and os.path.exists(path):
                os.remove(path)
        results["feature_probe"] = {
            "tested": tested,
            "skipped": skipped,
            "ok": sum(1 for item in tested if item["class"] == "ok"),
            "needs_params": sum(1 for item in tested if item["class"] == "needs-params"),
            "degraded": sum(1 for item in tested if item["class"] == "degraded-by-design"),
            "unexpected": [item for item in tested if item["class"] == "unexpected"],
        }

        # ---- 阶段 1~3：跨天长期使用 -------------------------------------
        # stride>1 时按「采样日 + 时钟跳跃」推进：每轮把沙盒时间整体回拨 stride 天，
        # 等价于连续使用 stride 天，但调用量按 1/stride 缩减（百年尺度测试必需）。
        stride = max(1, stride)
        iterations = max(1, math.ceil(days / stride))
        targets = sorted({d for d in checkpoint_days if d <= days} | {days})
        target_index = 0

        def _snapshot(elapsed_day: int) -> None:
            checkpoint: Dict[str, Any] = {"day": elapsed_day}
            try:
                alive = metrics.surviving_ids(
                    client, rec, elapsed_day, str(services.memory_manager.db_path)
                )
                checkpoint["alive_memories"] = len(alive)
                checkpoint["recall"] = metrics.recall_report(
                    client, rec, elapsed_day, truth, alive_ids=alive
                )
            except Exception as exc:
                results["errors"].append(f"day={elapsed_day} 召回评估失败: {exc}")
            try:
                checkpoint["decay"] = metrics.decay_conformance(
                    client, rec, elapsed_day, truth
                )
            except Exception as exc:
                results["errors"].append(f"day={elapsed_day} 衰减校验失败: {exc}")
            try:
                checkpoint["context"] = metrics.context_report(
                    client, rec, elapsed_day, MAX_SUMMARIES_IN_CONTEXT
                )
            except Exception as exc:
                results["errors"].append(f"day={elapsed_day} 上下文快照失败: {exc}")
            checkpoint["db"] = metrics.db_growth(sandbox_dir)
            if burst > 0:
                try:
                    checkpoint["burst"] = metrics.burst_probe(
                        client, rec, elapsed_day, tasks=burst
                    )
                    results.setdefault("burst", []).append(checkpoint["burst"])
                except Exception as exc:
                    results["errors"].append(f"day={elapsed_day} 并发压测失败: {exc}")
            results["checkpoints"].append(checkpoint)

        for index in range(iterations):
            day = index * stride
            if fast:
                try:
                    journeys.fast_daily(
                        persona, client, rec, day, truth, agents=agents, rotation=index
                    )
                except Exception as exc:
                    results["errors"].append(f"day={day} 快速日异常: {exc}")
                # 百年尺度下不跑周期维护：auto-process 会把「超过一年」的记忆全部归档压缩，
                # 在 105 年场景中等于每轮都全量归档，耗时不可接受（维护链路已在 365 天场景验证）。
            else:
                for name, action in (
                    ("morning", lambda: journeys.morning_activity(persona, client, rec, day, truth, agents=agents)),
                    ("noon", lambda: journeys.noon_activity(persona, client, rec, day, truth)),
                    ("evening", lambda: journeys.evening_activity(persona, client, rec, day, truth)),
                ):
                    try:
                        action()
                    except Exception as exc:
                        results["errors"].append(
                            f"day={day} 段={name} 异常: {exc}\n{traceback.format_exc(limit=2)}"
                        )
                if persona.weekly_backup_day(day):
                    try:
                        journeys.weekly_maintenance(client, rec, day, truth)
                    except Exception as exc:
                        results["errors"].append(f"day={day} 周维护异常: {exc}")

            step = min(stride, days - clock.elapsed_days)
            if step <= 0:
                break
            clock.advance(step)
            elapsed = clock.elapsed_days
            while target_index < len(targets) and elapsed >= targets[target_index]:
                if not results["checkpoints"] or results["checkpoints"][-1]["day"] != elapsed:
                    _snapshot(elapsed)
                target_index += 1

        # ---- 阶段 4：去重 / LLM 延迟 / 参数矩阵 -------------------------
        try:
            results["dedup"] = metrics.dedup_probe(
                client,
                rec,
                clock.elapsed_days,
                str(services.memory_manager.db_path),
            )
        except Exception as exc:
            results["errors"].append(f"去重探针失败: {exc}")

        results["llm_latency"] = _llm_latency_experiment(client, rec, services)

        # 上下文摘要保留上限（直接驱动产品方法，假 LLM 不会主动写日记）
        if not fast:
            try:
                results["context_summary"] = metrics.context_summary_probe(
                    client, rec, clock.elapsed_days, services, rounds=14
                )
            except Exception as exc:
                results["errors"].append(f"上下文摘要探针失败: {exc}")

        try:
            results["parameters"] = journeys.parameter_matrix(client, rec, clock.elapsed_days)
        except Exception as exc:
            results["errors"].append(f"参数矩阵失败: {exc}")

        results["theory_curve"] = metrics.theory_curve()
        try:
            alive_final = metrics.surviving_ids(
                client, rec, clock.elapsed_days, str(services.memory_manager.db_path)
            )
            # 存活统计只对照默认 agent 的真值（多 agent 场景下各 agent 使用独立表）
            attempted = [item for item in truth if item.get("agent", "default") == "default"]
            results["memory_lifecycle"] = {
                "attempted": len(attempted),
                "alive": len(alive_final),
                "removed": max(len(attempted) - len(alive_final), 0),
                "removed_rate": round(
                    max(len(attempted) - len(alive_final), 0) / len(attempted), 4
                )
                if attempted
                else 0.0,
            }
        except Exception as exc:
            results["errors"].append(f"记忆存活统计失败: {exc}")

        try:
            results["db_stats"] = metrics.db_stats(str(services.memory_manager.db_path))
        except Exception as exc:
            results["errors"].append(f"数据库统计失败: {exc}")

        try:
            results["dedup_lossless"] = metrics.dedup_lossless_check(
                client, rec, clock.elapsed_days, truth,
                db_path=str(services.memory_manager.db_path),
            )
        except Exception as exc:
            results["errors"].append(f"去重无损校验失败: {exc}")
        results["truth"] = {
            "memories": len(truth),
            "topics": len({item["topic"] for item in truth}),
            "by_importance": {
                str(level): sum(1 for item in truth if item["importance"] == level)
                for level in sorted({item["importance"] for item in truth})
            },
        }
        results["latency"] = rec.summary()
        results["latency_failures"] = rec.failures()[:120]

    results["meta"]["finished_at"] = datetime.now().isoformat(timespec="seconds")
    results["meta"]["elapsed_days"] = clock.elapsed_days

    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "metrics.json"), "w", encoding="utf-8") as handle:
        json.dump(results, handle, ensure_ascii=False, indent=2, default=str)
    markdown = report.render(results)
    with open(os.path.join(out_dir, "report.md"), "w", encoding="utf-8") as handle:
        handle.write(markdown)
    return results


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="CXHMS 长期使用沙盒测试")
    parser.add_argument("--days", type=int, default=30, help="模拟天数（默认 30）")
    parser.add_argument("--seed", type=int, default=20261128, help="随机种子")
    parser.add_argument("--agents", type=int, default=1, help="多 agent 写入数量（默认 1）")
    parser.add_argument(
        "--llm-delay", type=float, default=0.0, help="注入的假 LLM 每 chunk 延迟（秒）"
    )
    parser.add_argument("--burst", type=int, default=0, help="检查点时并发检索任务数（0=关闭）")
    parser.add_argument(
        "--fast",
        action="store_true",
        help="高速模式：每天只写 1-2 条记忆并检索一次，用于数十年/百年尺度测试",
    )
    parser.add_argument(
        "--stride",
        type=int,
        default=1,
        help="每轮推进的模拟天数（>1 时按采样日推进，百年尺度建议 30）",
    )
    parser.add_argument(
        "--out",
        default="",
        help="报告输出目录（默认 .trae/documents/test_reports/sandbox_<时间戳>/）",
    )
    args = parser.parse_args(argv)

    out_dir = args.out or os.path.join(
        _ROOT,
        ".trae",
        "documents",
        "test_reports",
        f"sandbox_{datetime.now().strftime('%Y%m%d_%H%M%S')}",
    )

    snapshot = _snapshot_protected()
    started = time.perf_counter()
    try:
        results = run(
            args.days,
            args.seed,
            out_dir,
            agents=args.agents,
            llm_delay=args.llm_delay,
            burst=args.burst,
            fast=args.fast,
            stride=args.stride,
        )
    finally:
        protection = _restore_protected(snapshot)
        with open(os.path.join(out_dir, "protection.json"), "w", encoding="utf-8") as handle:
            json.dump(protection, handle, ensure_ascii=False, indent=2)

    elapsed = time.perf_counter() - started
    overall = results["latency"]["overall"]
    print("=" * 72)
    print(f"沙盒运行完成：{args.days} 个模拟日 / 真实耗时 {elapsed:.1f}s")
    print(f"调用总数 {overall['count']}，成功率 {overall['success_rate']:.2%}")
    print(
        f"延迟 p50={overall['p50_ms']}ms p95={overall['p95_ms']}ms "
        f"p99={overall['p99_ms']}ms max={overall['max_ms']}ms"
    )
    for checkpoint in results["checkpoints"]:
        decay = checkpoint.get("decay") or {}
        print(
            f"  day {checkpoint['day']:>3} | 衰减最大误差 {decay.get('max_abs_error', 'n/a')} "
            f"| 记忆数 {len(checkpoint.get('decay', {}).get('detail', []))}"
        )
    probe = results["feature_probe"]
    print(
        f"GET 探测：ok={probe['ok']} 设计内降级={probe['degraded']} "
        f"异常={len(probe['unexpected'])}"
    )
    print(f"报告目录：{out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
