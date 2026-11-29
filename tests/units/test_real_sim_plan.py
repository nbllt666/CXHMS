"""``scripts.real_sim.plan`` 执行计划单元测试（纯函数，零副作用）。

覆盖：检查点集合、调用量估算口径（按真实旅程结构而非固定常量）、对话类调用估算、
预算告警。真实 365 天跑批的实测值为 53 轮 1528 次调用，据此校验估算偏差在可接受范围。
"""

from __future__ import annotations

import pytest

from scripts.real_sim import plan as plan_module
from scripts.real_sim.contracts import RealSimConfig

pytestmark = pytest.mark.unit


def test_checkpoints_include_final_day_and_drop_oversized():
    assert plan_module.build_checkpoints(30) == [1, 7, 30]
    assert plan_module.build_checkpoints(38325) == [1, 7, 30, 365, 1825, 18250, 38325]


def test_estimate_matches_real_365d_run_within_tolerance():
    """365 天 / stride 7 的预估应逼近实测 1528 次调用（容差 ±20%）。"""
    result = plan_module.build_plan(RealSimConfig(days=365, stride=7, audit_every=365))

    assert result.iterations == 53
    assert 1220 <= result.estimated_calls <= 1830, result.estimated_calls
    # 对话类调用 = 轮次 × 每日 3 轮（早 1 + 晚 2），不含后端内部工具轮次
    assert result.estimated_llm_calls == 53 * 3


def test_estimate_scales_with_days_and_stride():
    one_year = plan_module.build_plan(RealSimConfig(days=365, stride=1))
    ten_years = plan_module.build_plan(RealSimConfig(days=3650, stride=1))

    assert ten_years.estimated_calls > one_year.estimated_calls * 9
    assert ten_years.iterations == 3650


def test_long_run_without_budget_warns():
    result = plan_module.build_plan(RealSimConfig(days=38325, stride=30))

    assert any("未设预算闸门" in warning for warning in result.warnings)


def test_format_plan_is_ascii_aligned_table():
    text = plan_module.format_plan(
        plan_module.build_plan(RealSimConfig(days=365, stride=7))
    )

    assert "真实长跑执行计划" in text
    assert "预估调用总数" in text and "预估 LLM 调用数" in text
