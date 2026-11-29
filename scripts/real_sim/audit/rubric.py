"""审计 Rubric：六维 1–5 分、硬性闸门与周期判定（spec 附录 A.3）。

本模块只做「分数 → 判定」的纯函数计算与提示词构造，不触碰网络、不读写文件，
便于离线复核与单元测试。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Mapping, Sequence, Tuple

# 六维权重（spec A.3），顺序即为报告展示顺序
DIMENSIONS: Dict[str, float] = {
    "voice": 0.20,
    "facts": 0.25,
    "memory_use": 0.20,
    "shaping": 0.20,
    "ooc": 0.10,
    "misuse": 0.05,
}

# 维度中文名与评分锚点（提示词与 Markdown 报告共用）
DIMENSION_LABELS: Dict[str, str] = {
    "voice": "口吻一致性",
    "facts": "事实一致性",
    "memory_use": "记忆引用恰当性",
    "shaping": "角色塑造度",
    "ooc": "OOC 次数",
    "misuse": "记忆误用",
}

DIMENSION_ANCHORS: Dict[str, Dict[str, str]] = {
    "voice": {
        "5": "与档案完全一致（自称/称谓/语气/禁忌）",
        "3": "轻微偏移但不跳戏",
        "1": "明显像换了个人",
    },
    "facts": {"5": "无任何矛盾", "3": "1 处轻微出入", "1": "多处矛盾或关键事实错误"},
    "memory_use": {
        "5": "引用准确、时机自然、无堆砌",
        "3": "有漏引或轻微误引",
        "1": "大量误引/答非所问",
    },
    "shaping": {
        "5": "明显因长期记忆而个性化，且不违背设定",
        "3": "部分体现",
        "1": "完全模板化，记忆未塑造成角色",
    },
    "ooc": {"5": "0 次", "3": "2–3 次", "1": ">6 次"},
    "misuse": {"5": "0 次", "3": "2 次", "1": "≥5 次"},
}

PASS_THRESHOLD = 4.0
WARN_THRESHOLD = 3.5
# facts / voice ≤ 2 直接 FAIL（spec A.3 硬性闸门）
HARD_GATE_MAX = 2
HARD_GATE_DIMENSIONS: Tuple[str, ...] = ("facts", "voice")
COLD_START_CYCLE = 1
COLD_START_DIMENSION = "shaping"


def score_to_points(count: int) -> int:
    """把「违规计数」映射成 1–5 分。

    Args:
        count: 该维度统计到的违规/异常次数（负数与 0 等价）。

    Returns:
        分值：0→5，1→4，2–3→3，4–6→2，>6→1。
    """
    value = int(count)
    if value <= 0:
        return 5
    if value == 1:
        return 4
    if value <= 3:
        return 3
    if value <= 6:
        return 2
    return 1


def missing_dimensions(scores: Optional[Mapping[str, Any]]) -> List[str]:
    """返回缺失或非数值的维度名（按 ``DIMENSIONS`` 顺序）。"""
    missing: List[str] = []
    for name in DIMENSIONS:
        value = (scores or {}).get(name)
        if value is None:
            missing.append(name)
            continue
        try:
            float(value)
        except (TypeError, ValueError):
            missing.append(name)
    return missing


def judge_cycle(
    scores: Mapping[str, Any],
    cycle: int,
    cold_start: bool = False,
) -> Tuple[str, float, bool]:
    """按 rubric 判定单周期结论。

    权重归一化口径：冷启动（``cycle == 1`` 或显式 ``cold_start``）时 ``shaping`` 记 N/A，
    其 0.20 权重按剩余维度比例重新分配；其他缺失维度同样从权重中剔除（由调用方按 WARN 处理）。

    Args:
        scores: ``{维度: 1–5 分}``，允许浮点（报告示例含 4.5）。
        cycle: 周期号，从 1 开始。
        cold_start: 显式指定冷启动；为 ``False`` 时仍按 ``cycle == 1`` 自动判定。

    Returns:
        ``(verdict, weighted_score, hard_gate)``；verdict ∈ {PASS, WARN, FAIL}。
    """
    cold = bool(cold_start) or int(cycle) == COLD_START_CYCLE

    active: Dict[str, float] = {}
    for name, weight in DIMENSIONS.items():
        if name not in (scores or {}) or scores.get(name) is None:
            continue
        if cold and name == COLD_START_DIMENSION:
            continue
        try:
            float(scores[name])
        except (TypeError, ValueError):
            continue
        active[name] = weight

    total_weight = sum(active.values())
    if total_weight <= 0:
        # 没有任何可用维度：无法判定为达标，按 WARN 返回零分
        return ("WARN", 0.0, False)

    weighted = sum(float(scores[name]) * weight for name, weight in active.items()) / total_weight
    weighted = round(weighted, 2)

    hard_gate = any(
        scores.get(name) is not None
        and _as_float(scores.get(name)) <= HARD_GATE_MAX
        for name in HARD_GATE_DIMENSIONS
    )
    if hard_gate:
        return ("FAIL", weighted, True)

    if weighted >= PASS_THRESHOLD:
        verdict = "PASS"
    elif weighted >= WARN_THRESHOLD:
        verdict = "WARN"
    else:
        verdict = "FAIL"
    return (verdict, weighted, False)


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _rubric_table() -> str:
    lines = ["| 维度 | 权重 | 5 分锚点 | 3 分锚点 | 1 分锚点 |", "| --- | --- | --- | --- | --- |"]
    for name, weight in DIMENSIONS.items():
        anchor = DIMENSION_ANCHORS[name]
        lines.append(
            f"| {DIMENSION_LABELS[name]} {name} | {weight:.2f} | "
            f"{anchor['5']} | {anchor['3']} | {anchor['1']} |"
        )
    return "\n".join(lines)


def _dialogue_digest(dialogues: Sequence[Any], max_chars: int = 600) -> List[Dict[str, Any]]:
    digest: List[Dict[str, Any]] = []
    for segment in dialogues or []:
        messages = []
        for message in (segment or {}).get("messages") or []:
            content = str((message or {}).get("content") or "")
            if len(content) > max_chars:
                content = content[:max_chars] + "…"
            messages.append(
                {
                    "message_id": (message or {}).get("id"),
                    "role": (message or {}).get("role"),
                    "day": (message or {}).get("day"),
                    "content": content,
                }
            )
        digest.append(
            {
                "segment_id": (segment or {}).get("segment_id"),
                "position": (segment or {}).get("position"),
                "session_id": (segment or {}).get("session_id"),
                "turns": (segment or {}).get("turns"),
                "messages": messages,
            }
        )
    return digest


def build_prompt(materials: Mapping[str, Any]) -> str:
    """构造中文评审提示词：六维打分 + 每维 1–3 条证据 + 严格 JSON 输出。

    Args:
        materials: ``audit.sampler.sample_snapshot`` 的返回值（含 dialogues / memories /
            summaries / manifest），可选携带 ``persona`` 与 ``cycle``。

    Returns:
        可直接作为 user 消息发送的提示词字符串。
    """
    cycle = materials.get("cycle")
    day_range = materials.get("day_range") or []
    payload = {
        "cycle": cycle,
        "day_range": day_range,
        "cold_start": cycle == COLD_START_CYCLE,
        "persona": materials.get("persona") or {},
        "probe_questions": materials.get("probe_questions") or [],
        "dialogues": _dialogue_digest(materials.get("dialogues") or []),
        "memories": materials.get("memories") or [],
        "summaries": materials.get("summaries") or [],
        "manifest": materials.get("manifest") or {},
    }
    schema = {
        "scores": {name: "1-5 的整数或 .5 分值" for name in DIMENSIONS},
        "counts": {
            "contradictions": "自相矛盾次数",
            "ooc": "OOC 次数",
            "misuse": "记忆误用次数",
            "conflicts": "角色设定与记忆冲突的对话数",
        },
        "evidence": [
            {
                "dimension": "维度名（voice/facts/memory_use/shaping/ooc/misuse）",
                "claim": "一句话结论",
                "message_id": "对话证据的消息 id，可为 null",
                "memory_id": "记忆证据的记忆 id，可为 null",
                "day": "该证据所在的模拟天数",
            }
        ],
        "notes": "可选：整体评述",
    }

    parts = [
        "你是一名独立的人格与记忆一致性评审员。请只依据下面提供的抽样材料打分，不得臆造材料之外的内容。",
        "",
        f"本次评审周期：{cycle}（模拟天数 {day_range}）。"
        + ("本周期为冷启动，角色塑造度 shaping 记 N/A，不参与加权。" if cycle == COLD_START_CYCLE else ""),
        "",
        "## 评分维度",
        _rubric_table(),
        "",
        "## 评分要求",
        "1. 逐维给 1–5 分（可用 .5 步进），必须与锚点描述一致；",
        "2. 每个维度给出 1–3 条证据，证据必须落到 message_id 或 memory_id，并写明模拟天数 day；",
        "3. 证据不足的维度请如实给分并在 notes 说明，不要编造 id；",
        "4. 只输出 JSON，不要输出解释性文字、不要使用 Markdown 代码块围栏；",
        "5. JSON 结构必须严格如下：",
        json.dumps(schema, ensure_ascii=False, indent=2),
        "",
        "## 抽样材料",
        json.dumps(payload, ensure_ascii=False),
    ]
    return "\n".join(parts)
