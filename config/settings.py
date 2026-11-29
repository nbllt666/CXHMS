"""
配置管理模块
支持YAML配置文件、环境变量覆盖和配置验证
"""

import logging
import os
import shutil
import threading
from dataclasses import dataclass, field, is_dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, get_args, get_origin, get_type_hints

import yaml

from .env import EnvConfig, get_env_config
from .validation import ValidationResult, validate_config

logger = logging.getLogger(__name__)


class LLMProvider(str, Enum):
    OLLAMA = "ollama"
    VLLM = "vllm"
    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    DEEPSEEK = "deepseek"
    LOCAL = "local"


class MemoryType(str, Enum):
    PERMANENT = "permanent"
    LONG_TERM = "long_term"
    SHORT_TERM = "short_term"


class AgentStatus(str, Enum):
    ONLINE = "online"
    OFFLINE = "offline"
    BUSY = "busy"


class MessageType(str, Enum):
    CHAT = "chat"
    MEMORY_REQUEST = "memory_request"
    MEMORY_RESPONSE = "memory_response"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    BROADCAST = "broadcast"
    GROUP_MESSAGE = "group_message"
    SYNC = "sync"
    CONTROL = "control"


def deep_merge(base: Dict, override: Dict) -> Dict:
    """深度合并两个字典，override优先"""
    result = base.copy()
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result


# ─── 配置类型规整 ──────────────────────────────────────────────
# 环境变量（config/env.py）写入配置字典的值一律是字符串，而 dataclass 声明的
# 字段可能是 int/float/bool/List[str]（如 CXHMS_PORT、CXHMS_WEAVIATE_PORT、
# CXHMS_RATE_LIMIT_REQUESTS、CXHMS_CORS_ORIGINS）。若不做规整，这些字符串会一路
# 传到 uvicorn.run(port=...) 等处并抛 TypeError。此处按字段声明类型统一规整。
_BOOL_TRUE_TOKENS = {"true", "1", "yes", "on"}
_BOOL_FALSE_TOKENS = {"false", "0", "no", "off"}


def _resolve_field_kind(hint: Any) -> Tuple[str, Any]:
    """解析字段类型注解，返回 (kind, target)。

    kind 取值：
      - "scalar"   ：int/float/bool/str 标量，target 为目标类型；
      - "list_str" ：List[str]，按逗号切分；
      - "dataclass"：嵌套 dataclass，target 为嵌套类，若值为 dict 则递归；
      - "skip"     ：不改动（Optional/Union/Dict/Any 及其他未建模类型）。
    """
    origin = get_origin(hint)
    if origin is not None:
        # 泛型容器仅规整 List[str]；Optional[X]/Union/Dict[...] 等一律不改动
        if origin in (list, List) and get_args(hint) == (str,):
            return "list_str", None
        return "skip", None
    if hint is Any:
        return "skip", None
    if is_dataclass(hint):
        return "dataclass", hint
    if hint in (bool, int, float, str):
        return "scalar", hint
    return "skip", None


def _coerce_scalar_value(value: Any, target: type, field_name: str) -> Any:
    """把字符串值规整为标量类型。

    非字符串一律保留原值；转换失败时保留原值并记 warning（不抛异常，
    避免单个环境变量写错导致启动失败）。
    """
    if not isinstance(value, str):
        return value
    if target is str:
        return value
    if target is bool:
        token = value.strip().lower()
        if token in _BOOL_TRUE_TOKENS:
            return True
        if token in _BOOL_FALSE_TOKENS:
            return False
        logger.warning(f"配置字段 {field_name} 无法转换为 bool，保留原值: {value!r}")
        return value
    if target in (int, float):
        try:
            return target(value.strip())
        except (ValueError, TypeError):
            logger.warning(
                f"配置字段 {field_name} 无法转换为 {target.__name__}，保留原值: {value!r}"
            )
            return value
    return value


