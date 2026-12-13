"""
Telegram bot: the whole program behind buttons.

Only owners (ADMIN_IDS in .env) can use it. The first owner claims the bot with a
one-time PIN printed in the console. The trading account is added from the bot:
phone number -> login code on an inline keypad (a code sent as a chat message is
burnt by Telegram) -> 2FA password, or by uploading a Telethon .session file.
Several accounts can be added at once: a list of phone numbers (logged in one after
another) or several .session files / a .zip archive of them. Every account runs its own
auto-outbid and farming at the same time; the menu buttons work with the selected one.
"""
import asyncio
import html
import io
import json
import logging
import math
import os
import re
import secrets
import shutil
import threading
import time
import traceback
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import (TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter,
                                TelegramServerError)
from aiogram.filters import Command, CommandStart, Filter, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (BotCommand, CallbackQuery, ErrorEvent, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)
from telethon import errors as tg_errors

from . import autobid, config, farm
from .cli import attr_names, connect, floor_of
from .client import MrktClient, from_nano, normalize_proxy, to_nano
from .tg import _client, session_user

log = logging.getLogger("mrkt_orders.bot")
ACCOUNTS_FILE = config.SESSIONS_DIR / "accounts.json"
STATE_DIR = config.ROOT / "accounts"    # each account's auto-outbid and farm: <session>.autobid.json
PER_PAGE = 24
SESSION_MAX = 5_000_000     # one .session file
ZIP_MAX = 20_000_000        # Bot API download limit
ZIP_FILES_MAX = 100


class NoAccount(Exception):
    pass


class St(StatesGroup):
    pick = State()        # choosing from a list; text = search
    value = State()       # typing a number / text for a field
    phone = State()       # login: phone number
    code = State()        # login: keypad
    password = State()    # login: 2FA password
    upload = State()      # waiting for .session files / .zip


class Locked:
    """MrktClient shared by the auto-outbid thread and button handlers: one call at a time."""

    def __init__(self, cl: MrktClient):
        self._cl = cl
        self._lock = threading.Lock()

    def __getattr__(self, name):
        attr = getattr(self._cl, name)
        if not callable(attr):
            return attr

        def call(*a, **kw):
            with self._lock:
                return attr(*a, **kw)
        return call


# ── helpers ──────────────────────────────────────────────────────────────────

def esc(s) -> str:
    return html.escape(str(s))


def ton(nano) -> str:
    return autobid._ton(nano)


def num(x) -> str:
    return f"{float(x):g}"


def where(e: BaseException) -> str:
    """file:line of the program's own code that raised, for error messages."""
    frames = traceback.extract_tb(e.__traceback__)
    own = [f for f in frames if "mrkt_orders" in f.filename] or frames
    if not own:
        return ""
    f = own[-1]
    return f" [{Path(f.filename).name}:{f.lineno} {f.name}]"


def backoff(fails: int) -> int:
    """Seconds before the next try after this many failed passes in a row: 30, 60, … 300."""
    return min(300, 15 * 2 ** min(fails, 5))


