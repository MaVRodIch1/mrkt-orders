"""
Points farming for @mrkt events (Happy New Gifts: +1 point per gift purchase).

One deal = buy the cheapest listed gift and sell it straight into someone's buy order:
  - look at the cheapest listings (all collections or the chosen ones);
  - for each, find the best foreign order that accepts that gift
    (same collection, model/backdrop/symbol either "any" or equal, transfer lock ok);
  - deal cost = listing price - order price × (1 - sales fee);
  - take the cheapest deal within the per-deal loss limit, buy it, fill the order.

If the order is gone by the time the gift is ours, the gift is kept and offered to
orders again on the next passes; after a few failed passes it can be listed at the
price it was bought for (only the fee is lost when it sells).

Stops at the target points (read from the event leaderboard), when the total loss
reaches the budget, or when the event ends. Gifts that already went through this
account are never bought again: a repeat deal with the same gift gives no point.

State lives in farm.json next to the project.
"""
import json
import math
import random
import time
from datetime import datetime, timezone
from pathlib import Path

from . import config
from .client import MrktClient, from_nano, parse_time, to_nano

FILE = config.ROOT / "farm.json"
LEADERBOARD = "playhub_happy_new_gifts_tournament"
EVENT_END = "2026-12-14T14:30:00Z"

# The cheapest gift collections on @mrkt (floor ~7.2 TON in December 2026).
CHEAP_COLLECTIONS = ("Xmas Stocking", "Easter Egg", "Lol Pop", "Lunar Snake",
                     "Snake Box", "Instant Ramen")
MIN_INTERVAL = 20
VERSION = 4

DEFAULTS = {
    "target": 310,          # stop at this many event points
    "budget": 60.0,         # TON: max total loss (fees + spread) for the whole run
    "max_price": 7.5,       # TON: never buy a gift dearer than this
    "max_loss": 0.2,        # TON: max loss per deal (2 % fee on a 7.2 TON gift is 0.145)
    "collections": list(CHEAP_COLLECTIONS),  # [] = all; names or titles
    "interval": 20,         # seconds between deals: random 20–26 s
    "list_fallback": True,  # unsold gift after LIST_AFTER passes -> list at cost
    "transferable_only": True,  # skip locked gifts: @mrkt froze their sale money till unlock
    "hold_min": 0,          # minutes to keep a bought gift before selling it into an order
    "max_held": 10,         # pause buying while this many gifts wait to be sold
    "leaderboard": LEADERBOARD,
    "running": False,
    "notify": "some",       # all | some (every 10th deal) | off
}
LIST_AFTER = 10
SALE_COOLDOWN = 65      # @mrkt: CANNOT_LIST_GIFTS = "wait a minute" after buying
COOLDOWN_MAX = 900      # still refused after 15 min -> count as a failed try
IDLE_FIRST = 300        # no deals for 5 min -> say why
IDLE_REPEAT = 900       # ...and again every 15 min while it lasts
REPORT_EVERY = 3600     # progress report every hour
SCAN_PAGES = 2          # 2 × 20 cheapest listings per pass
MAX_BOOKS = 6           # order books fetched per pass (one per collection)


def _stats():
    return {"deals": 0, "spent": 0, "received": 0, "points": None,
            "start_points": None, "finish": None, "started": None}


# ── storage ──────────────────────────────────────────────────────────────────

# What "apply to all accounts" copies; the rest (stats, traded, held, running) is per account.
SETTINGS = ("target", "budget", "max_price", "max_loss", "collections", "interval",
            "list_fallback", "transferable_only", "hold_min", "max_held", "notify")


def load(file=None) -> dict:
    """Settings and state from farm.json, or from an account's own file."""
    file = file or FILE
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data = data if isinstance(data, dict) else {}
    version = int(data.get("version") or 1)
    if version < 2:
        # v1 defaults (5 TON max, 0.15 loss, all collections) can't buy ~7.2 TON gifts
        for k in ("budget", "max_price", "max_loss", "collections", "interval"):
            data.pop(k, None)
    if version < 3:
        data.pop("max_held", None)      # 3 is too few once gifts are held for minutes
    if version < 4:
        data.pop("hold_min", None)      # the freeze came from transfer-locked gifts, not timing
    out = {**DEFAULTS, **data, "version": VERSION, "_file": str(file)}
    out["stats"] = {**_stats(), **(out.get("stats") or {})}
    out["traded"] = list(out.get("traded") or [])
    out["held"] = dict(out.get("held") or {})
    return out


