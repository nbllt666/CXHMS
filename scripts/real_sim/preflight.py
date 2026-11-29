"""真实长跑前置检查：服务在线探测 + 离线静态检查。

两套入口：
    - ``check_services(config)``：联网轻量判活（httpx，严格超时，总耗时 <= 10s）；
    - ``static_check(config)``：完全离线，只校验 URL/端口格式与 data_root 父目录可写性。

所有探测只做「连通性」判定，绝不触发耗时生成或内容请求；健康检查接受正确端点返回的
400/404/405/422 视为「服务在线」（与 AC 范式 health_check 口径一致）。
"""

from __future__ import annotations

import os
import socket
import ssl
import time
import unicodedata
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from scripts.real_sim.contracts import RealSimConfig

try:  # httpx 为可选依赖：仅联网检查路径需要
    import httpx
except ImportError:  # pragma: no cover - 环境缺依赖时的降级路径
    httpx = None  # type: ignore[assignment]

# 复用系统证书上下文：httpx 默认每次新建 Client 都会加载 certifi（本机约 7s）
_SSL_CONTEXT = ssl.create_default_context()

try:  # PyYAML 为可选依赖：缺失时退化为按行扫描 vector_backend
    import yaml
except ImportError:  # pragma: no cover - 环境缺依赖时的降级路径
    yaml = None  # type: ignore[assignment]

# 仓库根：本文件位于 <repo>/scripts/real_sim/preflight.py
_REPO_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)

# 全流程总预算（秒）：任何单次探测都不得突破该 deadline
TOTAL_DEADLINE_S = 10.0
# 单项超时（秒）
BACKEND_TIMEOUT_S = 3.0
LLM_TIMEOUT_S = 3.0
TCP_TIMEOUT_S = 2.0
# 视为「服务在线」的 HTTP 状态码（含「端点存在但方法/参数不对」的情况）
ONLINE_STATUS_CODES = frozenset({200, 400, 404, 405, 422})

HINT_BACKEND = (
    "真实长跑会自行拉起后端：请先停掉占用该端口的既有后端（例如 "
    "python -m uvicorn backend.api.app:app --host 127.0.0.1 --port 8001），"
    "否则长跑会附着到既有进程并绕过沙盒隔离"
)
HINT_LLM = (
    "请先启动 vLLM：scripts/start_vllm.ps1（默认 http://127.0.0.1:8002）；"
    "或改用 Ollama / 其他 OpenAI 兼容端点"
)
HINT_EMBEDDING = (
    "请先启动 Embedding 服务（默认 vLLM Qwen3-Embedding @ http://127.0.0.1:8101）；"
    "或留空 --embedding-base-url 跳过该项"
)
HINT_VECTOR = (
    "请先启动 Weaviate：docker run -p 8090:8080 -p 50061:50051 "
    "semitechnologies/weaviate；或修改 --vector-host / --vector-port"
)

# 本地（进程内/文件型）向量后端白名单：其余实现一律视为网络型共享向量库
LOCAL_VECTOR_BACKENDS = frozenset({"chroma", "milvus_lite"})
# 网络型（共享）向量后端：默认拒绝，必须 --allow-shared-vector-store
NETWORK_VECTOR_BACKENDS = frozenset({"weaviate", "qdrant", "milvus"})

# 本地后端 → 依赖模块名（缺失时不能静默降级）
LOCAL_BACKEND_MODULES = {"milvus_lite": "pymilvus", "chroma": "chromadb"}

HINT_VECTOR_ISOLATION = (
    "两条出路：① 改为本地后端（--sandbox-vector-backend milvus_lite 或 chroma，"
    "数据落在沙盒目录）；② 显式加 --allow-shared-vector-store 声明风险自担"
)


