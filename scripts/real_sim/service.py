"""真实后端子进程编排：沙盒准备、启动/停止、真实数据快照还原、资源采样、沙盒清理。

与 ``scripts/real_sim/clock.py`` 的分工：
    本模块只负责「进程起停 + 数据隔离 + 隔离区清理」，不承担时间推进逻辑；
    时间推进由 ``ExternalClock`` 对沙盒 SQLite 回拨完成。

安全约束：
    - 沙盒之外的真实 ``data/`` 只做字节级快照/还原（白名单 ``PROTECTED_REAL_FILES``），
      运行期间绝不写入真实 ``data/``；
    - 所有路径锚点由 ``__file__`` 解析为绝对路径，不依赖当前工作目录。
"""

from __future__ import annotations

import hashlib
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx

from scripts.real_sim.contracts import RealSimConfig, ServiceHandle

# 复用系统证书上下文：httpx 默认每次新建 Client 都会加载 certifi（本机约 7s）
_SSL_CONTEXT = ssl.create_default_context()

# 路径锚点：scripts/real_sim/service.py -> 仓库根
_MODULE_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(os.path.dirname(_MODULE_DIR))

# 启动子进程时 cwd 必须为沙盒根（相对路径落沙盒），仓库根经 PYTHONPATH 提供导入
_APP_TARGET = "backend.api.app:app"

# 健康检查路径：优先 /api/health（真实长跑约定），回退 /health（应用根路由）
HEALTH_PATHS: tuple = ("/api/health", "/health")

# 真实数据白名单：字节级快照并支持还原
PROTECTED_REAL_FILES: List[str] = [
    "data/agents.json",
    "data/alarms.db",
    "data/tasks.db",
    "data/cxfc_plugins.db",
]

# 启动子进程时清除全部 CXHMS_* 环境变量，再注入沙盒专用的少数几个。
# 原因：config/env.py 有 CXHMS_* 通配映射（如 CXHMS_MEMORY_WEAVIATE_EMBEDDED、
# CXHMS_GRAPH_ENABLED），环境变量优先级高于 YAML，残留会把沙盒配置覆盖回生产。
ISOLATION_ENV_PREFIX = "CXHMS_"

# 图谱语义检索在沙盒里指向不可达地址：GraphDatabase 会降级到本地模式（SQLite 图仍可用），
# 从而避免在共享 Weaviate 上创建/写入 GraphNode collection。
SANDBOX_GRAPH_URL = "http://127.0.0.1:1"
# gRPC 端口同样指向不可达端口；不能与 HTTP 同端口（weaviate-client 会拒绝）
SANDBOX_GRAPH_GRPC_PORT = 2

# 沙盒 collection 前缀：网络型后端被显式授权时也必须与生产集合区分
SANDBOX_COLLECTION_SUFFIX = "Sandbox"

_SANDBOX_SUBDIRS = ("data", "logs", "audit_snapshots")

# 文件型（本地）向量后端及其依赖模块：缺失时预检拦截，不静默降级为关键词检索
VECTOR_BACKEND_DEPENDENCIES: Dict[str, str] = {
    "milvus_lite": "pymilvus",
    "chroma": "chromadb",
}


def _load_yaml_module():
    """导入 PyYAML；缺失时抛出带安装提示的 ``RuntimeError``。"""
    try:
        import yaml  # 延迟导入，避免模块级硬依赖
    except ImportError as exc:  # pragma: no cover - requirements 保证存在
        raise RuntimeError(
            "缺少 PyYAML，无法生成隔离的沙盒配置：请先 pip install pyyaml"
        ) from exc
    return yaml


