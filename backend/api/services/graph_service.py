"""GraphService 接口契约适配层（E2 裁决 A）。

契约真相源：`public/interface_stub/graph_service.pyi`（@version 1.0.0）。
实现真相源：`backend/api/routers/graph.py` 的 `_impl_*` 实现体。

本类只做四件事，不复刻任何图算法：

1. **签名对齐**——参数名 / 顺序 / 默认值 / 返回注解 / async 属性逐字与 .pyi 一致；
2. **参数规整**——把契约的扁平参数折叠为 router 需要的 Pydantic 请求模型
   （如 ``NodeCreateRequest(**request)``），并按 agent_id 取到对应图库实例；
3. **委托**——把调用转交给 ``backend/api/routers/graph.py`` 的 ``_impl_*`` 实现体
   （异常按契约语义收敛，见下）；
4. **形状与语义归一**（E2-A2）——见下。

E2-A4 委托目标说明：路由 endpoint 已改为「薄封装 → 本层」，若本层再回调同名
endpoint 会形成 ``endpoint → service → endpoint`` 的无限递归。故委托目标一律为
路由内的 ``_impl_*`` 实现体，调用链为
``HTTP → endpoint(薄封装) → GraphService → _impl_*``。

委托映射（E2-A4）：
    create_node      → graph._impl_create_node(NodeCreateRequest(**request), graph=...)
    get_node         → graph._impl_get_node(node_id, agent_id=..., graph=...)
    update_node      → graph._impl_update_node(node_id, NodeUpdateRequest(**request), ...)
    delete_node      → graph._impl_delete_node(node_id, cascade=..., agent_id=..., graph=...)
    create_edge      → graph._impl_create_edge(EdgeCreateRequest(**request), graph=...)
    get_edge         → graph._impl_get_edge(edge_id, agent_id=..., graph=...)
    update_edge      → graph._impl_update_edge(edge_id, EdgeUpdateRequest(**request), ...)
    delete_edge      → graph._impl_delete_edge(edge_id, agent_id=..., graph=...)
    shortest_path    → graph._impl_shortest_path(start_id, end_id, max_length=..., ...)
    semantic_search  → graph._impl_semantic_search(SemanticSearchRequest(...), graph=...)
    traverse_bfs     → graph._impl_traverse_bfs(TraversalBFSRequest(...), graph=...)
                       （取 nodes 后在核心层补 edges / visited_count）
    traverse_dfs     → graph._impl_traverse_dfs(TraversalDFSRequest(...), graph=...)（同上）

E2-A2 语义归一规则：

- **不存在 → None**：契约对 ``get_node`` / ``get_edge`` / ``update_node`` /
  ``update_edge`` / ``shortest_path`` 声明「不存在/不可达返回 None」，而路由以
  ``HTTPException(404)`` 表达。本层把**仅 404** 折叠为 None，其它状态码原样上抛
  （500 等仍代表真实故障，不得伪装成「不存在」）。
- **遍历返回 ``{nodes, edges, visited_count}``**：契约形状比路由多 ``edges`` 与
  ``visited_count``。本层先经 ``_impl_traverse_*`` 取真实节点（路由实现体只返回节点），
  再用「节点 id 集合」在**同一 agent 的图库**中查边，只保留两端都在集合内的边。
  不构造、不推断任何不存在的边。
- **语义搜索结果 ``[{node, score}]``**：路由实现体返回 ``{query, results: [{node_id, ...}]}``，
  本层把每条结果包装为 ``{node: 原条目, score: 原条目.score}``，原条目字段不丢失。

设计约束（来自任务裁决与 rules）：
    - 延迟导入 router，避免 ``api → services → api`` 的模块级循环导入；
    - 不引入 ``fastapi``（``Query`` / ``HTTPException`` 都不引入）：路由层的
      ``Query("default")`` 默认值在这里按普通默认值传入（``agent_id="default"``），
      404 判定改用 ``status_code`` 鸭子类型（见 ``_is_not_found``）；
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


def _is_not_found(exc: BaseException) -> bool:
    """判定异常是否为「不存在」语义（``HTTPException(status_code=404)``）。

    本模块**不得导入 fastapi**（既有契约测试用 AST 断言禁止任何 fastapi 导入），
    故用鸭子类型判定：FastAPI 的 ``HTTPException`` 暴露 ``status_code`` 属性。
    仅 404 视为「不存在/不可达」，其它状态码（如 500）不得折叠成 None。

    Args:
        exc: 委托链路抛出的异常

    Returns:
        是否为 404 语义异常
    """
    return getattr(exc, "status_code", None) == 404


def _node_id(item: Any) -> Optional[str]:
    """从节点 dict（或带 ``id`` 属性的对象）中取出节点 id。

    Args:
        item: ``_as_dict`` 之后已折叠为 dict 的节点

    Returns:
        节点 id 字符串；无法取出时返回 None
    """
    if isinstance(item, dict):
        value = item.get("id")
        if value is None:
            value = item.get("node_id")
        return str(value) if value is not None else None
    value = getattr(item, "id", None)
    return str(value) if value is not None else None


def _collect_internal_edges(graph: Any, node_ids: set, agent_id: str) -> List[Dict[str, Any]]:
    """在同一 agent 的图库中收集「两端都在遍历结果内」的边。

    核心层 ``bfs_traverse`` / ``dfs_traverse`` 只返回节点，不返回边。为避免凭空造边，
    这里按节点 id 集合向图库的 ``edges`` 管理器查询真实边，并做两道过滤：

    1. **只查**集合内节点的出边（``edges.get_outgoing``）；
    2. **只留**两端都在集合内的边（指向集合外的边不属于本次遍历子图）。

    Args:
        graph: 图数据库实例（``GraphDatabase``）
        node_ids: 本次遍历命中的节点 id 集合
        agent_id: 图空间隔离标识（与遍历保持同一作用域）

    Returns:
        边 dict 列表（去重、顺序稳定）；查询能力缺失时返回空列表
    """
    if not node_ids:
        return []

    edges_manager = getattr(graph, "edges", None)
    get_outgoing = getattr(edges_manager, "get_outgoing", None)
    if not callable(get_outgoing):
        return []

    collected: List[Dict[str, Any]] = []
    seen: set = set()
    for node_id in sorted(node_ids):
        for edge in get_outgoing(node_id, agent_id=agent_id) or []:
            edge_dict = _as_dict(edge)
            if not isinstance(edge_dict, dict):
                continue
            source_id = edge_dict.get("source_id")
            target_id = edge_dict.get("target_id")
            if source_id not in node_ids or target_id not in node_ids:
                continue
            key = edge_dict.get("id")
            if key is None:
                key = (source_id, target_id, edge_dict.get("relation_type"))
            if key in seen:
                continue
            seen.add(key)
            collected.append(edge_dict)
    return collected


def _traversal_result(graph: Any, nodes: Any, agent_id: str) -> Dict[str, Any]:
    """把核心层遍历结果折叠为契约声明的 ``{nodes, edges, visited_count}``。

    Args:
        graph: 图数据库实例（用于按节点集合补查真实边）
        nodes: ``bfs_traverse`` / ``dfs_traverse`` 返回的节点对象列表
        agent_id: 图空间隔离标识

    Returns:
        契约形状的遍历结果 dict
    """
    node_dicts = [_as_dict(node) for node in (nodes or [])]
    node_ids = {nid for nid in (_node_id(item) for item in node_dicts) if nid}
    return {
        "nodes": node_dicts,
        "edges": _collect_internal_edges(graph, node_ids, agent_id),
        "visited_count": len(node_dicts),
    }


def _search_item(entry: Any) -> Dict[str, Any]:
    """把路由的语义搜索条目映射为契约声明的 ``{node, score}``。

    Args:
        entry: 路由 ``results`` 中的一条（形如
            ``{node_id, node_type, text_content, score}`` 或等价对象）

    Returns:
        ``{"node": 原条目字段（不删不改）, "score": 相似度}``；score 缺失时取 0
    """
    node = _as_dict(entry)
    if isinstance(node, dict):
        return {"node": node, "score": node.get("score", 0)}
    return {"node": node, "score": getattr(entry, "score", 0)}


class GraphService:
    """图数据库服务接口（GraphService 契约的适配实现）。

    提供节点/边的 CRUD、遍历、语义搜索与最短路径查询能力，按 agent_id 隔离图空间。
    每个方法均委托 ``backend/api/routers/graph.py`` 的 ``_impl_*`` 实现体（E2-A4）
    或核心层遍历 API 执行。
    """

    # ------------------------------------------------------------------ #
    # 节点 CRUD
    # ------------------------------------------------------------------ #

    async def create_node(self, request: Dict[str, Any], agent_id: str = "default") -> Dict[str, Any]:
        """创建图节点，返回 GraphNode dict。

        委托：``routers.graph._impl_create_node``（请求体折叠为 NodeCreateRequest）。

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
        result = await graph_router._impl_create_node(model, graph=graph)
        return _as_dict(result)

    async def get_node(self, node_id: str, agent_id: str = "default") -> Optional[Dict[str, Any]]:
        """获取节点，返回 GraphNode dict。

        委托：``routers.graph._impl_get_node``。

        Args:
            node_id: 节点 ID
            agent_id: 图空间隔离标识

        Returns:
            节点 dict；节点不存在时返回 None（路由 404 折叠）

        Raises:
            HTTPException: 图库初始化失败（500）等非 404 异常原样上抛
            DatabaseError: 查询失败

        Note:
            契约声明「不存在返回 None」，router 以 404 表达；本层仅把 404 折叠为 None，
            非 404（如 500）仍视为真实故障上抛，避免把故障伪装成「不存在」。
        """
        from backend.api.routers import graph as graph_router

        graph = graph_router._get_graph_database(agent_id)
        try:
            result = await graph_router._impl_get_node(node_id, agent_id=agent_id, graph=graph)
        except Exception as exc:  # noqa: BLE001 - 仅 404 折叠，其余原样上抛
            if _is_not_found(exc):
                return None
            raise
        return _as_dict(result)

    async def update_node(
        self, node_id: str, request: Dict[str, Any], agent_id: str = "default"
    ) -> Optional[Dict[str, Any]]:
        """更新节点，返回更新后节点 dict。

        委托：``routers.graph._impl_update_node``（请求体折叠为 NodeUpdateRequest）。

        Args:
            node_id: 节点 ID
            request: 待更新字段（type / properties / text_content）
            agent_id: 图空间隔离标识

        Returns:
            更新后的节点 dict；节点不存在时返回 None（路由 404 折叠）

        Raises:
            HTTPException: 图库初始化失败（500）等非 404 异常原样上抛
            DatabaseError: 更新失败
        """
        from backend.api.routers import graph as graph_router

        graph = graph_router._get_graph_database(agent_id)
        model = graph_router.NodeUpdateRequest(**request)
        try:
            result = await graph_router._impl_update_node(node_id, model, agent_id=agent_id, graph=graph)
        except Exception as exc:  # noqa: BLE001 - 仅 404 折叠，其余原样上抛
            if _is_not_found(exc):
                return None
            raise
        return _as_dict(result)

    async def delete_node(
        self, node_id: str, cascade: bool = True, agent_id: str = "default"
    ) -> bool:
        """删除节点，cascade=True 时连带删除关联边。

        委托：``routers.graph._impl_delete_node``，其 ``{"status": "ok"}`` 响应折叠为 True。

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
        result = await graph_router._impl_delete_node(
            node_id, cascade=cascade, agent_id=agent_id, graph=graph
        )
        return _ok(result)

    # ------------------------------------------------------------------ #
    # 边 CRUD
    # ------------------------------------------------------------------ #

    async def create_edge(self, request: Dict[str, Any], agent_id: str = "default") -> Dict[str, Any]:
        """创建图边（关系），返回 GraphEdge dict。

        委托：``routers.graph._impl_create_edge``（请求体折叠为 EdgeCreateRequest）。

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
        result = await graph_router._impl_create_edge(model, graph=graph)
        return _as_dict(result)

    async def get_edge(self, edge_id: str, agent_id: str = "default") -> Optional[Dict[str, Any]]:
        """获取边，返回 GraphEdge dict。

        委托：``routers.graph._impl_get_edge``。

        Args:
            edge_id: 边 ID
            agent_id: 图空间隔离标识

        Returns:
            边 dict；边不存在时返回 None（路由 404 折叠）

        Raises:
            HTTPException: 图库初始化失败（500）等非 404 异常原样上抛
        """
        from backend.api.routers import graph as graph_router

        graph = graph_router._get_graph_database(agent_id)
        try:
            result = await graph_router._impl_get_edge(edge_id, agent_id=agent_id, graph=graph)
        except Exception as exc:  # noqa: BLE001 - 仅 404 折叠，其余原样上抛
            if _is_not_found(exc):
                return None
            raise
        return _as_dict(result)

    async def update_edge(
        self, edge_id: str, request: Dict[str, Any], agent_id: str = "default"
    ) -> Optional[Dict[str, Any]]:
        """更新边，返回更新后边 dict。

        委托：``routers.graph._impl_update_edge``（请求体折叠为 EdgeUpdateRequest）。

        Args:
            edge_id: 边 ID
            request: 待更新字段（relation_type / properties / text_content）
            agent_id: 图空间隔离标识

        Returns:
            更新后的边 dict；边不存在时返回 None（路由 404 折叠）

        Raises:
            HTTPException: 图库初始化失败（500）等非 404 异常原样上抛
        """
        from backend.api.routers import graph as graph_router

        graph = graph_router._get_graph_database(agent_id)
        model = graph_router.EdgeUpdateRequest(**request)
        try:
            result = await graph_router._impl_update_edge(edge_id, model, agent_id=agent_id, graph=graph)
        except Exception as exc:  # noqa: BLE001 - 仅 404 折叠，其余原样上抛
            if _is_not_found(exc):
                return None
            raise
        return _as_dict(result)

    async def delete_edge(self, edge_id: str, agent_id: str = "default") -> bool:
        """删除边。

        委托：``routers.graph._impl_delete_edge``，其 ``{"status": "ok"}`` 响应折叠为 True。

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
        result = await graph_router._impl_delete_edge(edge_id, agent_id=agent_id, graph=graph)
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
        """广度优先遍历，返回契约声明的 ``{nodes, edges, visited_count}``。

        委托：``routers.graph._impl_traverse_bfs`` 取节点（该实现体只返回
        ``{start_id, nodes}``，缺 ``edges`` 与 ``visited_count``）。边由
        ``_collect_internal_edges`` 在**同一 agent 的图库**中按节点 id 集合补查真实边，
        只保留两端都在集合内的边；不凭空造边。

        Args:
            start_id: 起点节点 ID
            max_depth: 最大遍历深度
            node_type_filter: 节点类型过滤
            agent_id: 图空间隔离标识

        Returns:
            ``{"nodes": [...], "edges": [...], "visited_count": len(nodes)}``

        Raises:
            HTTPException: 图库初始化失败（500）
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
        result = await graph_router._impl_traverse_bfs(model, graph=graph)
        nodes = result.get("nodes", []) if isinstance(result, dict) else result
        return _traversal_result(graph, nodes, agent_id)

    async def traverse_dfs(
        self,
        start_id: str,
        max_depth: int = 10,
        node_type_filter: Optional[str] = None,
        agent_id: str = "default",
    ) -> Dict[str, Any]:
        """深度优先遍历，返回契约声明的 ``{nodes, edges, visited_count}``。

        与 ``traverse_bfs`` 同构：委托 ``routers.graph._impl_traverse_dfs`` 取节点，
        边按节点 id 集合在同一 agent 图库中补查真实边。

        Args:
            start_id: 起点节点 ID
            max_depth: 最大遍历深度
            node_type_filter: 节点类型过滤
            agent_id: 图空间隔离标识

        Returns:
            ``{"nodes": [...], "edges": [...], "visited_count": len(nodes)}``

        Raises:
            HTTPException: 图库初始化失败（500）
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
        result = await graph_router._impl_traverse_dfs(model, graph=graph)
        nodes = result.get("nodes", []) if isinstance(result, dict) else result
        return _traversal_result(graph, nodes, agent_id)

    async def shortest_path(
        self, start_id: str, end_id: str, max_length: int = 10, agent_id: str = "default"
    ) -> Optional[Dict[str, Any]]:
        """最短路径查询，按 agent_id 隔离图空间。

        委托：``routers.graph._impl_shortest_path``。

        Args:
            start_id: 起点节点 ID
            end_id: 终点节点 ID
            max_length: 最大路径长度
            agent_id: 图空间隔离标识

        Returns:
            ``{start_id, end_id, path, length, edges}``；不可达时返回 None（404 折叠）

        Raises:
            HTTPException: 图库初始化失败（500）等非 404 异常原样上抛
            DatabaseError: 端点不存在或查询失败
        """
        from backend.api.routers import graph as graph_router

        graph = graph_router._get_graph_database(agent_id)
        try:
            return await graph_router._impl_shortest_path(
                start_id,
                end_id,
                graph=graph,
                max_length=max_length,
                agent_id=agent_id,
            )
        except Exception as exc:  # noqa: BLE001 - 仅 404 折叠，其余原样上抛
            if _is_not_found(exc):
                return None
            raise

    async def semantic_search(
        self,
        query: str,
        node_type: Optional[str] = None,
        limit: int = 10,
        agent_id: str = "default",
    ) -> List[Dict[str, Any]]:
        """图节点语义搜索，返回契约声明的 ``[{node, score}]``。

        委托：``routers.graph._impl_semantic_search``（参数折叠为 SemanticSearchRequest），
        路由返回 ``{query, results: [{node_id, node_type, text_content, score}]}``；
        本层把每条结果映射为 ``{node: 原条目, score: 原条目.score}``，
        原条目字段（node_id / node_type / text_content 等）全部保留在 ``node`` 内。

        Args:
            query: 查询文本
            node_type: 节点类型过滤
            limit: 返回条数上限
            agent_id: 图空间隔离标识

        Returns:
            ``[{"node": {...原始条目字段...}, "score": float}]``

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
        result = await graph_router._impl_semantic_search(model, graph=graph)
        entries = result.get("results", []) if isinstance(result, dict) else result
        return [_search_item(entry) for entry in (entries or [])]
