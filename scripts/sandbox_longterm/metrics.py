"""指标计算：召回质量、衰减曲线一致性、去重效果、上下文摘要、数据增长。

衰减的「期望值」由本模块**独立实现**（不 import 业务代码），用于交叉校验
``DecayCalculator`` 的实际输出，避免自证。
"""

from __future__ import annotations

import math
import os
import sqlite3
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence

from scripts.sandbox_longterm import journeys
from scripts.sandbox_longterm.latency import LatencyRecorder, percentile
from scripts.sandbox_longterm.persona import TOPICS

# 与业务代码一致的六档重要性参数（独立抄写，用于对照）
LEVELS = [
    (0.95, 1.0, (0.0, 0.0, 0.0)),
    (0.85, 0.92, (0.2, 0.01, 0.001)),
    (0.70, 0.77, (0.35, 0.08, 0.015)),
    (0.50, 0.60, (0.6, 0.25, 0.04)),
    (0.30, 0.40, (0.75, 0.45, 0.08)),
    (0.0, 0.15, (0.9, 0.8, 0.15)),
]


def _level_params(importance_score: float) -> Optional[tuple]:
    if importance_score >= 0.95:
        return None  # 永久档
    for limit, _anchor, params in LEVELS:
        if importance_score >= limit:
            return params
    return LEVELS[-1][2]


def expected_time_score(
    importance_score: float,
    days: float,
    reactivation_count: int = 0,
    emotion_score: float = 0.0,
) -> float:
    """独立实现的两阶段指数衰减期望值。"""
    if importance_score >= 0.95:
        return 1.0
    if days <= 0:
        return importance_score
    params = _level_params(importance_score)
    alpha, lambda1, lambda2 = params
    factor = alpha * math.exp(-lambda1 * days) + (1 - alpha) * math.exp(-lambda2 * days)
    score = min(importance_score * factor, 1.0)
    if reactivation_count > 0:
        score = min(score * (1.0 + 0.2 * reactivation_count) + 0.1 + 0.05 * abs(emotion_score), 1.0)
    return max(score, 0.0)


def elapsed_days(created_at: Optional[str], reference: Optional[datetime] = None) -> float:
    """与业务实现同口径：``created_at`` 是本地墙钟时间，参照系也用本地时间。

    修复后 ``DecayCalculator`` 把 naive ``created_at`` 视为本地时区，因此这里用
    ``datetime.now()`` 直接相减；``timezone_skew_days`` 应恒为 0。
    """
    if not created_at:
        return 0.0
    try:
        created = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if created.tzinfo is not None:
        created = created.replace(tzinfo=None)
    reference = reference or datetime.now()
    return max((reference - created).total_seconds() / 86400.0, 0.0)


def timezone_skew_days(created_at: Optional[str]) -> float:
    """本地时钟与 UTC 时钟的差（天），用于暴露「写入本地 / 衰减 UTC」的口径不一致。"""
    return round(elapsed_days(created_at) - elapsed_days_local(created_at), 4)


def elapsed_days_local(created_at: Optional[str]) -> float:
    if not created_at:
        return 0.0
    try:
        created = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if created.tzinfo is not None:
        created = created.replace(tzinfo=None)
    return max((datetime.now() - created).total_seconds() / 86400.0, 0.0)


def theory_curve(days_list: Sequence[int] = (0, 1, 3, 7, 14, 30, 60, 90)) -> List[Dict[str, Any]]:
    rows = []
    for days in days_list:
        row: Dict[str, Any] = {"day": days}
        for importance in (2, 3, 4, 5):
            row[f"importance_{importance}"] = round(
                expected_time_score(importance / 5.0, days), 4
            )
        rows.append(row)
    return rows


# --------------------------------------------------------------------------- #
# 衰减一致性
# --------------------------------------------------------------------------- #


