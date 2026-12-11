"""Telegram side: log in to create a .session, and get @mrkt mini-app login data."""
import getpass
import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from telethon import TelegramClient, errors, functions

from .client import normalize_proxy

MRKT_BOT = "mrkt"


def telethon_proxy(proxy):
    """MRKT_PROXY value -> Telethon proxy dict (needs python-socks), or None."""
    url = normalize_proxy(proxy)
    if not url:
        return None
    u = urlparse(url)
    kind = "http" if u.scheme.startswith("http") else "socks5"
    return {"proxy_type": kind, "addr": u.hostname, "port": u.port, "rdns": True,
            "username": u.username, "password": u.password}


def _client(session_path: str, api_id: int, api_hash: str, proxy=None) -> TelegramClient:
    return TelegramClient(str(session_path).removesuffix(".session"), int(api_id), api_hash,
                          proxy=telethon_proxy(proxy))


async def session_user(session_path, api_id, api_hash, proxy=None):
    """The logged-in user of a .session, or None if it is not authorized."""
    client = _client(session_path, api_id, api_hash, proxy)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            return None
        return await client.get_me()
    finally:
        await client.disconnect()


async def login(session_path, api_id, api_hash, phone: str, proxy=None):
    """Interactive login by phone: code from Telegram, then 2FA password if set."""
    Path(session_path).parent.mkdir(parents=True, exist_ok=True)
    client = _client(session_path, api_id, api_hash, proxy)
    await client.connect()
    try:
        if await client.is_user_authorized():
            return await client.get_me()
        sent = await client.send_code_request(phone)
        print("📨 Код отправлен в Telegram (в чат «Telegram» на твоём телефоне/ПК).")
        for _ in range(3):
            code = input("Введи код из Telegram: ").strip().replace(" ", "").replace("-", "")
            try:
                await client.sign_in(phone, code, phone_code_hash=sent.phone_code_hash)
                break
            except errors.PhoneCodeInvalidError:
                print("❌ Неверный код, попробуй ещё раз.")
            except errors.SessionPasswordNeededError:
                for _ in range(3):
                    pw = getpass.getpass("Включён облачный пароль (2FA). Введи его "
                                         "(символы не отображаются): ")
                    try:
                        await client.sign_in(password=pw)
                        break
                    except errors.PasswordHashInvalidError:
                        print("❌ Неверный пароль.")
                break
        return await client.get_me() if await client.is_user_authorized() else None
    finally:
        await client.disconnect()


async def mrkt_init_data(session_path: str, api_id: int, api_hash: str, proxy=None):
    """(initData, photo_url) for @mrkt. Its menu button is a plain web-app URL
    (cdn.tgmrkt.io), so it goes through RequestWebView, not RequestAppWebView."""
    client = _client(session_path, api_id, api_hash, proxy)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise RuntimeError(f"сессия {session_path} не авторизована — войди заново "
                               f"(в меню: Настройки → Войти в другой аккаунт)")
        bot = await client.get_entity(MRKT_BOT)
        full = await client(functions.users.GetFullUserRequest(bot))
        menu = full.full_user.bot_info.menu_button if full.full_user.bot_info else None
        res = await client(functions.messages.RequestWebViewRequest(
            peer=bot, bot=bot, platform="android", from_bot_menu=True,
            url=getattr(menu, "url", None)))
    finally:
        await client.disconnect()
    init_data = parse_qs(urlparse(res.url).fragment).get("tgWebAppData", [None])[0]
    if not init_data:
        raise RuntimeError("tgWebAppData не найден в ссылке мини-аппа @mrkt")
    try:
        photo = json.loads(parse_qs(init_data)["user"][0]).get("photo_url")
    except Exception:
        photo = None
    return init_data, photo
