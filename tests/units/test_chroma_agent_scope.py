"""``ChromaVectorStore`` per-agent 集合隔离单元测试。

背景：
    ``VectorStoreBase`` 契约中 add / search / delete / get / check 五类方法均接收
    ``agent_id``（语义为「该 agent 的向量空间」），但 chroma 实现此前始终写入同一个
    ``self._collection``。各 agent 的记忆在 SQLite 中 id 独立自增，用同一 id 写入同一
    集合会互相覆盖，故按 agent 拆分集合边界。

覆盖点：
    1. 集合命名：default / 空串回退历史集合名；非法字符替换为 ``_``；数字开头补 ``agent_`` 前缀。
    2. add / delete / get / search / check_exists 分别命中各自 agent 的集合，
       default 集合不被触碰。
    3. default 路径不新建集合（``_client.get_or_create_collection`` 从未被调用）。
    4. 作用域集合句柄按集合名缓存，同一 agent 重复调用只创建一次。
    5. 插入失败回填写回同一作用域集合（不回填到 default）。
    6. ``get_collection_info`` / ``clear_collection`` 走作用域集合。
    7. search 不追加 ``agent_id`` 元数据过滤（``where`` 仅为 memory_type 服务）。
    8. ``ChromaVectorStore`` 继承 ``VectorStoreBase``；``delete_agent_collection`` 拒绝
       default、删除作用域集合并清理句柄缓存、异常时返回 False。

设计原则：
    - 全部使用 ``unittest.mock`` 伪造，**绝不连接真实 chromadb**。
    - 裸实例用 ``object.__new__`` 构造，不触发真实初始化。
"""

from unittest.mock import MagicMock

import pytest

pytestmark = pytest.mark.unit


# --------------------------------------------------------------------------- #
# 测试辅助构造
# --------------------------------------------------------------------------- #


def _make_scoped_store():
    """构造裸 ChromaVectorStore（default 集合与 per-agent 集合均为 MagicMock）。

    ``_client.get_or_create_collection`` 固定返回同一个伪 agent 集合，便于断言
    「操作落在作用域集合而非 default 集合」。

    Returns:
        (store, default 集合, agent 集合, 伪 client)
    """
    from backend.core.memory.chroma_store import ChromaVectorStore

    store = object.__new__(ChromaVectorStore)
    store.collection_name = "memory_vectors"
    store.db_path = "chroma_db"

    default_collection = MagicMock()
    default_collection.get.return_value = {"ids": []}  # 无旧实体：不触发回填
    agent_collection = MagicMock()
    agent_collection.get.return_value = {"ids": []}

    client = MagicMock()
    client.get_or_create_collection.return_value = agent_collection

    store._collection = default_collection
    store._client = client
    store._agent_collections = {}
    return store, default_collection, agent_collection, client


# --------------------------------------------------------------------------- #
# 1: 集合命名
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "agent_id, expected",
    [
        ("default", "memory_vectors"),  # default 回退历史集合名
        ("", "memory_vectors"),  # 空串同样回退历史集合名
        (None, "memory_vectors"),  # None 视为未指定
        ("agent-b", "memory_vectors_agent_b"),  # 连字符替换为下划线
        ("user@x.com", "memory_vectors_user_x_com"),  # 多点/符号连续替换
        ("123abc", "memory_vectors_agent_123abc"),  # 数字开头补前缀
        ("_private", "memory_vectors__private"),  # 下划线开头合法，不加前缀
    ],
)
def test_collection_name_for_agent(agent_id, expected):
    """集合名解析：default 回退 / 非法字符替换 / 数字开头补 ``agent_`` 前缀。"""
    store, _, _, _ = _make_scoped_store()

    assert store._collection_name_for_agent(agent_id) == expected


def test_collection_for_agent_falls_back_to_history_collection():
    """default 直取历史集合句柄，且不创建任何新集合。"""
    store, default_collection, _, client = _make_scoped_store()

    assert store._collection_for_agent() is default_collection
    assert store._collection_for_agent("default") is default_collection
    client.get_or_create_collection.assert_not_called()


