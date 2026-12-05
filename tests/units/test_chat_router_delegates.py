"""E2-A4 第二切片：chat 路由 4 个 endpoint 薄封装委托适配层。

改造前：``ChatService`` 的 4 个方法直接 ``await`` 路由的同名 endpoint 函数。
改造后调用链固定为 ``HTTP → endpoint(薄封装) → ChatService → _impl_* → 业务 helper``，
本测试锁定三件事：

    1. endpoint 确实调用了适配层（``ChatService`` 方法被 monkeypatch 为 mock，
       断言收到的参数来自请求模型字段的拆分）；
    2. endpoint 不再直接调用 ``_impl_*``（把 ``_impl_*`` 换成抛异常桩，若被调用即失败）；
    3. 3 个 SSE endpoint 返回 ``StreamingResponse``，``media_type`` 与响应头与改造前一致
       （``text/event-stream`` + ``Cache-Control: no-cache`` / ``Connection: keep-alive``），
       且流体内块原样透传（不缓冲、不改写）。

另外锁定「真实调用链不递归」：不 mock 适配层、只把 ``_impl_*`` 换成 AsyncMock，
endpoint 经适配层恰好命中实现体一次。

约束：全程 mock 适配层，不连 LLM、不读写真实会话数据。
"""

from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.responses import StreamingResponse

from backend.api.routers import chat as chat_router
from backend.api.services.chat_service import ChatService

pytestmark = pytest.mark.unit

# 由 E2-A4 收口的 4 个实现体（若 endpoint 直接调用它们，说明收口被回退）
_IMPL_NAMES = [
    "_impl_chat",
    "_impl_stream_chat",
    "_impl_memory_agent_stream_chat",
    "_impl_summary_agent_stream_chat",
]

# 与改造前完全一致的 SSE 媒体类型与响应头（对外行为不变的硬判据）
_SSE_MEDIA_TYPE = "text/event-stream"
_SSE_HEADERS = {"cache-control": "no-cache", "connection": "keep-alive"}

_CHUNKS = [
    'data: {"type": "session", "session_id": "agent-x"}\n\n',
    'data: {"type": "content", "content": "你"}\n\n',
    'data: {"type": "done", "session_id": "agent-x"}\n\n',
]


def _forbid_impl(monkeypatch) -> None:
    """把 4 个实现体替换为抛异常桩。

    endpoint 一旦直接调用 ``_impl_*``，本测试会以 AssertionError 失败，而不是悄悄通过。

    Args:
        monkeypatch: pytest monkeypatch fixture
    """

    def _forbidden(*args, **kwargs):
        raise AssertionError("endpoint 不得直接调用 _impl_*，必须经适配层委托")

    for name in _IMPL_NAMES:
        assert hasattr(chat_router, name), f"chat 路由缺少实现体 {name}"
        monkeypatch.setattr(chat_router, name, _forbidden)


def _async_stream_factory(chunks):
    """构造返回异步生成器的 mock 副作用（``ChatService`` 流式方法的替身）。

    Args:
        chunks: 需要产出的文本块列表

    Returns:
        callable: 被调用时返回 async generator，不吞掉任何块
    """

    def _factory(*args, **kwargs):
        async def _gen():
            for chunk in chunks:
                yield chunk

        return _gen()

    return _factory


def _assert_sse_response(response) -> None:
    """断言响应是 SSE StreamingResponse，媒体类型与响应头与改造前一致。

    Args:
        response: endpoint 返回值
    """
    assert isinstance(response, StreamingResponse), "必须返回 StreamingResponse"
    assert response.media_type == _SSE_MEDIA_TYPE, "媒体类型必须与改造前一致"
    for header_name, header_value in _SSE_HEADERS.items():
        assert response.headers[header_name] == header_value, (
            f"响应头 {header_name} 必须与改造前一致"
        )
    assert response.body_iterator is not None, "SSE 响应必须携带流式迭代体"


