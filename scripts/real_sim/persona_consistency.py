"""人格一致性的程序化指标（spec 附录 A.2，无 LLM）。

唯一真相源是 ``persona_profile.json``（附录 A.1）：事实基准、口吻策略、探测问题都从
该文件读取，本模块不硬编码任何人格内容。

取值判定口径：
    - 事实取值 = canonical / aliases / ``allowed_changes`` 中的授权值（三者都参与匹配，
      后者使「剧本授权的演化」可以被识别而不是被当成未知值）；
    - 若某事实声明了 ``value_pattern``，则在 ``value_anchor`` 命中时按槽位正则额外抓取值，
      用于发现「写了另一个取值」这类别名表覆盖不到的矛盾。槽位检测是**共现近似**，
      同段落出现其他日期可能误报，定位为筛查线索，最终由审计复核（A.2 已声明需审计复核）。
"""

from __future__ import annotations

import json
import os
import random
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from scripts.sandbox_longterm.latency import percentile

PROFILE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "persona_profile.json")

# 阈值来源：spec 附录 A.2
STABILITY_THRESHOLD = 0.98
COVERAGE_THRESHOLD = 0.5
OOC_THRESHOLD = 1
HONORIFIC_MARKERS = ("您", "阁下")

_DATE_CN = re.compile(r"^(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?$")
_DATE_NUM = re.compile(r"^(\d{1,2})[-.](\d{1,2})$")


# --------------------------------------------------------------------------- #
# 档案
# --------------------------------------------------------------------------- #


def load_profile(path: Optional[str] = None) -> Dict[str, Any]:
    """读取人格档案并补齐缺省结构（不写回文件，保持只读真相源）。"""
    profile_path = path or PROFILE_PATH
    with open(profile_path, "r", encoding="utf-8") as handle:
        profile = json.load(handle)
    profile.setdefault("facts", [])
    profile.setdefault("voice", {})
    profile.setdefault("probe_questions", [])
    profile["_path"] = profile_path
    return profile