def enforce_sandbox_isolation(
    sandbox_config: str,
    backend: str,
    allow_shared: bool = False,
    sandbox_weaviate_url: str = "",
    sandbox_weaviate_grpc_port: int = SANDBOX_GRAPH_GRPC_PORT,
) -> Dict[str, Any]:
    """强制校正沙盒配置的向量相关隔离键（每次准备都执行）。

    - ``memory.vector_backend`` 固定为沙盒后端（默认本地 ``milvus_lite``），
      杜绝复制来的 ``weaviate`` 把向量写进生产 collection；
    - 本地后端的 ``db_path`` 写回 ``data/...``，经 ``CXHMS_DATA_DIR`` 落在沙盒内；
    - ``memory.weaviate.embedded`` 固定 ``false``：内嵌模式在存储层硬编码
      ``./data/weaviate_embedded``（相对仓库根），会写入真实仓库；
    - ``knowledge.vector_enabled`` 关闭，知识库检索退化为 FTS/LIKE；
    - ``graph.weaviate.url`` 默认指向沙盒不可达地址（语义检索降级本地）；
      若提供 ``sandbox_weaviate_url``（方案 B：专用沙盒实例），memory/graph 均指向该实例；
    - 网络型后端（含专用实例）强制给 collection 加 ``Sandbox`` 后缀，避免与生产同名。

    Args:
        sandbox_config: 沙盒内 ``config.yaml`` 路径。
        backend: 目标向量后端（``milvus_lite`` / ``chroma`` / ``weaviate`` 等）。
        allow_shared: 是否已显式授权网络型共享向量库。
        sandbox_weaviate_url: 专用沙盒 Weaviate 地址（空表示无专用实例）。
        sandbox_weaviate_grpc_port: 专用实例 gRPC 端口。

    Returns:
        ``{"vector_backend", "knowledge_vector_enabled", "shared_collection", "graph_semantic_mode"}``。
    """
    yaml = _load_yaml_module()
    data: Dict[str, Any] = {}
    if os.path.exists(sandbox_config):
        with open(sandbox_config, "r", encoding="utf-8") as handle:
            loaded = yaml.safe_load(handle) or {}
        if isinstance(loaded, dict):
            data = loaded

    memory = data.get("memory")
    if not isinstance(memory, dict):
        memory = {}
        data["memory"] = memory
    memory["vector_backend"] = backend
    if backend == "milvus_lite":
        section = memory.get("milvus_lite")
        if not isinstance(section, dict):
            section = {}
            memory["milvus_lite"] = section
        section["db_path"] = "data/milvus_lite.db"
    elif backend == "chroma":
        section = memory.get("chroma")
        if not isinstance(section, dict):
            section = {}
            memory["chroma"] = section
        section["db_path"] = "data/chroma_db"

    weaviate = memory.get("weaviate")
    if not isinstance(weaviate, dict):
        weaviate = {}
        memory["weaviate"] = weaviate
    weaviate["embedded"] = False
    dedicated = str(sandbox_weaviate_url or "").strip()
    if dedicated:
        parsed = urlparse(dedicated)
        weaviate["host"] = parsed.hostname or "127.0.0.1"
        weaviate["port"] = int(parsed.port or 8090)
        weaviate["grpc_port"] = int(sandbox_weaviate_grpc_port)
    shared_collection = str(backend) in ("weaviate", "qdrant", "milvus")
    if shared_collection:
        base = str(weaviate.get("schema_class") or "CXHMSMemory")
        if not base.endswith(SANDBOX_COLLECTION_SUFFIX):
            weaviate["schema_class"] = f"{base}{SANDBOX_COLLECTION_SUFFIX}"

    knowledge = data.get("knowledge")
    if not isinstance(knowledge, dict):
        knowledge = {}
        data["knowledge"] = knowledge
    knowledge["vector_enabled"] = False
    if shared_collection:
        prefix = str(knowledge.get("collection_prefix") or "CXHMSKnowledge")
        if not prefix.endswith(SANDBOX_COLLECTION_SUFFIX):
            knowledge["collection_prefix"] = f"{prefix}{SANDBOX_COLLECTION_SUFFIX}"

    # 图谱通道：有专用沙盒实例则指向它（真实语义检索）；否则指向不可达地址，
    # GraphDatabase 连接失败后降级本地模式（SQLite 图仍可用），避免写共享 GraphNode。
    graph = data.get("graph")
    if not isinstance(graph, dict):
        graph = {}
        data["graph"] = graph
    graph_weaviate = graph.get("weaviate")
    if not isinstance(graph_weaviate, dict):
        graph_weaviate = {}
        graph["weaviate"] = graph_weaviate
    graph_weaviate["url"] = dedicated or SANDBOX_GRAPH_URL
    graph_weaviate["grpc_port"] = int(
        sandbox_weaviate_grpc_port if dedicated else SANDBOX_GRAPH_GRPC_PORT
    )

    with open(sandbox_config, "w", encoding="utf-8") as handle:
        yaml.safe_dump(data, handle, allow_unicode=True, sort_keys=False)
    return {
        "vector_backend": backend,
        "knowledge_vector_enabled": False,
        "shared_collection": shared_collection and (allow_shared or bool(dedicated)),
        "graph_semantic_mode": "dedicated" if dedicated else "local_degraded",
    }


