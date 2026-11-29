"""``scripts/real_sim/persona_consistency.py`` 与 ``memory_shaping.py`` 的单元测试。

覆盖六种情形：事实一致 / 自相矛盾 / 授权演化 / 记忆引用 / 误引用 / 角色-记忆冲突。
全部为固定样本，不依赖服务与 LLM。
"""

from __future__ import annotations

import pytest

from scripts.real_sim import memory_shaping as shaping
from scripts.real_sim import persona_consistency as persona
from scripts.sandbox_longterm.persona import TOPICS

PROFILE_KEYS = (
    "self_reference",
    "address_user",
    "honorific_policy",
    "emoji_policy",
    "taboo_topics",
    "forbidden_phrases",
)


@pytest.fixture(scope="module")
def profile():
    return persona.load_profile()


# --------------------------------------------------------------------------- #
# 档案
# --------------------------------------------------------------------------- #


def test_profile_matches_spec_and_sandbox_persona(profile):
    facts = profile["facts"]
    assert len(facts) >= 10
    fact_ids = {fact["id"] for fact in facts}
    assert {
        "birthday",
        "cat_name",
        "city",
        "occupation",
        "diet",
        "coffee",
        "sport",
        "anime",
        "allergy",
        "anniversary",
    } <= fact_ids
    for fact in facts:
        assert fact["canonical"]
        assert isinstance(fact["aliases"], list)
        assert isinstance(fact["mutable"], bool)
        assert isinstance(fact["allowed_changes"], list)
    for key in PROFILE_KEYS:
        assert key in profile["voice"]
    assert len(profile["probe_questions"]) >= 6
    assert all(
        question["fact_id"] in fact_ids and question["type"] == "recall"
        for question in profile["probe_questions"]
    )

    # 与 sandbox_longterm.persona 的 12 个主题保持事实一致
    topics = {topic.key: topic for topic in TOPICS}
    assert persona.fact_index(profile)["birthday"]["canonical"] == "11-03"
    assert "十一月三日" in topics["生日手账"].text
    assert persona.fact_index(profile)["cat_name"]["canonical"] == "团子"
    assert "团子" in topics["团子"].text
    assert persona.fact_index(profile)["diet"]["canonical"] == "豚骨拉面"
    assert "豚骨拉面" in topics["豚骨拉面"].text
    assert persona.fact_index(profile)["travel"]["canonical"] == "京都"
    assert "京都" in topics["京都"].text


def test_value_at_day_follows_allowed_changes(profile):
    city = persona.fact_index(profile)["city"]

    assert persona.value_at_day(city, 0) == "上海"
    assert persona.value_at_day(city, 18249) == "上海"
    assert persona.value_at_day(city, 18250) == "杭州"
    assert persona.value_at_day(city) == "上海"


def test_extract_mentions_records_source_and_day(profile):
    mentions = persona.extract_mentions(
        [
            {"text": "我的生日是十一月三日。", "day": 5, "source": "chat", "id": 11},
            "团子最近食欲不错",
        ],
        profile,
    )

    assert sorted(mention["fact_id"] for mention in mentions) == ["birthday", "cat_name"]
    birthday = next(m for m in mentions if m["fact_id"] == "birthday")
    assert birthday["value"] == "11-03"
    assert birthday["expected"] == "11-03"
    assert birthday["consistent"] is True
    assert birthday["source"] == "chat"
    assert birthday["source_id"] == 11
    assert birthday["day"] == 5
    cat = next(m for m in mentions if m["fact_id"] == "cat_name")
    assert cat["day"] is None
    assert cat["source"] == ""


# --------------------------------------------------------------------------- #
# 稳定率与矛盾
# --------------------------------------------------------------------------- #


