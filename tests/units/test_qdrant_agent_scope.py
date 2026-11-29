"""Qdrant per-agent 集合隔离单元测试。

背景：
    契约已冻结 ``agent_id: str = "default"``，但 qdrant 实现此前把所有 agent 的向量
    写入同一个集合、且以 ``memory_id`` 作主键 upsert —— 不同 agent 的同 id 向量会
    互相覆盖；``search_similar`` 还依赖 ``agent_id`` 字段过滤（default 时不过滤）。
    本次把隔离下沉到**集合边界**：每个 agent 一个集合，检索条件只保留 ``memory_type``。

覆盖点：
    1. 集合命名：default / 空 / None 回退历史集合；非法字符替换为 ``_``；
       数字开头补 ``agent_`` 前缀。
    2. ``add_memory_vector`` 的 ``collection_name`` 命中各自 agent，且 payload 写入 agent_id。
    3. ``search_similar`` 的 ``collection_name`` 命中各自 agent，且过滤条件**不含** agent_id。
    4. ``delete_by_memory_id`` / ``get_vector_by_id``（含 ``check_exists``）走作用域集合。
    5. default 路径不新建集合（不调用 ``get_collections`` / ``create_collection``）。
    6. 懒创建按 agent 缓存：同一 agent 第二次写入不再探测 ``get_collections``。
    7. ``get_collection_info`` / ``clear_collection`` 走作用域集合。

设计原则：
    - 裸实例用 ``object.__new__(QdrantVectorStore)`` 构造，不触发真实 Qdrant 初始化。
    - 本环境未安装 ``qdrant_client``，故用 stub 模块注入 ``sys.modules``，
      **绝不连接任何真实 Qdrant 服务**。
"""

import sys
from types import ModuleType
from unittest.mock import MagicMock

import pytest

pytestmark = pytest.mark.unit


# --------------------------------------------------------------------------- #
# qdrant_client stub（本环境未安装真实依赖）
# --------------------------------------------------------------------------- #


class _PointStruct:
    """``qdrant_client.models.PointStruct`` 的最小替身。"""

    def __init__(self, id=None, vector=None, payload=None):
        self.id = id
        self.vector = vector
        self.payload = payload


class _VectorParams:
    """``qdrant_client.models.VectorParams`` 的最小替身。"""

    def __init__(self, size=None, distance=None):
        self.size = size
        self.distance = distance


class _Distance:
    """``qdrant_client.models.Distance`` 的最小替身。"""

    COSINE = "Cosine"


class _MatchValue:
    """``qdrant_client.models.MatchValue`` 的最小替身。"""

    def __init__(self, value=None):
        self.value = value


class _FieldCondition:
    """``qdrant_client.models.FieldCondition`` 的最小替身。"""

    def __init__(self, key=None, match=None):
        self.key = key
        self.match = match


class _Filter:
    """``qdrant_client.models.Filter`` 的最小替身。"""

    def __init__(self, must=None):
        self.must = must


@pytest.fixture
def fake_qdrant(monkeypatch):
    """注入 ``qdrant_client`` / ``qdrant_client.models`` stub 模块。

    Returns:
        带全部替身类的伪 models 模块（供断言 payload / 过滤条件使用）。
    """
    models = ModuleType("qdrant_client.models")
    models.PointStruct = _PointStruct
    models.VectorParams = _VectorParams
    models.Distance = _Distance
    models.MatchValue = _MatchValue
    models.FieldCondition = _FieldCondition
    models.Filter = _Filter

    package = ModuleType("qdrant_client")
    package.models = models

    monkeypatch.setitem(sys.modules, "qdrant_client", package)
    monkeypatch.setitem(sys.modules, "qdrant_client.models", models)
    return models


