"""流式工具调用与取消释放回归测试。

覆盖修复点：
    - B5: 共享流的协作式取消分支直接 return，未 aclose 上游流 → HTTP 信号量泄漏
    - B6: gemma4 文本 tool_call 起始/结束标签跨 chunk 时识别失败、多工具调用相互覆盖

设计原则：
    - B5 用自带 ``finally`` 标记的假 LLM 生成器，直接断言取消后上游被关闭；
      另用 monkeypatch 的假 httpx 客户端断言真实 ``VLLMClient`` 信号量归还
    - B6 以 SSE 行序列驱动真实 ``VLLMClient.stream_chat``，不发真实 HTTP 请求
"""

import json

import pytest

pytestmark = pytest.mark.unit


# --------------------------------------------------------------------------- #
# 假 httpx 客户端（按类属性 lines 产出 SSE 行）
# --------------------------------------------------------------------------- #


class _FakeResponse:
    def __init__(self, lines):
        self.status_code = 200
        self._lines = lines

    async def aread(self):
        return b""

    async def aiter_lines(self):
        for line in self._lines:
            yield line


class _FakeStreamContext:
    def __init__(self, lines):
        self._lines = lines

    async def __aenter__(self):
        return _FakeResponse(self._lines)

    async def __aexit__(self, *exc_info):
        return False


class _FakeAsyncClient:
    lines = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    def stream(self, method, url, json=None, headers=None):
        return _FakeStreamContext(type(self).lines)


def _sse(content: str) -> str:
    return "data: " + json.dumps(
        {"choices": [{"delta": {"content": content}}]}, ensure_ascii=False
    )


def _install_fake_httpx(monkeypatch, lines, max_concurrent=4):
    from backend.core.llm import client as client_mod

    _FakeAsyncClient.lines = lines
    monkeypatch.setattr(client_mod.httpx, "AsyncClient", _FakeAsyncClient)
    return client_mod.VLLMClient(max_concurrent=max_concurrent)


async def _collect(agen):
    return [event async for event in agen]


# --------------------------------------------------------------------------- #
# B6: gemma4 文本 tool_call 跨 chunk 与多工具调用
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_gemma4_tool_call_tags_split_across_chunks(monkeypatch):
    """B6: 起始标签与结束标签均跨 chunk 时仍能识别工具调用，且标签不泄漏。"""
    lines = [
        _sse("你好"),
        _sse("<|tool_"),
        _sse('call>call:calculator{expression:<|"|>25 * 15<|"|>}<tool_'),
        _sse("call|>"),
        _sse("结束"),
        "data: [DONE]",
    ]
    llm = _install_fake_httpx(monkeypatch, lines)

    events = await _collect(
        llm.stream_chat(messages=[{"role": "user", "content": "算一下"}])
    )

    content = "".join(e["content"] for e in events if e["type"] == "content")
    assert content == "你好结束"
    assert "<|tool_call>" not in content and "<tool_call|>" not in content

    tool_events = [e for e in events if e["type"] == "tool_calls"]
    assert len(tool_events) == 1
    calls = tool_events[0]["tool_calls"]
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "calculator"
    assert json.loads(calls[0]["function"]["arguments"]) == {"expression": "25 * 15"}


@pytest.mark.asyncio
async def test_gemma4_multiple_tool_calls_do_not_overwrite(monkeypatch):
    """B6: 同一轮多个文本工具调用必须全部保留（旧实现固定索引 0 会互相覆盖）。"""
    payload = (
        "<|tool_call>call:datetime{timezone:<|\"|>UTC<|\"|>}<tool_call|>"
        "<|tool_call>call:random{count:2}<tool_call|>"
    )
    llm = _install_fake_httpx(monkeypatch, [_sse(payload), "data: [DONE]"])

    events = await _collect(
        llm.stream_chat(messages=[{"role": "user", "content": "两个工具"}])
    )

    tool_events = [e for e in events if e["type"] == "tool_calls"]
    assert len(tool_events) == 1
    calls = tool_events[0]["tool_calls"]
    assert [c["function"]["name"] for c in calls] == ["datetime", "random"]


# --------------------------------------------------------------------------- #
# B5: 取消时关闭上游流（信号量归还）
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_cancel_closes_upstream_generator():
    """B5: 协作式取消必须 aclose 上游生成器，使其 finally 执行。"""
    closed = {"value": False}

    class _FakeLLM:
        def stream_chat(self, **kwargs):
            return self._gen()

        async def _gen(self):
            try:
                yield {"type": "content", "content": "片段"}
                yield {"type": "content", "content": "更多片段"}
            finally:
                closed["value"] = True

    from backend.core.chat.stream import ChatStreamState, generate_chat_stream

    state = ChatStreamState()
    checks = {"n": 0}

    def is_cancelled():
        checks["n"] += 1
        return checks["n"] > 1  # 第一次放行，收到首个 chunk 后取消

    events = []
    async for event in generate_chat_stream(
        llm=_FakeLLM(),
        messages=[{"role": "user", "content": "hi"}],
        agent_config={},
        tools=[],
        session_id="s-cancel",
        state=state,
        is_cancelled=is_cancelled,
    ):
        events.append(event)

    assert any(e["type"] == "cancelled" for e in events)
    assert closed["value"] is True, "取消后上游生成器未被 aclose，信号量将泄漏"


@pytest.mark.asyncio
async def test_cancel_releases_vllm_http_semaphore(monkeypatch):
    """B5: 真实 VLLMClient 路径下取消后信号量归还，连续取消不会耗尽并发额度。"""
    from backend.core.chat.stream import ChatStreamState, generate_chat_stream

    lines = [_sse("第一段"), _sse("第二段"), "data: [DONE]"]
    llm = _install_fake_httpx(monkeypatch, lines, max_concurrent=1)

    for _ in range(2):
        state = ChatStreamState()
        checks = {"n": 0}

        def is_cancelled():
            checks["n"] += 1
            return checks["n"] > 1

        events = []
        async for event in generate_chat_stream(
            llm=llm,
            messages=[{"role": "user", "content": "hi"}],
            agent_config={},
            tools=[],
            session_id="s-cancel-vllm",
            state=state,
            is_cancelled=is_cancelled,
        ):
            events.append(event)

        assert any(e["type"] == "cancelled" for e in events)
        assert llm._semaphore._value == 1, "取消后 HTTP 信号量必须归还"
