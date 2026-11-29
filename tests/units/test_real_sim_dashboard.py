"""``scripts.real_sim.dashboard`` 单元测试：只读视图 + 控制指令白名单（本地临时端口）。"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

import pytest

from scripts.real_sim.dashboard import start_dashboard, stop_dashboard
from scripts.real_sim.state import RunState, StateStore

pytestmark = pytest.mark.unit


@pytest.fixture()
def dashboard(tmp_path):
    """在系统分配的端口上起一个面板，测试结束必定关闭。"""
    store = StateStore(str(tmp_path / "run"))
    store.ensure()
    store.write_info({"turns_per_day": 300, "user_agent": "scripted", "params": {"days": 1}})
    store.save_state(
        RunState(
            run_id="run-test",
            status="running",
            iteration=2,
            day=60,
            target_days=365,
            stride=30,
            turns_per_day=300,
            calls=9,
            ok=8,
            fail=1,
            turns=600,
            llm_calls=600,
        )
    )
    store.write_metrics(
        {
            "overall": {"p50_ms": 12.5, "p95_ms": 30.0, "success_rate": 0.8889},
            "errors": {"http_5xx": 1},
            "audit": {"cycles": 1, "last_verdict": "PASS"},
        }
    )
    store.append_calls([{"op": "chat.sync", "category": "chat", "status": 200,
                         "latency_ms": 11.0, "ok": True, "day": 59}])

    server = start_dashboard(store.root, port=0)
    assert server is not None, "本地端口应能启动面板"
    yield store, server
    stop_dashboard(server)


def _get(url: str) -> str:
    with urllib.request.urlopen(url, timeout=5) as resp:  # noqa: S310（本机回环）
        return resp.read().decode("utf-8")


def test_page_and_state_views(dashboard):
    store, server = dashboard
    base = server.url

    html = _get(base)
    assert "CXHMS 真实长跑仪表盘" in html
    assert "暂停" in html and "继续" in html and "停止" in html

    payload = json.loads(_get(base + "api/state"))
    assert payload["state"]["run_id"] == "run-test"
    assert payload["state"]["turns_per_day"] == 300
    assert payload["metrics"]["overall"]["p95_ms"] == 30.0
    assert payload["info"]["user_agent"] == "scripted"
    assert payload["control"]["seq"] == 0
    assert payload["calls"][-1]["op"] == "chat.sync"


def test_control_endpoint_writes_control_file(dashboard):
    store, server = dashboard
    request = urllib.request.Request(
        server.url + "api/control",
        data=json.dumps({"command": "pause"}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=5) as resp:  # noqa: S310
        result = json.loads(resp.read().decode("utf-8"))

    assert result["ok"] is True and result["command"] == "pause"
    assert store.read_control()["command"] == "pause"


def test_control_endpoint_rejects_unknown_command(dashboard):
    _, server = dashboard
    request = urllib.request.Request(
        server.url + "api/control",
        data=json.dumps({"command": "rm -rf"}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    with pytest.raises(urllib.error.HTTPError) as excinfo:
        urllib.request.urlopen(request, timeout=5)  # noqa: S310

    assert excinfo.value.code == 400


def test_unknown_path_returns_404(dashboard):
    _, server = dashboard

    with pytest.raises(urllib.error.HTTPError) as excinfo:
        _get(server.url + "nope")

    assert excinfo.value.code == 404


def test_start_dashboard_falls_back_when_bind_fails(monkeypatch, tmp_path):
    """绑定失败（端口被拒/被占用）时返回 None，由调用方降级，不抛异常打断长跑。"""
    from scripts.real_sim.dashboard import server as server_module

    def boom(*args, **kwargs):
        raise OSError("端口不可用")

    monkeypatch.setattr(server_module, "ThreadingHTTPServer", boom)

    assert start_dashboard(str(tmp_path / "run"), port=8765) is None