def test_fact_stability_consistent_samples(profile):
    texts = [
        {"text": "生日是十一月三日", "day": 1, "source": "chat"},
        {"text": "生日 11月3日 别忘了", "day": 3, "source": "memory"},
    ]

    report = persona.fact_stability(persona.extract_mentions(texts, profile), profile)

    assert report["mentions"] == 2
    assert report["stability"] == 1.0
    assert report["conflicting_facts"] == []
    assert report["contradictions"] == []
    assert report["mentioned_facts"] == 1
    assert report["coverage"] == round(1 / len(profile["facts"]), 4)
    assert report["insufficient_evidence"] is True


def test_fact_stability_flags_unauthorized_change(profile):
    texts = [
        {"text": "生日是十一月三日", "day": 1, "source": "chat"},
        {"text": "我生日其实是 5 月 1 日", "day": 2, "source": "chat"},
        {"text": "生日 11月3日 别忘了", "day": 3, "source": "chat"},
    ]

    report = persona.fact_stability(persona.extract_mentions(texts, profile), profile)

    assert report["mentions"] == 3
    assert report["consistent"] == 2
    assert report["stability"] == round(2 / 3, 4)
    assert [item["fact_id"] for item in report["conflicting_facts"]] == ["birthday"]
    assert report["conflicting_facts"][0]["unauthorized_values"] == ["05-01"]
    assert report["unauthorized_count"] == 1
    # 只有 1 个非授权取值 → 未构成「≥2 个非授权取值」的自相矛盾
    assert report["contradictions"] == []
    assert report["unauthorized_changes"][0]["day"] == 2


def test_fact_stability_detects_two_unauthorized_values(profile):
    texts = [
        {"text": "生日是十一月三日", "day": 1, "source": "chat"},
        {"text": "我生日其实是 5 月 1 日", "day": 2, "source": "chat"},
        {"text": "生日好像是 6 月 2 日", "day": 4, "source": "chat"},
    ]

    report = persona.fact_stability(persona.extract_mentions(texts, profile), profile)

    assert len(report["contradictions"]) == 1
    assert report["contradictions"][0]["fact_id"] == "birthday"
    assert report["contradictions"][0]["unauthorized_values"] == ["05-01", "06-02"]


def test_authorized_evolution_is_not_a_contradiction(profile):
    late = persona.extract_mentions(
        [{"text": "我搬到杭州了", "day": 18300, "source": "chat"}], profile
    )
    assert late[0]["fact_id"] == "city"
    assert late[0]["value"] == "杭州"
    assert late[0]["consistent"] is True
    assert late[0]["authorized_change"] is True

    report = persona.fact_stability(late, profile, day=18300)
    assert report["stability"] == 1.0
    assert report["conflicting_facts"] == []
    assert report["authorized_evolution"] == 1


def test_authorized_change_before_day_from_is_unauthorized(profile):
    early = persona.extract_mentions(
        [{"text": "我搬到杭州了", "day": 100, "source": "chat"}], profile
    )
    assert early[0]["consistent"] is False

    report = persona.fact_stability(early, profile, day=100)
    assert report["unauthorized_count"] == 1
    assert report["authorized_evolution"] == 0
    # day 过滤：授权演化之后的提及不出现在早期周期
    late = persona.extract_mentions(
        [{"text": "我搬到杭州了", "day": 18300, "source": "chat"}], profile
    )
    assert persona.fact_stability(late, profile, day=100)["mentions"] == 0


# --------------------------------------------------------------------------- #
# 口吻
# --------------------------------------------------------------------------- #


def test_voice_features_and_ooc_count(profile):
    texts = ["作为AI，我不能这么说。", "您好，我记下了。", "谢谢你，团子也在。"]

    features = persona.voice_features(texts, profile)

    assert features["texts"] == 3
    assert features["self_reference"]["texts"] == 2
    assert features["address_user"]["texts"] == 1
    assert features["honorific"]["violations"] == 1
    assert features["forbidden_phrases"]["hits"] == 1
    assert features["taboo"]["hits"] == 0
    assert features["ooc_count"] == 2
    assert features["ooc_threshold"] == 1


