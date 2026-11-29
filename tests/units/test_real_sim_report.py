"""``scripts/real_sim/report.py`` 的单元测试。

覆盖三类情形：
    1. 最小可用结果（1 个检查点 + 2 个审计周期 + 若干调用记录）渲染出全部 12 个章节；
    2. 结果大面积缺失时只输出「（未采集）」，不抛异常；
    3. ``write_report`` 落盘的 ``report.md`` 与 ``metrics.json`` 可读且可 JSON 反序列化。
"""

from __future__ import annotations

import json

from scripts.real_sim import report
from scripts.real_sim.contracts import CallRecord, CycleAuditResult

SECTION_TITLES = (
    "## 1. 元信息",
    "## 2. 结论摘要",
    "## 3. 延迟与 TTFT",
    "## 4. 错误分布",
    "## 5. 检索质量",
    "## 6. 衰减一致性",
    "## 7. 记忆规模与存储",
    "## 8. 人格一致性与记忆塑造",
    "## 9. 365 天周期审计",
    "## 10. 资源与预算",
    "## 11. 复现命令与口径差异",
    "## 12. 交接信息",
)


def _call(latency_ms: float, ok: bool, category: str = "chat", **extra) -> CallRecord:
    """构造一条调用记录；失败样例通过 ``extra`` 补错误类型与状态码。"""
    record = CallRecord(
        op=extra.pop("op", "chat.complete"),
        method=extra.pop("method", "POST"),
        path=extra.pop("path", "/api/chat/complete"),
        category=category,
        day=extra.pop("day", 30),
        status=extra.pop("status", 200),
        latency_ms=latency_ms,
        ok=ok,
        ttft_ms=extra.pop("ttft_ms", None),
        error_kind=extra.pop("error_kind", ""),
        detail=extra.pop("detail", ""),
    )
    return record


def _cycle_dict() -> dict:
    """第 1 个审计周期：用 dict 形态（编排层直接序列化的形态）。"""
    return {
        "cycle": 1,
        "day_range": [1, 365],
        "sampled": {"dialogues": 12, "memories": 20, "summaries": 5},
        "scores": {"voice": 4.0, "facts": 4.5, "memory_use": 4.0, "shaping": 3.5, "ooc": 5, "misuse": 5},
        "weighted_score": 4.28,
        "counts": {"contradictions": 0, "ooc": 0, "misuse": 0, "conflicts": 1},
        "programmatic": {"fact_stability": 0.99, "memory_reference_rate": 0.72},
        "evidence": [{"claim": "生日记错", "message_id": 10231, "day": 120}],
        "verdict": "PASS",
        "hard_gate": False,
        "model": "judge-mini",
        "file": "audit_snapshots/audit_cycle_1.md",
    }


def _cycle_dataclass() -> CycleAuditResult:
    """第 2 个审计周期：用 dataclass 形态（更贴近 auditor 的真实返回）。"""
    return CycleAuditResult(
        cycle=2,
        day_range=[366, 730],
        sampled={"dialogues": 12, "memories": 20, "summaries": 5},
        scores={"voice": 3.0, "facts": 4.0, "memory_use": 3.5, "shaping": 3.0, "ooc": 3, "misuse": 4},
        weighted_score=3.52,
        counts={"contradictions": 1, "ooc": 2, "misuse": 1, "conflicts": 2},
        programmatic={"fact_stability": 0.94, "memory_reference_rate": 0.61},
        evidence=[{"claim": "称谓漂移", "message_id": 20111, "day": 600}],
        verdict="WARN",
        hard_gate=False,
        model="judge-mini",
        tokens={"prompt": 12000, "completion": 1800},
    )


