"""
Auto-outbid: keep each configured order exactly one step above the best foreign order.

For every item (collection + optional model / backdrop / symbol):
  - read everyone's orders for those attributes, take the best one that is not ours
    (exact nanoTON price, not the floored number the app shows);
  - target = that price + step (0.01 TON), never above the item's max;
    no foreign orders -> the item's start price (or @mrkt's minimum);
  - if our order's price, remaining quantity or transfer-lock mode differs from the
    target, cancel it and place a new one — both up (outbid) and down (the foreign
    order dropped or left);
  - stop once the item's quantity is bought.

Items and their progress live in autobid.json next to the project.
"""
import json
import time
import uuid
from datetime import datetime
from pathlib import Path

from . import config
from .client import MrktClient, from_nano, to_nano

FILE = config.ROOT / "autobid.json"
DEFAULTS = {"interval": 15, "step": 0.01, "items": [], "running": False, "notify": "all"}


# ── storage ──────────────────────────────────────────────────────────────────

def load(file=None) -> dict:
    """Settings and items from autobid.json, or from an account's own file."""
    file = file or FILE
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    out = {**DEFAULTS, **(data if isinstance(data, dict) else {})}
    out["_file"] = str(file)
    out["items"] = [i for i in out.get("items") or [] if isinstance(i, dict) and i.get("collection")]
    for i in out["items"]:
        i.setdefault("id", uuid.uuid4().hex[:8])
        i.setdefault("enabled", True)
        i.setdefault("transferable", False)
        i.setdefault("qty", 1)
        i.setdefault("orders", {})       # our order id -> bought from it
        i.setdefault("current", None)    # our live order id
    return out


def save(cfg: dict):
    file = Path(cfg.get("_file") or FILE)
    file.parent.mkdir(parents=True, exist_ok=True)
    data = {k: v for k, v in cfg.items() if k != "_file"}
    file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def new_item(collection, model=None, backdrop=None, symbol=None, qty=1, max_price=None,
             transferable=False, start=None) -> dict:
    return {"id": uuid.uuid4().hex[:8], "collection": collection, "model": model,
            "backdrop": backdrop, "symbol": symbol, "qty": int(qty), "max": max_price,
            "transferable": bool(transferable), "start": start, "enabled": True,
            "orders": {}, "current": None}


def title(item: dict) -> str:
    parts = [item["collection"]] + [item[k] for k in ("model", "backdrop", "symbol") if item.get(k)]
    return " / ".join(parts)


def mode_label(item: dict) -> str:
    return "Без трансферлока" if item.get("transferable") else "Любые"


def bought(item: dict) -> int:
    total = sum(int(v or 0) for v in (item.get("orders") or {}).values())
    return total - int(item.get("reset") or 0)


def describe(item: dict) -> str:
    state = "⏸ выкл" if not item.get("enabled") else (
        "✅ куплено" if bought(item) >= int(item["qty"]) else "▶ вкл")
    start = f", без конкурентов {item['start']:g}" if item.get("start") else ""
    return (f"{title(item)} — {bought(item)}/{item['qty']} шт., макс {item['max']:g} TON, "
            f"{mode_label(item)}{start}  [{state}]")


# ── one pass ─────────────────────────────────────────────────────────────────

def _log(msg: str, kind: str = "info"):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def _same_attrs(o: dict, item: dict) -> bool:
    return (o.get("collectionName") == item["collection"]
            and (o.get("modelName") or None) == (item.get("model") or None)
            and (o.get("backdropName") or None) == (item.get("backdrop") or None)
            and (o.get("symbolName") or None) == (item.get("symbol") or None))


def _ton(nano) -> str:
    return f"{from_nano(nano):.4f}".rstrip("0").rstrip(".") + " TON"


def target_price(item: dict, foreign_best: int | None, step: int, min_price: int) -> tuple[int, str]:
    cap = to_nano(item["max"])
    if foreign_best is None:
        start = to_nano(item["start"]) if item.get("start") else min_price
        return min(max(start, min_price), cap), "чужих ордеров нет"
    want = foreign_best + step
    if want > cap:
        return cap, f"чужой {_ton(foreign_best)} — выше потолка, стоим на максимуме"
    return max(want, min_price), f"чужой {_ton(foreign_best)} + {_ton(step)}"


