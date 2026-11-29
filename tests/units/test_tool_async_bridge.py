"""ToolRegistry 同步/异步工具桥回归测试（G1）。

覆盖修复点：
    - 同步 ``call_tool`` 在事件循环线程内遇到协程工具时，原先用子线程 +
      ``asyncio.run`` 跨循环执行并阻塞主循环；修复后返回明确引导错误
    - 同步上下文仍可直接执行协程工具（``asyncio.run`` 同线程）
"""

import pytest

pytestmark = pytest.mark.unit


def _register_probe(name: str, impl):
    from backend.core.tools.registry import tool_registry

    tool_registry.register(
        name,
        "G1 测试工具",
        {"type": "object", "properties": {"value": {"type": "integer"}}},
        function=impl,
    )
    return tool_registry


def _cleanup_probe(name: str):
    from backend.core.tools.registry import tool_registry

    tool_registry._tools.pop(name, None)


@pytest.mark.asyncio
async def test_call_tool_in_async_context_returns_guidance():
    """G1: 异步上下文中同步调用协程工具应返回 call_tool_async 引导错误。"""
    name = "g1_async_probe"

    async def _impl(value: int = 0):
        return value

    registry = _register_probe(name, _impl)
    try:
        result = registry.call_tool(name, {"value": 1})
        assert result["success"] is False
        assert "call_tool_async" in result["error"]
    finally:
        _cleanup_probe(name)


def test_call_tool_in_sync_context_runs_coroutine_tool():
    """G1: 同步上下文仍可直接执行协程工具（同线程 asyncio.run）。"""
    name = "g1_sync_probe"

    async def _impl(value: int = 0):
        return value * 2

    registry = _register_probe(name, _impl)
    try:
        result = registry.call_tool(name, {"value": 21})
        assert result["success"] is True
        assert result["result"] == 42
    finally:
        _cleanup_probe(name)