def save(cfg: dict):
    file = Path(cfg.get("_file") or FILE)
    file.parent.mkdir(parents=True, exist_ok=True)
    data = {k: v for k, v in cfg.items() if k != "_file"}
    file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def reset_stats(cfg: dict):
    """New run: counters from zero. Traded ids and held gifts are kept; the held gifts
    are already paid for, so they count as spent — otherwise loss() would come out
    negative by their price and the budget would stop guarding."""
    cfg["stats"] = _stats()
    cfg["stats"]["spent"] = sum(int(h.get("cost") or 0) for h in cfg["held"].values())


# ── helpers ──────────────────────────────────────────────────────────────────

def as_dict(x) -> dict:
    """API answers are not always the shape the web app suggests: never .get() a list."""
    if isinstance(x, dict):
        return x
    if isinstance(x, list) and len(x) == 1 and isinstance(x[0], dict):
        return x[0]
    return {}


def as_list(x, key: str) -> tuple[list, str | None]:
    """A page of items: {key: [...], cursor} or a bare list. -> (dict items, cursor)."""
    if isinstance(x, dict):
        items, cursor = x.get(key) or [], x.get("cursor")
    elif isinstance(x, list):
        items, cursor = x, None
    else:
        items, cursor = [], None
    return [i for i in items if isinstance(i, dict)], cursor


def gift_title(g: dict) -> str:
    name = g.get("title") or g.get("collectionTitle") or g.get("collectionName") or "?"
    num = g.get("number")
    model = g.get("modelTitle") or g.get("modelName")
    return f"{name}{f' #{num}' if num else ''}{f' ({model})' if model else ''}"


def _date(v):
    return parse_time(v)


def transfer_locked(g: dict) -> bool:
    d = _date(g.get("nextTransferDate"))
    return bool(d and d > datetime.now(timezone.utc))


def gift_locked(g: dict) -> bool:
    """Transfer lock (e.g. gifts brought in from Tonnel: «4д 15ч 🔒»). Selling such a gift
    froze the money until the lock ended, so the farm buys only gifts without one."""
    if transfer_locked(g) or g.get("isLocked") or g.get("isLockedForSale"):
        return True
    d = _date(g.get("unlockDate"))
    return bool(d and d > datetime.now(timezone.utc))


def norm_fee(v) -> float | None:
    """salesFee may come as 0.02, 2 (%) or 200 (basis points)."""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return None
    if v < 1:
        return v
    if v <= 100:
        return v / 100
    return v / 10000


def accepts(order: dict, g: dict, skip=frozenset()) -> bool:
    """Would this buy order take this gift? skip: order ids of our other accounts."""
    if order.get("isMine") or order.get("id") in skip:
        return False
    if not MrktClient.is_active(order):
        return False
    if order.get("collectionName") != g.get("collectionName"):
        return False
    for k in ("modelName", "backdropName", "symbolName"):
        if order.get(k) and order.get(k) != g.get(k):
            return False
    if order.get("isTransferable") and transfer_locked(g):
        return False
    return True


def best_order(book: list, g: dict, skip=frozenset()) -> dict | None:
    best = None
    for o in book:
        if accepts(o, g, skip) and (best is None or
                              int(o["priceMaxNanoTONs"]) > int(best["priceMaxNanoTONs"])):
            best = o
    return best


def loss(cfg: dict) -> int:
    """Realised loss in nanoTON: paid for closed deals minus what came back."""
    st = cfg["stats"]
    inflight = sum(int(h.get("cost") or 0) for h in cfg["held"].values())
    return int(st["spent"]) - int(st["received"]) - inflight