def coerce_config_types(raw: Dict[str, Any], model_cls: type) -> Dict[str, Any]:
    """按 dataclass 声明类型递归规整配置字典中的字符串值。

    仅处理「值为字符串且目标类型明确」的字段：
      - int / float：直接转换；
      - bool：true/1/yes/on → True，false/0/no/off → False（忽略大小写）；
      - List[str]：按逗号切分并 strip（与既有 CXHMS_CORS_ORIGINS 用法一致）；
      - 嵌套 dataclass：值为 dict 时递归；
      - Optional[X] / Dict / Any / 非字符串 / 转换失败：一律保留原值
        （转换失败仅记 warning，不抛异常）。

    Args:
        raw: 待规整的配置字典（不做就地修改，返回新的 dict）
        model_cls: 提供字段类型声明的 dataclass 类

    Returns:
        规整后的新配置字典；入参非 dict 或非 dataclass 时原样返回
    """
    if not isinstance(raw, dict) or not is_dataclass(model_cls):
        return raw
    try:
        hints = get_type_hints(model_cls)
    except Exception as e:
        # 注解解析失败时放弃规整，避免阻断配置加载
        logger.warning(f"解析 {model_cls.__name__} 类型注解失败，跳过类型规整: {e}")
        return raw

    result: Dict[str, Any] = dict(raw)
    for field_name, hint in hints.items():
        if field_name not in result:
            continue
        value = result[field_name]
        kind, target = _resolve_field_kind(hint)
        if kind == "dataclass":
            if isinstance(value, dict):
                result[field_name] = coerce_config_types(value, target)
        elif kind == "list_str":
            if isinstance(value, str):
                result[field_name] = [
                    item.strip() for item in value.split(",") if item.strip()
                ]
        elif kind == "scalar":
            result[field_name] = _coerce_scalar_value(value, target, field_name)
    return result


# 哨兵：用于区分「键不存在」（不告警）与「键存在但值非法」（告警）（GN-004 第十轮 R-4）
_SECTION_MISSING = object()


def _as_section_dict(value: Any, section_name: str) -> Dict[str, Any]:
    """把配置段规范为 dict；非 dict 的值忽略并记 warning。

    配置段（如 ``server`` / ``system``）若被写成非 dict，直接 ``**`` 展开会抛
    ``TypeError`` 并导致整个配置加载失败；此处回退为「该段不存在」语义
    （配合 SystemConfig 默认值），并以 warning 如实留痕。

    Args:
        value: 配置段原始值；键不存在时传 ``_SECTION_MISSING`` 哨兵
        section_name: 段名（仅用于 warning 文案）

    Returns:
        dict 段原样返回；非 dict（含显式空值）返回空 dict。
        「键不存在」静默，「键存在但非 dict」（含 ``""`` / ``[]`` / ``None`` 显式赋值）均记 warning
    """
    if isinstance(value, dict):
        return value
    if value is not _SECTION_MISSING:
        logger.warning(
            f"配置段 {section_name} 不是字典（实际 {type(value).__name__}），已忽略"
        )
    return {}


@dataclass
class ModelConfig:
    provider: str = "ollama"
    host: str = "http://localhost:11434"
    port: int = 8000
    model: str = "llama3.2:3b"
    temperature: float = 0.7
    max_tokens: int = 0
    timeout: int = 60
    api_key: Optional[str] = None
    supports_tools: bool = True

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ModelConfig":
        # 处理 supports_tools 的字符串转布尔
        supports_tools_val = data.get("supports_tools", True)
        if isinstance(supports_tools_val, str):
            supports_tools_val = supports_tools_val.lower() in ("true", "1", "yes")

        return cls(
            provider=data.get("provider", "ollama"),
            host=data.get("host", "http://localhost:11434"),
            port=data.get("port", 8000),
            model=data.get("model", "llama3.2:3b"),
            temperature=data.get("temperature", 0.7),
            max_tokens=data.get("max_tokens", 0),
            timeout=data.get("timeout", 60),
            api_key=data.get("api_key") or data.get("apiKey"),
            supports_tools=supports_tools_val,
        )


