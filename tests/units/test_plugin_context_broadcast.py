"""PluginContext.broadcast_message 事件循环调度单元测试。

覆盖修复点：
    - 插件同步回调 / 工作线程中不再使用 ``asyncio.run`` 驱动主事件循环创建的
      WebSocket 连接（跨循环使用会导致 "attached to a different loop"、
      消息静默丢失、每次广播新建并关闭循环）
    - 统一调度策略：
        1. 当前线程运行中的主循环 → ``asyncio.ensure_future``
        2. 已记录主循环且仍在运行 → ``asyncio.run_coroutine_threadsafe``（不等待结果）
        3. 均不可用 → 记录 warning 并丢弃，禁止 ``asyncio.run``
    - 惰性绑定主事件循环引用（``bind_main_loop``）

设计原则：
    - ``_ws_manager`` 全部用 ``MagicMock`` / 自定义协程函数伪造，不连真实 WebSocket
    - 跨线程路径使用真实运行中的事件循环线程验证「确实在主循环内执行」且「调用方不阻塞」
"""

import asyncio
import inspect
import threading
import time
from unittest.mock import MagicMock

import pytest

from backend.core.plugins import context as context_module
from backend.core.plugins.context import PluginContext

pytestmark = pytest.mark.unit


# --------------------------------------------------------------------------- #
# 工具：构造 PluginContext / 主循环线程
# --------------------------------------------------------------------------- #


def _make_context(ws_manager=None) -> PluginContext:
    """构造一个仅注入 fake WebSocket 管理器的 PluginContext"""
    context = PluginContext(plugin_id="test-plugin", plugin_name="测试插件")
    context._ws_manager = ws_manager if ws_manager is not None else MagicMock()
    return context


def _start_loop_thread():
    """启动一个真实运行的事件循环线程，返回 (loop, thread)"""
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    # 等待循环真正进入 running 状态
    deadline = time.monotonic() + 2.0
    while not loop.is_running() and time.monotonic() < deadline:
        time.sleep(0.005)
    assert loop.is_running(), "事件循环线程未启动"
    return loop, thread


def _stop_loop_thread(loop, thread):
    """停止事件循环线程并关闭循环"""
    loop.call_soon_threadsafe(loop.stop)
    thread.join(timeout=2.0)
    if not loop.is_closed():
        loop.close()


# --------------------------------------------------------------------------- #
# 路径 3：无运行 loop + 未记录主循环 → 丢弃并 warning，禁止 asyncio.run
# --------------------------------------------------------------------------- #


def test_no_loop_drops_broadcast_without_asyncio_run(monkeypatch):
    """无运行中的 loop 且未记录主循环：不调用 asyncio.run / broadcast，记录 warning"""
    ws_manager = MagicMock()
    context = _make_context(ws_manager)
    assert context._main_loop is None

    # asyncio.run 一旦被调用即判定失败
    monkeypatch.setattr(
        asyncio, "run", lambda *a, **kw: pytest.fail("禁止在插件广播路径调用 asyncio.run")
    )
    monkeypatch.setattr(
        asyncio,
        "run_coroutine_threadsafe",
        lambda *a, **kw: pytest.fail("无主循环时不应提交跨线程任务"),
    )

    warnings = []
    monkeypatch.setattr(context_module.logger, "warning", lambda msg, *a, **kw: warnings.append(msg))

    context.broadcast_message({"type": "test"})
    context.broadcast_message({"type": "test"}, channel="alerts")

    ws_manager.broadcast.assert_not_called()
    ws_manager.broadcast_to_channel.assert_not_called()
    assert len(warnings) == 2, f"应记录 2 次 warning，实际: {warnings}"
    assert all("主事件循环不可用" in msg for msg in warnings)
    assert all("test-plugin" in msg for msg in warnings)


def test_no_loop_drops_broadcast_for_channel_branch(monkeypatch):
    """频道分支同样在无主循环时丢弃，且不残留未 await 的协程警告"""
    ws_manager = MagicMock()
    context = _make_context(ws_manager)
    monkeypatch.setattr(
        asyncio, "run", lambda *a, **kw: pytest.fail("禁止在插件广播路径调用 asyncio.run")
    )

    warnings = []
    monkeypatch.setattr(context_module.logger, "warning", lambda msg, *a, **kw: warnings.append(msg))

    context.broadcast_message({"type": "alarm"}, channel="agent-channel")

    ws_manager.broadcast_to_channel.assert_not_called()
    assert len(warnings) == 1
    assert "channel=agent-channel" in warnings[0]


