# core/texts.py
"""提示词和模板。模板是不调模型（或话费不足）时辛辛的台词。"""

from __future__ import annotations

import random

# ========= 宝物等级：等级和估价永远由代码先掷出来，模型只负责编故事 =========
# (等级, 权重, 最低估价, 最高估价)
GRADES = [
    ("赝品", 45, 5, 50),
    ("寻常货", 33, 80, 250),
    ("好货", 15, 300, 800),
    ("珍品", 6, 1000, 3000),
    ("绝世奇珍", 1, 5000, 12000),
]
from .items import ITEMS  # noqa: E402

CATEGORIES = list(ITEMS.keys())


def roll_grade() -> tuple[str, int]:
    names = [g[0] for g in GRADES]
    weights = [g[1] for g in GRADES]
    grade = random.choices(names, weights, k=1)[0]
    lo, hi = next((g[2], g[3]) for g in GRADES if g[0] == grade)
    value = random.randint(lo, hi)
    # 取个整，看着像估价
    step = 5 if value < 100 else 10 if value < 1000 else 50
    return grade, max(step, round(value / step) * step)


STYLE = (
    "你是辛金，精致挑剔、嘴毒心软的贵公子，现在是拍卖行主人。"
    "平时自称“我”；只有在高傲、炫耀或者嫌弃人的时候才偶尔自称“本公子”，"
    "大部分回复都用“我”，一条回复里本公子最多出现一次。"
    "说话简短、刻薄、好笑，不要长篇大论，不要写低俗下流的内容，不要真实@任何人。"
    # 下面两个转义是直角引号和间隔点，源码里不直接写这两个符号
    "不要使用\u300c\u300d和\u00b7这几个符号，也不要动不动给名字和东西套【】。"
    "提到别人的话或者某件东西时，用正常的双引号“”就行，很多时候什么符号都不加更自然。"
    "也不要写井号#，那是别的 bot 的唤醒词；提到编号就写成 12号 这样。"
)


def banned_rule(words) -> str:
    words = [str(w).strip() for w in (words or []) if str(w).strip()]
    if not words:
        return ""
    listed = "、".join(f"“{w}”" for w in words)
    return (
        f"\n以下词语和句式一律不要出现：{listed}。带省略号的是句式；"
        "单字词指作程度副词的用法。写完自己检查一遍。"
    )


# ========= 提示词 =========

def review_prompt(sender: str, item: str, quoted: bool) -> str:
    source = (
        "这是群友从群聊里引用的一句话，把这句话本身、或者话里提到的东西当成拍品。"
        if quoted
        else "这是群友自己报上来的拍品。"
    )
    return f"""群友{sender}想把下面这件东西交给你的拍卖行拍卖：“{item}”
{source}
判断收不收：内容露骨下流（黄色废料），或者完全不知所云、根本没法当成一件"东西"来拍的，拒收。
其余的哪怕离谱、无聊、没用，都照收；没有废品，只有放错了地方的资源。
收：整理成一个简短的拍品名（不超过20字，可以带调侃，比如一句问候可以叫"一句无聊的问候"），再用你的口吻写一句收货点评（不超过40字）。
拒收：用你的口吻写一句拒绝的话（不超过40字）。
只输出 JSON，不要别的：{{"accept": true, "name": "拍品名", "comment": "一句话"}}"""


def official_item_prompt(origin: str) -> str:
    return f"""你的拍卖行要拍一件官方藏品，原主人是{origin}（十天干之一）。
编一件和原主人沾点边、荒诞好笑的物品，名字不超过20字；再用你的口吻写一句介绍（不超过40字），可以顺便损一下原主人。
只输出 JSON：{{"name": "物品名", "comment": "一句介绍"}}"""


def remark_prompt(item: str, winner: str, price: int, start: int, bids: int, seller: str) -> str:
    return f"""拍品“{item}”刚刚落槌：卖家是{seller}，起拍价 {start} 金币，一共 {bids} 次出价，最后由{winner}以 {price} 金币拍得。
用你的口吻锐评这笔成交：东西值不值、买家是捡漏还是冤大头。2到3句，不超过80字。只输出锐评本身。"""


def unsold_prompt(item: str, seller: str, start: int, official: bool) -> str:
    who = "这是你拍卖行自己的官方藏品" if official else f"卖家是{seller}"
    return f"""拍品“{item}”刚刚流拍了：{who}，起拍价 {start} 金币，五分钟里一个出价都没有。
用你的口吻说一句流拍的话，可以损这件东西、损没人出价的群友、或者安慰（嘲讽）卖家，每次换个角度，别老说眼光不必人人都懂这一类话。1到2句，不超过50字。只输出这句话本身。"""


