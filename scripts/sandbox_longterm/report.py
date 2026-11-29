"""把沙盒指标渲染为 Markdown 报告。"""

from __future__ import annotations

from typing import Any, Dict, List


def _table(headers: List[str], rows: List[List[Any]]) -> str:
    lines = ["| " + " | ".join(headers) + " |"]
    lines.append("|" + "|".join([" --- "] * len(headers)) + "|")
    for row in rows:
        lines.append("| " + " | ".join(str(cell) for cell in row) + " |")
    return "\n".join(lines)


def _section_latency(results: Dict[str, Any]) -> str:
    overall = results["latency"]["overall"]
    rows = [
        [
            name,
            data["count"],
            f"{data['success_rate']:.2%}",
            data["p50_ms"],
            data["p90_ms"],
            data["p95_ms"],
            data["p99_ms"],
            data["max_ms"],
        ]
        for name, data in results["latency"]["by_category"].items()
    ]
    body = _table(
        ["类别", "调用数", "成功率", "p50(ms)", "p90(ms)", "p95(ms)", "p99(ms)", "max(ms)"],
        rows,
    )
    llm_rows = [
        [f"{item['response_delay'] * 1000:.0f}ms/chunk", item["elapsed_ms"], item["events"], item["chars"]]
        for item in results.get("llm_latency", [])
    ]
    llm_table = (
        _table(["注入 LLM 延迟", "端到端耗时(ms)", "SSE 事件数", "回复字符数"], llm_rows)
        if llm_rows
        else "（未采集）"
    )
    burst_rows = [
        [item["day"], item["workers"], item["tasks"], item["failures"], item["p50_ms"], item["p95_ms"], item["p99_ms"], item["max_ms"]]
        for item in results.get("burst", [])
    ]
    burst_table = (
        _table(["模拟日", "并发线程", "任务数", "失败数", "p50(ms)", "p95(ms)", "p99(ms)", "max(ms)"], burst_rows)
        if burst_rows
        else "（未开启并发压测）"
    )
    return f"""## 三、延迟指标

整体：调用 {overall['count']} 次，成功率 {overall['success_rate']:.2%}，
p50 {overall['p50_ms']}ms / p95 {overall['p95_ms']}ms / p99 {overall['p99_ms']}ms，
最大值 {overall['max_ms']}ms。

{body}

> 说明：沙盒为进程内 ``TestClient`` 调用，不含网络往返；数值反映**业务处理耗时**。
> 真实部署需叠加本地回环或局域网 RTT。

### LLM 延迟注入对照

{llm_table}

### 并发检索压测

{burst_table}
"""


def _section_feature(results: Dict[str, Any]) -> str:
    probe = results.get("feature_probe") or {}
    unexpected = probe.get("unexpected") or []
    rows = [[item["path"], item["status"]] for item in unexpected[:40]]
    table = _table(["GET 路由", "状态码"], rows) if rows else "无异常路由。"
    return f"""## 四、功能可用性矩阵（GET 路由自动探测）

- 已探测无路径参数 GET 路由：**{len(probe.get('tested', []))}** 条
- 2xx 正常：**{probe.get('ok', 0)}** 条
- 缺少必填参数（422，正常校验）：**{probe.get('needs_params', 0)}** 条
- 设计内降级（acp / cxfc / mcp / distillation / service / 未配置 admin key）：**{probe.get('degraded', 0)}** 条
- 非预期失败：**{len(unexpected)}** 条
- 因含路径参数跳过：**{len(probe.get('skipped', []))}** 条

### 非预期失败明细

{table}
"""


def _section_decay(results: Dict[str, Any]) -> str:
    rows = []
    for checkpoint in results.get("checkpoints", []):
        decay = checkpoint.get("decay") or {}
        rows.append(
            [
                checkpoint["day"],
                decay.get("samples", 0),
                decay.get("mean_abs_error", "n/a"),
                decay.get("max_abs_error", "n/a"),
                decay.get("tz_skew_days", "n/a"),
                "PASS" if decay.get("within_tolerance") else "FAIL",
            ]
        )
    table = _table(
        ["模拟日", "样本数", "平均绝对误差", "最大绝对误差", "时区偏移(天)", "判定"], rows
    )

    curve_rows = [
        [row["day"], row["importance_2"], row["importance_3"], row["importance_4"], row["importance_5"]]
        for row in results.get("theory_curve", [])
    ]
    curve = _table(["经过天数", "重要性2", "重要性3", "重要性4", "重要性5(永久)"], curve_rows)

    detail_rows = []
    for checkpoint in results.get("checkpoints", []):
        by_level = (checkpoint.get("decay") or {}).get("by_importance") or {}
        for level, data in by_level.items():
            detail_rows.append(
                [checkpoint["day"], level, data["count"], data["mean_abs_error"], data["max_abs_error"]]
            )
    detail = _table(["模拟日", "重要性", "样本数", "平均误差", "最大误差"], detail_rows) if detail_rows else "（无数据）"

    return f"""## 五、记忆衰减（时间加速验证）

期望值由本工具**独立实现**的两阶段指数公式计算，与 API 返回的
``component_scores.time`` 对照（容差 0.01）。

{table}

### 理论衰减曲线（用于人工核对）

{curve}

### 分重要性误差明细

{detail}
"""