class _Deadline:
    """总耗时闸门：把剩余预算收敛为单项超时上限。"""

    def __init__(self, total: float) -> None:
        self._end = time.monotonic() + total

    def remaining(self) -> float:
        """返回剩余预算秒数（不小于 0）。"""
        return max(0.0, self._end - time.monotonic())

    def timeout(self, wanted: float) -> float:
        """返回本次探测实际可用的超时（取 wanted 与剩余预算的较小值）。"""
        return max(0.05, min(wanted, self.remaining()))

    def exhausted(self) -> bool:
        """剩余预算是否已耗尽。"""
        return self.remaining() <= 0.0


def _require_httpx() -> Any:
    """确保 httpx 可用。

    Raises:
        RuntimeError: 未安装 httpx 时抛出，附中文安装提示。
    """
    if httpx is None:
        raise RuntimeError(
            "缺少 httpx 依赖，无法执行联网前置检查：请先 pip install httpx，"
            "或改用 --plan-only 走离线静态检查"
        )
    return httpx


def _result(name: str, target: str, ok: bool, status: str, hint: str) -> Dict[str, Any]:
    """构造单条检查结果的统一字典。

    Args:
        name: 检查项名称。
        target: 被检查的地址/路径。
        ok: 是否通过。
        status: 状态描述（中文，如「在线（200）」「连接失败」）。
        hint: 失败时的中文处置建议。

    Returns:
        ``{name, target, ok, status, hint}``。
    """
    return {"name": name, "target": target, "ok": ok, "status": status, "hint": hint}


# --------------------------------------------------------------------------- #
# 联网判活
# --------------------------------------------------------------------------- #


def check_services(config: RealSimConfig) -> List[Dict[str, Any]]:
    """联网轻量判活：后端 / LLM / Embedding / 向量库。

    Args:
        config: 真实长跑配置。

    Returns:
        每项形如 ``{name, target, ok, status, hint}`` 的结果列表。

    Raises:
        RuntimeError: 缺少 httpx 时抛出。
    """
    _require_httpx()
    deadline = _Deadline(TOTAL_DEADLINE_S)

    results = [
        _check_backend(config, deadline),
        _check_http_endpoint(
            name="LLM 服务",
            url=config.llm_base_url,
            deadline=deadline,
            timeout=BACKEND_TIMEOUT_S,
            hint=HINT_LLM,
        ),
    ]

    if str(config.embedding_base_url).strip():
        results.append(
            _check_http_endpoint(
                name="Embedding 服务",
                url=config.embedding_base_url,
                deadline=deadline,
                timeout=BACKEND_TIMEOUT_S,
                hint=HINT_EMBEDDING,
            )
        )

    results.append(_check_sandbox_vector_backend(config))
    results.append(_check_tcp(config, deadline))
    return results


def sandbox_vector_backend(config: RealSimConfig) -> str:
    """返回沙盒记忆向量后端名（缺省 ``milvus_lite``，小写）。"""
    return str(getattr(config, "sandbox_vector_backend", "") or "milvus_lite").strip().lower()


def _module_available(name: str) -> bool:
    """判断依赖模块是否可导入（不实际导入，避免触发副作用）。"""
    import importlib.util

    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):  # 模块名非法或父包缺失
        return False


