"""外部时钟：对沙盒内 SQLite 时间列回拨，实现「时间加速」。

与 ``scripts/sandbox_longterm/clock.py`` 的区别：
    那边是进程内沙盒（应用与测试同进程，写入可控）；本模块服务于**独立子进程**的真实后端，
    数据库可能正被后端写入，因此必须在锁冲突时关闭连接、退避重试，并把最终失败降级为
    返回值中的 ``errors``（长跑不允许因单个库被占用而整轮中止）。

时间列判定与时间解析口径直接复用 ``scripts/sandbox_longterm/clock.py``
（``_is_time_column`` / ``_parse_time``），保证两个框架对「哪些列算时间」只有一份规则。
"""

from __future__ import annotations

import glob
import os
import sqlite3
import sys
import time
from datetime import timedelta
from typing import Any, Dict, List, Tuple

# 路径锚点：scripts/real_sim/clock.py -> 仓库根（保证 scripts.* 绝对导入可用）
_MODULE_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(_MODULE_DIR))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scripts.sandbox_longterm.clock import _is_time_column, _parse_time  # noqa: E402

# 跳过 SQLite 附属文件
_SKIP_SUFFIXES = ("-wal", "-shm", "-journal")
# 锁冲突退避序列：首次直连，失败后依次等待 0.2 / 0.5 / 1.0 秒，最多重试 3 次
_RETRY_DELAYS = (0.2, 0.5, 1.0)


class ExternalClock:
    """沙盒外部时钟：对 ``sandbox_data_dir`` 下所有 ``*.db`` 回拨时间列。

    Args:
        sandbox_data_dir: 沙盒数据目录（``<sandbox>/data``）。
        busy_timeout_ms: 单次 SQLite busy 等待上限（毫秒）。默认 20000，
            测试可调小以避免锁冲突用例长时间阻塞。
    """

    def __init__(self, sandbox_data_dir: str, busy_timeout_ms: int = 20000) -> None:
        self.data_dir = os.path.abspath(sandbox_data_dir)
        self.busy_timeout_ms = int(busy_timeout_ms)
        self.elapsed_days = 0
        self.last_report: Dict[str, int] = {}

    # ------------------------------------------------------------------ #
    # 文件枚举
    # ------------------------------------------------------------------ #
    def db_files(self) -> List[str]:
        """列出沙盒内所有 ``*.db``（递归，跳过 -wal/-shm/-journal）。"""
        files = glob.glob(os.path.join(self.data_dir, "**", "*.db"), recursive=True)
        return [f for f in files if not f.lower().endswith(_SKIP_SUFFIXES)]

    # ------------------------------------------------------------------ #
    # 对外接口
    # ------------------------------------------------------------------ #
    def advance(self, days: int) -> Dict[str, Any]:
        """把所有库的时间列回拨 ``days`` 天（等价于时间前进 ``days`` 天）。

        Returns:
            ``{db 文件名: 回拨单元格数, "errors": [错误描述...]}``。
            单个库重试耗尽时不计入统计、只进 ``errors``，不抛异常。
        """
        stats: Dict[str, Any] = {}
        errors: List[str] = []
        if days <= 0:
            stats["errors"] = errors
            return stats

        delta = timedelta(days=days)
        for db_file in self.db_files():
            shifted, db_errors = self._shift_db_with_retry(db_file, delta)
            errors.extend(db_errors)
            if shifted:
                stats[os.path.basename(db_file)] = shifted

        stats["errors"] = errors
        self.elapsed_days += days
        self.last_report = {k: v for k, v in stats.items() if k != "errors"}
        return stats

    # ------------------------------------------------------------------ #
    # 内部实现
    # ------------------------------------------------------------------ #
    def _shift_db_with_retry(
        self, db_file: str, delta: timedelta
    ) -> Tuple[int, List[str]]:
        """带退避重试地回拨单个库；锁冲突最多重试 3 次，仍失败则记录错误。"""
        name = os.path.basename(db_file)
        errors: List[str] = []
        for attempt, delay in enumerate((0.0,) + _RETRY_DELAYS):
            if delay:
                time.sleep(delay)
            try:
                return self._shift_db(db_file, delta), errors
            except sqlite3.OperationalError as exc:
                # 每个数据库文件单独 try：连接已在 _shift_db 的 finally 中关闭
                errors.append(f"{name} 第{attempt + 1}次尝试失败（锁冲突）: {exc}")
            except sqlite3.Error as exc:
                errors.append(f"{name} 回拨失败: {exc}")
                return 0, errors
        errors.append(f"{name} 重试{len(_RETRY_DELAYS)}次后仍被锁定，已跳过")
        return 0, errors

    def _shift_db(self, db_file: str, delta: timedelta) -> int:
        """回拨单个库的全部时间列；异常上抛由调用方决定重试。"""
        timeout_s = max(1.0, self.busy_timeout_ms / 1000.0)
        conn = sqlite3.connect(db_file, timeout=timeout_s)
        try:
            conn.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
            cursor = conn.cursor()
            cursor.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
            tables = [row[0] for row in cursor.fetchall()]
            total = 0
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
            return total
        finally:
            # 关闭连接会回滚未提交事务，避免「部分列已回拨」的脏状态
            conn.close()

    @staticmethod
    def _shift_column(
        cursor: sqlite3.Cursor, table: str, column: str, delta: timedelta
    ) -> int:
        """回拨单表单列，返回更新行数；无法解析的值跳过。"""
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
        cursor.executemany(
            f'UPDATE "{table}" SET "{column}" = ? WHERE rowid = ?', updates
        )
        return len(updates)
