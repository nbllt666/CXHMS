"""agent 资源清理测试（A3-2：删除 agent 时清理其向量集合）。

覆盖点：
    1. 普通 agent 删除时，向量集合统一入口以该 agent_id 调用 ``delete_agent_collection``；
    2. ``default`` 场景（存储层返回 False）不视为失败，也不抛异常，后续步骤照常执行；
    3. ``_vector_store`` 为 None 或缺失 ``delete_agent_collection`` 时静默跳过，不抛异常；
    4. ``delete_agent_collection`` 抛异常时，其余清理步骤仍全部执行；
    5. 既有清理步骤顺序不变（图数据库 → 向量集合 → 记忆表 → 知识库）。

设计原则：
    - 全部使用 monkeypatch 伪造，**绝不连接真实 SQLite / 向量库**；
    - 只断言外部可观察行为（调用参数、调用顺序、是否抛异常），不依赖实现内部细节。
"""

import pytest

from backend.api.routers import agents as agents_router

pytestmark = pytest.mark.unit


class _FakeVectorStore:
    """伪造向量存储：记录 ``delete_agent_collection`` 的调用与先后顺序。

    Args:
        result: 模拟存储层的返回值（``False`` 表示 default 禁删 / 后端不可用）。
        error: 非 None 时在调用中抛出该异常，用于验证异常隔离。
        trace: 可选的调用轨迹列表，用于与其它清理步骤比对顺序。
    """

    def __init__(self, result: bool = True, error: Exception = None, trace: list = None):
        self.calls = []
        self._result = result
        self._error = error
        self._trace = trace

    def delete_agent_collection(self, agent_id: str) -> bool:
        """记录调用并按配置返回或抛异常。"""
        if self._trace is not None:
            self._trace.append("vector")
        self.calls.append(agent_id)
        if self._error is not None:
            raise self._error
        return self._result


class _FakeMemoryManager:
    """伪造 MemoryManager：只承载 ``_vector_store`` 属性。"""

    def __init__(self, vector_store):
        self._vector_store = vector_store


class _StoreWithoutDelete:
    """不支持 ``delete_agent_collection`` 的向量存储替身。"""


def _patch_cleanup_steps(monkeypatch, trace: list) -> None:
    """把除向量集合外的清理步骤替换为只记录调用的桩函数。"""
    monkeypatch.setattr(
        agents_router, "_cleanup_agent_graph_db", lambda agent_id: trace.append("graph")
    )
    monkeypatch.setattr(
        agents_router, "_cleanup_agent_memory_tables", lambda agent_id: trace.append("memory")
    )
    monkeypatch.setattr(
        agents_router, "_cleanup_agent_knowledge", lambda agent_id: trace.append("knowledge")
    )


def _patch_memory_manager(monkeypatch, vector_store) -> None:
    """让 ``get_memory_manager()`` 返回带指定向量存储的伪造管理器。"""
    fake_mm = _FakeMemoryManager(vector_store)
    monkeypatch.setattr(
        "backend.dependencies.get_memory_manager", lambda *args, **kwargs: fake_mm
    )


def test_cleanup_calls_delete_agent_collection(monkeypatch):
    """普通 agent 删除时，向量集合以该 agent_id 被删除。"""
    trace: list = []
    store = _FakeVectorStore(result=True, trace=trace)
    _patch_memory_manager(monkeypatch, store)
    _patch_cleanup_steps(monkeypatch, trace)

    agents_router._cleanup_agent_resources("agent-x")

    assert store.calls == ["agent-x"]
    # 既有步骤顺序保持不变：图数据库 → 向量集合 → 记忆表 → 知识库
    assert trace == ["graph", "vector", "memory", "knowledge"]


def test_cleanup_false_return_is_not_failure(monkeypatch):
    """存储层返回 False（如 default 禁删）时不视为失败，后续步骤照常执行。"""
    trace: list = []
    store = _FakeVectorStore(result=False, trace=trace)
    _patch_memory_manager(monkeypatch, store)
    _patch_cleanup_steps(monkeypatch, trace)

    # 不应抛异常
    agents_router._cleanup_agent_resources("default")

    assert store.calls == ["default"]
    assert trace == ["graph", "vector", "memory", "knowledge"]


def test_cleanup_skips_when_vector_store_missing(monkeypatch):
    """MemoryManager 的 ``_vector_store`` 为 None 时静默跳过，不抛异常。"""
    trace: list = []
    _patch_memory_manager(monkeypatch, None)
    _patch_cleanup_steps(monkeypatch, trace)

    agents_router._cleanup_agent_resources("agent-none")

    assert trace == ["graph", "memory", "knowledge"]


def test_cleanup_skips_when_delete_method_absent(monkeypatch):
    """向量存储缺失 ``delete_agent_collection`` 时静默跳过，不抛异常。"""
    trace: list = []
    _patch_memory_manager(monkeypatch, _StoreWithoutDelete())
    _patch_cleanup_steps(monkeypatch, trace)

    agents_router._cleanup_agent_resources("agent-no-method")

    assert trace == ["graph", "memory", "knowledge"]


def test_cleanup_continues_when_delete_raises(monkeypatch):
    """``delete_agent_collection`` 抛异常时，其余清理步骤仍全部执行。"""
    trace: list = []
    store = _FakeVectorStore(result=True, error=RuntimeError("向量库连接中断"), trace=trace)
    _patch_memory_manager(monkeypatch, store)
    _patch_cleanup_steps(monkeypatch, trace)

    # 不应把异常抛给调用方
    agents_router._cleanup_agent_resources("agent-y")

    assert store.calls == ["agent-y"]
    assert trace == ["graph", "vector", "memory", "knowledge"]
