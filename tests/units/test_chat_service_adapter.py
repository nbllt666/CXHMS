"""ChatService 适配层契约测试。

覆盖三类断言，全部使用 fake / monkeypatch，不连 LLM、不读写真实会话数据：

1. ``public/interface_stub/chat_service.pyi`` 与 ``backend/api/services/chat_service.py``
   的 5 个方法：参数名、参数顺序、默认值（个数 + 字面值）、``is_async`` 逐项一致；
   3 个流式方法在实现侧必须是异步生成器。
2. ``stream_chat`` 逐块透传：用 fake 异步生成器 + monkeypatch，断言 yield 顺序、
   委托调用参数、以及在只取首块时上游未被预取（不缓冲），关闭时上游被确定性关闭。
3. ``get_chat_history`` 委托核心层 ``ContextManager.get_messages``，断言入参与返回值。

约束：不修改 router、public/、.trae/。
"""

import ast
import inspect
from pathlib import Path
from typing import Any, Dict, List

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_STUB_PATH = _PROJECT_ROOT / "public" / "interface_stub" / "chat_service.pyi"
_ADAPTER_PATH = _PROJECT_ROOT / "backend" / "api" / "services" / "chat_service.py"

_EXPECTED_METHODS = {
    "chat",
    "stream_chat",
    "get_chat_history",
    "memory_agent_stream_chat",
    "summary_agent_stream_chat",
}

_STREAM_METHODS = [
    "stream_chat",
    "memory_agent_stream_chat",
    "summary_agent_stream_chat",
]


# --------------------------------------------------------------------------- #
# AST 工具
# --------------------------------------------------------------------------- #


