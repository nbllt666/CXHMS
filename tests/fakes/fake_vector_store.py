"""内存向量存储的假实现，用于端到端测试。

不依赖任何外部向量数据库（Qdrant、Milvus、Chroma 等），
所有记录保存在内存 list 中，方便测试断言与清理。
"""

import math
import threading
from typing import Dict, List, Optional

try:  # numpy 仅用于大规模检索加速，缺失时自动退回纯 Python 实现
    import numpy as _np
except Exception:  # pragma: no cover
    _np = None

from backend.core.memory.vector_store import SyncResult, VectorStoreBase


def cosine_similarity(a: List[float], b: List[float]) -> float:
    """计算两个向量的余弦相似度。

    对于零向量或长度为零的输入返回 0.0，避免除零错误。
    """
    if not a or not b:
        return 0.0

    # 长度不一致时按较短的截断，避免测试中维度不匹配导致崩溃
    min_len = min(len(a), len(b))
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for i in range(min_len):
        av = a[i]
        bv = b[i]
        dot += av * bv
        norm_a += av * av
        norm_b += bv * bv

    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0

    return dot / (math.sqrt(norm_a) * math.sqrt(norm_b))


# 近重复区间下界：该点及以上保持原始余弦，使「去重」等以 0.85 为阈值的判定完全不受影响
_CALIBRATION_KNEE = 0.7


def calibrate_score(cosine: float) -> float:
    """把字符 n-gram 余弦映射到与真实嵌入模型可比的相似度尺度。

    ``FakeEmbeddingModel`` 的 n-gram 余弦对「相关但表述不同」的文本只有 0.1~0.3，
    而真实语义嵌入（bge / text-embedding 等）通常为 0.6~0.9；``HybridSearch``
    的召回闸门按真实尺度设定（加权 ×0.6 后 0.3），直接用原始余弦会让相关记忆恒被
    过滤。故对低相似区间做单调幂抬升，同时：

    - ``0`` 仍映射为 ``0``（完全无关不伪造相关性）；
    - ``1`` 仍映射为 ``1``（完全匹配不变）；
    - ``>= _CALIBRATION_KNEE`` 保持恒等，保证去重引擎（阈值 0.85）等
      以近重复区间为界的判定与原始余弦一致。
    """
    if cosine <= 0.0:
        return 0.0
    if cosine >= _CALIBRATION_KNEE:
        return cosine
    return _CALIBRATION_KNEE * (cosine / _CALIBRATION_KNEE) ** 0.15


