import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional

from backend.core.logging_config import get_contextual_logger

logger = get_contextual_logger(__name__)


@dataclass
class SyncResult:
    total_checked: int = 0
    synced: int = 0
    removed: int = 0
    errors: int = 0
    skipped: int = 0
    details: List[str] = None


def list_syncable_agents(sqlite_manager) -> List[str]:
    """列出需要做「非 default 作用域」同步的 agent 标识

    取数来源为 ``sqlite_manager.list_registered_agents()``（A3-1）。旧版 manager 或
    测试替身可能没有该方法，此时返回空列表——调用方只跑 default 阶段，不报错。

    Args:
        sqlite_manager: SQLite 管理器实例，可能不具备 ``list_registered_agents``

    Returns:
        去重后的 agent 标识列表，已剔除 ``"default"`` 与空值；异常时返回空列表
    """
    lister = getattr(sqlite_manager, "list_registered_agents", None)
    if not callable(lister):
        return []

    try:
        raw_agents = lister()
    except Exception as e:
        logger.warning(f"获取已注册 agent 列表失败，跳过 agent 作用域同步: {e}")
        return []

    if not isinstance(raw_agents, (list, tuple, set)):
        try:
            raw_agents = list(raw_agents)
        except TypeError:
            # 不可迭代（如测试替身的 MagicMock 未配置返回值）→ 视为无 agent 需同步
            return []

    syncable: List[str] = []
    for agent_id in raw_agents:
        if not isinstance(agent_id, str) or not agent_id or agent_id == "default":
            continue
        if agent_id not in syncable:
            syncable.append(agent_id)
    return syncable


async def sync_agent_scope(
    store,
    sqlite_manager,
    agent_id: str,
    result: SyncResult,
    last_sync_time: str = None,
) -> None:
    """同步单个非 default agent 作用域的记忆向量（供各后端 ``sync_with_sqlite`` 复用）

    只做「读该 agent 的记忆 → 比对已有向量 → 写入」，全程通过 ``store`` 的公开方法
    （``get_vector_by_id`` / ``add_memory_vector`` / ``update_memory_vector``）操作，
    不访问任何后端私有属性，因此四个向量后端可共用同一实现。

    计数口径与各后端 default 阶段保持一致：
    - ``total_checked``：纳入本次比对的记忆条数（增量模式下为按 ``updated_at`` 过滤后）
    - ``synced``：实际写入成功的条数（新建或内容变更后重写）
    - ``skipped``：未尝试写入（缺少 embedding 模型）的条数
    - ``errors``：尝试写入但失败（含空向量防御返回 False）的条数

    Args:
        store: 向量存储实例
        sqlite_manager: SQLite 管理器，需支持 ``search_memories(agent_id=...)``
        agent_id: 目标 agent 标识，调用方须保证不是 ``"default"``
        result: 累计计数的同步结果对象，本函数原地累加，``details`` 为 None 时自动初始化
        last_sync_time: 增量同步基准时间（ISO 字符串），None 表示全量

    Raises:
        Exception: 读取记忆或读写向量时抛出的异常不在此吞掉，由调用方捕获并计入 errors
    """
    if result.details is None:
        result.details = []

    memories = sqlite_manager.search_memories(
        memory_type=None, limit=10000, include_deleted=False, agent_id=agent_id
    )

    if last_sync_time:
        memories = [
            m for m in memories if m.get("updated_at") and m.get("updated_at") > last_sync_time
        ]

    result.total_checked += len(memories)

    embedding_model = getattr(store, "embedding_model", None)
    update_fn = getattr(store, "update_memory_vector", None)

    for memory in memories:
        memory_id = memory.get("id")
        content = memory.get("content") or ""
        if not content:
            continue

        existing = await store.get_vector_by_id(memory_id, agent_id=agent_id)
        if existing is not None and existing.get("content") == content:
            # 已存在且内容一致，无需写入
            continue

        if not embedding_model:
            # 依赖缺失：未尝试写入，计 skipped（区别于写入失败的 errors）
            result.skipped += 1
            continue

        embedding = await embedding_model.get_embedding(content)

        if existing is None:
            success = await store.add_memory_vector(
                memory_id=memory_id,
                content=content,
                embedding=embedding,
                metadata=memory,
                agent_id=agent_id,
            )
            action = "创建"
        else:
            # 优先走后端自带的更新方法（如 Weaviate 有独立 update_memory_vector），
            # 未提供时退回 add_memory_vector（各后端内部已是幂等「先删后插」）
            if callable(update_fn):
                success = await update_fn(
                    memory_id=memory_id,
                    content=content,
                    embedding=embedding,
                    metadata=memory,
                    agent_id=agent_id,
                )
            else:
                success = await store.add_memory_vector(
                    memory_id=memory_id,
                    content=content,
                    embedding=embedding,
                    metadata=memory,
                    agent_id=agent_id,
                )
            action = "更新"

        if success:
            result.synced += 1
            result.details.append(f"{action}: {memory_id} (agent={agent_id})")
        else:
            # 未写入（空向量防御等返回 False）：如实计 errors，不虚报 synced
            result.errors += 1


