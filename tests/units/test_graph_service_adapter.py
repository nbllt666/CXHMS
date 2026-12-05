"""GraphService 适配层契约一致性测试（E2 裁决 A）。

校验对象：
    - 契约：``public/interface_stub/graph_service.pyi``（只读）
    - 实现：``backend/api/services/graph_service.py``

覆盖三类断言：
    1. **签名一致性**（ast 静态解析）：方法集合、参数名列表、默认值个数、async 属性、
       返回注解与契约逐字一致；适配层不引入 ``fastapi``、不走 FastAPI 依赖注入。
    2. **委托正确性**（fake 驱动）：monkeypatch ``_get_graph_database`` 与目标实现体
       ``_impl_*`` 为 AsyncMock，断言传入的图实例、agent_id 与请求模型字段正确
       （E2-A4：适配层委托路由内的 ``_impl_*``，而非同名 endpoint，避免无限递归）。
    3. **E2-A2 语义归一**：不存在/不可达（仅 404）→ ``None``；``traverse_*`` 返回
       ``{nodes, edges, visited_count}`` 且边只取两端都在节点集合内的真实边；
       ``semantic_search`` 映射为 ``[{node, score}]``。

约束：
    - 不连真实 SQLite 图库，不触碰 ``data/graph*.db``；
    - 只读 ``public/``，不写入任何契约文件。
"""

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_STUB_PATH = _ROOT / "public" / "interface_stub" / "graph_service.pyi"
_IMPL_PATH = _ROOT / "backend" / "api" / "services" / "graph_service.py"

_STUB_CLASS = "GraphService"
_IMPL_CLASS = "GraphService"


# --------------------------------------------------------------------------- #
# ast 解析工具
# --------------------------------------------------------------------------- #