def _class_methods(path: Path, class_name: str) -> Dict[str, Any]:
    """解析文件，返回指定类的「方法名 → AST 节点」映射。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            return {
                fn.name: fn
                for fn in node.body
                if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
    raise AssertionError(f"{path} 中未找到类 {class_name}")


def _signature(node) -> Dict[str, Any]:
    """抽取方法签名的可比对要素（AST 层，不执行代码）。"""
    args = node.args
    positional = [a.arg for a in (args.posonlyargs + args.args)]
    assert positional and positional[0] == "self", "契约方法首个位置参数必须是 self"
    return {
        "params": positional,
        "defaults": [ast.unparse(d) for d in args.defaults],
        "is_async": isinstance(node, ast.AsyncFunctionDef),
        "has_yield": any(
            isinstance(n, (ast.Yield, ast.YieldFrom)) for n in ast.walk(node)
        ),
    }


_STUB_METHODS = _class_methods(_STUB_PATH, "ChatService")
_ADAPTER_METHODS = _class_methods(_ADAPTER_PATH, "ChatService")


# --------------------------------------------------------------------------- #
# 1. 签名一致性（契约唯一来源 = .pyi）
# --------------------------------------------------------------------------- #


def test_stub_and_adapter_expose_same_method_set():
    """5 个契约方法在两侧完全一致，不多不少（契约即全集）。"""
    assert set(_STUB_METHODS) == _EXPECTED_METHODS
    assert set(_ADAPTER_METHODS) == _EXPECTED_METHODS


@pytest.mark.parametrize("method_name", sorted(_EXPECTED_METHODS))
def test_signature_matches_stub(method_name: str):
    """参数名/顺序/默认值个数/默认值字面值/is_async 与 .pyi 逐项一致。"""
    stub = _signature(_STUB_METHODS[method_name])
    impl = _signature(_ADAPTER_METHODS[method_name])

    assert impl["is_async"] is stub["is_async"] is True
    assert impl["params"] == stub["params"]
    assert len(impl["defaults"]) == len(stub["defaults"])
    assert impl["defaults"] == stub["defaults"]


def test_stub_stream_methods_return_async_iterator():
    """契约侧 3 个流式方法的返回注解为 AsyncIterator[str]。"""
    for method_name in _STREAM_METHODS:
        node = _STUB_METHODS[method_name]
        assert node.returns is not None
        assert "AsyncIterator[str]" in ast.unparse(node.returns)


@pytest.mark.parametrize("method_name", _STREAM_METHODS)
def test_stream_methods_are_async_generators(method_name: str):
    """实现侧 3 个流式方法必须是异步生成器（内部 yield），才可能逐块透传。"""
    from backend.api.services.chat_service import ChatService

    assert _signature(_ADAPTER_METHODS[method_name])["has_yield"] is True
    assert inspect.isasyncgenfunction(getattr(ChatService, method_name))


# --------------------------------------------------------------------------- #
# 2. 流式透传（fake 异步生成器 + monkeypatch）
# --------------------------------------------------------------------------- #


_CHUNKS = [
    'data: {"type": "session", "session_id": "agent-x"}\n\n',
    'data: {"type": "content", "content": "你"}\n\n',
    'data: {"type": "content", "content": "好"}\n\n',
    'data: {"type": "done", "session_id": "agent-x"}\n\n',
]


class _FakeStreamResponse:
    """模拟 StreamingResponse：body_iterator 为真正异步生成器，记录消费与关闭。"""

    def __init__(self, chunks: List[str]):
        self.consumed: List[str] = []
        self.closed = False
        self.body_iterator = self._produce(list(chunks))

    async def _produce(self, chunks: List[str]):
        try:
            for chunk in chunks:
                self.consumed.append(chunk)
                yield chunk
        finally:
            self.closed = True


@pytest.fixture
def patched_router(monkeypatch):
    """把路由层 3 个流式 handler 替换为 fake，记录收到的请求与返回的响应。"""
    import backend.api.routers.chat as chat_router

    captured: Dict[str, Dict[str, Any]] = {}

    def _make_handler(handler_name: str):
        async def _handler(request):
            response = _FakeStreamResponse(list(_CHUNKS))
            captured[handler_name] = {"request": request, "response": response}
            return response

        return _handler

    for handler_name in _STREAM_METHODS:
        monkeypatch.setattr(chat_router, handler_name, _make_handler(handler_name))

    return captured


async def test_stream_chat_yields_chunks_in_order(patched_router):
    """yield 顺序与上游一致，且委托调用的参数来自契约方法入参。"""
    from backend.api.services.chat_service import ChatService

    images = ["data:image/png;base64,QUJD"]
    chunks = [
        chunk
        async for chunk in ChatService().stream_chat(
            "你好", agent_id="agent-x", images=images
        )
    ]

    assert chunks == _CHUNKS
    request = patched_router["stream_chat"]["request"]
    assert request.message == "你好"
    assert request.agent_id == "agent-x"
    assert request.images == images
    assert patched_router["stream_chat"]["response"].closed is True


async def test_stream_chat_does_not_buffer_upstream(patched_router):
    """只取首块时上游只被消费 1 块 —— 证明未「一次性收集再返回」。"""
    from backend.api.services.chat_service import ChatService

    gen = ChatService().stream_chat("hi")
    first = await anext(gen)
    fake = patched_router["stream_chat"]["response"]

    assert first == _CHUNKS[0]
    assert fake.consumed == [_CHUNKS[0]]

    rest = [chunk async for chunk in gen]
    assert rest == _CHUNKS[1:]
    assert fake.consumed == list(_CHUNKS)


async def test_stream_chat_close_propagates_to_upstream(patched_router):
    """适配层被 aclose 时，上游 fake 生成器同样被关闭（取消传播不丢失）。"""
    from backend.api.services.chat_service import ChatService

    gen = ChatService().stream_chat("hi")
    assert await anext(gen) == _CHUNKS[0]

    fake = patched_router["stream_chat"]["response"]
    assert fake.closed is False

    await gen.aclose()
    assert fake.closed is True


async def test_stream_chat_defaults_arguments(patched_router):
    """不传 agent_id/images 时，按契约默认值 agent_id='default'、images=None 委托。"""
    from backend.api.services.chat_service import ChatService

    await anext(ChatService().stream_chat("hi"))

    request = patched_router["stream_chat"]["request"]
    assert request.agent_id == "default"
    assert request.images is None


@pytest.mark.parametrize(
    ("method_name", "default_agent_id"),
    [
        ("memory_agent_stream_chat", "memory-agent"),
        ("summary_agent_stream_chat", "summary-agent"),
    ],
)
async def test_agent_stream_methods_delegate_with_contract_defaults(
    patched_router, method_name: str, default_agent_id: str
):
    """记忆/摘要 Agent 流式方法：委托同名 handler，default agent_id 与契约一致。"""
    from backend.api.services.chat_service import ChatService

    service = ChatService()
    chunks = [chunk async for chunk in getattr(service, method_name)("整理一下")]

    assert chunks == _CHUNKS
    request = patched_router[method_name]["request"]
    assert request.message == "整理一下"
    assert request.agent_id == default_agent_id
    assert request.images is None


async def test_stream_body_rejects_response_without_body_iterator():
    """委托对象缺少 body_iterator 时立即报 TypeError，而不是静默返回空流。"""
    from backend.api.services.chat_service import _iter_stream_body

    with pytest.raises(TypeError):
        await anext(_iter_stream_body(object()))


# --------------------------------------------------------------------------- #
# 3. get_chat_history 委托核心层
# --------------------------------------------------------------------------- #


class _FakeContextManager:
    """记录 get_messages 入参的假上下文管理器（不碰真实会话数据）。"""

    def __init__(self, messages: List[Dict[str, Any]]):
        self._messages = messages
        self.calls: List[Dict[str, Any]] = []

    def get_messages(
        self, session_id: str, limit: int = 50, offset: int = 0, include_deleted: bool = False
    ) -> List[Dict[str, Any]]:
        self.calls.append({"session_id": session_id, "limit": limit})
        return self._messages


@pytest.fixture
def patched_context_manager(monkeypatch):
    """替换 backend.dependencies.get_context_manager（适配层内部延迟导入，故可拦截）。"""
    messages = [
        {"role": "user", "content": "你好", "timestamp": "2026-11-29T10:00:00"},
        {"role": "assistant", "content": "你好，有什么可以帮你？", "timestamp": "2026-11-29T10:00:01"},
    ]
    fake = _FakeContextManager(messages)
    import backend.dependencies as deps

    monkeypatch.setattr(deps, "get_context_manager", lambda: fake)
    return fake


async def test_get_chat_history_delegates_to_context_manager(patched_context_manager):
    """委托核心层 get_messages，原样返回其 List[Dict]，并透传 session_id / limit。"""
    from backend.api.services.chat_service import ChatService

    result = await ChatService().get_chat_history("session-1", limit=7)

    assert result == patched_context_manager._messages
    assert patched_context_manager.calls == [{"session_id": "session-1", "limit": 7}]


async def test_get_chat_history_uses_contract_default_limit(patched_context_manager):
    """不传 limit 时使用契约默认值 50。"""
    from backend.api.services.chat_service import ChatService

    await ChatService().get_chat_history("session-2")

    assert patched_context_manager.calls == [{"session_id": "session-2", "limit": 50}]


# --------------------------------------------------------------------------- #
# 4. chat 委托与异常透传
# --------------------------------------------------------------------------- #


async def test_chat_delegates_to_router_handler(monkeypatch):
    """非流式 chat 委托路由 handler，参数与返回值形状与契约一致。"""
    import backend.api.routers.chat as chat_router

    from backend.core.exceptions import LLMError  # noqa: F401 - 仅用于本模块异常可用性
    from backend.api.services.chat_service import ChatService

    captured: Dict[str, Any] = {}

    async def _fake_chat(request):
        captured["request"] = request
        return {
            "status": "success",
            "response": "好的",
            "session_id": "agent-a1",
            "tokens_used": 12,
        }

    monkeypatch.setattr(chat_router, "chat", _fake_chat)

    result = await ChatService().chat("你好", agent_id="a1", stream=False, images=["img"])

    assert result == {
        "status": "success",
        "response": "好的",
        "session_id": "agent-a1",
        "tokens_used": 12,
    }
    assert captured["request"].message == "你好"
    assert captured["request"].agent_id == "a1"
    assert captured["request"].stream is False
    assert captured["request"].images == ["img"]


async def test_chat_reraises_underlying_llm_error(monkeypatch):
    """路由把底层异常包成 HTTPException(500) 后，适配层恢复原始 LLMError 继续上抛。"""
    from fastapi import HTTPException

    import backend.api.routers.chat as chat_router

    from backend.api.services.chat_service import ChatService
    from backend.core.exceptions import LLMError

    async def _fake_chat(request):
        try:
            raise LLMError("模型调用失败")
        except LLMError as exc:
            raise HTTPException(status_code=500, detail="模型调用失败") from exc

    monkeypatch.setattr(chat_router, "chat", _fake_chat)

    with pytest.raises(LLMError):
        await ChatService().chat("你好")


async def test_chat_keeps_plain_http_exception(monkeypatch):
    """无底层原因的 HTTPException（如 agent 不存在）保持原样上抛。"""
    from fastapi import HTTPException

    import backend.api.routers.chat as chat_router

    from backend.api.services.chat_service import ChatService

    async def _fake_chat(request):
        raise HTTPException(status_code=404, detail="Agent 'nope' 不存在")

    monkeypatch.setattr(chat_router, "chat", _fake_chat)

    with pytest.raises(HTTPException) as exc_info:
        await ChatService().chat("你好", agent_id="nope")

    assert exc_info.value.status_code == 404