def test_collection_for_agent_returns_none_when_client_unavailable():
    """客户端不可用时，非 default 作用域返回 None（default 仍返回历史句柄）。"""
    store, default_collection, _, _ = _make_scoped_store()
    store._client = None

    assert store._collection_for_agent("agent-b") is None
    assert store._collection_for_agent() is default_collection


# --------------------------------------------------------------------------- #
# 2 & 3: 五类方法命中各自集合；default 不新建集合
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_add_writes_to_agent_collection():
    """add：写入该 agent 的作用域集合，default 集合不被写入。"""
    store, default_collection, agent_collection, client = _make_scoped_store()

    result = await store.add_memory_vector(
        memory_id=1, content="内容", embedding=[0.1, 0.2], agent_id="agent-b"
    )

    assert result is True
    agent_collection.add.assert_called_once()
    default_collection.add.assert_not_called()
    assert client.get_or_create_collection.call_args.kwargs["name"] == "memory_vectors_agent_b"
    # metadatas 结构保持不变，仍带 agent_id 字段
    written = agent_collection.add.call_args.kwargs["metadatas"][0]
    assert written["agent_id"] == "agent-b"


@pytest.mark.asyncio
async def test_add_uses_metadata_agent_id_as_scope():
    """add：metadata 中显式声明的 agent_id 决定写入集合（与落库字段保持一致）。"""
    store, default_collection, _, client = _make_scoped_store()

    await store.add_memory_vector(
        memory_id=1, content="内容", embedding=[0.1], metadata={"agent_id": "agent-c"}
    )

    assert client.get_or_create_collection.call_args.kwargs["name"] == "memory_vectors_agent_c"
    default_collection.add.assert_not_called()


@pytest.mark.asyncio
async def test_delete_hits_agent_collection():
    """delete：仅在该 agent 的作用域集合内按 id 删除。"""
    store, default_collection, agent_collection, _ = _make_scoped_store()

    result = await store.delete_by_memory_id(1, agent_id="agent-b")

    assert result is True
    agent_collection.delete.assert_called_once_with(ids=["1"])
    default_collection.delete.assert_not_called()


@pytest.mark.asyncio
async def test_get_hits_agent_collection():
    """get：从该 agent 的作用域集合读取实体。"""
    store, default_collection, agent_collection, _ = _make_scoped_store()
    agent_collection.get.return_value = {
        "ids": ["7"],
        "documents": ["agent 内容"],
        "metadatas": [{"memory_id": 7}],
        "embeddings": [[0.5, 0.6]],
    }

    result = await store.get_vector_by_id(7, agent_id="agent-b")

    assert result["id"] == 7
    assert result["content"] == "agent 内容"
    assert result["embedding"] == [0.5, 0.6]
    default_collection.get.assert_not_called()


@pytest.mark.asyncio
async def test_search_hits_agent_collection():
    """search：在该 agent 的作用域集合内检索，且不追加 agent_id 元数据过滤。"""
    store, default_collection, agent_collection, _ = _make_scoped_store()
    agent_collection.query.return_value = {
        "ids": [["3"]],
        "documents": [["命中内容"]],
        "metadatas": [[{"type": "long_term"}]],
        "distances": [[0.2]],
    }

    results = await store.search_similar([0.1, 0.2], agent_id="agent-b")

    assert len(results) == 1
    assert results[0]["memory_id"] == 3
    assert results[0]["score"] == pytest.approx(0.8)
    agent_collection.query.assert_called_once()
    default_collection.query.assert_not_called()
    # 隔离由集合边界承担：历史数据缺 agent_id 字段不会被误排除
    assert agent_collection.query.call_args.kwargs["where"] is None


