import json
import os
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from backend.core.cache import agent_config_cache
from backend.core.exceptions import AgentNotFoundError
from backend.core.logging_config import get_contextual_logger
from backend.core.paths import data_path

router = APIRouter()
logger = get_contextual_logger(__name__)

# Agent 配置文件路径
AGENTS_CONFIG_PATH = data_path("agents.json")

# B2: 模块级锁——保护 agents.json 的并发读取与写入（_load_agents / _save_agents）
_agents_lock = threading.Lock()


# RADIX-Lite Task 6: 默认 tools_config / decision_rubric（与 radix_config.json 对齐）
_DEFAULT_TOOLS_CONFIG = {
    "add_agent": True,
    "update_agent": True,
    "delete_agent": True,
    "start_distillation": True,
    "advance_distillation": True,
    "finalize_distillation": True,
    "render_template": True,
    "decide_storage": True,
}

_DEFAULT_DECISION_RUBRIC = {
    "importance_threshold_permanent": 0.7,
    "quality_reject_threshold": 0.3,
    "max_redistill_turns": 2,
    "ask_user_confidence_threshold": 0.4,
    "cross_validate_sources": [],
    "session_timeout_seconds": 1800,
    "rejected_content_retention_days": 30,
}


class AgentConfig(BaseModel):
    """Agent 配置模型"""

    id: str
    name: str
    description: str = ""
    system_prompt: str = "你是一个有帮助的AI助手。请用中文回答用户的问题，保持友好和专业。"
    model: str = "main"  # main/summary/memory 或具体模型名
    temperature: float = 0.7
    max_tokens: int = 0  # 0 表示不限制
    use_memory: bool = True
    use_tools: bool = True
    memory_scene: str = "chat"  # chat/task/first_interaction
    decay_model: str = "exponential"  # exponential/ebbinghaus
    vision_enabled: bool = False
    is_default: bool = False
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    # RADIX-Lite Task 6 扩展字段（rules-3 §三 auto_fill：缺失时自动补齐默认值）
    tools_config: Dict[str, bool] = {}
    decision_rubric: Dict[str, Any] = {}
    distillation_enabled: bool = False


class AgentCreateRequest(BaseModel):
    """创建 Agent 请求"""

    name: str
    description: str = ""
    system_prompt: str = "你是一个有帮助的AI助手。"
    model: str = "main"
    temperature: float = 0.7
    max_tokens: int = 0  # 0 表示不限制
    use_memory: bool = True
    use_tools: bool = True
    memory_scene: str = "chat"
    decay_model: str = "exponential"
    vision_enabled: bool = False


class AgentUpdateRequest(BaseModel):
    """更新 Agent 请求"""

    name: Optional[str] = None
    description: Optional[str] = None
    system_prompt: Optional[str] = None
    model: Optional[str] = None
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    use_memory: Optional[bool] = None
    use_tools: Optional[bool] = None
    memory_scene: Optional[str] = None
    decay_model: Optional[str] = None
    vision_enabled: Optional[bool] = None


def _ensure_data_dir():
    """确保数据目录存在"""
    os.makedirs(os.path.dirname(AGENTS_CONFIG_PATH), exist_ok=True)


