"""``scripts.real_sim.journeys_real`` 轮次展开单元测试：分配、连续追问、控制面中断。

约定：用最小替身客户端（不联网、不建库），只验证「轮次怎么分、发言由谁生成、
历史怎么串、停止怎么冒泡」这四件事；旅程里的业务接口由既有跑批覆盖。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from scripts.real_sim import journeys_real
from scripts.real_sim.contracts import RealSimConfig
from scripts.real_sim.state import RunStopped
from scripts.sandbox_longterm.persona import TOPICS, Persona

pytestmark = pytest.mark.unit


class _Resp:
    """最小 httpx 响应替身：只提供旅程用到的 ``status_code`` / ``json``。"""

    def __init__(self, payload: Dict[str, Any], status: int = 200) -> None:
        self.status_code = status
        self.text = ""
        self._payload = payload

    def json(self) -> Dict[str, Any]:
        return self._payload


class _Client:
    """最小客户端替身：记录调用、返回固定成功响应。"""

    def __init__(self) -> None:
        self.records: List[Any] = []
        self.messages: List[Any] = []
        self.ops: List[str] = []
        self._seq = 0

    def _add(self) -> None:
        self.records.append(SimpleNamespace(latency_ms=1.0, ok=True, error_kind=""))

    def request(
        self,
        op: str,
        method: str,
        path: str,
        category: str = "general",
        day: int = 0,
        json_body: Any = None,
        params: Any = None,
        ok_codes: Any = (),
        retries: Any = None,
    ) -> Any:
        self.ops.append(op)
        self._seq += 1
        self._add()
        if op == "memory.write":
            return _Resp({"memory_id": f"m{self._seq}"})
        if op == "memory.get":
            return _Resp({"id": "m1"})
        if "search" in path:
            return _Resp({"memories": []})
        return _Resp({})

    def chat(self, message: str, agent_id: str = "default", day: int = 0) -> str:
        self.messages.append(("chat", message))
        self._add()
        return "收到，我记下了。"

    def stream_chat(self, message: str, agent_id: str = "default", day: int = 0) -> Dict[str, Any]:
        self.messages.append(("stream", message))
        self._add()
        return {"content": "好的，我们接着聊。"}


class _FixedAgent:
    """固定发言的用户 agent，便于断言「发言确实由 agent 生成」。"""

    name = "scripted"

    def __init__(self) -> None:
        self.calls = 0

    def next_message(self, persona, day, turn_index, topic, history=None) -> str:
        self.calls += 1
        return f"第{day}天第{turn_index + 1}句"


def test_split_turns_sums_exactly_and_matches_weights():
    for total in (0, 1, 2, 3, 7, 10, 299, 300):
        parts = journeys_real.split_turns(total)
        assert len(parts) == 3
        assert sum(parts) == total

    assert journeys_real.split_turns(3) == [1, 0, 2]
    assert journeys_real.split_turns(300) == [60, 60, 180]
    assert journeys_real.split_turns(10) == [2, 2, 6]


def test_split_turns_rejects_invalid_weights():
    with pytest.raises(ValueError):
        journeys_real.split_turns(3, weights=())
    with pytest.raises(ValueError):
        journeys_real.split_turns(3, weights=(0.0, 0.0, 0.0))


def test_one_day_turn_distribution_matches_config():
    """turns_per_day=10 → 早 2 / 午 2 / 晚 6，且三段都用 agent 的发言。"""
    client = _Client()
    persona = Persona(seed=11)
    agent = _FixedAgent()
    config = RealSimConfig(turns_per_day=10)
    truth: List[Dict[str, Any]] = []

    journeys_real.morning(client, persona, config, 1, truth, user_agent=agent)
    morning_count = len(client.messages)
    journeys_real.noon(client, persona, config, 1, truth, user_agent=agent)
    noon_count = len(client.messages) - morning_count
    journeys_real.evening(client, persona, config, 1, truth, user_agent=agent)
    evening_count = len(client.messages) - morning_count - noon_count

    assert (morning_count, noon_count, evening_count) == (2, 2, 6)
    assert agent.calls == 10
    assert client.messages[0][1] == "第1天第1句"
    assert [kind for kind, _ in client.messages[-6:]] == ["stream"] * 6


def test_converse_keeps_session_history():
    client = _Client()
    persona = Persona(seed=3)
    history: List[Dict[str, str]] = []

    done = journeys_real._converse(
        client,
        persona,
        2,
        2,
        [TOPICS[0]],
        user_agent=_FixedAgent(),
        history=history,
    )

    assert done == 2
    assert [item["role"] for item in history] == ["user", "assistant", "user", "assistant"]
    assert history[1]["text"] == "收到，我记下了。"


def test_converse_falls_back_to_persona_without_agent():
    client = _Client()

    journeys_real._converse(client, Persona(seed=1), 4, 1, [TOPICS[0]])

    assert "帮我记住" in client.messages[0][1]


def test_converse_stops_mid_segment_on_control_stop():
    client = _Client()
    turns = {"count": 0}

    def on_turn() -> str:
        turns["count"] += 1
        return "stop" if turns["count"] == 2 else ""

    with pytest.raises(RunStopped):
        journeys_real._converse(
            client, Persona(seed=1), 1, 5, [TOPICS[0]], user_agent=_FixedAgent(), on_turn=on_turn
        )

    assert len(client.messages) == 1, "停止指令应在本轮开始前生效"