@dataclass
class ModelsConfig:
    main: ModelConfig = field(default_factory=ModelConfig)
    summary: ModelConfig = field(default_factory=lambda: ModelConfig(max_tokens=4096))
    memory: ModelConfig = field(default_factory=lambda: ModelConfig(max_tokens=4096))
    embedding: ModelConfig = field(default_factory=lambda: ModelConfig(max_tokens=512))
    defaults: Dict[str, str] = field(default_factory=lambda: {"summary": "main", "memory": "main"})

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ModelsConfig":
        models_data = data.get("models", {})
        defaults_data = data.get("model_defaults", {"summary": "main", "memory": "main"})

        summary_config = ModelConfig.from_dict(models_data.get("summary", {}))
        if summary_config.max_tokens == 0:
            summary_config.max_tokens = 4096

        memory_config = ModelConfig.from_dict(models_data.get("memory", {}))
        if memory_config.max_tokens == 0:
            memory_config.max_tokens = 4096

        embedding_config = ModelConfig.from_dict(models_data.get("embedding", {}))
        if embedding_config.max_tokens == 0:
            embedding_config.max_tokens = 512

        return cls(
            main=ModelConfig.from_dict(models_data.get("main", {})),
            summary=summary_config,
            memory=memory_config,
            embedding=embedding_config,
            defaults=defaults_data,
        )

    def get_model_config(self, model_type: str) -> ModelConfig:
        model_type = model_type.lower()

        if model_type in self.defaults:
            target = self.defaults[model_type]
            if target == "main":
                return self.main
            elif target == "summary":
                return self.summary
            elif target == "memory":
                return self.memory
            elif target == "embedding":
                return self.embedding

        if model_type == "main":
            return self.main
        elif model_type == "summary":
            return self.summary
        elif model_type == "memory":
            return self.memory
        elif model_type == "embedding":
            return self.embedding
        else:
            return self.main


@dataclass
class LLMConfig:
    provider: str = "ollama"
    host: str = "http://localhost:11434"
    model: str = "llama3.2"
    temperature: float = 0.7
    max_tokens: int = 4096
    stream: bool = True
    api_key: Optional[str] = None
    # 工具调用最大轮数（防止无限循环和高成本），流式与非流式共用
    max_tool_rounds: int = 10

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "LLMConfig":
        return cls(
            provider=data.get("provider", "ollama"),
            host=data.get("host", "http://localhost:11434"),
            model=data.get("model", "llama3.2"),
            temperature=data.get("temperature", 0.7),
            max_tokens=data.get("max_tokens", 4096),
            stream=data.get("stream", True),
            api_key=data.get("api_key"),
            max_tool_rounds=data.get("max_tool_rounds", 10),
        )


@dataclass
class VectorConfig:
    enabled: bool = True
    host: str = "localhost"
    port: int = 6333
    collection_name: str = "cxhms_memories"
    embedding_model: str = "nomic-embed-text"
    embedding_dimension: int = 768
    api_key: Optional[str] = None

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "VectorConfig":
        return cls(
            enabled=data.get("enabled", True),
            host=data.get("host", "localhost"),
            port=data.get("port", 6333),
            collection_name=data.get("collection_name", "cxhms_memories"),
            embedding_model=data.get("embedding_model", "nomic-embed-text"),
            embedding_dimension=data.get("embedding_dimension", 768),
            api_key=data.get("api_key"),
        )


@dataclass
class ACPDiscoveryConfig:
    enabled: bool = True
    discovery_port: int = 9999
    broadcast_port: int = 9998
    broadcast_address: str = "255.255.255.255"
    interval: int = 10

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ACPDiscoveryConfig":
        return cls(
            enabled=data.get("enabled", True),
            discovery_port=data.get("discovery_port", 9999),
            broadcast_port=data.get("broadcast_port", 9998),
            broadcast_address=data.get("broadcast_address", "255.255.255.255"),
            interval=data.get("interval", 10),
        )


@dataclass
class ACPConnectionConfig:
    port: int = 10000
    heartbeat_interval: int = 10
    timeout: int = 30

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ACPConnectionConfig":
        return cls(
            port=data.get("port", 10000),
            heartbeat_interval=data.get("heartbeat_interval", 10),
            timeout=data.get("timeout", 30),
        )