def _load_agents() -> List[dict]:
    """加载所有 Agent 配置（带缓存）"""
    cached = agent_config_cache.get("all_agents")
    if cached is not None:
        return cached
    
    _ensure_data_dir()
    if not os.path.exists(AGENTS_CONFIG_PATH):
        now = datetime.now().isoformat()

        default_agent = {
            "id": "default",
            "name": "默认助手",
            "description": "通用AI助手，支持数学计算、记忆管理、提醒设置等多种工具（128k上下文）",
            "system_prompt": "你是一个有帮助的AI助手。请用中文回答用户的问题，保持友好和专业。当用户分享重要信息时，主动记住；当用户询问之前的内容时，主动搜索回忆。",
            "model": "main",
            "temperature": 0.7,
            "max_tokens": 4096,
            "use_memory": True,
            "use_tools": True,
            "memory_scene": "chat",
            "decay_model": "exponential",
            "vision_enabled": False,
            "is_default": True,
            "created_at": now,
            "updated_at": now,
            # RADIX-Lite Task 6 扩展字段（与 agent_config_v2.schema.json 对齐）
            "tools_config": dict(_DEFAULT_TOOLS_CONFIG),
            "decision_rubric": dict(_DEFAULT_DECISION_RUBRIC),
            "distillation_enabled": False,
        }

        memory_agent = {
            "id": "memory-agent",
            "name": "记忆管理助手",
            "description": "专业的记忆管理助手，可以通过自然语言管理记忆库（128k上下文）",
            "system_prompt": "你是记忆管理助手，专门负责帮助用户管理和维护记忆库。请用中文回答用户的问题，主动使用工具完成记忆管理操作。执行删除、合并等不可逆操作前，先向用户确认。",
            "model": "memory",
            "temperature": 0.3,
            "max_tokens": 4096,
            "use_memory": False,
            "use_tools": True,
            "memory_scene": "task",
            "decay_model": "exponential",
            "vision_enabled": False,
            "is_default": False,
            "created_at": now,
            "updated_at": now,
            # RADIX-Lite Task 6 扩展字段（memory-agent 启用蒸馏）
            "tools_config": dict(_DEFAULT_TOOLS_CONFIG),
            "decision_rubric": dict(_DEFAULT_DECISION_RUBRIC),
            "distillation_enabled": True,
        }

        _save_agents([default_agent, memory_agent])
        agent_config_cache.set("all_agents", [default_agent, memory_agent])
        return [default_agent, memory_agent]

    # B2: 读取+解析阶段持锁，防止与 _save_agents 并发交错读到半写状态
    try:
        with _agents_lock:
            with open(AGENTS_CONFIG_PATH, "r", encoding="utf-8") as f:
                agents = json.load(f)

        # RADIX-Lite Task 6: auto_fill 旧记录缺失的 3 字段（rules-3 §三 auto_fill）
        # 旧 agents.json 无 tools_config / decision_rubric / distillation_enabled，
        # 此处补齐默认值，向后兼容；不立即回写磁盘，下次 _save_agents 时持久化。
        for agent in agents:
            # agent_id 与 id 保持一致（agent_config_v2.schema.json required 字段）
            if "agent_id" not in agent and "id" in agent:
                agent["agent_id"] = agent["id"]
            if "tools_config" not in agent:
                agent["tools_config"] = dict(_DEFAULT_TOOLS_CONFIG)
            if "decision_rubric" not in agent:
                agent["decision_rubric"] = dict(_DEFAULT_DECISION_RUBRIC)
            if "distillation_enabled" not in agent:
                # memory-agent 默认启用蒸馏，其他 agent 默认关闭
                agent["distillation_enabled"] = (
                    agent.get("id") == "memory-agent"
                )

        agent_config_cache.set("all_agents", agents)
        return agents
    except Exception as e:
        # B2: 文件存在但读取/解析失败时 fail-fast——若返回空列表，create_agent 会以
        # [新agent] 覆盖写回，丢失全部既有配置；此处拒绝继续，提示检查/备份损坏文件
        logger.error(f"agents.json 加载失败，拒绝以空列表继续以防覆盖丢失: {e}", exc_info=True)
        raise RuntimeError(f"agents.json 加载失败，拒绝以空列表继续以防覆盖丢失: {e}") from e


def _save_agents(agents: List[dict]):
    """保存所有 Agent 配置（B2: 原子写——先写 .tmp 再 os.replace，防止中途崩溃留下半写文件）"""
    _ensure_data_dir()
    with _agents_lock:
        tmp_path = AGENTS_CONFIG_PATH + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(agents, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, AGENTS_CONFIG_PATH)
    agent_config_cache.delete("all_agents")


def _generate_agent_id() -> str:
    """生成 Agent ID"""
    import uuid

    return f"agent-{uuid.uuid4().hex[:8]}"


@router.get(
    "/agents",
    summary="获取所有 Agent",
    description="获取系统中所有 Agent 的配置列表，包括默认 Agent 和自定义 Agent。",
    response_description="返回 Agent 列表和总数",
)
async def list_agents():
    """获取所有 Agent（薄封装：委托 AgentService，对外响应体形状不变）

    Returns:
        dict: 包含 status, agents 列表和 total 总数
    """
    from backend.api.services.agent_service import AgentService

    agents = await AgentService().list_agents()
    return {"status": "success", "agents": agents, "total": len(agents)}