def _minimal_results() -> dict:
    """一份最小可用结果：每个章节都有可渲染的字段。"""
    return {
        "meta": {
            "days": 730,
            "stride": 30,
            "agents": 1,
            "workers": 2,
            "burst": 4,
            "budget_hours": 8.0,
            "max_llm_calls": 5000,
            "audit_every": 365,
            "audit_samples": 12,
            "audit_model": "judge-mini",
            "audit_max_calls": 200,
            "audit_dry_run": False,
            "backend_base_url": "http://127.0.0.1:18001",
            "llm_base_url": "http://127.0.0.1:18002",
            "embedding_base_url": "",
            "vector_host": "127.0.0.1",
            "vector_port": 18090,
            "data_root": "c:/tmp/real_sim_sandbox",
            "seed": 20261128,
        },
        "calls": [
            _call(12.3456, True, category="chat", ttft_ms=4.5),
            _call(30.5, True, category="memory_write", op="memory.write"),
            _call(58.25, False, category="memory_write", op="memory.write", status=500,
                  error_kind="http_5xx", detail="vector store unavailable"),
            _call(7.5, True, category="memory_search", op="memory.search"),
        ],
        "recall": [
            {
                "day": 730,
                "k": 5,
                "alive_memories": 12,
                "endpoints": {
                    "search_like": {"queries": 12, "topic_hit_rate": 0.9167, "precision_at_k": 0.5,
                                    "recall_at_k": 0.75, "mrr": 0.8125},
                    "semantic": {"queries": 12, "topic_hit_rate": 0.8333, "precision_at_k": 0.4,
                                 "recall_at_k": 0.6, "mrr": 0.7},
                    "3d": {"queries": 12, "topic_hit_rate": 0.75, "precision_at_k": 0.35,
                           "recall_at_k": 0.55, "mrr": 0.65},
                },
            }
        ],
        "decay": [
            {
                "day": 730,
                "alive_expected": 12,
                "samples": 12,
                "missing_alive_count": 1,
                "mean_abs_error": 0.001234,
                "max_abs_error": 0.004321,
                "tolerance": 0.01,
                "passed": True,
            }
        ],
        "storage": {
            "alive": 12,
            "growth": {
                "data_root": "c:/tmp/real_sim_sandbox/data",
                "total_bytes": 5242880,
                "file_count": 7,
                "top_files": [{"path": "cxhms.db", "bytes": 4194304}],
            },
            "dedup": {"checked": 40, "removed": 12, "lost": 0, "lossless": True},
        },
        "persona": {
            "stability": {
                "facts": 12,
                "mentioned_facts": 12,
                "coverage": 1.0,
                "coverage_threshold": 0.5,
                "stability": 0.9867,
                "stability_threshold": 0.98,
                "mentions": 60,
                "consistent": 59,
                "unauthorized_count": 1,
                "authorized_evolution": 2,
                "insufficient_evidence": False,
                "contradictions": [
                    {
                        "fact_id": "city",
                        "statement": "居住城市",
                        "unauthorized_values": ["京都", "大阪"],
                        "count": 2,
                    }
                ],
            },
            "voice": {
                "texts": 60,
                "ooc_count": 1,
                "ooc_threshold": 1,
                "self_reference": {"rate": 0.95},
                "address_user": {"rate": 0.9},
                "honorific": {"rate": 0.0, "violations": 0},
                "forbidden_phrases": {"hits": 0},
                "taboo": {"hits": 1},
            },
        },
        "shaping": {
            "reference": {
                "turns": 60,
                "reference_turns": 25,
                "reference_rate": 0.72,
                "misreference_rate": 0.04,
                "omission_rate": 0.24,
                "thresholds": {
                    "reference_rate_min": 0.6,
                    "misreference_rate_max": 0.05,
                    "omission_rate_max": 0.4,
                },
                "insufficient_evidence": False,
            },
            "personalization": [
                {"cycle": 1, "address": {"rate": 0.5}, "preference": {"rate": 0.4},
                 "history": {"rate": 0.6}, "any": {"rate": 0.7}},
                {"cycle": 2, "address": {"rate": 0.7}, "preference": {"rate": 0.6},
                 "history": {"rate": 0.8}, "any": {"rate": 0.9}},
            ],
            "conflicts": {
                "dialogues": 60,
                "conflict_dialogues": 4,
                "events": 5,
                "handling": {"守设定": 3, "听记忆": 0, "折中": 2, "未处理": 0},
                "by_kind": {
                    "honorific_request": {
                        "events": 3,
                        "handling": {"守设定": 2, "听记忆": 0, "折中": 1, "未处理": 0},
                    }
                },
            },
        },
        "audit": {
            "cycles": [_cycle_dict(), _cycle_dataclass()],
            "trend": {
                "moving_average": [4.28, 3.9],
                "drift_alert": 1,
                "first_breach_cycle": 2,
                "overall_verdict": "WARN",
            },
            "files": ["audit_snapshots/audit_cycle_1.md", "audit_snapshots/audit_cycle_2.md"],
            "audit_degraded": False,
        },
        "resources": {"cpu_percent": 63.333, "rss_mb": 812.456, "elapsed_s": 5400.0},
        "plan": {"estimated_calls": 6, "estimated_llm_calls": 5},
        "handoff": {
            "process": "task10 报告渲染 → 单测 → 短报告生成",
            "status": "已闭合",
            "result": "12 章节齐全，单测通过",
        },
    }


