"""ChatService 契约适配层。

契约唯一来源：``public/interface_stub/chat_service.pyi``。本模块 5 个方法的参数名、
参数顺序、默认值与 ``is_async`` 与该存根逐字一致，任何签名漂移都视为契约违规
（由 ``tests/units/test_chat_service_adapter.py`` 用 AST 比对守护）。

本层只做「参数规整 + 委托 + 逐块透传」，不复刻任何聊天业务逻辑。

委托目标与选择理由
------------------
- ``chat`` / ``stream_chat`` / ``memory_agent_stream_chat`` / ``summary_agent_stream_chat``
  委托 ``backend/api/routers/chat.py`` 的同名路由 handler。理由：这 4 条链路的**编排**
  （Agent 配置读取、会话引导、记忆检索、工具集装配、隐藏系统提示词、日记条目捕获、
  上下文替换）只存在于路由层；核心层的 ``backend/core/chat/stream.py::generate_chat_stream``
  是纯事件生成器，必须先被编排喂入 ``agent_config`` / ``messages`` / ``tools`` / ``session_id``
  才能工作，核心层本身没有可复用的编排入口（既有先例：``backend/core/websocket/handlers.py``
  同样从路由层复用 ``build_messages`` / ``get_agent_config``）。因此这里选择委托路由 handler，
  而不是在适配层复刻一份编排逻辑——否则会形成双份真相，后续路由演进必然漂移。
- ``get_chat_history`` 委托核心层 ``ContextManager.get_messages``：其返回值 ``List[Dict]``
  与契约返回类型一一对应，无需经过路由 handler 的响应包装。

流式语义（硬约束）
------------------
- 3 个 ``AsyncIterator[str]`` 方法一律实现为**异步生成器**，用 ``async for`` 逐块 ``yield``；
  不缓存、不 join、不先收集，保证 SSE 首字节时延不被破坏。
- 生成器被关闭（客户端断开）时，``aclose()`` 上游 ``body_iterator``，使路由层 ``finally``
  的清理（用户消息持久化、assistant 消息落库、上游 vLLM 流释放）照常执行。

导入与异常策略
--------------
- 全部延迟导入（方法体内 import），避免 ``api → services → api`` 的模块级循环导入。
- 不吞异常：路由 handler 用 ``except Exception -> HTTPException(500)`` 统一包裹的底层异常
  会被恢复并继续向上抛，保持契约声明的 ``LLMError`` 等语义。

@version 1.0.0
@see public/interface_stub/chat_service.pyi
"""

from typing import Any, AsyncIterator, Dict, List, Optional

from backend.core.logging_config import get_contextual_logger

logger = get_contextual_logger(__name__)


async def _iter_stream_body(response: Any) -> AsyncIterator[str]:
    """把路由层 ``StreamingResponse.body_iterator`` 逐块透传为 ``str``。

    逐块透传（流式契约）：拿到一块就立刻 yield，绝不先收集再返回。
    finally 中 ``aclose()`` 上游生成器，把「客户端断开 / 适配层被关闭」的信号传播到
    路由层 ``finally`` 的清理逻辑（消息落库、上游 vLLM 流释放）。

    Args:
        response: 路由 handler 返回的 ``StreamingResponse``（或等价带 ``body_iterator`` 的对象）

    Yields:
        上游产出的每一个文本块（原样，不做拼接）

    Raises:
        TypeError: 委托对象未提供 ``body_iterator``（说明路由层语义已变化）
    """
    body_iterator = getattr(response, "body_iterator", None)
    if body_iterator is None:
        raise TypeError(
            f"委托的路由 handler 未返回可迭代流（缺少 body_iterator）: {type(response).__name__}"
        )
    try:
        async for chunk in body_iterator:
            if isinstance(chunk, (bytes, bytearray)):
                chunk = chunk.decode("utf-8", errors="replace")
            yield chunk
    finally:
        aclose = getattr(body_iterator, "aclose", None)
        if aclose is not None:
            try:
                await aclose()
            except Exception as exc:  # noqa: BLE001 - 关闭上游失败不应掩盖原始异常
                logger.warning(f"关闭上游流失败: {exc}")


