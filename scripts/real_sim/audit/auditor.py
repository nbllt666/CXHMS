"""单周期审计：dry-run 离线评审与真实 LLM 评审（OpenAI 兼容）。

两种模式共用同一套「解析 → 校验 → 算分 → 判定」流程，唯一的差别是评审结果来源：
    - ``dry_run=True``：读 ``fixtures/dry_run_scores.json``（零网络、零 LLM 调用）；
    - 真实模式：``httpx`` 调 ``config.audit_model`` 的 ``/v1/chat/completions``（超时 180s），
      坏 JSON 重试 1 次，仍失败则返回 WARN 并在 evidence 中标记 ``parse_error``。

缺维度按 WARN 处理（spec A.3「无证据的维度按 WARN 处理」）。
"""

from __future__ import annotations

import json
import os
import ssl
from typing import Any, Dict, List, Mapping, Optional, Tuple

import httpx

from scripts.real_sim.audit import rubric
from scripts.real_sim.contracts import CycleAuditResult

FIXTURE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "fixtures", "dry_run_scores.json"
)
REQUEST_TIMEOUT_S = 180.0
MAX_ATTEMPTS = 2  # 首次 + 坏 JSON 重试 1 次
DEFAULT_JUDGE_MODEL = "audit-judge"
COUNT_KEYS = ("contradictions", "ooc", "misuse", "conflicts")

# 复用系统证书上下文：httpx 默认每次新建连接池都会加载 certifi（本机约 7s）
_SSL_CONTEXT = ssl.create_default_context()


# --------------------------------------------------------------------------- #
# 材料整理
# --------------------------------------------------------------------------- #


def _sampled_of(materials: Mapping[str, Any]) -> Dict[str, int]:
    return {
        "dialogues": len(materials.get("dialogues") or []),
        "memories": len(materials.get("memories") or []),
        "summaries": len(materials.get("summaries") or []),
    }


def _programmatic_of(materials: Mapping[str, Any]) -> Dict[str, float]:
    raw = materials.get("programmatic") or {}
    result: Dict[str, float] = {}
    for key, value in dict(raw).items():
        try:
            result[str(key)] = float(value)
        except (TypeError, ValueError):
            continue
    return result


def _day_range_of(materials: Mapping[str, Any]) -> List[int]:
    raw = list(materials.get("day_range") or [])
    if len(raw) == 2:
        return [int(raw[0]), int(raw[1])]
    return [0, 0]


def _clean_scores(raw: Any) -> Dict[str, float]:
    scores: Dict[str, float] = {}
    for name in rubric.DIMENSIONS:
        value = (raw or {}).get(name) if isinstance(raw, Mapping) else None
        if value is None:
            continue
        try:
            scores[name] = round(float(value), 2)
        except (TypeError, ValueError):
            continue
    return scores


def _clean_counts(raw: Any) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for key in COUNT_KEYS:
        value = (raw or {}).get(key) if isinstance(raw, Mapping) else None
        try:
            counts[key] = int(value)
        except (TypeError, ValueError):
            counts[key] = 0
    return counts


def _clean_evidence(raw: Any) -> List[Dict[str, Any]]:
    evidence: List[Dict[str, Any]] = []
    for item in raw or []:
        if not isinstance(item, Mapping):
            continue
        record: Dict[str, Any] = {
            "dimension": item.get("dimension"),
            "claim": item.get("claim") or "",
            "message_id": item.get("message_id"),
            "memory_id": item.get("memory_id"),
            "day": item.get("day"),
        }
        evidence.append(record)
    return evidence


def _evidence_coverage(materials: Mapping[str, Any]) -> Dict[str, int]:
    """统计每维证据条数，用于判定「无证据 → WARN」。"""
    coverage: Dict[str, int] = {name: 0 for name in rubric.DIMENSIONS}
    for record in materials.get("evidence") or []:
        name = record.get("dimension")
        if name in coverage:
            coverage[name] += 1
    return coverage


# --------------------------------------------------------------------------- #
# 评审结果获取
# --------------------------------------------------------------------------- #


def load_dry_run_payload(path: Optional[str] = None) -> Dict[str, Any]:
    """读取离线评审样本（作为「模型输出」参与完整校验与算分）。"""
    with open(path or FIXTURE_PATH, "r", encoding="utf-8") as handle:
        return json.load(handle) or {}


def _parse_json_text(text: str) -> Dict[str, Any]:
    """从模型回复中提取 JSON 对象，容忍代码块围栏与前后缀说明。"""
    body = str(text or "").strip()
    if body.startswith("```"):
        body = body.split("\n", 1)[-1] if "\n" in body else ""
        if body.rstrip().endswith("```"):
            body = body.rsplit("```", 1)[0]
    start = body.find("{")
    end = body.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("回复中没有 JSON 对象")
    payload = json.loads(body[start:end + 1])
    if not isinstance(payload, dict):
        raise ValueError("回复 JSON 不是对象")
    return payload


def _post_chat(url: str, body: Dict[str, Any]) -> Any:
    """单次评审请求（单独抽函数，便于测试替换）。

    ``trust_env=False`` 避免走系统代理；``verify=_SSL_CONTEXT`` 复用系统证书上下文，
    避免 httpx 每次加载 certifi 造成秒级停顿。
    """
    return httpx.post(
        url,
        json=body,
        timeout=REQUEST_TIMEOUT_S,
        trust_env=False,
        verify=_SSL_CONTEXT,
    )


