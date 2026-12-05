"""ToolService 契约适配层单元测试。

覆盖两件事：
    1. 签名一致性——用 ast 解析 ``public/interface_stub/tool_service.pyi`` 与
       ``backend/api/services/tool_service.py``，断言方法名集合、参数名序列、
       默认值个数、async 属性逐项一致（rules-3 §二 接口契约）；
    2. 委托透传——monkeypatch 路由/注册表入口为 AsyncMock / MagicMock
       （E2-A4 起适配层委托路由内的 ``_impl_*`` 实现体，而非同名 endpoint，
       避免 endpoint → service → endpoint 的无限递归），
       断言调用参数规整与返回值透传，不执行任何真实工具、不联网。
"""

import ast
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytestmark = pytest.mark.unit

_PROJECT_ROOT = Path(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)
_STUB_PATH = _PROJECT_ROOT / "public" / "interface_stub" / "tool_service.pyi"
_IMPL_PATH = _PROJECT_ROOT / "backend" / "api" / "services" / "tool_service.py"

_CONTRACT_CLASS = "ToolService"


# --------------------------------------------------------------------------- #
# ast 解析工具
# --------------------------------------------------------------------------- #
def _parse_class_methods(path: Path, class_name: str) -> dict:
    """解析文件中的类，返回 {方法名: {args, n_defaults, is_async}}。

    Args:
        path: 待解析的 .pyi / .py 文件路径
        class_name: 目标类名

    Returns:
        方法签名信息字典；类缺失时抛 AssertionError
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef) or node.name != class_name:
            continue
        methods = {}
        for item in node.body:
            if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            methods[item.name] = {
                "args": [a.arg for a in item.args.args],
                "n_defaults": len(item.args.defaults),
                "is_async": isinstance(item, ast.AsyncFunctionDef),
            }
        return methods
    raise AssertionError(f"{path} 中未找到类 {class_name}")


@pytest.fixture(scope="module")
def stub_methods() -> dict:
    return _parse_class_methods(_STUB_PATH, _CONTRACT_CLASS)


@pytest.fixture(scope="module")
def impl_methods() -> dict:
    return _parse_class_methods(_IMPL_PATH, _CONTRACT_CLASS)


# --------------------------------------------------------------------------- #
# 1. 签名一致性
# --------------------------------------------------------------------------- #
class TestSignatureContract:
    """适配层签名必须与 .pyi 存根逐字一致。"""

    def test_stub_and_impl_files_exist(self):
        assert _STUB_PATH.exists(), f"契约存根缺失：{_STUB_PATH}"
        assert _IMPL_PATH.exists(), f"适配实现缺失：{_IMPL_PATH}"

    def test_method_name_sets_match(self, stub_methods, impl_methods):
        """方法名集合必须完全一致（不多不少）。"""
        assert set(impl_methods) == set(stub_methods), (
            f"方法名不一致：缺 {sorted(set(stub_methods) - set(impl_methods))}，"
            f"多 {sorted(set(impl_methods) - set(stub_methods))}"
        )

    def test_parameter_names_match(self, stub_methods, impl_methods):
        """参数名与顺序必须与存根一致。"""
        mismatches = {
            name: (stub_methods[name]["args"], impl_methods[name]["args"])
            for name in stub_methods
            if stub_methods[name]["args"] != impl_methods[name]["args"]
        }
        assert not mismatches, f"参数名/顺序不一致：{mismatches}"

    def test_default_value_counts_match(self, stub_methods, impl_methods):
        """默认值个数必须一致（默认值位置由参数顺序保证）。"""
        mismatches = {
            name: (stub_methods[name]["n_defaults"], impl_methods[name]["n_defaults"])
            for name in stub_methods
            if stub_methods[name]["n_defaults"] != impl_methods[name]["n_defaults"]
        }
        assert not mismatches, f"默认值个数不一致（契约, 实现）：{mismatches}"

    def test_async_flags_match(self, stub_methods, impl_methods):
        """async 属性必须一致。"""
        mismatches = {
            name: (stub_methods[name]["is_async"], impl_methods[name]["is_async"])
            for name in stub_methods
            if stub_methods[name]["is_async"] != impl_methods[name]["is_async"]
        }
        assert not mismatches, f"async 属性不一致（契约, 实现）：{mismatches}"


# --------------------------------------------------------------------------- #
# 2. 委托透传
# --------------------------------------------------------------------------- #
@pytest.fixture
def service():
    from backend.api.services.tool_service import ToolService

    return ToolService()


def _patch_router(monkeypatch, **async_methods: AsyncMock) -> SimpleNamespace:
    """把适配层的路由入口替换为假路由对象（AsyncMock 方法）。"""
    from backend.api.services import tool_service

    router = SimpleNamespace(**async_methods)
    monkeypatch.setattr(tool_service, "_tools_router", lambda: router)
    return router


def _patch_registry(monkeypatch, registry: SimpleNamespace) -> SimpleNamespace:
    """把适配层的注册表入口替换为假注册表对象。"""
    from backend.api.services import tool_service

    monkeypatch.setattr(tool_service, "_tool_registry", lambda: registry)
    return registry


async def test_list_tools_passes_through_router(monkeypatch, service):
    """list_tools: 三参数原样透传，返回值即路由响应。"""
    expected = {"status": "success", "tools": {"demo": {}}, "statistics": {"total_tools": 1}}
    router = _patch_router(monkeypatch, _impl_list_tools=AsyncMock(return_value=expected))

    result = await service.list_tools(
        enabled_only=False, include_builtin=True, category="native"
    )

    router._impl_list_tools.assert_awaited_once_with(
        enabled_only=False, include_builtin=True, category="native"
    )
    assert result is expected


async def test_get_tool_stats_passes_through_router(monkeypatch, service):
    """get_tool_stats: 无参数调用，返回值原样透传。"""
    expected = {"status": "success", "statistics": {"total_tools": 3}}
    router = _patch_router(
        monkeypatch, _impl_get_tool_stats=AsyncMock(return_value=expected)
    )

    result = await service.get_tool_stats()

    router._impl_get_tool_stats.assert_awaited_once_with()
    assert result is expected


async def test_register_tool_builds_model_and_completes_tool_view(monkeypatch, service):
    """register_tool: 请求体规整为 Pydantic 模型，并从注册表补齐 tool 字段。"""
    from backend.api.routers.tools import ToolRegisterRequest

    fake_tool = MagicMock()
    fake_tool.to_dict.return_value = {"name": "demo", "enabled": True}
    registry = _patch_registry(
        monkeypatch, SimpleNamespace(get_tool=MagicMock(return_value=fake_tool))
    )
    router = _patch_router(
        monkeypatch,
        _impl_register_tool=AsyncMock(return_value={"status": "success", "message": "注册成功"}),
    )
    payload = {"name": "demo", "description": "演示工具", "parameters": {"type": "object"}}

    result = await service.register_tool(payload)

    sent = router._impl_register_tool.await_args.args[0]
    assert isinstance(sent, ToolRegisterRequest)
    assert sent.name == "demo"
    assert sent.parameters == {"type": "object"}
    registry.get_tool.assert_called_once_with("demo")
    assert result == {
        "status": "success",
        "message": "注册成功",
        "tool": {"name": "demo", "enabled": True},
    }


async def test_execute_tool_builds_model_and_normalizes_response(monkeypatch, service):
    """execute_tool: 请求体规整为 ToolCallRequest，注册表结构归一为契约形态。"""
    from backend.api.routers.tools import ToolCallRequest

    router = _patch_router(
        monkeypatch,
        _impl_execute_tool=AsyncMock(
            return_value={"success": True, "result": 42, "tool_name": "demo"}
        ),
    )

    result = await service.execute_tool("demo", {"value": 21})

    sent = router._impl_execute_tool.await_args.args[0]
    assert isinstance(sent, ToolCallRequest)
    assert sent.name == "demo"
    assert sent.arguments == {"value": 21}
    # 契约要求的三个键必须存在；实现体原键（success / tool_name 等）保留为超集
    assert result["status"] == "success"
    assert result["result"] == 42
    assert result["message"] == "工具 demo 调用成功"
    assert result["success"] is True
    assert result["tool_name"] == "demo"


async def test_update_tool_passes_through_router(monkeypatch, service):
    """update_tool: 请求体规整为 ToolUpdateRequest，返回值原样透传。"""
    from backend.api.routers.tools import ToolUpdateRequest

    expected = {"status": "success", "tool": {"name": "demo"}, "message": "更新成功"}
    router = _patch_router(
        monkeypatch, _impl_update_tool=AsyncMock(return_value=expected)
    )

    result = await service.update_tool("demo", {"enabled": False})

    sent = router._impl_update_tool.await_args.kwargs
    assert sent["name"] == "demo"
    assert isinstance(sent["request"], ToolUpdateRequest)
    assert sent["request"].enabled is False
    assert result is expected


async def test_delete_tool_passes_through_router(monkeypatch, service):
    """delete_tool: 名称透传，返回值原样透传。"""
    expected = {"status": "success", "message": "工具 demo 已删除"}
    router = _patch_router(monkeypatch, _impl_delete_tool=AsyncMock(return_value=expected))

    result = await service.delete_tool("demo")

    router._impl_delete_tool.assert_awaited_once_with(name="demo")
    assert result is expected


async def test_exception_from_delegate_propagates(monkeypatch, service):
    """委托异常必须向上抛出，适配层不得吞异常。"""
    from backend.core.exceptions import ToolError

    _patch_router(
        monkeypatch,
        _impl_delete_tool=AsyncMock(side_effect=ToolError("工具内置不可删除")),
    )

    with pytest.raises(ToolError):
        await service.delete_tool("builtin_demo")


@pytest.mark.parametrize(
    ("method_name", "call"),
    [
        ("execute_tool", lambda service: service.execute_tool("demo", {"v": 1})),
        ("update_tool", lambda service: service.update_tool("demo", {"enabled": False})),
        ("delete_tool", lambda service: service.delete_tool("demo")),
    ],
    ids=["execute_tool", "update_tool", "delete_tool"],
)
@pytest.mark.parametrize("status_code", [400, 404])
async def test_http_400_404_maps_to_tool_error(
    monkeypatch, service, method_name, call, status_code
):
    """E2-A3：路由 400/404 → 契约声明的 ToolError，并保留原始异常为 cause。"""
    from fastapi import HTTPException

    from backend.core.exceptions import ToolError

    error = HTTPException(status_code=status_code, detail="工具 demo 不存在")
    _patch_router(monkeypatch, **{f"_impl_{method_name}": AsyncMock(side_effect=error)})

    with pytest.raises(ToolError) as exc_info:
        await call(service)

    assert exc_info.value.error_code == "TOOL_ERROR"
    assert "工具 demo 不存在" in exc_info.value.message
    assert exc_info.value.__cause__ is error


@pytest.mark.parametrize(
    ("method_name", "call"),
    [
        ("execute_tool", lambda service: service.execute_tool("demo", {})),
        ("update_tool", lambda service: service.update_tool("demo", {"enabled": True})),
        ("delete_tool", lambda service: service.delete_tool("demo")),
    ],
    ids=["execute_tool", "update_tool", "delete_tool"],
)
async def test_http_500_stays_http_exception(monkeypatch, service, method_name, call):
    """500（服务端错误）不得伪装成 ToolError，原样上抛。"""
    from fastapi import HTTPException

    from backend.core.exceptions import ToolError

    error = HTTPException(status_code=500, detail="内部服务器错误")
    _patch_router(monkeypatch, **{f"_impl_{method_name}": AsyncMock(side_effect=error)})

    with pytest.raises(HTTPException) as exc_info:
        await call(service)

    assert exc_info.value is error
    assert not isinstance(exc_info.value, ToolError)