# --------------------------------------------------------------------------- #
# 内部工具
# --------------------------------------------------------------------------- #


def _resolve_repo_root(repo_root: Optional[str] = None) -> str:
    """解析仓库根：显式传入优先，否则用模块路径推导的 ``REPO_ROOT``。"""
    return os.path.abspath(repo_root) if repo_root else REPO_ROOT


def _parse_port(base_url: str) -> int:
    """从 base_url 解析端口，缺省回退 8001（config/default.yaml 的后端端口）。"""
    parsed = urlparse(base_url or "")
    return parsed.port or 8001


def _tail(path: str, lines: int = 40, max_bytes: int = 262144) -> str:
    """读取日志文件最后 ``lines`` 行（只读尾部，避免大日志全量加载）。"""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - max_bytes))
            content = handle.read()
    except OSError:
        return ""
    text = content.decode("utf-8", errors="replace").splitlines()
    return "\n".join(text[-lines:])


def _sha256_bytes(content: Optional[bytes]) -> Optional[str]:
    """对字节内容求 sha256；``None`` 表示文件当时不存在。"""
    if content is None:
        return None
    return hashlib.sha256(content).hexdigest()


# --------------------------------------------------------------------------- #
# 沙盒准备 / 清理
# --------------------------------------------------------------------------- #


def prepare_sandbox(config: RealSimConfig, repo_root: Optional[str] = None) -> str:
    """准备隔离沙盒并返回沙盒根路径。

    - 在 ``config.data_root`` 下创建 ``data/``、``logs/``、``audit_snapshots/``；
      ``config.data_root`` 为空时在系统临时目录下新建一个沙盒；
    - 复制 ``<repo>/config/default.yaml`` 为 ``<sandbox>/config.yaml``（已存在则不覆盖），
      随后**每次**强制校正隔离键（``memory.vector_backend`` 等，见
      :func:`enforce_sandbox_isolation`），防止生产向量库被写入；
    - 若 ``<repo>/data/agents.json`` 存在，复制为 ``<sandbox>/data/agents.json`` 作为种子
      （源文件只读，不修改）。

    Args:
        config: 长跑配置，使用其中的 ``data_root`` 与 ``sandbox_vector_backend``。
        repo_root: 仓库根（测试注入假仓库用）；缺省用模块推导的真实仓库根。

    Returns:
        沙盒根目录绝对路径。
    """
    root = _resolve_repo_root(repo_root)
    if config.data_root:
        sandbox_root = os.path.abspath(config.data_root)
        os.makedirs(sandbox_root, exist_ok=True)
    else:
        sandbox_root = tempfile.mkdtemp(prefix="cxhms_real_sim_")

    for sub in _SANDBOX_SUBDIRS:
        os.makedirs(os.path.join(sandbox_root, sub), exist_ok=True)

    sandbox_config = os.path.join(sandbox_root, "config.yaml")
    source_config = os.path.join(root, "config", "default.yaml")
    if not os.path.exists(sandbox_config) and os.path.exists(source_config):
        shutil.copy2(source_config, sandbox_config)
    backend = str(getattr(config, "sandbox_vector_backend", "") or "milvus_lite")
    enforce_sandbox_isolation(
        sandbox_config,
        backend,
        bool(getattr(config, "allow_shared_vector_store", False)),
        str(getattr(config, "sandbox_weaviate_url", "") or ""),
        int(getattr(config, "sandbox_weaviate_grpc_port", SANDBOX_GRAPH_GRPC_PORT) or 0),
    )

    seed_agents = os.path.join(root, "data", "agents.json")
    sandbox_agents = os.path.join(sandbox_root, "data", "agents.json")
    if os.path.exists(seed_agents) and not os.path.exists(sandbox_agents):
        shutil.copy2(seed_agents, sandbox_agents)

    return sandbox_root


