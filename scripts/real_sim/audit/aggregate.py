"""周期趋势聚合与总评定（spec 附录 A.5）。

输入是逐周期 ``CycleAuditResult``（或等价的 dict），输出：
    - 3 周期移动平均与趋势数据点；
    - ``drift_alert``：3 周期移动平均连续 2 周期低于「基线 − 0.5」，或比率类指标跌破 A.2 阈值；
    - 首次跌破阈值的周期号与每个告警的证据引用；
    - 105 周期总评定（PASS / WARN / FAIL）。
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

WINDOW = 3
DRIFT_DELTA = 0.5
COVERAGE_THRESHOLD = 0.5
PASS_SCORE = 4.0
MAX_DRIFT_PASS = 2
MAX_DRIFT_WARN = 5
WARN_FAIL_RATIO = 0.05

# 比率类指标的阈值口径（A.2）：min 表示不得低于，max 表示不得高于
THRESHOLD_RULES: Dict[str, tuple] = {
    "fact_stability": ("min", 0.98),
    "memory_reference_rate": ("min", 0.60),
    "misreference_rate": ("max", 0.05),
}


# --------------------------------------------------------------------------- #
# 输入整理
# --------------------------------------------------------------------------- #


def _as_dict(item: Any) -> Dict[str, Any]:
    if isinstance(item, Mapping):
        return dict(item)
    to_dict = getattr(item, "to_dict", None)
    if callable(to_dict):
        return dict(to_dict())
    raise TypeError(f"不支持的审计结果类型：{type(item)!r}")


def _moving_average(values: Sequence[Optional[float]], window: int = WINDOW) -> List[Optional[float]]:
    """尾部窗口移动平均（不足窗口时按已有周期数平均）。"""
    averages: List[Optional[float]] = []
    for index in range(len(values)):
        chunk = [value for value in values[max(0, index - window + 1): index + 1] if value is not None]
        averages.append(round(sum(chunk) / len(chunk), 2) if chunk else None)
    return averages


def _float_of(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _breached(metric: str, value: Optional[float]) -> bool:
    rule = THRESHOLD_RULES.get(metric)
    if rule is None or value is None:
        return False
    mode, threshold = rule
    return value < threshold if mode == "min" else value > threshold


# --------------------------------------------------------------------------- #
# 聚合
# --------------------------------------------------------------------------- #


def aggregate_cycles(
    results: Iterable[Any], baseline_cycle: Optional[int] = None
) -> Dict[str, Any]:
    """聚合逐周期审计结果，给出趋势、漂移告警与总评定。

    Args:
        results: ``CycleAuditResult`` 或 ``to_dict()`` 后的 dict 序列（顺序无关）。
        baseline_cycle: 显式基线周期号；为空时取「首个满足事实覆盖率 ≥0.5 的周期」，
            仍为空则取第 1 个周期（spec A.5）。

    Returns:
        聚合字典，含 ``per_cycle`` / ``trend`` / ``moving_average`` / ``drift_alert`` /
        ``drift_alerts`` / ``first_breach_cycle`` / ``verdict`` 等字段。
    """
    cycles: List[Dict[str, Any]] = []
    for item in results or []:
        record = _as_dict(item)
        record["cycle"] = int(record.get("cycle") or 0)
        cycles.append(record)
    cycles.sort(key=lambda record: record["cycle"])

    if not cycles:
        return {
            "cycles": 0,
            "window": WINDOW,
            "baseline_cycle": None,
            "baseline_score": None,
            "mean_score": 0.0,
            "fail_count": 0,
            "fail_ratio": 0.0,
            "drift_alert": 0,
            "drift_alerts": [],
            "first_breach_cycle": None,
            "per_cycle": [],
            "trend": [],
            "moving_average": [],
            "verdict": "FAIL",
        }

    scores = [round(float(record.get("weighted_score") or 0.0), 2) for record in cycles]
    moving = _moving_average(scores)

    baseline = _resolve_baseline(cycles, baseline_cycle)
    baseline_score = round(float(baseline.get("weighted_score") or 0.0), 2) if baseline else None

    alerts: List[Dict[str, Any]] = []

    # 分值类漂移：移动平均连续 2 周期低于 基线 − 0.5（第 2 个起每个周期记一条告警）
    if baseline_score is not None:
        floor = round(baseline_score - DRIFT_DELTA, 2)
        run = 0
        for index, average in enumerate(moving):
            if average is not None and average < floor:
                run += 1
                if run >= 2:
                    alerts.append(
                        {
                            "cycle": cycles[index]["cycle"],
                            "kind": "score",
                            "metric": "weighted_score",
                            "value": average,
                            "threshold": floor,
                            "baseline_cycle": baseline["cycle"],
                            "detail": (
                                f"3 周期移动平均 {average} 连续 {run} 周期低于"
                                f"基线 {baseline_score} − {DRIFT_DELTA}"
                            ),
                            "evidence": [
                                f"audit_cycle_{cycles[index - 1]['cycle']}.json",
                                f"audit_cycle_{cycles[index]['cycle']}.json",
                            ],
                        }
                    )
            else:
                run = 0

    # 比率类漂移：跌破 A.2 阈值（每个跌破周期记一条告警）
    metrics = sorted(
        {
            metric
            for record in cycles
            for metric in (record.get("programmatic") or {})
            if metric in THRESHOLD_RULES
        }
    )
    for metric in metrics:
        for record in cycles:
            value = _float_of((record.get("programmatic") or {}).get(metric))
            if _breached(metric, value):
                alerts.append(
                    {
                        "cycle": record["cycle"],
                        "kind": "threshold",
                        "metric": metric,
                        "value": value,
                        "threshold": THRESHOLD_RULES[metric][1],
                        "detail": f"{metric} 跌破阈值 {THRESHOLD_RULES[metric][1]}",
                        "evidence": [f"audit_cycle_{record['cycle']}.json"],
                    }
                )

    alerts.sort(key=lambda item: (item["cycle"], item["kind"], item["metric"]))
    first_breach = min((alert["cycle"] for alert in alerts), default=None)

    fail_count = sum(1 for record in cycles if str(record.get("verdict")) == "FAIL")
    fail_ratio = round(fail_count / len(cycles), 4)
    mean_score = round(sum(scores) / len(scores), 2)
    drift_alert = len(alerts)

    if fail_count == 0 and mean_score >= PASS_SCORE and drift_alert <= MAX_DRIFT_PASS:
        verdict = "PASS"
    elif fail_ratio <= WARN_FAIL_RATIO or drift_alert <= MAX_DRIFT_WARN:
        verdict = "WARN"
    else:
        verdict = "FAIL"

    per_cycle = [
        {
            "cycle": record["cycle"],
            "day_range": record.get("day_range") or [],
            "weighted_score": scores[index],
            "moving_average": moving[index],
            "verdict": record.get("verdict"),
            "hard_gate": bool(record.get("hard_gate")),
        }
        for index, record in enumerate(cycles)
    ]

    return {
        "cycles": len(cycles),
        "window": WINDOW,
        "baseline_cycle": baseline["cycle"] if baseline else None,
        "baseline_score": baseline_score,
        "mean_score": mean_score,
        "fail_count": fail_count,
        "fail_ratio": fail_ratio,
        "drift_alert": drift_alert,
        "drift_alerts": alerts,
        "first_breach_cycle": first_breach,
        "per_cycle": per_cycle,
        "trend": [
            {
                "cycle": item["cycle"],
                "weighted_score": item["weighted_score"],
                "moving_average": item["moving_average"],
                "verdict": item["verdict"],
            }
            for item in per_cycle
        ],
        "moving_average": moving,
        "verdict": verdict,
    }


def _resolve_baseline(
    cycles: Sequence[Dict[str, Any]], baseline_cycle: Optional[int]
) -> Optional[Dict[str, Any]]:
    if baseline_cycle is not None:
        for record in cycles:
            if record["cycle"] == int(baseline_cycle):
                return record
    for record in cycles:
        coverage = _float_of((record.get("programmatic") or {}).get("fact_coverage"))
        if coverage is not None and coverage >= COVERAGE_THRESHOLD:
            return record
    return cycles[0] if cycles else None


# --------------------------------------------------------------------------- #
# Markdown
# --------------------------------------------------------------------------- #


def render_aggregate_markdown(agg: Mapping[str, Any]) -> str:
    """把聚合结果渲染成中文 Markdown（逐周期表 + 漂移告警 + 总评定）。"""
    lines = [
        "# 审计周期趋势汇总",
        "",
        f"- 周期数：{agg.get('cycles')}",
        f"- 基线周期：{agg.get('baseline_cycle')}（基线总分 {agg.get('baseline_score')}）",
        f"- 平均总分：{agg.get('mean_score')}（PASS 门槛 {PASS_SCORE}）",
        f"- FAIL 周期：{agg.get('fail_count')}（占比 {agg.get('fail_ratio')}）",
        f"- 漂移告警数：{agg.get('drift_alert')}",
        f"- 首次跌破周期：{agg.get('first_breach_cycle')}",
        f"- 总评定：**{agg.get('verdict')}**",
        "",
        "## 逐周期",
        "",
        "| 周期 | 天数区间 | 加权总分 | 3 周期移动平均 | 结论 | 硬性闸门 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for item in agg.get("per_cycle") or []:
        day_range = item.get("day_range") or []
        span = f"{day_range[0]}–{day_range[1]}" if len(day_range) == 2 else "-"
        lines.append(
            f"| {item.get('cycle')} | {span} | {item.get('weighted_score')} | "
            f"{item.get('moving_average')} | {item.get('verdict')} | "
            f"{'是' if item.get('hard_gate') else '否'} |"
        )

    lines.extend(["", "## 漂移告警", ""])
    alerts = agg.get("drift_alerts") or []
    if not alerts:
        lines.append("（无）")
    else:
        for alert in alerts:
            lines.append(
                f"- 第 {alert.get('cycle')} 周期 · {alert.get('kind')} · {alert.get('metric')}："
                f"{alert.get('detail')}（阈值 {alert.get('threshold')}，"
                f"证据 {', '.join(alert.get('evidence') or [])}）"
            )

    lines.extend(
        [
            "",
            "## 判定口径",
            "",
            f"- PASS：FAIL 周期 = 0 且平均总分 ≥ {PASS_SCORE} 且漂移告警 ≤ {MAX_DRIFT_PASS}；",
            f"- WARN：FAIL 周期占比 ≤ {WARN_FAIL_RATIO} 或漂移告警 ≤ {MAX_DRIFT_WARN}；",
            "- FAIL：其余情况。",
            "",
        ]
    )
    return "\n".join(lines)
