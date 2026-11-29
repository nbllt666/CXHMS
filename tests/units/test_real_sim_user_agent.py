"""``scripts.real_sim.user_agent`` 单元测试：三种用户 agent 与工厂（零网络）。"""

from __future__ import annotations

import random

import pytest

from scripts.real_sim import user_agent as ua
from scripts.real_sim.contracts import RealSimConfig

pytestmark = pytest.mark.unit


class _Topic:
    def __init__(self, key: str, text: str) -> None:
        self.key = key
        self.text = text
        self.query = f"{key} 怎么处理"


class _Persona:
    """最小 Persona 替身：只提供旅程会用到的两个模板方法。"""

    def chat_message(self, topic, day: int) -> str:
        return f"帮我记住：{topic.text}（第{day}天）"

    def chit_chat(self, rng: random.Random) -> str:
        return rng.choice(["今天有点累。", "随便聊聊吧。"])


def test_scripted_agent_is_deterministic_and_topic_aware():
    agent = ua.ScriptedUserAgent(seed=7)
    persona = _Persona()
    topic = _Topic("团子", "我养了一只橘猫叫团子")

    first = agent.next_message(persona, day=3, turn_index=0, topic=topic, history=[])
    again = ua.ScriptedUserAgent(seed=7).next_message(
        persona, day=3, turn_index=0, topic=topic, history=[]
    )

    assert first == again, "同 (seed, day, turn) 必须可复现"
    assert "团子" in first
    assert agent.calls == 1


def test_scripted_agent_follows_up_on_previous_reply():
    agent = ua.ScriptedUserAgent(seed=1)
    history = [
        {"role": "user", "text": "我养了一只橘猫叫团子"},
        {"role": "assistant", "text": "我记得团子，它最近胃口怎么样？"},
    ]

    message = agent.next_message(_Persona(), day=2, turn_index=2, topic=None, history=history)

    assert "我记得团子" in message, "追问应引用上一句助手回复的片段"


def test_llm_agent_uses_generated_text_and_builds_prompt():
    prompts = []

    def generate(prompt: str) -> str:
        prompts.append(prompt)
        return '“团子今天又挑食了”\n（解释性文字应被丢弃）'

    agent = ua.LLMUserAgent(generate)
    history = [{"role": "user", "text": "早上好"}, {"role": "assistant", "text": "早上好，今天想聊什么？"}]
    message = agent.next_message(
        _Persona(), day=5, turn_index=1, topic=_Topic("团子", "橘猫团子"), history=history
    )

    assert message == "团子今天又挑食了"
    assert prompts and "第 5 天" in prompts[0] and "第 2 轮" in prompts[0]
    assert "橘猫团子" in prompts[0]
    assert "助手：早上好，今天想聊什么？" in prompts[0]
    assert agent.calls == 1


def test_llm_agent_falls_back_when_generator_fails_or_returns_empty():
    def boom(prompt: str) -> str:
        raise RuntimeError("模型 502")

    failing = ua.LLMUserAgent(boom, ua.ScriptedUserAgent(seed=2))
    message = failing.next_message(
        _Persona(), day=1, turn_index=0, topic=_Topic("团子", "橘猫"), history=[]
    )

    assert "橘猫" in message, "生成失败应降级为脚本发言"
    assert "模型 502" in failing.last_error

    empty = ua.LLMUserAgent(lambda prompt: "   ", ua.ScriptedUserAgent(seed=2))
    assert empty.next_message(_Persona(), 1, 0, _Topic("团子", "橘猫"), []) != ""


def test_hybrid_agent_calls_llm_every_n_turns():
    calls = []

    def generate(prompt: str) -> str:
        calls.append(prompt)
        return "模型生成的用户发言"

    hybrid = ua.HybridUserAgent(ua.LLMUserAgent(generate), ua.ScriptedUserAgent(seed=0), every=3)
    persona = _Persona()
    topic = _Topic("团子", "橘猫")

    messages = [
        hybrid.next_message(persona, day=1, turn_index=index, topic=topic, history=[])
        for index in range(6)
    ]

    assert len(calls) == 2, "6 轮 / every=3 应只调用模型 2 次"
    assert messages[2] == "模型生成的用户发言"
    assert messages[5] == "模型生成的用户发言"
    assert hybrid.calls == 2


def test_factory_dispatch_by_config():
    persona = _Persona()
    topic = _Topic("团子", "橘猫")
    generate = lambda prompt: "模型发言"  # noqa: E731

    scripted = ua.build_user_agent(RealSimConfig(user_agent="scripted"), generate)
    llm = ua.build_user_agent(RealSimConfig(user_agent="llm"), generate)
    hybrid = ua.build_user_agent(
        RealSimConfig(user_agent="hybrid", hybrid_every=2), generate
    )
    unknown = ua.build_user_agent(RealSimConfig(user_agent="weird"), generate)

    assert isinstance(scripted, ua.ScriptedUserAgent)
    assert isinstance(llm, ua.LLMUserAgent)
    assert isinstance(hybrid, ua.HybridUserAgent) and hybrid.every == 2
    assert isinstance(unknown, ua.ScriptedUserAgent), "未知取值应回落脚本实现"
    # 已注入 generate 时不得触发真实网络构造
    assert llm.next_message(persona, 1, 0, topic, []) == "模型发言"
