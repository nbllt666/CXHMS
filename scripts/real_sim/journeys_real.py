"""真实服务长跑的三段日程 + 周维护旅程。

与 ``scripts/sandbox_longterm/journeys.py`` 的关系：
    - 人类行为形态、接口路径、载荷字段完全对齐（保证两次跑批的指标可比）；
    - 差别在于：本文件只经 :class:`~scripts.real_sim.client.RealClient` 走 HTTP/SSE/WS，
      不持有 FastAPI app、不注入假服务；
    - 单步失败只登记不中断：``RealClient.request`` 不外抛网络异常，本文件再用
      :func:`_safe` 兜住序列化/取值异常，保证一段日程不因一次 4xx/5xx 整体废弃。

真值（``truth``）：
    ``morning`` 每写入成功一条记忆就追加
    ``{id, topic, importance, day, agent, content}``，
    供后续召回率/衰减审计按 topic 关键词比对。
    记忆文本一律带主题关键词（``Persona.memory_text`` 已内置 ``Topic.key``），
    与 persona 的真值口径一致。
"""

from __future__ import annotations

import random
from typing import Any, Callable, Dict, List, Optional, Sequence

from scripts.real_sim.client import RealClient
from scripts.real_sim.state import RunStopped
from scripts.sandbox_longterm.latency import percentile
from scripts.sandbox_longterm.persona import TOPICS, Persona

DEFAULT_AGENT = "default"
WEIGHTS_3D = (0.35, 0.25, 0.4)
# 早/午/晚三段的对话轮次分配权重（每日轮次由 --turns-per-day 决定）
SEGMENT_TURN_WEIGHTS = (0.2, 0.2, 0.6)


# --------------------------------------------------------------------------- #
# 轮次分配
# --------------------------------------------------------------------------- #


def split_turns(
    turns_per_day: int, weights: Sequence[float] = SEGMENT_TURN_WEIGHTS
) -> List[int]:
    """把每日轮次按权重分到早/午/晚，用最大余数法保证总和精确等于输入。

    Args:
        turns_per_day: 每日对话轮次（>=0）。
        weights: 三段权重（默认 20% / 20% / 60%）。

    Returns:
        长度为 3 的整数列表，元素之和等于 ``turns_per_day``。

    Raises:
        ValueError: 权重列表为空或总和为 0。
    """
    total = max(0, int(turns_per_day))
    count = len(weights)
    if count == 0:
        raise ValueError("weights 不能为空")
    weight_sum = float(sum(weights))
    if weight_sum <= 0:
        raise ValueError("weights 之和必须 > 0")

    raw = [total * float(weight) / weight_sum for weight in weights]
    result = [int(value) for value in raw]
    remainder = total - sum(result)
    # 余数按小数部分从大到小分配（并列时保持早→午→晚的稳定顺序）
    order = sorted(range(count), key=lambda index: (-(raw[index] - result[index]), index))
    for index in order[:remainder]:
        result[index] += 1
    return result


def turns_per_day_of(config: Any) -> int:
    """从配置读取每日轮次（缺省 3，与历史口径一致）。"""
    try:
        value = int(getattr(config, "turns_per_day", 3) or 3)
    except (TypeError, ValueError):
        value = 3
    return max(0, value)


def _converse(
    client: RealClient,
    persona: Persona,
    day: int,
    turns: int,
    topics: Sequence[Any],
    user_agent: Optional[Any] = None,
    history: Optional[List[Dict[str, str]]] = None,
    stream: bool = False,
    on_turn: Optional[Callable[[], str]] = None,
) -> int:
    """在同一 session 内连续对话 ``turns`` 轮，返回实际发起的轮次数。

    用户发言优先由 ``user_agent`` 生成（``scripted`` / ``llm`` / ``hybrid``），
    未注入时回落到 ``Persona`` 模板（与旧口径一致）。助手回复追加进 ``history``，
    供下一轮追问引用，形成连续追问而非彼此无关的孤立提问。

    Args:
        client: 真实调用器。
        persona: 人格模板（用户发言兜底生成）。
        day: 模拟日。
        turns: 本段轮次数。
        topics: 本段主题列表。
        user_agent: 用户侧 agent（可为 ``None``）。
        history: 当日会话历史（就地追加 user/assistant 两条）。
        stream: ``True`` 走 ``stream_chat``，否则走同步 ``chat``。
        on_turn: 每轮开始前的控制面回调；返回 ``stop`` 时抛
            :class:`RunStopped` 让编排层优雅收尾。

    Returns:
        实际发起的轮次数。

    Raises:
        RunStopped: 控制面要求停止。
    """
    done = 0
    for index in range(max(0, int(turns))):
        if on_turn is not None:
            reason = str(on_turn() or "")
            if reason == "stop":
                raise RunStopped("控制面要求停止")
        topic = topics[index % len(topics)] if topics else None
        message = _user_message(user_agent, persona, day, index, topic, history)
        if history is not None:
            history.append({"role": "user", "text": message})
        if stream:
            result = _safe(client.stream_chat, message, DEFAULT_AGENT, day)
            reply = str((result or {}).get("content") or "") if isinstance(result, dict) else ""
        else:
            reply = str(_safe(client.chat, message, DEFAULT_AGENT, day) or "")
        if history is not None and reply:
            history.append({"role": "assistant", "text": reply})
        done += 1
    return done