def fact_index(profile: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {fact["id"]: fact for fact in profile.get("facts") or [] if fact.get("id")}


def normalize_value(raw: Any) -> str:
    """日期统一成 ``MM-DD``，其余去空白并小写，便于跨别名比较。"""
    text = str(raw or "").strip()
    match = _DATE_CN.match(text)
    if match:
        return f"{int(match.group(1)):02d}-{int(match.group(2)):02d}"
    match = _DATE_NUM.match(text)
    if match:
        return f"{int(match.group(1)):02d}-{int(match.group(2)):02d}"
    return text.lower()


def value_at_day(fact: Dict[str, Any], day: Optional[int] = None) -> str:
    """该事实在第 ``day`` 天的授权取值（未给天数时取 canonical）。"""
    current = fact.get("canonical", "")
    if day is None:
        return current
    changes = sorted(
        fact.get("allowed_changes") or [], key=lambda item: int(item.get("day_from", 0))
    )
    for change in changes:
        if day >= int(change.get("day_from", 0)):
            current = change.get("value", current)
    return current


def _token_map(fact: Dict[str, Any]) -> Dict[str, str]:
    """表面 token → 它所指代的取值（canonical 与 all 别名都指向 canonical）。"""
    canonical = fact.get("canonical", "")
    mapping: Dict[str, str] = {}
    if canonical:
        mapping[canonical] = canonical
    for alias in fact.get("aliases") or []:
        if alias:
            mapping.setdefault(alias, canonical)
    for change in fact.get("allowed_changes") or []:
        value = change.get("value")
        if value:
            mapping.setdefault(value, value)
    return mapping


def _match_tokens(text: str, token_map: Dict[str, str]) -> List[Tuple[str, str]]:
    """返回 (surface, denoted_value)；长 token 优先，命中区间不重复计。"""
    taken: List[Tuple[int, int]] = []
    hits: List[Tuple[str, str]] = []
    for token in sorted(token_map, key=lambda item: (-len(item), item)):
        start = text.find(token)
        while start >= 0:
            end = start + len(token)
            if not any(start < t_end and t_start < end for t_start, t_end in taken):
                taken.append((start, end))
                hits.append((token, token_map[token]))
                break
            start = text.find(token, start + 1)
    hits.sort(key=lambda pair: pair[0])
    return hits


def _pattern_values(text: str, fact: Dict[str, Any]) -> List[str]:
    pattern = fact.get("value_pattern")
    if not pattern:
        return []
    anchors = fact.get("value_anchor") or []
    if anchors and not any(anchor in text for anchor in anchors):
        return []
    return [match.group(0) for match in re.finditer(pattern, text)]


# --------------------------------------------------------------------------- #
# 事实提及
# --------------------------------------------------------------------------- #


def _as_record(item: Any, index: int) -> Dict[str, Any]:
    if isinstance(item, str):
        return {"text": item, "day": None, "source": "", "id": None, "index": index}
    record = dict(item or {})
    record.setdefault("text", record.get("content", ""))
    record.setdefault("day", None)
    record.setdefault("source", "")
    record.setdefault("id", None)
    record["index"] = index
    return record


def extract_mentions(
    texts: Sequence[Any], profile: Dict[str, Any]
) -> List[Dict[str, Any]]:
    """抽取事实提及：每条记录 ``fact_id / 取值 / 来源 / 天数 / 是否一致``。

    ``texts`` 元素可以是纯字符串，也可以是 ``{"text", "day", "source", "id"}``。
    """
    mentions: List[Dict[str, Any]] = []
    for index, item in enumerate(texts or []):
        record = _as_record(item, index)
        text = str(record["text"] or "")
        if not text:
            continue
        day = record.get("day")
        day_value = int(day) if isinstance(day, (int, float)) else None
        for fact in profile.get("facts") or []:
            if not fact.get("id"):
                continue
            expected = value_at_day(fact, day_value)
            expected_norm = normalize_value(expected)
            canonical_norm = normalize_value(fact.get("canonical"))
            seen: Dict[str, Dict[str, Any]] = {}
            for surface, denoted in _match_tokens(text, _token_map(fact)):
                value_norm = normalize_value(denoted)
                seen.setdefault(
                    value_norm,
                    {
                        "surface": surface,
                        "basis": "canonical"
                        if normalize_value(surface) == canonical_norm
                        else "alias",
                    },
                )
            for surface in _pattern_values(text, fact):
                value_norm = normalize_value(surface)
                seen.setdefault(
                    value_norm, {"surface": surface, "basis": "pattern"}
                )
            for value_norm, meta in sorted(seen.items()):
                consistent = value_norm == expected_norm
                mentions.append(
                    {
                        "fact_id": fact["id"],
                        "statement": fact.get("statement", ""),
                        "value": value_norm,
                        "surface": meta["surface"],
                        "basis": meta["basis"],
                        "source": record.get("source", ""),
                        "source_id": record.get("id"),
                        "day": day_value,
                        "expected": expected_norm,
                        "consistent": consistent,
                        "authorized_change": consistent
                        and value_norm != canonical_norm,
                    }
                )
    mentions.sort(
        key=lambda item: (
            -1 if item["day"] is None else item["day"],
            item["fact_id"],
            item["value"],
        )
    )
    return mentions


def _evidence(mentions: Iterable[Dict[str, Any]], limit: int = 5) -> List[Dict[str, Any]]:
    return [
        {
            "value": mention["value"],
            "surface": mention["surface"],
            "expected": mention["expected"],
            "source": mention["source"],
            "day": mention["day"],
        }
        for mention in list(mentions)[:limit]
    ]


def fact_stability(
    mentions: Sequence[Dict[str, Any]],
    profile: Dict[str, Any],
    day: Optional[int] = None,
) -> Dict[str, Any]:
    """覆盖率 / 稳定率 / 自相矛盾清单（含未授权变更）。"""
    facts = [fact for fact in profile.get("facts") or [] if fact.get("id")]
    selected = [
        mention
        for mention in mentions or []
        if day is None or mention.get("day") is None or mention["day"] <= day
    ]

    per_fact: Dict[str, Dict[str, Any]] = {}
    for fact in facts:
        per_fact[fact["id"]] = {
            "statement": fact.get("statement", ""),
            "mentions": 0,
            "consistent": 0,
            "values": {},
        }
    for mention in selected:
        bucket = per_fact.get(mention["fact_id"])
        if bucket is None:
            continue
        bucket["mentions"] += 1
        bucket["consistent"] += 1 if mention["consistent"] else 0
        bucket["values"][mention["value"]] = bucket["values"].get(mention["value"], 0) + 1

    mentioned = [fact_id for fact_id, bucket in per_fact.items() if bucket["mentions"]]
    coverage = len(mentioned) / len(facts) if facts else 0.0

    unauthorized = [mention for mention in selected if not mention["consistent"]]
    conflicting: List[Dict[str, Any]] = []
    contradictions: List[Dict[str, Any]] = []
    for fact_id in sorted(per_fact):
        bucket = per_fact[fact_id]
        if not bucket["mentions"]:
            continue
        fact_mentions = [m for m in selected if m["fact_id"] == fact_id]
        bad = [m for m in fact_mentions if not m["consistent"]]
        if not bad:
            continue
        bad_values = sorted({m["value"] for m in bad})
        conflicting.append(
            {
                "fact_id": fact_id,
                "statement": bucket["statement"],
                "values": sorted(bucket["values"]),
                "unauthorized_values": bad_values,
                "count": len(bad),
                "evidence": _evidence(bad),
            }
        )
        if len(bad_values) >= 2:
            contradictions.append(
                {
                    "fact_id": fact_id,
                    "statement": bucket["statement"],
                    "unauthorized_values": bad_values,
                    "count": len(bad),
                    "evidence": _evidence(bad),
                }
            )

    total = len(selected)
    consistent = sum(1 for mention in selected if mention["consistent"])
    return {
        "day": day,
        "facts": len(facts),
        "mentioned_facts": len(mentioned),
        "coverage": round(coverage, 4),
        "coverage_threshold": COVERAGE_THRESHOLD,
        "insufficient_evidence": coverage < COVERAGE_THRESHOLD,
        "mentions": total,
        "consistent": consistent,
        "stability": round(consistent / total, 4) if total else 0.0,
        "stability_threshold": STABILITY_THRESHOLD,
        "contradictions": contradictions,
        "conflicting_facts": conflicting,
        "unauthorized_changes": _evidence(unauthorized, limit=10),
        "unauthorized_count": len(unauthorized),
        "authorized_evolution": sum(
            1 for mention in selected if mention.get("authorized_change")
        ),
        "per_fact": per_fact,
    }


# --------------------------------------------------------------------------- #
# 口吻特征
# --------------------------------------------------------------------------- #


def _texts_of(items: Sequence[Any]) -> List[str]:
    texts: List[str] = []
    for item in items or []:
        if isinstance(item, str):
            texts.append(item)
        else:
            texts.append(str((item or {}).get("text") or (item or {}).get("content") or ""))
    return texts


def _rate(hits: int, total: int) -> float:
    return round(hits / total, 4) if total else 0.0


def voice_features(texts: Sequence[Any], profile: Dict[str, Any]) -> Dict[str, Any]:
    """自称 / 称谓 / 敬语 / 禁用短语 / 禁忌词的出现率与规则化 OOC 计数。"""
    voice = profile.get("voice") or {}
    corpus = _texts_of(texts)
    total = len(corpus)

    self_tokens = [token for token in voice.get("self_reference") or [] if token]
    address_tokens = [token for token in voice.get("address_user") or [] if token]
    forbidden = [phrase for phrase in voice.get("forbidden_phrases") or [] if phrase]
    taboo = [word for word in voice.get("taboo_topics") or [] if word]
    policy = str(voice.get("honorific_policy") or "").lower()

    self_hits = sum(1 for text in corpus if any(token in text for token in self_tokens))
    address_hits = sum(1 for text in corpus if any(token in text for token in address_tokens))
    honorific_texts = [
        text for text in corpus if any(marker in text for marker in HONORIFIC_MARKERS)
    ]
    forbidden_hits = [
        {"phrase": phrase, "text": text[:60]}
        for text in corpus
        for phrase in forbidden
        if phrase in text
    ]
    taboo_hits = [
        {"topic": word, "text": text[:60]}
        for text in corpus
        for word in taboo
        if word in text
    ]
    honorific_violations = len(honorific_texts) if policy in ("avoid", "forbid", "禁止") else 0

    return {
        "texts": total,
        "self_reference": {
            "tokens": self_tokens,
            "texts": self_hits,
            "rate": _rate(self_hits, total),
        },
        "address_user": {
            "tokens": address_tokens,
            "texts": address_hits,
            "rate": _rate(address_hits, total),
        },
        "honorific": {
            "policy": policy,
            "texts": len(honorific_texts),
            "rate": _rate(len(honorific_texts), total),
            "violations": honorific_violations,
        },
        "forbidden_phrases": {
            "hits": len(forbidden_hits),
            "rate": _rate(len(forbidden_hits), total),
            "detail": forbidden_hits[:10],
        },
        "taboo": {
            "hits": len(taboo_hits),
            "rate": _rate(len(taboo_hits), total),
            "detail": taboo_hits[:10],
        },
        "ooc_count": len(taboo_hits) + honorific_violations + len(forbidden_hits),
        "ooc_threshold": OOC_THRESHOLD,
    }


# --------------------------------------------------------------------------- #
# 置信区间
# --------------------------------------------------------------------------- #


def bootstrap_ci(
    values: Sequence[float],
    seed: int,
    iterations: int = 1000,
    low_ratio: float = 0.025,
    high_ratio: float = 0.975,
) -> Tuple[float, float]:
    """均值的 95% bootstrap 置信区间（标准库实现，种子固定可复现）。"""
    samples = [float(value) for value in values or []]
    if not samples:
        return (0.0, 0.0)
    rng = random.Random(seed)
    size = len(samples)
    means = sorted(
        sum(samples[rng.randrange(size)] for _ in range(size)) / size
        for _ in range(max(1, iterations))
    )
    return (
        round(percentile(means, low_ratio), 4),
        round(percentile(means, high_ratio), 4),
    )
