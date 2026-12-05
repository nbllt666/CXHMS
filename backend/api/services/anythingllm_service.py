"""AnythingLLMService 契约适配层实现。

契约唯一来源：``public/interface_stub/anythingllm_service.pyi``（@version 1.1.0）。
本模块 12 个方法的参数名、参数顺序、默认值个数、返回注解与 ``is_async`` 与该存根
逐字一致，任何签名漂移都视为契约违规（由
``tests/units/test_anythingllm_service_adapter.py`` 用 AST 比对守护）。

设计约束（对应 E2 裁决 A）
--------------------------
- 本层只做「参数规整 + 委托」，不复刻任何 AnythingLLM 业务逻辑；真正的实现仍在
  ``backend/api/routers/anythingllm.py``（agents 映射 workspaces、会话持久化、
  LLM 编排、SSE 生成器）。
- 全部委托目标**延迟导入**（方法体内 ``from backend.api.routers import anythingllm``），
  模块级只依赖 ``typing`` 与 ``fastapi.responses``（后者用于真实返回注解，
  避免 ``from __future__ import annotations`` 把 ``slug: str`` 变成字符串注解而
  与契约测试的类型比对不一致），避免 ``api → services → api`` 的模块级循环导入。
- 契约声明为 ``Dict[str, Any]`` 的请求体，先构造路由层对应的 Pydantic 模型再委托，
  以便请求体校验与默认值仍由模型单一维护（避免在适配层复制一份默认值真相）。
- 异常继续向上抛：``HTTPException``（403/400/404/500）与 Pydantic
  ``ValidationError`` 原样穿透，本层不做类型转换、不兜底吞掉。
- 本层不新增 HTTP 调用、不引入新依赖、不读取 API Key、不联网。

委托映射（E2-A4 起委托目标为路由模块的 ``_impl_*`` 实现体，而非同名 endpoint）
---------------------------------------------------------------------------------
    verify_api_key        → anythingllm._impl_verify_api_key(authorization)
    auth                  → anythingllm._impl_auth(authorization=None)
    list_models           → anythingllm._impl_list_models(authorization=None)
    chat_completions      → anythingllm._impl_chat_completions(OpenAIChatRequest(**request), authorization=None)
    list_workspaces       → anythingllm._impl_list_workspaces(authorization=None)
    create_workspace      → anythingllm._impl_create_workspace(WorkspaceCreateRequest(**request), authorization=None)
    get_workspace         → anythingllm._impl_get_workspace(slug, authorization=None)
    update_workspace      → anythingllm._impl_update_workspace(slug, WorkspaceUpdateRequest(**request), authorization=None)
    delete_workspace      → anythingllm._impl_delete_workspace(slug, authorization=None)
    workspace_chat        → anythingllm._impl_workspace_chat(slug, WorkspaceChatRequest(**request), authorization=None)
    workspace_stream_chat → anythingllm._impl_workspace_stream_chat(slug, WorkspaceChatRequest(**request), authorization=None)
    workspace_chats       → anythingllm._impl_workspace_chats(slug, authorization=None)

路由侧同名 endpoint 已是「薄封装 → 本适配层」，因此本层若再委托 endpoint 会形成
endpoint → service → endpoint 的无限递归；委托 ``_impl_*``（未经装饰器的实现体）
可切断该环，同时保持原有 403/400/404/500 与 SSE 行为不变。

authorization 处理说明
----------------------
契约只在 ``verify_api_key`` 上声明 ``authorization`` 参数，其余 11 个方法的契约签名
不含该参数。因此这些方法一律显式传 ``authorization=None``（等价于「未携带 Bearer
token」）：当 ``security.api_key_enabled=true`` 时由路由层 ``verify_api_key`` 抛出
403，与契约 docstring 声明的 ``Raises: HTTPException(403)`` 一致；当为 false 时放行。
显式传 ``None`` 而不是省略，避免把路由层 ``Header(None)`` 的 ``FieldInfo`` 默认值
对象当作真实 token 传入。

@version 1.0.0
@see public/interface_stub/anythingllm_service.pyi
"""

from typing import Any, Dict, Optional

from fastapi.responses import StreamingResponse