def cleanup_sandbox(sandbox_root: str, keep: bool = False) -> Dict[str, Any]:
    """清理沙盒：``keep=False`` 时删除整个沙盒目录。

    删除采用 ``shutil.rmtree(ignore_errors=True)``，失败不抛异常而是记录到 ``errors``。
    为避免误删，拒绝删除仓库根、其父目录以及真实数据目录 ``<repo>/data``（含子路径）。

    Returns:
        ``{"path", "kept", "removed", "errors"}``。
    """
    result: Dict[str, Any] = {
        "path": sandbox_root or "",
        "kept": bool(keep),
        "removed": False,
        "errors": [],
    }
    if not sandbox_root:
        result["errors"].append("sandbox_root 为空，跳过清理")
        return result
    target = os.path.abspath(sandbox_root)
    if keep:
        return result
    if target in (REPO_ROOT, os.path.dirname(REPO_ROOT)):
        result["errors"].append(f"拒绝删除仓库根目录: {target}")
        return result
    real_data = os.path.join(REPO_ROOT, "data")
    if target == real_data or target.startswith(real_data + os.sep):
        result["errors"].append(f"拒绝删除真实数据目录: {target}")
        return result

    shutil.rmtree(target, ignore_errors=True)
    if os.path.exists(target):
        result["errors"].append(f"沙盒目录未能完全删除: {target}")
    else:
        result["removed"] = True
    return result


# --------------------------------------------------------------------------- #
# 子进程启动 / 停止
# --------------------------------------------------------------------------- #


def _wait_until_ready(
    handle: ServiceHandle, timeout_s: float = 120.0, interval_s: float = 1.0
) -> None:
    """轮询健康检查直到后端就绪；超时抛异常并附带日志最后 40 行。"""
    urls = [handle.base_url + path for path in HEALTH_PATHS]
    deadline = time.monotonic() + timeout_s
    with httpx.Client(timeout=5.0, trust_env=False, verify=_SSL_CONTEXT) as client:
        while True:
            process = handle.process
            if process is not None and process.poll() is not None:
                raise RuntimeError(
                    f"后端子进程提前退出 (returncode={process.returncode})。"
                    f"日志尾部:\n{_tail(handle.log_path)}"
                )
            for url in urls:
                try:
                    response = client.get(url)
                except Exception:
                    continue
                if 200 <= response.status_code < 300:
                    return
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"后端健康检查超时（{timeout_s:.0f}s，已尝试 {urls}）。"
                    f"日志尾部:\n{_tail(handle.log_path)}"
                )
            time.sleep(interval_s)


def _port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    """判断本机端口是否已被监听（连接成功即视为被占用）。"""
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(0.5)
    try:
        return sock.connect_ex((host, int(port))) == 0
    except OSError:
        return False
    finally:
        sock.close()