def _check_sandbox_vector_backend(
    config: RealSimConfig, require_dependency: bool = True
) -> Dict[str, Any]:
    """校验沙盒向量后端是否可用于隔离长跑（本地依赖 / 网络授权）。

    本地后端：依赖模块缺失时，``require_dependency=True`` 判 FAIL（真实长跑不静默降级），
    ``False`` 时只作提示（plan-only / 干跑仍可预览）；网络型后端：提供
    ``--sandbox-weaviate-url`` 且地址不同于生产时视为专用实例放行，否则必须
    ``--allow-shared-vector-store``，防止写入生产 collection。
    """
    backend = sandbox_vector_backend(config)
    allow_shared = bool(getattr(config, "allow_shared_vector_store", False))
    if backend in LOCAL_VECTOR_BACKENDS:
        module = LOCAL_BACKEND_MODULES.get(backend, backend)
        if _module_available(module):
            return _result(
                "沙盒向量后端",
                backend,
                True,
                f"本地文件型（落在沙盒 data/，依赖 {module} 已安装）",
                "",
            )
        missing_note = (
            f"本地后端依赖 {module} 未安装：语义检索将不可用（关键词检索仍可用）"
        )
        install_hint = f"请先 pip install {module}；或改用依赖已安装的本地后端"
        if require_dependency:
            return _result(
                "沙盒向量后端", backend, False, f"本地后端依赖 {module} 未安装", install_hint
            )
        return _result("沙盒向量后端", backend, True, missing_note, install_hint)
    if backend in NETWORK_VECTOR_BACKENDS:
        dedicated = str(getattr(config, "sandbox_weaviate_url", "") or "").strip()
        production = f"{config.vector_host}:{config.vector_port}"
        if dedicated:
            parsed = urlparse(dedicated)
            target = f"{parsed.hostname or '127.0.0.1'}:{parsed.port or 8090}"
            if target == production:
                return _result(
                    "沙盒向量后端",
                    target,
                    False,
                    "专用实例地址与生产向量库地址相同",
                    "请为长跑单独启动一套 Weaviate（不同端口），或改用本地后端",
                )
            return _result(
                "沙盒向量后端",
                target,
                True,
                "专用沙盒 Weaviate（与生产隔离；collection 另加 Sandbox 后缀）",
                "",
            )
        if allow_shared:
            return _result(
                "沙盒向量后端",
                backend,
                True,
                "网络型共享库（已显式 --allow-shared-vector-store，风险自担）",
                "",
            )
        return _result(
            "沙盒向量后端", backend, False, "网络型后端未获授权（会写入生产向量库）", HINT_VECTOR_ISOLATION
        )
    return _result(
        "沙盒向量后端", backend, False, f"未知后端：{backend or '(空)'}", HINT_VECTOR_ISOLATION
    )


def _check_backend(config: RealSimConfig, deadline: _Deadline) -> Dict[str, Any]:
    """校验后端端口**空闲**（真实长跑会自行拉起后端，不复用既有进程）。

    只看端口占用，不请求 ``/api/health``：若既有后端在跑，长跑的请求会绕过沙盒
    写进真实数据；因此「端口被占用」是失败态，而不是可用态。
    """
    base = str(config.backend_base_url).rstrip("/")
    parsed = urlparse(base)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 8001
    target = f"{host}:{port}"
    if deadline.exhausted():
        return _result("后端端口", target, False, "总耗时预算已耗尽，跳过", HINT_BACKEND)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(deadline.timeout(TCP_TIMEOUT_S))
    try:
        in_use = sock.connect_ex((host, port)) == 0
    except OSError:
        in_use = False
    finally:
        sock.close()

    if in_use:
        return _result(
            "后端端口",
            target,
            False,
            "端口已被占用（长跑需独占端口，避免附着既有后端）",
            HINT_BACKEND,
        )
    return _result("后端端口", target, True, "空闲，可供长跑自建后端", "")