class AnythingLLMService:
    """AnythingLLM 兼容 API 服务接口适配实现。

    提供 AnythingLLM Developer API 兼容端点，将 CXHMS agents 映射为 workspaces。
    数据必须符合 ``public/schema/anythingllm_workspace.json`` 和
    ``public/schema/openai_chat_completion.json``（校验由路由层与数据契约承担）。
    """

    async def verify_api_key(self, authorization: Optional[str] = None) -> None:
        """验证 Bearer token。

        当 ``security.api_key_enabled=false`` 时直接放行。
        当 ``security.api_key_enabled=true`` 时校验 ``Authorization: Bearer <token>``。

        Args:
            authorization: Authorization header 值（``Bearer <token>``）；``None`` 视为未携带。

        Raises:
            HTTPException(403): token 不匹配或缺失（当 api_key_enabled=true 时）
        """
        from backend.api.routers import anythingllm as anythingllm_router

        return await anythingllm_router._impl_verify_api_key(authorization)

    async def auth(self) -> Dict[str, Any]:
        """GET /v1/auth — 验证 API token。

        Returns:
            ``{"authenticated": true}``

        Raises:
            HTTPException(403): 未授权（由 verify_api_key 抛出）
        """
        from backend.api.routers import anythingllm as anythingllm_router

        return await anythingllm_router._impl_auth(authorization=None)

    async def list_models(self) -> Dict[str, Any]:
        """GET /v1/openai/models — 列出可用模型。

        Returns:
            ``{"object": "list", "data": [{"id", "object", "owned_by"}, ...]}``
            包含 model_router 配置的模型 + ``agent:*`` 格式的 agent 列表。
        """
        from backend.api.routers import anythingllm as anythingllm_router

        return await anythingllm_router._impl_list_models(authorization=None)

    async def chat_completions(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """POST /v1/openai/chat/completions — OpenAI 兼容聊天补全。

        Args:
            request: ``{model, messages, stream, temperature, max_tokens}``；
                ``model`` 支持 ``agent:<id>`` 格式。

        Returns:
            非流式：标准 OpenAI ChatCompletion 响应；
            流式（``stream=true``）：路由返回的 ``StreamingResponse``（SSE）原样透传。

        Raises:
            HTTPException(404): ``model="agent:<id>"`` 但 agent 不存在
            HTTPException(500): LLM 调用失败
            pydantic.ValidationError: 请求体缺少必填字段（如 ``messages``）
        """
        from backend.api.routers import anythingllm as anythingllm_router

        payload = anythingllm_router.OpenAIChatRequest(**request)
        return await anythingllm_router._impl_chat_completions(payload, authorization=None)

    async def list_workspaces(self) -> Dict[str, Any]:
        """GET /v1/workspaces — 列出所有 workspace。

        Returns:
            ``{"workspaces": [{"id", "name", "slug", "createdAt"}, ...]}``，``slug = agent_id``。
        """
        from backend.api.routers import anythingllm as anythingllm_router

        return await anythingllm_router._impl_list_workspaces(authorization=None)

    async def create_workspace(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """POST /v1/workspace/new — 创建 workspace。

        Args:
            request: ``{"name": <workspace_name>}``

        Returns:
            ``{"workspace": {...}, "message": "..."}``

        Raises:
            HTTPException(400): 名称或 slug 重复
            pydantic.ValidationError: 请求体缺少 ``name``
        """
        from backend.api.routers import anythingllm as anythingllm_router

        payload = anythingllm_router.WorkspaceCreateRequest(**request)
        return await anythingllm_router._impl_create_workspace(payload, authorization=None)

    async def get_workspace(self, slug: str) -> Dict[str, Any]:
        """GET /v1/workspace/{slug} — 获取 workspace 详情。

        Args:
            slug: workspace slug（= agent_id）

        Returns:
            ``{"workspace": {"id", "name", "slug", "createdAt", "settings", "embedCount"}}``

        Raises:
            HTTPException(404): slug 不存在
        """
        from backend.api.routers import anythingllm as anythingllm_router

        return await anythingllm_router._impl_get_workspace(slug, authorization=None)

    async def update_workspace(self, slug: str, request: Dict[str, Any]) -> Dict[str, Any]:
        """POST /v1/workspace/{slug}/update — 更新 workspace 设置。

        Args:
            slug: workspace slug
            request: ``{"name": ..., "settings": ...}``

        Returns:
            ``{"workspace": {...}, "message": "..."}``

        Raises:
            HTTPException(404): slug 不存在
        """
        from backend.api.routers import anythingllm as anythingllm_router

        payload = anythingllm_router.WorkspaceUpdateRequest(**request)
        return await anythingllm_router._impl_update_workspace(slug, payload, authorization=None)

    async def delete_workspace(self, slug: str) -> Dict[str, Any]:
        """DELETE /v1/workspace/{slug} — 删除 workspace。

        Args:
            slug: workspace slug

        Returns:
            ``{"success": true, "error": null}``

        Raises:
            HTTPException(404): slug 不存在
            HTTPException(400): 试图删除默认 workspace
        """
        from backend.api.routers import anythingllm as anythingllm_router

        return await anythingllm_router._impl_delete_workspace(slug, authorization=None)

    async def workspace_chat(self, slug: str, request: Dict[str, Any]) -> Dict[str, Any]:
        """POST /v1/workspace/{slug}/chat — 非流式 workspace 聊天。

        Args:
            slug: workspace slug
            request: ``{"message": ..., "mode": "chat", "sessionId": ...}``

        Returns:
            ``{"id": ..., "textResponse": ..., "sources": [], "mode": ...}``

        Raises:
            HTTPException(404): slug 不存在
            HTTPException(500): LLM 调用失败
        """
        from backend.api.routers import anythingllm as anythingllm_router

        payload = anythingllm_router.WorkspaceChatRequest(**request)
        return await anythingllm_router._impl_workspace_chat(slug, payload, authorization=None)

    async def workspace_stream_chat(self, slug: str, request: Dict[str, Any]) -> StreamingResponse:
        """POST /v1/workspace/{slug}/stream-chat — 流式 workspace 聊天。

        Args:
            slug: workspace slug
            request: ``{"message": ..., "mode": "chat", "sessionId": ...}``

        Returns:
            路由层构造的 ``StreamingResponse``（SSE），原样透传，不做缓冲或重新包装。

        Raises:
            HTTPException(404): slug 不存在
        """
        from backend.api.routers import anythingllm as anythingllm_router

        payload = anythingllm_router.WorkspaceChatRequest(**request)
        return await anythingllm_router._impl_workspace_stream_chat(slug, payload, authorization=None)

    async def workspace_chats(self, slug: str) -> Dict[str, Any]:
        """GET /v1/workspace/{slug}/chats — 获取聊天历史。

        Args:
            slug: workspace slug

        Returns:
            ``{"history": [{"id", "role", "content", "createdAt"}, ...]}``

        Raises:
            HTTPException(404): slug 不存在
        """
        from backend.api.routers import anythingllm as anythingllm_router

        return await anythingllm_router._impl_workspace_chats(slug, authorization=None)