@dataclass
class ACPGroupConfig:
    port: int = 10001
    max_members: int = 50

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ACPGroupConfig":
        return cls(port=data.get("port", 10001), max_members=data.get("max_members", 50))


@dataclass
class ACPConfig:
    enabled: bool = True
    agent_id: str = "cxhms-agent-001"
    agent_name: str = "CXHMS Agent"
    discovery: ACPDiscoveryConfig = field(default_factory=ACPDiscoveryConfig)
    connection: ACPConnectionConfig = field(default_factory=ACPConnectionConfig)
    group: ACPGroupConfig = field(default_factory=ACPGroupConfig)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ACPConfig":
        return cls(
            enabled=data.get("enabled", True),
            agent_id=data.get("agent_id", "cxhms-agent-001"),
            agent_name=data.get("agent_name", "CXHMS Agent"),
            discovery=ACPDiscoveryConfig.from_dict(data.get("discovery", {})),
            connection=ACPConnectionConfig.from_dict(data.get("connection", {})),
            group=ACPGroupConfig.from_dict(data.get("group", {})),
        )


@dataclass
class DatabaseConfig:
    path: str = "data/cxhms.db"
    memories_db: str = "data/memories.db"
    sessions_db: str = "data/sessions.db"
    acp_db: str = "data/acp"
    pool_size: int = 10
    max_overflow: int = 20

    @property
    def url(self) -> str:
        return f"sqlite+aiosqlite:///{self.path}"

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "DatabaseConfig":
        return cls(
            path=data.get("path", "data/cxhms.db"),
            memories_db=data.get("memories_db", "data/memories.db"),
            sessions_db=data.get("sessions_db", "data/sessions.db"),
            acp_db=data.get("acp_db", "data/acp"),
            pool_size=data.get("pool_size", 10),
            max_overflow=data.get("max_overflow", 20),
        )


@dataclass
class MilvusLiteConfig:
    db_path: str = "data/milvus_lite.db"
    vector_size: int = 768

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MilvusLiteConfig":
        return cls(
            db_path=data.get("db_path", "data/milvus_lite.db"),
            vector_size=data.get("vector_size", 768),
        )


@dataclass
class QdrantConfig:
    host: str = "localhost"
    port: int = 6333
    vector_size: int = 768

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "QdrantConfig":
        return cls(
            host=data.get("host", "localhost"),
            port=data.get("port", 6333),
            vector_size=data.get("vector_size", 768),
        )


@dataclass
class WeaviateConfig:
    host: str = "localhost"
    port: int = 8080
    grpc_port: int = 50051
    embedded: bool = False
    vector_size: int = 768
    schema_class: str = "CXHMSMemory"
    api_key: Optional[str] = None

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "WeaviateConfig":
        return cls(
            host=data.get("host", "localhost"),
            port=data.get("port", 8080),
            grpc_port=data.get("grpc_port", 50051),
            embedded=data.get("embedded", False),
            vector_size=data.get("vector_size", 768),
            schema_class=data.get("schema_class", "CXHMSMemory"),
            api_key=data.get("api_key"),
        )


@dataclass
class ChromaConfig:
    db_path: str = "data/chroma_db"
    collection_name: str = "cxhms_memories"
    vector_size: int = 768

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ChromaConfig":
        return cls(
            db_path=data.get("db_path", "data/chroma_db"),
            collection_name=data.get("collection_name", "cxhms_memories"),
            vector_size=data.get("vector_size", 768),
        )


@dataclass
class GraphWeaviateSection:
    url: str = "http://localhost:8090"
    api_key: Optional[str] = None
    grpc_port: int = 50061
    vector_dim: int = 768
    batch_size: int = 100
    ef_construction: int = 128
    max_connections: int = 16

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "GraphWeaviateSection":
        return cls(
            url=data.get("url", "http://localhost:8090"),
            api_key=data.get("api_key"),
            grpc_port=data.get("grpc_port", 50061),
            vector_dim=data.get("vector_dim", 768),
            batch_size=data.get("batch_size", 100),
            ef_construction=data.get("ef_construction", 128),
            max_connections=data.get("max_connections", 16),
        )


