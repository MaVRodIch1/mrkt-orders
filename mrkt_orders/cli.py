"""
Command line for @mrkt buy orders:

    python -m mrkt_orders balance
    python -m mrkt_orders collections -q pepe
    python -m mrkt_orders attrs PlushPepe
    python -m mrkt_orders top PlushPepe --model "Kung Fu Pepe"
    python -m mrkt_orders create PlushPepe --price 1500 --qty 1
    python -m mrkt_orders create PlushPepe --above-top 1 --max 1600 --price 1400
    python -m mrkt_orders place orders.json
    python -m mrkt_orders list
    python -m mrkt_orders cancel <id> [<id> ...] | --all
    python -m mrkt_orders setup        # API keys, bot token, Telegram login, proxy
    python -m mrkt_orders              # no command: the Telegram bot
    python -m mrkt_orders menu         # console menu instead of the bot

Session and API keys: --session / MRKT_SESSION, --api-id / API_ID,
--api-hash / API_HASH, --proxy / MRKT_PROXY (also read from .env).
"""
import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from . import config
from .client import MrktClient, from_nano, to_nano
from .tg import mrkt_init_data


def _ton(nano) -> str:
    return f"{from_nano(nano):g} TON"


def _attrs(o: dict) -> str:
    parts = [o.get("collectionName") or "?"]
    for key in ("modelName", "backdropName", "symbolName"):
        if o.get(key):
            parts.append(o[key])
    return " / ".join(parts)


def _confirm(text: str, yes: bool) -> bool:
    if yes:
        return True
    return input(f"{text} (yes/n): ").strip().lower() in ("yes", "y", "да")


def connect(session, api_id, api_hash, proxy=None) -> MrktClient:
    """Logged-in @mrkt client; re-logs in by itself when the token expires."""
    session = config.resolve_session(session)

    def fresh():
        # Bounded: a hung Telegram connection must not freeze the account's farm forever.
        async def get():
            return await asyncio.wait_for(
                mrkt_init_data(session, int(api_id), str(api_hash), proxy), 120)
        try:
            return asyncio.run(get())
        except RuntimeError:
            raise
        except (TimeoutError, asyncio.TimeoutError) as e:
            raise RuntimeError("не удалось получить вход в @mrkt: Telegram не ответил "
                               "за 2 минуты") from e
        except Exception as e:
            raise RuntimeError(f"не удалось получить вход в @mrkt через Telegram: "
                               f"{type(e).__name__}: {e}") from e

    cl = MrktClient(*fresh(), proxy)
    cl.refresh = fresh
    cl.auth()
    return cl


def _connect(args) -> MrktClient:
    if not args.session:
        sys.exit("Нет сессии. Запусти `python -m mrkt_orders setup` (или укажи --session)")
    if not (args.api_id and args.api_hash):
        sys.exit("Нет API_ID и API_HASH. Запусти `python -m mrkt_orders setup`")
    return connect(args.session, args.api_id, args.api_hash, args.proxy)


def _limits(cl: MrktClient) -> dict:
    try:
        return cl.configs() or {}
    except Exception:
        return {}


def _plan(cl, spec: dict, mine: list) -> tuple[int | None, str]:
    """Bid price (nano) for one order spec, or (None, reason to skip)."""
    if spec.get("above_top") is None:
        if spec.get("price") is None:
            return None, "нет цены: задай price или above_top + max"
        return to_nano(spec["price"]), "фиксированная цена"
    if spec.get("max") is None:
        return None, "above_top без max — потолок цены обязателен"
    cap = to_nano(spec["max"])
    top = cl.top_order(spec["collection"], spec.get("model"),
                       spec.get("backdrop"), spec.get("symbol"))
    if not top:
        if spec.get("price") is None:
            return None, "ордеров нет, а стартовая price не задана"
        return min(to_nano(spec["price"]), cap), "ордеров нет — стартовая цена"
    top_nano = int(top["priceMaxNanoTONs"])
    own_best = max((int(o.get("priceMaxNanoTONs") or 0) for o in mine
                    if MrktClient.is_active(o) and _same(o, spec)), default=0)
    if own_best >= top_nano:
        return None, f"лучший ордер уже твой ({_ton(own_best)})"
    price = top_nano + to_nano(spec["above_top"])
    if price > cap:
        return None, f"топ {_ton(top_nano)} + шаг выше потолка {_ton(cap)}"
    return price, f"топ {_ton(top_nano)} + {spec['above_top']} TON"


def _same(order: dict, spec: dict) -> bool:
    return (order.get("collectionName") == spec["collection"]
            and (order.get("modelName") or None) == (spec.get("model") or None)
            and (order.get("backdropName") or None) == (spec.get("backdrop") or None)
            and (order.get("symbolName") or None) == (spec.get("symbol") or None))


