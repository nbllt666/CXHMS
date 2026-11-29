"""MemoryService 适配层契约对齐与委托验证测试。

覆盖两件事（对应 rules-3 §二 接口契约 + §五 契约可验证性）：

1. 签名一致性：用 `ast` 静态解析 `public/interface_stub/memory_service.pyi` 与
   `backend/api/services/memory_service.py`，逐方法断言参数名列表、默认值个数、
   是否 async 与存根完全一致（不导入业务模块，避免运行期副作用）。
2. 委托正确性：monkeypatch `backend.dependencies.get_memory_manager` 返回
   MagicMock，断言适配层以正确 kwargs 调用 manager，并原样透传返回值。

约束：public/ 只读，本测试不写入任何契约文件。
"""

import ast
from pathlib import Path
from unittest.mock import MagicMock

import pytest

# --------------------------------------------------------------------------- #
# 路径锚点（绝对路径，禁止相对路径解析）
# --------------------------------------------------------------------------- #
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_STUB_PATH = _PROJECT_ROOT / "public" / "interface_stub" / "memory_service.pyi"
_IMPL_PATH = _PROJECT_ROOT / "backend" / "api" / "services" / "memory_service.py"

_CLASS_NAME = "MemoryService"

# 存根未声明的方法：实现侧允许额外存在的内部方法
_ALLOWED_EXTRA = {"__init__", "_manager"}