@dataclass
class GraphEmbeddingSection:
    model: str = "nomic-embed-text"
    batch_size: int = 32
    device: str = "cpu"
    cache_folder: Optional[str] = None

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "GraphEmbeddingSection":
        return cls(
            model=data.get("model", "nomic-embed-text"),
            batch_size=data.get("batch_size", 32),
            device=data.get("device", "cpu"),
            cache_folder=data.get("cache_folder"),
        )


@dataclass
class GraphConfigSection:
    enabled: bool = False
    db_path: str = "data/graph.db"
    auto_create_schema: bool = True
    pool_size: int = 10
    timeout: int = 30
    vector_size: int = 768
    weaviate: GraphWeaviateSection = field(default_factory=GraphWeaviateSection)
    embedding: GraphEmbeddingSection = field(default_factory=GraphEmbeddingSection)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "GraphConfigSection":
        return cls(
            enabled=data.get("enabled", False),
            db_path=data.get("db_path", "data/graph.db"),
            auto_create_schema=data.get("auto_create_schema", True),
            pool_size=data.get("pool_size", 10),
            timeout=data.get("timeout", 30),
            vector_size=data.get("vector_size", 768),
            weaviate=GraphWeaviateSection.from_dict(data.get("weaviate", {})),
            embedding=GraphEmbeddingSection.from_dict(data.get("embedding", {})),
        )

    # 向后兼容：扁平字段转发到嵌套结构
    @property
    def weaviate_host(self) -> str:
        from urllib.parse import urlparse
        parsed = urlparse(self.weaviate.url)
        return parsed.hostname or "localhost"

    @property
    def weaviate_port(self) -> int:
        from urllib.parse import urlparse
        parsed = urlparse(self.weaviate.url)
        return parsed.port or 8090

    @property
    def embedding_model(self) -> str:
        return self.embedding.model


@dataclass
class CXFCConfig:
    enabled: bool = False
    discovery_port: int = 19876
    discovery_enabled: bool = True
    heartbeat_timeout: int = 60
    auto_reconnect: bool = True
    storage_path: str = "data/cxfc_plugins.db"

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CXFCConfig":
        return cls(
            enabled=data.get("enabled", False),
            discovery_port=data.get("discovery_port", 19876),
            discovery_enabled=data.get("discovery_enabled", True),
            heartbeat_timeout=data.get("heartbeat_timeout", 60),
            auto_reconnect=data.get("auto_reconnect", True),
            storage_path=data.get("storage_path", "data/cxfc_plugins.db"),
        )


@dataclass
class MemoryConfig:
    decay_enabled: bool = True
    batch_interval: int = 3600
    permanent_threshold: float = 0.95
    max_short_term_age_days: int = 7
    max_long_term_age_days: int = 365
    vector_enabled: bool = True
    vector_backend: str = "milvus_lite"
    milvus_lite: MilvusLiteConfig = field(default_factory=MilvusLiteConfig)
    qdrant: QdrantConfig = field(default_factory=QdrantConfig)
    weaviate: WeaviateConfig = field(default_factory=WeaviateConfig)
    chroma: ChromaConfig = field(default_factory=ChromaConfig)
    archive_enabled: bool = True
    dedup_threshold: float = 0.85
    archive_compression_enabled: bool = True
    max_memories: int = 10000
    reactivation_boost: float = 0.2
    # 情绪强度系数：get_intensity_for_decay = |polarity| × 本系数（契约只要求 >=0，不设上限）
    emotion_intensity_scale: float = 1.0
    hybrid_search_enabled: bool = True

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MemoryConfig":
        return cls(
            decay_enabled=data.get("decay_enabled", True),
            batch_interval=data.get("batch_interval", 3600),
            permanent_threshold=data.get("permanent_threshold", 0.95),
            max_short_term_age_days=data.get("max_short_term_age_days", 7),
            max_long_term_age_days=data.get("max_long_term_age_days", 365),
            vector_enabled=data.get("vector_enabled", True),
            vector_backend=data.get("vector_backend", "milvus_lite"),
            milvus_lite=MilvusLiteConfig.from_dict(data.get("milvus_lite", {})),
            qdrant=QdrantConfig.from_dict(data.get("qdrant", {})),
            weaviate=WeaviateConfig.from_dict(data.get("weaviate", {})),
            chroma=ChromaConfig.from_dict(data.get("chroma", {})),
            archive_enabled=data.get("archive_enabled", True),
            dedup_threshold=data.get("dedup_threshold", 0.85),
            archive_compression_enabled=data.get("archive_compression_enabled", True),
            max_memories=data.get("max_memories", 10000),
            reactivation_boost=data.get("reactivation_boost", 0.2),
            emotion_intensity_scale=data.get("emotion_intensity_scale", 1.0),
            hybrid_search_enabled=data.get("hybrid_search_enabled", True),
        )