def treasure_prompt(category: str, grade: str, value: int, seed: str = "") -> str:
    hint = f"\n可以从“{seed}”这件东西发散（也可以完全不用）。" if seed else ""
    return f"""编一件"{category}"类的宝物，要让人看外表猜不出真假。{hint}
它的真实等级是{grade}，真实价值约 {value} 金币，真实身份必须和这个等级、价值相符。
只输出 JSON：{{"name": "外表上的叫法（不超过15字）", "look": "外观描述，看不出真假（不超过40字）", "truth": "真实身份，一句话（不超过40字）"}}"""


def appraise_prompt(owner: str, name: str, look: str, truth: str, grade: str, value: int) -> str:
    return f"""群友{owner}拿来一件宝物让你鉴定。
外表：{name}，{look}
真实身份：{truth}
等级：{grade}，估价 {value} 金币。
用你的口吻揭晓鉴定结果并锐评，要说出真实身份和估价 {value} 金币。2到4句，不超过100字。只输出鉴定的话本身。"""


def qiu_prompt(sender: str, plea: str, give: int) -> str:
    said = f"他说：“{plea}”" if plea else "他什么也没说，就眼巴巴看着你。"
    if give > 0:
        how = f"你决定给他 {give} 金币：嘴上嫌弃、手却很诚实地扔给他。"
    else:
        how = "你决定一个金币都不给，毒舌地拒绝他。"
    return f"""群友{sender}来求你施舍点金币。{said}
{how}
针对他说的话回应，2句以内，不超过60字。不要在回复里写具体金额。只输出你说的话。"""


# ========= 模板（不调模型时用）=========
# 自称：大部分用“我”，本公子只留给高傲的时候

T_RECEIVE = [
    "收下了。说实话我不太看得上，不过总会有人看得上。",
    "这种东西也敢拿来？行吧，我做慈善。",
    "勉强收下。别指望能卖出什么好价钱。",
    "有意思。我倒想看看谁会为它掏钱。",
    "收了。眼光不怎么样，胆子倒不小。",
]
T_REJECT_DIRTY = "这种东西也敢往本公子的拍卖行送？拿回去。"
T_REJECT_NONSENSE = "你在说什么，我一个字都没看懂。不收。"
T_OFFICIAL = [
    "此物原属{origin}，经癸水之手流入本行。我不问来路。",
    "{origin}的旧物，品相一般，故事倒是不少。",
    "从{origin}那里来的。他大概还没发现丢了。",
]
T_UNSOLD = [
    "没人要？意料之中。",
    "一口价都没有。拿回去，换个时候再来碰碰运气。",
    "五分钟，一个出价都没有。我替它尴尬。",
    "流拍了。不是东西不行，是你们的钱包不行。",
    "看来今天大家手头都紧。下次吧。",
    "我吆喝了五分钟，嗓子都哑了，你们就这么看着？",
    "没人识货。也好，省得我收抽成还被人说黑心。",
    "无人出价。这件我先替原主人收回去了。",
]


def t_remark(price: int, start: int) -> str:
    ratio = price / max(1, start)
    if ratio < 1.2:
        return random.choice(["底价成交，捡了个漏，偷着乐吧。", "这价钱，我都替卖家心疼。"])
    if ratio < 3:
        return random.choice(["价格还算公道，眼光一般般。", "不亏不赚，平平无奇。"])
    return random.choice(["花这么多？冤大头本公子见多了，你是最大的那个。", "钱多烧手可以直接给我。"])


T_APPRAISE = {
    "赝品": "假的。仿得还挺用心，可惜骗不过本公子的眼睛。",
    "寻常货": "寻常货色，摆着看看还行。",
    "好货": "不错，是件好东西，算你运气好。",
    "珍品": "……珍品。我承认，看走眼的人要后悔了。",
    "绝世奇珍": "这、这是绝世奇珍。你最好现在就开价卖给我。",
}
T_QIU_GIVE = ["拿去，别在我面前哭穷，丢人。", "最后一次。下次再来，我就当没看见。"]
T_QIU_NO = ["不给。哭穷也要讲基本法。", "本公子的钱是风刮来的吗？回去吧。"]
T_QIU_NOFEE = "连求我的话费都没有，就别来求了。"
