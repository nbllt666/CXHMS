"""真实服务长跑的指标计算。

与 ``scripts/sandbox_longterm/metrics.py`` 的分工：
    - 衰减期望值、主题识别、内容提取等**公式与口径直接复用**该模块，不在此复制，
      避免同一个物理量出现两套真相（spec「复用指标口径」要求）；
    - 本模块只补充「真实 HTTP/SSE 客户端」才需要的采集：TTFT 分位、错误分类、
      token 估算，以及按真实端点路径取数的检查点快照。

客户端约定（与 Task 6 的 ``client.py`` 对齐，同时兼容压测 recorder 形态）：
    - ``client.get(path, params=...)`` 或 ``client.request("GET", path, params=...)``
    - ``client.post(path, json=..., params=...)``
    - 返回值需有 ``status_code`` 与 ``json()``
    - ``client.records`` 为逐次调用记录列表（键名兼容 ``latency_ms`` / ``ms``）
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional, Sequence

from scripts.sandbox_longterm.latency import percentile
from scripts.sandbox_longterm.metrics import (
    _content_of,
    _topic_of,
    elapsed_days,
    expected_time_score,
)
from scripts.sandbox_longterm.persona import TOPICS

# 阈值来源：spec 附录 A / checklist 第五节「衰减误差 ≤ 0.01」
DECAY_TOLERANCE = 0.01
# /api/memories/3d 后端把 limit 夹到 1-100（backend/api/routers/memory.py）
DECAY_SWEEP_LIMIT = 100
# config.max_summaries_in_context 的缺省值（config/default.yaml）
DEFAULT_MAX_SUMMARIES = 10
CONTEXT_PAGE_LIMIT = 500
# token 估算口径：字符数 / 4（spec tasks 8.2）
CHARS_PER_TOKEN = 4

PROMPT_CHAR_KEYS = ("prompt_chars", "request_chars", "input_chars")
COMPLETION_CHAR_KEYS = ("completion_chars", "response_chars", "output_chars", "content_chars")
SSE_CATEGORIES = ("chat_stream",)


# --------------------------------------------------------------------------- #
# 客户端适配
# --------------------------------------------------------------------------- #


def _call_get(
    client,
    path: str,
    params: Optional[Dict[str, Any]] = None,
    category: str = "metrics",
    day: int = 0,
):
    """兼容两种客户端形态：``client.get`` 与 ``RealClient.request``。"""
    getter = getattr(client, "get", None)
    if callable(getter):
        return getter(path, params=params)
    requester = getattr(client, "request", None)
    if callable(requester):
        return requester(f"{category}.get", "GET", path, category, day, None, params)
    raise TypeError("客户端需提供 get() 或 request() 方法")


def _call_post(
    client,
    path: str,
    json_body: Optional[Dict[str, Any]] = None,
    params: Optional[Dict[str, Any]] = None,
    category: str = "metrics",
    day: int = 0,
):
    poster = getattr(client, "post", None)
    if callable(poster):
        return poster(path, json=json_body, params=params)
    requester = getattr(client, "request", None)
    if callable(requester):
        return requester(
            f"{category}.post", "POST", path, category, day, json_body, params
        )
    raise TypeError("客户端需提供 post() 或 request() 方法")


def _payload(resp) -> Dict[str, Any]:
    """状态码非 2xx、响应为 ``None`` 或响应体非 dict 时返回空 dict。"""
    if getattr(resp, "status_code", 0) != 200:
        return {}
    try:
        body = resp.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


def _record_dict(record: Any) -> Dict[str, Any]:
    """调用记录兼容 dict 与 ``CallRecord`` dataclass（``to_dict`` 优先）。"""
    if isinstance(record, dict):
        return record
    to_dict = getattr(record, "to_dict", None)
    if callable(to_dict):
        try:
            payload = to_dict()
            if isinstance(payload, dict):
                return payload
        except Exception:
            pass
    raw = getattr(record, "__dict__", None)
    return dict(raw) if isinstance(raw, dict) else {}


def _max_summaries_default() -> int:
    """读取产品配置的上限；配置层不可用时回退到 default.yaml 的值。"""
    try:
        from config.settings import settings

        return int(settings.config.context.max_summaries_in_context)
    except Exception:
        return DEFAULT_MAX_SUMMARIES


def _ms_of(record: Dict[str, Any]) -> float:
    value = record.get("latency_ms")
    if value is None:
        value = record.get("ms", 0.0)
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _is_sse(record: Dict[str, Any]) -> bool:
    return (
        record.get("category") in SSE_CATEGORIES
        or str(record.get("path", "")).endswith("/chat/stream")
        or record.get("ttft_ms") is not None
    )


# --------------------------------------------------------------------------- #
# 衰减一致性
# --------------------------------------------------------------------------- #


def decay_conformance(
    client,
    day: int,
    truth: Sequence[Dict[str, Any]],
    tolerance: float = DECAY_TOLERANCE,
) -> Dict[str, Any]:
    """比对 ``component_scores.time`` 与独立解析式（不带 query 全量扫一遍）。

    存活口径：truth 中未被标记 ``archived`` 的条目，且确实出现在 3D 检索返回里；
    未返回的存活条目单列在 ``missing_alive``，不参与误差统计（避免把过滤误判为漂移）。
    """
    resp = _call_post(
        client,
        "/api/memories/3d",
        params={"limit": DECAY_SWEEP_LIMIT},
        category="memory_search",
        day=day,
    )
    body = _payload(resp)
    items = body.get("memories") or []
    by_id: Dict[Any, Dict[str, Any]] = {}
    for item in items:
        key = item.get("id")
        if key is not None:
            by_id[key] = item

    expected_alive = [
        record for record in truth if not record.get("archived") and record.get("id") is not None
    ]
    samples: List[Dict[str, Any]] = []
    missing_alive: List[Any] = []
    for record in expected_alive:
        item = by_id.get(record["id"])
        if item is None:
            missing_alive.append(record["id"])
            continue
        components = item.get("component_scores") or {}
        actual = components.get("time")
        if actual is None:
            missing_alive.append(record["id"])
            continue
        importance_score = item.get("importance_score")
        if importance_score is None:
            importance_score = float(record.get("importance", 3)) / 5.0
        age_days = elapsed_days(item.get("created_at"))
        expected = expected_time_score(
            float(importance_score),
            age_days,
            int(item.get("reactivation_count") or 0),
            float(item.get("emotion_score") or 0.0),
        )
        abs_error = abs(expected - float(actual))
        samples.append(
            {
                "id": record["id"],
                "importance": record.get("importance"),
                "importance_score": round(float(importance_score), 4),
                "age_days": round(age_days, 3),
                "expected": round(expected, 6),
                "actual": round(float(actual), 6),
                "abs_error": round(abs_error, 6),
                "within_tolerance": abs_error <= tolerance,
            }
        )

    errors = [sample["abs_error"] for sample in samples]
    groups: Dict[str, List[float]] = {}
    for sample in samples:
        groups.setdefault(str(sample.get("importance")), []).append(sample["abs_error"])

    # 无样本时不得输出 0.0（会把「没采到」误读成「零误差」），一律 None + note
    mean_abs_error = round(sum(errors) / len(errors), 6) if errors else None
    max_abs_error = round(max(errors), 6) if errors else None

    return {
        "day": day,
        "status": getattr(resp, "status_code", 0),
        "sweep_limit": DECAY_SWEEP_LIMIT,
        "alive_expected": len(expected_alive),
        "samples": len(samples),
        "missing_alive": missing_alive[:20],
        "missing_alive_count": len(missing_alive),
        "tolerance": tolerance,
        "mean_abs_error": mean_abs_error,
        "max_abs_error": max_abs_error,
        "note": "" if samples else "no_samples",
        "passed": bool(errors) and all(error <= tolerance for error in errors),
        "by_importance": {
            key: {
                "count": len(values),
                "mean_abs_error": round(sum(values) / len(values), 6),
                "max_abs_error": round(max(values), 6),
            }
            for key, values in sorted(groups.items())
        },
        "detail": samples[:40],
    }


# --------------------------------------------------------------------------- #
# 召回质量
# --------------------------------------------------------------------------- #


def _listed_items(resp, keys: Sequence[str]) -> List[Dict[str, Any]]:
    body = _payload(resp)
    for key in keys:
        value = body.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


def _search_like(client, query: str, k: int, day: int = 0) -> List[Dict[str, Any]]:
    resp = _call_post(
        client,
        "/api/memories/search",
        json_body={"query": query, "limit": k},
        category="memory_search",
        day=day,
    )
    return _listed_items(resp, ("memories", "results", "data"))


def _semantic(client, query: str, k: int, day: int = 0) -> List[Dict[str, Any]]:
    resp = _call_post(
        client,
        "/api/memories/semantic-search",
        json_body={"query": query, "limit": k, "threshold": 0.0},
        category="memory_search",
        day=day,
    )
    return _listed_items(resp, ("results", "memories", "data"))


def _search_3d(client, query: str, k: int, day: int = 0) -> List[Dict[str, Any]]:
    resp = _call_post(
        client,
        "/api/memories/3d",
        params={"query": query, "limit": k},
        category="memory_search",
        day=day,
    )
    return _listed_items(resp, ("memories", "results", "data"))


def _topic_key_of(record: Dict[str, Any]) -> Optional[str]:
    key = record.get("topic")
    if isinstance(key, str) and key:
        return key
    return _topic_of(record.get("content") or "")


def recall_report(
    client,
    day: int,
    truth: Sequence[Dict[str, Any]],
    k: int = 5,
    alive_ids: Optional[set] = None,
) -> Dict[str, Any]:
    """三个检索入口的主题命中率 / precision@k / recall@k / MRR。

    分母口径：**存活且有真值**的主题。存活集合默认取 truth 中未归档的条目；
    归档/被清理的主题不参与分母，避免把「已按产品规则删除」算成召回失败。
    """
    alive = (
        alive_ids
        if alive_ids is not None
        else {record.get("id") for record in truth if not record.get("archived")}
    )
    alive_topics = {
        _topic_key_of(record)
        for record in truth
        if record.get("id") in alive and _topic_key_of(record)
    }
    endpoints = {
        "search_like": lambda topic: _search_like(client, topic.key, k, day),
        "semantic": lambda topic: _semantic(client, topic.query, k, day),
        "3d": lambda topic: _search_3d(client, topic.key, k, day),
    }

    report: Dict[str, Any] = {
        "day": day,
        "k": k,
        "alive_memories": len(alive),
        "covered_topics": sorted(alive_topics),
        "endpoints": {},
    }
    for name, fetcher in endpoints.items():
        hits = 0
        precision_sum = 0.0
        recall_sum = 0.0
        mrr_sum = 0.0
        queries = 0
        detail: List[Dict[str, Any]] = []
        for topic in TOPICS:
            if topic.key not in alive_topics:
                continue
            relevant = len(
                [
                    record
                    for record in truth
                    if record.get("id") in alive and _topic_key_of(record) == topic.key
                ]
            )
            items = fetcher(topic)
            queries += 1
            topics = [_topic_of(_content_of(item)) for item in items]
            relevant_retrieved = sum(1 for key in topics if key == topic.key)
            detail.append(
                {
                    "topic": topic.key,
                    "relevant": relevant,
                    "returned": len(items),
                    "relevant_retrieved": relevant_retrieved,
                    "hit": relevant_retrieved > 0,
                    "top": _content_of(items[0])[:24] if items else "",
                }
            )
            if relevant_retrieved:
                hits += 1
                mrr_sum += 1.0 / (topics.index(topic.key) + 1)
            precision_sum += relevant_retrieved / len(items) if items else 0.0
            recall_sum += min(relevant_retrieved / relevant, 1.0) if relevant else 0.0

        report["endpoints"][name] = {
            "queries": queries,
            "topic_hit_rate": round(hits / queries, 4) if queries else 0.0,
            "precision_at_k": round(precision_sum / queries, 4) if queries else 0.0,
            "recall_at_k": round(recall_sum / queries, 4) if queries else 0.0,
            "mrr": round(mrr_sum / queries, 4) if queries else 0.0,
            "detail": detail,
        }
    return report


# --------------------------------------------------------------------------- #
# 上下文摘要
# --------------------------------------------------------------------------- #


def _is_summary(message: Dict[str, Any]) -> bool:
    if message.get("content_type") == "diary_summary":
        return True
    if message.get("is_diary_summary"):
        return True
    metadata = message.get("metadata") or {}
    if isinstance(metadata, dict) and metadata.get("is_diary_summary"):
        return True
    return str(message.get("content", "")).startswith("[上下文摘要")


def context_report(
    client,
    day: int,
    max_summaries: Optional[int] = None,
    session_id: str = "agent-default",
) -> Dict[str, Any]:
    """消息数 / 日记摘要数 / 是否超出保留上限（上限默认读产品配置）。"""
    limit = _max_summaries_default() if max_summaries is None else int(max_summaries)
    resp = _call_get(
        client,
        f"/api/context/messages/{session_id}",
        params={"limit": CONTEXT_PAGE_LIMIT},
        category="context",
        day=day,
    )
    body = _payload(resp)
    messages = body.get("messages") or []
    summaries = [message for message in messages if _is_summary(message)]
    return {
        "day": day,
        "session_id": session_id,
        "status": getattr(resp, "status_code", 0),
        "messages": len(messages),
        "summaries": len(summaries),
        "max_summaries_in_context": limit,
        "within_limit": len(summaries) <= limit,
        "api_limit": CONTEXT_PAGE_LIMIT,
    }


# --------------------------------------------------------------------------- #
# 存储增长
# --------------------------------------------------------------------------- #


def db_growth(data_root: str, top: int = 12) -> Dict[str, Any]:
    """沙盒数据目录的体积快照（WAL/SHM/journal 为运行时副产物，不计入）。"""
    total = 0
    files: Dict[str, int] = {}
    for root, _dirs, names in os.walk(data_root):
        for name in names:
            if name.lower().endswith(("-wal", "-shm", "-journal")):
                continue
            path = os.path.join(root, name)
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            total += size
            files[os.path.relpath(path, data_root)] = size
    ranked = sorted(files.items(), key=lambda pair: (-pair[1], pair[0]))[:top]
    return {
        "data_root": data_root,
        "total_bytes": total,
        "file_count": len(files),
        "top_files": [{"path": name, "bytes": size} for name, size in ranked],
        "files": dict(ranked),
    }


# --------------------------------------------------------------------------- #
# 延迟 / 错误 / token
# --------------------------------------------------------------------------- #


def _latency_block(records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    values = sorted(_ms_of(record) for record in records)
    ttft = sorted(
        float(record["ttft_ms"])
        for record in records
        if record.get("ttft_ms") is not None
    )
    count = len(values)
    ok = sum(1 for record in records if record.get("ok"))
    return {
        "count": count,
        "ok": ok,
        "fail": count - ok,
        "success_rate": round(ok / count, 4) if count else 0.0,
        "p50_ms": round(percentile(values, 0.50), 2),
        "p90_ms": round(percentile(values, 0.90), 2),
        "p95_ms": round(percentile(values, 0.95), 2),
        "p99_ms": round(percentile(values, 0.99), 2),
        "max_ms": round(values[-1], 2) if values else 0.0,
        "mean_ms": round(sum(values) / count, 2) if count else 0.0,
        "ttft_count": len(ttft),
        "ttft_p50_ms": round(percentile(ttft, 0.50), 2),
        "ttft_p95_ms": round(percentile(ttft, 0.95), 2),
    }


def latency_summary(records: Sequence[Any]) -> Dict[str, Any]:
    """overall + by_category 的分位统计；TTFT 仅由 SSE 记录贡献。"""
    records = [_record_dict(record) for record in records or []]
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for record in records:
        groups.setdefault(str(record.get("category") or "general"), []).append(record)
    return {
        "overall": _latency_block(records),
        "by_category": {
            name: _latency_block(items) for name, items in sorted(groups.items())
        },
        "sse_records": sum(1 for record in records if _is_sse(record)),
    }


def error_breakdown(records: Sequence[Any]) -> Dict[str, Any]:
    """失败调用的分类聚合：错误类型 / 状态码 / 端点。"""
    records = [_record_dict(record) for record in records or []]
    failures = [record for record in records if not record.get("ok")]
    by_kind: Dict[str, int] = {}
    by_status: Dict[str, int] = {}
    by_op: Dict[str, int] = {}
    for record in failures:
        kind = record.get("error_kind") or "unspecified"
        by_kind[kind] = by_kind.get(kind, 0) + 1
        status = str(record.get("status"))
        by_status[status] = by_status.get(status, 0) + 1
        op = str(record.get("op") or record.get("path") or "unknown")
        by_op[op] = by_op.get(op, 0) + 1
    return {
        "total": len(records),
        "failures": len(failures),
        "failure_rate": round(len(failures) / len(records), 4) if records else 0.0,
        "by_error_kind": dict(sorted(by_kind.items())),
        "by_status": dict(sorted(by_status.items())),
        "by_op": dict(sorted(by_op.items())),
        "samples": [
            {
                "op": record.get("op"),
                "path": record.get("path"),
                "status": record.get("status"),
                "error_kind": record.get("error_kind") or "unspecified",
                "detail": str(record.get("detail") or "")[:160],
            }
            for record in failures[:10]
        ],
    }


def token_estimate(records: Sequence[Any]) -> Dict[str, Any]:
    """按「字符数 / 4」估算 token。

    只有记录里确实带**正数**内容长度字段（``prompt_chars`` / ``completion_chars`` 等）
    时才能算；缺字段或为 0 视为「未采集」，返回 0 并在 ``basis`` 里注明口径，不做无依据外推。
    """
    records = [_record_dict(record) for record in records or []]
    prompt_chars = 0
    completion_chars = 0
    measured = 0
    for record in records:
        found = False
        for key in PROMPT_CHAR_KEYS:
            value = record.get(key)
            if isinstance(value, (int, float)) and value > 0:
                prompt_chars += int(value)
                found = True
                break
        for key in COMPLETION_CHAR_KEYS:
            value = record.get(key)
            if isinstance(value, (int, float)) and value > 0:
                completion_chars += int(value)
                found = True
                break
        measured += 1 if found else 0
    prompt_tokens = round(prompt_chars / CHARS_PER_TOKEN)
    completion_tokens = round(completion_chars / CHARS_PER_TOKEN)
    return {
        "records": len(records),
        "records_with_length": measured,
        "prompt_chars": prompt_chars,
        "completion_chars": completion_chars,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "chars_per_token": CHARS_PER_TOKEN,
        "basis": "chars/4"
        if measured
        else "no-length-fields: 记录未携带内容长度，按 0 处理",
    }