def _place(cl, specs: list, yes: bool):
    limits = _limits(cl)
    max_qty = limits.get("maxGiftsInOrder")
    min_price = limits.get("minSalePrice")
    mine = cl.my_orders()
    placed = 0
    for spec in specs:
        what = _attrs({"collectionName": spec["collection"], "modelName": spec.get("model"),
                       "backdropName": spec.get("backdrop"), "symbolName": spec.get("symbol")})
        qty = int(spec.get("qty") or 1)
        if max_qty and qty > int(max_qty):
            print(f"⏭  {what}: количество {qty} больше лимита {max_qty}")
            continue
        price, why = _plan(cl, spec, mine)
        if price is None:
            print(f"⏭  {what}: {why}")
            continue
        if min_price and price < int(min_price):
            print(f"⏭  {what}: цена {_ton(price)} ниже минимума {_ton(min_price)}")
            continue
        low = to_nano(spec["min"]) if spec.get("min") is not None else price
        print(f"➡  {what}: {qty} шт. по {_ton(price)} ({why}), "
              f"заблокируется {_ton(price * qty)}")
        if not _confirm("Поставить ордер?", yes):
            continue
        try:
            res = cl.create_order(spec["collection"], price, qty, min(low, price),
                                  spec.get("model"), spec.get("backdrop"),
                                  spec.get("symbol"), bool(spec.get("transferable")))
            placed += 1
            oid = (res or {}).get("id") if isinstance(res, dict) else None
            print(f"✅ ордер поставлен{f' (id {oid})' if oid else ''}")
        except RuntimeError as e:
            hint = (" — на балансе не хватает TON" if "INSUFFICIENT_ORDER_CREATOR_BALANCE"
                    in str(e) else "")
            print(f"❌ {e}{hint}")
    print(f"Готово: поставлено {placed} из {len(specs)}")


def show_balance(cl):
    b = cl.balance() or {}
    if not isinstance(b, dict):
        print(f"Баланс: {b}")
        return
    for k, v in b.items():
        if isinstance(v, (int, float)) and ("nano" in k.lower() or k.lower().startswith(("hard", "ton"))):
            print(f"{k}: {from_nano(v):g} TON")
        else:
            print(f"{k}: {v}")


def floor_of(c: dict):
    """Floor price (nano) of a collection entry, whatever the key is called."""
    for k, v in c.items():
        if "floor" in k.lower() and isinstance(v, (int, float)) and v:
            return v
    return None


def cmd_balance(cl, args):
    show_balance(cl)


def cmd_collections(cl, args):
    q = (args.query or "").lower()
    for c in cl.collections() or []:
        name, title = c.get("name"), c.get("title")
        if q and q not in f"{name} {title}".lower():
            continue
        floor = floor_of(c)
        print(f"{name:<28} {title or '':<28} {('floor ' + _ton(floor)) if floor else ''}")


def attr_names(items, key: str) -> list[str]:
    """Names from /gifts/models|backdrops|symbols (objects or plain strings)."""
    out = set()
    for i in items or []:
        name = i if isinstance(i, str) else (i.get(key) or i.get("name") or i.get("title"))
        if name:
            out.add(name)
    return sorted(out)


def cmd_attrs(cl, args):
    for title, items, key in (("Модели", cl.models(args.collection), "modelName"),
                              ("Фоны", cl.backdrops(args.collection), "backdropName"),
                              ("Символы", cl.symbols(args.collection), "symbolName")):
        names = attr_names(items, key)
        print(f"{title} ({len(names)}): {', '.join(names)}")


def cmd_top(cl, args):
    top = cl.top_order(args.collection, args.model, args.backdrop, args.symbol)
    if not top:
        print("Ордеров на покупку нет")
        return
    print(f"Лучший ордер: {_ton(top['priceMaxNanoTONs'])}  ({_attrs({**top, 'collectionName': args.collection})})")


def _spec_from_args(args) -> dict:
    return {"collection": args.collection, "model": args.model, "backdrop": args.backdrop,
            "symbol": args.symbol, "price": args.price, "min": args.min,
            "above_top": args.above_top, "max": args.max, "qty": args.qty,
            "transferable": args.transferable}


def cmd_create(cl, args):
    _place(cl, [_spec_from_args(args)], args.yes)


def cmd_place(cl, args):
    specs = json.loads(Path(args.file).read_text(encoding="utf-8"))
    if isinstance(specs, dict):
        specs = specs.get("orders") or []
    bad = [s for s in specs if not s.get("collection")]
    if bad:
        sys.exit(f"В {args.file} у {len(bad)} ордеров нет поля collection")
    _place(cl, specs, args.yes)


def order_line(o: dict) -> str:
    active = MrktClient.is_active(o)
    return (f"{'🟢' if active else '⚪'} {_attrs(o):<45} {_ton(o.get('priceMaxNanoTONs'))}  "
            f"куплено {o.get('completedQuantity') or 0}/{o.get('totalQuantity')}  "
            f"до {o.get('endAt') or '—'}  id {o.get('id')}")