async def _impl_list_agents():
    """获取所有 Agent（实现体：E2-A4 起仅由 AgentService 委托调用）
    
    Returns:
        dict: 包含 status, agents 列表和 total 总数
    """
    try:
        agents = _load_agents()
        return {"status": "success", "agents": agents, "total": len(agents)}
    except Exception as e:
        logger.error(f"获取Agent列表失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


@router.post(
    "/agents",
    summary="创建新 Agent",
    description="创建一个新的自定义 Agent，可以配置模型、系统提示、记忆和工具使用等参数。",
    response_description="返回创建的 Agent 配置",
)
async def create_agent(request: AgentCreateRequest):
    """创建新 Agent（薄封装：委托 AgentService，对外响应体形状不变）

    Args:
        request: Agent 创建请求，包含名称、描述、系统提示等配置

    Returns:
        dict: 包含 status、新创建的 agent 配置和 message
    """
    from backend.api.services.agent_service import AgentService

    return await AgentService().create_agent(request.dict())


async def _impl_create_agent(request: AgentCreateRequest):
    """创建新 Agent（实现体：E2-A4 起仅由 AgentService 委托调用）
    
    Args:
        request: Agent 创建请求，包含名称、描述、系统提示等配置
        
    Returns:
        dict: 包含 status 和新创建的 agent 配置
    """
    try:
        agents = _load_agents()

        # 检查名称是否重复
        if any(a["name"] == request.name for a in agents):
            raise HTTPException(status_code=400, detail=f"Agent 名称 '{request.name}' 已存在")

        now = datetime.now().isoformat()

        # 处理空模型字符串 - 空字符串表示使用默认模型
        model = request.model if request.model and request.model.strip() else "main"

        new_agent = {
            "id": _generate_agent_id(),
            "name": request.name,
            "description": request.description,
            "system_prompt": request.system_prompt,
            "model": model,
            "temperature": request.temperature,
            "max_tokens": request.max_tokens,
            "use_memory": request.use_memory,
            "use_tools": request.use_tools,
            "memory_scene": request.memory_scene,
            "decay_model": request.decay_model,
            "vision_enabled": request.vision_enabled if hasattr(request, 'vision_enabled') else False,
            "is_default": False,
            "created_at": now,
            "updated_at": now,
        }

        agents.append(new_agent)
        _save_agents(agents)

        return {"status": "success", "agent": new_agent, "message": "Agent 创建成功"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"创建Agent失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


@router.get(
    "/agents/default",
    summary="获取默认 Agent",
    description="获取系统中标记为 is_default 的 Agent 配置。",
)
async def get_default_agent():
    """获取默认 Agent（薄封装：委托 AgentService，对外响应体形状不变）

    Returns:
        dict: 包含 status 和 default agent 配置（无默认 Agent 时由服务层抛 404）
    """
    from backend.api.services.agent_service import AgentService

    return await AgentService().get_default_agent()


async def _impl_get_default_agent():
    """获取默认 Agent 配置（实现体：E2-A4 起仅由 AgentService 委托调用）。

    对齐 public/interface_stub/agent_service.pyi 的 get_default_agent() 契约。
    优先返回 is_default=True 的 Agent；若无则回退到 id="default"；
    均无则抛 404。

    Returns:
        dict: 包含 status 和 default agent 配置
    """
    try:
        agents = _load_agents()
        # 优先 is_default=True
        default_agent = next((a for a in agents if a.get("is_default", False)), None)
        # 回退到 id="default"
        if default_agent is None:
            default_agent = next((a for a in agents if a.get("id") == "default"), None)

        if not default_agent:
            raise HTTPException(status_code=404, detail="未配置默认 Agent")

        return {"status": "success", "agent": default_agent}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取默认Agent失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


@router.get("/agents/{agent_id}")
async def get_agent(agent_id: str):
    """获取单个 Agent（薄封装：委托 AgentService，404 语义与响应体不变）"""
    from backend.api.services.agent_service import AgentService

    try:
        return await AgentService().get_agent(agent_id)
    except AgentNotFoundError:
        raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' 不存在")


async def _impl_get_agent(agent_id: str):
    """获取单个 Agent（实现体：E2-A4 起仅由 AgentService 委托调用）"""
    try:
        agents = _load_agents()
        agent = next((a for a in agents if a["id"] == agent_id), None)

        if not agent:
            raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' 不存在")

        return {"status": "success", "agent": agent}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取Agent失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


@router.put("/agents/{agent_id}")
async def update_agent(agent_id: str, request: AgentUpdateRequest):
    """更新 Agent（薄封装：委托 AgentService，404 语义与响应体不变）"""
    from backend.api.services.agent_service import AgentService

    try:
        return await AgentService().update_agent(
            agent_id, request.dict(exclude_unset=True)
        )
    except AgentNotFoundError:
        raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' 不存在")


async def _impl_update_agent(agent_id: str, request: AgentUpdateRequest):
    """更新 Agent（实现体：E2-A4 起仅由 AgentService 委托调用）

    局部更新语义由 ``request.dict(exclude_unset=True)`` 保证——薄封装把
    已显式设置的键透传，服务层重建 ``AgentUpdateRequest`` 后同样只有这些键
    处于「已设置」状态。
    """
    try:
        agents = _load_agents()
        agent_index = next((i for i, a in enumerate(agents) if a["id"] == agent_id), None)

        if agent_index is None:
            raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' 不存在")

        agent = agents[agent_index]

        # 更新字段
        update_data = request.dict(exclude_unset=True)
        for key, value in update_data.items():
            if value is not None:
                # B4: 空模型字符串（含纯空白）回退到默认模型 "main"
                # 旧逻辑 `value and not value.strip()` 在 value="" 时短路为 False，导致空字符串不回退
                if key == "model" and isinstance(value, str) and not value.strip():
                    value = "main"
                agent[key] = value

        agent["updated_at"] = datetime.now().isoformat()
        _save_agents(agents)

        return {"status": "success", "agent": agent, "message": "Agent 更新成功"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"更新Agent失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


def _cleanup_agent_graph_db(agent_id: str) -> None:
    """清理指定助手的图数据库实例及 db 文件。"""
    # 从注册表移除并关闭实例
    try:
        from backend.dependencies import remove_graph_database
        remove_graph_database(agent_id)
    except Exception as e:
        logger.warning(f"清理图数据库实例失败 (agent_id={agent_id}): {e}")

    # 删除 per-agent db 文件
    try:
        from backend.core.graph.config import get_graph_config
        db_path = get_graph_config(agent_id=agent_id).database_path
        if db_path and os.path.exists(db_path):
            os.remove(db_path)
            logger.info(f"已删除图数据库文件: {db_path}")
    except Exception as e:
        logger.warning(f"删除图数据库文件失败 (agent_id={agent_id}): {e}")


def _cleanup_agent_vector_collection(agent_id: str) -> None:
    """清理指定助手的记忆向量集合（四个向量后端共用的统一入口）。

    通过 ``backend.dependencies.get_memory_manager()`` 取得 MemoryManager，
    再取其持有的向量存储实例（``_vector_store``），调用统一方法
    ``delete_agent_collection(agent_id)``。

    去重说明（A3-2）：此处原先是 ``_cleanup_agent_weaviate_collection``，
    其实现就是从 ``memory_manager._vector_store`` 调 ``delete_agent_collection``，
    只是命名绑定到 Weaviate。Weaviate / Chroma / Milvus Lite / Qdrant 四个后端
    现已统一提供该方法（``default`` 一律返回 False，禁止删历史集合），
    因此改为单一统一入口、并移除旧的 Weaviate 专用调用——两者若共存，
    同一个集合会被删除两次。此改动与旧行为等价（旧路径同样只走 ``_vector_store``），
    不产生行为回归。

    任一环节异常均只记 warning，不阻断后续清理步骤（与其它 _cleanup_* 一致）。
    """
    try:
        from backend.dependencies import get_memory_manager

        memory_manager = get_memory_manager()
        if memory_manager is None:
            logger.debug(f"memory_manager 未就绪，跳过向量集合清理 (agent_id={agent_id})")
            return

        vector_store = getattr(memory_manager, "_vector_store", None)
        if vector_store is None:
            logger.debug(f"向量存储未启用，跳过向量集合清理 (agent_id={agent_id})")
            return

        delete_fn = getattr(vector_store, "delete_agent_collection", None)
        if not callable(delete_fn):
            logger.debug(
                f"向量存储 {type(vector_store).__name__} 不支持 delete_agent_collection，"
                f"跳过清理 (agent_id={agent_id})"
            )
            return

        if delete_fn(agent_id):
            logger.info(
                f"已删除 agent 向量集合 (agent_id={agent_id}, 后端={type(vector_store).__name__})"
            )
        else:
            # 返回 False 属正常情况：default 历史集合禁删 / 集合尚未懒创建 / 后端不可用
            logger.debug(
                f"向量集合未删除 (agent_id={agent_id}, 后端={type(vector_store).__name__})"
            )
    except Exception as e:
        logger.warning(f"清理 agent 向量集合失败 (agent_id={agent_id}): {e}")


def _cleanup_agent_memory_tables(agent_id: str) -> None:
    """清理指定助手的 per-agent 记忆表及映射记录。

    - DROP TABLE memories_{safe_agent_id}（如果存在）
    - DELETE FROM agent_memory_tables WHERE agent_id = ?
    - DELETE FROM rejected_content WHERE session_id LIKE 'agent-{agent_id}%'
    """
    import re

    try:
        from backend.dependencies import _resolve_state

        state = _resolve_state()
        memory_manager = state.memory_manager
        if memory_manager is None:
            logger.debug(f"memory_manager 未就绪，跳过记忆表清理 (agent_id={agent_id})")
            return

        # 复用 MemoryManager 的表名生成逻辑，确保命名一致
        table_name = memory_manager._get_table_name(agent_id)
        if table_name == "memories":
            # default agent 不清理主表
            logger.debug(f"默认 agent 不清理主表 (agent_id={agent_id})")
            return

        conn = memory_manager._get_connection()
        try:
            cursor = conn.cursor()

            # 1. 检查表是否存在，存在则 DROP
            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (table_name,),
            )
            if cursor.fetchone():
                cursor.execute(f"DROP TABLE IF EXISTS {table_name}")
                logger.info(f"已删除 agent 记忆表: {table_name} (agent_id={agent_id})")
            else:
                logger.debug(f"agent 记忆表不存在，跳过 DROP (agent_id={agent_id}, table={table_name})")

            # 2. 删除 agent_memory_tables 中的映射记录
            cursor.execute(
                "DELETE FROM agent_memory_tables WHERE agent_id = ?",
                (agent_id,),
            )
            deleted_rows = cursor.rowcount
            if deleted_rows > 0:
                logger.info(
                    f"已删除 agent_memory_tables 映射记录: {deleted_rows} 条 (agent_id={agent_id})"
                )

            # 3. 删除 rejected_content 中该 agent 的记录（通过 session_id 前缀匹配）
            cursor.execute(
                "DELETE FROM rejected_content WHERE session_id LIKE ?",
                (f"{agent_id}%",),
            )
            rejected_deleted = cursor.rowcount
            if rejected_deleted > 0:
                logger.info(
                    f"已删除 rejected_content 记录: {rejected_deleted} 条 (agent_id={agent_id})"
                )

            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        logger.warning(f"清理 agent 记忆表失败 (agent_id={agent_id}): {e}")


def _cleanup_agent_knowledge(agent_id: str) -> None:
    """清理指定 agent 的独立知识库资源（default 受保护，不清理）。

    - 关闭并移除 KnowledgeManager（非 default 同时删除其 Weaviate collection）
    - 删除 `data/knowledge_{slug}.db`（含 -wal/-shm）与旧 `knowledge_{safe}.db`
    - 删除 `data/knowledge_files/{slug}/` 与旧 `knowledge_files/{safe}/` 目录
    """
    import shutil

    try:
        from backend.core.knowledge.config import resolve_project_path
        from backend.core.knowledge.manager import (
            DEFAULT_AGENT_ID,
            agent_storage_slug,
            safe_agent_id,
        )
        from backend.dependencies import _resolve_state

        slug = agent_storage_slug(agent_id)
        if slug == DEFAULT_AGENT_ID:
            logger.debug(f"默认 agent 不清理知识库 (agent_id={agent_id})")
            return

        state = _resolve_state()
        registry = getattr(state, "knowledge_registry", None)
        if registry is None:
            logger.debug(f"知识库注册表未就绪，跳过知识库清理 (agent_id={agent_id})")
            return

        config = registry.config
        # 1. 关闭管理器并删除 per-agent collection（default 保护在 close_agent 内部）
        registry.close_agent(agent_id)

        # 2. 删除 per-agent SQLite 数据库文件（含 WAL/SHM）
        #    新 slug 与旧 safe 命名都可能存在：旧命名仅供升级前数据清理使用
        db_dir = resolve_project_path(str(config["db_dir"]))
        db_prefix = str(config["db_filename_prefix"])
        files_base = resolve_project_path(str(config["files_dir"]))
        legacy = safe_agent_id(agent_id)
        slug_db = os.path.join(db_dir, f"{db_prefix}_{slug}.db")
        slug_files = os.path.join(files_base, slug)
        # F-3: 仅当本 agent 已有独立存储（slug 库/目录存在）时才清理 legacy 旧库；
        # 否则该旧库可能是其他碰撞 agent 尚未迁移的唯一数据源，删除会连带丢数据。
        has_own_store = os.path.exists(slug_db) or os.path.isdir(slug_files)
        db_names = [f"{db_prefix}_{slug}.db"]
        if has_own_store and legacy != slug:
            db_names.append(f"{db_prefix}_{legacy}.db")
        for db_name in db_names:
            db_path = os.path.join(db_dir, db_name)
            for suffix in ("", "-wal", "-shm"):
                candidate = f"{db_path}{suffix}"
                if os.path.exists(candidate):
                    try:
                        os.remove(candidate)
                        logger.info(f"已删除 agent 知识库数据库文件: {candidate}")
                    except OSError as exc:
                        logger.warning(f"删除 agent 知识库数据库文件失败 ({candidate}): {exc}")

        # 3. 删除 per-agent 文件目录（新 slug + 满足条件时的旧 safe）
        dir_names = [slug]
        if has_own_store and legacy != slug:
            dir_names.append(legacy)
        for dir_name in dir_names:
            files_root = os.path.join(files_base, dir_name)
            if os.path.isdir(files_root):
                shutil.rmtree(files_root, ignore_errors=True)
                logger.info(f"已删除 agent 知识库文件目录: {files_root}")
    except Exception as e:
        logger.warning(f"清理 agent 知识库失败 (agent_id={agent_id}): {e}")


def _cleanup_agent_resources(agent_id: str) -> None:
    """清理指定助手的全部 per-agent 资源（图数据库 + 向量集合 + 记忆表 + 知识库）。"""
    _cleanup_agent_graph_db(agent_id)
    # A3-2：向量集合走统一入口（覆盖 Weaviate/Chroma/Milvus Lite/Qdrant），
    # 原 Weaviate 专用调用已并入此入口，避免同一集合被删两次
    _cleanup_agent_vector_collection(agent_id)
    _cleanup_agent_memory_tables(agent_id)
    _cleanup_agent_knowledge(agent_id)


@router.delete("/agents/{agent_id}")
async def delete_agent(agent_id: str):
    """删除 Agent（薄封装：委托 AgentService，404/400 语义与响应体不变）"""
    from backend.api.services.agent_service import AgentService

    try:
        return await AgentService().delete_agent(agent_id)
    except AgentNotFoundError:
        raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' 不存在")


async def _impl_delete_agent(agent_id: str):
    """删除 Agent（实现体：E2-A4 起仅由 AgentService 委托调用）"""
    try:
        agents = _load_agents()
        agent = next((a for a in agents if a["id"] == agent_id), None)

        if not agent:
            raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' 不存在")

        if agent.get("is_default", False):
            raise HTTPException(status_code=400, detail="不能删除默认 Agent")

        agents = [a for a in agents if a["id"] != agent_id]
        _save_agents(agents)

        # 清理该助手的全部 per-agent 资源（图数据库 + 向量集合 + 记忆表 + 知识库）
        _cleanup_agent_resources(agent_id)

        return {"status": "success", "message": f"Agent '{agent_id}' 已删除"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"删除Agent失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


@router.post("/agents/{agent_id}/clone")
async def clone_agent(agent_id: str):
    """克隆 Agent"""
    try:
        agents = _load_agents()
        source_agent = next((a for a in agents if a["id"] == agent_id), None)

        if not source_agent:
            raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' 不存在")

        now = datetime.now().isoformat()
        new_agent = {
            **source_agent,
            "id": _generate_agent_id(),
            "name": f"{source_agent['name']} (副本)",
            "is_default": False,
            "created_at": now,
            "updated_at": now,
        }
        # B9: {**source_agent} 会保留源 agent 的 agent_id，显式修正为克隆体自身 id
        # （auto_fill 只补缺失字段、不纠正错值，否则克隆体身份指向源 agent）
        new_agent["agent_id"] = new_agent["id"]

        agents.append(new_agent)
        _save_agents(agents)

        return {"status": "success", "agent": new_agent, "message": "Agent 克隆成功"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"克隆Agent失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="内部服务器错误")


@router.get("/agents/{agent_id}/stats")
async def get_agent_stats(agent_id: str):
    """获取 Agent 统计信息"""
    from backend.dependencies import get_context_manager

    try:
        agents = _load_agents()
        agent = next((a for a in agents if a["id"] == agent_id), None)

        if not agent:
            raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' 不存在")

        context_mgr = get_context_manager()
        sessions = context_mgr.list_sessions()
        # NEW-1: 精确段匹配——纯前缀匹配在 agent_id 存在前缀关系时会统计互串
        agent_sessions = [
            s for s in sessions
            if s.get("id", "") == f"agent-{agent_id}"
            or s.get("id", "").startswith(f"agent-{agent_id}-")
        ]

        return {
            "status": "success",
            "agent_id": agent_id,
            "session_count": len(agent_sessions),
            "total_messages": sum(s.get("message_count", 0) for s in agent_sessions),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"获取Agent统计失败: {str(e)}")


@router.get("/agents/{agent_id}/context")
async def get_agent_context(agent_id: str, limit: int = 20):
    """获取Agent上下文

    Args:
        agent_id: Agent唯一标识
        limit: 返回的最大消息数量
    """
    from backend.dependencies import get_context_manager

    try:
        agents = _load_agents()
        agent = next((a for a in agents if a["id"] == agent_id), None)

        if not agent:
            raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' 不存在")

        context_mgr = get_context_manager()
        # B10: 会话键与聊天写入统一（chat.py 以 f"agent-{agent_id}" 持久化）；
        # get_context_summary / get_message_history 内部以传入参数作为 session 键查内存 store
        session_key = f"agent-{agent_id}"
        summary = context_mgr.get_context_summary(session_key)
        messages = context_mgr.get_message_history(session_key, limit=limit)

        return {
            "status": "success",
            "agent_id": agent_id,
            "has_context": summary.get("has_context", False),
            "session_id": summary.get("session_id"),
            "last_active": summary.get("last_active"),
            "created_at": summary.get("created_at"),
            "updated_at": summary.get("updated_at"),
            "total_messages": summary.get("total_messages", 0),
            "role_counts": summary.get("role_counts", {}),
            "recent_messages": messages,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"获取Agent上下文失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"获取Agent上下文失败: {str(e)}")


@router.delete("/agents/{agent_id}/context")
async def clear_agent_context(agent_id: str):
    """清空Agent上下文

    Args:
        agent_id: Agent唯一标识
    """
    from backend.dependencies import get_context_manager

    try:
        agents = _load_agents()
        agent = next((a for a in agents if a["id"] == agent_id), None)

        if not agent:
            raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' 不存在")

        context_mgr = get_context_manager()
        # B10: 会话键与聊天写入统一（chat.py 以 f"agent-{agent_id}" 持久化）；
        # clear_context 内部以传入参数作为 session 键清空消息并删除会话文件
        context_mgr.clear_context(f"agent-{agent_id}")

        return {"status": "success", "message": f"Agent '{agent_id}' 的上下文已清空"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"清空Agent上下文失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"清空Agent上下文失败: {str(e)}")