def _make_bare_store():
    """构造裸 QdrantVectorStore（``_client`` 用 MagicMock 伪造，不连真实服务）。

    Returns:
        (QdrantVectorStore 裸实例, 伪 client)
    """
    from backend.core.memory.vector_store import QdrantVectorStore

    store = object.__new__(QdrantVectorStore)
    store.collection_name = "memory_vectors"
    store.vector_size = 4
    store.embedding_model = None
    store._known_collections = set()
    client = MagicMock()
    store._client = client
    return store, client


# --------------------------------------------------------------------------- #
# 1: 集合命名
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("agent_id", ["default", "", None])
def test_collection_name_falls_back_to_history_collection(agent_id):
    """default / 空 / None 一律回退历史集合名（保证存量数据可读）。"""
    store, _ = _make_bare_store()

    assert store._collection_name_for_agent(agent_id) == "memory_vectors"


def test_collection_name_replaces_illegal_chars():
    """非法字符（路径分隔符 / 空格 / 连字符）统一替换为 ``_``。"""
    store, _ = _make_bare_store()

    assert store._collection_name_for_agent("a/b c-d") == "memory_vectors_a_b_c_d"


def test_collection_name_prefixes_agent_when_starting_with_digit():
    """数字开头的 agent_id 需补 ``agent_`` 前缀（集合名段首须为字母/下划线）。"""
    store, _ = _make_bare_store()

    assert store._collection_name_for_agent("123abc") == "memory_vectors_agent_123abc"


def test_collection_name_keeps_leading_underscore():
    """下划线开头不补前缀（符合「首字符为字母或下划线」的规则）。"""
    store, _ = _make_bare_store()

    assert store._collection_name_for_agent("_hidden") == "memory_vectors__hidden"


# --------------------------------------------------------------------------- #
# 2: upsert 命中 agent 集合
# --------------------------------------------------------------------------- #


async def test_add_memory_vector_upserts_into_agent_collection(fake_qdrant):
    """``add_memory_vector(agent_id='agent-b')`` 的 upsert 打在 agent-b 集合，payload 带 agent_id。"""
    store, client = _make_bare_store()

    ok = await store.add_memory_vector(
        memory_id=1, content="内容", embedding=[0.1] * 4, agent_id="agent-b"
    )

    assert ok is True
    kwargs = client.upsert.call_args.kwargs
    assert kwargs["collection_name"] == "memory_vectors_agent_b", "必须写入该 agent 的作用域集合"
    assert kwargs["points"][0].payload["agent_id"] == "agent-b", "payload 必须记录 agent_id"


async def test_add_memory_vector_default_uses_history_collection(fake_qdrant):
    """default agent 写入历史集合（不新建集合，保持现有行为）。"""
    store, client = _make_bare_store()

    ok = await store.add_memory_vector(memory_id=2, content="内容", embedding=[0.1] * 4)

    assert ok is True
    assert client.upsert.call_args.kwargs["collection_name"] == "memory_vectors"
    client.get_collections.assert_not_called()
    client.create_collection.assert_not_called()


async def test_add_memory_vector_lazily_creates_agent_collection_once(fake_qdrant):
    """懒创建 + 实例缓存：同一 agent 第二次写入不再探测集合列表。"""
    store, client = _make_bare_store()

    await store.add_memory_vector(memory_id=1, content="a", embedding=[0.1] * 4, agent_id="agent-b")
    await store.add_memory_vector(memory_id=2, content="b", embedding=[0.1] * 4, agent_id="agent-b")

    assert client.get_collections.call_count == 1, "第二次写入应命中实例缓存"
    assert client.create_collection.call_count == 1, "同一 agent 集合只创建一次"


# --------------------------------------------------------------------------- #
# 3: search 命中 agent 集合且不含 agent_id 过滤
# --------------------------------------------------------------------------- #


async def test_search_similar_uses_agent_collection(fake_qdrant):
    """``search_similar(agent_id='agent-b')`` 在 agent-b 集合内检索。"""
    store, client = _make_bare_store()

    await store.search_similar([0.1] * 4, agent_id="agent-b")

    assert client.search.call_args.kwargs["collection_name"] == "memory_vectors_agent_b"


