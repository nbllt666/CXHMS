"""图数据库路由薄封装委托测试（E2-A4）。

校验对象：``backend/api/routers/graph.py`` 中契约覆盖的 12 个端点被改为
「端点薄封装 → GraphService → ``_impl_*`` 实现体」后的对外行为。

覆盖 10 个端点（4 写 + 6 查）：
    写：``create_node`` / ``update_node`` / ``delete_node`` / ``create_edge``
    查：``get_node`` / ``get_edge`` / ``update_edge`` / ``shortest_path`` /
        ``traverse_bfs`` / ``semantic_search``

四类断言：
    1. **委托链路**：端点 → GraphService → ``_impl_*``；实现体收到正确的请求模型、
       agent_id 与图实例。
    2. **解除直连**：把 ``_impl_*`` 换成抛异常桩后端点仍返回正确结果，
       证明端点只经服务层、不再直连实现体（否则会形成无限递归）。
    3. **形状还原**：对外 JSON 形状与改造前逐字段一致——``delete_*`` 的 bool 折叠回
       ``{"status": "ok", "message": ...}``、``get_*`` 的 None 还原为 404、
       ``traverse_*`` 只暴露 ``{start_id, nodes}``（不泄漏 edges/visited_count）、
       ``semantic_search`` 把 ``{node, score}`` 展开回原条目。
    4. **异常语义**：404 还原原 detail；非 404（500）原样上抛。

约束：不连真实 SQLite 图库，全部用 fake 图库与 monkeypatch。
"""

import ast
import inspect
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_ROUTER_PATH = _ROOT / "backend" / "api" / "routers" / "graph.py"

# 契约覆盖的 12 个端点（与 public/interface_stub/graph_service.pyi 方法一一对应）
_CONTRACT_ENDPOINTS = [
    "create_node",
    "get_node",
    "update_node",
    "delete_node",
    "create_edge",
    "get_edge",
    "update_edge",
    "delete_edge",
    "traverse_bfs",
    "traverse_dfs",
    "shortest_path",
    "semantic_search",
]

# --------------------------------------------------------------------------- #
# 测试用数据（形状与改造前端点输出逐字段一致）
# --------------------------------------------------------------------------- #

_NODE_DICT = {
    "id": "n1",
    "type": "person",
    "properties": {"name": "A"},
    "text_content": "张三",
    "vector_id": None,
    "created_at": "2026-12-05T10:00:00",
    "updated_at": "2026-12-05T10:00:00",
    "agent_id": "agent_7",
}

_EDGE_DICT = {
    "id": "e1",
    "source_id": "n1",
    "target_id": "n2",
    "relation_type": "knows",
    "properties": {},
    "text_content": None,
    "vector_id": None,
    "created_at": "2026-12-05T10:00:00",
    "agent_id": "agent_7",
}

_PATH_DICT = {
    "start_id": "n1",
    "end_id": "n2",
    "path": ["n1", "n2"],
    "length": 1,
    "edges": [_EDGE_DICT],
}

_SEARCH_ENTRY = {
    "node_id": "n1",
    "node_type": "person",
    "text_content": "张三",
    "score": 0.87,
}


# --------------------------------------------------------------------------- #
# fake 图库（不触碰真实 SQLite）
# --------------------------------------------------------------------------- #


class _FakeSerializable:
    """带 ``to_dict`` 的最小模型替身（模拟 GraphNode / GraphEdge 返回）。"""

    def __init__(self, data):
        self._data = dict(data)

    def to_dict(self):
        return dict(self._data)


class _FakeTraversal:
    """核心层 TraversalManager 替身：记录调用并返回预置节点列表。"""

    def __init__(self, nodes):
        self._nodes = list(nodes)
        self.calls = []

    def bfs_traverse(self, start_id, max_depth=10, node_type_filter=None, agent_id="default"):
        self.calls.append(
            {
                "method": "bfs_traverse",
                "start_id": start_id,
                "max_depth": max_depth,
                "node_type_filter": node_type_filter,
                "agent_id": agent_id,
            }
        )
        return list(self._nodes)

    def dfs_traverse(self, start_id, max_depth=10, node_type_filter=None, agent_id="default"):
        self.calls.append(
            {
                "method": "dfs_traverse",
                "start_id": start_id,
                "max_depth": max_depth,
                "node_type_filter": node_type_filter,
                "agent_id": agent_id,
            }
        )
        return list(self._nodes)


