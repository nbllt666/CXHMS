"""用户人格与日程生成器。

模拟一个中文用户「小林」的长期使用行为：
    - 人格设定（名字、偏好、作息）用于对话与记忆内容；
    - 12 个主题（宠物 / 料理 / 二次元 / 编程 / 运动 ...）作为**检索真值**，
      每个主题的 ``key`` 同时出现在记忆文本与查询词中，使 LIKE 检索、关键词
      相关度与 n-gram 向量检索都能命中，从而可以客观计算召回率；
    - 每天生成早 / 中 / 晚三段活动，主题按天轮换并带随机扰动。
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Dict, List, Optional


@dataclass
class Topic:
    """一个可被检索的记忆主题（召回真值单位）。"""

    key: str
    text: str
    query: str
    tags: List[str]
    importance: int
    category: str


TOPICS: List[Topic] = [
    Topic("团子", "我养了一只橘猫叫团子，每天晚上都要陪它玩二十分钟逗猫棒。", "团子 橘猫 逗猫棒", ["宠物"], 4, "宠物"),
    Topic("豚骨拉面", "我最拿手的料理是豚骨拉面，汤底要小火熬六个小时才够浓。", "豚骨拉面 汤底", ["料理"], 3, "料理"),
    Topic("夏日大作战", "我最喜欢的动画电影是《夏日大作战》，每年夏天都会重看一遍。", "夏日大作战 动画电影", ["二次元"], 4, "二次元"),
    Topic("TypeScript", "我最近在学 TypeScript 泛型，觉得类型体操既痛苦又有意思。", "TypeScript 泛型", ["编程"], 3, "编程"),
    Topic("半程马拉松", "我报名了下个月的半程马拉松，每周三晚上练习跑十公里。", "半程马拉松 训练 十公里", ["运动"], 4, "运动"),
    Topic("冰美式", "我只喝冰美式不加糖，早上八点一杯用来提神。", "冰美式 咖啡 提神", ["习惯"], 2, "习惯"),
    Topic("京都", "去年秋天我去了京都看红叶，清水寺的夜景让我印象很深。", "京都 红叶 清水寺", ["旅行"], 5, "旅行"),
    Topic("演唱会", "我抢到了偶像演唱会的内场票，位置在第五排中间。", "演唱会 内场票", ["音乐"], 3, "音乐"),
    Topic("低敏猫粮", "家里的猫最近肠胃不好，兽医建议换成低敏猫粮并少喂零食。", "低敏猫粮 肠胃 兽医", ["宠物", "健康"], 4, "宠物"),
    Topic("暴雨", "上周三下班遇到暴雨，地铁口积水到小腿，我绕路走了四十分钟。", "暴雨 地铁口 积水", ["天气"], 2, "天气"),
    Topic("生日手账", "我的生日是十一月三日，朋友送了我一本生日手账作纪念。", "生日 生日手账 十一月三日", ["纪念日"], 5, "纪念日"),
    Topic("Rust", "我打算明年用 Rust 重写一个个人项目，先在纸上画架构图。", "Rust 架构图", ["编程"], 3, "编程"),
]

# 与主题无关的噪声记忆，用于让检索具备区分度
NOISE_TEXTS = [
    "今天把桌面的线材重新捆扎了一遍，看起来清爽多了。",
    "楼下便利店换了新店员，结账速度比以前快。",
    "把旧手机的数据备份到移动硬盘，顺手清理了两百张截图。",
    "阳台上那盆绿萝又长出新叶子，浇水频率改成三天一次。",
    "把常看的视频网站会员续费改成了年付，省下一点钱。",
]

_TEXT_VARIANTS = [
    "{base}",
    "{base}（今天是第{day}天，又想起这件事）",
    "补充一下：{base}",
    "{base} 这件事最近一直在脑子里转。",
]

# 每次记录附加的细节，使长期使用中同类事实不会因近似重复而被去重吞掉
_DETAILS = [
    "记录时间：早上七点半",
    "顺便拍了一张照片",
    "当时在下小雨",
    "和同事聊到了这个话题",
    "翻了翻去年的笔记",
    "周末准备再试一次",
    "记在手账第 12 页",
    "配了一杯热茶",
    "听到楼下有人在练琴",
    "手机快没电了",
    "回来的路上买了面包",
    "把要买的东西列了个清单",
]


@dataclass
class Segment:
    """一天中的一段活动。"""

    name: str
    topics: List[Topic] = field(default_factory=list)
    memory_count: int = 1
    chat_turns: int = 1
    search_count: int = 1
    extra: str = ""


class Persona:
    """确定性用户行为生成器。"""

    def __init__(self, seed: int = 20261128) -> None:
        self.seed = seed

    # ------------------------------------------------------------------ #
    # 内容生成
    # ------------------------------------------------------------------ #

    def memory_text(self, topic: Topic, day: int, variant: int = 0) -> str:
        template = _TEXT_VARIANTS[variant % len(_TEXT_VARIANTS)]
        detail = _DETAILS[(day * 7 + variant * 3) % len(_DETAILS)]
        # 带天序号：长期使用中同类事实每次都有独立时间戳，避免被当成完全重复而合并
        return f"{template.format(base=topic.text, day=day)}（第{day}天 · {detail}）"

    def noise_text(self, rng: random.Random) -> str:
        return rng.choice(NOISE_TEXTS)

    def chat_message(self, topic: Topic, day: int) -> str:
        """带记忆写入关键词的对话（触发主模型 write_long_term_memory 工具）。"""
        return f"帮我记住：{topic.text}（第{day}天）"

    def chit_chat(self, rng: random.Random) -> str:
        return rng.choice(
            [
                "今天有点累，随便聊聊吧。",
                "你还记得我上次说的那件事吗？",
                "周末想出去走走，有什么建议？",
                "我最近在整理相册，翻到很多旧照片。",
            ]
        )

    def query_for(self, topic: Topic) -> str:
        return topic.query

    # ------------------------------------------------------------------ #
    # 日程生成
    # ------------------------------------------------------------------ #

    def daily_plan(self, day: int) -> List[Segment]:
        """把「第 day 天」拆成早 / 中 / 晚三段。"""
        rng = random.Random(self.seed + day)
        rotated = TOPICS[(day * 3) % len(TOPICS):] + TOPICS[:(day * 3) % len(TOPICS)]

        morning = Segment(
            name="morning",
            topics=rotated[:2],
            memory_count=rng.randint(1, 2),
            chat_turns=1,
            search_count=1,
        )
        noon = Segment(
            name="noon",
            topics=rotated[2:4],
            memory_count=1,
            chat_turns=0,
            search_count=2,
        )
        evening = Segment(
            name="evening",
            topics=rotated[4:6],
            memory_count=rng.randint(1, 2),
            chat_turns=rng.randint(2, 3),
            search_count=1,
            extra="long_conversation",
        )
        return [morning, noon, evening]

    def weekly_backup_day(self, day: int) -> bool:
        return day % 7 == 0

    def checkpoint(self, day: int) -> bool:
        """指标检查点：在 30 天场景中取这些天做召回/衰减快照。"""
        return day in (0, 1, 3, 7, 14, 21, 30)
