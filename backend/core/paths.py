"""后端数据根路径解析（数据目录来源的唯一入口）。

解析优先级（高 → 低）：

1. 环境变量 ``CXHMS_DATA_DIR``——真实服务长跑沙盒隔离用；
2. ``settings.config.storage.data_dir``（若存在且非空）；
3. ``<项目根>/data``。

未设置环境变量且配置缺省时，各路径解析结果与改造前硬编码的 ``data/...``
完全一致，保证默认行为不变。
"""

from __future__ import annotations

import os

ENV_DATA_DIR = "CXHMS_DATA_DIR"


def project_root() -> str:
    """返回项目根目录绝对路径。

    Returns:
        项目根绝对路径（由本文件位置向上三级推导，不使用 ``..`` 相对路径）。
    """
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def data_dir() -> str:
    """返回后端数据根目录。

    Returns:
        数据根绝对路径：``CXHMS_DATA_DIR`` > ``settings.config.storage.data_dir`` >
        ``<项目根>/data``。
    """
    env_value = str(os.environ.get(ENV_DATA_DIR) or "").strip()
    if env_value:
        return os.path.normpath(_as_absolute(env_value))

    configured = _configured_data_dir()
    if configured:
        return configured

    return os.path.normpath(os.path.join(project_root(), "data"))


def data_path(*parts: str) -> str:
    """拼接数据根下的路径，并确保父目录存在。

    Args:
        *parts: 相对数据根的路径分段，如 ``"memories.db"``、``"knowledge_files"``。

    Returns:
        拼接后的绝对路径；父目录不存在时自动创建。
    """
    target = os.path.join(data_dir(), *[str(part) for part in parts]) if parts else data_dir()
    target = os.path.normpath(target)
    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, exist_ok=True)
    return target


def resolve_data_path(path: str) -> str:
    """把配置/入参中的相对 ``data`` 路径映射到当前数据根。

    Args:
        path: 原始路径。绝对路径原样返回（仅做 normpath）；``data`` 或
            ``data/...`` 形式的相对路径映射到 :func:`data_dir`；其他相对路径
            原样返回，由调用方决定锚定方式。

    Returns:
        解析后的路径字符串。
    """
    text = str(path or "").strip()
    if not text:
        return text
    if os.path.isabs(text):
        return os.path.normpath(text)

    normalized = text.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    if normalized == "data":
        return data_dir()
    if normalized.startswith("data/"):
        return os.path.normpath(os.path.join(data_dir(), normalized[len("data/"):]))
    return text


def data_dir_overridden() -> bool:
    """判断数据根是否被 ``CXHMS_DATA_DIR`` 覆盖。

    Returns:
        ``True`` 表示当前进程使用环境变量指定的数据根。
    """
    return bool(str(os.environ.get(ENV_DATA_DIR) or "").strip())


def _as_absolute(path: str) -> str:
    """把路径转成绝对路径（相对值锚定项目根）。"""
    return path if os.path.isabs(path) else os.path.join(project_root(), path)


def _configured_data_dir() -> str:
    """读取 ``settings.config.storage.data_dir``。

    Returns:
        配置的数据根绝对路径；配置缺失、为空或 settings 不可用时返回空串。
    """
    try:
        from config.settings import settings

        storage = getattr(settings.config, "storage", None)
        value = getattr(storage, "data_dir", "") if storage is not None else ""
    except Exception:  # settings 不可用或配置缺项时静默回退到默认数据根
        return ""

    text = str(value or "").strip()
    return os.path.normpath(_as_absolute(text)) if text else ""
