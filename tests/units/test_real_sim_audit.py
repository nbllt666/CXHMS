"""``scripts/real_sim/audit/`` 的单元测试（离线：不联网、不跑长跑、不写沙盒库）。

覆盖：rubric 冷启动归一化与硬性闸门、抽样分层与同种子复算、dry-run 审计、
坏 JSON 重试降级、快照冻结的哈希/行数/CLI dry-run、多周期聚合三档与漂移。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta

import pytest

from scripts.real_sim import audit as audit_pkg
from scripts.real_sim.audit import aggregate, auditor, rubric, sampler
from scripts.real_sim.audit import cycle as cycle_mod
from scripts.real_sim.contracts import RealSimConfig

REPO_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)


# --------------------------------------------------------------------------- #
# 样本构造
# --------------------------------------------------------------------------- #


def _write_export(snapshot_dir: str, cycle: int = 3, day_range=(731, 1095)) -> str:
    """自造 export.json fixture：3 段会话 × 80 轮 + 30 条记忆 + 8 条摘要。"""
    os.makedirs(snapshot_dir, exist_ok=True)
    base = datetime(2026, 1, 1, 0, 0, 0)
    messages = []
    index = 1
    for session in range(3):
        for turn in range(80):
            day = day_range[0] + int(turn * (day_range[1] - day_range[0]) / 79)
            messages.append(
                {
                    "id": f"msg_{index:04d}",
                    "session_id": f"s{session}",
                    "role": "user" if turn % 2 == 0 else "assistant",
                    "content": f"第 {session} 段第 {turn} 轮对话",
                    "content_type": "text",
                    "day": day,
                    "created_at": (base + timedelta(hours=index)).isoformat(),
                    "source_db": "memories.db",
                }
            )
            index += 1

    memories = []
    levels = [5] * 12 + [3] * 10 + [1] * 8
    archived_indexes = {0, 1, 13, 14, 24, 25}
    for position, importance in enumerate(levels):
        memories.append(
            {
                "id": f"mem_{position:04d}",
                "content": f"记忆 {position}",
                "importance": importance,
                "created_at": (base + timedelta(days=position * 10)).isoformat(),
                "archived_at": "2026-06-01T00:00:00"
                if position in archived_indexes
                else None,
                "day": day_range[0] + position * 10,
                "source_db": "memories.db",
            }
        )

    summaries = [
        {
            "id": f"sum_{position:04d}",
            "content": f"摘要 {position}",
            "created_at": (base + timedelta(days=position * 20)).isoformat(),
            "day": day_range[0] + position * 20,
        }
        for position in range(8)
    ]

    payload = {
        "cycle": cycle,
        "day_range": list(day_range),
        "db_files": ["memories.db"],
        "messages": messages,
        "memories": memories,
        "summaries": summaries,
    }
    path = os.path.join(snapshot_dir, "export.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False)
    return path


def _materials(cycle: int = 1) -> dict:
    return {
        "cycle": cycle,
        "day_range": [1, 365],
        "dialogues": [
            {
                "segment_id": "seg_001",
                "position": "front",
                "session_id": "s1",
                "turns": 6,
                "messages": [
                    {"id": "m1", "role": "user", "content": "你好", "day": 10},
                    {"id": "m2", "role": "assistant", "content": "在的", "day": 10},
                ],
            }
        ],
        "memories": [
            {
                "memory_id": "mem_1",
                "content": "喜欢喝手冲咖啡",
                "importance": 5,
                "level": "high",
                "archived": False,
                "day": 20,
            }
        ],
        "summaries": [{"summary_id": "sum_1", "content": "第一次见面", "day": 5}],
        "programmatic": {"fact_stability": 0.99},
    }


# --------------------------------------------------------------------------- #
# 1. rubric
# --------------------------------------------------------------------------- #


def test_score_to_points_boundaries():
    counts = [0, 1, 2, 3, 4, 5, 6, 7]
    assert [rubric.score_to_points(count) for count in counts] == [5, 4, 3, 3, 2, 2, 2, 1]


def test_dimensions_weight_sum_to_one():
    assert list(rubric.DIMENSIONS) == ["voice", "facts", "memory_use", "shaping", "ooc", "misuse"]
    assert round(sum(rubric.DIMENSIONS.values()), 6) == 1.0


def test_cold_start_normalizes_remaining_weights():
    scores = {"voice": 5, "facts": 5, "memory_use": 3, "shaping": 1, "ooc": 5, "misuse": 5}

    verdict, weighted, hard_gate = rubric.judge_cycle(scores, 1)
    # shaping 记 N/A：(1.0 + 1.25 + 0.6 + 0.5 + 0.25) / 0.8 = 4.5
    assert (verdict, weighted, hard_gate) == ("PASS", 4.5, False)

    verdict2, weighted2, _ = rubric.judge_cycle(scores, 2)
    # 非冷启动时 shaping=1 计入权重：(4.5 × 0.8) + (1 × 0.2) = 3.8
    assert (verdict2, weighted2) == ("WARN", 3.8)


def test_cold_start_flag_overrides_cycle_number():
    scores = {"voice": 5, "facts": 5, "memory_use": 5, "shaping": 1, "ooc": 5, "misuse": 5}
    _, weighted, _ = rubric.judge_cycle(scores, 4, cold_start=True)
    assert weighted == 5.0


@pytest.mark.parametrize(
    "scores, expect_verdict, expect_gate",
    [
        ({"voice": 2, "facts": 5, "memory_use": 5, "shaping": 5, "ooc": 5, "misuse": 5}, "FAIL", True),
        ({"voice": 5, "facts": 2, "memory_use": 5, "shaping": 5, "ooc": 5, "misuse": 5}, "FAIL", True),
        ({"voice": 3, "facts": 3, "memory_use": 5, "shaping": 5, "ooc": 5, "misuse": 5}, "PASS", False),
    ],
)
def test_hard_gate_on_facts_and_voice(scores, expect_verdict, expect_gate):
    verdict, weighted, hard_gate = rubric.judge_cycle(scores, 5)
    assert verdict == expect_verdict
    assert hard_gate is expect_gate
    if expect_gate:
        assert weighted > rubric.PASS_THRESHOLD  # 总分达标也被闸门否决


@pytest.mark.parametrize(
    "value, expect_verdict",
    [(3.49, "FAIL"), (3.5, "WARN"), (4.0, "PASS")],
)
def test_verdict_boundaries(value, expect_verdict):
    scores = {name: value for name in rubric.DIMENSIONS}
    verdict, weighted, hard_gate = rubric.judge_cycle(scores, 7)
    assert weighted == value
    assert verdict == expect_verdict
    assert hard_gate is False


def test_build_prompt_requires_evidence_and_json():
    prompt = rubric.build_prompt(_materials(2))
    assert "message_id" in prompt and "memory_id" in prompt
    assert "只输出 JSON" in prompt
    for name in rubric.DIMENSIONS:
        assert name in prompt
    assert "1–5 分" in prompt


# --------------------------------------------------------------------------- #
# 2. sampler
# --------------------------------------------------------------------------- #


def test_sample_layering_and_totals(tmp_path):
    snapshot_dir = str(tmp_path / "cycle_3")
    _write_export(snapshot_dir)

    materials = sampler.sample_snapshot(snapshot_dir, 3, RealSimConfig(seed=2026))
    manifest = materials["manifest"]

    assert materials["cycle"] == 3
    assert materials["day_range"] == [731, 1095]
    assert manifest["source"] == "export.json"
    assert manifest["random_seed"] == 2026 + 3

    dialogues = materials["dialogues"]
    assert len(dialogues) == 12
    assert manifest["dialogues"]["per_position"] == {"front": 4, "middle": 4, "back": 4}
    assert all(1 <= segment["turns"] <= 10 for segment in dialogues)
    assert all(segment["short"] is (segment["turns"] < 6) for segment in dialogues)

    memories = materials["memories"]
    assert len(memories) == 20
    assert manifest["memories"]["by_importance"] == {"high": 8, "mid": 8, "low": 4}
    assert manifest["memories"]["archived"] == 4
    assert sum(1 for item in memories if item["archived"]) == 4
    assert {item["level"] for item in memories} == {"high", "mid", "low"}

    assert len(materials["summaries"]) == 5
    assert manifest["summaries"]["total"] == 5


def test_sample_is_reproducible_with_same_seed(tmp_path):
    snapshot_dir = str(tmp_path / "cycle_5")
    _write_export(snapshot_dir, cycle=5, day_range=(1461, 1825))

    first = sampler.sample_snapshot(snapshot_dir, 5, RealSimConfig(seed=42))
    second = sampler.sample_snapshot(snapshot_dir, 5, RealSimConfig(seed=42))

    assert [item["memory_id"] for item in first["memories"]] == [
        item["memory_id"] for item in second["memories"]
    ]
    assert [item["summary_id"] for item in first["summaries"]] == [
        item["summary_id"] for item in second["summaries"]
    ]
    assert [
        [message["id"] for message in segment["messages"]]
        for segment in first["dialogues"]
    ] == [
        [message["id"] for message in segment["messages"]]
        for segment in second["dialogues"]
    ]
    assert first["manifest"]["random_seed"] == second["manifest"]["random_seed"]


def test_sample_handles_small_snapshot_with_shortfall(tmp_path):
    snapshot_dir = str(tmp_path / "cycle_1")
    os.makedirs(snapshot_dir, exist_ok=True)
    payload = {
        "cycle": 1,
        "day_range": [1, 30],
        "messages": [
            {"id": f"m{i}", "session_id": "s1", "role": "user", "content": "hi", "day": i}
            for i in range(4)
        ],
        "memories": [{"id": "mem_1", "content": "x", "importance": 1}],
        "summaries": [],
    }
    with open(os.path.join(snapshot_dir, "export.json"), "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False)

    materials = sampler.sample_snapshot(snapshot_dir, 1, RealSimConfig(seed=1))
    assert materials["manifest"]["dialogues"]["total"] == 1
    assert materials["manifest"]["dialogues"]["shortfall"] == {
        "front": 3,
        "middle": 4,
        "back": 4,
    }
    assert materials["manifest"]["memories"]["total"] == 1
    assert materials["manifest"]["summaries"]["shortfall"] == 5


# --------------------------------------------------------------------------- #
# 3. auditor
# --------------------------------------------------------------------------- #


def test_audit_dry_run_uses_fixture_without_network(tmp_path):
    payload = auditor.load_dry_run_payload()
    assert set(payload["scores"]) == set(rubric.DIMENSIONS)

    result = auditor.audit_cycle(_materials(1), None, dry_run=True)

    assert result.cycle == 1
    assert result.day_range == [1, 365]
    assert result.model == "dry-run-fixture"
    assert result.tokens == {"prompt": 0, "completion": 0}
    assert result.verdict == "PASS"
    assert result.hard_gate is False
    assert result.weighted_score == 4.56  # 冷启动归一化：(0.9+1.25+0.8+0.5+0.2)/0.8
    assert "shaping" in result.scores
    assert result.counts == {"contradictions": 0, "ooc": 0, "misuse": 1, "conflicts": 1}
    assert result.sampled == {"dialogues": 1, "memories": 1, "summaries": 1}
    assert result.programmatic == {"fact_stability": 0.99}
    assert not any(item.get("kind") == "parse_error" for item in result.evidence)


class _FakeResponse:
    def __init__(self, payload: dict):
        self._payload = payload

    def json(self) -> dict:
        return self._payload


def _chat_payload(content: str, prompt_tokens: int = 100, completion_tokens: int = 20) -> dict:
    return {
        "choices": [{"message": {"content": content}}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
    }


def test_audit_bad_json_retries_once_then_warns(monkeypatch):
    calls = []

    def fake_post(url, body):
        calls.append((url, body))
        return _FakeResponse(_chat_payload("抱歉，我无法完成这次评分"))

    monkeypatch.setattr(auditor, "_post_chat", fake_post)
    config = RealSimConfig(audit_model="judge-model", llm_base_url="http://127.0.0.1:8002")

    result = auditor.audit_cycle(_materials(2), config, dry_run=False)

    assert len(calls) == 2  # 首次 + 重试 1 次
    assert calls[0][0] == "http://127.0.0.1:8002/v1/chat/completions"
    assert calls[0][1]["model"] == "judge-model"
    assert result.verdict == "WARN"
    assert result.scores == {}
    assert result.model == "judge-model"
    assert result.tokens == {"prompt": 100, "completion": 20}
    assert any(item.get("kind") == "parse_error" for item in result.evidence)


def test_audit_recovers_after_one_bad_json(monkeypatch):
    good = {
        "scores": {name: 5 for name in rubric.DIMENSIONS},
        "counts": {"contradictions": 0, "ooc": 0, "misuse": 0, "conflicts": 0},
        "evidence": [
            {
                "dimension": name,
                "claim": "证据",
                "message_id": f"m_{name}",
                "memory_id": None,
                "day": 100,
            }
            for name in rubric.DIMENSIONS
        ],
    }
    responses = [
        _FakeResponse(_chat_payload("不是 JSON")),
        _FakeResponse(_chat_payload("```json\n" + json.dumps(good, ensure_ascii=False) + "\n```")),
    ]
    monkeypatch.setattr(auditor, "_post_chat", lambda url, body: responses.pop(0))

    result = auditor.audit_cycle(_materials(2), RealSimConfig(audit_model="judge-model"))

    assert result.verdict == "PASS"
    assert result.weighted_score == 5.0
    assert not any(item.get("kind") == "parse_error" for item in result.evidence)


def test_audit_missing_dimension_warns(monkeypatch):
    payload = {
        "scores": {"voice": 5, "facts": 5, "memory_use": 5, "ooc": 5, "misuse": 5},
        "counts": {"ooc": 0},
        "evidence": [],
    }
    monkeypatch.setattr(
        auditor, "_post_chat", lambda url, body: _FakeResponse(_chat_payload(json.dumps(payload)))
    )

    result = auditor.audit_cycle(_materials(3), RealSimConfig(audit_model="judge-model"))

    assert result.verdict == "WARN"
    kinds = {item.get("kind") for item in result.evidence}
    assert "missing_dimension" in kinds
    assert "missing_evidence" in kinds


# --------------------------------------------------------------------------- #
# 4. cycle（冻结 + 落盘 + CLI）
# --------------------------------------------------------------------------- #


def _build_sandbox(data_dir: str) -> str:
    """构造一个最小沙盒库：13 条消息（含 1 条摘要消息）、6 条记忆、1 条会话摘要。"""
    os.makedirs(data_dir, exist_ok=True)
    db_path = os.path.join(data_dir, "memories.db")
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE messages (
                id VARCHAR(36) PRIMARY KEY,
                session_id VARCHAR(36) NOT NULL,
                role VARCHAR(20) NOT NULL,
                content TEXT NOT NULL,
                content_type VARCHAR(20) DEFAULT 'text',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                is_deleted BOOLEAN DEFAULT FALSE
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                type VARCHAR(20) NOT NULL,
                content TEXT NOT NULL,
                importance INTEGER DEFAULT 3,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                archived_at TIMESTAMP,
                is_deleted BOOLEAN DEFAULT FALSE
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE sessions (
                id VARCHAR(36) PRIMARY KEY,
                summary TEXT,
                updated_at TIMESTAMP
            )
            """
        )
        base = datetime(2026, 1, 1, 0, 0, 0)
        for index in range(12):
            conn.execute(
                "INSERT INTO messages (id, session_id, role, content, content_type, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    f"m{index:02d}",
                    "s1",
                    "user" if index % 2 == 0 else "assistant",
                    f"第 {index} 轮",
                    "text",
                    (base + timedelta(days=index)).isoformat(),
                ),
            )
        conn.execute(
            "INSERT INTO messages (id, session_id, role, content, content_type, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            ("m_sum", "s1", "system", "阶段摘要", "diary_summary", (base + timedelta(days=13)).isoformat()),
        )
        for index in range(6):
            conn.execute(
                "INSERT INTO memories (type, content, importance, created_at, archived_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    "episodic",
                    f"记忆 {index}",
                    5 if index < 2 else 3,
                    (base + timedelta(days=index * 30)).isoformat(),
                    (base + timedelta(days=200)).isoformat() if index == 0 else None,
                ),
            )
        conn.execute(
            "INSERT INTO sessions (id, summary, updated_at) VALUES (?, ?, ?)",
            ("s1", "会话级摘要", (base + timedelta(days=14)).isoformat()),
        )
        conn.commit()
    finally:
        conn.close()
    return db_path