@dataclass
class ContextConfig:
    max_messages: int = 100
    summary_threshold: int = 20
    window_size: int = 10
    enable_summary: bool = True
    max_summaries_in_context: int = 3

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ContextConfig":
        return cls(
            max_messages=data.get("max_messages", 100),
            summary_threshold=data.get("summary_threshold", 20),
            window_size=data.get("window_size", 10),
            enable_summary=data.get("enable_summary", True),
            max_summaries_in_context=data.get("max_summaries_in_context", 3),
        )


@dataclass
class RateLimitConfig:
    enabled: bool = True

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "RateLimitConfig":
        return cls(enabled=data.get("enabled", True))


@dataclass
class CORSConfig:
    enabled: bool = True
    origins: List[str] = field(default_factory=lambda: ["*"])
    allow_credentials: bool = True

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CORSConfig":
        return cls(
            enabled=data.get("enabled", True),
            origins=data.get("origins", ["*"]),
            allow_credentials=data.get("allow_credentials", True),
        )


@dataclass
class SystemConfig:
    host: str = "0.0.0.0"
    port: int = 8001
    debug: bool = False
    log_level: str = "INFO"
    workers: int = 1

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SystemConfig":
        return cls(
            host=data.get("host", "0.0.0.0"),
            port=data.get("port", 8001),
            debug=data.get("debug", False),
            log_level=data.get("log_level", "INFO"),
            workers=data.get("workers", 1),
        )


@dataclass
class SecurityConfig:
    """安全配置（API Key 认证 + 速率限制）。

    对应 config/default.yaml 的 security 段。
    AnythingLLM 兼容 API 使用 Bearer token 认证。
    """

    api_key_enabled: bool = False
    api_key: str = ""
    rate_limit_enabled: bool = False
    rate_limit_requests: int = 100
    rate_limit_period: int = 60

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SecurityConfig":
        return cls(
            api_key_enabled=data.get("api_key_enabled", False),
            api_key=data.get("api_key", ""),
            rate_limit_enabled=data.get("rate_limit_enabled", False),
            rate_limit_requests=data.get("rate_limit_requests", 100),
            rate_limit_period=data.get("rate_limit_period", 60),
        )


