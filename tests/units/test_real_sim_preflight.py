"""``scripts/real_sim/preflight.py`` 的沙盒向量后端闸门单元测试（零网络）。

覆盖：
    - 本地后端依赖已安装 → 通过；缺失时真实模式 FAIL、预览模式只提示；
    - 网络型后端未授权 → FAIL；显式 ``--allow-shared-vector-store`` → 放行；
    - 本地后端时向量库地址检查标注「跳过」。
"""

from __future__ import annotations

from scripts.real_sim import preflight
from scripts.real_sim.contracts import RealSimConfig


def _config(**overrides) -> RealSimConfig:
    """构造配置；``allow_shared_vector_store`` 为运行期属性。"""
    config = RealSimConfig(data_root="/tmp/real_sim_preflight_case")
    for key, value in overrides.items():
        setattr(config, key, value)
    return config


def _row(results, name):
    return next(item for item in results if item["name"] == name)


def test_local_backend_with_dependency_passes(monkeypatch):
    monkeypatch.setattr(preflight, "_module_available", lambda name: True)

    row = preflight._check_sandbox_vector_backend(_config(sandbox_vector_backend="milvus_lite"))

    assert row["ok"] is True
    assert "本地文件型" in row["status"]


def test_local_backend_missing_dependency_blocks_real_run(monkeypatch):
    monkeypatch.setattr(preflight, "_module_available", lambda name: False)

    strict = preflight._check_sandbox_vector_backend(
        _config(sandbox_vector_backend="chroma"), require_dependency=True
    )
    preview = preflight._check_sandbox_vector_backend(
        _config(sandbox_vector_backend="chroma"), require_dependency=False
    )

    assert strict["ok"] is False and "未安装" in strict["status"]
    assert strict["hint"]
    # 预览模式（plan-only / 干跑）只提示，不阻断
    assert preview["ok"] is True and "语义检索将不可用" in preview["status"]


def test_network_backend_requires_explicit_permission():
    config = _config(sandbox_vector_backend="weaviate")

    row = preflight._check_sandbox_vector_backend(config)
    assert row["ok"] is False
    assert "--allow-shared-vector-store" in row["hint"]

    config.allow_shared_vector_store = True
    allowed = preflight._check_sandbox_vector_backend(config)
    assert allowed["ok"] is True
    assert "风险自担" in allowed["status"]


def test_network_backend_accepts_dedicated_sandbox_instance():
    """方案 B：专用沙盒 Weaviate（地址不同于生产）无需 --allow-shared-vector-store。"""
    config = _config(
        sandbox_vector_backend="weaviate",
        sandbox_weaviate_url="http://127.0.0.1:8099",
        vector_host="127.0.0.1",
        vector_port=8090,
    )

    row = preflight._check_sandbox_vector_backend(config)

    assert row["ok"] is True
    assert "专用沙盒" in row["status"]


def test_network_backend_rejects_dedicated_url_equal_to_production():
    """专用实例地址与生产相同 → FAIL（等于没隔离）。"""
    config = _config(
        sandbox_vector_backend="weaviate",
        sandbox_weaviate_url="http://127.0.0.1:8090",
        vector_host="127.0.0.1",
        vector_port=8090,
    )

    row = preflight._check_sandbox_vector_backend(config)

    assert row["ok"] is False
    assert "相同" in row["status"]


def test_static_check_skips_vector_port_for_local_backend(monkeypatch, tmp_path):
    monkeypatch.setattr(preflight, "_module_available", lambda name: True)

    results = preflight.static_check(
        _config(sandbox_vector_backend="milvus_lite", data_root=str(tmp_path / "sandbox")),
        require_vector_dependency=False,
    )

    assert _row(results, "沙盒向量后端")["ok"] is True
    vector_row = _row(results, "向量库地址")
    assert "跳过" in vector_row["status"]
    assert _row(results, "沙盒数据目录")["ok"] is True


def test_backend_port_must_be_free():
    """后端端口被占用即 FAIL：长跑自建后端，绝不复用既有进程。"""
    import socket

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    try:
        row = preflight._check_backend(
            _config(backend_base_url=f"http://127.0.0.1:{port}"), preflight._Deadline(5.0)
        )
    finally:
        listener.close()

    assert row["ok"] is False
    assert "端口已被占用" in row["status"]
    assert "停掉" in row["hint"]
