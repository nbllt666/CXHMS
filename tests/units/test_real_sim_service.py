"""``scripts/real_sim/service.py`` 单元测试：沙盒准备、快照还原、清理。

约束：不启动真实后端（``start_backend`` 只在端口占用时验证拒绝分支，不产生子进程），
全部使用 ``tmp_path`` 假仓库，绝不触碰真实 ``data/`` 与 ``config/default.yaml``。
"""

from __future__ import annotations

import os

import pytest

from scripts.real_sim import service
from scripts.real_sim.contracts import RealSimConfig

FAKE_YAML = "llm:\n  provider: fake\n  model: fake-1\n"
FAKE_AGENTS = '[{"id": "default", "name": "默认人格"}]'


def _make_fake_repo(tmp_path, with_agents: bool = True) -> str:
    """造一个最小假仓库：config/default.yaml (+ data/agents.json)。"""
    repo = tmp_path / "repo"
    (repo / "config").mkdir(parents=True)
    (repo / "config" / "default.yaml").write_text(FAKE_YAML, encoding="utf-8")
    if with_agents:
        (repo / "data").mkdir()
        (repo / "data" / "agents.json").write_text(FAKE_AGENTS, encoding="utf-8")
    return str(repo)


def test_prepare_sandbox_creates_layout_and_seeds(tmp_path):
    """创建 data/logs/audit_snapshots，复制 yaml 与 agents.json 种子，并强制隔离向量后端。"""
    import yaml

    repo = _make_fake_repo(tmp_path)
    sandbox = tmp_path / "sandbox"
    config = RealSimConfig(data_root=str(sandbox))

    root = service.prepare_sandbox(config, repo_root=repo)

    assert root == os.path.abspath(str(sandbox))
    for sub in ("data", "logs", "audit_snapshots"):
        assert (sandbox / sub).is_dir(), f"缺少子目录 {sub}"
    merged = yaml.safe_load((sandbox / "config.yaml").read_text(encoding="utf-8"))
    # 源配置内容保留
    assert merged["llm"]["provider"] == "fake"
    # 隔离键被强制校正：默认本地后端 + 知识库向量关闭
    assert merged["memory"]["vector_backend"] == "milvus_lite"
    assert merged["memory"]["milvus_lite"]["db_path"] == "data/milvus_lite.db"
    assert merged["knowledge"]["vector_enabled"] is False
    assert (sandbox / "data" / "agents.json").read_text(encoding="utf-8") == FAKE_AGENTS
    # 种子源文件只读：内容不变
    with open(os.path.join(repo, "data", "agents.json"), encoding="utf-8") as handle:
        assert handle.read() == FAKE_AGENTS


def test_prepare_sandbox_forces_isolation_every_time(tmp_path):
    """重复准备沙盒：其他键保留，但隔离键每次都被校正回本地后端。"""
    import yaml

    repo = _make_fake_repo(tmp_path)
    sandbox = tmp_path / "sandbox"
    config = RealSimConfig(data_root=str(sandbox))
    service.prepare_sandbox(config, repo_root=repo)

    # 模拟沙盒内被长跑改动（且向量后端被改回网络型）
    (sandbox / "config.yaml").write_text(
        "mutated: true\nmemory:\n  vector_backend: weaviate\nknowledge:\n  vector_enabled: true\n",
        encoding="utf-8",
    )
    (sandbox / "data" / "agents.json").write_text("[]", encoding="utf-8")

    service.prepare_sandbox(config, repo_root=repo)

    merged = yaml.safe_load((sandbox / "config.yaml").read_text(encoding="utf-8"))
    assert merged["mutated"] is True
    assert merged["memory"]["vector_backend"] == "milvus_lite"
    assert merged["knowledge"]["vector_enabled"] is False
    # agents.json 种子不覆盖已存在文件
    assert (sandbox / "data" / "agents.json").read_text(encoding="utf-8") == "[]"


def test_prepare_sandbox_honours_chroma_backend(tmp_path):
    """指定 chroma 时写回 chroma.db_path，且不残留 milvus_lite 写入。"""
    import yaml

    repo = _make_fake_repo(tmp_path)
    sandbox = tmp_path / "sandbox"
    config = RealSimConfig(data_root=str(sandbox), sandbox_vector_backend="chroma")

    service.prepare_sandbox(config, repo_root=repo)

    merged = yaml.safe_load((sandbox / "config.yaml").read_text(encoding="utf-8"))
    assert merged["memory"]["vector_backend"] == "chroma"
    assert merged["memory"]["chroma"]["db_path"] == "data/chroma_db"