class _FakeEdges:
    """核心层 EdgeManager 替身：按 source_id 返回预置边列表并记录查询。"""

    def __init__(self, edges_by_source):
        self._edges = {k: list(v) for k, v in edges_by_source.items()}
        self.calls = []

    def get_outgoing(self, node_id, relation_type=None, agent_id="default"):
        self.calls.append({"node_id": node_id, "agent_id": agent_id})
        return list(self._edges.get(node_id, []))


class _FakeGraph:
    """最小图数据库替身：只暴露适配层会用到的 ``agent_id`` / ``traversal`` / ``edges``。"""

    def __init__(self, nodes, edges_by_source):
        self.agent_id = "agent_7"
        self.traversal = _FakeTraversal(nodes)
        self.edges = _FakeEdges(edges_by_source)


@pytest.fixture
def graph_router():
    """真实 router 模块（仅 monkeypatch 其属性，不初始化图库）。"""
    from backend.api.routers import graph as router_module

    return router_module


@pytest.fixture
def fake_graph(monkeypatch, graph_router):
    """把 ``_get_graph_database`` 换成 fake 图库，供适配层自建实例时使用。

    预置边含一条「指向遍历集合外」的伪边，用于验证端点不会泄漏 edges 字段。
    """
    graph = _FakeGraph(
        nodes=[
            _FakeSerializable({"id": "n1", "type": "person"}),
            _FakeSerializable({"id": "n2", "type": "person"}),
        ],
        edges_by_source={
            "n1": [
                {"id": "e1", "source_id": "n1", "target_id": "n2", "relation_type": "knows"},
                {"id": "e9", "source_id": "n1", "target_id": "n9", "relation_type": "knows"},
            ],
            "n2": [],
        },
    )
    monkeypatch.setattr(graph_router, "_get_graph_database", lambda agent_id="default": graph)
    return graph


# --------------------------------------------------------------------------- #
# 端点调用构造器 + 委托参数校验器
# --------------------------------------------------------------------------- #


def _call_create_node(router, graph):
    """构造 create_node 端点调用。"""
    request = router.NodeCreateRequest(
        type="person",
        properties={"name": "A"},
        text_content="张三",
        agent_id="agent_7",
    )
    return router.create_node(request, graph=graph)


def _check_create_node(mock, graph, router):
    """create_node 委托：请求折叠为 NodeCreateRequest 且 agent_id 以请求体为准。"""
    model = mock.await_args.args[0]
    assert isinstance(model, router.NodeCreateRequest)
    assert model.type == "person"
    assert model.properties == {"name": "A"}
    assert model.agent_id == "agent_7"
    assert mock.await_args.kwargs == {"graph": graph}


def _call_update_node(router, graph):
    """构造 update_node 端点调用。"""
    request = router.NodeUpdateRequest(type="person", text_content="李四")
    return router.update_node("n1", request, agent_id="agent_7", graph=graph)


def _check_update_node(mock, graph, router):
    """update_node 委托：node_id 位置传参，请求折叠为 NodeUpdateRequest。"""
    node_id, model = mock.await_args.args
    assert node_id == "n1"
    assert isinstance(model, router.NodeUpdateRequest)
    assert model.text_content == "李四"
    assert model.properties is None
    assert mock.await_args.kwargs == {"agent_id": "agent_7", "graph": graph}


def _call_delete_node(router, graph):
    """构造 delete_node 端点调用。"""
    return router.delete_node("n1", cascade=False, agent_id="agent_7", graph=graph)


def _check_delete_node(mock, graph, router):
    """delete_node 委托：cascade / agent_id / graph 全部透传。"""
    assert mock.await_args.args == ("n1",)
    assert mock.await_args.kwargs == {
        "cascade": False,
        "agent_id": "agent_7",
        "graph": graph,
    }


def _call_create_edge(router, graph):
    """构造 create_edge 端点调用。"""
    request = router.EdgeCreateRequest(
        source_id="n1",
        target_id="n2",
        relation_type="knows",
        agent_id="agent_7",
    )
    return router.create_edge(request, graph=graph)


