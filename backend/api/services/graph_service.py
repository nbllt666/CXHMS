"""GraphService 接口契约适配层（E2 裁决 A）。

契约真相源：`public/interface_stub/graph_service.pyi`（@version 1.0.0）。
实现真相源：`backend/api/routers/graph.py` 的 async handler。

本类只做三件事，不复刻任何图算法：

1. **签名对齐**——参数名 / 顺序 / 默认值 / 返回注解 / async 属性逐字与 .pyi 一致；
2. **参数规整**——把契约的扁平参数折叠为 router 需要的 Pydantic 请求模型
   （如 ``NodeCreateRequest(**request)``），并按 agent_id 取到对应图库实例；
3. **委托**——把调用转交给 ``backend/api/routers/graph.py`` 的同名 handler，
   异常一律向上抛，不做吞没。

设计约束（来自任务裁决与 rules）：
    - 延迟导入 router，避免 ``api → services → api`` 的模块级循环导入；
    - 不引入 ``fastapi.Query``：路由层的 ``Query("default")`` 默认值在这里按普通
      默认值传入（``agent_id="default"``）；
    - 不走 FastAPI 依赖注入，直接调用 ``_get_graph_database(agent_id)`` 取得实例；
    - 契约的 ``agent_id`` 为权威作用域：请求体内若也带 ``agent_id``，以方法参数为准，
      避免「图实例作用域」与「写入行 agent_id 列」不一致（A6 类跨 agent 污染）。
"""

from typing import Any, Dict, List, Optional


def _as_dict(value: Any) -> Any:
    """把 router 返回的模型对象折叠为 dict（契约声明返回 Dict）。

    Args:
        value: router handler 的返回值，可能是 None / dict / GraphNode / GraphEdge

    Returns:
        None 原样返回；dict 原样返回；带 ``to_dict`` 的对象取其 dict；
        带 ``model_dump`` 的 Pydantic v2 对象取其 dump；其余原样返回。
    """
    if value is None or isinstance(value, dict):
        return value
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return to_dict()
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        return model_dump()
    return value


def _ok(result: Any) -> bool:
    """把 router 的删除响应折叠为契约声明的 ``bool``。

    router 的删除 handler 返回 ``{"status": "ok", ...}``（失败即抛异常，删除为幂等），
    因此 status 为 ok 即视为成功。

    Args:
        result: router handler 的返回值

    Returns:
        是否成功（bool）
    """
    if isinstance(result, dict):
        return result.get("status") == "ok"
    return bool(result)


