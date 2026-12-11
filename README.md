# mrkt_orders — ордера на покупку подарков в @mrkt

Самостоятельный модуль на Python: CLI и клиент API для ордеров @mrkt.

Ордер на покупку в @mrkt (tgmrkt.io) — заявка «куплю N подарков коллекции (модель / фон / символ) по цене X TON». Пока ордер активен, `N × X` TON заблокированы на балансе @mrkt. Продавцы сами закрывают ордер своими подарками.

## Установка

```bash
pip install -r requirements.txt
```

Нужен Python 3.10+, Telethon-сессия аккаунта (`.session`) и `API_ID` / `API_HASH` с my.telegram.org. Баланс в @mrkt пополняется заранее, в самом приложении.

Настройки — флагами или переменными окружения (читаются и из `./.env`):

| Флаг | Переменная | Что это |
|---|---|---|
| `--session` | `MRKT_SESSION` | путь к `.session` аккаунта, с которого ставятся ордера |
| `--api-id` | `API_ID` | API ID приложения Telegram |
| `--api-hash` | `API_HASH` | API hash |
| `--proxy` | `MRKT_PROXY` | прокси для запросов к @mrkt: `socks5://user:pass@host:port` или `host:port:user:pass` |

Одну и ту же `.session` нельзя одновременно держать открытой в другом процессе (например, в слежении за топом) — бери отдельную сессию или останавливай ту задачу.

## Команды

Запуск из корня репозитория:

```bash
python -m mrkt_orders balance                       # баланс
python -m mrkt_orders collections -q pepe           # коллекции: внутреннее имя, название, floor
python -m mrkt_orders attrs PlushPepe               # модели, фоны и символы коллекции
python -m mrkt_orders top PlushPepe --model "Kung Fu Pepe"   # лучший ордер на покупку

# фиксированная цена: 1 подарок по 1400 TON
python -m mrkt_orders create PlushPepe --price 1400

# перебить лучший ордер на 1 TON, но не дороже 1600; если ордеров нет — 1450
python -m mrkt_orders create PlushPepe --model "Kung Fu Pepe" --above-top 1 --max 1600 --price 1450

python -m mrkt_orders place orders.example.json   # пачка ордеров из файла
python -m mrkt_orders list                          # активные ордера (--all — вместе с завершёнными)
python -m mrkt_orders cancel <id> <id>              # отменить; --all — все активные
```

Имена коллекций, моделей, фонов и символов пишутся так, как их выводят `collections` и `attrs` (у @mrkt свои внутренние имена).

Перед каждым ордером и отменой спрашивается подтверждение и показывается, сколько TON заблокируется; `-y` — без вопросов.

### Пачка из файла

`place` берёт JSON-список ордеров (пример — `orders.example.json`):

```json
[
  {"collection": "PlushPepe", "price": 1400, "qty": 1},
  {"collection": "PlushPepe", "model": "Kung Fu Pepe", "above_top": 1, "max": 1600, "price": 1450},
  {"collection": "LootBag", "backdrop": "Black", "above_top": 0.5, "max": 30, "qty": 2, "transferable": true}
]
```

Поля: `collection` (обязательно), `model`, `backdrop`, `symbol`, `price`, `min`, `above_top`, `max`, `qty` (по умолчанию 1), `transferable` (только подарки без блокировки передачи).

### Как считается цена

- `price` — фиксированная цена за подарок.
- `above_top` + `max` — цена = лучший ордер + шаг, но не выше `max`. Ордер не ставится, если лучший ордер уже твой или шаг выводит за `max`. Если ордеров нет вообще, берётся `price` (без неё ордер пропускается).
- `min` — нижняя граница диапазона цены; по умолчанию равна цене.
- Лимиты @mrkt (максимум подарков в ордере, минимальная цена) берутся из `/configs` и проверяются до отправки.

## Как использовать из своего кода

```python
import asyncio
from mrkt_orders import MrktClient, to_nano
from mrkt_orders.tg import mrkt_init_data

init_data, photo = asyncio.run(mrkt_init_data("acc.session", API_ID, API_HASH))
cl = MrktClient(init_data, photo, proxy=None)
cl.auth()
top = cl.top_order("PlushPepe")
cl.create_order("PlushPepe", to_nano(1400), quantity=1)
for o in cl.my_orders():
    print(o["id"], MrktClient.is_active(o))
```

## API (из веб-приложения cdn.tgmrkt.io)

- `POST /api/v1/auth` `{data: initData, photo, appId: null}` → `{token}`; токен идёт в `Authorization` без `Bearer`.
- `POST /api/v1/orders/create` `{collectionName, modelName, backdropName, symbolName, priceMinNanoTONs, priceMaxNanoTONs, quantity, isTransferable}`.
- `POST /api/v1/orders/cancel/<id>`.
- `POST /api/v1/orders/get-my-orders` `{фильтры подарков, ordering, lowToHigh, cursor, count}` → `{orders, cursor}`.
- `POST /api/v1/orders/top` `{collectionName, modelName, backdropName, symbolName}` → лучший ордер (`priceMaxNanoTONs`).
- `GET /api/v1/balance`, `GET /api/v1/configs`, `GET /api/v1/gifts/collections`, `POST /api/v1/gifts/models|backdrops|symbols` `{collections: [имя]}`.

Цены — в nanoTON (1 TON = 10⁹). Ошибка нехватки баланса приходит как `INSUFFICIENT_ORDER_CREATOR_BALANCE`. Создание ордера при сбое не повторяется автоматически, чтобы не поставить его дважды.
