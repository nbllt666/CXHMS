"""真实长跑仪表盘：标准库 ``http.server`` + 单页 HTML（零新依赖）。

定位：
    - **只读** ``state.json`` / ``metrics.json`` / ``run_info.json`` / ``calls.jsonl``；
    - **只写** ``control.json``（暂停 / 继续 / 停止）；
    - 不 import 产品代码、不碰 ``frontend/`` 与 ``modules/``，也不参与压测主流程，
      面板挂掉不影响长跑；
    - 仅监听 ``127.0.0.1``，默认端口取 ``--dashboard-port``。

用法::

    from scripts.real_sim.dashboard import start_dashboard, stop_dashboard

    server = start_dashboard("<data_root>/run", port=8765)
    ...
    stop_dashboard(server)
"""

from __future__ import annotations

from typing import Optional

from scripts.real_sim.dashboard.server import DashboardServer

__all__ = ["DashboardServer", "start_dashboard", "stop_dashboard"]


def start_dashboard(
    state_dir: str, port: int = 8765, host: str = "127.0.0.1"
) -> Optional[DashboardServer]:
    """启动面板线程；端口被占用等失败时返回 ``None``（不阻断长跑）。

    Args:
        state_dir: 状态目录（与 runner 的 ``StateStore`` 同源）。
        port: 监听端口；``0`` 表示由系统分配（测试用）。
        host: 监听地址，默认仅本机。

    Returns:
        已启动的 :class:`DashboardServer`；失败时 ``None``。
    """
    server = DashboardServer(state_dir, port=port, host=host)
    try:
        server.start()
    except OSError:
        return None
    return server


def stop_dashboard(server: Optional[DashboardServer]) -> None:
    """停止面板线程（``None`` 时为空操作）。"""
    if server is not None:
        server.stop()