class AutoBid:
    """notify(text, kind): kind is "move" (price change), "buy", "error" or "info"."""

    def __init__(self, cl: MrktClient, cfg: dict, notify=None, others=None):
        self.cl = cl
        self.cfg = cfg
        self.log = notify or _log
        # () -> order ids of our other accounts: never outbid ourselves
        self.others = others or (lambda: set())
        self.step = to_nano(cfg.get("step") or 0.01)
        limits = {}
        try:
            limits = cl.configs() or {}
        except Exception:
            pass
        self.min_price = int(limits.get("minSalePrice") or 0) or to_nano(0.01)
        self.max_qty = int(limits.get("maxGiftsInOrder") or 0) or None

    def tick(self):
        mine = {o.get("id"): o for o in self.cl.my_orders(limit=100)}
        for item in list(self.cfg["items"]):
            if not item.get("enabled") or item not in self.cfg["items"]:
                continue
            try:
                self.handle(item, mine)
            except RuntimeError as e:
                self.log(f"❌ {title(item)}: {e}", "error")
            time.sleep(1)
        save(self.cfg)

    def handle(self, item: dict, mine: dict):
        # Progress from our orders: what each of them has bought so far.
        before = bought(item)
        for oid in list(item["orders"]):
            if oid in mine:
                item["orders"][oid] = int(mine[oid].get("completedQuantity") or 0)
        if bought(item) > before:
            self.log(f"🛒 {title(item)}: куплено +{bought(item) - before} "
                     f"(всего {bought(item)}/{item['qty']})", "buy")
        cur = mine.get(item.get("current"))
        if cur is not None and not MrktClient.is_active(cur):
            cur = None
        if cur is None:
            item["current"] = None

        left = int(item["qty"]) - bought(item)
        if left <= 0:
            if cur is not None:
                self.cancel(item, cur, "всё куплено")
            if not item.get("done_notified"):
                item["done_notified"] = True
                self.log(f"🏁 {title(item)}: куплено всё ({item['qty']} шт.)", "buy")
            return
        item.pop("done_notified", None)
        if self.max_qty:
            left = min(left, self.max_qty)

        book = self.cl.orders(item["collection"], item.get("model"),
                              item.get("backdrop"), item.get("symbol"))
        ours = set(mine) | set(item["orders"]) | set(self.others())
        foreign = [o for o in book if _same_attrs(o, item) and not o.get("isMine")
                   and o.get("id") not in ours and MrktClient.is_active(o)]
        best = max((int(o.get("priceMaxNanoTONs") or 0) for o in foreign), default=None)
        price, why = target_price(item, best, self.step, self.min_price)

        if cur is not None:
            cur_left = int(cur.get("totalQuantity") or 0) - int(cur.get("completedQuantity") or 0)
            same = (int(cur.get("priceMaxNanoTONs") or 0) == price and cur_left == left
                    and bool(cur.get("isTransferable")) == bool(item.get("transferable")))
            if same:
                return
            old = int(cur.get("priceMaxNanoTONs") or 0)
            arrow = "⬆" if price > old else "⬇" if price < old else "↻"
            self.log(f"{arrow} {title(item)}: {_ton(old)} → {_ton(price)} ({why})", "move")
            if not self.cancel(item, cur, None):
                return
        else:
            self.log(f"➕ {title(item)}: ставлю {left} шт. по {_ton(price)} ({why})", "move")
        self.create(item, price, left)

    def cancel(self, item, order, reason) -> bool:
        try:
            self.cl.cancel_order(order["id"])
        except RuntimeError as e:
            self.log(f"❌ {title(item)}: не снял старый ордер: {e}", "error")
            return False
        if reason:
            self.log(f"🗑 {title(item)}: ордер снят — {reason}", "info")
        item["current"] = None
        return True

    def create(self, item, price, qty):
        try:
            res = self.cl.create_order(item["collection"], price, qty, price, item.get("model"),
                                       item.get("backdrop"), item.get("symbol"),
                                       bool(item.get("transferable")))
        except RuntimeError as e:
            hint = (" — на балансе не хватает TON" if "INSUFFICIENT_ORDER_CREATOR_BALANCE"
                    in str(e) else "")
            self.log(f"❌ {title(item)}: ордер не поставлен: {e}{hint}", "error")
            return
        oid = res.get("id") if isinstance(res, dict) else None
        if not oid:
            # The response had no id: find the new order among ours.
            for o in self.cl.my_orders(limit=20):
                if _same_attrs(o, item) and MrktClient.is_active(o) \
                        and int(o.get("priceMaxNanoTONs") or 0) == price:
                    oid = o.get("id")
                    break
        if oid:
            item["current"] = oid
            item["orders"].setdefault(oid, 0)
        self.log(f"✅ {title(item)}: стоит {qty} шт. по {_ton(price)}", "move")


def run(cl: MrktClient):
    cfg = load()
    active = [i for i in cfg["items"] if i.get("enabled") and bought(i) < int(i["qty"])]
    if not active:
        print("Нет включённых позиций с некупленным количеством — добавь их в настройках авто-перебива.")
        return
    bot = AutoBid(cl, cfg)
    print(f"▶ Авто-перебив: позиций {len(active)}, шаг {from_nano(bot.step):g} TON, "
          f"проверка каждые {cfg['interval']} с. Остановить — Ctrl+C.")
    for i in active:
        print("   • " + describe(i))
    try:
        while True:
            try:
                bot.tick()
            except RuntimeError as e:
                _log(f"❌ {e}")
            if not any(i.get("enabled") and bought(i) < int(i["qty"]) for i in cfg["items"]):
                _log("🏁 Всё куплено, авто-перебив остановлен.")
                return
            time.sleep(max(3, int(cfg.get("interval") or 15)))
    except KeyboardInterrupt:
        print("\n⏹ Остановлено.")
        live = [i for i in cfg["items"] if i.get("current")]
        if live:
            try:
                ans = input(f"Снять выставленные ордера ({len(live)})? (y/N): ").strip().lower()
            except (KeyboardInterrupt, EOFError):
                ans = ""
            if ans in ("y", "yes", "д", "да"):
                mine = {o.get("id"): o for o in cl.my_orders()}
                for i in live:
                    o = mine.get(i["current"])
                    if o and MrktClient.is_active(o):
                        bot.cancel(i, o, "остановка")
                    i["current"] = None
        save(cfg)


def has_work(cfg: dict) -> bool:
    return any(i.get("enabled") and bought(i) < int(i["qty"]) for i in cfg["items"])