def decay_conformance(
    client, rec: LatencyRecorder, day: int, truth: List[Dict[str, Any]]
) -> Dict[str, Any]:
    """对比 API 返回的 ``component_scores.time`` 与独立期望值。"""
    items = journeys.search_3d(client, rec, day, query=None, limit=1000)
    by_id = {}
    for item in items:
        key = item.get("id")
        if key is not None:
            by_id[key] = item

    samples: List[Dict[str, Any]] = []
    for record in truth:
        item = by_id.get(record["id"])
        if not item:
            continue
        components = item.get("component_scores") or {}
        actual = components.get("time")
        if actual is None:
            continue
        importance_score = item.get("importance_score", record["importance"] / 5.0)
        days = elapsed_days(item.get("created_at"))
        expected = expected_time_score(
            importance_score,
            days,
            int(item.get("reactivation_count") or 0),
            float(item.get("emotion_score") or 0.0),
        )
        samples.append(
            {
                "id": record["id"],
                "importance": record["importance"],
                "importance_score": round(float(importance_score), 3),
                "age_days": round(days, 3),
                "expected": round(expected, 5),
                "actual": round(float(actual), 5),
                "abs_error": round(abs(expected - float(actual)), 6),
                "tz_skew_days": timezone_skew_days(item.get("created_at")),
            }
        )

    groups: Dict[int, List[float]] = {}
    for sample in samples:
        groups.setdefault(sample["importance"], []).append(sample["abs_error"])

    return {
        "samples": len(samples),
        "mean_abs_error": round(
            sum(s["abs_error"] for s in samples) / len(samples), 6
        )
        if samples
        else 0.0,
        "max_abs_error": round(max((s["abs_error"] for s in samples), default=0.0), 6),
        "within_tolerance": all(s["abs_error"] <= 0.01 for s in samples),
        "tz_skew_days": round(
            sum(abs(s["tz_skew_days"]) for s in samples) / len(samples), 4
        )
        if samples
        else 0.0,
        "by_importance": {
            str(level): {
                "count": len(errors),
                "mean_abs_error": round(sum(errors) / len(errors), 6),
                "max_abs_error": round(max(errors), 6),
            }
            for level, errors in sorted(groups.items())
        },
        "detail": samples[:40],
    }


# --------------------------------------------------------------------------- #
# 召回质量
# --------------------------------------------------------------------------- #


def _topic_of(content: str) -> Optional[str]:
    if not content:
        return None
    for topic in TOPICS:
        if topic.key in content:
            return topic.key
    return None


def _content_of(item: Dict[str, Any]) -> str:
    for key in ("content", "text", "text_content", "title"):
        value = item.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _item_id(item: Dict[str, Any]) -> Optional[int]:
    for key in ("id", "memory_id"):
        value = item.get(key)
        if isinstance(value, int):
            return value
    return None