def kb(*rows) -> InlineKeyboardMarkup:
    """kb([("text", "data"), ...], ...) -> inline keyboard."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows if row])


BACK = [("« Меню", "m")]


def load_accounts() -> dict:
    try:
        return json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_account(path: Path, me):
    acc = load_accounts()
    name = " ".join(x for x in (me.first_name, me.last_name) if x) or "без имени"
    acc[path.name] = name + (f" (@{me.username})" if me.username else "") + f" · id {me.id}"
    config.atomic_write(ACCOUNTS_FILE, json.dumps(acc, ensure_ascii=False, indent=2))


def known_ids(exclude: Path | None = None) -> dict[int, Path]:
    """Telegram user id -> session file, for the accounts already added."""
    labels = load_accounts()
    out = {}
    for f in session_files():
        if exclude and f.resolve() == exclude.resolve():
            continue
        m = re.search(r"id (\d+)$", labels.get(f.name, ""))
        if m:
            out[int(m.group(1))] = f
    return out


def free_session_path(name: str) -> Path:
    """sessions/<name>.session, or <name>_N.session if taken."""
    stem = re.split(r"[\\/]", name)[-1].removesuffix(".session").strip() or "account"
    config.SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    path = config.SESSIONS_DIR / f"{stem}.session"
    n = 1
    while path.exists():
        path = config.SESSIONS_DIR / f"{stem}_{n}.session"
        n += 1
    return path


def remove_session(path: Path):
    for p in (path, Path(str(path) + "-journal")):
        try:
            p.unlink()
        except OSError:
            pass


def parse_phones(text: str) -> tuple[list[str], list[str]]:
    """Phone numbers from a message: one per line, or separated by , ; or a space before +."""
    good, bad = [], []
    for part in re.split(r"[\n,;]+|\s+(?=\+)", text):
        if not part.strip():
            continue
        phone = "+" + re.sub(r"[^\d]", "", part)
        if len(phone) < 9:
            bad.append(part.strip())
        elif phone not in good:
            good.append(phone)
    return good, bad


def session_files() -> list[Path]:
    if not config.SESSIONS_DIR.exists():
        return []
    return sorted(config.SESSIONS_DIR.glob("*.session"))


def current_session() -> Path | None:
    p = config.resolve_session(os.getenv("MRKT_SESSION"))
    if not p:
        return None
    p = Path(p)
    if not p.suffix:
        p = p.with_suffix(".session")
    return p if p.exists() else None


def account_label(path: Path | None) -> str:
    if not path:
        return "не добавлен"
    return load_accounts().get(path.name) or path.stem


def load_state(mod, path: Path, kind: str, template: dict | None = None) -> dict:
    """An account's autobid / farm file. The selected account takes over the old shared
    autobid.json / farm.json once; a new account starts with the farm settings of
    the selected one (template) and its own empty stats."""
    file = STATE_DIR / f"{path.stem}.{kind}.json"
    if not file.exists():
        cur = current_session()
        if mod.FILE.exists() and cur and cur.resolve() == path.resolve():
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(mod.FILE, file)
            mod.FILE.replace(mod.FILE.with_name(mod.FILE.name + ".bak"))
        else:
            cfg = mod.load(file)
            cfg["running"] = False
            if template:
                cfg.update({k: (list(v) if isinstance(v, list) else v) for k, v in template.items()})
            return cfg
    return mod.load(file)


def same_attrs(o: dict, spec: dict) -> bool:
    return autobid._same_attrs(o, spec)


def foreign_orders(book: list, spec: dict, own: set = frozenset()) -> list:
    return [o for o in book if same_attrs(o, spec) and not o.get("isMine")
            and o.get("id") not in own and MrktClient.is_active(o)]


def order_left(o: dict) -> int:
    return int(o.get("totalQuantity") or 0) - int(o.get("completedQuantity") or 0)


# ── app state ────────────────────────────────────────────────────────────────

class Account:
    """One trading account: its own @mrkt client, auto-outbid and farming.
    Every account runs on its own; the menu buttons work with the selected one."""

    def __init__(self, app: "App", path: Path):
        self.app = app
        self.path = path
        self.cl = None
        self._cl_lock = asyncio.Lock()
        self.cfg = load_state(autobid, path, "autobid")
        self.task: asyncio.Task | None = None
        self.stop_event = asyncio.Event()
        self.fcfg = load_state(farm, path, "farm", app.farm_template())
        self.ftask: asyncio.Task | None = None
        self.fstop = asyncio.Event()
        self.order_ids: set = set()     # all our orders on @mrkt, refreshed in the background

    @property
    def label(self) -> str:
        return account_label(self.path)

    @property
    def short(self) -> str:
        return self.label.split(" · id")[0]

    def tag(self, text: str) -> str:
        """Prefix notifications with the account when there are several."""
        return f"[{self.short}] {text}" if len(self.app.accounts) > 1 else text

    # @mrkt client
    async def client(self):
        async with self._cl_lock:
            if self.cl is None:
                if not self.path.exists():
                    raise NoAccount()
                raw = await asyncio.to_thread(connect, str(self.path), os.getenv("API_ID"),
                                              os.getenv("API_HASH"), os.getenv("MRKT_PROXY"))
                self.cl = Locked(raw)
            return self.cl

    async def call(self, name: str, *a, **kw):
        cl = await self.client()
        return await asyncio.to_thread(getattr(cl, name), *a, **kw)

    # notifications (called from worker threads)
    def notify(self, text: str, kind: str):
        try:
            mode = self.cfg.get("notify", "all")
            if mode == "buys" and kind in ("move", "info"):
                return
            if mode == "off" and kind != "buy":
                return
            self.app._push(self.tag(text), kind)
        except Exception:
            log.exception("notify")         # a message must never break a trade

    def farm_notify(self, text: str, kind: str):
        """"some": every 10th deal with a summary."""
        try:
            mode = self.fcfg.get("notify", "some")
            if kind == "buy" and mode != "all":
                deals = self.fcfg["stats"]["deals"]
                if mode == "off" or deals % 10:
                    return
                text = f"{text}\n\n{farm.summary(self.fcfg)}"
            elif kind in ("move", "info") and mode != "all":
                return
            elif kind == "report" and mode == "off":
                return
            # "status" (first pass, no deals for a while) always goes through
            self.app._push(self.tag(text), kind)
        except Exception:
            log.exception("farm notify")

    def trouble(self, what: str, e: BaseException, fails: int, told: float) -> float:
        """A pass failed (no internet, @mrkt down, Telegram login failing, an odd answer).
        Logged every time; the owners hear of it when it fails 3 times in a row, then every
        30 min while it lasts. -> when they were last told."""
        if isinstance(e, RuntimeError):
            log.warning("%s %s: %s", what, self.short, e)
            text = str(e)
        else:
            log.error("%s %s", what, self.short, exc_info=e)
            text = f"{type(e).__name__}: {e}{where(e)}"
        now = time.time()
        if fails >= 3 and now - told >= 1800:
            self.app._push(self.tag(f"⚠️ {what}: ошибка {fails} раз подряд — {text[:300]}\n"
                                    f"Не останавливаюсь: пробую снова каждые {backoff(fails)} с. "
                                    "Когда заработает — напишу."), "error")
            return now
        return told

    async def send(self, text: str, markup=None):
        await self.app.send_all(esc(self.tag("")) + text, markup)

    # auto-outbid
    @property
    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    async def start_autobid(self, resumed=False) -> str | None:
        if self.running:
            return None
        if not autobid.has_work(self.cfg):
            return "Нет включённых позиций с некупленным количеством."
        if not self.path.exists():
            return "Сначала добавь торгующий аккаунт."
        # Connecting happens in the loop: no internet right now (say, just after the server
        # rebooted) only delays the first pass, it never leaves the auto-outbid off.
        self.stop_event = asyncio.Event()
        self.cfg["running"] = True
        autobid.save(self.cfg)
        self.task = asyncio.create_task(self._autobid_loop())
        return None

    async def _autobid_loop(self):
        """Runs until stopped or everything is bought; errors are waited out (see trouble)."""
        bot, fails, told = None, 0, 0.0
        while not self.stop_event.is_set():
            try:
                cl = await self.client()
                if bot is None:
                    bot = await asyncio.to_thread(autobid.AutoBid, cl, self.cfg, self.notify,
                                                  lambda: self.app.own_order_ids(exclude=self))
                bot.cl = cl
                await asyncio.to_thread(bot.tick)
            except NoAccount:
                self.cfg["running"] = False
                autobid.save(self.cfg)
                await self.send("❌ Авто-перебив остановлен: файла сессии этого аккаунта больше нет.")
                return
            except Exception as e:
                fails += 1
                told = self.trouble("🤖 Авто-перебив", e, fails, told)
            else:
                if told and autobid.has_work(self.cfg):
                    self.app._push(self.tag("✅ Авто-перебив снова работает."), "status")
                fails, told = 0, 0.0
            if not autobid.has_work(self.cfg):
                self.cfg["running"] = False
                autobid.save(self.cfg)
                await self.send("🏁 Авто-перебив: всё куплено, остановлен.")
                return
            try:
                pause = backoff(fails) if fails else max(3, int(self.cfg.get("interval") or 15))
            except Exception:
                pause = 15
            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=pause)
            except asyncio.TimeoutError:
                pass

    async def stop_autobid(self, cancel_orders: bool) -> int:
        """Stop after the current pass; optionally cancel the orders it placed."""
        self.stop_event.set()
        if self.task:
            try:
                await self.task
            except Exception:
                pass
        self.task = None
        self.cfg["running"] = False
        cancelled = 0
        if cancel_orders:
            mine = {o.get("id"): o for o in await self.call("my_orders", 100)}
            for it in self.cfg["items"]:
                o = mine.get(it.get("current"))
                if o and MrktClient.is_active(o):
                    try:
                        await self.call("cancel_order", o["id"])
                        cancelled += 1
                    except RuntimeError as e:
                        await self.send(f"❌ {esc(autobid.title(it))}: {esc(e)}")
                it["current"] = None
        autobid.save(self.cfg)
        return cancelled

    # points farming
    @property
    def farming(self) -> bool:
        return self.ftask is not None and not self.ftask.done()

    async def start_farm(self, resumed=False) -> str | None:
        if self.farming:
            return None
        if not self.path.exists():
            return "Сначала добавь торгующий аккаунт."
        # Connecting happens in the loop: no internet right now (say, just after the server
        # rebooted) only delays the first pass, it never leaves the farm off.
        self.fstop = asyncio.Event()
        if not resumed:
            farm.reset_stats(self.fcfg)
        self.fcfg["running"] = True
        farm.save(self.fcfg)
        self.ftask = asyncio.create_task(self._farm_loop())
        return None

    async def _farm_loop(self):
        """Runs until the stop button or the end of farming (target, budget, event end —
        after selling the gifts it holds). Anything else — no internet, @mrkt down, the
        Telegram login failing, an odd answer — is waited out: tried again after 30 s,
        1 min, … then every 5 min, with a message if it lasts (see trouble)."""
        cfg = self.fcfg
        fm, fails, told = None, 0, 0.0
        while not self.fstop.is_set():
            try:
                cl = await self.client()
                if fm is None:
                    fm = await asyncio.to_thread(farm.Farm, cl, cfg, self.farm_notify,
                                                 lambda: self.app.farm_skip(self),
                                                 lambda gid: self.app.claim_gift(self, gid))
                fm.cl = cl                  # a new client after a reconnect
                await asyncio.to_thread(fm.tick)
            except farm.Done as e:
                cfg["running"] = False
                farm.save(cfg)
                await self.send(f"{esc(e)}\n\n{esc(farm.summary(cfg))}",
                                kb([("🎯 Фарм баллов", "fm")]))
                return
            except NoAccount:
                cfg["running"] = False
                farm.save(cfg)
                await self.send("❌ Фарм остановлен: файла сессии этого аккаунта больше нет.")
                return
            except Exception as e:
                fails += 1
                told = self.trouble("🎯 Фарм", e, fails, told)
            else:
                if told:
                    self.app._push(self.tag("✅ Фарм снова работает."), "status")
                fails, told = 0, 0.0
            farm.save(cfg)
            try:
                pause = backoff(fails) if fails or fm is None else fm.pause()
            except Exception:
                pause = 30
            try:
                await asyncio.wait_for(self.fstop.wait(), timeout=pause)
            except asyncio.TimeoutError:
                pass

    async def stop_farm(self):
        self.fstop.set()
        if self.ftask:
            try:
                await self.ftask
            except Exception:
                pass
        self.ftask = None
        self.fcfg["running"] = False
        farm.save(self.fcfg)

    async def stop_all(self):
        if self.running:
            await self.stop_autobid(cancel_orders=False)
        if self.farming:
            await self.stop_farm()

    async def cancel_item_order(self, it: dict):
        if not it.get("current"):
            return
        try:
            mine = {o.get("id"): o for o in await self.call("my_orders", 100)}
            o = mine.get(it["current"])
            if o and MrktClient.is_active(o):
                await self.call("cancel_order", o["id"])
        except (RuntimeError, NoAccount):
            pass
        it["current"] = None


class App:
    def __init__(self, bot: Bot):
        self.bot = bot
        self.loop: asyncio.AbstractEventLoop | None = None
        self.accounts: dict[str, Account] = {}   # session file name -> Account
        self.collections = None
        self.attr_cache: dict = {}
        self.limits: dict | None = None
        self.login: dict | None = None
        self.bulk: dict | None = None       # phone numbers queued for login
        self.add_lock = asyncio.Lock()      # uploaded files are checked one at a time
        self.pin: str | None = None
        self._sent: dict = {}
        self._nocfg: dict | None = None
        self._nofcfg: dict | None = None
        self._claims: dict = {}             # gift id -> (account, time): who is buying it
        self._claim_lock = threading.Lock()
        self._sent_lock = threading.Lock()  # _push runs in every account's thread
        self._tasks: set = set()
        self.sync_accounts()

    # owners
    @staticmethod
    def admins() -> set[int]:
        return {int(x) for x in re.findall(r"\d+", os.getenv("ADMIN_IDS", ""))}

    def add_admin(self, uid: int):
        ids = self.admins() | {uid}
        config.save_env({"ADMIN_IDS": ",".join(str(i) for i in sorted(ids))})

    # accounts
    def sync_accounts(self):
        """An Account for every session file; the selected one first (it takes over the
        settings of the single-account version)."""
        cur = current_session()
        files = session_files()
        if cur:
            files.sort(key=lambda f: f.resolve() != cur.resolve())
        for f in files:
            self.account(f)

    def account(self, path: Path) -> Account:
        acc = self.accounts.get(path.name)
        if acc is None:
            acc = self.accounts[path.name] = Account(self, path)
        return acc

    def all_accounts(self) -> list[Account]:
        self.sync_accounts()
        return [self.accounts[f.name] for f in session_files() if f.name in self.accounts]

    async def forget(self, path: Path):
        acc = self.accounts.pop(path.name, None)
        if acc:
            await acc.stop_all()

    @property
    def cur(self) -> Account | None:
        """The selected account: the menu buttons work with it."""
        p = current_session()
        return self.account(p) if p else None

    def need(self) -> Account:
        acc = self.cur
        if not acc:
            raise NoAccount()
        return acc

    def farm_template(self) -> dict | None:
        """Farm settings a new account starts with: those of the selected account."""
        p = current_session()
        acc = self.accounts.get(p.name) if p else None
        return {k: acc.fcfg[k] for k in farm.SETTINGS if k in acc.fcfg} if acc else None

    def own_order_ids(self, exclude: Account | None = None) -> set:
        ids = set()
        for acc in list(self.accounts.values()):
            if acc is exclude:
                continue
            for it in list(acc.cfg["items"]):
                ids.update(list(it.get("orders") or {}))
                if it.get("current"):
                    ids.add(it["current"])
        return ids

    # our accounts never trade with each other
    def farm_skip(self, acc: Account) -> dict:
        """Gifts and orders of our other accounts (called from farm threads)."""
        gifts, orders = set(), self.own_order_ids(exclude=acc)
        for a in list(self.accounts.values()):
            if a is not acc:
                gifts.update(list(a.fcfg["held"]))
                orders.update(a.order_ids)
        return {"gifts": gifts, "orders": orders}

    def claim_gift(self, acc: Account, gid) -> bool:
        """True if acc may buy this gift: no other account of ours took it in the last 2 min."""
        now = time.time()
        with self._claim_lock:
            for k in [k for k, (_, t) in self._claims.items() if now - t > 120]:
                del self._claims[k]
            who = self._claims.get(gid)
            if who and who[0] != acc.path.name:
                return False
            self._claims[gid] = (acc.path.name, now)
            return True

    async def watch_orders(self):
        """Every 2 min: ids of all orders of each connected account, so that farms of the
        other accounts never sell into them (also orders placed by hand)."""
        while True:
            try:
                for a in list(self.accounts.values()):
                    if a.cl is None or len(self.accounts) < 2:
                        continue
                    try:
                        a.order_ids = {o.get("id") for o in await a.call("my_orders", 100) or []
                                       if isinstance(o, dict) and o.get("id")}
                    except Exception as e:
                        log.warning("my_orders for %s: %s", a.short, e)
            except Exception:
                log.exception("watch_orders")
            await asyncio.sleep(120)

    async def supervise(self):
        while True:
            await asyncio.sleep(300)
            await self.check_tasks()

    async def check_tasks(self):
        """Safety net, every 5 min: a farm or auto-outbid that is on (its file says running)
        but whose task is gone without the stop button or a finish is started again."""
        try:
            for a in list(self.accounts.values()):
                if a.fcfg.get("running") and not a.farming and not a.fstop.is_set():
                    log.error("farm of %s was not running, starting it again", a.short)
                    if await a.start_farm(resumed=True):
                        a.fcfg["running"] = False
                        farm.save(a.fcfg)
                    else:
                        self._push(a.tag("🔄 Фарм неожиданно остановился — запустил снова."),
                                   "status")
                if a.cfg.get("running") and not a.running and not a.stop_event.is_set():
                    log.error("autobid of %s was not running, starting it again", a.short)
                    if await a.start_autobid(resumed=True):
                        a.cfg["running"] = False
                        autobid.save(a.cfg)
        except Exception:
            log.exception("supervise")

    def spawn(self, coro):
        """A background task that is kept until it ends (the loop holds only weak refs)."""
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # the selected account's state, for the screens
    @property
    def cfg(self) -> dict:
        if self.cur:
            return self.cur.cfg
        if self._nocfg is None:
            self._nocfg = autobid.load()
        return self._nocfg

    @property
    def fcfg(self) -> dict:
        if self.cur:
            return self.cur.fcfg
        if self._nofcfg is None:
            self._nofcfg = farm.load()
        return self._nofcfg

    @property
    def running(self) -> bool:
        return bool(self.cur and self.cur.running)

    @property
    def farming(self) -> bool:
        return bool(self.cur and self.cur.farming)

    async def client(self):
        return await self.need().client()

    async def call(self, name: str, *a, **kw):
        return await self.need().call(name, *a, **kw)

    async def start_autobid(self, resumed=False) -> str | None:
        if not self.cur:
            return "Сначала добавь торгующий аккаунт."
        return await self.cur.start_autobid(resumed)

    async def stop_autobid(self, cancel_orders: bool) -> int:
        return await self.need().stop_autobid(cancel_orders)

    async def start_farm(self, resumed=False) -> str | None:
        if not self.cur:
            return "Сначала добавь торгующий аккаунт."
        return await self.cur.start_farm(resumed)

    async def stop_farm(self):
        await self.need().stop_farm()

    async def cancel_item_order(self, it: dict):
        if self.cur:
            await self.cur.cancel_item_order(it)

    def reset_client(self):
        """New proxy etc.: reconnect every account on its next request."""
        for acc in self.accounts.values():
            acc.cl = None
        self.collections = None
        self.attr_cache = {}
        self.limits = None

    # market data (the same for every account)
    async def get_collections(self) -> list:
        if self.collections is None:
            data = await self.call("collections") or []
            self.collections = sorted((c for c in data if isinstance(c, dict) and c.get("name")),
                                      key=lambda c: str(c.get("title") or c["name"]).lower())
        return self.collections

    async def get_attrs(self, collection: str, kind: str) -> list[str]:
        key = (collection, kind)
        if key not in self.attr_cache:
            method, field = {"model": ("models", "modelName"),
                             "backdrop": ("backdrops", "backdropName"),
                             "symbol": ("symbols", "symbolName")}[kind]
            self.attr_cache[key] = attr_names(await self.call(method, collection), field)
        return self.attr_cache[key]

    async def get_limits(self) -> dict:
        if self.limits is None:
            try:
                self.limits = await self.call("configs") or {}
            except RuntimeError:
                self.limits = {}
        return self.limits

    # messages to owners
    async def send_all(self, text: str, markup=None):
        if len(text) > 4000:                # Telegram's limit is 4096
            text = text[:4000] + "…"
        for uid in self.admins():
            await self._send(uid, text, markup)

    async def _send(self, uid: int, text: str, markup=None):
        """Telegram's flood limit: wait as long as it says and send again; a network hiccup:
        a few more tries. A message is not lost because many were sent at once."""
        for attempt in range(5):
            try:
                await self.bot.send_message(uid, text, reply_markup=markup)
                return
            except TelegramRetryAfter as e:
                await asyncio.sleep(min(float(e.retry_after), 60) + 1)
            except (TelegramNetworkError, TelegramServerError) as e:
                log.warning("send to %s: %s", uid, e)
                await asyncio.sleep(5 * (attempt + 1))
            except TelegramBadRequest as e:
                if "entit" in str(e).lower() or "parse" in str(e).lower():
                    # broken markup (say, a long text cut short): send it as plain text
                    try:
                        await self.bot.send_message(uid, html.unescape(re.sub(r"<[^>]+>", "", text)),
                                                    reply_markup=markup, parse_mode=None)
                        return
                    except Exception as e2:
                        e = e2
                log.warning("send to %s failed: %s", uid, e)
                return
            except Exception as e:
                log.warning("send to %s failed: %s", uid, e)
                return

    def _push(self, text: str, kind: str):
        """From any thread. Errors: the same one (numbers aside) at most once per 10 min."""
        try:
            if kind == "error":
                key = re.sub(r"0x[0-9a-fA-F]+|\d+", "#", text)[:300]
                now = time.time()
                with self._sent_lock:
                    if now - self._sent.get(key, 0) < 600:
                        return
                    self._sent[key] = now
                    if len(self._sent) > 300:
                        self._sent = {k: t for k, t in self._sent.items() if now - t < 600}
            loop = self.loop
            if loop is None or loop.is_closed():
                return
            asyncio.run_coroutine_threadsafe(self.send_all(esc(text)), loop)
        except Exception:
            log.exception("push")


# ── screens ──────────────────────────────────────────────────────────────────

async def show(event, state: FSMContext, text: str, markup=None):
    """Callback: edit the panel in place. Message: delete it, re-send the panel below."""
    if isinstance(event, CallbackQuery):
        msg = event.message
        try:
            await msg.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
        except TelegramBadRequest as e:
            if "not modified" not in str(e):
                msg = await msg.answer(text, reply_markup=markup, disable_web_page_preview=True)
    else:
        data = await state.get_data()
        try:
            await event.delete()
        except Exception:
            pass
        old = data.get("panel")
        if old:
            try:
                await event.bot.delete_message(old[0], old[1])
            except Exception:
                pass
        msg = await event.answer(text, reply_markup=markup, disable_web_page_preview=True)
    await state.update_data(panel=(msg.chat.id, msg.message_id))


async def need_account(event, state):
    await show(event, state, "👤 Сначала добавь аккаунт, с которого будут ставиться ордера.",
               kb([("👤 Аккаунты", "acc")], BACK))


async def main_screen(event, state: FSMContext, app: App, note: str = ""):
    await state.set_state(None)
    sess = current_session()
    auto = "▶ работает" if app.running else "⏹ остановлен"
    fst = app.fcfg["stats"]
    fpts = "" if fst.get("points") is None else f", баллы {fst['points']}/{app.fcfg['target']}"
    fauto = ("▶ работает" if app.farming else "⏹ остановлен") + fpts
    accs = app.all_accounts()
    many = ""
    if len(accs) > 1:
        many = (f"\n\n👥 Аккаунтов: {len(accs)} — работают одновременно: "
                f"🎯 фарм на {sum(a.farming for a in accs)}, "
                f"🤖 перебив на {sum(a.running for a in accs)}")
    text = (f"{note}\n\n" if note else "") + (
        "🏪 <b>Ордера @mrkt</b>\n\n"
        f"👤 Аккаунт: <b>{esc(account_label(sess))}</b>\n"
        f"🤖 Авто-перебив: {auto}, позиций {len(app.cfg['items'])}\n"
        f"🎯 Фарм баллов: {fauto}" + many)
    rows = [[("💰 Баланс", "bal"), ("📋 Мои ордера", "ord")],
            [("➕ Новый ордер", "new"), ("📊 Цены", "px")],
            [("🤖 Авто-перебив", "ab"), ("🎯 Фарм баллов", "fm")],
            [("👤 Аккаунты", "acc"), ("⚙️ Настройки", "set")]]
    if len(accs) > 1:
        rows[0:0] = mass_rows(accs, "fm", "mm")
        rows[-1] = [("👥 Все аккаунты", "all"), ("👤 Аккаунты", "acc")]
        rows.append([("⚙️ Настройки", "set")])
    if not sess:
        rows.insert(0, [("👤 Добавить торгующий аккаунт", "acc:login")])
    await show(event, state, text, kb(*rows))


# picker

async def start_pick(event, state, kind: str, title: str, options: list, optional: bool):
    await state.update_data(pick={"kind": kind, "title": title, "opts": options,
                                  "shown": list(range(len(options))), "page": 0,
                                  "optional": optional, "q": ""})
    await state.set_state(St.pick)
    await render_pick(event, state)


async def render_pick(event, state):
    p = (await state.get_data())["pick"]
    shown, page = p["shown"], p["page"]
    pages = max(1, (len(shown) + PER_PAGE - 1) // PER_PAGE)
    page = min(page, pages - 1)
    chunk = shown[page * PER_PAGE:(page + 1) * PER_PAGE]
    rows = []
    for i in range(0, len(chunk), 2):
        rows.append([(p["opts"][j][1][:60], f"pk:{j}") for j in chunk[i:i + 2]])
    nav = []
    if pages > 1:
        nav = [("◀", f"pkpg:{(page - 1) % pages}"), (f"{page + 1}/{pages}", "noop"),
               ("▶", f"pkpg:{(page + 1) % pages}")]
    extra = [("Любой", "pk:any")] if p["optional"] else []
    text = f"<b>{esc(p['title'])}</b>\nВыбери кнопкой или напиши часть названия для поиска."
    if p["q"]:
        text += f"\n🔎 «{esc(p['q'])}»: найдено {len(shown)}"
        extra.append(("✖ Сбросить поиск", "pkq"))
    if not shown:
        text += "\nНичего не нашлось."
    await show(event, state, text, kb(*rows, nav, extra, [("✖ Отмена", "m")]))


async def picked(event, state, app: App, value):
    data = await state.get_data()
    kind = data["pick"]["kind"]
    spec = dict(data.get("spec") or {})
    if kind == "coll":
        spec = {"collection": value}
    else:
        spec[kind] = value
    await state.update_data(spec=spec)
    await state.set_state(None)
    await attrs_screen(event, state, app)


async def attrs_screen(event, state, app: App):
    data = await state.get_data()
    spec, flow = data["spec"], data["flow"]
    coll = next((c for c in (app.collections or []) if c["name"] == spec["collection"]), {})
    floor = floor_of(coll) if coll else None
    text = (f"📌 <b>{esc(coll.get('title') or spec['collection'])}</b>"
            f"{'  · floor ' + ton(floor) if floor else ''}\n\n"
            "Модель, фон и символ можно уточнить или оставить «любые».")
    title = {"order": "Новый ордер", "auto": "Позиция авто-перебива", "price": "Цены"}[flow]
    rows = [[(f"Модель: {spec.get('model') or 'любая'}", "at:model")],
            [(f"Фон: {spec.get('backdrop') or 'любой'}", "at:backdrop")],
            [(f"Символ: {spec.get('symbol') or 'любой'}", "at:symbol")],
            [("✅ Дальше", "at:ok"), ("✖ Отмена", "m")]]
    await show(event, state, f"<b>{title}</b>\n{text}", kb(*rows))


async def book_screen(event, state, app: App):
    spec = (await state.get_data())["spec"]
    book = await app.call("orders", spec["collection"], spec.get("model"),
                          spec.get("backdrop"), spec.get("symbol"))
    rows = [o for o in book if same_attrs(o, spec) and MrktClient.is_active(o)][:15]
    lines = [f"📊 <b>{esc(autobid.title(spec))}</b>",
             "Ордера на покупку, точные суммы (в приложении они округлены вниз):", ""]
    for n, o in enumerate(rows, 1):
        tag = " — <b>твой</b>" if o.get("isMine") else ""
        lock = " · без трансферлока" if o.get("isTransferable") else ""
        lines.append(f"{n}. <code>{ton(o['priceMaxNanoTONs'])}</code> × {order_left(o)}{lock}{tag}")
    if not rows:
        lines.append("Ордеров нет.")
    await show(event, state, "\n".join(lines),
               kb([("🔄 Обновить", "bk:r")],
                  [("➕ Ордер на шаг выше", "bk:order"), ("🤖 В авто-перебив", "bk:auto")],
                  BACK))


# manual order form

async def order_form(event, state, app: App, refresh_book=False):
    data = await state.get_data()
    spec, form = data["spec"], dict(data.get("form") or {})
    if refresh_book or "best" not in form:
        book = await app.call("orders", spec["collection"], spec.get("model"),
                              spec.get("backdrop"), spec.get("symbol"))
        f = foreign_orders(book, spec, app.own_order_ids())
        form["best"] = max((int(o["priceMaxNanoTONs"]) for o in f), default=None)
        if form.get("price") is None and form["best"] is not None:
            form["price"] = from_nano(form["best"] + to_nano(app.cfg.get("step") or 0.01))
        form.setdefault("qty", 1)
        form.setdefault("transferable", False)
        await state.update_data(form=form)
    best = form["best"]
    price, qty = form.get("price"), form["qty"]
    total = f"{num(price * qty)} TON" if price else "—"
    text = (f"➕ <b>Новый ордер</b>\n📌 {esc(autobid.title(spec))}\n\n"
            f"Лучший чужой ордер: <b>{ton(best) if best else 'нет'}</b>\n"
            f"Цена за 1: <b>{num(price) + ' TON' if price else 'не задана'}</b>\n"
            f"Количество: <b>{qty}</b>\n"
            f"Подарки: <b>{'Без трансферлока' if form['transferable'] else 'Любые'}</b>\n"
            f"Заблокируется на балансе: <b>{total}</b>")
    rows = [[("💲 Цена", "of:price"), ("🔢 Количество", "of:qty")],
            [(f"🔁 {'Без трансферлока' if form['transferable'] else 'Любые'}", "of:mode")]]
    if best is not None:
        rows.append([(f"⬆ На шаг выше топа ({ton(best + to_nano(app.cfg.get('step') or 0.01))})",
                      "of:top")])
    rows.append([(f"✅ Поставить за {total}" if price else "✅ Поставить", "of:go"),
                 ("✖ Отмена", "m")])
    await show(event, state, text, kb(*rows))


# auto-outbid screens

def whose(app: App) -> str:
    """\n👤 <account> — on the screens of the selected account when there are several."""
    if len(app.accounts) > 1 and app.cur:
        return f"\n👤 {esc(app.cur.label)}"
    return ""


def ab_item(app: App, iid: str) -> dict | None:
    return next((i for i in app.cfg["items"] if i.get("id") == iid), None)


async def ab_screen(event, state, app: App, note=""):
    await state.set_state(None)
    cfg = app.cfg
    notify = {"all": "все", "buys": "покупки и ошибки", "off": "только покупки"}[cfg.get("notify", "all")]
    lines = [(note + "\n") if note else "",
             f"🤖 <b>Авто-перебив</b> — {'▶ работает' if app.running else '⏹ остановлен'}"
             + whose(app),
             f"Шаг {num(cfg['step'])} TON · проверка каждые {cfg['interval']} с · уведомления: {notify}",
             "", "Держит каждый ордер на шаг выше лучшего чужого — и поднимает, и опускает."]
    rows = []
    for n, it in enumerate(cfg["items"], 1):
        lines.append(f"{n}. {esc(autobid.describe(it))}")
        rows.append([(f"{n}. {autobid.title(it)}"[:60], f"ab:i:{it['id']}")])
    if not cfg["items"]:
        lines.append("Позиций пока нет.")
    rows.append([("➕ Добавить позицию", "ab:add")])
    rows.append([("⏹ Остановить", "ab:stop")] if app.running else [("▶ Запустить", "ab:run")])
    rows.append([("⚙️ Шаг, интервал, уведомления", "ab:set")])
    rows.append(BACK)
    await show(event, state, "\n".join(lines).strip(), kb(*rows))


async def ab_new_form(event, state, app: App):
    data = await state.get_data()
    spec, f = data["spec"], dict(data.get("aform") or {})
    if "best" not in f:
        book = await app.call("orders", spec["collection"], spec.get("model"),
                              spec.get("backdrop"), spec.get("symbol"))
        f.update(best=max((int(o["priceMaxNanoTONs"]) for o in foreign_orders(book, spec, app.own_order_ids())),
                          default=None), qty=1, max=None, transferable=False, start=None)
        await state.update_data(aform=f)
    text = (f"🤖 <b>Новая позиция</b>\n📌 {esc(autobid.title(spec))}\n\n"
            f"Лучший чужой ордер сейчас: <b>{ton(f['best']) if f['best'] else 'нет'}</b>\n\n"
            f"Купить всего: <b>{f['qty']}</b>\n"
            f"Максимальная цена: <b>{num(f['max']) + ' TON' if f['max'] else 'не задана'}</b>\n"
            f"Подарки: <b>{'Без трансферлока' if f['transferable'] else 'Любые'}</b>\n"
            f"Если чужих ордеров нет: <b>{num(f['start']) + ' TON' if f['start'] else 'минимальная цена @mrkt'}</b>")
    rows = [[("🔢 Количество", "af:qty"), ("💲 Макс. цена", "af:max")],
            [(f"🔁 {'Без трансферлока' if f['transferable'] else 'Любые'}", "af:mode"),
             ("🏁 Без конкурентов", "af:start")],
            [("✅ Добавить", "af:go"), ("✖ Отмена", "ab")]]
    await show(event, state, text, kb(*rows))


async def ab_item_screen(event, state, app: App, iid: str, note=""):
    await state.set_state(None)
    it = ab_item(app, iid)
    if not it:
        return await ab_screen(event, state, app, "Позиция не найдена.")
    text = (f"{note}\n\n" if note else "") + (
        f"🤖 <b>{esc(autobid.title(it))}</b>\n\n"
        f"Куплено: <b>{autobid.bought(it)}/{it['qty']}</b>\n"
        f"Максимальная цена: <b>{num(it['max'])} TON</b>\n"
        f"Подарки: <b>{autobid.mode_label(it)}</b>\n"
        f"Если чужих ордеров нет: <b>{num(it['start']) + ' TON' if it.get('start') else 'минимальная цена @mrkt'}</b>\n"
        f"Состояние: <b>{'включена' if it.get('enabled') else 'выключена'}</b>"
        f"{' · ордер выставлен' if it.get('current') else ''}")
    rows = [[("🔢 Количество", f"ae:{iid}:qty"), ("💲 Макс. цена", f"ae:{iid}:max")],
            [(f"🔁 {autobid.mode_label(it)}", f"ae:{iid}:mode"),
             ("🏁 Без конкурентов", f"ae:{iid}:start")],
            [("⏸ Выключить" if it.get("enabled") else "▶ Включить", f"ae:{iid}:toggle"),
             ("♻️ Сбросить счётчик", f"ae:{iid}:reset")],
            [("🗑 Удалить", f"ae:{iid}:del"), ("« Назад", "ab")]]
    await show(event, state, text, kb(*rows))


FARM_NOTIFY = {"all": "каждая сделка", "some": "каждые 10 сделок", "off": "только итог и ошибки"}


async def farm_screen(event, state, app: App, note=""):
    await state.set_state(None)
    cfg = app.fcfg
    text = (f"{note}\n\n" if note else "") + (
        f"🎯 <b>Фарм баллов ивента</b> — {'▶ работает' if app.farming else '⏹ остановлен'}"
        f"{whose(app)}\n\n"
        "Покупает самые дешёвые подарки и сразу продаёт их в чужие ордера. "
        "Каждая покупка = +1 балл, платишь только комиссию и разницу цен.\n\n"
        f"{esc(farm.summary(cfg))}\n\n"
        + (f"📦 <b>Непроданные:</b>\n{esc(farm.held_text(cfg))}\n\n" if cfg["held"] else "")
        + f"{esc(farm.settings_text(cfg))}\n"
        f"🔔 Уведомления: {FARM_NOTIFY[cfg.get('notify', 'some')]}")
    run = [("⏹ Остановить", "fm:stop")] if app.farming else [("▶ Запустить", "fm:run")]
    rows = [run,
            [("🎯 Цель", "fm:s:target"), ("💸 Бюджет", "fm:s:budget")],
            [("🏷 Макс. цена", "fm:s:max_price"), ("📉 Потеря/сделка", "fm:s:max_loss")],
            [("🗂 Коллекции", "fm:cols"), ("⏱ Пауза", "fm:s:interval")],
            [(f"⌛ Держать перед продажей: {num(cfg['hold_min'])} мин", "fm:s:hold_min")],
            [(f"📦 Непроданных максимум: {cfg['max_held']}", "fm:s:max_held")],
            [("🔓 Только передаваемые: " + ("да" if cfg.get("transferable_only", True) else "нет"),
              "fm:tr")],
            [("🏪 Выставлять непроданное: " + ("да" if cfg["list_fallback"] else "нет"), "fm:lf")],
            [("🔔 " + FARM_NOTIFY[cfg.get("notify", "some")], "fm:nt"), ("🔄 Обновить", "fm")]]
    if len(app.accounts) > 1:
        rows.append([("📋 Эти настройки — всем аккаунтам", "fm:copy")])
    rows.append(BACK)
    await show(event, state, text, kb(*rows))


async def ask_value(event, state, field: str, prompt: str, back: str):
    await state.update_data(field=field, back=back)
    await state.set_state(St.value)
    await show(event, state, prompt, kb([("✖ Отмена", back)]))


# accounts

def badges(acc: Account) -> str:
    return ("  🎯" if acc.farming else "") + ("  🤖" if acc.running else "")


async def acc_screen(event, state, app: App, note=""):
    await state.set_state(None)
    cur = current_session()
    files = session_files()
    app.sync_accounts()
    lines = [(note + "\n") if note else "", "👤 <b>Аккаунты</b>",
             "Все аккаунты работают одновременно: у каждого свой фарм и авто-перебив "
             "(🎯 — фарм идёт, 🤖 — перебив идёт). Баланс TON нужен на @mrkt каждого.",
             "✅ — выбранный: с ним работают кнопки меню (баланс, ордера, перебив, фарм). "
             "Нажми на аккаунт, чтобы выбрать его.", ""]
    rows = []
    for n, f in enumerate(files):
        mark = "✅ " if cur and f.resolve() == cur.resolve() else ""
        rows.append([(f"{mark}{account_label(f)}{badges(app.account(f))}"[:60], f"acc:s:{n}")])
    if not files:
        lines.append("Аккаунтов пока нет.")
    if len(files) > 1:
        rows += mass_rows([app.account(f) for f in files], "fm", "all")
        rows.append([("👥 Все аккаунты: статус, цель, бюджет", "all")])
    rows += [[("📱 Войти по номеру (можно несколько)", "acc:login")],
             [("📎 Загрузить .session / .zip", "acc:file")], BACK]
    await show(event, state, "\n".join(lines).strip(), kb(*rows))


def held_note(a: Account) -> str:
    unsold = sum(1 for h in a.fcfg["held"].values() if not h.get("listed"))
    if not a.fcfg["held"]:
        return ""
    pause = " ⏸ ждёт продажи" if a.farming and unsold >= int(a.fcfg["max_held"]) else ""
    return f", непроданных {len(a.fcfg['held'])}{pause}"


def mass_rows(accs: list, kind: str, where: str) -> list:
    """One tap: start or stop the farm ("fm") or auto-outbid ("ab") on every account.
    While it runs anywhere, the first row is always the stop-all button.
    where: "mm" — main menu, "all" — the all-accounts screen (where to come back)."""
    on = sum(1 for a in accs if (a.farming if kind == "fm" else a.running))
    icon, name = ("🎯", "фарм") if kind == "fm" else ("🤖", "перебив")
    if not on:
        return [[(f"{icon} ▶ Запустить {name} на всех ({len(accs)})", f"{where}:{kind}:go")]]
    rows = [[(f"{icon} ⏹ Остановить {name} на всех ({on})", f"{where}:{kind}:off")]]
    if on < len(accs):
        rows.append([(f"{icon} ▶ Запустить на остальных ({len(accs) - on})", f"{where}:{kind}:go")])
    return rows


async def mass_start(app: App, kind: str) -> str:
    farming = kind == "fm"
    accs = app.all_accounts()
    todo = [a for a in accs if not (a.farming if farming else a.running)]
    idle = [] if farming else [a for a in todo if not autobid.has_work(a.cfg)]
    todo = [a for a in todo if a not in idle]
    name = "🎯 Фарм" if farming else "🤖 Авто-перебив"
    if not todo and not idle:
        return f"{name} уже идёт на всех аккаунтах."

    async def one(a: Account):
        try:
            return await (a.start_farm() if farming else a.start_autobid())
        except Exception as e:
            return f"{type(e).__name__}: {e}"
    errs = await asyncio.gather(*(one(a) for a in todo))
    ok = sum(1 for e in errs if not e)
    already = len(accs) - len(todo) - len(idle)
    lines = [f"▶ {name} запущен на {ok} акк." + (f" Ещё {already} уже работали." if already else "")]
    if idle:
        lines.append("Нет позиций перебива, не запущен: " + ", ".join(esc(a.short) for a in idle) + ".")
    lines += [f"❌ {esc(a.short)}: {esc(e)}" for a, e in zip(todo, errs) if e]
    return "\n".join(lines)


async def mass_stop(app: App, kind: str) -> str:
    farming = kind == "fm"
    on = [a for a in app.all_accounts() if (a.farming if farming else a.running)]
    await asyncio.gather(*((a.stop_farm() if farming else a.stop_autobid(cancel_orders=False))
                           for a in on), return_exceptions=True)
    if not farming:
        return (f"⏹ Авто-перебив остановлен на {len(on)} акк. Выставленные ордера остались; "
                "снять их можно в «🤖 Авто-перебив» каждого аккаунта.")
    held = sum(len(a.fcfg["held"]) for a in on)
    return (f"⏹ Фарм остановлен на {len(on)} акк."
            + (f" Непроданных подарков на руках: {held} — продадутся, когда запустишь снова."
               if held else ""))


async def all_screen(event, state, app: App, note=""):
    await state.set_state(None)
    accs = app.all_accounts()
    cur = current_session()
    lines = [(note + "\n") if note else "", "👥 <b>Все аккаунты</b>", ""]
    for a in accs:
        st = a.fcfg["stats"]
        pts = "" if st.get("points") is None else f", баллы {st['points']}/{a.fcfg['target']}"
        mark = "✅ " if cur and a.path.resolve() == cur.resolve() else ""
        lines.append(f"{mark}<b>{esc(a.short)}</b>\n"
                     f"   🎯 фарм: {'▶' if a.farming else '⏹'}{pts}, сделок {st.get('deals') or 0}"
                     f"{held_note(a)}\n"
                     f"   🤖 перебив: {'▶' if a.running else '⏹'}, позиций {len(a.cfg['items'])}")
    if not accs:
        lines.append("Аккаунтов пока нет.")
    lines += ["", "Фарм каждого аккаунта идёт со своими настройками и своей статистикой; "
                  "перебив — со своими позициями. Свои ордера с разных аккаунтов друг друга "
                  "не перебивают."]
    rows = [*mass_rows(accs, "fm", "all"),
            [("🎯 Цель — всем", "all:set:target"), ("💸 Бюджет — всем", "all:set:budget")],
            *mass_rows(accs, "ab", "all"),
            [("🔄 Обновить", "all"), ("👤 Аккаунты", "acc")], BACK]
    await show(event, state, "\n".join(lines).strip(), kb(*rows))


def cancel_row(lg: dict | None) -> list:
    """✖ Cancel, plus ⏭ Skip while logging in to several numbers."""
    row = [("✖ Отмена", "lg:cancel")]
    if lg and lg.get("total", 1) > 1:
        row.insert(0, ("⏭ Пропустить", "lg:skip"))
    return row


def keypad(lg: dict) -> InlineKeyboardMarkup:
    d = [(str(i), f"kp:{i}") for i in range(10)]
    return kb(d[1:4], d[4:7], d[7:10], [("⌫", "kp:back"), d[0], ("✅ Готово", "kp:ok")],
              cancel_row(lg))


def login_head(lg: dict) -> str:
    if lg.get("total", 1) > 1:
        return f"📱 Аккаунт {lg['pos']} из {lg['total']}: <code>{esc(lg['phone'])}</code>\n\n"
    return ""


def code_text(lg: dict, note="") -> str:
    code = lg["code"]
    shown = " ".join(code) + " _" * max(0, 5 - len(code))
    return ((note + "\n\n") if note else "") + login_head(lg) + (
        "🔐 Telegram прислал код входа (в чат «Telegram» на телефоне или ПК).\n"
        "Набери его <b>кнопками ниже</b> — не отправляй сообщением: если код попадёт в чат, "
        "Telegram его заблокирует.\n\n"
        f"Код: <code>{shown}</code>")


def summary(lines: list[str], limit=40) -> str:
    if len(lines) > limit:
        return "\n".join(lines[:limit] + [f"…и ещё {len(lines) - limit}"])
    return "\n".join(lines)


async def add_logged_in(app: App, path: Path, me):
    """A phone login succeeded: remember the account; make it active if it was the only
    number entered or there is no active account yet."""
    save_account(path, me)
    b = app.bulk
    line = f"✅ Вошёл: <b>{esc(account_label(path))}</b>"
    app.account(path)
    if not current_session() or not b or b["total"] == 1:
        await switch_account(app, path)
        line += ". Аккаунт выбран."
    if b:
        b["results"].append(line)


def login_failed(app: App, phone: str, why: str):
    if app.bulk:
        app.bulk["results"].append(f"❌ <code>{esc(phone)}</code>: {why}")


async def next_login(event, state, app: App):
    """Log in to the next queued phone number; a summary on the accounts screen at the end."""
    b = app.bulk
    while b and b["queue"]:
        phone = b["queue"].pop(0)
        path = config.SESSIONS_DIR / f"{phone.lstrip('+')}.session"
        path.parent.mkdir(parents=True, exist_ok=True)
        existed = path.exists()
        client = _client(str(path), os.getenv("API_ID"), os.getenv("API_HASH"), os.getenv("MRKT_PROXY"))
        try:
            await client.connect()
            if await client.is_user_authorized():
                me = await client.get_me()
                await client.disconnect()
                await add_logged_in(app, path, me)
                continue
            sent = await client.send_code_request(phone)
        except Exception as e:
            await client.disconnect()
            if not existed:
                remove_session(path)
            if isinstance(e, tg_errors.PhoneNumberInvalidError):
                if b["total"] == 1:     # the only number: let them retype it
                    app.bulk = None
                    await state.set_state(St.phone)
                    return await show(event, state, "❌ Telegram не принял номер. Пример: "
                                                    "<code>+79991234567</code>", kb([("✖ Отмена", "acc")]))
                login_failed(app, phone, "Telegram не принял номер.")
            elif isinstance(e, tg_errors.FloodWaitError):
                login_failed(app, phone, f"Telegram просит подождать {e.seconds} с перед новой попыткой.")
            elif "api_id" in str(e).lower():
                login_failed(app, phone, f"не удалось отправить код: {esc(e)}\n"
                                         "Проверь API_ID/API_HASH: <code>start.bat setup</code>.")
                b["queue"].clear()      # the same for every number
            else:
                login_failed(app, phone, f"не удалось отправить код: {esc(e)}")
            continue
        app.login = {"client": client, "phone": phone, "hash": sent.phone_code_hash, "path": path,
                     "code": "", "pos": b["total"] - len(b["queue"]), "total": b["total"]}
        await state.set_state(St.code)
        return await show(event, state, code_text(app.login), keypad(app.login))
    await finish_bulk(event, state, app)


async def finish_bulk(event, state, app: App, note=""):
    b, app.bulk = app.bulk, None
    await state.set_state(None)
    lines = [note] if note else []
    if b and b["results"]:
        if b["total"] > 1:
            lines.append("<b>Добавление аккаунтов:</b>")
        lines.append(summary(b["results"]))
    await acc_screen(event, state, app, "\n".join(lines))


async def abort_login(app: App):
    app.bulk = None
    await drop_login(app)


async def switch_account(app: App, path: Path):
    """Select the account for the menu buttons. The others keep running."""
    config.save_env({"MRKT_SESSION": path.relative_to(config.ROOT).as_posix()
                     if path.is_relative_to(config.ROOT) else str(path)})
    app.account(path)


async def drop_login(app: App, remove_file=True):
    lg, app.login = app.login, None
    if not lg:
        return
    try:
        await lg["client"].disconnect()
    except Exception:
        pass
    if remove_file and not lg.get("done"):
        remove_session(lg["path"])


# ── handlers ─────────────────────────────────────────────────────────────────

class IsAdmin(Filter):
    async def __call__(self, event, app: App) -> bool:
        return bool(event.from_user) and event.from_user.id in app.admins()


def guest_router() -> Router:
    r = Router()

    @r.message(~IsAdmin())
    async def guest(msg: Message, app: App, state: FSMContext):
        if app.pin and (msg.text or "").strip() == app.pin:
            app.add_admin(msg.from_user.id)
            app.pin = None
            print(f"✅ Владелец бота: {msg.from_user.full_name} (id {msg.from_user.id})")
            await msg.answer("✅ Ты владелец бота.")
            await main_screen(msg, state, app)
            return
        if app.pin:
            await msg.answer("🔒 Отправь PIN-код, который показан в окне программы на компьютере.")
        else:
            await msg.answer("🔒 Это личный бот.")

    @r.callback_query(~IsAdmin())
    async def guest_cb(cb: CallbackQuery):
        await cb.answer("Нет доступа", show_alert=True)

    return r


def admin_router() -> Router:
    r = Router()
    r.message.filter(IsAdmin())
    r.callback_query.filter(IsAdmin())

    # navigation
    @r.message(CommandStart())
    async def start(msg: Message, state: FSMContext, app: App):
        await abort_login(app)
        await state.clear()
        await main_screen(msg, state, app)

    @r.message(Command("stop"))
    async def stop_all_farms(msg: Message, state: FSMContext, app: App):
        """/stop in the chat's Menu: stop the farm on every account, one tap."""
        await state.set_state(None)
        if not any(a.farming for a in app.all_accounts()):
            return await main_screen(msg, state, app, "🎯 Фарм и так не идёт ни на одном аккаунте.")
        wait = await msg.answer("⏳ Останавливаю фарм на всех аккаунтах после текущей сделки…")
        note = await mass_stop(app, "fm")
        try:
            await wait.delete()
        except Exception:
            pass
        await main_screen(msg, state, app, note)

    @r.callback_query(F.data == "m")
    async def menu(cb: CallbackQuery, state: FSMContext, app: App):
        await cb.answer()
        await abort_login(app)
        await main_screen(cb, state, app)

    @r.callback_query(F.data == "noop")
    async def noop(cb: CallbackQuery):
        await cb.answer()

    # balance
    @r.callback_query(F.data == "bal")
    async def balance(cb: CallbackQuery, state: FSMContext, app: App):
        await cb.answer("⏳")
        b = await app.call("balance") or {}
        lines = ["💰 <b>Баланс @mrkt</b>", ""]
        if isinstance(b, dict):
            for k, v in b.items():
                if isinstance(v, (int, float)) and ("nano" in k.lower()
                                                    or k.lower().startswith(("hard", "ton"))):
                    lines.append(f"{esc(k)}: <b>{from_nano(v):g} TON</b>")
                else:
                    lines.append(f"{esc(k)}: {esc(v)}")
        else:
            lines.append(esc(b))
        await show(cb, state, "\n".join(lines), kb([("🔄 Обновить", "bal")], BACK))

    # my orders
    async def orders_screen(event, state, app: App, note=""):
        active = [o for o in await app.call("my_orders", 100) if MrktClient.is_active(o)]
        await state.update_data(my=[o["id"] for o in active[:20]])
        lines = [(note + "\n") if note else "", f"📋 <b>Мои ордера</b> — активных {len(active)}", ""]
        rows = []
        for n, o in enumerate(active[:20], 1):
            lock = " · без трансферлока" if o.get("isTransferable") else ""
            lines.append(f"{n}. {esc(autobid.title({'collection': o.get('collectionName'), 'model': o.get('modelName'), 'backdrop': o.get('backdropName'), 'symbol': o.get('symbolName')}))}"
                         f" — <code>{ton(o.get('priceMaxNanoTONs'))}</code>, "
                         f"куплено {o.get('completedQuantity') or 0}/{o.get('totalQuantity')}{lock}")
        if not active:
            lines.append("Активных ордеров нет.")
        btns = [(f"✖ {n}", f"oc:{n - 1}") for n in range(1, min(len(active), 20) + 1)]
        rows += [btns[i:i + 5] for i in range(0, len(btns), 5)]
        if active:
            rows.append([("🗑 Снять все", "oc:all")])
        rows += [[("🔄 Обновить", "ord")], BACK]
        await show(event, state, "\n".join(lines).strip(), kb(*rows))

    @r.callback_query(F.data == "ord")
    async def my_orders(cb: CallbackQuery, state: FSMContext, app: App):
        await cb.answer("⏳")
        await orders_screen(cb, state, app)

    @r.callback_query(F.data.startswith("oc:"))
    async def cancel_order(cb: CallbackQuery, state: FSMContext, app: App):
        arg = cb.data[3:]
        ids = (await state.get_data()).get("my") or []
        if arg == "all":
            await show(cb, state, f"Снять все активные ордера ({len(ids)})?",
                       kb([("🗑 Да, снять все", "oc:ally"), ("« Назад", "ord")]))
            return await cb.answer()
        await cb.answer("⏳")
        targets = ids if arg == "ally" else ([ids[int(arg)]] if arg.isdigit() and int(arg) < len(ids) else [])
        done, errs = 0, []
        for oid in targets:
            try:
                await app.call("cancel_order", oid)
                done += 1
            except RuntimeError as e:
                errs.append(str(e))
        for it in app.cfg["items"]:
            if it.get("current") in targets:
                it["current"] = None
        note = f"✅ Снято: {done}" + (f"\n❌ {esc(errs[0])}" if errs else "")
        if app.running and done:
            note += "\nℹ️ Авто-перебив выставит свои позиции заново на следующей проверке."
        await orders_screen(cb, state, app, note)

    # new order / prices / autobid add -> collection picker
    async def begin(cb: CallbackQuery, state: FSMContext, app: App, flow: str):
        await cb.answer("⏳")
        colls = await app.get_collections()
        opts = []
        for c in colls:
            fl = floor_of(c)
            opts.append((c["name"], f"{c.get('title') or c['name']}" + (f" · {num(from_nano(fl))}" if fl else "")))
        await state.update_data(flow=flow, spec={}, form={}, aform={})
        title = {"order": "➕ Новый ордер — коллекция", "price": "📊 Цены — коллекция",
                 "auto": "🤖 Новая позиция — коллекция"}[flow]
        await start_pick(cb, state, "coll", title, opts, optional=False)

    @r.callback_query(F.data == "new")
    async def new_order(cb, state: FSMContext, app: App):
        try:
            await begin(cb, state, app, "order")
        except NoAccount:
            await need_account(cb, state)

    @r.callback_query(F.data == "px")
    async def prices(cb, state: FSMContext, app: App):
        try:
            await begin(cb, state, app, "price")
        except NoAccount:
            await need_account(cb, state)

    @r.callback_query(F.data == "ab:add")
    async def ab_add(cb, state: FSMContext, app: App):
        try:
            await begin(cb, state, app, "auto")
        except NoAccount:
            await need_account(cb, state)

    # picker
    @r.callback_query(F.data.startswith("pk:"))
    async def pick_choose(cb: CallbackQuery, state: FSMContext, app: App):
        await cb.answer()
        p = (await state.get_data()).get("pick")
        if not p:
            return await main_screen(cb, state, app)
        arg = cb.data[3:]
        value = None if arg == "any" else p["opts"][int(arg)][0]
        await picked(cb, state, app, value)

    @r.callback_query(F.data.startswith("pkpg:"))
    async def pick_page(cb: CallbackQuery, state: FSMContext):
        await cb.answer()
        data = await state.get_data()
        data["pick"]["page"] = int(cb.data[5:])
        await state.update_data(pick=data["pick"])
        await render_pick(cb, state)

    @r.callback_query(F.data == "pkq")
    async def pick_reset(cb: CallbackQuery, state: FSMContext):
        await cb.answer()
        p = (await state.get_data())["pick"]
        p.update(shown=list(range(len(p["opts"]))), page=0, q="")
        await state.update_data(pick=p)
        await state.set_state(St.pick)
        await render_pick(cb, state)

    @r.message(St.pick, F.text)
    async def pick_search(msg: Message, state: FSMContext, app: App):
        p = (await state.get_data())["pick"]
        q = msg.text.strip().lower()
        exact = [i for i, (v, l) in enumerate(p["opts"]) if v.lower() == q]
        found = exact or [i for i, (v, l) in enumerate(p["opts"]) if q in f"{v} {l}".lower()]
        if len(found) == 1:
            try:
                await msg.delete()
            except Exception:
                pass
            return await picked(msg, state, app, p["opts"][found[0]][0])
        p.update(shown=found, page=0, q=msg.text.strip())
        await state.update_data(pick=p)
        await render_pick(msg, state)

    # attributes
    @r.callback_query(F.data.startswith("at:"))
    async def attrs(cb: CallbackQuery, state: FSMContext, app: App):
        kind = cb.data[3:]
        data = await state.get_data()
        spec = data.get("spec") or {}
        if not spec.get("collection"):
            await cb.answer()
            return await main_screen(cb, state, app)
        if kind == "ok":
            await cb.answer("⏳")
            flow = data["flow"]
            if flow == "price":
                return await book_screen(cb, state, app)
            if flow == "order":
                await state.update_data(form={})
                return await order_form(cb, state, app)
            await state.update_data(aform={})
            return await ab_new_form(cb, state, app)
        names = await app.get_attrs(spec["collection"], kind)
        title = {"model": "Модель", "backdrop": "Фон", "symbol": "Символ"}[kind]
        if not names:
            return await cb.answer(f"{title}: вариантов нет", show_alert=True)
        await cb.answer()
        await start_pick(cb, state, kind, f"{title} — {spec['collection']}",
                         [(n, n) for n in names], optional=True)

    # order book
    @r.callback_query(F.data.startswith("bk:"))
    async def book(cb: CallbackQuery, state: FSMContext, app: App):
        await cb.answer("⏳")
        act = cb.data[3:]
        if act == "r":
            return await book_screen(cb, state, app)
        if act == "order":
            await state.update_data(flow="order", form={})
            return await order_form(cb, state, app)
        await state.update_data(flow="auto", aform={})
        await ab_new_form(cb, state, app)

    # manual order form
    @r.callback_query(F.data.startswith("of:"))
    async def order_form_cb(cb: CallbackQuery, state: FSMContext, app: App):
        act = cb.data[3:]
        data = await state.get_data()
        form, spec = dict(data.get("form") or {}), data.get("spec") or {}
        if not spec.get("collection"):
            await cb.answer()
            return await main_screen(cb, state, app)
        if act == "price":
            await cb.answer()
            return await ask_value(cb, state, "o.price", "💲 Напиши цену за 1 подарок в TON, например <code>14.53</code>", "of:back")
        if act == "qty":
            await cb.answer()
            return await ask_value(cb, state, "o.qty", "🔢 Сколько подарков купить? Напиши число.", "of:back")
        if act == "mode":
            form["transferable"] = not form.get("transferable")
        elif act == "top" and form.get("best") is not None:
            form["price"] = from_nano(form["best"] + to_nano(app.cfg.get("step") or 0.01))
        elif act == "go":
            await state.set_state(None)
            return await place_order(cb, state, app, spec, form)
        await cb.answer()
        await state.update_data(form=form)
        await state.set_state(None)
        await order_form(cb, state, app)

    async def place_order(cb, state, app: App, spec, form):
        price, qty = form.get("price"), int(form.get("qty") or 1)
        if not price:
            return await cb.answer("Сначала задай цену", show_alert=True)
        lim = await app.get_limits()
        if lim.get("maxGiftsInOrder") and qty > int(lim["maxGiftsInOrder"]):
            return await cb.answer(f"Максимум {lim['maxGiftsInOrder']} шт. в одном ордере", show_alert=True)
        if lim.get("minSalePrice") and to_nano(price) < int(lim["minSalePrice"]):
            return await cb.answer(f"Минимальная цена {ton(lim['minSalePrice'])}", show_alert=True)
        await cb.answer("⏳ Ставлю…")
        try:
            await app.call("create_order", spec["collection"], to_nano(price), qty, to_nano(price),
                           spec.get("model"), spec.get("backdrop"), spec.get("symbol"),
                           bool(form.get("transferable")))
        except RuntimeError as e:
            hint = ("\nНа балансе @mrkt не хватает TON." if "INSUFFICIENT_ORDER_CREATOR_BALANCE" in str(e) else "")
            return await show(cb, state, f"❌ Ордер не поставлен: {esc(e)}{hint}",
                              kb([("« К ордеру", "of:back")], BACK))
        await show(cb, state, f"✅ Ордер поставлен: {esc(autobid.title(spec))} — {qty} шт. по {num(price)} TON",
                   kb([("📋 Мои ордера", "ord"), ("🤖 Держать в топе", "bk:auto")], BACK))

    # autobid
    @r.callback_query(F.data == "ab")
    async def ab(cb: CallbackQuery, state: FSMContext, app: App):
        await cb.answer()
        await ab_screen(cb, state, app)

    @r.callback_query(F.data == "ab:run")
    async def ab_run(cb: CallbackQuery, state: FSMContext, app: App):
        await cb.answer("⏳")
        err = await app.start_autobid()
        await ab_screen(cb, state, app, f"❌ {err}" if err else "▶ Запущен. Изменения пришлю сюда.")

    @r.callback_query(F.data == "ab:stop")
    async def ab_stop(cb: CallbackQuery, state: FSMContext, app: App):
        await cb.answer()
        await show(cb, state, "⏹ Остановить авто-перебив?\n\nВыставленные им ордера можно оставить "
                              "(они перестанут подстраиваться) или снять.",
                   kb([("⏹ Остановить, ордера оставить", "ab:stop:keep")],
                      [("⏹ Остановить и снять ордера", "ab:stop:cancel")],
                      [("« Назад", "ab")]))

    @r.callback_query(F.data.startswith("ab:stop:"))
    async def ab_stop_do(cb: CallbackQuery, state: FSMContext, app: App):
        await cb.answer("⏳ Останавливаю после текущей проверки…")
        n = await app.stop_autobid(cancel_orders=cb.data.endswith("cancel"))
        await ab_screen(cb, state, app, "⏹ Остановлен." + (f" Снято ордеров: {n}." if n else ""))

    @r.callback_query(F.data == "ab:set")
    async def ab_settings(cb: CallbackQuery, state: FSMContext, app: App):
        await cb.answer()
        cfg = app.cfg
        notify = cfg.get("notify", "all")
        label = {"all": "все события", "buys": "покупки и ошибки", "off": "только покупки"}[notify]
        await show(cb, state, f"⚙️ <b>Авто-перебив</b>\n\nШаг перебива: <b>{num(cfg['step'])} TON</b>\n"
                              f"Проверка каждые: <b>{cfg['interval']} с</b>\nУведомления: <b>{label}</b>",
                   kb([("💲 Шаг", "ab:s:step"), ("⏱ Интервал", "ab:s:interval")],
                      [("🔔 Уведомления: " + label, "ab:s:notify")],
                      [("« Назад", "ab")]))

    @r.callback_query(F.data.startswith("ab:s:"))
    async def ab_set_field(cb: CallbackQuery, state: FSMContext, app: App):
        f = cb.data[5:]
        if f == "notify":
            order = ["all", "buys", "off"]
            app.cfg["notify"] = order[(order.index(app.cfg.get("notify", "all")) + 1) % 3]
            autobid.save(app.cfg)
            return await ab_settings(cb, state, app)
        await cb.answer()
        prompt = {"step": "💲 Шаг перебива в TON (например <code>0.01</code>):",
                  "interval": "⏱ Как часто проверять, в секундах (минимум 3):"}[f]
        await ask_value(cb, state, f"set.{f}", prompt, "ab:set")

    # points farming
    @r.callback_query(F.data == "fm")
    async def fm(cb: CallbackQuery, state: FSMContext, app: App):
        await cb.answer()
        await farm_screen(cb, state, app)

    @r.callback_query(F.data == "fm:run")
    async def fm_run(cb: CallbackQuery, state: FSMContext, app: App):
        await cb.answer()
        cfg = app.fcfg
        await show(cb, state,
                   "🎯 <b>Запустить фарм?</b>\n\n"
                   f"• Будет покупать {'только передаваемые (без замка) ' if cfg.get('transferable_only', True) else ''}"
                   f"подарки до {num(cfg['max_price'])} TON и "
                   + (f"через {num(cfg['hold_min'])} мин " if cfg['hold_min'] else "сразу, как @mrkt разрешит, ")
                   + f"продавать их в чужие ордера, теряя не больше "
                   f"{num(cfg['max_loss'])} TON на сделке.\n"
                   f"• Остановится на {cfg['target']} баллах, при потере {num(cfg['budget'])} TON "
                   "или в конце ивента.\n"
                   "• На балансе @mrkt должно быть хотя бы столько TON, сколько стоит подарок.\n\n"
                   "⚠️ Правила ивента: @mrkt может снять баллы за использование стороннего софта "
                   "и мультиаккаунты. Запуская, ты принимаешь этот риск.",
                   kb([("✅ Запустить", "fm:go")], [("« Назад", "fm")]))

    @r.callback_query(F.data == "fm:go")
    async def fm_go(cb: CallbackQuery, state: FSMContext, app: App):
        await cb.answer("⏳")
        err = await app.start_farm()
        await farm_screen(cb, state, app, f"❌ {err}" if err else "▶ Фарм запущен.")

    @r.callback_query(F.data == "fm:stop")
    async def fm_stop(cb: CallbackQuery, state: FSMContext, app: App):
        await cb.answer("⏳ Останавливаю после текущей сделки…")
        await app.stop_farm()
        await farm_screen(cb, state, app, "⏹ Фарм остановлен.")

    @r.callback_query(F.data.in_({"fm:lf", "fm:nt", "fm:tr"}))
    async def fm_toggle(cb: CallbackQuery, state: FSMContext, app: App):
        await cb.answer()
        cfg = app.fcfg
        if cb.data == "fm:lf":
            cfg["list_fallback"] = not cfg["list_fallback"]
        elif cb.data == "fm:tr":
            cfg["transferable_only"] = not cfg.get("transferable_only", True)
        else:
            order = list(FARM_NOTIFY)
            cfg["notify"] = order[(order.index(cfg.get("notify", "some")) + 1) % len(order)]
        farm.save(cfg)
        await farm_screen(cb, state, app)

    @r.callback_query(F.data.startswith("fm:s:"))
    async def fm_set(cb: CallbackQuery, state: FSMContext, app: App):
        await cb.answer()
        f = cb.data[5:]
        prompt = {"target": "🎯 Сколько баллов набрать (например <code>310</code>):",
                  "budget": "💸 Сколько TON максимум можно потерять за весь фарм "
                            "(комиссии + разница цен), например <code>15</code>:",
                  "max_price": "🏷 Максимальная цена одного подарка в TON "
                               "(столько должно быть на балансе), например <code>5</code>:",
                  "max_loss": "📉 Максимальная потеря на одной сделке в TON, "
                              "например <code>0.15</code>:",
                  "interval": "⏱ Пауза между сделками в секундах (минимум 20, к ней добавляются случайные 0–30 %):",
                  "max_held": "📦 Сколько непроданных подарков можно держать на руках: дойдя до "
                              "этого числа, фарм не покупает новые, пока старые не продадутся. "
                              "Больше — меньше простоев, но больше TON заморожено в подарках "
                              "(≈7.2 TON на каждый). Например <code>15</code>:",
                  "hold_min": "⌛ Сколько минут держать купленный подарок перед продажей в ордер "
                              "(<code>0</code> — сразу, как @mrkt разрешит, обычно через минуту):"}[f]
        await ask_value(cb, state, f"fm.{f}", prompt, "fm")

    @r.callback_query(F.data == "fm:cols")
    async def fm_cols(cb: CallbackQuery, state: FSMContext, app: App):
        await cb.answer()
        await ask_value(cb, state, "fm.collections",
                        "🗂 Напиши коллекции через запятую (например "
                        "<code>Lol Pop, Desk Calendar</code>) или <code>все</code> — "
                        "тогда берутся самые дешёвые подарки по всему рынку.", "fm")

    @r.callback_query(F.data == "fm:copy")
    async def fm_copy(cb: CallbackQuery, state: FSMContext, app: App):
        src = app.need().fcfg
        n = 0
        for a in app.all_accounts():
            if a.fcfg is not src:
                a.fcfg.update({k: (list(src[k]) if isinstance(src[k], list) else src[k])
                               for k in farm.SETTINGS if k in src})
                farm.save(a.fcfg)
                n += 1
        await cb.answer(f"✅ Настройки скопированы на {n} акк.", show_alert=True)
        await farm_screen(cb, state, app, "📋 Настройки фарма применены ко всем аккаунтам. "
                                          "Работающие подхватят их на следующей сделке.")

    # all accounts at once
    @r.callback_query(F.data == "all")
    async def all_accounts(cb: CallbackQuery, state: FSMContext, app: App):
        await cb.answer()
        await all_screen(cb, state, app)

    MASS = {f"{w}:{k}:{a}" for w in ("mm", "all") for k in ("fm", "ab") for a in ("go", "off")}

    @r.callback_query(F.data.in_(MASS | {"all:fm:on", "all:ab:on"}))
    async def mass(cb: CallbackQuery, state: FSMContext, app: App):
        where, kind, act = cb.data.split(":")
        go = act in ("go", "on")      # "on": buttons of the old version still in the chat
        await cb.answer("⏳ Запускаю на всех аккаунтах…" if go else "⏳ Останавливаю после текущей сделки…")
        note = await (mass_start(app, kind) if go else mass_stop(app, kind))
        await (main_screen if where == "mm" else all_screen)(cb, state, app, note)

    @r.callback_query(F.data.startswith("all:set:"))
    async def all_set(cb: CallbackQuery, state: FSMContext, app: App):
        await cb.answer()
        key = cb.data[8:]
        accs = app.all_accounts()
        now = ", ".join(sorted({num(a.fcfg[key]) for a in accs})) or "—"
        prompt = {"target": "🎯 Сколько баллов ивента набрать <b>каждому</b> аккаунту "
                            f"(сейчас: {now}). Например <code>400</code>.\n\n"
                            "Это общее число баллов в таблице ивента, не прибавка.",
                  "budget": "💸 Сколько TON максимум может потерять <b>каждый</b> аккаунт за запуск "
                            f"фарма — комиссии и разница цен (сейчас: {now}). Например <code>60</code>."}[key]
        await ask_value(cb, state, f"all.{key}", prompt, "all")

    @r.callback_query(F.data.startswith("ab:i:"))
    async def ab_item_cb(cb: CallbackQuery, state: FSMContext, app: App):
        await cb.answer()
        await ab_item_screen(cb, state, app, cb.data[5:])

    @r.callback_query(F.data.startswith("af:"))
    async def ab_new_cb(cb: CallbackQuery, state: FSMContext, app: App):
        act = cb.data[3:]
        data = await state.get_data()
        f, spec = dict(data.get("aform") or {}), data.get("spec") or {}
        if not spec.get("collection"):
            await cb.answer()
            return await ab_screen(cb, state, app)
        if act in ("qty", "max", "start"):
            await cb.answer()
            prompt = {"qty": "🔢 Сколько подарков купить всего?",
                      "max": "💲 Максимально допустимая цена за 1 подарок, TON:",
                      "start": "🏁 Цена, если чужих ордеров нет, TON (0 — минимальная цена @mrkt):"}[act]
            return await ask_value(cb, state, f"a.{act}", prompt, "af:back")
        if act == "mode":
            f["transferable"] = not f.get("transferable")
        elif act == "go":
            if not f.get("max"):
                return await cb.answer("Задай максимальную цену", show_alert=True)
            it = autobid.new_item(spec["collection"], spec.get("model"), spec.get("backdrop"),
                                  spec.get("symbol"), f["qty"], f["max"], f["transferable"],
                                  f.get("start"))
            app.cfg["items"].append(it)
            autobid.save(app.cfg)
            await cb.answer("✅ Добавлено")
            note = "✅ Позиция добавлена."
            if app.running:
                note += " Авто-перебив подхватит её на следующей проверке."
            return await ab_screen(cb, state, app, note)
        await cb.answer()
        await state.set_state(None)
        await state.update_data(aform=f)
        await ab_new_form(cb, state, app)

    @r.callback_query(F.data.startswith("ae:"))
    async def ab_edit(cb: CallbackQuery, state: FSMContext, app: App):
        _, iid, act = cb.data.split(":", 2)
        it = ab_item(app, iid)
        if not it:
            await cb.answer()
            return await ab_screen(cb, state, app, "Позиция не найдена.")
        note = ""
        if act in ("qty", "max", "start"):
            await cb.answer()
            prompt = {"qty": "🔢 Сколько подарков купить всего?",
                      "max": "💲 Максимальная цена за 1 подарок, TON:",
                      "start": "🏁 Цена, если чужих ордеров нет, TON (0 — минимальная цена @mrkt):"}[act]
            return await ask_value(cb, state, f"e.{act}.{iid}", prompt, f"ab:i:{iid}")
        if act == "mode":
            it["transferable"] = not it.get("transferable")
            note = "🔁 Режим изменён — ордер переставится на следующей проверке."
        elif act == "toggle":
            it["enabled"] = not it.get("enabled")
            if not it["enabled"]:
                await app.cancel_item_order(it)
                note = "⏸ Выключена, её ордер снят."
            else:
                note = "▶ Включена."
        elif act == "reset":
            it["reset"] = int(it.get("reset") or 0) + autobid.bought(it)
            note = "♻️ Счётчик сброшен: покупки считаются с нуля."
        elif act == "del":
            await cb.answer()
            return await show(cb, state, f"🗑 Удалить «{esc(autobid.title(it))}»? Её ордер будет снят.",
                              kb([("🗑 Удалить", f"ae:{iid}:dely"), ("« Назад", f"ab:i:{iid}")]))
        elif act == "dely":
            await cb.answer("⏳")
            it["enabled"] = False
            await app.cancel_item_order(it)
            if it in app.cfg["items"]:
                app.cfg["items"].remove(it)
            autobid.save(app.cfg)
            return await ab_screen(cb, state, app, "🗑 Позиция удалена.")
        await cb.answer()
        autobid.save(app.cfg)
        await ab_item_screen(cb, state, app, iid, note)

    # typed values
    @r.message(St.value, F.text)
    async def value(msg: Message, state: FSMContext, app: App):
        data = await state.get_data()
        field, raw = data.get("field", ""), msg.text.strip().replace(",", ".").replace(" ", "")
        if field == "proxy":
            if not normalize_proxy(msg.text.strip()):
                return await show(msg, state, "❌ Не понял формат прокси, отправь ещё раз.",
                                  kb([("✖ Отмена", "set")]))
            config.save_env({"MRKT_PROXY": msg.text.strip()})
            app.reset_client()
            return await settings_screen(msg, state, "✅ Прокси сохранён.")
        if field == "fm.collections":
            text = msg.text.strip()
            if text.lower() in ("все", "всё", "all", "-", "0"):
                names, bad = [], []
            else:
                known = {}
                for c in await app.get_collections():
                    known[c["name"].lower()] = c["name"]
                    if c.get("title"):
                        known[str(c["title"]).lower()] = c["name"]
                asked = [x.strip() for x in text.split(",") if x.strip()]
                names = [known[x.lower()] for x in asked if x.lower() in known]
                bad = [x for x in asked if x.lower() not in known]
            if bad:
                return await show(msg, state, f"❌ Не нашёл коллекции: {esc(', '.join(bad))}. "
                                               "Напиши ещё раз.", kb([("✖ Отмена", "fm")]))
            await state.set_state(None)
            app.fcfg["collections"] = sorted(set(names))
            farm.save(app.fcfg)
            return await farm_screen(msg, state, app, "✅ Сохранено.")
        parts = field.split(".")
        key = parts[1] if len(parts) > 1 else ""
        try:
            val = float(raw)
            # "nan" / "inf" / 1e400 parse as floats too, and would break every later pass
            if not math.isfinite(val) or val > 1_000_000:
                raise ValueError
            if val < 0 or (val == 0 and key not in ("start", "hold_min")):
                raise ValueError
        except ValueError:
            try:
                await msg.delete()
            except Exception:
                pass
            warn = await msg.answer("Нужно положительное число, например <code>14.53</code>")
            await asyncio.sleep(3)
            try:
                await warn.delete()
            except Exception:
                pass
            return
        if key in ("qty", "interval"):
            val = max(1, int(val))
        await state.set_state(None)
        if field.startswith("o."):
            form = dict(data.get("form") or {})
            form[key] = val
            await state.update_data(form=form)
            return await order_form(msg, state, app)
        if field.startswith("a."):
            f = dict(data.get("aform") or {})
            f[key] = (val or None) if key == "start" else val
            await state.update_data(aform=f)
            return await ab_new_form(msg, state, app)
        if field.startswith("e."):
            iid = parts[2]
            it = ab_item(app, iid)
            if it:
                it[key] = (val or None) if key == "start" else val
                autobid.save(app.cfg)
            return await ab_item_screen(msg, state, app, iid, "✅ Сохранено.")
        if field.startswith("all."):
            accs = app.all_accounts()
            if key == "target":
                val = max(1, int(val))
            for a in accs:
                a.fcfg[key] = val
                farm.save(a.fcfg)
            what = f"🎯 Цель {val} баллов" if key == "target" else f"💸 Бюджет на потери {num(val)} TON"
            stopped = [a for a in accs if not a.farming]
            note = f"✅ {what} — у всех аккаунтов ({len(accs)})."
            if accs and len(stopped) < len(accs):
                note += " Работающие фармы подхватят это на следующей сделке."
            if stopped:
                note += (f"\nНа {len(stopped)} акк. фарм остановлен — нажми «🎯 ▶ Запустить на остальных», "
                         "если хочешь добрать баллы.")
            return await all_screen(msg, state, app, note)
        if field.startswith("fm."):
            if key in ("target", "interval", "max_held"):
                val = max(farm.MIN_INTERVAL if key == "interval" else 1, int(val))
            app.fcfg[key] = val
            farm.save(app.fcfg)
            return await farm_screen(msg, state, app, "✅ Сохранено.")
        if field.startswith("set."):
            app.cfg[key] = max(3, int(val)) if key == "interval" else val
            autobid.save(app.cfg)
            return await ab_screen(msg, state, app, "✅ Сохранено.")
        await main_screen(msg, state, app)

    # accounts
    @r.callback_query(F.data == "acc")
    async def accounts(cb: CallbackQuery, state: FSMContext, app: App):
        await cb.answer()
        await abort_login(app)
        await acc_screen(cb, state, app)

    @r.callback_query(F.data.startswith("acc:s:"))
    async def account(cb: CallbackQuery, state: FSMContext, app: App):
        await cb.answer()
        files = session_files()
        n = int(cb.data[6:])
        if n >= len(files):
            return await acc_screen(cb, state, app)
        f = files[n]
        cur = current_session()
        active = bool(cur and cur.resolve() == f.resolve())
        a = app.account(f)
        rows = [] if active else [[("✅ Выбрать (кнопки меню — для него)", f"acc:use:{n}")]]
        rows += [[("🗑 Удалить", f"acc:del:{n}"), ("« Назад", "acc")]]
        await show(cb, state, f"👤 <b>{esc(account_label(f))}</b>\nФайл: <code>{esc(f.name)}</code>\n\n"
                              f"🎯 Фарм: {'▶ работает' if a.farming else '⏹ остановлен'}\n"
                              f"🤖 Авто-перебив: {'▶ работает' if a.running else '⏹ остановлен'}"
                              + ("\n\nЭто выбранный аккаунт." if active else ""), kb(*rows))

    @r.callback_query(F.data.startswith(("acc:use:", "acc:del:", "acc:dely:")))
    async def account_act(cb: CallbackQuery, state: FSMContext, app: App):
        act, n = cb.data.split(":")[1], int(cb.data.split(":")[2])
        files = session_files()
        if n >= len(files):
            await cb.answer()
            return await acc_screen(cb, state, app)
        f = files[n]
        if act == "use":
            await cb.answer("⏳")
            me = await session_user(str(f), os.getenv("API_ID"), os.getenv("API_HASH"),
                                    os.getenv("MRKT_PROXY"))
            if not me:
                return await acc_screen(cb, state, app, "❌ Эта сессия больше не авторизована — удали её и войди заново.")
            save_account(f, me)
            await switch_account(app, f)
            return await acc_screen(cb, state, app, f"✅ Выбран: <b>{esc(account_label(f))}</b>. "
                                                     "Остальные аккаунты продолжают работать.")
        if act == "del":
            await cb.answer()
            return await show(cb, state, f"🗑 Удалить сессию <b>{esc(account_label(f))}</b> из программы?\n"
                                         "Его фарм и авто-перебив будут остановлены (ордера останутся). "
                                         "Сам аккаунт Telegram не пострадает.",
                              kb([("🗑 Удалить", f"acc:dely:{n}"), ("« Назад", "acc")]))
        await cb.answer("⏳")
        await app.forget(f)
        cur = current_session()
        if cur and cur.resolve() == f.resolve():
            config.save_env({"MRKT_SESSION": None})
        remove_session(f)
        await acc_screen(cb, state, app, "🗑 Сессия удалена.")

    @r.callback_query(F.data == "acc:login")
    async def login_start(cb: CallbackQuery, state: FSMContext, app: App):
        await cb.answer()
        await abort_login(app)
        await state.set_state(St.phone)
        await show(cb, state, "📱 Отправь номер телефона аккаунта, с которого будут ставиться ордера, "
                              "в международном формате: <code>+79991234567</code>\n\n"
                              "Можно сразу несколько — каждый с новой строки:\n"
                              "<code>+79991234567\n+79997654321</code>\n"
                              "Бот будет входить в них по очереди, код для каждого набираешь кнопками.",
                   kb([("✖ Отмена", "acc")]))

    @r.message(St.phone, F.text)
    async def login_phone(msg: Message, state: FSMContext, app: App):
        phones, bad = parse_phones(msg.text)
        if bad or not phones:
            shown = ", ".join(f"<code>{esc(x)}</code>" for x in bad[:5])
            return await show(msg, state, "❌ Похоже, номер неполный" + (f": {shown}" if shown else "")
                              + ". Пример: <code>+79991234567</code>", kb([("✖ Отмена", "acc")]))
        await abort_login(app)
        app.bulk = {"queue": phones, "total": len(phones), "results": []}
        await next_login(msg, state, app)

    @r.callback_query(F.data.startswith("kp:"))
    async def login_keypad(cb: CallbackQuery, state: FSMContext, app: App):
        lg = app.login
        if not lg:
            await cb.answer("Вход уже не активен", show_alert=True)
            return await acc_screen(cb, state, app)
        key = cb.data[3:]
        if key.isdigit():
            if len(lg["code"]) < 8:
                lg["code"] += key
        elif key == "back":
            lg["code"] = lg["code"][:-1]
        elif key == "ok":
            if len(lg["code"]) < 5:
                return await cb.answer("В коде 5–6 цифр", show_alert=True)
            await cb.answer("⏳")
            try:
                await lg["client"].sign_in(lg["phone"], lg["code"], phone_code_hash=lg["hash"])
            except tg_errors.PhoneCodeInvalidError:
                lg["code"] = ""
                return await show(cb, state, code_text(lg, "❌ Неверный код, набери ещё раз."), keypad(lg))
            except tg_errors.PhoneCodeExpiredError:
                await drop_login(app)
                if not app.bulk or app.bulk["total"] == 1:
                    app.bulk = None
                    await state.set_state(None)
                    return await acc_screen(cb, state, app, "❌ Код истёк. Нажми «Войти по номеру» ещё раз.")
                login_failed(app, lg["phone"], "код истёк.")
                return await next_login(cb, state, app)
            except tg_errors.SessionPasswordNeededError:
                await state.set_state(St.password)
                return await show(cb, state, login_head(lg) + "🔑 На аккаунте включён облачный пароль (2FA).\n"
                                             "Отправь его сообщением — я сразу удалю его из чата.",
                                  kb(cancel_row(lg)))
            return await login_done(cb, state, app)
        await cb.answer()
        await show(cb, state, code_text(lg), keypad(lg))

    async def login_done(event, state, app: App):
        lg = app.login
        me = await lg["client"].get_me()
        lg["done"] = True
        await drop_login(app, remove_file=False)
        if app.bulk is None:
            app.bulk = {"queue": [], "total": 1, "results": []}
        await add_logged_in(app, lg["path"], me)
        await next_login(event, state, app)

    @r.message(St.password, F.text)
    async def login_password(msg: Message, state: FSMContext, app: App):
        pw = msg.text
        try:
            await msg.delete()
        except Exception:
            pass
        lg = app.login
        if not lg:
            return await acc_screen(msg, state, app)
        try:
            await lg["client"].sign_in(password=pw)
        except tg_errors.PasswordHashInvalidError:
            return await show(msg, state, login_head(lg) + "❌ Неверный пароль. Отправь ещё раз.",
                              kb(cancel_row(lg)))
        await login_done(msg, state, app)

    @r.message(St.code)
    async def code_typed(msg: Message, state: FSMContext, app: App):
        try:
            await msg.delete()
        except Exception:
            pass
        lg = app.login
        await drop_login(app)
        warn = ("⚠️ Код нельзя отправлять сообщением — Telegram сразу блокирует такой код. "
                "Нажми «Войти по номеру» заново и набери новый код кнопками.")
        if lg and app.bulk and app.bulk["total"] > 1:
            login_failed(app, lg["phone"], "код отправлен сообщением, Telegram его заблокировал.")
            return await next_login(msg, state, app)
        app.bulk = None
        await acc_screen(msg, state, app, warn)

    @r.callback_query(F.data == "lg:skip")
    async def login_skip(cb: CallbackQuery, state: FSMContext, app: App):
        await cb.answer()
        lg = app.login
        await drop_login(app)
        if lg and app.bulk:
            app.bulk["results"].append(f"⏭ <code>{esc(lg['phone'])}</code>: пропущен.")
        await next_login(cb, state, app)

    @r.callback_query(F.data == "lg:cancel")
    async def login_cancel(cb: CallbackQuery, state: FSMContext, app: App):
        await cb.answer()
        await drop_login(app)
        await finish_bulk(cb, state, app, "Вход отменён.")

    # uploading sessions: one file, several at once, or a .zip of them
    def upload_text(results: list[str]) -> str:
        head = ("📎 Отправь файлы сессий Telethon (<code>.session</code>) документами — можно "
                "выделить сразу несколько — или один <code>.zip</code>-архив с ними.")
        if not results:
            return head
        return head + "\n\n<b>Загружено:</b>\n" + summary(results, 30) + \
            "\n\nМожно прислать ещё или нажать «Готово»."

    @r.callback_query(F.data == "acc:file")
    async def upload_start(cb: CallbackQuery, state: FSMContext, app: App):
        await cb.answer()
        await abort_login(app)
        await state.set_state(St.upload)
        await state.update_data(uploaded=[])
        await show(cb, state, upload_text([]), kb([("« Назад", "acc")]))

    async def check_session(path: Path, name: str) -> tuple[bool, str]:
        """Keep a saved .session if it is a logged-in account not added yet."""
        try:
            me = await session_user(str(path), os.getenv("API_ID"), os.getenv("API_HASH"),
                                    os.getenv("MRKT_PROXY"))
        except Exception as e:
            me, err = None, e
        else:
            err = None
        if not me:
            remove_session(path)
            why = esc(err) if err else "сессия не авторизована (нужна Telethon, Pyrogram не подойдёт)"
            return False, f"❌ {esc(name)}: {why}"
        dup = known_ids(exclude=path).get(me.id)
        if dup:
            remove_session(path)
            return False, f"↩️ {esc(name)}: уже добавлен — {esc(account_label(dup))}"
        save_account(path, me)
        return True, f"✅ {esc(account_label(path))}"

    async def add_files(msg: Message) -> tuple[list[Path], list[str]]:
        doc = msg.document
        name = re.split(r"[\\/]", doc.file_name or "account.session")[-1]
        size = doc.file_size or 0
        added, lines = [], []
        if name.lower().endswith(".session"):
            if size > SESSION_MAX:
                return [], [f"❌ {esc(name)}: файл слишком большой для сессии."]
            path = free_session_path(name)
            await msg.bot.download(doc, destination=path)
            ok, line = await check_session(path, name)
            return ([path] if ok else []), [line]
        if not name.lower().endswith(".zip"):
            return [], [f"❌ {esc(name)}: нужен файл <code>.session</code> или <code>.zip</code>."]
        if size > ZIP_MAX:
            return [], [f"❌ {esc(name)}: архив больше 20 МБ — бот не может его скачать."]
        buf = io.BytesIO()
        await msg.bot.download(doc, destination=buf)
        try:
            zf = zipfile.ZipFile(buf)
            members = [i for i in zf.infolist() if not i.is_dir()
                       and i.filename.lower().endswith(".session") and "__MACOSX" not in i.filename]
        except (zipfile.BadZipFile, OSError) as e:
            return [], [f"❌ {esc(name)}: не удалось открыть архив ({esc(e)})."]
        if not members:
            return [], [f"❌ {esc(name)}: в архиве нет файлов <code>.session</code>."]
        if len(members) > ZIP_FILES_MAX:
            lines.append(f"⚠️ {esc(name)}: в архиве {len(members)} сессий, беру первые {ZIP_FILES_MAX}.")
        for i in members[:ZIP_FILES_MAX]:
            sname = re.split(r"[\\/]", i.filename)[-1]
            if i.file_size > SESSION_MAX:
                lines.append(f"❌ {esc(sname)}: файл слишком большой для сессии.")
                continue
            path = free_session_path(sname)
            try:
                path.write_bytes(zf.read(i))
            except Exception as e:
                remove_session(path)
                lines.append(f"❌ {esc(sname)}: не удалось распаковать ({esc(e)}).")
                continue
            ok, line = await check_session(path, sname)
            lines.append(line)
            if ok:
                added.append(path)
        return added, lines

    @r.message(St.upload, F.document)
    @r.message(StateFilter(None), F.document)
    async def upload(msg: Message, state: FSMContext, app: App):
        # an album of files comes as separate messages handled at the same time
        async with app.add_lock:
            await state.set_state(St.upload)
            added, lines = await add_files(msg)
            for p in added:
                app.account(p)
            if added and not current_session():
                await switch_account(app, added[0])
                lines.append(f"✅ Выбран: <b>{esc(account_label(added[0]))}</b>")
            results = (await state.get_data()).get("uploaded", []) + lines
            await state.update_data(uploaded=results)
            await show(msg, state, upload_text(results), kb([("✅ Готово", "acc")]))

    # settings
    @r.callback_query(F.data == "set")
    async def settings(cb: CallbackQuery, state: FSMContext, app: App):
        await cb.answer()
        await settings_screen(cb, state)

    async def settings_screen(event, state, note=""):
        await state.set_state(None)
        proxy = os.getenv("MRKT_PROXY")
        await show(event, state, ((note + "\n\n") if note else "") + "⚙️ <b>Настройки</b>\n\n"
                              f"Прокси: <code>{esc(proxy) if proxy else 'нет'}</code>\n"
                              "Используется для @mrkt и входа в аккаунт; для самого бота — после перезапуска.\n\n"
                              "API_ID / API_HASH и токен бота меняются на компьютере: "
                              "<code>start.bat setup</code>.",
                   kb([("✏️ Изменить прокси", "set:proxy")] + ([("🚫 Убрать", "set:noproxy")] if proxy else []),
                      BACK))

    @r.callback_query(F.data == "set:noproxy")
    async def no_proxy(cb: CallbackQuery, state: FSMContext, app: App):
        config.save_env({"MRKT_PROXY": None})
        app.reset_client()
        await settings(cb, state, app)

    @r.callback_query(F.data == "set:proxy")
    async def proxy_ask(cb: CallbackQuery, state: FSMContext, app: App):
        await cb.answer()
        await state.update_data(field="proxy", back="set")
        await state.set_state(St.value)
        await show(cb, state, "Отправь прокси: <code>socks5://user:pass@host:port</code>, "
                              "<code>http://host:port</code> или <code>host:port:user:pass</code>",
                   kb([("✖ Отмена", "set")]))

    # anything else -> menu
    @r.callback_query()
    async def stale(cb: CallbackQuery, state: FSMContext, app: App):
        await cb.answer()
        await main_screen(cb, state, app)

    @r.message()
    async def fallback(msg: Message, state: FSMContext, app: App):
        await main_screen(msg, state, app)

    return r


