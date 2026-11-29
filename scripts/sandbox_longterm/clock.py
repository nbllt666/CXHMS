"""虚拟时钟：通过回拨沙盒内 SQLite 时间列实现「时间加速」。

原理：
    系统不存在后台衰减任务，记忆年龄完全由 ``created_at`` 与「当前时间」的
    差值决定（Python 侧 ``DecayCalculator`` 用 ``datetime.now()``；SQL 侧
    ``search_memories_3d`` 用 ``julianday('now')``）。因此把沙盒内的所有时间
    列统一回拨 N 天，等价于「时间前进 N 天」，且对 Python 与 SQL 两条路径同时生效，
    无需改动任何业务代码。

约束：
    只处理沙盒临时目录内的 ``*.db``；真实 ``data/`` 永不触碰。
"""

from __future__ import annotations

import glob
import os
import sqlite3
from datetime import datetime, timedelta
from typing import Dict, List, Optional

# 时间列识别口径：名称以 ``_at`` 结尾，或命中固定名称集合
_FIXED_TIME_COLUMNS = {"timestamp", "datetime", "date", "time", "created", "updated"}
_SKIP_SUFFIXES = ("-wal", "-shm", "-journal")


def _is_time_column(name: str) -> bool:
    lowered = name.lower()
    return lowered.endswith("_at") or lowered in _FIXED_TIME_COLUMNS


def _parse_time(value: object) -> Optional[datetime]:
    """尽量把存储值解析为 datetime；解析失败返回 None（该行跳过）。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


class VirtualClock:
    """沙盒虚拟时钟。

    Args:
        data_dir: 沙盒数据目录（``app.state._sim_tmpdir``）。
    """

    def __init__(self, data_dir: str) -> None:
        self.data_dir = os.path.abspath(data_dir)
        self.elapsed_days = 0
        self.last_report: Dict[str, int] = {}

    def db_files(self) -> List[str]:
        files = glob.glob(os.path.join(self.data_dir, "**", "*.db"), recursive=True)
        return [f for f in files if not f.lower().endswith(_SKIP_SUFFIXES)]

    def advance(self, days: int = 1) -> Dict[str, int]:
        """把沙盒内所有时间列回拨 ``days`` 天，返回 {db 文件名: 回拨单元格数}。"""
        if days <= 0:
            return {}
        delta = timedelta(days=days)
        stats: Dict[str, int] = {}
        for db_file in self.db_files():
            shifted = self._shift_db(db_file, delta)
            if shifted:
                stats[os.path.basename(db_file)] = shifted
        self.elapsed_days += days
        self.last_report = stats
        return stats

    def _shift_db(self, db_file: str, delta: timedelta) -> int:
        total = 0
        try:
            conn = sqlite3.connect(db_file, timeout=20.0)
            conn.execute("PRAGMA busy_timeout=20000")
        except sqlite3.Error:
            return 0
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
            tables = [row[0] for row in cursor.fetchall()]
            for table in tables:
                try:
                    cursor.execute(f'PRAGMA table_info("{table}")')
                    columns = [row[1] for row in cursor.fetchall()]
                except sqlite3.Error:
                    continue
                for column in columns:
                    if _is_time_column(column):
                        total += self._shift_column(cursor, table, column, delta)
            conn.commit()
        except sqlite3.Error:
            pass
        finally:
            conn.close()
        return total

    @staticmethod
    def _shift_column(
        cursor: sqlite3.Cursor, table: str, column: str, delta: timedelta
    ) -> int:
        try:
            cursor.execute(
                f'SELECT rowid, "{column}" FROM "{table}" WHERE "{column}" IS NOT NULL'
            )
            rows = cursor.fetchall()
        except sqlite3.Error:
            return 0

        updates = []
        for rowid, value in rows:
            parsed = _parse_time(value)
            if parsed is None:
                continue
            updates.append(((parsed - delta).isoformat(sep=" "), rowid))
        if not updates:
            return 0
        try:
            cursor.executemany(
                f'UPDATE "{table}" SET "{column}" = ? WHERE rowid = ?', updates
            )
        except sqlite3.Error:
            return 0
        return len(updates)