class VectorStoreBase:
    """向量存储基类

    agent 隔离契约（2026-11-29 冻结）：所有读写方法统一携带 ``agent_id``，
    作用域为「该 agent 的向量空间」。各 agent 的记忆表 id 独立自增，仅用
    ``memory_id`` 作主键会让不同 agent 的同 id 向量互相覆盖，故实现方必须把
    ``agent_id`` 落实为实际的隔离边界（per-agent collection 或等价机制）。
    ``default`` 为默认 agent，须回退到历史集合，保证存量数据可读。
    """

    def is_available(self) -> bool:
        """检查向量存储是否可用"""
        raise NotImplementedError

    async def add_memory_vector(
        self,
        memory_id: int,
        content: str,
        embedding: List[float],
        metadata: Dict = None,
        agent_id: str = "default",
    ) -> bool:
        """添加记忆向量

        Args:
            memory_id: 记忆 ID（在 agent 作用域内唯一）
            content: 记忆内容
            embedding: 向量
            metadata: 元数据
            agent_id: 记忆所属 agent，用于隔离作用域
        """
        raise NotImplementedError

    async def search_similar(
        self,
        query_embedding: List[float],
        limit: int = 10,
        memory_type: str = None,
        min_score: float = 0.5,
        agent_id: str = "default",
        filters: Dict = None,
    ) -> List[Dict]:
        """搜索相似向量

        Args:
            agent_id: 检索作用域所属 agent（``None`` 视为 ``default``）
            filters: 附加属性过滤（当前仅 Weaviate 消费，其余实现接受并忽略）
        """
        raise NotImplementedError

    async def delete_by_memory_id(self, memory_id: int, agent_id: str = "default") -> bool:
        """根据记忆ID删除向量（限定 agent 作用域）"""
        raise NotImplementedError

    async def get_vector_by_id(self, memory_id: int, agent_id: str = "default") -> Optional[Dict]:
        """根据ID获取向量（限定 agent 作用域）"""
        raise NotImplementedError

    async def check_exists(self, memory_id: int, agent_id: str = "default") -> bool:
        """检查向量是否存在（限定 agent 作用域）"""
        raise NotImplementedError

    async def sync_with_sqlite(self, sqlite_manager, last_sync_time: str = None) -> SyncResult:
        """与SQLite同步数据

        Args:
            sqlite_manager: SQLite管理器实例
            last_sync_time: 上次同步时间，用于增量同步
        """
        raise NotImplementedError

    def get_collection_info(self, agent_id: str = "default") -> Dict:
        """获取集合信息（限定 agent 作用域）"""
        raise NotImplementedError

    def clear_collection(self, agent_id: str = "default") -> bool:
        """清空集合（限定 agent 作用域）"""
        raise NotImplementedError

    def delete_agent_collection(self, agent_id: str) -> bool:
        """删除某个 agent 的向量集合（agent 生命周期清理）

        ``default`` 为历史集合，禁止删除，实现方须返回 False。

        Args:
            agent_id: 待清理的 agent 标识

        Returns:
            是否实际删除了集合
        """
        raise NotImplementedError

    def close(self):
        """关闭连接"""
        raise NotImplementedError