def cmd_list(cl, args):
    shown = 0
    for o in cl.my_orders():
        if not MrktClient.is_active(o) and not args.all:
            continue
        shown += 1
        print(order_line(o))
    if not shown:
        print("Активных ордеров нет" if not args.all else "Ордеров нет")


def cmd_cancel(cl, args):
    ids = list(args.ids)
    if args.all:
        ids = [o.get("id") for o in cl.my_orders() if MrktClient.is_active(o)]
    if not ids:
        print("Нечего отменять")
        return
    if not _confirm(f"Отменить ордеров: {len(ids)}?", args.yes):
        return
    for oid in ids:
        try:
            cl.cancel_order(oid)
            print(f"✅ отменён {oid}")
        except RuntimeError as e:
            print(f"❌ {oid}: {e}")


def cmd_farm(cl, args):
    from .farm import run
    run(cl)


def cmd_autobid(cl, args):
    from .autobid import run
    run(cl)


def _add_attr_args(p):
    p.add_argument("collection", help="имя коллекции (как в `collections`)")
    p.add_argument("--model")
    p.add_argument("--backdrop")
    p.add_argument("--symbol")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="mrkt_orders", description="Ордера на покупку подарков в @mrkt")
    ap.add_argument("--session", default=os.getenv("MRKT_SESSION"),
                    help="Telethon .session аккаунта, с которого ставятся ордера")
    ap.add_argument("--api-id", default=os.getenv("API_ID"))
    ap.add_argument("--api-hash", default=os.getenv("API_HASH"))
    ap.add_argument("--proxy", default=os.getenv("MRKT_PROXY"),
                    help="socks5://user:pass@host:port или host:port:user:pass")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("balance", help="баланс").set_defaults(fn=cmd_balance)
    p = sub.add_parser("collections", help="коллекции подарков")
    p.add_argument("-q", "--query")
    p.set_defaults(fn=cmd_collections)
    p = sub.add_parser("attrs", help="модели, фоны и символы коллекции")
    p.add_argument("collection")
    p.set_defaults(fn=cmd_attrs)
    p = sub.add_parser("top", help="лучший ордер на покупку")
    _add_attr_args(p)
    p.set_defaults(fn=cmd_top)

    p = sub.add_parser("create", help="поставить ордер")
    _add_attr_args(p)
    p.add_argument("--price", type=float, help="цена за подарок, TON (при --above-top — стартовая, если ордеров нет)")
    p.add_argument("--min", type=float, help="нижняя граница цены, TON (по умолчанию = цене)")
    p.add_argument("--above-top", type=float, help="перебить лучший ордер на N TON")
    p.add_argument("--max", type=float, help="потолок цены при --above-top, TON")
    p.add_argument("--qty", type=int, default=1, help="сколько подарков купить")
    p.add_argument("--transferable", action="store_true", help="только без блокировки передачи")
    p.add_argument("-y", "--yes", action="store_true", help="без подтверждения")
    p.set_defaults(fn=cmd_create)

    p = sub.add_parser("place", help="поставить ордера из JSON-файла")
    p.add_argument("file")
    p.add_argument("-y", "--yes", action="store_true")
    p.set_defaults(fn=cmd_place)

    p = sub.add_parser("list", help="мои ордера")
    p.add_argument("--all", action="store_true", help="вместе с завершёнными")
    p.set_defaults(fn=cmd_list)

    p = sub.add_parser("cancel", help="отменить ордера")
    p.add_argument("ids", nargs="*")
    p.add_argument("--all", action="store_true", help="все активные")
    p.add_argument("-y", "--yes", action="store_true")
    p.set_defaults(fn=cmd_cancel)

    sub.add_parser("autobid", help="авто-перебив по autobid.json (настраивается в меню, пункт 9)") \
        .set_defaults(fn=cmd_autobid)
    sub.add_parser("farm", help="фарм баллов ивента по farm.json (настраивается в боте)") \
        .set_defaults(fn=cmd_farm)

    sub.add_parser("setup", help="настройка: API-ключи, вход в Telegram, прокси")
    sub.add_parser("bot", help="Telegram-бот (то же, что запуск без команды)")
    sub.add_parser("menu", help="консольное меню вместо бота")
    return ap


def _utf8_console():
    # Windows consoles default to cp866/cp1251 and choke on emoji.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main(argv=None):
    _utf8_console()
    config.load_dotenv()
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv == ["bot"]:
        from .tgbot import run as run_bot
        run_bot()
        return
    if argv == ["menu"]:
        from .menu import run
        run()
        return
    args = build_parser().parse_args(argv)
    if args.cmd == "setup":
        from .wizard import full_setup
        full_setup()
        return
    if args.cmd in ("menu", "bot"):
        return
    cl = _connect(args)
    args.fn(cl, args)
