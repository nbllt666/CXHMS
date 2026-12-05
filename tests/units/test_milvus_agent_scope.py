"""MilvusLiteVectorStore per-agent 集合隔离单元测试。

背景：
    修复前五类方法虽已接受 ``agent_id`` 参数，但实现全部落在同一个
    ``self.collection_name`` 上——主键 ``id = memory_id``，而各 agent 的 SQLite
    表 id 独立自增，导致不同 agent 的记忆互相覆盖；``search_similar`` 里
    ``agent_id != "default"`` 的分支又让 default agent 检索时看到全部 agent 的向量。
    修复后隔离改由「集合边界」承担。

覆盖点：
    1. 集合命名：default/空值回退历史集合、非法字符替换、数字开头加 ``agent_`` 前缀
    2. add 在 agent 作用域集合内「先删后插」（断言 delete / insert / query 的 collection_name）
    3. 不同 agent 写入互不相同的集合（不再互相覆盖）
    4. delete / get / check / search 命中各自 agent 集合
    5. search 的过滤表达式不再包含 agent_id（历史数据缺该字段）
    6. default 路径不新建集合、不触发 list_collections
    7. 集合懒创建 + 实例缓存：同一 agent 连续调用只检查一次
    8. get_collection_info / clear_collection 走作用域集合
    9. 插入失败回填落在 agent 作用域集合内
    10. 契约继承：MilvusLiteVectorStore 是 VectorStoreBase 的子类
    11. delete_agent_collection：default 禁删、普通 agent drop 作用域集合并清缓存、异常返回 False

设计原则：
    全部使用 ``object.__new__(MilvusLiteVectorStore)`` + ``MagicMock`` 构造裸实例，
    **绝不连接真实 pymilvus / Milvus Lite**。
"""

from unittest.mock import MagicMock

import pytest

pytestmark = pytest.mark.unit


# --------------------------------------------------------------------------- #
# 测试辅助构造
# --------------------------------------------------------------------------- #


def _make_milvus_store(client: MagicMock = None) -> "object":
    """构造裸 MilvusLiteVectorStore（不触发真实客户端初始化）。

    Args:
        client: 伪 MilvusClient；为空时新建 MagicMock

    Returns:
        MilvusLiteVectorStore 裸实例
    """
    from backend.core.memory.milvus_lite_store import MilvusLiteVectorStore

    store = object.__new__(MilvusLiteVectorStore)
    store.collection_name = "memory_vectors"
    store.vector_size = 4
    store._client = client if client is not None else MagicMock()
    return store


# --------------------------------------------------------------------------- #
# 1: 集合命名
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("agent_id", ["default", "", None])
def test_collection_name_falls_back_to_history_collection(agent_id):
    """default / 空值 → 回退历史集合名（保持向后兼容，不产生新集合）。"""
    store = _make_milvus_store()

    assert store._collection_name_for_agent(agent_id) == "memory_vectors"


def test_collection_name_replaces_illegal_characters():
    """非法字符（空格 / 斜杠 / 连字符 / 点）一律替换为下划线。"""
    store = _make_milvus_store()

    assert store._collection_name_for_agent("agent A/1-2.3") == "memory_vectors_agent_A_1_2_3"


def test_collection_name_prefixes_agent_when_starts_with_digit():
    """数字开头必须加 ``agent_`` 前缀（Milvus 集合名须以字母或下划线开头）。"""
    store = _make_milvus_store()

    assert store._collection_name_for_agent("123abc") == "memory_vectors_agent_123abc"


# --------------------------------------------------------------------------- #
# 2 & 3: add 在 agent 集合内先删后插；不同 agent 集合互不相同
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_add_uses_agent_scoped_collection_with_delete_before_insert():
    """add：集合懒创建 → 先删 → 后插，三步全部落在同一 agent 作用域集合内。"""
    calls = []
    client = MagicMock()
    client.list_collections.return_value = []  # 集合不存在 → 触发懒创建
    client.query.return_value = []  # 无旧实体（回滚材料为空）
    client.delete.side_effect = lambda **kwargs: calls.append(
        ("delete", kwargs["collection_name"])
    )
    client.insert.side_effect = lambda **kwargs: calls.append(
        ("insert", kwargs["collection_name"])
    )
    store = _make_milvus_store(client)

    result = await store.add_memory_vector(1, "内容", [0.1] * 4, agent_id="agent-a")

    assert result is True
    assert calls == [
        ("delete", "memory_vectors_agent_a"),
        ("insert", "memory_vectors_agent_a"),
    ], "必须先删后插，且两步都在 agent-a 的集合内"
    # 回滚材料取回同样限定在作用域集合内
    assert client.query.call_args.kwargs["collection_name"] == "memory_vectors_agent_a"
    # 懒创建只建 agent-a 的集合
    created = [c.kwargs["collection_name"] for c in client.create_collection.call_args_list]
    assert created == ["memory_vectors_agent_a"]


