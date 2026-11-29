"""运行状态与控制面：断点续跑、暂停/继续/停止、指标快照。

设计约束：
    - **零新依赖**：只用标准库（``json`` / ``os`` / ``threading``）；
    - **原子写**：``state.json`` / ``metrics.json`` / ``run_info.json`` 一律
      「写临时文件 + ``os.replace``」，避免面板读到半截 JSON；
    - **控制面单调**：``control.json`` 的 ``seq`` 只增不减，runner 只响应
      ``seq`` 大于上次已处理值的指令，避免「暂停指令被重复消费」；
    - **追加型证据**：``calls.jsonl`` / ``truth.jsonl`` 只追加不重写，
      断点续跑时历史证据不丢；
    - 面板是只读 + 只写 ``control.json`` 的旁路进程，不持有本模块之外的状态。

目录约定（默认 ``<data_root>/run/``）::

    run/
      state.json      # 断点：已完成轮次、当前模拟日、累计计数、生效参数
      control.json    # 控制面：{"seq": n, "command": "pause|resume|stop", "updated_at": ...}
      metrics.json    # 面板只读快照：延迟分位、错误分类、审计摘要
      run_info.json   # 启动参数回显（含 turns_per_day / user_agent 等）
      calls.jsonl     # 每次真实调用的画像（与 CallRecord.to_dict 同构）
      truth.jsonl     # 写入成功并登记为召回真值的记忆
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence

# 文件名（面板与 runner 共用同一套常量，避免两侧拼错路径）
STATE_FILE = "state.json"
CONTROL_FILE = "control.json"
METRICS_FILE = "metrics.json"
INFO_FILE = "run_info.json"
CALLS_FILE = "calls.jsonl"
TRUTH_FILE = "truth.jsonl"

# 控制指令
COMMAND_PAUSE = "pause"
COMMAND_RESUME = "resume"
COMMAND_STOP = "stop"
VALID_COMMANDS = (COMMAND_PAUSE, COMMAND_RESUME, COMMAND_STOP)

# 运行状态（三值语义的扩展：running/paused/stopped/completed/aborted/error）
STATUS_IDLE = "idle"
STATUS_RUNNING = "running"
STATUS_PAUSED = "paused"
STATUS_STOPPED = "stopped"
STATUS_COMPLETED = "completed"
STATUS_ABORTED = "aborted"
STATUS_ERROR = "error"

# 面板尾读窗口：先读最后 256KB，不够再翻倍，最多 4MB
TAIL_READ_BYTES = 256 * 1024
TAIL_READ_LIMIT = 4 * 1024 * 1024


class RunStopped(Exception):
    """控制面要求停止时抛出，由编排层捕获并以 ``stopped`` 优雅收尾。"""


def _now() -> str:
    """当前本地时间（秒级 ISO 字符串，供 state / control 回显）。"""
    return datetime.now().isoformat(timespec="seconds")


def default_state_dir(data_root: str) -> str:
    """计算默认状态目录 ``<data_root>/run``（只计算字符串，不创建目录）。

    Args:
        data_root: 沙盒数据根（``config.data_root``）。

    Returns:
        绝对路径字符串；``data_root`` 为空时返回空串（由调用方决定用临时目录）。
    """
    root = str(data_root or "").strip()
    if not root:
        return ""
    return os.path.join(os.path.abspath(root), "run")


def _atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    """原子写 JSON：先写 ``<path>.tmp`` 再 ``os.replace``，读侧不会看到半截文件。"""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def _read_json(path: str) -> Dict[str, Any]:
    """读 JSON 字典；文件缺失/损坏/非字典时返回空字典（不抛异常）。"""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


@dataclass
class RunState:
    """一次长跑的断点与累计计数（可 JSON 往返）。"""

    run_id: str = ""
    status: str = STATUS_IDLE
    started_at: str = ""
    updated_at: str = ""
    iteration: int = 0  # 已完成轮次数（断点续跑的起点）
    day: int = 0  # 当前模拟日（下一轮将处理的日）
    target_days: int = 0
    stride: int = 1
    turns_per_day: int = 0
    turns: int = 0  # 已完成对话轮次
    calls: int = 0
    ok: int = 0
    fail: int = 0
    llm_calls: int = 0
    agent_llm_calls: int = 0  # 用户侧 agent 自身消耗的 LLM 调用
    agent_failures: int = 0  # 用户侧 agent 生成失败降级的次数
    checkpoint_index: int = 0  # 已完成检查点指针（续跑时不重采）
    audit_cycle: int = 0  # 已完成审计周期数（续跑时周期号接着编）
    last_error: str = ""
    abort_reason: str = ""
    params: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """展开为可 JSON 序列化的字典。"""
        return {
            "run_id": self.run_id,
            "status": self.status,
            "started_at": self.started_at,
            "updated_at": self.updated_at,
            "iteration": int(self.iteration),
            "day": int(self.day),
            "target_days": int(self.target_days),
            "stride": int(self.stride),
            "turns_per_day": int(self.turns_per_day),
            "turns": int(self.turns),
            "calls": int(self.calls),
            "ok": int(self.ok),
            "fail": int(self.fail),
            "llm_calls": int(self.llm_calls),
            "agent_llm_calls": int(self.agent_llm_calls),
            "agent_failures": int(self.agent_failures),
            "checkpoint_index": int(self.checkpoint_index),
            "audit_cycle": int(self.audit_cycle),
            "last_error": self.last_error,
            "abort_reason": self.abort_reason,
            "params": dict(self.params),
        }

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "RunState":
        """从字典恢复；未知键忽略，缺失键取默认值（兼容旧断点文件）。"""
        state = cls()
        for name in (
            "run_id",
            "status",
            "started_at",
            "updated_at",
            "last_error",
            "abort_reason",
        ):
            value = payload.get(name)
            if isinstance(value, str):
                setattr(state, name, value)
        for name in (
            "iteration",
            "day",
            "target_days",
            "stride",
            "turns_per_day",
            "turns",
            "calls",
            "ok",
            "fail",
            "llm_calls",
            "agent_llm_calls",
            "agent_failures",
            "checkpoint_index",
            "audit_cycle",
        ):
            try:
                setattr(state, name, int(payload.get(name) or 0))
            except (TypeError, ValueError):
                setattr(state, name, 0)
        params = payload.get("params")
        state.params = dict(params) if isinstance(params, dict) else {}
        return state


class StateStore:
    """状态目录的读写门面（所有路径均由本类拼装，调用方不拼路径）。"""

    def __init__(self, root: str) -> None:
        """Args: root — 状态目录（一般为 ``<data_root>/run``）。"""
        self.root = os.path.abspath(root)
        self.state_path = os.path.join(self.root, STATE_FILE)
        self.control_path = os.path.join(self.root, CONTROL_FILE)
        self.metrics_path = os.path.join(self.root, METRICS_FILE)
        self.info_path = os.path.join(self.root, INFO_FILE)
        self.calls_path = os.path.join(self.root, CALLS_FILE)
        self.truth_path = os.path.join(self.root, TRUTH_FILE)
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ #
    # 目录与控制面
    # ------------------------------------------------------------------ #

    def ensure(self) -> None:
        """创建状态目录与默认控制文件（已存在则不动，避免覆盖面板刚写入的指令）。"""
        os.makedirs(self.root, exist_ok=True)
        if not os.path.exists(self.control_path):
            _atomic_write_json(
                self.control_path,
                {"seq": 0, "command": "", "updated_at": _now(), "params": {}},
            )

    def read_control(self) -> Dict[str, Any]:
        """读控制面；缺失/损坏时返回 ``seq=0`` 的空指令。"""
        payload = _read_json(self.control_path)
        try:
            seq = int(payload.get("seq") or 0)
        except (TypeError, ValueError):
            seq = 0
        command = str(payload.get("command") or "")
        params = payload.get("params")
        return {
            "seq": seq,
            "command": command if command in VALID_COMMANDS else "",
            "updated_at": str(payload.get("updated_at") or ""),
            "params": dict(params) if isinstance(params, dict) else {},
        }

    def write_control(
        self, command: str, params: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """写入控制指令，``seq`` 在现有值上 +1（只增不减）。

        Args:
            command: ``pause`` / ``resume`` / ``stop``。
            params: 附带参数（当前**只记录、不热更新**；runner 不会应用它们）。

        Returns:
            写入后的控制面字典。

        Raises:
            ValueError: ``command`` 不在合法集合内。
        """
        if command not in VALID_COMMANDS:
            raise ValueError(f"未知控制指令：{command!r}，仅支持 {VALID_COMMANDS}")
        with self._lock:
            current = self.read_control()
            payload = {
                "seq": int(current.get("seq") or 0) + 1,
                "command": command,
                "updated_at": _now(),
                "params": dict(params or {}),
            }
            _atomic_write_json(self.control_path, payload)
        return payload

    # ------------------------------------------------------------------ #
    # 断点与快照
    # ------------------------------------------------------------------ #

    def load_state(self) -> Optional[RunState]:
        """读断点；文件不存在时返回 ``None``（区别于「读到空状态」）。"""
        if not os.path.exists(self.state_path):
            return None
        payload = _read_json(self.state_path)
        return RunState.from_dict(payload) if payload else None

    def save_state(self, state: RunState) -> Dict[str, Any]:
        """落盘断点（自动刷新 ``updated_at``），返回写入的字典。"""
        state.updated_at = _now()
        payload = state.to_dict()
        with self._lock:
            _atomic_write_json(self.state_path, payload)
        return payload

    def write_info(self, payload: Dict[str, Any]) -> None:
        """写启动参数回显（面板顶部展示）。"""
        with self._lock:
            _atomic_write_json(self.info_path, dict(payload))

    def write_metrics(self, payload: Dict[str, Any]) -> None:
        """写指标快照（面板只读该文件，不直接读 runner 内存）。"""
        with self._lock:
            _atomic_write_json(self.metrics_path, dict(payload))

    def read_metrics(self) -> Dict[str, Any]:
        """读指标快照；缺失时返回空字典。"""
        return _read_json(self.metrics_path)

    def read_info(self) -> Dict[str, Any]:
        """读启动参数回显；缺失时返回空字典。"""
        return _read_json(self.info_path)

    # ------------------------------------------------------------------ #
    # 追加型证据
    # ------------------------------------------------------------------ #

    def append_calls(self, records: Sequence[Dict[str, Any]]) -> int:
        """追加调用画像到 ``calls.jsonl``，返回写入条数。"""
        return self._append_lines(self.calls_path, records)

    def append_truth(self, items: Sequence[Dict[str, Any]]) -> int:
        """追加记忆真值到 ``truth.jsonl``，返回写入条数。"""
        return self._append_lines(self.truth_path, items)

    def _append_lines(self, path: str, items: Sequence[Dict[str, Any]]) -> int:
        """逐行 JSON 追加（单次 ``open``，避免高频小写入反复打开文件）。"""
        rows = [item for item in items if isinstance(item, dict)]
        if not rows:
            return 0
        os.makedirs(self.root, exist_ok=True)
        with self._lock:
            with open(path, "a", encoding="utf-8") as handle:
                for item in rows:
                    handle.write(json.dumps(item, ensure_ascii=False) + "\n")
        return len(rows)

    def tail_calls(self, limit: int = 50) -> List[Dict[str, Any]]:
        """读 ``calls.jsonl`` 末尾 ``limit`` 条（面板「最近调用」用）。"""
        return self._tail_lines(self.calls_path, limit)

    def load_truth(self, limit: int = 20000) -> List[Dict[str, Any]]:
        """读 ``truth.jsonl`` 末尾 ``limit`` 条（断点续跑时恢复召回真值）。

        限制条数是为了让续跑时的内存与指标计算有上界：召回/衰减指标只关心近期记忆。
        """
        return self._tail_lines(self.truth_path, limit)

    def _tail_lines(self, path: str, limit: int) -> List[Dict[str, Any]]:
        """从文件尾部按块读取 ``limit`` 条 JSONL（面板每 2 秒轮询，不整文件读入）。

        只回读最后 ``TAIL_READ_BYTES`` 字节；若该窗口不足以凑够 ``limit`` 条，
        再向前翻倍（最多 ``TAIL_READ_LIMIT``），保证长跑时不会把数百 MB 的
        ``calls.jsonl`` 反复全量读入内存。

        Args:
            path: JSONL 文件路径。
            limit: 需要的条数（<=0 时返回空列表）。

        Returns:
            末尾若干条字典；损坏行跳过。
        """
        limit = max(0, int(limit))
        if limit == 0 or not os.path.exists(path):
            return []
        try:
            size = os.path.getsize(path)
        except OSError:
            return []

        window = TAIL_READ_BYTES
        raw = b""
        while True:
            start = max(0, size - window)
            try:
                with open(path, "rb") as handle:
                    handle.seek(start)
                    raw = handle.read()
            except OSError:
                return []
            lines = raw.splitlines()
            if start > 0 and lines:
                lines = lines[1:]  # 首行可能被截断，直接丢弃
            if start == 0 or len(lines) >= limit or window >= TAIL_READ_LIMIT:
                break
            window *= 2

        rows: List[Dict[str, Any]] = []
        for line in lines:
            text = line.decode("utf-8", "replace").strip()
            if not text:
                continue
            try:
                item = json.loads(text)
            except ValueError:
                continue
            if isinstance(item, dict):
                rows.append(item)
        return rows[-limit:]


class ControlWatcher:
    """控制面游标：只把「比上次处理过的 seq 更新」的指令交给 runner。"""

    def __init__(self, store: StateStore) -> None:
        self.store = store
        self.seq = int(store.read_control().get("seq") or 0)
        self.params: Dict[str, Any] = {}

    def poll(self) -> str:
        """非阻塞读取一次控制指令；无新指令时返回空串。"""
        payload = self.store.read_control()
        seq = int(payload.get("seq") or 0)
        if seq <= self.seq:
            return ""
        self.seq = seq
        command = str(payload.get("command") or "")
        params = payload.get("params")
        self.params = dict(params) if isinstance(params, dict) else {}
        return command
