"""E2-A4 第一切片：agents / tools 路由薄封装委托适配层。

改造前：``AgentService`` / ``ToolService`` 直接调用路由的同名 endpoint 函数。
改造后调用链固定为 ``HTTP → endpoint(薄封装) → Service → _impl_* → 业务 helper``，
本测试锁定这三件事：

    1. endpoint 确实调用了适配层（monkeypatch 适配层方法为 ``AsyncMock``）；
    2. endpoint 返回体形状与原对外契约一致（``{status, agents, total}`` /
       ``{status, tools, statistics}`` / ``{status, message}`` 等）；
    3. endpoint 不再直接调用 ``_impl_*``（把 ``_impl_*`` 换成抛异常桩，若被调用即失败）。

另外锁定异常映射：``AgentNotFoundError`` → ``HTTPException(404)``；
``ToolError`` → 按原始 cause 还原 400/404（不得把 500 级行为变成 200，也不得把
404 折叠成 400）。

约束：全程 mock 适配层，不读写真实 ``data/agents.json``，不触发任何真实工具。
"""

from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from backend.api.routers import agents as agents_router
from backend.api.routers import tools as tools_router
from backend.api.services.agent_service import AgentService
from backend.api.services.tool_service import ToolService

pytestmark = pytest.mark.unit

# 两个路由中由 E2-A4 收口的实现体（若 endpoint 直接调用它们，说明收口被回退）
_AGENT_IMPL_NAMES = [
    "_impl_list_agents",
    "_impl_get_agent",
    "_impl_create_agent",
    "_impl_update_agent",
    "_impl_delete_agent",
    "_impl_get_default_agent",
]

_TOOL_IMPL_NAMES = [
    "_impl_list_tools",
    "_impl_register_tool",
    "_impl_execute_tool",
    "_impl_update_tool",
    "_impl_delete_tool",
    "_impl_get_tool_stats",
]


def _forbid_impl(monkeypatch, module, impl_names) -> None:
    """把路由模块的实现体替换为抛异常桩。

    证明 endpoint 的调用链已切断对 ``_impl_*`` 的直接调用——若 endpoint 仍直接
    调用实现体，本测试会以 AssertionError 失败，而不是悄悄通过。

    Args:
        monkeypatch: pytest monkeypatch fixture
        module: 路由模块（``agents`` / ``tools``）
        impl_names: 需要被替换的实现体函数名列表
    """

    def _forbidden(*args, **kwargs):
        raise AssertionError("endpoint 不得直接调用 _impl_*，必须经适配层委托")

    for name in impl_names:
        assert hasattr(module, name), f"{module.__name__} 缺少实现体 {name}"
        monkeypatch.setattr(module, name, _forbidden)


def _tool_error_with_cause(status_code: int, detail: str):
    """构造与 ``ToolService`` 一致形态的 ToolError（保留原始 HTTPException 为 cause）。

    Args:
        status_code: 原始路由状态码（400 / 404）
        detail: 原始 detail 文本

    Returns:
        ToolError: ``__cause__`` 为对应的 ``HTTPException``
    """
    from backend.core.exceptions import ToolError

    cause = HTTPException(status_code=status_code, detail=detail)
    try:
        try:
            raise cause
        except HTTPException as exc:
            raise ToolError(str(exc.detail)) from exc
    except ToolError as exc:
        return exc


