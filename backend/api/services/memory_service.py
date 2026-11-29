"""MemoryService 接口适配层实现（E2 裁决 A）。

本模块把契约 `public/interface_stub/memory_service.pyi` 声明的 `MemoryService`
落到可实例化的适配实现上。适配层只做「参数规整 + 委托」，不复刻业务逻辑：

- 逐方法委托给 `backend.dependencies.get_memory_manager()` 返回的 `MemoryManager`；
- manager 的获取在方法体内延迟导入，避免 `api → services → api` 的模块级循环导入；
- 不在类属性或模块级持有 manager 引用：配置热重载会替换实例，持有引用会拿到旧实例；
- 不吞异常：契约声明的 `MemoryOperationError` / `ValueError` / `VectorStoreError`
  以及依赖层的 503 均原样向上抛，由调用方按契约处理。

@version 1.0.0
@see public/interface_stub/memory_service.pyi
@see public/schema/memory.json
"""

from typing import Any, Dict, List, Optional


class MemoryService:
    """记忆服务接口。

    提供记忆的写入、查询、搜索、召回、批量操作与衰减管理能力。
    所有记忆数据必须符合 public/schema/memory.json 契约。
    """

    def __init__(self) -> None:
        """不做重活：仅占位，manager 在每次调用时惰性获取。"""

    # ------------------------------------------------------------------ #
    # 内部工具
    # ------------------------------------------------------------------ #
    @staticmethod
    def _manager():
        """惰性获取 MemoryManager。

        在方法体内延迟导入 `get_memory_manager`，既避免循环导入，
        也保证每次调用都取到当前的服务实例（配置热重载后不会残留旧引用）。
        """
        from backend.dependencies import get_memory_manager

        return get_memory_manager()

    # ------------------------------------------------------------------ #
    # 写入 / 查询 / 更新 / 删除
    # ------------------------------------------------------------------ #
    def write_memory(
        self,
        content: str,
        memory_type: str = "long_term",
        importance: int = 3,
        tags: Optional[List[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        permanent: bool = False,
        emotion_score: float = 0.0,
        workspace_id: str = "default",
        agent_id: str = "default",
    ) -> int:
        """写入一条记忆，返回新记忆 ID。

        Raises:
            MemoryOperationError: 写入失败（数据库错误/向量索引失败）
            ValueError: content 为空或 importance 越界
        """
        return self._manager().write_memory(
            content=content,
            memory_type=memory_type,
            importance=importance,
            tags=tags,
            metadata=metadata,
            permanent=permanent,
            emotion_score=emotion_score,
            workspace_id=workspace_id,
            agent_id=agent_id,
        )

    def get_memory(self, memory_id: int, include_deleted: bool = False, agent_id: str = "default") -> Optional[Dict[str, Any]]:
        """按 ID 获取单条记忆；不存在返回 None。

        Args:
            include_deleted: 是否包含已软删除的记忆，默认 False（不包含）

        Raises:
            MemoryOperationError: 查询失败
        """
        return self._manager().get_memory(
            memory_id=memory_id,
            include_deleted=include_deleted,
            agent_id=agent_id,
        )

    def update_memory(
        self,
        memory_id: int,
        new_content: Optional[str] = None,
        new_importance: Optional[int] = None,
        new_tags: Optional[List[str]] = None,
        new_metadata: Optional[Dict[str, Any]] = None,
        agent_id: str = "default",
    ) -> bool:
        """更新记忆字段；返回是否成功。不存在返回 False。

        Raises:
            MemoryOperationError: 更新失败
            ValueError: importance 越界
        """
        return self._manager().update_memory(
            memory_id=memory_id,
            new_content=new_content,
            new_importance=new_importance,
            new_tags=new_tags,
            new_metadata=new_metadata,
            agent_id=agent_id,
        )

    def delete_memory(
        self, memory_id: int, soft_delete: bool = True, agent_id: str = "default"
    ) -> bool:
        """删除记忆。soft_delete=True 软删除，False 硬删除。返回是否成功。

        Raises:
            MemoryOperationError: 删除失败
        """
        return self._manager().delete_memory(
            memory_id=memory_id,
            soft_delete=soft_delete,
            agent_id=agent_id,
        )

    # ------------------------------------------------------------------ #
    # 搜索 / 召回 / 统计
    # ------------------------------------------------------------------ #
    def search_memories(
        self,
        query: Optional[str] = None,
        memory_type: Optional[str] = None,
        tags: Optional[List[str]] = None,
        time_range: Optional[str] = None,
        limit: int = 10,
        offset: int = 0,
        include_deleted: bool = False,
        workspace_id: str = "default",
        agent_id: str = "default",
    ) -> List[Dict[str, Any]]:
        """多条件搜索记忆，返回记忆字典列表。

        Raises:
            MemoryOperationError: 搜索失败
        """
        return self._manager().search_memories(
            query=query,
            memory_type=memory_type,
            tags=tags,
            time_range=time_range,
            limit=limit,
            offset=offset,
            include_deleted=include_deleted,
            workspace_id=workspace_id,
            agent_id=agent_id,
        )

    def recall_memory(
        self, memory_id: int, emotion_intensity: float = 0.0, agent_id: str = "default"
    ) -> Optional[Dict[str, Any]]:
        """召回记忆并更新 reactivation_count 与心理年龄。

        Raises:
            MemoryOperationError: 召回失败
        """
        return self._manager().recall_memory(
            memory_id=memory_id,
            emotion_intensity=emotion_intensity,
            agent_id=agent_id,
        )

    def get_statistics(self, workspace_id: str = "default") -> Dict[str, Any]:
        """返回记忆统计信息。

        Raises:
            MemoryOperationError: 统计失败
        """
        return self._manager().get_statistics(workspace_id=workspace_id)

    def is_vector_search_enabled(self) -> bool:
        """返回向量搜索是否启用。纯查询，不抛异常。"""
        return self._manager().is_vector_search_enabled()

    # ------------------------------------------------------------------ #
    # 向量检索（async）
    # ------------------------------------------------------------------ #
    async def hybrid_search(
        self,
        query: str,
        memory_type: Optional[str] = None,
        tags: Optional[List[str]] = None,
        limit: int = 5,
        workspace_id: Optional[str] = None,
        agent_id: str = "default",
    ) -> List[Dict[str, Any]]:
        """混合（向量+关键词）搜索记忆。

        Raises:
            VectorStoreError: 向量库不可用或查询失败
        """
        return await self._manager().hybrid_search(
            query=query,
            memory_type=memory_type,
            tags=tags,
            limit=limit,
            workspace_id=workspace_id,
            agent_id=agent_id,
        )

    async def semantic_search(
        self, query: str, memory_type: Optional[str] = None, limit: int = 10, agent_id: str = "default"
    ) -> List[Dict[str, Any]]:
        """纯向量语义搜索。

        Args:
            memory_type: 记忆类型过滤，None 表示不过滤

        Raises:
            VectorStoreError: 向量库未启用或查询失败
        """
        return await self._manager().semantic_search(
            query=query,
            memory_type=memory_type,
            limit=limit,
            agent_id=agent_id,
        )

    # ------------------------------------------------------------------ #
    # 批量操作
    # ------------------------------------------------------------------ #
    def batch_write_memories(
        self, memories: List[Dict[str, Any]], raise_on_error: bool = False
    ) -> Dict[str, Any]:
        """批量写入记忆，返回 {success_count, failed_count, errors}。

        Raises:
            MemoryOperationError: raise_on_error=True 时首个失败即抛出
        """
        return self._manager().batch_write_memories(
            memories=memories,
            raise_on_error=raise_on_error,
        )

    def batch_update_memories(
        self, updates: List[Dict[str, Any]], raise_on_error: bool = False, agent_id: str = "default"
    ) -> Dict[str, Any]:
        """批量更新记忆。

        Args:
            updates: 更新列表，每个包含 memory_id 和要更新的字段
            raise_on_error: 遇到错误是否抛出异常
            agent_id: Agent ID
        """
        return self._manager().batch_update_memories(
            updates=updates,
            raise_on_error=raise_on_error,
            agent_id=agent_id,
        )

    def batch_delete_memories(
        self,
        memory_ids: List[int],
        soft_delete: bool = True,
        raise_on_error: bool = False,
        agent_id: str = "default",
    ) -> Dict[str, Any]:
        """批量删除记忆。"""
        return self._manager().batch_delete_memories(
            memory_ids=memory_ids,
            soft_delete=soft_delete,
            raise_on_error=raise_on_error,
            agent_id=agent_id,
        )

    # ------------------------------------------------------------------ #
    # 衰减管理
    # ------------------------------------------------------------------ #
    def sync_decay_values(self, workspace_id: str = "default") -> Dict[str, Any]:
        """同步衰减分数。"""
        return self._manager().sync_decay_values(workspace_id=workspace_id)
