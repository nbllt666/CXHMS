"""``sync_with_sqlite`` 覆盖所有已注册 agent 的单元测试（A3-1）。

背景：
    四个向量后端（chroma / milvus_lite / qdrant / weaviate）的 ``sync_with_sqlite``
    原先只调用 ``sqlite_manager.search_memories(...)``（该方法默认只读 default agent
    的记忆表），其余已注册 agent 的记忆永远进不了向量库。本次改为两阶段：

    - 阶段 1：原 default 逻辑保持不变；
    - 阶段 2：遍历 ``sqlite_manager.list_registered_agents()`` 返回的非 default agent，
      逐个调用模块级辅助函数 ``sync_agent_scope`` 做等价同步，计数累加到同一个
      ``SyncResult``；单个 agent 抛异常只计 errors 并继续下一个。

覆盖点：
    1. default 与 agent-a 的记忆都被同步（同一 ``SyncResult`` 累加），
       且 agent-a 的向量带正确 agent 作用域（与 default 同 id 向量互不覆盖）
    2. embedding 模型缺失 → 计 skipped，不虚报 synced
    3. 某个 agent 抛异常 → errors 计数 + details 记录，其余 agent 继续同步
    4. 真实后端（chroma / milvus_lite / qdrant / weaviate）确实调用了辅助函数，
       且不会把 default 再跑一遍
    5. sqlite_manager 无 ``list_registered_agents``（旧 manager / 测试替身）→ 只跑阶段 1
    6. ``list_syncable_agents`` 的过滤口径（剔除 default 与空值、去重）

设计原则：
    使用 fake sqlite_manager + ``tests/fakes`` 的 ``InMemoryVectorStore`` /
    ``FakeEmbeddingModel``，真实后端用 ``object.__new__`` 裸实例 + mock 客户端，
    绝不触碰真实向量库 / SQLite。
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from backend.core.memory.vector_store import SyncResult, list_syncable_agents, sync_agent_scope
from tests.fakes.fake_embedding import FakeEmbeddingModel
from tests.fakes.fake_vector_store import InMemoryVectorStore

pytestmark = pytest.mark.unit


# --------------------------------------------------------------------------- #
# 测试替身
# --------------------------------------------------------------------------- #


class FakeSqliteManager:
    """伪 SQLite 管理器：按 ``agent_id`` 返回各自记忆表的内容。

    ``failing_agents`` 中的 agent 在读取记忆时直接抛异常，用于验证
    「单个 agent 失败不影响其余 agent」。
    """

    def __init__(self, memories_by_agent, failing_agents=()):
        self._memories_by_agent = memories_by_agent
        self.failing_agents = set(failing_agents)
        self.search_calls = []

    def search_memories(
        self,
        query=None,
        memory_type=None,
        tags=None,
        time_range=None,
        limit=10,
        offset=0,
        include_deleted=False,
        workspace_id="default",
        agent_id="default",
    ):
        self.search_calls.append(agent_id)
        if agent_id in self.failing_agents:
            raise RuntimeError(f"{agent_id} 读取失败")
        return [dict(m) for m in self._memories_by_agent.get(agent_id, [])]

    def list_registered_agents(self):
        return ["default"] + [a for a in self._memories_by_agent if a != "default"]


class LegacySqliteManager:
    """旧版管理器替身：没有 ``list_registered_agents``，只能跑阶段 1。"""

    def __init__(self, memories):
        self._memories = memories
        self.search_calls = []

    def search_memories(self, memory_type=None, limit=10, include_deleted=False, **kwargs):
        self.search_calls.append(kwargs.get("agent_id", "default"))
        return [dict(m) for m in self._memories]


def _bare_milvus_store():
    """构造裸 MilvusLiteVectorStore（mock 客户端与存储层返回值）。"""
    from backend.core.memory.milvus_lite_store import MilvusLiteVectorStore

    store = object.__new__(MilvusLiteVectorStore)
    store.collection_name = "memory_vectors"
    store._client = MagicMock()
    store.embedding_model = FakeEmbeddingModel()
    store.get_vector_by_id = AsyncMock(return_value=None)
    store.add_memory_vector = AsyncMock(return_value=True)
    store.delete_by_memory_id = AsyncMock(return_value=True)
    return store


# --------------------------------------------------------------------------- #
# 1~2：辅助函数本身的同步语义（InMemoryVectorStore + fake sqlite_manager）
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_agent_scope_sync_covers_default_and_agent_a():
    """default 与 agent-a 的记忆都被同步，且 agent-a 向量带正确作用域。"""
    store = InMemoryVectorStore()
    store.embedding_model = FakeEmbeddingModel()
    sm = FakeSqliteManager(
        {
            "default": [{"id": 1, "content": "默认记忆"}],
            "agent-a": [{"id": 1, "content": "agent-a 记忆"}],
        }
    )
    result = SyncResult(details=[])

    # 阶段 1：default
    await sync_agent_scope(store, sm, "default", result)
    # 阶段 2：agent-a
    await sync_agent_scope(store, sm, "agent-a", result)

    assert result.total_checked == 2, "两阶段应合并计数"
    assert result.synced == 2, "default 与 agent-a 各写入 1 条"
    assert result.errors == 0 and result.skipped == 0

    # 同 id（1）分属两个 agent，互不覆盖
    default_vec = await store.get_vector_by_id(1, agent_id="default")
    agent_vec = await store.get_vector_by_id(1, agent_id="agent-a")
    assert default_vec["content"] == "默认记忆"
    assert agent_vec["content"] == "agent-a 记忆"
    assert agent_vec["metadata"]["agent_id"] == "agent-a", "写入向量必须带正确 agent 作用域"


@pytest.mark.asyncio
async def test_agent_scope_sync_counts_skipped_without_embedding_model():
    """embedding 模型缺失 → 计 skipped（未尝试写入），不虚报 synced/errors。"""
    store = InMemoryVectorStore()
    store.embedding_model = None
    sm = FakeSqliteManager({"agent-a": [{"id": 7, "content": "无嵌入的记忆"}]})
    result = SyncResult(details=[])

    await sync_agent_scope(store, sm, "agent-a", result)

    assert result.skipped == 1
    assert result.synced == 0 and result.errors == 0
    assert await store.get_vector_by_id(7, agent_id="agent-a") is None


# --------------------------------------------------------------------------- #
# 3：单个 agent 抛异常不阻断其余 agent（真实后端 + 真实辅助函数）
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_single_agent_failure_does_not_stop_others():
    """agent-bad 读取抛异常 → errors 1 + details 记录；agent-ok 继续同步成功。"""
    store = _bare_milvus_store()
    sm = FakeSqliteManager(
        {
            "default": [],
            "agent-bad": [{"id": 1, "content": "读不到"}],
            "agent-ok": [{"id": 2, "content": "可同步内容"}],
        },
        failing_agents={"agent-bad"},
    )

    result = await store.sync_with_sqlite(sm)

    assert result.errors == 1, "失败 agent 计 1 次 errors"
    assert any("agent agent-bad 同步失败" in d for d in result.details), "details 需记录失败 agent"
    assert result.synced == 1, "后续 agent 必须继续同步（agent-ok 写入 1 条）"
    assert "agent-ok" in sm.search_calls and "agent-bad" in sm.search_calls
    # 失败 agent 之后仍有 agent 被处理（顺序保证「继续下一个」）
    assert sm.search_calls.index("agent-bad") < sm.search_calls.index("agent-ok")


# --------------------------------------------------------------------------- #
# 4：四个真实后端确实调用了辅助函数，且跳过 default
# --------------------------------------------------------------------------- #


def _install_fake_scope(monkeypatch, module):
    """把模块级 ``sync_agent_scope`` 替换成记录调用参数的假实现。"""
    calls = []

    async def _fake_scope(store, sqlite_manager, agent_id, result, last_sync_time=None):
        calls.append({"agent_id": agent_id, "last_sync_time": last_sync_time})
        result.total_checked += 1
        result.synced += 1

    monkeypatch.setattr(module, "sync_agent_scope", _fake_scope)
    return calls


def _make_backend_store(backend):
    """构造四个后端的裸实例（mock 客户端），并给出对应模块对象。"""
    if backend == "chroma":
        from backend.core.memory import chroma_store as module
        from backend.core.memory.chroma_store import ChromaVectorStore

        store = object.__new__(ChromaVectorStore)
        store.collection_name = "memory_vectors"
        store._collection = MagicMock()
        store._client = MagicMock()
        store.embedding_model = FakeEmbeddingModel()
        store.check_exists = AsyncMock(return_value=False)
        store.get_vector_by_id = AsyncMock(return_value=None)
        store.add_memory_vector = AsyncMock(return_value=True)
        store.delete_by_memory_id = AsyncMock(return_value=True)
        return module, store

    if backend == "milvus":
        from backend.core.memory import milvus_lite_store as module

        return module, _bare_milvus_store()

    if backend == "qdrant":
        from backend.core.memory import vector_store as module
        from backend.core.memory.vector_store import QdrantVectorStore

        store = object.__new__(QdrantVectorStore)
        store.collection_name = "memory_vectors"
        store._client = MagicMock()
        store.embedding_model = FakeEmbeddingModel()
        store.get_vector_by_id = AsyncMock(return_value=None)
        store.add_memory_vector = AsyncMock(return_value=True)
        store.delete_by_memory_id = AsyncMock(return_value=True)
        return module, store

    from backend.core.memory import weaviate_store as module
    from backend.core.memory.weaviate_store import WeaviateVectorStore

    store = object.__new__(WeaviateVectorStore)
    store._client = MagicMock()
    store.embedding_model = FakeEmbeddingModel()
    store.get_vector_by_id = AsyncMock(return_value=None)
    store.add_memory_vector = AsyncMock(return_value=True)
    store.update_memory_vector = AsyncMock(return_value=True)
    return module, store


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["chroma", "milvus", "qdrant", "weaviate"])
async def test_backend_sync_invokes_agent_scope_helper(backend, monkeypatch):
    """四个后端都调用辅助函数同步非 default agent，且不重复处理 default。"""
    module, store = _make_backend_store(backend)
    calls = _install_fake_scope(monkeypatch, module)
    sm = FakeSqliteManager(
        {"default": [{"id": 1, "content": "默认记忆"}], "agent-a": [{"id": 2, "content": "a 记忆"}]}
    )

    result = await store.sync_with_sqlite(sm)

    assert calls == [{"agent_id": "agent-a", "last_sync_time": None}], (
        f"{backend} 应只为 agent-a 调用辅助函数（default 由阶段 1 覆盖）"
    )
    # 阶段 1（default 1 条）+ 阶段 2（假实现加 1）累加到同一个 SyncResult
    assert result.synced == 2
    assert result.errors == 0


# --------------------------------------------------------------------------- #
# 5~6：兼容性与过滤口径
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_legacy_manager_without_list_registered_agents_runs_stage_one_only():
    """无 ``list_registered_agents`` 的旧 manager → 只跑阶段 1，不报错。"""
    store = _bare_milvus_store()
    sm = LegacySqliteManager([{"id": 1, "content": "默认记忆"}])

    result = await store.sync_with_sqlite(sm)

    assert result.synced == 1, "阶段 1 正常同步 default"
    assert result.errors == 0, "缺少该方法不得计 error"


def test_list_syncable_agents_filters_default_and_duplicates():
    """``list_syncable_agents`` 剔除 default/空值并去重。"""
    sm = FakeSqliteManager({"default": [], "agent-a": [], "agent-b": []})
    assert list_syncable_agents(sm) == ["agent-a", "agent-b"]

    class _DupManager:
        def list_registered_agents(self):
            return ["default", "agent-a", "agent-a", "", None, "default"]

    assert list_syncable_agents(_DupManager()) == ["agent-a"]

    class _BrokenManager:
        def list_registered_agents(self):
            raise RuntimeError("映射表损坏")

    assert list_syncable_agents(_BrokenManager()) == [], "查询异常时返回空列表，不阻断阶段 1"