def _section_recall(results: Dict[str, Any]) -> str:
    rows = []
    for checkpoint in results.get("checkpoints", []):
        recall = checkpoint.get("recall") or {}
        for endpoint, data in (recall.get("endpoints") or {}).items():
            rows.append(
                [
                    checkpoint["day"],
                    endpoint,
                    data["queries"],
                    f"{data['topic_hit_rate']:.2%}",
                    data["precision_at_k"],
                    data["recall_at_k"],
                    data["mrr"],
                ]
            )
    table = _table(
        ["模拟日", "检索入口", "查询数", "首条命中主题率", "精确率@5", "召回率@5", "MRR"], rows
    )
    return f"""## 六、检索质量（跨天）

对 12 个主题逐一发起查询，判断返回结果是否命中该主题（以主题关键词为真值）。

{table}

> ``search_like`` = ``POST /api/memories/search``（SQL LIKE）；``semantic`` = 纯向量；
> ``3d`` = 三维评分（重要性/时间/相关度）。
"""


def _section_context(results: Dict[str, Any]) -> str:
    rows = [
        [
            checkpoint["day"],
            (checkpoint.get("context") or {}).get("messages", 0),
            (checkpoint.get("context") or {}).get("summaries", 0),
            (checkpoint.get("context") or {}).get("max_summaries_in_context", 0),
            "PASS" if (checkpoint.get("context") or {}).get("within_limit") else "FAIL",
        ]
        for checkpoint in results.get("checkpoints", [])
    ]
    table = _table(["模拟日", "会话消息数", "摘要（记录）数", "配置上限", "判定"], rows)
    dedup = results.get("dedup") or {}
    dedup_row = [
        [
            dedup.get("day", "n/a"),
            dedup.get("threshold", "n/a"),
            dedup.get("alive_rows", "n/a"),
            "PASS" if dedup.get("deduplicated") else "FAIL",
        ]
    ]
    dedup_table = _table(["模拟日", "阈值", "重复写入后存活条数", "判定"], dedup_row) if dedup else "（未采集）"

    summary = results.get("context_summary") or {}
    summary_table = (
        _table(
            ["轮次", "生效次数", "消息数", "摘要数", "配置上限", "判定"],
            [
                [
                    summary.get("rounds", 0),
                    summary.get("applied", 0),
                    summary.get("messages", 0),
                    summary.get("summaries", 0),
                    summary.get("max_summaries_in_context", 0),
                    "PASS" if summary.get("within_limit") else "FAIL",
                ]
            ],
        )
        if summary
        else "（未采集）"
    )
    incremental = summary.get("incremental") or {}
    incremental_table = (
        _table(
            ["递增摘要次数", "递增前摘要数", "递增后摘要数", "旧摘要是否被误删"],
            [
                [
                    incremental.get("applied", 0),
                    incremental.get("before", 0),
                    incremental.get("after", 0),
                    "是" if incremental.get("old_summaries_removed") else "否",
                ]
            ],
        )
        if incremental
        else "（未采集）"
    )
    return f"""## 七、上下文摘要与去重

### 上下文摘要（``context.max_summaries_in_context``）

{table}

连续注入多篇摘要后的保留上限验证（``summarized_up_to_index=0``，不删除原始消息）：

{summary_table}

递增 ``summarized_up_to_index`` 时的旧摘要保留情况：

{incremental_table}

### 去重（``memory.dedup_threshold``）

{dedup_table}
"""