def _check_create_edge(mock, graph, router):
    """create_edge 委托：请求折叠为 EdgeCreateRequest。"""
    model = mock.await_args.args[0]
    assert isinstance(model, router.EdgeCreateRequest)
    assert model.source_id == "n1"
    assert model.target_id == "n2"
    assert model.agent_id == "agent_7"
    assert mock.await_args.kwargs == {"graph": graph}


def _call_get_node(router, graph):
    """构造 get_node 端点调用。"""
    return router.get_node("n1", agent_id="agent_7", graph=graph)


def _check_get_node(mock, graph, router):
    """get_node 委托：node_id 位置传参，agent_id 与图实例关键字传入。"""
    assert mock.await_args.args == ("n1",)
    assert mock.await_args.kwargs == {"agent_id": "agent_7", "graph": graph}


def _call_get_edge(router, graph):
    """构造 get_edge 端点调用。"""
    return router.get_edge("e1", agent_id="agent_7", graph=graph)


def _check_get_edge(mock, graph, router):
    """get_edge 委托：edge_id 位置传参。"""
    assert mock.await_args.args == ("e1",)
    assert mock.await_args.kwargs == {"agent_id": "agent_7", "graph": graph}


def _call_shortest_path(router, graph):
    """构造 shortest_path 端点调用。"""
    return router.shortest_path("n1", "n2", graph=graph, max_length=5, agent_id="agent_7")


def _check_shortest_path(mock, graph, router):
    """shortest_path 委托：起止点位置传参，max_length / agent_id 保留。"""
    assert mock.await_args.args == ("n1", "n2")
    assert mock.await_args.kwargs == {
        "graph": graph,
        "max_length": 5,
        "agent_id": "agent_7",
    }


def _call_traverse_bfs(router, graph):
    """构造 traverse_bfs 端点调用。"""
    request = router.TraversalBFSRequest(
        start_id="n1", max_depth=3, node_type_filter="person", agent_id="agent_7"
    )
    return router.traverse_bfs(request, graph=graph)


def _check_traverse_bfs(mock, graph, router):
    """traverse_bfs 委托：请求折叠为 TraversalBFSRequest 且被实现体消费。"""
    model = mock.await_args.args[0]
    assert isinstance(model, router.TraversalBFSRequest)
    assert model.start_id == "n1"
    assert model.max_depth == 3
    assert model.agent_id == "agent_7"
    assert mock.await_args.kwargs == {"graph": graph}


def _call_semantic_search(router, graph):
    """构造 semantic_search 端点调用。"""
    request = router.SemanticSearchRequest(
        query="张", node_type="person", limit=5, agent_id="agent_7"
    )
    return router.semantic_search(request, graph=graph)


def _check_semantic_search(mock, graph, router):
    """semantic_search 委托：请求折叠为 SemanticSearchRequest。"""
    model = mock.await_args.args[0]
    assert isinstance(model, router.SemanticSearchRequest)
    assert model.query == "张"
    assert model.limit == 5
    assert mock.await_args.kwargs == {"graph": graph}


# --------------------------------------------------------------------------- #
# 用例表：10 个端点（4 写 + 6 查）
# --------------------------------------------------------------------------- #

_TRAVERSAL_NODES = [
    {"id": "n1", "type": "person"},
    {"id": "n2", "type": "person"},
]

