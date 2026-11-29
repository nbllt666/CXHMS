"""知识库 per-agent 存储命名回归测试（A4）。

覆盖修复点：
    - `safe_agent_id` 的有损清洗会让 `a-b`/`a_b`、`中文助手`/`日文助手` 落到同一
      SQLite 库与文件目录，删除任一 agent 会连带删除另一 agent 的数据
    - `agent_storage_slug` 以「可读前缀 + sha1[:8]」保证唯一，且首次访问时接管
      旧命名库/目录，避免老 agent 知识库失联
    - `KnowledgeRegistry` 以 slug 为 key，碰撞 agent 不再共用同一 manager

设计原则：
    - 用 `tmp_path` 注入 db_dir/files_dir，不触碰真实 `data/knowledge*`
    - 迁移测试先手工落一个旧命名空库，再实例化 manager 断言改名接管
"""

import os
import re

import pytest

from backend.core.knowledge.config import resolve_project_path
from backend.core.knowledge.manager import (
    KnowledgeManager,
    KnowledgeRegistry,
    agent_storage_slug,
    safe_agent_id,
)

pytestmark = pytest.mark.unit


def _config(tmp_path):
    """构造指向临时目录的知识库配置覆盖项。"""
    return {
        "db_dir": str(tmp_path / "data"),
        "files_dir": str(tmp_path / "data" / "knowledge_files"),
    }


def test_slug_avoids_sanitize_collisions():
    """A4: 旧 safe 名碰撞的组合，新 slug 必须互不相同。"""
    collision_pairs = [
        ("a-b", "a_b"),
        ("中文助手", "日文助手"),
        ("x y", "x_y"),
    ]
    for left, right in collision_pairs:
        assert safe_agent_id(left) == safe_agent_id(right)  # 旧命名确实碰撞
        assert agent_storage_slug(left) != agent_storage_slug(right)


def test_slug_is_file_safe():
    """A4: slug 只能由字母/数字/下划线组成，且不以数字开头。"""
    for raw in ["中文助手", "a-b", "123abc", "___", "../x", "default"]:
        slug = agent_storage_slug(raw)
        assert re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", slug), f"{raw} -> {slug}"
    assert agent_storage_slug("default") == "default"
    assert agent_storage_slug("") == "default"
    assert agent_storage_slug(None) == "default"


def test_managers_use_distinct_storage(tmp_path):
    """A4: 碰撞 agent 各自拥有独立 db 与文件目录。"""
    config = _config(tmp_path)
    m1 = KnowledgeManager("中文助手", config)
    m2 = KnowledgeManager("日文助手", config)
    try:
        assert m1.db_path != m2.db_path
        assert m1.files_root != m2.files_root
        assert os.path.exists(m1.db_path)
        assert os.path.exists(m2.db_path)
        assert os.path.isdir(m1.files_root)
        assert os.path.isdir(m2.files_root)
    finally:
        m1.close()
        m2.close()


def test_legacy_storage_is_migrated_to_slug(tmp_path):
    """A4: 旧 safe 命名库/目录在首次访问时被改名接管，老数据不失联。"""
    config = _config(tmp_path)
    db_dir = resolve_project_path(str(config["db_dir"]))
    files_dir = resolve_project_path(str(config["files_dir"]))
    os.makedirs(db_dir, exist_ok=True)

    legacy = safe_agent_id("a-b")  # a_b
    legacy_db = os.path.join(db_dir, f"knowledge_{legacy}.db")
    with open(legacy_db, "wb"):
        pass  # 空文件等价于空 SQLite 库

    legacy_files = os.path.join(files_dir, legacy)
    os.makedirs(legacy_files, exist_ok=True)
    with open(os.path.join(legacy_files, "old.txt"), "w", encoding="utf-8") as f:
        f.write("legacy")

    manager = KnowledgeManager("a-b", config)
    try:
        slug = agent_storage_slug("a-b")
        assert manager.db_path == os.path.join(db_dir, f"knowledge_{slug}.db")
        assert not os.path.exists(legacy_db)
        assert os.path.exists(manager.db_path)
        assert manager.files_root == os.path.join(files_dir, slug)
        assert not os.path.isdir(legacy_files)
        assert os.path.exists(os.path.join(manager.files_root, "old.txt"))
    finally:
        manager.close()


def test_registry_keys_do_not_collide(tmp_path):
    """A4: 同一 registry 中碰撞 agent 不得复用同一 manager。"""
    registry = KnowledgeRegistry(config=_config(tmp_path), parse_max_workers=1)
    try:
        m1 = registry.get_manager("中文助手")
        m2 = registry.get_manager("日文助手")
        assert m1 is not m2
        assert m1.db_path != m2.db_path
        assert registry.get_manager("中文助手") is m1
    finally:
        registry.close_all()
