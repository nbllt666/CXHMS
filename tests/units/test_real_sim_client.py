"""``scripts.real_sim.client.RealClient`` 单元测试。

全部通过 ``httpx.MockTransport`` 注入响应，不启动服务、不发真实请求。

覆盖点：
    - 5xx / 连接错误 / 超时按 ``config.max_retries`` 重试，4xx 不重试；
    - ``error_kind`` 分类（connection / timeout / http_4xx / http_5xx / parse）；
    - ``ok_codes`` 显式放行状态码；
    - SSE 流式解析：事件数、内容长度、TTFT（首个 content 事件）与总耗时关系；
    - ``records`` 汇总：失败清单与 p50/p95/p99 线性插值。
"""

import json
import time
from typing import Any, Dict, List

import httpx
import pytest

from scripts.real_sim.client import (
    ERROR_CONNECTION,
    ERROR_HTTP_4XX,
    ERROR_HTTP_5XX,
    ERROR_PARSE,
    ERROR_TIMEOUT,
    RealClient,
)
from scripts.real_sim.contracts import CallRecord, RealSimConfig

pytestmark = pytest.mark.unit


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #


@pytest.fixture(autouse=True)
def no_backoff_sleep(monkeypatch):
    """禁用重试退避睡眠，让重试相关用例瞬时完成。"""
    sleeps: List[float] = []
    monkeypatch.setattr("scripts.real_sim.client._sleep", lambda seconds: sleeps.append(seconds))
    return sleeps


def make_client(handler, **overrides: Any) -> RealClient:
    config = RealSimConfig(**overrides)
    return RealClient(config, transport=httpx.MockTransport(handler))


class ChunkStream(httpx.SyncByteStream):
    """按固定间隔吐字节的响应流，用于制造可度量的 TTFT。"""

    def __init__(self, chunks: List[bytes], delay: float) -> None:
        self._chunks = chunks
        self._delay = delay

    def __iter__(self):
        for chunk in self._chunks:
            time.sleep(self._delay)
            yield chunk


def sse(payload: Dict[str, Any]) -> bytes:
    return b"data: " + json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n"


# --------------------------------------------------------------------------- #
# 重试策略
# --------------------------------------------------------------------------- #


def test_retries_5xx_until_success():
    calls: List[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) < 3:
            return httpx.Response(500, text="boom")
        return httpx.Response(200, json={"ok": True})

    client = make_client(handler, max_retries=2)
    resp = client.request("op", "GET", "/api/x", "stats", 1)

    assert resp is not None and resp.status_code == 200
    assert len(calls) == 3
    record = client.records[-1]
    assert record.attempts == 3
    assert record.ok is True
    assert record.error_kind == ""
    assert len(client.records) == 1