@pytest.mark.asyncio
async def test_add_isolates_different_agents():
    """不同 agent 的同一 memory_id 写入不同集合，不再互相覆盖。"""
    client = MagicMock()
    client.list_collections.return_value = []
    store = _make_milvus_store(client)

    await store.add_memory_vector(1, "a 的内容", [0.1] * 4, agent_id="agent-a")
    await store.add_memory_vector(1, "b 的内容", [0.2] * 4, agent_id="agent-b")

    inserted_collections = [
        c.kwargs["collection_name"] for c in client.insert.call_args_list
    ]
    assert inserted_collections == [
        "memory_vectors_agent_a",
        "memory_vectors_agent_b",
    ], "同一 memory_id 在不同 agent 下必须落入不同集合"


# --------------------------------------------------------------------------- #
# 4 & 5: delete / get / check / search 命中各自 agent 集合
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_delete_hits_agent_scoped_collection():
    """delete：删除请求的 collection_name 为 agent 作用域集合。"""
    client = MagicMock()
    client.list_collections.return_value = ["memory_vectors_agent_a"]
    store = _make_milvus_store(client)

    result = await store.delete_by_memory_id(3, agent_id="agent-a")

    assert result is True
    assert client.delete.call_args.kwargs["collection_name"] == "memory_vectors_agent_a"
    assert client.delete.call_args.kwargs["ids"] == [3]


@pytest.mark.asyncio
async def test_get_and_check_hit_agent_scoped_collection():
    """get / check：查询限定在 agent 作用域集合内。"""
    client = MagicMock()
    client.list_collections.return_value = ["memory_vectors_agent_b"]
    client.query.return_value = [
        {"id": 4, "content": "内容", "memory_id": 4, "created_at": "2026-01-01T00:00:00"}
    ]
    store = _make_milvus_store(client)

    entity = await store.get_vector_by_id(4, agent_id="agent-b")
    exists = await store.check_exists(4, agent_id="agent-b")

    assert entity is not None and entity["memory_id"] == 4
    assert exists is True
    assert client.query.call_args.kwargs["collection_name"] == "memory_vectors_agent_b"


@pytest.mark.asyncio
async def test_search_hits_agent_scoped_collection_without_agent_filter():
    """search：命中 agent 作用域集合，且过滤表达式只含 memory_type（不含 agent_id）。"""
    client = MagicMock()
    client.list_collections.return_value = ["memory_vectors_agent_a"]
    # COSINE 度量下 distance 即相似度（越大越相似）
    client.search.return_value = [
        [{"id": 9, "distance": 0.9, "entity": {"content": "命中内容", "memory_id": 9}}]
    ]
    store = _make_milvus_store(client)

    results = await store.search_similar(
        [0.1] * 4, agent_id="agent-a", memory_type="long_term"
    )

    assert len(results) == 1 and results[0]["memory_id"] == 9
    kwargs = client.search.call_args.kwargs
    assert kwargs["collection_name"] == "memory_vectors_agent_a"
    assert kwargs["filter"] == 'type == "long_term"', "隔离由集合边界承担，表达式只保留 memory_type"
    assert "agent_id" not in kwargs["filter"], "不得再追加 agent_id 过滤（历史数据缺该字段）"


@pytest.mark.asyncio
async def test_search_without_memory_type_has_no_filter():
    """search：未指定 memory_type 时不构造过滤表达式（也不追加 agent_id）。"""
    client = MagicMock()
    client.list_collections.return_value = ["memory_vectors_agent_a"]
    client.search.return_value = [[]]
    store = _make_milvus_store(client)

    await store.search_similar([0.1] * 4, agent_id="agent-a")

    assert "filter" not in client.search.call_args.kwargs, "无过滤条件时不得传 filter"


# --------------------------------------------------------------------------- #
# 6: default 路径保持原行为（不新建集合）
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_default_agent_does_not_create_new_collection():
    """default 路径：不建集合、不 list_collections，读写仍落在历史集合。"""
    client = MagicMock()
    store = _make_milvus_store(client)

    result = await store.add_memory_vector(1, "内容", [0.1] * 4)  # agent_id 默认 default

    assert result is True
    client.create_collection.assert_not_called()
    client.list_collections.assert_not_called()
    assert client.delete.call_args.kwargs["collection_name"] == "memory_vectors"
    assert client.insert.call_args.kwargs["collection_name"] == "memory_vectors"


# --------------------------------------------------------------------------- #
# 7: 懒创建 + 实例缓存
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_agent_collection_is_lazily_created_and_cached():
    """同一 agent 连续两次调用只做一次 list_collections / create_collection。"""
    client = MagicMock()
    client.list_collections.return_value = []
    store = _make_milvus_store(client)

    await store.delete_by_memory_id(1, agent_id="agent-a")
    await store.delete_by_memory_id(2, agent_id="agent-a")

    assert client.list_collections.call_count == 1, "已创建集合应命中实例缓存"
    assert client.create_collection.call_count == 1


