"""周期快照冻结与单周期审计编排（spec 附录 A.4 / A.6）。

职责边界：
    - ``freeze_snapshot``：用 ``sqlite3`` 的 ``backup()`` 把沙盒库复制到
      ``<snapshot_root>/cycle_<n>/db/``，再导出 ``export.json`` 与 ``manifest.json``；
    - ``run_cycle_audit``：抽样 → 审计 → 落盘 ``audit_cycle_<n>.json`` / ``.md``；
    - ``audit_async``：以子进程方式拉起审计，失败只标注 ``audit_degraded``，不阻断压测。

只读约束：审计全程只读快照副本，绝不写回沙盒库。

用法::

    python -m scripts.real_sim.audit.cycle --dry-run --snapshot <dir>
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence

from scripts.real_sim.audit import auditor, rubric, sampler
from scripts.real_sim.audit.sampler import read_database
from scripts.real_sim.contracts import CycleAuditResult, RealSimConfig

# 路径锚点：scripts/real_sim/audit/cycle.py -> 仓库根
_MODULE_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_MODULE_DIR)))


# --------------------------------------------------------------------------- #
# 快照冻结
# --------------------------------------------------------------------------- #


def _list_sandbox_databases(sandbox_data_dir: str) -> List[str]:
    files = glob.glob(os.path.join(sandbox_data_dir, "**", "*.db"), recursive=True)
    return sorted(
        path for path in files if not path.endswith(("-wal", "-shm", "-journal"))
    )


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _backup_database(source: str, target: str) -> None:
    """用 SQLite 在线备份 API 复制库（源库以 ``mode=ro`` 只读打开）。"""
    source_conn = sqlite3.connect(sampler.readonly_uri(source), uri=True)
    target_conn = sqlite3.connect(target)
    try:
        source_conn.backup(target_conn)
    finally:
        target_conn.close()
        source_conn.close()


def _parse_timestamp(value: Any) -> Optional[datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    text = text.replace("Z", "+00:00")
    for candidate in (text, text[:19]):
        try:
            return datetime.fromisoformat(candidate)
        except ValueError:
            continue
    return None


def _assign_days(records: Sequence[Dict[str, Any]], day_range: Sequence[int]) -> None:
    """把真实时间戳线性映射到 ``day_range``（快照内相对时间，近似值）。"""
    if len(day_range) != 2:
        return
    start, end = int(day_range[0]), int(day_range[1])
    stamps = [_parse_timestamp(record.get("created_at")) for record in records]
    known = [stamp for stamp in stamps if stamp is not None]
    if not known:
        for record in records:
            record["day"] = start
        return
    low, high = min(known), max(known)
    span = (high - low).total_seconds()
    for record, stamp in zip(records, stamps):
        if stamp is None:
            record["day"] = None
            continue
        if span <= 0:
            record["day"] = start
            continue
        ratio = (stamp - low).total_seconds() / span
        record["day"] = int(round(start + ratio * (end - start)))


def _context_records(
    sandbox_data_dir: str,
) -> tuple:
    """读取 ``data/context/*.json`` 的会话消息与摘要（上下文管理器用 JSON 持久化）。

    SQLite 快照里没有对话（``context/`` 是 JSON），若只导出 ``*.db``，审计会拿到
    0 段对话，评审模型只能给出「无法判断」。因此冻结快照时必须一并导出。

    Returns:
        ``(messages, summaries, files)``；``files`` 为被读取的 JSON 绝对路径。
    """
    messages: List[Dict[str, Any]] = []
    summaries: List[Dict[str, Any]] = []
    files: List[str] = []
    context_dir = os.path.join(sandbox_data_dir, "context")
    for path in sorted(glob.glob(os.path.join(context_dir, "*.json"))):
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle) or {}
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        session = data.get("session") if isinstance(data.get("session"), dict) else {}
        session_id = str(session.get("id") or os.path.basename(path))
        origin = "context/" + os.path.basename(path)
        for raw in data.get("messages") or []:
            if not isinstance(raw, dict):
                continue
            if str(raw.get("content_type") or "") == "diary_summary":
                continue
            item = dict(raw)
            item.setdefault("session_id", session_id)
            item["source_db"] = origin
            messages.append(item)
        summary_text = str(session.get("summary") or "").strip()
        if summary_text:
            summaries.append(
                {
                    "id": f"summary-{session_id}",
                    "session_id": session_id,
                    "content": summary_text,
                    "content_type": "summary",
                    "created_at": session.get("updated_at") or session.get("created_at"),
                    "source_db": origin,
                }
            )
        files.append(path)
    return messages, summaries, files


def _export_payload(
    db_dir: str,
    cycle: int,
    day_range: Sequence[int],
    context_messages: Optional[Sequence[Dict[str, Any]]] = None,
    context_summaries: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """从快照副本中抽取 messages / memories / summaries（摘要消息不重复计入对话）。

    Args:
        db_dir: 快照内的 ``db/`` 目录。
        cycle: 周期号。
        day_range: 周期天数区间。
        context_messages: 来自 ``context/*.json`` 的对话消息（SQLite 中不存在）。
        context_summaries: 来自会话 JSON 的摘要。
    """
    messages: List[Dict[str, Any]] = [
        dict(item) for item in (context_messages or []) if isinstance(item, dict)
    ]
    memories: List[Dict[str, Any]] = []
    summaries: List[Dict[str, Any]] = [
        dict(item) for item in (context_summaries or []) if isinstance(item, dict)
    ]
    db_files: List[str] = []

    for path in sampler._list_databases(db_dir):
        origin = os.path.basename(path)
        db_files.append(origin)
        extracted = read_database(path)
        for record in extracted["messages"]:
            if str(record.get("content_type") or "") == "diary_summary":
                continue
            item = dict(record)
            item["source_db"] = origin
            messages.append(item)
        for record in extracted["memories"]:
            item = dict(record)
            item["source_db"] = origin
            memories.append(item)
        for record in extracted["summaries"]:
            item = dict(record)
            item["source_db"] = origin
            summaries.append(item)

    _assign_days(messages, day_range)
    _assign_days(memories, day_range)
    _assign_days(summaries, day_range)

    return {
        "cycle": int(cycle),
        "day_range": [int(day_range[0]), int(day_range[1])],
        "db_files": db_files,
        "messages": messages,
        "memories": memories,
        "summaries": summaries,
    }


def freeze_snapshot(
    sandbox_data_dir: str,
    snapshot_root: str,
    cycle: int,
    day_range: Sequence[int],
) -> str:
    """冻结一轮审计快照。

    Args:
        sandbox_data_dir: 沙盒数据目录（内含 ``*.db``）。
        snapshot_root: 快照根目录，快照写入 ``<snapshot_root>/cycle_<n>/``。
        cycle: 周期号（从 1 开始）。
        day_range: 该周期的模拟天数区间 ``[start, end]``。

    Returns:
        新快照目录的绝对路径。
    """
    target_dir = os.path.join(snapshot_root, f"cycle_{int(cycle)}")
    db_dir = os.path.join(target_dir, "db")
    context_target = os.path.join(target_dir, "context")
    os.makedirs(db_dir, exist_ok=True)

    databases: List[Dict[str, Any]] = []
    for source in _list_sandbox_databases(sandbox_data_dir):
        relative = os.path.relpath(source, sandbox_data_dir).replace(os.sep, "_")
        target = os.path.join(db_dir, relative)
        _backup_database(source, target)
        extracted = read_database(target)
        databases.append(
            {
                "file": relative,
                "source": os.path.abspath(source),
                "sha256": _sha256_file(target),
                "bytes": os.path.getsize(target),
                "rows": {bucket: len(rows) for bucket, rows in extracted.items()},
            }
        )

    # 对话与摘要存放在 data/context/*.json（非 SQLite），必须随快照一起冻结
    context_messages, context_summaries, context_files = _context_records(sandbox_data_dir)
    for source in context_files:
        os.makedirs(context_target, exist_ok=True)
        shutil.copy2(source, os.path.join(context_target, os.path.basename(source)))

    export = _export_payload(
        db_dir, cycle, day_range, context_messages, context_summaries
    )
    with open(os.path.join(target_dir, "export.json"), "w", encoding="utf-8") as handle:
        json.dump(export, handle, ensure_ascii=False, indent=2)

    stamps = sorted(
        str(record.get("created_at"))
        for record in export["messages"] + export["memories"] + export["summaries"]
        if record.get("created_at")
    )
    manifest = {
        "cycle": int(cycle),
        "day_range": [int(day_range[0]), int(day_range[1])],
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "sandbox_data_dir": os.path.abspath(sandbox_data_dir),
        "databases": databases,
        "context_files": [os.path.abspath(path) for path in context_files],
        "rows": {
            "messages": len(export["messages"]),
            "memories": len(export["memories"]),
            "summaries": len(export["summaries"]),
        },
        "time_range": [stamps[0], stamps[-1]] if stamps else [],
        "readonly": True,
    }
    with open(os.path.join(target_dir, "manifest.json"), "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, ensure_ascii=False, indent=2)
    return os.path.abspath(target_dir)


# --------------------------------------------------------------------------- #
# 单周期审计
# --------------------------------------------------------------------------- #


def _cycle_of_snapshot(snapshot_dir: str) -> int:
    name = os.path.basename(os.path.normpath(snapshot_dir))
    if name.startswith("cycle_") and name[len("cycle_"):].isdigit():
        return int(name[len("cycle_"):])
    for filename in ("manifest.json", "export.json"):
        path = os.path.join(snapshot_dir, filename)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as handle:
                cycle = (json.load(handle) or {}).get("cycle")
        except (OSError, json.JSONDecodeError):
            continue
        if cycle:
            return int(cycle)
    return 1


def render_cycle_markdown(
    result: CycleAuditResult, materials: Optional[Dict[str, Any]] = None
) -> str:
    """把单周期审计结果渲染成中文 Markdown。"""
    scores = "\n".join(
        f"| {rubric.DIMENSION_LABELS.get(name, name)} {name} | "
        f"{result.scores.get(name, 'N/A')} | {weight:.2f} |"
        for name, weight in rubric.DIMENSIONS.items()
    )
    counts = "、".join(f"{key}={value}" for key, value in result.counts.items()) or "无"
    programmatic = (
        "、".join(f"{key}={value}" for key, value in result.programmatic.items()) or "无"
    )
    evidence_lines = []
    for item in result.evidence:
        label = item.get("dimension") or item.get("kind") or "-"
        evidence_lines.append(
            f"- [{label}] {item.get('claim')}"
            f"（message_id={item.get('message_id')}, memory_id={item.get('memory_id')}, "
            f"day={item.get('day')}）"
        )
    manifest = (materials or {}).get("manifest") or {}
    dialogue_manifest = manifest.get("dialogues") or {}
    memory_manifest = manifest.get("memories") or {}
    summary_manifest = manifest.get("summaries") or {}
    position_text = "、".join(
        f"{label} {count}"
        for label, count in (
            ("前段", (dialogue_manifest.get("per_position") or {}).get("front", 0)),
            ("中段", (dialogue_manifest.get("per_position") or {}).get("middle", 0)),
            ("后段", (dialogue_manifest.get("per_position") or {}).get("back", 0)),
        )
    )
    level_text = "、".join(
        f"{label} {count}"
        for label, count in (
            ("高", (memory_manifest.get("by_importance") or {}).get("high", 0)),
            ("中", (memory_manifest.get("by_importance") or {}).get("mid", 0)),
            ("低", (memory_manifest.get("by_importance") or {}).get("low", 0)),
        )
    )
    lines = [
        f"# 审计报告 · 第 {result.cycle} 周期",
        "",
        f"- 模拟天数：{result.day_range[0]}–{result.day_range[1]}",
        f"- 抽样：对话 {result.sampled.get('dialogues')} 段 / "
        f"记忆 {result.sampled.get('memories')} 条 / 摘要 {result.sampled.get('summaries')} 条",
        f"- 评审模型：{result.model}（prompt {result.tokens.get('prompt', 0)} tokens，"
        f"completion {result.tokens.get('completion', 0)} tokens）",
        f"- 加权总分：{result.weighted_score}（PASS ≥ {rubric.PASS_THRESHOLD}，"
        f"WARN ≥ {rubric.WARN_THRESHOLD}）",
        f"- 结论：**{result.verdict}**（硬性闸门：{'触发' if result.hard_gate else '未触发'}）",
        "",
        "## 维度得分",
        "",
        "| 维度 | 得分 | 权重 |",
        "| --- | --- | --- |",
        scores,
        "",
        "## 计数",
        "",
        counts,
        "",
        "## 程序化指标",
        "",
        programmatic,
        "",
        "## 证据",
        "",
        "\n".join(evidence_lines) if evidence_lines else "（无）",
        "",
        "## 抽样清单（可复算）",
        "",
        f"- 种子：{manifest.get('random_seed')}（seed={manifest.get('seed')} + cycle={manifest.get('cycle')}）",
        f"- 对话段：{dialogue_manifest.get('total')} 段（{position_text}）；"
        f"不足项 {dialogue_manifest.get('shortfall') or '无'}",
        f"- 记忆：{memory_manifest.get('total')} 条（{level_text}），"
        f"归档 {memory_manifest.get('archived')} 条",
        f"- 摘要：{summary_manifest.get('total')} 条（不足项 {summary_manifest.get('shortfall')}）",
        "",
    ]
    return "\n".join(lines)


def run_cycle_audit(snapshot_dir: str, config: RealSimConfig) -> CycleAuditResult:
    """对给定快照做一次完整审计并落盘 JSON + Markdown。

    Args:
        snapshot_dir: ``cycle_<n>`` 快照目录。
        config: 真实长跑配置（读取 ``seed`` / ``audit_dry_run`` / ``audit_model``）。

    Returns:
        审计结果；JSON 中额外附 ``sampled_manifest`` 便于复算。
    """
    cycle = _cycle_of_snapshot(snapshot_dir)
    materials = sampler.sample_snapshot(snapshot_dir, cycle, config)
    result = auditor.audit_cycle(
        materials, config, dry_run=bool(getattr(config, "audit_dry_run", False))
    )

    payload = result.to_dict()
    payload["sampled_manifest"] = materials.get("manifest") or {}
    with open(
        os.path.join(snapshot_dir, f"audit_cycle_{cycle}.json"), "w", encoding="utf-8"
    ) as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    with open(
        os.path.join(snapshot_dir, f"audit_cycle_{cycle}.md"), "w", encoding="utf-8"
    ) as handle:
        handle.write(render_cycle_markdown(result, materials))
    return result


def audit_async(
    snapshot_dir: str,
    config: Optional[RealSimConfig] = None,
    log_path: Optional[str] = None,
) -> Dict[str, Any]:
    """以独立子进程拉起审计，失败只标注 ``audit_degraded``（不阻断压测）。

    Args:
        snapshot_dir: 已冻结的快照目录。
        config: 可选配置；用于决定是否 ``--dry-run`` 以及模型/种子。
        log_path: 子进程日志文件；为空时丢弃输出。

    Returns:
        ``{"started", "pid", "cmd", "degraded", "detail"}``；拉起失败时 ``degraded=True``。
    """
    command = [
        sys.executable,
        "-m",
        "scripts.real_sim.audit.cycle",
        "--snapshot",
        os.path.abspath(snapshot_dir),
    ]
    if config is not None:
        if getattr(config, "audit_dry_run", False):
            command.append("--dry-run")
        if getattr(config, "audit_model", ""):
            command.extend(["--audit-model", str(config.audit_model)])
        if getattr(config, "llm_base_url", ""):
            command.extend(["--llm-base-url", str(config.llm_base_url)])
        if getattr(config, "seed", None) is not None:
            command.extend(["--seed", str(config.seed)])

    stdout: Any = subprocess.DEVNULL
    handle = None
    try:
        if log_path:
            os.makedirs(os.path.dirname(os.path.abspath(log_path)), exist_ok=True)
            handle = open(log_path, "ab")
            stdout = handle
        process = subprocess.Popen(command, cwd=REPO_ROOT, stdout=stdout, stderr=subprocess.STDOUT)
    except Exception as exc:  # 审计失败不影响压测主流程
        if handle is not None:
            handle.close()
        return {
            "started": False,
            "pid": None,
            "cmd": command,
            "degraded": True,
            "detail": f"audit_degraded: {type(exc).__name__}: {exc}",
        }
    return {
        "started": True,
        "pid": process.pid,
        "cmd": command,
        "degraded": False,
        "detail": "",
        "log_path": log_path,
        "the_process": process,
        "log_handle": handle,
    }


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="单周期审计：抽样 → 评审（dry-run 或真实 LLM）→ 输出 audit_cycle_<n>.json/.md"
    )
    parser.add_argument("--snapshot", required=True, help="快照目录（cycle_<n>）")
    parser.add_argument("--dry-run", action="store_true", help="使用离线固定样本，零 LLM 调用")
    parser.add_argument("--seed", type=int, default=RealSimConfig().seed, help="抽样随机种子")
    parser.add_argument("--audit-model", default="", help="评审模型名（留空用默认占位名）")
    parser.add_argument(
        "--llm-base-url",
        default=RealSimConfig().llm_base_url,
        help="OpenAI 兼容 LLM 基址（默认 http://127.0.0.1:8002）",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    config = RealSimConfig(
        seed=args.seed,
        audit_model=args.audit_model,
        llm_base_url=args.llm_base_url,
        audit_dry_run=bool(args.dry_run),
    )
    started = time.time()
    stamp = datetime.now().strftime("%H:%M:%S")
    try:
        result = run_cycle_audit(args.snapshot, config)
    except Exception as exc:
        elapsed = time.time() - started
        print(
            f"[{stamp}] [ERROR] 审计失败：{type(exc).__name__}: {exc}"
            f"（audit_degraded, elapsed={elapsed:.2f}s）"
        )
        return 1
    elapsed = time.time() - started
    print(
        f"[{stamp}] [INFO] 第 {result.cycle} 周期审计完成：{result.verdict}"
        f"（weighted={result.weighted_score}, hard_gate={result.hard_gate}, "
        f"dry_run={config.audit_dry_run}, elapsed={elapsed:.2f}s）"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
