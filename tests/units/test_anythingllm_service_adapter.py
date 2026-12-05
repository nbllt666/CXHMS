"""AnythingLLMService 适配层契约测试。

契约唯一来源：``public/interface_stub/anythingllm_service.pyi``。覆盖三类断言，
全部使用 AST 比对与 ``AsyncMock``，不联网、不读取真实配置、不触碰真实 agents/会话数据：

1. 签名一致性：12 个方法的参数名列表、默认值个数、返回注解、``is_async`` 与存根逐项一致；
   适配层模块级导入只允许 ``__future__`` / ``typing``，且每个方法体内延迟导入路由模块。
2. 纯透传委托：6 个无请求体的方法（auth / list_models / list_workspaces /
   get_workspace / delete_workspace / workspace_chats）断言入参与返回值透传。
3. 请求体适配：5 个 ``Dict[str, Any]`` 请求体方法断言先构造路由层 Pydantic 模型再委托，
   默认值来自模型而非适配层复制；另验证 ``verify_api_key`` 透传 authorization、
   路由异常原样上抛。

E2-A4 起适配层的委托目标为路由模块的 ``_impl_*`` 实现体（不再调用同名 endpoint，
否则 endpoint → service → endpoint 递归），因此本测试以 ``_impl_<name>`` 作为
monkeypatch 目标。

约束：不修改 router、public/、.trae/。
"""

import ast
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import AsyncMock

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_STUB_PATH = _PROJECT_ROOT / "public" / "interface_stub" / "anythingllm_service.pyi"
_ADAPTER_PATH = _PROJECT_ROOT / "backend" / "api" / "services" / "anythingllm_service.py"

# 契约声明的 12 个方法（= 路由 11 个端点 + verify_api_key 依赖）
_EXPECTED_METHODS = {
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
}

# 契约 Dict[str, Any] 请求体 → 路由层 Pydantic 模型类名（唯一真相仍在路由模块）
_DICT_REQUEST_MODELS = {
    "chat_completions": "OpenAIChatRequest",
    "create_workspace": "WorkspaceCreateRequest",
    "update_workspace": "WorkspaceUpdateRequest",
    "workspace_chat": "WorkspaceChatRequest",
    "workspace_stream_chat": "WorkspaceChatRequest",
}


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
        "n_defaults": len(args.defaults),
        "returns": ast.unparse(node.returns) if node.returns is not None else None,
        "is_async": isinstance(node, ast.AsyncFunctionDef),
    }


_STUB_METHODS = _class_methods(_STUB_PATH, "AnythingLLMService")
_ADAPTER_METHODS = _class_methods(_ADAPTER_PATH, "AnythingLLMService")


# --------------------------------------------------------------------------- #
# 1. 签名一致性（契约唯一来源 = .pyi）
# --------------------------------------------------------------------------- #


def test_stub_and_adapter_expose_same_method_set():
    """12 个契约方法在两侧完全一致，不多不少（契约即全集）。"""
    assert set(_STUB_METHODS) == _EXPECTED_METHODS
    assert set(_ADAPTER_METHODS) == _EXPECTED_METHODS


@pytest.mark.parametrize("method_name", sorted(_EXPECTED_METHODS))
def test_signature_matches_stub(method_name: str):
    """参数名/顺序/默认值个数/返回注解/is_async 与 .pyi 逐项一致。"""
    stub = _signature(_STUB_METHODS[method_name])
    impl = _signature(_ADAPTER_METHODS[method_name])

    assert impl["is_async"] is stub["is_async"] is True
    assert impl["params"] == stub["params"]
    assert impl["n_defaults"] == stub["n_defaults"]
    assert impl["returns"] == stub["returns"]


def test_adapter_module_level_imports_only_typing():
    """模块级只依赖 typing 与 fastapi.responses（后者用于真实返回注解，不参与循环导入）。"""
    tree = ast.parse(_ADAPTER_PATH.read_text(encoding="utf-8"))
    module_names: List[str] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            module_names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module_names.append(node.module or "")
    assert set(module_names) <= {"typing", "fastapi.responses"}


@pytest.mark.parametrize("method_name", sorted(_EXPECTED_METHODS))
def test_method_body_imports_router_lazily(method_name: str):
    """每个方法体内延迟导入路由模块，避免 api → services → api 循环导入。"""
    node = _ADAPTER_METHODS[method_name]
    lazy_imports = [
        n
        for n in ast.walk(node)
        if isinstance(n, ast.ImportFrom) and n.module == "backend.api.routers"
    ]
    assert lazy_imports, f"{method_name} 缺少方法体内的路由延迟导入"
    assert [alias.name for alias in lazy_imports[0].names] == ["anythingllm"]


# --------------------------------------------------------------------------- #
# 2. 纯透传委托（6 个无请求体方法 + verify_api_key）
# --------------------------------------------------------------------------- #


_PASSTHROUGH_CASES = [
    ("auth", ()),
    ("list_models", ()),
    ("list_workspaces", ()),
    ("get_workspace", ("agent-x",)),
    ("delete_workspace", ("agent-x",)),
    ("workspace_chats", ("agent-x",)),
]


