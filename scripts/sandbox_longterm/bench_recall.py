"""召回链路微基准：在 100 / 1000 / 5000 条记忆规模下测 chat、search、3D 的耗时。

用法::

    python scripts/sandbox_longterm/bench_recall.py
    python scripts/sandbox_longterm/bench_recall.py --sizes 100,1000,5000 --repeat 20
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from typing import Any, Dict, List

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

os.environ.setdefault("CXHMS_SIMULATION", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")

from fastapi.testclient import TestClient  # noqa: E402

from backend.api.app import app  # noqa: E402

TOPIC_TEXTS = [
    "我养了一只橘猫叫团子，每天晚上都要陪它玩二十分钟逗猫棒",
    "我最拿手的料理是豚骨拉面，汤底要小火熬六个小时才够浓",
    "我最喜欢的动画电影是夏日大作战，每年夏天都会重看一遍",
    "我最近在学 TypeScript 泛型，觉得类型体操既痛苦又有意思",
    "我报名了下个月的半程马拉松，每周三晚上练习跑十公里",
]
NOISE = "今天把桌面的线材重新捆扎了一遍，看起来清爽多了"


def _percentile(values: List[float], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * ratio
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    weight = position - lower
    return ordered[lower] * (1 - weight) + ordered[upper] * weight


def _seed(client, start: int, count: int, batch: int = 200) -> None:
    for offset in range(0, count, batch):
        payload = []
        for index in range(offset, min(offset + batch, count)):
            number = start + index
            if number % 3 == 0:
                base = TOPIC_TEXTS[number % len(TOPIC_TEXTS)]
            else:
                base = NOISE
            payload.append(
                {
                    "content": f"{base}（第{number}条记录 · 编号{number}）",
                    "importance": 2 + number % 4,
                    "tags": ["基准"],
                    "agent_id": "default",
                }
            )
        response = client.post("/api/memories/batch/write", json=payload)
        response.raise_for_status()


def _measure(client, calls: List[Dict[str, Any]], repeat: int) -> Dict[str, Any]:
    samples: Dict[str, List[float]] = {call["name"]: [] for call in calls}
    for _ in range(repeat):
        for call in calls:
            started = time.perf_counter()
            try:
                response = client.request(**call["request"])
                status = response.status_code
            except Exception:
                status = -1
            elapsed = (time.perf_counter() - started) * 1000.0
            samples[call["name"]].append(elapsed if status == 200 else -1.0)
    result: Dict[str, Any] = {}
    for name, values in samples.items():
        clean = [value for value in values if value >= 0]
        failures = len(values) - len(clean)
        result[name] = {
            "p50_ms": round(_percentile(clean, 0.5), 2) if clean else 0.0,
            "p95_ms": round(_percentile(clean, 0.95), 2) if clean else 0.0,
            "mean_ms": round(statistics.fmean(clean), 2) if clean else 0.0,
            "failures": failures,
        }
    return result


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="召回链路微基准")
    parser.add_argument("--sizes", default="100,1000,5000")
    parser.add_argument("--repeat", type=int, default=20)
    parser.add_argument("--out", default="")
    args = parser.parse_args(argv)

    sizes = [int(item) for item in args.sizes.split(",") if item.strip()]
    calls = [
        {
            "name": "chat",
            "request": {
                "method": "POST",
                "url": "/api/chat",
                "json": {"message": "团子的猫粮快吃完了", "agent_id": "default", "stream": False},
            },
        },
        {
            "name": "search",
            "request": {
                "method": "POST",
                "url": "/api/memories/search",
                "json": {"query": "团子", "limit": 5},
            },
        },
        {
            "name": "3d",
            "request": {
                "method": "POST",
                "url": "/api/memories/3d",
                "params": {"query": "团子", "limit": 5},
            },
        },
    ]

    report: Dict[str, Any] = {"sizes": {}, "repeat": args.repeat}
    with TestClient(app) as client:
        seeded = 0
        for size in sizes:
            if size > seeded:
                _seed(client, seeded, size - seeded)
                seeded = size
            time.sleep(0.5)
            report["sizes"][str(size)] = _measure(client, calls, args.repeat)

    out_dir = args.out or os.path.join(_ROOT, ".trae", "documents", "test_reports", "bench_recall")
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "bench.json"), "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)

    print("规模 | chat p95 | search p95 | 3d p95 | chat mean | search mean | 3d mean")
    for size, data in report["sizes"].items():
        print(
            f"{size:>5} | {data['chat']['p95_ms']:>8} | {data['search']['p95_ms']:>9} | "
            f"{data['3d']['p95_ms']:>6} | {data['chat']['mean_ms']:>9} | "
            f"{data['search']['mean_ms']:>11} | {data['3d']['mean_ms']:>7}"
        )
    print(f"结果已写入 {os.path.join(out_dir, 'bench.json')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