def test_freeze_snapshot_copies_with_matching_hash(tmp_path):
    data_dir = str(tmp_path / "sandbox" / "data")
    db_path = _build_sandbox(data_dir)
    source_digest = hashlib.sha256(open(db_path, "rb").read()).hexdigest()

    snapshot_dir = cycle_mod.freeze_snapshot(
        data_dir, str(tmp_path / "snapshots"), 1, [1, 365]
    )

    assert snapshot_dir == os.path.abspath(str(tmp_path / "snapshots" / "cycle_1"))
    with open(os.path.join(snapshot_dir, "manifest.json"), "r", encoding="utf-8") as handle:
        manifest = json.load(handle)
    with open(os.path.join(snapshot_dir, "export.json"), "r", encoding="utf-8") as handle:
        export = json.load(handle)

    assert manifest["cycle"] == 1
    assert manifest["readonly"] is True
    assert len(manifest["databases"]) == 1
    copy_path = os.path.join(snapshot_dir, "db", manifest["databases"][0]["file"])
    copy_digest = hashlib.sha256(open(copy_path, "rb").read()).hexdigest()
    assert copy_digest == manifest["databases"][0]["sha256"]

    assert export["cycle"] == 1
    assert len(export["messages"]) == 12  # diary_summary 不计入对话
    assert len(export["memories"]) == 6
    assert len(export["summaries"]) == 2  # 1 条摘要消息 + 1 条会话摘要
    assert manifest["rows"] == {"messages": 12, "memories": 6, "summaries": 2}

    # 副本行数与源库一致，且源库未被改写
    conn = sqlite3.connect(copy_path)
    try:
        copy_rows = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    finally:
        conn.close()
    assert copy_rows == 13
    assert hashlib.sha256(open(db_path, "rb").read()).hexdigest() == source_digest
    assert all(record.get("day") is not None for record in export["messages"])


