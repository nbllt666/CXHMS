"""真实长跑配置：CLI 参数注册与 ``RealSimConfig`` 构造。

职责边界：
    - 只做「参数 → 配置对象」的映射与取值范围校验；
    - 不创建任何目录、不探测网络、不读取后端；
    - 默认可写目录只计算字符串，真正落盘由后续集成阶段负责。

用法::

    from scripts.real_sim.config import add_common_args, build_config

    parser = argparse.ArgumentParser()
    add_common_args(parser)
    config = build_config(parser.parse_args())
"""

from __future__ import annotations

import argparse
import os
from dataclasses import fields
from datetime import datetime
from typing import Optional

from scripts.real_sim.contracts import RealSimConfig

# 仓库根目录：本文件位于 <repo>/scripts/real_sim/config.py
_REPO_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)

# 参数默认值统一取自数据类，避免 CLI 与配置对象两处维护
_DEFAULTS = RealSimConfig()

# 需要强制校验的整数型参数：(RealSimConfig 字段名, CLI 参数名)
_INT_CHECKS = (
    ("days", "--days"),
    ("stride", "--stride"),
    ("workers", "--workers"),
    ("audit_every", "--audit-every"),
    ("turns_per_day", "--turns-per-day"),
    ("hybrid_every", "--hybrid-every"),
    ("probe_every", "--probe-every"),
)


def default_data_root(now: Optional[datetime] = None) -> str:
    """计算默认沙盒数据目录字符串（仅计算路径，不创建目录）。

    Args:
        now: 用于生成时间戳的基准时间，默认取当前时间。

    Returns:
        形如 ``<repo>/.trae/tmp/real_sim_runs/20261128_223000`` 的绝对路径字符串。
    """
    stamp = (now or datetime.now()).strftime("%Y%m%d_%H%M%S")
    return os.path.join(_REPO_ROOT, ".trae", "tmp", "real_sim_runs", stamp)


