import os
import re
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional

from backend.core.logging_config import get_contextual_logger
from backend.core.paths import data_path, resolve_data_path

# 与 VectorStoreBase.sync_with_sqlite 使用同一 SyncResult 类型对象（非字符串注解），
# 保证返回类型注解与冻结签名逐字一致（milvus_lite_store 不被 vector_store 模块级导入，
# 仅在 create_vector_store 内部函数级导入，无循环风险）；
# VectorStoreBase 用作文档化的显式契约父类（继承 + 签名逐项对齐）。
# 注：本地 SyncResult dataclass 已删除，此处 import 同时充当模块级 re-export，
# 使 ``milvus_lite_store.SyncResult`` 对旧调用方仍可用。
from .vector_store import SyncResult, VectorStoreBase, list_syncable_agents, sync_agent_scope

logger = get_contextual_logger(__name__)


class MilvusLiteVectorStore(VectorStoreBase):
    """Milvus Lite 向量存储实现（继承 VectorStoreBase 冻结契约）"""

    COLLECTION_NAME = "memory_vectors"

    # 回滚取回查询的字段分级（GN-004 第十四轮 O-1）：
    # 基础字段 = 向量回滚材料（必需）；扩展字段 = metadata 投影（可选，schema 缺失时降级丢弃）
    _BASE_OUTPUT_FIELDS = ["vector", "content", "memory_id"]
    _EXTENDED_OUTPUT_FIELDS = [
        *_BASE_OUTPUT_FIELDS,
        "created_at",
        "agent_id",
        "type",
        "importance",
    ]

    def __init__(
        self,
        db_path: str = data_path("milvus_lite.db"),
        vector_size: int = 768,
        collection_name: str = None,
        embedding_model=None,
    ):
        # 配置中的 "data/..." 路径跟随数据根（CXHMS_DATA_DIR），避免沙盒写入真实仓库
        self.db_path = resolve_data_path(db_path)
        self.vector_size = vector_size
        self.collection_name = collection_name or self.COLLECTION_NAME
        self.embedding_model = embedding_model

        self._client = None
        self._collection = None
        self._lock = threading.Lock()
        # per-agent 集合缓存：已确认存在（或已创建）的集合名，避免每次调用都 list_collections
        self._ensured_collections = set()
        self._initialize_client()

    def _initialize_client(self):
        try:
            from pymilvus import MilvusClient

            os.makedirs(
                os.path.dirname(self.db_path) if os.path.dirname(self.db_path) else ".",
                exist_ok=True,
            )

            self._client = MilvusClient(self.db_path)
            self._ensure_collection()
            logger.info(f"Milvus Lite向量存储初始化完成: {self.db_path}")
        except ImportError:
            logger.warning("pymilvus未安装，向量功能不可用")
            self._client = None
        except Exception as e:
            logger.error(f"Milvus Lite初始化失败: {e}")
            self._client = None

    def _collection_name_for_agent(self, agent_id: str = "default") -> str:
        """按 agent_id 解析实际使用的集合名（per-agent 隔离的物理边界）。

        - ``default`` / 空值 → 返回 ``self.collection_name``（历史集合，保持向后兼容）
        - 其他 agent → ``f"{self.collection_name}_{safe}"``，其中 ``safe`` 把非
          ``[a-zA-Z0-9_]`` 字符替换为 ``_``；若首字符不是字母或下划线，则加 ``agent_``
          前缀（Milvus 集合名必须以字母或下划线开头）。

        Args:
            agent_id: agent 标识

        Returns:
            该 agent 作用域下的集合名
        """
        if not agent_id or agent_id == "default":
            return self.collection_name

        safe = re.sub(r"[^a-zA-Z0-9_]", "_", str(agent_id))
        if not safe or not re.match(r"[a-zA-Z_]", safe[0]):
            safe = f"agent_{safe}"
        return f"{self.collection_name}_{safe}"

    def _ensured_collection_names(self) -> set:
        """取「已确认存在」集合名缓存（兼容 ``object.__new__`` 构造的裸实例）。

        裸实例（单元测试用）不走 ``__init__``，故此处按需补建缓存，避免 AttributeError。

        Returns:
            实例级集合名缓存集合
        """
        names = getattr(self, "_ensured_collections", None)
        if names is None:
            names = set()
            self._ensured_collections = names
        return names

    def _ensure_collection(self, agent_id: str = "default"):
        """检查并创建指定 agent 作用域的集合（不存在则创建）。

        Args:
            agent_id: agent 标识；``default`` 对应历史集合 ``self.collection_name``
        """
        if not self._client:
            return

        collection_name = self._collection_name_for_agent(agent_id)
        try:
            collections = self._client.list_collections()

            if collection_name not in collections:
                self._client.create_collection(
                    collection_name=collection_name,
                    dimension=self.vector_size,
                    metric_type="COSINE",
                )
                logger.info(f"创建Milvus Lite集合: {collection_name} (agent_id={agent_id})")
        except Exception as e:
            logger.error(f"检查/创建集合失败 (agent_id={agent_id}): {e}")

    def _ensure_collection_for_agent(self, agent_id: str = "default") -> str:
        """懒创建并缓存 per-agent 集合，返回该 agent 应使用的集合名。

        - ``default``：返回历史集合名且**不做任何建集合动作**——``__init__`` 已确保其存在，
          保持原有行为不变。
        - 其他 agent：首次访问时按需创建，并在实例缓存中登记，后续调用直接命中缓存，
          避免每次调用都 ``list_collections``。

        Args:
            agent_id: agent 标识

        Returns:
            作用域集合名
        """
        collection_name = self._collection_name_for_agent(agent_id)
        if collection_name == self.collection_name:
            return collection_name

        ensured = self._ensured_collection_names()
        if collection_name in ensured:
            return collection_name

        self._ensure_collection(agent_id)
        ensured.add(collection_name)
        return collection_name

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

        # 空向量防御：embedding 为空（None / 空序列）时写入会产生无向量对象，
        # 读取路径将抛异常，故直接拒绝写入（日志如实，不谎报成功）。
        if not embedding:
            logger.warning(
                f"Milvus Lite 空向量防御: memory_id={memory_id}, "
                f"原因=embedding 为空（None 或空序列），未写入"
            )
            return False

        previous = None  # 前置初始化：except 中引用时不受「被调函数是否抛异常」影响（GN-004 第十二轮 N-3）
        try:
            # per-agent 隔离由集合边界承担：先确保该 agent 的集合存在，再在同一集合内先删后插
            collection_name = self._ensure_collection_for_agent(agent_id)

            # 写入幂等：Milvus insert 为追加语义，重复写入会产生重复实体，
            # 故插入前先删除同 memory_id 的既存实体（先删后插），使同一 memory_id 至多保留 1 个实体。
            # 无旧实体时 delete_by_memory_id 返回 False 属正常，不作为失败处理。
            # 回滚材料：删除前先取回旧实体（含向量），若插入抛异常则回填——避免「旧已删、新未写」
            previous = await self._get_vector_with_embedding(memory_id, agent_id=agent_id)
            await self.delete_by_memory_id(memory_id, agent_id=agent_id)

            data = [
                {
                    "id": memory_id,
                    "vector": embedding,
                    "content": content,
                    "memory_id": memory_id,
                    "created_at": datetime.now().isoformat(),
                    **(metadata or {}),
                    "agent_id": (metadata or {}).get("agent_id") or agent_id,
                }
            ]

            self._client.insert(collection_name=collection_name, data=data)
            logger.debug(f"向量已添加: memory_id={memory_id}, collection={collection_name}")
            return True
        except Exception as e:
            logger.error(f"添加向量失败: {e}")
            await self._rollback_to_previous(previous, agent_id=agent_id)
            return False

    # 读取路径的字段分级（GN-004 第十五轮 P-4）：created_at 仅用于 metadata 展示，
    # 不应因旧 schema 缺该字段而使「存在性检查 / 相似度检索」整体失效
    _READ_BASE_OUTPUT_FIELDS = ["content", "memory_id"]
    _READ_EXTENDED_OUTPUT_FIELDS = [*_READ_BASE_OUTPUT_FIELDS, "created_at"]

    def _call_with_optional_field_fallback(
        self, fn, kwargs: Dict, optional_fields: List[str], label: str
    ):
        """按「必需 + 可选」字段分级调用客户端方法，可选字段不可用时降级重试一次。

        Args:
            fn: 同步客户端方法（``query`` / ``search``）
            kwargs: 调用参数字典（须含 ``output_fields``）
            optional_fields: 可选字段列表（降级时从 ``output_fields`` 移除）
            label: 日志标签

        Returns:
            客户端返回对象

        Raises:
            最后一次调用的异常（若降级后仍失败），由调用方决定兜底语义
        """
        try:
            return fn(**kwargs)
        except Exception as e:  # noqa: BLE001
            # 变量名用 degraded_kwargs，避免与回滚材料的 degraded 标记（语义：取回是否降级）混淆
            degraded_kwargs = {k: v for k, v in kwargs.items() if k != "output_fields"}
            degraded_kwargs["output_fields"] = [
                f for f in kwargs.get("output_fields", []) if f not in optional_fields
            ]
            logger.warning(f"{label}调用失败，已降级为仅必需字段重试: {e}")
            return fn(**degraded_kwargs)

    async def _get_vector_with_embedding(
        self, memory_id: int, agent_id: str = "default"
    ) -> Optional[Dict]:
        """取回含向量的既有实体（供「先删后插」失败回滚使用）。

        ``get_vector_by_id`` 的 ``output_fields`` 不含向量字段，故此处单独查询。

        字段分级 + 降级重试（GN-004 第十四轮 O-1）：先按扩展字段查询（向量 + metadata 投影），
        若因 schema 缺字段而失败，则降级为仅基础字段重试——**保证向量回滚材料仍可得**，
        避免「为保留 metadata 反而使向量回滚一并失效」。

        Args:
            memory_id: 记忆 ID
            agent_id: agent 标识；查询限定在该 agent 作用域集合内

        Returns:
            含 ``vector`` / ``content`` / ``metadata`` 的字典；不存在或两次查询均失败时返回 None
        """
        if not self._client:
            return None

        collection_name = self._collection_name_for_agent(agent_id)
        for fields, is_fallback in (
            (self._EXTENDED_OUTPUT_FIELDS, False),
            (self._BASE_OUTPUT_FIELDS, True),
        ):
            try:
                results = self._client.query(
                    collection_name=collection_name,
                    filter=f'memory_id == "{memory_id}"',
                    output_fields=list(fields),
                )
                if results:
                    r = results[0]
                    if is_fallback:
                        logger.warning(
                            f"扩展字段查询失败，已降级为仅取回向量（metadata 投影无法保留）: "
                            f"memory_id={memory_id}"
                        )
                    return {
                        "vector": r.get("vector"),
                        "content": r.get("content"),
                        "metadata": r,
                        # 降级标记（GN-004 第十五轮 P-3）：回填侧据此告知「实体不完整」，
                        # 仅用于日志可观测性，不参与 Milvus 写入
                        "degraded": is_fallback,
                    }
                return None
            except Exception as e:  # noqa: BLE001
                if is_fallback:
                    logger.warning(f"取回旧向量失败（将无法回滚）: memory_id={memory_id}, {e}")
                    return None
                logger.warning(
                    f"扩展字段查询异常，尝试降级为仅取回向量: memory_id={memory_id}, {e}"
                )
        return None

    async def _rollback_to_previous(
        self, previous: Optional[Dict], agent_id: str = "default"
    ) -> None:
        """插入失败后尽力回填删除前的旧实体（best-effort，失败仅记日志）。

        Args:
            previous: 删除前取回的旧实体（含 vector）；为空则无旧实体可回填
            agent_id: agent 标识；回填必须落回该 agent 作用域集合，否则会污染其他 agent
        """
        if not previous or not previous.get("vector"):
            return
        try:
            meta = previous.get("metadata") or {}
            memory_id = meta.get("memory_id")
            # 回填须保留原 metadata 投影字段（agent_id / type / importance 等），
            # 否则 agent 隔离过滤会漏检（GN-004 第十二轮 N-2；取回侧见 F-2）
            payload = {
                k: v
                for k, v in meta.items()
                if k not in ("id", "vector", "memory_id", "created_at", "content", "degraded")
            }
            self._client.insert(
                collection_name=self._collection_name_for_agent(agent_id),
                data=[
                    {
                        "id": memory_id,
                        "vector": previous["vector"],
                        "content": previous.get("content") or "",
                        "memory_id": memory_id,
                        "created_at": meta.get("created_at") or datetime.now().isoformat(),
                        **payload,
                    }
                ],
            )
            if previous.get("degraded"):
                msg = (
                    f"插入失败后已回填旧向量（降级：metadata 投影未保留，实体不完整）: "
                    f"memory_id={memory_id}"
                )
            else:
                msg = f"插入失败后已回填旧向量: memory_id={memory_id}"
            logger.warning(msg)
        except Exception as e:  # noqa: BLE001
            logger.error(f"回填旧向量失败（旧向量已丢失）: {e}")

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
            # per-agent 隔离由集合边界承担：不在此追加 agent_id 过滤条件
            # （历史数据缺该字段，按字段过滤会漏检自己的记忆）。
            # 表达式只保留 memory_type。
            expr = f'type == "{memory_type}"' if memory_type else None

            collection_name = self._ensure_collection_for_agent(agent_id)
            search_kwargs = {
                "collection_name": collection_name,
                "data": [query_embedding],
                "limit": limit,
                "output_fields": list(self._READ_EXTENDED_OUTPUT_FIELDS),
            }
            if expr:
                search_kwargs["filter"] = expr

            results = self._call_with_optional_field_fallback(
                self._client.search,
                search_kwargs,
                optional_fields=["created_at"],
                label="相似度检索",
            )

            filtered_results = []
            for result in results[0]:
                # 本集合使用 COSINE 度量：Milvus 对 COSINE/IP 返回的是相似度（越大越相似），
                # 不能像 L2 距离那样取反；取反会把真命中判成低分并被 min_score 淘汰。
                similarity_score = float(result["distance"])
                if similarity_score >= min_score:
                    filtered_results.append(
                        {
                            "memory_id": result["id"],
                            "score": similarity_score,
                            "content": result["entity"].get("content"),
                            "metadata": result["entity"],
                        }
                    )

            return filtered_results
        except Exception as e:
            logger.error(f"向量搜索失败: {e}")
            return []

    async def delete_by_memory_id(self, memory_id: int, agent_id: str = "default") -> bool:
        """删除指定 agent 作用域集合内的向量实体。

        Args:
            memory_id: 记忆 ID
            agent_id: agent 标识；只删除该 agent 集合内的实体，不跨 agent 删数据

        Returns:
            删除调用是否成功
        """
        if not self._client:
            return False

        try:
            collection_name = self._ensure_collection_for_agent(agent_id)
            self._client.delete(collection_name=collection_name, ids=[memory_id])
            return True
        except Exception as e:
            logger.error(f"删除向量失败: {e}")
            return False

    async def get_vector_by_id(self, memory_id: int, agent_id: str = "default") -> Optional[Dict]:
        """在指定 agent 作用域集合内按 memory_id 取回向量实体。

        Args:
            memory_id: 记忆 ID
            agent_id: agent 标识

        Returns:
            实体字典（含 memory_id / content / metadata）；不存在或查询失败返回 None
        """
        if not self._client:
            return None

        try:
            if not isinstance(memory_id, int):
                logger.warning(f"无效的memory_id类型: {type(memory_id)}, 期望int")
                return None

            collection_name = self._ensure_collection_for_agent(agent_id)
            results = self._call_with_optional_field_fallback(
                self._client.query,
                {
                    "collection_name": collection_name,
                    "filter": f'memory_id == "{memory_id}"',
                    "output_fields": list(self._READ_EXTENDED_OUTPUT_FIELDS),
                },
                optional_fields=["created_at"],
                label="取回向量",
            )

            if results:
                r = results[0]
                return {"memory_id": r["id"], "content": r.get("content"), "metadata": r}
            return None
        except Exception as e:
            logger.error(f"获取向量失败: {e}")
            return None

    async def check_exists(self, memory_id: int, agent_id: str = "default") -> bool:
        result = await self.get_vector_by_id(memory_id, agent_id=agent_id)
        return result is not None

    async def sync_with_sqlite(self, sqlite_manager, last_sync_time: str = None) -> SyncResult:
        if not self._client:
            return SyncResult(errors=1, details=["Milvus Lite不可用"])

        result = SyncResult(details=[])

        try:
            if last_sync_time:
                logger.info(f"开始增量同步 (since {last_sync_time})...")
            else:
                logger.info("开始SQLite与Milvus Lite全量数据同步...")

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
                            # 不再在此处 delete：add_memory_vector 内部已「先删后插」并持有回滚材料；
                            # 外层 delete 会使内部取回的 previous 恒为 None，回滚被架空（GN-004 第十二轮 N-1）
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
        """查询指定 agent 作用域集合的统计信息。

        Args:
            agent_id: agent 标识；``default`` 查询历史集合

        Returns:
            含 row_count / status / collection_name / dimension 的字典；不可用或异常时含 error
        """
        if not self._client:
            return {"error": "Milvus Lite不可用"}

        collection_name = self._collection_name_for_agent(agent_id)
        try:
            info = self._client.get_collection_stats(collection_name=collection_name)
            return {
                "row_count": info.get("row_count", 0),
                "status": "active",
                "collection_name": collection_name,
                "dimension": self.vector_size,
            }
        except Exception as e:
            return {"error": str(e)}

    def clear_collection(self, agent_id: str = "default") -> bool:
        """清空指定 agent 作用域集合（drop 后按需重建，仅影响该 agent）。

        Args:
            agent_id: agent 标识；``default`` 清空历史集合

        Returns:
            是否清空成功
        """
        if not self._client:
            return False

        collection_name = self._collection_name_for_agent(agent_id)
        try:
            self._client.drop_collection(collection_name=collection_name)
            self._ensure_collection(agent_id)
            # 缓存同步：重建后集合已存在，登记以避免下次调用重复检查
            self._ensured_collection_names().add(collection_name)
            logger.info(f"集合已清空: {collection_name} (agent_id={agent_id})")
            return True
        except Exception as e:
            logger.error(f"清空集合失败: {e}")
            return False

    def delete_agent_collection(self, agent_id: str) -> bool:
        """删除指定 agent 的向量集合（agent 生命周期清理）。

        - ``default`` / 空值：历史集合禁删，直接返回 False（保护存量数据）
        - 其他 agent：drop 其作用域集合，并从实例缓存中移除该集合名
          （后续同名 agent 再写入时会重新懒创建）
        - 集合本不存在时 ``drop_collection`` 幂等成功，同样视为删除成功

        Args:
            agent_id: 待清理的 agent 标识

        Returns:
            是否实际删除了集合；Milvus Lite 不可用或删除失败时返回 False
        """
        if not self._client or not agent_id or agent_id == "default":
            return False

        collection_name = self._collection_name_for_agent(agent_id)
        try:
            self._client.drop_collection(collection_name=collection_name)
            # 失效缓存：避免下次写入误判「集合已存在」而跳过懒创建
            self._ensured_collection_names().discard(collection_name)
            logger.info(f"已删除 agent 集合: {collection_name} (agent_id={agent_id})")
            return True
        except Exception as e:  # noqa: BLE001
            logger.warning(f"删除 agent 集合失败 (agent_id={agent_id}): {e}")
            return False

    def close(self):
        if self._client:
            try:
                self._client.close()
            except Exception as e:
                logger.warning(f"关闭Milvus Lite客户端失败: {e}")