# --------------------------------------------------------------------------- #
# 8: get_collection_info / clear_collection
# --------------------------------------------------------------------------- #


def test_collection_info_is_agent_scoped():
    """get_collection_info：统计与回显的集合名均为 agent 作用域集合。"""
    client = MagicMock()
    client.get_collection_stats.return_value = {"row_count": 7}
    store = _make_milvus_store(client)

    info = store.get_collection_info("agent-a")

    assert info["collection_name"] == "memory_vectors_agent_a"
    assert info["row_count"] == 7
    assert info["dimension"] == 4
    assert (
        client.get_collection_stats.call_args.kwargs["collection_name"]
        == "memory_vectors_agent_a"
    )


def test_clear_collection_is_agent_scoped():
    """clear_collection：drop 的是 agent 作用域集合（不影响其他 agent 与历史集合）。"""
    client = MagicMock()
    client.list_collections.return_value = ["memory_vectors_agent_a"]
    store = _make_milvus_store(client)

    assert store.clear_collection("agent-a") is True
    assert client.drop_collection.call_args.kwargs["collection_name"] == "memory_vectors_agent_a"


def test_default_collection_info_falls_back_to_history_collection():
    """default 路径对照：get_collection_info('default') 仍指向历史集合。"""
    client = MagicMock()
    client.get_collection_stats.return_value = {"row_count": 1}
    store = _make_milvus_store(client)

    assert store.get_collection_info("default")["collection_name"] == "memory_vectors"
    assert client.get_collection_stats.call_args.kwargs["collection_name"] == "memory_vectors"


# --------------------------------------------------------------------------- #
# 9: 回填落在 agent 作用域集合内
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_rollback_inserts_back_into_agent_scoped_collection():
    """插入失败回填：两次 insert 的 collection_name 均为该 agent 作用域集合。"""
    inserted_collections = []
    client = MagicMock()
    client.list_collections.return_value = []
    client.query.return_value = [
        {
            "id": 5,
            "vector": [9.9, 9.8],
            "content": "旧内容",
            "memory_id": 5,
            "created_at": "2026-01-01T00:00:00",
            "agent_id": "agent-a",
        }
    ]

    def _insert(**kwargs):
        inserted_collections.append(kwargs["collection_name"])
        if len(inserted_collections) == 1:
            raise RuntimeError("模拟插入失败")

    client.insert.side_effect = _insert
    store = _make_milvus_store(client)

    result = await store.add_memory_vector(5, "新内容", [0.1] * 4, agent_id="agent-a")

    assert result is False
    assert inserted_collections == [
        "memory_vectors_agent_a",
        "memory_vectors_agent_a",
    ], "回填必须落回该 agent 的集合（否则会污染其他 agent）"


# --------------------------------------------------------------------------- #
# 10 & 11: 契约继承 + delete_agent_collection
# --------------------------------------------------------------------------- #


def test_milvus_store_inherits_vector_store_base():
    """契约继承：MilvusLiteVectorStore 必须是 VectorStoreBase 的子类（签名对齐的前提）。"""
    from backend.core.memory.milvus_lite_store import MilvusLiteVectorStore
    from backend.core.memory.vector_store import VectorStoreBase

    store = _make_milvus_store()

    assert isinstance(store, VectorStoreBase)


def test_delete_agent_collection_skips_default_and_drops_nothing():
    """default / 空值：历史集合禁删，返回 False 且从不调用 drop_collection。"""
    client = MagicMock()
    store = _make_milvus_store(client)

    assert store.delete_agent_collection("default") is False
    assert store.delete_agent_collection("") is False
    client.drop_collection.assert_not_called()


def test_delete_agent_collection_drops_scoped_collection_and_clears_cache():
    """普通 agent：drop 作用域集合，并从「已确认存在」缓存中移除该集合名。"""
    client = MagicMock()
    store = _make_milvus_store(client)
    store._ensured_collections = {"memory_vectors_agent_a", "memory_vectors_agent_b"}

    assert store.delete_agent_collection("agent-a") is True

    assert client.drop_collection.call_args.kwargs["collection_name"] == "memory_vectors_agent_a"
    assert "memory_vectors_agent_a" not in store._ensured_collections, "缓存须失效，后续写入重新懒创建"
    assert "memory_vectors_agent_b" in store._ensured_collections, "其他 agent 的缓存不得被误删"


def test_delete_agent_collection_returns_false_on_drop_failure():
    """drop 抛异常：仅记 warning 并返回 False（不向上抛，不谎报成功）。"""
    client = MagicMock()
    client.drop_collection.side_effect = RuntimeError("模拟 drop 失败")
    store = _make_milvus_store(client)
    store._ensured_collections = {"memory_vectors_agent_a"}

    assert store.delete_agent_collection("agent-a") is False
    assert "memory_vectors_agent_a" in store._ensured_collections, "失败不得清理缓存（集合实际仍在）"