@pytest.mark.asyncio
async def test_check_exists_hits_agent_collection():
    """check_exists：存在性判断只看该 agent 的作用域集合。"""
    store, default_collection, agent_collection, _ = _make_scoped_store()
    agent_collection.get.return_value = {"ids": ["9"]}

    assert await store.check_exists(9, agent_id="agent-b") is True
    agent_collection.get.assert_called_once_with(ids=["9"])
    default_collection.get.assert_not_called()


@pytest.mark.asyncio
async def test_default_agent_never_creates_new_collection():
    """default 路径：五类方法全部走历史集合，``get_or_create_collection`` 从未被调用。"""
    store, default_collection, _, client = _make_scoped_store()
    default_collection.query.return_value = {
        "ids": [["5"]],
        "documents": [["历史内容"]],
        "metadatas": [[{"memory_id": 5}]],
        "distances": [[0.1]],
    }
    default_collection.get.side_effect = [{"ids": []}, {"ids": ["5"]}, {"ids": ["5"]}]

    await store.add_memory_vector(memory_id=5, content="历史内容", embedding=[0.1])
    await store.search_similar([0.1])
    await store.delete_by_memory_id(5)
    await store.get_vector_by_id(5)
    await store.check_exists(5)

    client.get_or_create_collection.assert_not_called()
    default_collection.add.assert_called_once()
    default_collection.query.assert_called_once()
    # 两次 delete：一次来自 add 内部的「先删后插」，一次来自显式 delete 调用
    assert default_collection.delete.call_count == 2


@pytest.mark.asyncio
async def test_empty_embedding_does_not_create_agent_collection():
    """空向量防御：无效写入不得顺带创建空的 per-agent 集合。"""
    store, _, agent_collection, client = _make_scoped_store()

    result = await store.add_memory_vector(
        memory_id=1, content="内容", embedding=None, agent_id="agent-b"
    )

    assert result is False
    client.get_or_create_collection.assert_not_called()
    agent_collection.add.assert_not_called()


# --------------------------------------------------------------------------- #
# 4: 作用域集合句柄缓存
# --------------------------------------------------------------------------- #


def test_collection_handle_cached_per_agent():
    """缓存：同一 agent 重复获取只创建一次；不同 agent 各自创建一次。"""
    store, _, agent_collection, client = _make_scoped_store()

    first = store._collection_for_agent("agent-b")
    second = store._collection_for_agent("agent-b")

    assert first is second is agent_collection
    assert client.get_or_create_collection.call_count == 1

    store._collection_for_agent("agent-c")
    assert client.get_or_create_collection.call_count == 2


# --------------------------------------------------------------------------- #
# 5: 回填写回同一作用域集合
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_rollback_restores_into_agent_collection():
    """回滚：插入失败后的旧实体回填到该 agent 的作用域集合，不落到 default。"""
    store, default_collection, agent_collection, _ = _make_scoped_store()
    agent_collection.get.return_value = {
        "ids": ["1"],
        "documents": ["旧内容"],
        "metadatas": [{"memory_id": 1}],
        "embeddings": [[9.9, 9.8]],
    }
    added = []

    def _fail_first(**kwargs):
        added.append(kwargs["embeddings"][0])
        if len(added) == 1:
            raise RuntimeError("模拟插入失败")

    agent_collection.add.side_effect = _fail_first

    result = await store.add_memory_vector(
        memory_id=1, content="新内容", embedding=[0.1, 0.2], agent_id="agent-b"
    )

    assert result is False
    assert len(added) == 2, "应发生「插入失败 → 回填旧向量」两次 add"
    assert added[1] == [9.9, 9.8], "回填的必须是删除前的旧向量"
    default_collection.add.assert_not_called()
    default_collection.delete.assert_not_called()


# --------------------------------------------------------------------------- #
# 6: get_collection_info / clear_collection 走作用域集合
# --------------------------------------------------------------------------- #


def test_get_collection_info_reports_agent_scope():
    """统计信息：非 default 时报告作用域集合名与计数。"""
    store, default_collection, agent_collection, _ = _make_scoped_store()
    agent_collection.count.return_value = 3

    info = store.get_collection_info(agent_id="agent-b")

    assert info["status"] == "available"
    assert info["name"] == "memory_vectors_agent_b"
    assert info["count"] == 3
    default_collection.count.assert_not_called()


