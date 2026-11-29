"""数据根覆盖（``CXHMS_DATA_DIR``）单元测试。

覆盖范围：
- 未设置 ``CXHMS_DATA_DIR`` 时 ``data_dir()`` / ``data_path()`` 与改造前一致，
  即 ``<项目根>/data``，并校验各管理器默认路径仍指向该目录；
- 设置 ``CXHMS_DATA_DIR`` 后 ``data_dir()`` / ``data_path()`` / ``resolve_data_path()``
  全部落在覆盖目录下，且目录自动创建；
- 环境变量通过 ``monkeypatch`` 设置/清理，避免污染其它测试。
"""

import importlib
import inspect
import os

import pytest

from backend.core.paths import data_dir, data_path, project_root, resolve_data_path

pytestmark = pytest.mark.unit

# 默认路径在模块导入期求解（`data_path(...)` 作为参数默认值），
# 因此切换数据根后必须重新加载模块才能观察到新默认值。
_STORE_MODULES = (
    "backend.core.tasks.manager",
    "backend.core.alarm.manager",
    "backend.core.cxfc.manager",
    "backend.core.cxfc.storage",
    "backend.core.acp.manager",
    "backend.core.memory.milvus_lite_store",
    "backend.core.memory.chroma_store",
    "backend.storage.database.connection",
    "backend.storage.database.migrations",
)


def _reload_store_modules() -> dict:
    """重新加载承载默认数据路径的模块，返回模块字典。"""
    return {
        name: importlib.reload(importlib.import_module(name)) for name in _STORE_MODULES
    }


def _default(module, attr_name: str, param: str) -> str:
    """读取类构造参数或函数参数的默认值。"""
    target = getattr(module, attr_name)
    signature = inspect.signature(target.__init__ if inspect.isclass(target) else target)
    return signature.parameters[param].default


def test_project_root_points_to_repo() -> None:
    """``project_root()`` 指向仓库根目录（绝对路径）。"""
    root = project_root()
    assert os.path.isabs(root)
    assert os.path.normpath(root) == root
    assert os.path.isdir(os.path.join(root, "backend"))
    assert os.path.isdir(os.path.join(root, "config"))


def test_default_data_dir_is_project_root_data(monkeypatch) -> None:
    """未设置环境变量时数据根仍为 ``<项目根>/data``。"""
    monkeypatch.delenv("CXHMS_DATA_DIR", raising=False)
    expected = os.path.normpath(os.path.join(project_root(), "data"))

    assert data_dir() == expected
    assert data_path("memories.db") == os.path.join(expected, "memories.db")
    assert os.path.isdir(expected)


def test_default_manager_paths_match_legacy_layout(monkeypatch) -> None:
    """各管理器默认路径与改造前硬编码的 ``data/...`` 指向同一目录。"""
    monkeypatch.delenv("CXHMS_DATA_DIR", raising=False)
    root_data = os.path.normpath(os.path.join(project_root(), "data"))

    from backend.api.routers import agents as agents_router
    from backend.core.backup.manager import BackupManager
    from backend.core.context.manager import ContextManager
    from backend.core.graph.config import GraphConfig
    from backend.core.memory.manager import MemoryManager

    memory_default = inspect.signature(MemoryManager.__init__).parameters["db_path"].default
    assert os.path.normpath(memory_default) == os.path.join(root_data, "memories.db")

    context_default = inspect.signature(ContextManager.__init__).parameters["db_path"].default
    assert os.path.normpath(context_default) == os.path.join(root_data, "sessions.db")

    assert os.path.normpath(GraphConfig().database_path) == os.path.join(root_data, "graph.db")
    assert os.path.normpath(agents_router.AGENTS_CONFIG_PATH) == os.path.join(
        root_data, "agents.json"
    )
    assert resolve_data_path("data") == root_data
    assert resolve_data_path("data/knowledge.db") == os.path.join(root_data, "knowledge.db")

    # 备份目录默认值保持既有的相对路径 "backups"（未覆盖数据根时不迁移）
    assert inspect.signature(BackupManager.__init__).parameters["backup_dir"].default == "backups"


