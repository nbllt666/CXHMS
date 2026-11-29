"""``scripts/real_sim/metrics.py`` 的单元测试。

全部用假客户端（固定响应 + 预置 records），不发起任何真实请求。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from scripts.real_sim import metrics
from scripts.sandbox_longterm.metrics import expected_time_score


class FakeResponse:
    def __init__(self, status_code: int = 200, payload=None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = text

    def json(self):
        return self._payload


class FakeClient:
    """只实现 metrics 需要的 GET/POST 与 records。"""

    def __init__(self, routes=None, records=None) -> None:
        self.routes = routes or {}
        self.records = list(records or [])
        self.calls = []

    def get(self, path, params=None):
        self.calls.append(("GET", path, params))
        return self._resolve(path, params, None)

    def post(self, path, json=None, params=None):
        self.calls.append(("POST", path, json, params))
        return self._resolve(path, params, json)

    def _resolve(self, path, params, body):
        handler = self.routes.get(path)
        if handler is None:
            return FakeResponse(404, {"detail": "not found"})
        return handler(params=params, json=body) if callable(handler) else handler


class RecorderOnlyClient:
    """模拟 ``RealClient``：只有 ``request(op, method, path, category, day, json_body, params)``。"""

    def __init__(self, payload) -> None:
        self.payload = payload
        self.records = []
        self.calls = []

    def request(self, op, method, path, category="general", day=0, json_body=None, params=None):
        self.calls.append(
            {
                "op": op,
                "method": method,
                "path": path,
                "category": category,
                "day": day,
                "json": json_body,
                "params": params,
            }
        )
        return FakeResponse(200, self.payload)


def _memory_item(memory_id: int, importance_score: float, age_days: float, time_score=None):
    created = datetime.now() - timedelta(days=age_days)
    expected = expected_time_score(importance_score, age_days)
    return {
        "id": memory_id,
        "importance_score": importance_score,
        "created_at": created.isoformat(),
        "component_scores": {"time": expected if time_score is None else time_score},
    }


# --------------------------------------------------------------------------- #
# 衰减一致性
# --------------------------------------------------------------------------- #


def test_decay_conformance_matches_analytic_formula():
    item = _memory_item(1, 0.7, 14)
    client = FakeClient(
        {"/api/memories/3d": FakeResponse(200, {"memories": [item]})}
    )
    truth = [{"id": 1, "importance": 4}]

    result = metrics.decay_conformance(client, 14, truth)

    assert result["samples"] == 1
    assert result["passed"] is True
    assert result["max_abs_error"] < 0.001
    assert result["mean_abs_error"] < 0.001
    assert result["tolerance"] == 0.01
    assert result["detail"][0]["importance_score"] == 0.7
    # 不带 query 的全量扫描，limit 用后端允许的 100
    assert client.calls[0][0] == "POST"
    assert client.calls[0][3]["limit"] == 100
    assert "query" not in (client.calls[0][3] or {})


def test_decay_conformance_flags_drift_beyond_tolerance():
    expected = expected_time_score(0.5, 30)
    item = _memory_item(2, 0.5, 30, time_score=expected + 0.05)
    client = FakeClient(
        {"/api/memories/3d": FakeResponse(200, {"memories": [item]})}
    )

    result = metrics.decay_conformance(client, 30, [{"id": 2, "importance": 3}])

    assert result["passed"] is False
    assert result["max_abs_error"] >= 0.049
    assert result["by_importance"]["3"]["count"] == 1


def test_decay_conformance_separates_archived_and_missing():
    item = _memory_item(3, 0.9, 1)
    client = FakeClient(
        {"/api/memories/3d": FakeResponse(200, {"memories": [item]})}
    )
    truth = [
        {"id": 3, "importance": 5},
        {"id": 4, "importance": 4},
        {"id": 5, "importance": 5, "archived": True},
    ]

    result = metrics.decay_conformance(client, 1, truth)

    assert result["samples"] == 1
    assert result["alive_expected"] == 2
    assert result["missing_alive"] == [4]
    assert result["missing_alive_count"] == 1


def test_decay_conformance_handles_non_200():
    client = FakeClient({"/api/memories/3d": FakeResponse(503, {})})

    result = metrics.decay_conformance(client, 1, [{"id": 1, "importance": 3}])

    assert result["samples"] == 0
    assert result["passed"] is False
    assert result["status"] == 503


def test_decay_conformance_supports_real_client_signature():
    item = _memory_item(1, 0.7, 7)
    client = RecorderOnlyClient({"memories": [item]})

    result = metrics.decay_conformance(client, 7, [{"id": 1, "importance": 4}])

    assert result["samples"] == 1
    assert client.calls[0]["method"] == "POST"
    assert client.calls[0]["day"] == 7
    assert client.calls[0]["params"] == {"limit": 100}


# --------------------------------------------------------------------------- #
# 召回质量
# --------------------------------------------------------------------------- #


def _recall_client():
    def search(params=None, json=None):
        if json["query"] == "团子":
            return FakeResponse(200, {"memories": [{"content": "我养了一只橘猫叫团子"}]})
        return FakeResponse(200, {"memories": [{"content": "今天把书架整理了一遍"}]})

    def semantic(params=None, json=None):
        return FakeResponse(200, {"results": [{"content": "与主题无关的内容"}]})

    def search_3d(params=None, json=None):
        if params["query"] == "团子":
            return FakeResponse(200, {"memories": [{"content": "团子每天晚上要玩逗猫棒"}]})
        return FakeResponse(200, {"memories": []})

    return FakeClient(
        {
            "/api/memories/search": search,
            "/api/memories/semantic-search": semantic,
            "/api/memories/3d": search_3d,
        }
    )


def test_recall_report_metrics():
    truth = [
        {"id": 1, "topic": "团子", "importance": 4},
        {"id": 2, "topic": "京都", "importance": 5},
        {"id": 3, "topic": "Rust", "importance": 3, "archived": True},
    ]

    report = metrics.recall_report(_recall_client(), 7, truth, k=5)

    # 归档主题不进分母
    assert report["covered_topics"] == ["京都", "团子"]
    like = report["endpoints"]["search_like"]
    assert like["queries"] == 2
    assert like["topic_hit_rate"] == 0.5
    assert like["precision_at_k"] == 0.5
    assert like["recall_at_k"] == 0.5
    assert like["mrr"] == 0.5
    assert report["endpoints"]["semantic"]["topic_hit_rate"] == 0.0
    assert report["endpoints"]["3d"]["topic_hit_rate"] == 0.5


def test_recall_report_only_counts_topics_with_truth():
    truth = [{"id": 9, "topic": "冰美式", "importance": 2}]

    report = metrics.recall_report(_recall_client(), 3, truth, k=3)

    assert report["endpoints"]["search_like"]["queries"] == 1
    assert report["endpoints"]["search_like"]["detail"][0]["topic"] == "冰美式"
    assert report["endpoints"]["search_like"]["detail"][0]["hit"] is False


# --------------------------------------------------------------------------- #
# 上下文摘要
# --------------------------------------------------------------------------- #


def test_context_report_counts_summaries_and_limit():
    messages = [{"content_type": "diary_summary", "content": "摘要一"}]
    messages += [{"content_type": "diary_summary", "content": "摘要二"}]
    messages += [{"content_type": "text", "content": "普通消息"} for _ in range(3)]
    client = FakeClient(
        {
            "/api/context/messages/agent-default": FakeResponse(
                200, {"messages": messages, "total": len(messages)}
            )
        }
    )

    result = metrics.context_report(client, 5, max_summaries=10)

    assert result["messages"] == 5
    assert result["summaries"] == 2
    assert result["max_summaries_in_context"] == 10
    assert result["within_limit"] is True

    strict = metrics.context_report(client, 5, max_summaries=1)
    assert strict["within_limit"] is False


def test_context_report_uses_product_default():
    client = FakeClient(
        {"/api/context/messages/agent-default": FakeResponse(200, {"messages": []})}
    )

    result = metrics.context_report(client, 0)

    assert result["max_summaries_in_context"] >= 1
    assert result["summaries"] == 0
    assert result["within_limit"] is True


# --------------------------------------------------------------------------- #
# 库体积
# --------------------------------------------------------------------------- #


def test_db_growth_counts_files_and_skips_wal(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "a.db").write_bytes(b"x" * 10)
    (tmp_path / "sub" / "b.db").write_bytes(b"y" * 25)
    (tmp_path / "a.db-wal").write_bytes(b"z" * 100)

    result = metrics.db_growth(str(tmp_path))

    assert result["total_bytes"] == 35
    assert result["file_count"] == 2
    assert result["top_files"][0]["bytes"] == 25
    assert result["top_files"][0]["path"].endswith("b.db")
    assert len(result["top_files"]) <= 12


# --------------------------------------------------------------------------- #
# 延迟 / 错误 / token
# --------------------------------------------------------------------------- #


def _records():
    return [
        {"op": "chat.stream", "category": "chat_stream", "ms": 100.0, "ok": True,
         "ttft_ms": 20.0, "status": 200},
        {"op": "chat.stream", "category": "chat_stream", "ms": 200.0, "ok": True,
         "ttft_ms": 40.0, "status": 200},
        {"op": "memory.write", "category": "memory_write", "latency_ms": 300.0,
         "ok": False, "status": 500, "error_kind": "http_5xx", "detail": "boom"},
        {"op": "memory.search", "category": "memory_search", "latency_ms": 50.0,
         "ok": False, "status": -1, "error_kind": "connection"},
        {"op": "memory.write", "category": "memory_write", "latency_ms": 60.0,
         "ok": False, "status": 400},
    ]


def test_latency_summary_percentiles_and_ttft():
    result = metrics.latency_summary(_records())

    overall = result["overall"]
    assert overall["count"] == 5
    assert overall["ok"] == 2
    assert overall["success_rate"] == 0.4
    assert overall["max_ms"] == 300.0
    assert overall["p50_ms"] == 100.0
    assert overall["ttft_count"] == 2
    assert overall["ttft_p50_ms"] == 30.0
    assert overall["ttft_p95_ms"] == pytest.approx(39.0, abs=0.01)
    assert result["by_category"]["chat_stream"]["ttft_count"] == 2
    assert result["by_category"]["memory_write"]["ttft_count"] == 0
    assert result["sse_records"] == 2


def test_latency_summary_handles_empty_records():
    result = metrics.latency_summary([])

    assert result["overall"]["count"] == 0
    assert result["overall"]["p50_ms"] == 0.0
    assert result["by_category"] == {}


def test_error_breakdown_by_kind_and_status():
    result = metrics.error_breakdown(_records())

    assert result["total"] == 5
    assert result["failures"] == 3
    assert result["failure_rate"] == 0.6
    assert result["by_error_kind"] == {"connection": 1, "http_5xx": 1, "unspecified": 1}
    assert result["by_status"] == {"-1": 1, "400": 1, "500": 1}
    assert result["by_op"]["memory.write"] == 2
    assert len(result["samples"]) == 3


def test_token_estimate_uses_chars_over_four():
    records = [
        {"prompt_chars": 400, "completion_chars": 80},
        {"request_chars": 40, "content_chars": 40},
        {"category": "memory_write"},
    ]

    result = metrics.token_estimate(records)

    assert result["prompt_tokens"] == 110
    assert result["completion_tokens"] == 30
    assert result["total_tokens"] == 140
    assert result["records_with_length"] == 2
    assert result["basis"] == "chars/4"


def test_token_estimate_without_length_fields_reports_basis():
    result = metrics.token_estimate([{"category": "memory_write"}])

    assert result["total_tokens"] == 0
    assert result["records_with_length"] == 0
    assert result["basis"].startswith("no-length-fields")


def test_aggregates_accept_call_record_objects():
    from scripts.real_sim.contracts import CallRecord

    records = [
        CallRecord(
            op="chat.stream",
            method="POST",
            path="/api/chat/stream",
            category="chat_stream",
            day=1,
            status=200,
            latency_ms=120.0,
            ok=True,
            ttft_ms=30.0,
        )
    ]

    latency = metrics.latency_summary(records)
    errors = metrics.error_breakdown(records)
    tokens = metrics.token_estimate(records)

    assert latency["overall"]["count"] == 1
    assert latency["overall"]["ttft_p50_ms"] == 30.0
    assert errors["failures"] == 0
    assert tokens["basis"].startswith("no-length-fields")
