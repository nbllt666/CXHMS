"""用户侧 agent：由「另一个 agent」发起对话（脚本模板 / 真实模型 / 混合）。

三种实现共享同一接口 ``next_message(persona, day, turn_index, topic, history) -> str``：

- :class:`ScriptedUserAgent`：完全复用 ``Persona`` 模板，**零额外 LLM 调用**，
  默认口径，用来压真实服务而不是压邻居模型；
- :class:`LLMUserAgent`：每轮把「context + 最近对话」喂给一个 OpenAI 兼容模型，
  由模型生成用户发言（每轮 +1 次 LLM 调用，成本与延迟翻倍）；
- :class:`HybridUserAgent`：脚本为主、每 ``hybrid_every`` 轮用模型生成一次，
  在「像真人」和「成本可控」之间取折中。

失败一律降级回脚本实现：用户 agent 只是压力源，不能因为它失败而中断长跑。
"""

from __future__ import annotations

import random
import ssl
from typing import Any, Callable, Dict, List, Optional

USER_AGENT_SCRIPTED = "scripted"
USER_AGENT_LLM = "llm"
USER_AGENT_HYBRID = "hybrid"
VALID_USER_AGENTS = (USER_AGENT_SCRIPTED, USER_AGENT_LLM, USER_AGENT_HYBRID)

# 对话历史只取最近若干条拼进 prompt，避免 300 轮/日时 prompt 无限膨胀
PROMPT_HISTORY_LIMIT = 6
# 单条用户发言的最大长度（模型偶尔会输出整段解释，这里硬截断）
MESSAGE_CHAR_LIMIT = 200
# 追问模板（引用上一句助手回复的片段，形成「同 session 连续追问」）
FOLLOW_UP_TEMPLATES = (
    "你刚才说的「{anchor}」，能再具体说说吗？",
    "关于「{anchor}」这点，我还是有点没听明白。",
    "那「{anchor}」这件事，你建议我接下来怎么做？",
)

_SYSTEM_PROMPT = (
    "你在扮演一个正在使用记忆助手 App 的真实用户。"
    "请只输出用户这一句发言：口语、简短（20-60 字），不要解释、不要加引号、不要分点。"
)

_SSL_CONTEXT = ssl.create_default_context()


# --------------------------------------------------------------------------- #
# 内部工具
# --------------------------------------------------------------------------- #


def _topic_text(topic: Any) -> str:
    """从 topic 对象/字符串取一段可读文本（无 topic 时返回空串）。"""
    if topic is None:
        return ""
    if isinstance(topic, str):
        return topic
    for name in ("text", "query", "key"):
        value = getattr(topic, name, "")
        if value:
            return str(value)
    return str(topic)


def _anchor(history: Optional[List[Dict[str, str]]]) -> str:
    """取最近一条助手回复的短片段，作为追问的锚点。"""
    for item in reversed(history or []):
        if str(item.get("role") or "") != "assistant":
            continue
        text = str(item.get("text") or "").strip()
        if text:
            return text[:24]
    return ""


def _clean(text: str) -> str:
    """清理模型输出：取首个非空行、去掉包裹引号、截断超长内容。"""
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    if not lines:
        return ""
    first = lines[0].strip("\"'“”‘’「」")
    return first[:MESSAGE_CHAR_LIMIT]


def _build_prompt(
    day: int, turn_index: int, topic: Any, history: Optional[List[Dict[str, str]]]
) -> str:
    """拼装「扮演用户」的 prompt（context summary 用历史尾部的助手回复）。"""
    lines = [f"今天是第 {day} 天，这是今天的第 {turn_index + 1} 轮对话。"]
    if topic is not None:
        lines.append(f"你最近在关注：{_topic_text(topic)}")
    tail = list(history or [])[-PROMPT_HISTORY_LIMIT:]
    if tail:
        lines.append("最近的对话：")
        for item in tail:
            role = "用户" if str(item.get("role")) == "user" else "助手"
            lines.append(f"{role}：{str(item.get('text') or '')[:120]}")
    lines.append("请接着上面的对话，输出用户这一轮的一句话：")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 三种实现
# --------------------------------------------------------------------------- #


class ScriptedUserAgent:
    """脚本化用户：用 ``Persona`` 模板生成发言，零额外 LLM 调用。"""

    name = USER_AGENT_SCRIPTED

    def __init__(self, seed: int = 0) -> None:
        """Args: seed — 随机种子，保证同一 (day, turn) 可复现。"""
        self.seed = int(seed)
        self.calls = 0  # 已生成的用户发言数
        self.llm_calls = 0  # 脚本模式不消耗模型调用
        self.failures = 0

    def next_message(
        self,
        persona: Any,
        day: int,
        turn_index: int,
        topic: Any,
        history: Optional[List[Dict[str, str]]] = None,
    ) -> str:
        """生成一条用户发言：首轮谈主题，之后以闲聊/追问为主。"""
        self.calls += 1
        rng = random.Random(self.seed + day * 100003 + turn_index * 7)
        anchor = _anchor(history)
        if turn_index > 0 and anchor and turn_index % 3 == 2:
            template = FOLLOW_UP_TEMPLATES[turn_index % len(FOLLOW_UP_TEMPLATES)]
            return template.format(anchor=anchor)
        if turn_index % 4 == 0 and topic is not None:
            return str(persona.chat_message(topic, day))
        return str(persona.chit_chat(rng))


