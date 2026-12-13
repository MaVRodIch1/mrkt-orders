"""
HTTP client for @mrkt (tgmrkt.io) buy orders on Telegram gifts.

Auth: POST /api/v1/auth {data: <mini-app initData>, photo, appId: null} -> {token};
the raw token (no "Bearer") goes in the Authorization header.

Order endpoints (from the web app, cdn.tgmrkt.io):
    POST /orders/create          {collectionName, modelName, backdropName, symbolName,
                                  priceMinNanoTONs, priceMaxNanoTONs, quantity,
                                  isTransferable}
    POST /orders/cancel/<id>
    POST /orders/get-my-orders   {<gift filters>, ordering, lowToHigh, cursor, count}
                                 -> {orders: [...], cursor}
    POST /orders                 {<gift filters>, ordering, lowToHigh, cursor, count}
                                 -> everyone's orders {orders: [... isMine], cursor}
    POST /orders/top             {collectionName, modelName, backdropName, symbolName}
                                 -> best order for those attributes {priceMaxNanoTONs, ...}
    POST /orders/fill/           {orderId, giftIds}  -> sell own gifts into an order
    POST /gifts/saling           {<gift filters>, ordering, lowToHigh, cursor, count}
                                 -> gifts listed by others {gifts: [... salePrice], cursor}
    POST /gifts/buy              {ids: [id], prices: {id: salePrice}}
    POST /gifts                  {isListed, <gift filters>, cursor, count} -> own gifts
    POST /gifts/sale             {ids, price}    POST /gifts/sale/cancel {ids}
    GET  /leaderboard/<id>       ?offset&count&get-finished -> {me: {points}, ...}
    GET  /balance, GET /configs, GET /gifts/collections,
    POST /gifts/models|backdrops|symbols {collections: [name]}

Prices are nanoTON integers (1 TON = 10**9). Errors come back as RuntimeError
with the HTTP status and body, e.g. INSUFFICIENT_ORDER_CREATOR_BALANCE.
"""
import re
import time
from datetime import datetime, timezone

import requests

BASE = "https://api.tgmrkt.io/api/v1"
UA = ("Mozilla/5.0 (Linux; Android 13; SM-A536B) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/139.0.0.0 Mobile Safari/537.36")
NANO = 10 ** 9

# Empty gift filter, same keys the web app sends (Ud in the bundle).
GIFT_FILTERS = {
    "collectionNames": [], "modelNames": [], "backdropNames": [], "symbolNames": [],
    "minPrice": None, "maxPrice": None, "number": None, "isPremarket": None,
    "isNew": None, "luckyBuy": None, "luckybuyCashback": None, "giftType": None,
    "craftable": None, "isCrafted": None, "receiveMethod": None,
    "tgCanBeCraftedFrom": None, "removeSelfSales": None, "isTransferable": None,
    "availableForStaking": None, "forGame": None,
}


def parse_time(v) -> datetime | None:
    """API time -> aware datetime. ISO with any fraction length ("...00.1234567Z"),
    or epoch seconds / milliseconds. None when empty or unreadable."""
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v / 1000 if v > 1e11 else v, timezone.utc)
    m = re.match(r"(\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d)?)(\.\d+)?(Z|[+-]\d\d:?\d\d)?$",
                 str(v).strip())
    if not m:
        return None
    base, frac, tz = m.groups()
    frac = (frac or "")[:7].ljust(7, "0") if frac else ""   # "." + 6 digits
    tz = "+00:00" if not tz or tz == "Z" else (tz if ":" in tz else tz[:3] + ":" + tz[3:])
    try:
        return datetime.fromisoformat(base + frac + tz)
    except ValueError:
        return None


def to_nano(ton) -> int:
    return int(round(float(ton) * NANO))


def from_nano(nano) -> float:
    return (nano or 0) / NANO


def normalize_proxy(value) -> str | None:
    """socks5://user:pass@host:port, http://..., host:port or host:port:user:pass."""
    v = str(value or "").strip()
    if not v:
        return None
    if "://" not in v:
        parts = v.split(":")
        if len(parts) == 4:
            host, port, user, pw = parts
            v = f"socks5://{user}:{pw}@{host}:{port}"
        else:
            v = "socks5://" + v
    if v.startswith("socks5://"):
        v = "socks5h://" + v[len("socks5://"):]  # DNS through the proxy too
    return v