# --------------------------------------------------------------------------- #
# 一、agents 路由
# --------------------------------------------------------------------------- #
class TestAgentsRouterDelegates:
    """agents 的 6 个 endpoint 均委托 AgentService，响应体形状不变。"""

    async def test_list_agents(self, monkeypatch):
        payload = [{"id": "default"}, {"id": "agent-1"}]
        mock = AsyncMock(return_value=payload)
        monkeypatch.setattr(AgentService, "list_agents", mock)
        _forbid_impl(monkeypatch, agents_router, _AGENT_IMPL_NAMES)

        result = await agents_router.list_agents()

        mock.assert_awaited_once_with()
        assert result == {"status": "success", "agents": payload, "total": 2}

    async def test_get_agent(self, monkeypatch):
        payload = {"status": "success", "agent": {"id": "agent-abc"}}
        mock = AsyncMock(return_value=payload)
        monkeypatch.setattr(AgentService, "get_agent", mock)
        _forbid_impl(monkeypatch, agents_router, _AGENT_IMPL_NAMES)

        result = await agents_router.get_agent("agent-abc")

        mock.assert_awaited_once_with("agent-abc")
        assert result == payload

    async def test_create_agent(self, monkeypatch):
        payload = {"status": "success", "agent": {"id": "agent-1"}, "message": "Agent 创建成功"}
        mock = AsyncMock(return_value=payload)
        monkeypatch.setattr(AgentService, "create_agent", mock)
        _forbid_impl(monkeypatch, agents_router, _AGENT_IMPL_NAMES)

        request = agents_router.AgentCreateRequest(name="薄封装助手")
        result = await agents_router.create_agent(request)

        mock.assert_awaited_once()
        sent = mock.await_args.args[0]
        assert sent["name"] == "薄封装助手", "应以字典形态把请求体交给适配层"
        assert result == payload

    async def test_update_agent_keeps_partial_semantics(self, monkeypatch):
        payload = {"status": "success", "agent": {"id": "agent-abc"}, "message": "Agent 更新成功"}
        mock = AsyncMock(return_value=payload)
        monkeypatch.setattr(AgentService, "update_agent", mock)
        _forbid_impl(monkeypatch, agents_router, _AGENT_IMPL_NAMES)

        request = agents_router.AgentUpdateRequest(name="新名字")
        result = await agents_router.update_agent("agent-abc", request)

        mock.assert_awaited_once_with("agent-abc", {"name": "新名字"})
        assert result == payload

    async def test_delete_agent(self, monkeypatch):
        payload = {"status": "success", "message": "Agent 'agent-abc' 已删除"}
        mock = AsyncMock(return_value=payload)
        monkeypatch.setattr(AgentService, "delete_agent", mock)
        _forbid_impl(monkeypatch, agents_router, _AGENT_IMPL_NAMES)

        result = await agents_router.delete_agent("agent-abc")

        mock.assert_awaited_once_with("agent-abc")
        assert result == payload

    async def test_get_default_agent(self, monkeypatch):
        payload = {"status": "success", "agent": {"id": "default"}}
        mock = AsyncMock(return_value=payload)
        monkeypatch.setattr(AgentService, "get_default_agent", mock)
        _forbid_impl(monkeypatch, agents_router, _AGENT_IMPL_NAMES)

        result = await agents_router.get_default_agent()

        mock.assert_awaited_once_with()
        assert result == payload

    async def test_agent_not_found_maps_to_404(self, monkeypatch):
        """AgentNotFoundError → HTTPException(404)，detail 与改造前一致。"""
        from backend.core.exceptions import AgentNotFoundError

        monkeypatch.setattr(
            AgentService, "get_agent", AsyncMock(side_effect=AgentNotFoundError("agent-x"))
        )
        _forbid_impl(monkeypatch, agents_router, _AGENT_IMPL_NAMES)

        with pytest.raises(HTTPException) as exc_info:
            await agents_router.get_agent("agent-x")

        assert exc_info.value.status_code == 404
        assert exc_info.value.detail == "Agent 'agent-x' 不存在"

    @pytest.mark.parametrize("status_code", [400, 500])
    async def test_http_exception_status_is_preserved(self, monkeypatch, status_code):
        """400（校验）/500（服务端）不被改写，原样上抛。"""
        error = HTTPException(status_code=status_code, detail="原状态码")
        monkeypatch.setattr(
            AgentService, "delete_agent", AsyncMock(side_effect=error)
        )
        _forbid_impl(monkeypatch, agents_router, _AGENT_IMPL_NAMES)

        with pytest.raises(HTTPException) as exc_info:
            await agents_router.delete_agent("agent-x")

        assert exc_info.value is error
        assert exc_info.value.status_code == status_code