def test_no_ws_manager_is_noop(monkeypatch):
    """未注入 ws_manager 时直接返回，不触发任何调度与日志"""
    context = PluginContext(plugin_id="test-plugin", plugin_name="测试插件")
    monkeypatch.setattr(
        asyncio, "run", lambda *a, **kw: pytest.fail("无 ws_manager 时不应进入调度")
    )
    warnings = []
    monkeypatch.setattr(context_module.logger, "warning", lambda msg, *a, **kw: warnings.append(msg))

    context.broadcast_message({"type": "test"})

    assert warnings == []


# --------------------------------------------------------------------------- #
# 路径 2：已记录主循环 → run_coroutine_threadsafe，不阻塞
# --------------------------------------------------------------------------- #


def test_recorded_main_loop_submits_via_run_coroutine_threadsafe(monkeypatch):
    """已记录主循环（fake loop）→ 调用 run_coroutine_threadsafe，且不等待结果"""
    ws_manager = MagicMock()
    context = _make_context(ws_manager)

    fake_loop = MagicMock()
    fake_loop.is_running.return_value = True
    context._main_loop = fake_loop

    captured = {}

    def fake_submit(coro, loop):
        captured["coro"] = coro
        captured["loop"] = loop
        if inspect.iscoroutine(coro):
            coro.close()
        return MagicMock()  # 立即返回，模拟不等待结果

    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", fake_submit)
    monkeypatch.setattr(
        asyncio, "run", lambda *a, **kw: pytest.fail("禁止在插件广播路径调用 asyncio.run")
    )

    context.broadcast_message({"type": "channel-msg"}, channel="alerts")

    assert captured["loop"] is fake_loop
    ws_manager.broadcast_to_channel.assert_called_once_with("alerts", {"type": "channel-msg"})


def test_recorded_main_loop_runs_broadcast_in_that_loop():
    """真实主循环线程：广播协程在该循环内执行，且调用方立即返回（不阻塞）"""
    finished = threading.Event()
    executed_in = {}
    calls = []

    async def fake_broadcast(message):
        executed_in["loop"] = asyncio.get_running_loop()
        executed_in["message"] = message
        calls.append(message)
        finished.set()

    ws_manager = MagicMock()
    ws_manager.broadcast = fake_broadcast
    context = _make_context(ws_manager)

    loop, thread = _start_loop_thread()
    try:
        context.bind_main_loop(loop)
        assert context._main_loop is loop

        start = time.monotonic()
        context.broadcast_message({"type": "thread-msg"})
        elapsed = time.monotonic() - start

        assert elapsed < 1.0, f"广播调用阻塞了 {elapsed:.3f}s，插件回调不应被阻塞"
        assert finished.wait(2.0), "广播协程未在主循环内执行"
        assert executed_in["loop"] is loop
        assert executed_in["message"] == {"type": "thread-msg"}
        assert calls == [{"type": "thread-msg"}]
    finally:
        _stop_loop_thread(loop, thread)


def test_recorded_main_loop_channel_branch_runs_in_that_loop():
    """真实主循环线程：频道分支（broadcast_to_channel）同样提交到主循环执行"""
    finished = threading.Event()
    received = {}

    async def fake_broadcast_to_channel(channel, message):
        received["channel"] = channel
        received["message"] = message
        finished.set()

    ws_manager = MagicMock()
    ws_manager.broadcast_to_channel = fake_broadcast_to_channel
    context = _make_context(ws_manager)

    loop, thread = _start_loop_thread()
    try:
        context.bind_main_loop(loop)
        context.broadcast_message({"type": "alarm"}, channel="agent-channel")

        assert finished.wait(2.0), "频道广播协程未在主循环内执行"
        assert received == {"channel": "agent-channel", "message": {"type": "alarm"}}
        ws_manager.broadcast.assert_not_called()
    finally:
        _stop_loop_thread(loop, thread)


def test_stopped_main_loop_drops_broadcast(monkeypatch):
    """已记录的主循环已停止且当前线程无运行 loop → 丢弃并 warning"""
    ws_manager = MagicMock()
    context = _make_context(ws_manager)

    fake_loop = MagicMock()
    fake_loop.is_running.return_value = False
    context._main_loop = fake_loop

    monkeypatch.setattr(
        asyncio, "run_coroutine_threadsafe", lambda *a, **kw: pytest.fail("循环未运行不应提交")
    )
    monkeypatch.setattr(
        asyncio, "run", lambda *a, **kw: pytest.fail("禁止在插件广播路径调用 asyncio.run")
    )
    warnings = []
    monkeypatch.setattr(context_module.logger, "warning", lambda msg, *a, **kw: warnings.append(msg))

    context.broadcast_message({"type": "test"})

    ws_manager.broadcast.assert_not_called()
    assert len(warnings) == 1
    assert "主事件循环不可用" in warnings[0]