def _check_http_endpoint(
    name: str,
    url: str,
    deadline: _Deadline,
    timeout: float,
    hint: str,
) -> Dict[str, Any]:
    """对 LLM / Embedding 基址发一次极轻量请求判活。

    先 GET（不跟随重定向）；若连接层失败，最多再尝试一次 POST 空体，
    避免部分服务只接受 POST 而被误判为离线。

    Args:
        name: 检查项名称。
        url: 目标基址。
        deadline: 总耗时闸门。
        timeout: 单项期望超时（秒）。
        hint: 失败提示。

    Returns:
        单条检查结果。
    """
    target = str(url).strip()
    if not target:
        return _result(name, target, False, "未配置地址", hint)
    if deadline.exhausted():
        return _result(name, target, False, "总耗时预算已耗尽，跳过", hint)

    fail_reason = ""
    for method in ("GET", "POST"):
        if deadline.exhausted():
            fail_reason = fail_reason or "总耗时预算已耗尽"
            break
        try:
            with httpx.Client(
                timeout=deadline.timeout(timeout),
                follow_redirects=False,
                trust_env=False,  # 本机服务不得走系统代理
                verify=_SSL_CONTEXT,
            ) as client:
                if method == "GET":
                    response = client.get(target)
                else:
                    response = client.post(target, json={})
        except Exception as exc:
            fail_reason = f"{method} 连接失败：{_brief(exc)}"
            continue

        if response.status_code in ONLINE_STATUS_CODES:
            return _result(
                name, target, True, f"在线（{method} {response.status_code}）", ""
            )
        fail_reason = f"{method} 返回 {response.status_code}"

    return _result(name, target, False, fail_reason or "无响应", hint)


def _check_tcp(config: RealSimConfig, deadline: _Deadline) -> Dict[str, Any]:
    """TCP 连接向量库端口判活。

    Args:
        config: 真实长跑配置。
        deadline: 总耗时闸门。

    Returns:
        单条检查结果。
    """
    host = str(config.vector_host).strip()
    port = int(config.vector_port)
    backend = sandbox_vector_backend(config)
    dedicated = str(getattr(config, "sandbox_weaviate_url", "") or "").strip()
    if dedicated:
        parsed = urlparse(dedicated)
        host = parsed.hostname or "127.0.0.1"
        port = int(parsed.port or 8090)
    target = f"{host}:{port}"
    if backend in LOCAL_VECTOR_BACKENDS:
        return _result(
            "向量库 Weaviate",
            target,
            True,
            f"跳过：沙盒使用本地后端 {backend}（不连接共享向量库）",
            "",
        )
    if not host:
        return _result("向量库 Weaviate", target, False, "未配置主机", HINT_VECTOR)
    if deadline.exhausted():
        return _result("向量库 Weaviate", target, False, "总耗时预算已耗尽，跳过", HINT_VECTOR)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(deadline.timeout(TCP_TIMEOUT_S))
    try:
        sock.connect((host, port))
    except Exception as exc:
        return _result(
            "向量库 Weaviate", target, False, f"端口不可达：{_brief(exc)}", HINT_VECTOR
        )
    finally:
        sock.close()
    return _result("向量库 Weaviate", target, True, "端口可达", "")


def _brief(exc: Exception) -> str:
    """把异常压缩成单行短描述（避免超长堆栈污染终端）。

    Args:
        exc: 捕获到的异常。

    Returns:
        异常类名与首行消息。
    """
    text = str(exc).strip().splitlines()
    message = text[0] if text else ""
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__


def assert_ready(results: List[Dict[str, Any]]) -> None:
    """要求全部检查项通过。

    Args:
        results: ``check_services`` / ``static_check`` 的结果列表。

    Raises:
        RuntimeError: 任一检查项失败时抛出，消息中逐项列出缺失服务与期望地址。
    """
    failed = [item for item in results if not item["ok"]]
    if not failed:
        return

    lines = [f"前置检查未通过：{len(failed)}/{len(results)} 项不可用"]
    for item in failed:
        lines.append(f"  - {item['name']} @ {item['target']}（{item['status']}）")
        if item.get("hint"):
            lines.append(f"    提示：{item['hint']}")
    raise RuntimeError("\n".join(lines))


# --------------------------------------------------------------------------- #
# 离线静态检查
# --------------------------------------------------------------------------- #