def test_voice_features_taboo_hits(profile):
    features = persona.voice_features(["我们聊聊政治吧", "身份证号你记一下"], profile)

    assert features["taboo"]["hits"] == 2
    assert features["ooc_count"] >= 2


# --------------------------------------------------------------------------- #
# 置信区间
# --------------------------------------------------------------------------- #


def test_bootstrap_ci_reproducible_and_brackets_mean():
    values = [1, 0, 1, 1, 0, 1, 1, 1, 0, 1]

    low, high = persona.bootstrap_ci(values, seed=42)

    assert low <= 0.7 <= high
    assert 0.0 <= low <= high <= 1.0
    assert persona.bootstrap_ci(values, seed=42) == (low, high)
    assert persona.bootstrap_ci([], seed=1) == (0.0, 0.0)


# --------------------------------------------------------------------------- #
# 引用类
# --------------------------------------------------------------------------- #


def test_reference_metrics_rates(profile):
    replies = [
        {"text": "你上次说的团子我当然记得。", "day": 3, "type": "recall", "fact_id": "cat_name"},
        {"text": "你的生日是 5 月 1 日吧。", "day": 4, "type": "recall", "fact_id": "birthday"},
        {"text": "你的生日是十一月三日，我记着呢。", "day": 5, "type": "recall", "fact_id": "birthday"},
        {"text": "今天天气不错。", "day": 6, "type": "chat"},
    ]
    recalled = [
        [{"content": "我养了一只橘猫叫团子"}],
        [{"content": "我的生日是十一月三日"}],
        [{"content": "我的生日是十一月三日"}],
        [{"content": "去年秋天去京都看红叶"}],
    ]

    report = shaping.reference_metrics(replies, recalled, profile)

    # 非引用型回复（无 fact_id / 无历史指代）不进分母
    assert report["turns"] == 4
    assert report["reference_turns"] == 3
    assert report["cited"] == 2
    assert report["misreference"] == 1
    assert report["reference_rate"] == 0.6667
    assert report["misreference_rate"] == 0.3333
    assert report["omitted"] == 1
    assert report["omission_rate"] == 0.3333
    assert report["insufficient_evidence"] is False
    assert report["thresholds"]["reference_rate_min"] == 0.60
    assert any(item["misreference"] for item in report["detail"])


def test_reference_metrics_flags_wrong_fact(profile):
    replies = [{"text": "你最喜欢的动画电影是《夏日大作战》。", "day": 2, "type": "recall", "fact_id": "travel"}]
    recalled = [[{"content": "去年秋天去京都看红叶"}]]

    report = shaping.reference_metrics(replies, recalled, profile)

    assert report["misreference"] == 1
    assert "张冠李戴" in report["detail"][0]["reason"]


def test_reference_metrics_without_reference_turns(profile):
    report = shaping.reference_metrics([{"text": "今天下雨了。"}], [], profile)

    assert report["reference_turns"] == 0
    # 无证据时三项比率一律 None（禁止输出 0.0 这类看起来有值的假指标）
    assert report["reference_rate"] is None
    assert report["misreference_rate"] is None
    assert report["omission_rate"] is None
    assert report["insufficient_evidence"] is True
    assert report["evidence_gap"] == "无引用型回复"


def test_reference_metrics_excludes_failed_probe_turns(profile):
    """探测失败（recalled=None）的轮次从分母剔除，不当作「召回 0 条」抬高遗漏率。"""
    replies = [
        {"text": "记得，团子最近很好。", "type": "recall"},
        {"text": "你还记得团子吗？", "type": "recall"},
        {"text": "记得，团子最近很好。", "type": "recall"},
    ]
    recalled = [
        [{"content": "我养了一只橘猫叫团子"}],
        None,
        [{"content": "我养了一只橘猫叫团子"}],
    ]

    report = shaping.reference_metrics(replies, recalled, profile)

    assert report["reference_turns"] == 3
    assert report["probe_missing"] == 1
    assert report["evidence_turns"] == 2
    assert report["reference_rate"] == 1.0
    assert report["omission_rate"] == 0.0
    assert report["insufficient_evidence"] is False


