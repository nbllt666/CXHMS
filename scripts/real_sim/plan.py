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

# 每个模拟日的固定业务调用（不含对话与召回探针），按 journeys_real 的真实日程逐项累加：
#   早：记忆写入 1–3 条（均值 2）+ 关键词检索 1 = 3
#   午：2 个主题 ×（语义检索 + 3D 检索）= 4 + 读取更新 1 + 召回 1 + 知识写入 1 + 知识检索 1 = 8
#   晚：摘要 1 + 批量写入 1 + 批量标签 1 + 图谱节点 2 + 图谱边 1 + 文档 1 = 7
DAILY_FIXED_CALLS = 3 + 8 + 7
# 每日「存活探活」GET：午间挑一条存活记忆必探（均摊 1–3 条，按均值 2 计）；
# 晚间归档探活仅每周触发，已并入下方 WEEKLY_CALLS 的均摊口径
DAILY_ALIVE_PROBES = 2
# 每天对话轮次的默认值（真实高强度使用由 --turns-per-day 提升到 300 量级）
CONVERSATIONS_PER_DAY = 3
# 每周维护 8 次调用、归档 1 次（均摊到 7 天）
WEEKLY_CALLS = 8
ARCHIVE_CALLS_PER_WEEK = 1
# 服务端重试 / 探活重试的折算上浮（4xx 不重试，仅 5xx、连接错误与超时重试）
RETRY_ALLOWANCE = 1.15

# 超过该轮次视为「高强度档」：计划层面提示必须设预算闸门
HIGH_INTENSITY_TURNS = 50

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

    # 每日对话轮次与召回探针间隔（高强度档由 --turns-per-day / --probe-every 决定）
    turns_per_day = max(
        1, int(getattr(config, "turns_per_day", CONVERSATIONS_PER_DAY) or CONVERSATIONS_PER_DAY)
    )
    probe_every = max(1, int(getattr(config, "probe_every", 1) or 1))
    probes_per_round = int(math.ceil(turns_per_day / probe_every))
    # 每轮（=一个模拟日）的调用量：固定业务调用 + 存活探活 + 对话轮次 + 召回探针
    # + 周维护/归档均摊
    per_round = (
        DAILY_FIXED_CALLS
        + DAILY_ALIVE_PROBES
        + turns_per_day
        + probes_per_round
        + (WEEKLY_CALLS + ARCHIVE_CALLS_PER_WEEK) / 7.0
    )
    estimated_calls = int(math.ceil(iterations * per_round * RETRY_ALLOWANCE))
    # 对话类调用：预算闸门按「对外发出的 chat / chat_stream 请求数」计数，不含后端内部工具轮次
    estimated_llm_calls = int(math.ceil(iterations * turns_per_day))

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
        turns_per_day=turns_per_day,
        probe_every=probe_every,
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

    turns_per_day = int(getattr(config, "turns_per_day", 0) or 0)
    gated = bool(config.budget_hours) or bool(config.max_llm_calls)
    if turns_per_day > HIGH_INTENSITY_TURNS and not gated:
        warnings.append(
            f"高强度档（每日 {turns_per_day} 轮）且未设预算闸门："
            "建议至少设置 --max-llm-calls 或 --budget-hours，否则单次运行可能无法收敛"
        )

    user_agent = str(getattr(config, "user_agent", "scripted") or "scripted").lower()
    if user_agent in ("llm", "hybrid"):
        every = max(1, int(getattr(config, "hybrid_every", 10) or 10))
        share = "每轮" if user_agent == "llm" else f"每 {every} 轮"
        warnings.append(
            f"用户侧 agent 为 {user_agent}（{share}一次真实模型调用）："
            "除被测服务的对话调用外，还会额外消耗一次 LLM 调用"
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
        (
            "每日对话轮次",
            f"{plan.turns_per_day} 轮（召回探针每 {plan.probe_every} 轮一次）",
        ),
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