def test_env_override_redirects_data_root(monkeypatch, tmp_path) -> None:
    """设置 ``CXHMS_DATA_DIR`` 后数据根与数据文件全部落到覆盖目录。"""
    override = os.path.normpath(str(tmp_path / "sandbox_data"))
    monkeypatch.setenv("CXHMS_DATA_DIR", override)

    assert data_dir() == override

    db_path = data_path("memories.db")
    assert os.path.isdir(override), "data_path() 应自动创建数据根目录"
    assert os.path.dirname(db_path) == override
    assert db_path != os.path.join(os.path.normpath(os.path.join(project_root(), "data")), "memories.db")

    nested = data_path("knowledge_files", "default", "note.txt")
    assert os.path.dirname(nested) == os.path.join(override, "knowledge_files", "default")
    assert os.path.isdir(os.path.dirname(nested)), "data_path() 应自动创建父目录"

    assert resolve_data_path("data") == override
    assert resolve_data_path("data/knowledge.db") == os.path.join(override, "knowledge.db")
    assert resolve_data_path("data/models/faster_whisper") == os.path.join(
        override, "models", "faster_whisper"
    )


def test_env_override_propagates_to_consumers(monkeypatch, tmp_path) -> None:
    """知识库路径解析与备份目录在覆盖后同步落在数据根内。"""
    override = os.path.normpath(str(tmp_path / "sandbox_data"))
    monkeypatch.setenv("CXHMS_DATA_DIR", override)

    from backend.core.backup.manager import _resolve_backup_dir
    from backend.core.knowledge.config import resolve_project_path

    assert resolve_project_path("data") == override
    assert resolve_project_path("data/knowledge_files") == os.path.join(
        override, "knowledge_files"
    )
    # 非 data 前缀的相对路径仍锚定项目根
    assert resolve_project_path("config/default.yaml") == os.path.join(
        project_root(), "config", "default.yaml"
    )
    # 备份目录在覆盖后收进数据根，避免污染仓库 backups/
    assert _resolve_backup_dir("backups") == os.path.join(override, "backups")


def test_resolve_data_path_passthrough(monkeypatch, tmp_path) -> None:
    """非 data 前缀路径与绝对路径不被改写。"""
    monkeypatch.delenv("CXHMS_DATA_DIR", raising=False)

    assert resolve_data_path("") == ""
    assert resolve_data_path("logs/app.log") == "logs/app.log"
    absolute = str(tmp_path / "x.db")
    assert resolve_data_path(absolute) == os.path.normpath(absolute)


def test_default_store_paths_match_legacy_layout(monkeypatch) -> None:
    """tasks/alarms/cxfc/milvus/chroma/acp 的默认路径在未覆盖时仍指向 ``<项目根>/data``。"""
    monkeypatch.delenv("CXHMS_DATA_DIR", raising=False)
    root_data = os.path.normpath(os.path.join(project_root(), "data"))
    modules = _reload_store_modules()

    assert os.path.normpath(
        _default(modules["backend.core.tasks.manager"], "TaskManager", "db_path")
    ) == os.path.join(root_data, "tasks.db")
    assert os.path.normpath(
        _default(modules["backend.core.alarm.manager"], "AlarmManager", "db_path")
    ) == os.path.join(root_data, "alarms.db")
    assert os.path.normpath(
        _default(modules["backend.core.cxfc.manager"], "CXFCManager", "storage_path")
    ) == os.path.join(root_data, "cxfc_plugins.db")
    assert os.path.normpath(
        _default(modules["backend.core.cxfc.storage"], "CXFCStorage", "db_path")
    ) == os.path.join(root_data, "cxfc_plugins.db")
    assert os.path.normpath(
        _default(
            modules["backend.core.memory.milvus_lite_store"], "MilvusLiteVectorStore", "db_path"
        )
    ) == os.path.join(root_data, "milvus_lite.db")
    assert os.path.normpath(
        _default(modules["backend.core.memory.chroma_store"], "ChromaVectorStore", "db_path")
    ) == os.path.join(root_data, "chroma_db")
    assert os.path.normpath(
        _default(modules["backend.core.acp.manager"], "ACPManager", "data_dir")
    ) == os.path.join(root_data, "acp")
    assert os.path.normpath(
        _default(
            modules["backend.storage.database.connection"], "AsyncConnectionPool", "db_path"
        )
    ) == os.path.join(root_data, "memories.db")
    assert os.path.normpath(
        _default(modules["backend.storage.database.connection"], "SyncConnectionPool", "db_path")
    ) == os.path.join(root_data, "memories.db")
    assert os.path.normpath(
        _default(modules["backend.storage.database.migrations"], "run_migrations", "db_path")
    ) == os.path.join(root_data, "memories.db")