def add_common_args(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """在给定 parser 上集中注册真实长跑的全部公共参数（中文 help）。

    run.py 直接复用本函数，保证 CLI 定义只有一处真相源。

    Args:
        parser: 待注册参数的 ``argparse.ArgumentParser``。

    Returns:
        同一个 parser（便于链式调用）。
    """
    parser.add_argument(
        "--days",
        type=int,
        default=_DEFAULTS.days,
        help="模拟总天数（>=1，默认 365；105 年约 38325 天）",
    )
    parser.add_argument(
        "--stride",
        type=int,
        default=_DEFAULTS.stride,
        help="每轮推进的模拟天数（>=1，默认 1；30 表示按月采样以压缩长跑）",
    )
    parser.add_argument(
        "--agents",
        type=int,
        default=_DEFAULTS.agents,
        help="参与模拟的 agent 数量（默认 1）",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=_DEFAULTS.workers,
        help="并发工作线程数（>=1，默认 1）",
    )
    parser.add_argument(
        "--burst",
        type=int,
        default=_DEFAULTS.burst,
        help="检查点处的并发突发请求数（0 表示关闭）",
    )
    parser.add_argument(
        "--budget-hours",
        type=float,
        default=_DEFAULTS.budget_hours,
        help="真实耗时预算（小时，0 表示不设闸门）",
    )
    parser.add_argument(
        "--turns-per-day",
        type=int,
        default=_DEFAULTS.turns_per_day,
        help="每个模拟日的对话轮次（>=1，默认 3；真实高强度使用可达 300）",
    )
    parser.add_argument(
        "--user-agent",
        default=_DEFAULTS.user_agent,
        choices=("scripted", "llm", "hybrid"),
        help="对话发起方：scripted 模板（零额外 LLM）/ llm 每轮真实模型 / hybrid 每 K 轮模型",
    )
    parser.add_argument(
        "--hybrid-every",
        type=int,
        default=_DEFAULTS.hybrid_every,
        help="hybrid 模式下每多少轮用一次真实模型生成用户发言（>=1，默认 10）",
    )
    parser.add_argument(
        "--probe-every",
        type=int,
        default=_DEFAULTS.probe_every,
        help="每多少轮做一次召回探针（>=1，默认 1；高强度档可调大以控制开销）",
    )
    parser.add_argument(
        "--state-dir",
        default=_DEFAULTS.state_dir,
        help="断点/控制面目录（留空 = <data-root>/run）",
    )
    parser.add_argument(
        "--dashboard-port",
        type=int,
        default=_DEFAULTS.dashboard_port,
        help="仪表盘端口（0 表示不启动；启动后仅监听 127.0.0.1）",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        default=_DEFAULTS.resume,
        help="从 state.json 的已完成轮次继续（需 --data-root 指向同一沙盒）",
    )
    parser.add_argument(
        "--pause-poll-s",
        type=float,
        default=_DEFAULTS.pause_poll_s,
        help="暂停状态下轮询控制面的间隔（秒，默认 1.0）",
    )
    parser.add_argument(
        "--max-llm-calls",
        type=int,
        default=_DEFAULTS.max_llm_calls,
        help="LLM 调用总次数上限（0 表示不设闸门）",
    )
    parser.add_argument(
        "--data-root",
        default=_DEFAULTS.data_root,
        help="沙盒数据目录（留空则用 .trae/tmp/real_sim_runs/<时间戳>；本轮只计算不创建）",
    )
    parser.add_argument(
        "--keep-sandbox",
        action="store_true",
        default=_DEFAULTS.keep_sandbox,
        help="运行结束后保留沙盒目录（默认清理）。真实长跑建议开启：断点与 calls/truth 流水都在沙盒内",
    )
    parser.add_argument(
        "--plan-only",
        action="store_true",
        default=_DEFAULTS.plan_only,
        help="只打印执行计划与静态检查结果：不联网、不创建目录、不启动服务",
    )
    parser.add_argument(
        "--audit-every",
        type=int,
        default=_DEFAULTS.audit_every,
        help="每多少模拟天做一次审计抽样（>=1，规格默认 365）",
    )
    parser.add_argument(
        "--audit-samples",
        type=int,
        default=_DEFAULTS.audit_samples,
        help="每轮审计的抽样条数（默认 12）",
    )
    parser.add_argument(
        "--audit-model",
        default=_DEFAULTS.audit_model,
        help="审计使用的模型名（留空表示沿用主模型）",
    )
    parser.add_argument(
        "--audit-max-calls",
        type=int,
        default=_DEFAULTS.audit_max_calls,
        help="审计阶段的 LLM 调用上限（0 表示不设限）",
    )
    parser.add_argument(
        "--audit-dry-run",
        action="store_true",
        default=_DEFAULTS.audit_dry_run,
        help="审计只演练流程、不真正调用模型",
    )
    parser.add_argument(
        "--backend-base-url",
        default=_DEFAULTS.backend_base_url,
        help="后端 API 基址（默认 http://127.0.0.1:8001）",
    )
    parser.add_argument(
        "--llm-base-url",
        default=_DEFAULTS.llm_base_url,
        help="LLM（OpenAI 兼容）基址（默认 http://127.0.0.1:8002）",
    )
    parser.add_argument(
        "--llm-model",
        default=_DEFAULTS.llm_model,
        help="主模型名（审计未指定 --audit-model 时沿用，默认 gemma4-e4b）",
    )
    parser.add_argument(
        "--embedding-base-url",
        default=_DEFAULTS.embedding_base_url,
        help="Embedding 服务基址（留空表示跳过该项检查）",
    )
    parser.add_argument(
        "--vector-host",
        default=_DEFAULTS.vector_host,
        help="向量库主机（默认 127.0.0.1）",
    )
    parser.add_argument(
        "--vector-port",
        type=int,
        default=_DEFAULTS.vector_port,
        help="向量库 HTTP 端口（默认 8090）",
    )
    parser.add_argument(
        "--sandbox-vector-backend",
        default=_DEFAULTS.sandbox_vector_backend,
        choices=("milvus_lite", "chroma", "weaviate", "qdrant", "milvus"),
        help="沙盒记忆向量后端（默认 milvus_lite，文件型、落在沙盒内；"
        "weaviate 为网络型共享库，需配合 --allow-shared-vector-store）",
    )
    parser.add_argument(
        "--sandbox-weaviate-url",
        default="",
        help="专用沙盒 Weaviate 地址（如 http://127.0.0.1:8099）：指定后 memory/graph 均指向该实例，"
        "真实语义检索与生产零共享；留空则本地后端 + 图谱语义检索降级",
    )
    parser.add_argument(
        "--sandbox-weaviate-grpc-port",
        type=int,
        default=50062,
        help="专用沙盒 Weaviate 的 gRPC 端口（默认 50062，需与实例一致）",
    )
    parser.add_argument(
        "--allow-shared-vector-store",
        action="store_true",
        default=False,
        help="允许使用网络型向量库（weaviate/qdrant/milvus 等），风险自担",
    )
    parser.add_argument(
        "--request-timeout-s",
        type=float,
        default=_DEFAULTS.request_timeout_s,
        help="单次业务请求超时（秒，默认 120）",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=_DEFAULTS.max_retries,
        help="单次调用最大重试次数（默认 2）",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=_DEFAULTS.seed,
        help="随机种子（保证人格与抽样可复现）",
    )
    return parser


def build_config(args: argparse.Namespace) -> RealSimConfig:
    """从 argparse 命名空间构造 ``RealSimConfig`` 并做取值范围校验。

    Args:
        args: 由 ``add_common_args`` 注册的 parser 解析出的命名空间。

    Returns:
        校验通过的 ``RealSimConfig``；未提供 ``--data-root`` 时填入默认路径字符串。

    Raises:
        ValueError: ``days`` / ``stride`` / ``workers`` / ``audit_every`` 非法时抛出，
            消息为中文提示。
    """
    config = RealSimConfig()

    for item in fields(RealSimConfig):
        if not hasattr(args, item.name):
            continue
        value = getattr(args, item.name)
        if value is None:
            continue
        setattr(config, item.name, value)

    if not str(config.data_root).strip():
        config.data_root = default_data_root()

    _validate(config)
    return config


def _validate(config: RealSimConfig) -> None:
    """校验整数型参数的取值范围，非法时抛出中文 ``ValueError``。

    Args:
        config: 待校验的配置对象（校验通过时可能被就地规范化）。

    Raises:
        ValueError: 参数不是整数或小于 1 时抛出。
    """
    for field_name, flag in _INT_CHECKS:
        raw = getattr(config, field_name)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{flag} 必须是整数，当前值：{raw!r}") from None
        if value < 1:
            raise ValueError(
                f"{flag} 必须 >= 1，当前值：{value}（例如 --days 365 / --stride 1）"
            )
        setattr(config, field_name, value)

    backend = str(getattr(config, "sandbox_vector_backend", "") or "").strip().lower()
    if backend not in ("milvus_lite", "chroma", "weaviate", "qdrant", "milvus"):
        raise ValueError(
            f"--sandbox-vector-backend 仅支持 milvus_lite / chroma / weaviate / qdrant / milvus，"
            f"当前值：{backend!r}"
        )
    config.sandbox_vector_backend = backend

    try:
        port = int(getattr(config, "dashboard_port", 0) or 0)
    except (TypeError, ValueError):
        raise ValueError(
            f"--dashboard-port 必须是整数，当前值：{config.dashboard_port!r}"
        ) from None
    if port < 0 or port > 65535:
        raise ValueError(f"--dashboard-port 必须在 0~65535 之间，当前值：{port}")
    config.dashboard_port = port

    try:
        poll = float(getattr(config, "pause_poll_s", 1.0) or 1.0)
    except (TypeError, ValueError):
        raise ValueError(
            f"--pause-poll-s 必须是数字，当前值：{config.pause_poll_s!r}"
        ) from None
    if poll <= 0:
        raise ValueError(f"--pause-poll-s 必须 > 0，当前值：{poll}")
    config.pause_poll_s = poll
