"""真实服务百年模拟框架。

与 ``scripts/sandbox_longterm``（进程内 + 假服务）互补：
本包通过 HTTP/SSE 驱动**真实运行的后端**，对接真实 LLM / Embedding / 向量库，
并在运行中对沙盒数据库做时间回拨，从而把「105 年每天高强度使用」压缩到小时级。

模块分工（按执行顺序）：
    ``config`` / ``contracts``  参数注册与跨模块数据结构
    ``plan`` / ``preflight``    干跑计划与离线/联网预检
    ``state``                   断点（state.json）、控制面（control.json）、追加证据
    ``service`` / ``clock``     沙盒子进程起停与 SQLite 时间回拨
    ``client`` / ``journeys_real``  真实 HTTP/SSE 调用与人类行为日程（支持每日 N 轮）
    ``user_agent``              对话发起方（脚本模板 / 真实模型 / 混合）
    ``dashboard``               只读观测面板 + 暂停/继续/停止（标准库 http.server）
    ``metrics``                 延迟、召回、衰减、上下文与存储指标
    ``persona_consistency`` / ``memory_shaping``  人格一致性与记忆塑造指标
    ``audit``                   365 天周期审计（rubric / 抽样 / 聚合）
    ``report``                  报告渲染（report.md + metrics.json）

本轮只交付框架与干跑能力（``--plan-only`` / ``--audit-dry-run``），不执行长跑。
"""

__all__ = [
    "audit",
    "client",
    "clock",
    "config",
    "contracts",
    "dashboard",
    "journeys_real",
    "memory_shaping",
    "metrics",
    "persona_consistency",
    "plan",
    "preflight",
    "report",
    "service",
    "state",
    "user_agent",
]
