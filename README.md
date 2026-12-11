# mrkt_orders — ордера на покупку подарков в @mrkt

Программа ставит, перебивает и отменяет ордера на покупку подарков в @mrkt (tgmrkt.io) с твоего Telegram-аккаунта.

Ордер на покупку — заявка «куплю N подарков коллекции (модель / фон / символ) по цене X TON». Пока ордер активен, `N × X` TON заблокированы на балансе @mrkt. Продавцы сами закрывают ордер своими подарками.

## Быстрый старт с нуля

Что понадобится:
- компьютер на Windows 10/11, macOS или Linux;
- Telegram-аккаунт, на балансе @mrkt которого лежат TON. Пополнить баланс можно в самом мини-приложении @mrkt.

### 1. Скачай программу

На странице репозитория нажми зелёную кнопку **Code** → **Download ZIP**. Распакуй архив в любую папку, например `C:\mrkt-orders`.

Если стоит git: `git clone https://github.com/MaVRodIch1/mrkt-orders.git`.

### 2. Запусти

- **Windows:** дважды кликни `start.bat`.
- **macOS / Linux:** в терминале, в папке программы: `./start.sh`.

При первом запуске скрипт всё подготовит сам: найдёт Python (на Windows, если его нет, предложит поставить через winget), создаст окружение `.venv` и установит зависимости. Это занимает минуту, дальше запуск мгновенный.

Если на Windows Python не поставился автоматически: скачай его с https://www.python.org/downloads/ и при установке **обязательно** отметь галочку «Add python.exe to PATH». Потом снова запусти `start.bat`.

### 3. Пройди настройку (один раз)

Программа сама спросит всё по шагам:

1. **API_ID и API_HASH** — бесплатные ключи Telegram:
   1. открой https://my.telegram.org и войди по номеру (код придёт в Telegram);
   2. зайди в **API development tools**;
   3. впиши любые App title и Short name (например `mrktorders`), Platform — Desktop, нажми **Create application**;
   4. скопируй в программу **App api_id** (число) и **App api_hash** (32 символа).
2. **Прокси** — можно пропустить (Enter). Нужен, только если Telegram или @mrkt у тебя не открываются напрямую.
3. **Вход в Telegram** — номер телефона, затем код из Telegram и облачный пароль (если включён). Вход создаёт файл сессии в папке `sessions/`.

Всё сохраняется в файл `.env`. Он и папка `sessions/` — это доступ к твоему аккаунту: никому их не отправляй.

### 4. Работай через меню

```
 1. Баланс
 2. Мои ордера
 3. Поставить ордер (пошагово)
 4. Поставить ордера из orders.json
 5. Отменить ордера
 6. Узнать лучший ордер (цену топа)
 7. Коллекции: поиск, модели, фоны, символы
 8. Настройки: аккаунт, прокси, API-ключи
 0. Выход
```

**Поставить ордер (пункт 3):**
1. Напиши часть названия коллекции (например `pepe`) и выбери её номер.
2. Модель, фон и символ можно задать так же или пропустить через Enter («любой»).
3. Программа покажет текущий лучший ордер.
4. Выбери способ цены: фиксированная цена или «перебить топ на шаг, но не дороже потолка».
5. Укажи количество.
6. Перед отправкой видно, сколько TON заблокируется; ордер уходит только после ответа `yes`.

Готовый ордер можно сохранить в `orders.json`. Потом пункт 4 поставит весь список разом и пропустит те ордера, где лучший ордер уже твой.

Сменить аккаунт или прокси — пункт 8 (или `start.bat setup` / `./start.sh setup`).

### Частые проблемы

| Что видишь | Что делать |
|---|---|
| `Python не найден` | Поставь Python 3.10+ (см. шаг 2) и запусти снова |
| `PhoneNumberInvalid` | Номер в международном формате: `+79991234567` |
| `ApiIdInvalid` | Неверные API_ID/API_HASH — пункт 8, ввести заново |
| `сессия ... не авторизована` | Сессию закрыли в Telegram («Устройства») — пункт 8 → войти заново |
| `на балансе не хватает TON` | Пополни баланс в @mrkt: заблокируется цена × количество |
| Таймауты, `ProxyError` | Проверь интернет или прокси (пункт 8) |

Одну и ту же сессию нельзя одновременно держать открытой в двух программах. Для другого софта лучше заведи отдельную сессию.

## Команды (для продвинутых)

Всё из меню доступно и командами — удобно для скриптов и планировщика. Запуск из папки программы через окружение (`.venv\Scripts\python` на Windows, `.venv/bin/python` на Linux/macOS) или через `start.bat <команда>` / `./start.sh <команда>`.

Настройки берутся из `.env`, их можно переопределить флагами:

| Флаг | Переменная | Что это |
|---|---|---|
| `--session` | `MRKT_SESSION` | путь к `.session` аккаунта |
| `--api-id` | `API_ID` | API ID приложения Telegram |
| `--api-hash` | `API_HASH` | API hash |
| `--proxy` | `MRKT_PROXY` | прокси для Telegram и @mrkt: `socks5://user:pass@host:port`, `http://host:port` или `host:port:user:pass` |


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
