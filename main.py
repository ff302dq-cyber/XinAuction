import asyncio
import math
import random
import re
import time

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Plain, Reply
from astrbot.api.star import Context, Star, register

from .core import texts as T
from .core.items import ALL_ITEMS, ITEMS
from .core.llm import XinLLM, clip
from .core.store import Store, today

# /auc001 500（编号和 auc 连写）走这条；/auc 001 500 走 auc 指令本身
BID_RE = re.compile(r"^\s*[/_]?\s*auc(\d+)\s+(\d+)\s*$", re.I)
ARG_BID_RE = re.compile(r"^(\d+)\s+(\d+)$")
PRIVATE_TIP = "拍卖行只在群里营业。私聊可以用 {p}cang 看藏宝阁，{p}qian 看金币。"


@register(
    "astrbot_plugin_xin_auction",
    "菌菌",
    "辛辛拍卖行：拍卖、淘宝、鉴定、求老辛施舍",
    "0.3.4",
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
        self._resumed = False

    # ========= 小工具 =========

    def _int(self, key: str, default: int) -> int:
        try:
            return int(self.config.get(key, default))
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
        mid = self._msg_id(event)
        if mid:
            return event.chain_result([Reply(id=mid), Plain(text=text)])
        return event.plain_result(text)

    @staticmethod
    def _name(event: AstrMessageEvent) -> str:
        try:
            return str(event.get_sender_name() or "").strip() or str(event.get_sender_id())
        except Exception:
            return str(event.get_sender_id())

    @staticmethod
    def _args(event: AstrMessageEvent, cmd: str) -> str:
        text = str(event.message_str or "").strip().lstrip("/").strip()
        if text.lower().startswith(cmd):
            text = text[len(cmd):]
        return text.strip()

    @staticmethod
    def _round(n: int, step: int = 10) -> int:
        return max(step, int(round(n / step)) * step)

    async def _say(self, umo: str, text: str, reply_to: str = ""):
        chain = ([Reply(id=reply_to)] if reply_to else []) + [Plain(text=text)]
        try:
            await self.context.send_message(umo, MessageChain(chain))
        except Exception as e:
            logger.warning(f"[拍卖行] 发消息失败: {e}")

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
        for a in self.store.active_auctions():
            self._schedule(int(a["id"]))

    async def initialize(self):
        self._ensure_resumed()

    async def terminate(self):
        for task in self._tasks.values():
            task.cancel()
        self._tasks.clear()
        self.store.close()

    # ========= 拍卖计时 =========

    def _schedule(self, aid: int):
        if aid in self._tasks and not self._tasks[aid].done():
            return
        self._tasks[aid] = asyncio.create_task(self._run_auction(aid))

    async def _run_auction(self, aid: int):
        try:
            while True:
                a = self.store.auction(aid)
                if a is None or a["status"] != "active":
                    return
                left = float(a["end_ts"]) - time.time()
                if left <= 0:
                    await self._settle(aid)
                    return
                if left > 60:
                    await asyncio.sleep(left - 60)
                    continue
                if not a["warned"]:
                    self.store.update_auction(aid, warned=1)
                    if a["top_uid"]:
                        await self._say(a["umo"], f"{aid:03d} 号“{a['name']}”还剩 1 分钟，当前 {a['price']} 金币（{a['top_name']}）。",
                                        a["top_msg_id"] or a["open_msg_id"])
                    else:
                        await self._say(a["umo"], f"{aid:03d} 号“{a['name']}”还剩 1 分钟，还没人出价。起拍 {a['start_price']} 金币。",
                                        a["open_msg_id"])
                await asyncio.sleep(max(0.5, left))
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"[拍卖行] 拍卖 {aid} 计时出错: {e}", exc_info=True)

    async def _settle(self, aid: int):
        a = self.store.auction(aid)
        if a is None or a["status"] != "active":
            return
        no = f"{aid:03d}"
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
            line = clip(line, 80) if line else random.choice(T.T_UNSOLD)
            await self._say(a["umo"], f"{no} 号“{a['name']}”流拍。\n{line}", a["open_msg_id"])
            return

        self._open_events.pop(aid, None)
        price, winner, winner_name = int(a["price"]), a["top_uid"], a["top_name"]
        self.store.update_auction(aid, status="done")
        lines = [f"落槌！{no} 号“{a['name']}”由 {winner_name} 以 {price} 金币拍得。"]
        if a["kind"] != "official" and a["seller_uid"]:
            fee = math.floor(price * self._int("commission_pct", 10) / 100)
            self.store.add_coins(a["seller_uid"], price - fee)
            lines.append(f"卖家 {a['seller_name']} 到账 {price - fee} 金币（我抽成 {fee}）。")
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
        lines.append(clip(remark, 160) if remark else T.t_remark(price, int(a["start_price"])))
        await self._say(a["umo"], "\n".join(lines), a["top_msg_id"] or a["open_msg_id"])

    # ========= 出价 =========

    @filter.event_message_type(filter.EventMessageType.ALL, priority=100000)
    async def on_bid_message(self, event: AstrMessageEvent):
        """接住 /auc001 500 这种编号连写的出价"""
        m = BID_RE.match(str(event.message_str or ""))
        if not m:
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
        a = self.store.auction(aid)
        no = f"{aid:03d}"
        if a is None or a["group_id"] != gid:
            yield self._r(event, f"没睡醒吧？本群没有 {no} 号拍品。")
            return
        if a["status"] != "active":
            yield self._r(event, f"{no} 号已经落槌了。")
            return
        uid, name = str(event.get_sender_id()), self._name(event)
        if uid == a["seller_uid"]:
            yield self._r(event, "自己的东西自己抬价？本公子看穿你了。")
            return
        if a["bids"] == 0:
            need = int(a["start_price"])
        else:
            step = max(self._int("min_increment_abs", 10),
                       math.ceil(int(a["price"]) * self._int("min_increment_pct", 5) / 100))
            need = int(a["price"]) + step
        if amount < need:
            yield self._r(event, f"{no} 号出价至少 {need} 金币。")
            return
        if amount > 100_000_000:
            yield self._r(event, "这个数我都懒得数。")
            return
        self.store.wallet(uid, name)
        ok, why = self.store.place_bid(aid, uid, name, amount)
        if not ok:
            if why == "poor":
                yield self._r(event, f"清醒点，你只有 {self.store.coins(uid)} 金币，出不起这个价。")
            else:
                yield self._r(event, f"{no} 号已经落槌了。")
            return
        self._bid_events[aid] = event
        self.store.update_auction(aid, top_msg_id=self._msg_id(event))
        await self._react(event, "76")  # 出价成功贴个赞，不刷屏
        ext = self._int("extend_seconds", 30)
        if float(a["end_ts"]) - time.time() < ext:
            self.store.update_auction(aid, end_ts=time.time() + ext)
            yield self._r(event, f"（{no} 号有人加价，延时 {ext} 秒）")

    # ========= 开拍 =========

    async def _quoted_text(self, event: AstrMessageEvent) -> str | None:
        for seg in getattr(event.message_obj, "message", None) or []:
            if type(seg).__name__ != "Reply":
                continue
            for attr in ("message_str", "text"):
                value = str(getattr(seg, attr, "") or "").strip()
                if value:
                    return value
            rid = getattr(seg, "id", None)
            if rid is None:
                return ""
            try:
                data = await event.bot.call_action("get_msg", message_id=int(rid))
                data = data.get("data", data) if isinstance(data, dict) else {}
                parts = data.get("message") or []
                if isinstance(parts, list):
                    text = "".join(
                        str(p.get("data", {}).get("text", "")) for p in parts
                        if isinstance(p, dict) and p.get("type") == "text"
                    ).strip()
                    if text:
                        return text
                return str(data.get("raw_message", "") or "").strip()
            except Exception:
                return ""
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
        gid = str(event.get_group_id() or "")
        if not gid:
            yield self._r(event, PRIVATE_TIP.format(p=self._p()))
            return
        uid, name = str(event.get_sender_id()), self._name(event)
        self.store.wallet(uid, name)
        if self.store.active_count(seller_uid=uid) >= self._int("max_active_per_user", 2):
            yield self._r(event, "你手上已经有拍卖在进行了，等落槌再来。")
            return

        # 拍自己的藏品
        cm = re.fullmatch(r"#\s*(\d+)|(\d+)\s*号", args)
        if cm:
            item = self.store.item(int(cm.group(1) or cm.group(2)))
            if item is None or item["owner"] != uid or item["status"] != "own":
                yield self._r(event, "你的藏宝阁里没有这件。")
                return
            if not item["appraised"]:
                yield self._r(event, f"{item['id']}号还没鉴定，先 {self._p()}jd {item['id']}。")
                return
            self.store.update_item(item["id"], status="escrow")
            base = max(10, int(item["value"]))
            start = self._round(random.randint(base // 2, base))
            async for r in self._open(event, kind="collection", name=item["name"],
                                      comment=f"藏品{item['id']}号，估价 {item['value']} 金币。",
                                      seller_uid=uid, seller_name=name, item_id=item["id"],
                                      start=start):
                yield r
            return

        quoted = await self._quoted_text(event)
        is_quote = quoted is not None and not args
        content = quoted if is_quote else args
        if not content:
            yield self._r(event, f"拍什么？发 {self._p()}auc 物品，或者引用一条消息再发 {self._p()}auc。")
            return
        if len(content) > self._int("item_max_len", 40) and not is_quote:
            yield self._r(event, f"拍品描述太长了，{self._int('item_max_len', 40)} 个字以内。")
            return
        if any(k and k in content for k in self._list("banned_keywords")):
            yield self._r(event, T.T_REJECT_DIRTY)
            return

        item_name, comment = None, None
        if self.config.get("review_with_llm", True):
            data = await self.llm.json(event, "auction_review",
                                       T.review_prompt(name, clip(content, 200), is_quote))
            if data is not None:
                if data.get("accept") is False:
                    yield self._r(event, clip(data.get("comment"), 80) or T.T_REJECT_NONSENSE)
                    return
                item_name = clip(data.get("name"), 20).strip("“”【】") or None
                comment = clip(data.get("comment"), 60) or None
        if not item_name:
            item_name = f"一句“{clip(content, 14)}”" if is_quote else clip(content, 30)
        comment = comment or random.choice(T.T_RECEIVE)
        start = self._round(random.randint(self._int("user_start_min", 50), self._int("user_start_max", 500)))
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
            yield self._r(event, "我的货架都摆满了，先把手上的拍完。")
            return
        uid = str(event.get_sender_id())
        cd = self._int("official_cooldown_minutes", 10) * 60
        if time.time() - self._official_cd.get(uid, 0) < cd:
            left = int(cd - (time.time() - self._official_cd[uid]))
            yield self._r(event, f"刚开过一场，{left // 60 + 1} 分钟后再来。")
            return
        self._official_cd[uid] = time.time()
        self.store.wallet(uid, self._name(event))

        origin = random.choice(self._list("tiangan_pool") or ["神秘人"])
        name = comment = None
        if random.randint(1, 100) <= self._int("official_ai_probability", 30):
            data = await self.llm.json(event, "auction_official", T.official_item_prompt(origin))
            if data:
                name, comment = clip(data.get("name"), 20).strip("“”【】") or None, clip(data.get("comment"), 60) or None
        if not name:
            name = random.choice(self._official_pool())
            # 庚金的磨刀石这种自带主人的，原主人就跟着物品走
            owner = next((t for t in self._list("tiangan_pool") if name.startswith(t)), None)
            if owner:
                origin = owner
        comment = comment or random.choice(T.T_OFFICIAL).format(origin=origin)
        start = self._round(random.randint(self._int("official_start_min", 100),
                                           self._int("official_start_max", 1500)))
        async for r in self._open(event, kind="official", name=name, comment=comment,
                                  seller_uid="", seller_name="辛辛拍卖行", origin=origin, start=start):
            yield r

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
        no = f"{aid:03d}"
        head = "辛辛拍卖行官方拍品" if kind == "official" else f"收到 {seller_name} 的拍品"
        yield self._r(event,
            f"{head}，编号 {no}：“{name}”\n{comment}\n"
            f"起拍价 {start} 金币，{minutes} 分钟后落槌。出价发 {self._p()}auc{no} 价格"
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
        limit = self._int("tb_daily_limit", 5)
        count = int(w["tb_count"]) if w["tb_date"] == today() else 0
        if limit > 0 and count >= limit:
            yield self._r(event, f"今天已经淘了 {limit} 次，明天再来。")
            return
        cost = self._int("tb_cost", 200)
        if not self.store.try_spend(uid, cost):
            yield self._r(event, f"淘一次要 {cost} 金币，你只有 {self.store.coins(uid)}。")
            return
        self.store.set_field(uid, "tb_date", today())
        self.store.set_field(uid, "tb_count", count + 1)

        grade, value = T.roll_grade()
        category = random.choice(T.CATEGORIES)
        seed = random.choice(ITEMS[category])
        data = await self.llm.json(event, "treasure_draw", T.treasure_prompt(category, grade, value, seed)) or {}
        item_name = clip(data.get("name"), 15).strip("“”【】") or clip(seed, 15)
        look = clip(data.get("look"), 50) or "灰扑扑的，看不出名堂。"
        truth = clip(data.get("truth"), 50) or f"一件{grade}"
        iid = self.store.add_item(uid, item_name, look=look, truth=truth, grade=grade,
                                  value=value, appraised=False, source="tb")
        yield self._r(event, 
            f"{name} 花 {cost} 金币淘到一件宝物 {iid}号：{item_name}\n{look}\n"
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
            yield self._r(event, f"你手上没有待鉴定的宝物，先 {self._p()}tb 淘一件。")
            return
        if item["owner"] != uid:
            yield self._r(event, "这不是你的东西，我只给物主掌眼。")
            return
        if item["appraised"]:
            if item["truth"]:
                yield self._r(event, f"{item['id']}号已经鉴定过了：{item['truth']}，估价 {item['value']} 金币。")
            else:
                yield self._r(event, f"{item['id']}号“{item['name']}”是拍来的，不用鉴定，估价按成交价 {item['value']} 金币。")
            return
        text = await self.llm.text(
            event, "treasure_appraise",
            T.appraise_prompt(name, item["name"], item["look"], item["truth"], item["grade"], int(item["value"])),
        )
        self.store.update_item(item["id"], appraised=1)
        ratio = self._int("sell_ratio", 60)
        yield self._r(event, 
            f"{clip(text, 200) if text else T.T_APPRAISE.get(item['grade'], '')}\n"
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
            yield self._r(event, f"发 {self._p()}sell 藏品编号，只能卖你自己的藏品。")
            return
        if not item["appraised"]:
            yield self._r(event, f"{item['id']}号还没鉴定，我可不收来路不明的东西。先 {self._p()}jd {item['id']}。")
            return
        pay = math.floor(int(item["value"]) * self._int("sell_ratio", 60) / 100)
        self.store.update_item(item["id"], owner="辛辛拍卖行", status="sold")
        left = self.store.add_coins(uid, pay)
        yield self._r(event, f"{item['id']}号“{item['name']}”我收了，{pay} 金币拿去。你现在有 {left} 金币。")

    # ========= 查看 =========

    @filter.command("qian")
    async def cmd_qian(self, event: AstrMessageEvent):
        """看自己的金币（群聊私聊都能用）"""
        event.stop_event()
        uid = str(event.get_sender_id())
        w = self.store.wallet(uid, self._name(event))
        yield self._r(event, f"{w['name']} 现有 {w['coins']} 金币。")

    @filter.command("cang")
    async def cmd_cang(self, event: AstrMessageEvent):
        """藏宝阁（群聊私聊都能用）"""
        event.stop_event()
        uid = str(event.get_sender_id())
        w = self.store.wallet(uid, self._name(event))
        items = self.store.items_of(uid)
        lines = [f"{w['name']} 的藏宝阁　金币：{w['coins']}"]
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
        yield self._r(event, "\n".join(lines))

    @filter.command("rich")
    async def cmd_rich(self, event: AstrMessageEvent):
        """富豪榜：金币 + 已鉴定藏品估值"""
        event.stop_event()
        if not event.get_group_id():
            yield self._r(event, PRIVATE_TIP.format(p=self._p()))
            return
        rows = self.store.rich_list(10)
        if not rows:
            yield self._r(event, "还没有人来过我的拍卖行。")
            return
        lines = ["辛辛拍卖行-富豪榜"]
        for i, r in enumerate(rows, 1):
            total = int(r["coins"]) + int(r["treasure"])
            lines.append(f"{i}. {r['name']}　{total}（金币 {r['coins']}＋藏品 {r['treasure']}）")
        yield self._r(event, "\n".join(lines))

    # ========= 救济 / 求老辛 =========

    @filter.command("jiuji")
    async def cmd_jiuji(self, event: AstrMessageEvent):
        """救济金：快破产时每天领一次"""
        event.stop_event()
        if not event.get_group_id():
            yield self._r(event, PRIVATE_TIP.format(p=self._p()))
            return
        uid = str(event.get_sender_id())
        w = self.store.wallet(uid, self._name(event))
        line = self._int("jiuji_threshold", 100)
        if int(w["coins"]) >= line:
            yield self._r(event, f"你还有 {w['coins']} 金币，这可不叫穷。低于 {line} 再来领救济。")
            return
        if w["jiuji_date"] == today():
            yield self._r(event, "今天已经领过了。")
            return
        self.store.set_field(uid, "jiuji_date", today())
        left = self.store.add_coins(uid, self._int("jiuji_amount", 500))
        yield self._r(event, f"救济金 {self._int('jiuji_amount', 500)} 金币到账，现在有 {left}。省着点花。")

    @filter.command("qiu")
    async def cmd_qiu(self, event: AstrMessageEvent):
        """求求老辛：有概率施舍金币。给不给、给多少由代码决定，模型只负责演"""
        event.stop_event()
        if not event.get_group_id():
            yield self._r(event, PRIVATE_TIP.format(p=self._p()))
            return
        uid, name = str(event.get_sender_id()), self._name(event)
        w = self.store.wallet(uid, name)
        cd = self._int("qiu_cooldown_hours", 24) * 3600
        if time.time() - float(w["qiu_ts"]) < cd:
            left = cd - (time.time() - float(w["qiu_ts"]))
            yield self._r(event, f"刚求过又要，当我是ATM呢？{int(left // 3600)} 小时 {int(left % 3600 // 60)} 分钟后再来。")
            return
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
            yield self._r(event, T.T_QIU_NOFEE)
            return
        if give:
            left = self.store.add_coins(uid, give)
            yield self._r(event, f"{clip(text, 120)}\n【辛辛扔给你 {give} 金币，现在有 {left}】")
        else:
            yield self._r(event, clip(text, 120))
