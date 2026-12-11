"""First-run setup: API keys, Telegram login, optional proxy — all saved to .env."""
import asyncio
import os
import re

from . import config
from .client import normalize_proxy
from .tg import login, session_user

API_HELP = """
Нужны API_ID и API_HASH — это ключи «приложения» Telegram, их выдают бесплатно:
  1. Открой https://my.telegram.org и войди по своему номеру (код придёт в Telegram).
  2. Нажми «API development tools».
  3. Заполни App title и Short name любыми словами (например mrktorders), Platform — Desktop,
     нажми «Create application».
  4. Скопируй сюда «App api_id» (число) и «App api_hash» (32 символа).
"""


def _ask(prompt: str, default: str | None = None) -> str:
    hint = f" [{default}]" if default else ""
    val = input(f"{prompt}{hint}: ").strip()
    return val or (default or "")


def _yes(prompt: str, default: bool = False) -> bool:
    hint = "Y/n" if default else "y/N"
    val = input(f"{prompt} ({hint}): ").strip().lower()
    if not val:
        return default
    return val in ("y", "yes", "д", "да")


def setup_api_keys(force: bool = False):
    if not force and os.getenv("API_ID") and os.getenv("API_HASH"):
        return
    print(API_HELP)
    while True:
        api_id = _ask("App api_id").replace(" ", "")
        if api_id.isdigit():
            break
        print("❌ api_id — это только цифры.")
    while True:
        api_hash = _ask("App api_hash").replace(" ", "").lower()
        if re.fullmatch(r"[0-9a-f]{32}", api_hash):
            break
        print("❌ api_hash — 32 символа из цифр и букв a-f.")
    config.save_env({"API_ID": api_id, "API_HASH": api_hash})
    print("✅ Ключи сохранены в .env\n")


def setup_proxy(force: bool = False):
    if not force:
        return
    print("\nПрокси нужен, если Telegram или @mrkt у тебя не открываются напрямую.\n"
          "Формат: socks5://user:pass@host:port, http://host:port или host:port:user:pass.\n"
          "Пусто — без прокси.")
    val = _ask("Прокси", os.getenv("MRKT_PROXY") or None)
    if val.strip() in ("-", "нет", "no"):
        val = ""
    if val and not normalize_proxy(val):
        print("❌ Не понял формат, прокси не сохранён.")
        return
    config.save_env({"MRKT_PROXY": val or None})
    print("✅ Прокси сохранён" if val else "✅ Работаем без прокси")


def setup_session(force: bool = False) -> bool:
    """Make sure MRKT_SESSION points to a logged-in account; log in if not."""
    api_id, api_hash = os.getenv("API_ID"), os.getenv("API_HASH")
    proxy = os.getenv("MRKT_PROXY")
    current = config.resolve_session(os.getenv("MRKT_SESSION"))
    if not force and config.session_exists(current):
        try:
            me = asyncio.run(session_user(current, api_id, api_hash, proxy))
        except Exception as e:
            print(f"⚠️  Не удалось проверить сессию: {type(e).__name__}: {e}")
            return _yes("Продолжить с этой сессией?", True)
        if me:
            print(f"👤 Аккаунт: {_who(me)}")
            return True
        print("⚠️  Сессия больше не авторизована — нужно войти заново.")

    print("\nВход в Telegram-аккаунт, с которого будут ставиться ордера.\n"
          "Баланс TON для ордеров должен лежать на @mrkt этого аккаунта.")
    while True:
        phone = re.sub(r"[^\d+]", "", _ask("Номер телефона (например +79991234567)"))
        if len(phone.lstrip("+")) >= 8:
            break
        print("❌ Похоже, номер неполный.")
    if not phone.startswith("+"):
        phone = "+" + phone
    path = config.SESSIONS_DIR / f"{phone.lstrip('+')}.session"
    try:
        me = asyncio.run(login(str(path), api_id, api_hash, phone, proxy))
    except Exception as e:
        print(f"❌ Вход не удался: {type(e).__name__}: {e}")
        if "api_id" in str(e).lower() or "ApiIdInvalid" in type(e).__name__:
            print("   Похоже, неверные API_ID/API_HASH — запусти настройку ещё раз.")
        return False
    if not me:
        print("❌ Вход не завершён.")
        return False
    rel = path.relative_to(config.ROOT).as_posix()
    config.save_env({"MRKT_SESSION": rel})
    print(f"✅ Вошёл как {_who(me)}. Сессия: {rel}\n")
    return True


def _who(me) -> str:
    name = " ".join(x for x in (me.first_name, me.last_name) if x) or "без имени"
    return f"{name}" + (f" (@{me.username})" if me.username else "") + f", id {me.id}"


def ensure_ready() -> bool:
    """Everything needed to talk to @mrkt; asks only for what is missing."""
    first = not config.ENV_FILE.exists()
    if first:
        print("👋 Первый запуск — настроим всё по шагам. Это нужно сделать один раз.")
    setup_api_keys()
    if first:
        setup_proxy(force=_yes("Нужен прокси?", False))
    return setup_session()


def full_setup():
    """`setup` command / settings menu: walk through everything, keeping what is there."""
    setup_api_keys(force=bool(os.getenv("API_ID") and os.getenv("API_HASH"))
                   and _yes("API-ключи уже сохранены. Ввести заново?"))
    setup_bot_token(force=bool(os.getenv("BOT_TOKEN")) and _yes("Токен бота уже сохранён. Ввести новый?"))
    setup_proxy(force=_yes("Настроить прокси?"))
    has = config.session_exists(config.resolve_session(os.getenv("MRKT_SESSION")))
    setup_session(force=has and _yes("Войти в другой аккаунт?"))


BOT_HELP = """
Нужен токен Telegram-бота, через которого ты будешь управлять программой:
  1. Открой @BotFather в Telegram и отправь /newbot.
  2. Придумай боту имя и username (должен заканчиваться на bot).
  3. BotFather пришлёт токен вида 1234567890:AAE...  — скопируй его сюда.
"""


def setup_bot_token(force: bool = False):
    if not force and os.getenv("BOT_TOKEN"):
        return
    print(BOT_HELP)
    while True:
        token = _ask("Токен бота").replace(" ", "")
        if re.fullmatch(r"\d{5,}:[\w-]{30,}", token):
            break
        print("❌ Не похоже на токен: должно быть число, двоеточие и длинная строка.")
    config.save_env({"BOT_TOKEN": token})
    print("✅ Токен сохранён\n")


def ensure_bot_ready():
    """Console part of the bot setup; the trading account is added from the bot."""
    first = not config.ENV_FILE.exists()
    if first:
        print("👋 Первый запуск — пара вопросов здесь, остальное настроишь в боте.")
    setup_api_keys()
    setup_bot_token()
    if first:
        setup_proxy(force=_yes("Нужен прокси (если Telegram у тебя не открывается напрямую)?", False))