def test_enforce_isolation_forces_embedded_off_and_sandbox_collection(tmp_path):
    """内嵌 Weaviate 强制关闭；授权共享库时 collection 加 Sandbox 后缀。"""
    import yaml

    repo = _make_fake_repo(tmp_path)
    sandbox = tmp_path / "sandbox"
    config = RealSimConfig(data_root=str(sandbox), sandbox_vector_backend="weaviate")
    config.allow_shared_vector_store = True
    service.prepare_sandbox(config, repo_root=repo)

    merged = yaml.safe_load((sandbox / "config.yaml").read_text(encoding="utf-8"))
    assert merged["memory"]["weaviate"]["embedded"] is False
    assert merged["memory"]["weaviate"]["schema_class"].endswith("Sandbox")
    assert merged["knowledge"]["collection_prefix"].endswith("Sandbox")
    assert merged["knowledge"]["vector_enabled"] is False
    # 图谱语义检索必须指向沙盒不可达地址，避免写共享 Weaviate 的 GraphNode
    assert merged["graph"]["weaviate"]["url"] == service.SANDBOX_GRAPH_URL
    assert merged["graph"]["weaviate"]["grpc_port"] == service.SANDBOX_GRAPH_GRPC_PORT


def test_build_backend_env_drops_all_cxhms_vars(tmp_path, monkeypatch):
    """环境变量黑名单化：清除全部 CXHMS_* 后只注入沙盒专用键。"""
    monkeypatch.setenv("CXHMS_VECTOR_BACKEND", "weaviate")
    monkeypatch.setenv("CXHMS_MEMORY_WEAVIATE_EMBEDDED", "true")
    monkeypatch.setenv("CXHMS_GRAPH_ENABLED", "true")
    monkeypatch.setenv("CXHMS_DATABASE_MEMORIES_DB", "C:/CXHMS/data/memories.db")
    monkeypatch.setenv("UNRELATED_FLAG", "keep")

    env = service.build_backend_env(str(tmp_path))

    assert env["CXHMS_DATA_DIR"] == os.path.join(str(tmp_path), "data")
    assert env["CXHMS_CONFIG_PATH"] == os.path.join(str(tmp_path), "config.yaml")
    assert env["UNRELATED_FLAG"] == "keep"
    assert "CXHMS_VECTOR_BACKEND" not in env
    assert "CXHMS_MEMORY_WEAVIATE_EMBEDDED" not in env
    assert "CXHMS_GRAPH_ENABLED" not in env
    assert "CXHMS_DATABASE_MEMORIES_DB" not in env
    assert service.REPO_ROOT in env["PYTHONPATH"].split(os.pathsep)
    # 图谱环境回退分支（无前缀变量）也必须被改指/清除
    assert env["WEAVIATE_URL"] == service.SANDBOX_GRAPH_URL
    assert env["WEAVIATE_GRPC_PORT"] == str(service.SANDBOX_GRAPH_GRPC_PORT)
    assert "WEAVIATE_API_KEY" not in env


def test_build_backend_env_overrides_unprefixed_graph_vars(tmp_path, monkeypatch):
    """无前缀的 WEAVIATE_URL / GRAPH_DATABASE_PATH 不得逃逸到生产。"""
    monkeypatch.setenv("WEAVIATE_URL", "http://localhost:8090")
    monkeypatch.setenv("GRAPH_DATABASE_PATH", "C:/CXHMS/data/graph.db")
    monkeypatch.setenv("WEAVIATE_API_KEY", "prod-key")

    env = service.build_backend_env(str(tmp_path))

    assert env["WEAVIATE_URL"] == service.SANDBOX_GRAPH_URL
    assert "GRAPH_DATABASE_PATH" not in env
    assert "WEAVIATE_API_KEY" not in env


