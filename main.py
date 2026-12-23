import asyncio
import json
import math
import random
import re
import time

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Plain, Reply
from astrbot.api.star import Context, Star, register

from .core import schedule as S
from .core import texts as T
from .core.items import ALL_ITEMS, ITEMS
from .core.llm import XinLLM, clip
from .core.menus import help_text, shop_text
from .core.store import Store, today

# /auc001 500（编号和 auc 连写）走这条；/auc 001 500 走 auc 指令本身
BID_RE = re.compile(r"^\s*[/_]?\s*auc(\d+)\s+(\d+)\s*$", re.I)
ARG_BID_RE = re.compile(r"^(\d+)\s+(\d+)$")
# 想出价但价格没写成整数：auc001 9.9、auc001 五百、auc 001 500元
BAD_BID_RE = re.compile(r"^\s*[/_]?\s*auc\s*(\d+)\s+(\S+)\s*$", re.I)
_NUM = "\\d零一二两三四五六七八九十百千万壹贰叁肆伍陆柒捌玖拾佰仟"
PRICE_LIKE = re.compile(rf"^(?=.*[{_NUM}])[{_NUM}.元块角毛钱金币]+$")
TAIL_SEP = "————"  # 冠名小尾巴前面那条杠
PRIVATE_TIP = "拍卖行只在群里营业。私聊可以用 {p}cang 看藏宝阁、{p}qian 看金币，还能用 {p}bi {p}slot 押宝。"


