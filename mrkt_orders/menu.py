"""Interactive menu: everything without remembering commands."""
import json
import os

from . import autobid, config, wizard
from .cli import (_attrs, _place, _ton, attr_names, connect, floor_of, order_line,
                  show_balance)
from .client import MrktClient

MENU = """
════════ mrkt_orders — ордера на покупку подарков в @mrkt ════════
 1. Баланс
 2. Мои ордера
 3. Поставить ордер (пошагово)
 4. Поставить ордера из orders.json
 5. Отменить ордера
 6. Узнать лучший ордер (цену топа)
 7. Коллекции: поиск, модели, фоны, символы
 8. Настройки: аккаунт, прокси, API-ключи
 9. Авто-перебив (держать ордера в топе)
 0. Выход
"""

PAGE = 30


class Menu:
    def __init__(self):
        self.cl: MrktClient | None = None
        self._collections = None

    # ── connection ────────────────────────────────────────────────────────────

    def client(self) -> MrktClient:
        if self.cl is None:
            print("⏳ Подключаюсь к @mrkt…")
            self.cl = connect(os.getenv("MRKT_SESSION"), os.getenv("API_ID"),
                              os.getenv("API_HASH"), os.getenv("MRKT_PROXY"))
            print("✅ Подключено")
        return self.cl

    def collections(self) -> list:
        if self._collections is None:
            self._collections = [c for c in self.client().collections() or []
                                 if isinstance(c, dict) and c.get("name")]
        return self._collections

    # ── pickers ───────────────────────────────────────────────────────────────

    @staticmethod
    def pick(options: list[tuple[str, str]], what: str, optional: bool):
        """Choose one (value, label) by number or by typing part of its name.
        Empty input -> None when optional. Returns value."""
        shown = options
        while True:
            if len(shown) <= PAGE:
                for i, (_, label) in enumerate(shown, 1):
                    print(f"  {i:>3}. {label}")
            else:
                print(f"  …вариантов {len(shown)} — введи часть названия, чтобы сузить список")
            hint = "Enter — любой, " if optional else ""
            raw = input(f"{what} ({hint}номер или часть названия): ").strip()
            if not raw:
                if optional:
                    return None
                continue
            if raw.isdigit() and len(shown) <= PAGE and 1 <= int(raw) <= len(shown):
                return shown[int(raw) - 1][0]
            exact = [o for o in options if o[0].lower() == raw.lower()]
            if exact:
                return exact[0][0]
            found = [o for o in options if raw.lower() in f"{o[0]} {o[1]}".lower()]
            if len(found) == 1:
                print(f"  → {found[0][1]}")
                return found[0][0]
            if not found:
                print("  Ничего не нашлось, попробуй иначе.")
                shown = options
                continue
            shown = found

    def pick_collection(self) -> str:
        opts = []
        for c in self.collections():
            floor = floor_of(c)
            label = f"{c.get('title') or c['name']}  [{c['name']}]"
            if floor:
                label += f"  floor {_ton(floor)}"
            opts.append((c["name"], label))
        opts.sort(key=lambda o: o[1].lower())
        return self.pick(opts, "Коллекция", optional=False)

    def pick_attr(self, collection: str, kind: str):
        fetch, key, title = {
            "model": (self.client().models, "modelName", "Модель"),
            "backdrop": (self.client().backdrops, "backdropName", "Фон"),
            "symbol": (self.client().symbols, "symbolName", "Символ"),
        }[kind]
        names = attr_names(fetch(collection), key)
        if not names:
            return None
        print(f"\n{title}: всего {len(names)}.")
        return self.pick([(n, n) for n in names], title, optional=True)

    # ── actions ───────────────────────────────────────────────────────────────

    def balance(self):
        show_balance(self.client())

    def my_orders(self):
        orders = self.client().my_orders()
        active = [o for o in orders if MrktClient.is_active(o)]
        print(f"Активных: {len(active)}, всего за историю: {len(orders)}")
        for o in active:
            print(order_line(o))
        done = [o for o in orders if not MrktClient.is_active(o)]
        if done and wizard._yes("Показать завершённые?"):
            for o in done[:50]:
                print(order_line(o))

    def build_spec(self) -> dict:
        spec = {"collection": self.pick_collection()}
        for kind in ("model", "backdrop", "symbol"):
            spec[kind] = self.pick_attr(spec["collection"], kind)
        spec = {k: v for k, v in spec.items() if v}
        top = self.client().top_order(spec["collection"], spec.get("model"),
                                      spec.get("backdrop"), spec.get("symbol"))
        print(f"\n📌 {_attrs({'collectionName': spec['collection'], 'modelName': spec.get('model'), 'backdropName': spec.get('backdrop'), 'symbolName': spec.get('symbol')})}")
        print(f"   Лучший ордер сейчас: {_ton(top['priceMaxNanoTONs']) if top else 'ордеров нет'}")

        print("\nКак ставить цену?\n"
              "  1. Фиксированная цена\n"
              "  2. Перебить лучший ордер на шаг, но не дороже потолка")
        mode = ""
        while mode not in ("1", "2"):
            mode = input("Выбор (1/2): ").strip()
        if mode == "1":
            spec["price"] = ask_ton("Цена за 1 подарок, TON")
        else:
            spec["above_top"] = ask_ton("На сколько TON перебить лучший ордер", default=0.1)
            spec["max"] = ask_ton("Потолок цены (дороже не ставить), TON")
            if not top:
                spec["price"] = ask_ton("Ордеров пока нет. С какой цены начать, TON")
        spec["qty"] = ask_int("Сколько подарков купить", default=1)
        if wizard._yes("Только подарки, которые можно сразу передать (без блокировки)?"):
            spec["transferable"] = True
        return spec

    def create(self):
        spec = self.build_spec()
        print()
        _place(self.client(), [spec], yes=False)
        if wizard._yes("Сохранить этот ордер в orders.json, чтобы потом ставить пачкой?"):
            specs = load_orders()
            specs.append(spec)
            config.ORDERS_FILE.write_text(json.dumps(specs, ensure_ascii=False, indent=2),
                                          encoding="utf-8")
            print(f"✅ Сохранено. В orders.json ордеров: {len(specs)}")

    def place_file(self):
        specs = load_orders()
        if not specs:
            print("orders.json пуст или его нет. Создай ордер через пункт 3 и сохрани его — "
                  "или скопируй orders.example.json в orders.json и поправь.")
            return
        print(f"В orders.json ордеров: {len(specs)}")
        _place(self.client(), specs, yes=wizard._yes("Ставить все без подтверждения каждого?"))

    def cancel(self):
        active = [o for o in self.client().my_orders() if MrktClient.is_active(o)]
        if not active:
            print("Активных ордеров нет")
            return
        for i, o in enumerate(active, 1):
            print(f"  {i:>3}. {order_line(o)}")
        raw = input("Какие отменить? Номера через пробел, «все» — все, Enter — назад: ").strip().lower()
        if not raw:
            return
        if raw in ("все", "all", "*"):
            chosen = active
        else:
            nums = {int(x) for x in raw.replace(",", " ").split() if x.isdigit()}
            chosen = [active[n - 1] for n in sorted(nums) if 1 <= n <= len(active)]
        if not chosen or not wizard._yes(f"Отменить ордеров: {len(chosen)}?"):
            return
        for o in chosen:
            try:
                self.client().cancel_order(o["id"])
                print(f"✅ отменён: {_attrs(o)}")
            except RuntimeError as e:
                print(f"❌ {_attrs(o)}: {e}")

    def top(self):
        coll = self.pick_collection()
        model = self.pick_attr(coll, "model")
        backdrop = self.pick_attr(coll, "backdrop")
        symbol = self.pick_attr(coll, "symbol")
        top = self.client().top_order(coll, model, backdrop, symbol)
        what = _attrs({"collectionName": coll, "modelName": model,
                       "backdropName": backdrop, "symbolName": symbol})
        print(f"\n{what}: {('лучший ордер ' + _ton(top['priceMaxNanoTONs'])) if top else 'ордеров нет'}")

    def browse(self):
        coll = self.pick_collection()
        c = next((x for x in self.collections() if x["name"] == coll), {})
        print(f"\n{c.get('title') or coll}  [{coll}]" +
              (f"  floor {_ton(floor_of(c))}" if floor_of(c) else ""))
        for title, fetch, key in (("Модели", self.client().models, "modelName"),
                                  ("Фоны", self.client().backdrops, "backdropName"),
                                  ("Символы", self.client().symbols, "symbolName")):
            names = attr_names(fetch(coll), key)
            print(f"\n{title} ({len(names)}): {', '.join(names)}")

    # ── auto-outbid ─────────────────────────────────────────────────────────────

    def autobid(self):
        while True:
            cfg = autobid.load()
            print("\n════════ Авто-перебив ════════")
            print(f"Шаг перебива {cfg['step']:g} TON, проверка каждые {cfg['interval']} с.")
            if cfg["items"]:
                for n, it in enumerate(cfg["items"], 1):
                    print(f"  {n}. {autobid.describe(it)}")
            else:
                print("  Позиций пока нет — добавь коллекцию.")
            print("\n 1. ▶ Запустить\n 2. Добавить коллекцию\n 3. Изменить позицию\n"
                  " 4. Удалить позицию\n 5. Шаг и интервал\n 0. Назад")
            ch = input("Пункт: ").strip()
            if ch in ("0", ""):
                return
            if ch == "1":
                autobid.run(self.client())
                input("\nEnter — назад…")
            elif ch == "2":
                self.autobid_add(cfg)
            elif ch in ("3", "4") and cfg["items"]:
                it = self.pick_item(cfg)
                if it is None:
                    continue
                if ch == "4":
                    if it.get("current"):
                        print("⚠️  У позиции есть выставленный ордер — он останется. "
                              "Снять его можно в пункте 5 главного меню.")
                    if wizard._yes(f"Удалить «{autobid.title(it)}»?"):
                        cfg["items"].remove(it)
                        autobid.save(cfg)
                else:
                    self.autobid_edit(cfg, it)
            elif ch == "5":
                cfg["step"] = ask_ton("Шаг перебива, TON", default=cfg["step"])
                cfg["interval"] = ask_int("Проверять каждые N секунд", default=int(cfg["interval"]))
                autobid.save(cfg)

    @staticmethod
    def pick_item(cfg):
        raw = input("Номер позиции: ").strip()
        if raw.isdigit() and 1 <= int(raw) <= len(cfg["items"]):
            return cfg["items"][int(raw) - 1]
        return None

    @staticmethod
    def ask_mode(current: bool | None = None) -> bool:
        print("Какие подарки покупать?\n  1. Без трансферлока (только те, что можно сразу передать)\n"
              "  2. Любые")
        default = "" if current is None else ("1" if current else "2")
        while True:
            raw = input(f"Выбор (1/2){f' [{default}]' if default else ''}: ").strip() or default
            if raw in ("1", "2"):
                return raw == "1"

    def autobid_add(self, cfg):
        coll = self.pick_collection()
        model = self.pick_attr(coll, "model")
        backdrop = self.pick_attr(coll, "backdrop")
        symbol = self.pick_attr(coll, "symbol")
        item = autobid.new_item(coll, model, backdrop, symbol)
        book = self.client().orders(coll, model, backdrop, symbol)
        foreign = [o for o in book if autobid._same_attrs(o, item) and not o.get("isMine")
                   and MrktClient.is_active(o)]
        print(f"\n📌 {autobid.title(item)}")
        if foreign:
            print("   Чужие ордера (точная сумма):")
            for o in foreign[:5]:
                print(f"     {autobid._ton(o['priceMaxNanoTONs'])} × "
                      f"{int(o.get('totalQuantity') or 0) - int(o.get('completedQuantity') or 0)} шт."
                      f"{'  без трансферлока' if o.get('isTransferable') else ''}")
        else:
            print("   Чужих ордеров нет")
        item["qty"] = ask_int("Сколько подарков купить всего", default=1)
        item["max"] = ask_ton("Максимально допустимая цена за 1 подарок, TON")
        item["transferable"] = self.ask_mode()
        raw = input("Цена, если чужих ордеров нет, TON (Enter — минимальная в @mrkt): ")
        raw = raw.strip().replace(",", ".")
        try:
            item["start"] = float(raw) if raw else None
        except ValueError:
            item["start"] = None
        cfg["items"].append(item)
        autobid.save(cfg)
        print("✅ Добавлено: " + autobid.describe(item))

    def autobid_edit(self, cfg, it):
        print("\n" + autobid.describe(it))
        print(" 1. Количество\n 2. Максимальная цена\n 3. Без трансферлока / Любые\n"
              " 4. Цена без конкурентов\n 5. Включить / выключить\n 6. Сбросить счётчик купленного")
        ch = input("Что изменить: ").strip()
        if ch == "1":
            it["qty"] = ask_int("Сколько купить всего", default=int(it["qty"]))
        elif ch == "2":
            it["max"] = ask_ton("Максимальная цена, TON", default=it["max"])
        elif ch == "3":
            it["transferable"] = self.ask_mode(it.get("transferable"))
        elif ch == "4":
            raw = input("Цена, если чужих ордеров нет, TON (Enter — минимальная): ")
            raw = raw.strip().replace(",", ".")
            try:
                it["start"] = float(raw) if raw else None
            except ValueError:
                pass
        elif ch == "5":
            it["enabled"] = not it.get("enabled")
        elif ch == "6":
            # Count from now on: what was bought so far stops counting.
            it["reset"] = int(it.get("reset") or 0) + autobid.bought(it)
        else:
            return
        autobid.save(cfg)
        print("✅ " + autobid.describe(it))

    def settings(self):
        wizard.full_setup()
        self.cl = None
        self._collections = None

    def run(self):
        actions = {"1": self.balance, "2": self.my_orders, "3": self.create,
                   "4": self.place_file, "5": self.cancel, "6": self.top,
                   "7": self.browse, "8": self.settings, "9": self.autobid}
        while True:
            print(MENU)
            try:
                choice = input("Пункт: ").strip()
            except (KeyboardInterrupt, EOFError):
                print()
                return
            if choice in ("0", "q", "exit", "выход"):
                return
            fn = actions.get(choice)
            if not fn:
                continue
            try:
                fn()
            except KeyboardInterrupt:
                print("\n↩ Отменено")
            except EOFError:
                return
            except Exception as e:
                print(f"❌ Ошибка: {e}")
                if self.cl is None:
                    print("   Проверь интернет/прокси (пункт 8) и что аккаунт авторизован.")
            try:
                input("\nEnter — в меню…")
            except (KeyboardInterrupt, EOFError):
                return


def ask_ton(prompt: str, default: float | None = None) -> float:
    while True:
        raw = input(f"{prompt}{f' [{default:g}]' if default is not None else ''}: ")
        raw = raw.strip().replace(",", ".")
        if not raw and default is not None:
            return default
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
        print("  Нужно положительное число, например 12.5")


def ask_int(prompt: str, default: int = 1) -> int:
    while True:
        raw = input(f"{prompt} [{default}]: ").strip()
        if not raw:
            return default
        if raw.isdigit() and int(raw) > 0:
            return int(raw)
        print("  Нужно целое число больше нуля")


def load_orders() -> list:
    try:
        data = json.loads(config.ORDERS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if isinstance(data, dict):
        data = data.get("orders") or []
    return [s for s in data if isinstance(s, dict) and s.get("collection")]


def run():
    try:
        if not wizard.ensure_ready():
            print("\nНастройка не завершена. Запусти ещё раз, когда будет всё под рукой.")
            input("Enter — выход…")
            return
    except (KeyboardInterrupt, EOFError):
        print()
        return
    Menu().run()