class MrktClient:
    RETRY_STATUS = (429, 500, 502, 503, 504)
    RETRY_PAUSES = (2, 5, 15)

    def __init__(self, init_data: str, photo: str | None = None, proxy=None):
        self.init_data = init_data
        self.photo = photo
        self.s = requests.Session()
        self.s.headers.update({
            "accept": "application/json, text/plain, */*",
            "origin": "https://cdn.tgmrkt.io",
            "referer": "https://cdn.tgmrkt.io/",
            "user-agent": UA,
        })
        proxy = normalize_proxy(proxy)
        # Passed on every request: env HTTP(S)_PROXY would override Session.proxies.
        self.proxies = {"http": proxy, "https": proxy} if proxy else None
        self.token = None
        # Optional () -> (init_data, photo): fresh login data when the token expires.
        self.refresh = None

    def _send(self, method: str, path: str, safe: bool, **kw):
        """safe: the call only reads, so a retry after a timeout cannot double anything."""
        refreshed = False
        attempt = 0
        while True:
            try:
                r = self.s.request(method, BASE + path, timeout=30, proxies=self.proxies, **kw)
            except Exception as e:      # network, proxy, TLS: every failure is a RuntimeError
                # A write that timed out may still have gone through: never resend it
                # unless the connection was not even made.
                resend = safe or isinstance(e, (requests.ConnectTimeout, requests.exceptions.ProxyError))
                if not resend or attempt == len(self.RETRY_PAUSES):
                    raise RuntimeError(f"{method} {path}: {type(e).__name__} {e}") from e
                time.sleep(self.RETRY_PAUSES[attempt])
                attempt += 1
                continue
            if r.ok:
                if not r.text:
                    return {}
                try:
                    return r.json()
                except ValueError as e:
                    # e.g. an HTML page from a proxy or during maintenance
                    if safe and attempt < len(self.RETRY_PAUSES):
                        time.sleep(self.RETRY_PAUSES[attempt])
                        attempt += 1
                        continue
                    raise RuntimeError(f"{method} {path} {r.status_code}: не JSON: "
                                       f"{r.text[:200]}") from e
            # Expired token: the request was rejected before doing anything, so
            # log in again and repeat it once (safe for create too).
            if r.status_code == 401 and self.refresh and path != "/auth" and not refreshed:
                refreshed = True
                try:
                    self.init_data, self.photo = self.refresh()
                except RuntimeError:
                    raise
                except Exception as e:
                    raise RuntimeError(f"не удалось заново войти в @mrkt через Telegram: "
                                       f"{type(e).__name__}: {e}") from e
                self.auth()
                continue
            # Only reads are retried: a repeated create could place two orders.
            if safe and r.status_code in self.RETRY_STATUS \
                    and attempt < len(self.RETRY_PAUSES):
                time.sleep(self.RETRY_PAUSES[attempt])
                attempt += 1
                continue
            raise RuntimeError(f"{method} {path} {r.status_code}: {r.text[:300]}")

    def _get(self, path, params=None):
        return self._send("GET", path, True, params=params)

    def _post(self, path, body=None, safe=True):
        return self._send("POST", path, safe, json=body)

    def auth(self) -> str:
        data = self._post("/auth", {"data": self.init_data, "photo": self.photo, "appId": None})
        self.token = (data or {}).get("token")
        if not self.token:
            raise RuntimeError(f"auth: no token in response: {str(data)[:200]}")
        self.s.headers["Authorization"] = self.token
        return self.token

    # ── reference data ───────────────────────────────────────────────────────

    def balance(self) -> dict:
        return self._get("/balance")

    def configs(self) -> dict:
        return self._get("/configs")

    def collections(self) -> list:
        return self._get("/gifts/collections")

    def models(self, collection: str) -> list:
        return self._post("/gifts/models", {"collections": [collection]})

    def backdrops(self, collection: str) -> list:
        return self._post("/gifts/backdrops", {"collections": [collection]})

    def symbols(self, collection: str) -> list:
        return self._post("/gifts/symbols", {"collections": [collection]})

    # ── orders ───────────────────────────────────────────────────────────────

    def top_order(self, collection, model=None, backdrop=None, symbol=None) -> dict | None:
        """Best (highest) existing buy order for these attributes, or None."""
        r = self._post("/orders/top", {
            "collectionName": collection, "modelName": model or None,
            "backdropName": backdrop or None, "symbolName": symbol or None,
        })
        return r if isinstance(r, dict) and r.get("priceMaxNanoTONs") else None

    def create_order(self, collection, price_max_nano: int, quantity: int = 1,
                     price_min_nano: int | None = None, model=None, backdrop=None,
                     symbol=None, transferable_only: bool = False) -> dict:
        """Place a buy order. The order locks quantity × priceMax of the balance."""
        return self._post("/orders/create", {
            "collectionName": collection,
            "modelName": model or None,
            "backdropName": backdrop or None,
            "symbolName": symbol or None,
            "priceMinNanoTONs": int(price_min_nano if price_min_nano is not None
                                    else price_max_nano),
            "priceMaxNanoTONs": int(price_max_nano),
            "quantity": int(quantity),
            "isTransferable": bool(transferable_only),
        }, safe=False)

    def orders(self, collection, model=None, backdrop=None, symbol=None,
               pages: int = 10) -> list:
        """Everyone's buy orders for these filters (own ones carry isMine),
        highest price first. Prices are exact nanoTON — the app shows them floored."""
        out, cursor = [], ""
        for _ in range(pages):
            page = self._post("/orders", {
                **GIFT_FILTERS, "isPremarket": False,
                "collectionNames": [collection],
                "modelNames": [model] if model else [],
                "backdropNames": [backdrop] if backdrop else [],
                "symbolNames": [symbol] if symbol else [],
                "ordering": "Price", "lowToHigh": False, "query": None,
                "cursor": cursor, "count": 20,
            }) or {}
            if isinstance(page, list):      # bare list instead of {orders, cursor}
                out.extend(page)
                break
            batch = page.get("orders") or []
            out.extend(batch)
            cursor = page.get("cursor")
            if not cursor or len(batch) < 20:
                break
        return sorted(out, key=lambda o: int(o.get("priceMaxNanoTONs") or 0), reverse=True)

    def cancel_order(self, order_id) -> dict:
        return self._post(f"/orders/cancel/{order_id}", safe=False)

    def my_orders(self, limit: int = 200) -> list:
        """All own orders (active and finished), newest first as the app shows."""
        out, cursor = [], ""
        while len(out) < limit:
            page = self._post("/orders/get-my-orders", {
                **GIFT_FILTERS, "ordering": "None", "lowToHigh": False,
                "cursor": cursor, "count": 20,
            }) or {}
            if isinstance(page, list):
                out.extend(page)
                break
            orders = page.get("orders") or []
            out.extend(orders)
            cursor = page.get("cursor")
            if not cursor or len(orders) < 20:
                break
        return out[:limit]

    def fill_order(self, order_id, gift_ids) -> dict:
        """Sell own gifts into someone's buy order."""
        return self._post("/orders/fill/", {"orderId": order_id, "giftIds": list(gift_ids)},
                          safe=False)

    # ── gifts on sale / own gifts ────────────────────────────────────────────

    def saling(self, collections=(), count: int = 20, cursor: str = "",
               cheap_first: bool = True, transferable: bool = False) -> dict:
        """Gifts listed for sale by others, cheapest first -> {gifts: [...], cursor}.
        Each gift: id, collectionName, modelName, backdropName, symbolName,
        salePrice (nanoTON), nextTransferDate, isMine, isOnSale, ..."""
        return self._post("/gifts/saling", {
            **GIFT_FILTERS, "isPremarket": False, "giftType": "Upgraded",
            "collectionNames": list(collections), "removeSelfSales": True,
            # the app's «Передаваемые» chip: no transfer lock
            "isTransferable": True if transferable else None,
            "ordering": "Price", "lowToHigh": bool(cheap_first), "query": None,
            "count": int(count), "cursor": cursor,
        }) or {}

    def buy_gift(self, gift_id, price_nano: int):
        """Buy a listed gift. The price must match the listing (GIFT_PRICE_CHANGED otherwise)."""
        return self._post("/gifts/buy", {"ids": [gift_id], "prices": {gift_id: int(price_nano)}},
                          safe=False)

    def gift(self, gift_id) -> dict:
        return self._get(f"/gifts/gift/{gift_id}") or {}

    def my_gifts(self, listed: bool, limit: int = 100) -> list:
        out, cursor = [], ""
        while len(out) < limit:
            page = self._post("/gifts", {
                **GIFT_FILTERS, "isListed": bool(listed), "ordering": "None",
                "lowToHigh": False, "query": None, "count": 20, "cursor": cursor,
            }) or {}
            if isinstance(page, list):
                out.extend(page)
                break
            gifts = page.get("gifts") or []
            out.extend(gifts)
            cursor = page.get("cursor")
            if not cursor or len(gifts) < 20:
                break
        return out[:limit]

    def list_gifts(self, gift_ids, price_nano: int):
        """Put own gifts on sale at one price."""
        return self._post("/gifts/sale", {"ids": list(gift_ids), "price": int(price_nano)},
                          safe=False)

    def cancel_sale(self, gift_ids):
        return self._post("/gifts/sale/cancel", {"ids": list(gift_ids)}, safe=False)

    # ── account / events ─────────────────────────────────────────────────────

    def me(self) -> dict:
        return self._get("/me") or {}

    def leaderboard(self, leaderboard_id: str, offset: int = 0, count: int = 20) -> dict:
        """Event leaderboard; `me` holds own points and place."""
        return self._get(f"/leaderboard/{leaderboard_id}",
                         {"offset": offset, "count": count, "get-finished": "false"}) or {}

    @staticmethod
    def is_active(order: dict) -> bool:
        """As the web app decides: not filled yet and its end time is still ahead.
        finishedAt / endAt hold the order's expiry time, they are set on live orders too."""
        if int(order.get("completedQuantity") or 0) >= int(order.get("totalQuantity") or 1):
            return False
        when = parse_time(order.get("finishedAt") or order.get("endAt"))
        return when is None or when > datetime.now(timezone.utc)
