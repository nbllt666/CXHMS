"""向量调试路由 agent_id 作用域透传单元测试。

覆盖修复点（A3-4）：
    - ``GET /vector/vectors``：``agent_id`` 需同时下传 ``search_memories`` 与
      ``check_exists`` / ``get_vector_by_id``，避免读到其他 agent 的记忆与向量
    - ``GET /vector/vectors/{memory_id}``：``agent_id`` 透传 ``get_vector_by_id``
    - ``DELETE /vector/vectors/{memory_id}``：``agent_id`` 透传 ``delete_by_memory_id``
    - ``POST /vector/search``：``agent_id`` 透传 ``search_similar``

设计原则：
    - 用 ``monkeypatch`` 伪造 ``backend.dependencies.get_memory_manager``，返回
      ``MagicMock``（存储层方法用 ``AsyncMock``），不启动真实服务、不连真实向量库
    - 把被测 router 挂到最小 FastAPI 应用上用 ``TestClient`` 驱动，使 ``Query``
      声明真正参与参数解析——这样"不传 agent_id 时默认 default"是被行为验证的，
      而不是靠调用方手工补默认值
    - 伪造的向量存储用 ``MagicMock(spec=[...])`` 且**故意不含 list_vectors**，
      强制 ``list_vectors`` 端点走 ``search_memories`` 回退分支（即被测路径）
"""

import pytest
from unittest.mock import AsyncMock, MagicMock

pytestmark = pytest.mark.unit


# --------------------------------------------------------------------------- #
# fakes fixtures
# --------------------------------------------------------------------------- #


@pytest.fixture
def fake_store():
    """构造伪造向量存储（AsyncMock 实现异步方法）。

    注意：``spec`` 列表故意不含 ``list_vectors``，使 ``list_vectors`` 端点走
    ``search_memories`` 回退分支。
    """
    store = MagicMock(
        spec=[
            "check_exists",
            "get_vector_by_id",
            "delete_by_memory_id",
            "search_similar",
            "get_collection_info",
        ]
    )
    store.get_collection_info = MagicMock(return_value={"count": 1})
    store.check_exists = AsyncMock(return_value=True)
    store.get_vector_by_id = AsyncMock(
        return_value={"vector": [0.1, 0.2], "metadata": {}}
    )
    store.delete_by_memory_id = AsyncMock(return_value=True)
    store.search_similar = AsyncMock(return_value=[])
    return store


@pytest.fixture
def fake_memory_manager(fake_store):
    """构造伪造 MemoryManager（MagicMock），注入伪造向量存储与嵌入模型。"""
    mm = MagicMock()
    mm._vector_store = fake_store
    mm._embedding_model = MagicMock()
    mm._embedding_model.get_embedding = AsyncMock(return_value=[0.1, 0.2])
    mm.search_memories = MagicMock(
        return_value=[
            {
                "id": 1,
                "content": "测试记忆内容",
                "type": "long_term",
                "importance": 3,
                "created_at": "2026-12-05T00:00:00",
            }
        ]
    )
    mm.get_memory = MagicMock(return_value={"id": 1, "content": "测试记忆内容"})
    mm.read_memory = MagicMock(return_value={"id": 1, "content": "测试记忆内容"})
    return mm


@pytest.fixture
def vector_client(monkeypatch, fake_memory_manager):
    """提供挂载了向量路由的最小 FastAPI TestClient（依赖全量伪造）。"""
    import backend.dependencies as deps
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.api.routers import vector as vector_router

    # 路由函数内部 ``from backend.dependencies import get_memory_manager`` 为
    # 调用时导入，故此处替换模块属性即可生效
    monkeypatch.setattr(deps, "get_memory_manager", lambda: fake_memory_manager)

    app = FastAPI()
    app.include_router(vector_router.router)
    with TestClient(app) as test_client:
        yield test_client


# --------------------------------------------------------------------------- #
# POST /vector/search
# --------------------------------------------------------------------------- #


