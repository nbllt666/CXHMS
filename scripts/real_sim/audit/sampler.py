"""审计抽样（spec 附录 A.4）：只读快照、随机源固定、清单可复算。

- 对话：12 段（周期前/中/后各 4 段），每段 6–10 轮，不足按实际条数并标注；
- 记忆：20 条（高 8 / 中 8 / 低 4，其中含归档 4 条）；
- 摘要：5 条（若有）；
- 随机源：``random.Random(seed + cycle)``，抽样清单写入 ``manifest`` 便于复算。

只读约束：本模块绝不写快照内的任何文件；数据库一律以 ``mode=ro`` 只读 URI 打开。
"""

from __future__ import annotations

import glob
import json
import os
import random
import sqlite3
from typing import Any, Dict, Iterable, List, Optional, Sequence

DIALOGUE_SEGMENTS = 12
SEGMENTS_PER_POSITION = 4
TURN_MIN = 6
TURN_MAX = 10
POSITIONS = ("front", "middle", "back")

MEMORY_TOTAL = 20
MEMORY_QUOTAS: Dict[str, int] = {"high": 8, "mid": 8, "low": 4}
ARCHIVED_TARGET = 4
HIGH_IMPORTANCE = 4
MID_IMPORTANCE = 3

SUMMARY_TOTAL = 5

# 人格基准真相源（与 ``persona_consistency`` 同一份档案，审计提示词只读引用）
PERSONA_PROFILE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "persona_profile.json"
)

# 各库中承载对话/记忆/摘要的候选表名（真实后端与上下文表两套命名）
MESSAGE_TABLES = ("messages", "agent_context_messages")
MEMORY_TABLES = ("memories",)
SESSION_TABLES = ("sessions", "agent_contexts")


# --------------------------------------------------------------------------- #
# 只读读取
# --------------------------------------------------------------------------- #


def readonly_uri(path: str) -> str:
    """构造 SQLite 只读 URI（Windows 反斜杠统一成正斜杠）。"""
    absolute = os.path.abspath(path).replace("\\", "/")
    return f"file:{absolute}?mode=ro"


def connect_readonly(path: str) -> sqlite3.Connection:
    """以只读方式打开快照内的 SQLite 文件。"""
    return sqlite3.connect(readonly_uri(path), uri=True)


def _tables(conn: sqlite3.Connection) -> Dict[str, List[str]]:
    """返回 ``{表名: 列名列表}``，用于按列存在性做兼容投影。"""
    result: Dict[str, List[str]] = {}
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    for (name,) in rows:
        try:
            columns = conn.execute(f'PRAGMA table_info("{name}")').fetchall()
        except sqlite3.DatabaseError:
            continue
        result[name] = [row[1] for row in columns]
    return result


def _pick_table(tables: Dict[str, List[str]], candidates: Sequence[str]) -> Optional[str]:
    for name in candidates:
        if name in tables:
            return name
    return None


def _row_dict(columns: Sequence[str], row: Iterable[Any]) -> Dict[str, Any]:
    return {column: value for column, value in zip(columns, row)}


def _load_messages(conn: sqlite3.Connection, tables: Dict[str, List[str]]) -> List[Dict[str, Any]]:
    table = _pick_table(tables, MESSAGE_TABLES)
    if not table:
        return []
    wanted = [
        column
        for column in ("id", "session_id", "role", "content", "content_type", "created_at", "is_deleted")
        if column in tables[table]
    ]
    if "content" not in wanted:
        return []
    clause = ' WHERE "is_deleted" = 0' if "is_deleted" in wanted else ""
    columns_sql = ", ".join(f'"{column}"' for column in wanted)
    rows = conn.execute(f'SELECT {columns_sql} FROM "{table}"{clause}').fetchall()
    return [_row_dict(wanted, row) for row in rows]


def _load_memories(conn: sqlite3.Connection, tables: Dict[str, List[str]]) -> List[Dict[str, Any]]:
    table = _pick_table(tables, MEMORY_TABLES)
    if not table:
        return []
    wanted = [
        column
        for column in ("id", "content", "importance", "created_at", "archived_at", "is_deleted", "type")
        if column in tables[table]
    ]
    if "content" not in wanted:
        return []
    clause = ' WHERE "is_deleted" = 0' if "is_deleted" in wanted else ""
    columns_sql = ", ".join(f'"{column}"' for column in wanted)
    rows = conn.execute(f'SELECT {columns_sql} FROM "{table}"{clause}').fetchall()
    return [_row_dict(wanted, row) for row in rows]


