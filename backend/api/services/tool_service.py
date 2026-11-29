"""ToolService 接口契约适配层。

契约真相源：``public/interface_stub/tool_service.pyi``（@version 1.0.0）。
本模块只做「参数规整 + 委托」，不复刻业务逻辑：

- 签名（参数名 / 顺序 / 默认值 / 返回值注解 / 是否 async）与存根逐字一致；
- 业务实现仍在原位置（``backend/core/tools/registry.py`` 与
  ``backend/api/routers/tools.py``），本层通过延迟导入调用，避免
  ``api → services → api`` 的模块级循环导入；
- 委托异常一律向上抛出，本层不做 try/except 吞异常。

委托分工：
- ``list_tools`` / ``execute_tool`` / ``update_tool`` / ``delete_tool`` /
  ``get_tool_stats`` → 路由层：路由已实现「内置工具合并、type 兼容字段、
  统计补充字段」等契约响应的组装，核心层不具备这些组合能力；
- ``register_tool`` → 路由层注册（保留 type→category 兼容映射），并从核心层
  只读补齐契约声明的 ``tool`` 视图字段。
"""

from typing import Any, Dict, Optional

__all__ = ["ToolService"]


def _tools_router():
    """延迟导入工具路由模块（调用期导入，规避循环依赖）。"""
    from backend.api.routers import tools as tools_router

    return tools_router


def _tool_registry():
    """延迟导入全局工具注册表单例（调用期导入，规避循环依赖）。"""
    from backend.core.tools.registry import tool_registry

    return tool_registry


class ToolService:
    """工具服务接口（适配层实现）。

    提供工具注册、列举、调用与更新的委托能力。
    工具数据必须符合 public/schema/tool.json。
    """

    async def list_tools(
        self,
        enabled_only: bool = True,
        include_builtin: bool = False,
        category: Optional[str] = None,
    ) -> Dict[str, Any]:
        """列举工具，返回 {status, tools, statistics}。

        委托路由 ``tools.list_tools``：路由负责合并内置工具（内置工具不写入
        注册表但必须可见）、补 type/status 兼容字段并附加统计，
        响应形态与契约声明一致，原样透传。

        Raises:
            ToolError: 注册表查询失败
        """
        return await _tools_router().list_tools(
            enabled_only=enabled_only,
            include_builtin=include_builtin,
            category=category,
        )

    async def register_tool(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """注册工具，返回 {status, tool, message}。

        请求体先规整为路由的 ``ToolRegisterRequest`` 再委托路由注册，
        以复用 type→category 兼容映射；路由响应不含 ``tool`` 字段，
        故从核心层只读补齐契约声明的工具视图。

        Raises:
            ValidationError: 名称非法或参数 schema 无效
            ToolError: 注册失败
        """
        from backend.api.routers.tools import ToolRegisterRequest

        payload = ToolRegisterRequest(**request)
        result = await _tools_router().register_tool(payload)

        tool = _tool_registry().get_tool(payload.name)
        if tool is not None:
            result = {**result, "tool": tool.to_dict()}
        return result

    async def execute_tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """调用工具，返回 {status, result, message}。

        委托路由 ``tools.execute_tool``：路由已按聊天链路一致的分支处理
        内置工具（走 BuiltinTools）与注册表工具（走异步调用，避免阻塞事件循环）。
        路由返回注册表结构 {success, result, tool_name}，此处归一为契约声明形态。

        Raises:
            ToolError: 工具不存在或执行失败
            ValidationError: 参数不匹配工具 schema
        """
        from backend.api.routers.tools import ToolCallRequest

        payload = ToolCallRequest(name=name, arguments=arguments)
        raw = await _tools_router().execute_tool(payload)

        if raw.get("success", True):
            return {
                "status": "success",
                "result": raw.get("result"),
                "message": f"工具 {name} 调用成功",
            }
        return {
            "status": "error",
            "result": raw.get("result"),
            "message": str(raw.get("error", "调用失败")),
        }

    async def update_tool(self, name: str, request: Dict[str, Any]) -> Dict[str, Any]:
        """更新工具配置（启用/禁用/描述等）。

        请求体先规整为路由的 ``ToolUpdateRequest``（全字段可选，仅更新提供项）
        再委托路由，路由响应 {status, tool, message} 即契约形态，原样透传。

        Raises:
            ToolError: 工具不存在
        """
        from backend.api.routers.tools import ToolUpdateRequest

        payload = ToolUpdateRequest(**request)
        return await _tools_router().update_tool(name=name, request=payload)

    async def delete_tool(self, name: str) -> Dict[str, Any]:
        """注销工具。内置工具不可删除。

        委托路由 ``tools.delete_tool``：路由直接操作注册表，内置工具不写入
        注册表，因此删除内置工具会以 404 拒绝，语义与契约一致。

        Raises:
            ToolError: 工具不存在或为内置工具
        """
        return await _tools_router().delete_tool(name=name)

    async def get_tool_stats(self) -> Dict[str, Any]:
        """返回工具调用统计。

        委托路由 ``tools.get_tool_stats``：路由在注册表统计基础上补充
        active_tools / mcp_tools / native_tools 等前端字段并包裹 status，
        响应原样透传。
        """
        return await _tools_router().get_tool_stats()