_CASES = [
    {
        "id": "create_node",
        "method": "create_node",
        "impl": "_impl_create_node",
        "call": _call_create_node,
        "check": _check_create_node,
        "impl_result": _FakeSerializable(_NODE_DICT),
        "service_result": _NODE_DICT,
        "expected": _NODE_DICT,
    },
    {
        "id": "update_node",
        "method": "update_node",
        "impl": "_impl_update_node",
        "call": _call_update_node,
        "check": _check_update_node,
        "impl_result": _FakeSerializable(_NODE_DICT),
        "service_result": _NODE_DICT,
        "expected": _NODE_DICT,
    },
    {
        "id": "delete_node",
        "method": "delete_node",
        "impl": "_impl_delete_node",
        "call": _call_delete_node,
        "check": _check_delete_node,
        # 实现体返回 {"status": "ok"}，适配层折叠为 bool，端点再还原为原 JSON 形状
        "impl_result": {"status": "ok", "message": "节点 n1 已删除"},
        "service_result": True,
        "expected": {"status": "ok", "message": "节点 n1 已删除"},
    },
    {
        "id": "create_edge",
        "method": "create_edge",
        "impl": "_impl_create_edge",
        "call": _call_create_edge,
        "check": _check_create_edge,
        "impl_result": _FakeSerializable(_EDGE_DICT),
        "service_result": _EDGE_DICT,
        "expected": _EDGE_DICT,
    },
    {
        "id": "get_node",
        "method": "get_node",
        "impl": "_impl_get_node",
        "call": _call_get_node,
        "check": _check_get_node,
        "impl_result": _FakeSerializable(_NODE_DICT),
        "service_result": _NODE_DICT,
        "expected": _NODE_DICT,
    },
    {
        "id": "get_edge",
        "method": "get_edge",
        "impl": "_impl_get_edge",
        "call": _call_get_edge,
        "check": _check_get_edge,
        "impl_result": _FakeSerializable(_EDGE_DICT),
        "service_result": _EDGE_DICT,
        "expected": _EDGE_DICT,
    },
    {
        "id": "shortest_path",
        "method": "shortest_path",
        "impl": "_impl_shortest_path",
        "call": _call_shortest_path,
        "check": _check_shortest_path,
        "impl_result": _PATH_DICT,
        "service_result": _PATH_DICT,
        "expected": _PATH_DICT,
    },
    {
        "id": "traverse_bfs",
        "method": "traverse_bfs",
        "impl": "_impl_traverse_bfs",
        "call": _call_traverse_bfs,
        "check": _check_traverse_bfs,
        # 实现体只返回 {start_id, nodes}；适配层补 edges/visited_count
        "impl_result": {"start_id": "n1", "nodes": list(_TRAVERSAL_NODES)},
        "service_result": {
            "nodes": list(_TRAVERSAL_NODES),
            "edges": [_EDGE_DICT],
            "visited_count": 2,
        },
        # 端点仍只暴露改造前的两个字段，不得泄漏 edges / visited_count
        "expected": {"start_id": "n1", "nodes": list(_TRAVERSAL_NODES)},
    },
    {
        "id": "semantic_search",
        "method": "semantic_search",
        "impl": "_impl_semantic_search",
        "call": _call_semantic_search,
        "check": _check_semantic_search,
        "impl_result": {"query": "张", "results": [_SEARCH_ENTRY]},
        # 适配层包装为 [{node, score}]，端点再把 node 展开回原条目
        "service_result": [{"node": _SEARCH_ENTRY, "score": 0.87}],
        "expected": {"query": "张", "results": [_SEARCH_ENTRY]},
    },
]

_CASE_IDS = [case["id"] for case in _CASES]


# --------------------------------------------------------------------------- #
# 1. 委托链路：endpoint → GraphService → _impl_*
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("case", _CASES, ids=_CASE_IDS)
async def test_endpoint_delegates_through_service_to_impl(
    monkeypatch, graph_router, fake_graph, case
):
    """端点经服务层落到 ``_impl_*``，且返回形状与改造前逐字段一致。"""
    impl = AsyncMock(return_value=case["impl_result"])
    monkeypatch.setattr(graph_router, case["impl"], impl)

    result = await case["call"](graph_router, fake_graph)

    impl.assert_awaited_once()
    case["check"](impl, fake_graph, graph_router)
    assert result == case["expected"], f"{case['id']} 返回形状与改造前不一致：{result}"


# --------------------------------------------------------------------------- #
# 2. 解除直连：_impl_* 换成抛异常桩，端点仍通过
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("case", _CASES, ids=_CASE_IDS)
async def test_endpoint_survives_when_impl_replaced_by_raising_stub(
    monkeypatch, graph_router, fake_graph, case
):
    """把 ``_impl_*`` 换成抛异常桩，端点仍返回正确结果。

    证明端点已不再直连实现体（否则会 endpoint → service → endpoint 无限递归）。
    """
    from backend.api.services.graph_service import GraphService

    def _boom(*args, **kwargs):
        raise AssertionError(f"端点不得直接调用 {case['impl']}")

    monkeypatch.setattr(graph_router, case["impl"], _boom)
    monkeypatch.setattr(
        GraphService, case["method"], AsyncMock(return_value=case["service_result"])
    )

    result = await case["call"](graph_router, fake_graph)

    assert result == case["expected"], f"{case['id']} 形状还原失败：{result}"