class LLMUserAgent:
    """模型化用户：每轮调用一次外部模型生成发言。

    Args:
        generate: ``prompt -> 文本`` 的生成器（生产用
            :func:`build_llm_generator`，测试注入脚本替身）。
        fallback: 生成失败/空输出时的脚本降级实现。
    """

    name = USER_AGENT_LLM

    def __init__(self, generate: Callable[[str], str], fallback: Optional[Any] = None) -> None:
        self.generate = generate
        self.fallback = fallback if fallback is not None else ScriptedUserAgent()
        self.calls = 0  # 已生成的用户发言数
        self.llm_calls = 0  # 真实模型调用次数（预算闸门与面板口径）
        self.failures = 0  # 生成失败/空输出后回落到脚本的次数
        self.last_error = ""

    def next_message(
        self,
        persona: Any,
        day: int,
        turn_index: int,
        topic: Any,
        history: Optional[List[Dict[str, str]]] = None,
    ) -> str:
        """先问模型；模型异常或输出为空时降级到脚本实现。"""
        self.calls += 1
        self.llm_calls += 1
        prompt = _build_prompt(day, turn_index, topic, history)
        try:
            text = _clean(self.generate(prompt))
        except Exception as exc:  # 用户 agent 失败不得中断长跑
            self.last_error = f"{type(exc).__name__}: {exc}"
            text = ""
        if text:
            return text
        self.failures += 1
        return str(
            self.fallback.next_message(persona, day, turn_index, topic, history) or ""
        )


class HybridUserAgent:
    """混合用户：每 ``every`` 轮用模型生成一次，其余走脚本。"""

    name = USER_AGENT_HYBRID

    def __init__(self, llm: Any, scripted: Optional[Any] = None, every: int = 10) -> None:
        self.llm = llm
        self.scripted = scripted if scripted is not None else ScriptedUserAgent()
        self.every = max(1, int(every))

    @property
    def calls(self) -> int:
        """用户 agent 自身消耗的 LLM 调用次数（脚本部分不计）。"""
        return int(getattr(self.llm, "calls", 0) or 0)

    @property
    def llm_calls(self) -> int:
        """真实模型调用次数（与 ``calls`` 同源，单独暴露以统一口径）。"""
        return int(getattr(self.llm, "llm_calls", 0) or 0)

    @property
    def failures(self) -> int:
        """模型生成失败并回落脚本的次数。"""
        return int(getattr(self.llm, "failures", 0) or 0)

    def next_message(
        self,
        persona: Any,
        day: int,
        turn_index: int,
        topic: Any,
        history: Optional[List[Dict[str, str]]] = None,
    ) -> str:
        """按「每 every 轮一次模型」分流，其余轮次走脚本。"""
        if (turn_index + 1) % self.every == 0:
            return str(
                self.llm.next_message(persona, day, turn_index, topic, history) or ""
            )
        return str(
            self.scripted.next_message(persona, day, turn_index, topic, history) or ""
        )


# --------------------------------------------------------------------------- #
# 工厂
# --------------------------------------------------------------------------- #


def build_llm_generator(config: Any) -> Callable[[str], str]:
    """基于配置构造 OpenAI 兼容生成器（``<llm_base_url>/v1/chat/completions``）。

    与 ``RealClient`` 同一口径：``trust_env=False``（不走系统代理）+
    复用系统证书上下文（避免每次加载 certifi 的秒级停顿）。
    """
    base_url = str(getattr(config, "llm_base_url", "") or "").rstrip("/")
    model = str(getattr(config, "llm_model", "") or "")
    timeout_s = float(getattr(config, "request_timeout_s", 60.0) or 60.0)

    def generate(prompt: str) -> str:
        import httpx

        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.9,
            "max_tokens": 120,
        }
        with httpx.Client(
            base_url=base_url,
            timeout=timeout_s,
            trust_env=False,
            verify=_SSL_CONTEXT,
        ) as http:
            resp = http.post("/v1/chat/completions", json=payload)
            resp.raise_for_status()
            data = resp.json() or {}
        choices = data.get("choices") if isinstance(data, dict) else None
        if not isinstance(choices, list) or not choices:
            return ""
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        if not isinstance(message, dict):
            return ""
        return str(message.get("content") or "")

    return generate


def build_user_agent(
    config: Any, generate: Optional[Callable[[str], str]] = None
) -> Any:
    """按 ``config.user_agent`` 构造用户 agent（未知取值回落脚本实现）。

    Args:
        config: ``RealSimConfig``（读取 ``user_agent`` / ``hybrid_every`` / ``seed``）。
        generate: 测试注入的生成器；为 ``None`` 时按配置构造真实 LLM 生成器。

    Returns:
        ``ScriptedUserAgent`` / ``LLMUserAgent`` / ``HybridUserAgent`` 之一。
    """
    kind = str(getattr(config, "user_agent", USER_AGENT_SCRIPTED) or "").strip().lower()
    seed = int(getattr(config, "seed", 0) or 0)
    scripted = ScriptedUserAgent(seed)
    if kind not in VALID_USER_AGENTS or kind == USER_AGENT_SCRIPTED:
        return scripted

    generator = generate if generate is not None else build_llm_generator(config)
    llm = LLMUserAgent(generator, scripted)
    if kind == USER_AGENT_LLM:
        return llm
    every = max(1, int(getattr(config, "hybrid_every", 10) or 10))
    return HybridUserAgent(llm, scripted, every)