def test_enforce_isolation_uses_dedicated_sandbox_weaviate(tmp_path):
    """方案 B：指定专用实例后 memory/graph 都指向它，collection 仍加 Sandbox 后缀。"""
    import yaml

    repo = _make_fake_repo(tmp_path)
    sandbox = tmp_path / "sandbox"
    config = RealSimConfig(
        data_root=str(sandbox),
        sandbox_vector_backend="weaviate",
        sandbox_weaviate_url="http://127.0.0.1:8099",
        sandbox_weaviate_grpc_port=50059,
    )
    service.prepare_sandbox(config, repo_root=repo)

    merged = yaml.safe_load((sandbox / "config.yaml").read_text(encoding="utf-8"))
    assert merged["memory"]["weaviate"]["host"] == "127.0.0.1"
    assert merged["memory"]["weaviate"]["port"] == 8099
    assert merged["memory"]["weaviate"]["grpc_port"] == 50059
    assert merged["memory"]["weaviate"]["schema_class"].endswith("Sandbox")
    assert merged["graph"]["weaviate"]["url"] == "http://127.0.0.1:8099"
    assert merged["graph"]["weaviate"]["grpc_port"] == 50059


def test_enforce_isolation_defaults_to_unreachable_graph(tmp_path):
    """未提供专用实例时，图谱必须落在不可达地址（降级本地），不能连生产。"""
    import yaml

    repo = _make_fake_repo(tmp_path)
    sandbox = tmp_path / "sandbox"
    service.prepare_sandbox(
        RealSimConfig(data_root=str(sandbox), sandbox_vector_backend="milvus_lite"),
        repo_root=repo,
    )

    merged = yaml.safe_load((sandbox / "config.yaml").read_text(encoding="utf-8"))
    assert merged["graph"]["weaviate"]["url"] == service.SANDBOX_GRAPH_URL
    assert merged["memory"]["weaviate"]["embedded"] is False


def test_build_backend_env_points_to_dedicated_weaviate(tmp_path):
    """专用实例地址必须覆盖无前缀 WEAVIATE_URL，避免 env 回退到生产。"""
    env = service.build_backend_env(
        str(tmp_path), graph_url="http://127.0.0.1:8099", graph_grpc_port=50059
    )

    assert env["WEAVIATE_URL"] == "http://127.0.0.1:8099"
    assert env["WEAVIATE_GRPC_PORT"] == "50059"