# --------------------------------------------------------------------------- #
# 3. 404 还原 + 非 404 原样上抛
# --------------------------------------------------------------------------- #

_NOT_FOUND_CASES = [
    ("_impl_get_node", _call_get_node, "节点不存在"),
    ("_impl_update_node", _call_update_node, "节点不存在"),
    ("_impl_get_edge", _call_get_edge, "边不存在"),
    (
        "_impl_update_edge",
        lambda router, graph: router.update_edge(
            "e1", router.EdgeUpdateRequest(relation_type="knows"), agent_id="agent_7", graph=graph
        ),
        "边不存在",
    ),
    ("_impl_shortest_path", _call_shortest_path, "路径不存在"),
]


@pytest.mark.parametrize(
    ("impl_name", "call", "detail"),
    _NOT_FOUND_CASES,
    ids=[case[0] for case in _NOT_FOUND_CASES],
)
async def test_not_found_restores_404_with_original_detail(
    monkeypatch, graph_router, fake_graph, impl_name, call, detail
):
    """服务层把 404 折叠为 None，端点必须还原 404 与改造前的 detail 文案。"""
    from fastapi import HTTPException

    monkeypatch.setattr(
        graph_router,
        impl_name,
        AsyncMock(side_effect=HTTPException(status_code=404, detail=detail)),
    )

    with pytest.raises(HTTPException) as exc_info:
        await call(graph_router, fake_graph)

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == detail


async def test_non_404_exception_propagates(monkeypatch, graph_router, fake_graph):
    """非 404（500 等真实故障）必须原样上抛，不得被折叠成 404。"""
    from fastapi import HTTPException

    monkeypatch.setattr(
        graph_router,
        "_impl_get_node",
        AsyncMock(side_effect=HTTPException(status_code=500, detail="内部错误")),
    )

    with pytest.raises(HTTPException) as exc_info:
        await graph_router.get_node("n1", agent_id="agent_7", graph=fake_graph)

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == "内部错误"


async def test_delete_failure_is_not_disguised_as_success(monkeypatch, graph_router, fake_graph):
    """服务层明确返回 False 时以 500 兜底，不得返回 {"status": "ok"} 伪装成功。"""
    from fastapi import HTTPException

    from backend.api.services.graph_service import GraphService

    monkeypatch.setattr(GraphService, "delete_node", AsyncMock(return_value=False))

    with pytest.raises(HTTPException) as exc_info:
        await graph_router.delete_node("n1", graph=fake_graph)

    assert exc_info.value.status_code == 500


# --------------------------------------------------------------------------- #
# 4. 静态结构约束：12 个端点均有 _impl_* 对应实现体，且端点不再触碰 graph 实例
# --------------------------------------------------------------------------- #


def test_impl_counterparts_exist_for_all_contract_endpoints(graph_router):
    """12 个契约端点各自存在同名 ``_impl_*`` 实现体（async）。"""
    for name in _CONTRACT_ENDPOINTS:
        impl = getattr(graph_router, f"_impl_{name}", None)
        assert impl is not None, f"缺少实现体 _impl_{name}"
        assert inspect.iscoroutinefunction(impl), f"_impl_{name} 必须为 async"


def test_endpoints_delegate_to_service_and_never_touch_graph_instance():
    """端点函数体必须引用 GraphService，且不得直接使用注入的 graph 实例。"""
    tree = ast.parse(_ROUTER_PATH.read_text(encoding="utf-8"))

    checked = []
    for node in tree.body:
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        if node.name.startswith("_impl_") or node.name not in _CONTRACT_ENDPOINTS:
            continue
        checked.append(node.name)

        graph_uses = [
            child for child in ast.walk(node) if isinstance(child, ast.Name) and child.id == "graph"
        ]
        assert not graph_uses, f"{node.name} 端点仍在直接使用 graph 实例，必须委托 GraphService"

        service_uses = [
            child
            for child in ast.walk(node)
            if isinstance(child, ast.Name) and child.id == "GraphService"
        ]
        assert service_uses, f"{node.name} 端点未委托 GraphService"

    assert sorted(checked) == sorted(_CONTRACT_ENDPOINTS), (
        f"契约端点未全部改造为薄封装，实际扫描到：{sorted(checked)}"
    )