def test_env_override_redirects_store_defaults(tmp_path) -> None:
    """设置 ``CXHMS_DATA_DIR`` 后存储层默认路径与实际写入全部落到覆盖目录。"""
    override = os.path.normpath(str(tmp_path / "sandbox_data"))

    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("CXHMS_DATA_DIR", override)
        modules = _reload_store_modules()

        assert os.path.normpath(
            _default(modules["backend.core.tasks.manager"], "TaskManager", "db_path")
        ) == os.path.join(override, "tasks.db")
        assert os.path.normpath(
            _default(modules["backend.core.alarm.manager"], "AlarmManager", "db_path")
        ) == os.path.join(override, "alarms.db")
        assert os.path.normpath(
            _default(modules["backend.core.cxfc.manager"], "CXFCManager", "storage_path")
        ) == os.path.join(override, "cxfc_plugins.db")
        assert os.path.normpath(
            _default(modules["backend.core.cxfc.storage"], "CXFCStorage", "db_path")
        ) == os.path.join(override, "cxfc_plugins.db")
        assert os.path.normpath(
            _default(
                modules["backend.core.memory.milvus_lite_store"],
                "MilvusLiteVectorStore",
                "db_path",
            )
        ) == os.path.join(override, "milvus_lite.db")
        assert os.path.normpath(
            _default(
                modules["backend.core.memory.chroma_store"], "ChromaVectorStore", "db_path"
            )
        ) == os.path.join(override, "chroma_db")
        assert os.path.normpath(
            _default(modules["backend.core.acp.manager"], "ACPManager", "data_dir")
        ) == os.path.join(override, "acp")

        # default.yaml 中形如 "data/..." 的配置值在实例化时跟随数据根
        acp = modules["backend.core.acp.manager"].ACPManager(data_dir="data/acp")
        assert os.path.normpath(str(acp.data_dir)) == os.path.join(override, "acp")
        storage = modules["backend.core.cxfc.storage"].CXFCStorage(
            db_path="data/cxfc_plugins.db"
        )
        assert os.path.normpath(storage.db_path) == os.path.join(
            override, "cxfc_plugins.db"
        )

        # 实际落盘位置校验：tasks/alarms 的 SQLite 文件建在覆盖目录
        modules["backend.core.tasks.manager"].TaskManager()
        modules["backend.core.alarm.manager"].AlarmManager()
        assert os.path.isfile(os.path.join(override, "tasks.db"))
        assert os.path.isfile(os.path.join(override, "alarms.db"))

    # 环境复原后重新加载，避免把临时数据根留在模块默认值里
    _reload_store_modules()


def test_asr_model_cache_follows_data_root(monkeypatch, tmp_path) -> None:
    """ASR 模型缓存目录（``asr_download_root``）随数据根迁移。"""
    override = os.path.normpath(str(tmp_path / "sandbox_data"))
    monkeypatch.setenv("CXHMS_DATA_DIR", override)

    from backend.core.knowledge.asr import ASRClient
    from backend.core.knowledge.config import load_knowledge_config

    config = load_knowledge_config()
    client = ASRClient(config)

    assert client.download_root == os.path.join(override, "models", "faster_whisper")