def _request_payload(
    materials: Mapping[str, Any], config: Any
) -> Tuple[Dict[str, Any], Dict[str, int], str, str]:
    """调用评审模型，返回 ``(payload, tokens, model, parse_error)``。"""
    model = str(
        getattr(config, "audit_model", "")
        or getattr(config, "llm_model", "")
        or DEFAULT_JUDGE_MODEL
    )
    base_url = str(getattr(config, "llm_base_url", "") or "").rstrip("/")
    url = f"{base_url}/v1/chat/completions"
    body = {
        "model": model,
        "temperature": 0,
        "stream": False,
        "messages": [
            {
                "role": "system",
                "content": "你是独立审计评审员，只输出严格 JSON，不要输出任何解释或代码围栏。",
            },
            {"role": "user", "content": rubric.build_prompt(materials)},
        ],
    }
    last_error = ""
    tokens: Dict[str, int] = {"prompt": 0, "completion": 0}
    for attempt in range(MAX_ATTEMPTS):
        try:
            response = _post_chat(url, body)
        except Exception as exc:  # 网络异常同样只重试一次，不阻断长跑
            last_error = f"{type(exc).__name__}: {exc}"
            continue
        status = getattr(response, "status_code", None)
        if status is not None and status != 200:
            last_error = (
                f"评审服务返回 HTTP {status}："
                f"{str(getattr(response, 'text', '') or '')[:160]}"
            )
            continue
        try:
            data = response.json()
        except Exception as exc:  # 非 JSON（代理页/网关错误页）
            last_error = f"{type(exc).__name__}: 响应不是 JSON"
            continue

        usage = (data or {}).get("usage") or {}
        tokens = {
            "prompt": int(usage.get("prompt_tokens") or 0),
            "completion": int(usage.get("completion_tokens") or 0),
        }
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            last_error = "响应结构不符合 OpenAI 兼容格式"
            continue
        try:
            return _parse_json_text(content), tokens, model, ""
        except (ValueError, json.JSONDecodeError) as exc:
            last_error = f"第 {attempt + 1} 次解析失败：{exc}"
            continue
    return {}, tokens, model, last_error or "评审模型无有效回复"


# --------------------------------------------------------------------------- #
# 对外入口
# --------------------------------------------------------------------------- #


def audit_cycle(
    materials: Mapping[str, Any],
    config: Any = None,
    dry_run: bool = False,
) -> CycleAuditResult:
    """对一轮抽样材料做审计，返回 ``CycleAuditResult``（字段对齐 spec A.6）。

    Args:
        materials: ``audit.sampler.sample_snapshot`` 的返回值。
        config: ``RealSimConfig``（读取 ``audit_model`` / ``llm_base_url``）；dry-run 可为 None。
        dry_run: 为 ``True`` 时读离线样本，零网络。

    Returns:
        ``CycleAuditResult``；解析失败或缺维度时 verdict 为 ``WARN``，
        并分别在 evidence 中标记 ``parse_error`` / ``missing_dimension``。
    """
    cycle = int(materials.get("cycle") or 1)
    scores: Dict[str, float] = {}
    counts: Dict[str, int] = {key: 0 for key in COUNT_KEYS}
    evidence: List[Dict[str, Any]] = []
    tokens: Dict[str, int] = {"prompt": 0, "completion": 0}
    model = str(
        getattr(config, "audit_model", "")
        or getattr(config, "llm_model", "")
        or DEFAULT_JUDGE_MODEL
    )
    parse_error = ""

    if dry_run:
        model = "dry-run-fixture"
        payload = load_dry_run_payload()
    else:
        payload, tokens, model, parse_error = _request_payload(materials, config)

    scores = _clean_scores(payload.get("scores"))
    counts = _clean_counts(payload.get("counts"))
    evidence = _clean_evidence(payload.get("evidence"))

    verdict, weighted_score, hard_gate = rubric.judge_cycle(scores, cycle)

    if parse_error:
        evidence.append(
            {
                "dimension": None,
                "claim": "评审结果解析失败，按 WARN 处理",
                "message_id": None,
                "memory_id": None,
                "day": None,
                "kind": "parse_error",
                "detail": parse_error,
            }
        )

    missing = rubric.missing_dimensions(scores)
    cold_start = cycle == rubric.COLD_START_CYCLE
    if cold_start:
        missing = [name for name in missing if name != rubric.COLD_START_DIMENSION]
    coverage = _evidence_coverage({"evidence": evidence})
    unbacked = [name for name in rubric.DIMENSIONS if coverage.get(name, 0) == 0 and name not in missing]
    if cold_start and rubric.COLD_START_DIMENSION in unbacked:
        unbacked.remove(rubric.COLD_START_DIMENSION)

    for name in missing:
        evidence.append(
            {
                "dimension": name,
                "claim": "该维度缺失评分，按 WARN 处理",
                "message_id": None,
                "memory_id": None,
                "day": None,
                "kind": "missing_dimension",
                "detail": rubric.DIMENSION_LABELS.get(name, name),
            }
        )
    for name in unbacked:
        evidence.append(
            {
                "dimension": name,
                "claim": "该维度无证据引用，按 WARN 处理",
                "message_id": None,
                "memory_id": None,
                "day": None,
                "kind": "missing_evidence",
                "detail": rubric.DIMENSION_LABELS.get(name, name),
            }
        )

    if (parse_error or missing or unbacked) and verdict != "FAIL":
        verdict = "WARN"

    return CycleAuditResult(
        cycle=cycle,
        day_range=_day_range_of(materials),
        sampled=_sampled_of(materials),
        scores=scores,
        weighted_score=weighted_score,
        counts=counts,
        programmatic=_programmatic_of(materials),
        evidence=evidence,
        verdict=verdict,
        hard_gate=hard_gate,
        model=model,
        tokens=tokens,
    )
