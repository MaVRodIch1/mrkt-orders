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
reaches the budget, or when the event ends — first it sells the gifts it still holds.
Errors and an empty balance never stop it: it waits and tries again. Gifts that already
went through this account are never bought again: a repeat deal with the same gift
gives no point.

State lives in farm.json next to the project.
"""
import json
import math
import random
import re
import threading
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
IDLE_REPEAT = 900       # ...again after 15 min, then 30, 1 h, 2 h while it lasts
IDLE_MAX = 7200
NO_MONEY_REPEAT = 3600  # no TON and nothing to sell: remind every hour (and keep checking)
FINISH_MAX = 7200       # farming over: sell the held gifts for up to 2 h, then stop anyway
UNSURE_EVERY = 600      # purchases with an unclear outcome: ask @mrkt again every 10 min
UNSURE_KEEP = 6 * 3600  # ...for 6 h
UNSURE_CHECK = 30       # at most this many asked per check
BAD_ORDER_FOR = 1800    # an order @mrkt would not fill (its creator has no TON): skip 30 min
REPORT_EVERY = 3600     # progress report every hour
SCAN_PAGES = 2          # 2 × 20 cheapest listings per pass
MAX_BOOKS = 6           # order books fetched per pass (one per collection)
AVG_LOSS = 0.143        # TON a deal costs on the cheapest gifts (fee + spread), as measured


# Orders @mrkt refused to fill, e.g. INSUFFICIENT_ORDER_CREATOR_BALANCE: whoever placed the
# order has no TON to pay for it, yet it stays listed and looks like the best deal — the farm
# would keep buying gifts for it and never sell them. Shared by every account's farm in the
# bot: one refused sale is enough for all of them to skip that order.
_bad_orders: dict = {}          # order id -> skip until
_bad_lock = threading.Lock()


def mark_bad_order(order_id):
    if order_id:
        with _bad_lock:
            _bad_orders[order_id] = time.time() + BAD_ORDER_FOR


def bad_orders() -> set:
    now = time.time()
    with _bad_lock:
        for k in [k for k, until in _bad_orders.items() if until <= now]:
            del _bad_orders[k]
        return set(_bad_orders)


def _stats():
    # lost / sold: what the sold gifts cost minus what their sales brought, and how many
    # were sold — the budget is counted from these. spent / received are only totals.
    return {"deals": 0, "spent": 0, "received": 0, "lost": 0, "sold": 0, "points": None,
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
    stored = out.get("stats") if isinstance(out.get("stats"), dict) else {}
    out["stats"] = {**_stats(), **stored}
    out["traded"] = list(out.get("traded") or [])
    out["held"] = dict(out.get("held") or {})
    out["unsure"] = dict(out.get("unsure") or {})   # purchases not known to be ours (yet)
    if "lost" not in stored:
        migrate_loss(out)
    return out


def migrate_loss(cfg: dict):
    """Files from before the lost / sold counters: the loss came from the totals,
    spent − received − price of the gifts in hand. Those totals could go wrong: a run started
    with gifts in hand counted them as free, and when such gifts were later dropped as
    «not ours», their price was taken off once more — the loss came out as a big «profit».
    A loss below −0.5 TON cannot be real (every deal pays the 2 % fee), so then it is
    estimated from the number of sold deals."""
    st = cfg["stats"]
    inflight = sum(int(h.get("cost") or 0) for h in cfg["held"].values())
    old = int(st.get("spent") or 0) - int(st.get("received") or 0) - inflight
    st["sold"] = max(0, int(st.get("deals") or 0) - len(cfg["held"]))
    if old >= -to_nano(0.5):
        st["lost"] = old
    else:
        st["lost"] = st["sold"] * to_nano(AVG_LOSS)
        st["lost_est"] = True


def save(cfg: dict) -> str | None:
    """Never raises; -> None or what went wrong (the old file stays whole)."""
    return config.save_state(Path(cfg.get("_file") or FILE), cfg)


def reset_stats(cfg: dict):
    """New run: counters from zero. Traded ids and held gifts are kept; the held gifts
    are already paid for, so they count as spent (only a total now: the loss is counted
    per sold gift, see loss)."""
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


def nano(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def best_order(book: list, g: dict, skip=frozenset()) -> dict | None:
    best = None
    for o in book:
        price = nano(o.get("priceMaxNanoTONs"))
        if not price or price <= 0 or not o.get("id") or not accepts(o, g, skip):
            continue
        if best is None or price > int(best["priceMaxNanoTONs"]):
            best = o
    return best


def loss(cfg: dict) -> int:
    """Realised loss in nanoTON: for every sold gift, its price minus what the sale brought.
    Gifts still in hand, purchases undone (someone else got the gift) and restarts do
    not change it."""
    return int(cfg["stats"].get("lost") or 0)


def count_sale(cfg: dict, cost: int, got: int):
    st = cfg["stats"]
    st["received"] = int(st.get("received") or 0) + got
    st["lost"] = int(st.get("lost") or 0) + int(cost) - int(got)
    st["sold"] = int(st.get("sold") or 0) + 1


def summary(cfg: dict) -> str:
    st = cfg["stats"]
    pts = st.get("points")
    pts_s = "?" if pts is None else str(pts)
    lost = from_nano(loss(cfg))
    sold = int(st.get("sold") or 0)
    per = f", ≈{abs(lost) / sold:.3f} TON за сделку" if sold else ""
    approx = "≈" if st.get("lost_est") else ""      # older deals estimated, see migrate_loss
    money = (f"Потрачено на комиссии и спред: {approx}{lost:.3f} TON из {cfg['budget']:g}{per}"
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


def no_money_text(bal, raw: dict) -> str:
    fields = ", ".join(f"{k} {from_nano(v):g}" for k, v in raw.items()
                       if isinstance(v, (int, float)) and not isinstance(v, bool))
    have = f"{from_nano(bal):.3f}" if bal is not None else "меньше цены подарка"
    return (f"💸 На балансе @mrkt этого аккаунта не хватает TON на подарок (свободно: {have}).\n"
            "Фарм НЕ остановлен: проверяю баланс каждые полминуты и продолжу сам, как только "
            "TON появятся. Напомню через час, если их так и не будет.\n"
            f"Ответ @mrkt: {fields or 'пусто'}.\n\n"
            "Учитываются только TON на балансе внутри @mrkt этого аккаунта (в мини-приложении: "
            "Профиль → баланс). TON в кошельке (Telegram Wallet, Tonkeeper) не считаются — внеси их "
            "в @mrkt кнопкой пополнения. TON, занятые в выставленных ордерах, тоже не свободны.")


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
    them. claim(gift_id) -> False if another of our accounts is buying that gift.

    Errors never end farming: a pass that failed raises RuntimeError and the caller simply
    tries again later. Done is raised only when farming is over (target, budget, event end)
    and the gifts bought for it are sold (or 2 h have passed trying)."""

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
        self.collections = None         # internal names; resolved on the first pass
        self._cols_for = None           # ...from this setting
        self.scan = {"gifts": 0, "matched": 0}
        self.first_pass = True
        self.idle_since = None
        self.idle_sent = 0.0
        self.idle_every = IDLE_REPEAT
        self.report_at = time.time()
        self.report_deals = int(cfg["stats"].get("deals") or 0)
        self.finishing = None           # why farming ends: buy nothing, sell what is held
        self.finish_since = 0.0
        self.money_sent = 0.0           # last "not enough TON" message
        self.points_fails = 0
        self.unsure_at = 0.0            # next check of the unsure purchases: on the first pass
        self.save_failed = False
        try:
            me = as_dict(cl.me())
            fee = norm_fee(me.get("salesFee"))
            conf = as_dict(cl.configs())
            self.fee = fee or norm_fee(conf.get("salesFee")) or 0.02
            if conf.get("minSalePrice"):
                self.min_sale = int(conf["minSalePrice"])
        except Exception:
            pass                        # the usual 2 % fee; nothing here is worth stopping for
        st = cfg["stats"]
        if not st.get("started"):
            st["started"] = time.time()

    def save(self):
        err = save(self.cfg)
        if err and not self.save_failed:
            self.notify(f"⚠️ Не получается сохранить состояние фарма на диск ({err}). Фарм "
                        "идёт дальше, но после перезапуска бота часть данных может пропасть. "
                        "Проверь место на диске сервера: df -h", "error")
        self.save_failed = bool(err)

    def resolve(self, wanted) -> list:
        """Collection titles or names -> internal names ("Lol Pop" -> "LolPop").
        RuntimeError when @mrkt cannot tell right now: tried again on the next pass."""
        if not wanted:
            return []
        known, _ = as_list(self.cl.collections(), "collections")
        if not known:
            raise RuntimeError("@mrkt не отдал список коллекций")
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

    def ensure_collections(self):
        """Resolved on the first pass and again whenever the setting is changed."""
        wanted = list(self.cfg["collections"] or [])
        if self.collections is None or wanted != self._cols_for:
            self.collections = self.resolve(wanted)
            self._cols_for = wanted

    # points / limits

    def refresh_points(self):
        st = self.cfg["stats"]
        try:
            lb = as_dict(self.cl.leaderboard(self.cfg.get("leaderboard") or LEADERBOARD))
        except RuntimeError as e:
            # Points are counted here too (+1 a purchase): one failed read changes nothing.
            self.points_fails += 1
            if self.points_fails == 3:
                self.notify(f"⚠️ Не удаётся прочитать баллы ивента: {e}. Пока считаю баллы "
                            "сам (+1 за покупку).", "error")
            return
        self.points_fails = 0
        me = as_dict(lb.get("me"))
        if isinstance(me.get("points"), (int, float)):
            st["points"] = int(me["points"])
            if st.get("start_points") is None:
                st["start_points"] = st["points"]
        finish = as_dict(lb.get("timeRange")).get("finishAt") or lb.get("finishAt")
        if finish:
            st["finish"] = finish

    def stop_reason(self) -> str | None:
        """Why farming is over now, or None."""
        cfg, st = self.cfg, self.cfg["stats"]
        if st.get("points") is not None and st["points"] >= int(cfg["target"]):
            return f"🏁 Цель достигнута: {st['points']} баллов."
        end = _date(st.get("finish") or EVENT_END)
        if end and datetime.now(timezone.utc) >= end:
            return "🏁 Ивент закончился."
        if loss(cfg) >= to_nano(cfg["budget"]):
            return f"🏁 Бюджет на потери исчерпан ({from_nano(loss(cfg)):.3f} TON)."
        return None

    def start_finish(self, reason: str):
        """Farming is over: buy nothing more, sell what is held, then stop (finish_tick)."""
        if self.finishing:
            return
        self.finishing, self.finish_since = reason, time.time()
        self.unsure_at = 0.0        # one last look for purchases with an unclear outcome
        if self.unsold():
            self.notify(f"{reason}\nНовые подарки больше не покупаю. Продаю оставшиеся "
                        f"непроданные ({self.unsold()}) — потом фарм остановится сам.\n\n"
                        f"{held_text(self.cfg)}", "status")

    def finish_tick(self) -> str:
        left = self.unsold()
        listed = len(self.cfg["held"]) - left
        note = (f"\n🏪 Выставлены на продажу по цене покупки: {listed} шт. — когда их купят, "
                "TON вернутся на баланс сами." if listed else "")
        if not left:
            raise Done(self.finishing + note)
        if time.time() - self.finish_since >= FINISH_MAX:
            raise Done(f"{self.finishing}\nЗа {FINISH_MAX // 3600} ч не удалось продать "
                       f"{left} подарк(ов) — продай их в @mrkt сам или запусти фарм снова:\n"
                       f"{held_text(self.cfg)}{note}")
        return f"фарм окончен, продаю оставшиеся подарки ({left}), потом остановлюсь"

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
        self.skip_orders = set(other.get("orders") or ()) | bad_orders()
        traded = set(cfg["traded"]) | set(cfg["held"]) | set(other.get("gifts") or ())
        gifts, cursor = [], ""
        for _ in range(SCAN_PAGES):
            batch, cursor = as_list(self.cl.saling(
                self.collections, count=20, cursor=cursor,
                transferable=bool(cfg.get("transferable_only", True))), "gifts")
            gifts.extend(batch)
            if not cursor or len(batch) < 20 or \
                    (nano(batch[-1].get("salePrice")) or 0) > max_price:
                break
        gifts = [g for g in gifts if g.get("id") and nano(g.get("salePrice"))
                 and not g.get("isMine") and g["id"] not in traded
                 and int(g["salePrice"]) <= max_price
                 and not (cfg.get("transferable_only", True) and gift_locked(g))]
        self.scan = {"gifts": len(gifts), "matched": 0}
        out, books, failed = [], 0, set()
        for g in gifts:
            c = g.get("collectionName")
            if c in failed:
                continue
            if c not in self._books or time.time() - self._books[c][0] >= 30:
                if books >= MAX_BOOKS:
                    continue
                books += 1
            try:
                book = self.book(c)
            except RuntimeError:
                failed.add(c)               # this collection's orders next pass
                continue
            o = best_order(book, g, self.skip_orders)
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
                if "ORDER" in str(e):        # the order's fault (error code), not the gift's
                    mark_bad_order(order.get("id"))
                self._books.pop(order.get("collectionName"), None)
            return False
        count_sale(self.cfg, int(h.get("cost") or 0), self.proceeds(order))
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

    def unsure_add(self, gid, h: dict):
        """A purchase that is not known to be ours: asked about again later (check_unsure)."""
        self.cfg["unsure"][gid] = {"cost": int(h.get("cost") or 0), "title": h.get("title"),
                                   "gift": h.get("gift") or {}, "at": h.get("at"),
                                   "since": time.time()}

    def forget_held(self, gid, h: dict):
        """A held gift that is not ours: @mrkt said OK to the purchase, but someone else got
        it. Undo the deal; it is still looked for a while in case the answer was only late."""
        st = self.cfg["stats"]
        self.cfg["held"].pop(gid, None)
        st["spent"] = int(st["spent"]) - int(h.get("cost") or 0)
        st["deals"] = max(0, int(st["deals"]) - 1)
        self.unsure_add(gid, h)

    def drop_if_not_ours(self, gid, h) -> bool:
        """Forget a held gift that is not ours. Asked at most once a minute per gift."""
        if time.time() - float(h.get("owned_at") or 0) < 60:
            return False
        h["owned_at"] = time.time()
        if self.owns(gid) is not False:
            return False
        self.forget_held(gid, h)
        self.ghosts.append(h.get("title") or str(gid))
        return True

    def check_unsure(self):
        """Purchases with an unclear outcome — «not yours» right after buying, a buy request
        that timed out, a restart in the middle of one — are asked about every 10 min for
        6 h. One that turned out ours goes back among the gifts to sell, nothing is left
        in the account forgotten."""
        unsure, now = self.cfg["unsure"], time.time()
        if not unsure or now < self.unsure_at:
            return
        self.unsure_at = now + UNSURE_EVERY
        for gid in [k for k, u in unsure.items()
                    if now - float(u.get("since") or 0) > UNSURE_KEEP or k in self.cfg["held"]]:
            unsure.pop(gid, None)
        found, st = [], self.cfg["stats"]
        oldest = sorted(unsure.items(), key=lambda kv: float(kv[1].get("since") or 0))
        for gid, u in oldest[:UNSURE_CHECK]:
            try:
                mine = as_dict(self.cl.gift(gid)).get("isMine")
            except RuntimeError:
                break                       # @mrkt is not answering: next time
            if mine is not True:
                continue
            unsure.pop(gid, None)
            cost = int(u.get("cost") or 0)
            self.cfg["held"][gid] = {"cost": cost, "title": u.get("title") or str(gid),
                                     "at": u.get("at") or now, "tries": 0,
                                     "gift": u.get("gift") or {}}
            st["spent"] = int(st["spent"]) + cost
            st["deals"] = int(st["deals"]) + 1
            found.append(u.get("title") or str(gid))
        if found:
            self.notify("🔎 Эти подарки всё-таки оказались у аккаунта (покупка прошла позже, "
                        "чем ответил @mrkt) — вернул их в непроданные, продам в ордера:\n"
                        + "\n".join(f"• {t}" for t in found[:10]), "status")
        self.save()

    def handle_held(self):
        self.skip_orders = set(self.others().get("orders") or ()) | bad_orders()
        self.ghosts = []
        self._handle_held()
        if self.ghosts:
            self.notify(f"👻 Убрал из непроданных {len(self.ghosts)} подарк(ов), которых у аккаунта "
                        "на самом деле нет: @mrkt ответил на покупку «ок», но подарок забрал "
                        "кто-то другой. Деньги за них не списаны, сделки не засчитаны. Ещё 6 ч "
                        "проверяю: если какой-то всё же окажется у аккаунта — верну в продажу.\n"
                        + "\n".join(f"• {t}" for t in self.ghosts[:10]), "status")
        self.save()

    def _handle_held(self):
        cfg = self.cfg
        for gid, h in list(cfg["held"].items()):
            cost = int(h.get("cost") or 0)
            if h.get("listed"):
                try:
                    g = as_dict(self.cl.gift(gid))
                except RuntimeError:
                    continue
                if g and g.get("isMine") is False:
                    count_sale(cfg, cost, int(int(h["listed"]) * (1 - self.fee)))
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
            if o and cost - self.proceeds(o) <= to_nano(cfg["max_loss"]):
                if self.sell(gid, h, o):
                    lost = cost - self.proceeds(o)
                    self.notify(f"💰 {h.get('title', gid)} продан в ордер за "
                                f"{from_nano(o['priceMaxNanoTONs']):g} TON "
                                f"({'−' if lost >= 0 else '+'}{from_nano(abs(lost)):.3f})", "move")
                    continue
                if time.time() < float(h.get("ready_at") or 0) and \
                        time.time() - float(h.get("cooldown_since") or 0) < COOLDOWN_MAX:
                    continue                 # still cooling down, not a failed try
            h["tries"] = int(h.get("tries") or 0) + 1
            if cfg["list_fallback"] and h["tries"] >= LIST_AFTER:
                price = max(cost, self.min_sale or 0)
                try:
                    self.cl.list_gifts([gid], price)
                    h["listed"] = price
                    self.notify(f"🏪 Ордеров под {h.get('title', gid)} нет — выставил за "
                                f"{from_nano(price):g} TON", "info")
                except RuntimeError as e:
                    h["last_error"] = str(e)[:200]

    def unsold(self) -> int:
        return sum(1 for h in self.cfg["held"].values() if not h.get("listed"))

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
                    f"Но на балансе только {from_nano(bal):.2f} TON"
                    + (" — остальные TON в купленных подарках, вернутся, когда они продадутся."
                       if self.unsold() else " — пополни @mrkt."))
        return f"Лучшая сделка сейчас:\n{self.deal_text(top)}"

    def idle_due(self) -> bool:
        """Time for a "nothing happens" message: after 5 min, then 15 min later, 30, 1 h,
        then every 2 h — the night is not spent on the same message every 15 min."""
        now = time.time()
        self.idle_since = self.idle_since or now
        if now - self.idle_since < IDLE_FIRST or now - self.idle_sent < self.idle_every:
            return False
        if self.idle_sent:
            self.idle_every = min(self.idle_every * 2, IDLE_MAX)
        self.idle_sent = now
        return True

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
            self.idle_since, self.idle_sent, self.idle_every = None, 0.0, IDLE_REPEAT
        elif self.idle_due():
            quiet = now - self.idle_since
            self.notify(f"⏳ {int(quiet // 60)} мин без сделок.\n{self.why_idle(best, bal)}",
                        "status")
        if now - self.report_at >= REPORT_EVERY:
            done = int(st["deals"]) - self.report_deals
            self.report_at, self.report_deals = now, int(st["deals"])
            self.notify(f"📊 Сделок за последний час: {done}\n{summary(cfg)}", "report")

    def wait_money(self, bal, raw: dict) -> str:
        """No TON for a deal. Money in gifts still to be sold comes back by itself; otherwise
        the owner has to top up. Either way: keep checking, never stop for it."""
        if self.unsold():
            return "TON заняты в купленных подарках — жду, пока они продадутся"
        now = time.time()
        if now - self.money_sent >= NO_MONEY_REPEAT:
            self.money_sent = now
            self.notify(no_money_text(bal, raw), "status")
        return "не хватает TON на балансе, жду пополнения"

    def money_ok(self):
        if self.money_sent:
            self.money_sent = 0.0
            self.notify("✅ TON на балансе есть — фарм снова покупает.", "status")

    # one pass

    def tick(self) -> str:
        """One pass: points, held gifts, then at most one new deal. Raises Done when
        farming is over and nothing is left to sell; RuntimeError when @mrkt did not answer
        (the caller waits and runs the pass again)."""
        cfg, st = self.cfg, self.cfg["stats"]
        self.refresh_points()
        reason = self.stop_reason()
        if reason:
            self.start_finish(reason)
        if cfg["held"]:
            self.handle_held()
        self.check_unsure()
        if self.finishing:
            return self.finish_tick()
        if self.unsold() >= int(cfg["max_held"]):
            if self.idle_due():
                quiet = time.time() - self.idle_since
                lst = (" Если ордеров на них мало, они уйдут на продажу по цене покупки после "
                       f"{LIST_AFTER} попыток." if cfg["list_fallback"] else "")
                self.notify(f"⏸ {int(quiet // 60)} мин не покупаю: в руках {self.unsold()} "
                            f"непроданных подарков (лимит «📦 Непроданных» — {cfg['max_held']}). "
                            f"Жду, пока они продадутся в ордера.{lst}\n\n{held_text(cfg)}",
                            "status")
            return "жду продажи непроданных подарков"

        try:
            self.ensure_collections()
        except Done as e:
            self.start_finish(str(e))
            return self.finish_tick()
        try:
            raw = as_dict(self.cl.balance())
        except RuntimeError:
            raw = {}
        bal = nano(raw.get("hard"))          # None: unknown, @mrkt will say if it is short
        deals = best = self.candidates()
        max_loss = to_nano(cfg["max_loss"])
        left = to_nano(cfg["budget"]) - loss(cfg)
        deals = [d for d in deals if d[0] <= max_loss]
        if deals and all(d[0] > left for d in deals):
            self.after_pass(False, best, bal)
            self.start_finish(f"🏁 Бюджет на потери почти исчерпан: осталось {from_nano(left):.3f} "
                              f"TON, а самая дешёвая сделка стоит {from_nano(deals[0][0]):.3f}.")
            return self.finish_tick()
        deals = [d for d in deals if d[0] <= left]
        affordable = [d for d in deals if bal is None or int(d[1]["salePrice"]) <= bal]
        if not affordable:
            self.after_pass(False, best, bal)
            if deals or (bal is not None and bal < to_nano(0.1)):
                return self.wait_money(bal, raw)
            return "нет выгодных сделок, жду"
        self.money_ok()

        # Two of our accounts must not go for the same gift at once.
        pick = next((d for d in affordable if self.claim(d[1]["id"])), None)
        if pick is None:
            self.after_pass(False, best, bal)
            return "подходящие подарки берут другие наши аккаунты, жду"
        cost, g, o = pick
        gid, price, title = g["id"], int(g["salePrice"]), gift_title(g)
        h = {"cost": price, "title": title, "at": time.time(), "tries": 0,
             "gift": {k: g.get(k) for k in ("collectionName", "modelName", "backdropName",
                                            "symbolName", "nextTransferDate")}}
        # Written down before buying: if the bot is restarted in the middle of the purchase,
        # check_unsure finds the gift later instead of leaving it in the account unsold.
        cfg["traded"].append(gid)
        self.unsure_add(gid, h)
        self.save()
        try:
            self.cl.buy_gift(gid, price)
        except RuntimeError as e:
            text = str(e)
            if "INSUFFICIENT" in text:
                cfg["unsure"].pop(gid, None)
                if cfg["traded"] and cfg["traded"][-1] == gid:
                    cfg["traded"].pop()      # not bought: may be bought once there is money
                self.save()
                self.after_pass(False, best, bal)
                return self.wait_money(None, raw)
            # A timeout does not say whether the purchase went through: ask.
            mine = self.owns(gid)
            if mine is not True:
                status = re.search(r" (\d{3}):", text)
                if mine is False and status and status.group(1).startswith("4"):
                    cfg["unsure"].pop(gid, None)   # @mrkt refused it: surely not bought
                self.save()
                self.after_pass(False, best, bal)
                return f"не купил {title}: {text[:120]}"
            confirmed = True
        else:
            confirmed = False
        cfg["unsure"].pop(gid, None)
        cfg["held"][gid] = h
        st["spent"] += price
        st["deals"] += 1
        if st.get("points") is not None:
            st["points"] += 1      # leaderboard catches up on the next pass
        self.save()
        if not confirmed and self.owns(gid) is False:
            # @mrkt said OK, but the gift went to someone else (many bots race for these)
            self.forget_held(gid, h)
            if st.get("points") is not None:
                st["points"] -= 1
            self.save()
            self.after_pass(False, best, bal)
            return f"не купил {title}: его забрал кто-то другой"
        hold = float(cfg.get("hold_min") or 0)
        if hold > 0:
            # Sales right after buying got their proceeds frozen until after the event;
            # a sale a few minutes later did not. Keep the gift for a while first.
            h["ready_at"] = time.time() + hold * 60
            self.save()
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
            pts = st["points"] if st.get("points") is not None else "?"
            self.notify(f"🛒 {title}: купил {from_nano(price):g} → продал в ордер "
                        f"{from_nano(o['priceMaxNanoTONs']):g} TON "
                        f"({'−' if cost >= 0 else '+'}{from_nano(abs(cost)):.3f}). Баллы ≈ {pts}",
                        "buy")
        else:
            err = h.get("last_error", "")
            why = ("у того, кто поставил ордер, не хватает TON, чтобы за него заплатить — "
                   "такой ордер теперь пропускаю" if "INSUFFICIENT_ORDER_CREATOR_BALANCE" in err
                   else "ордер уже ушёл")
            self.notify(f"🛒 {title}: купил за {from_nano(price):g} TON (+1 балл), но продать "
                        f"сразу не вышло: {why}. Продам в другой ордер. ({err[:120]})", "buy")
        self.save()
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