def test_start_backend_spawns_with_sandbox_cwd_and_env(tmp_path, monkeypatch):
    """装配级断言：Popen 的 cwd 为沙盒根，env 中不含任何残留 CXHMS_*。"""
    captured = {}

    class _FakeProcess:
        pid = 4321

        def poll(self):
            return None

    def fake_popen(command, **kwargs):
        captured["command"] = command
        captured.update(kwargs)
        return _FakeProcess()

    monkeypatch.setattr(service.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(service, "_wait_until_ready", lambda handle, timeout_s=0: None)
    monkeypatch.setenv("CXHMS_VECTOR_BACKEND", "weaviate")

    sandbox = tmp_path / "sandbox"
    config = RealSimConfig(backend_base_url="http://127.0.0.1:65531")
    handle = service.start_backend(config, str(sandbox))

    assert handle.pid == 4321
    assert captured["cwd"] == os.path.abspath(str(sandbox))
    assert captured["env"]["CXHMS_DATA_DIR"] == os.path.join(str(sandbox), "data")
    assert "CXHMS_VECTOR_BACKEND" not in captured["env"]
    assert "--port" in captured["command"]


def test_start_backend_refuses_occupied_port(tmp_path):
    """端口被占用时拒绝启动，避免健康检查命中既有后端、长跑绕过沙盒。"""
    import socket

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    try:
        config = RealSimConfig(backend_base_url=f"http://127.0.0.1:{port}")
        with pytest.raises(RuntimeError) as excinfo:
            service.start_backend(config, str(tmp_path / "sandbox"))
    finally:
        listener.close()

    assert "已被占用" in str(excinfo.value)


def test_snapshot_covers_all_databases_but_restores_only_whitelist(tmp_path):
    """非白名单 .db 也进入快照（用于证明未写入），但不自动回写。"""
    repo = _make_fake_repo(tmp_path)
    memories = os.path.join(repo, "data", "memories.db")
    with open(memories, "wb") as handle:
        handle.write(b"memories-original")

    snapshot = service.snapshot_real_data(repo)

    assert snapshot["files"]["data/memories.db"]["existed"] is True
    assert snapshot["files"]["data/memories.db"]["restorable"] is False
    assert snapshot["files"]["data/agents.json"]["restorable"] is True
    assert "data/chroma_db" in snapshot["dirs"]

    with open(memories, "wb") as handle:
        handle.write(b"changed-during-run")

    result = service.restore_real_data(snapshot)

    assert result["data/memories.db"]["changed"] is True
    assert result["data/memories.db"]["restored"] is False
    with open(memories, "rb") as handle:
        assert handle.read() == b"changed-during-run", "非白名单文件不得被自动回写"


def test_snapshot_and_restore_real_data(tmp_path):
    """快照后篡改文件，还原断言内容复原且 changed=True；未改动文件不重复还原。"""
    repo = _make_fake_repo(tmp_path)
    alarms = os.path.join(repo, "data", "alarms.db")
    with open(alarms, "wb") as handle:
        handle.write(b"\x00alarm-original")

    snapshot = service.snapshot_real_data(repo)
    assert snapshot["repo_root"] == os.path.abspath(repo)
    assert snapshot["files"]["data/agents.json"]["existed"] is True
    assert snapshot["files"]["data/agents.json"]["sha256"]
    assert snapshot["files"]["data/tasks.db"]["existed"] is False

    # 篡改两个存在的文件
    with open(os.path.join(repo, "data", "agents.json"), "w", encoding="utf-8") as handle:
        handle.write("[]")
    with open(alarms, "wb") as handle:
        handle.write(b"corrupted")

    result = service.restore_real_data(snapshot)

    assert result["data/agents.json"]["existed"] is True
    assert result["data/agents.json"]["changed"] is True
    assert result["data/agents.json"]["restored"] is True
    assert result["data/alarms.db"]["changed"] is True
    assert result["data/alarms.db"]["restored"] is True
    with open(os.path.join(repo, "data", "agents.json"), encoding="utf-8") as handle:
        assert handle.read() == FAKE_AGENTS
    with open(alarms, "rb") as handle:
        assert handle.read() == b"\x00alarm-original"

    # 二次还原：内容已与快照一致，不再写回
    again = service.restore_real_data(snapshot)
    assert again["data/agents.json"]["changed"] is False
    assert again["data/agents.json"]["restored"] is False
    assert again["data/tasks.db"]["existed"] is False
    assert again["data/tasks.db"]["restored"] is False


def test_restore_does_not_delete_file_created_after_snapshot(tmp_path):
    """快照时不存在、运行后新建的文件：标记 changed 但不删除。"""
    repo = _make_fake_repo(tmp_path)
    snapshot = service.snapshot_real_data(repo)

    created = os.path.join(repo, "data", "cxfc_plugins.db")
    with open(created, "wb") as handle:
        handle.write(b"created-by-run")

    result = service.restore_real_data(snapshot)

    assert result["data/cxfc_plugins.db"]["existed"] is False
    assert result["data/cxfc_plugins.db"]["changed"] is True
    assert result["data/cxfc_plugins.db"]["restored"] is False
    assert os.path.exists(created)


def test_cleanup_sandbox_removes_and_keeps(tmp_path):
    """keep=True 保留目录；keep=False 删除整个沙盒。"""
    sandbox = tmp_path / "sandbox"
    (sandbox / "logs").mkdir(parents=True)
    (sandbox / "logs" / "backend.log").write_text("log", encoding="utf-8")

    kept = service.cleanup_sandbox(str(sandbox), keep=True)
    assert kept["removed"] is False and kept["kept"] is True
    assert sandbox.is_dir()

    removed = service.cleanup_sandbox(str(sandbox), keep=False)
    assert removed["removed"] is True
    assert removed["errors"] == []
    assert not sandbox.exists()


def test_cleanup_sandbox_refuses_real_data_dir(tmp_path, monkeypatch):
    """清理时拒绝删除真实数据目录（含其子路径），避免误删生产库。"""
    repo = tmp_path / "repo"
    real_data = repo / "data"
    real_data.mkdir(parents=True)
    (real_data / "memories.db").write_bytes(b"real")
    monkeypatch.setattr(service, "REPO_ROOT", str(repo))

    refused = service.cleanup_sandbox(str(real_data), keep=False)

    assert refused["removed"] is False
    assert refused["errors"], "应给出拒绝原因"
    assert (real_data / "memories.db").is_file(), "真实数据不得被删除"

    child = service.cleanup_sandbox(str(real_data / "sub"), keep=False)
    assert child["removed"] is False


def test_parse_port_from_base_url():
    """从 base_url 解析端口，缺省回退 8001。"""
    assert service._parse_port("http://127.0.0.1:18001") == 18001
    assert service._parse_port("") == 8001
    assert service._parse_port("http://127.0.0.1") == 8001