class QdrantVectorStore(VectorStoreBase):
    """Qdrant向量存储实现"""

    COLLECTION_NAME = "memory_vectors"

    def __init__(
        self,
        host: str = "localhost",
        port: int = 6333,
        vector_size: int = 768,
        collection_name: str = None,
        embedding_model=None,
    ):
        self.host = host
        self.port = port
        self.vector_size = vector_size
        self.collection_name = collection_name or self.COLLECTION_NAME
        self.embedding_model = embedding_model

        self._client = None
        self._lock = threading.Lock()
        # 实例级集合名缓存：记录已确认存在的集合，避免每次写入都调用 get_collections
        self._known_collections = set()
        self._initialize_client()

    def _initialize_client(self):
        try:
            from qdrant_client import QdrantClient
            from qdrant_client.models import Distance, PointStruct, VectorParams

            self._client = QdrantClient(host=self.host, port=self.port)
            self._ensure_collection()
            logger.info(f"Qdrant向量存储初始化完成: {self.host}:{self.port}")
        except ImportError:
            logger.warning("qdrant-client未安装，向量功能不可用")
            self._client = None

    def _collection_name_for_agent(self, agent_id: str = "default") -> str:
        """根据 agent_id 计算其作用域集合名

        - ``default`` 或空 ``agent_id`` → ``self.collection_name``（历史集合，保证存量数据可读）
        - 其他 agent → ``{self.collection_name}_{safe}``，实现 per-agent 物理隔离
        - ``agent_id`` 中的非字母/数字/下划线字符统一替换为 ``_``；
          若替换后的段首字符不是字母/下划线，则补 ``agent_`` 前缀
          （避免集合名中出现以数字开头的段，与 SQLite 侧命名口径保持一致）

        Args:
            agent_id: 记忆所属 agent，``None``/空串视为 ``default``

        Returns:
            该 agent 的作用域集合名
        """
        if not agent_id or agent_id == "default":
            return self.collection_name

        import re

        safe = re.sub(r"[^a-zA-Z0-9_]", "_", agent_id)
        if not safe or not re.match(r"^[a-zA-Z_]", safe):
            safe = f"agent_{safe}"
        return f"{self.collection_name}_{safe}"

    def _ensure_collection(self, agent_id: str = "default") -> bool:
        """确保指定 agent 的作用域集合存在（不存在则创建）

        Args:
            agent_id: 记忆所属 agent，``default`` 对应历史集合

        Returns:
            True 表示集合可用（已存在或创建成功）；False 表示不可用或创建失败
        """
        if not self._client:
            return False

        collection_name = self._collection_name_for_agent(agent_id)

        try:
            from qdrant_client.models import Distance, VectorParams

            collections = self._client.get_collections().collections
            collection_names = [c.name for c in collections]

            if collection_name not in collection_names:
                self._client.create_collection(
                    collection_name=collection_name,
                    vectors_config=VectorParams(size=self.vector_size, distance=Distance.COSINE),
                )
                logger.info(f"创建Qdrant集合: {collection_name} (agent_id={agent_id})")
            return True
        except Exception as e:
            logger.error(f"检查/创建集合失败 (agent_id={agent_id}): {e}")
            return False

    def _ensure_collection_for_agent(self, agent_id: str = "default") -> bool:
        """按需为指定 agent 懒创建集合，并在实例内缓存已确认存在的集合名

        缓存用于避免每次写入都调用 ``get_collections`` 做全量探测；
        ``default`` 集合在初始化阶段已创建，命中缓存后直接返回。

        Args:
            agent_id: 记忆所属 agent

        Returns:
            True 表示集合可用；False 表示 Qdrant 不可用或创建失败
        """
        collection_name = self._collection_name_for_agent(agent_id)

        known = getattr(self, "_known_collections", None)
        if known is None:
            known = set()
            self._known_collections = known

        if collection_name in known:
            return True

        if not self._ensure_collection(agent_id):
            return False

        known.add(collection_name)
        return True

    def is_available(self) -> bool:
        return self._client is not None

    async def add_memory_vector(
        self,
        memory_id: int,
        content: str,
        embedding: List[float],
        metadata: Dict = None,
        agent_id: str = "default",
    ) -> bool:
        if not self._client:
            return False
        if not embedding:
            # 空向量防御：不写入无向量对象（与 weaviate / chroma / milvus 口径一致；
            # qdrant 用 upsert 天然幂等，无需先删后插）
            logger.warning(
                f"Qdrant 空向量防御: memory_id={memory_id}, 原因=embedding 为空（None 或空序列），未写入"
            )
            return False

        try:
            from qdrant_client.models import PointStruct

            # 非 default agent 走独立集合（懒创建）；default 复用历史集合，保持现有行为
            if agent_id and agent_id != "default":
                self._ensure_collection_for_agent(agent_id)
            collection_name = self._collection_name_for_agent(agent_id)

            point = PointStruct(
                id=memory_id,
                vector=embedding,
                payload={
                    "content": content,
                    "memory_id": memory_id,
                    "created_at": datetime.now().isoformat(),
                    **(metadata or {}),
                    # agent_id 放在 metadata 之后写入，保证 payload 中的 agent_id 与集合作用域一致
                    "agent_id": agent_id or "default",
                },
            )
            self._client.upsert(collection_name=collection_name, points=[point])
            logger.debug(f"向量已添加: memory_id={memory_id}, collection={collection_name}")
            return True
        except Exception as e:
            logger.error(f"添加向量失败: {e}")
            return False

    async def search_similar(
        self,
        query_embedding: List[float],
        limit: int = 10,
        memory_type: str = None,
        min_score: float = 0.5,
        agent_id: str = "default",
        filters: Dict = None,
    ) -> List[Dict]:
        if not self._client:
            return []

        try:
            from qdrant_client.models import FieldCondition, Filter, MatchValue

            # 构建过滤条件：agent 隔离由集合边界承担，条件只保留 memory_type
            conditions = []
            if memory_type:
                conditions.append(FieldCondition(key="type", match=MatchValue(value=memory_type)))
            search_filter = Filter(must=conditions) if conditions else None

            collection_name = self._collection_name_for_agent(agent_id)
            results = self._client.search(
                collection_name=collection_name,
                query_vector=query_embedding,
                limit=limit,
                query_filter=search_filter,
            )

            # Qdrant 使用 COSINE 距离时，返回的 score 已经是相似度分数（越大越相似），无需转换
            filtered_results = []
            for r in results:
                similarity_score = r.score
                if similarity_score >= min_score:
                    filtered_results.append(
                        {
                            "memory_id": r.id,
                            "score": similarity_score,
                            "content": r.payload.get("content"),
                            "metadata": r.payload,
                        }
                    )

            return filtered_results
        except Exception as e:
            logger.error(f"向量搜索失败: {e}")
            return []

    async def delete_by_memory_id(self, memory_id: int, agent_id: str = "default") -> bool:
        if not self._client:
            return False

        try:
            collection_name = self._collection_name_for_agent(agent_id)
            self._client.delete_points(collection_name=collection_name, points=[memory_id])
            return True
        except Exception as e:
            logger.error(f"删除向量失败: {e}")
            return False

    async def get_vector_by_id(self, memory_id: int, agent_id: str = "default") -> Optional[Dict]:
        if not self._client:
            return None

        try:
            from qdrant_client.models import FieldCondition, Filter, MatchValue

            collection_name = self._collection_name_for_agent(agent_id)
            results = self._client.search(
                collection_name=collection_name,
                query_vector=[0.0] * self.vector_size,
                limit=1,
                query_filter=Filter(
                    must=[FieldCondition(key="memory_id", match=MatchValue(value=memory_id))]
                ),
            )

            if results:
                r = results[0]
                return {
                    "memory_id": r.id,
                    "content": r.payload.get("content"),
                    "metadata": r.payload,
                }
            return None
        except Exception as e:
            logger.error(f"获取向量失败: {e}")
            return None

    async def check_exists(self, memory_id: int, agent_id: str = "default") -> bool:
        result = await self.get_vector_by_id(memory_id, agent_id=agent_id)
        return result is not None

    async def sync_with_sqlite(self, sqlite_manager, last_sync_time: str = None) -> SyncResult:
        if not self._client:
            return SyncResult(errors=1, details=["Qdrant不可用"])

        result = SyncResult(details=[])

        try:
            if last_sync_time:
                logger.info(f"开始增量同步 (since {last_sync_time})...")
            else:
                logger.info("开始SQLite与Qdrant全量数据同步...")

            memories = sqlite_manager.search_memories(
                memory_type=None, limit=10000, include_deleted=False
            )

            if last_sync_time:
                memories = [
                    m
                    for m in memories
                    if m.get("updated_at") and m.get("updated_at") > last_sync_time
                ]
                logger.info(f"增量同步: 筛选出 {len(memories)} 条需要同步的记忆")

            result.total_checked = len(memories)

            for memory in memories:
                memory_id = memory["id"]
                content = memory["content"]

                try:
                    existing = await self.get_vector_by_id(memory_id)

                    if existing is None:
                        logger.info(f"向量不存在，创建: memory_id={memory_id}")
                        if self.embedding_model:
                            embedding = await self.embedding_model.get_embedding(content)
                            success = await self.add_memory_vector(
                                memory_id=memory_id,
                                content=content,
                                embedding=embedding,
                                metadata=memory,
                            )
                            if success:
                                result.synced += 1
                                result.details.append(f"创建: {memory_id}")
                            else:
                                # 未写入（空向量防御等返回 False）：如实计 errors，不虚报 synced（对齐 chroma 口径）
                                result.errors += 1
                        else:
                            # embedding 模型缺失：未尝试写入，计 skipped（区别于写入失败的 errors；GN-004 第十/十一轮 O-2）
                            result.skipped += 1
                    elif existing.get("content") != content:
                        logger.info(f"内容不一致，更新: memory_id={memory_id}")
                        if self.embedding_model:
                            embedding = await self.embedding_model.get_embedding(content)
                            # qdrant 使用 upsert（同 id 覆盖，天然幂等），无需先删后插；
                            # 原 delete 属冗余调用，且 delete 成功而 upsert 失败会「旧已删、新未写」（GN-004 第十轮 R-3）
                            success = await self.add_memory_vector(
                                memory_id=memory_id,
                                content=content,
                                embedding=embedding,
                                metadata=memory,
                            )
                            if success:
                                result.synced += 1
                                result.details.append(f"更新: {memory_id}")
                            else:
                                # 未写入（空向量防御等返回 False）：如实计 errors，不虚报 synced（对齐 chroma 口径）
                                result.errors += 1
                        else:
                            # embedding 模型缺失：未尝试写入，计 skipped（区别于写入失败的 errors；GN-004 第十/十一轮 O-2）
                            result.skipped += 1

                except Exception as e:
                    result.errors += 1
                    logger.error(f"同步记忆失败: {memory_id}, {e}")

            logger.info(
                f"同步完成: checked={result.total_checked}, synced={result.synced}, "
                f"errors={result.errors}, skipped={result.skipped}"
            )

        except Exception as e:
            result.errors += 1
            result.details.append(f"同步过程错误: {e}")
            logger.error(f"同步过程失败: {e}")

        # 阶段 2：同步其余已注册 agent 的独立作用域（A3-1）。
        # default 已由阶段 1 覆盖，这里跳过；单个 agent 失败只计 errors 并继续下一个。
        for agent in list_syncable_agents(sqlite_manager):
            try:
                await sync_agent_scope(self, sqlite_manager, agent, result, last_sync_time)
            except Exception as e:
                result.errors += 1
                result.details.append(f"agent {agent} 同步失败: {e}")
                logger.error(f"agent {agent} 同步失败: {e}")

        return result

    def get_collection_info(self, agent_id: str = "default") -> Dict:
        if not self._client:
            return {"error": "Qdrant不可用"}

        try:
            collection_name = self._collection_name_for_agent(agent_id)
            info = self._client.get_collection(collection_name)
            return {
                "vectors_count": info.vectors_count,
                "indexed_vectors_count": info.indexed_vectors_count,
                "status": info.status,
                "collection_name": collection_name,
                "agent_id": agent_id,
            }
        except Exception as e:
            return {"error": str(e)}

    def clear_collection(self, agent_id: str = "default") -> bool:
        if not self._client:
            return False

        try:
            from qdrant_client.models import Filter

            collection_name = self._collection_name_for_agent(agent_id)
            self._client.delete_points(collection_name=collection_name, points=Filter())
            logger.info(f"集合已清空: {collection_name} (agent_id={agent_id})")
            return True
        except Exception as e:
            logger.error(f"清空集合失败: {e}")
            return False

    def delete_agent_collection(self, agent_id: str) -> bool:
        """删除指定 agent 的 Qdrant 集合（default 历史集合不删）"""
        if not self._client or not agent_id or agent_id == "default":
            return False

        collection_name = self._collection_name_for_agent(agent_id)
        try:
            self._client.delete_collection(collection_name=collection_name)
            # 失效缓存：后续同名 agent 再写入时会重新懒创建
            getattr(self, "_known_collections", set()).discard(collection_name)
            logger.info(f"已删除 agent 集合: {collection_name} (agent_id={agent_id})")
            return True
        except Exception as e:
            logger.warning(f"删除 agent 集合失败 (agent_id={agent_id}): {e}")
            return False

    def close(self):
        if self._client:
            try:
                self._client.close()
            except Exception as e:
                logger.warning(f"关闭Qdrant客户端失败: {e}")


