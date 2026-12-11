"""Mini-app login data for @mrkt from a Telethon .session file."""
import json
from urllib.parse import parse_qs, urlparse

from telethon import TelegramClient, functions

MRKT_BOT = "mrkt"


async def mrkt_init_data(session_path: str, api_id: int, api_hash: str):
    """(initData, photo_url) for @mrkt. Its menu button is a plain web-app URL
    (cdn.tgmrkt.io), so it goes through RequestWebView, not RequestAppWebView."""
    client = TelegramClient(session_path.removesuffix(".session"), api_id, api_hash)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise RuntimeError(f"сессия {session_path} не авторизована")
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