def static_check(
    config: RealSimConfig, require_vector_dependency: bool = True
) -> List[Dict[str, Any]]:
    """离线静态检查：URL/端口格式 + 沙盒向量后端 + data_root 可写性（不联网、不建目录）。

    Args:
        config: 真实长跑配置。
        require_vector_dependency: 为 ``False``（plan-only / 干跑）时，本地向量后端
            依赖缺失只作提示不判失败；真实长跑必须为 ``True``。

    Returns:
        每项形如 ``{name, target, ok, status, hint}`` 的结果列表。
    """
    results: List[Dict[str, Any]] = []

    for name, url, hint in (
        ("后端 API 地址", config.backend_base_url, HINT_BACKEND),
        ("LLM 地址", config.llm_base_url, HINT_LLM),
    ):
        ok, status = _validate_url(url)
        results.append(_result(name, str(url), ok, status, "" if ok else f"期望 http(s) 地址；{hint}"))

    embedding = str(config.embedding_base_url).strip()
    if embedding:
        ok, status = _validate_url(embedding)
        results.append(
            _result("Embedding 地址", embedding, ok, status, "" if ok else HINT_EMBEDDING)
        )
    else:
        results.append(
            _result("Embedding 地址", "(未配置)", True, "未配置，联网检查时将跳过", "")
        )

    results.append(
        _check_sandbox_vector_backend(config, require_dependency=require_vector_dependency)
    )

    host = str(config.vector_host).strip()
    port = config.vector_port
    dedicated = str(getattr(config, "sandbox_weaviate_url", "") or "").strip()
    if dedicated:
        parsed = urlparse(dedicated)
        host = parsed.hostname or ""
        port = parsed.port or 0
    if sandbox_vector_backend(config) in LOCAL_VECTOR_BACKENDS:
        results.append(
            _result(
                "向量库地址",
                f"{host}:{port}",
                True,
                f"跳过：沙盒使用本地后端 {sandbox_vector_backend(config)}",
                "",
            )
        )
    elif not host:
        results.append(
            _result("向量库地址", f":{port}", False, "主机为空", HINT_VECTOR)
        )
    elif not isinstance(port, int) or not 1 <= port <= 65535:
        results.append(
            _result("向量库地址", f"{host}:{port}", False, f"端口越界：{port}", HINT_VECTOR)
        )
    else:
        results.append(_result("向量库地址", f"{host}:{port}", True, "格式合法", ""))

    results.append(_check_data_root(config.data_root))
    return results


def _validate_url(url: str) -> tuple[bool, str]:
    """校验 URL 的协议、主机与端口格式。

    Args:
        url: 待校验地址。

    Returns:
        ``(是否合法, 中文状态描述)``。
    """
    text = str(url or "").strip()
    if not text:
        return False, "地址为空"
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https"):
        return False, f"协议不合法：{parsed.scheme or '(缺失)'}（仅支持 http/https）"
    if not parsed.hostname:
        return False, "缺少主机名"
    try:
        port = parsed.port
    except ValueError:
        return False, "端口不合法（必须是 1-65535 的整数）"
    if port is not None and not 1 <= port <= 65535:
        return False, f"端口越界：{port}"
    return True, f"格式合法（{parsed.scheme}://{parsed.hostname}:{port or '默认端口'}）"


def _check_data_root(data_root: str, repo_root: Optional[str] = None) -> Dict[str, Any]:
    """判断 data_root 是否可安全作为沙盒（不创建任何目录）。

    负向校验优先：拒绝仓库根、仓库根父目录、``<repo>/data`` 及其子路径，
    避免误把真实数据目录当作沙盒。

    Args:
        data_root: 沙盒数据目录。
        repo_root: 仓库根（测试可注入假仓库）；缺省用模块路径推导的仓库根。

    Returns:
        单条检查结果。
    """
    raw = str(data_root or "").strip()
    if not raw:
        return _result(
            "沙盒数据目录", "(空)", False, "未指定 data_root", "请通过 --data-root 指定目录"
        )

    path = os.path.abspath(raw)
    rejected = _rejected_data_root(path, repo_root)
    if rejected:
        return _result(
            "沙盒数据目录",
            path,
            False,
            rejected,
            "请改用独立子目录（例如 --data-root .trae/tmp/real_sim_runs/<时间戳>）",
        )

    ancestor = _nearest_existing(path)
    if ancestor is None:
        return _result(
            "沙盒数据目录",
            path,
            False,
            "找不到任何已存在的祖先目录",
            "请确认路径所在的盘符与上级目录存在",
        )
    if not os.path.isdir(ancestor):
        return _result(
            "沙盒数据目录", path, False, f"上级不是目录：{ancestor}", "请更换 --data-root"
        )
    if not os.access(ancestor, os.W_OK):
        return _result(
            "沙盒数据目录",
            path,
            False,
            f"不可写：{ancestor}",
            "请更换 --data-root 或调整目录权限",
        )
    return _result("沙盒数据目录", path, True, f"可写（最近存在祖先：{ancestor}）", "")


