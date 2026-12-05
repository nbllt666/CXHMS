"""AnythingLLM 路由端点 → 适配层委托测试（E2-A4）。

改造口径（见 ``backend/api/routers/anythingllm.py``）：
    12 个 endpoint 变为薄封装——保留原路径、请求模型、``Header`` 参数，函数体只做
    「调用 ``AnythingLLMService``」；原实现体原样改名为 ``_impl_*``，仅由适配层委托
    调用，从而切断 endpoint → service → endpoint 的无限递归。

本文件覆盖 4 类断言（全部使用 ``AsyncMock``，不联网、不读写真实 agents/会话数据）：
    1. 调用链：endpoint → ``AnythingLLMService.<method>``，入参按改造前规整（Pydantic
       请求模型 → ``model_dump()``；``slug``/``authorization`` 位置不变），返回值恒等透传。
    2. 反向证明：把 ``_impl_*`` 换成抛异常桩后端点仍然通过——说明端点不直接调用实现体。
    3. 流式端点（``chat_completions`` stream=true / ``workspace_stream_chat``）返回
       ``StreamingResponse`` 且为适配层返回的同一对象，未被 async generator 二次包装。
    4. 路由表：Phase 1 的 11 条路径与端点函数名不变，且无 ``_impl_*`` 被注册成路由。
"""

import ast
import inspect
from pathlib import Path
from typing import Any, Dict, List, Tuple
from unittest.mock import AsyncMock

import pytest
from fastapi.responses import StreamingResponse

import backend.api.routers.anythingllm as anythingllm_router
from backend.api.services.anythingllm_service import AnythingLLMService

_ROUTER_PATH = Path(anythingllm_router.__file__).resolve()
_API_KEY = "Bearer test-token"

# 契约/实现体的 12 个名字（= 11 个路由端点 + verify_api_key 依赖）
_ENDPOINT_NAMES: Tuple[str, ...] = (
    "verify_api_key",
    "auth",
    "list_models",
    "chat_completions",
    "list_workspaces",
    "create_workspace",
    "get_workspace",
    "update_workspace",
    "delete_workspace",
    "workspace_chat",
    "workspace_stream_chat",
    "workspace_chats",
)

# Phase 1 路由表（方法, 路径）→ 端点函数名；路径与改造前逐字一致
_EXPECTED_ROUTES: Dict[Tuple[str, str], str] = {
    ("GET", "/v1/auth"): "auth",
    ("GET", "/v1/openai/models"): "list_models",
    ("POST", "/v1/openai/chat/completions"): "chat_completions",
    ("GET", "/v1/workspaces"): "list_workspaces",
    ("POST", "/v1/workspace/new"): "create_workspace",
    ("GET", "/v1/workspace/{slug}"): "get_workspace",
    ("POST", "/v1/workspace/{slug}/update"): "update_workspace",
    ("DELETE", "/v1/workspace/{slug}"): "delete_workspace",
    ("POST", "/v1/workspace/{slug}/chat"): "workspace_chat",
    ("POST", "/v1/workspace/{slug}/stream-chat"): "workspace_stream_chat",
    ("GET", "/v1/workspace/{slug}/chats"): "workspace_chats",
}


async def _empty_sse():
    """空 SSE 生成器（仅用于构造真实 StreamingResponse 对象）。"""
    yield "data: [DONE]\n\n"


