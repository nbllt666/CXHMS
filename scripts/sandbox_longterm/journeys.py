"""场景旅程：以真实前端的调用形态驱动后端路由。

分层：
    - ``probe_get_routes``  全 GET 路由自动探测（功能可用性矩阵）
    - ``morning / noon / evening``  一天三段真实用户行为
    - ``weekly_maintenance``  周维护（备份、归档、统计、工具调用）
    - ``parameter_matrix``  参数边界与非法输入

所有调用都经 ``LatencyRecorder`` 记录耗时与状态码；对「模拟模式下必然降级」的
路由（acp / cxfc / mcp / distillation / service）单独归类，避免误判为缺陷。
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from scripts.sandbox_longterm.latency import LatencyRecorder
from scripts.sandbox_longterm.persona import Persona, TOPICS, Topic

# 模拟模式下没有真实实现的子系统（装配为 None）→ 预期降级
DEGRADED_PREFIXES = (
    "/api/acp",
    "/api/cxfc",
    "/api/tools/mcp",
    "/api/v1/distillation",
    "/api/service",
)

# 会改动真实 data/ 或触发进程级副作用的探测排除项（GET 探测本身是只读的，故默认不排除）
PROBE_EXCLUDED_PREFIXES: Tuple[str, ...] = ()


def _record(
    client,
    rec: LatencyRecorder,
    op: str,
    method: str,
    path: str,
    category: str = "general",
    day: int = 0,
    json_body: Any = None,
    params: Optional[Dict[str, Any]] = None,
    data: Optional[Dict[str, Any]] = None,
    files: Optional[Dict[str, Any]] = None,
    ok_codes: Sequence[int] = (),
):
    """发起一次调用并登记延迟；``ok`` 口径：默认 2xx，或显式声明的状态码。"""
    with rec.measure(op, method, path, category, day) as record:
        try:
            resp = client.request(
                method, path, json=json_body, params=params, data=data, files=files
            )
        except Exception as exc:  # 网络层/序列化层异常
            record["detail"] = f"{type(exc).__name__}: {exc}"
            record["status"] = -1
            raise
        status = resp.status_code
        record["status"] = status
        record["ok"] = (200 <= status < 300) or status in ok_codes
        if not record["ok"]:
            record["detail"] = resp.text[:300]
        return resp


# --------------------------------------------------------------------------- #
# 1. 全 GET 路由探测
# --------------------------------------------------------------------------- #


def probe_get_routes(
    client,
    app,
    rec: LatencyRecorder,
    day: int = 0,
    excluded_prefixes: Sequence[str] = PROBE_EXCLUDED_PREFIXES,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """探测所有「无路径参数」的 GET 路由，返回 (结果列表, 跳过的路径)。"""
    tested: List[Dict[str, Any]] = []
    skipped: List[str] = []
    for route in app.routes:
        path = getattr(route, "path", "")
        methods = getattr(route, "methods", set()) or set()
        if "GET" not in methods or not path.startswith("/api"):
            continue
        if "{" in path or any(path.startswith(p) for p in excluded_prefixes):
            skipped.append(path)
            continue
        try:
            resp = _record(client, rec, f"probe:{path}", "GET", path, "feature_probe", day)
            status = resp.status_code
        except Exception:
            status = -1
        degraded = any(path.startswith(p) for p in DEGRADED_PREFIXES)
        if status == 422:
            category = "needs-params"  # 缺少必填查询参数，属正常校验
        elif degraded or status in (401, 403, 503):
            category = "degraded-by-design"
        elif 200 <= status < 300:
            category = "ok"
        else:
            category = "unexpected"
        tested.append({"path": path, "status": status, "class": category})
    return tested, skipped


# --------------------------------------------------------------------------- #
# 2. 每日行为
# --------------------------------------------------------------------------- #


def write_memory(
    client,
    rec: LatencyRecorder,
    content: str,
    tags: List[str],
    importance: int,
    day: int,
    topic: Optional[str] = None,
    agent_id: str = "default",
) -> Optional[int]:
    resp = _record(
        client,
        rec,
        "memory.write",
        "POST",
        "/api/memories",
        "memory_write",
        day,
        json_body={
            "content": content,
            "type": "long_term",
            "importance": importance,
            "tags": tags,
            "agent_id": agent_id,
            "metadata": {"topic": topic, "day": day},
        },
    )
    if resp.status_code != 200:
        return None
    payload = resp.json()
    return payload.get("memory_id") or payload.get("id")


def chat_once(client, rec: LatencyRecorder, message: str, day: int) -> str:
    resp = _record(
        client,
        rec,
        "chat.sync",
        "POST",
        "/api/chat",
        "chat",
        day,
        json_body={"message": message, "agent_id": "default", "stream": False},
    )
    if resp.status_code != 200:
        return ""
    return resp.json().get("response", "")


def chat_stream(client, rec: LatencyRecorder, message: str, day: int) -> Dict[str, Any]:
    """流式聊天：消费 SSE 并统计事件数/内容长度（延迟含全部 chunk 间隔）。"""
    started = time.perf_counter()
    status = 0
    events = 0
    content_parts: List[str] = []
    ok = False
    detail = ""
    try:
        with client.stream(
            "POST", "/api/chat/stream", json={"message": message, "agent_id": "default"}
        ) as resp:
            status = resp.status_code
            for raw in resp.iter_lines():
                line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
                if not line or not line.startswith("data: "):
                    continue
                events += 1
                try:
                    event = json.loads(line[len("data: "):])
                except json.JSONDecodeError:
                    continue
                if event.get("type") == "content":
                    content_parts.append(event.get("content") or "")
            ok = status == 200 and events > 0
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}"
    finally:
        rec.add(
            "chat.stream",
            "POST",
            "/api/chat/stream",
            status,
            (time.perf_counter() - started) * 1000.0,
            ok,
            "chat_stream",
            day,
            detail or f"events={events}",
        )
    return {"events": events, "content": "".join(content_parts), "status": status}


def search_memory(client, rec: LatencyRecorder, query: str, day: int, limit: int = 5) -> List[Dict]:
    resp = _record(
        client,
        rec,
        "memory.search",
        "POST",
        "/api/memories/search",
        "memory_search",
        day,
        json_body={"query": query, "limit": limit},
    )
    if resp.status_code != 200:
        return []
    return resp.json().get("memories", [])


def semantic_search(client, rec: LatencyRecorder, query: str, day: int, limit: int = 5) -> List[Dict]:
    resp = _record(
        client,
        rec,
        "memory.semantic",
        "POST",
        "/api/memories/semantic-search",
        "memory_search",
        day,
        json_body={"query": query, "limit": limit, "threshold": 0.0},
    )
    if resp.status_code != 200:
        return []
    return resp.json().get("results", [])


def search_3d(
    client,
    rec: LatencyRecorder,
    day: int,
    query: Optional[str] = None,
    limit: int = 5,
    weights: Sequence[float] = (0.35, 0.25, 0.4),
) -> List[Dict]:
    params: Dict[str, Any] = {"limit": limit, "weights": list(weights)}
    if query:
        params["query"] = query
    resp = _record(
        client,
        rec,
        "memory.3d",
        "POST",
        "/api/memories/3d",
        "memory_search",
        day,
        params=params,
    )
    if resp.status_code != 200:
        return []
    return resp.json().get("memories", [])


def fast_daily(
    persona: Persona,
    client,
    rec: LatencyRecorder,
    day: int,
    truth: List[Dict[str, Any]],
    agents: int = 1,
    rotation: Optional[int] = None,
) -> None:
    """高速模式：每天只保留「写两条记忆 + 检索一次」的核心链路。

    用于跨越数十年的规模/衰减测试（逐日跑完整日程在 365 天量级就会超过 10 分钟）。
    ``rotation`` 用于主题轮换：``day`` 按 stride 跳跃时，用轮次序号轮换主题，
    避免主题选择与 stride 共振、只覆盖少数主题。
    """
    rotation = day if rotation is None else rotation
    segment = persona.daily_plan(rotation)[0]
    topic = segment.topics[day % max(len(segment.topics), 1)]
    contents = [persona.memory_text(topic, day, day % 4)]
    if day % 2 == 1:
        contents.append(f"第{day}天随手记：{persona.noise_text(__import__('random').Random(persona.seed + day))}")
    for content in contents:
        memory_id = write_memory(
            client, rec, content, topic.tags, topic.importance, day, topic.key, "default"
        )
        if memory_id:
            truth.append(
                {
                    "id": memory_id,
                    "topic": topic.key,
                    "importance": topic.importance,
                    "day": day,
                    "agent": "default",
                    "content": content,
                }
            )
    if agents > 1:
        write_memory(
            client,
            rec,
            contents[0],
            topic.tags,
            topic.importance,
            day,
            topic.key,
            f"agent_{day % (agents - 1) + 1}",
        )
    search_memory(client, rec, topic.key, day)


def morning_activity(
    persona: Persona,
    client,
    rec: LatencyRecorder,
    day: int,
    truth: List[Dict[str, Any]],
    agents: int = 1,
) -> None:
    segment = persona.daily_plan(day)[0]
    # 默认 agent 每天都写（检索指标以它为基准）；多 agent 场景额外复制一份到轮换 agent，
    # 避免「agent 轮换周期」与「主题轮换周期」共振导致默认 agent 只覆盖少数主题
    extra_agent = f"agent_{day % (agents - 1) + 1}" if agents > 1 else None
    for topic in segment.topics:
        for variant in range(segment.memory_count):
            content = persona.memory_text(topic, day, variant)
            memory_id = write_memory(
                client, rec, content, topic.tags, topic.importance, day, topic.key, "default"
            )
            if memory_id:
                truth.append(
                    {
                        "id": memory_id,
                        "topic": topic.key,
                        "importance": topic.importance,
                        "day": day,
                        "agent": "default",
                        "content": content,
                    }
                )
            if extra_agent:
                write_memory(
                    client, rec, content, topic.tags, topic.importance, day, topic.key, extra_agent
                )
        chat_once(client, rec, persona.chat_message(topic, day), day)
        search_memory(client, rec, topic.key, day)


def _pick_alive_memory(
    client, rec: LatencyRecorder, day: int, truth: List[Dict[str, Any]], probes: int = 3
) -> Optional[int]:
    """挑一条仍存活的记忆：先按空查询取最新列表，失败再回退到逐个探测。

    去重线程会在写入后异步删除近似重复项，直接使用刚写入的 id 会大量 404。
    """
    try:
        items = search_memory(client, rec, "", day, limit=5)
        for item in items:
            if isinstance(item.get("id"), int):
                return item["id"]
    except Exception:
        pass
    for item in reversed(truth[-probes:]):
        resp = _record(
            client, rec, "memory.get", "GET", f"/api/memories/{item['id']}", "memory_crud", day
        )
        if resp.status_code == 200:
            return item["id"]
    return None


def noon_activity(
    persona: Persona, client, rec: LatencyRecorder, day: int, truth: List[Dict[str, Any]]
) -> None:
    segment = persona.daily_plan(day)[1]
    for topic in segment.topics:
        semantic_search(client, rec, topic.query, day)
        search_3d(client, rec, day, query=topic.query)

    # 记忆读取 / 更新 / 召回（再激活）
    target = _pick_alive_memory(client, rec, day, truth)
    if target:
        _record(
            client,
            rec,
            "memory.update",
            "PUT",
            f"/api/memories/{target}",
            "memory_crud",
            day,
            json_body={"importance": 4},
        )
        _record(
            client,
            rec,
            "memory.recall",
            "POST",
            f"/api/memories/recall/{target}",
            "memory_crud",
            day,
            params={"emotion_intensity": 0.5},
        )

    # 知识库写入 + 检索
    topic = segment.topics[0]
    _record(
        client,
        rec,
        "knowledge.write",
        "POST",
        "/api/knowledge/entries",
        "knowledge",
        day,
        json_body={
            "agent_id": "default",
            "title": f"{topic.key}-经验-第{day}天",
            "content": f"关于{topic.key}的经验：{topic.text}",
            "tags": topic.tags,
            "importance": topic.importance,
        },
    )
    _record(
        client,
        rec,
        "knowledge.search",
        "POST",
        "/api/knowledge/search",
        "knowledge",
        day,
        json_body={"query": topic.query, "top_k": 5},
    )


def evening_activity(
    persona: Persona, client, rec: LatencyRecorder, day: int, truth: List[Dict[str, Any]]
) -> None:
    import random

    rng = random.Random(persona.seed + day * 31)
    segment = persona.daily_plan(day)[2]

    # 多轮流式对话（同一 agent 会话，触发上下文累积）
    for index in range(segment.chat_turns):
        message = (
            persona.chat_message(segment.topics[index % len(segment.topics)], day)
            if index % 2 == 0
            else persona.chit_chat(rng)
        )
        chat_stream(client, rec, message, day)

    # 上下文摘要（记录/日记）
    _record(
        client,
        rec,
        "context.summary",
        "POST",
        "/api/context/summary",
        "context",
        day,
        params={"session_id": "agent-default", "max_points": 5, "save_as_memory": True},
    )
    _record(
        client,
        rec,
        "context.messages",
        "GET",
        "/api/context/messages/agent-default",
        "context",
        day,
        params={"limit": 100},
    )
    _record(client, rec, "memory.diary", "GET", "/api/memories/diary", "context", day)

    # 批量写入 + 标签 + 归档
    batch = [
        {
            "content": f"第{day}天晚上随手记：{persona.noise_text(rng)}",
            "importance": 2,
            "tags": ["随手记"],
            "agent_id": "default",
        }
    ]
    _record(
        client,
        rec,
        "memory.batch_write",
        "POST",
        "/api/memories/batch/write",
        "memory_batch",
        day,
        json_body=batch,
    )
    if len(truth) >= 3:
        ids = [item["id"] for item in truth[-3:]]
        _record(
            client,
            rec,
            "memory.batch_tags",
            "POST",
            "/api/memories/batch/tags",
            "memory_batch",
            day,
            json_body={"ids": ids, "tags": ["长期跟踪"], "operation": "add"},
        )
    # 归档：每周一次（真实用户不会天天归档），并把真值标记为已归档
    if truth and day % 7 == 0:
        archive_target = _pick_alive_memory(client, rec, day, truth)
        if archive_target:
            resp = _record(
                client,
                rec,
                "archive.memory",
                "POST",
                "/api/archive/memory",
                "archive",
                day,
                json_body={"memory_id": archive_target, "target_level": 1, "compress": True},
            )
            if resp.status_code == 200:
                for item in truth:
                    if item["id"] == archive_target:
                        item["archived"] = True

    # 知识图谱：建点、建边、遍历、算法
    # 注：模拟模式的 InMemoryGraphDatabase 未实现 nodes/edges/traversal 属性，
    # 此处容忍失败并记录，避免阻断当日其余行为。
    node_payloads = []
    for topic in segment.topics[:2]:
        try:
            resp = _record(
                client,
                rec,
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
            if resp.status_code in (200, 201):
                node_payloads.append(resp.json())
        except Exception:
            break
    if len(node_payloads) >= 2:
        source = node_payloads[0].get("id")
        target = node_payloads[1].get("id")
        if source and target:
            try:
                _record(
                    client,
                    rec,
                    "graph.edge",
                    "POST",
                    "/api/graph/edges",
                    "graph",
                    day,
                    json_body={
                        "source_id": str(source),
                        "target_id": str(target),
                        "relation_type": "related_to",
                        "properties": {"weight": 0.6},
                    },
                    ok_codes=(200, 201),
                )
                _record(
                    client,
                    rec,
                    "graph.bfs",
                    "POST",
                    "/api/graph/traverse/bfs",
                    "graph",
                    day,
                    json_body={"start_id": str(source), "max_depth": 3},
                )
            except Exception:
                pass
    try:
        _record(
            client,
            rec,
            "graph.semantic",
            "POST",
            "/api/graph/semantic/search",
            "graph",
            day,
            json_body={"query": segment.topics[0].query, "limit": 5},
        )
    except Exception:
        pass

    # 文档通道（AnythingLLM 兼容层）
    try:
        _record(
            client,
            rec,
            "document.raw_text",
            "POST",
            "/api/v1/document/raw-text",
            "document",
            day,
            json_body={
                "textContent": f"第{day}天的读书笔记：{segment.topics[0].text}",
                "metadata": {"day": day, "source": "sandbox"},
            },
            ok_codes=(200, 201),
        )
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# 3. 周维护
# --------------------------------------------------------------------------- #


def weekly_maintenance(
    client, rec: LatencyRecorder, day: int, truth: List[Dict[str, Any]]
) -> Optional[str]:
    """备份创建 → 统计 → 删除（不残留）。返回 backup_id。"""
    backup_id = None
    resp = _record(
        client,
        rec,
        "backup.create",
        "POST",
        "/api/backups",
        "backup",
        day,
        json_body={"backup_type": "full", "description": f"sandbox day {day}"},
    )
    if resp.status_code in (200, 201):
        backup_id = resp.json().get("id")
    _record(client, rec, "backup.stats", "GET", "/api/backups/stats", "backup", day)
    if backup_id:
        _record(
            client,
            rec,
            "backup.delete",
            "DELETE",
            f"/api/backups/{backup_id}",
            "backup",
            day,
        )

    _record(
        client,
        rec,
        "archive.auto_process",
        "POST",
        "/api/archive/auto-process",
        "archive",
        day,
        # 自动合并会按相似度硬删除记忆；沙盒只验证「归档流程可用」，不触发语义合并
        params={"min_age_days": 365, "target_level": 1, "auto_merge": False},
    )
    _record(
        client,
        rec,
        "archive.duplicates",
        "GET",
        "/api/archive/duplicates",
        "archive",
        day,
    )
    _record(
        client,
        rec,
        "vector.sync",
        "POST",
        "/api/vector/sync",
        "vector",
        day,
        json_body={},
    )
    _record(client, rec, "stats.memory", "GET", "/api/memories/stats", "stats", day)
    _record(client, rec, "stats.global", "GET", "/api/stats", "stats", day)
    _record(client, rec, "admin.health", "GET", "/api/admin/health", "stats", day)
    _record(client, rec, "admin.dashboard", "GET", "/api/admin/dashboard", "stats", day)

    # 工具调用（内置 calculator）
    _record(
        client,
        rec,
        "tools.call",
        "POST",
        "/api/tools/call",
        "tools",
        day,
        json_body={"name": "calculator", "arguments": {"expression": "2 + 2"}},
    )
    _record(client, rec, "tools.list", "GET", "/api/tools", "tools", day)

    # 记忆管理 Agent / 摘要 Agent 流式对话
    for op, path in (
        ("memory_agent.chat", "/api/memory-agent/chat/stream"),
        ("summary_agent.chat", "/api/summary-agent/chat/stream"),
    ):
        started = time.perf_counter()
        status = 0
        events = 0
        ok = False
        try:
            with client.stream(
                "POST", path, json={"message": "帮我整理一下这周的记录，重点保留长期有用的信息。"}
            ) as resp:
                status = resp.status_code
                for raw in resp.iter_lines():
                    line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
                    if line and line.startswith("data: "):
                        events += 1
                ok = status == 200 and events > 0
        except Exception:
            ok = False
        finally:
            rec.add(
                op,
                "POST",
                path,
                status,
                (time.perf_counter() - started) * 1000.0,
                ok,
                "agent_chat",
                day,
                f"events={events}",
            )

    # WebSocket 心跳（实时通道）
    started = time.perf_counter()
    status = 0
    ok = False
    detail = ""
    try:
        with client.websocket_connect("/ws/default") as socket:
            socket.receive_json()  # {"type": "connected", ...}
            socket.send_json({"type": "ping"})
            message = socket.receive_json()
            status = 200
            ok = isinstance(message, dict) and message.get("type") == "pong"
            detail = str(message)[:80]
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}"
    finally:
        rec.add(
            "ws.ping",
            "WS",
            "/ws/default",
            status,
            (time.perf_counter() - started) * 1000.0,
            ok,
            "websocket",
            day,
            detail,
        )
    return backup_id


# --------------------------------------------------------------------------- #
# 4. 参数边界矩阵
# --------------------------------------------------------------------------- #


def parameter_matrix(client, rec: LatencyRecorder, day: int) -> List[Dict[str, Any]]:
    """覆盖参数边界 / 非法输入 / 语义约束，返回 [(用例名, 状态码, 期望)]。"""
    cases: List[Tuple[str, str, Dict[str, Any], Tuple[int, ...], str]] = [
        # (名称, 方法+路径, kwargs, 可接受状态码, 期望说明)
        ("3d_weights_len_2", "3d", {"params": {"limit": 5, "weights": [0.5, 0.5]}}, (400,), "权重必须 3 个"),
        ("3d_weights_len_4", "3d", {"params": {"limit": 5, "weights": [0.4, 0.3, 0.3, 0.1]}}, (400,), "权重必须 3 个"),
        ("3d_weights_in_query", "3d", {"params": {"limit": 5, "weights": [0.5, 0.25, 0.25]}}, (200,), "query 传 weights 生效"),
        ("3d_limit_zero", "3d", {"params": {"limit": 0}}, (200,), "夹取到 1"),
        ("3d_limit_negative", "3d", {"params": {"limit": -5}}, (200,), "负数 limit 夹取"),
        ("3d_weights_negative", "3d", {"params": {"limit": 5, "weights": [-0.5, 0.5, 1.0]}}, (200,), "负权重需夹取"),
        ("search_limit_huge", "search", {"json_body": {"query": "团子", "limit": 100000}}, (200,), "limit 夹到 100"),
        ("search_limit_zero", "search", {"json_body": {"query": "团子", "limit": 0}}, (200,), "limit=0 夹到 1"),
        ("search_empty_query", "search", {"json_body": {"query": "", "limit": 5}}, (200,), "空查询"),
        ("search_pagination", "search", {"json_body": {"query": "", "limit": 5, "offset": 2}}, (200,), "分页"),
        ("memory_bad_id", "memory_id", {"params": {}}, (404, 422), "非法 id"),
        ("memory_write_empty", "write", {"json_body": {"content": ""}}, (422,), "空内容应拒绝"),
        ("memory_write_blank", "write", {"json_body": {"content": "   "}}, (422,), "空白内容应拒绝"),
        ("memory_write_bad_importance", "write", {"json_body": {"content": "测试重要性越界", "importance": 99}}, (422,), "importance 越界应拒绝"),
        ("memory_write_min_importance", "write", {"json_body": {"content": "重要性下界测试", "importance": 1}}, (200,), "importance=1 合法"),
        ("permanent_empty", "permanent", {"json_body": {"content": ""}}, (422,), "永久记忆空内容应拒绝"),
        ("semantic_threshold_high", "semantic", {"json_body": {"query": "团子", "limit": 5, "threshold": 1.5}}, (200,), "阈值 > 1"),
        ("knowledge_topk_huge", "knowledge", {"json_body": {"query": "团子", "top_k": 999}}, (200,), "top_k 上界"),
        ("knowledge_topk_zero", "knowledge", {"json_body": {"query": "团子", "top_k": 0}}, (200,), "top_k=0"),
        ("knowledge_empty_query", "knowledge", {"json_body": {"query": ""}}, (422,), "空查询应拒绝"),
        ("graph_bad_start", "graph_bfs", {"json_body": {"start_id": "not-exist", "max_depth": 3}}, (200, 404), "不存在起点"),
        ("backup_bad_type", "backup", {"json_body": {"backup_type": "unknown"}}, (200, 422), "未知备份类型"),
        ("archive_bad_level", "archive", {"json_body": {"memory_id": 1, "target_level": 99}}, (200, 400, 404, 422), "归档层级越界"),
        ("archive_missing_memory", "archive", {"json_body": {"memory_id": 999999, "target_level": 1}}, (200, 404), "不存在记忆"),
    ]

    paths = {
        "3d": ("POST", "/api/memories/3d"),
        "search": ("POST", "/api/memories/search"),
        "memory_id": ("GET", "/api/memories/not-an-int"),
        "write": ("POST", "/api/memories"),
        "permanent": ("POST", "/api/memories/permanent"),
        "semantic": ("POST", "/api/memories/semantic-search"),
        "knowledge": ("POST", "/api/knowledge/search"),
        "graph_bfs": ("POST", "/api/graph/traverse/bfs"),
        "backup": ("POST", "/api/backups"),
        "archive": ("POST", "/api/archive/memory"),
    }

    results: List[Dict[str, Any]] = []
    for name, key, kwargs, acceptable, note in cases:
        method, path = paths[key]
        try:
            resp = _record(
                client, rec, f"param:{name}", method, path, "parameter", day,
                ok_codes=acceptable, **kwargs
            )
            status = resp.status_code
        except Exception:
            status = -1
        results.append(
            {
                "case": name,
                "method": method,
                "path": path,
                "status": status,
                "acceptable": list(acceptable),
                "as_expected": status in acceptable,
                "note": note,
            }
        )
    return results
