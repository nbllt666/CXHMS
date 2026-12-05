"""ToolService 接口契约适配层。

契约真相源：``public/interface_stub/tool_service.pyi``（@version 1.0.0）。
本模块只做「参数规整 + 委托」，不复刻业务逻辑：

- 签名（参数名 / 顺序 / 默认值 / 返回值注解 / 是否 async）与存根逐字一致；
- 业务实现仍在原位置（``backend/core/tools/registry.py`` 与
  ``backend/api/routers/tools.py``），本层通过延迟导入调用，避免
  ``api → services → api`` 的模块级循环导入；
- 委托异常按契约收敛（E2-A3）：``execute_tool`` / ``update_tool`` / ``delete_tool``
  捕获路由的 ``HTTPException(400 / 404)`` 并转换为契约声明的 ``ToolError``；
  其它状态码（500 等）原样上抛，不伪装成「工具不可用」的业务错误。

委托分工（E2-A4 起委托路由内的 ``_impl_*`` 实现体，而非同名 endpoint——
endpoint 已改为调用本层，回调 endpoint 会形成无限递归；调用链为
``HTTP → endpoint(薄封装) → ToolService → _impl_*``）：

- ``list_tools`` / ``execute_tool`` / ``update_tool`` / ``delete_tool`` /
  ``get_tool_stats`` → 路由实现体：路由已实现「内置工具合并、type 兼容字段、
  统计补充字段」等契约响应的组装，核心层不具备这些组合能力；
- ``register_tool`` → 路由实现体注册（保留 type→category 兼容映射），并从核心层
  只读补齐契约声明的 ``tool`` 视图字段。
"""

from typing import Any, Dict, Optional

from fastapi import HTTPException

from backend.core.exceptions import ToolError

__all__ = ["ToolService"]

# 契约 ToolError 覆盖的路由状态码：400 = 参数/业务校验失败，404 = 工具不存在
_TOOL_ERROR_STATUS_CODES = (400, 404)


def _raise_tool_error(exc: HTTPException) -> None:
    """把路由的 ``HTTPException(400/404)`` 转换为契约声明的 ``ToolError``。

    Args:
        exc: 路由抛出的 HTTP 异常

    Raises:
        ToolError: 当且仅当 ``exc.status_code`` 属于 400/404
        HTTPException: 其它状态码（如 500 服务端错误）原样上抛
    """
    if exc.status_code in _TOOL_ERROR_STATUS_CODES:
        raise ToolError(str(exc.detail)) from exc
    raise exc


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

        委托路由实现体 ``tools._impl_list_tools``：路由负责合并内置工具（内置工具不写入
        注册表但必须可见）、补 type/status 兼容字段并附加统计，
        响应形态与契约声明一致，原样透传。

        Raises:
            ToolError: 注册表查询失败
        """
        return await _tools_router()._impl_list_tools(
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
        result = await _tools_router()._impl_register_tool(payload)

        tool = _tool_registry().get_tool(payload.name)
        if tool is not None:
            result = {**result, "tool": tool.to_dict()}
        return result

    async def execute_tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """调用工具，返回 {status, result, message}。

        委托路由实现体 ``tools._impl_execute_tool``：路由已按聊天链路一致的分支处理
        内置工具（走 BuiltinTools）与注册表工具（走异步调用，避免阻塞事件循环）。
        路由返回注册表结构 {success, result, tool_name}，此处归一为契约声明形态。

        Raises:
            ToolError: 工具不存在（404）或执行失败（400）
            ValidationError: 参数不匹配工具 schema
        """
        from backend.api.routers.tools import ToolCallRequest

        payload = ToolCallRequest(name=name, arguments=arguments)
        try:
            raw = await _tools_router()._impl_execute_tool(payload)
        except HTTPException as exc:
            _raise_tool_error(exc)

        if raw.get("success", True):
            return {
                # 保留实现体原键（内置工具可能含 expression/formatted 等专属字段），
                # 避免路由收口后丢失既有字段；契约要求的三个键覆盖写入
                **raw,
                "status": "success",
                "result": raw.get("result"),
                "message": f"工具 {name} 调用成功",
            }
        return {
            **raw,
            "status": "error",
            "result": raw.get("result"),
            "message": str(raw.get("error", "调用失败")),
        }

    async def update_tool(self, name: str, request: Dict[str, Any]) -> Dict[str, Any]:
        """更新工具配置（启用/禁用/描述等）。

        请求体先规整为路由的 ``ToolUpdateRequest``（全字段可选，仅更新提供项）
        再委托路由，路由响应 {status, tool, message} 即契约形态，原样透传。

        Raises:
            ToolError: 工具不存在（404）或更新参数非法（400）
        """
        from backend.api.routers.tools import ToolUpdateRequest

        payload = ToolUpdateRequest(**request)
        try:
            return await _tools_router()._impl_update_tool(name=name, request=payload)
        except HTTPException as exc:
            _raise_tool_error(exc)

    async def delete_tool(self, name: str) -> Dict[str, Any]:
        """注销工具。内置工具不可删除。

        委托路由实现体 ``tools._impl_delete_tool``：路由直接操作注册表，内置工具不写入
        注册表，因此删除内置工具会以 404 拒绝，语义与契约一致。

        Raises:
            ToolError: 工具不存在（404）或为内置工具（400）
        """
        try:
            return await _tools_router()._impl_delete_tool(name=name)
        except HTTPException as exc:
            _raise_tool_error(exc)

    async def get_tool_stats(self) -> Dict[str, Any]:
        """返回工具调用统计。

        委托路由实现体 ``tools._impl_get_tool_stats``：路由在注册表统计基础上补充
        active_tools / mcp_tools / native_tools 等前端字段并包裹 status，
        响应原样透传。
        """
        return await _tools_router()._impl_get_tool_stats()