def build_backend_env(
    sandbox_root: str,
    graph_url: str = "",
    graph_grpc_port: int = 0,
) -> Dict[str, str]:
    """构造后端子进程环境变量：隔离优先，只注入沙盒专用键。

    先删除**所有** ``CXHMS_*`` 变量（含 ``CXHMS_MEMORY_WEAVIATE_EMBEDDED`` 等通配映射），
    再注入 ``CXHMS_DATA_DIR`` / ``CXHMS_CONFIG_PATH`` / ``PYTHONUNBUFFERED``；
    同时覆盖图谱环境回退分支使用的无前缀变量（``WEAVIATE_URL`` / ``WEAVIATE_GRPC_PORT``），
    并清除 ``WEAVIATE_API_KEY`` / ``GRAPH_DATABASE_PATH``，并把仓库根加入 ``PYTHONPATH``
    （子进程 cwd 为沙盒，需能 import ``backend``）。

    **失败关闭**：仅通过环境变量注入的部署密钥（如 ``CXHMS_LLM_API_KEY``）在沙盒内不生效，
    沙盒只认 ``<sandbox>/config.yaml``；这是有意为之，避免长跑误用生产凭据。

    Args:
        sandbox_root: 沙盒根目录。
        graph_url: 覆盖无前缀 ``WEAVIATE_URL`` 的地址（专用沙盒实例；空则不可达地址）。
        graph_grpc_port: 覆盖 ``WEAVIATE_GRPC_PORT`` 的端口（0 表示用默认不可达端口）。

    Returns:
        可直接传给 ``subprocess.Popen(env=...)`` 的独立字典。
    """
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(ISOLATION_ENV_PREFIX)
    }
    env["CXHMS_DATA_DIR"] = os.path.join(sandbox_root, "data")
    env["CXHMS_CONFIG_PATH"] = os.path.join(sandbox_root, "config.yaml")
    env["PYTHONUNBUFFERED"] = "1"
    # 图谱配置的环境回退分支（backend/core/graph/config.py::_load_config_from_env）
    # 使用无前缀变量；残留会把图谱语义检索与服务库路径打回生产，必须显式覆盖。
    env["WEAVIATE_URL"] = str(graph_url or "").strip() or SANDBOX_GRAPH_URL
    env["WEAVIATE_GRPC_PORT"] = str(
        int(graph_grpc_port) if int(graph_grpc_port or 0) > 0 else SANDBOX_GRAPH_GRPC_PORT
    )
    env.pop("WEAVIATE_API_KEY", None)
    env.pop("GRAPH_DATABASE_PATH", None)
    existing = env.get("PYTHONPATH", "")
    parts = [REPO_ROOT]
    if existing and REPO_ROOT not in existing.split(os.pathsep):
        parts.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


