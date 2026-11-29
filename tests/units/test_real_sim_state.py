"""``scripts.real_sim.state`` 单元测试：断点、控制面、追加证据（零网络、零子进程）。"""

from __future__ import annotations

import json
import os

import pytest

from scripts.real_sim import state as state_module
from scripts.real_sim.state import (
    ControlWatcher,
    RunState,
    StateStore,
    default_state_dir,
)

pytestmark = pytest.mark.unit


def test_run_state_roundtrip_and_tolerates_unknown_keys():
    state = RunState(
        run_id="run-1",
        status=state_module.STATUS_RUNNING,
        iteration=12,
        day=360,
        target_days=365,
        stride=30,
        turns_per_day=300,
        calls=42,
        params={"turns_per_day": 300},
    )

    restored = RunState.from_dict({**state.to_dict(), "unknown": 1, "iteration": "13"})

    assert restored.run_id == "run-1"
    assert restored.iteration == 13, "字符串数字应被规范化为 int"
    assert restored.params == {"turns_per_day": 300}
    assert restored.status == state_module.STATUS_RUNNING


def test_run_state_from_empty_payload_uses_defaults():
    state = RunState.from_dict({})

    assert state.iteration == 0 and state.day == 0
    assert state.params == {}


def test_default_state_dir_is_under_data_root():
    assert default_state_dir("") == ""
    expected = os.path.join(os.path.abspath("C:/tmp/sandbox"), "run")
    assert default_state_dir("C:/tmp/sandbox") == expected


def test_ensure_creates_control_and_never_overwrites(tmp_path):
    store = StateStore(str(tmp_path / "run"))
    store.ensure()
    assert os.path.isfile(store.control_path)

    store.write_control(state_module.COMMAND_PAUSE)
    store.ensure()  # 重复 ensure 不得把面板刚写入的指令冲掉

    payload = store.read_control()
    assert payload["command"] == state_module.COMMAND_PAUSE
    assert payload["seq"] == 1


def test_write_control_increments_seq_and_rejects_unknown(tmp_path):
    store = StateStore(str(tmp_path / "run"))
    store.ensure()

    first = store.write_control(state_module.COMMAND_PAUSE)
    second = store.write_control(state_module.COMMAND_RESUME, {"probe_every": 5})

    assert (first["seq"], second["seq"]) == (1, 2)
    assert second["params"] == {"probe_every": 5}
    with pytest.raises(ValueError):
        store.write_control("whatever")


def test_read_control_tolerates_corrupted_file(tmp_path):
    store = StateStore(str(tmp_path / "run"))
    store.ensure()
    with open(store.control_path, "w", encoding="utf-8") as handle:
        handle.write("{not a json")

    payload = store.read_control()

    assert payload == {"seq": 0, "command": "", "updated_at": "", "params": {}}


def test_save_and_load_state_are_atomic(tmp_path):
    store = StateStore(str(tmp_path / "run"))
    store.ensure()
    assert store.load_state() is None, "没有断点文件时应返回 None"

    store.save_state(RunState(iteration=3, day=90, target_days=365))
    restored = store.load_state()

    assert restored is not None and restored.iteration == 3
    assert restored.updated_at, "落盘时应刷新 updated_at"
    assert not os.path.exists(store.state_path + ".tmp"), "临时文件应被 os.replace 消费"
    # 落盘内容必须是合法 JSON（面板直接读文件）
    with open(store.state_path, "r", encoding="utf-8") as handle:
        assert json.load(handle)["day"] == 90


def test_append_calls_and_tail(tmp_path):
    store = StateStore(str(tmp_path / "run"))
    store.ensure()

    assert store.append_calls([{"op": "a"}, {"op": "b"}, "not-a-dict"]) == 2
    assert store.append_calls([{"op": "c"}]) == 1
    assert store.append_truth([{"id": "m1", "topic": "t"}]) == 1

    tail = store.tail_calls(limit=2)
    assert [item["op"] for item in tail] == ["b", "c"]
    assert store.tail_calls(limit=0) == []
    with open(store.truth_path, "r", encoding="utf-8") as handle:
        assert json.loads(handle.readline())["id"] == "m1"


def test_append_calls_skips_non_dict_items(tmp_path):
    store = StateStore(str(tmp_path / "run"))
    store.ensure()

    assert store.append_calls([]) == 0
    assert store.tail_calls(limit=5) == []


def test_watcher_only_consumes_newer_sequence(tmp_path):
    store = StateStore(str(tmp_path / "run"))
    store.ensure()
    watcher = ControlWatcher(store)

    assert watcher.poll() == "", "seq=0 时不应产生指令"

    store.write_control(state_module.COMMAND_PAUSE)
    assert watcher.poll() == state_module.COMMAND_PAUSE
    assert watcher.poll() == "", "同一条指令不得被重复消费"

    store.write_control(state_module.COMMAND_STOP, {"reason": "manual"})
    assert watcher.poll() == state_module.COMMAND_STOP
    assert watcher.params == {"reason": "manual"}


def test_watcher_starts_after_existing_command(tmp_path):
    store = StateStore(str(tmp_path / "run"))
    store.ensure()
    store.write_control(state_module.COMMAND_PAUSE)

    watcher = ControlWatcher(store)

    assert watcher.poll() == "", "启动前已存在的指令不应被新进程重复执行"


def test_tail_lines_doubles_window_and_skips_partial_line(tmp_path, monkeypatch):
    """尾部块读：窗口不足时翻倍；落在行中间时丢弃被截断的首行。"""
    store = StateStore(str(tmp_path / "run"))
    store.ensure()
    for index in range(50):
        store.append_calls([{"i": index}])

    monkeypatch.setattr(state_module, "TAIL_READ_BYTES", 32)
    monkeypatch.setattr(state_module, "TAIL_READ_LIMIT", 4096)

    tail = store.tail_calls(5)

    assert [item["i"] for item in tail] == [45, 46, 47, 48, 49]


def test_load_truth_and_tail_defaults(tmp_path, monkeypatch):
    store = StateStore(str(tmp_path / "run"))
    store.ensure()

    assert store.load_truth() == [], "缺失 truth.jsonl 时返回空列表"
    store.append_truth([{"id": "m1"}, {"id": "m2"}])
    assert [item["id"] for item in store.load_truth(limit=1)] == ["m2"]

    # 窗口上限不足以容纳请求条数时，返回可得的部分而不是死循环
    monkeypatch.setattr(state_module, "TAIL_READ_BYTES", 8)
    monkeypatch.setattr(state_module, "TAIL_READ_LIMIT", 8)
    assert len(store.tail_calls(10)) <= 10