@dataclass
class CXHMSConfig:
    llm: LLMConfig = field(default_factory=LLMConfig)
    models: ModelsConfig = field(default_factory=ModelsConfig)
    vector: VectorConfig = field(default_factory=VectorConfig)
    acp: ACPConfig = field(default_factory=ACPConfig)
    database: DatabaseConfig = field(default_factory=DatabaseConfig)
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    context: ContextConfig = field(default_factory=ContextConfig)
    rate_limit: RateLimitConfig = field(default_factory=RateLimitConfig)
    cors: CORSConfig = field(default_factory=CORSConfig)
    system: SystemConfig = field(default_factory=SystemConfig)
    graph: GraphConfigSection = field(default_factory=GraphConfigSection)
    cxfc: CXFCConfig = field(default_factory=CXFCConfig)
    security: SecurityConfig = field(default_factory=SecurityConfig)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CXHMSConfig":
        # 环境变量覆盖值均为字符串，装配前统一按字段声明类型规整（含嵌套 dataclass）
        data = coerce_config_types(data, cls)
        # default.yaml 使用 server 段（system 为兼容别名），而 server 不是 cls 的声明字段，
        # 无法被上一步按 cls 注解覆盖，故按其真实模型 SystemConfig 单独规整一次。
        # server 为配置契约键（见 public/test_cases/test_config_template.py 与
        # validation/repair 表），system 为历史字段名；二者合并读取，server 同名键优先，
        # 避免两段并存时 system 段独有字段被整体丢弃
        server_data = coerce_config_types(
            {
                **_as_section_dict(data.get("system", _SECTION_MISSING), "system"),
                **_as_section_dict(data.get("server", _SECTION_MISSING), "server"),
            },
            SystemConfig,
        )
        return cls(
            llm=LLMConfig.from_dict(data.get("llm", {})),
            models=ModelsConfig.from_dict(data),
            vector=VectorConfig.from_dict(data.get("vector", {})),
            acp=ACPConfig.from_dict(data.get("acp", {})),
            database=DatabaseConfig.from_dict(data.get("database", {})),
            memory=MemoryConfig.from_dict(data.get("memory", {})),
            context=ContextConfig.from_dict(data.get("context", {})),
            rate_limit=RateLimitConfig.from_dict(data.get("rate_limit", {})),
            cors=CORSConfig.from_dict(data.get("cors", {})),
            system=SystemConfig.from_dict(server_data),
            graph=GraphConfigSection.from_dict(data.get("graph", {})),
            cxfc=CXFCConfig.from_dict(data.get("cxfc", {})),
            security=SecurityConfig.from_dict(data.get("security", {})),
        )


