"""图数据库 agent 作用域回归测试（A5/A6）。

覆盖修复点：
    - A6: ``SQLiteGraphStore`` 未向 nodes/edges/traversal 透传 agent_id，非 default
      agent 的节点落到 ``agent_id='default'`` 列，``create_relation`` 抛「源实体不存在」
    - A5: ``SemanticSearch._fallback_search`` 固定 ``get_database(self.config)``（default
      库）且 ``agent_id == "default"`` 时不过滤，导致回退检索查错库/跨 agent 泄漏
    - ``HybridQueryManager`` 三个方法不接受 agent_id，而路由已按 agent_id 调用

设计原则：
    - 用 ``tmp_path`` 构造 ``GraphConfig(database_path=...)``，不触碰 ``data/graph*.db``
    - 用 ``SimpleNamespace`` 组装等价于 ``GraphDatabase`` 的最小对象，避免全局注册表污染
"""

from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit


def _graph_parts(tmp_path, agent_id="agent_x"):
    """构造 Database + 三个 manager 的最小组合。"""
    from backend.core.graph.config import GraphConfig
    from backend.core.graph.database import Database
    from backend.core.graph.edges import EdgeManager
    from backend.core.graph.nodes import NodeManager
    from backend.core.graph.traversal import TraversalManager

    config = GraphConfig(database_path=str(tmp_path / "graph.db"))
    db = Database(config)
    db.initialize()
    gdb = SimpleNamespace(
        agent_id=agent_id,
        db=db,
        nodes=NodeManager(db, config),
        edges=EdgeManager(db, config),
        traversal=TraversalManager(db, config),
    )
    return config, db, gdb


def test_sqlite_graph_store_scopes_non_default_agent(tmp_path):
    """A6: 非 default agent 的实体/关系全链路可写、可查、可删。"""
    from backend.core.memory.graph_store import (
        Entity,
        GraphLibrary,
        Relation,
        SQLiteGraphStore,
    )

    _, db, gdb = _graph_parts(tmp_path, agent_id="agent_x")
    store = SQLiteGraphStore(gdb)
    try:
        alice = store.create_entity(
            Entity(entity_id="", name="Alice", entity_type="person"), GraphLibrary.USER
        )
        bob = store.create_entity(
            Entity(entity_id="", name="Bob", entity_type="person"), GraphLibrary.USER
        )

        # 修复前：create_relation 抛 ValueError（节点写在 default 列，按 agent_x 查不到）
        relation = store.create_relation(
            Relation(from_entity="Alice", to_entity="Bob", relation_type="knows"),
            GraphLibrary.USER,
        )
        assert relation.from_entity == alice.entity_id
        assert relation.to_entity == bob.entity_id

        # 所有行都归属 agent_x，不再落默认列
        rows = db.execute("SELECT DISTINCT agent_id FROM nodes")
        assert [row["agent_id"] for row in rows] == ["agent_x"]
        edge_rows = db.execute("SELECT DISTINCT agent_id FROM edges")
        assert [row["agent_id"] for row in edge_rows] == ["agent_x"]

        assert store.get_entity("Alice", GraphLibrary.USER).name == "Alice"
        related = store.find_related_entities("Alice", "knows", GraphLibrary.USER)
        assert [entity.name for entity in related] == ["Bob"]

        stats = store.get_stats(GraphLibrary.USER)
        assert stats == {"library": "user", "entity_count": 2, "relation_count": 1}

        exported = store.export(GraphLibrary.USER)
        assert {entity["name"] for entity in exported["entities"]} == {"Alice", "Bob"}

        assert store.delete_relation("Alice", "Bob", "knows", GraphLibrary.USER) is True
        assert store.delete_entity("Alice", GraphLibrary.USER, hard=True) is True
    finally:
        db.close()


def test_fallback_search_filters_by_agent(tmp_path, monkeypatch):
    """A5: 回退检索按 agent_id 取库并过滤，default 不再返回其他 agent 节点。"""
    from backend.core.graph.models import NodeCreate
    from backend.core.graph.semantic_search import SemanticSearch

    config, db, gdb = _graph_parts(tmp_path, agent_id="agent_a")
    gdb.nodes.create(
        NodeCreate(type="t", properties={}, text_content="alpha beta"),
        agent_id="agent_a",
    )
    gdb.nodes.create(
        NodeCreate(type="t", properties={}, text_content="alpha beta"),
        agent_id="agent_b",
    )

    captured = {}

    def fake_get_database(config=None, agent_id="default"):
        captured["agent_id"] = agent_id
        return db

    monkeypatch.setattr("backend.core.graph.database.get_database", fake_get_database)
    search = SemanticSearch(config)

    try:
        assert search._fallback_search("alpha", None, 10, None, "default") == []
        assert captured["agent_id"] == "default"

        results = search._fallback_search("alpha", None, 10, None, "agent_a")
        assert captured["agent_id"] == "agent_a"
        assert len(results) == 1
        assert results[0].node.agent_id == "agent_a"
    finally:
        db.close()


def test_hybrid_query_accepts_agent_id(tmp_path):
    """A5 关联：混查方法必须接受 agent_id（路由已按该参数调用）。"""
    from backend.core.graph.hybrid_query import HybridQueryManager

    class _FakeSemantic:
        def search(self, **kwargs):
            return []

    config, db, _ = _graph_parts(tmp_path, agent_id="agent_x")
    hybrid = HybridQueryManager(db, _FakeSemantic(), config)
    try:
        assert hybrid.semantic_neighbors("missing-node", agent_id="agent_x") == []
        assert hybrid.filtered_semantic_search("q", agent_id="agent_x") == []
        assert hybrid.semantic_path_discovery("a", "b", agent_id="agent_x") == []
    finally:
        db.close()