def start_backend(config: RealSimConfig, sandbox_root: str) -> ServiceHandle:
    """以子进程启动真实后端并等待健康检查通过。

    - **启动前端口独占校验**：端口已被占用即抛异常，杜绝「健康检查命中既有生产后端、
      长跑请求全部绕过沙盒」的路径；
    - 命令：``python -m uvicorn backend.api.app:app --host 127.0.0.1 --port <port> --log-level info``；
    - 环境变量：见 :func:`build_backend_env`（清除全部 ``CXHMS_*`` 后注入沙盒键）；
    - **子进程 cwd 为沙盒根**：后端内任何相对路径（``logs/app.log`` 等）都落在沙盒内；
    - stdout/stderr 重定向到 ``<sandbox>/logs/backend.log``；
    - 启动失败会先停止子进程再抛异常（日志尾部已在异常消息中）。

    Returns:
        ``ServiceHandle``，其中 ``data_root`` 为沙盒内的 ``data/`` 目录。
    """
    port = _parse_port(config.backend_base_url)
    base_url = f"http://127.0.0.1:{port}"
    if _port_in_use(port):
        raise RuntimeError(
            f"端口 {port} 已被占用：请先停止既有后端再启动真实长跑。"
            "否则健康检查会命中既有进程，长跑将绕过沙盒隔离写入真实数据。"
        )
    data_dir = os.path.join(sandbox_root, "data")
    log_path = os.path.join(sandbox_root, "logs", "backend.log")
    os.makedirs(data_dir, exist_ok=True)
    os.makedirs(os.path.dirname(log_path), exist_ok=True)

    env = build_backend_env(
        sandbox_root,
        str(getattr(config, "sandbox_weaviate_url", "") or ""),
        int(getattr(config, "sandbox_weaviate_grpc_port", 0) or 0),
    )

    command = [
        sys.executable,
        "-m",
        "uvicorn",
        _APP_TARGET,
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--log-level",
        "info",
    ]

    with open(log_path, "wb") as log_file:
        process = subprocess.Popen(
            command,
            cwd=os.path.abspath(sandbox_root),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )

    handle = ServiceHandle(
        base_url=base_url,
        data_root=data_dir,
        pid=process.pid,
        log_path=log_path,
        process=process,
    )
    try:
        _wait_until_ready(handle, timeout_s=120.0)
    except Exception:
        stop_backend(handle, timeout_s=10.0)
        raise
    return handle


def stop_backend(handle: ServiceHandle, timeout_s: float = 30.0) -> Dict[str, Any]:
    """停止后端子进程：terminate（POSIX 为 SIGTERM）→ 等待 → 超时 kill。幂等。

    Returns:
        ``{"pid", "stopped", "already_exited", "forced_kill", "returncode"}``。
    """
    process = getattr(handle, "process", None)
    info: Dict[str, Any] = {
        "pid": getattr(handle, "pid", None),
        "stopped": False,
        "already_exited": False,
        "forced_kill": False,
        "returncode": None,
    }
    if process is None:
        info["already_exited"] = True
        return info
    if process.poll() is not None:
        info["already_exited"] = True
        info["returncode"] = process.returncode
        return info

    try:
        process.terminate()
    except OSError:
        pass

    try:
        process.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        info["forced_kill"] = True
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=10.0)
        except subprocess.TimeoutExpired:
            pass

    info["stopped"] = True
    info["returncode"] = process.returncode
    return info


# --------------------------------------------------------------------------- #
# 真实数据快照 / 还原
# --------------------------------------------------------------------------- #


def _iter_data_db_files(root: str) -> List[str]:
    """枚举真实 ``data/`` 下所有 ``*.db``（相对路径，正斜杠）。"""
    data_root = os.path.join(root, "data")
    found: List[str] = []
    for base, _dirs, files in os.walk(data_root):
        for name in files:
            if not name.lower().endswith(".db"):
                continue
            full = os.path.join(base, name)
            found.append(os.path.relpath(full, root).replace(os.sep, "/"))
    return sorted(found)


def _hash_file(path: str) -> Optional[str]:
    """流式计算文件 sha256（不把大文件读入内存）；文件不存在返回 ``None``。"""
    if not os.path.exists(path):
        return None
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _dir_fingerprint(path: str) -> Dict[str, Any]:
    """目录指纹：文件数与总字节（目录不存在返回 ``existed=False``）。"""
    if not os.path.isdir(path):
        return {"existed": False, "files": 0, "bytes": 0}
    count = 0
    total = 0
    for base, _dirs, files in os.walk(path):
        for name in files:
            count += 1
            try:
                total += os.path.getsize(os.path.join(base, name))
            except OSError:
                continue
    return {"existed": True, "files": count, "bytes": total}