# --------------------------------------------------------------------------- #
# 路径 1：有运行 loop 的 async 上下文 → ensure_future + 惰性绑定主循环
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_broadcast_inside_running_loop_uses_ensure_future():
    """有运行中的 loop：走 ensure_future 路径，并惰性记录该 loop 为主循环"""
    called = asyncio.Event()
    calls = []

    async def fake_broadcast(message):
        calls.append(message)
        called.set()

    ws_manager = MagicMock()
    ws_manager.broadcast = fake_broadcast
    context = _make_context(ws_manager)
    assert context._main_loop is None

    context.broadcast_message({"type": "loop-msg"})

    assert context._main_loop is asyncio.get_running_loop(), "首次调用应惰性绑定主循环"
    await asyncio.wait_for(called.wait(), timeout=1.0)
    assert calls == [{"type": "loop-msg"}]
    ws_manager.broadcast_to_channel.assert_not_called()


@pytest.mark.asyncio
async def test_broadcast_inside_running_loop_channel_branch():
    """有运行中的 loop + 频道：走 ensure_future 的 broadcast_to_channel 分支"""
    called = asyncio.Event()
    calls = []

    async def fake_broadcast_to_channel(channel, message):
        calls.append((channel, message))
        called.set()

    ws_manager = MagicMock()
    ws_manager.broadcast_to_channel = fake_broadcast_to_channel
    context = _make_context(ws_manager)

    context.broadcast_message({"type": "alarm"}, channel="alerts")

    await asyncio.wait_for(called.wait(), timeout=1.0)
    assert calls == [("alerts", {"type": "alarm"})]
    ws_manager.broadcast.assert_not_called()


# --------------------------------------------------------------------------- #
# bind_main_loop：幂等 + 线程安全
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_bind_main_loop_is_idempotent():
    """重复绑定同一个 loop 不改变引用；显式传入优先于自动获取"""
    context = _make_context()
    current = asyncio.get_running_loop()

    assert context.bind_main_loop(current) is current
    assert context.bind_main_loop(current) is current
    assert context._main_loop is current

    explicit = asyncio.new_event_loop()
    try:
        assert context.bind_main_loop(explicit) is explicit
        assert context._main_loop is explicit
    finally:
        explicit.close()


def test_bind_main_loop_without_running_loop_keeps_none():
    """无运行中的 loop 且未显式传入 → 保持未绑定，返回 None"""
    context = _make_context()
    assert context.bind_main_loop() is None
    assert context._main_loop is None


# --------------------------------------------------------------------------- #
# 静态回归：源码中不再出现 asyncio.run
# --------------------------------------------------------------------------- #


def test_broadcast_message_source_has_no_asyncio_run():
    """回归断言：broadcast_message 源码不再包含 asyncio.run 调用"""
    source = inspect.getsource(PluginContext.broadcast_message)
    assert "asyncio.run(" not in source, "broadcast_message 仍在调用 asyncio.run，存在跨循环风险"
    assert "run_coroutine_threadsafe" in source
    assert "ensure_future" in source


# --------------------------------------------------------------------------- #
# PluginManager.bind_main_loop：启动期绑定 + 新上下文继承
# --------------------------------------------------------------------------- #


def _make_plugin(plugin_id: str = "demo"):
    """构造一个仅含元数据的最小 Plugin（不加载真实模块）"""
    from backend.core.plugins.models import Plugin, PluginMetadata

    return Plugin(metadata=PluginMetadata(id=plugin_id, name="演示插件"))


def test_plugin_manager_binds_loop_to_existing_contexts(tmp_path):
    """管理器绑定主循环后，已创建上下文同步获得该循环。"""
    from backend.core.plugins.manager import PluginManager

    manager = PluginManager(str(tmp_path))
    context = manager._create_context(_make_plugin())
    assert context._main_loop is None

    loop = asyncio.new_event_loop()
    try:
        assert manager.bind_main_loop(loop) is loop
        assert context._main_loop is loop
    finally:
        loop.close()


def test_plugin_manager_passes_loop_to_new_contexts(tmp_path):
    """启动期先绑定、后创建上下文时，新上下文直接继承主循环。"""
    from backend.core.plugins.manager import PluginManager

    manager = PluginManager(str(tmp_path))
    loop = asyncio.new_event_loop()
    try:
        manager.bind_main_loop(loop)
        context = manager._create_context(_make_plugin("later"))
        assert context._main_loop is loop
    finally:
        loop.close()


def test_plugin_manager_bind_without_loop_returns_none(tmp_path):
    """无运行中循环且未显式传入 → 不改绑并返回 None。"""
    from backend.core.plugins.manager import PluginManager

    manager = PluginManager(str(tmp_path))
    assert manager.bind_main_loop() is None
    assert manager._main_loop is None