async def test_search_similar_default_uses_history_collection(fake_qdrant):
    """default agent 检索历史集合。"""
    store, client = _make_bare_store()

    await store.search_similar([0.1] * 4)

    assert client.search.call_args.kwargs["collection_name"] == "memory_vectors"


async def test_search_similar_filter_excludes_agent_id(fake_qdrant):
    """过滤条件只保留 memory_type，不得追加 agent_id（隔离由集合边界承担）。"""
    store, client = _make_bare_store()

    await store.search_similar([0.1] * 4, memory_type="long_term", agent_id="agent-b")

    query_filter = client.search.call_args.kwargs["query_filter"]
    assert query_filter is not None
    keys = [condition.key for condition in query_filter.must]
    assert keys == ["type"], "过滤条件必须只含 memory_type"
    assert "agent_id" not in keys, "per-agent 集合已隔离，不得再按 agent_id 过滤"


async def test_search_similar_without_memory_type_has_no_filter(fake_qdrant):
    """无 memory_type 时：非 default agent 也不构造任何过滤条件（旧实现会加 agent_id）。"""
    store, client = _make_bare_store()

    await store.search_similar([0.1] * 4, agent_id="agent-b")

    assert client.search.call_args.kwargs["query_filter"] is None


# --------------------------------------------------------------------------- #
# 4: delete / get / check 走作用域集合
# --------------------------------------------------------------------------- #


async def test_delete_by_memory_id_uses_agent_collection(fake_qdrant):
    """``delete_by_memory_id`` 只删该 agent 集合内的点。"""
    store, client = _make_bare_store()

    ok = await store.delete_by_memory_id(1, agent_id="agent-b")

    assert ok is True
    kwargs = client.delete_points.call_args.kwargs
    assert kwargs["collection_name"] == "memory_vectors_agent_b"
    assert kwargs["points"] == [1]


async def test_get_vector_by_id_uses_agent_collection(fake_qdrant):
    """``get_vector_by_id`` 在该 agent 集合内按 memory_id 查询。"""
    store, client = _make_bare_store()

    await store.get_vector_by_id(5, agent_id="agent-b")

    kwargs = client.search.call_args.kwargs
    assert kwargs["collection_name"] == "memory_vectors_agent_b"
    assert [c.key for c in kwargs["query_filter"].must] == ["memory_id"]


async def test_check_exists_uses_agent_collection(fake_qdrant):
    """``check_exists`` 透传 agent_id —— 跨 agent 的同 id 点不得互相命中。"""
    store, client = _make_bare_store()

    await store.check_exists(5, agent_id="agent-b")

    assert client.search.call_args.kwargs["collection_name"] == "memory_vectors_agent_b"


# --------------------------------------------------------------------------- #
# 5: 信息查询 / 清空走作用域集合
# --------------------------------------------------------------------------- #


def test_get_collection_info_uses_agent_collection(fake_qdrant):
    """``get_collection_info(agent_id)`` 读取该 agent 集合信息。"""
    store, client = _make_bare_store()

    info = store.get_collection_info("agent-b")

    client.get_collection.assert_called_once_with("memory_vectors_agent_b")
    assert info["collection_name"] == "memory_vectors_agent_b"
    assert info["agent_id"] == "agent-b"


def test_clear_collection_uses_default_collection(fake_qdrant):
    """``clear_collection()`` 清空历史集合（default 保持现有行为）。"""
    store, client = _make_bare_store()

    ok = store.clear_collection()

    assert ok is True
    assert client.delete_points.call_args.kwargs["collection_name"] == "memory_vectors"


def test_clear_collection_uses_agent_collection(fake_qdrant):
    """``clear_collection(agent_id)`` 只清空该 agent 集合。"""
    store, client = _make_bare_store()

    ok = store.clear_collection("agent-b")

    assert ok is True
    assert client.delete_points.call_args.kwargs["collection_name"] == "memory_vectors_agent_b"