def test_get_collection_info_reports_history_collection_for_default():
    """统计信息：default 仍报告历史集合名（行为不变）。"""
    store, default_collection, _, _ = _make_scoped_store()
    default_collection.count.return_value = 42

    info = store.get_collection_info()

    assert info["name"] == "memory_vectors"
    assert info["count"] == 42


def test_clear_agent_collection_rebuilds_scoped_only():
    """清空：仅删除并重建该 agent 的集合，default 句柄不受影响。"""
    store, default_collection, agent_collection, client = _make_scoped_store()
    store._agent_collections["memory_vectors_agent_b"] = MagicMock()  # 过期句柄

    assert store.clear_collection("agent-b") is True

    client.delete_collection.assert_called_once_with(name="memory_vectors_agent_b")
    assert store._agent_collections["memory_vectors_agent_b"] is agent_collection
    assert store._collection is default_collection, "清空 agent 集合不得替换 default 句柄"


def test_clear_default_collection_keeps_history_behavior():
    """清空：default 保持既有行为（删除并重建历史集合，句柄同步更新）。"""
    store, default_collection, _, client = _make_scoped_store()
    rebuilt = MagicMock()
    client.get_or_create_collection.return_value = rebuilt

    assert store.clear_collection() is True

    client.delete_collection.assert_called_once_with(name="memory_vectors")
    assert store._collection is rebuilt


# --------------------------------------------------------------------------- #
# 7: 继承契约 + delete_agent_collection（agent 生命周期清理）
# --------------------------------------------------------------------------- #


def test_chroma_store_inherits_vector_store_base():
    """契约：``ChromaVectorStore`` 必须是 ``VectorStoreBase`` 的子类。

    裸实例（``object.__new__``）即可完成 isinstance 判定，不触发真实初始化。
    """
    from backend.core.memory.chroma_store import ChromaVectorStore
    from backend.core.memory.vector_store import VectorStoreBase

    store = object.__new__(ChromaVectorStore)

    assert isinstance(store, VectorStoreBase)


def test_delete_agent_collection_rejects_default():
    """清理：default 为历史共享集合，禁删且不得触碰 ``delete_collection``。"""
    store, _, _, client = _make_scoped_store()

    assert store.delete_agent_collection("default") is False
    assert store.delete_agent_collection("") is False
    assert store.delete_agent_collection(None) is False
    client.delete_collection.assert_not_called()


def test_delete_agent_collection_removes_scoped_collection_and_cache():
    """清理：删除作用域集合，并丢弃缓存中对应的过期句柄。"""
    store, default_collection, _, client = _make_scoped_store()
    store._agent_collections["memory_vectors_agent_b"] = MagicMock()  # 待失效句柄

    assert store.delete_agent_collection("agent-b") is True

    client.delete_collection.assert_called_once_with(name="memory_vectors_agent_b")
    assert "memory_vectors_agent_b" not in store._agent_collections
    assert store._collection is default_collection, "清理 agent 集合不得影响 default 句柄"


def test_delete_agent_collection_returns_false_on_error():
    """清理：底层删除抛异常时只返回 False，不向调用方冒泡。"""
    store, _, _, client = _make_scoped_store()
    client.delete_collection.side_effect = RuntimeError("模拟删除失败")
    store._agent_collections["memory_vectors_agent_b"] = MagicMock()

    assert store.delete_agent_collection("agent-b") is False
    # 删除失败意味着集合仍存在，缓存不应被误清
    assert "memory_vectors_agent_b" in store._agent_collections


def test_delete_agent_collection_returns_false_without_client():
    """清理：客户端不可用时直接返回 False。"""
    store, _, _, client = _make_scoped_store()
    store._client = None

    assert store.delete_agent_collection("agent-b") is False
    client.delete_collection.assert_not_called()
