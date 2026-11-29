"""执行计划（干跑）计算与中文表格化输出。

本模块是纯函数式的：只读配置、只算数字，不联网、不落盘、不启动任何服务。
``--plan-only`` 与后续真实长跑共用同一份计划，避免「计划一套、执行一套」。
"""

from __future__ import annotations

import math
import unicodedata
from typing import List, Sequence, Tuple

from scripts.real_sim.contracts import ExecutionPlan, RealSimConfig

# 规格给定的检查点候选日（1 天 / 1 周 / 1 月 / 1 年 / 5 年 / 50 年 / 105 年）
CHECKPOINT_CANDIDATES: Tuple[int, ...] = (1, 7, 30, 365, 1825, 18250, 38325)

# 每个模拟日的调用强度（写 / 检索 / 对话），用于普通模式估算
CALLS_PER_DAY = {"write": 2, "search": 3, "chat": 6}
CONVERSATIONS_PER_DAY = CALLS_PER_DAY["chat"]

# 高速模式（stride 压缩）下每轮的调用强度
FAST_CALLS_PER_ROUND = 3
FAST_CONVERSATIONS_PER_ROUND = 1

# 每轮 LLM 调用数 = 对话数 × 该系数（含工具轮次与重试的折算）
LLM_CALL_FACTOR = 1.2

# 每次对话后的一次关键词召回探测（引用类指标的证据来源），一次探测 = 一次 HTTP 调用
RECALL_PROBE_PER_CONVERSATION = 1

# 磁盘估算基准
KB_PER_ITERATION = 1.2
SNAPSHOT_MB_PER_AUDIT = 20.0

# 两档 LLM 单次耗时假设（秒），仅用于给出区间文字，不构成耗时承诺
LLM_SECONDS_FAST = 0.3
LLM_SECONDS_SLOW = 1.0

# 未设预算闸门的天数阈值（约 10 年）
BUDGET_WARN_DAYS = 3650
SPEC_DEFAULT_AUDIT_EVERY = 365


def build_checkpoints(days: int) -> List[int]:
    """计算本次长跑需要采集快照的检查点日。

    Args:
        days: 模拟总天数。

    Returns:
        升序去重的检查点日列表，取候选集中不超过 ``days`` 的项，并始终包含最终日。
    """
    points = {day for day in CHECKPOINT_CANDIDATES if day <= days}
    points.add(days)
    return sorted(points)


def build_plan(config: RealSimConfig) -> ExecutionPlan:
    """根据配置计算执行计划（干跑，零副作用）。

    Args:
        config: 已校验的真实长跑配置。

    Returns:
        ``ExecutionPlan``，含轮次、检查点、审计周期、调用量/磁盘/耗时估算与告警。
    """
    days = int(config.days)
    stride = int(config.stride)
    iterations = math.ceil(days / stride)
    audit_cycles = days // int(config.audit_every)
    is_fast = bool(getattr(config, "fast", False))

    calls_per_round = FAST_CALLS_PER_ROUND if is_fast else sum(CALLS_PER_DAY.values())
    conversations_per_round = (
        FAST_CONVERSATIONS_PER_ROUND if is_fast else CONVERSATIONS_PER_DAY
    )
    # 调用量含每次对话后的召回探测（引用类指标证据）
    estimated_calls = iterations * (
        calls_per_round + conversations_per_round * RECALL_PROBE_PER_CONVERSATION
    )
    estimated_llm_calls = int(math.ceil(iterations * conversations_per_round * LLM_CALL_FACTOR))

    estimated_disk_mb = round(
        iterations * KB_PER_ITERATION / 1024.0 + audit_cycles * SNAPSHOT_MB_PER_AUDIT, 2
    )

    return ExecutionPlan(
        iterations=iterations,
        total_days=days,
        stride=stride,
        checkpoints=build_checkpoints(days),
        audit_cycles=audit_cycles,
        estimated_calls=estimated_calls,
        estimated_llm_calls=estimated_llm_calls,
        estimated_duration_hint=_duration_hint(estimated_llm_calls),
        estimated_disk_mb=estimated_disk_mb,
        warnings=_collect_warnings(config, days, audit_cycles),
    )


def _duration_hint(estimated_llm_calls: int) -> str:
    """把 LLM 调用量折算成「0.3s/次 ~ 1.0s/次」两档区间文字。

    Args:
        estimated_llm_calls: 预估 LLM 调用次数。

    Returns:
        中文区间说明，明确声明不含网络/磁盘/审计开销且非真实耗时承诺。
    """
    fast_hours = estimated_llm_calls * LLM_SECONDS_FAST / 3600.0
    slow_hours = estimated_llm_calls * LLM_SECONDS_SLOW / 3600.0
    return (
        f"约 {_format_hours(fast_hours)}（按 0.3s/次）～ 约 {_format_hours(slow_hours)}（按 1.0s/次）；"
        "仅计 LLM 调用，不含网络、磁盘与审计开销，非真实耗时承诺"
    )