def _db_rows(db_path: str, where: str = "") -> List[Dict[str, Any]]:
    """直接读库里的「仍在系统内」的记忆（含已归档的原始内容）。

    3D 检索会按分数/归档状态过滤，不能代表存活全集；归档表 ``archive_records``
    保存了被归档记忆的原始内容，因此一并纳入，避免把归档误判为丢失。
    """
    try:
        conn = sqlite3.connect(db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return []
    rows: List[Dict[str, Any]] = []
    try:
        cursor = conn.cursor()
        sql = (
            "SELECT id, content, archived_at FROM memories "
            "WHERE (is_deleted = 0 OR is_deleted IS NULL)"
        )
        if where:
            sql += f" AND {where}"
        rows.extend(dict(row) for row in cursor.execute(sql).fetchall())
        try:
            archived = cursor.execute(
                "SELECT original_memory_id AS id, original_content AS content, "
                "1 AS archived_at FROM archive_records"
            ).fetchall()
            rows.extend(dict(row) for row in archived)
        except sqlite3.Error:
            pass
    except sqlite3.Error:
        return rows
    finally:
        conn.close()
    return rows


def surviving_ids(
    client,
    rec: LatencyRecorder,
    day: int,
    db_path: Optional[str] = None,
    include_archive: bool = False,
) -> set:
    """当前仍存活（未删除）的记忆 id 集合。

    ``include_archive=False`` 时只取 ``memories`` 表：归档表里保存的是
    ``original_memory_id``，与当前表 id 空间重叠，混入会造成「已删除」误判。
    """
    if db_path:
        try:
            conn = sqlite3.connect(db_path, timeout=10.0)
        except sqlite3.Error:
            return set()
        ids = set()
        try:
            cursor = conn.cursor()
            try:
                ids = {
                    row[0]
                    for row in cursor.execute(
                        "SELECT id FROM memories WHERE is_deleted = 0"
                    ).fetchall()
                }
            except sqlite3.Error:
                pass
            if include_archive:
                try:
                    ids |= {
                        row[0]
                        for row in cursor.execute(
                            "SELECT original_memory_id FROM archive_records"
                        ).fetchall()
                    }
                except sqlite3.Error:
                    pass
        finally:
            conn.close()
        return ids
    items = journeys.search_3d(client, rec, day, query=None, limit=1000)
    return {item.get("id") for item in items if item.get("id") is not None}


def recall_report(
    client,
    rec: LatencyRecorder,
    day: int,
    truth: List[Dict[str, Any]],
    k: int = 5,
    alive_ids: Optional[set] = None,
) -> Dict[str, Any]:
    """按主题查询四个检索入口，计算命中率 / 精确率 / 召回率 / MRR。"""
    endpoints = {
        # LIKE / 3D 检索为「整串子串匹配」，用主题关键词；向量检索用自然语言查询
        "search_like": lambda topic: journeys.search_memory(client, rec, topic.key, day, k),
        "semantic": lambda topic: journeys.semantic_search(client, rec, topic.query, day, k),
        "3d": lambda topic: journeys.search_3d(client, rec, day, query=topic.key, limit=k),
    }

    report: Dict[str, Any] = {"day": day, "k": k, "endpoints": {}}
    alive = alive_ids if alive_ids is not None else {item["id"] for item in truth}
    covered = {item["topic"] for item in truth if item["id"] in alive}
    report["alive_memories"] = len(alive)

    for name, fetcher in endpoints.items():
        hits = 0
        precision_sum = 0.0
        mrr_sum = 0.0
        recall_sum = 0.0
        total = 0
        detail: List[Dict[str, Any]] = []
        for topic in TOPICS:
            if topic.key not in covered:
                continue  # 未写入过该主题（或已被去重清理）时检索无意义，不计入分母
            relevant = len(
                [t for t in truth if t["topic"] == topic.key and t["id"] in alive]
            )
            items = fetcher(topic)
            total += 1
            topics = [_topic_of(_content_of(item)) for item in items]
            detail.append(
                {
                    "topic": topic.key,
                    "relevant": relevant,
                    "returned": len(items),
                    "hit": topic.key in topics,
                    "top": _content_of(items[0])[:24] if items else "",
                }
            )
            if not items:
                continue
            relevant_retrieved = sum(1 for t in topics if t == topic.key)
            if relevant_retrieved:
                hits += 1
                mrr_sum += 1.0 / (topics.index(topic.key) + 1)
            precision_sum += relevant_retrieved / len(items)
            recall_sum += min(relevant_retrieved / relevant, 1.0)

        report["endpoints"][name] = {
            "queries": total,
            "topic_hit_rate": round(hits / total, 4) if total else 0.0,
            "precision_at_k": round(precision_sum / total, 4) if total else 0.0,
            "recall_at_k": round(recall_sum / total, 4) if total else 0.0,
            "mrr": round(mrr_sum / total, 4) if total else 0.0,
            "detail": detail,
        }
    return report


# --------------------------------------------------------------------------- #
# 去重 / 上下文 / 数据增长
# --------------------------------------------------------------------------- #


def db_stats(db_path: str) -> Dict[str, Any]:
    """库内计数快照：总行数 / 未删除 / 已归档 / FTS 行数。"""
    stats: Dict[str, Any] = {}
    try:
        conn = sqlite3.connect(db_path, timeout=10.0)
    except sqlite3.Error:
        return stats
    try:
        cursor = conn.cursor()
        queries = {
            "memories_total": "SELECT COUNT(*) FROM memories",
            "memories_alive": "SELECT COUNT(*) FROM memories WHERE is_deleted = 0",
            "memories_archived": "SELECT COUNT(*) FROM memories WHERE archived_at IS NOT NULL",
            "archive_records": "SELECT COUNT(*) FROM archive_records",
            "fts_rows": "SELECT COUNT(*) FROM memories_fts",
        }
        for name, sql in queries.items():
            try:
                stats[name] = cursor.execute(sql).fetchone()[0]
            except sqlite3.Error:
                stats[name] = -1
    finally:
        conn.close()
    return stats


def dedup_probe(
    client, rec: LatencyRecorder, day: int, db_path: str, threshold: float = 0.85
) -> Dict[str, Any]:
    """写入完全相同的内容两次，等待异步去重线程生效，检查重复是否被清理。"""
    marker = f"沙盒去重探针-{int(time.time() * 1000)}"
    content = f"{marker}：我习惯每周日整理一次书架，把不看的书装箱。"
    first = journeys.write_memory(client, rec, content, ["书架"], 3, day, "dedup")
    second = journeys.write_memory(client, rec, content, ["书架"], 3, day, "dedup")

    # 异步去重是 fire-and-forget（后台线程 + 向量检索）
    deadline = time.time() + 5.0
    alive = []
    while time.time() < deadline:
        alive = _count_rows(db_path, "memories", f"%{marker}%")
        if len(alive) <= 1:
            break
        time.sleep(0.25)

    return {
        "day": day,
        "threshold": threshold,
        "first_id": first,
        "second_id": second,
        "alive_rows": len(alive),
        "deduplicated": len(alive) <= 1,
    }


def _count_rows(db_path: str, table: str, like: str) -> List[int]:
    try:
        conn = sqlite3.connect(db_path, timeout=10.0)
    except sqlite3.Error:
        return []
    try:
        cursor = conn.cursor()
        cursor.execute(
            f"SELECT id FROM {table} WHERE content LIKE ? AND (is_deleted = 0 OR is_deleted IS NULL)",
            (like,),
        )
        return [row[0] for row in cursor.fetchall()]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def dedup_lossless_check(
    client,
    rec: LatencyRecorder,
    day: int,
    truth: List[Dict[str, Any]],
    ratio_threshold: float = 1.0,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """检查去重是否「无损」：每条写入的内容是否仍有等价副本存活。

    完全重复的陈述被合并属预期；若某条**独有**内容在库中找不到等价副本，
    说明它被静默删除，属于数据丢失。
    """
    import difflib
    import re

    if db_path:
        alive_rows = _db_rows(db_path)
        alive_contents = [row.get("content") or "" for row in alive_rows]
    else:
        items = journeys.search_3d(client, rec, day, query=None, limit=1000)
        alive_contents = [_content_of(item) for item in items]
    contents = [
        content
        for content in {
            item.get("content")
            for item in truth
            if item.get("agent", "default") == "default"
            and item.get("content")
            and not item.get("archived")
        }
    ]

    def _normalize(text: str) -> str:
        return re.sub(r"[\s，。、；：！？,.;:!?（）()【】\"'“”‘’~～…—-]+", "", text or "")

    alive_normalized = [_normalize(text) for text in alive_contents if text]
    missing: List[str] = []
    for content in contents:
        normalized = _normalize(content)
        if not normalized:
            continue
        found = any(
            normalized == candidate
            or difflib.SequenceMatcher(None, normalized, candidate).ratio() >= ratio_threshold
            for candidate in alive_normalized
        )
        if not found:
            missing.append(content[:40])

    return {
        "day": day,
        "distinct_contents": len(contents),
        "alive_memories": len(alive_contents),
        "missing": len(missing),
        "lossless": not missing,
        "missing_samples": missing[:5],
    }


def burst_probe(
    client,
    rec: LatencyRecorder,
    day: int,
    workers: int = 4,
    tasks: int = 40,
    query: str = "团子",
) -> Dict[str, Any]:
    """并发检索压测：多线程同时发起搜索，观察 p95/p99 与失败率。"""
    import time
    from concurrent.futures import ThreadPoolExecutor

    def _one(_index: int):
        started = time.perf_counter()
        try:
            resp = client.post(
                "/api/memories/search", json={"query": query, "limit": 5}
            )
            status = resp.status_code
        except Exception:
            status = -1
        elapsed = (time.perf_counter() - started) * 1000.0
        rec.add("burst.search", "POST", "/api/memories/search", status, elapsed, status == 200, "burst", day)
        return status, elapsed

    with ThreadPoolExecutor(max_workers=workers) as pool:
        samples = list(pool.map(_one, range(tasks)))

    values = sorted(item[1] for item in samples)
    failures = sum(1 for item in samples if item[0] != 200)
    return {
        "day": day,
        "workers": workers,
        "tasks": tasks,
        "failures": failures,
        "p50_ms": round(percentile(values, 0.50), 2),
        "p95_ms": round(percentile(values, 0.95), 2),
        "p99_ms": round(percentile(values, 0.99), 2),
        "max_ms": round(values[-1], 2) if values else 0.0,
    }


def context_report(
    client,
    rec: LatencyRecorder,
    day: int,
    max_summaries: int = 10,
    context_manager=None,
) -> Dict[str, Any]:
    """上下文摘要（记录）状态：消息数、摘要数、是否超出保留上限。

    统计优先取 ContextManager 的完整消息列表（HTTP 接口有 ``limit`` 窗口，
    长会话下会截断）；HTTP 口径另行记录，用于交叉核对。
    """
    resp = journeys._record(
        client,
        rec,
        "context.messages.inspect",
        "GET",
        "/api/context/messages/agent-default",
        "context",
        day,
        params={"limit": 500},
    )
    api_messages: List[Dict[str, Any]] = []
    if resp.status_code == 200:
        payload = resp.json()
        api_messages = payload.get("messages") or payload.get("data") or []

    messages = api_messages
    if context_manager is not None:
        try:
            messages = context_manager.get_messages("agent-default", limit=100000) or []
        except Exception:
            messages = api_messages

    summaries = [
        m
        for m in messages
        if (m.get("content_type") == "diary_summary")
        or m.get("is_diary_summary")
        or str(m.get("content", "")).startswith("[上下文摘要")
    ]
    return {
        "day": day,
        "messages": len(messages),
        "api_messages": len(api_messages),
        "summaries": len(summaries),
        "max_summaries_in_context": max_summaries,
        "within_limit": len(summaries) <= max_summaries,
    }


def context_summary_probe(
    client,
    rec: LatencyRecorder,
    day: int,
    services,
    session_id: str = "agent-default",
    rounds: int = 14,
) -> Dict[str, Any]:
    """验证自动摘要的两条产品行为。

    A. **保留上限**：连续追加摘要且不删除原始消息（``summarized_up_to_index=0``），
       摘要数应稳定在 ``context.max_summaries_in_context``。
    B. **重复摘要**：``summarized_up_to_index`` 递增时是否误删已落库的旧摘要。

    说明：真实启动时由 ``start_auto_summary`` 后台任务调用该方法；模拟模式的假 LLM
    不会主动发出 ``save_diary_entry`` 工具调用，故此处按同一入参直接调用产品方法，
    并通过 ``GET /api/context/messages`` 观测结果。
    """
    from config.settings import settings

    context_manager = services.context_manager
    max_summaries = settings.config.context.max_summaries_in_context

    applied = 0
    for index in range(rounds):
        try:
            ok = context_manager.replace_messages_with_summary(
                session_id=session_id,
                summary_entries=[f"上限探针摘要 {index + 1}：用户围绕 12 个主题持续记录生活。"],
                summarized_up_to_index=0,
            )
            applied += 1 if ok else 0
        except Exception:
            break

    snapshot = context_report(
        client, rec, day, max_summaries, context_manager=context_manager
    )
    snapshot["rounds"] = rounds
    snapshot["applied"] = applied

    before = snapshot.get("summaries", 0)
    incremental_applied = 0
    for index in range(3):
        try:
            ok = context_manager.replace_messages_with_summary(
                session_id=session_id,
                summary_entries=[f"递增探针摘要 {index + 1}：摘要范围内消息被替换。"],
                summarized_up_to_index=index + 1,
            )
            incremental_applied += 1 if ok else 0
        except Exception:
            break
    after = context_report(
        client, rec, day, max_summaries, context_manager=context_manager
    ).get("summaries", 0)
    snapshot["incremental"] = {
        "applied": incremental_applied,
        "before": before,
        "after": after,
        "old_summaries_removed": after < min(before, max_summaries),
    }
    return snapshot


def db_growth(data_dir: str) -> Dict[str, Any]:
    """沙盒数据目录的文件体积快照（评估长期使用的存储增长）。"""
    total = 0
    files: Dict[str, int] = {}
    for root, _dirs, names in os.walk(data_dir):
        for name in names:
            if name.lower().endswith(("-wal", "-shm", "-journal")):
                continue
            path = os.path.join(root, name)
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            total += size
            files[os.path.relpath(path, data_dir)] = size
    top = sorted(files.items(), key=lambda kv: kv[1], reverse=True)[:12]
    return {"total_bytes": total, "files": dict(top), "file_count": len(files)}
