"""设置页密钥回写回归测试（D2）。

覆盖修复点：
    - ``POST /api/service/config`` 收到 GET 返回的 ``***MASKED***`` 占位串时，
      不得用它覆盖 YAML 中的真实 api_key
    - 字段级合并：未提交的字段保留现值；显式空串仍允许清空密钥
"""

import pytest

pytestmark = pytest.mark.unit


def test_masked_secret_keeps_current_value():
    """D2: 掩码占位串视为「未修改」，保留真实密钥。"""
    from backend.api.routers.service import merge_models_config

    current = {"main": {"provider": "vllm", "api_key": "sk-real", "model": "m1"}}
    incoming = {"main": {"provider": "vllm", "api_key": "***MASKED***", "model": "m2"}}

    merged = merge_models_config(current, incoming)

    assert merged["main"]["api_key"] == "sk-real"
    assert merged["main"]["model"] == "m2"


def test_missing_fields_are_preserved():
    """D2: 部分提交（只改 model）不得丢掉 api_key/temperature。"""
    from backend.api.routers.service import merge_models_config

    current = {"main": {"api_key": "sk-real", "temperature": 0.3}}
    merged = merge_models_config(current, {"main": {"model": "m2"}})

    assert merged["main"]["api_key"] == "sk-real"
    assert merged["main"]["temperature"] == 0.3
    assert merged["main"]["model"] == "m2"


def test_empty_string_can_clear_secret():
    """D2: 显式空串表示清空密钥，不受掩码保护影响。"""
    from backend.api.routers.service import merge_models_config

    merged = merge_models_config({"main": {"api_key": "sk-real"}}, {"main": {"api_key": ""}})

    assert merged["main"]["api_key"] == ""


def test_new_model_entry_is_added_without_mask_value():
    """D2: 新增模型条目中的掩码字段被丢弃，其余字段正常写入。"""
    from backend.api.routers.service import merge_models_config

    merged = merge_models_config({}, {"new": {"api_key": "***MASKED***", "model": "x"}})

    assert merged["new"] == {"model": "x"}