def _format_hours(hours: float) -> str:
    """把小时数格式化为「小时」或「分钟」（不足 1 小时改用分钟，避免出现 0.00 小时）。

    Args:
        hours: 估算小时数。

    Returns:
        带单位的中文时长字符串。
    """
    if hours < 1.0:
        return f"{hours * 60:.1f} 分钟"
    return f"{hours:.2f} 小时"


def _collect_warnings(config: RealSimConfig, days: int, audit_cycles: int) -> List[str]:
    """汇总计划层面的风险提示。

    Args:
        config: 真实长跑配置。
        days: 模拟总天数。
        audit_cycles: 审计周期数。

    Returns:
        中文告警列表，可能为空。
    """
    warnings: List[str] = []

    if days > BUDGET_WARN_DAYS and not config.budget_hours and not config.max_llm_calls:
        warnings.append(
            f"未设预算闸门：模拟天数 {days} 超过 {BUDGET_WARN_DAYS} 天，"
            "但 --budget-hours 与 --max-llm-calls 均为 0，长跑可能无界"
        )

    if int(config.audit_every) != SPEC_DEFAULT_AUDIT_EVERY:
        warnings.append(
            f"审计周期与规格默认不一致：--audit-every={config.audit_every}"
            f"（规格默认 {SPEC_DEFAULT_AUDIT_EVERY}）"
        )

    if audit_cycles == 0:
        warnings.append(
            f"审计周期数为 0：模拟天数 {days} 小于 --audit-every {config.audit_every}，"
            "本次不会有周期审计"
        )

    return warnings


# --------------------------------------------------------------------------- #
# 中文表格化输出
# --------------------------------------------------------------------------- #


def _display_width(text: str) -> int:
    """计算字符串的终端显示宽度（中日韩全角字符按 2 列计）。

    Args:
        text: 待测量文本。

    Returns:
        显示列数。
    """
    width = 0
    for char in text:
        width += 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
    return width


def _pad(text: str, width: int) -> str:
    """按显示宽度右填充空格。

    Args:
        text: 原始文本。
        width: 目标显示宽度。

    Returns:
        填充后的文本（已超宽时原样返回）。
    """
    gap = width - _display_width(text)
    return text + " " * gap if gap > 0 else text


def _render_table(rows: Sequence[Tuple[str, str]], title: str) -> List[str]:
    """把「标签-值」二元组渲染成对齐的等宽表格。

    Args:
        rows: 标签与值的二元组序列。
        title: 表格标题。

    Returns:
        逐行文本列表。
    """
    if not rows:
        return []
    label_width = max(_display_width(label) for label, _ in rows)
    lines = [title, "-" * max(48, label_width + 32)]
    for label, value in rows:
        lines.append(f"{_pad(label, label_width)}  {value}")
    return lines


def format_plan(plan: ExecutionPlan) -> str:
    """把执行计划渲染为中文表格文本。

    Args:
        plan: ``build_plan`` 的返回值。

    Returns:
        可直接打印的多行字符串（含警告段）。
    """
    checkpoint_text = "、".join(str(day) for day in plan.checkpoints)
    rows: List[Tuple[str, str]] = [
        ("模拟总天数", f"{plan.total_days} 天"),
        ("每轮推进天数", f"{plan.stride} 天"),
        ("执行轮次", f"{plan.iterations} 轮（ceil({plan.total_days}/{plan.stride})）"),
        ("检查点日", f"{checkpoint_text}（共 {len(plan.checkpoints)} 个）"),
        ("审计周期数", f"{plan.audit_cycles} 次（= 总天数 // 审计周期）"),
        ("预估调用总数", f"{plan.estimated_calls} 次"),
        ("预估 LLM 调用数", f"{plan.estimated_llm_calls} 次"),
        ("预估时长区间", plan.estimated_duration_hint),
        ("预估磁盘占用", f"{plan.estimated_disk_mb:.2f} MB"),
    ]

    lines = ["真实长跑执行计划（干跑，无任何副作用）"]
    lines.append("=" * 72)
    lines.extend(_render_table(rows, "【规模与估算】"))

    if plan.warnings:
        lines.append("")
        lines.append("【风险提示】")
        for index, warning in enumerate(plan.warnings, start=1):
            lines.append(f"  {index}. {warning}")
    else:
        lines.append("")
        lines.append("【风险提示】无")

    lines.append("=" * 72)
    return "\n".join(lines)
