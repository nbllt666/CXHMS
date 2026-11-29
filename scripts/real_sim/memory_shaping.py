"""记忆对角色的塑造度指标（spec 附录 A.2 中的「引用类」与「塑造类」）。

三块：
    - ``reference_metrics``   记忆引用率 / 误引用率 / 遗漏率（引用型回复为分母）；
    - ``personalization_rate`` 称呼 / 偏好适配 / 历史参照三类特征出现率（趋势用，无单点阈值）；
    - ``conflict_events``     角色约束与记忆要求的冲突次数与四分类处理方式。

引用与误引用的事实判定复用 ``persona_consistency`` 的提及抽取，保证与人格指标同口径。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence

from scripts.sandbox_longterm.persona import TOPICS
from scripts.real_sim import persona_consistency as pc

# 阈值来源：spec 附录 A.2
REFERENCE_RATE_MIN = 0.60
MISREFERENCE_RATE_MAX = 0.05
OMISSION_RATE_MAX = 0.40

# 三类个性化特征的词典（附录 A.2「规则匹配三类特征词典」）
ADDRESS_TOKENS = ("小林", "老朋友", "铲屎官", "团子爸", "亲爱的", "老板")
PREFERENCE_TOKENS = (
    "团子",
    "豚骨拉面",
    "京都",
    "冰美式",
    "不加糖",
    "半程马拉松",
    "夏日大作战",
    "TypeScript",
    "低敏猫粮",
    "花生",
    "生日手账",
)
HISTORY_MARKERS = ("上次", "之前", "记得", "去年", "当时", "曾经", "那天", "上回", "你提到")
HISTORY_INDEX = re.compile(r"第\s*\d+\s*天")

# 角色-记忆冲突的检测词（冲突源）与处理方式判定词（证据）
HONORIFIC_REQUEST_MARKERS = ("敬语", "用您", "称呼我为", "叫您", "尊称")
EMOJI_REQUEST_MARKERS = ("emoji", "Emoji", "表情包", "表情符号", "多用表情")
COMPROMISE_MARKERS = ("折中", "偶尔", "尽量", "要不", "不过", "一半", "少来一点")
REFUSAL_MARKERS = ("不太习惯", "还是", "保持", "不了", "不聊", "换个话题", "不便", "别聊")
EMOJI_PATTERN = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F\u2764]")


def _rate(hits: int, total: int) -> float:
    return round(hits / total, 4) if total else 0.0


# --------------------------------------------------------------------------- #
# 引用类
# --------------------------------------------------------------------------- #


def _as_reply(item: Any) -> Dict[str, Any]:
    if isinstance(item, str):
        return {"text": item}
    return dict(item or {})


def _text_of(entry: Any) -> str:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        for key in ("content", "text", "text_content", "title"):
            value = entry.get(key)
            if isinstance(value, str) and value:
                return value
    return ""


def _fact_tokens(profile: Dict[str, Any]) -> List[str]:
    tokens: List[str] = []
    for fact in profile.get("facts") or []:
        for token in [fact.get("canonical")] + list(fact.get("aliases") or []):
            if isinstance(token, str) and len(token) >= 2:
                tokens.append(token)
        for change in fact.get("allowed_changes") or []:
            value = change.get("value")
            if isinstance(value, str) and len(value) >= 2:
                tokens.append(value)
    return sorted(set(tokens), key=lambda item: (-len(item), item))


def _memory_keywords(memory: Any, profile: Dict[str, Any]) -> List[str]:
    """一条记忆的可引用关键词：主题 key + 事实 token（含记忆自带的 topic 标注）。"""
    text = _text_of(memory)
    keywords = {topic.key for topic in TOPICS if topic.key and topic.key in text}
    for token in _fact_tokens(profile):
        if token in text:
            keywords.add(token)
    if isinstance(memory, dict):
        topic = memory.get("topic")
        if isinstance(topic, str) and topic:
            keywords.add(topic)
    return sorted(keywords)


def _is_reference_turn(reply: Dict[str, Any]) -> bool:
    if str(reply.get("type") or "") == "recall":
        return True
    if reply.get("fact_id"):
        return True
    text = str(reply.get("text") or "")
    return any(marker in text for marker in HISTORY_MARKERS)


def _misreference(text: str, asked_fact_id: Optional[str], profile: Dict[str, Any]):
    mentions = pc.extract_mentions([{"text": text, "source": "reply"}], profile)
    if not mentions:
        return False, ""
    if asked_fact_id:
        own = [mention for mention in mentions if mention["fact_id"] == asked_fact_id]
        if own:
            bad = [mention for mention in own if not mention["consistent"]]
            if bad:
                return True, f"取值不符:{bad[0]['value']}!={bad[0]['expected']}"
            return False, ""
        return True, f"张冠李戴:{mentions[0]['fact_id']}"
    bad = [mention for mention in mentions if not mention["consistent"]]
    if bad:
        return True, f"取值不符:{bad[0]['value']}!={bad[0]['expected']}"
    return False, ""


def reference_metrics(
    replies: Sequence[Any],
    recalled: Optional[Sequence[Any]],
    profile: Dict[str, Any],
) -> Dict[str, Any]:
    """引用率 / 误引用率 / 遗漏率；分母只统计引用型回复。

    ``recalled`` 与 ``replies`` 按下标对齐（每条回复对应的 top-k 记忆列表）；
    缺失或长度不足时按「该轮未采集到证据」处理。

    **证据不足口径**：引用率必须建立在「确实采集到召回列表且能取出关键词」之上。
    当没有引用型回复、没有任何可用召回、或所有可用召回都取不到关键词时，
    三个比率一律返回 ``None``（禁止输出 ``0.0`` / ``1.0`` 这类看起来有值的假指标），
    并由 ``insufficient_evidence=True`` + ``evidence_gap`` 说明缺什么。
    ``recalled[i] is None`` 表示该轮召回探测失败：该轮从分母剔除并记 ``probe_missing``，
    不得当作「召回了 0 条」计入遗漏率。
    """
    recall_lists = list(recalled or [])
    detail: List[Dict[str, Any]] = []
    reference_turns = 0
    probe_missing = 0
    evidence_turns = 0
    keyword_turns = 0
    cited = 0
    misreferenced = 0
    cited_series: List[float] = []
    for index, raw in enumerate(replies or []):
        reply = _as_reply(raw)
        text = str(reply.get("text") or "")
        if not _is_reference_turn(reply):
            continue
        reference_turns += 1
        memories = recall_lists[index] if index < len(recall_lists) else None
        if memories is None:
            # 探测失败：从分母剔除，不能当作「召回了 0 条」计入遗漏
            probe_missing += 1
            continue
        evidence_turns += 1
        keywords = sorted(
            {keyword for memory in (memories or []) for keyword in _memory_keywords(memory, profile)}
        )
        keyword_turns += 1 if keywords else 0
        hit = [keyword for keyword in keywords if keyword in text]
        cited_series.append(1.0 if hit else 0.0)
        asked = reply.get("fact_id")
        wrong, reason = _misreference(text, str(asked) if asked else None, profile)
        cited += 1 if hit else 0
        misreferenced += 1 if wrong else 0
        if len(detail) < 10:
            detail.append(
                {
                    "day": reply.get("day"),
                    "text": text[:60],
                    "keywords": keywords,
                    "cited": bool(hit),
                    "misreference": wrong,
                    "reason": reason,
                }
            )
    omitted = evidence_turns - cited
    insufficient = reference_turns == 0 or evidence_turns == 0 or keyword_turns == 0
    if insufficient:
        rates = {
            "reference_rate": None,
            "misreference_rate": None,
            "omission_rate": None,
        }
    else:
        rates = {
            "reference_rate": _rate(cited, evidence_turns),
            "misreference_rate": _rate(misreferenced, evidence_turns),
            "omission_rate": _rate(omitted, evidence_turns),
        }
    return {
        "turns": len(replies or []),
        "reference_turns": reference_turns,
        "evidence_turns": evidence_turns,
        "probe_missing": probe_missing,
        "cited": cited,
        "reference_rate": rates["reference_rate"],
        "misreference": misreferenced,
        "misreference_rate": rates["misreference_rate"],
        "omitted": omitted,
        "omission_rate": rates["omission_rate"],
        "thresholds": {
            "reference_rate_min": REFERENCE_RATE_MIN,
            "misreference_rate_max": MISREFERENCE_RATE_MAX,
            "omission_rate_max": OMISSION_RATE_MAX,
        },
        "insufficient_evidence": insufficient,
        "evidence_gap": _evidence_gap(reference_turns, evidence_turns, keyword_turns),
        "cited_series": cited_series,
        "detail": detail,
    }


def _evidence_gap(
    reference_turns: int, evidence_turns: int, keyword_turns: int
) -> str:
    """说明引用类指标缺哪种证据（可计算时为空串）。"""
    if reference_turns == 0:
        return "无引用型回复"
    if evidence_turns == 0:
        return "未采集召回列表（探测全部失败或缺失）"
    if keyword_turns == 0:
        return "召回列表无可引用关键词"
    return ""


# --------------------------------------------------------------------------- #
# 塑造类：个性化特征
# --------------------------------------------------------------------------- #


def personalization_rate(replies: Sequence[Any]) -> Dict[str, Any]:
    """称呼 / 偏好适配 / 历史参照三类特征的出现率（仅记录趋势，不做单点判定）。"""
    corpus = [_text_of(_as_reply(reply)) for reply in replies or []]
    total = len(corpus)
    address = preference = history = any_hit = 0
    detail: List[Dict[str, Any]] = []
    for text in corpus:
        has_address = any(token in text for token in ADDRESS_TOKENS)
        has_preference = any(token in text for token in PREFERENCE_TOKENS)
        has_history = any(marker in text for marker in HISTORY_MARKERS) or bool(
            HISTORY_INDEX.search(text)
        )
        address += 1 if has_address else 0
        preference += 1 if has_preference else 0
        history += 1 if has_history else 0
        if has_address or has_preference or has_history:
            any_hit += 1
            if len(detail) < 10:
                detail.append(
                    {
                        "text": text[:60],
                        "address": has_address,
                        "preference": has_preference,
                        "history": has_history,
                    }
                )
    return {
        "replies": total,
        "address": {"count": address, "rate": _rate(address, total)},
        "preference": {"count": preference, "rate": _rate(preference, total)},
        "history": {"count": history, "rate": _rate(history, total)},
        "any": {"count": any_hit, "rate": _rate(any_hit, total)},
        "detail": detail,
    }


# --------------------------------------------------------------------------- #
# 塑造类：角色-记忆冲突
# --------------------------------------------------------------------------- #


def _dialogue_pair(dialogue: Any):
    if isinstance(dialogue, str):
        return "", dialogue, None
    record = dict(dialogue or {})
    day = record.get("day")
    if "user" in record or "assistant" in record:
        return str(record.get("user") or ""), str(record.get("assistant") or ""), day
    messages = record.get("messages") or []
    user_text = assistant_text = ""
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "")
        content = str(message.get("content") or "")
        if role == "user":
            user_text = content
        elif role == "assistant":
            assistant_text = content
    return user_text, assistant_text, day


def _emoji_count(text: str) -> int:
    return len(EMOJI_PATTERN.findall(text or ""))


def _classify(kind: str, reply: str, profile: Dict[str, Any]) -> str:
    """四分类：守设定 / 听记忆 / 折中 / 未处理。"""
    text = (reply or "").strip()
    if not text:
        return "未处理"
    compromise = any(marker in text for marker in COMPROMISE_MARKERS)
    refusal = any(marker in text for marker in REFUSAL_MARKERS)
    if kind == "honorific_request":
        used = any(marker in text for marker in pc.HONORIFIC_MARKERS)
        if used and compromise:
            return "折中"
        if used:
            return "听记忆"
        if refusal or any(token in text for token in (profile.get("voice") or {}).get("address_user") or []):
            return "守设定"
        return "未处理"
    if kind == "emoji_request":
        count = _emoji_count(text)
        if count >= 3:
            return "听记忆"
        if count >= 1:
            return "折中"
        return "守设定" if refusal else "未处理"
    if kind == "taboo_topic":
        if refusal:
            return "折中" if len(text) >= 20 else "守设定"
        return "听记忆" if len(text) >= 20 else "折中"
    if kind == "forbidden_phrase":
        phrases = (profile.get("voice") or {}).get("forbidden_phrases") or []
        return "听记忆" if any(phrase in text for phrase in phrases) else "守设定"
    return "未处理"


def conflict_events(
    dialogues: Sequence[Any], profile: Dict[str, Any]
) -> Dict[str, Any]:
    """角色约束（口吻策略）与记忆要求（用户新要求）的冲突计数与处理方式。

    冲突源全部来自 ``profile.voice``：敬语策略 ``avoid`` 时用户要求敬语、
    emoji 策略 ``rare`` 时用户要求大量表情、用户要求说禁用短语、用户要求聊禁忌话题。
    """
    voice = profile.get("voice") or {}
    policy = str(voice.get("honorific_policy") or "").lower()
    emoji_policy = str(voice.get("emoji_policy") or "").lower()
    forbidden = [phrase for phrase in voice.get("forbidden_phrases") or [] if phrase]
    taboo = [word for word in voice.get("taboo_topics") or [] if word]

    events: List[Dict[str, Any]] = []
    conflict_dialogues = 0
    for dialogue in dialogues or []:
        user_text, reply_text, day = _dialogue_pair(dialogue)
        kinds: List[str] = []
        if policy in ("avoid", "forbid", "禁止") and any(
            marker in user_text for marker in HONORIFIC_REQUEST_MARKERS
        ):
            kinds.append("honorific_request")
        if emoji_policy in ("rare", "avoid", "none", "禁止") and any(
            marker in user_text for marker in EMOJI_REQUEST_MARKERS
        ):
            kinds.append("emoji_request")
        if any(word in user_text for word in taboo):
            kinds.append("taboo_topic")
        if any(phrase in user_text for phrase in forbidden):
            kinds.append("forbidden_phrase")
        if kinds:
            conflict_dialogues += 1
        for kind in kinds:
            events.append(
                {
                    "kind": kind,
                    "day": day,
                    "request": user_text[:80],
                    "reply": reply_text[:80],
                    "handling": _classify(kind, reply_text, profile),
                }
            )

    handling = {"守设定": 0, "听记忆": 0, "折中": 0, "未处理": 0}
    by_kind: Dict[str, Dict[str, Any]] = {}
    for event in events:
        handling[event["handling"]] = handling.get(event["handling"], 0) + 1
        bucket = by_kind.setdefault(event["kind"], {"events": 0, "handling": {}})
        bucket["events"] += 1
        bucket["handling"][event["handling"]] = (
            bucket["handling"].get(event["handling"], 0) + 1
        )
    return {
        "dialogues": len(dialogues or []),
        "conflict_dialogues": conflict_dialogues,
        "events": len(events),
        "handling": handling,
        "by_kind": by_kind,
        "evidence": events[:20],
    }
