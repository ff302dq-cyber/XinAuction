# core/store.py
"""辛辛拍卖行的数据：钱包、藏品、拍卖。全部存 SQLite，bot 重启后拍卖能接着走。"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

PLUGIN_NAME = "astrbot_plugin_xin_auction"


def default_db_path() -> Path:
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

        return Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME / "auction.db"
    except Exception:
        pass
    try:
        from astrbot.api.star import StarTools

        return Path(StarTools.get_data_dir(PLUGIN_NAME)) / "auction.db"
    except Exception:
        pass
    return Path(__file__).resolve().parent.parent / "_data" / "auction.db"


def today() -> str:
    return time.strftime("%Y-%m-%d")


SCHEMA = """
CREATE TABLE IF NOT EXISTS wallet (
    uid TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    coins INTEGER NOT NULL,
    jiuji_date TEXT NOT NULL DEFAULT '',
    qiu_ts REAL NOT NULL DEFAULT 0,
    tb_date TEXT NOT NULL DEFAULT '',
    tb_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner TEXT NOT NULL,
    name TEXT NOT NULL,
    look TEXT NOT NULL DEFAULT '',
    truth TEXT NOT NULL DEFAULT '',
    grade TEXT NOT NULL DEFAULT '',
    value INTEGER NOT NULL DEFAULT 0,
    appraised INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'own',
    source TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS auctions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id TEXT NOT NULL,
    umo TEXT NOT NULL,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    comment TEXT NOT NULL DEFAULT '',
    seller_uid TEXT NOT NULL DEFAULT '',
    seller_name TEXT NOT NULL DEFAULT '',
    origin TEXT NOT NULL DEFAULT '',
    item_id INTEGER,
    start_price INTEGER NOT NULL,
    price INTEGER NOT NULL DEFAULT 0,
    top_uid TEXT NOT NULL DEFAULT '',
    top_name TEXT NOT NULL DEFAULT '',
    bids INTEGER NOT NULL DEFAULT 0,
    end_ts REAL NOT NULL,
    warned INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active',
    created REAL NOT NULL
);
"""


class Store:
    def __init__(self, path: Path | None = None, start_coins: int = 5000):
        self.path = Path(path or default_db_path())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.start_coins = start_coins
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(self.path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.executescript(SCHEMA)
            # 0.3.2 新增：开拍那条消息、当前最高价那条消息的 id，发公告时引用它们
            for col in ("open_msg_id", "top_msg_id"):
                try:
                    self._db.execute(f"ALTER TABLE auctions ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
                except sqlite3.OperationalError:
                    pass
            self._db.commit()

    def close(self):
        with self._lock:
            self._db.close()

    def _q(self, sql: str, args=()):
        with self._lock:
            cur = self._db.execute(sql, args)
            self._db.commit()
            return cur

    # ========= 钱包 =========

    def wallet(self, uid: str, name: str = "") -> sqlite3.Row:
        uid = str(uid)
        with self._lock:
            row = self._db.execute("SELECT * FROM wallet WHERE uid=?", (uid,)).fetchone()
            if row is None:
                self._db.execute(
                    "INSERT INTO wallet(uid, name, coins) VALUES(?,?,?)",
                    (uid, name or uid, self.start_coins),
                )
                self._db.commit()
            elif name and row["name"] != name:
                self._db.execute("UPDATE wallet SET name=? WHERE uid=?", (name, uid))
                self._db.commit()
            return self._db.execute("SELECT * FROM wallet WHERE uid=?", (uid,)).fetchone()

    def coins(self, uid: str) -> int:
        return int(self.wallet(uid)["coins"])

    def add_coins(self, uid: str, delta: int) -> int:
        self.wallet(uid)
        self._q("UPDATE wallet SET coins = coins + ? WHERE uid=?", (int(delta), str(uid)))
        return self.coins(uid)

    def try_spend(self, uid: str, amount: int) -> bool:
        """余额够就扣，不够返回 False"""
        self.wallet(uid)
        cur = self._q(
            "UPDATE wallet SET coins = coins - ? WHERE uid=? AND coins >= ?",
            (int(amount), str(uid), int(amount)),
        )
        return cur.rowcount == 1

    def set_field(self, uid: str, field: str, value):
        assert field in {"jiuji_date", "qiu_ts", "tb_date", "tb_count"}
        self.wallet(uid)
        self._q(f"UPDATE wallet SET {field}=? WHERE uid=?", (value, str(uid)))

    def rich_list(self, limit: int = 10) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(
                """SELECT w.uid, w.name, w.coins,
                          COALESCE((SELECT SUM(value) FROM items i
                                    WHERE i.owner=w.uid AND i.status='own' AND i.appraised=1), 0) AS treasure
                   FROM wallet w ORDER BY (w.coins + treasure) DESC LIMIT ?""",
                (limit,),
            ).fetchall()

    # ========= 藏品 =========

    def add_item(self, owner, name, *, look="", truth="", grade="", value=0,
                 appraised=True, source="") -> int:
        cur = self._q(
            """INSERT INTO items(owner, name, look, truth, grade, value, appraised, source, created)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (str(owner), name, look, truth, grade, int(value), 1 if appraised else 0,
             source, time.time()),
        )
        return int(cur.lastrowid)

    def item(self, item_id: int) -> sqlite3.Row | None:
        with self._lock:
            return self._db.execute("SELECT * FROM items WHERE id=?", (int(item_id),)).fetchone()

    def items_of(self, owner: str, limit: int = 20) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(
                "SELECT * FROM items WHERE owner=? AND status IN ('own','escrow') ORDER BY id DESC LIMIT ?",
                (str(owner), limit),
            ).fetchall()

    def latest_unappraised(self, owner: str) -> sqlite3.Row | None:
        with self._lock:
            return self._db.execute(
                "SELECT * FROM items WHERE owner=? AND appraised=0 AND status='own' ORDER BY id DESC LIMIT 1",
                (str(owner),),
            ).fetchone()

    def update_item(self, item_id: int, **fields):
        allowed = {"owner", "name", "value", "appraised", "status", "truth", "look", "grade"}
        sets = ", ".join(f"{k}=?" for k in fields if k in allowed)
        if not sets:
            return
        args = [fields[k] for k in fields if k in allowed] + [int(item_id)]
        self._q(f"UPDATE items SET {sets} WHERE id=?", args)

    # ========= 拍卖 =========

    def create_auction(self, **a) -> int:
        cur = self._q(
            """INSERT INTO auctions(group_id, umo, kind, name, comment, seller_uid, seller_name,
                                    origin, item_id, start_price, end_ts, created, open_msg_id)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (a["group_id"], a["umo"], a["kind"], a["name"], a.get("comment", ""),
             a.get("seller_uid", ""), a.get("seller_name", ""), a.get("origin", ""),
             a.get("item_id"), int(a["start_price"]), float(a["end_ts"]), time.time(),
             str(a.get("open_msg_id", "") or "")),
        )
        return int(cur.lastrowid)

    def auction(self, auction_id: int) -> sqlite3.Row | None:
        with self._lock:
            return self._db.execute("SELECT * FROM auctions WHERE id=?", (int(auction_id),)).fetchone()

    def active_auctions(self) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute("SELECT * FROM auctions WHERE status='active'").fetchall()

    def active_count(self, *, seller_uid: str | None = None, group_id: str | None = None,
                     kind: str | None = None) -> int:
        sql, args = "SELECT COUNT(*) FROM auctions WHERE status='active'", []
        if seller_uid is not None:
            sql += " AND seller_uid=?"
            args.append(str(seller_uid))
        if group_id is not None:
            sql += " AND group_id=?"
            args.append(str(group_id))
        if kind is not None:
            sql += " AND kind=?"
            args.append(kind)
        with self._lock:
            return int(self._db.execute(sql, args).fetchone()[0])

    def update_auction(self, auction_id: int, **fields):
        allowed = {"price", "top_uid", "top_name", "bids", "end_ts", "warned", "status", "top_msg_id", "open_msg_id"}
        sets = ", ".join(f"{k}=?" for k in fields if k in allowed)
        if not sets:
            return
        args = [fields[k] for k in fields if k in allowed] + [int(auction_id)]
        self._q(f"UPDATE auctions SET {sets} WHERE id=?", args)

    def place_bid(self, auction_id: int, uid: str, name: str, amount: int) -> tuple[bool, str]:
        """出价：钱先冻结在拍卖行，被人超过就原路退回。返回 (成功?, 失败原因)"""
        with self._lock:
            a = self.auction(auction_id)
            if a is None or a["status"] != "active":
                return False, "closed"
            prev_uid, prev_price = a["top_uid"], int(a["price"])
            # 自己加价：先把自己之前冻结的钱算回来
            refund_self = prev_price if prev_uid == str(uid) else 0
            if self.coins(uid) + refund_self < amount:
                return False, "poor"
            if refund_self:
                self.add_coins(uid, refund_self)
            elif prev_uid:
                self.add_coins(prev_uid, prev_price)
            if not self.try_spend(uid, amount):  # 理论上不会发生
                return False, "poor"
            self.update_auction(auction_id, price=amount, top_uid=str(uid), top_name=name,
                                bids=int(a["bids"]) + 1)
            return True, ""