# --------------------------------------------------------------------------- #
# 二、tools 路由
# --------------------------------------------------------------------------- #
class TestToolsRouterDelegates:
    """tools 的 6 个 endpoint 均委托 ToolService，响应体形状不变。"""

    async def test_list_tools(self, monkeypatch):
        payload = {
            "status": "success",
            "tools": {"demo": {"name": "demo"}},
            "statistics": {"total_tools": 1},
        }
        mock = AsyncMock(return_value=payload)
        monkeypatch.setattr(ToolService, "list_tools", mock)
        _forbid_impl(monkeypatch, tools_router, _TOOL_IMPL_NAMES)

        result = await tools_router.list_tools(
            enabled_only=False, include_builtin=True, category="native"
        )

        mock.assert_awaited_once_with(
            enabled_only=False, include_builtin=True, category="native"
        )
        assert result == payload
        assert set(result) == {"status", "tools", "statistics"}

    async def test_register_tool_keeps_status_and_message(self, monkeypatch):
        payload = {"status": "success", "message": "工具 demo 注册成功"}
        mock = AsyncMock(return_value=payload)
        monkeypatch.setattr(ToolService, "register_tool", mock)
        _forbid_impl(monkeypatch, tools_router, _TOOL_IMPL_NAMES)

        request = tools_router.ToolRegisterRequest(
            name="demo", description="演示", parameters={"type": "object"}
        )
        result = await tools_router.register_tool(request)

        mock.assert_awaited_once()
        sent = mock.await_args.args[0]
        assert sent["name"] == "demo", "应以字典形态把请求体交给适配层"
        assert result == payload

    async def test_execute_tool_keeps_registry_body(self, monkeypatch):
        """POST /tools/call 仍返回注册表结构 {success, result, tool_name}。"""
        mock = AsyncMock(
            return_value={"status": "success", "result": 42, "message": "工具 demo 调用成功"}
        )
        monkeypatch.setattr(ToolService, "execute_tool", mock)
        _forbid_impl(monkeypatch, tools_router, _TOOL_IMPL_NAMES)

        request = tools_router.ToolCallRequest(name="demo", arguments={"value": 21})
        result = await tools_router.execute_tool(request)

        mock.assert_awaited_once_with("demo", {"value": 21})
        # 端点返回注册表三键 + Service 层的契约键（超集），不丢实现体原键
        assert result["success"] is True
        assert result["result"] == 42
        assert result["tool_name"] == "demo"

    async def test_execute_tool_failure_raises_400(self, monkeypatch):
        """适配层返回 status=error 时，端点仍以 400 拒绝（与改造前一致）。"""
        mock = AsyncMock(
            return_value={"status": "error", "result": None, "message": "工具 demo 已禁用"}
        )
        monkeypatch.setattr(ToolService, "execute_tool", mock)
        _forbid_impl(monkeypatch, tools_router, _TOOL_IMPL_NAMES)

        request = tools_router.ToolCallRequest(name="demo", arguments={})
        with pytest.raises(HTTPException) as exc_info:
            await tools_router.execute_tool(request)

        assert exc_info.value.status_code == 400
        assert exc_info.value.detail == "工具 demo 已禁用"

    async def test_update_tool(self, monkeypatch):
        payload = {
            "status": "success",
            "tool": {"name": "demo"},
            "message": "工具 demo 更新成功",
        }
        mock = AsyncMock(return_value=payload)
        monkeypatch.setattr(ToolService, "update_tool", mock)
        _forbid_impl(monkeypatch, tools_router, _TOOL_IMPL_NAMES)

        request = tools_router.ToolUpdateRequest(enabled=False)
        result = await tools_router.update_tool("demo", request)

        mock.assert_awaited_once_with("demo", {"enabled": False})
        assert result == payload

    async def test_delete_tool(self, monkeypatch):
        payload = {"status": "success", "message": "工具 demo 已删除"}
        mock = AsyncMock(return_value=payload)
        monkeypatch.setattr(ToolService, "delete_tool", mock)
        _forbid_impl(monkeypatch, tools_router, _TOOL_IMPL_NAMES)

        result = await tools_router.delete_tool("demo")

        mock.assert_awaited_once_with("demo")
        assert result == payload

    async def test_get_tool_stats(self, monkeypatch):
        payload = {"status": "success", "statistics": {"total_tools": 3}}
        mock = AsyncMock(return_value=payload)
        monkeypatch.setattr(ToolService, "get_tool_stats", mock)
        _forbid_impl(monkeypatch, tools_router, _TOOL_IMPL_NAMES)

        result = await tools_router.get_tool_stats()

        mock.assert_awaited_once_with()
        assert result == payload

    @pytest.mark.parametrize("status_code", [400, 404])
    async def test_tool_error_restores_original_status(self, monkeypatch, status_code):
        """ToolError 按 cause 还原原始状态码（404 不得折叠成 400）。"""
        error = _tool_error_with_cause(status_code, "工具 demo 不存在")
        monkeypatch.setattr(
            ToolService, "delete_tool", AsyncMock(side_effect=error)
        )
        _forbid_impl(monkeypatch, tools_router, _TOOL_IMPL_NAMES)

        with pytest.raises(HTTPException) as exc_info:
            await tools_router.delete_tool("demo")

        assert exc_info.value.status_code == status_code
        assert exc_info.value.detail == "工具 demo 不存在"

    async def test_tool_error_without_cause_defaults_to_400(self, monkeypatch):
        """无 cause 的 ToolError 按原路由 ToolError 分支记为 400。"""
        from backend.core.exceptions import ToolError

        monkeypatch.setattr(
            ToolService, "list_tools", AsyncMock(side_effect=ToolError("注册表不可用"))
        )
        _forbid_impl(monkeypatch, tools_router, _TOOL_IMPL_NAMES)

        with pytest.raises(HTTPException) as exc_info:
            await tools_router.list_tools()

        assert exc_info.value.status_code == 400
        assert exc_info.value.detail == "注册表不可用"


# --------------------------------------------------------------------------- #
# 三、调用链无递归（endpoint → service → _impl → 业务 helper）
# --------------------------------------------------------------------------- #
class TestNoRecursion:
    """真实调用链端到端不递归：mock 掉 _impl_* 后，endpoint 经适配层命中它。"""

    async def test_agent_chain_reaches_impl_once(self, monkeypatch):
        impl = AsyncMock(return_value={"status": "success", "agents": [{"id": "a"}]})
        monkeypatch.setattr(agents_router, "_impl_list_agents", impl)

        result = await agents_router.list_agents()

        impl.assert_awaited_once_with()
        assert result == {"status": "success", "agents": [{"id": "a"}], "total": 1}

    async def test_tool_chain_reaches_impl_once(self, monkeypatch):
        impl = AsyncMock(
            return_value={"status": "success", "tools": {}, "statistics": {"total_tools": 0}}
        )
        monkeypatch.setattr(tools_router, "_impl_list_tools", impl)

        result = await tools_router.list_tools()

        impl.assert_awaited_once_with(
            enabled_only=True, include_builtin=False, category=None
        )
        assert result == {
            "status": "success",
            "tools": {},
            "statistics": {"total_tools": 0},
        }