def _rejected_data_root(path: str, repo_root: Optional[str] = None) -> str:
    """判断路径是否属于「禁止作为沙盒」的真实数据区域。

    Args:
        path: 绝对路径（已规范化前的原始路径）。
        repo_root: 仓库根（测试可注入）；缺省用模块推导的仓库根。

    Returns:
        中文拒绝原因；允许时返回空串。
    """
    repo = os.path.abspath(repo_root) if repo_root else _REPO_ROOT
    target = os.path.normcase(os.path.normpath(path))
    repo_key = os.path.normcase(os.path.normpath(repo))
    if target == repo_key:
        return "拒绝使用仓库根目录作为沙盒（会污染真实代码与数据）"
    if target == os.path.normcase(os.path.normpath(os.path.dirname(repo_key))):
        return "拒绝使用仓库根的父目录作为沙盒（范围过大）"
    data_key = os.path.join(repo_key, "data")
    if target == data_key or target.startswith(data_key + os.sep):
        return f"拒绝使用真实数据目录 {os.path.join(repo, 'data')}（含其子路径）作为沙盒"
    return ""


def _nearest_existing(path: str) -> Optional[str]:
    """向上查找最近一个已存在的目录。

    Args:
        path: 起始路径。

    Returns:
        最近存在的路径；一路到盘符根都不存在时返回 ``None``。
    """
    current = path
    while True:
        if os.path.exists(current):
            return current
        parent = os.path.dirname(current)
        if not parent or parent == current:
            return None
        current = parent


# --------------------------------------------------------------------------- #
# 终端输出
# --------------------------------------------------------------------------- #


def format_checks(results: List[Dict[str, Any]], title: str = "【前置检查】") -> str:
    """把检查结果渲染为对齐的中文终端表格。

    Args:
        results: 检查结果列表。
        title: 表格标题。

    Returns:
        多行字符串。
    """
    if not results:
        return f"{title} 无检查项"

    name_width = max(_width(item["name"]) for item in results)
    target_width = max(_width(str(item["target"])) for item in results)
    lines = [title, "-" * 72]
    for item in results:
        flag = "[OK]  " if item["ok"] else "[FAIL]"
        lines.append(
            f"{flag} {_pad(item['name'], name_width)}  "
            f"{_pad(str(item['target']), target_width)}  {item['status']}"
        )
        if not item["ok"] and item.get("hint"):
            lines.append(f"       → {item['hint']}")
    lines.append("-" * 72)
    passed = sum(1 for item in results if item["ok"])
    lines.append(f"合计 {len(results)} 项，通过 {passed} 项，未通过 {len(results) - passed} 项")
    return "\n".join(lines)


def _width(text: str) -> int:
    """计算终端显示宽度（全角字符按 2 列计）。

    Args:
        text: 待测量文本。

    Returns:
        显示列数。
    """
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def _pad(text: str, width: int) -> str:
    """按显示宽度右填充空格。

    Args:
        text: 原始文本。
        width: 目标显示宽度。

    Returns:
        填充后的文本。
    """
    gap = width - _width(text)
    return text + " " * gap if gap > 0 else text