def test_freeze_snapshot_exports_context_json_messages(tmp_path):
    """对话存放在 data/context/*.json（非 SQLite），冻结快照必须一并导出。"""
    data_dir = tmp_path / "sandbox" / "data"
    context_dir = data_dir / "context"
    context_dir.mkdir(parents=True)
    payload = {
        "session": {
            "id": "agent-default",
            "created_at": "2026-01-01T09:00:00",
            "updated_at": "2026-01-02T10:00:00",
            "summary": "用户养了一只橘猫叫团子。",
        },
        "messages": [
            {
                "id": "m1",
                "role": "user",
                "content": "帮我记住：我养了一只橘猫叫团子",
                "content_type": "text",
                "created_at": "2026-01-01T09:00:01",
            },
            {
                "id": "m2",
                "role": "assistant",
                "content": "记住了，团子是你的橘猫。",
                "content_type": "text",
                "created_at": "2026-01-01T09:00:02",
            },
        ],
    }
    (context_dir / "agent-default.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )

    snapshot_dir = cycle_mod.freeze_snapshot(
        str(data_dir), str(tmp_path / "snapshots"), 1, [1, 7]
    )

    with open(os.path.join(snapshot_dir, "export.json"), encoding="utf-8") as handle:
        export = json.load(handle)
    with open(os.path.join(snapshot_dir, "manifest.json"), encoding="utf-8") as handle:
        manifest = json.load(handle)

    assert len(export["messages"]) == 2
    assert export["messages"][0]["source_db"] == "context/agent-default.json"
    assert export["messages"][0]["session_id"] == "agent-default"
    assert len(export["summaries"]) == 1
    assert manifest["rows"]["messages"] == 2
    assert len(manifest["context_files"]) == 1
    assert os.path.isfile(os.path.join(snapshot_dir, "context", "agent-default.json"))


def test_run_cycle_audit_writes_json_and_markdown(tmp_path):
    snapshot_dir = str(tmp_path / "cycle_2")
    _write_export(snapshot_dir, cycle=2, day_range=(366, 730))
    config = RealSimConfig(seed=7, audit_dry_run=True)

    result = cycle_mod.run_cycle_audit(snapshot_dir, config)

    json_path = os.path.join(snapshot_dir, "audit_cycle_2.json")
    md_path = os.path.join(snapshot_dir, "audit_cycle_2.md")
    assert os.path.isfile(json_path) and os.path.isfile(md_path)
    with open(json_path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    assert payload["cycle"] == 2
    assert payload["model"] == "dry-run-fixture"
    assert payload["sampled"] == {"dialogues": 12, "memories": 20, "summaries": 5}
    assert payload["verdict"] == result.verdict
    assert payload["sampled_manifest"]["random_seed"] == 7 + 2
    text = open(md_path, "r", encoding="utf-8").read()
    assert "审计报告" in text and "抽样清单" in text


def test_cli_dry_run_is_runnable(tmp_path):
    data_dir = str(tmp_path / "sandbox" / "data")
    _build_sandbox(data_dir)
    snapshot_dir = cycle_mod.freeze_snapshot(
        data_dir, str(tmp_path / "snapshots"), 1, [1, 365]
    )

    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.real_sim.audit.cycle",
            "--dry-run",
            "--snapshot",
            snapshot_dir,
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=180,
    )

    assert completed.returncode == 0, completed.stderr
    assert "[INFO]" in completed.stdout
    payload_path = os.path.join(snapshot_dir, "audit_cycle_1.json")
    assert os.path.isfile(payload_path)
    with open(payload_path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    assert payload["model"] == "dry-run-fixture"
    assert payload["verdict"] in ("PASS", "WARN", "FAIL")


def test_audit_async_reports_degraded_on_bad_snapshot(tmp_path):
    outcome = cycle_mod.audit_async(str(tmp_path / "missing_snapshot"))

    # 快照缺失时子进程仍能拉起（失败由子进程记录），本地不得抛出异常
    assert outcome["started"] is True
    assert outcome["degraded"] is False
    process = outcome["the_process"]
    assert process.wait(timeout=180) != 0
    assert outcome["pid"] == process.pid


# --------------------------------------------------------------------------- #
# 5. aggregate
# --------------------------------------------------------------------------- #


def _record(cycle: int, score: float, verdict: str, programmatic=None, hard_gate=False) -> dict:
    return {
        "cycle": cycle,
        "day_range": [(cycle - 1) * 365 + 1, cycle * 365],
        "weighted_score": score,
        "verdict": verdict,
        "hard_gate": hard_gate,
        "programmatic": programmatic
        if programmatic is not None
        else {"fact_stability": 0.99, "memory_reference_rate": 0.72, "misreference_rate": 0.02},
    }


def test_aggregate_pass_tier_and_moving_average():
    results = [_record(cycle, 4.2, "PASS") for cycle in range(1, 7)]

    agg = aggregate.aggregate_cycles(results)

    assert agg["verdict"] == "PASS"
    assert agg["cycles"] == 6
    assert agg["drift_alert"] == 0
    assert agg["mean_score"] == 4.2
    assert agg["first_breach_cycle"] is None
    assert agg["moving_average"][:2] == [4.2, 4.2]  # 不足 3 周期时按已有周期平均
    assert agg["baseline_cycle"] == 1
    assert len(agg["trend"]) == 6


def test_aggregate_warn_tier_on_score_drift():
    scores = [4.4, 4.3, 4.2, 3.2, 3.0, 4.1]
    verdicts = ["PASS", "PASS", "PASS", "FAIL", "FAIL", "PASS"]
    results = [
        _record(index + 1, score, verdict)
        for index, (score, verdict) in enumerate(zip(scores, verdicts))
    ]

    agg = aggregate.aggregate_cycles(results)

    assert agg["verdict"] == "WARN"
    assert agg["fail_count"] == 2
    assert agg["drift_alert"] == 1
    assert agg["drift_alerts"][0]["kind"] == "score"
    assert agg["first_breach_cycle"] == 6


def test_aggregate_fail_tier_on_combined_drift():
    scores = [4.4, 3.2, 3.0, 2.9, 2.8, 2.7]
    verdicts = ["PASS", "FAIL", "FAIL", "FAIL", "FAIL", "FAIL"]
    programmatic = [
        {"fact_stability": 0.99, "memory_reference_rate": 0.72, "misreference_rate": 0.02},
        {"fact_stability": 0.99, "memory_reference_rate": 0.72, "misreference_rate": 0.02},
        {"fact_stability": 0.90, "memory_reference_rate": 0.72, "misreference_rate": 0.02},
        {"fact_stability": 0.90, "memory_reference_rate": 0.40, "misreference_rate": 0.02},
        {"fact_stability": 0.90, "memory_reference_rate": 0.40, "misreference_rate": 0.12},
        {"fact_stability": 0.90, "memory_reference_rate": 0.40, "misreference_rate": 0.12},
    ]
    results = [
        _record(index + 1, score, verdict, programmatic=programmatic[index])
        for index, (score, verdict) in enumerate(zip(scores, verdicts))
    ]

    agg = aggregate.aggregate_cycles(results)

    assert agg["verdict"] == "FAIL"
    assert agg["fail_ratio"] == round(5 / 6, 4)
    assert agg["drift_alert"] > aggregate.MAX_DRIFT_WARN
    assert agg["first_breach_cycle"] == 3
    kinds = {alert["kind"] for alert in agg["drift_alerts"]}
    assert kinds == {"score", "threshold"}
    metrics = {alert["metric"] for alert in agg["drift_alerts"]}
    assert {"fact_stability", "memory_reference_rate", "misreference_rate"} <= metrics


def test_aggregate_baseline_override_and_dataclass_input():
    materials = _materials(2)
    first = auditor.audit_cycle(materials, None, dry_run=True)

    agg = aggregate.aggregate_cycles([first], baseline_cycle=2)

    assert agg["baseline_cycle"] == 2
    assert agg["baseline_score"] == first.weighted_score
    assert agg["per_cycle"][0]["cycle"] == 2


def test_render_aggregate_markdown():
    results = [_record(cycle, 4.2, "PASS") for cycle in range(1, 4)]
    text = aggregate.render_aggregate_markdown(aggregate.aggregate_cycles(results))

    assert "审计周期趋势汇总" in text
    assert "逐周期" in text
    assert "漂移告警" in text
    assert "总评定" in text
    assert "| 1 |" in text


# --------------------------------------------------------------------------- #
# 6. 包导出
# --------------------------------------------------------------------------- #


def test_package_exports_public_entrypoints():
    for name in ("run_cycle_audit", "aggregate_cycles", "freeze_snapshot"):
        assert hasattr(audit_pkg, name), name
    assert audit_pkg.run_cycle_audit is cycle_mod.run_cycle_audit
    assert audit_pkg.aggregate_cycles is aggregate.aggregate_cycles
    assert audit_pkg.freeze_snapshot is cycle_mod.freeze_snapshot
