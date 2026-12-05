import os
import re
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional

from backend.core.logging_config import get_contextual_logger
from backend.core.paths import data_path, resolve_data_path

# SyncResult 复用基类中的定义，保证各后端返回同一类型（契约一致性）。
# 本模块历史上曾自行定义同名 dataclass，现统一改为 re-export：
# 外部若仍 `from .chroma_store import SyncResult` 亦可正常工作。
from .vector_store import SyncResult, VectorStoreBase, list_syncable_agents, sync_agent_scope

logger = get_contextual_logger(__name__)


class ChromaVectorStore(VectorStoreBase):
    """Chroma向量存储实现 - 支持Windows/Linux/macOS"""

    COLLECTION_NAME = "memory_vectors"

    def __init__(
        self,
        db_path: str = data_path("chroma_db"),
        vector_size: int = 768,
        collection_name: str = None,
        embedding_model=None,
        persistent: bool = True,
    ):
        # 配置中的 "data/..." 路径跟随数据根（CXHMS_DATA_DIR），避免沙盒写入真实仓库
        self.db_path = resolve_data_path(db_path)
        self.vector_size = vector_size
        self.collection_name = collection_name or self.COLLECTION_NAME
        self.embedding_model = embedding_model
        self.persistent = persistent

        self._client = None
        self._collection = None
        # per-agent 作用域集合句柄缓存：{集合名: collection}，避免每次调用重复 get_or_create
        self._agent_collections: Dict[str, Any] = {}
        self._lock = threading.Lock()
        self._initialize_client()

    def _initialize_client(self):
        try:
            import chromadb

            os.environ["ANONYMIZED_TELEMETRY"] = "False"
            os.environ["CHROMA_TELEMETRY"] = "False"

            if self.persistent:
                os.makedirs(
                    os.path.dirname(self.db_path) if os.path.dirname(self.db_path) else ".",
                    exist_ok=True,
                )
                self._client = chromadb.PersistentClient(path=self.db_path)
            else:
                self._client = chromadb.EphemeralClient()

            self._ensure_collection()
            mode = "持久化" if self.persistent else "内存"
            logger.info(f"Chroma向量存储初始化完成 ({mode}模式): {self.collection_name}")
        except ImportError:
            logger.warning("chromadb未安装，向量功能不可用")
            self._client = None
        except Exception as e:
            logger.error(f"Chroma初始化失败: {e}")
            self._client = None

    def _ensure_collection(self):
        if not self._client:
            return

        try:
            self._collection = self._client.get_or_create_collection(
                name=self.collection_name, metadata={"hnsw:space": "cosine"}
            )
            logger.info(f"Chroma集合已就绪: {self.collection_name}")
        except Exception as e:
            logger.error(f"检查/创建集合失败: {e}")

    def _collection_name_for_agent(self, agent_id: str = "default") -> str:
        """解析 agent 对应的 Chroma 集合名。

        - agent_id 为空或 ``"default"`` 时返回历史集合名 ``self.collection_name``，
          保证存量数据（未按 agent 拆分前的写入）仍可读写
        - 其他 agent_id 返回 ``{collection_name}_{safe}``，其中 ``safe`` 由 agent_id 中
          非字母/数字/下划线的字符替换为 ``_`` 得到；若 safe 首字符不是字母或下划线，
          补 ``agent_`` 前缀，避免拼接出的集合名以数字开头而不被 Chroma 接受

        Args:
            agent_id: 智能体标识，``"default"`` 表示历史共享集合

        Returns:
            str: 该 agent 作用域的集合名
        """
        if not agent_id or agent_id == "default":
            return self.collection_name

        safe = re.sub(r"[^a-zA-Z0-9_]", "_", agent_id)
        if not safe or not (safe[0].isalpha() or safe[0] == "_"):
            safe = f"agent_{safe}"
        return f"{self.collection_name}_{safe}"

    def _collection_for_agent(self, agent_id: str = "default"):
        """获取 agent 作用域集合（default 直取历史集合，其他懒创建并缓存）。

        隔离由集合边界承担：不同 agent 的 memory_id 各自独立自增，落到不同集合后
        彼此不再覆盖；default 沿用历史集合，避免存量数据失效。

        Args:
            agent_id: 智能体标识，``"default"`` 表示历史共享集合

        Returns:
            chromadb Collection 或 None（客户端不可用 / 创建失败）
        """
        if not agent_id or agent_id == "default":
            return self._collection
        if not self._client:
            return None

        cache = getattr(self, "_agent_collections", None)
        if cache is None:
            cache = {}
            self._agent_collections = cache

        collection_name = self._collection_name_for_agent(agent_id)
        cached = cache.get(collection_name)
        if cached is not None:
            return cached

        try:
            collection = self._client.get_or_create_collection(
                name=collection_name, metadata={"hnsw:space": "cosine"}
            )
            cache[collection_name] = collection
            logger.info(f"Chroma per-agent 集合已就绪: {collection_name} (agent_id={agent_id})")
            return collection
        except Exception as e:
            logger.error(f"创建/检查 per-agent 集合失败 (agent_id={agent_id}): {e}")
            return None

    def is_available(self) -> bool:
        return self._client is not None and self._collection is not None

    async def add_memory_vector(
        self,
        memory_id: int,
        content: str,
        embedding: List[float],
        metadata: Dict = None,
        agent_id: str = "default",
    ) -> bool:
        # 空向量防御前置：embedding 为空（None / 空序列）时写入会产生无向量对象，
        # 读取路径将抛异常，故直接拒绝写入（日志如实，不谎报成功）；
        # 提前返回也避免为无效写入创建空的 per-agent 集合。
        if not embedding:
            logger.warning(
                f"Chroma 空向量防御: memory_id={memory_id}, "
                f"原因=embedding 为空（None 或空序列），未写入"
            )
            return False

        # 元数据显式声明的 agent_id 优先：写入所用集合必须与落库的 agent_id 字段一致
        effective_agent_id = (metadata or {}).get("agent_id") or agent_id or "default"
        collection = self._collection_for_agent(effective_agent_id)
        if not collection:
            return False

        previous = None  # 前置初始化：except 中引用时不受「被调函数是否抛异常」影响（GN-004 第十二轮 N-3）
        try:
            # 写入幂等：chroma 的 add 非幂等（重复 id 会冲突/报错），
            # 故插入前先删除同 memory_id 的既存对象（先删后插），使同一 memory_id 至多保留 1 个实体。
            # 无旧实体时 delete_by_memory_id 返回 False 属正常，不作为失败处理。
            # 回滚材料：删除前先取回旧实体，若插入抛异常则回填——避免「旧已删、新未写」（GN-004 第十一轮 / 人类 [V] 第二轮）
            # 读写均限定在 effective_agent_id 的作用域集合内：各 agent 的 memory_id 独立自增，
            # 集合边界隔离后不再互相覆盖。
            previous = await self.get_vector_by_id(memory_id, agent_id=effective_agent_id)
            await self.delete_by_memory_id(memory_id, agent_id=effective_agent_id)

            collection.add(
                ids=[str(memory_id)],
                embeddings=[embedding],
                documents=[content],
                metadatas=[
                    {
                        "memory_id": memory_id,
                        "created_at": datetime.now().isoformat(),
                        **(metadata or {}),
                        "agent_id": (metadata or {}).get("agent_id") or agent_id,
                    }
                ],
            )
            logger.debug(
                f"向量已添加: memory_id={memory_id}, agent_id={effective_agent_id}"
            )
            return True
        except Exception as e:
            logger.error(f"添加向量失败: {e}")
            await self._rollback_to_previous(memory_id, previous, agent_id=effective_agent_id)
            return False

    async def _rollback_to_previous(
        self, memory_id: int, previous: Optional[Dict], agent_id: str = "default"
    ) -> None:
        """插入失败后尽力回填删除前的旧实体（best-effort，失败仅记日志）。

        Args:
            memory_id: 记忆 ID
            previous: 删除前取回的旧实体（含 embedding / content / metadata）；为空则无旧实体可回填
            agent_id: 该实体所属的智能体标识；回填必须写回同一作用域集合，否则旧向量落到错误边界
        """
        if not previous or not previous.get("embedding"):
            return
        try:
            collection = self._collection_for_agent(agent_id)
            if not collection:
                logger.error(f"回填旧向量跳过（集合不可用）: memory_id={memory_id}, agent_id={agent_id}")
                return
            collection.add(
                ids=[str(memory_id)],
                embeddings=[previous["embedding"]],
                documents=[previous.get("content") or ""],
                metadatas=[previous.get("metadata") or {"memory_id": memory_id}],
            )
            logger.warning(
                f"插入失败后已回填旧向量: memory_id={memory_id}, agent_id={agent_id}"
            )
        except Exception as e:  # noqa: BLE001
            logger.error(f"回填旧向量失败（旧向量已丢失）: memory_id={memory_id}, {e}")

    async def search_similar(
        self,
        query_embedding: List[float],
        limit: int = 10,
        memory_type: str = None,
        min_score: float = 0.5,
        agent_id: str = "default",
        filters: Dict = None,
    ) -> List[Dict]:
        collection = self._collection_for_agent(agent_id)
        if not collection:
            return []

        try:
            where_filter = None
            if memory_type:
                where_filter = {"type": memory_type}

            # 隔离由集合边界承担：不追加 agent_id 元数据过滤条件，
            # 否则历史数据缺该字段时会被误排除。
            results = collection.query(
                query_embeddings=[query_embedding],
                n_results=limit,
                where=where_filter,
                include=["documents", "metadatas", "distances"],
            )

            if not results or not results.get("ids") or not results["ids"][0]:
                return []

            formatted_results = []
            for i, doc_id in enumerate(results["ids"][0]):
                distance = results["distances"][0][i] if results.get("distances") else 0
                similarity = 1 - distance

                if similarity < min_score:
                    continue

                formatted_results.append(
                    {
                        "memory_id": int(doc_id),
                        "score": similarity,
                        "content": results["documents"][0][i] if results.get("documents") else "",
                        "metadata": results["metadatas"][0][i] if results.get("metadatas") else {},
                    }
                )

            return formatted_results
        except Exception as e:
            logger.error(f"搜索向量失败: {e}")
            return []

    async def delete_by_memory_id(self, memory_id: int, agent_id: str = "default") -> bool:
        # 仅在 agent 作用域集合内删除：不同 agent 的 memory_id 独立自增，
        # 全局删除会误伤其他 agent 的同号向量。
        collection = self._collection_for_agent(agent_id)
        if not collection:
            return False

        try:
            collection.delete(ids=[str(memory_id)])
            logger.debug(f"向量已删除: memory_id={memory_id}, agent_id={agent_id}")
            return True
        except Exception as e:
            logger.error(f"删除向量失败: {e}")
            return False

    async def get_vector_by_id(self, memory_id: int, agent_id: str = "default") -> Optional[Dict]:
        collection = self._collection_for_agent(agent_id)
        if not collection:
            return None

        try:
            results = collection.get(
                ids=[str(memory_id)], include=["documents", "metadatas", "embeddings"]
            )

            if not results or not results.get("ids"):
                return None

            return {
                "id": int(results["ids"][0]),
                "content": results["documents"][0] if results.get("documents") else "",
                "metadata": results["metadatas"][0] if results.get("metadatas") else {},
                "embedding": results["embeddings"][0] if results.get("embeddings") else None,
            }
        except Exception as e:
            logger.error(f"获取向量失败: {e}")
            return None

    async def check_exists(self, memory_id: int, agent_id: str = "default") -> bool:
        collection = self._collection_for_agent(agent_id)
        if not collection:
            return False

        try:
            results = collection.get(ids=[str(memory_id)])
            return bool(results and results.get("ids"))
        except Exception as e:
            logger.error(f"检查向量存在失败: {e}")
            return False

    async def sync_with_sqlite(self, sqlite_manager, last_sync_time: str = None) -> SyncResult:
        result = SyncResult()

        if not self._collection or not sqlite_manager:
            # 存储不可用与 milvus / qdrant / weaviate 口径统一：计 errors（GN-004 第十二轮 N-5）
            return SyncResult(errors=1, details=["Chroma 不可用"])

        try:
            if last_sync_time:
                logger.info(f"开始增量同步 (since {last_sync_time})...")
            else:
                logger.info("开始SQLite与Chroma全量数据同步...")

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

            for memory in memories:
                memory_id = memory.get("id")
                content = memory.get("content", "")

                result.total_checked += 1

                exists = await self.check_exists(memory_id)

                if not exists and content:
                    if self.embedding_model:
                        embedding = await self.embedding_model.get_embedding(content)
                        if embedding:
                            success = await self.add_memory_vector(
                                memory_id=memory_id,
                                content=content,
                                embedding=embedding,
                                metadata={
                                    "type": memory.get("type"),
                                    "importance": memory.get("importance"),
                                },
                            )
                            if success:
                                result.synced += 1
                            else:
                                result.errors += 1
                        else:
                            result.errors += 1
                    else:
                        # embedding 模型缺失：未尝试写入，计 skipped（区别于写入失败的 errors；GN-004 第十/十一轮 O-2）
                        result.skipped += 1
                        if result.details is None:
                            result.details = []
                        result.details.append(f"无法生成嵌入: memory_id={memory_id}")
                elif exists and content:
                    existing = await self.get_vector_by_id(memory_id)
                    if existing and existing.get("content") != content:
                        if self.embedding_model:
                            embedding = await self.embedding_model.get_embedding(content)
                            if embedding:
                                # 不再在此处 delete：add_memory_vector 内部已「先删后插」并持有回滚材料；
                                # 外层 delete 会使内部取回的 previous 恒为 None，回滚被架空（GN-004 第十二轮 N-1）
                                success = await self.add_memory_vector(
                                    memory_id=memory_id,
                                    content=content,
                                    embedding=embedding,
                                    metadata={
                                        "type": memory.get("type"),
                                        "importance": memory.get("importance"),
                                    },
                                )
                                if success:
                                    result.synced += 1
                                else:
                                    result.errors += 1

            logger.info(
                f"同步完成: checked={result.total_checked}, synced={result.synced}, "
                f"errors={result.errors}, skipped={result.skipped}"
            )
        except Exception as e:
            logger.error(f"同步失败: {e}")
            result.errors += 1

        # 阶段 2：同步其余已注册 agent 的独立作用域（A3-1）。
        # default 已由阶段 1 覆盖，这里跳过；单个 agent 失败只计 errors 并继续下一个。
        for agent in list_syncable_agents(sqlite_manager):
            try:
                await sync_agent_scope(self, sqlite_manager, agent, result, last_sync_time)
            except Exception as e:
                result.errors += 1
                if result.details is None:
                    result.details = []
                result.details.append(f"agent {agent} 同步失败: {e}")
                logger.error(f"agent {agent} 同步失败: {e}")

        return result

    def get_collection_info(self, agent_id: str = "default") -> Dict:
        """返回指定 agent 作用域集合的信息（default 即历史集合）。

        Args:
            agent_id: 智能体标识，``"default"`` 表示历史共享集合

        Returns:
            Dict: 含 status / name / count / db_path；不可用时为 ``{"status": "unavailable"}``
        """
        collection = self._collection_for_agent(agent_id)
        if not collection:
            return {"status": "unavailable"}

        try:
            count = collection.count()
            return {
                "status": "available",
                "name": self._collection_name_for_agent(agent_id),
                "count": count,
                "db_path": self.db_path,
            }
        except Exception as e:
            return {"status": "error", "error": str(e)}

    def clear_collection(self, agent_id: str = "default") -> bool:
        """清空指定 agent 作用域集合（删除后重建，句柄同步更新）。

        - default：保持既有行为，删除并重建历史集合 ``self.collection_name``
        - 其他：删除该 agent 集合后重建；集合本不存在（懒创建尚未发生）时直接重建

        Args:
            agent_id: 智能体标识，``"default"`` 表示历史共享集合

        Returns:
            bool: 是否清理成功
        """
        if not self._client:
            return False

        if not agent_id or agent_id == "default":
            try:
                self._client.delete_collection(name=self.collection_name)
                self._collection = self._client.get_or_create_collection(
                    name=self.collection_name, metadata={"hnsw:space": "cosine"}
                )
                logger.info(f"集合已清空: {self.collection_name}")
                return True
            except Exception as e:
                logger.error(f"清空集合失败: {e}")
                return False

        collection_name = self._collection_name_for_agent(agent_id)
        try:
            self._client.delete_collection(name=collection_name)
        except Exception as e:
            # per-agent 集合为懒创建，删除失败通常意味着「本就没有数据」，不应阻断重建
            logger.debug(f"per-agent 集合删除跳过（可能尚未创建）: {collection_name} ({e})")

        cache = getattr(self, "_agent_collections", None)
        if cache is not None:
            cache.pop(collection_name, None)  # 丢弃已删除的句柄，下面按需重建

        if self._collection_for_agent(agent_id) is None:
            logger.error(f"清空集合失败: {collection_name} 重建失败")
            return False
        logger.info(f"集合已清空: {collection_name}")
        return True

    def delete_agent_collection(self, agent_id: str) -> bool:
        """删除指定 agent 的向量集合（agent 生命周期清理）。

        ``default`` 对应历史共享集合，存量数据依赖它读写，故一律拒绝删除。
        per-agent 集合为懒创建，若该集合尚未创建或删除失败，只记 warning 并返回 False，
        不影响调用方继续清理其他资源。

        Args:
            agent_id: 待清理的智能体标识；``"default"`` / ``None`` / 空串不执行删除

        Returns:
            bool: 是否实际删除了集合
        """
        if not self._client or not agent_id or agent_id == "default":
            return False

        collection_name = self._collection_name_for_agent(agent_id)
        try:
            self._client.delete_collection(name=collection_name)
        except Exception as e:
            logger.warning(f"删除 agent 集合失败 (agent_id={agent_id}): {e}")
            return False

        # 集合物理上已消失，缓存中的句柄会悬垂；丢弃后同名 agent 再写入时会重新懒创建
        cache = getattr(self, "_agent_collections", None)
        if cache is not None:
            cache.pop(collection_name, None)

        logger.info(f"已删除 agent 集合: {collection_name} (agent_id={agent_id})")
        return True

    def close(self):
        self._client = None
        self._collection = None
        self._agent_collections = {}  # 一并丢弃 per-agent 集合句柄，避免悬垂引用
        logger.info("Chroma连接已关闭")