async def on_error(event: ErrorEvent, app: App):
    exc = event.exception
    if not isinstance(exc, NoAccount):      # "no account yet" is a normal state, not a crash
        log.error("handler error", exc_info=exc)
    upd = event.update
    target = upd.callback_query.message if upd.callback_query else upd.message
    if isinstance(exc, NoAccount):
        text = "👤 Сначала добавь торгующий аккаунт: Меню → Аккаунты."
    else:
        text = f"❌ Ошибка: {esc(exc)}"
    if upd.callback_query:
        try:
            await upd.callback_query.answer()
        except Exception:
            pass
    try:
        if target:
            await target.answer(text, reply_markup=kb(BACK))
    except Exception:
        pass
    return True


# ── entry point ──────────────────────────────────────────────────────────────

async def _main():
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    proxy = normalize_proxy(os.getenv("MRKT_PROXY"))
    if proxy and proxy.startswith("socks5h://"):
        proxy = "socks5://" + proxy[len("socks5h://"):]
    session = AiohttpSession(proxy=proxy) if proxy else AiohttpSession()
    bot = Bot(os.environ["BOT_TOKEN"], session=session,
              default=DefaultBotProperties(parse_mode="HTML"))
    try:
        me = await bot.get_me()
    except Exception as e:
        print(f"❌ Не удалось подключиться к боту: {e}\n"
              "Проверь токен (start.bat setup) и интернет/прокси.")
        await bot.session.close()
        return
    app = App(bot)
    app.loop = asyncio.get_running_loop()
    # Every account's farm and auto-outbid passes run in threads: room for all of them and
    # for the buttons (the default pool can be as small as 5 on a 1-CPU server).
    app.loop.set_default_executor(ThreadPoolExecutor(max_workers=64, thread_name_prefix="mrkt"))
    watcher = asyncio.create_task(app.watch_orders())
    supervisor = asyncio.create_task(app.supervise())
    dp = Dispatcher(storage=MemoryStorage())
    dp["app"] = app
    dp.include_router(guest_router())
    dp.include_router(admin_router())
    dp.errors.register(on_error)
    try:
        await bot.set_my_commands([BotCommand(command="start", description="Главное меню"),
                                   BotCommand(command="stop",
                                              description="⏹ Остановить фарм на всех аккаунтах")])
    except Exception as e:
        log.warning("set_my_commands: %s", e)    # only the chat's Menu list: not worth stopping

    print(f"\n✅ Бот @{me.username} запущен: https://t.me/{me.username}")
    if not app.admins():
        app.pin = f"{secrets.randbelow(10 ** 6):06d}"
        print(f"\n🔑 Открой бота в Telegram и отправь ему этот PIN, чтобы стать владельцем: {app.pin}\n")
    else:
        print("Управление — в Telegram. Это окно не закрывай: пока оно открыто, бот работает.")
    accs = app.all_accounts()
    if len(accs) > 1:
        print(f"Аккаунтов: {len(accs)} — каждый работает сам по себе.")

    farms, bids = [], []
    for a in accs:          # starting does not connect: a network outage cannot block it
        try:
            if a.cfg.get("running"):
                if await a.start_autobid(resumed=True):
                    a.cfg["running"] = False
                    autobid.save(a.cfg)
                else:
                    bids.append(a.short)
            if a.fcfg.get("running"):
                if await a.start_farm(resumed=True):
                    a.fcfg["running"] = False
                    farm.save(a.fcfg)
                else:
                    farms.append(a.short)
        except Exception:
            log.exception("resume %s", a.short)
    if farms or bids:
        lines = ["🔄 Бот перезапустился и сам продолжил работу:"]
        if farms:
            lines.append(f"🎯 Фарм: {', '.join(farms)}")
        if bids:
            lines.append(f"🤖 Авто-перебив: {', '.join(bids)}")
        app.spawn(app.send_all(esc("\n".join(lines))))
    try:
        await dp.start_polling(bot, handle_signals=False)
    finally:
        watcher.cancel()
        supervisor.cancel()
        for a in app.accounts.values():
            if a.running:
                a.stop_event.set()
                a.cfg["running"] = True  # resume on next start
                autobid.save(a.cfg)
            if a.farming:
                a.fstop.set()
                a.fcfg["running"] = True
                farm.save(a.fcfg)
        await bot.session.close()


def single_instance():
    """A second copy of the bot (say, ./start.sh typed by hand while the server's service is
    running) would farm the same accounts twice. -> the locked file (keep it open while
    the bot runs), or None when another copy holds it."""
    try:
        f = open(config.ROOT / ".bot.lock", "a+")
    except OSError:
        return True                         # cannot tell: run anyway
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def run():
    from .wizard import ensure_bot_ready
    lock = single_instance()
    if lock is None:
        print("⚠️ Бот уже запущен (на сервере — службой mrkt-bot). Второй раз не запускаю, "
              "иначе фарм шёл бы дважды на тех же аккаунтах.\n"
              "Состояние: systemctl status mrkt-bot   Перезапуск: systemctl restart mrkt-bot")
        return
    try:
        ensure_bot_ready()
        asyncio.run(_main())
    except (KeyboardInterrupt, EOFError):
        print("\nБот остановлен.")