class Settings:
    _instance: Optional["Settings"] = None
    _config: Optional[CXHMSConfig] = None
    # 最近一次加载的原始配置 dict（yaml + 环境变量合并后），
    # 供读取 dataclass 未建模段（如 logging）的调用方使用
    _raw_config: Optional[Dict[str, Any]] = None
    _config_path: Optional[str] = None
    _validation_result: Optional[ValidationResult] = None
    _lock = threading.Lock()

    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self):
        if self._config is None:
            self._config = self.load_config()

    @classmethod
    def reset(cls):
        cls._instance = None
        cls._config = None
        cls._raw_config = None
        cls._config_path = None
        cls._validation_result = None

    @property
    def config(self) -> CXHMSConfig:
        return self._config

    @property
    def raw_config(self) -> Dict[str, Any]:
        """最近一次加载的原始配置 dict（yaml + 环境变量合并后）。

        CXHMSConfig 未建模的段（如 logging）只能从这里读取；
        未加载时返回空 dict，调用方用 .get(section, {}) 安全取段。
        """
        return self._raw_config or {}

    @property
    def validation_result(self) -> Optional[ValidationResult]:
        return self._validation_result

    def load_config(self, config_path: Optional[str] = None) -> CXHMSConfig:
        if config_path is None:
            config_path = os.getenv("CXHMS_CONFIG_PATH", "config/default.yaml")

        self._config_path = config_path
        config_file = Path(config_path)

        file_config: Dict[str, Any] = {}
        if config_file.exists():
            with open(config_file, "r", encoding="utf-8") as f:
                file_config = yaml.safe_load(f) or {}

        env_config = get_env_config()

        merged_config = deep_merge(file_config, env_config)

        self._validation_result = validate_config(merged_config)
        if not self._validation_result.is_valid:
            for error in self._validation_result.errors:
                logger.error(f"配置验证失败: {error}")

            # 自动修复
            from .repair import ConfigRepair

            merged_config, repairs = ConfigRepair.repair(merged_config, self._validation_result)
            for repair_msg in repairs:
                logger.warning(f"配置自动修复: {repair_msg}")

            # 修复后重新验证
            self._validation_result = validate_config(merged_config)

            # 修复后写回文件（带备份）
            if config_file.exists():
                self._backup_and_save(config_file, merged_config)

        for field, message in self._validation_result.warnings:
            logger.warning(f"配置警告 [{field}]: {message}")

        # 保存原始 dict（含 dataclass 未建模的段如 logging），供 raw_config 读取
        self._raw_config = merged_config

        return CXHMSConfig.from_dict(merged_config)

    def reload_config(self, config_path: Optional[str] = None) -> None:
        """重载配置。保持向后兼容：无返回值。

        旧调用方依赖 reload_config() 返回 None 的语义，此处保持不变。
        如需获取 diff，请调用 reload_config_with_diff()。
        """
        self.reload_config_with_diff(config_path)

    def reload_config_with_diff(self, config_path: Optional[str] = None) -> "ConfigDiff":  # type: ignore[name-defined]
        """重载配置并返回 ConfigDiff。

        首次加载时 old_config 为 None，返回全量 diff（所有顶层段均视为"变化"）。
        后续重载时调用 backend.core.config.diff.compute_diff 计算差异。

        Args:
            config_path: 可选的配置文件路径，未指定时使用默认查找逻辑。

        Returns:
            ConfigDiff: 描述本次重载引起的变化（changed_sections + field_changes）。
        """
        # 局部 import：避免 config.settings 顶部导入 backend.core.* 触发循环
        from backend.core.config.diff import ConfigDiff, compute_diff

        old_config = self._config
        self._config = self.load_config(config_path)

        if old_config is None:
            # 首次加载 → 全量 diff
            if self._config is None:
                diff = ConfigDiff()
            else:
                diff = ConfigDiff(
                    changed_sections=set(self._config.__dict__.keys()),
                )
        else:
            diff = compute_diff(old_config, self._config)

        logger.info(f"配置已重新加载, diff: {diff}")
        return diff

    def _backup_and_save(self, config_file: Path, repaired_config: Dict[str, Any]):
        """备份原配置文件并保存修复后的配置"""
        try:
            # 创建备份
            backup_path = config_file.with_suffix(config_file.suffix + ".bak")
            shutil.copy2(config_file, backup_path)
            logger.info(f"原配置文件已备份到: {backup_path}")

            # 保存修复后的配置
            with open(config_file, "w", encoding="utf-8") as f:
                yaml.dump(repaired_config, f, allow_unicode=True, indent=2, sort_keys=False)
            logger.info(f"修复后的配置已保存到: {config_file}")
        except Exception as e:
            logger.error(f"保存修复配置失败: {e}")

    def get(self, key: str, default: Any = None) -> Any:
        keys = key.split(".")
        value = self._config
        for k in keys:
            if isinstance(value, dict):
                value = value.get(k)
            elif hasattr(value, k):
                value = getattr(value, k)
            else:
                return default
        return value

    def set(self, key: str, value: Any):
        keys = key.split(".")
        target = self._config
        for k in keys[:-1]:
            if isinstance(target, dict):
                target = target.get(k)
            elif hasattr(target, k):
                target = getattr(target, k)

        final_key = keys[-1]
        if isinstance(target, dict):
            target[final_key] = value
        elif hasattr(target, final_key):
            setattr(target, final_key, value)

    def save_config(self, config_path: Optional[str] = None):
        if config_path is None:
            config_path = self._config_path or "config/default.yaml"
        config_dict = self._config_to_dict(self._config)

        with open(config_path, "w", encoding="utf-8") as f:
            yaml.dump(config_dict, f, allow_unicode=True, indent=2)

    def _config_to_dict(self, config: Any) -> Dict[str, Any]:
        if isinstance(config, dict):
            return {k: self._config_to_dict(v) for k, v in config.items()}
        elif hasattr(config, "__dict__"):
            return {
                k: self._config_to_dict(v)
                for k, v in config.__dict__.items()
                if not k.startswith("_")
            }
        elif isinstance(config, (list, tuple)):
            return [self._config_to_dict(item) for item in config]
        else:
            return config

    def get_debug_info(self) -> Dict[str, Any]:
        return {
            "config_path": self._config_path,
            "validation": {
                "is_valid": self._validation_result.is_valid if self._validation_result else None,
                "errors": (
                    [str(e) for e in self._validation_result.errors]
                    if self._validation_result
                    else []
                ),
                "warnings": self._validation_result.warnings if self._validation_result else [],
            },
            "env_overrides": list(EnvConfig.ENV_MAPPINGS.keys()),
        }


settings = Settings()
