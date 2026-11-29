"""调用延迟采集：记录每次 API 调用的耗时、状态码与类别，输出分位数统计。"""

from __future__ import annotations

import time
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional


def percentile(sorted_values: List[float], ratio: float) -> float:
    """线性插值分位数（与 numpy 默认口径一致，避免引入额外依赖）。"""
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    position = (len(sorted_values) - 1) * ratio
    lower = int(position)
    upper = min(lower + 1, len(sorted_values) - 1)
    weight = position - lower
    return sorted_values[lower] * (1 - weight) + sorted_values[upper] * weight


class LatencyRecorder:
    """逐次记录 + 分组统计。"""

    def __init__(self) -> None:
        self.records: List[Dict[str, Any]] = []

    @contextmanager
    def measure(
        self,
        op: str,
        method: str,
        path: str,
        category: str = "general",
        day: int = 0,
    ) -> Iterator[Dict[str, Any]]:
        """包裹一次调用；调用方在 with 块内填充 ``status`` / ``ok`` / ``detail``。"""
        record: Dict[str, Any] = {
            "op": op,
            "method": method,
            "path": path,
            "category": category,
            "day": day,
            "status": None,
            "ok": False,
            "detail": "",
        }
        started = time.perf_counter()
        try:
            yield record
        finally:
            record["ms"] = round((time.perf_counter() - started) * 1000.0, 3)
            self.records.append(record)

    def add(
        self,
        op: str,
        method: str,
        path: str,
        status: Optional[int],
        ms: float,
        ok: bool,
        category: str = "general",
        day: int = 0,
        detail: str = "",
    ) -> None:
        self.records.append(
            {
                "op": op,
                "method": method,
                "path": path,
                "category": category,
                "day": day,
                "status": status,
                "ok": ok,
                "detail": detail,
                "ms": round(ms, 3),
            }
        )

    def failures(self) -> List[Dict[str, Any]]:
        return [r for r in self.records if not r["ok"]]

    def summary(self) -> Dict[str, Any]:
        groups: Dict[str, List[Dict[str, Any]]] = {}
        for record in self.records:
            groups.setdefault(record["category"], []).append(record)

        def stats(items: List[Dict[str, Any]]) -> Dict[str, Any]:
            values = sorted(item["ms"] for item in items)
            total = len(values)
            ok_count = sum(1 for item in items if item["ok"])
            return {
                "count": total,
                "ok": ok_count,
                "fail": total - ok_count,
                "success_rate": round(ok_count / total, 4) if total else 0.0,
                "p50_ms": round(percentile(values, 0.50), 2),
                "p90_ms": round(percentile(values, 0.90), 2),
                "p95_ms": round(percentile(values, 0.95), 2),
                "p99_ms": round(percentile(values, 0.99), 2),
                "max_ms": round(values[-1], 2) if values else 0.0,
                "mean_ms": round(sum(values) / total, 2) if total else 0.0,
            }

        overall = stats(self.records)
        by_category = {name: stats(items) for name, items in sorted(groups.items())}
        return {"overall": overall, "by_category": by_category}