class GraphService:
    """图数据库服务接口（GraphService 契约的适配实现）。

    提供节点/边的 CRUD、遍历、语义搜索与最短路径查询能力，按 agent_id 隔离图空间。
    每个方法均委托 ``backend/api/routers/graph.py`` 的同名 handler 执行。
    """

    # ------------------------------------------------------------------ #
    # 节点 CRUD
    # ------------------------------------------------------------------ #

    async def create_node(self, request: Dict[str, Any], agent_id: str = "default") -> Dict[str, Any]:
        """创建图节点，返回 GraphNode dict。

        委托：``routers.graph.create_node``（请求体折叠为 NodeCreateRequest）。

        Args:
            request: 节点字段（type / properties / text_content）
            agent_id: 图空间隔离标识

        Returns:
            创建后的节点 dict

        Raises:
            HTTPException: 图库初始化失败（500）等路由层异常
            DatabaseError: 持久化失败
            ValidationError: type 为空
        """
        from backend.api.routers import graph as graph_router

        graph = graph_router._get_graph_database(agent_id)
        payload = dict(request)
        # 契约 agent_id 为权威作用域，覆盖请求体内可能存在的 agent_id
        payload["agent_id"] = agent_id
        model = graph_router.NodeCreateRequest(**payload)
        result = await graph_router.create_node(model, graph=graph)
        return _as_dict(result)

    async def get_node(self, node_id: str, agent_id: str = "default") -> Optional[Dict[str, Any]]:
        """获取节点，返回 GraphNode dict。

        委托：``routers.graph.get_node``。

        Args:
            node_id: 节点 ID
            agent_id: 图空间隔离标识

        Returns:
            节点 dict

        Raises:
            HTTPException: 节点不存在（404）或图库初始化失败（500）
            DatabaseError: 查询失败

        Note:
            契约声明「不存在返回 None」，而 router 以 404 表达；本适配层按任务要求
            「异常继续向上抛」不做吞没，该语义偏差已登记为缺口。
        """
        from backend.api.routers import graph as graph_router

        graph = graph_router._get_graph_database(agent_id)
        result = await graph_router.get_node(node_id, agent_id=agent_id, graph=graph)
        return _as_dict(result)

    async def update_node(
        self, node_id: str, request: Dict[str, Any], agent_id: str = "default"
    ) -> Optional[Dict[str, Any]]:
        """更新节点，返回更新后节点 dict。

        委托：``routers.graph.update_node``（请求体折叠为 NodeUpdateRequest）。

        Args:
            node_id: 节点 ID
            request: 待更新字段（type / properties / text_content）
            agent_id: 图空间隔离标识

        Returns:
            更新后的节点 dict

        Raises:
            HTTPException: 节点不存在（404）或图库初始化失败（500）
            DatabaseError: 更新失败
        """
        from backend.api.routers import graph as graph_router

        graph = graph_router._get_graph_database(agent_id)
        model = graph_router.NodeUpdateRequest(**request)
        result = await graph_router.update_node(node_id, model, agent_id=agent_id, graph=graph)
        return _as_dict(result)

    async def delete_node(
        self, node_id: str, cascade: bool = True, agent_id: str = "default"
    ) -> bool:
        """删除节点，cascade=True 时连带删除关联边。

        委托：``routers.graph.delete_node``，其 ``{"status": "ok"}`` 响应折叠为 True。

        Args:
            node_id: 节点 ID
            cascade: 是否连带删除关联边
            agent_id: 图空间隔离标识

        Returns:
            是否成功

        Raises:
            HTTPException: 图库初始化失败（500）
            DatabaseError: 删除失败
        """
        from backend.api.routers import graph as graph_router

        graph = graph_router._get_graph_database(agent_id)
        result = await graph_router.delete_node(
            node_id, cascade=cascade, agent_id=agent_id, graph=graph
        )
        return _ok(result)

    # ------------------------------------------------------------------ #
    # 边 CRUD
    # ------------------------------------------------------------------ #

    async def create_edge(self, request: Dict[str, Any], agent_id: str = "default") -> Dict[str, Any]:
        """创建图边（关系），返回 GraphEdge dict。

        委托：``routers.graph.create_edge``（请求体折叠为 EdgeCreateRequest）。

        Args:
            request: 边字段（source_id / target_id / relation_type / properties / text_content）
            agent_id: 图空间隔离标识

        Returns:
            创建后的边 dict

        Raises:
            HTTPException: source_id/target_id 不存在（400）或图库初始化失败（500）
            DatabaseError: 持久化失败
        """
        from backend.api.routers import graph as graph_router

        graph = graph_router._get_graph_database(agent_id)
        payload = dict(request)
        # 契约 agent_id 为权威作用域，覆盖请求体内可能存在的 agent_id
        payload["agent_id"] = agent_id
        model = graph_router.EdgeCreateRequest(**payload)
        result = await graph_router.create_edge(model, graph=graph)
        return _as_dict(result)

    async def get_edge(self, edge_id: str, agent_id: str = "default") -> Optional[Dict[str, Any]]:
        """获取边，返回 GraphEdge dict。

        委托：``routers.graph.get_edge``。

        Args:
            edge_id: 边 ID
            agent_id: 图空间隔离标识

        Returns:
            边 dict

        Raises:
            HTTPException: 边不存在（404）或图库初始化失败（500）
        """
        from backend.api.routers import graph as graph_router

        graph = graph_router._get_graph_database(agent_id)
        result = await graph_router.get_edge(edge_id, agent_id=agent_id, graph=graph)
        return _as_dict(result)

    async def update_edge(
        self, edge_id: str, request: Dict[str, Any], agent_id: str = "default"
    ) -> Optional[Dict[str, Any]]:
        """更新边，返回更新后边 dict。

        委托：``routers.graph.update_edge``（请求体折叠为 EdgeUpdateRequest）。

        Args:
            edge_id: 边 ID
            request: 待更新字段（relation_type / properties / text_content）
            agent_id: 图空间隔离标识

        Returns:
            更新后的边 dict

        Raises:
            HTTPException: 边不存在（404）或图库初始化失败（500）
        """
        from backend.api.routers import graph as graph_router

        graph = graph_router._get_graph_database(agent_id)
        model = graph_router.EdgeUpdateRequest(**request)
        result = await graph_router.update_edge(edge_id, model, agent_id=agent_id, graph=graph)
        return _as_dict(result)

    async def delete_edge(self, edge_id: str, agent_id: str = "default") -> bool:
        """删除边。

        委托：``routers.graph.delete_edge``，其 ``{"status": "ok"}`` 响应折叠为 True。

        Args:
            edge_id: 边 ID
            agent_id: 图空间隔离标识

        Returns:
            是否成功

        Raises:
            HTTPException: 图库初始化失败（500）
        """
        from backend.api.routers import graph as graph_router

        graph = graph_router._get_graph_database(agent_id)
        result = await graph_router.delete_edge(edge_id, agent_id=agent_id, graph=graph)
        return _ok(result)

    # ------------------------------------------------------------------ #
    # 遍历与查询
    # ------------------------------------------------------------------ #

    async def traverse_bfs(
        self,
        start_id: str,
        max_depth: int = 10,
        node_type_filter: Optional[str] = None,
        agent_id: str = "default",
    ) -> Dict[str, Any]:
        """广度优先遍历。

        委托：``routers.graph.traverse_bfs``（参数折叠为 TraversalBFSRequest）。

        Args:
            start_id: 起点节点 ID
            max_depth: 最大遍历深度
            node_type_filter: 节点类型过滤
            agent_id: 图空间隔离标识

        Returns:
            router 返回的遍历结果 dict（当前为 ``{start_id, nodes}``）

        Raises:
            HTTPException: 起点不存在或图库初始化失败
            DatabaseError: 查询失败
        """
        from backend.api.routers import graph as graph_router

        graph = graph_router._get_graph_database(agent_id)
        model = graph_router.TraversalBFSRequest(
            start_id=start_id,
            max_depth=max_depth,
            node_type_filter=node_type_filter,
            agent_id=agent_id,
        )
        return await graph_router.traverse_bfs(model, graph=graph)

    async def traverse_dfs(
        self,
        start_id: str,
        max_depth: int = 10,
        node_type_filter: Optional[str] = None,
        agent_id: str = "default",
    ) -> Dict[str, Any]:
        """深度优先遍历。

        委托：``routers.graph.traverse_dfs``（参数折叠为 TraversalDFSRequest）。

        Args:
            start_id: 起点节点 ID
            max_depth: 最大遍历深度
            node_type_filter: 节点类型过滤
            agent_id: 图空间隔离标识

        Returns:
            router 返回的遍历结果 dict（当前为 ``{start_id, nodes}``）

        Raises:
            HTTPException: 起点不存在或图库初始化失败
            DatabaseError: 查询失败
        """
        from backend.api.routers import graph as graph_router

        graph = graph_router._get_graph_database(agent_id)
        model = graph_router.TraversalDFSRequest(
            start_id=start_id,
            max_depth=max_depth,
            node_type_filter=node_type_filter,
            agent_id=agent_id,
        )
        return await graph_router.traverse_dfs(model, graph=graph)

    async def shortest_path(
        self, start_id: str, end_id: str, max_length: int = 10, agent_id: str = "default"
    ) -> Optional[Dict[str, Any]]:
        """最短路径查询，按 agent_id 隔离图空间。

        委托：``routers.graph.shortest_path``。

        Args:
            start_id: 起点节点 ID
            end_id: 终点节点 ID
            max_length: 最大路径长度
            agent_id: 图空间隔离标识

        Returns:
            ``{start_id, end_id, path, length, edges}``

        Raises:
            HTTPException: 路径不存在（404）或图库初始化失败（500）
            DatabaseError: 端点不存在或查询失败
        """
        from backend.api.routers import graph as graph_router

        graph = graph_router._get_graph_database(agent_id)
        return await graph_router.shortest_path(
            start_id,
            end_id,
            graph=graph,
            max_length=max_length,
            agent_id=agent_id,
        )

    async def semantic_search(
        self,
        query: str,
        node_type: Optional[str] = None,
        limit: int = 10,
        agent_id: str = "default",
    ) -> List[Dict[str, Any]]:
        """图节点语义搜索。

        委托：``routers.graph.semantic_search``（参数折叠为 SemanticSearchRequest），
        并取其 ``results`` 列表以匹配契约的 ``List[Dict[str, Any]]`` 返回注解。

        Args:
            query: 查询文本
            node_type: 节点类型过滤
            limit: 返回条数上限
            agent_id: 图空间隔离标识

        Returns:
            搜索结果列表（router 当前条目形如 ``{node_id, node_type, text_content, score}``）

        Raises:
            HTTPException: 图库初始化失败（500）
            VectorStoreError: 向量库未启用或查询失败
        """
        from backend.api.routers import graph as graph_router

        graph = graph_router._get_graph_database(agent_id)
        model = graph_router.SemanticSearchRequest(
            query=query,
            node_type=node_type,
            limit=limit,
            agent_id=agent_id,
        )
        result = await graph_router.semantic_search(model, graph=graph)
        if isinstance(result, dict):
            return result.get("results", [])
        return result
