"""AgentService 契约适配层实现。

契约唯一来源：``public/interface_stub/agent_service.pyi``（@version 1.0.0）。

设计约束（对应 E2 裁决 A）：
    - 本层只做「参数规整 + 委托」，不复刻任何业务逻辑；真正的读写仍在
      ``backend/api/routers/agents.py``（持久化于 ``data/agents.json``）。
    - 所有委托目标均**延迟导入**（方法体内 ``from backend.api.routers import agents``），
      避免 ``api → services → api`` 的模块级循环导入。
    - 异常语义保持：路由抛出的 ``HTTPException`` / ``RuntimeError`` /
      Pydantic ``ValidationError`` 原样向上抛出，本层不做类型转换，也不兜底吞掉。
    - 路由返回 dict 时直接透传，不重构返回体（与契约注解的解耦以契约注解为准）。

委托映射：
    list_agents       → agents.list_agents()
    get_agent         → agents.get_agent(agent_id)
    create_agent      → agents.create_agent(AgentCreateRequest(**request))
    update_agent      → agents.update_agent(agent_id, AgentUpdateRequest(**request))
    delete_agent      → agents.delete_agent(agent_id)
    get_default_agent → agents.get_default_agent()
"""

from typing import Any, Dict, List


class AgentService:
    """Agent 服务接口适配实现。

    提供 Agent 配置的 CRUD 与查询能力，行为与 ``backend/api/routers/agents.py``
    的同名路由函数逐一对齐。Agent 数据必须符合 ``public/schema/agent.json``。
    """

    async def list_agents(self) -> List[Dict[str, Any]]:
        """列出全部 Agent 配置。

        Returns:
            dict: 路由返回的 ``{status, agents, total}`` 原样透传。

        Raises:
            HTTPException: 路由内部失败（500）
            RuntimeError: agents.json 读取失败（fail-fast，防止覆盖丢失）
        """
        from backend.api.routers import agents as agents_router

        return await agents_router.list_agents()

    async def get_agent(self, agent_id: str) -> Dict[str, Any]:
        """获取单个 Agent 配置。

        Args:
            agent_id: Agent 唯一标识。

        Returns:
            dict: 路由返回的 ``{status, agent}`` 原样透传。

        Raises:
            HTTPException: agent_id 不存在（404）或读取失败（500）
        """
        from backend.api.routers import agents as agents_router

        return await agents_router.get_agent(agent_id)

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
        return await agents_router.create_agent(payload)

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
            HTTPException: agent_id 不存在（404）或持久化失败（500）
            ValidationError: request 字段类型非法（Pydantic 校验失败）
        """
        from backend.api.routers import agents as agents_router

        payload = agents_router.AgentUpdateRequest(**request)
        return await agents_router.update_agent(agent_id, payload)

    async def delete_agent(self, agent_id: str) -> Dict[str, Any]:
        """删除 Agent。默认 Agent 不可删除。

        Args:
            agent_id: Agent 唯一标识。

        Returns:
            dict: 路由返回的 ``{status, message}`` 原样透传。

        Raises:
            HTTPException: agent_id 不存在（404）、试图删除默认 Agent（400）
                或清理/持久化失败（500）
        """
        from backend.api.routers import agents as agents_router

        return await agents_router.delete_agent(agent_id)

    async def get_default_agent(self) -> Dict[str, Any]:
        """获取默认 Agent 配置。

        Returns:
            dict: 路由返回的 ``{status, agent}`` 原样透传。

        Raises:
            HTTPException: 无默认 Agent（404）或读取失败（500）
        """
        from backend.api.routers import agents as agents_router

        return await agents_router.get_default_agent()
