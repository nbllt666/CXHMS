"""``scripts/real_sim/run.py`` 编排层单元测试（干跑：不启动后端、不写真实 ``data/``）。

覆盖：``--dry-integration`` 全链路（检查点 / 周期审计 / 报告落盘 / 真实数据零改动）、
``--audit-dry-run`` 独立路径、以及「未加 --confirm-real-run 不启动后端」的默认安全行为。

约定：
    - 用 monkeypatch 替换 ``service.start_backend/stop_backend``、``journeys_real.*``、
      ``RealClient``、``ExternalClock.advance``，确保零子进程、零网络、零 SQLite 回拨；
    - ``run._REPO_ROOT`` 指向 tmp 假仓库，任何「改动真实数据」的回归都会落到假仓库上被发现。
"""

from __future__ import annotations

import hashlib
import json
import os
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from scripts.real_sim import client as client_module
from scripts.real_sim import clock as clock_module
from scripts.real_sim import journeys_real, service
from scripts.real_sim import run as run_module
from scripts.real_sim.contracts import ServiceHandle

VALID_VERDICTS = {"PASS", "WARN", "FAIL"}
FAKE_YAML = "llm:\n  provider: fake\n  model: fake-1\n"


# --------------------------------------------------------------------------- #
# 样本与替身
# --------------------------------------------------------------------------- #


def _make_fake_repo(tmp_path) -> str:
    """造一个 tmp 假仓库（真实 ``data/`` 的替身），用于断言编排层未改动它。"""
    repo = tmp_path / "repo"
    (repo / "config").mkdir(parents=True)
    (repo / "config" / "default.yaml").write_text(FAKE_YAML, encoding="utf-8")
    (repo / "data").mkdir()
    (repo / "data" / "agents.json").write_text('[{"id": "default"}]', encoding="utf-8")
    with open(repo / "data" / "tasks.db", "wb") as handle:
        handle.write(b"fake-db-bytes")
    return str(repo)


def _digest(path: str) -> str:
    """文件内容 sha256（判断真实数据是否被改动）。"""
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


class _FakeClient:
    """``RealClient`` 的替身：零网络，只提供指标层需要的读取接口。"""

    instances: List["_FakeClient"] = []

    def __init__(self, config: Any, transport: Any = None) -> None:
        self.config = config
        self.records: List[Any] = []
        self.closed = False
        _FakeClient.instances.append(self)

    def request(
        self,
        op: str,
        method: str,
        path: str,
        category: str = "general",
        day: int = 0,
        json_body: Any = None,
        params: Any = None,
        ok_codes: Any = (),
        retries: Any = None,
    ) -> Any:
        """空响应：状态码 0，指标层按「无数据」处理。"""
        return SimpleNamespace(status_code=0, text="", json=lambda: {})

    def chat(self, message: str, agent_id: str = "default", day: int = 0) -> str:
        """固定回复文本（供人格/塑造指标使用）。"""
        return "干跑同步回复"

    def stream_chat(self, message: str, agent_id: str = "default", day: int = 0) -> Dict[str, Any]:
        """固定流式回复（供人格/塑造指标使用）。"""
        return {
            "events": 1,
            "content": "干跑流式回复",
            "content_len": 6,
            "ttft_ms": 1.0,
            "latency_ms": 2.0,
            "status": 200,
            "ok": True,
            "detail": "",
        }

    def ws_ping(self, agent_id: str = "default", day: int = 0, timeout_s: float = 5.0) -> bool:
        """干跑不建立 WebSocket。"""
        return False

    def failures(self) -> List[Any]:
        """无调用记录即无失败。"""
        return []

    def summary(self) -> Dict[str, Any]:
        """与 ``RealClient.summary`` 同结构的空汇总。"""
        empty = {"count": 0, "ok": 0, "fail": 0, "success_rate": 0.0, "errors": {}}
        return {"overall": dict(empty), "by_category": {}}

    def close(self) -> None:
        """记录关闭，验证编排层确实回收了客户端。"""
        self.closed = True


@pytest.fixture()
def dry_calls() -> Dict[str, Any]:
    """记录替身被调用的次数与参数。"""
    _FakeClient.instances.clear()
    return {"start": 0, "stop": 0, "journeys": [], "advance": 0, "handles": []}