class ChatService:
    """聊天服务契约实现（适配层）。

    5 个方法签名严格匹配 ``public/interface_stub/chat_service.pyi``，实现只做委托。
    """

    async def chat(
        self,
        message: str,
        agent_id: str = "default",
        stream: bool = True,
        images: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """非流式聊天，返回 ``{status, response, session_id, tokens_used}``。

        委托 ``backend/api/routers/chat.py::chat``：非流式编排（记忆检索、上下文构建、
        工具调用循环、响应落库）整体内联在该 handler 中，核心层没有对应的非流式入口。
        ``stream`` 原样透传给请求模型（该 handler 语义上始终走非流式 LLM 调用）。

        Raises:
            LLMError: 模型调用失败（路由包裹后由本层恢复原始异常）
            HTTPException: 路由层显式抛出的 HTTP 语义错误（如 agent 不存在）
        """
        from fastapi import HTTPException

        from backend.api.routers import chat as chat_router

        request = chat_router.ChatRequest(
            message=message,
            agent_id=agent_id,
            stream=stream,
            images=images,
        )
        try:
            return await chat_router.chat(request)
        except HTTPException as exc:
            # 路由 handler 以 `except Exception as e: raise HTTPException(500, detail=str(e))`
            # 统一包裹了底层异常；契约声明的是 LLMError 等原始异常，故在此恢复并继续向上抛。
            original = exc.__cause__ or exc.__context__
            if original is not None and not isinstance(original, HTTPException):
                raise original from None
            raise

    async def stream_chat(
        self,
        message: str,
        agent_id: str = "default",
        images: Optional[List[str]] = None,
    ) -> AsyncIterator[str]:
        """流式聊天，逐块 yield SSE 文本块。

        委托 ``backend/api/routers/chat.py::stream_chat``：该 handler 内部消费核心层
        ``generate_chat_stream``，并已完成 Agent 配置、会话引导、记忆检索、工具装配、
        消息构建与持久化编排（核心层无此编排入口）。本方法按块透传，不改变流式时序。

        Raises:
            LLMError: 模型调用失败（流内错误以 SSE ``error`` 事件产出，与既有端点一致）
            HTTPException: 路由层在建立流之前抛出的 HTTP 语义错误
        """
        from backend.api.routers import chat as chat_router

        request = chat_router.ChatRequest(
            message=message,
            agent_id=agent_id,
            images=images,
        )
        response = await chat_router.stream_chat(request)
        # 逐块透传；自身被关闭（客户端断开）时确定性关闭上游流，触发路由层 finally 清理。
        stream = _iter_stream_body(response)
        try:
            async for chunk in stream:
                yield chunk
        finally:
            await stream.aclose()

    async def get_chat_history(
        self, session_id: str, limit: int = 50
    ) -> List[Dict[str, Any]]:
        """获取会话历史消息列表。

        委托核心层 ``ContextManager.get_messages``（返回 ``List[Dict]``，与契约一致）。
        注意：路由层 handler 额外的「``agent-`` 前缀会话自动补建」属于 HTTP 层副作用，
        适配层保持只读语义，不复制该副作用。

        Raises:
            ValueError: session_id 未通过上下文层白名单校验（路径穿越防御）
        """
        from backend.dependencies import get_context_manager

        return get_context_manager().get_messages(session_id, limit=limit)

    async def memory_agent_stream_chat(
        self,
        message: str,
        agent_id: str = "memory-agent",
        images: Optional[List[str]] = None,
    ) -> AsyncIterator[str]:
        """记忆管理 Agent 流式聊天（带上下文持久化）。

        委托 ``backend/api/routers/chat.py::memory_agent_stream_chat``：固定会话引导、
        隐藏系统提示词 ``MEMORY_AGENT_HIDDEN_SYSTEM_PROMPT``、assistant 类别工具装配
        与消息持久化均内联在该 handler 中，核心层无等价入口。

        Raises:
            LLMError: 模型调用失败（流内错误以 SSE ``error`` 事件产出）
            HTTPException: 路由层在建立流之前抛出的 HTTP 语义错误（如模型不可用）
        """
        from backend.api.routers import chat as chat_router

        request = chat_router.MemoryAgentChatRequest(
            message=message,
            agent_id=agent_id,
            images=images,
        )
        response = await chat_router.memory_agent_stream_chat(request)
        stream = _iter_stream_body(response)
        try:
            async for chunk in stream:
                yield chunk
        finally:
            await stream.aclose()

    async def summary_agent_stream_chat(
        self,
        message: str,
        agent_id: str = "summary-agent",
        images: Optional[List[str]] = None,
    ) -> AsyncIterator[str]:
        """摘要 Agent 流式聊天，自动调用 save_diary_entry 工具。

        委托 ``backend/api/routers/chat.py::summary_agent_stream_chat``：摘要模型回退策略、
        ``SUMMARY_AGENT_HIDDEN_SYSTEM_PROMPT``、summary 类别工具装配、``on_tool_result``
        捕获日记条目以及目标会话上下文替换全部内联在该 handler 中，核心层无等价入口。

        Raises:
            LLMError: 模型调用失败（流内错误以 SSE ``error`` 事件产出）
            HTTPException: 路由层在建立流之前抛出的 HTTP 语义错误（如模型不可用）
        """
        from backend.api.routers import chat as chat_router

        request = chat_router.SummaryAgentChatRequest(
            message=message,
            agent_id=agent_id,
            images=images,
        )
        response = await chat_router.summary_agent_stream_chat(request)
        stream = _iter_stream_body(response)
        try:
            async for chunk in stream:
                yield chunk
        finally:
            await stream.aclose()


__all__ = ["ChatService"]