# --------------------------------------------------------------------------- #
# 一、4 个 endpoint 委托适配层
# --------------------------------------------------------------------------- #
class TestChatRouterDelegates:
    """chat 的 4 个 endpoint 均委托 ChatService，参数与对外形状不变。"""

    async def test_chat_delegates_to_service(self, monkeypatch):
        """非流式 chat：按字段拆开交给适配层，返回体原样透出。"""
        payload = {
            "status": "success",
            "response": "好的",
            "session_id": "agent-a1",
            "tokens_used": 12,
        }
        mock = AsyncMock(return_value=payload)
        monkeypatch.setattr(ChatService, "chat", mock)
        _forbid_impl(monkeypatch)

        request = chat_router.ChatRequest(
            message="你好", agent_id="a1", stream=False, images=["img"]
        )
        result = await chat_router.chat(request)

        mock.assert_awaited_once_with(
            message="你好", agent_id="a1", stream=False, images=["img"]
        )
        assert result == payload

    async def test_stream_chat_returns_sse_streaming_response(self, monkeypatch):
        """流式 chat：返回 StreamingResponse，媒体类型/响应头不变，块逐块透传。"""
        mock = Mock(side_effect=_async_stream_factory(_CHUNKS))
        monkeypatch.setattr(ChatService, "stream_chat", mock)
        _forbid_impl(monkeypatch)

        request = chat_router.ChatRequest(message="你好", agent_id="a1")
        response = await chat_router.stream_chat(request)

        _assert_sse_response(response)
        mock.assert_called_once_with(message="你好", agent_id="a1", images=None)

        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk)
        assert chunks == _CHUNKS, "端点不得改写/缓冲适配层产出的块"

    async def test_memory_agent_stream_chat_returns_sse_streaming_response(
        self, monkeypatch
    ):
        """记忆管理 Agent 流式：委托适配层，SSE 包装方式与 chat 流式一致。"""
        mock = Mock(side_effect=_async_stream_factory(_CHUNKS))
        monkeypatch.setattr(ChatService, "memory_agent_stream_chat", mock)
        _forbid_impl(monkeypatch)

        request = chat_router.MemoryAgentChatRequest(message="看看记忆")
        response = await chat_router.memory_agent_stream_chat(request)

        _assert_sse_response(response)
        mock.assert_called_once_with(
            message="看看记忆", agent_id="memory-agent", images=None
        )
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk)
        assert chunks == _CHUNKS, "端点不得改写/缓冲适配层产出的块"

    async def test_summary_agent_stream_chat_passes_target_session_id(self, monkeypatch):
        """摘要助手流式：扩展字段 target_session_id 一并交给适配层（上下文替换不丢）。"""
        mock = Mock(side_effect=_async_stream_factory(_CHUNKS))
        monkeypatch.setattr(ChatService, "summary_agent_stream_chat", mock)
        _forbid_impl(monkeypatch)

        request = chat_router.SummaryAgentChatRequest(
            message="整理一下", target_session_id="sess-1"
        )
        response = await chat_router.summary_agent_stream_chat(request)

        _assert_sse_response(response)
        mock.assert_called_once_with(
            message="整理一下",
            agent_id="summary-agent",
            images=None,
            target_session_id="sess-1",
        )


# --------------------------------------------------------------------------- #
# 二、真实调用链不递归（endpoint → service → _impl → 业务 helper）
# --------------------------------------------------------------------------- #
class TestNoRecursion:
    """不 mock 适配层，只 mock 实现体：endpoint 经适配层恰好命中实现体一次。"""

    async def test_chat_chain_reaches_impl_once(self, monkeypatch):
        """``chat`` endpoint 的链式调用命中 ``_impl_chat`` 一次（无自递归）。"""
        payload = {
            "status": "success",
            "response": "好的",
            "session_id": "agent-default",
            "tokens_used": 1,
        }
        impl = AsyncMock(return_value=payload)
        monkeypatch.setattr(chat_router, "_impl_chat", impl)

        result = await chat_router.chat(chat_router.ChatRequest(message="你好"))

        impl.assert_awaited_once()
        sent = impl.await_args.args[0]
        assert sent.message == "你好"
        assert sent.agent_id == "default"
        assert result == payload

    async def test_get_chat_history_is_not_delegated_to_impl(self):
        """``get_chat_history`` 不参与本次收口：仍是直接读上下文层的独立 handler。"""
        assert not hasattr(chat_router, "_impl_get_chat_history"), (
            "get_chat_history 未纳入 E2-A4 收口，不应出现 _impl_ 实现体"
        )
        assert callable(chat_router.get_chat_history)