def create_vector_store(backend: str = "milvus_lite", **kwargs) -> VectorStoreBase:
    """
    创建向量存储实例

    Args:
        backend: 向量存储后端类型 ("milvus_lite", "chroma", "qdrant", "weaviate", "weaviate_embedded")
        **kwargs: 向量存储配置参数

    Returns:
        VectorStoreBase: 向量存储实例
    """
    if backend == "milvus_lite":
        from .milvus_lite_store import MilvusLiteVectorStore

        return MilvusLiteVectorStore(**kwargs)
    elif backend == "chroma":
        from .chroma_store import ChromaVectorStore

        return ChromaVectorStore(**kwargs)
    elif backend == "qdrant":
        return QdrantVectorStore(**kwargs)
    elif backend == "weaviate":
        from .weaviate_store import WeaviateVectorStore

        # 移除可能存在的 embedded 参数，避免重复
        kwargs.pop("embedded", None)
        return WeaviateVectorStore(embedded=False, **kwargs)
    elif backend == "weaviate_embedded":
        from .weaviate_store import WeaviateVectorStore

        # 移除可能存在的 embedded 参数，避免重复
        kwargs.pop("embedded", None)
        return WeaviateVectorStore(embedded=True, **kwargs)
    else:
        logger.warning(f"未知的向量存储后端: {backend}, 使用Chroma")
        from .chroma_store import ChromaVectorStore

        return ChromaVectorStore(**kwargs)