def test_5xx_exhausts_retries_and_reports_waits(no_backoff_sleep):
    calls: List[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(503, text="unavailable")

    client = make_client(handler, max_retries=2)
    resp = client.request("op", "GET", "/api/x", "stats", 1)

    assert resp is not None and resp.status_code == 503
    assert len(calls) == 3  # 1 次首发 + 2 次重试
    record = client.records[-1]
    assert record.ok is False
    assert record.error_kind == ERROR_HTTP_5XX
    assert record.attempts == 3
    assert no_backoff_sleep == [0.3, 0.9]


def test_4xx_is_not_retried():
    calls: List[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(404, text="missing")

    client = make_client(handler, max_retries=3)
    resp = client.request("op", "GET", "/api/memories/1", "memory_crud", 1)

    assert resp is not None and resp.status_code == 404
    assert len(calls) == 1
    record = client.records[-1]
    assert record.attempts == 1
    assert record.ok is False
    assert record.error_kind == ERROR_HTTP_4XX


def test_ok_codes_accepted_without_retry():
    calls: List[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(404, text="expected")

    client = make_client(handler, max_retries=2)
    resp = client.request("op", "GET", "/api/graph/nodes", "graph", 1, ok_codes=(404,))

    assert resp is not None and resp.status_code == 404
    assert len(calls) == 1
    record = client.records[-1]
    assert record.ok is True
    assert record.error_kind == ""


def test_explicit_retries_override():
    calls: List[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(500, text="boom")

    client = make_client(handler, max_retries=5)
    client.request("op", "GET", "/api/x", "stats", 1, retries=0)

    assert len(calls) == 1
    assert client.records[-1].attempts == 1


# --------------------------------------------------------------------------- #
# 错误分类
# --------------------------------------------------------------------------- #


def test_connection_error_classified_and_not_raised():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    client = make_client(handler, max_retries=1)
    resp = client.request("op", "GET", "/api/x", "stats", 1)

    assert resp is None  # 不外抛，返回 None
    record = client.records[-1]
    assert record.ok is False
    assert record.error_kind == ERROR_CONNECTION
    assert record.status == -1
    assert record.attempts == 2


def test_timeout_classified():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("slow", request=request)

    client = make_client(handler, max_retries=0)
    resp = client.request("op", "POST", "/api/chat", "chat", 1, json_body={"message": "hi"})

    assert resp is None
    record = client.records[-1]
    assert record.error_kind == ERROR_TIMEOUT
    assert record.attempts == 1


def test_parse_error_classified_on_chat():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="not-json")

    client = make_client(handler)
    answer = client.chat("你好", "default", 1)

    assert answer == ""
    record = client.records[-1]
    assert record.ok is False
    assert record.error_kind == ERROR_PARSE
    assert len(client.records) == 1  # 解析失败不额外造记录


def test_chat_returns_response_text():
    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["agent_id"] == "agent_2"
        return httpx.Response(200, json={"response": "记得的"})

    client = make_client(handler)
    assert client.chat("你还记得吗", "agent_2", 1) == "记得的"
    assert client.records[-1].ok is True


# --------------------------------------------------------------------------- #
# SSE / TTFT
# --------------------------------------------------------------------------- #


def test_stream_chat_ttft_and_content_length():
    chunks = [
        sse({"type": "start"}),
        sse({"type": "content", "content": "你好"}),
        sse({"type": "content", "content": "，团子"}),
        sse({"type": "done"}),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=ChunkStream(chunks, 0.05))

    client = make_client(handler)
    result = client.stream_chat("陪我聊聊", "default", 3)

    assert result["events"] == 4
    assert result["content"] == "你好，团子"
    assert result["content_len"] == 5
    assert result["ok"] is True
    # TTFT 落在「首个 content 事件」而非首个任意事件之后
    assert result["ttft_ms"] is not None
    assert result["ttft_ms"] >= 20.0
    assert result["ttft_ms"] <= result["latency_ms"]
    assert result["latency_ms"] >= 100.0

    record = client.records[-1]
    assert record.op == "chat.stream"
    assert record.ttft_ms is not None and round(record.ttft_ms, 3) == result["ttft_ms"]
    assert record.ok is True


def test_stream_chat_http_error_classified():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="llm down")

    client = make_client(handler)
    result = client.stream_chat("hi", "default", 1)

    assert result["ok"] is False
    assert result["events"] == 0
    assert result["content"] == ""
    assert client.records[-1].error_kind == ERROR_HTTP_5XX


def test_stream_chat_garbage_body_classified_as_parse():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=ChunkStream([b"data: {oops}\n"], 0.0))

    client = make_client(handler)
    result = client.stream_chat("hi", "default", 1)

    assert result["ok"] is False
    assert result["ttft_ms"] is None
    assert client.records[-1].error_kind == ERROR_PARSE


# --------------------------------------------------------------------------- #
# records 汇总
# --------------------------------------------------------------------------- #


def _record(latency: float, ok: bool = True, kind: str = "", category: str = "stats") -> CallRecord:
    return CallRecord(
        op="op",
        method="GET",
        path="/api/x",
        category=category,
        day=1,
        status=200 if ok else 500,
        latency_ms=latency,
        ok=ok,
        error_kind=kind,
    )


def test_summary_percentiles_use_linear_interpolation():
    client = make_client(lambda request: httpx.Response(200))
    client.records = [_record(float(value)) for value in range(1, 11)]

    summary = client.summary()
    overall = summary["overall"]

    assert overall["count"] == 10
    assert overall["ok"] == 10
    assert overall["fail"] == 0
    assert overall["success_rate"] == 1.0
    assert overall["p50_ms"] == 5.5
    assert overall["p95_ms"] == 9.55
    assert overall["p99_ms"] == 9.91
    assert summary["by_category"]["stats"]["count"] == 10


def test_summary_groups_failures_by_category_and_kind():
    client = make_client(lambda request: httpx.Response(200))
    client.records = [
        _record(10.0, category="memory_write"),
        _record(20.0, ok=False, kind=ERROR_HTTP_5XX, category="memory_write"),
        _record(30.0, ok=False, kind=ERROR_CONNECTION, category="chat"),
    ]

    summary = client.summary()

    assert summary["overall"]["fail"] == 2
    assert summary["overall"]["errors"] == {ERROR_HTTP_5XX: 1, ERROR_CONNECTION: 1}
    assert summary["by_category"]["memory_write"]["errors"] == {ERROR_HTTP_5XX: 1}
    assert summary["by_category"]["memory_write"]["success_rate"] == 0.5
    assert summary["by_category"]["chat"]["fail"] == 1
    assert [record.category for record in client.failures()] == ["memory_write", "chat"]


def test_failures_and_empty_summary_are_safe():
    client = make_client(lambda request: httpx.Response(200))

    assert client.failures() == []
    summary = client.summary()
    assert summary["overall"]["count"] == 0
    assert summary["overall"]["p50_ms"] == 0.0
    assert summary["by_category"] == {}


# --------------------------------------------------------------------------- #
# 内容长度采集（供 token 估算）
# --------------------------------------------------------------------------- #


def test_request_records_prompt_chars():
    """每次请求都记录请求体字符数，token 估算不再恒为 0。"""
    client = make_client(lambda request: httpx.Response(200, json={"ok": True}))

    client.request("memory.write", "POST", "/api/memories", "memory_write", 1,
                   json_body={"content": "今天写了一条记忆", "importance": 4})

    record = client.records[-1]
    assert record.prompt_chars == len(
        json.dumps({"content": "今天写了一条记忆", "importance": 4}, ensure_ascii=False)
    )


def test_chat_and_stream_record_completion_chars():
    """同步对话与流式对话分别把回复字符数写回调用记录。"""
    reply = "记得，团子最近很好。"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/stream"):
            return httpx.Response(200, content=sse({"type": "content", "content": reply}))
        return httpx.Response(200, json={"response": reply})

    client = make_client(handler)
    client.chat("你还记得团子吗？", "default", 2)
    client.stream_chat("你还记得团子吗？", "default", 2)

    assert client.records[0].completion_chars == len(reply)
    assert client.records[1].completion_chars == len(reply)
    assert all(record.prompt_chars > 0 for record in client.records)
