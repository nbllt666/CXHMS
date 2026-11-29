"""``scripts/real_sim/clock.py`` 单元测试：时间回拨、无时间列表、锁冲突重试。

约束：全部使用 ``tmp_path`` 造库，绝不触碰真实 ``data/``。
"""

from __future__ import annotations

import sqlite3
import threading
import time
from datetime import datetime, timedelta

from scripts.real_sim.clock import ExternalClock

BASE = datetime(2026, 11, 28, 10, 30, 0)


def _expected_minus_days(value: datetime, days: int) -> str:
    """回拨后的期望存储值（与实现一致的 isoformat(sep=" ")）。"""
    return (value - timedelta(days=days)).isoformat(sep=" ")


def _create_memories_db(db_path: str) -> None:
    """建 memories 表（3 个时间列 + 1 个非时间列），写入 3 行。"""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE memories ("
            "id INTEGER PRIMARY KEY, "
            "content TEXT NOT NULL, "
            "created_at TEXT, "
            "updated_at TEXT, "
            "archived_at TEXT)"
        )
        rows = [
            ("记忆一", BASE, BASE + timedelta(days=1), None),
            ("记忆二", BASE - timedelta(days=10), BASE, None),
            ("记忆三", BASE - timedelta(days=100), BASE - timedelta(days=99), BASE),
        ]
        conn.executemany(
            "INSERT INTO memories (content, created_at, updated_at, archived_at) "
            "VALUES (?, ?, ?, ?)",
            [
                (c, v1.isoformat(sep=" "), v2.isoformat(sep=" "),
                 None if v3 is None else v3.isoformat(sep=" "))
                for c, v1, v2, v3 in rows
            ],
        )
        conn.commit()
    finally:
        conn.close()


def _read_memories(db_path: str):
    conn = sqlite3.connect(db_path)
    try:
        cursor = conn.execute(
            "SELECT id, content, created_at, updated_at, archived_at "
            "FROM memories ORDER BY id"
        )
        return cursor.fetchall()
    finally:
        conn.close()


def test_advance_shifts_time_columns_only(tmp_path):
    """回拨 30 天：三个时间列精确后退 30 天，非时间列不变。"""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = str(data_dir / "memories.db")
    _create_memories_db(db_path)

    clock = ExternalClock(str(data_dir))
    stats = clock.advance(30)

    assert stats["memories.db"] == 7  # 非空时间列单元格：2 + 2 + 3
    assert stats["errors"] == []
    assert clock.elapsed_days == 30

    rows = _read_memories(db_path)
    assert [row[1] for row in rows] == ["记忆一", "记忆二", "记忆三"]  # 非时间列不变
    assert rows[0][2] == _expected_minus_days(BASE, 30)
    assert rows[0][3] == _expected_minus_days(BASE + timedelta(days=1), 30)
    assert rows[0][4] is None  # NULL 保持 NULL
    assert rows[1][2] == _expected_minus_days(BASE - timedelta(days=10), 30)
    assert rows[2][4] == _expected_minus_days(BASE, 30)


def test_advance_ignores_table_without_time_columns(tmp_path):
    """无时间列的表：不报错、该库回拨 0 个单元格。"""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = str(data_dir / "plain.db")
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE plain (id INTEGER PRIMARY KEY, label TEXT)")
        conn.executemany("INSERT INTO plain (label) VALUES (?)", [("甲",), ("乙",)])
        conn.commit()
    finally:
        conn.close()

    clock = ExternalClock(str(data_dir))
    stats = clock.advance(7)

    assert stats.get("plain.db", 0) == 0
    assert stats["errors"] == []

    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT label FROM plain ORDER BY id").fetchall() == [
            ("甲",),
            ("乙",),
        ]
    finally:
        conn.close()


def _hold_write_lock(db_path: str, seconds: float, ready: threading.Event) -> None:
    """在独立连接上持有写锁（BEGIN IMMEDIATE），到时释放。"""
    conn = sqlite3.connect(db_path, isolation_level=None, timeout=5.0)
    try:
        conn.execute("BEGIN IMMEDIATE")
        ready.set()
        time.sleep(seconds)
        conn.execute("ROLLBACK")
    finally:
        conn.close()


def test_locked_database_retries_or_records_error(tmp_path):
    """锁冲突：要么重试后成功，要么把错误写入 errors——都不得抛异常。"""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = str(data_dir / "memories.db")
    _create_memories_db(db_path)

    # busy_timeout 调小到 300ms，配合 0.6s 的持锁窗口，避免测试长时间挂起
    clock = ExternalClock(str(data_dir), busy_timeout_ms=300)
    ready = threading.Event()
    holder = threading.Thread(
        target=_hold_write_lock, args=(db_path, 0.6, ready), daemon=True
    )
    holder.start()
    assert ready.wait(5.0), "锁线程未能及时持锁"

    try:
        stats = clock.advance(30)
    finally:
        holder.join(10.0)

    assert isinstance(stats, dict)
    assert "errors" in stats
    shifted = stats.get("memories.db", 0)
    if shifted == 0:
        assert stats["errors"], "全部重试失败时必须记录错误"
    else:
        assert shifted == 7, "重试成功后应完成全部单元格回拨"


def test_advance_non_positive_days_is_noop(tmp_path):
    """days <= 0 不做事、不累计。"""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    _create_memories_db(str(data_dir / "memories.db"))

    clock = ExternalClock(str(data_dir))
    stats = clock.advance(0)

    assert stats == {"errors": []}
    assert clock.elapsed_days == 0