def _parse_class_methods(path: Path, class_name: str) -> dict:
    """解析文件中指定类的方法签名。

    Returns:
        {方法名: {"params": [...], "default_count": int, "is_async": bool}}
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

    class_node = None
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            class_node = node
            break
    assert class_node is not None, f"{path} 中未找到类 {class_name}"

    methods = {}
    for node in class_node.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        all_args = list(node.args.posonlyargs) + list(node.args.args)
        params = [arg.arg for arg in all_args]
        methods[node.name] = {
            "params": params,
            "default_count": len(node.args.defaults),
            "is_async": isinstance(node, ast.AsyncFunctionDef),
        }
    return methods


@pytest.fixture(scope="module")
def stub_methods() -> dict:
    """存根 MemoryService 的方法签名集合（契约唯一来源）。"""
    return _parse_class_methods(_STUB_PATH, _CLASS_NAME)


@pytest.fixture(scope="module")
def impl_methods() -> dict:
    """适配层 MemoryService 的方法签名集合。"""
    return _parse_class_methods(_IMPL_PATH, _CLASS_NAME)


def test_stub_file_and_impl_file_exist():
    """两个被比对的文件必须真实存在，避免空跑通过。"""
    assert _STUB_PATH.is_file(), f"契约存根缺失: {_STUB_PATH}"
    assert _IMPL_PATH.is_file(), f"适配层实现缺失: {_IMPL_PATH}"


def test_stub_declares_expected_method_count(stub_methods):
    """存根当前声明 14 个公开方法（不含 __init__）。"""
    public_methods = {n for n in stub_methods if not n.startswith("_")}
    assert len(public_methods) == 14, f"存根方法数异常: {sorted(public_methods)}"


def test_impl_covers_every_stub_method(stub_methods, impl_methods):
    """契约声明的每个方法都必须在适配层实现，禁止整方法缺失。"""
    missing = sorted(set(stub_methods) - set(impl_methods))
    assert missing == [], f"适配层缺失契约方法: {missing}"


def test_impl_has_no_undocumented_public_method(impl_methods):
    """适配层不得新增契约之外的方法（内部方法白名单除外）。"""
    extra = sorted(
        name for name in impl_methods
        if not name.startswith("_") and name not in _ALLOWED_EXTRA
    )
    impl_only = sorted(set(extra) - set(_parse_class_methods(_STUB_PATH, _CLASS_NAME)))
    assert impl_only == [], f"适配层存在契约外方法: {impl_only}"


@pytest.mark.parametrize(
    "method_name",
    [
        "write_memory",
        "get_memory",
        "update_memory",
        "delete_memory",
        "search_memories",
        "recall_memory",
        "get_statistics",
        "is_vector_search_enabled",
        "hybrid_search",
        "semantic_search",
        "batch_write_memories",
        "batch_update_memories",
        "batch_delete_memories",
        "sync_decay_values",
    ],
)
def test_signature_matches_stub(method_name, stub_methods, impl_methods):
    """逐方法断言：参数名列表、默认值个数、is_async 与存根逐字一致。"""
    assert method_name in stub_methods, f"契约存根未声明方法: {method_name}"
    assert method_name in impl_methods, f"适配层未实现方法: {method_name}"

    stub = stub_methods[method_name]
    impl = impl_methods[method_name]

    assert impl["params"] == stub["params"], (
        f"{method_name} 参数名不一致: 契约={stub['params']} 实现={impl['params']}"
    )
    assert impl["default_count"] == stub["default_count"], (
        f"{method_name} 默认值个数不一致: 契约={stub['default_count']} 实现={impl['default_count']}"
    )
    assert impl["is_async"] == stub["is_async"], (
        f"{method_name} async 属性不一致: 契约={stub['is_async']} 实现={impl['is_async']}"
    )


# --------------------------------------------------------------------------- #
# 委托验证：monkeypatch backend.dependencies.get_memory_manager
# --------------------------------------------------------------------------- #
def _install_mock_manager(monkeypatch):
    """把 get_memory_manager 替换为返回 MagicMock manager 的桩。"""
    import backend.dependencies as deps

    manager = MagicMock(name="MemoryManagerMock")
    monkeypatch.setattr(deps, "get_memory_manager", lambda: manager)
    return manager


def test_write_memory_delegates_with_full_kwargs(monkeypatch):
    """write_memory：全参数以 kwargs 透传，返回值原样透传。"""
    from backend.api.services.memory_service import MemoryService

    manager = _install_mock_manager(monkeypatch)
    service = MemoryService()

    result = service.write_memory(content="今天很开心", tags=["情绪"], importance=4)

    manager.write_memory.assert_called_once_with(
        content="今天很开心",
        memory_type="long_term",
        importance=4,
        tags=["情绪"],
        metadata=None,
        permanent=False,
        emotion_score=0.0,
        workspace_id="default",
        agent_id="default",
    )
    assert result is manager.write_memory.return_value


def test_get_memory_delegates_and_passes_include_deleted(monkeypatch):
    """get_memory：include_deleted / agent_id 不得被静默丢弃。"""
    from backend.api.services.memory_service import MemoryService

    manager = _install_mock_manager(monkeypatch)
    service = MemoryService()

    result = service.get_memory(7, include_deleted=True, agent_id="agent-x")

    manager.get_memory.assert_called_once_with(
        memory_id=7, include_deleted=True, agent_id="agent-x"
    )
    assert result is manager.get_memory.return_value


@pytest.mark.asyncio
async def test_hybrid_search_is_awaited_and_delegated(monkeypatch):
    """hybrid_search：async 方法必须真正 await manager 的协程结果。"""
    from backend.api.services.memory_service import MemoryService

    manager = _install_mock_manager(monkeypatch)

    async def _fake_hybrid_search(**kwargs):
        _fake_hybrid_search.received = kwargs
        return [{"id": 1}]

    _fake_hybrid_search.received = None
    manager.hybrid_search = _fake_hybrid_search
    service = MemoryService()

    result = await service.hybrid_search(query="开心", limit=3, workspace_id="ws-1")

    assert result == [{"id": 1}]
    assert _fake_hybrid_search.received == {
        "query": "开心",
        "memory_type": None,
        "tags": None,
        "limit": 3,
        "workspace_id": "ws-1",
        "agent_id": "default",
    }


def test_adapter_does_not_cache_manager(monkeypatch):
    """适配层不得持有 manager 引用：工厂替换后应立即取到新实例。"""
    import backend.dependencies as deps
    from backend.api.services.memory_service import MemoryService

    first, second = MagicMock(name="first"), MagicMock(name="second")
    service = MemoryService()

    monkeypatch.setattr(deps, "get_memory_manager", lambda: first)
    service.is_vector_search_enabled()
    first.is_vector_search_enabled.assert_called_once_with()

    monkeypatch.setattr(deps, "get_memory_manager", lambda: second)
    service.is_vector_search_enabled()
    second.is_vector_search_enabled.assert_called_once_with()
    first.is_vector_search_enabled.assert_called_once_with()