def summary(cfg: dict) -> str:
    st = cfg["stats"]
    pts = st.get("points")
    pts_s = "?" if pts is None else str(pts)
    lost = from_nano(loss(cfg))
    per = f", ≈{abs(lost) / st['deals']:.3f} TON за сделку" if st["deals"] else ""
    money = (f"Потрачено на комиссии и спред: {lost:.3f} TON из {cfg['budget']:g}{per}"
             if lost >= 0 else f"Заработано на сделках: {-lost:.3f} TON{per}")
    held = len(cfg["held"])
    return (f"Баллы: {pts_s} / {cfg['target']}\n"
            f"Сделок: {st['deals']}\n"
            + money
            + (f"\nВ руках непроданных подарков: {held}" if held else ""))


def held_text(cfg: dict, limit: int = 10) -> str:
    """The gifts bought and not sold yet, with why each one is still here."""
    now = time.time()
    lines = []
    for h in list(cfg["held"].values()):
        title = h.get("title") or "?"
        cost = from_nano(int(h.get("cost") or 0))
        if h.get("listed"):
            why = f"выставлен за {from_nano(int(h['listed'])):g} TON, жду покупателя"
        elif float(h.get("ready_at") or 0) > now:
            since = now - float(h.get("cooldown_since") or now)
            why = (f"@mrkt не даёт продать уже {int(since // 60)} мин, пробую снова через "
                   f"{int(float(h['ready_at']) - now) + 1} с" if since >= 120 else
                   f"@mrkt разрешит продать через {int(float(h['ready_at']) - now) + 1} с")
        elif h.get("last_error"):
            why = f"попыток {h.get('tries') or 0}: {h['last_error'][:80]}"
        elif h.get("tries"):
            why = f"попыток {h['tries']}: нет ордера с потерей до {cfg['max_loss']:g} TON"
        else:
            why = "продам на следующем проходе"
        lines.append(f"• {title} (куплен за {cost:g}) — {why}")
    if not lines:
        return ""
    more = f"\n…и ещё {len(lines) - limit}" if len(lines) > limit else ""
    return "\n".join(lines[:limit]) + more


def no_money_text(bal: int, raw: dict) -> str:
    fields = ", ".join(f"{k} {from_nano(v):g}" for k, v in raw.items()
                       if isinstance(v, (int, float)) and not isinstance(v, bool))
    return (f"🏁 @mrkt говорит, что свободных TON на балансе этого аккаунта {from_nano(bal):.3f} — "
            "на покупку подарка не хватает, фарм остановлен.\n"
            f"Ответ @mrkt: {fields or 'пусто'}.\n\n"
            "Учитываются только TON на балансе внутри @mrkt этого аккаунта (в мини-приложении: "
            "Профиль → баланс). TON в кошельке (Telegram Wallet, Tonkeeper) не считаются — внеси их "
            "в @mrkt кнопкой пополнения. TON, занятые в выставленных ордерах, тоже не свободны. "
            "После пополнения запусти фарм снова.")


def settings_text(cfg: dict) -> str:
    cols = ", ".join(cfg["collections"]) if cfg["collections"] else "все"
    return (f"🎯 Цель: {cfg['target']} баллов\n"
            f"💸 Бюджет на потери: {cfg['budget']:g} TON\n"
            f"🏷 Макс. цена подарка: {cfg['max_price']:g} TON\n"
            f"📉 Макс. потеря на сделке: {cfg['max_loss']:g} TON\n"
            f"🗂 Коллекции: {cols}\n"
            f"⏱ Пауза между сделками: {cfg['interval']}–{int(cfg['interval']) * 1.3:.0f} с (случайно)\n"
            f"🔓 Только передаваемые (без замка): {'да' if cfg.get('transferable_only', True) else 'нет'}\n"
            f"⌛ Держать подарок перед продажей: {cfg['hold_min']:g} мин\n"
            f"📦 Не покупать, пока непроданных: {cfg['max_held']}\n"
            f"🏪 Непроданное выставлять за цену покупки: "
            f"{'да' if cfg['list_fallback'] else 'нет'}")


# ── the farmer ───────────────────────────────────────────────────────────────

