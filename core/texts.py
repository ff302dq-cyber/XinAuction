# core/texts.py
"""提示词和模板。模板是不调模型（或话费不足）时辛辛的台词。"""

from __future__ import annotations

import random

# ========= 宝物等级：等级和估价永远由代码先掷出来，模型只负责编故事 =========
# (等级, 权重, 最低估价, 最高估价)，估价按淘一次 200 金币写，配置里的【宝物等级表】可以覆盖
# 权重是相对的（总和 200）：赝品 10%、寻常货 78%、好货 9.5%、珍品 2%、绝世奇珍 0.5%
# 寻常货最低 100：淘一次的一半，抽到寻常货最多亏一半
GRADES = [
    ("赝品", 25, 5, 50),
    ("寻常货", 200, 100, 300),
    ("好货", 20, 300, 800),
    ("珍品", 4, 1000, 3000),
    ("绝世奇珍", 1, 5000, 12000),
]


def parse_grades(lines) -> list[tuple[str, int, int, int]]:
    """配置里每行写 等级,权重,最低估价,最高估价；写错的行跳过，全错就用内置表"""
    out = []
    for line in lines or []:
        parts = [x.strip() for x in str(line).replace("，", ",").split(",")]
        if len(parts) != 4:
            continue
        try:
            name, w, lo, hi = parts[0], int(parts[1]), int(parts[2]), int(parts[3])
        except ValueError:
            continue
        if name and w > 0 and 0 < lo <= hi:
            out.append((name, w, lo, hi))
    return out or GRADES
from .items import ITEMS  # noqa: E402

CATEGORIES = list(ITEMS.keys())


# 上面的估价是按淘一次 200 金币设计的；淘宝价改了，估价按同样的倍数放大缩小
BASE_TB_COST = 200


def roll_grade(scale: float = 1.0, grades=None) -> tuple[str, int]:
    grades = grades or GRADES
    names = [g[0] for g in grades]
    weights = [g[1] for g in grades]
    grade = random.choices(names, weights, k=1)[0]
    lo, hi = next((g[2], g[3]) for g in grades if g[0] == grade)
    value = random.randint(lo, hi) * max(0.01, scale)
    # 取个整，看着像估价
    step = 5 if value < 100 else 10 if value < 1000 else 50
    return grade, int(max(step, round(value / step) * step))


