"""Weaviate 向量库 agent 作用域与冻结契约一致性测试。

覆盖点：
    1. 基类签名一致性：``WeaviateVectorStore`` 各方法与 ``VectorStoreBase`` 已冻结签名的
       参数名、顺序、默认值、参数注解、返回注解逐项一致；异步方法保持 ``async``。
    2. ``_collection_name_for_agent`` 命名稳定（同输入恒等）且产物是合法 Weaviate class 名
       （大写字母开头、仅字母数字下划线）。
    3. ``delete_by_memory_id`` / ``get_vector_by_id`` / ``check_exists`` 必须落在
       agent 作用域集合上（per-agent collection 隔离的物理保证）。
    4. ``search_similar`` 不得追加 agent_id 属性过滤：per-agent collection 已隔离，
       旧对象缺该属性会被误排除。
    5. 继承契约：``WeaviateVectorStore`` 必须是 ``VectorStoreBase`` 的子类，
       且 ``delete_agent_collection("default")`` 必须返回 False（历史集合禁止删除）。

设计原则：
    - 全部使用 ``object.__new__`` + ``unittest.mock`` 伪造，**绝不连接真实 Weaviate**。
    - 只断言外部可观察行为（集合名、返回值、调用点），不依赖实现内部细节。
"""

import inspect
import re
from unittest.mock import MagicMock

import pytest

pytestmark = pytest.mark.unit


# Weaviate class 名规范：必须大写字母开头，只含字母数字下划线
_WEAVIATE_CLASS_RE = re.compile(r"^[A-Z][A-Za-z0-9_]*$")

# 基类冻结的全部方法（逐个核对签名）
_BASE_METHODS = [
    "is_available",
    "add_memory_vector",
    "search_similar",
    "delete_by_memory_id",
    "get_vector_by_id",
    "check_exists",
    "sync_with_sqlite",
    "get_collection_info",
    "clear_collection",
    "delete_agent_collection",
    "close",
]

# 基类中以 async def 声明的方法
_ASYNC_METHODS = [
    "add_memory_vector",
    "search_similar",
    "delete_by_memory_id",
    "get_vector_by_id",
    "check_exists",
    "sync_with_sqlite",
]


# --------------------------------------------------------------------------- #
# 测试辅助构造
# --------------------------------------------------------------------------- #


def _bare_weaviate():
    """构造裸 WeaviateVectorStore（``object.__new__``，不触发真实客户端初始化）。

    ``_client`` 用 ``MagicMock`` 伪造；``collections.exists`` 返回 True，
    使懒创建路径走「已存在」分支，不触达 ``weaviate`` 依赖。
    """
    from backend.core.memory.weaviate_store import WeaviateVectorStore

    store = object.__new__(WeaviateVectorStore)
    store.schema_class = "CXHMSMemory"
    store.vector_size = 768
    store.embedded = False
    store.host = "localhost"
    store.port = 8080
    store._client = MagicMock()
    store._client.collections.exists.return_value = True
    return store


def _collection_with_objects(objects):
    """构造返回指定对象的伪 collection（供 fetch_objects 使用）。"""
    result = MagicMock()
    result.objects = objects
    collection = MagicMock()
    collection.query.fetch_objects.return_value = result
    return collection


def _fake_object(memory_id: int, content: str = "内容") -> MagicMock:
    """构造带 properties / vector 的伪 Weaviate 对象。"""
    obj = MagicMock()
    obj.properties = {
        "memory_id": memory_id,
        "content": content,
        "memory_type": "long_term",
        "importance": 0.5,
        "tags": [],
        "created_at": "2026-11-29T10:00:00+08:00",
        "workspace_id": "default",
        "is_archived": False,
    }
    obj.vector = [0.1, 0.2]
    return obj