def snapshot_real_data(repo_root: str) -> Dict[str, Any]:
    """对真实 ``data/`` 做运行前快照。

    - 白名单文件（``PROTECTED_REAL_FILES``）保留原始字节，支持还原；
    - 其余 ``data/**/*.db`` 只记录流式 sha256（用于事后证明「未被写入」），不保留内容、
      不参与还原，避免把大库读进内存；
    - 向量目录（chroma / embedded weaviate）记录文件数与总字节指纹。

    Returns:
        ``{"repo_root", "files": {相对路径: {...}}, "dirs": {相对路径: 指纹}}``。
    """
    root = _resolve_repo_root(repo_root)
    files: Dict[str, Dict[str, Any]] = {}
    protected = set(PROTECTED_REAL_FILES)
    targets = list(PROTECTED_REAL_FILES)
    targets.extend(item for item in _iter_data_db_files(root) if item not in protected)

    for relative in targets:
        path = os.path.join(root, relative)
        restorable = relative in protected
        content: Optional[bytes] = None
        if restorable and os.path.exists(path):
            with open(path, "rb") as handle:
                content = handle.read()
        files[relative] = {
            "existed": os.path.exists(path),
            "sha256": _sha256_bytes(content) if restorable else _hash_file(path),
            "size": os.path.getsize(path) if os.path.exists(path) else 0,
            "content": content,
            "restorable": restorable,
        }

    dirs = {
        "data/chroma_db": _dir_fingerprint(os.path.join(root, "data", "chroma_db")),
        "data/weaviate_embedded": _dir_fingerprint(
            os.path.join(root, "data", "weaviate_embedded")
        ),
    }
    return {"repo_root": root, "files": files, "dirs": dirs}


def restore_real_data(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """按快照还原白名单文件；非白名单只报告是否变化，不写回。

    快照中不存在、运行后却出现的文件不删除（避免不可逆删除真实数据），
    以 ``changed=True, restored=False`` 提示人工确认。

    Returns:
        ``{相对路径: {"existed", "changed", "restored"}}``。
    """
    root = _resolve_repo_root(snapshot.get("repo_root"))
    files: Dict[str, Dict[str, Any]] = snapshot.get("files", {})
    result: Dict[str, Any] = {}

    for relative, meta in files.items():
        path = os.path.join(root, relative)
        existed = bool(meta.get("existed"))
        content: Optional[bytes] = meta.get("content")
        current: Optional[bytes] = None
        if os.path.exists(path):
            with open(path, "rb") as handle:
                current = handle.read()

        changed = False
        restored = False
        restorable = bool(meta.get("restorable", content is not None or existed))
        if existed:
            if restorable:
                changed = current != content
                if changed:
                    parent = os.path.dirname(path)
                    if parent:
                        os.makedirs(parent, exist_ok=True)
                    with open(path, "wb") as handle:
                        handle.write(content or b"")
                    restored = True
            else:
                changed = _hash_file(path) != meta.get("sha256")
        else:
            changed = current is not None

        result[relative] = {
            "existed": existed,
            "changed": changed,
            "restored": restored,
            "note": "" if existed else "快照时不存在，保留运行中新建文件",
        }
    return result


# --------------------------------------------------------------------------- #
# 资源采样
# --------------------------------------------------------------------------- #


def sample_resources(handle: ServiceHandle) -> Dict[str, Any]:
    """采样后端进程 CPU/内存（psutil 可选依赖，缺失时返回 None 并说明）。"""
    try:
        import psutil  # 可选依赖
    except ImportError:
        return {"cpu_percent": None, "rss_mb": None, "note": "psutil 未安装"}

    pid = getattr(handle, "pid", None)
    if not pid:
        return {"cpu_percent": None, "rss_mb": None, "note": "句柄无 pid"}

    try:
        process = psutil.Process(pid)
        with process.oneshot():
            cpu_percent = process.cpu_percent(interval=0.1)
            rss_mb = process.memory_info().rss / (1024 * 1024)
    except Exception as exc:  # 进程已退出或无权限
        return {"cpu_percent": None, "rss_mb": None, "note": f"psutil 采样失败: {exc}"}

    return {"cpu_percent": round(cpu_percent, 2), "rss_mb": round(rss_mb, 2)}
