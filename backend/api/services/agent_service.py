"""AgentService 契约适配层实现。

契约唯一来源：``public/interface_stub/agent_service.pyi``（@version 1.0.0）。

设计约束（对应 E2 裁决 A）：
    - 本层只做「参数规整 + 委托」，不复刻任何业务逻辑；真正的读写仍在
      ``backend/api/routers/agents.py`` 的 ``_impl_*`` 实现体中
      （持久化于 ``data/agents.json``）。
    - 所有委托目标均**延迟导入**（方法体内 ``from backend.api.routers import agents``），
      避免 ``api → services → api`` 的模块级循环导入。
    - 委托目标是 ``_impl_*`` 而非同名 endpoint（E2-A4）：endpoint 已改为调用本层，
      若本层再回调 endpoint 会形成无限递归。
    - 异常语义按契约收敛（E2-A3）：路由的 ``HTTPException(404)``（``agent_id`` 不存在）
      映射为契约声明的 ``AgentNotFoundError``；``HTTPException(400)``（校验类，如名称重复、
      删除默认 Agent）及其它状态码原样上抛，不做类型转换、不兜底吞掉。
    - 返回形状按契约归一（E2-A1）：``list_agents`` 契约声明 ``List[Dict]``，而路由返回
      ``{status, agents, total}``；本层取内层 ``agents`` 列表。其它形状（非 dict、
      dict 无 ``agents``、``agents`` 不是 list）原样透传，不臆造数据。
    - 其余方法的返回 dict 原样透传，不重构返回体。

委托映射（E2-A4 起委托路由内的 ``_impl_*`` 实现体，避免 endpoint → service →
endpoint 的无限递归；调用链为 ``HTTP → endpoint(薄封装) → AgentService → _impl_*``）：
    list_agents       → agents._impl_list_agents()
    get_agent         → agents._impl_get_agent(agent_id)
    create_agent      → agents._impl_create_agent(AgentCreateRequest(**request))
    update_agent      → agents._impl_update_agent(agent_id, AgentUpdateRequest(**request))
    delete_agent      → agents._impl_delete_agent(agent_id)
    get_default_agent → agents._impl_get_default_agent()
"""

from typing import Any, Dict, List

from fastapi import HTTPException

from backend.core.exceptions import AgentNotFoundError


def _unwrap_agent_list(result: Any) -> Any:
    """把路由的列表响应归一为契约声明的 ``List[Dict]``（E2-A1）。

    路由 ``agents.list_agents`` 返回 ``{status, agents, total}``，而契约
    ``agent_service.pyi`` 声明返回 ``List[Dict[str, Any]]``。本函数仅做形状折叠：

    Args:
        result: 路由 handler 的返回值

    Returns:
        - dict 且 ``agents`` 为 list → 该 list（契约形状）；
        - 其它形状（非 dict / 缺 ``agents`` / ``agents`` 非 list）→ 原样返回，
          不臆造空列表，避免把「形状不认识」伪装成「没有 Agent」。
    """
    if isinstance(result, dict):
        agents = result.get("agents")
        if isinstance(agents, list):
            return agents
    return result


def _raise_agent_not_found(exc: HTTPException, agent_id: str) -> None:
    """把路由的 ``HTTPException(404)`` 转换为契约声明的 ``AgentNotFoundError``。

    Args:
        exc: 路由抛出的 HTTP 异常
        agent_id: 契约入参中的 Agent 标识（用于异常 details）

    Raises:
        AgentNotFoundError: 当且仅当 ``exc.status_code == 404``
        HTTPException: 其它状态码原样上抛（400 为校验类，500 为服务端错误）
    """
    if exc.status_code == 404:
        raise AgentNotFoundError(agent_id) from exc
    raise exc