class Done(Exception):
    """Farming finished (target, budget, event end). The message says why."""


class Farm:
    """others() -> {"gifts": ids, "orders": ids} of our other accounts: never trade with
    them. claim(gift_id) -> False if another of our accounts is buying that gift."""

    def __init__(self, cl, cfg: dict, notify=None, others=None, claim=None):
        self.cl = cl
        self.cfg = cfg
        self.notify = notify or (lambda text, kind: print(text))
        self.others = others or (lambda: {"gifts": set(), "orders": set()})
        self.claim = claim or (lambda gid: True)
        self.skip_orders: set = set()
        self.ghosts: list = []
        self.fee = 0.02
        self.min_sale = None
        self._books: dict = {}
        self.scan = {"gifts": 0, "matched": 0}
        self.first_pass = True
        self.idle_since = None
        self.idle_sent = 0.0
        self.report_at = time.time()
        self.report_deals = int(cfg["stats"].get("deals") or 0)
        try:
            me = as_dict(cl.me())
            fee = norm_fee(me.get("salesFee"))
            conf = as_dict(cl.configs())
            self.fee = fee or norm_fee(conf.get("salesFee")) or 0.02
            if conf.get("minSalePrice"):
                self.min_sale = int(conf["minSalePrice"])
        except RuntimeError:
            pass
        self.collections = self.resolve(cfg["collections"])
        st = cfg["stats"]
        if not st.get("started"):
            st["started"] = time.time()

    def resolve(self, wanted) -> list:
        """Collection titles or names -> internal names ("Lol Pop" -> "LolPop")."""
        if not wanted:
            return []
        try:
            known, _ = as_list(self.cl.collections(), "collections")
        except RuntimeError:
            return list(wanted)
        key = lambda v: "".join(str(v or "").lower().split())  # noqa: E731
        index = {}
        for c in known:
            if isinstance(c, dict) and c.get("name"):
                index[key(c["name"])] = c["name"]
                if c.get("title"):
                    index[key(c["title"])] = c["name"]
        out = [index[key(w)] for w in wanted if key(w) in index]
        missing = [w for w in wanted if key(w) not in index]
        if missing:
            self.notify(f"⚠️ Не нашёл коллекции: {', '.join(missing)}", "error")
        if not out:
            raise Done("🏁 Ни одной из заданных коллекций нет в @mrkt — поправь список.")
        return out

    # points / limits

    def refresh_points(self):
        st = self.cfg["stats"]
        try:
            lb = as_dict(self.cl.leaderboard(self.cfg.get("leaderboard") or LEADERBOARD))
        except RuntimeError as e:
            self.notify(f"⚠️ Не удалось прочитать баллы ивента: {e}", "error")
            return
        me = as_dict(lb.get("me"))
        if isinstance(me.get("points"), (int, float)):
            st["points"] = int(me["points"])
            if st.get("start_points") is None:
                st["start_points"] = st["points"]
        finish = as_dict(lb.get("timeRange")).get("finishAt") or lb.get("finishAt")
        if finish:
            st["finish"] = finish

    def check_stop(self):
        cfg, st = self.cfg, self.cfg["stats"]
        if st.get("points") is not None and st["points"] >= int(cfg["target"]):
            raise Done(f"🏁 Цель достигнута: {st['points']} баллов.")
        end = _date(st.get("finish") or EVENT_END)
        if end and datetime.now(timezone.utc) >= end:
            raise Done("🏁 Ивент закончился.")
        if loss(cfg) >= to_nano(cfg["budget"]):
            raise Done(f"🏁 Бюджет на потери исчерпан ({from_nano(loss(cfg)):.3f} TON).")

    # market data

    def book(self, collection: str) -> list:
        hit = self._books.get(collection)
        if hit and time.time() - hit[0] < 30:
            return hit[1]
        data = [o for o in self.cl.orders(collection, pages=2) or [] if isinstance(o, dict)]
        self._books[collection] = (time.time(), data)
        return data

    def proceeds(self, order: dict) -> int:
        return int(int(order["priceMaxNanoTONs"]) * (1 - self.fee))

    def candidates(self) -> list:
        """(cost, gift, order) for the cheapest listings, best deal first."""
        cfg = self.cfg
        max_price = to_nano(cfg["max_price"])
        other = self.others()
        self.skip_orders = set(other.get("orders") or ())
        traded = set(cfg["traded"]) | set(cfg["held"]) | set(other.get("gifts") or ())
        gifts, cursor = [], ""
        for _ in range(SCAN_PAGES):
            batch, cursor = as_list(self.cl.saling(
                self.collections, count=20, cursor=cursor,
                transferable=bool(cfg.get("transferable_only", True))), "gifts")
            gifts.extend(batch)
            if not cursor or len(batch) < 20 or \
                    int(batch[-1].get("salePrice") or 0) > max_price:
                break
        gifts = [g for g in gifts if g.get("id") and g.get("salePrice")
                 and not g.get("isMine") and g["id"] not in traded
                 and int(g["salePrice"]) <= max_price
                 and not (cfg.get("transferable_only", True) and gift_locked(g))]
        self.scan = {"gifts": len(gifts), "matched": 0}
        out, books = [], 0
        for g in gifts:
            c = g.get("collectionName")
            if c not in self._books or time.time() - self._books[c][0] >= 30:
                if books >= MAX_BOOKS:
                    continue
                books += 1
            o = best_order(self.book(c), g, self.skip_orders)
            if o:
                out.append((int(g["salePrice"]) - self.proceeds(o), g, o))
        out.sort(key=lambda x: (x[0], int(x[1]["salePrice"])))
        self.scan["matched"] = len(out)
        return out

    # selling what we hold

    def sell(self, gid: str, h: dict, order: dict) -> bool:
        try:
            self.cl.fill_order(order["id"], [gid])
        except RuntimeError as e:
            h["last_error"] = str(e)[:200]
            if "CANNOT_LIST_GIFTS" in str(e):
                # Just bought: @mrkt lets it be sold only after about a minute.
                h["ready_at"] = time.time() + SALE_COOLDOWN
                h.setdefault("cooldown_since", time.time())
            else:
                self._books.pop(order.get("collectionName"), None)
            return False
        got = self.proceeds(order)
        self.cfg["stats"]["received"] += got
        self.cfg["held"].pop(gid, None)
        return True

    def owns(self, gid) -> bool | None:
        """Is the gift ours now? True / False as @mrkt says, None if it cannot tell.
        «No» is asked twice: right after a purchase the answer may lag."""
        mine = None
        for attempt in range(2):
            try:
                mine = as_dict(self.cl.gift(gid)).get("isMine")
            except RuntimeError:
                return None
            if mine is not False:
                break
            if attempt == 0:
                time.sleep(2)
        return mine if isinstance(mine, bool) else None

    def drop_if_not_ours(self, gid, h) -> bool:
        """A gift we "bought" that is not ours: @mrkt said OK to the purchase but someone
        else got it. Forget it and undo the deal. Asked at most once a minute per gift."""
        if time.time() - float(h.get("owned_at") or 0) < 60:
            return False
        h["owned_at"] = time.time()
        if self.owns(gid) is not False:
            return False
        st = self.cfg["stats"]
        self.cfg["held"].pop(gid, None)
        st["spent"] = int(st["spent"]) - int(h.get("cost") or 0)
        st["deals"] = max(0, int(st["deals"]) - 1)
        self.ghosts.append(h.get("title") or str(gid))
        return True

    def handle_held(self):
        cfg = self.cfg
        self.skip_orders = set(self.others().get("orders") or ())
        self.ghosts = []
        self._handle_held()
        if self.ghosts:
            self.notify(f"👻 Убрал из непроданных {len(self.ghosts)} подарк(ов), которых у аккаунта "
                        "на самом деле нет: @mrkt ответил на покупку «ок», но подарок забрал "
                        "кто-то другой. Деньги за них не списаны, сделки не засчитаны:\n"
                        + "\n".join(f"• {t}" for t in self.ghosts[:10]), "status")
        save(cfg)

    def _handle_held(self):
        cfg = self.cfg
        for gid, h in list(cfg["held"].items()):
            if h.get("listed"):
                try:
                    g = as_dict(self.cl.gift(gid))
                except RuntimeError:
                    continue
                if g and g.get("isMine") is False:
                    got = int(int(h["listed"]) * (1 - self.fee))
                    cfg["stats"]["received"] += got
                    cfg["held"].pop(gid, None)
                    self.notify(f"💰 Продан выставленный {h.get('title', gid)} "
                                f"за {from_nano(h['listed']):g} TON", "buy")
                continue
            if h.get("last_error") and self.drop_if_not_ours(gid, h):
                continue                     # never was ours
            if time.time() < float(h.get("ready_at") or 0):
                continue                     # sale cooldown after buying
            g = h.get("gift") or {}
            self._books.pop(g.get("collectionName"), None)   # fresh prices after the wait
            try:
                o = best_order(self.book(g.get("collectionName")), g, self.skip_orders)
            except RuntimeError:
                o = None
            if o and int(h["cost"]) - self.proceeds(o) <= to_nano(cfg["max_loss"]):
                if self.sell(gid, h, o):
                    lost = int(h["cost"]) - self.proceeds(o)
                    self.notify(f"💰 {h.get('title', gid)} продан в ордер за "
                                f"{from_nano(o['priceMaxNanoTONs']):g} TON "
                                f"({'−' if lost >= 0 else '+'}{from_nano(abs(lost)):.3f})", "move")
                    continue
                if time.time() < float(h.get("ready_at") or 0) and \
                        time.time() - float(h.get("cooldown_since") or 0) < COOLDOWN_MAX:
                    continue                 # still cooling down, not a failed try
            h["tries"] = int(h.get("tries") or 0) + 1
            if cfg["list_fallback"] and h["tries"] >= LIST_AFTER:
                price = max(int(h["cost"]), self.min_sale or 0)
                try:
                    self.cl.list_gifts([gid], price)
                    h["listed"] = price
                    self.notify(f"🏪 Ордеров под {h.get('title', gid)} нет — выставил за "
                                f"{from_nano(price):g} TON", "info")
                except RuntimeError as e:
                    h["last_error"] = str(e)[:200]

    def unsold(self) -> int:
        return sum(1 for h in self.cfg["held"].values() if not h.get("listed"))

    # one pass

    # status messages

    @staticmethod
    def deal_text(d) -> str:
        cost, g, o = d
        return (f"{gift_title(g)}: витрина {from_nano(g['salePrice']):g} → ордер "
                f"{from_nano(o['priceMaxNanoTONs']):g} = "
                + (f"−{from_nano(cost):.3f} TON" if cost >= 0 else f"+{from_nano(-cost):.3f} TON прибыль"))

    def where(self) -> str:
        return ", ".join(self.cfg["collections"]) if self.cfg["collections"] else "все"

    def why_idle(self, best: list, bal) -> str:
        """Why no deal was made, from the pass's full candidate list (best first)."""
        cfg = self.cfg
        if not self.scan["gifts"]:
            return (f"В коллекциях ({self.where()}) нет подарков на продаже дешевле "
                    f"{cfg['max_price']:g} TON. Подними «🏷 Макс. цена» или поменяй коллекции.")
        if not best:
            return (f"Самых дешёвых подарков просмотрено: {self.scan['gifts']}, но ни под один нет "
                    "подходящего чужого ордера. Жду, пока появятся ордера.")
        top = best[0]
        if top[0] > to_nano(cfg["max_loss"]):
            return (f"Самая дешёвая сделка сейчас:\n{self.deal_text(top)}\n"
                    f"Это дороже лимита {cfg['max_loss']:g} TON на сделку. Чтобы она прошла, "
                    f"подними «📉 Потеря/сделка» до {math.ceil(from_nano(top[0]) * 100 - 1e-6) / 100:.2f}.")
        if bal is not None and int(top[1]["salePrice"]) > bal:
            return (f"Самая выгодная сделка:\n{self.deal_text(top)}\n"
                    f"Но на балансе только {from_nano(bal):.2f} TON — пополни @mrkt.")
        return f"Лучшая сделка сейчас:\n{self.deal_text(top)}"

    def after_pass(self, dealt: bool, best: list, bal):
        """First-pass overview, idle warnings, hourly report."""
        cfg, st, now = self.cfg, self.cfg["stats"], time.time()
        if self.first_pass:
            self.first_pass = False
            lines = [f"🔎 Первый проход. Коллекции: {self.where()}.",
                     f"Самых дешёвых подарков просмотрено: {self.scan['gifts']}, "
                     f"из них с подходящим чужим ордером: {self.scan['matched']}."]
            if best:
                lines.append("Самые дешёвые сделки:")
                lines += [f"{n}. {self.deal_text(d)}" for n, d in enumerate(best[:3], 1)]
            if not dealt:
                lines.append("")
                lines.append(self.why_idle(best, bal))
            fee = f"Комиссия @mrkt: {self.fee * 100:g} %. "
            lines.append(f"\n{fee}Лимит потери на сделке: {cfg['max_loss']:g} TON.")
            self.notify("\n".join(lines), "status")
        if dealt:
            if self.idle_sent:
                self.notify("✅ Сделки снова идут.", "status")
            self.idle_since, self.idle_sent = None, 0.0
        else:
            self.idle_since = self.idle_since or now
            quiet = now - self.idle_since
            if quiet >= IDLE_FIRST and now - self.idle_sent >= IDLE_REPEAT:
                self.idle_sent = now
                self.notify(f"⏳ {int(quiet // 60)} мин без сделок.\n{self.why_idle(best, bal)}",
                            "status")
        if now - self.report_at >= REPORT_EVERY:
            done = int(st["deals"]) - self.report_deals
            self.report_at, self.report_deals = now, int(st["deals"])
            self.notify(f"📊 Сделок за последний час: {done}\n{summary(cfg)}", "report")

    def tick(self) -> str:
        """One pass: points check, held gifts, then at most one new deal.
        Raises Done when farming should stop."""
        cfg, st = self.cfg, self.cfg["stats"]
        self.refresh_points()
        self.check_stop()
        if cfg["held"]:
            self.handle_held()
            save(cfg)
        if self.unsold() >= int(cfg["max_held"]):
            self.idle_since = self.idle_since or time.time()
            quiet = time.time() - self.idle_since
            if quiet >= IDLE_FIRST and time.time() - self.idle_sent >= IDLE_REPEAT:
                self.idle_sent = time.time()
                lst = (" Если ордеров на них мало, они уйдут на продажу по цене покупки после "
                       f"{LIST_AFTER} попыток." if cfg["list_fallback"] else "")
                self.notify(f"⏸ {int(quiet // 60)} мин не покупаю: в руках {self.unsold()} "
                            f"непроданных подарков (лимит «📦 Непроданных» — {cfg['max_held']}). "
                            f"Жду, пока они продадутся в ордера.{lst}\n\n{held_text(cfg)}",
                            "status")
            return "жду продажи непроданных подарков"

        try:
            raw = as_dict(self.cl.balance())
            bal = int(raw.get("hard") or 0)
        except RuntimeError:
            raw, bal = {}, None
        deals = best = self.candidates()
        max_loss = to_nano(cfg["max_loss"])
        left = to_nano(cfg["budget"]) - loss(cfg)
        deals = [d for d in deals if d[0] <= max_loss]
        if deals and all(d[0] > left for d in deals):
            self.after_pass(False, best, bal)
            raise Done(f"🏁 Бюджет на потери почти исчерпан: осталось {from_nano(left):.3f} TON, "
                       f"а самая дешёвая сделка стоит {from_nano(deals[0][0]):.3f}.")
        deals = [d for d in deals if d[0] <= left
                 and (bal is None or int(d[1]["salePrice"]) <= bal)]
        if not deals:
            self.after_pass(False, best, bal)
            if bal is not None and bal < to_nano(0.1):
                raise Done(no_money_text(bal, raw))
            return "нет выгодных сделок, жду"

        # Two of our accounts must not go for the same gift at once.
        pick = next((d for d in deals if self.claim(d[1]["id"])), None)
        if pick is None:
            self.after_pass(False, best, bal)
            return "подходящие подарки берут другие наши аккаунты, жду"
        cost, g, o = pick
        gid, price = g["id"], int(g["salePrice"])
        try:
            self.cl.buy_gift(gid, price)
        except RuntimeError as e:
            text = str(e)
            if "INSUFFICIENT" in text:
                raise Done("🏁 Не хватает TON на балансе.")
            cfg["traded"].append(gid)
            save(cfg)
            # A timeout does not say whether the purchase went through: ask.
            try:
                bought = as_dict(self.cl.gift(gid)).get("isMine") is True
            except RuntimeError:
                bought = False
            if not bought:
                # sold to someone else / price changed: try another one next pass
                self.after_pass(False, best, bal)
                return f"не купил {gift_title(g)}: {text[:120]}"

        title = gift_title(g)
        cfg["traded"].append(gid)
        if self.owns(gid) is False:
            # @mrkt said OK, but the gift went to someone else (many bots race for these)
            save(cfg)
            self.after_pass(False, best, bal)
            return f"не купил {title}: его забрал кто-то другой"
        st["spent"] += price
        st["deals"] += 1
        if st.get("points") is not None:
            st["points"] += 1      # leaderboard catches up on the next pass
        h = {"cost": price, "title": title, "at": time.time(), "tries": 0,
             "gift": {k: g.get(k) for k in ("collectionName", "modelName", "backdropName",
                                            "symbolName", "nextTransferDate")}}
        cfg["held"][gid] = h
        save(cfg)
        hold = float(cfg.get("hold_min") or 0)
        if hold > 0:
            # Sales right after buying got their proceeds frozen until after the event;
            # a sale a few minutes later did not. Keep the gift for a while first.
            h["ready_at"] = time.time() + hold * 60
            save(cfg)
            self.notify(f"🛒 {title}: купил за {from_nano(price):g} TON (+1 балл). Продам в "
                        f"лучший ордер через {hold:g} мин (сейчас "
                        f"{from_nano(o['priceMaxNanoTONs']):g}).", "buy")
            self.after_pass(True, best, bal)
            return "сделка"
        sold = self.sell(gid, h, o)
        if not sold and h.get("ready_at"):
            # The usual case on @mrkt: sale opens a minute after buying.
            self.notify(f"🛒 {title}: купил за {from_nano(price):g} TON (+1 балл). @mrkt даёт "
                        f"продать через минуту — тогда продам в лучший ордер "
                        f"(сейчас {from_nano(o['priceMaxNanoTONs']):g}).", "buy")
        elif sold:
            self.notify(f"🛒 {title}: купил {from_nano(price):g} → продал в ордер "
                        f"{from_nano(o['priceMaxNanoTONs']):g} TON "
                        f"({'−' if cost >= 0 else '+'}{from_nano(abs(cost)):.3f}). Баллы ≈ {st['points'] if st.get('points') is not None else '?'}",
                        "buy")
        else:
            self.notify(f"🛒 {title}: купил за {from_nano(price):g} TON, ордер уже ушёл — "
                        f"продам позже. ({h.get('last_error', '')[:120]})", "buy")
        save(cfg)
        self.after_pass(True, best, bal)
        return "сделка"

    def pause(self) -> float:
        base = max(MIN_INTERVAL, int(self.cfg.get("interval") or MIN_INTERVAL))
        return base + random.uniform(0, base * 0.3)


def run(cl):
    """Console loop."""
    cfg = load()
    farm = Farm(cl, cfg)
    print(settings_text(cfg))
    print("\nФарм запущен. Ctrl+C — остановить.\n")
    try:
        while True:
            try:
                status = farm.tick()
            except RuntimeError as e:
                status = f"ошибка: {e}"
            print(f"[{datetime.now():%H:%M:%S}] {status}\n{summary(cfg)}\n")
            save(cfg)
            time.sleep(farm.pause())
    except Done as e:
        save(cfg)
        print(e)
    except KeyboardInterrupt:
        save(cfg)
        print("\nОстановлено.")