def _section_params(results: Dict[str, Any]) -> str:
    rows = [
        [
            item["case"],
            f"{item['method']} {item['path']}",
            item["status"],
            ",".join(str(code) for code in item["acceptable"]),
            "PASS" if item["as_expected"] else "FAIL",
            item["note"],
        ]
        for item in results.get("parameters", [])
    ]
    table = _table(["用例", "接口", "实际状态", "可接受", "判定", "说明"], rows)
    return f"""## 八、参数边界与非法输入

{table}
"""


def _section_storage(results: Dict[str, Any]) -> str:
    rows = []
    for checkpoint in results.get("checkpoints", []):
        db = checkpoint.get("db") or {}
        rows.append(
            [
                checkpoint["day"],
                db.get("file_count", 0),
                f"{db.get('total_bytes', 0) / 1024:.1f} KB",
                ", ".join(f"{name}" for name in list((db.get("files") or {}).keys())[:4]),
            ]
        )
    table = _table(["模拟日", "文件数", "总体积", "主要文件"], rows)
    truth = results.get("truth") or {}
    lifecycle = results.get("memory_lifecycle") or {}
    lifecycle_text = (
        f"写入尝试 **{lifecycle.get('attempted', 0)}** 条，去重后存活 "
        f"**{lifecycle.get('alive', 0)}** 条，被合并 "
        f"**{lifecycle.get('removed', 0)}** 条（合并率 "
        f"{lifecycle.get('removed_rate', 0):.1%}）。"
        if lifecycle
        else "（未采集）"
    )
    lossless = results.get("dedup_lossless") or {}
    lossless_text = (
        f"去重无损校验：{lossless.get('distinct_contents', 0)} 种不同内容中，"
        f"**{lossless.get('missing', 0)}** 条在库中已无等价副本 → "
        f"{'PASS（仅合并完全重复的陈述）' if lossless.get('lossless') else 'FAIL（存在信息丢失）'}。"
        if lossless
        else ""
    )
    return f"""## 九、存储增长

{table}

记忆真值规模：共写入 {truth.get('memories', 0)} 条，覆盖 {truth.get('topics', 0)} 个主题
（分布：{truth.get('by_importance', {})}）。

{lifecycle_text}

{lossless_text}
"""


def _section_findings(results: Dict[str, Any]) -> str:
    findings: List[str] = []
    probe = results.get("feature_probe") or {}
    for item in (probe.get("unexpected") or [])[:15]:
        findings.append(f"`GET {item['path']}` 返回 {item['status']}（非设计内降级）")

    for item in results.get("parameters", []):
        if not item["as_expected"]:
            findings.append(
                f"参数用例 `{item['case']}`（{item['method']} {item['path']}）"
                f"实际 {item['status']}，可接受 {item['acceptable']}"
            )

    for checkpoint in results.get("checkpoints", []):
        decay = checkpoint.get("decay") or {}
        if decay and not decay.get("within_tolerance"):
            findings.append(
                f"第 {checkpoint['day']} 天衰减与解析式偏差超容差："
                f"max={decay.get('max_abs_error')}"
            )
        context = checkpoint.get("context") or {}
        if context and not context.get("within_limit"):
            findings.append(
                f"第 {checkpoint['day']} 天上下文摘要数 {context['summaries']} 超出上限"
            )

    # 时区口径不一致：写入用本地时间，衰减按 UTC 解释
    for checkpoint in results.get("checkpoints", []):
        skew = (checkpoint.get("decay") or {}).get("tz_skew_days") or 0
        if abs(skew) >= 0.05:
            findings.append(
                f"时间口径不一致：记忆 ``created_at`` 写本地时间，衰减按 UTC 解释，"
                f"实际年龄比真实年龄少 {abs(skew):.2f} 天（第 {checkpoint['day']} 天样本）"
            )
            break

    # 向量检索在模拟模式下恒为空（InMemoryVectorStore min_score=0.5 与假嵌入尺度不匹配）
    semantic_hits = [
        ((checkpoint.get("recall") or {}).get("endpoints") or {}).get("semantic", {}).get("topic_hit_rate", 0)
        for checkpoint in results.get("checkpoints", [])
    ]
    if semantic_hits and max(semantic_hits) == 0:
        findings.append(
            "语义检索在沙盒中恒返回空结果（假向量库 ``search_similar`` 默认 ``min_score=0.5``，"
            "与假嵌入的余弦尺度不匹配），该链路无法在模拟模式下验证"
        )

    summary = results.get("context_summary") or {}
    if summary and summary.get("applied"):
        if summary.get("summaries", 0) > summary.get("max_summaries_in_context", 0):
            findings.append("上下文摘要保留上限未生效，摘要数超出配置")
        elif summary.get("summaries", 0) == 0:
            findings.append(
                "已成功写入摘要但 API 检索不到 diary_summary，摘要可见性存在缺口"
            )
    incremental = summary.get("incremental") or {}
    if incremental.get("old_summaries_removed"):
        findings.append(
            "递增 ``summarized_up_to_index`` 会把已落库的旧 diary_summary 一并标记删除"
            f"（{incremental.get('before')} → {incremental.get('after')}），"
            "多次自动摘要后旧摘要可能消失"
        )

    lifecycle = results.get("memory_lifecycle") or {}
    lossless = results.get("dedup_lossless") or {}
    if lossless and not lossless.get("lossless", True):
        findings.append(
            f"去重导致数据丢失：{lossless.get('missing')} 条独有内容在库中已无等价副本"
            f"（候选样例：{lossless.get('missing_samples')}）"
        )

    for error in results.get("errors", []):
        findings.append(f"运行异常：{error.splitlines()[0]}")

    failure_rows = []
    for record in (results.get("latency_failures") or [])[:30]:
        failure_rows.append(
            [record["category"], f"{record['method']} {record['path']}", record["status"], record["detail"][:80]]
        )
    table = _table(["类别", "接口", "状态", "详情"], failure_rows) if failure_rows else "无失败调用。"

    bullets = "\n".join(f"- {item}" for item in findings) if findings else "- 未发现异常。"
    return f"""## 十、自动发现的问题

{bullets}

### 失败调用明细（前 30 条）

{table}
"""