def _fake_streaming_response() -> StreamingResponse:
    """构造与实现体同形状的 StreamingResponse（media_type 与 headers 一致）。"""
    return StreamingResponse(
        _empty_sse(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# --------------------------------------------------------------------------- #
# 用例表：endpoint 名 / service 方法 / endpoint 位置参数 / 期望 service 入参
# --------------------------------------------------------------------------- #
# 说明：endpoint 的最后一个位置参数恒为 authorization（Header 参数），便于直接调用。

_CASES: List[Dict[str, Any]] = [
    {
        "endpoint": "verify_api_key",
        "service_method": "verify_api_key",
        "args": (_API_KEY,),
        "expected_service_args": (_API_KEY,),
        "streaming": False,
    },
    {
        "endpoint": "auth",
        "service_method": "auth",
        "args": (None,),
        "expected_service_args": (),
        "streaming": False,
    },
    {
        "endpoint": "list_models",
        "service_method": "list_models",
        "args": (None,),
        "expected_service_args": (),
        "streaming": False,
    },
    {
        "endpoint": "chat_completions",
        "service_method": "chat_completions",
        "args": (
            anythingllm_router.OpenAIChatRequest(
                model="agent:a1",
                messages=[{"role": "user", "content": "hi"}],
                stream=True,
            ),
            None,
        ),
        "expected_service_args": (
            {
                "model": "agent:a1",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
                "temperature": None,
                "max_tokens": None,
            },
        ),
        "streaming": True,
    },
    {
        "endpoint": "list_workspaces",
        "service_method": "list_workspaces",
        "args": (None,),
        "expected_service_args": (),
        "streaming": False,
    },
    {
        "endpoint": "create_workspace",
        "service_method": "create_workspace",
        "args": (anythingllm_router.WorkspaceCreateRequest(name="新空间"), None),
        "expected_service_args": ({"name": "新空间"},),
        "streaming": False,
    },
    {
        "endpoint": "get_workspace",
        "service_method": "get_workspace",
        "args": ("agent-x", None),
        "expected_service_args": ("agent-x",),
        "streaming": False,
    },
    {
        "endpoint": "update_workspace",
        "service_method": "update_workspace",
        "args": (
            "agent-x",
            anythingllm_router.WorkspaceUpdateRequest(name="改名", settings={"temperature": 0.2}),
            None,
        ),
        "expected_service_args": ("agent-x", {"name": "改名", "settings": {"temperature": 0.2}}),
        "streaming": False,
    },
    {
        "endpoint": "delete_workspace",
        "service_method": "delete_workspace",
        "args": ("agent-x", None),
        "expected_service_args": ("agent-x",),
        "streaming": False,
    },
    {
        "endpoint": "workspace_chat",
        "service_method": "workspace_chat",
        "args": ("agent-x", anythingllm_router.WorkspaceChatRequest(message="你好"), None),
        "expected_service_args": (
            "agent-x",
            {
                "message": "你好",
                "mode": "chat",
                "sessionId": None,
                "attachments": None,
                "reset": False,
            },
        ),
        "streaming": False,
    },
    {
        "endpoint": "workspace_stream_chat",
        "service_method": "workspace_stream_chat",
        "args": ("agent-x", anythingllm_router.WorkspaceChatRequest(message="流式你好"), None),
        "expected_service_args": (
            "agent-x",
            {
                "message": "流式你好",
                "mode": "chat",
                "sessionId": None,
                "attachments": None,
                "reset": False,
            },
        ),
        "streaming": True,
    },
    {
        "endpoint": "workspace_chats",
        "service_method": "workspace_chats",
        "args": ("agent-x", None),
        "expected_service_args": ("agent-x",),
        "streaming": False,
    },
]

_CASE_IDS = [case["endpoint"] for case in _CASES]


# --------------------------------------------------------------------------- #
# 1 + 2. 端点 → 适配层（且不直接调用 _impl_*）
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("case", _CASES, ids=_CASE_IDS)
async def test_endpoint_delegates_to_service_and_skips_impl(monkeypatch, case: Dict[str, Any]):
    """端点只调用适配层：入参规整正确、返回值恒等透传，且不直接触达 ``_impl_*``。"""
    expected_return = (
        _fake_streaming_response() if case["streaming"] else {"route": case["service_method"]}
    )
    service_fake = AsyncMock(return_value=expected_return)
    # 若端点直接调用实现体，会命中该桩并抛 AssertionError（递归迹象）
    impl_stub = AsyncMock(
        side_effect=AssertionError("端点不得直接调用 _impl_*，必须经 AnythingLLMService 委托")
    )
    monkeypatch.setattr(AnythingLLMService, case["service_method"], service_fake)
    monkeypatch.setattr(anythingllm_router, f"_impl_{case['service_method']}", impl_stub)

    endpoint = getattr(anythingllm_router, case["endpoint"])
    result = await endpoint(*case["args"])

    assert result is expected_return
    service_fake.assert_awaited_once_with(*case["expected_service_args"])
    impl_stub.assert_not_awaited()


# --------------------------------------------------------------------------- #
# 3. 流式端点：StreamingResponse 原样返回，不二次包装
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "case",
    [case for case in _CASES if case["streaming"]],
    ids=[case["endpoint"] for case in _CASES if case["streaming"]],
)
async def test_streaming_endpoints_return_streaming_response_unwrapped(
    monkeypatch, case: Dict[str, Any]
):
    """流式端点返回的必须是适配层那个 StreamingResponse 本体，类型与 headers 不变。"""
    response = _fake_streaming_response()
    monkeypatch.setattr(AnythingLLMService, case["service_method"], AsyncMock(return_value=response))

    endpoint = getattr(anythingllm_router, case["endpoint"])
    result = await endpoint(*case["args"])

    assert isinstance(result, StreamingResponse)
    assert result is response
    assert result.media_type == "text/event-stream"
    assert result.headers["cache-control"] == "no-cache"
    assert result.headers["x-accel-buffering"] == "no"


# --------------------------------------------------------------------------- #
# 4. 结构与路由表：端点仍为薄封装，路径不变，_impl_* 未注册成路由
# --------------------------------------------------------------------------- #


def test_every_endpoint_has_impl_counterpart_with_same_parameters():
    """12 个端点都有同名 ``_impl_*`` 实现体，且参数列表（含 Header/请求模型）完全一致。"""
    for name in _ENDPOINT_NAMES:
        thin = getattr(anythingllm_router, name)
        impl = getattr(anythingllm_router, f"_impl_{name}", None)

        assert impl is not None, f"缺少实现体 _impl_{name}"
        assert inspect.iscoroutinefunction(thin)
        assert inspect.iscoroutinefunction(impl)
        assert list(inspect.signature(thin).parameters) == list(inspect.signature(impl).parameters)


def _endpoint_ast(name: str) -> ast.AsyncFunctionDef:
    """解析路由模块，返回指定端点函数的 AST 节点。"""
    tree = ast.parse(_ROUTER_PATH.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.AsyncFunctionDef) and node.name == name:
            return node
    raise AssertionError(f"{_ROUTER_PATH} 中未找到异步函数 {name}")


@pytest.mark.parametrize("case", _CASES, ids=_CASE_IDS)
def test_endpoint_body_is_thin_wrapper(case: Dict[str, Any]):
    """端点函数体只包含「构造/调用适配层」：不调用 ``_impl_*``、不调用同模块 verify_api_key。"""
    node = _endpoint_ast(case["endpoint"])
    called = {ast.unparse(call.func) for call in ast.walk(node) if isinstance(call, ast.Call)}

    assert not {name for name in called if name.startswith("_impl_")}
    assert "verify_api_key" not in called
    assert f"AnythingLLMService().{case['service_method']}" in called


def test_router_paths_and_handler_names_unchanged():
    """Phase 1 的 11 条路由逐条保留，且 handler 仍是薄封装（无 ``_impl_*`` 被注册）。"""
    actual: Dict[Tuple[str, str], str] = {}
    for route in anythingllm_router.router.routes:
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None) or set()
        endpoint = getattr(route, "endpoint", None)
        if not path or not endpoint:
            continue
        for method in methods:
            actual[(method, path)] = getattr(endpoint, "__name__", "")

    for key, expected_name in _EXPECTED_ROUTES.items():
        assert actual.get(key) == expected_name, f"路由 {key} 的 handler 变为 {actual.get(key)!r}"

    registered = set(actual.values())
    # 本模块另含 Phase 2 的 7 个 Document 端点（不在本次改造范围内），故只断言包含关系
    assert set(_EXPECTED_ROUTES.values()) <= registered
    assert not {name for name in registered if name.startswith("_impl_")}