@register(
    "astrbot_plugin_xin_auction",
    "菌菌",
    "辛辛拍卖行：拍卖、淘宝、鉴定、求老辛施舍、商店冠名、口令红包、押宝",
    "6.14",
    "https://github.com/ff302dq-cyber/XinAuction",
)
class XinAuctionPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.store = Store(start_coins=self._int("start_coins", 5000))
        self.llm = XinLLM(context, self.config.get)
        self._tasks: dict[int, asyncio.Task] = {}
        self._bid_events: dict[int, AstrMessageEvent] = {}  # 最高出价那条消息，落槌锐评记给他
        self._open_events: dict[int, AstrMessageEvent] = {}  # 开拍那条消息，流拍文案记给他
        self._official_cd: dict[str, float] = {}
        self._hb_tasks: dict[int, asyncio.Task] = {}
        self._offers: dict[str, dict] = {}  # 巡视时辛辛的开价，等群友回 _mai
        self._resumed = False
        self._sched_task = None
        self._bot = None  # 最近一次见到的协议端，落槌这类主动消息折叠时要用
        self._self_id = "0"

    # ========= 小工具 =========

    def _int(self, key: str, default: int) -> int:
        try:
            return int(self.config.get(key, default))
        except (TypeError, ValueError):
            return default

    def _float(self, key: str, default: float) -> float:
        try:
            return float(self.config.get(key, default))
        except (TypeError, ValueError):
            return default

    def _list(self, key: str) -> list[str]:
        return [str(x).strip() for x in (self.config.get(key, []) or []) if str(x).strip()]

    def _official_pool(self) -> list[str]:
        """配置里的官方物品库 + 内置物品库，合在一起抽"""
        # 配置里存过的老物品名如果带直角引号，换成双引号再用
        pool = list(dict.fromkeys(
            x.replace("\u300c", "“").replace("\u300d", "”") for x in self._list("official_pool")
        ))
        if self.config.get("use_builtin_items", True):
            pool += [x for x in ALL_ITEMS if x not in pool]
        return pool or ["一件说不清来历的东西"]

    @staticmethod
    def _hit(text: str, words) -> bool:
        """关键词命中：先去掉空格和标点再比，防“胸 罩”“胸.罩”这种隔开写的"""
        flat = re.sub(r"[\s\W_]+", "", str(text or "")).lower()
        return any(k and re.sub(r"[\s\W_]+", "", str(k)).lower() in flat for k in words)

    def _is_bot(self, event) -> bool:
        """配置里登记过的其他 bot：别的都能玩，只有押宝不让碰"""
        uid = str(event.get_sender_id() or "")
        return bool(uid) and uid in set(self._list("bot_uids"))

    @staticmethod
    def _no(aid: int) -> str:
        """拍品编号永远三位数：001 到 999 循环使用，同一时间在拍的不会撞号"""
        return f"{(int(aid) - 1) % 999 + 1:03d}"

    def _bad_bid_tip(self, no: str) -> str:
        return f"金币只有整数，出价写成 {self._p()}auc{int(no) % 1000:03d} 500 这样，价格只写纯数字，不带小数点和单位。"

    def _p(self) -> str:
        """提示语里写的指令前缀，跟辛辛的唤醒词保持一致"""
        return str(self.config.get("cmd_prefix", "_") or "")

    @staticmethod
    def _msg_id(event) -> str:
        """这条消息的 id；被合并插件合过的消息取最后一条原消息"""
        mid = str(getattr(event.message_obj, "message_id", "") or "").strip()
        if not mid:
            try:
                ids = event.get_extra("combined_message_ids") or []
                mid = str(ids[-1]) if ids else ""
            except Exception:
                mid = ""
        return mid

    def _r(self, event, text: str):
        """辛辛的所有回复都引用触发的那条消息，免得不知道在回谁"""
        self._bot = getattr(event, "bot", None) or getattr(self, "_bot", None)
        try:
            self._self_id = str(event.get_self_id() or self._self_id)
        except Exception:
            pass
        mid = self._msg_id(event)
        if mid:
            return event.chain_result([Reply(id=mid), Plain(text=text)])
        return event.plain_result(text)

    async def _f(self, event, text: str):
        """失败、报错、没钱、冷却这类提示：群里玩的人发到小窗，免得刷屏。
        私聊里、开关关掉、或者是别的小天干触发的，照旧原地回复。
        用法：yield await self._f(event, 提示语)"""
        gid = str(event.get_group_id() or "")
        if not gid or not self.config.get("fail_to_private", True) or self._is_bot(event):
            return self._r(event, text)
        event.stop_event()
        uid = str(event.get_sender_id() or "")
        said = clip(str(event.message_str or "").strip(), 30)
        msg = f"【拍卖行提示】你在群里发的“{said}”\n{text}" if said else f"【拍卖行提示】{text}"
        # 先按好友私聊发（和 bill 发私信一样，不带群号）；发不出去再带上群号走临时会话。
        # 带群号的话有的协议端会硬走临时会话，好友反而收不到，所以不能一上来就带
        ways = [{}] + ([{"group_id": int(gid)}] if gid.isdigit() else [])
        for extra in ways:
            try:
                ret = await event.bot.call_action("send_private_msg", user_id=int(uid), message=msg, **extra)
                if isinstance(ret, dict) and (ret.get("status") == "failed" or ret.get("retcode") not in (None, 0)):
                    raise RuntimeError(str(ret))
                return None
            except Exception as e:
                way = "临时会话" if extra else "好友私聊"
                logger.warning(f"[拍卖行] 小窗用{way}发给 {uid} 失败: {e}")
        if self.config.get("fail_private_fallback", False):
            return self._r(event, text)
        return None

    async def _pm_uid(self, uid: str, gid: str, text: str) -> bool:
        """没有触发消息时（比如流拍）私聊某人：先走好友私聊，再带群号走临时会话"""
        bot = getattr(self, "_bot", None)
        if bot is None or not str(uid).isdigit():
            return False
        ways = [{}] + ([{"group_id": int(gid)}] if str(gid).isdigit() else [])
        for extra in ways:
            try:
                ret = await bot.call_action("send_private_msg", user_id=int(uid), message=text, **extra)
                if isinstance(ret, dict) and (ret.get("status") == "failed" or ret.get("retcode") not in (None, 0)):
                    raise RuntimeError(str(ret))
                return True
            except Exception as e:
                way = "临时会话" if extra else "好友私聊"
                logger.warning(f"[拍卖行] 小窗用{way}发给 {uid} 失败: {e}")
        return False

    async def _pm(self, event, text: str) -> bool:
        """成功的结果发小窗：先走好友私聊，再带群号走临时会话。发成功返回 True，发不出去由调用方退回群里"""
        gid = str(event.get_group_id() or "")
        uid = str(event.get_sender_id() or "")
        ways = [{}] + ([{"group_id": int(gid)}] if gid.isdigit() else [])
        for extra in ways:
            try:
                ret = await event.bot.call_action("send_private_msg", user_id=int(uid), message=text, **extra)
                if isinstance(ret, dict) and (ret.get("status") == "failed" or ret.get("retcode") not in (None, 0)):
                    raise RuntimeError(str(ret))
                return True
            except Exception as e:
                way = "临时会话" if extra else "好友私聊"
                logger.warning(f"[拍卖行] 小窗用{way}发给 {uid} 失败: {e}")
        return False

    @staticmethod
    def _name(event: AstrMessageEvent) -> str:
        try:
            return str(event.get_sender_name() or "").strip() or str(event.get_sender_id())
        except Exception:
            return str(event.get_sender_id())

    @staticmethod
    def _args(event: AstrMessageEvent, cmd: str) -> str:
        text = str(event.message_str or "").strip().lstrip("/_").strip()
        if text.lower().startswith(cmd):
            text = text[len(cmd):]
        return text.strip()

    @staticmethod
    def _round(n: int, step: int = 10) -> int:
        return max(step, int(round(n / step)) * step)

    async def _say(self, umo: str, text: str, reply_to: str = "", gid: str = "", head: str = ""):
        limit = self._int("fold_min_chars", 40)
        if gid and head and limit > 0 and len(text) > limit and getattr(self, "_bot", None) is not None:
            if await self._forward(self._bot, self._self_id, gid, "", head, [text], self._tail(gid)):
                return
        tail = self._tail(gid) if gid else ""
        if tail:
            text += f"\n{TAIL_SEP}\n{tail}"
        chain = ([Reply(id=reply_to)] if reply_to else []) + [Plain(text=text)]
        try:
            await self.context.send_message(umo, MessageChain(chain))
        except Exception as e:
            logger.warning(f"[拍卖行] 发消息失败: {e}")

    LABELS = {
        "auc": "送拍结果", "aucr": "官方开拍", "tb": "淘宝结果", "jd": "鉴定结果", "sell": "回收结果",
        "qian": "金币余额", "cang": "藏宝阁", "rich": "富豪榜", "remit": "转账结果", "give": "发钱结果",
        "jiuji": "救济结果", "qiu": "求求老辛", "xinhelp": "指令帮助", "shop": "商店", "gm": "冠名结果",
        "hb": "红包", "bi": "押宝结果", "slot": "押宝结果", "xs": "巡视结果", "mai": "成交结果", "rob": "抢劫结果", "tai": "抬价结果",
    }

    def _label(self, event) -> str:
        """按触发的指令猜这条回复是什么类型，用在折叠消息第一行"""
        raw = str(event.message_str or "").strip()
        if BID_RE.match(raw):
            return "出价结果"
        t = raw.lstrip("/_").strip()
        if t.startswith("求求老辛"):
            return "求求老辛"
        m = re.match(r"[A-Za-z]+", t)
        cmd = m.group(0).lower() if m else ""
        if cmd == "auc" and ARG_BID_RE.match(t[3:].strip()):
            return "出价结果"
        return self.LABELS.get(cmd, "拍卖行")

    @staticmethod
    def _card(event) -> str:
        """优先用群名片，没有再用昵称"""
        try:
            raw = getattr(event.message_obj, "raw_message", None)
            sender = raw.get("sender", {}) if isinstance(raw, dict) else getattr(raw, "sender", {}) or {}
            card = (sender.get("card") if isinstance(sender, dict) else getattr(sender, "card", "")) or ""
            if str(card).strip():
                return str(card).strip()
        except Exception:
            pass
        try:
            return str(event.get_sender_name() or "").strip() or str(event.get_sender_id())
        except Exception:
            return str(event.get_sender_id())

    def _head(self, label: str, who: str) -> str:
        return f"{label}-【{who}】" if who else label

    async def _forward(self, bot, self_id: str, gid: str, uid: str, head: str, texts: list[str],
                       tail: str = "") -> bool:
        """发一条合并转发，发成功返回 True。
        卡片标题写 类型-【群名片】，标题下面露出正文开头两行，点开才是全文。
        协议端不认自定义卡片的话，退回普通合并转发，这时把 类型-【群名片】 塞进正文第一行"""
        if bot is None:
            return False
        import astrbot.api.message_components as Comp

        texts = [str(t) for t in texts if str(t).strip()]
        if not texts:
            return False
        name = str(self.config.get("fold_node_name", "辛") or "辛")
        # 卡片上露两行：正文第一句，再加一条【】结算行（输赢、到账这种），没有就用第二句。
        # 第一行要是 辛辛拍卖行-富豪榜 这种跟标题重复的，就跳过
        label = head.split("-【")[0]
        lines = [ln.strip() for ln in "\n".join(texts).split("\n") if ln.strip()]
        if len(lines) > 1 and label and label in lines[0]:
            lines = lines[1:]
        preview = lines[:1]
        rest = lines[1:]
        sys_line = next((ln for ln in rest if ln.startswith("【") and re.search(r"\d", ln)), None)
        if sys_line or rest:
            preview.append(sys_line or rest[0])
        news = [{"text": clip(ln, 40)} for ln in preview] or [{"text": head}]

        async def build(body: list[str]) -> dict:
            body = list(body)
            if tail:
                body[-1] = f"{body[-1]}\n{TAIL_SEP}\n{tail}"
            nodes = [Comp.Node(uin=str(self_id or "0"), name=name, content=[Comp.Plain(text=t)]) for t in body]
            payload = await Comp.Nodes(nodes=nodes).to_dict()
            if gid:
                payload["group_id"] = gid
            else:
                payload["user_id"] = uid
            return payload

        action = "send_group_forward_msg" if gid else "send_private_forward_msg"
        api = getattr(bot, "api", bot)
        tries = [
            (texts, {"source": head, "news": news, "prompt": head}),
            ([f"{head}\n{texts[0]}"] + texts[1:], {}),
        ]
        for body, extra in tries:
            try:
                result = await api.call_action(action, **(await build(body)), **extra)
                if isinstance(result, dict) and result.get("retcode") not in (None, 0, "0"):
                    raise RuntimeError(str(result))
                return True
            except Exception as e:
                logger.warning(f"[拍卖行] 合并转发失败{'（带卡片样式）' if extra else ''}: {e}")
        return False

    async def _fold(self, event, texts: list[str], label: str = "", who: str = ""):
        """长内容用合并转发折叠起来，一段一个节点；发不出去就退回普通消息。
        who 传 "-" 表示标题只写类型、不带名字"""
        self._bot = event.bot
        gid = str(event.get_group_id() or "")
        who = "" if who == "-" else (who or self._card(event))
        head = self._head(label or self._label(event), who)
        tail = self._tail(gid) if gid else ""
        ok = await self._forward(event.bot, str(event.get_self_id() or "0"), gid,
                                 str(event.get_sender_id()), head, texts, tail)
        if ok:
            return None
        return self._r(event, "\n\n".join(t for t in texts if str(t).strip()))

    async def _s(self, event, text: str, label: str = "", who: str = ""):
        """成功类的回复：群里超过设定字数就折叠成合并转发，短的照旧引用回复。
        用法：yield await self._s(event, 文字)"""
        self._bot = event.bot
        gid = str(event.get_group_id() or "")
        limit = self._int("fold_min_chars", 40)
        if not gid or limit <= 0 or len(text) <= limit:
            return self._r(event, text)
        return await self._fold(event, [text], label, who)

    async def _say_a(self, a, text: str, reply_to: str = "", head: str = ""):
        """拍卖、红包这类有群号的公告：顺带挂上本群的冠名小尾巴，太长就折叠"""
        await self._say(a["umo"], text, reply_to, gid=str(a["group_id"]), head=head)

    async def _react(self, event, emoji_id: str):
        try:
            mid = getattr(event.message_obj, "message_id", None)
            if mid:
                await event.bot.call_action(
                    "set_msg_emoji_like", message_id=mid, emoji_id=emoji_id, set=True
                )
        except Exception:
            pass

    def _ensure_resumed(self):
        """bot 重启后，把没拍完的拍卖接着计时"""
        if self._resumed:
            return
        self._resumed = True
        try:
            self._sched_task = asyncio.get_running_loop().create_task(self._sched_loop())
        except RuntimeError:
            pass
        for a in self.store.active_auctions():
            self._schedule(int(a["id"]))
        for h in self.store.active_hongbao():
            self._schedule_hb(int(h["id"]))

    async def initialize(self):
        self._ensure_resumed()

    async def terminate(self):
        if self._sched_task:
            self._sched_task.cancel()
        for task in list(self._tasks.values()) + list(self._hb_tasks.values()):
            task.cancel()
        self._tasks.clear()
        self._hb_tasks.clear()
        self.store.close()

    # ========= 营业时间 =========

    CMDS = {"auc", "aucr", "tb", "jd", "sell", "qian", "cang", "rich", "give", "remit", "jiuji", "qiu",
            "xinhelp", "shop", "gm", "hb", "bi", "slot", "xs", "mai", "rob", "tai"}

    def _rules(self):
        return S.parse(self._list("schedule_rules"))

    def _want_open(self) -> bool:
        """按时间表现在该不该开门。没开时间表、或者规则一条都没写对，就一直开着"""
        if not self.config.get("schedule_on", True):
            return True
        rules = self._rules()
        return not rules or S.is_open(rules)

    def _paused(self) -> bool:
        """打烊中：时间表说关门，或者已经关门了但开门的收尾（顺延到期时间）还没做完"""
        return not self._want_open() or self.store.kv_get("sched_state", "open") == "closed"

    def _sched_fmt(self, text: str) -> str:
        rules = self._rules()
        return text.replace("{next}", S.fmt(S.next_open(rules))).replace("{close}", S.fmt(S.next_close(rules)))

    def _groups(self) -> dict:
        try:
            groups = json.loads(self.store.kv_get("sched_groups", "{}") or "{}")
        except ValueError:
            groups = {}
        return groups if isinstance(groups, dict) else {}

    def _remember_group(self, event) -> None:
        gid = str(event.get_group_id() or "")
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if not gid or not umo:
            return
        groups = self._groups()
        if groups.get(gid) != umo:
            groups[gid] = umo
            self.store.kv_set("sched_groups", json.dumps(groups, ensure_ascii=False))

    async def _notice_all(self, text: str) -> None:
        groups = self._groups()
        for a in self.store.active_auctions():
            groups.setdefault(str(a["group_id"]), a["umo"])
        for gid, umo in groups.items():
            try:
                await self.context.send_message(umo, MessageChain([Plain(text=text)]))
            except Exception as e:
                logger.warning(f"[拍卖行] 开关门播报发到 {gid} 失败: {e}")

    async def _sched_check(self) -> None:
        """时间表一变就切换：关门时记下几点关的；开门时把闭市那段时间补给在拍的东西"""
        want = self._want_open()
        state = self.store.kv_get("sched_state", "open")
        if not want and state != "closed":
            self.store.kv_set("sched_state", "closed")
            self.store.kv_set("sched_closed_at", time.time())
            await self._notice_all(self._sched_fmt(str(self.config.get(
                "schedule_close_notice", "") or "辛辛拍卖行打烊了，在拍的东西全部暂停计时。下次开张：{next}")))
            try:
                tax = self._wealth_tax()
            except Exception as e:
                tax = ""
                logger.warning(f"[拍卖行] 富豪税结算出错: {e}")
            if tax:
                await self._notice_all(tax)
        elif want and state != "closed":
            await self._sched_warn()
        elif want and state == "closed":
            since = float(self.store.kv_get("sched_closed_at", "0") or 0)
            delta = time.time() - since if since > 0 else 0
            self.store.shift_deadlines(delta, since)
            for o in self._offers.values():
                o["expire"] = float(o.get("expire", 0)) + delta
            self.store.kv_set("sched_state", "open")
            await self._notice_all(self._sched_fmt(str(self.config.get(
                "schedule_open_notice", "") or "开拍卖了！辛辛拍卖行开门营业，营业到 {close}。")))

    def _wealth_tax(self) -> str:
        """打烊结算富豪税：富豪榜前几名按金币比例上交，平分给身家不到某条线的人。返回播报文字，没收就返回空"""
        if not self.config.get("tax_on", True):
            return ""
        pct, top = self._float("tax_pct", 10), self._int("tax_top_n", 10)
        line = self._int("tax_poor_line", 5000)
        if pct <= 0 or top <= 0:
            return ""
        bots = set(self._list("bot_uids"))
        poor = [r for r in self.store.poor_wallets(line) if str(r["uid"]) not in bots]
        if not poor:
            return ""
        plan = []  # 先算好谁交多少，够分了再真扣
        for r in self.store.rich_list(top):
            uid, coins = str(r["uid"]), int(r["coins"])
            if uid in bots or coins < line:
                continue
            t = int(coins * pct / 100)
            if t > 0:
                plan.append((uid, r["name"], t))
        total = sum(t for _, _, t in plan)
        each = total // len(poor)
        if each <= 0:
            return ""
        for uid, _, t in plan:
            self.store.add_coins(uid, -t)
        for r in poor:
            self.store.add_coins(str(r["uid"]), each)
        payers = [(n, t) for _, n, t in plan]
        return T.tax_notice(pct, top, total, len(poor), each, line, payers)

    async def _sched_loop(self):
        while True:
            try:
                await self._sched_check()
                await asyncio.sleep(20)
            except asyncio.CancelledError:
                return
            except Exception as e:
                logger.warning(f"[拍卖行] 营业时间检查出错: {e}")
                await asyncio.sleep(30)

    async def _sched_warn(self) -> None:
        """闭市前几分钟在群里提醒一次，每次关门只提醒一回"""
        mins = self._float("schedule_warn_minutes", 5)
        if not self.config.get("schedule_on", True) or mins <= 0:
            return
        close = S.next_close(self._rules())
        if close is None:
            return
        left = close.timestamp() - S.now().timestamp()
        mark = str(int(close.timestamp()))
        if 0 < left <= mins * 60 and self.store.kv_get("sched_warned", "") != mark:
            self.store.kv_set("sched_warned", mark)
            text = str(self.config.get("schedule_warn_notice", "") or "辛辛拍卖行还有 {mins} 分钟打烊，{close} 关门，在拍的东西会暂停计时。下次开张：{next}")
            await self._notice_all(self._sched_fmt(text.replace("{mins}", f"{max(1, round(left / 60))}")))

    @filter.event_message_type(filter.EventMessageType.ALL, priority=100100)
    async def on_closed(self, event: AstrMessageEvent):
        """打烊期间辛辛的指令一律不接（出价也算），只回下次开张时间"""
        if not getattr(event, "is_at_or_wake_command", True) and not BID_RE.match(str(event.message_str or "")):
            return
        t = str(event.message_str or "").strip().lstrip("/_" + self._p()).strip()
        m = re.match(r"[A-Za-z]+", t)
        if not m or m.group(0).lower() not in self.CMDS:
            return
        self._remember_group(event)
        await self._sched_check()  # 刚到点还没来得及切换的话，当场切过去
        if not self._paused() or m.group(0).lower() == "cang":  # 闭市也能查阅
            return
        event.stop_event()
        try:
            event.should_call_llm(False)
        except Exception:
            pass
        yield self._r(event, self._sched_fmt(str(self.config.get(
            "schedule_closed_reply", "") or "拍卖行打烊中，下次开张：{next}")))

    # ========= 拍卖计时 =========

    def _schedule(self, aid: int):
        if aid in self._tasks and not self._tasks[aid].done():
            return
        self._tasks[aid] = asyncio.create_task(self._run_auction(aid))

    async def _run_auction(self, aid: int):
        try:
            while True:
                if self._paused():
                    await asyncio.sleep(20)  # 打烊中计时冻结，开门后到期时间会顺延
                    continue
                a = self.store.auction(aid)
                if a is None or a["status"] != "active":
                    return
                left = float(a["end_ts"]) - time.time()
                if left <= 0:
                    await self._settle(aid)
                    return
                if left > 60:
                    await asyncio.sleep(min(left - 60, 60))
                    continue
                if not a["warned"]:
                    self.store.update_auction(aid, warned=1)
                    if a["top_uid"]:
                        await self._say_a(a, f"{self._no(aid)} 号“{a['name']}”还剩 1 分钟，当前 {a['price']} 金币（{a['top_name']}）。",
                                        a["top_msg_id"] or a["open_msg_id"], head=self._head("拍卖提醒", a["top_name"]))
                    else:
                        await self._say_a(a, f"{self._no(aid)} 号“{a['name']}”还剩 1 分钟，还没人出价。起拍 {a['start_price']} 金币。",
                                        a["open_msg_id"], head=self._head("拍卖提醒", a["seller_name"] or "辛辛拍卖行"))
                await asyncio.sleep(max(0.5, left))
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"[拍卖行] 拍卖 {aid} 计时出错: {e}", exc_info=True)

    async def _settle(self, aid: int):
        a = self.store.auction(aid)
        if a is None or a["status"] != "active":
            return
        no = self._no(aid)
        if not a["top_uid"]:
            self.store.update_auction(aid, status="unsold")
            if a["item_id"]:
                self.store.update_item(a["item_id"], status="own")
            line = None
            opener = self._open_events.pop(aid, None)
            if self.config.get("unsold_with_llm", True) and opener is not None:
                line = await self.llm.text(
                    opener, "auction_unsold",
                    T.unsold_prompt(a["name"], a["seller_name"] or "辛辛拍卖行", int(a["start_price"]),
                                    a["kind"] == "official"),
                )
            if line:
                line = clip(line, 80)
            else:
                line = random.choice(T.T_UNSOLD)
                if self.config.get("unsold_with_llm", True) and opener is not None:
                    line += T.no_fee("拍品")
            text = f"{no} 号“{a['name']}”流拍。\n{line}"
            # 流拍不在群里刷屏：私聊发给送拍的人；官方拍卖发给开拍的人。小窗发不出去再退回群里
            to = str(a["seller_uid"] or "")
            if not to and opener is not None:
                to = str(opener.get_sender_id() or "")
            if to and await self._pm_uid(to, str(a["group_id"]), "【拍卖行】" + text):
                return
            await self._say_a(a, text, a["open_msg_id"], head=self._head("流拍", a["seller_name"] or "辛辛拍卖行"))
            return

        self._open_events.pop(aid, None)
        price, winner, winner_name = int(a["price"]), a["top_uid"], a["top_name"]
        self.store.update_auction(aid, status="done")
        lines = [f"落槌！{no} 号“{a['name']}”由【{winner_name}】以 {price} 金币拍得。"]
        if a["kind"] != "official" and a["seller_uid"]:
            fee = math.floor(price * self._int("commission_pct", 10) / 100)
            self.store.add_coins(a["seller_uid"], price - fee)
            lines.append(f"【卖家 {a['seller_name']} 到账 {price - fee} 金币，辛辛抽成 {fee}】")
        if a["item_id"]:
            self.store.update_item(a["item_id"], owner=winner, value=price, status="own")
        else:
            self.store.add_item(winner, a["name"], value=price, source=a["kind"])

        remark = None
        event = self._bid_events.pop(aid, None)
        if self.config.get("remark_with_llm", True) and event is not None:
            remark = await self.llm.text(
                event, "auction_remark",
                T.remark_prompt(a["name"], winner_name, price, int(a["start_price"]),
                                int(a["bids"]), a["seller_name"] or "辛辛拍卖行"),
            )
        if remark:
            lines.append(clip(remark, 160))
        else:
            tried = self.config.get("remark_with_llm", True) and event is not None
            lines.append(T.t_remark(price, int(a["start_price"])) + (T.no_fee("成交") if tried else ""))
        await self._say_a(a, "\n".join(lines), a["top_msg_id"] or a["open_msg_id"],
                          head=self._head("拍卖结果", winner_name))

    # ========= 出价 =========

    @filter.event_message_type(filter.EventMessageType.ALL, priority=100000)
    async def on_bid_message(self, event: AstrMessageEvent):
        """接住 /auc001 500 这种编号连写的出价"""
        text = str(event.message_str or "")
        m = BID_RE.match(text)
        if not m:
            bad = BAD_BID_RE.match(text)
            if bad and not text.strip().lower().lstrip("/_").startswith("auc ") and PRICE_LIKE.match(bad.group(2)):
                event.stop_event()
                yield await self._f(event, self._bad_bid_tip(bad.group(1)))
            return
        event.stop_event()
        async for r in self._bid(event, int(m.group(1)), int(m.group(2))):
            yield r

    async def _bid(self, event: AstrMessageEvent, aid: int, amount: int):
        self._ensure_resumed()
        gid = str(event.get_group_id() or "")
        if not gid:
            yield self._r(event, PRIVATE_TIP.format(p=self._p()))
            return
        code = aid
        no = f"{code:03d}" if code < 1000 else str(code)
        a = self.store.auction_by_code(gid, code) if 1 <= code <= 999 else None
        if a is None:
            a = self.store.last_by_code(gid, code) if 1 <= code <= 999 else None
            if a is not None:
                yield await self._f(event, f"{no} 号已经落槌了。")
                return
        if a is not None:
            aid = int(a["id"])
        if a is None or a["group_id"] != gid:
            yield await self._f(event, f"没睡醒吧？本群没有 {no} 号拍品。")
            return
        if a["status"] != "active":
            yield await self._f(event, f"{no} 号已经落槌了。")
            return
        uid, name = str(event.get_sender_id()), self._name(event)
        if uid == a["seller_uid"]:
            yield await self._f(event, "自己的东西自己抬价？本公子看穿你了。")
            return
        if a["bids"] == 0:
            need = int(a["start_price"])
        else:
            step = max(self._int("min_increment_abs", 10),
                       math.ceil(int(a["price"]) * self._int("min_increment_pct", 5) / 100))
            need = int(a["price"]) + step
        if amount < need:
            yield await self._f(event, f"{no} 号出价至少 {need} 金币。")
            return
        if amount > 100_000_000:
            yield await self._f(event, "这个数我都懒得数。")
            return
        self.store.wallet(uid, name)
        ok, why = self.store.place_bid(aid, uid, name, amount)
        if not ok:
            if why == "poor":
                yield await self._f(event, f"清醒点，你只有 {self.store.coins(uid)} 金币，出不起这个价。")
            else:
                yield await self._f(event, f"{no} 号已经落槌了。")
            return
        self._bid_events[aid] = event
        self.store.update_auction(aid, top_msg_id=self._msg_id(event))
        await self._react(event, "76")  # 出价成功贴个赞，不刷屏
        ext = self._int("extend_seconds", 30)
        if float(a["end_ts"]) - time.time() < ext:
            self.store.update_auction(aid, end_ts=time.time() + ext)
            yield await self._s(event, f"【{no} 号有人加价，延时 {ext} 秒】")

    # ========= 开拍 =========

    @staticmethod
    def _img_url(obj) -> str:
        """从 Image 组件或 OneBot 图片段里取一个能下载的地址"""
        if isinstance(obj, dict):
            d = obj.get("data", {}) if isinstance(obj.get("data"), dict) else {}
            cands = [d.get("url"), d.get("file")]
        else:
            cands = [getattr(obj, "url", None), getattr(obj, "file", None)]
        for c in cands:
            c = str(c or "").strip()
            if c.startswith("http") or c.startswith("base64://") or c.startswith("file://"):
                return c
        return ""

    async def _quoted(self, event: AstrMessageEvent):
        """被引用的那条消息：返回 (文字, 图片地址列表)；没引用返回 None"""
        for seg in getattr(event.message_obj, "message", None) or []:
            if type(seg).__name__ != "Reply":
                continue
            text, images = "", []
            for attr in ("message_str", "text"):
                value = str(getattr(seg, attr, "") or "").strip()
                if value:
                    text = value
                    break
            for c in getattr(seg, "chain", None) or []:
                if type(c).__name__ == "Image":
                    url = self._img_url(c)
                    if url:
                        images.append(url)
            rid = getattr(seg, "id", None)
            if rid is not None and not images:
                # Reply 里没带图，去平台把原消息捞回来看看有没有图
                try:
                    data = await event.bot.call_action("get_msg", message_id=int(rid))
                    data = data.get("data", data) if isinstance(data, dict) else {}
                    parts = data.get("message") or []
                    if isinstance(parts, list):
                        if not text:
                            text = "".join(
                                str(p.get("data", {}).get("text", "")) for p in parts
                                if isinstance(p, dict) and p.get("type") == "text"
                            ).strip()
                        for p in parts:
                            if isinstance(p, dict) and p.get("type") == "image":
                                url = self._img_url(p)
                                if url:
                                    images.append(url)
                    if not text and not images:
                        text = re.sub(r"\[CQ:[^\]]*\]", "", str(data.get("raw_message", "") or "")).strip()
                except Exception:
                    pass
            text = text.replace("[图片]", "").strip()
            return text, images[:2]
        return None

    @filter.command("auc")
    async def cmd_auc(self, event: AstrMessageEvent):
        """拍卖：_auc 物品；引用消息 + _auc；_auc 12号（藏品）；_auc 编号 出价"""
        event.stop_event()
        self._ensure_resumed()
        args = self._args(event, "auc")
        m = ARG_BID_RE.match(args)
        if m:
            async for r in self._bid(event, int(m.group(1)), int(m.group(2))):
                yield r
            return
        gid_any = str(event.get_group_id() or "")
        bad = re.match(r"^(\d{1,3})\s+(\S+)$", args)
        if bad and PRICE_LIKE.match(bad.group(2)) and gid_any and self.store.auction_by_code(gid_any, int(bad.group(1))) is not None:
            yield await self._f(event, self._bad_bid_tip(bad.group(1)))
            return
        gid = str(event.get_group_id() or "")
        if not gid:
            yield self._r(event, PRIVATE_TIP.format(p=self._p()))
            return
        uid, name = str(event.get_sender_id()), self._name(event)
        self.store.wallet(uid, name)
        if self.store.active_count(seller_uid=uid) >= self._int("max_active_per_user", 2):
            yield await self._f(event, "你手上已经有拍卖在进行了，等落槌再来。")
            return

        # 拍自己的藏品
        cm = re.fullmatch(r"#\s*(\d+)|(\d+)\s*号", args)
        if cm:
            item = self.store.item(int(cm.group(1) or cm.group(2)))
            if item is None or item["owner"] != uid or item["status"] != "own":
                yield await self._f(event, "你的藏宝阁里没有这件。")
                return
            if not item["appraised"]:
                yield await self._f(event, f"{item['id']}号还没鉴定，先 {self._p()}jd {item['id']}。")
                return
            base = max(10, int(item["value"]))
            start = self._round(random.randint(base // 2, base))
            comment = f"藏品{item['id']}号，估价 {item['value']} 金币。"
            buyer = self._quick_roll(uid)
            if buyer:
                # 藏品没有审核那一步，买家理由单独调一次模型，话费记给送拍的人
                mult, sell = None, True
                if self._quick_judge():
                    data = await self.llm.json(event, "auction_quick", T.quick_judge_prompt(
                        item["name"], name, int(item["value"]), *self._quick_range()))
                    got = self._quick_parse(data)
                    if got == "no":
                        sell = False
                    elif got:
                        buyer, mult, reason = got
                    else:  # 真判断没成：代码定买家和倍数，配预设理由
                        reason = T.t_quick(buyer) + T.no_fee("拍品")
                else:
                    text = await self.llm.text(event, "auction_quick", T.quick_prompt(item["name"], name, buyer))
                    reason = clip(text, 100) if text else T.t_quick(buyer) + T.no_fee("拍品")
                if sell:
                    async for r in self._quick_sell(event, name=item["name"], comment=comment, seller_uid=uid,
                                                    seller_name=name, start=start, buyer=buyer, reason=reason,
                                                    item_id=item["id"], mult=mult):
                        yield r
                    return
            self.store.update_item(item["id"], status="escrow")
            async for r in self._open(event, kind="collection", name=item["name"],
                                      comment=comment,
                                      seller_uid=uid, seller_name=name, item_id=item["id"],
                                      start=start):
                yield r
            return

        quoted = await self._quoted(event)
        is_quote = quoted is not None and not args
        content, images = (quoted if is_quote else (args, []))
        if not content and not images:
            yield await self._f(event, f"拍什么？发 {self._p()}auc 物品，或者引用一条消息再发 {self._p()}auc。")
            return
        if len(content) > self._int("item_max_len", 40) and not is_quote:
            yield await self._f(event, f"拍品描述太长了，{self._int('item_max_len', 40)} 个字以内。")
            return
        if self._hit(content, T.DANGER_KEYWORDS):
            yield await self._f(event, T.T_REJECT_DANGER)
            return
        if self._hit(content, T.INTIMATE_KEYWORDS):
            yield await self._f(event, T.T_REJECT_INTIMATE)
            return
        if self._hit(content, self._list("banned_keywords")):
            yield await self._f(event, T.T_REJECT_DIRTY)
            return

        item_name, comment, reason, mult = None, None, None, None
        buyer = self._quick_roll(uid)
        judge = bool(buyer) and self._quick_judge()
        if self.config.get("review_with_llm", True):
            # 快捷渠道的买家理由（真判断时连买家和倍数）跟审核一起生成，不多扣话费
            data = await self.llm.json(event, "auction_review",
                                       T.review_prompt(name, clip(content, 200), is_quote, bool(images),
                                                       quick_buyer=buyer or "",
                                                       quick_judge=self._quick_range() if judge else None),
                                       image_urls=images or None)
            if data is not None:
                if data.get("accept") is False:
                    yield await self._f(event, clip(data.get("comment"), 80) or T.T_REJECT_NONSENSE)
                    return
                item_name = clip(data.get("name"), 20).strip("“”【】") or None
                comment = clip(data.get("comment"), 60) or None
                if judge:
                    got = self._quick_parse(data)
                    if got == "no":
                        buyer = None
                    elif got:
                        buyer, mult, reason = got
                else:
                    reason = clip(data.get("buyer_reason"), 100) or None
        if not item_name:
            if is_quote:
                item_name = f"一句“{clip(content, 14)}”" if content else "一张来路不明的图片"
            else:
                item_name = clip(content, 30)
        if not comment:
            comment = random.choice(T.T_RECEIVE)
            if self.config.get("review_with_llm", True):
                comment += T.no_fee("拍品")
        start = self._round(random.randint(self._int("user_start_min", 50), self._int("user_start_max", 2000)))
        if buyer:
            if not reason:
                reason = T.t_quick(buyer) + (T.no_fee("拍品") if self.config.get("review_with_llm", True) else "")
            async for r in self._quick_sell(event, name=item_name, comment=comment, seller_uid=uid,
                                            seller_name=name, start=start, buyer=buyer, reason=reason, mult=mult):
                yield r
            return
        async for r in self._open(event, kind="quote" if is_quote else "user", name=item_name,
                                  comment=comment, seller_uid=uid, seller_name=name, start=start):
            yield r

    @filter.command("aucr")
    async def cmd_aucr(self, event: AstrMessageEvent):
        """辛辛官方拍卖"""
        event.stop_event()
        self._ensure_resumed()
        gid = str(event.get_group_id() or "")
        if not gid:
            yield self._r(event, PRIVATE_TIP.format(p=self._p()))
            return
        if self.store.active_count(group_id=gid, kind="official") >= self._int("official_max_active", 2):
            yield await self._f(event, "我的货架都摆满了，先把手上的拍完。")
            return
        uid = str(event.get_sender_id())
        cd = self._int("official_cooldown_minutes", 10) * 60
        if time.time() - self._official_cd.get(uid, 0) < cd:
            left = int(cd - (time.time() - self._official_cd[uid]))
            yield await self._f(event, f"刚开过一场，{left // 60 + 1} 分钟后再来。")
            return
        self._official_cd[uid] = time.time()
        self.store.wallet(uid, self._name(event))

        origin = random.choice(self._list("tiangan_pool") or ["神秘人"])
        name = comment = None
        tried = random.randint(1, 100) <= self._int("official_ai_probability", 30)
        if tried:
            data = await self.llm.json(event, "auction_official", T.official_item_prompt(origin))
            if data:
                name, comment = clip(data.get("name"), 20).strip("“”【】") or None, clip(data.get("comment"), 60) or None
        if not name:
            name = random.choice(self._official_pool())
            # 庚金的磨刀石这种自带主人的，原主人就跟着物品走
            owner = next((t for t in self._list("tiangan_pool") if name.startswith(t)), None)
            if owner:
                origin = owner
        if not comment:
            comment = T.official_line(origin) + (T.no_fee("拍品") if tried else "")
        start = self._round(random.randint(self._int("official_start_min", 100),
                                           self._int("official_start_max", 2000)))
        async for r in self._open(event, kind="official", name=name, comment=comment,
                                  seller_uid="", seller_name="辛辛拍卖行", origin=origin, start=start):
            yield r

    def _quick_roll(self, uid: str) -> str | None:
        """群友送拍时掷一次快捷渠道：中了返回买家（神秘买家或某位小天干），没中、或今天次数用完返回 None"""
        if random.random() * 100 >= self._float("quick_pct", 15):
            return None
        w = self.store.wallet(uid)
        used = int(w["quick_count"]) if w["quick_date"] == today() else 0
        limit = self._int("quick_daily_limit", 3)
        if limit > 0 and used >= limit:
            return None
        if random.random() * 100 < self._float("quick_mystery_pct", 30):
            return T.MYSTERY
        return random.choice(T.QUICK_BUYERS)

    def _quick_judge(self) -> bool:
        """快捷渠道这次要不要让辛辛真判断（看懂拍品再定买家和倍数）"""
        return random.random() * 100 < self._float("quick_judge_pct", 50)

    def _quick_range(self) -> tuple[float, float]:
        lo, hi = self._float("quick_mult_min", 1.2), self._float("quick_mult_max", 2.5)
        return min(lo, hi), max(lo, hi)

    def _quick_parse(self, data):
        """真判断的结果：不卖返回 "no"；读得出买家、倍数、理由返回 (买家, 倍数, 理由)；哪样读不出返回 None"""
        if not isinstance(data, dict):
            return None
        if data.get("quick_buy") is False:
            return "no"
        buyer = T.quick_buyer_name(data.get("buyer"))
        reason = clip(data.get("buyer_reason"), 100)
        try:
            mult = float(data.get("mult"))
        except (TypeError, ValueError):
            return None
        if buyer is None or not reason or mult != mult:
            return None
        lo, hi = self._quick_range()
        return buyer, max(lo, min(hi, mult)), reason

    async def _quick_sell(self, event, *, name, comment, seller_uid, seller_name, start, buyer, reason,
                          item_id=None, mult=None):
        """快捷渠道：还没开拍就被买走，钱直接打给送拍的人，照常抽成"""
        w = self.store.wallet(seller_uid)
        used = int(w["quick_count"]) if w["quick_date"] == today() else 0
        self.store.set_field(seller_uid, "quick_date", today())
        self.store.set_field(seller_uid, "quick_count", used + 1)
        if mult is None:
            mult = random.uniform(*self._quick_range())
        price = self._round(int(start * mult))
        fee = math.floor(price * self._int("commission_pct", 10) / 100)
        left = self.store.add_coins(seller_uid, price - fee)
        if item_id is not None:
            self.store.update_item(item_id, owner=f"快捷渠道：{buyer}", value=price, status="sold")
        who = "神秘买家" if buyer == T.MYSTERY else buyer
        res = await self._fold(event, [
            f"收到【{seller_name}】的拍品：“{name}”\n{comment}",
            reason,
            f"【还没开拍，{who}通过快捷渠道以 {price} 金币直接买走（起拍价 {start}）】\n"
            f"【{seller_name} 到账 {price - fee} 金币，辛辛抽成 {fee}，现在有 {left}】",
        ], "快捷成交", seller_name)
        if res is not None:
            yield res

    async def _open(self, event, *, kind, name, comment, seller_uid, seller_name, start,
                    origin="", item_id=None):
        minutes = self._int("auction_minutes", 5)
        aid = self.store.create_auction(
            group_id=str(event.get_group_id()), umo=event.unified_msg_origin, kind=kind,
            name=name, comment=comment, seller_uid=seller_uid, seller_name=seller_name,
            origin=origin, item_id=item_id, start_price=start, end_ts=time.time() + minutes * 60,
            open_msg_id=self._msg_id(event),
        )
        self._open_events[aid] = event
        self._schedule(aid)
        no = self._no(aid)
        head = "辛辛拍卖行官方拍品" if kind == "official" else f"收到【{seller_name}】的拍品"
        yield await self._s(event,
            f"{head}，编号 {no}：“{name}”\n{comment}\n"
            f"【起拍价 {start} 金币，{minutes} 分钟后落槌，出价发 {self._p()}auc{no} 价格】"
        )

    # ========= 淘宝 / 鉴定 / 回收 =========

    @filter.command("tb")
    async def cmd_tb(self, event: AstrMessageEvent):
        """淘宝：花金币抽一件宝物，真假要鉴定了才知道"""
        event.stop_event()
        if not event.get_group_id():
            yield self._r(event, PRIVATE_TIP.format(p=self._p()))
            return
        uid, name = str(event.get_sender_id()), self._name(event)
        w = self.store.wallet(uid, name)
        limit = self._int("tb_daily_limit", 10)
        count = int(w["tb_count"]) if w["tb_date"] == today() else 0
        if limit > 0 and count >= limit:
            yield await self._f(event, f"今天已经淘了 {limit} 次，明天再来。")
            return
        cost = self._int("tb_cost", 200)
        if not self.store.try_spend(uid, cost):
            yield await self._f(event, f"淘一次要 {cost} 金币，你只有 {self.store.coins(uid)}。")
            return
        self.store.set_field(uid, "tb_date", today())
        self.store.set_field(uid, "tb_count", count + 1)

        grade, value = T.roll_grade(cost / T.BASE_TB_COST, T.parse_grades(self.config.get("tb_grades")))
        category = random.choice(T.CATEGORIES)
        seed = random.choice(ITEMS[category])
        data = await self.llm.json(event, "treasure_draw", T.treasure_prompt(category, grade, value, seed)) or {}
        item_name = clip(data.get("name"), 15).strip("“”【】") or clip(seed, 15)
        look = clip(data.get("look"), 50) or "灰扑扑的，看不出名堂。"
        note = "" if clip(data.get("look"), 50) else T.no_fee("宝物")  # 说明只给人看，不存进库
        truth = clip(data.get("truth"), 50) or f"一件{grade}"
        iid = self.store.add_item(uid, item_name, look=look, truth=truth, grade=grade,
                                  value=value, appraised=False, source="tb")
        yield await self._s(event, 
            f"【{name}】花 {cost} 金币淘到一件宝物 {iid}号：{item_name}\n{look}{note}\n"
            f"是宝是草，发 {self._p()}jd {iid} 让我替你掌眼。"
        )

    @filter.command("jd")
    async def cmd_jd(self, event: AstrMessageEvent):
        """鉴定：只有宝物的主人能鉴定"""
        event.stop_event()
        if not event.get_group_id():
            yield self._r(event, PRIVATE_TIP.format(p=self._p()))
            return
        uid, name = str(event.get_sender_id()), self._name(event)
        args = self._args(event, "jd").strip().strip("#号").strip()
        item = self.store.item(int(args)) if args.isdigit() else self.store.latest_unappraised(uid)
        if item is None:
            yield await self._f(event, f"你手上没有待鉴定的宝物，先 {self._p()}tb 淘一件。")
            return
        if item["owner"] != uid:
            yield await self._f(event, "这不是你的东西，我只给物主掌眼。")
            return
        if item["appraised"]:
            if item["truth"]:
                yield await self._f(event, f"{item['id']}号已经鉴定过了：{item['truth']}，估价 {item['value']} 金币。")
            else:
                yield await self._f(event, f"{item['id']}号“{item['name']}”是拍来的，不用鉴定，估价按成交价 {item['value']} 金币。")
            return
        text = await self.llm.text(
            event, "treasure_appraise",
            T.appraise_prompt(name, item["name"], item["look"], item["truth"], item["grade"], int(item["value"])),
        )
        self.store.update_item(item["id"], appraised=1)
        ratio = self._int("sell_ratio", 60)
        yield await self._s(event, 
            f"{clip(text, 200) if text else T.T_APPRAISE.get(item['grade'], '') + T.no_fee('宝物')}\n"
            f"【{item['id']}号 {item['name']} → {item['truth']}｜{item['grade']}｜估价 {item['value']} 金币】\n"
            f"可以 {self._p()}sell {item['id']} 按估价的 {ratio}% 卖给我，或者 {self._p()}auc {item['id']}号 拿去拍卖。"
        )

    @filter.command("sell")
    async def cmd_sell(self, event: AstrMessageEvent):
        """把藏品卖给辛辛"""
        event.stop_event()
        if not event.get_group_id():
            yield self._r(event, PRIVATE_TIP.format(p=self._p()))
            return
        uid = str(event.get_sender_id())
        args = self._args(event, "sell").strip().strip("#号").strip()
        item = self.store.item(int(args)) if args.isdigit() else None
        if item is None or item["owner"] != uid or item["status"] != "own":
            yield await self._f(event, f"发 {self._p()}sell 藏品编号，只能卖你自己的藏品。")
            return
        if not item["appraised"]:
            yield await self._f(event, f"{item['id']}号还没鉴定，我可不收来路不明的东西。先 {self._p()}jd {item['id']}。")
            return
        pay = math.floor(int(item["value"]) * self._int("sell_ratio", 60) / 100)
        self.store.update_item(item["id"], owner="辛辛拍卖行", status="sold")
        left = self.store.add_coins(uid, pay)
        text = f"{item['id']}号“{item['name']}”我收了，{pay} 金币拿去。你现在有 {left} 金币。"
        if await self._pm(event, "【拍卖行】" + text):
            return
        yield await self._s(event, text)

    # ========= 查看 =========

    @filter.command("qian")
    async def cmd_qian(self, event: AstrMessageEvent):
        """看自己的金币（群聊私聊都能用）"""
        event.stop_event()
        uid = str(event.get_sender_id())
        w = self.store.wallet(uid, self._name(event))
        text = f"【{w['name']}】现有 {w['coins']} 金币。"
        if event.get_group_id() and await self._pm(event, "【拍卖行】" + text):
            return
        yield await self._s(event, text)

    @filter.command("cang")
    async def cmd_cang(self, event: AstrMessageEvent):
        """藏宝阁（群聊私聊都能用）"""
        event.stop_event()
        uid = str(event.get_sender_id())
        w = self.store.wallet(uid, self._name(event))
        items = self.store.items_of(uid)
        lines = [f"【{w['name']}】的藏宝阁　金币：{w['coins']}"]
        if self._paused():
            lines.insert(0, "【已经闭市，仅供查阅】")
        if not items:
            lines.append(f"空空如也。去 {self._p()}tb 淘一件，或者抢一场拍卖。")
        for it in items:
            if it["status"] == "escrow":
                tag = "（拍卖中）"
            elif not it["appraised"]:
                tag = "（未鉴定）"
            else:
                tag = f"（{it['value']} 金币）"
            lines.append(f"{it['id']}号 {it['name']}{tag}")
        res = await self._s(event, "\n".join(lines), "藏宝阁")
        if res is not None:
            yield res

    @filter.command("rich")
    async def cmd_rich(self, event: AstrMessageEvent):
        """富豪榜：金币 + 已鉴定藏品估值"""
        event.stop_event()
        if not event.get_group_id():
            yield self._r(event, PRIVATE_TIP.format(p=self._p()))
            return
        rows = self.store.rich_list(10)
        if not rows:
            yield await self._s(event, "还没有人来过我的拍卖行。")
            return
        cards = await self._group_cards(event, str(event.get_group_id()))
        lines = ["辛辛拍卖行-富豪榜"]
        for i, r in enumerate(rows, 1):
            total = int(r["coins"]) + int(r["treasure"])
            who = cards.get(str(r["uid"])) or r["name"]
            lines.append(f"{i}. {who}　{total}（金币 {r['coins']}＋藏品 {r['treasure']}）")
        res = await self._fold(event, ["\n".join(lines)], "富豪榜", "-")
        if res is not None:
            yield res

    # ========= 救济 / 求老辛 =========

    async def _remit_to_xin(self, event, amount: int):
        uid, name = str(event.get_sender_id()), self._name(event)
        lo = self._int("remit_min", 1)
        if amount < lo:
            yield await self._f(event, f"最少转 {lo} 金币。")
            return
        self.store.wallet(uid, name)
        if not self.store.try_spend(uid, amount):
            yield await self._f(event, f"你只有 {self.store.coins(uid)} 金币，孝敬不起这么多。")
            return
        yield await self._s(event, f"我开拍卖行的差你这点儿？不过也行，我笑纳了。\n【{name} 给辛辛上供 {amount} 金币，现在有 {self.store.coins(uid)}】")

    async def _group_cards(self, event, gid: str) -> dict[str, str]:
        """本群成员的显示名：有群名片用群名片，没设群名片的用 QQ 昵称（群里显示的也是它）。取不到返回空"""
        out = {}
        try:
            api = getattr(event.bot, "api", event.bot)
            data = await api.call_action("get_group_member_list", group_id=int(gid))
            data = data.get("data", data) if isinstance(data, dict) else data
            for m in data or []:
                if isinstance(m, dict) and m.get("user_id"):
                    name = str(m.get("card", "") or "").strip() or str(m.get("nickname", "") or "").strip()
                    if name:
                        out[str(m["user_id"])] = name
        except Exception as e:
            logger.debug(f"[拍卖行] 取群名片失败，富豪榜改用记下的名字: {e}")
        return out

    async def _find_member(self, event, gid: str, who: str) -> list[tuple[str, str]]:
        """按群名片或昵称找人：先找完全一样的，找不到再找包含这几个字的"""
        members = []
        try:
            api = getattr(event.bot, "api", event.bot)
            data = await api.call_action("get_group_member_list", group_id=int(gid))
            data = data.get("data", data) if isinstance(data, dict) else data
            for m in data or []:
                if isinstance(m, dict):
                    uid = str(m.get("user_id", "") or "")
                    card = str(m.get("card", "") or "").strip()
                    nick = str(m.get("nickname", "") or "").strip()
                    if uid:
                        members.append((uid, card, nick))
        except Exception as e:
            logger.debug(f"[拍卖行] 取群成员失败，改用拍卖行里的名字: {e}")
        if not members:
            with self.store._lock:
                rows = self.store._db.execute("SELECT uid, name FROM wallet").fetchall()
            members = [(str(r["uid"]), str(r["name"] or ""), "") for r in rows]
        self_id = str(event.get_self_id() or "")
        members = [m for m in members if m[0] != self_id]
        exact = [(u, c or n) for u, c, n in members if who in (c, n)]
        if exact:
            return list(dict.fromkeys(exact))
        low = who.lower()
        part = [(u, c or n) for u, c, n in members if (c and low in c.lower()) or (n and low in n.lower())]
        return list(dict.fromkeys(part))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("give")
    async def cmd_give(self, event: AstrMessageEvent):
        """管理员发钱：_give @某人 500，钱凭空发出，不从任何人兜里扣"""
        event.stop_event()
        allow = set(self._list("give_admins"))
        if allow and str(event.get_sender_id()) not in allow:
            return  # 配置里指定了人，就只认这几位
        p = self._p()
        usage = f"发钱写成 {p}give @某人 金额，可以一次艾特好几个人，也可以写群名片或 QQ 号。"
        self_id = str(event.get_self_id() or "")
        targets = []
        for c in getattr(event.message_obj, "message", None) or []:
            if type(c).__name__ != "At":
                continue
            qq = str(getattr(c, "qq", "") or getattr(c, "target", "") or "").strip()
            if qq and qq != self_id and qq.lower() != "all":
                targets.append((qq, str(getattr(c, "name", "") or "").strip()))
        m = re.match(r"^(.*?)\s*(\d+)\s*$", self._args(event, "give"), re.S)
        if not m or int(m.group(2)) <= 0:
            yield await self._f(event, usage)
            return
        amount, who = int(m.group(2)), re.sub(r"^[@＠]\s*", "", m.group(1).strip()).strip()
        if not targets and who:
            if re.fullmatch(r"\d{5,12}", who):
                targets = [(who, "")]
            elif event.get_group_id():
                found = await self._find_member(event, str(event.get_group_id()), who)
                if len(found) > 1:
                    names = "、".join(f"{n}（尾号{u[-4:]}）" for u, n in found[:4])
                    yield await self._f(event, f"叫这个名字的不止一个：{names}。写全一点，或者直接写 QQ 号。")
                    return
                targets = found
        targets = list(dict.fromkeys(targets))
        if not targets:
            yield await self._f(event, usage)
            return
        lines = []
        for to_uid, to_name in targets:
            w = self.store.wallet(to_uid, to_name)
            show = w["name"] if w["name"] and w["name"] != to_uid else (to_name or to_uid)
            got = self.store.add_coins(to_uid, amount)
            lines.append(f"【辛辛给 {show} 发了 {amount} 金币，{show} 现在有 {got}】")
        yield await self._s(event, "这笔算我请的，拿去。\n" + "\n".join(lines))

    @filter.command("remit")
    async def cmd_remit(self, event: AstrMessageEvent):
        """转账：_remit @某人 500"""
        event.stop_event()
        gid = str(event.get_group_id() or "")
        if not gid:
            yield self._r(event, PRIVATE_TIP.format(p=self._p()))
            return
        p = self._p()
        usage = f"转账写成 {p}remit @某人 金额，remit 后面带空格，金额只写纯数字，比如 {p}remit @小明 500。不想艾特的话，直接写群名片或者 QQ 号也行。"
        self_id = str(event.get_self_id() or "")
        targets, at_me, me_name = [], False, ""
        for c in getattr(event.message_obj, "message", None) or []:
            if type(c).__name__ != "At":
                continue
            qq = str(getattr(c, "qq", "") or getattr(c, "target", "") or "").strip()
            if qq and qq == self_id:
                at_me, me_name = True, str(getattr(c, "name", "") or "").strip()
            elif qq and qq.lower() != "all":
                targets.append((qq, str(getattr(c, "name", "") or "").strip()))
        args = self._args(event, "remit")
        m = re.match(r"^(.*?)\s*(\d+)\s*$", args, re.S)
        if not m:
            yield await self._f(event, usage)
            return
        amount_txt, who = m.group(2), m.group(1).strip()
        who_plain = re.sub(r"^[@＠]\s*", "", who).strip()
        # 转给辛辛本人：钱直接充公，他不缺这点但照收
        xin_names = set(self._list("xin_names"))
        to_xin = who_plain in xin_names or who_plain == self_id
        if at_me and (not who_plain or who_plain == me_name or any(n and n in who_plain for n in xin_names)):
            to_xin = True  # 艾特了辛辛，后面没写别人
        if not targets and to_xin:
            async for r in self._remit_to_xin(event, int(amount_txt)):
                yield r
            return
        if not targets:
            # 没有真艾特：可能是手打的“@名字”，也可能直接写名字或 QQ 号
            who = re.sub(r"^[@＠]\s*", "", who).strip()
            if not who:
                yield await self._f(event, usage)
                return
            if re.fullmatch(r"\d{5,12}", who):
                targets = [(who, "")]
            else:
                found = await self._find_member(event, gid, who)
                if not found:
                    yield await self._f(event, f"群里没找到叫“{who}”的人，换成群名片全称试试，或者直接写 QQ 号。")
                    return
                if len(found) > 1:
                    names = "、".join(f"{n}（尾号{u[-4:]}）" for u, n in found[:4])
                    yield await self._f(event, f"叫这个名字的不止一个：{names}。写全一点，或者直接写 QQ 号。")
                    return
                targets = found
        if len(targets) != 1:
            logger.info(f"[拍卖行] 转账没认出对象: targets={targets} message_str={event.message_str!r} "
                        f"chain={[type(c).__name__ for c in (getattr(event.message_obj, 'message', None) or [])]}")
            yield await self._f(event, usage)
            return
        nums = [amount_txt]
        to_uid, to_name = targets[0]
        amount = int(nums[-1])
        uid, name = str(event.get_sender_id()), self._name(event)
        if to_uid == uid:
            yield await self._f(event, "左手倒右手，有意思吗？")
            return
        lo = self._int("remit_min", 1)
        if amount < lo:
            yield await self._f(event, f"最少转 {lo} 金币。")
            return
        self.store.wallet(uid, name)
        fee = math.floor(amount * self._int("remit_fee_pct", 0) / 100)
        if not self.store.try_spend(uid, amount + fee):
            yield await self._f(event, f"你只有 {self.store.coins(uid)} 金币，转不起这么多。")
            return
        w = self.store.wallet(to_uid, to_name)
        to_show = w["name"] if w["name"] and w["name"] != to_uid else (to_name or to_uid)
        got = self.store.add_coins(to_uid, amount)
        fee_txt = f"，手续费 {fee}" if fee else ""
        yield await self._s(event, f"【{name} 给 {to_show} 转了 {amount} 金币{fee_txt}，{name} 还剩 {self.store.coins(uid)}，{to_show} 现在有 {got}】")

    @filter.command("jiuji")
    async def cmd_jiuji(self, event: AstrMessageEvent):
        """救济金：快破产时领，每天次数可改"""
        event.stop_event()
        if not event.get_group_id():
            yield self._r(event, PRIVATE_TIP.format(p=self._p()))
            return
        uid = str(event.get_sender_id())
        w = self.store.wallet(uid, self._name(event))
        line = self._int("jiuji_threshold", 100)
        if int(w["coins"]) >= line:
            yield await self._f(event, f"你还有 {w['coins']} 金币，这可不叫穷。低于 {line} 再来领救济。")
            return
        count = int(w["jiuji_count"]) if w["jiuji_date"] == today() else 0
        limit = self._int("jiuji_daily_limit", 1)
        if limit > 0 and count >= limit:
            yield await self._f(event, "今天已经领过了。" if limit == 1 else f"今天已经领了 {limit} 次，明天再来。")
            return
        self.store.set_field(uid, "jiuji_date", today())
        self.store.set_field(uid, "jiuji_count", count + 1)
        left = self.store.add_coins(uid, self._int("jiuji_amount", 500))
        text = f"救济金 {self._int('jiuji_amount', 500)} 金币到账，现在有 {left}。省着点花。"
        if await self._pm(event, "【拍卖行】" + text):
            return
        yield await self._s(event, text)

    @filter.command("qiu")
    async def cmd_qiu(self, event: AstrMessageEvent):
        """求求老辛：有概率施舍金币。给不给、给多少由代码决定，模型只负责演"""
        event.stop_event()
        if not event.get_group_id():
            yield self._r(event, PRIVATE_TIP.format(p=self._p()))
            return
        uid, name = str(event.get_sender_id()), self._name(event)
        w = self.store.wallet(uid, name)
        count = int(w["qiu_count"]) if w["qiu_date"] == today() else 0
        limit = self._int("qiu_daily_limit", 1)
        if limit > 0 and count >= limit:
            yield await self._f(event, f"今天已经求了 {limit} 次，当我是ATM呢？明天再来。")
            return
        self.store.set_field(uid, "qiu_date", today())
        self.store.set_field(uid, "qiu_count", count + 1)
        self.store.set_field(uid, "qiu_ts", time.time())

        prob = self._int("qiu_probability", 30)
        if int(w["coins"]) < self._int("qiu_poor_line", 500):
            prob *= 2
        give = 0
        if random.randint(1, 100) <= prob:
            if random.randint(1, 100) <= self._int("qiu_crit_probability", 3):
                give = self._int("qiu_crit_amount", 2000)
            else:
                give = self._round(random.randint(self._int("qiu_min", 50), self._int("qiu_max", 500)))

        plea = self._args(event, "qiu")
        text = await self.llm.text(event, "qiu", T.qiu_prompt(name, clip(plea, 100), give))
        if text is None:
            yield await self._f(event, T.T_QIU_NOFEE)
            return
        if give:
            left = self.store.add_coins(uid, give)
            yield await self._s(event, f"{clip(text, 120)}\n【辛辛扔给你 {give} 金币，现在有 {left}】")
        else:
            yield await self._s(event, clip(text, 120))

    # ========= 商店 / 帮助 =========

    def _c(self, key: str, default):
        return self._int(key, default) if isinstance(default, int) else self.config.get(key, default)

    @filter.command("xinhelp")
    async def cmd_xinhelp(self, event: AstrMessageEvent):
        """列出拍卖行的全部指令"""
        event.stop_event()
        r = await self._fold(event, help_text(self._p(), self._c).split("\n\n"), "指令帮助")
        if r is not None:
            yield r

    @filter.command("shop")
    async def cmd_shop(self, event: AstrMessageEvent):
        """商店：冠名、口令红包、押宝"""
        event.stop_event()
        gid = str(event.get_group_id() or "")
        if not gid:
            yield self._r(event, PRIVATE_TIP.format(p=self._p()))
            return
        g = self._gm_active(gid)
        if g:
            line = f"当前挂着：{self._tail(gid)}"
        else:
            line = "现在没人冠名，空着呢。"
        r = await self._fold(event, shop_text(self._p(), line, self._gm_price(gid), self._c).split("\n\n"), "商店")
        if r is not None:
            yield r

    # ========= 冠名小尾巴 =========

    def _gm_active(self, gid: str):
        g = self.store.guanming(gid)
        if g is None or float(g["expire_ts"]) <= time.time():
            return None
        return g

    def _gm_price(self, gid: str) -> int:
        """有人挂着时，压过它要付上一次成交价的若干倍；到期没人接就回到起步价"""
        g = self._gm_active(gid)
        base = self._int("gm_base_price", 10000)
        if g is None:
            return base
        return max(base, int(g["paid"]) * max(1, self._int("gm_multiplier", 2)))

    def _tail(self, gid: str) -> str:
        g = self._gm_active(str(gid or "")) if gid else None
        if g is None:
            return ""
        left = int(float(g["expire_ts"]) - time.time())
        h, m = left // 3600, max(1, left % 3600 // 60)
        remain = f"{h}小时{m}分" if h else f"{m}分钟"
        return f"{g['content']}（本条由【{g['owner_name']}】冠名，还剩{remain}）"

    def _astr_conf(self, event) -> dict:
        """AstrBot 自己的配置（分段回复、引用回复这些），读不到返回空"""
        try:
            try:
                conf = self.context.get_config(umo=event.unified_msg_origin)
            except TypeError:
                conf = self.context.get_config()
            ps = conf.get("platform_settings", {}) if conf else {}
            return ps if isinstance(ps, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _segments(ps: dict, result, text: str) -> tuple[list[str], float, float, str, float]:
        """照 AstrBot 分段回复的规则切段。返回 (段落, 间隔下限, 间隔上限, 间隔方式, 对数底)"""
        seg = ps.get("segmented_reply", {}) or {}
        lo, hi = 1.5, 3.5
        try:
            lo, hi = [float(x) for x in str(seg.get("interval", "1.5,3.5")).replace(" ", "").split(",")[:2]]
        except Exception:
            pass
        method, base = str(seg.get("interval_method", "random")), float(seg.get("log_base", 2.6) or 2.6)
        if not seg.get("enable"):
            return [text], lo, hi, method, base
        is_model = getattr(result, "is_model_result", None) or getattr(result, "is_llm_result", None)
        if seg.get("only_llm_result") and not (is_model and is_model()):
            return [text], lo, hi, method, base
        try:
            if len(text) > int(seg.get("words_count_threshold", 150)):
                return [text], lo, hi, method, base
        except (TypeError, ValueError):
            pass
        parts = []
        try:
            if seg.get("split_mode", "regex") == "words":
                words = seg.get("split_words") or ["。", "？", "！", "~", "…"]
                esc = sorted((re.escape(w) for w in words), key=len, reverse=True)
                for m in re.findall(f"(.*?({'|'.join(esc)})|.+$)", text, re.DOTALL):
                    c = m[0] if isinstance(m, tuple) else m
                    for w in words:
                        if c.endswith(w):
                            c = c[: -len(w)]
                            break
                    parts.append(c)
            else:
                parts = re.findall(seg.get("regex") or r".*?[。？！~…]+|.+$", text, re.DOTALL | re.MULTILINE)
        except re.error:
            parts = [text]
        rule = seg.get("content_cleanup_rule")
        out = []
        for x in parts:
            if rule:
                try:
                    x = re.sub(rule, "", x)
                except re.error:
                    pass
            if x.strip():
                out.append(x.strip())
        return (out or [text]), lo, hi, method, base

    @filter.on_decorating_result()
    async def deco_tail(self, event: AstrMessageEvent):
        """辛辛在本群发出去的每句话都挂上冠名小尾巴（合并转发、语音、文件除外）。
        小尾巴要是交给 AstrBot 后面去处理，会被分段回复拆出去，加上它超过合并转发阈值还会整条被折叠，
        所以这里照 AstrBot 的规则自己分段，把“一条杠 + 小尾巴”接在最后一段后面，自己发出去，再把原结果清空"""
        sent = False
        try:
            gid = str(event.get_group_id() or "")
            tail = self._tail(gid) if gid else ""
            if not tail:
                return
            result = event.get_result()
            chain = getattr(result, "chain", None) if result is not None else None
            if not chain:
                return
            if "STREAMING" in str(getattr(result, "result_content_type", "")):
                return  # 流式输出已经发过了，不再动
            names = [type(c).__name__ for c in chain]
            if any(n in {"Node", "Nodes", "Record", "Video", "File", "Forward"} for n in names):
                return
            if not any(n in ("Plain", "Image", "Face") for n in names):
                return
            block = f"{TAIL_SEP}\n{tail}"
            ps = self._astr_conf(event)
            heads = [c for c in chain if type(c).__name__ in ("Reply", "At")]
            if ps.get("reply_with_quote") and not any(type(c).__name__ == "Reply" for c in heads):
                mid = self._msg_id(event)
                if mid:
                    heads.insert(0, Reply(id=mid))
            prefix = str(ps.get("reply_prefix") or "")
            if any(n in ("Image", "Face") for n in names):
                # 图文混排不分段，整条一次发出去
                body = [c for c in chain if type(c).__name__ not in ("Reply", "At")]
                if prefix:
                    body.insert(0, Plain(text=prefix))
                await event.send(MessageChain(heads + body + [Plain(text="\n" + block)]))
                sent = True
            else:
                text = "".join(str(getattr(c, "text", "")) for c in chain if type(c).__name__ == "Plain").strip()
                segs, lo, hi, method, base = self._segments(ps, result, text)
                segs[0] = prefix + segs[0]
                segs[-1] = f"{segs[-1]}\n{block}"
                for i, seg in enumerate(segs):
                    if i:
                        if method == "log":
                            wc = len([ch for ch in seg if ch.isalnum()])
                            wait = math.log(wc + 1, base)
                            await asyncio.sleep(random.uniform(wait, wait + 0.5))
                        else:
                            await asyncio.sleep(random.uniform(min(lo, hi), max(lo, hi)))
                    await event.send(MessageChain((heads if i == 0 else []) + [Plain(text=seg)]))
                    sent = True
            chain.clear()  # 已经自己发了，AstrBot 后面看到空结果就不会再发
        except Exception as e:
            logger.warning(f"[拍卖行] 带小尾巴发送失败: {e}")
            if sent:  # 已经发出去一部分了，清空原结果，免得 AstrBot 整条再发一遍
                try:
                    event.get_result().chain.clear()
                except Exception:
                    pass
            else:
                try:
                    chain = event.get_result().chain
                    chain.append(Plain(text=f"\n{TAIL_SEP}\n{tail}"))
                except Exception:
                    pass

    @filter.command("gm")
    async def cmd_gm(self, event: AstrMessageEvent):
        """冠名：_gm 小尾巴内容"""
        event.stop_event()
        gid = str(event.get_group_id() or "")
        if not gid:
            yield self._r(event, PRIVATE_TIP.format(p=self._p()))
            return
        content = clip(self._args(event, "gm"), 200)
        p = self._p()
        if not content:
            yield await self._f(event, f"冠名写成 {p}gm 小尾巴内容，gm 后面带空格。现价 {self._gm_price(gid)} 金币，先 {p}shop 看看。")
            return
        limit = self._int("gm_max_len", 30)
        if len(content) > limit:
            yield await self._f(event, f"小尾巴太长了，{limit} 个字以内。")
            return
        if any(k in content for k in ("#", "\u300c", "\u300d", "\u00b7")):
            yield await self._f(event, "小尾巴里别带井号和那些花里胡哨的符号，换个写法。")
            return
        if self._hit(content, T.DANGER_KEYWORDS + T.INTIMATE_KEYWORDS + self._list("banned_keywords")):
            yield await self._f(event, "这种话我不挂，换一句。")
            return
        uid, name = str(event.get_sender_id()), self._name(event)
        price = self._gm_price(gid)
        self.store.wallet(uid, name)
        if self.store.coins(uid) < price:
            yield await self._f(event, f"冠名现价 {price} 金币，你只有 {self.store.coins(uid)}，攒够了再来。")
            return
        data = await self.llm.json(event, "guanming_review", T.guanming_prompt(name, content))
        if data is None:
            yield await self._f(event, T.T_GM_NOFEE)
            return
        if data.get("accept") is False:
            yield await self._f(event, (clip(data.get("comment"), 80) or "这句我不挂。") + "\n【没过审，不扣钱】")
            return
        price = self._gm_price(gid)  # 审核期间可能有人先买了
        if not self.store.try_spend(uid, price):
            yield await self._f(event, f"就差一点，现价 {price} 金币，你的钱不够了。")
            return
        old = self._gm_active(gid)
        refund_pct = self._int("gm_refund_pct", 0)
        if old is not None and refund_pct > 0 and old["owner_uid"] != uid:
            self.store.add_coins(old["owner_uid"], int(int(old["paid"]) * refund_pct / 100))
        hours = max(1, self._int("gm_hours", 24))
        self.store.set_guanming(gid, content, uid, name, price, time.time() + hours * 3600)
        lines = [clip(data.get("comment"), 80) or random.choice(T.T_GM_DONE)]
        if old is not None and old["owner_uid"] != uid:
            lines.append(f"【{old['owner_name']}】的小尾巴被顶掉了。")
        lines.append(f"【{name} 花 {price} 金币冠名 {hours} 小时，下一个想顶掉的要出 {self._gm_price(gid)} 金币】")
        yield await self._s(event, "\n".join(lines))

    # ========= 口令红包 =========

    @staticmethod
    def _split(pot: int, n: int) -> list[int]:
        """拼手气：二倍均值法，每份至少 1"""
        out, left = [], pot
        for k in range(n, 1, -1):
            hi = max(1, left * 2 // k - 1)
            hi = min(hi, left - (k - 1))
            amt = random.randint(1, max(1, hi))
            out.append(amt)
            left -= amt
        out.append(left)
        random.shuffle(out)
        return out

    @staticmethod
    def _norm(text: str) -> str:
        return re.sub(r"\s+", "", str(text or ""))

    @filter.command("hb")
    async def cmd_hb(self, event: AstrMessageEvent):
        """口令红包：_hb 金额 份数 口令"""
        event.stop_event()
        gid = str(event.get_group_id() or "")
        if not gid:
            yield self._r(event, PRIVATE_TIP.format(p=self._p()))
            return
        p = self._p()
        m = re.match(r"^(\d+)\s+(\d+)\s+(.+)$", self._args(event, "hb"), re.S)
        if not m:
            yield await self._f(event, f"发红包写成 {p}hb 金额 份数 口令，中间都带空格，比如 {p}hb 1000 5 辛哥哥天下第一帅。")
            return
        total, n, pw = int(m.group(1)), int(m.group(2)), m.group(3).strip()
        min_total, max_n = self._int("hb_min_total", 100), self._int("hb_max_shares", 20)
        if total < min_total:
            yield await self._f(event, f"红包至少 {min_total} 金币，抠成这样别发了。")
            return
        if not 1 <= n <= max_n:
            yield await self._f(event, f"份数在 1 到 {max_n} 之间。")
            return
        if len(pw) > self._int("hb_pw_max_len", 20):
            yield await self._f(event, f"口令太长了，{self._int('hb_pw_max_len', 20)} 个字以内。")
            return
        if self._hit(pw, T.DANGER_KEYWORDS + T.INTIMATE_KEYWORDS + self._list("banned_keywords")):
            yield await self._f(event, "这口令不行，换一句。")
            return
        if any(self._norm(h["password"]) == self._norm(pw) for h in self.store.active_hongbao(gid)):
            yield await self._f(event, "群里正有个红包用着这句口令，换一句。")
            return
        fee = math.floor(total * self._int("hb_fee_pct", 10) / 100)
        pot = total - fee
        if pot < n:
            yield await self._f(event, "扣完手续费不够每人一个金币，多塞点。")
            return
        uid, name = str(event.get_sender_id()), self._name(event)
        self.store.wallet(uid, name)
        if self.store.coins(uid) < total:
            yield await self._f(event, f"你只有 {self.store.coins(uid)} 金币，发不起 {total} 的红包。")
            return
        if self.config.get("hb_review_with_llm", True):
            data = await self.llm.json(event, "hongbao_review", T.password_prompt(name, pw))
            if data is not None and data.get("accept") is False:
                yield await self._f(event, (clip(data.get("comment"), 80) or "这口令我不认。") + "\n【没过审，不扣钱】")
                return
        if not self.store.try_spend(uid, total):
            yield await self._f(event, "钱不够了。")
            return
        minutes = self._int("hb_expire_minutes", 10)
        hb_id = self.store.create_hongbao(
            group_id=gid, umo=event.unified_msg_origin, sender_uid=uid, sender_name=name,
            total=total, fee=fee, shares=json.dumps(self._split(pot, n)), password=pw,
            open_msg_id=self._msg_id(event), expire_ts=time.time() + minutes * 60,
        )
        self._schedule_hb(hb_id)
        yield await self._s(event, (
            f"【{name}】发了一个口令红包：{pot} 金币，{n} 份（我抽了 {fee} 手续费）\n"
            f"口令：{pw}\n"
            f"【一字不差发出口令就能抢，{minutes} 分钟内有效】"
        ))

    @filter.event_message_type(filter.EventMessageType.ALL, priority=100000)
    async def on_password(self, event: AstrMessageEvent):
        """有人一字不差发出口令就算抢红包"""
        gid = str(event.get_group_id() or "")
        if not gid or self._paused():
            return
        text = self._norm(re.sub(r"^\s*[/_]", "", str(event.message_str or "")))
        if not text:
            return
        hit = next((h for h in self.store.active_hongbao(gid) if self._norm(h["password"]) == text), None)
        if hit is None:
            return
        uid, name = str(event.get_sender_id()), self._name(event)
        self.store.wallet(uid, name)
        amount, left = self.store.grab_hongbao(int(hit["id"]), uid, name)
        if left < 0:
            return  # 抢过了或者刚好抢完，当普通消息放过去
        event.stop_event()
        try:
            event.should_call_llm(False)
        except Exception:
            pass
        yield await self._s(event, f"【{name}】抢到 {amount} 金币")
        if left == 0:
            await self._finish_hb(int(hit["id"]), "done")

    def _schedule_hb(self, hb_id: int):
        if hb_id in self._hb_tasks and not self._hb_tasks[hb_id].done():
            return
        self._hb_tasks[hb_id] = asyncio.create_task(self._run_hb(hb_id))

    async def _run_hb(self, hb_id: int):
        try:
            while True:
                if self._paused():
                    await asyncio.sleep(20)  # 打烊中红包不过期，开门后顺延
                    continue
                h = self.store.hongbao(hb_id)
                if h is None or h["status"] != "active":
                    return
                left = float(h["expire_ts"]) - time.time()
                if left <= 0:
                    break
                await asyncio.sleep(max(0.5, min(left, 60)))
            await self._finish_hb(hb_id, "expired")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"[拍卖行] 红包 {hb_id} 计时出错: {e}", exc_info=True)

    async def _finish_hb(self, hb_id: int, status: str):
        h = self.store.hongbao(hb_id)
        if h is None or h["status"] != "active":
            return
        left = self.store.close_hongbao(hb_id, status)
        grabs = self.store.grabs(hb_id)
        head = f"【{h['sender_name']}】的口令红包" + ("抢完了" if status == "done" else "到时间了")
        lines = [head]
        for g in grabs:
            lines.append(f"【{g['name']}】{g['amount']} 金币")
        if not grabs:
            lines.append("一个人都没抢，口令太羞耻了吧。")
        if left:
            lines.append(f"【没抢完的 {left} 金币退回给 {h['sender_name']}】")
        if len(grabs) >= 2:
            best = max(grabs, key=lambda g: int(g["amount"]))
            worst = min(grabs, key=lambda g: int(g["amount"]))
            lines.append(f"手气最佳【{best['name']}】，{random.choice(T.T_HB_BEST)}")
            lines.append(f"手气最惨【{worst['name']}】，{random.choice(T.T_HB_WORST)}")
        self._hb_tasks.pop(hb_id, None)
        await self._say_a(h, "\n".join(lines), h["open_msg_id"], head=self._head("红包结果", h["sender_name"]))

    # ========= 押宝 =========

    def _yb_check(self, event, cmd: str):
        """检查押宝金额和次数，通过就扣钱并返回 (uid, name, bet)，否则返回提示语"""
        p = self._p()
        args = self._args(event, cmd)
        if not args.isdigit():
            return f"押宝写成 {p}{cmd} 金额，{cmd} 后面带空格，金额只写纯数字，比如 {p}{cmd} 500。"
        bet = int(args)
        lo, hi = self._int("yb_min_bet", 200), self._int("yb_max_bet", 5000)
        if not lo <= bet <= hi:
            return f"单注 {lo} 到 {hi} 金币。"
        uid, name = str(event.get_sender_id()), self._name(event)
        w = self.store.wallet(uid, name)
        count = int(w["yb_count"]) if w["yb_date"] == today() else 0
        limit = self._int("yb_daily_limit", 30)
        if limit > 0 and count >= limit:
            return f"今天已经押了 {limit} 次，明天再来。"
        # 冷却只管群里，免得刷屏；私聊随便押，只受每日次数限制
        cd = self._int("yb_cooldown_minutes", 5) * 60 if event.get_group_id() else 0
        wait = cd - (time.time() - float(w["yb_ts"] or 0))
        if cd > 0 and wait > 0:
            m, sec = int(wait // 60), int(wait % 60)
            return f"手别那么快，{m} 分 {sec} 秒后再来押。" if m else f"手别那么快，{sec} 秒后再来押。"
        if not self.store.try_spend(uid, bet):
            return f"你只有 {self.store.coins(uid)} 金币，押不起 {bet}。"
        self.store.set_field(uid, "yb_date", today())
        self.store.set_field(uid, "yb_count", count + 1)
        self.store.set_field(uid, "yb_ts", time.time())
        return uid, name, bet

    @filter.event_message_type(filter.EventMessageType.ALL, priority=100000)
    async def on_private_yabao(self, event: AstrMessageEvent):
        """私聊直接发 bi 500 / slot 200（带不带 _ 都行），抢在合并消息插件前面接住"""
        if event.get_group_id():
            return
        m = re.match(r"^\s*[/_]?\s*(bi|slot)\s+\d+\s*$", str(event.message_str or ""), re.I)
        if not m:
            return
        handler = self.cmd_bi if m.group(1).lower() == "bi" else self.cmd_slot
        async for r in handler(event):
            yield r

    async def _yb_say(self, event, text: str):
        """押宝结果：群里玩的发小窗，发不出去再退回群里；私聊照旧原地回"""
        if event.get_group_id() and await self._pm(event, "【拍卖行】" + text):
            return None
        return await self._s(event, text)

    @filter.command("bi")
    async def cmd_bi(self, event: AstrMessageEvent):
        """押宝：跟辛辛比点（群聊私聊都能玩，私聊不受冷却）"""
        event.stop_event()
        if self._is_bot(event):
            return  # 小天干们不赌博
        r = self._yb_check(event, "bi")
        if isinstance(r, str):
            yield await self._f(event, r)
            return
        uid, name, bet = r
        me, xin = random.randint(1, 6), random.randint(1, 6)
        head = f"你掷出 {me} 点，我掷出 {xin} 点。"
        if me > xin:
            left = self.store.add_coins(uid, bet * 2)
            yield await self._yb_say(event, f"{head}\n{random.choice(T.T_BI_WIN)}\n【赢 {bet} 金币，现在有 {left}】")
        else:
            quip = random.choice(T.T_BI_TIE if me == xin else T.T_BI_LOSE)
            yield await self._yb_say(event, f"{head}\n{quip}\n【输 {bet} 金币，现在有 {self.store.coins(uid)}】")

    @filter.command("slot")
    async def cmd_slot(self, event: AstrMessageEvent):
        """押宝：十天干老虎机（群聊私聊都能玩，私聊不受冷却）"""
        event.stop_event()
        if self._is_bot(event):
            return  # 小天干们不赌博
        r = self._yb_check(event, "slot")
        if isinstance(r, str):
            yield await self._f(event, r)
            return
        uid, name, bet = r
        reels = [random.choice(T.SLOT_SYMBOLS) for _ in range(3)]
        shown = "｜".join(reels)
        pool = int(self.store.kv_get("slot_pool", "0") or 0)
        kinds = len(set(reels))
        if kinds == 1 and reels[0] == "辛":
            win = bet * 100 + pool
            self.store.kv_set("slot_pool", 0)
            left = self.store.add_coins(uid, win)
            # 大奖直接在群里喊，不折叠
            yield self._r(event, f"【大奖落定！】\n{shown}\n{T.T_SLOT_JACKPOT}\n【{name} 拿走 {win} 金币，含奖池 {pool}，现在有 {left}】")
            return
        if kinds == 1:
            mult, quip = 10, random.choice(T.T_SLOT_THREE)
        elif kinds == 2:
            mult, quip = 2, random.choice(T.T_SLOT_TWO)
        else:
            mult, quip = 0, random.choice(T.T_SLOT_NONE)
        if mult:
            left = self.store.add_coins(uid, bet * mult)
            text = f"{shown}\n{quip}\n【拿回 {bet * mult} 金币，现在有 {left}】"
            if kinds == 1:  # 三个对上：群里喊，不折叠
                yield self._r(event, f"【大奖落定！】\n{text}")
            else:
                yield await self._yb_say(event, text)
        else:
            pool += math.floor(bet * self._int("slot_pool_pct", 10) / 100)
            self.store.kv_set("slot_pool", pool)
            yield await self._yb_say(event, f"{shown}\n{quip}\n【输 {bet} 金币，现在有 {self.store.coins(uid)}，奖池涨到 {pool}】")

    # ========= 巡视藏宝阁 =========

    @filter.command("xs")
    def _xs_tiers(self):
        """巡视开价三档：(档位, 权重, 最低倍数, 最高倍数)，全从面板读；上下限填反了自动调过来，权重全 0 就退回默认"""
        keys = {"惊艳": "xs_wow", "正常": "xs_norm", "苍蝇腿": "xs_fly"}
        out = []
        for tier, w, lo, hi in T.XS_TIERS:
            k = keys[tier]
            w2 = max(0.0, self._float(f"{k}_weight", w))
            a = max(0.01, self._float(f"{k}_min", lo))
            b = max(0.01, self._float(f"{k}_max", hi))
            if a > b:
                a, b = b, a
            out.append((tier, w2, a, b))
        if sum(t[1] for t in out) <= 0:
            out = [(t, float(w0), a, b) for (t, _, a, b), (_, w0, _, _) in zip(out, T.XS_TIERS)]
        return out

    async def cmd_xs(self, event: AstrMessageEvent):
        """巡视：让辛辛逛你的藏宝阁，看上了就开价"""
        event.stop_event()
        uid, name = str(event.get_sender_id()), self._name(event)
        w = self.store.wallet(uid, name)
        p = self._p()
        count = int(w["xs_count"]) if w["xs_date"] == today() else 0
        limit = self._int("xs_daily_limit", 3)
        if limit > 0 and count >= limit:
            yield await self._f(event, f"今天已经让我巡视了 {limit} 次，明天再来。")
            return
        cd = self._int("xs_cooldown_minutes", 5) * 60
        wait = cd - (time.time() - float(w["xs_ts"] or 0))
        if cd > 0 and wait > 0:
            m, sec = int(wait // 60), int(wait % 60)
            yield await self._f(event, f"我刚看过，{m} 分 {sec} 秒后再来。" if m else f"我刚看过，{sec} 秒后再来。")
            return
        items = self.store.owned_items(uid)
        if not items:
            yield await self._f(event, T.T_XS_EMPTY)
            return
        self.store.set_field(uid, "xs_date", today())
        self.store.set_field(uid, "xs_count", count + 1)
        self.store.set_field(uid, "xs_ts", time.time())
        # 东西越多，看上点什么的概率越大
        chance = min(self._int("xs_max_pct", 90),
                     self._int("xs_base_pct", 30) + self._int("xs_per_item_pct", 6) * len(items))
        if random.randint(1, 100) > chance:
            yield await self._f(event, random.choice(T.T_XS_NOTHING))
            return
        item = line = None
        xs_tiers = self._xs_tiers()
        if random.random() * 100 < self._float("xs_judge_pct", 50):
            # 真判断：辛辛自己从最多 10 件里挑一件，定档位和倍数；哪样读不出就退回代码随机加预设台词
            pool = random.sample(items, min(10, len(items)))
            listed = [(int(x["id"]), x["name"], "，".join(v for v in (x["look"], x["truth"], x["grade"]) if v),
                       max(20, int(x["value"]))) for x in pool]
            data = await self.llm.json(event, "xunshi", T.xunshi_judge_prompt(name, listed, xs_tiers))
            tiers = {t[0]: t for t in xs_tiers}
            by_id = {int(x["id"]): x for x in pool}
            try:
                pick = by_id.get(int(data.get("id"))) if data else None
                mult = float(data.get("mult")) if data else float("nan")
            except (TypeError, ValueError):
                pick, mult = None, float("nan")
            tier = str(data.get("tier", "")).strip() if data else ""
            said = clip(data.get("line"), 100) if data else ""
            if pick is not None and tier in tiers and mult == mult and said:
                _, _, lo, hi = tiers[tier]
                item, line = pick, said
                value = max(20, int(item["value"]))
                price = max(1, int(round(value * max(lo, min(hi, mult)))))
            else:
                item = random.choice(items)
                tier, _, lo, hi = random.choices(xs_tiers, [t[1] for t in xs_tiers], k=1)[0]
                value = max(20, int(item["value"]))
                price = max(1, int(round(value * random.uniform(lo, hi))))
                line = random.choice(T.T_XS_LINE[tier]) + T.no_fee("藏品")
            if price >= 100:
                price = self._round(price, 10)
        if item is None:
            item = random.choice(items)
            tier, _, lo, hi = random.choices(xs_tiers, [t[1] for t in xs_tiers], k=1)[0]
            value = max(20, int(item["value"]))
            price = max(1, int(round(value * random.uniform(lo, hi))))
            if price >= 100:
                price = self._round(price, 10)
            text = await self.llm.text(
                event, "xunshi",
                T.xunshi_prompt(name, item["name"], item["look"], item["truth"], item["grade"], value, tier, price),
            )
            line = clip(text, 100) if text else random.choice(T.T_XS_LINE[tier]) + T.no_fee("藏品")
        minutes = max(1, self._int("xs_offer_minutes", 10))
        self._offers[uid] = {"item_id": int(item["id"]), "price": price, "expire": time.time() + minutes * 60}
        yield await self._s(event, (
            f"{line}\n"
            f"【看上了 {item['id']}号“{item['name']}”，出价 {price} 金币（估价 {value}），{minutes} 分钟内回 {p}mai 成交；"
            f"不满意就回 {p}tai 这件东西的来历故事，讲完辛辛重新定价直接买走，可能抬价也可能压价】"
        ))

    @filter.command("mai")
    async def cmd_mai(self, event: AstrMessageEvent):
        """把巡视时辛辛看上的东西卖给他"""
        event.stop_event()
        uid = str(event.get_sender_id())
        offer = self._offers.get(uid)
        if not offer:
            yield await self._f(event, f"我没在跟你谈生意，先 {self._p()}xs 让我巡视。")
            return
        if time.time() > offer["expire"]:
            self._offers.pop(uid, None)
            yield await self._f(event, "过期了，我改主意了。")
            return
        item = self.store.item(offer["item_id"])
        if item is None or item["owner"] != uid or item["status"] != "own":
            self._offers.pop(uid, None)
            yield await self._f(event, "那件东西已经不在你手上了。")
            return
        self._offers.pop(uid, None)
        self.store.update_item(item["id"], owner="辛辛拍卖行", status="sold")
        left = self.store.add_coins(uid, offer["price"])
        yield await self._s(event, f"【成交，{item['id']}号“{item['name']}”归辛辛了，到账 {offer['price']} 金币，现在有 {left}】")

    @filter.command("tai")
    async def cmd_tai(self, event: AstrMessageEvent):
        """巡视看上以后讲故事抬价：新价纯代码抽，辛辛听完圆一下，然后按新价买走"""
        event.stop_event()
        uid, name = str(event.get_sender_id()), self._name(event)
        p = self._p()
        offer = self._offers.get(uid)
        if not offer:
            yield await self._f(event, f"我没在跟你谈生意，先 {p}xs 让我巡视。")
            return
        if time.time() > offer["expire"]:
            self._offers.pop(uid, None)
            yield await self._f(event, "过期了，我改主意了。")
            return
        story = self._args(event, "tai")
        if not story:
            yield await self._f(event, f"讲故事抬价写成 {p}tai 这件东西的来历，比如 {p}tai 这是甲兄小时候用过的弹弓。")
            return
        if len(story) > self._int("tai_max_len", 100):
            yield await self._f(event, f"故事太长了，{self._int('tai_max_len', 100)} 个字以内。")
            return
        if self._hit(story, T.DANGER_KEYWORDS + T.INTIMATE_KEYWORDS + self._list("banned_keywords")):
            yield await self._f(event, T.T_REJECT_DIRTY)
            return
        item = self.store.item(offer["item_id"])
        if item is None or item["owner"] != uid or item["status"] != "own":
            self._offers.pop(uid, None)
            yield await self._f(event, "那件东西已经不在你手上了。")
            return
        old = int(offer["price"])
        lo, hi = self._float("tai_min_mult", 0.3), self._float("tai_max_mult", 3)
        new = max(1, int(round(old * random.uniform(min(lo, hi), max(lo, hi)))))
        if new >= 100:
            new = self._round(new, 10)
        data = await self.llm.json(event, "xin_tai", T.tai_prompt(name, item["name"], story, old, new))
        if data and data.get("ok") is False:
            yield await self._f(event, (clip(data.get("reply"), 80) or T.T_REJECT_DIRTY) + f"\n【这笔不算，原来的价还在，回 {p}mai 照样能卖】")
            return
        line = clip((data or {}).get("reply"), 120)
        if not line:
            pool = T.T_TAI_UP if new > old else T.T_TAI_DOWN if new < old else T.T_TAI_SAME
            line = random.choice(pool) + T.no_fee("故事")
        self._offers.pop(uid, None)
        self.store.update_item(item["id"], owner="辛辛拍卖行", status="sold")
        left = self.store.add_coins(uid, new)
        change = "抬到" if new > old else "压到" if new < old else "还是"
        yield await self._s(event, (
            f"【{name}】讲了{item['id']}号“{item['name']}”的来历：“{clip(story, 60)}”\n{line}\n"
            f"【价钱从 {old} {change} {new}，成交，{item['id']}号归辛辛了，到账 {new} 金币，现在有 {left}】"))

    # ========= 抢劫辛辛 =========

    @filter.command("rob")
    async def cmd_rob(self, event: AstrMessageEvent):
        """抢劫辛辛：比力气，赢了抢一笔，输了赔一笔"""
        event.stop_event()
        if self._is_bot(event):
            return  # 小天干们不干这种事
        uid, name = str(event.get_sender_id()), self._name(event)
        w = self.store.wallet(uid, name)
        cd = self._int("rob_cooldown_hours", 48) * 3600
        wait = cd - (time.time() - float(w["rob_ts"] or 0))
        if cd > 0 and wait > 0:
            h, m = int(wait // 3600), int(wait % 3600 // 60)
            yield await self._f(event, f"上次的账还没跟你算完呢，{h} 小时 {m} 分后再来。")
            return
        need = self._int("rob_min_coins", 5000)
        coins = int(w["coins"])
        if coins < need:
            yield await self._f(event, f"就你这点身家也想抢我？攒够 {need} 金币再来，输了好歹赔得起。")
            return
        self.store.set_field(uid, "rob_ts", time.time())
        me, xin = random.randint(1, 6), random.randint(1, 6)
        amount = random.randint(self._int("rob_min_amount", 5000), self._int("rob_max_amount", 8000))
        head = f"你使出 {me} 分力气，我使出 {xin} 分力气。"
        if me > xin:
            left = self.store.add_coins(uid, amount)
            yield await self._s(event, f"{head}\n{random.choice(T.T_ROB_WIN)}\n【抢到 {amount} 金币，现在有 {left}】")
        elif me < xin:
            # 输了最多赔到只剩保底，不会一把清零
            lost = max(0, min(amount, coins - self._int("rob_keep_floor", 1000)))
            left = self.store.add_coins(uid, -lost)
            yield await self._s(event, f"{head}\n{random.choice(T.T_ROB_LOSE)}\n【赔了 {lost} 金币，现在有 {left}】")
        else:
            yield await self._s(event, f"{head}\n{random.choice(T.T_ROB_TIE)}\n【这次谁也没拿到钱，{self._int('rob_cooldown_hours', 48)} 小时后才能再来】")