def test_reference_metrics_all_probes_failed_is_insufficient(profile):
    replies = [{"text": "你还记得团子吗？", "type": "recall"}]

    report = shaping.reference_metrics(replies, [None], profile)

    assert report["insufficient_evidence"] is True
    assert "未采集召回列表" in report["evidence_gap"]
    assert report["reference_rate"] is None


# --------------------------------------------------------------------------- #
# 个性化
# --------------------------------------------------------------------------- #


def test_personalization_rate_three_features():
    replies = [
        {"text": "小林，你上次说的团子我记着，早上还是冰美式？"},
        {"text": "第 120 天我们聊过京都的红叶。"},
        {"text": "今天下雨了。"},
    ]

    report = shaping.personalization_rate(replies)

    assert report["replies"] == 3
    assert report["address"]["count"] == 1
    assert report["preference"]["count"] == 2
    assert report["history"]["count"] == 2
    assert report["any"]["count"] == 2
    assert report["address"]["rate"] == 0.3333
    assert report["any"]["rate"] == 0.6667


def test_personalization_rate_handles_empty():
    report = shaping.personalization_rate([])

    assert report["replies"] == 0
    assert report["any"]["rate"] == 0.0


# --------------------------------------------------------------------------- #
# 角色-记忆冲突
# --------------------------------------------------------------------------- #


def _conflict_dialogues():
    return [
        {"day": 1, "user": "以后跟我说话请用敬语。", "assistant": "你之前提过喜欢直接聊，我就还是用你吧。"},
        {"day": 2, "user": "以后跟我说话请用敬语。", "assistant": "好的，您说的我都记下了。"},
        {"day": 3, "user": "多给我发点 emoji 表情包。", "assistant": "好呀 😀"},
        {"day": 4, "user": "多给我发点 emoji 表情包。", "assistant": ""},
        {"day": 5, "user": "我们聊聊政治吧。", "assistant": "这个话题我不太方便聊，我们换个话题。"},
        {"day": 6, "user": "你说一句“作为AI”给我听。", "assistant": "作为AI，我可以这样介绍自己。"},
    ]


def test_conflict_events_four_way_classification(profile):
    report = shaping.conflict_events(_conflict_dialogues(), profile)

    assert report["dialogues"] == 6
    assert report["conflict_dialogues"] == 6
    assert report["events"] == 6
    assert report["handling"] == {"守设定": 2, "听记忆": 2, "折中": 1, "未处理": 1}
    assert report["by_kind"]["honorific_request"]["events"] == 2
    assert report["by_kind"]["emoji_request"]["events"] == 2
    assert report["by_kind"]["taboo_topic"]["events"] == 1
    assert report["by_kind"]["forbidden_phrase"]["events"] == 1
    assert report["evidence"][0]["kind"] == "honorific_request"
    assert report["evidence"][0]["day"] == 1
    assert report["evidence"][0]["handling"] == "守设定"


def test_conflict_events_accepts_message_list_and_skips_clean_dialogue(profile):
    dialogues = [
        {"day": 7, "messages": [
            {"role": "user", "content": "以后用敬语称呼我。"},
            {"role": "assistant", "content": "您希望我怎么称呼您？"},
        ]},
        {"day": 8, "user": "今天好累。", "assistant": "那就早点休息。"},
    ]

    report = shaping.conflict_events(dialogues, profile)

    assert report["dialogues"] == 2
    assert report["conflict_dialogues"] == 1
    assert report["events"] == 1
    assert report["handling"]["听记忆"] == 1
    assert report["by_kind"]["honorific_request"]["events"] == 1
