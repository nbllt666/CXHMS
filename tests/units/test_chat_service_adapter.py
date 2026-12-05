"""ChatService 适配层契约测试。

覆盖三类断言，全部使用 fake / monkeypatch，不连 LLM、不读写真实会话数据：

1. ``public/interface_stub/chat_service.pyi`` 与 ``backend/api/services/chat_service.py``
   的 5 个方法：参数名、参数顺序、默认值（个数 + 字面值）、``is_async`` 逐项一致；
   3 个流式方法在实现侧必须是异步生成器。
2. ``stream_chat`` 逐块透传：用 fake 异步生成器 + monkeypatch，断言 yield 顺序、
   委托调用参数、以及在只取首块时上游未被预取（不缓冲），关闭时上游被确定性关闭。
3. ``get_chat_history`` 委托核心层 ``ContextManager.get_messages``，断言入参与返回值。

E2-A4 后的委托目标：4 个聊天方法的委托对象由「路由同名 endpoint」切换为「路由实现体
``_impl_*``」（endpoint 已改为薄封装并反向委托适配层，直接委托 endpoint 会无限递归）。
本测试的 monkeypatch 目标因此统一为 ``_impl_*``，对外断言（请求模型字段、逐块透传、
不缓冲、aclose 传播）保持原样。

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
    """把路由层 3 个流式实现体 ``_impl_*`` 替换为 fake，记录收到的请求与返回的响应。

    E2-A4：委托目标已从 endpoint（``chat_router.stream_chat`` 等薄封装）切换为
    实现体（``chat_router._impl_stream_chat`` 等）；若仍打补丁到 endpoint，适配层
    会经薄封装回到本适配层形成递归，本测试将直接失败而非静默通过。
    """
    import backend.api.routers.chat as chat_router

    captured: Dict[str, Dict[str, Any]] = {}

    def _make_handler(handler_name: str):
        async def _handler(request):
            response = _FakeStreamResponse(list(_CHUNKS))
            captured[handler_name] = {"request": request, "response": response}
            return response

        return _handler

    for handler_name in _STREAM_METHODS:
        impl_name = f"_impl_{handler_name}"
        assert hasattr(chat_router, impl_name), (
            f"路由缺少实现体 {impl_name}（E2-A4 收口被回退？）"
        )
        monkeypatch.setattr(chat_router, impl_name, _make_handler(handler_name))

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
    """记录 get_messages 入参的假上下文管理器（不碰真实会话数据）。

    只实现 ``get_messages``，不提供 ``get_session``——用于覆盖「上下文层没有可靠
    会话存在性判断」的降级路径。
    """

    def __init__(self, messages: List[Dict[str, Any]]):
        self._messages = messages
        self.calls: List[Dict[str, Any]] = []

    def get_messages(
        self, session_id: str, limit: int = 50, offset: int = 0, include_deleted: bool = False
    ) -> List[Dict[str, Any]]:
        self.calls.append({"session_id": session_id, "limit": limit})
        return self._messages


class _FakeContextManagerWithSessions(_FakeContextManager):
    """额外提供 ``get_session``（与真实 ContextManager 同签名）的替身。"""

    def __init__(self, messages: List[Dict[str, Any]], sessions: Dict[str, Dict[str, Any]]):
        super().__init__(messages)
        self._sessions = sessions
        self.session_calls: List[str] = []

    def get_session(self, session_id: str):
        self.session_calls.append(session_id)
        return self._sessions.get(session_id)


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


@pytest.fixture
def patched_context_manager_with_sessions(monkeypatch):
    """提供 ``get_session`` 的上下文替身：会话存在性由 sessions 字典决定。"""
    messages = [{"role": "user", "content": "你好"}]
    fake = _FakeContextManagerWithSessions(
        messages, sessions={"session-ok": {"id": "session-ok"}}
    )
    import backend.dependencies as deps

    monkeypatch.setattr(deps, "get_context_manager", lambda: fake)
    return fake


async def test_get_chat_history_returns_messages_when_session_exists(
    patched_context_manager_with_sessions
):
    """有可靠判断且会话存在 → 原样返回消息列表，不抛 SessionNotFoundError。"""
    from backend.api.services.chat_service import ChatService

    result = await ChatService().get_chat_history("session-ok", limit=10)

    assert result == patched_context_manager_with_sessions._messages
    assert patched_context_manager_with_sessions.session_calls == ["session-ok"]


async def test_get_chat_history_raises_session_not_found(
    patched_context_manager_with_sessions,
):
    """E2-A3：有可靠判断且会话不存在 → 契约声明的 SessionNotFoundError。"""
    from backend.api.services.chat_service import ChatService
    from backend.core.exceptions import SessionNotFoundError

    with pytest.raises(SessionNotFoundError) as exc_info:
        await ChatService().get_chat_history("session-missing", limit=10)

    assert exc_info.value.error_code == "SESSION_NOT_FOUND"
    assert exc_info.value.http_status == 404
    assert exc_info.value.details["session_id"] == "session-missing"


async def test_get_chat_history_without_existence_api_returns_messages(
    patched_context_manager,
):
    """无可靠存在性判断时保持返回消息列表——不得用空列表推断会话不存在。"""
    from backend.api.services.chat_service import ChatService

    empty_history_manager = patched_context_manager
    empty_history_manager._messages = []

    result = await ChatService().get_chat_history("session-unknown")

    assert result == [], "无可靠判断时返回核心层结果（可能是空列表）而不是抛异常"


# --------------------------------------------------------------------------- #
# 4. chat 委托与异常透传
# --------------------------------------------------------------------------- #


async def test_chat_delegates_to_router_impl(monkeypatch):
    """非流式 chat 委托路由实现体 ``_impl_chat``，参数与返回值形状与契约一致。"""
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

    # E2-A4：委托目标是实现体而非 endpoint（endpoint 已薄封装并反向委托本层）
    monkeypatch.setattr(chat_router, "_impl_chat", _fake_chat)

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
    """实现体把底层异常包成 HTTPException(500) 后，适配层恢复原始 LLMError 继续上抛。"""
    from fastapi import HTTPException

    import backend.api.routers.chat as chat_router

    from backend.api.services.chat_service import ChatService
    from backend.core.exceptions import LLMError

    async def _fake_chat(request):
        try:
            raise LLMError("模型调用失败")
        except LLMError as exc:
            raise HTTPException(status_code=500, detail="模型调用失败") from exc

    monkeypatch.setattr(chat_router, "_impl_chat", _fake_chat)

    with pytest.raises(LLMError):
        await ChatService().chat("你好")


async def test_chat_keeps_plain_http_exception(monkeypatch):
    """无底层原因的 HTTPException（如 agent 不存在）保持原样上抛。"""
    from fastapi import HTTPException

    import backend.api.routers.chat as chat_router

    from backend.api.services.chat_service import ChatService

    async def _fake_chat(request):
        raise HTTPException(status_code=404, detail="Agent 'nope' 不存在")

    monkeypatch.setattr(chat_router, "_impl_chat", _fake_chat)

    with pytest.raises(HTTPException) as exc_info:
        await ChatService().chat("你好", agent_id="nope")

    assert exc_info.value.status_code == 404


async def test_summary_agent_stream_chat_passes_target_session_id(patched_router):
    """摘要助手扩展字段 target_session_id 经关键字传参到达请求模型（上下文替换不被丢）。"""
    from backend.api.services.chat_service import ChatService

    chunks = [
        chunk
        async for chunk in ChatService().summary_agent_stream_chat(
            "整理一下", target_session_id="sess-1"
        )
    ]

    assert chunks == _CHUNKS
    request = patched_router["summary_agent_stream_chat"]["request"]
    assert request.message == "整理一下"
    assert request.target_session_id == "sess-1"


async def test_summary_agent_stream_chat_target_session_id_defaults_to_none(patched_router):
    """不传扩展字段时 target_session_id 为 None，行为与契约一致。"""
    from backend.api.services.chat_service import ChatService

    await anext(ChatService().summary_agent_stream_chat("整理一下"))

    assert patched_router["summary_agent_stream_chat"]["request"].target_session_id is None