def _user_message(
    user_agent: Optional[Any],
    persona: Persona,
    day: int,
    turn_index: int,
    topic: Any,
    history: Optional[List[Dict[str, str]]],
) -> str:
    """生成一条用户发言：agent 优先，异常/空串回落到 Persona 模板。"""
    if user_agent is not None:
        try:
            text = str(
                user_agent.next_message(persona, day, turn_index, topic, history) or ""
            ).strip()
        except Exception:
            text = ""
        if text:
            return text
    if topic is not None:
        return str(persona.chat_message(topic, day))
    return str(persona.chit_chat(random.Random(persona.seed + day * 31 + turn_index)))


# --------------------------------------------------------------------------- #
# 内部工具
# --------------------------------------------------------------------------- #


def _safe(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """执行单步；异常只吞掉不中断整段日程（失败已由 client 记录）。"""
    try:
        return func(*args, **kwargs)
    except Exception:
        return None


def _json(resp: Any) -> Dict[str, Any]:
    """安全取 JSON 字典（响应缺失/非 JSON 时返回空字典）。"""
    if resp is None:
        return {}
    try:
        payload = resp.json()
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def _topics(segment: Any, day: int, count: int = 2) -> List[Any]:
    """取该时段的主题；不足时用 TOPICS 轮换补齐，保证每天都带真值关键词。"""
    picked = list(getattr(segment, "topics", []) or [])
    if picked:
        return picked
    start = (day * 3) % len(TOPICS)
    return [TOPICS[(start + index) % len(TOPICS)] for index in range(count)]


def _journey_stats(client: RealClient, start: int) -> Dict[str, Any]:
    """本段日程的调用画像：步数、失败分类、p50/p95 延迟。"""
    window = client.records[start:]
    values = sorted(record.latency_ms for record in window)
    failed = [record for record in window if not record.ok]
    kinds = sorted({record.error_kind or "unknown" for record in failed})
    return {
        "steps": len(window),
        "ok": len(window) - len(failed),
        "failed": len(failed),
        "error_kinds": {
            kind: sum(1 for record in failed if (record.error_kind or "unknown") == kind)
            for kind in kinds
        },
        "p50_ms": round(percentile(values, 0.50), 2),
        "p95_ms": round(percentile(values, 0.95), 2),
    }


def _pick_alive(
    client: RealClient, day: int, truth: Sequence[Dict[str, Any]], probes: int = 3
) -> Optional[int]:
    """挑一条仍存活的记忆 id：从真值尾部往前探测。

    去重线程会在写入后异步删除近似重复项，直接用刚写入的 id 会大量 404，
    故只接受 GET 返回 200 的 id。
    """
    for item in reversed(list(truth)[-probes:]):
        memory_id = item.get("id")
        if not memory_id:
            continue
        resp = _safe(
            client.request, "memory.get", "GET", f"/api/memories/{memory_id}", "memory_crud", day
        )
        if resp is not None and resp.status_code == 200:
            return memory_id
    return None


# --------------------------------------------------------------------------- #
# 1. 早间：写入 + 同步对话 + 关键词检索
# --------------------------------------------------------------------------- #


def morning(
    client: RealClient,
    persona: Persona,
    config: Any,
    day: int,
    truth: List[Dict[str, Any]],
    user_agent: Optional[Any] = None,
    history: Optional[List[Dict[str, str]]] = None,
    on_turn: Optional[Callable[[], str]] = None,
) -> Dict[str, Any]:
    """写 1–3 条记忆 → 本段对话轮次（默认 1）→ 1 次关键词检索。"""
    start = len(client.records)
    rng = random.Random(persona.seed + day * 7)
    segment = persona.daily_plan(day)[0]
    topics = _topics(segment, day)
    count = rng.randint(1, 3)
    written = 0
    agent_id = DEFAULT_AGENT

    for index in range(count):
        topic = topics[index % len(topics)]
        content = persona.memory_text(topic, day, index)
        resp = _safe(
            client.request,
            "memory.write",
            "POST",
            "/api/memories",
            "memory_write",
            day,
            json_body={
                "content": content,
                "type": "long_term",
                "importance": topic.importance,
                "tags": topic.tags,
                "agent_id": agent_id,
                "metadata": {"topic": topic.key, "day": day},
            },
        )
        if resp is None or resp.status_code != 200:
            continue
        payload = _json(resp)
        memory_id = payload.get("memory_id") or payload.get("id")
        if not memory_id:
            continue
        truth.append(
            {
                "id": memory_id,
                "topic": topic.key,
                "importance": topic.importance,
                "day": day,
                "agent": agent_id,
                "content": content,
            }
        )
        written += 1

    turns = _converse(
        client,
        persona,
        day,
        split_turns(turns_per_day_of(config))[0],
        topics,
        user_agent=user_agent,
        history=history,
        on_turn=on_turn,
    )
    _safe(
        client.request,
        "memory.search",
        "POST",
        "/api/memories/search",
        "memory_search",
        day,
        json_body={"query": topics[0].key, "limit": 5},
    )

    stats = _journey_stats(client, start)
    stats["written"] = written
    stats["chat_turns"] = turns
    return stats


# --------------------------------------------------------------------------- #
# 2. 午间：语义/3D 检索 + 记忆读取更新召回 + 知识库
# --------------------------------------------------------------------------- #


def noon(
    client: RealClient,
    persona: Persona,
    config: Any,
    day: int,
    truth: List[Dict[str, Any]],
    user_agent: Optional[Any] = None,
    history: Optional[List[Dict[str, str]]] = None,
    on_turn: Optional[Callable[[], str]] = None,
) -> Dict[str, Any]:
    """语义检索 → 3D 检索 → 读取/更新/召回 → 知识库写入 + 检索 → 本段对话轮次。"""
    start = len(client.records)
    segment = persona.daily_plan(day)[1]
    topics = _topics(segment, day)

    for topic in topics:
        _safe(
            client.request,
            "memory.semantic",
            "POST",
            "/api/memories/semantic-search",
            "memory_search",
            day,
            json_body={"query": topic.query, "limit": 5, "threshold": 0.0},
        )
        _safe(
            client.request,
            "memory.3d",
            "POST",
            "/api/memories/3d",
            "memory_search",
            day,
            params={"limit": 5, "weights": list(WEIGHTS_3D), "query": topic.query},
        )

    target = _pick_alive(client, day, truth)
    if target:
        _safe(
            client.request,
            "memory.update",
            "PUT",
            f"/api/memories/{target}",
            "memory_crud",
            day,
            json_body={"importance": 4},
        )
        _safe(
            client.request,
            "memory.recall",
            "POST",
            f"/api/memories/recall/{target}",
            "memory_crud",
            day,
            params={"emotion_intensity": 0.5},
        )

    topic = topics[0]
    _safe(
        client.request,
        "knowledge.write",
        "POST",
        "/api/knowledge/entries",
        "knowledge",
        day,
        json_body={
            "agent_id": DEFAULT_AGENT,
            "title": f"{topic.key}-经验-第{day}天",
            "content": f"关于{topic.key}的经验：{topic.text}",
            "tags": topic.tags,
            "importance": topic.importance,
        },
    )
    _safe(
        client.request,
        "knowledge.search",
        "POST",
        "/api/knowledge/search",
        "knowledge",
        day,
        json_body={"query": topic.query, "top_k": 5},
    )

    turns = _converse(
        client,
        persona,
        day,
        split_turns(turns_per_day_of(config))[1],
        topics,
        user_agent=user_agent,
        history=history,
        on_turn=on_turn,
    )

    stats = _journey_stats(client, start)
    stats["target_id"] = target
    stats["chat_turns"] = turns
    return stats


# --------------------------------------------------------------------------- #
# 3. 晚间：流式对话 + 摘要 + 批量写入/标签 + 归档 + 图谱 + 文档
# --------------------------------------------------------------------------- #


def evening(
    client: RealClient,
    persona: Persona,
    config: Any,
    day: int,
    truth: List[Dict[str, Any]],
    user_agent: Optional[Any] = None,
    history: Optional[List[Dict[str, str]]] = None,
    on_turn: Optional[Callable[[], str]] = None,
) -> Dict[str, Any]:
    """本段对话轮次（默认 2，流式）→ 摘要/批量/归档/图谱/文档（后两者失败不中断）。"""
    start = len(client.records)
    rng = random.Random(persona.seed + day * 31)
    segment = persona.daily_plan(day)[2]
    topics = _topics(segment, day)

    turns = _converse(
        client,
        persona,
        day,
        split_turns(turns_per_day_of(config))[2],
        topics,
        user_agent=user_agent,
        history=history,
        stream=True,
        on_turn=on_turn,
    )

    # 上下文摘要（当日记录/日记）
    _safe(
        client.request,
        "context.summary",
        "POST",
        "/api/context/summary",
        "context",
        day,
        params={"session_id": f"agent-{DEFAULT_AGENT}", "max_points": 5, "save_as_memory": True},
    )

    # 批量写入：一条噪声 + 一条带主题关键词（后者仍是召回真值的一部分）
    batch = [
        {
            "content": f"第{day}天晚上随手记：{persona.noise_text(rng)}",
            "importance": 2,
            "tags": ["随手记"],
            "agent_id": DEFAULT_AGENT,
        },
        {
            "content": persona.memory_text(topics[0], day, 3),
            "importance": topics[0].importance,
            "tags": topics[0].tags,
            "agent_id": DEFAULT_AGENT,
        },
    ]
    _safe(
        client.request,
        "memory.batch_write",
        "POST",
        "/api/memories/batch/write",
        "memory_batch",
        day,
        json_body=batch,
    )
    if len(truth) >= 3:
        _safe(
            client.request,
            "memory.batch_tags",
            "POST",
            "/api/memories/batch/tags",
            "memory_batch",
            day,
            json_body={
                "ids": [item["id"] for item in truth[-3:] if item.get("id")],
                "tags": ["长期跟踪"],
                "operation": "add",
            },
        )

    # 归档：每周一次（真实用户不会天天归档）
    if truth and day % 7 == 0:
        archive_target = _pick_alive(client, day, truth)
        if archive_target:
            resp = _safe(
                client.request,
                "archive.memory",
                "POST",
                "/api/archive/memory",
                "archive",
                day,
                json_body={"memory_id": archive_target, "target_level": 1, "compress": True},
            )
            if resp is not None and resp.status_code == 200:
                for item in truth:
                    if item.get("id") == archive_target:
                        item["archived"] = True

    # 知识图谱：建点 + 建边（失败不中断，图库在部分环境下未实现）
    node_ids: List[str] = []
    for topic in topics[:2]:
        resp = _safe(
            client.request,
            "graph.node",
            "POST",
            "/api/graph/nodes",
            "graph",
            day,
            json_body={
                "type": "topic",
                "properties": {"key": topic.key, "day": day},
                "text_content": topic.text,
            },
            ok_codes=(200, 201),
        )
        if resp is not None and resp.status_code in (200, 201):
            node_id = _json(resp).get("id")
            if node_id:
                node_ids.append(str(node_id))
    if len(node_ids) >= 2:
        _safe(
            client.request,
            "graph.edge",
            "POST",
            "/api/graph/edges",
            "graph",
            day,
            json_body={
                "source_id": node_ids[0],
                "target_id": node_ids[1],
                "relation_type": "related_to",
                "properties": {"weight": 0.6},
            },
            ok_codes=(200, 201),
        )

    # 文档通道（AnythingLLM 兼容层，失败不中断）
    _safe(
        client.request,
        "document.raw_text",
        "POST",
        "/api/v1/document/raw-text",
        "document",
        day,
        json_body={
            "textContent": f"第{day}天的读书笔记：{topics[0].text}",
            "metadata": {"day": day, "source": "real_sim"},
        },
        ok_codes=(200, 201),
    )

    stats = _journey_stats(client, start)
    stats["chat_turns"] = turns
    return stats


# --------------------------------------------------------------------------- #
# 4. 周维护
# --------------------------------------------------------------------------- #


def weekly_maintenance(
    client: RealClient,
    config: Any,
    day: int,
    truth: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """备份创建→删除、归档自动处理、向量同步、统计、工具调用、WS 心跳。"""
    start = len(client.records)
    backup_id: Optional[str] = None

    resp = _safe(
        client.request,
        "backup.create",
        "POST",
        "/api/backups",
        "backup",
        day,
        json_body={"backup_type": "full", "description": f"real_sim day {day}"},
    )
    if resp is not None and resp.status_code in (200, 201):
        created = _json(resp).get("id")
        backup_id = None if created is None else str(created)
    if backup_id:
        _safe(
            client.request, "backup.delete", "DELETE", f"/api/backups/{backup_id}", "backup", day
        )

    # 自动合并会按相似度硬删除记忆；长跑只验证归档流程可用，不触发语义合并
    _safe(
        client.request,
        "archive.auto_process",
        "POST",
        "/api/archive/auto-process",
        "archive",
        day,
        params={"min_age_days": 365, "auto_merge": False},
    )
    _safe(client.request, "vector.sync", "POST", "/api/vector/sync", "vector", day, json_body={})
    _safe(client.request, "stats.memory", "GET", "/api/memories/stats", "stats", day)
    _safe(client.request, "stats.global", "GET", "/api/stats", "stats", day)
    _safe(
        client.request,
        "tools.call",
        "POST",
        "/api/tools/call",
        "tools",
        day,
        json_body={"name": "calculator", "arguments": {"expression": "2 + 2"}},
    )
    _safe(client.ws_ping, DEFAULT_AGENT)

    stats = _journey_stats(client, start)
    stats["backup_id"] = backup_id
    return stats