def _patch_dry_runtime(monkeypatch, dry_calls: Dict[str, Any]) -> None:
    """把 service / journeys / client / clock 全部替换为空实现（零副作用）。"""

    def fake_start_backend(config: Any, sandbox_root: str) -> Any:
        dry_calls["start"] += 1
        data_dir = os.path.join(sandbox_root, "data")
        os.makedirs(data_dir, exist_ok=True)
        handle = ServiceHandle(
            base_url=str(config.backend_base_url),
            data_root=data_dir,
            pid=4242,
            log_path="",
            process=None,
        )
        dry_calls["handles"].append(handle)
        return handle

    def fake_stop_backend(handle: Any, timeout_s: float = 30.0) -> Dict[str, Any]:
        dry_calls["stop"] += 1
        return {
            "pid": getattr(handle, "pid", 0),
            "stopped": True,
            "already_exited": False,
            "forced_kill": False,
            "returncode": 0,
        }

    def fake_journey(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        dry_calls["journeys"].append("journey")
        return {"steps": 1, "ok": 1, "failed": 0}

    def fake_advance(self: Any, days: int) -> Dict[str, Any]:
        dry_calls["advance"] += 1
        self.elapsed_days = int(getattr(self, "elapsed_days", 0)) + int(days)
        return {"errors": []}

    monkeypatch.setattr(service, "start_backend", fake_start_backend)
    monkeypatch.setattr(service, "stop_backend", fake_stop_backend)
    for name in ("morning", "noon", "evening", "weekly_maintenance"):
        monkeypatch.setattr(journeys_real, name, fake_journey)
    monkeypatch.setattr(client_module, "RealClient", _FakeClient)
    monkeypatch.setattr(clock_module.ExternalClock, "advance", fake_advance)


# --------------------------------------------------------------------------- #
# 用例
# --------------------------------------------------------------------------- #


def test_dry_integration_runs_whole_orchestration(tmp_path, monkeypatch, dry_calls):
    """干跑接线：2 个模拟日 × 1 天步长，检查点/审计/报告齐备且真实数据零改动。"""
    fake_repo = _make_fake_repo(tmp_path)
    agents_digest = _digest(os.path.join(fake_repo, "data", "agents.json"))
    tasks_digest = _digest(os.path.join(fake_repo, "data", "tasks.db"))
    sandbox = tmp_path / "sandbox"

    monkeypatch.setattr(run_module, "_REPO_ROOT", fake_repo)
    _patch_dry_runtime(monkeypatch, dry_calls)

    code = run_module.main(
        [
            "--dry-integration",
            "--days",
            "2",
            "--stride",
            "1",
            "--audit-every",
            "2",
            "--audit-dry-run",
            "--data-root",
            str(sandbox),
        ]
    )

    assert code == 0, "干跑接线应以退出码 0 结束"
    # 起停各一次，且确实按天推进了 2 次
    assert dry_calls["start"] == 1
    assert dry_calls["stop"] == 1
    assert dry_calls["advance"] == 2
    assert len(dry_calls["journeys"]) == 6, "2 个模拟日 × 早/中/晚 三段"

    report_dir = sandbox / "report"
    report_md = report_dir / "report.md"
    metrics_json = report_dir / "metrics.json"
    assert report_md.is_file(), "缺少 report.md"
    assert metrics_json.is_file(), "缺少 metrics.json"

    metrics = json.loads(metrics_json.read_text(encoding="utf-8"))
    assert metrics["status"] == "completed"
    assert metrics["mode"] == "dry_integration"
    assert len(metrics["checkpoints"]) >= 1, "至少应产生一个检查点"
    assert [item["day"] for item in metrics["checkpoints"]] == [1, 2]

    cycles = metrics["audit"]["cycles"]
    assert len(cycles) == 1, "每跨 audit_every(=2) 天应正好审计 1 个周期"
    assert cycles[0]["cycle"] == 1
    assert cycles[0]["verdict"] in VALID_VERDICTS
    assert cycles[0]["day_range"] == [1, 2]
    assert metrics["audit"]["trend"]["verdict"] in VALID_VERDICTS
    assert metrics["audit_degraded"] == [], "干跑不应产生审计降级"

    # 真实数据零改动（tmp 假仓库内容与运行前一致）
    assert _digest(os.path.join(fake_repo, "data", "agents.json")) == agents_digest
    assert _digest(os.path.join(fake_repo, "data", "tasks.db")) == tasks_digest
    # 报告不写进「真实仓库」，只落在沙盒内
    assert not os.path.exists(os.path.join(fake_repo, "report"))

    client = _FakeClient.instances[0]
    assert client.closed is True, "编排层应关闭客户端连接"


def test_audit_dry_run_stays_offline(tmp_path, monkeypatch, dry_calls):
    """``--audit-dry-run``：不启动后端，只跑 dry-run 审计并返回 0。"""
    monkeypatch.setattr(run_module, "AUDIT_DRY_RUN_DIR", str(tmp_path / "audit_dry_run"))
    _patch_dry_runtime(monkeypatch, dry_calls)

    code = run_module.main(["--audit-dry-run"])

    assert code == 0
    assert dry_calls["start"] == 0, "审计 dry-run 不得启动后端"
    snapshot_dir = tmp_path / "audit_dry_run" / "fixture_snapshot"
    assert (snapshot_dir / "export.json").is_file(), "应合成最小快照"
    audit_json = snapshot_dir / "audit_cycle_1.json"
    assert audit_json.is_file(), "应落盘单周期审计结果"
    payload = json.loads(audit_json.read_text(encoding="utf-8"))
    assert payload["verdict"] in VALID_VERDICTS
    assert payload["model"] == "dry-run-fixture"


def test_real_run_requires_confirm_switch(monkeypatch, dry_calls):
    """未加 ``--confirm-real-run`` 时不得启动后端，退出码沿用「未执行」的 2。"""
    _patch_dry_runtime(monkeypatch, dry_calls)

    code = run_module.main(["--days", "1"])

    assert code == run_module.EXIT_NOT_WIRED == 2
    assert dry_calls["start"] == 0
    assert dry_calls["journeys"] == []


# --------------------------------------------------------------------------- #
# 召回探测 / 时钟错误上报（GN-004 阻断项 B2 与警示项 W6）
# --------------------------------------------------------------------------- #


class _RecallClient:
    """带召回响应的替身：``request`` 返回含 memories 的 200 JSON。"""

    def __init__(self) -> None:
        self.queries: List[str] = []

    def request(self, op: str, method: str, path: str, category: str = "general", day: int = 0,
                json_body: Any = None, params: Any = None, ok_codes: Any = (), retries: Any = None) -> Any:
        self.queries.append(str((json_body or {}).get("query") or ""))

        def _json() -> Dict[str, Any]:
            return {"memories": [{"content": "我养了一只橘猫叫团子", "metadata": {"topic": "团子"}}]}

        return SimpleNamespace(status_code=200, text="", json=_json)

    def chat(self, message: str, agent_id: str = "default", day: int = 0) -> str:
        return "记得，团子最近很好。"

    def stream_chat(self, message: str, agent_id: str = "default", day: int = 0) -> Dict[str, Any]:
        return {"events": 1, "content": "记得，团子最近很好。", "content_len": 10, "ok": True,
                "status": 200, "ttft_ms": 1.0, "latency_ms": 2.0, "detail": ""}


def test_recall_probe_wires_reference_metrics():
    """召回探测结果按回复对齐，引用率不再恒为证据不足。"""
    from scripts.real_sim import memory_shaping, persona_consistency

    client = _RecallClient()
    replies = run_module._instrument_replies(client)
    client.chat("你还记得团子吗？", "default", 3)

    assert replies and replies[0]["recalled"], "每条回复应附带召回列表"
    assert replies[0]["recalled"][0]["content"].startswith("我养了一只橘猫")

    runtime = SimpleNamespace(
        persona_consistency=persona_consistency, memory_shaping=memory_shaping
    )
    errors: List[str] = []
    _, shaping = run_module._persona_metrics(runtime, replies, errors, seed=7)

    reference = shaping["reference"]
    assert reference["insufficient_evidence"] is False
    assert reference["reference_rate"] == 1.0
    assert reference["omission_rate"] == 0.0
    assert reference["reference_rate_ci95"] == [1.0, 1.0]
    assert errors == []


def test_probe_recall_returns_none_on_failure():
    """探测失败返回 None（证据不足），不得用空列表冒充「召回 0 条」。"""

    class _FailClient:
        def request(self, *args: Any, **kwargs: Any) -> Any:
            return SimpleNamespace(status_code=500, text="boom", json=lambda: {})

    assert run_module._probe_recall(_FailClient(), "随便问问", "default", 1) is None


def test_clock_advance_errors_are_reported(tmp_path, monkeypatch, dry_calls):
    """时钟回拨错误进入 metrics 的 clock_errors / clock_error_count，不再静默丢弃。"""

    def fake_advance_with_errors(self: Any, days: int) -> Dict[str, Any]:
        self.elapsed_days = int(getattr(self, "elapsed_days", 0)) + int(days)
        return {"errors": ["memories.db 第3次尝试失败（锁冲突）"]}

    fake_repo = _make_fake_repo(tmp_path)
    monkeypatch.setattr(run_module, "_REPO_ROOT", fake_repo)
    _patch_dry_runtime(monkeypatch, dry_calls)
    monkeypatch.setattr(clock_module.ExternalClock, "advance", fake_advance_with_errors)

    sandbox = tmp_path / "sandbox"
    code = run_module.main(
        ["--dry-integration", "--days", "2", "--stride", "1", "--audit-every", "2",
         "--audit-dry-run", "--data-root", str(sandbox)]
    )

    assert code == 0
    metrics = json.loads((sandbox / "report" / "metrics.json").read_text(encoding="utf-8"))
    assert metrics["clock_error_count"] == 2
    assert metrics["clock_degraded"] is True
    assert len(metrics["clock_errors"]) == 2
    assert "锁冲突" in metrics["clock_errors"][0]
