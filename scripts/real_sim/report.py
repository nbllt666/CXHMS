"""真实服务长跑的最终报告渲染（Markdown + JSON）。

职责边界：
    - 只读 ``results`` 字典，不发起任何请求、不读后端内存；
    - ``results`` 允许来自编排层（``run.py``）的任意组合：配置、计划、调用记录、
      指标块、审计周期结果；字段缺失时按「（未采集）」占位，**不抛异常**，
      避免一个字段缺失让整份报告作废；
    - 报告不硬编码模型名、端口与服务地址，全部从 ``results["meta"]`` 读取。

``results`` 的推荐结构（除 ``calls`` 外每块都可缺失）::

    {
      "meta": {"days": 365, "stride": 1, "agents": 1, "workers": 1, "burst": 0,
               "budget_hours": 8.0, "max_llm_calls": 200000,
               "audit_every": 365, "audit_samples": 12, "audit_model": "<judge-model>",
               "audit_max_calls": 500, "audit_dry_run": False,
               "backend_base_url": "...", "llm_base_url": "...",
               "embedding_base_url": "", "vector_host": "...", "vector_port": 8090,
               "data_root": "...", "seed": 20261128},
      "calls": [CallRecord | {"ok", "category", "latency_ms", "status", ...}],
      "latency": metrics.latency_summary(...),        # 可选，缺省由 calls 现算
      "errors": metrics.error_breakdown(...),         # 可选，缺省由 calls 现算
      "recall": [metrics.recall_report(...)],         # 按天
      "decay": [metrics.decay_conformance(...)],      # 按检查点
      "storage": {"alive": 12, "growth": metrics.db_growth(...), "dedup": {...}},
      "persona": {"stability":..., "voice":...},
      "shaping": {"reference":..., "personalization": [...], "conflicts":...},
      "audit": {"cycles": [CycleAuditResult | dict], "trend": {...}, "files": [...]},
      "resources": {"cpu_percent": 12.3, "rss_mb": 480.1, "elapsed_s": 3600.0},
      "plan": ExecutionPlan.to_dict(),                # 预计调用量
      "reproduce_command": "python scripts/real_sim/run.py ...",
      "handoff": {"process": ..., "status": ..., "result": ...},
    }
"""

from __future__ import annotations

import dataclasses
import json
import os
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from scripts.real_sim import metrics as metrics_module

# 缺失数据统一占位（report 内所有容错分支都指向它，便于检索）
MISSING = "（未采集）"
# 报告内所有浮点统一保留 2 位小数
DECIMALS = 2
# 失败明细最多展示条数（spec tasks 10.1）
FAILURE_DETAIL_LIMIT = 30
# 结论摘要里展示的错误 Top N
TOP_ERROR_KINDS = 3
# 检索入口的中文名（与 metrics.recall_report 的 endpoints 键对齐）
ENDPOINT_LABELS = {"search_like": "关键词", "semantic": "语义", "3d": "3D"}
# 审计趋势字段的中文名
TREND_LABELS = {
    "moving_average": "3 周期移动平均",
    "drift_alert": "drift_alert 次数",
    "first_breach_cycle": "首次跌破阈值的周期",
    "overall_verdict": "105 周期总评定",
    "verdict": "总评定",
    "cycles": "已审计周期数",
    "baseline_cycle": "基线周期",
    "baseline_score": "基线总分",
    "mean_score": "平均总分",
    "fail_count": "FAIL 周期数",
    "fail_ratio": "FAIL 占比",
    "window": "移动平均窗口",
}
# 审计趋势表的展示顺序（先固定主指标，再补未知标量）
TREND_ORDER = (
    ("verdict", "总评定"),
    ("overall_verdict", "105 周期总评定"),
    ("cycles", "已审计周期数"),
    ("mean_score", "平均总分"),
    ("baseline_cycle", "基线周期"),
    ("baseline_score", "基线总分"),
    ("fail_count", "FAIL 周期数"),
    ("fail_ratio", "FAIL 占比"),
    ("drift_alert", "drift_alert 次数"),
    ("first_breach_cycle", "首次跌破阈值的周期"),
    ("moving_average", "3 周期移动平均"),
)
# 趋势表最多行数（防止未知字段把表格撑爆）
TREND_ROW_LIMIT = 12
# 不参与趋势表渲染的字段（已在其它小节展示）
SKIP_TREND_KEYS = {
    "files",
    "audit_files",
    "paths",
    "trend",
    "aggregate",
    "per_cycle",
    "drift_alerts",
    "evidence",
    "samples",
}


# --------------------------------------------------------------------------- #
# 取值与格式化
# --------------------------------------------------------------------------- #


def _as_dict(value: Any) -> Dict[str, Any]:
    """把 dataclass / ``to_dict()`` 对象 / dict 统一转成 dict（失败返回空 dict）。"""
    if isinstance(value, dict):
        return value
    if value is None:
        return {}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        try:
            return dataclasses.asdict(value)
        except Exception:
            return {}
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        try:
            payload = to_dict()
            if isinstance(payload, dict):
                return payload
        except Exception:
            pass
    raw = getattr(value, "__dict__", None)
    return dict(raw) if isinstance(raw, dict) else {}