def test_search_vectors_passes_agent_id(vector_client, fake_store):
    """POST /vector/search：显式 agent_id 透传给 search_similar。"""
    resp = vector_client.post(
        "/vector/search", params={"query": "测试查询", "agent_id": "agent-a"}
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "success"
    assert set(body.keys()) == {"status", "query", "results", "total"}

    fake_store.search_similar.assert_awaited_once()
    call_kwargs = fake_store.search_similar.await_args.kwargs
    assert call_kwargs["agent_id"] == "agent-a"
    assert call_kwargs["limit"] == 10
    assert call_kwargs["query_embedding"] == [0.1, 0.2]


def test_search_vectors_default_agent_id(vector_client, fake_store):
    """POST /vector/search：未传 agent_id 时默认 default。"""
    resp = vector_client.post("/vector/search", params={"query": "测试查询"})

    assert resp.status_code == 200
    call_kwargs = fake_store.search_similar.await_args.kwargs
    assert call_kwargs["agent_id"] == "default"


# --------------------------------------------------------------------------- #
# GET /vector/vectors/{memory_id}
# --------------------------------------------------------------------------- #


def test_get_vector_passes_agent_id(vector_client, fake_store):
    """GET /vector/vectors/{memory_id}：显式 agent_id 透传给 get_vector_by_id。"""
    resp = vector_client.get("/vector/vectors/7", params={"agent_id": "agent-b"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "success"
    assert body["vector"]["memory_id"] == 7

    fake_store.get_vector_by_id.assert_awaited_once()
    assert fake_store.get_vector_by_id.await_args.args[0] == 7
    assert fake_store.get_vector_by_id.await_args.kwargs["agent_id"] == "agent-b"


def test_get_vector_default_agent_id(vector_client, fake_store):
    """GET /vector/vectors/{memory_id}：未传 agent_id 时默认 default。"""
    resp = vector_client.get("/vector/vectors/7")

    assert resp.status_code == 200
    assert fake_store.get_vector_by_id.await_args.kwargs["agent_id"] == "default"


# --------------------------------------------------------------------------- #
# DELETE /vector/vectors/{memory_id}
# --------------------------------------------------------------------------- #


def test_delete_vector_passes_agent_id(vector_client, fake_store):
    """DELETE /vector/vectors/{memory_id}：显式 agent_id 透传给 delete_by_memory_id。"""
    resp = vector_client.delete("/vector/vectors/7", params={"agent_id": "agent-b"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "success"

    fake_store.delete_by_memory_id.assert_awaited_once()
    assert fake_store.delete_by_memory_id.await_args.args[0] == 7
    assert fake_store.delete_by_memory_id.await_args.kwargs["agent_id"] == "agent-b"


def test_delete_vector_default_agent_id(vector_client, fake_store):
    """DELETE /vector/vectors/{memory_id}：未传 agent_id 时默认 default。"""
    resp = vector_client.delete("/vector/vectors/7")

    assert resp.status_code == 200
    assert fake_store.delete_by_memory_id.await_args.kwargs["agent_id"] == "default"


# --------------------------------------------------------------------------- #
# GET /vector/vectors
# --------------------------------------------------------------------------- #


def test_list_vectors_passes_agent_id(
    vector_client, fake_memory_manager, fake_store
):
    """GET /vector/vectors：agent_id 同时透传给 search_memories 与向量层读取方法。"""
    resp = vector_client.get("/vector/vectors", params={"agent_id": "agent-a"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "success"
    assert set(body.keys()) == {"status", "vectors", "total", "limit", "offset"}
    assert body["vectors"][0]["memory_id"] == 1
    assert body["vectors"][0]["has_vector"] is True

    # 记忆层：必须带 agent_id，否则会读到其他 agent 的记忆
    mm_kwargs = fake_memory_manager.search_memories.call_args.kwargs
    assert mm_kwargs["agent_id"] == "agent-a"

    # 向量层：check_exists / get_vector_by_id 同样必须带 agent_id
    fake_store.check_exists.assert_awaited_once_with(1, agent_id="agent-a")
    fake_store.get_vector_by_id.assert_awaited_once_with(1, agent_id="agent-a")


def test_list_vectors_default_agent_id(
    vector_client, fake_memory_manager, fake_store
):
    """GET /vector/vectors：未传 agent_id 时默认 default（记忆层与向量层一致）。"""
    resp = vector_client.get("/vector/vectors")

    assert resp.status_code == 200
    mm_kwargs = fake_memory_manager.search_memories.call_args.kwargs
    assert mm_kwargs["agent_id"] == "default"
    fake_store.check_exists.assert_awaited_once_with(1, agent_id="default")
    fake_store.get_vector_by_id.assert_awaited_once_with(1, agent_id="default")