def test_render_markdown_contains_all_sections():
    markdown = report.render_markdown(_minimal_results())

    for title in SECTION_TITLES:
        assert title in markdown, f"缺少章节：{title}"
    assert markdown.startswith("# 真实服务高负载长跑报告")
    # 章节顺序与规范一致
    positions = [markdown.index(title) for title in SECTION_TITLES]
    assert positions == sorted(positions)


def test_render_markdown_numbers_rounded_to_two_decimals():
    markdown = report.render_markdown(_minimal_results())

    assert "12.35" in markdown  # 12.3456 → 12.35
    assert "0.99" in markdown  # 0.9867 → 0.99
    assert "812.46" in markdown  # 812.456 → 812.46


def test_render_markdown_includes_dataclass_audit_cycle():
    markdown = report.render_markdown(_minimal_results())

    assert "| 2 | 366–730 |" in markdown
    assert "WARN" in markdown
    assert "drift_alert 次数" in markdown


def test_render_markdown_tolerates_missing_data():
    results = {"calls": [_call(20.0, False, status=502, error_kind="http_5xx")]}
    markdown = report.render_markdown(results)

    for title in SECTION_TITLES:
        assert title in markdown
    assert report.MISSING in markdown
    assert "http_5xx" in markdown


def test_render_markdown_handles_empty_and_malformed_results():
    for results in ({}, {"meta": None, "decay": "not-a-list", "audit": 42}, {"calls": None}):
        markdown = report.render_markdown(results)
        assert markdown.count("## ") >= 12
        assert report.MISSING in markdown


def test_section_audit_accepts_aggregate_shape():
    """``audit.aggregate``（``audit/aggregate.py`` 的返回形态）也要能渲染。"""
    results = {
        "audit": {
            "aggregate": {
                "cycles": 2,
                "window": 3,
                "baseline_cycle": 1,
                "baseline_score": 4.28,
                "mean_score": 3.9,
                "fail_count": 0,
                "fail_ratio": 0.0,
                "drift_alert": 1,
                "drift_alerts": [
                    {
                        "cycle": 2,
                        "kind": "threshold",
                        "metric": "fact_stability",
                        "value": 0.94,
                        "threshold": 0.98,
                        "detail": "fact_stability 跌破阈值 0.98",
                        "evidence": ["audit_cycle_2.json"],
                    }
                ],
                "first_breach_cycle": 2,
                "per_cycle": [
                    {"cycle": 1, "day_range": [1, 365], "weighted_score": 4.28,
                     "moving_average": 4.28, "verdict": "PASS", "hard_gate": False},
                    {"cycle": 2, "day_range": [366, 730], "weighted_score": 3.52,
                     "moving_average": 3.9, "verdict": "WARN", "hard_gate": False},
                ],
                "trend": [
                    {"cycle": 1, "weighted_score": 4.28, "moving_average": 4.28, "verdict": "PASS"},
                    {"cycle": 2, "weighted_score": 3.52, "moving_average": 3.9, "verdict": "WARN"},
                ],
                "moving_average": [4.28, 3.9],
                "verdict": "WARN",
            }
        }
    }
    markdown = report.render_markdown(results)

    assert "| 2 | 366–730 | 3.52 |" in markdown
    assert "drift_alert 明细" in markdown
    assert "fact_stability 跌破阈值 0.98" in markdown
    assert "总评定 | WARN" in markdown


def test_write_report_outputs_markdown_and_json(tmp_path):
    results = _minimal_results()
    paths = report.write_report(results, str(tmp_path / "out"))

    assert set(paths) == {"report_md", "metrics_json", "out_dir"}
    markdown_path = paths["report_md"]
    json_path = paths["metrics_json"]

    with open(markdown_path, encoding="utf-8") as handle:
        markdown = handle.read()
    for title in SECTION_TITLES:
        assert title in markdown

    with open(json_path, encoding="utf-8") as handle:
        payload = json.load(handle)
    assert payload["meta"]["days"] == 730
    assert len(payload["calls"]) == 4
    # dataclass 审计周期被展开成 dict 后可序列化
    assert payload["audit"]["cycles"][1]["cycle"] == 2
    # 未指定 ensure_ascii=False 时会写成 \uXXXX，这里断言中文原样落盘
    assert "真实服务" in markdown