# --------------------------------------------------------------------------- #
# 1: 基类签名一致性（参数名 / 顺序 / 默认值 / 注解 / 返回注解）
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("method_name", _BASE_METHODS)
def test_weaviate_signature_matches_frozen_base(method_name):
    """每个方法的签名必须与 VectorStoreBase 冻结签名完全一致。"""
    from backend.core.memory.vector_store import VectorStoreBase
    from backend.core.memory.weaviate_store import WeaviateVectorStore

    base_sig = inspect.signature(getattr(VectorStoreBase, method_name))
    impl_sig = inspect.signature(getattr(WeaviateVectorStore, method_name))

    base_params = list(base_sig.parameters.values())
    impl_params = list(impl_sig.parameters.values())

    assert [p.name for p in impl_params] == [p.name for p in base_params], (
        f"{method_name} 参数名/顺序与基类不一致"
    )
    assert [p.kind for p in impl_params] == [p.kind for p in base_params], (
        f"{method_name} 参数种类（位置/关键字）与基类不一致"
    )
    assert [p.default for p in impl_params] == [p.default for p in base_params], (
        f"{method_name} 参数默认值与基类不一致"
    )
    assert [p.annotation for p in impl_params] == [p.annotation for p in base_params], (
        f"{method_name} 参数类型注解与基类不一致"
    )
    assert impl_sig.return_annotation == base_sig.return_annotation, (
        f"{method_name} 返回类型注解与基类不一致"
    )
    # 返回注解必须是真实类型对象，不得退化为字符串（字符串注解无法与基类逐字比对）
    assert not isinstance(impl_sig.return_annotation, str), (
        f"{method_name} 返回注解为字符串，未与基类使用同一类型对象"
    )


@pytest.mark.parametrize("method_name", _ASYNC_METHODS)
def test_weaviate_async_parity_with_base(method_name):
    """基类以 async 声明的方法，实现方必须同样为协程函数。"""
    from backend.core.memory.vector_store import VectorStoreBase
    from backend.core.memory.weaviate_store import WeaviateVectorStore

    assert inspect.iscoroutinefunction(getattr(VectorStoreBase, method_name))
    assert inspect.iscoroutinefunction(getattr(WeaviateVectorStore, method_name))


# --------------------------------------------------------------------------- #
# 2: _collection_name_for_agent 命名稳定性与合法性
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "agent_id, expected",
    [
        ("default", "CXHMSMemory"),
        ("", "CXHMSMemory"),
        (None, "CXHMSMemory"),
        ("agent_beta", "CXHMSMemory_agent_beta"),
        ("agent-beta", "CXHMSMemory_agent_beta"),
        ("agent.beta 1", "CXHMSMemory_agent_beta_1"),
        ("123", "CXHMSMemory_123"),
        ("_", "CXHMSMemory__"),
    ],
)
def test_collection_name_is_stable(agent_id, expected):
    """命名稳定：结构固定为 ``{schema_class}[_{清洗后 agent_id}]``，同输入恒等。"""
    store = _bare_weaviate()

    assert store._collection_name_for_agent(agent_id) == expected
    assert store._collection_name_for_agent(agent_id) == store._collection_name_for_agent(agent_id), (
        "同一 agent_id 多次取集合名必须恒等（否则读写打在不同集合上）"
    )


@pytest.mark.parametrize(
    "agent_id",
    ["default", "agent_beta", "agent-beta", "123", "a b/c", "中文 agent", "_", "x" * 200],
)
def test_collection_name_is_valid_weaviate_class(agent_id):
    """合法性：清洗后的集合名必须满足 Weaviate class 命名规范（大写字母开头 + 字母数字下划线）。"""
    store = _bare_weaviate()
    name = store._collection_name_for_agent(agent_id)

    assert _WEAVIATE_CLASS_RE.match(name), f"{name!r} 不是合法 Weaviate class 名"
    assert name.isascii(), "Weaviate class 名不得含非 ASCII 字符"


def test_collection_name_default_falls_back_to_schema_class():
    """向后兼容：``default`` 必须回退到历史集合 ``self.schema_class``，不得派生新集合。"""
    store = _bare_weaviate()
    store.schema_class = "CXHMSMemory2"

    assert store._collection_name_for_agent("default") == "CXHMSMemory2"
    assert store._collection_name_for_agent("agent_x").startswith("CXHMSMemory2_")