def render(results: Dict[str, Any]) -> str:
    meta = results["meta"]
    header = f"""# 长期使用沙盒测试报告

> 生成时间：{meta.get('finished_at', '')} ｜ 模拟天数：{meta.get('simulated_days')} ｜
> 种子：{meta.get('seed')} ｜ 沙盒目录：`{meta.get('sandbox_dir', '')}`

## 一、结论摘要

- 单进程内完成 **{meta.get('simulated_days')}** 个模拟日的完整用户活动，虚拟时钟累计前进
  **{meta.get('elapsed_days', 0)}** 天（通过回拨数据库时间列实现，零业务代码改动）。
- 调用总数 **{results['latency']['overall']['count']}**，成功率
  **{results['latency']['overall']['success_rate']:.2%}**。
- 自动发现问题 **{len(results.get('errors', [])) + len((results.get('feature_probe') or {}).get('unexpected', []))}** 项（详见第十节）。

## 二、测试方法

1. **隔离**：`CXHMS_SIMULATION=1` 启动真实 FastAPI 应用，记忆 / 会话 / 文档 / 知识库全部落在临时目录；
   备份管理器重定向到沙盒；真实 `data/agents.json`、`data/alarms.db`、`data/tasks.db` 运行前后做哈希快照与还原。
2. **时间加速**：每天结束把沙盒内所有 SQLite 时间列回拨 1 天。系统无后台衰减任务，
   记忆年龄只由 `created_at` 与「现在」的差值决定，故回拨等价于时间前进，Python 与 SQL 两条衰减路径同步生效。
3. **用户模拟**：12 个主题作为召回真值，按天生成早/中/晚三段活动（聊天、记忆写入、检索、召回、标签、
   归档、知识库、图谱、文档、备份、工具调用、上下文摘要）。
4. **指标**：延迟分位、衰减一致性（独立公式交叉校验）、检索命中率/精确率/MRR、去重、摘要上限、存储增长。
"""
    footer = f"""## 十一、复现方式

```bash
python scripts/sandbox_longterm/run.py --days {meta.get('simulated_days')} --seed {meta.get('seed')}
```

原始指标：`metrics.json`（同目录）；真实数据保护结果：`protection.json`。

## 十二、交接信息

- **工程过程**：见本报告第二、三~九节（方法、指标、证据）。
- **交接状态**：已闭合（沙盒脚本 + 指标 + 报告均已产出并落盘）。
- **最终结果**：见第一节结论摘要与第十节问题清单。
"""
    parts = [
        header,
        _section_latency(results),
        _section_feature(results),
        _section_decay(results),
        _section_recall(results),
        _section_context(results),
        _section_params(results),
        _section_storage(results),
        _section_findings(results),
        footer,
    ]
    return "\n\n".join(parts)
