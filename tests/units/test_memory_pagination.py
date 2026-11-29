"""记忆列表分页与真实 total 回归测试（D3）。

覆盖修复点：
    - ``/api/memories`` 原先把 ``total`` 设为当页条数，超过 limit 的记录不可见
    - 新增 ``count_memories`` / ``count_permanent_memories`` 供列表返回真实总数
    - 分页 offset 生效，且类型过滤与 agent 隔离不串扰
"""

import pytest

pytestmark = pytest.mark.unit


def test_count_memories_matches_written_rows(memory_manager):
    """D3: count_memories 与写入行数一致，并支持类型过滤与 agent 隔离。"""
    for i in range(3):
        memory_manager.write_memory(
            content=f"分页记忆 {i}", memory_type="long_term", agent_id="default"
        )
    memory_manager.write_memory(
        content="短期记忆", memory_type="short_term", agent_id="default"
    )

    assert memory_manager.count_memories(agent_id="default") == 4
    assert memory_manager.count_memories(memory_type="long_term", agent_id="default") == 3
    assert memory_manager.count_memories(memory_type="short_term", agent_id="default") == 1
    assert memory_manager.count_memories(agent_id="agent_pg_empty") == 0


@pytest.mark.asyncio
async def test_list_memories_returns_true_total(memory_manager, monkeypatch):
    """D3: 列表返回真实 total，offset 翻页可取到剩余记录。"""
    import backend.dependencies as deps
    from backend.api.routers import memory as memory_router

    monkeypatch.setattr(deps, "get_memory_manager", lambda: memory_manager)
    for i in range(3):
        memory_manager.write_memory(
            content=f"列表记忆 {i}", memory_type="long_term", agent_id="default"
        )

    page1 = await memory_router.list_memories(limit=2, offset=0, agent_id="default")
    assert len(page1["memories"]) == 2
    assert page1["total"] == 3

    page2 = await memory_router.list_memories(limit=2, offset=2, agent_id="default")
    assert len(page2["memories"]) == 1
    assert page2["total"] == 3


@pytest.mark.asyncio
async def test_list_permanent_memories_total(memory_manager, monkeypatch):
    """D3: permanent 分支 total 与实际永久记忆条数一致。"""
    import backend.dependencies as deps
    from backend.api.routers import memory as memory_router

    monkeypatch.setattr(deps, "get_memory_manager", lambda: memory_manager)

    response = await memory_router.list_memories(type="permanent", limit=10, offset=0)
    assert response["total"] == memory_manager.count_permanent_memories()