def _load_summaries(
    conn: sqlite3.Connection,
    tables: Dict[str, List[str]],
    messages: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """摘要来源：``content_type == diary_summary`` 的消息 + 会话级 summary 字段。"""
    summaries: List[Dict[str, Any]] = []
    for message in messages:
        if str(message.get("content_type") or "") != "diary_summary":
            continue
        summaries.append(
            {
                "id": message.get("id"),
                "content": message.get("content"),
                "created_at": message.get("created_at"),
            }
        )

    table = _pick_table(tables, SESSION_TABLES)
    if table and "summary" in tables[table]:
        columns = [column for column in ("id", "summary", "updated_at") if column in tables[table]]
        columns_sql = ", ".join(f'"{column}"' for column in columns)
        for row in conn.execute(
            f'SELECT {columns_sql} FROM "{table}" WHERE "summary" IS NOT NULL'
        ).fetchall():
            record = _row_dict(columns, row)
            summaries.append(
                {
                    "id": record.get("id"),
                    "content": record.get("summary"),
                    "created_at": record.get("updated_at"),
                }
            )
    return summaries


def read_database(path: str) -> Dict[str, List[Dict[str, Any]]]:
    """只读抽取单个 SQLite 文件的 messages / memories / summaries。"""
    conn = connect_readonly(path)
    try:
        tables = _tables(conn)
        messages = _load_messages(conn, tables)
        memories = _load_memories(conn, tables)
        summaries = _load_summaries(conn, tables, messages)
    finally:
        conn.close()
    return {"messages": messages, "memories": memories, "summaries": summaries}


def _list_databases(snapshot_dir: str) -> List[str]:
    db_dir = os.path.join(snapshot_dir, "db")
    root = db_dir if os.path.isdir(db_dir) else snapshot_dir
    files = glob.glob(os.path.join(root, "**", "*.db"), recursive=True)
    return sorted(
        path
        for path in files
        if not path.endswith(("-wal", "-shm", "-journal"))
    )


def load_snapshot(snapshot_dir: str) -> Dict[str, Any]:
    """读取快照：``export.json`` 优先，否则只读直读 ``*.db``。

    Args:
        snapshot_dir: ``cycle_<n>`` 快照目录。

    Returns:
        ``{"messages", "memories", "summaries", "source", "db_files", "cycle", "day_range"}``。
    """
    export_path = os.path.join(snapshot_dir, "export.json")
    if os.path.isfile(export_path):
        with open(export_path, "r", encoding="utf-8") as handle:
            data = json.load(handle) or {}
        return {
            "messages": list(data.get("messages") or []),
            "memories": list(data.get("memories") or []),
            "summaries": list(data.get("summaries") or []),
            "source": "export.json",
            "db_files": list(data.get("db_files") or _list_databases(snapshot_dir)),
            "cycle": data.get("cycle"),
            "day_range": list(data.get("day_range") or []),
        }

    messages: List[Dict[str, Any]] = []
    memories: List[Dict[str, Any]] = []
    summaries: List[Dict[str, Any]] = []
    db_files = _list_databases(snapshot_dir)
    for path in db_files:
        extracted = read_database(path)
        origin = os.path.basename(path)
        for bucket, target in (
            ("messages", messages),
            ("memories", memories),
            ("summaries", summaries),
        ):
            for record in extracted[bucket]:
                item = dict(record)
                item.setdefault("source_db", origin)
                target.append(item)
    return {
        "messages": messages,
        "memories": memories,
        "summaries": summaries,
        "source": "sqlite",
        "db_files": db_files,
        "cycle": _cycle_from_dir(snapshot_dir),
        "day_range": [],
    }


def _cycle_from_dir(snapshot_dir: str) -> Optional[int]:
    name = os.path.basename(os.path.normpath(snapshot_dir))
    if name.startswith("cycle_"):
        tail = name[len("cycle_"):]
        if tail.isdigit():
            return int(tail)
    return None


# --------------------------------------------------------------------------- #
# 对话抽样
# --------------------------------------------------------------------------- #


def _sort_key(message: Dict[str, Any]) -> tuple:
    day = message.get("day")
    day_value = int(day) if isinstance(day, (int, float)) else 0
    return (
        0 if isinstance(day, (int, float)) else 1,
        day_value,
        str(message.get("created_at") or ""),
        str(message.get("id")),
    )


def _group_by_session(messages: Sequence[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for message in sorted(messages, key=_sort_key):
        session = str(message.get("session_id") or "default")
        groups.setdefault(session, []).append(message)
    return groups


def _position_of(ratio: float) -> str:
    if ratio < 1 / 3:
        return POSITIONS[0]
    if ratio < 2 / 3:
        return POSITIONS[1]
    return POSITIONS[2]


def _day_range_of(messages: Sequence[Dict[str, Any]], fallback: Sequence[Any]) -> tuple:
    if len(fallback or []) == 2:
        return int(fallback[0]), int(fallback[1])
    days = [int(m["day"]) for m in messages if isinstance(m.get("day"), (int, float))]
    if not days:
        return 0, 0
    return min(days), max(days)


def _build_segments(
    messages: Sequence[Dict[str, Any]],
    rng: random.Random,
    day_range: tuple,
) -> List[Dict[str, Any]]:
    segments: List[Dict[str, Any]] = []
    total = len(messages)
    for session_id, turns in _group_by_session(messages).items():
        index = 0
        while index < len(turns):
            size = rng.randint(TURN_MIN, TURN_MAX)
            chunk = turns[index:index + size]
            index += size
            if not chunk:
                continue
            days = [m["day"] for m in chunk if isinstance(m.get("day"), (int, float))]
            if days:
                low, high = day_range
                span = max(1, high - low)
                ratio = (sum(days) / len(days) - low) / span
            else:
                ratio = (index / max(1, total))
            segments.append(
                {
                    "session_id": session_id,
                    "turns": len(chunk),
                    "short": len(chunk) < TURN_MIN,
                    "position": _position_of(min(0.999, max(0.0, ratio))),
                    "messages": chunk,
                }
            )
    return segments


def _project_message(message: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": message.get("id"),
        "role": message.get("role"),
        "content": message.get("content"),
        "day": message.get("day"),
        "created_at": message.get("created_at"),
    }


def _select_dialogues(
    messages: Sequence[Dict[str, Any]],
    rng: random.Random,
    day_range: tuple,
) -> tuple:
    segments = _build_segments(messages, rng, day_range)
    by_position: Dict[str, List[Dict[str, Any]]] = {position: [] for position in POSITIONS}
    for segment in segments:
        by_position[segment["position"]].append(segment)

    selected: List[Dict[str, Any]] = []
    shortfall: Dict[str, int] = {}
    for position in POSITIONS:
        candidates = by_position[position]
        take = min(SEGMENTS_PER_POSITION, len(candidates))
        if take < SEGMENTS_PER_POSITION:
            shortfall[position] = SEGMENTS_PER_POSITION - take
        picked = rng.sample(candidates, take) if take else []
        picked.sort(key=lambda item: str(item["messages"][0].get("id")))
        for segment in picked:
            selected.append(
                {
                    "segment_id": "",
                    "position": position,
                    "session_id": segment["session_id"],
                    "turns": segment["turns"],
                    "short": segment["short"],
                    "messages": [_project_message(m) for m in segment["messages"]],
                }
            )
    for order, segment in enumerate(selected):
        segment["segment_id"] = f"seg_{order + 1:03d}"

    manifest = {
        "requested": DIALOGUE_SEGMENTS,
        "total": len(selected),
        "per_position": {
            position: sum(1 for s in selected if s["position"] == position) for position in POSITIONS
        },
        "shortfall": shortfall,
        "candidate_segments": len(segments),
        "turns_per_segment": {"min": TURN_MIN, "max": TURN_MAX},
        "short_segments": sum(1 for s in selected if s["short"]),
        "segment_ids": [segment["segment_id"] for segment in selected],
    }
    return selected, manifest


# --------------------------------------------------------------------------- #
# 记忆与摘要抽样
# --------------------------------------------------------------------------- #


def _importance_level(value: Any) -> str:
    try:
        importance = int(value)
    except (TypeError, ValueError):
        importance = MID_IMPORTANCE
    if importance >= HIGH_IMPORTANCE:
        return "high"
    if importance >= MID_IMPORTANCE:
        return "mid"
    return "low"


def _is_archived(memory: Dict[str, Any]) -> bool:
    if memory.get("archived"):
        return True
    return bool(memory.get("archived_at"))


def _select_memories(memories: Sequence[Dict[str, Any]], rng: random.Random) -> tuple:
    indexes_by_level: Dict[str, List[int]] = {"high": [], "mid": [], "low": []}
    archived_indexes: List[int] = []
    for index, memory in enumerate(memories):
        indexes_by_level[_importance_level(memory.get("importance"))].append(index)
        if _is_archived(memory):
            archived_indexes.append(index)

    archived_pick = rng.sample(archived_indexes, min(ARCHIVED_TARGET, len(archived_indexes)))
    chosen: List[int] = list(archived_pick)
    by_importance: Dict[str, int] = {}
    shortfall: Dict[str, int] = {}
    archived_set = set(archived_indexes)

    for level, quota in MEMORY_QUOTAS.items():
        already = [index for index in archived_pick if index in indexes_by_level[level]]
        need = max(0, quota - len(already))
        # 补位只从非归档池取，保证「归档 4 条」是精确口径
        pool = [
            index
            for index in indexes_by_level[level]
            if index not in already and index not in archived_set
        ]
        take = min(need, len(pool))
        if take < need:
            shortfall[level] = need - take
        picked = list(already) + rng.sample(pool, take)
        chosen.extend(picked)
        by_importance[level] = len(picked)

    selected = []
    for index in sorted(set(chosen)):
        memory = memories[index]
        selected.append(
            {
                "memory_id": memory.get("id"),
                "content": memory.get("content"),
                "importance": memory.get("importance"),
                "level": _importance_level(memory.get("importance")),
                "archived": _is_archived(memory),
                "day": memory.get("day"),
                "created_at": memory.get("created_at"),
            }
        )

    manifest = {
        "requested": MEMORY_TOTAL,
        "total": len(selected),
        "quota": dict(MEMORY_QUOTAS),
        "by_importance": by_importance,
        "archived_requested": ARCHIVED_TARGET,
        "archived": sum(1 for item in selected if item["archived"]),
        "shortfall": shortfall,
        "pool": {level: len(indexes) for level, indexes in indexes_by_level.items()},
        "pool_archived": len(archived_indexes),
        "memory_ids": [item["memory_id"] for item in selected],
    }
    return selected, manifest


def _select_summaries(summaries: Sequence[Dict[str, Any]], rng: random.Random) -> tuple:
    take = min(SUMMARY_TOTAL, len(summaries))
    picked = rng.sample(range(len(summaries)), take) if take else []
    selected = [
        {
            "summary_id": summaries[index].get("id"),
            "content": summaries[index].get("content"),
            "day": summaries[index].get("day"),
            "created_at": summaries[index].get("created_at"),
        }
        for index in sorted(picked)
    ]
    manifest = {
        "requested": SUMMARY_TOTAL,
        "total": len(selected),
        "shortfall": max(0, SUMMARY_TOTAL - take),
        "pool": len(summaries),
        "summary_ids": [item["summary_id"] for item in selected],
    }
    return selected, manifest


# --------------------------------------------------------------------------- #
# 对外入口
# --------------------------------------------------------------------------- #


def sample_snapshot(snapshot_dir: str, cycle: int, config: Any = None) -> Dict[str, Any]:
    """从只读快照抽样出一轮审计材料。

    Args:
        snapshot_dir: ``cycle_<n>`` 快照目录（含 ``export.json`` 或 ``db/*.db``）。
        cycle: 周期号，参与随机种子（``seed + cycle``）并写入清单。
        config: ``RealSimConfig`` 或任何带 ``seed`` 属性的对象；缺省种子 20261128。

    Returns:
        ``{"cycle", "day_range", "dialogues", "memories", "summaries", "manifest"}``；
        ``manifest`` 记录种子、抽样 id 与不足项，可按同样输入复算。
    """
    seed = int(getattr(config, "seed", 20261128) or 20261128)
    snapshot = load_snapshot(snapshot_dir)
    start_day, end_day = _day_range_of(snapshot["messages"], snapshot.get("day_range") or [])

    rng = random.Random(seed + int(cycle))
    dialogues, dialogue_manifest = _select_dialogues(snapshot["messages"], rng, (start_day, end_day))
    memories, memory_manifest = _select_memories(snapshot["memories"], rng)
    summaries, summary_manifest = _select_summaries(snapshot["summaries"], rng)

    manifest = {
        "cycle": int(cycle),
        "seed": seed,
        "random_seed": seed + int(cycle),
        "snapshot_dir": os.path.abspath(snapshot_dir),
        "source": snapshot["source"],
        "db_files": [os.path.basename(path) for path in snapshot.get("db_files") or []],
        "day_range": [start_day, end_day],
        "pool": {
            "messages": len(snapshot["messages"]),
            "memories": len(snapshot["memories"]),
            "summaries": len(snapshot["summaries"]),
        },
        "dialogues": dialogue_manifest,
        "memories": memory_manifest,
        "summaries": summary_manifest,
    }
    return {
        "cycle": int(cycle),
        "day_range": [start_day, end_day],
        "dialogues": dialogues,
        "memories": memories,
        "summaries": summaries,
        "manifest": manifest,
    }