# --------------------------------------------------------------------------- #
# 3: delete / get / check_exists 使用作用域集合名
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_delete_by_memory_id_uses_agent_scoped_collection():
    """删除必须打在 agent 作用域集合上（否则跨 agent 误删/漏删）。"""
    store = _bare_weaviate()
    store._client.collections.get.return_value = _collection_with_objects([])

    result = await store.delete_by_memory_id(7, agent_id="agent-beta")

    assert result is False, "无匹配对象时返回 False（语义：删过才 True）"
    store._client.collections.get.assert_called_once_with("CXHMSMemory_agent_beta")


@pytest.mark.asyncio
async def test_delete_by_memory_id_default_agent_uses_default_collection():
    """default agent 的删除必须落在历史集合 ``CXHMSMemory``。"""
    store = _bare_weaviate()
    store._client.collections.get.return_value = _collection_with_objects([])

    await store.delete_by_memory_id(7)

    store._client.collections.get.assert_called_once_with("CXHMSMemory")


@pytest.mark.asyncio
async def test_get_vector_by_id_uses_agent_scoped_collection():
    """读取必须打在 agent 作用域集合上，且返回结构含 memory_id / vector / metadata。"""
    store = _bare_weaviate()
    store._client.collections.get.return_value = _collection_with_objects(
        [_fake_object(5)]
    )

    result = await store.get_vector_by_id(5, agent_id="agent-beta")

    store._client.collections.get.assert_called_once_with("CXHMSMemory_agent_beta")
    assert result is not None
    assert result["memory_id"] == 5
    assert result["vector"] == [0.1, 0.2]
    # per-agent collection 无 agent_id 属性，故由入参回填作用域
    assert result["metadata"]["agent_id"] == "agent-beta"


@pytest.mark.asyncio
async def test_check_exists_uses_agent_scoped_collection():
    """存在性检查必须继承作用域：不同 agent 的同 memory_id 互不遮蔽。"""
    store = _bare_weaviate()
    store._client.collections.get.return_value = _collection_with_objects([])

    assert await store.check_exists(5, agent_id="agent-beta") is False
    store._client.collections.get.assert_called_once_with("CXHMSMemory_agent_beta")


# --------------------------------------------------------------------------- #
# 4: search_similar 不得按 agent_id 属性过滤（历史对象兜底）
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_search_similar_does_not_filter_on_agent_property():
    """检索必须只换集合、不追加 agent_id 属性过滤。

    per-agent collection 已做物理隔离；若再按 ``agent_id`` 属性过滤，
    历史（改造前）写入的对象因缺该属性会被 Weaviate 直接排除，导致语义检索静默失联。
    """
    store = _bare_weaviate()
    query = MagicMock()
    query.objects = []
    collection = MagicMock()
    collection.query.near_vector.return_value = query
    store._client.collections.get.return_value = collection

    results = await store.search_similar([0.1] * 4, agent_id="agent-beta")

    assert results == []
    store._client.collections.get.assert_called_once_with("CXHMSMemory_agent_beta")
    # 无 memory_type / filters 时不得挂任何属性过滤（含 agent_id）
    query.with_filters.assert_not_called()


# --------------------------------------------------------------------------- #
# 5: 继承 VectorStoreBase + delete_agent_collection 的 default 保护
# --------------------------------------------------------------------------- #


def test_weaviate_store_is_subclass_of_vector_store_base():
    """实现类必须显式继承冻结契约基类（否则契约一致性无法被类型系统兜住）。"""
    from backend.core.memory.vector_store import VectorStoreBase
    from backend.core.memory.weaviate_store import WeaviateVectorStore

    assert issubclass(WeaviateVectorStore, VectorStoreBase)
    assert isinstance(_bare_weaviate(), VectorStoreBase)


@pytest.mark.parametrize("agent_id", ["default", "", None])
def test_delete_agent_collection_refuses_default(agent_id):
    """``default`` 是历史集合并承载存量数据，清理请求必须被拒绝且不触达删除调用。"""
    store = _bare_weaviate()

    assert store.delete_agent_collection(agent_id) is False
    store._client.collections.delete.assert_not_called()


def test_delete_agent_collection_removes_per_agent_collection():
    """对照组：非 default 的 agent 集合应被真正删除（证明 default 保护不是全局失效）。"""
    store = _bare_weaviate()

    assert store.delete_agent_collection("agent-beta") is True
    store._client.collections.delete.assert_called_once_with("CXHMSMemory_agent_beta")