def _parse_methods(path: Path, class_name: str):
    """解析文件中的指定类，提取方法签名信息。

    Args:
        path: 待解析的 .pyi / .py 文件路径
        class_name: 目标类名

    Returns:
        ``{method_name: {args, n_defaults, is_async, returns}}``
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            methods = {}
            for item in node.body:
                if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                methods[item.name] = {
                    "args": [arg.arg for arg in item.args.args],
                    "n_defaults": len(item.args.defaults),
                    "is_async": isinstance(item, ast.AsyncFunctionDef),
                    "returns": ast.unparse(item.returns) if item.returns else None,
                }
            return methods
    raise AssertionError(f"{path} 中未找到类 {class_name}")


@pytest.fixture(scope="module")
def stub_methods():
    """契约（.pyi）声明的方法签名。"""
    assert _STUB_PATH.exists(), f"契约文件不存在：{_STUB_PATH}"
    return _parse_methods(_STUB_PATH, _STUB_CLASS)


@pytest.fixture(scope="module")
def impl_methods():
    """适配层（.py）实现的方法签名。"""
    assert _IMPL_PATH.exists(), f"适配层文件不存在：{_IMPL_PATH}"
    return _parse_methods(_IMPL_PATH, _IMPL_CLASS)


# --------------------------------------------------------------------------- #
# 1. 签名一致性（ast 静态解析）
# --------------------------------------------------------------------------- #


class TestSignatureAlignment:
    """适配类签名必须与契约存根逐字一致。"""

    def test_contract_methods_not_empty(self, stub_methods):
        """契约方法清单非空（防止解析失败被静默放过）。"""
        assert stub_methods, "graph_service.pyi 未解析到任何方法"
        assert len(stub_methods) == 12, f"契约方法数应为 12，实际 {len(stub_methods)}"

    def test_method_sets_identical(self, stub_methods, impl_methods):
        """适配类与契约的方法集合完全一致。"""
        assert set(impl_methods) == set(stub_methods), (
            f"方法集合不一致；契约缺失实现：{sorted(set(stub_methods) - set(impl_methods))}；"
            f"实现多出：{sorted(set(impl_methods) - set(stub_methods))}"
        )

    @pytest.mark.parametrize(
        "method_name",
        [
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
        ],
    )
    def test_parameter_names_match(self, stub_methods, impl_methods, method_name):
        """参数名列表（含 self 与顺序）与契约一致。"""
        assert method_name in impl_methods, f"适配层缺少方法 {method_name}"
        assert impl_methods[method_name]["args"] == stub_methods[method_name]["args"], (
            f"{method_name} 参数列表不一致："
            f"契约={stub_methods[method_name]['args']}, "
            f"实现={impl_methods[method_name]['args']}"
        )

    @pytest.mark.parametrize(
        "method_name",
        [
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
        ],
    )
    def test_default_count_matches(self, stub_methods, impl_methods, method_name):
        """默认值个数与契约一致。"""
        assert impl_methods[method_name]["n_defaults"] == stub_methods[method_name]["n_defaults"], (
            f"{method_name} 默认值个数不一致："
            f"契约={stub_methods[method_name]['n_defaults']}, "
            f"实现={impl_methods[method_name]['n_defaults']}"
        )

    @pytest.mark.parametrize(
        "method_name",
        [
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
        ],
    )
    def test_async_flag_matches(self, stub_methods, impl_methods, method_name):
        """async 属性与契约一致（契约全为 async）。"""
        assert impl_methods[method_name]["is_async"] == stub_methods[method_name]["is_async"], (
            f"{method_name} async 属性不一致："
            f"契约={stub_methods[method_name]['is_async']}, "
            f"实现={impl_methods[method_name]['is_async']}"
        )
        assert impl_methods[method_name]["is_async"] is True, f"{method_name} 必须为 async"

    @pytest.mark.parametrize(
        "method_name",
        [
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
        ],
    )
    def test_return_annotation_matches(self, stub_methods, impl_methods, method_name):
        """返回注解与契约一致（忽略空白差异）。"""
        stub_ret = (stub_methods[method_name]["returns"] or "").replace(" ", "")
        impl_ret = (impl_methods[method_name]["returns"] or "").replace(" ", "")
        assert impl_ret == stub_ret, (
            f"{method_name} 返回注解不一致：契约={stub_ret}, 实现={impl_ret}"
        )

    def test_adapter_does_not_use_fastapi_query(self):
        """适配层不得引入 fastapi（尤其 Query 调用）——默认值按普通默认值传入。

        用 AST 判定而非文本匹配，避免文档串里对 ``Query("default")`` 的说明被误判。
        """
        tree = ast.parse(_IMPL_PATH.read_text(encoding="utf-8"))

        fastapi_imports = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                fastapi_imports += [
                    alias.name for alias in node.names if alias.name.split(".")[0] == "fastapi"
                ]
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if module.split(".")[0] == "fastapi":
                    fastapi_imports.append(module)

        assert not fastapi_imports, f"适配层不得导入 fastapi：{fastapi_imports}"

        query_calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and getattr(node.func, "id", None) == "Query"
        ]
        assert not query_calls, "适配层不得调用 fastapi Query（默认值须为普通默认值）"


# --------------------------------------------------------------------------- #
# 2. 委托正确性（fake 驱动，不连真实图库）
# --------------------------------------------------------------------------- #


@pytest.fixture
def graph_router():
    """真实 router 模块（仅 monkeypatch 其属性，不初始化图库）。"""
    from backend.api.routers import graph as router_module

    return router_module


def _patch_graph_database(monkeypatch, graph_router, sentinel):
    """用 fake 替换 ``_get_graph_database``，并记录收到的 agent_id。"""
    calls = []

    def _fake_get_graph_database(agent_id="default"):
        calls.append(agent_id)
        return sentinel

    monkeypatch.setattr(graph_router, "_get_graph_database", _fake_get_graph_database)
    return calls


class TestDelegation:
    """委托链路：get_node / traverse_* / create_node / delete_node / semantic_search。"""

    async def test_get_node_delegates_with_agent_id_and_graph(self, monkeypatch, graph_router):
        """get_node 委托：graph 实例、agent_id、node_id 全部正确传入，返回值折叠为 dict。"""
        from unittest.mock import AsyncMock

        from backend.api.services.graph_service import GraphService

        sentinel = object()
        agent_calls = _patch_graph_database(monkeypatch, graph_router, sentinel)

        handler = AsyncMock(return_value=_FakeNode({"id": "n1", "type": "person"}))
        monkeypatch.setattr(graph_router, "_impl_get_node", handler)

        result = await GraphService().get_node("n1", agent_id="agent_7")

        assert agent_calls == ["agent_7"], "应按 agent_id 解析图库实例"
        handler.assert_awaited_once()
        assert handler.await_args.args == ("n1",), "node_id 应按位置传入"
        assert handler.await_args.kwargs == {"agent_id": "agent_7", "graph": sentinel}, (
            f"委托参数错误：{handler.await_args.kwargs}"
        )
        assert result == {"id": "n1", "type": "person"}, "返回值应折叠为 dict"

    async def test_traverse_bfs_returns_contract_shape(self, monkeypatch, graph_router):
        """E2-A2：traverse_bfs 直接调核心遍历 API，返回 {nodes, edges, visited_count}。"""
        from backend.api.services.graph_service import GraphService

        fake_graph = _FakeGraph(
            nodes=[
                _FakeNode({"id": "n1", "type": "person"}),
                _FakeNode({"id": "n2", "type": "person"}),
            ],
            edges={
                "n1": [
                    {"id": "e1", "source_id": "n1", "target_id": "n2", "relation_type": "knows"},
                    # 端点不在遍历集合内 → 必须被过滤掉，不得凭空进入结果
                    {"id": "e9", "source_id": "n1", "target_id": "n9", "relation_type": "knows"},
                ],
                "n2": [],
            },
        )
        agent_calls = _patch_graph_database(monkeypatch, graph_router, fake_graph)

        result = await GraphService().traverse_bfs(
            "n1", max_depth=3, node_type_filter="person", agent_id="agent_7"
        )

        assert agent_calls == ["agent_7"], "应按 agent_id 解析图库实例"
        assert fake_graph.traversal.calls == [
            {
                "method": "bfs_traverse",
                "start_id": "n1",
                "max_depth": 3,
                "node_type_filter": "person",
                "agent_id": "agent_7",
            }
        ], "应直接调用核心层遍历 API，参数与契约入参一致"
        assert result["nodes"] == [
            {"id": "n1", "type": "person"},
            {"id": "n2", "type": "person"},
        ]
        assert result["edges"] == [
            {"id": "e1", "source_id": "n1", "target_id": "n2", "relation_type": "knows"}
        ], "只保留两端都在节点集合内的真实边"
        assert result["visited_count"] == 2

    async def test_traverse_dfs_returns_contract_shape(self, monkeypatch, graph_router):
        """E2-A2：traverse_dfs 同构，调用 dfs_traverse 并补 edges/visited_count。"""
        from backend.api.services.graph_service import GraphService

        fake_graph = _FakeGraph(
            nodes=[_FakeNode({"id": "n1", "type": "person"})],
            edges={"n1": [{"id": "e1", "source_id": "n1", "target_id": "n1"}]},
        )
        _patch_graph_database(monkeypatch, graph_router, fake_graph)

        result = await GraphService().traverse_dfs("n1", agent_id="agent_7")

        assert fake_graph.traversal.calls[0]["method"] == "dfs_traverse"
        assert fake_graph.traversal.calls[0]["max_depth"] == 10
        assert result["nodes"] == [{"id": "n1", "type": "person"}]
        assert result["edges"] == [{"id": "e1", "source_id": "n1", "target_id": "n1"}]
        assert result["visited_count"] == 1

    async def test_traverse_empty_result_has_no_edges(self, monkeypatch, graph_router):
        """空遍历结果不得产出任何边（visited_count=0）。"""
        from backend.api.services.graph_service import GraphService

        fake_graph = _FakeGraph(nodes=[], edges={})
        _patch_graph_database(monkeypatch, graph_router, fake_graph)

        result = await GraphService().traverse_bfs("missing")

        assert result == {"nodes": [], "edges": [], "visited_count": 0}
        assert fake_graph.edges.calls == [], "空节点集合时不应触发任何查边"

    async def test_semantic_search_maps_to_node_score(self, monkeypatch, graph_router):
        """E2-A2：语义搜索条目映射为 [{node, score}]，node 保留原始条目字段。"""
        from unittest.mock import AsyncMock

        from backend.api.services.graph_service import GraphService

        sentinel = object()
        _patch_graph_database(monkeypatch, graph_router, sentinel)

        entry = {
            "node_id": "n1",
            "node_type": "person",
            "text_content": "张三",
            "score": 0.87,
        }
        handler = AsyncMock(return_value={"query": "张", "results": [entry]})
        monkeypatch.setattr(graph_router, "_impl_semantic_search", handler)

        result = await GraphService().semantic_search("张", node_type="person", limit=5)

        model = handler.await_args.args[0]
        assert isinstance(model, graph_router.SemanticSearchRequest)
        assert model.query == "张"
        assert model.node_type == "person"
        assert model.limit == 5
        assert result == [{"node": entry, "score": 0.87}]
        assert result[0]["node"]["node_id"] == "n1", "原始条目字段不得丢失"

    async def test_create_node_forces_contract_agent_id(self, monkeypatch, graph_router):
        """create_node 委托：请求体折叠为 NodeCreateRequest，agent_id 以契约参数为准。"""
        from unittest.mock import AsyncMock

        from backend.api.services.graph_service import GraphService

        sentinel = object()
        agent_calls = _patch_graph_database(monkeypatch, graph_router, sentinel)

        handler = AsyncMock(return_value={"id": "n9", "type": "person"})
        monkeypatch.setattr(graph_router, "_impl_create_node", handler)

        result = await GraphService().create_node(
            {"type": "person", "properties": {"name": "A"}, "agent_id": "leak_scope"},
            agent_id="agent_7",
        )

        assert agent_calls == ["agent_7"]
        model = handler.await_args.args[0]
        assert isinstance(model, graph_router.NodeCreateRequest)
        assert model.type == "person"
        assert model.properties == {"name": "A"}
        assert model.agent_id == "agent_7", "请求体内的 agent_id 不得覆盖契约作用域"
        assert handler.await_args.kwargs == {"graph": sentinel}
        assert result == {"id": "n9", "type": "person"}

    async def test_delete_node_folds_status_to_bool(self, monkeypatch, graph_router):
        """delete_node 委托：cascade 透传，{"status": "ok"} 折叠为 True。"""
        from unittest.mock import AsyncMock

        from backend.api.services.graph_service import GraphService

        sentinel = object()
        _patch_graph_database(monkeypatch, graph_router, sentinel)

        handler = AsyncMock(return_value={"status": "ok", "message": "节点 n1 已删除"})
        monkeypatch.setattr(graph_router, "_impl_delete_node", handler)

        result = await GraphService().delete_node("n1", cascade=False, agent_id="agent_7")

        handler.assert_awaited_once()
        assert handler.await_args.args == ("n1",)
        assert handler.await_args.kwargs == {
            "cascade": False,
            "agent_id": "agent_7",
            "graph": sentinel,
        }
        assert result is True

    async def test_exception_propagates(self, monkeypatch, graph_router):
        """handler 抛出的非 404 异常必须原样向上抛，不得被适配层吞没。"""
        from unittest.mock import AsyncMock

        from backend.api.services.graph_service import GraphService

        sentinel = object()
        _patch_graph_database(monkeypatch, graph_router, sentinel)

        handler = AsyncMock(side_effect=RuntimeError("db down"))
        monkeypatch.setattr(graph_router, "_impl_get_edge", handler)

        with pytest.raises(RuntimeError, match="db down"):
            await GraphService().get_edge("e1")


# --------------------------------------------------------------------------- #
# 3. E2-A2：不存在/不可达 → None（仅 404 折叠）
# --------------------------------------------------------------------------- #


_NOT_FOUND_CASES = [
    ("get_node", ("n1",), {}),
    ("get_edge", ("e1",), {}),
    ("update_node", ("n1", {"type": "person"}), {}),
    ("update_edge", ("e1", {"relation_type": "knows"}), {}),
    ("shortest_path", ("n1", "n2"), {}),
]


@pytest.mark.parametrize(
    ("method_name", "args", "kwargs"), _NOT_FOUND_CASES, ids=[c[0] for c in _NOT_FOUND_CASES]
)
async def test_404_folds_to_none(monkeypatch, graph_router, method_name, args, kwargs):
    """5 个 Optional 返回方法：路由 404 → None（契约「不存在/不可达返回 None」）。"""
    from unittest.mock import AsyncMock

    from fastapi import HTTPException

    from backend.api.services.graph_service import GraphService

    sentinel = object()
    _patch_graph_database(monkeypatch, graph_router, sentinel)
    monkeypatch.setattr(
        graph_router,
        f"_impl_{method_name}",
        AsyncMock(side_effect=HTTPException(status_code=404, detail="不存在")),
    )

    assert await getattr(GraphService(), method_name)(*args, **kwargs) is None


@pytest.mark.parametrize(
    ("method_name", "args", "kwargs"), _NOT_FOUND_CASES, ids=[c[0] for c in _NOT_FOUND_CASES]
)
async def test_non_404_still_raises(monkeypatch, graph_router, method_name, args, kwargs):
    """非 404（500 等真实故障）不得折叠为 None。"""
    from unittest.mock import AsyncMock

    from fastapi import HTTPException

    from backend.api.services.graph_service import GraphService

    sentinel = object()
    _patch_graph_database(monkeypatch, graph_router, sentinel)
    monkeypatch.setattr(
        graph_router,
        f"_impl_{method_name}",
        AsyncMock(side_effect=HTTPException(status_code=500, detail="内部错误")),
    )

    with pytest.raises(HTTPException) as exc_info:
        await getattr(GraphService(), method_name)(*args, **kwargs)

    assert exc_info.value.status_code == 500


class _FakeNode:
    """带 ``to_dict`` 的最小节点替身（模拟 GraphNode 返回）。"""

    def __init__(self, data):
        self._data = data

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
    """最小图数据库替身：只暴露适配层会用到的 ``traversal`` / ``edges``。"""

    def __init__(self, nodes, edges):
        self.traversal = _FakeTraversal(nodes)
        self.edges = _FakeEdges(edges)