STYLE = (
    "你是辛金，精致挑剔、嘴毒心软的贵公子，现在是拍卖行主人。"
    "平时自称“我”；只有在高傲、炫耀或者嫌弃人的时候才偶尔自称“本公子”，"
    "大部分回复都用“我”，一条回复里本公子最多出现一次。"
    "说话简短、刻薄、好笑，不要长篇大论，不要写低俗下流的内容，不要真实@任何人。"
    "你的回复都会引用对方那条消息，大家一看就知道你在回谁，所以开头不要再叫对方的名字，直接说事。"
    "群友和十天干的性别你不一定清楚，提到人的时候用ta，不要用他或她，更不要用它。"
    # 下面两个转义是直角引号和间隔点，源码里不直接写这两个符号
    "不要使用\u300c\u300d和\u00b7这几个符号。群友的名字要用【】括起来，比如【小明】；除此之外别动不动给东西套【】。"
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

def review_prompt(sender: str, item: str, quoted: bool, has_image: bool = False) -> str:
    if has_image:
        words = f"，配的文字是“{item}”" if item else ""
        source = (f"这是群友从群聊里引用的一条带图片的消息{words}。图片已经附上，"
                  "看图判断：把图里的东西、或者这张图本身当成拍品，拍品名要让人一听就知道是哪张图。")
        item = item or "一张图片"
    elif quoted:
        source = "这是群友从群聊里引用的一句话，把这句话本身、或者话里提到的东西当成拍品。"
    else:
        source = "这是群友自己报上来的拍品。"
    return f"""群友【{sender}】想把下面这件东西交给你的拍卖行拍卖：“{item}”
{source}
判断收不收，下面三种拒收：
1. 内容露骨下流（黄色废料）。
2. 危险的脏生意：人体器官、尸体、毒品、违禁药品、偷来抢来的赃物。你是体面的贵公子，不沾这种生意，拒绝时可以嫌弃地划清界限。
   刀枪炮弹这类兵器可以收，AK47、阿姆斯特朗回旋加速喷气式阿姆斯特朗炮这种都照拍。
   把群友、十天干的谁谁谁拿来卖是群里开玩笑，照收，可以顺便损一下被卖的人。
3. 完全不知所云、根本没法当成一件"东西"来拍的。
其余的哪怕离谱、无聊、没用，都照收；没有废品，只有放错了地方的资源。
收：整理成一个简短的拍品名（不超过20字，可以带调侃，比如一句问候可以叫"一句无聊的问候"），再用你的口吻写一句收货点评（不超过40字）。
拒收：用你的口吻写一句拒绝的话（不超过40字）。
只输出 JSON，不要别的：{{"accept": true, "name": "拍品名", "comment": "一句话"}}"""


def official_item_prompt(origin: str) -> str:
    return f"""你的拍卖行要拍一件官方藏品，原主人是{origin}（十天干之一）。
编一件和原主人沾点边、荒诞好笑的物品，名字不超过20字；再用你的口吻写一句介绍（不超过40字），可以顺便损一下原主人。
只输出 JSON：{{"name": "物品名", "comment": "一句介绍"}}"""


# 所有拍品的起拍价都是辛辛定的（官方拍品、群友送拍、藏品送拍都一样），
# 所以锐评时不把起拍价告诉模型，也不许ta评价起拍价，免得自己嫌自己
PRICE_RULE = "起拍价都是你亲自定的，你对自己的定价很满意，不要评价起拍价高了低了、贵了便宜了，也不要提起拍价。"


def remark_prompt(item: str, winner: str, price: int, start: int, bids: int, seller: str) -> str:
    return f"""拍品“{item}”刚刚落槌：卖家是【{seller}】，一共 {bids} 次出价，最后由【{winner}】以 {price} 金币拍得。
用你的口吻锐评这笔成交：东西值不值这个成交价、买家是捡漏还是冤大头、抢得热不热闹。{PRICE_RULE}2到3句，不超过80字。只输出锐评本身。"""


def unsold_prompt(item: str, seller: str, start: int, official: bool) -> str:
    if official:
        head = f"拍品“{item}”刚刚流拍了：这是你拍卖行自己的官方藏品，五分钟里一个出价都没有。"
        angle = "可以损没人出价的群友、嫌他们没眼光没钱，或者说这件东西你本来就舍不得卖、正好留着自己玩。"
    else:
        head = f"拍品“{item}”刚刚流拍了：卖家是【{seller}】，五分钟里一个出价都没有。"
        angle = "可以损这件东西、损没人出价的群友、或者安慰（嘲讽）卖家。"
    return f"""{head}
用你的口吻说一句流拍的话。{PRICE_RULE}{angle}每次换个角度，别老说眼光不必人人都懂这一类话。1到2句，不超过50字。只输出这句话本身。"""


def treasure_prompt(category: str, grade: str, value: int, seed: str = "") -> str:
    hint = f"\n可以从“{seed}”这件东西发散（也可以完全不用）。" if seed else ""
    return f"""编一件"{category}"类的宝物，要让人看外表猜不出真假。{hint}
它的真实等级是{grade}，真实价值约 {value} 金币，真实身份必须和这个等级、价值相符。
只输出 JSON：{{"name": "外表上的叫法（不超过15字）", "look": "外观描述，看不出真假（不超过40字）", "truth": "真实身份，一句话（不超过40字）"}}"""


def appraise_prompt(owner: str, name: str, look: str, truth: str, grade: str, value: int) -> str:
    return f"""群友【{owner}】拿来一件宝物让你鉴定。
外表：{name}，{look}
真实身份：{truth}
等级：{grade}，估价 {value} 金币。
用你的口吻揭晓鉴定结果并锐评，要说出真实身份和估价 {value} 金币。2到4句，不超过100字。只输出鉴定的话本身。"""


def qiu_prompt(sender: str, plea: str, give: int) -> str:
    said = f"ta说：“{plea}”" if plea else "ta什么也没说，就眼巴巴看着你。"
    if give > 0:
        how = f"你决定给ta {give} 金币：嘴上嫌弃、手却很诚实地扔给ta。"
    else:
        how = "你决定一个金币都不给，毒舌地拒绝ta。"
    return f"""群友【{sender}】来求你施舍点金币。{said}
{how}
针对ta说的话回应，提到对方时用ta不用他她，2句以内，不超过60字。不要在回复里写具体金额。只输出你说的话。"""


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
T_REJECT_DANGER = "这种脏生意我不沾，拿远点，别脏了我的拍卖行。"
# 不管配置怎么写都直接拒收的危险词（配置里的违禁词另算）
DANGER_KEYWORDS = ["器官", "尸体", "毒品", "冰毒", "海洛因", "大麻", "摇头丸"]
T_OFFICIAL = [
    "此物原属{origin}，经癸水之手流入本行。我不问来路。",
    "{origin}的旧物，品相一般，故事倒是不少。",
    "从{origin}那里来的。ta大概还没发现丢了。",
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


# ========= 冠名 / 红包口令审核 =========

def guanming_prompt(sender: str, content: str) -> str:
    return f"""群友【{sender}】花钱买了你一天的冠名，想让你在本群说的每句话后面都挂上这句小尾巴：“{content}”
判断让不让挂。好笑的、卖萌的、让你喵喵叫、让你叫谁主人、自损形象的，都可以，愿赌服输。
下面这些不行：露骨下流的；辱骂攻击某个具体的人、拿人身外貌或身份开刀的；政治敏感的；违法乱纪的；广告引流、链接、联系方式。
只输出 JSON：{{"accept": true, "comment": "用你的口吻说一句，不超过40字"}}"""


def password_prompt(sender: str, password: str) -> str:
    return f"""群友【{sender}】要在群里发一个口令红包，大家得一字不差地发出这句口令才能抢：“{password}”
判断这句口令能不能用。好笑的、羞耻的、夸你的、损人但无恶意的都行。
露骨下流的、辱骂攻击具体某人的、政治敏感的、违法乱纪的不行。
只输出 JSON：{{"accept": true, "comment": "用你的口吻说一句，不超过40字"}}"""


T_GM_NOFEE = "审核要动脑子的，你话费不够，我没法替你过目。这次不收你钱。"
T_GM_DONE = [
    "成交。接下来一天，我说的每句话都替你挂着它。真是丢人。",
    "行，钱我收了，脸我也豁出去了。",
    "我堂堂辛家公子，居然要挂这种东西……算你有钱。",
]

# ========= 押宝 =========

SLOT_SYMBOLS = list("甲乙丙丁戊己庚辛壬癸")

T_BI_WIN = ["你运气好，别得意。", "算你赢，下次可没这么便宜。", "哼，骰子偏心你。"]
T_BI_LOSE = ["承让了。", "钱我收下了，多谢惠顾。", "就这点手气，还想跟我比？"]
T_BI_TIE = ["平局算我赢，规矩就是规矩。", "一样大？那归我。"]
T_SLOT_NONE = ["一个都对不上，这钱我就笑纳了。", "空的。再来？", "手气这么差，回去洗洗手吧。"]
T_SLOT_TWO = ["两个一样，小赚一笔，别声张。", "凑了一对，勉强算你赢。"]
T_SLOT_THREE = ["三个一样！今天算你走运。", "……居然连上了，拿去吧。"]
T_SLOT_JACKPOT = "三个辛！本公子的脸面都押在这台机器上了，奖池全归你。"

# ========= 红包 =========

T_HB_BEST = ["手气最佳，今天出门记得买彩票。", "抢得最多，脸皮也最厚。"]
T_HB_WORST = ["手气最惨，这点钱还不够买根冰棍。", "垫底了，下次手速快点。"]


# ========= 巡视藏宝阁 =========

# (档位, 权重, 最低倍数, 最高倍数)：先抽中一件，再抽开价档位
XS_TIERS = [
    ("惊艳", 15, 2.0, 5.0),
    ("正常", 45, 0.8, 1.2),
    ("苍蝇腿", 40, 0.05, 0.25),
]
XS_TIER_HINT = {
    "惊艳": "你一眼就看上了，开出远高于估价的惊艳价格，语气里藏不住喜欢，但嘴上还要端着。",
    "正常": "你觉得还行，按差不多的价格收，语气平淡，挑点小毛病。",
    "苍蝇腿": "你很嫌弃，只肯给一点点小钱打发，语气刻薄，但苍蝇腿也是肉，劝对方别嫌少。",
}


def xunshi_prompt(owner: str, name: str, look: str, truth: str, grade: str, value: int, tier: str, price: int) -> str:
    detail = "，".join(x for x in (look, truth, grade) if x)
    return f"""你在巡视群友【{owner}】的藏宝阁，看上了一件东西：“{name}”{('（' + detail + '）') if detail else ''}，估价 {value} 金币。
你打算出 {price} 金币收走它。{XS_TIER_HINT[tier]}
针对这件东西本身说一两句开价的话，不超过60字。不要写具体金额，金额系统会另外写。只输出你说的话。"""


T_XS_EMPTY = "藏宝阁空空如也，你让我巡视什么？先去淘点东西回来。"
T_XS_NOTHING = [
    "转了一圈，全是破烂，没一件入得了我的眼。",
    "就这些？我连手都懒得伸。",
    "看完了。下次多攒点像样的东西再叫我。",
    "一件都看不上，你的品味还得练。",
]
T_XS_LINE = {
    "惊艳": ["这件……倒是有点意思，我要了。", "眼光不错嘛，这件归我。"],
    "正常": ["这件还凑合，按行价收了。", "勉强能用，给你个公道价。"],
    "苍蝇腿": ["这玩意儿也就值几个铜板，拿着吧。", "看你可怜，随便给点。苍蝇腿也是肉。"],
}

# ========= 抢劫辛辛 =========

T_ROB_WIN = [
    "……被你得手了。今天算你狠，下次可没这么好运。",
    "你、你给我等着！本公子迟早讨回来。",
    "钱你拿走，脸我先记下了。",
]
T_ROB_LOSE = [
    "就这点力气也敢来抢我？罚款拿来。",
    "我练袖箭的时候你还在玩泥巴呢。",
    "抢劫未遂，赔钱，这是规矩。",
]
T_ROB_TIE = [
    "僵持半天谁也没占到便宜，各回各家。",
    "势均力敌？算了，今天不跟你计较。",
]