class AgentService:
    """Agent 服务接口适配实现。

    提供 Agent 配置的 CRUD 与查询能力，行为与 ``backend/api/routers/agents.py``
    的同名路由函数逐一对齐。Agent 数据必须符合 ``public/schema/agent.json``。
    """

    async def list_agents(self) -> List[Dict[str, Any]]:
        """列出全部 Agent 配置。

        Returns:
            list: 路由返回体 ``{status, agents, total}`` 中的内层 ``agents`` 列表
                （契约声明 ``List[Dict[str, Any]]``）；形状不可识别时原样返回路由响应。

        Raises:
            HTTPException: 路由内部失败（500）
            RuntimeError: agents.json 读取失败（fail-fast，防止覆盖丢失）
        """
        from backend.api.routers import agents as agents_router

        return _unwrap_agent_list(await agents_router._impl_list_agents())

    async def get_agent(self, agent_id: str) -> Dict[str, Any]:
        """获取单个 Agent 配置。

        Args:
            agent_id: Agent 唯一标识。

        Returns:
            dict: 路由返回的 ``{status, agent}`` 原样透传。

        Raises:
            AgentNotFoundError: agent_id 不存在（路由 404 映射）
            HTTPException: 读取失败（500）等其它状态码
        """
        from backend.api.routers import agents as agents_router

        try:
            return await agents_router._impl_get_agent(agent_id)
        except HTTPException as exc:
            _raise_agent_not_found(exc, agent_id)

    async def create_agent(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """创建 Agent，返回 {status, agent, message}。

        Args:
            request: 创建请求的字典形态，本层转换为路由所需的
                ``AgentCreateRequest`` 后委托；字段缺失时由 Pydantic 默认值补齐。

        Returns:
            dict: 路由返回的 ``{status, agent, message}`` 原样透传。

        Raises:
            HTTPException: 名称重复（400）或持久化失败（500）
            ValidationError: request 字段类型非法（Pydantic 校验失败）
        """
        from backend.api.routers import agents as agents_router

        payload = agents_router.AgentCreateRequest(**request)
        return await agents_router._impl_create_agent(payload)

    async def update_agent(self, agent_id: str, request: Dict[str, Any]) -> Dict[str, Any]:
        """更新 Agent 配置，返回 {status, agent, message}。

        Args:
            agent_id: Agent 唯一标识。
            request: 更新请求的字典形态，本层转换为路由所需的
                ``AgentUpdateRequest`` 后委托；未出现的键保持未设置状态，
                以维持路由 ``exclude_unset=True`` 的局部更新语义。

        Returns:
            dict: 路由返回的 ``{status, agent, message}`` 原样透传。

        Raises:
            AgentNotFoundError: agent_id 不存在（路由 404 映射）
            HTTPException: 字段非法（400）或持久化失败（500）
            ValidationError: request 字段类型非法（Pydantic 校验失败）
        """
        from backend.api.routers import agents as agents_router

        payload = agents_router.AgentUpdateRequest(**request)
        try:
            return await agents_router._impl_update_agent(agent_id, payload)
        except HTTPException as exc:
            _raise_agent_not_found(exc, agent_id)

    async def delete_agent(self, agent_id: str) -> Dict[str, Any]:
        """删除 Agent。默认 Agent 不可删除。

        Args:
            agent_id: Agent 唯一标识。

        Returns:
            dict: 路由返回的 ``{status, message}`` 原样透传。

        Raises:
            AgentNotFoundError: agent_id 不存在（路由 404 映射）
            HTTPException: 试图删除默认 Agent（400）或清理/持久化失败（500）
        """
        from backend.api.routers import agents as agents_router

        try:
            return await agents_router._impl_delete_agent(agent_id)
        except HTTPException as exc:
            _raise_agent_not_found(exc, agent_id)

    async def get_default_agent(self) -> Dict[str, Any]:
        """获取默认 Agent 配置。

        Returns:
            dict: 路由返回的 ``{status, agent}`` 原样透传。

        Raises:
            HTTPException: 无默认 Agent（404）或读取失败（500）
        """
        from backend.api.routers import agents as agents_router

        return await agents_router._impl_get_default_agent()