class InMemoryVectorStore(VectorStoreBase):
    """基于内存 list 的向量存储，用于测试。

    所有方法均为线程安全（使用 threading.Lock 保护内部 list）。
    行为对齐真实 VectorStoreBase 契约，但不访问任何外部服务。
    """

    def __init__(self):
        self._records: List[Dict] = []
        self._lock = threading.Lock()
        # 矩阵加速结构：容量翻倍增长，避免每次写入重建整表（百年尺度模拟必需）
        self._matrix = None  # type: ignore[assignment]
        self._ids: List[tuple] = []
        self._row_of: Dict[tuple, int] = {}
        self._size = 0
        self._dim = 0

    @staticmethod
    def _record_key(record: Dict) -> tuple:
        """向量主键 = (agent_id, memory_id)。

        各 agent 的记忆表 id 独立自增，只用 memory_id 做主键会让不同 agent 的
        同 id 向量互相覆盖（agent 隔离失效）。
        """
        metadata = record.get("metadata") or {}
        return (metadata.get("agent_id", "default"), record["memory_id"])

    # ------------------------------------------------------------------ #
    # 内部：矩阵维护
    # ------------------------------------------------------------------ #
    def _normalize_row(self, embedding: List[float]):
        row = _np.asarray(embedding, dtype=_np.float32)
        norm = float(_np.linalg.norm(row))
        return row / norm if norm > 0 else row

    def _grow(self, needed: int) -> None:
        capacity, dim = self._matrix.shape
        if capacity >= needed:
            return
        new_capacity = max(needed, capacity * 2)
        grown = _np.zeros((new_capacity, dim), dtype=_np.float32)
        grown[: self._size] = self._matrix[: self._size]
        self._matrix = grown

    def _index_record(self, record: Dict) -> None:
        """把记录写入矩阵；numpy 不可用时保持纯 Python 路径。"""
        if _np is None:
            return
        embedding = record.get("embedding") or []
        if not embedding:
            return
        if self._matrix is None:
            self._dim = len(embedding)
            self._matrix = _np.zeros((max(64, self._size + 1), self._dim), dtype=_np.float32)
        elif len(embedding) != self._dim:
            # 维度变化（切换嵌入模型）：放弃加速结构，按纯 Python 路径运行
            self._matrix = None
            self._ids.clear()
            self._row_of.clear()
            self._size = 0
            return
        memory_id = record["memory_id"]
        row = self._normalize_row(embedding)
        key = self._record_key(record)
        existing = self._row_of.get(key)
        if existing is not None:
            self._matrix[existing] = row
            return
        self._grow(self._size + 1)
        self._matrix[self._size] = row
        self._row_of[key] = self._size
        self._ids.append(key)
        self._size += 1

    def _drop_index(self, key: tuple) -> None:
        if _np is None or self._matrix is None:
            return
        row = self._row_of.pop(key, None)
        if row is None:
            return
        last = self._size - 1
        if row != last:
            self._matrix[row] = self._matrix[last]
            moved_key = self._ids[last]
            self._ids[row] = moved_key
            self._row_of[moved_key] = row
        self._ids.pop()
        self._size -= 1

    def is_available(self) -> bool:
        return True

    async def add_memory_vector(
        self,
        memory_id: int,
        content: str,
        embedding: List[float],
        metadata: Dict = None,
        agent_id: str = None,
    ) -> bool:
        with self._lock:
            record = {
                "memory_id": memory_id,
                "content": content,
                "embedding": list(embedding) if embedding is not None else [],
                "metadata": dict(metadata) if metadata else {},
            }
            # metadata 未标注 agent 时用显式入参补齐，保证 agent 过滤可用
            if agent_id is not None:
                record["metadata"].setdefault("agent_id", agent_id)
            # 同 (agent, memory_id) 重复添加则覆盖
            key = self._record_key(record)
            index = self._row_of.get(key) if _np is not None else None
            if index is None or index >= len(self._records):
                index = next(
                    (
                        i
                        for i, existing in enumerate(self._records)
                        if self._record_key(existing) == key
                    ),
                    None,
                )
            if index is not None:
                self._records[index] = record
            else:
                self._records.append(record)
            self._index_record(record)
        return True

    async def search_similar(
        self,
        query_embedding: List[float],
        limit: int = 10,
        memory_type: str = None,
        min_score: float = 0.0,
        agent_id: str = None,
    ) -> List[Dict]:
        with self._lock:
            # 仅做浅快照：add_memory_vector 以「替换整个记录」的方式更新，不会原地修改
            # embedding/metadata，因此无需逐条深拷贝（深拷贝 1000+ 向量会让检索慢 50ms+，
            # 使基准失真）。
            snapshot = list(self._records)
            matrix = self._matrix[: self._size] if (self._matrix is not None and self._size) else None

        # 大规模场景走 numpy 矩阵乘：先取分数最高的候选，再在 Python 侧做过滤，
        # 结果不足时回退全量扫描（保证语义与纯 Python 路径完全一致）。
        if (
            _np is not None
            and matrix is not None
            and self._size >= 64
            and self._size == len(snapshot)
            and query_embedding
        ):
            query = self._normalize_row(query_embedding)
            scores = _np.clip(matrix @ query, 0.0, None)
            scores = _np.where(
                scores >= _CALIBRATION_KNEE,
                scores,
                _CALIBRATION_KNEE * (scores / _CALIBRATION_KNEE) ** 0.15,
            )
            order = _np.argsort(scores)[::-1][: max(limit * 20, 50)]
            candidates = []
            for row in order:
                record = snapshot[int(row)]
                metadata = record["metadata"]
                if memory_type is not None:
                    rec_type = metadata.get("memory_type", metadata.get("type"))
                    if rec_type != memory_type:
                        continue
                if agent_id is not None and metadata.get("agent_id", "default") != agent_id:
                    continue
                score = float(scores[int(row)])
                if score < min_score:
                    continue
                candidates.append(
                    {
                        "memory_id": record["memory_id"],
                        "content": record["content"],
                        "score": score,
                        "metadata": metadata,
                    }
                )
                if len(candidates) >= limit:
                    break
            if len(candidates) >= limit:
                return candidates

        scored = []
        for r in snapshot:
            metadata = r["metadata"]
            # memory_type 过滤：metadata.get("memory_type") 或 metadata.get("type")
            if memory_type is not None:
                rec_type = metadata.get("memory_type", metadata.get("type"))
                if rec_type != memory_type:
                    continue
            # agent_id 过滤：metadata.get("agent_id")
            if agent_id is not None:
                rec_agent = metadata.get("agent_id", "default")
                if rec_agent != agent_id:
                    continue

            score = calibrate_score(cosine_similarity(query_embedding, r["embedding"]))
            if score < min_score:
                continue
            scored.append(
                {
                    "memory_id": r["memory_id"],
                    "content": r["content"],
                    "score": score,
                    "metadata": metadata,
                }
            )

        # 按相似度降序排序，取前 limit 个
        scored.sort(key=lambda x: x["score"], reverse=True)
        return scored[:limit]

    async def delete_by_memory_id(self, memory_id: int, agent_id: str = None) -> bool:
        """删除指定 memory_id 的向量。

        本替身是单实例共享 list，``agent_id`` 仅为对齐真实后端签名（per-agent
        collection 场景下才会用到），此处接受并忽略。
        """
        with self._lock:
            index = None
            if _np is not None and self._matrix is not None:
                if agent_id is not None:
                    index = self._row_of.get((agent_id, memory_id))
            if index is None:
                index = next(
                    (
                        i
                        for i, existing in enumerate(self._records)
                        if existing["memory_id"] == memory_id
                        and (agent_id is None or self._record_key(existing)[0] == agent_id)
                    ),
                    None,
                )
            if index is None:
                return False
            key = self._record_key(self._records[index])
            last = len(self._records) - 1
            if index != last:
                self._records[index] = self._records[last]
            self._records.pop()
            self._drop_index(key)
            return True

    async def get_vector_by_id(self, memory_id: int, agent_id: str = None) -> Optional[Dict]:
        with self._lock:
            for r in self._records:
                if r["memory_id"] != memory_id:
                    continue
                rec_agent = (r.get("metadata") or {}).get("agent_id", "default")
                if agent_id is not None and rec_agent != agent_id:
                    continue
                # 返回包含 embedding 的完整记录
                return {
                    "memory_id": r["memory_id"],
                    "content": r["content"],
                    "embedding": list(r["embedding"]),
                    "metadata": dict(r["metadata"]),
                }
        return None

    async def check_exists(self, memory_id: int, agent_id: str = None) -> bool:
        return await self.get_vector_by_id(memory_id, agent_id=agent_id) is not None

    async def sync_with_sqlite(self, sqlite_manager, last_sync_time: str = None) -> SyncResult:
        # 测试用：不进行真实同步，直接返回空结果
        return SyncResult(total_checked=0, synced=0, removed=0, errors=0, details=[])

    def get_collection_info(self) -> Dict:
        with self._lock:
            count = len(self._records)
        return {
            "status": "available",
            "name": "in_memory",
            "count": count,
        }

    def clear_collection(self) -> bool:
        with self._lock:
            self._records.clear()
            self._matrix = None
            self._ids.clear()
            self._row_of.clear()
            self._size = 0
            self._dim = 0
        return True

    def close(self):
        # no-op
        return None