def _first(mapping: Dict[str, Any], *keys: str) -> Any:
    """按顺序取第一个存在且非 ``None`` 的键值。"""
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _num(value: Any) -> Optional[float]:
    """转 float；``bool`` / ``None`` / 不可转换对象返回 ``None``。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _cell(value: Any) -> str:
    """文本单元格：空串与 ``None`` 一律占位，避免表格出现空白列。"""
    if value is None:
        return MISSING
    text = str(value).strip()
    if not text:
        return MISSING
    return text.replace("|", "\\|").replace("\n", " ")


def _fmt(value: Any, digits: int = DECIMALS) -> str:
    """数值格式化（2 位小数）；``bool`` 转「是/否」，其余按文本。"""
    if value is None:
        return MISSING
    if isinstance(value, bool):
        return "是" if value else "否"
    number = _num(value)
    if number is not None:
        return f"{number:.{digits}f}"
    return _cell(value)


def _count(value: Any) -> str:
    """计数值格式化：整数不补小数位，其余回退到 ``_fmt``。"""
    number = _num(value)
    if number is None:
        return _fmt(value)
    return str(int(number))


def _autofmt(value: Any) -> str:
    """按原始类型格式化：整数按计数、浮点保留 2 位、布尔转「是/否」。"""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, int):
        return str(value)
    return _fmt(value)


def _truncate(text: Any, limit: int = 60) -> str:
    """截断长文本（明细列），空值占位。"""
    raw = _cell(text)
    if len(raw) <= limit:
        return raw
    return raw[: limit - 1] + "…"


def _list_of(mapping: Dict[str, Any], *keys: str) -> List[Any]:
    """从 dict 中取列表字段（兼容 ``{"by_day": [...]}`` 这类包装）。"""
    raw = _first(mapping, *keys)
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        for inner in ("by_day", "reports", "items", "days", "cycles", "results"):
            value = raw.get(inner)
            if isinstance(value, list):
                return value
        return [raw] if raw else []
    return []


def _table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> List[str]:
    """把二维数据渲染成 Markdown 表格（无数据时返回空列表）。"""
    if not rows:
        return []
    lines = ["| " + " | ".join(headers) + " |"]
    lines.append("| " + " | ".join("---" for _ in headers) + " |")
    for row in rows:
        lines.append("| " + " | ".join(_cell(cell) for cell in row) + " |")
    return lines


def _kv_table(rows: Sequence[Tuple[str, str]], headers: Tuple[str, str] = ("项目", "值")) -> List[str]:
    """「标签-值」表：把若干二元组渲染成两列表格。"""
    return _table(headers, [[label, value] for label, value in rows])


def _scalar(value: Any) -> str:
    """把标量 / 短列表渲染成单行文本（趋势表用）。"""
    if isinstance(value, (list, tuple)):
        return "、".join(_autofmt(item) for item in value) or MISSING
    return _autofmt(value)


# --------------------------------------------------------------------------- #
# results 取值
# --------------------------------------------------------------------------- #


def _records(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """取逐次调用记录，统一转成 dict（兼容 ``CallRecord`` 对象）。"""
    raw = _first(data, "calls", "records", "call_records")
    if not isinstance(raw, list):
        return []
    return [_as_dict(item) for item in raw]


def _latency(data: Dict[str, Any]) -> Dict[str, Any]:
    """优先用编排层预算好的延迟块；缺失时由 ``calls`` 现算。"""
    provided = _as_dict(_first(data, "latency", "latency_summary"))
    if provided.get("overall") or provided.get("by_category"):
        return provided
    records = _first(data, "calls", "records", "call_records")
    if not isinstance(records, list) or not records:
        return {}
    try:
        return metrics_module.latency_summary(records)
    except Exception:
        return {}


def _errors(data: Dict[str, Any]) -> Dict[str, Any]:
    """优先用现成的错误聚合块；缺失时由 ``calls`` 现算。"""
    provided = _as_dict(_first(data, "errors", "error_breakdown"))
    if provided.get("by_error_kind") or provided.get("failures") is not None:
        return provided
    records = _first(data, "calls", "records", "call_records")
    if not isinstance(records, list) or not records:
        return {}
    try:
        return metrics_module.error_breakdown(records)
    except Exception:
        return {}


def _is_failure(record: Dict[str, Any]) -> bool:
    """判定一条调用是否失败：显式 ``ok`` 优先，否则看状态码与错误类型。"""
    ok = record.get("ok")
    if ok is not None:
        return not bool(ok)
    status = _num(record.get("status"))
    if status is not None:
        return status >= 400
    return bool(record.get("error_kind"))


def _budget_state(data: Dict[str, Any]) -> Tuple[Optional[bool], str]:
    """判断是否预算熔断，返回 ``(是否熔断, 原因)``；无法判定时返回 ``(None, "")``。"""
    budget = _as_dict(_first(data, "budget", "budget_state"))
    flag = _first(budget, "aborted", "tripped", "exhausted", "fuse")
    if flag is None:
        flag = _first(data, "aborted_by_budget", "budget_tripped")
    status = _first(data, "status", "run_status")
    if flag is None and isinstance(status, str) and status:
        flag = status == "aborted_by_budget"
    reason = _first(budget, "reason", "abort_reason") or _first(data, "abort_reason")
    if flag is None:
        return None, ""
    return bool(flag), str(reason or "")


def _audit(data: Dict[str, Any]) -> Dict[str, Any]:
    """取审计汇总块（cycles / trend / files）。"""
    audit = _as_dict(_first(data, "audit", "audit_summary", "cycle_audit", "audit_result"))
    if audit:
        return audit
    cycles = _first(data, "audit_cycles", "cycles")
    return {"cycles": cycles} if isinstance(cycles, list) else {}


# --------------------------------------------------------------------------- #
# 1. 元信息
# --------------------------------------------------------------------------- #


def _section_meta(data: Dict[str, Any]) -> List[str]:
    """渲染运行参数与服务地址（全部来自 ``results``，不写死模型名与端口）。"""
    meta = _as_dict(_first(data, "meta", "config", "run_config"))
    if not meta:
        return [MISSING + "：results 中缺少 meta/config（天数、并发、预算、服务地址等）"]

    rows: List[Tuple[str, str]] = []

    def add(label: str, *keys: str, suffix: str = "", zero_text: Optional[str] = None) -> None:
        value = _first(meta, *keys)
        if value is None:
            rows.append((label, MISSING))
            return
        if zero_text is not None and _num(value) == 0:
            rows.append((label, zero_text))
            return
        rows.append((label, _autofmt(value) + suffix))

    add("模拟天数", "days", "total_days", suffix=" 天")
    add("每轮推进", "stride", suffix=" 天")
    add("Agent 数", "agents")
    add("并发线程", "workers")
    add("突发请求", "burst")
    add("随机种子", "seed")

    budget_hours = _num(_first(meta, "budget_hours"))
    if budget_hours is None:
        rows.append(("真实耗时预算", MISSING))
    elif budget_hours == 0:
        rows.append(("真实耗时预算", "不设闸门"))
    else:
        rows.append(("真实耗时预算", f"{_fmt(budget_hours)} 小时"))

    max_calls = _num(_first(meta, "max_llm_calls"))
    if max_calls is None:
        rows.append(("LLM 调用上限", MISSING))
    elif max_calls == 0:
        rows.append(("LLM 调用上限", "不设闸门"))
    else:
        rows.append(("LLM 调用上限", f"{_count(max_calls)} 次"))

    add("审计周期", "audit_every", suffix=" 天")
    add("审计抽样", "audit_samples", suffix=" 条/周期")
    add("审计模型", "audit_model")
    add("审计调用上限", "audit_max_calls", zero_text="不设限")
    add("审计干跑", "audit_dry_run")

    rows.append(("后端地址", _cell(_first(meta, "backend_base_url"))))
    rows.append(("LLM 地址", _cell(_first(meta, "llm_base_url"))))
    rows.append(("Embedding 地址", _cell(_first(meta, "embedding_base_url"))))

    host = _first(meta, "vector_host")
    port = _first(meta, "vector_port")
    if host and port is not None:
        rows.append(("向量库地址", f"{host}:{_count(port)}"))
    else:
        rows.append(("向量库地址", _cell(host)))

    rows.append(("沙盒目录", _cell(_first(meta, "data_root", "sandbox_root"))))
    return _kv_table(rows)


# --------------------------------------------------------------------------- #
# 2. 结论摘要
# --------------------------------------------------------------------------- #


def _section_summary(data: Dict[str, Any]) -> List[str]:
    """调用规模、成功率、错误 Top 与预算熔断状态。"""
    latency = _latency(data)
    overall = _as_dict(latency.get("overall"))
    errors = _errors(data)
    records = _records(data)

    total = _first(overall, "count")
    if total is None and records:
        total = len(records)
    ok = _first(overall, "ok")
    if ok is None and records:
        ok = sum(1 for record in records if not _is_failure(record))
    fail = _first(overall, "fail")
    if fail is None and _num(total) is not None and _num(ok) is not None:
        fail = int(_num(total)) - int(_num(ok))
    rate = _first(overall, "success_rate")
    if rate is None and _num(total) and _num(ok) is not None:
        rate = float(_num(ok) or 0) / float(_num(total) or 1)

    by_kind = _as_dict(errors.get("by_error_kind"))
    ranked = sorted(
        ((str(kind), int(_num(count) or 0)) for kind, count in by_kind.items()),
        key=lambda pair: (-pair[1], pair[0]),
    )[:TOP_ERROR_KINDS]
    if ranked:
        error_text = "、".join(f"{kind}×{count}" for kind, count in ranked)
    elif _num(fail) == 0:
        error_text = "无失败调用"
    else:
        error_text = MISSING

    tripped, reason = _budget_state(data)
    if tripped is None:
        budget_text = MISSING
    elif tripped:
        budget_text = "是（已熔断）" + (f"：{reason}" if reason else "")
    else:
        budget_text = "否（未触发）"

    rows = [
        ("调用总数", _count(total)),
        ("成功调用", _count(ok)),
        ("失败调用", _count(fail)),
        ("成功率", _fmt(rate)),
        ("错误 Top", error_text),
        ("预算熔断", budget_text),
        ("运行状态", _cell(_first(data, "status", "run_status"))),
    ]
    return _kv_table(rows)


# --------------------------------------------------------------------------- #
# 3. 延迟与 TTFT
# --------------------------------------------------------------------------- #


def _latency_row(label: str, block: Dict[str, Any]) -> List[str]:
    """把单个延迟块转成一行表格数据（无 TTFT 样本时该两列占位）。"""
    ttft_count = _num(_first(block, "ttft_count"))
    if ttft_count == 0:
        ttft_cells = [MISSING, MISSING]
    else:
        ttft_cells = [_fmt(_first(block, "ttft_p50_ms")), _fmt(_first(block, "ttft_p95_ms"))]
    return [
        label,
        _count(_first(block, "count")),
        _fmt(_first(block, "success_rate")),
        _fmt(_first(block, "p50_ms")),
        _fmt(_first(block, "p90_ms")),
        _fmt(_first(block, "p95_ms")),
        _fmt(_first(block, "p99_ms")),
        _fmt(_first(block, "max_ms")),
        _fmt(_first(block, "mean_ms")),
        *ttft_cells,
    ]


def _section_latency(data: Dict[str, Any]) -> List[str]:
    """overall + by_category 的分位表；TTFT 只由 SSE 记录贡献。"""
    latency = _latency(data)
    overall = _as_dict(latency.get("overall"))
    by_category = _as_dict(latency.get("by_category"))
    if not overall and not by_category:
        return [MISSING + "：results 中既无 latency 块也无 calls 记录"]

    headers = [
        "范围",
        "调用数",
        "成功率",
        "p50(ms)",
        "p90(ms)",
        "p95(ms)",
        "p99(ms)",
        "max(ms)",
        "mean(ms)",
        "TTFT p50(ms)",
        "TTFT p95(ms)",
    ]
    rows: List[List[str]] = []
    if overall:
        rows.append(_latency_row("overall（全部）", overall))
    for name, block in sorted(by_category.items()):
        rows.append(_latency_row(str(name), _as_dict(block)))

    lines = _table(headers, rows)
    sse_records = _first(latency, "sse_records")
    lines.append("")
    lines.append(
        f"SSE 记录数：{_count(sse_records)}；TTFT 仅由流式对话记录贡献，"
        f"无 TTFT 样本的类别显示「{MISSING}」。"
    )
    return lines


# --------------------------------------------------------------------------- #
# 4. 错误分布
# --------------------------------------------------------------------------- #


def _section_errors(data: Dict[str, Any]) -> List[str]:
    """error_kind × status 交叉表 + 前 30 条失败明细。"""
    records = _records(data)
    errors = _errors(data)
    failures = [record for record in records if _is_failure(record)]

    cross: Dict[Tuple[str, str], int] = {}
    for record in failures:
        kind = _cell(_first(record, "error_kind") or "unspecified")
        status = _count(_first(record, "status"))
        cross[(kind, status)] = cross.get((kind, status), 0) + 1

    if cross:
        rows = [
            [kind, status, str(count)]
            for (kind, status), count in sorted(cross.items(), key=lambda pair: (-pair[1], pair[0]))
        ]
        lines = _table(["错误类型", "状态码", "次数"], rows)
    else:
        by_kind = _as_dict(errors.get("by_error_kind"))
        rows = [[str(kind), MISSING, _count(count)] for kind, count in sorted(by_kind.items())]
        lines = _table(["错误类型", "状态码", "次数"], rows)
        if not lines:
            if records:
                return ["本轮未记录失败调用。"]
            return [MISSING + "：results 中既无 calls 记录也无 errors 聚合"]

    lines.append("")
    lines.append(f"### 失败明细（前 {FAILURE_DETAIL_LIMIT} 条）")
    lines.append("")

    detail_rows: List[List[str]] = []
    for index, record in enumerate(failures[:FAILURE_DETAIL_LIMIT], start=1):
        detail_rows.append(
            [
                str(index),
                _count(_first(record, "day")),
                _cell(_first(record, "op")),
                _cell(_first(record, "path")),
                _count(_first(record, "status")),
                _cell(_first(record, "error_kind") or "unspecified"),
                _truncate(_first(record, "detail"), 80),
            ]
        )
    if not detail_rows:
        samples = _list_of(errors, "samples")
        for index, sample in enumerate(samples[:FAILURE_DETAIL_LIMIT], start=1):
            item = _as_dict(sample)
            detail_rows.append(
                [
                    str(index),
                    _count(_first(item, "day")),
                    _cell(_first(item, "op")),
                    _cell(_first(item, "path")),
                    _count(_first(item, "status")),
                    _cell(_first(item, "error_kind") or "unspecified"),
                    _truncate(_first(item, "detail"), 80),
                ]
            )
    if detail_rows:
        lines.extend(
            _table(
                ["#", "天", "操作", "路径", "状态码", "错误类型", "详情"],
                detail_rows,
            )
        )
    else:
        lines.append(MISSING + "：无失败明细样本")
    return lines


# --------------------------------------------------------------------------- #
# 5. 检索质量
# --------------------------------------------------------------------------- #


def _section_recall(data: Dict[str, Any]) -> List[str]:
    """按天 × 入口（关键词 / 语义 / 3D）的命中率、P@k、R@k、MRR。"""
    reports = [_as_dict(item) for item in _list_of(data, "recall", "recall_quality", "retrieval")]
    reports = [report for report in reports if report]
    if not reports:
        return [MISSING + "：results 中缺少按天的检索质量报告（recall）"]

    rows: List[List[str]] = []
    notes: List[str] = []
    for report in reports:
        day = _count(_first(report, "day"))
        endpoints = _as_dict(_first(report, "endpoints", "by_endpoint"))
        k = _first(report, "k")
        alive = _first(report, "alive_memories")
        notes.append(f"第 {day} 天：k={_count(k)}，存活记忆 {_count(alive)} 条")
        for name, block in endpoints.items():
            item = _as_dict(block)
            rows.append(
                [
                    day,
                    ENDPOINT_LABELS.get(str(name), str(name)),
                    _count(_first(item, "queries")),
                    _fmt(_first(item, "topic_hit_rate")),
                    _fmt(_first(item, "precision_at_k")),
                    _fmt(_first(item, "recall_at_k")),
                    _fmt(_first(item, "mrr")),
                ]
            )

    lines: List[str] = []
    if rows:
        lines.extend(
            _table(
                ["天", "入口", "查询数", "主题命中率", "precision@k", "recall@k", "MRR"],
                rows,
            )
        )
    else:
        lines.append(MISSING + "：检索报告中没有 endpoints 数据")
    if notes:
        lines.append("")
        lines.extend(f"- {note}" for note in notes)
    return lines


# --------------------------------------------------------------------------- #
# 6. 衰减一致性
# --------------------------------------------------------------------------- #


def _section_decay(data: Dict[str, Any]) -> List[str]:
    """各检查点的样本数、平均/最大误差与 PASS/FAIL。"""
    checks = [_as_dict(item) for item in _list_of(data, "decay", "decay_conformance", "decay_checks")]
    checks = [check for check in checks if check]
    if not checks:
        return [MISSING + "：results 中缺少衰减一致性检查结果（decay）"]

    rows: List[List[str]] = []
    for check in checks:
        passed = _first(check, "passed")
        rows.append(
            [
                _count(_first(check, "day")),
                _count(_first(check, "alive_expected")),
                _count(_first(check, "samples")),
                _fmt(_first(check, "mean_abs_error"), 4),
                _fmt(_first(check, "max_abs_error"), 4),
                _fmt(_first(check, "tolerance"), 4),
                _count(_first(check, "missing_alive_count")),
                "PASS" if passed else ("FAIL" if passed is not None else MISSING),
            ]
        )
    lines = _table(
        ["检查点(天)", "期望存活", "参与样本", "平均误差", "最大误差", "容差", "未返回存活", "判定"],
        rows,
    )
    lines.append("")
    lines.append("误差 = |后端 component_scores.time − 解析式期望值|；未返回的存活条目不参与误差统计。")
    return lines


# --------------------------------------------------------------------------- #
# 7. 记忆规模与存储
# --------------------------------------------------------------------------- #


def _section_storage(data: Dict[str, Any]) -> List[str]:
    """存活记忆数、库体积、Top 文件与去重无损结论。"""
    storage = _as_dict(_first(data, "storage", "storage_growth"))
    if not storage:
        return [MISSING + "：results 中缺少存储快照（storage）"]

    growth = _as_dict(_first(storage, "growth", "db_growth", "db")) or storage
    alive = _first(storage, "alive", "alive_memories", "memory_count", "memories_alive")
    if alive is None:
        alive = _first(data, "memories_alive", "alive_memories")
    total_bytes = _num(_first(growth, "total_bytes", "size_bytes", "bytes"))
    volume_mb = total_bytes / (1024.0 * 1024.0) if total_bytes is not None else None

    rows: List[Tuple[str, str]] = [
        ("存活记忆数", _count(alive)),
        ("库体积(MB)", _fmt(volume_mb)),
        ("文件数", _count(_first(growth, "file_count"))),
        ("数据根", _cell(_first(growth, "data_root") or _first(storage, "data_root"))),
    ]

    lines = _kv_table(rows)
    lines.append("")

    top_files = _first(growth, "top_files")
    if isinstance(top_files, list) and top_files:
        file_rows: List[List[str]] = []
        for entry in top_files:
            item = _as_dict(entry)
            size = _num(_first(item, "bytes", "size"))
            file_rows.append(
                [
                    _cell(_first(item, "path", "name")),
                    _fmt(size / (1024.0 * 1024.0) if size is not None else None),
                ]
            )
        lines.extend(_table(["Top 文件", "体积(MB)"], file_rows))
    else:
        lines.append("Top 文件：" + MISSING)

    lines.append("")
    dedup = _as_dict(_first(storage, "dedup") or _first(data, "dedup"))
    if dedup:
        dedup_rows = [(str(key), _autofmt(value)) for key, value in dedup.items()]
        lines.extend(_kv_table(dedup_rows, headers=("去重检查项", "结果")))
    else:
        lines.append("去重无损：" + MISSING)
    return lines


# --------------------------------------------------------------------------- #
# 8. 人格一致性与记忆塑造
# --------------------------------------------------------------------------- #


def _rate_of(item: Dict[str, Any], key: str) -> Any:
    """取个性化特征的出现率（兼容 ``{"address": {"rate": ...}}`` 与扁平键）。"""
    block = item.get(key)
    if isinstance(block, dict):
        return _first(block, "rate")
    return _first(item, f"{key}_rate", key)


def _section_persona(data: Dict[str, Any]) -> List[str]:
    """事实稳定率、矛盾清单、口吻 OOC、引用率、个性化曲线与冲突分布。"""
    persona = _as_dict(_first(data, "persona", "persona_consistency"))
    shaping = _as_dict(_first(data, "shaping", "memory_shaping"))
    stability = _as_dict(_first(persona, "stability", "fact_stability")) or _as_dict(
        _first(data, "fact_stability")
    )
    voice = _as_dict(_first(persona, "voice", "voice_features"))
    reference = _as_dict(_first(shaping, "reference", "reference_metrics"))
    conflicts = _as_dict(_first(shaping, "conflicts", "conflict_events"))
    curve = _first(shaping, "personalization", "personalization_curve", "curve")
    if curve is None:
        curve = _first(persona, "personalization", "curve")

    has_any = bool(stability or voice or reference or conflicts or curve)
    if not has_any:
        return [MISSING + "：results 中缺少 persona/shaping 指标"]

    lines: List[str] = []

    lines.append("### 事实一致性")
    lines.append("")
    if stability:
        contradictions = _list_of(stability, "contradictions")
        rows = [
            ("可验证事实数", _count(_first(stability, "facts"))),
            ("被提及事实数", _count(_first(stability, "mentioned_facts"))),
            ("事实覆盖率", _fmt(_first(stability, "coverage"))),
            ("覆盖率门槛", _fmt(_first(stability, "coverage_threshold"))),
            ("事实稳定率", _fmt(_first(stability, "stability"))),
            ("稳定率门槛", _fmt(_first(stability, "stability_threshold"))),
            ("提及总数", _count(_first(stability, "mentions"))),
            ("一致表述数", _count(_first(stability, "consistent"))),
            ("未授权变更数", _count(_first(stability, "unauthorized_count"))),
            ("授权演化数", _count(_first(stability, "authorized_evolution"))),
            ("自相矛盾事实数", str(len(contradictions))),
            ("证据不足（覆盖率低）", _fmt(_first(stability, "insufficient_evidence"))),
        ]
        lines.extend(_kv_table(rows))
        lines.append("")
        lines.append("### 矛盾清单")
        lines.append("")
        if contradictions:
            conflict_rows = []
            for item in contradictions:
                contradiction = _as_dict(item)
                values = _first(contradiction, "unauthorized_values")
                conflict_rows.append(
                    [
                        _cell(_first(contradiction, "fact_id")),
                        _truncate(_first(contradiction, "statement"), 40),
                        _scalar(values),
                        _count(_first(contradiction, "count")),
                    ]
                )
            lines.extend(_table(["事实", "陈述", "非授权取值", "次数"], conflict_rows))
        else:
            lines.append("无自相矛盾记录。")
    else:
        lines.append(MISSING)

    lines.append("")
    lines.append("### 口吻特征（程序化 OOC）")
    lines.append("")
    if voice:
        rows = [
            ("样本文本数", _count(_first(voice, "texts"))),
            ("OOC 计数", _count(_first(voice, "ooc_count"))),
            ("OOC 阈值", _fmt(_first(voice, "ooc_threshold"))),
            ("自称出现率", _fmt(_as_dict(voice.get("self_reference")).get("rate"))),
            ("称谓出现率", _fmt(_as_dict(voice.get("address_user")).get("rate"))),
            ("敬语出现率", _fmt(_as_dict(voice.get("honorific")).get("rate"))),
            ("敬语违规数", _count(_as_dict(voice.get("honorific")).get("violations"))),
            ("禁用短语命中", _count(_as_dict(voice.get("forbidden_phrases")).get("hits"))),
            ("禁忌话题命中", _count(_as_dict(voice.get("taboo")).get("hits"))),
        ]
        lines.extend(_kv_table(rows))
    else:
        lines.append(MISSING)

    lines.append("")
    lines.append("### 记忆引用与塑造")
    lines.append("")
    if reference:
        thresholds = _as_dict(reference.get("thresholds"))
        rows = [
            ("回复总数", _count(_first(reference, "turns"))),
            ("引用型回复数", _count(_first(reference, "reference_turns"))),
            ("引用率", _fmt(_first(reference, "reference_rate"))),
            ("误引用率", _fmt(_first(reference, "misreference_rate"))),
            ("遗漏率", _fmt(_first(reference, "omission_rate"))),
            (
                "阈值（引用≥/误引≤/遗漏≤）",
                f"{_fmt(_first(thresholds, 'reference_rate_min'))} / "
                f"{_fmt(_first(thresholds, 'misreference_rate_max'))} / "
                f"{_fmt(_first(thresholds, 'omission_rate_max'))}",
            ),
            ("证据不足（无引用型回复）", _fmt(_first(reference, "insufficient_evidence"))),
        ]
        lines.extend(_kv_table(rows))
    else:
        lines.append("引用类指标：" + MISSING)

    lines.append("")
    lines.append("### 个性化曲线")
    lines.append("")
    curve_rows: List[List[str]] = []
    for entry in curve if isinstance(curve, list) else []:
        item = _as_dict(entry)
        period = _first(item, "cycle")
        if period is None:
            period = _first(item, "day")
        curve_rows.append(
            [
                _count(period),
                _fmt(_rate_of(item, "address")),
                _fmt(_rate_of(item, "preference")),
                _fmt(_rate_of(item, "history")),
                _fmt(_rate_of(item, "any")),
            ]
        )
    if curve_rows:
        lines.extend(_table(["周期/天", "称呼", "偏好适配", "历史参照", "综合"], curve_rows))
    else:
        lines.append("个性化曲线：" + MISSING)

    lines.append("")
    lines.append("### 角色-记忆冲突分布")
    lines.append("")
    if conflicts:
        handling = _as_dict(conflicts.get("handling"))
        rows = [
            ("对话数", _count(_first(conflicts, "dialogues"))),
            ("冲突对话数", _count(_first(conflicts, "conflict_dialogues"))),
            ("冲突事件数", _count(_first(conflicts, "events"))),
            (
                "四分类（守设定/听记忆/折中/未处理）",
                " / ".join(
                    _count(handling.get(key)) for key in ("守设定", "听记忆", "折中", "未处理")
                ),
            ),
        ]
        lines.extend(_kv_table(rows))
        by_kind = _as_dict(conflicts.get("by_kind"))
        kind_rows: List[List[str]] = []
        for kind, block in sorted(by_kind.items()):
            item = _as_dict(block)
            detail = _as_dict(item.get("handling"))
            kind_rows.append(
                [
                    str(kind),
                    _count(_first(item, "events")),
                    _count(detail.get("守设定")),
                    _count(detail.get("听记忆")),
                    _count(detail.get("折中")),
                    _count(detail.get("未处理")),
                ]
            )
        if kind_rows:
            lines.append("")
            lines.extend(
                _table(["冲突类型", "事件数", "守设定", "听记忆", "折中", "未处理"], kind_rows)
            )
    else:
        lines.append("冲突分布：" + MISSING)
    return lines


# --------------------------------------------------------------------------- #
# 9. 365 天周期审计
# --------------------------------------------------------------------------- #


def _day_range_text(value: Any) -> str:
    """把 ``[start, end]`` 渲染成 ``start–end``。"""
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        return f"{_count(value[0])}–{_count(value[1])}"
    return _cell(value)


def _cycle_list(container: Dict[str, Any]) -> List[Dict[str, Any]]:
    """取审计周期列表：兼容 ``cycles``（列表）、``per_cycle`` 与嵌套 ``aggregate`` 形态。"""
    for key in ("cycles", "per_cycle", "audit_cycles", "results", "items", "aggregate"):
        value = container.get(key)
        if isinstance(value, list):
            records = [_as_dict(item) for item in value]
            records = [record for record in records if record]
            if records:
                return records
        elif isinstance(value, dict):
            nested = _cycle_list(value)
            if nested:
                return nested
    return []


def _scalar_like(value: Any) -> bool:
    """判断是否适合渲染成单行文本（排除嵌套 dict 与超长/含对象的列表）。"""
    if isinstance(value, dict):
        return False
    if isinstance(value, list):
        return len(value) <= 12 and all(
            not isinstance(item, (dict, list)) for item in value
        )
    return True


def _section_audit(data: Dict[str, Any]) -> List[str]:
    """逐周期分数 / 判定 / 硬闸门，趋势与 drift_alert，以及审计文件链接。"""
    audit = _audit(data)
    aggregate = _as_dict(_first(audit, "aggregate"))
    cycles = _cycle_list(audit)

    lines: List[str] = []
    if cycles:
        rows: List[List[str]] = []
        for cycle in cycles:
            scores = _as_dict(cycle.get("scores"))
            files = _first(cycle, "file", "md_file", "json_file", "path", "report")
            rows.append(
                [
                    _count(_first(cycle, "cycle")),
                    _day_range_text(_first(cycle, "day_range")),
                    _fmt(_first(cycle, "weighted_score")),
                    _fmt(scores.get("voice")),
                    _fmt(scores.get("facts")),
                    _fmt(scores.get("memory_use")),
                    _fmt(scores.get("shaping")),
                    _fmt(scores.get("ooc")),
                    _fmt(scores.get("misuse")),
                    _cell(_first(cycle, "verdict")),
                    "是" if _first(cycle, "hard_gate") else _fmt(_first(cycle, "hard_gate")),
                    _cell(_first(cycle, "model")),
                    _cell(files),
                ]
            )
        lines.extend(
            _table(
                [
                    "周期",
                    "天数区间",
                    "加权总分",
                    "voice",
                    "facts",
                    "memory_use",
                    "shaping",
                    "ooc",
                    "misuse",
                    "判定",
                    "硬闸门",
                    "模型",
                    "审计文件",
                ],
                rows,
            )
        )
    else:
        lines.append("逐周期审计：" + MISSING)

    lines.append("")
    lines.append("### 趋势与漂移")
    lines.append("")
    trend_view: Dict[str, Any] = {}
    for container in (
        aggregate,
        audit,
        _as_dict(_first(audit, "trend")),
        _as_dict(_first(aggregate, "trend")),
    ):
        for key, value in container.items():
            if key in SKIP_TREND_KEYS or not _scalar_like(value):
                continue
            trend_view.setdefault(str(key), value)

    trend_rows: List[Tuple[str, str]] = []
    for key, label in TREND_ORDER:
        if key in trend_view:
            trend_rows.append((label, _scalar(trend_view.pop(key))))
    for key, value in trend_view.items():
        trend_rows.append((TREND_LABELS.get(key, key), _scalar(value)))
        if len(trend_rows) >= TREND_ROW_LIMIT:
            break
    if trend_rows:
        lines.extend(_kv_table(trend_rows, headers=("趋势项", "值")))
    else:
        lines.append("趋势与 drift_alert：" + MISSING)

    trend_series = _first(audit, "trend")
    if trend_series is None:
        trend_series = _first(aggregate, "trend")
    if isinstance(trend_series, list):
        series_rows: List[List[str]] = []
        for entry in trend_series:
            item = _as_dict(entry)
            if not item:
                continue
            series_rows.append(
                [
                    _count(_first(item, "cycle")),
                    _fmt(_first(item, "weighted_score")),
                    _fmt(_first(item, "moving_average")),
                    _cell(_first(item, "verdict")),
                ]
            )
        if series_rows:
            lines.append("")
            lines.extend(_table(["周期", "加权总分", "3 周期移动平均", "判定"], series_rows))

    alerts = _first(audit, "drift_alerts")
    if alerts is None:
        alerts = _first(aggregate, "drift_alerts")
    if isinstance(alerts, list) and alerts:
        alert_rows: List[List[str]] = []
        for entry in alerts:
            item = _as_dict(entry)
            evidence = _first(item, "evidence")
            alert_rows.append(
                [
                    _count(_first(item, "cycle")),
                    _cell(_first(item, "kind")),
                    _cell(_first(item, "metric")),
                    _fmt(_first(item, "value")),
                    _fmt(_first(item, "threshold")),
                    _truncate(_first(item, "detail"), 60),
                    _scalar(evidence) if isinstance(evidence, list) else _cell(evidence),
                ]
            )
        lines.append("")
        lines.append("### drift_alert 明细")
        lines.append("")
        lines.extend(
            _table(
                ["周期", "类型", "指标", "实际值", "阈值", "说明", "证据"],
                alert_rows,
            )
        )

    lines.append("")
    degraded = _first(audit, "audit_degraded", "degraded")
    if degraded is None:
        degraded = _first(data, "audit_degraded")
    lines.append(f"审计降级（audit_degraded）：{_fmt(degraded)}")

    lines.append("")
    lines.append("### 审计文件")
    lines.append("")
    files = _first(audit, "files", "audit_files", "paths")
    file_lines: List[str] = []
    if isinstance(files, list):
        for entry in files:
            item = _as_dict(entry)
            path = _first(item, "path", "file", "md_file") if item else entry
            if path:
                file_lines.append(f"- `{path}`")
    if not file_lines and cycles:
        seen: set = set()
        for cycle in cycles:
            number = _count(_first(cycle, "cycle"))
            if number == MISSING or number in seen:
                continue
            seen.add(number)
            file_lines.append(f"- `audit_cycle_{number}.json` / `audit_cycle_{number}.md`（按周期号推导）")
    if file_lines:
        lines.extend(file_lines)
    else:
        lines.append("审计文件链接：" + MISSING)
    return lines


# --------------------------------------------------------------------------- #
# 10. 资源与预算
# --------------------------------------------------------------------------- #


def _section_resources(data: Dict[str, Any]) -> List[str]:
    """CPU / RSS、真实耗时、预计 vs 实际调用量。"""
    resources = _as_dict(_first(data, "resources", "resource", "usage"))
    meta = _as_dict(_first(data, "meta", "config", "run_config"))
    plan = _as_dict(_first(data, "plan", "execution_plan"))

    cpu = _first(resources, "cpu_percent", "cpu", "cpu_avg_percent")
    rss = _first(resources, "peak_rss_mb", "rss_mb", "rss")
    elapsed = _first(resources, "elapsed_s", "real_elapsed_s", "elapsed_seconds")
    if elapsed is None:
        elapsed = _first(data, "elapsed_s", "real_elapsed_s")

    records = _records(data)
    actual_calls = _first(resources, "calls")
    if actual_calls is None and records:
        actual_calls = len(records)
    estimated_calls = _first(plan, "estimated_calls")

    deviation = None
    actual_num = _num(actual_calls)
    estimated_num = _num(estimated_calls)
    if actual_num is not None and estimated_num:
        deviation = (actual_num - estimated_num) / estimated_num * 100.0

    elapsed_num = _num(elapsed)
    rows: List[Tuple[str, str]] = [
        ("CPU 占用率(%)", _fmt(cpu)),
        ("RSS 峰值(MB)", _fmt(rss)),
        (
            "真实耗时",
            f"{_fmt(elapsed_num / 3600.0)} 小时（{_fmt(elapsed_num)} 秒）"
            if elapsed_num is not None
            else MISSING,
        ),
        ("实际调用量", _count(actual_calls)),
        ("预计调用量", _count(estimated_calls)),
        ("调用量偏差(%)", _fmt(deviation)),
        ("预计 LLM 调用量", _count(_first(plan, "estimated_llm_calls"))),
        ("耗时预算(小时)", _fmt(_first(meta, "budget_hours"))),
        ("LLM 调用上限", _count(_first(meta, "max_llm_calls"))),
    ]
    lines = _kv_table(rows)
    note = _first(resources, "note")
    if note:
        lines.append("")
        lines.append(f"采样说明：{_cell(note)}")
    return lines


# --------------------------------------------------------------------------- #
# 11. 复现命令与口径差异
# --------------------------------------------------------------------------- #


def _repro_command(data: Dict[str, Any], meta: Dict[str, Any]) -> str:
    """优先用 results 提供的复现命令；否则按 meta 参数拼一条（不写死端口）。"""
    command = _first(data, "reproduce_command", "repro_command")
    if isinstance(command, str) and command.strip():
        return command.strip()
    command = _first(_as_dict(_first(data, "repro", "reproduce")), "command", "cmd")
    if isinstance(command, str) and command.strip():
        return command.strip()
    if not meta:
        return ""

    parts = ["python scripts/real_sim/run.py"]
    flags = (
        ("--days", "days"),
        ("--stride", "stride"),
        ("--agents", "agents"),
        ("--workers", "workers"),
        ("--burst", "burst"),
        ("--audit-every", "audit_every"),
        ("--audit-samples", "audit_samples"),
        ("--backend-base-url", "backend_base_url"),
        ("--llm-base-url", "llm_base_url"),
        ("--data-root", "data_root"),
        ("--seed", "seed"),
    )
    for flag, key in flags:
        value = _first(meta, key)
        if value is None:
            continue
        text = _fmt(value) if isinstance(value, float) else str(value).strip()
        if not text:
            continue
        parts.append(f'{flag} "{text}"' if " " in text else f"{flag} {text}")
    if _first(meta, "audit_dry_run"):
        parts.append("--audit-dry-run")
    return " ".join(parts)


def _section_repro(data: Dict[str, Any]) -> List[str]:
    """复现命令 + 「真实服务 vs 模拟模式」口径差异。"""
    meta = _as_dict(_first(data, "meta", "config", "run_config"))
    command = _repro_command(data, meta)
    lines = ["### 复现命令", ""]
    if command:
        lines.extend(["```bash", command, "```"])
    else:
        lines.append(MISSING)

    lines.append("")
    lines.append("### 真实服务 vs 模拟模式：口径差异")
    lines.append("")
    lines.extend(
        [
            "- 传输层：本报告对应真实 HTTP/SSE 调用（httpx），失败分类含 connection / timeout / http_4xx / http_5xx / parse；"
            "`scripts/sandbox_longterm` 为进程内调用，没有网络层错误。",
            "- 时间推进：真实模式把沙盒 SQLite 的时间列整体回拨；模拟模式用内存时钟，"
            "因此两者的「年龄」语义相同但实现路径不同。",
            "- 指标公式：衰减期望值、主题识别、分位计算共用 `scripts/sandbox_longterm` 的口径，数值可直接对比。",
            "- 审计：真实模式为独立进程 + 独立模型会话的 LLM 评审；模拟模式只有程序化指标，无 rubric 评分。",
            "- 延迟与资源：真实模式包含模型推理与向量库 I/O，p95 显著高于模拟模式，阈值不可互相替代。",
        ]
    )
    return lines


# --------------------------------------------------------------------------- #
# 12. 交接信息
# --------------------------------------------------------------------------- #


def _section_handoff(data: Dict[str, Any]) -> List[str]:
    """工程过程 / 交接状态（三值）/ 最终结果。"""
    handoff = _as_dict(_first(data, "handoff", "handover"))
    process = _first(handoff, "process", "工程过程")
    status = _first(handoff, "status", "交接状态")
    result = _first(handoff, "result", "最终结果")

    lines = [
        f"- **工程过程**：{_scalar(process) if process is not None else MISSING}",
        f"- **交接状态**：{_scalar(status) if status is not None else MISSING}"
        "（三值：已闭合 / 未闭合 / 当前不可判定）",
        f"- **最终结果**：{_scalar(result) if result is not None else MISSING}",
    ]
    return lines


# --------------------------------------------------------------------------- #
# 渲染入口
# --------------------------------------------------------------------------- #

_SECTIONS: Tuple[Tuple[str, Callable[[Dict[str, Any]], List[str]]], ...] = (
    ("1. 元信息", _section_meta),
    ("2. 结论摘要", _section_summary),
    ("3. 延迟与 TTFT", _section_latency),
    ("4. 错误分布", _section_errors),
    ("5. 检索质量", _section_recall),
    ("6. 衰减一致性", _section_decay),
    ("7. 记忆规模与存储", _section_storage),
    ("8. 人格一致性与记忆塑造", _section_persona),
    ("9. 365 天周期审计", _section_audit),
    ("10. 资源与预算", _section_resources),
    ("11. 复现命令与口径差异", _section_repro),
    ("12. 交接信息", _section_handoff),
)


def render_markdown(results: Dict[str, Any]) -> str:
    """把运行结果渲染成一份完整的 Markdown 报告。

    Args:
        results: 编排层汇总的结果字典（结构见模块 docstring）；任意块缺失均可渲染。

    Returns:
        Markdown 文本，章节固定为 12 节，缺失数据以「（未采集）」占位。
    """
    data = _as_dict(results)
    lines: List[str] = ["# 真实服务高负载长跑报告", ""]
    lines.append(
        f"> 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}；"
        "本报告由 `scripts/real_sim/report.py` 生成，缺数据项统一显示「（未采集）」。"
    )
    lines.append("")

    for title, renderer in _SECTIONS:
        lines.append(f"## {title}")
        lines.append("")
        try:
            body = renderer(data)
        except Exception as exc:  # 单节异常不影响整份报告
            body = [f"{MISSING}：本节渲染失败（{type(exc).__name__}: {exc}）"]
        lines.extend(body if body else [MISSING])
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _jsonable(value: Any) -> Any:
    """把结果树转成可 JSON 序列化的结构（dataclass / ``to_dict`` 递归展开）。"""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(item) for item in value]
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _jsonable(dataclasses.asdict(value))
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        try:
            payload = to_dict()
        except Exception:
            return repr(value)
        return _jsonable(payload)
    return repr(value)


def write_report(results: Dict[str, Any], out_dir: str) -> Dict[str, str]:
    """写出 ``report.md`` 与 ``metrics.json``。

    Args:
        results: 编排层汇总的结果字典。
        out_dir: 输出目录（不存在时自动创建）。

    Returns:
        含 ``report_md`` / ``metrics_json`` / ``out_dir`` 三个绝对路径的字典。
    """
    target = os.path.abspath(out_dir)
    os.makedirs(target, exist_ok=True)
    markdown_path = os.path.join(target, "report.md")
    json_path = os.path.join(target, "metrics.json")

    with open(markdown_path, "w", encoding="utf-8") as handle:
        handle.write(render_markdown(results))

    with open(json_path, "w", encoding="utf-8") as handle:
        json.dump(_jsonable(results), handle, ensure_ascii=False, indent=2)

    return {
        "report_md": markdown_path,
        "metrics_json": json_path,
        "out_dir": target,
    }
