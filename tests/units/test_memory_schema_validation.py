"""记忆写入契约校验单元测试（rules-3 §一，契约 1.3.1 起接线）。

覆盖点：
    1. 合法 payload 写入链路正常（含 diary / conversation_summary 两类现网类型）。
    2. ``write_memory`` 对越界 type 抛 ValueError 且未写库（入口已接线）。
    3. ``_validate_memory_payload`` 对缺必填字段 / 类型错误 / 越界取值抛 ValueError。
    4. schema 文件缺失时降级跳过（记录 warning），不阻断写入。

设计原则：
    - 统一使用 ``memory_manager`` fixture（临时 db + fakes 注入），不触碰真实 data/。
    - 契约文件只读，测试不修改 public/schema/ 下任何内容；缺失场景用 monkeypatch 替换路径。
"""

import logging
import sqlite3

import pytest

pytestmark = pytest.mark.unit


# --------------------------------------------------------------------------- #
# 测试辅助
# --------------------------------------------------------------------------- #


def _count_rows(db_path: str) -> int:
    """统计临时库 memories 表行数（用于断言「未写库」）。

    Args:
        db_path: 临时 SQLite 数据库绝对路径。

    Returns:
        当前 memories 表行数。
    """
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
    finally:
        conn.close()


def _payload(**overrides) -> dict:
    """构造一份符合契约的记忆字段集合，可按需覆盖单个字段。

    Args:
        **overrides: 需要覆盖的字段。

    Returns:
        待校验的 payload 字典。
    """
    base = {
        "id": 0,
        "type": "long_term",
        "content": "契约校验样本",
        "importance": 3,
        "tags": [],
        "metadata": {},
        "workspace_id": "default",
        "created_at": "2026-11-29T10:00:00",
    }
    base.update(overrides)
    return base


# --------------------------------------------------------------------------- #
# 1. 合法 payload 正常入库
# --------------------------------------------------------------------------- #


def test_valid_payload_writes_memory(memory_manager):
    """合法 payload 正常入库（写入入口已接线校验，合法字段不受影响）。"""
    mem_id = memory_manager.write_memory(
        content="契约校验通过的合法记忆",
        memory_type="long_term",
        importance=4,
        tags=["契约", "试点"],
        metadata={"source": "unit_test"},
    )

    assert mem_id > 0
    assert _count_rows(memory_manager.db_path) == 1
    mem = memory_manager.get_memory(mem_id)
    assert mem["content"] == "契约校验通过的合法记忆"
    assert mem["memory_type"] == "long_term"


def test_diary_and_summary_types_still_writable(memory_manager):
    """契约 1.3.1 已把 diary / conversation_summary 纳入 enum，两者必须可写入。"""
    diary_id = memory_manager.write_memory(content="今天的日记", memory_type="diary")
    summary_id = memory_manager.write_memory(
        content="会话摘要", memory_type="conversation_summary"
    )

    assert diary_id > 0
    assert summary_id > 0
    assert memory_manager.get_memory(diary_id)["memory_type"] == "diary"
    assert memory_manager.get_memory(summary_id)["memory_type"] == "conversation_summary"


def test_write_memory_rejects_out_of_enum_type(memory_manager):
    """写入入口已接线：未知 type 抛 ValueError，且未写库。"""
    with pytest.raises(ValueError) as exc_info:
        memory_manager.write_memory(content="未知类型记忆", memory_type="episodic")

    assert "type" in str(exc_info.value)
    assert _count_rows(memory_manager.db_path) == 0


# --------------------------------------------------------------------------- #
# 2. 校验函数：违约 payload 抛 ValueError
# --------------------------------------------------------------------------- #


def test_missing_required_field_raises():
    """缺少 schema 必填字段（content）时抛 ValueError。"""
    from backend.core.memory.manager import _validate_memory_payload

    payload = _payload()
    payload.pop("content")

    with pytest.raises(ValueError) as exc_info:
        _validate_memory_payload(payload)

    assert "memory.json" in str(exc_info.value)
    assert "content" in str(exc_info.value)


def test_type_error_raises():
    """字段类型错误（importance 传入字符串）→ ValueError。"""
    from backend.core.memory.manager import _validate_memory_payload

    with pytest.raises(ValueError) as exc_info:
        _validate_memory_payload(_payload(importance="很高"))

    assert "importance" in str(exc_info.value)


def test_empty_content_raises():
    """content 为空字符串（违反 minLength: 1）→ ValueError。"""
    from backend.core.memory.manager import _validate_memory_payload

    with pytest.raises(ValueError) as exc_info:
        _validate_memory_payload(_payload(content=""))

    assert "content" in str(exc_info.value)


def test_importance_out_of_range_raises():
    """importance 超出 schema 取值范围 [1,5] → ValueError。"""
    from backend.core.memory.manager import _validate_memory_payload

    with pytest.raises(ValueError) as exc_info:
        _validate_memory_payload(_payload(importance=9))

    assert "importance" in str(exc_info.value)


def test_memory_type_out_of_enum_raises():
    """type 不在 schema enum 内 → ValueError（即 diary / conversation_summary 的冲突点）。"""
    from backend.core.memory.manager import _validate_memory_payload

    with pytest.raises(ValueError) as exc_info:
        _validate_memory_payload(_payload(type="unknown_type"))

    assert "type" in str(exc_info.value)


def test_emotion_score_above_one_is_allowed():
    """emotion_score 无上限（1.3.1 PATCH 取消 maximum），>1 可通过校验。"""
    from backend.core.memory.manager import _validate_memory_payload

    _validate_memory_payload(_payload(emotion_score=1.6))


def test_negative_emotion_score_rejected():
    """emotion_score 仍受 minimum: 0 约束，负值被拒。"""
    from backend.core.memory.manager import _validate_memory_payload

    with pytest.raises(ValueError) as exc_info:
        _validate_memory_payload(_payload(emotion_score=-0.1))

    assert "emotion_score" in str(exc_info.value)


# --------------------------------------------------------------------------- #
# 3. schema 缺失 → 降级跳过校验
# --------------------------------------------------------------------------- #


def test_missing_schema_degrades_without_crash(tmp_path, monkeypatch, caplog):
    """schema 文件缺失时记录 warning 并跳过校验，不抛异常。"""
    import backend.core.memory.manager as manager_module

    missing_schema = tmp_path / "not_exists_memory.schema.json"
    monkeypatch.setattr(manager_module, "_MEMORY_SCHEMA_PATH", missing_schema)

    with caplog.at_level(logging.WARNING, logger=manager_module.__name__):
        manager_module._validate_memory_payload(_payload())

    assert any("跳过 schema 校验" in record.message for record in caplog.records)