@pytest.mark.parametrize(("method_name", "service_args"), _PASSTHROUGH_CASES)
async def test_passthrough_methods_delegate_and_return_router_payload(
    monkeypatch, method_name: str, service_args: tuple
):
    """入参原样透传（authorization 显式为 None），返回值按同一对象透传。"""
    import backend.api.routers.anythingllm as anythingllm_router

    from backend.api.services.anythingllm_service import AnythingLLMService

    expected = {"workspaces": [{"id": "default", "slug": "default"}], "route": method_name}
    fake = AsyncMock(return_value=expected)
    monkeypatch.setattr(anythingllm_router, f"_impl_{method_name}", fake)

    result = await getattr(AnythingLLMService(), method_name)(*service_args)

    assert result is expected
    fake.assert_awaited_once_with(*service_args, authorization=None)


async def test_verify_api_key_passes_authorization_through(monkeypatch):
    """verify_api_key 是唯一带 authorization 的契约方法，原样透传（含默认 None）。"""
    import backend.api.routers.anythingllm as anythingllm_router

    from backend.api.services.anythingllm_service import AnythingLLMService

    fake = AsyncMock(return_value=None)
    monkeypatch.setattr(anythingllm_router, "_impl_verify_api_key", fake)

    service = AnythingLLMService()
    assert await service.verify_api_key("Bearer token-1") is None
    fake.assert_awaited_once_with("Bearer token-1")

    await service.verify_api_key()
    fake.assert_awaited_with(None)


# --------------------------------------------------------------------------- #
# 3. 请求体适配（Dict → Pydantic 模型）
# --------------------------------------------------------------------------- #


_DICT_REQUEST_CASES = [
    (
        "chat_completions",
        (),
        {"model": "agent:a1", "messages": [{"role": "user", "content": "hi"}], "stream": False},
        {"model": "agent:a1", "stream": False, "temperature": None, "max_tokens": None},
    ),
    ("create_workspace", (), {"name": "新空间"}, {"name": "新空间"}),
    (
        "update_workspace",
        ("agent-x",),
        {"name": "改名", "settings": {"temperature": 0.2}},
        {"name": "改名", "settings": {"temperature": 0.2}},
    ),
    (
        "workspace_chat",
        ("agent-x",),
        {"message": "你好", "mode": "query", "sessionId": "s-1"},
        {"message": "你好", "mode": "query", "sessionId": "s-1", "reset": False},
    ),
    (
        "workspace_stream_chat",
        ("agent-x",),
        {"message": "你好"},
        {"message": "你好", "mode": "chat", "sessionId": None, "reset": False},
    ),
]


@pytest.mark.parametrize(
    ("method_name", "service_args", "request_body", "expected_fields"), _DICT_REQUEST_CASES
)
async def test_dict_request_methods_build_pydantic_model(
    monkeypatch,
    method_name: str,
    service_args: tuple,
    request_body: Dict[str, Any],
    expected_fields: Dict[str, Any],
):
    """先构造路由层对应请求模型再委托；未提供字段由模型默认值补齐。"""
    import backend.api.routers.anythingllm as anythingllm_router

    from backend.api.services.anythingllm_service import AnythingLLMService

    model_cls = getattr(anythingllm_router, _DICT_REQUEST_MODELS[method_name])
    expected = {"id": "x", "route": method_name}
    fake = AsyncMock(return_value=expected)
    monkeypatch.setattr(anythingllm_router, f"_impl_{method_name}", fake)

    result = await getattr(AnythingLLMService(), method_name)(*service_args, request_body)

    assert result is expected
    awaited_args, awaited_kwargs = fake.await_args
    assert awaited_args[: len(service_args)] == service_args
    payload = awaited_args[len(service_args)]
    assert isinstance(payload, model_cls)
    for field_name, value in expected_fields.items():
        assert getattr(payload, field_name) == value
    assert awaited_kwargs == {"authorization": None}


async def test_router_http_exception_propagates_unchanged(monkeypatch):
    """路由抛出的 HTTPException 原样上抛，适配层不做类型转换、不吞掉。"""
    from fastapi import HTTPException

    import backend.api.routers.anythingllm as anythingllm_router

    from backend.api.services.anythingllm_service import AnythingLLMService

    fake = AsyncMock(side_effect=HTTPException(status_code=404, detail="Workspace 'nope' 不存在"))
    monkeypatch.setattr(anythingllm_router, "_impl_get_workspace", fake)

    with pytest.raises(HTTPException) as exc_info:
        await AnythingLLMService().get_workspace("nope")

    assert exc_info.value.status_code == 404
    fake.assert_awaited_once_with("nope", authorization=None)


async def test_missing_required_field_raises_validation_error(monkeypatch):
    """请求体缺必填字段时由 Pydantic 校验报错，且不会调用到路由 handler。"""
    from pydantic import ValidationError

    import backend.api.routers.anythingllm as anythingllm_router

    from backend.api.services.anythingllm_service import AnythingLLMService

    fake = AsyncMock(return_value={"workspace": {}})
    monkeypatch.setattr(anythingllm_router, "_impl_create_workspace", fake)

    with pytest.raises(ValidationError):
        await AnythingLLMService().create_workspace({})

    fake.assert_not_awaited()
