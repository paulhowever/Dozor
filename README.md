# Zenit Watcher

Telegram-бот, который следит за новостями о ФК «Зенит»: собирает их из
нескольких источников, отсеивает нерелевантное, шлёт мгновенные алерты по
важному и периодические дайджесты в канал.

## Как это работает

```
парсеры  →  релевантность  →  SQLite  →  дайджест каждые N минут  →  канал
(7 шт.)     (ключевики,       (дедуп       + мгновенный алерт
             блоклист)         по URL)       для важного
```

1. **Парсеры** опрашивают источники по расписанию: Championat, SportExpress,
   Sports.ru и Sport24 (RSS, с настоящими датами публикации), Sportsdaily и
   Sovsport (HTML), X/Twitter (API, опционально). Все RSS-источники — тонкие
   наследники `RssParser`: отличаются только адресом фида и фильтром раздела.
2. **Релевантность** (`app/services/relevance.py`) решает две отдельные вещи:
   *относится ли новость к Зениту* (ключевики + блоклист) и *насколько она
   важна* (0–4). Порог алерта — 3.
3. **Дедупликация** — по нормализованному URL (без utm-меток, якорей и слеша
   на конце), поле `url` уникально в БД.
4. **Дайджест** собирается раз в `DIGEST_WINDOW_MINUTES`, ночью (01:00–08:00)
   не отправляется — накопленное уходит утренним дайджестом в
   `MORNING_DIGEST_HOUR`.

## Требования

- Python 3.11+
- Telegram-бот и канал, куда он может писать

## Запуск локально

```bash
./start.sh
```

Скрипт сам создаёт окружение, доставляет зависимости (только если
`requirements.txt` менялся) и проверяет `.env` — при первом запуске создаст его
из примера и скажет, что заполнить. Остановка — `Ctrl+C`, бот гасит планировщик
и закрывает соединения сам.

Если хочется вручную:

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # заполнить BOT_TOKEN и TELEGRAM_CHANNEL
python -m app.main
```

Минимальный `.env`:

```
BOT_TOKEN=<токен от @BotFather>
TELEGRAM_CHANNEL=@your_channel
ADMIN_IDS=123456789
```

`.env` в git не хранится. Без `ADMIN_IDS` команда `/admin` работать не будет —
бот предупредит об этом в логе при старте.

## Запуск в Docker

```bash
docker build -t zenit-watcher .
docker run --env-file .env -v "$PWD/data:/app/data" zenit-watcher
```

Том на `/app/data` обязателен — там лежит SQLite-база `zenit.db`.
Если задана переменная `PORT`, поднимается health-check сервер на `/` и
`/health`; без неё бот работает без HTTP-сервера.

## Тесты

```bash
pip install -e ".[dev]"
pytest
```

Покрыты нормализация URL, релевантность и морфология, разбор карточек
Sportsdaily, общий RSS-парсер, дедупликация между источниками, слежение за
молчащими источниками и прослойка важности.

На пуше в `main` и в пул-реквестах то же самое гоняет GitHub Actions
([`.github/workflows/tests.yml`](.github/workflows/tests.yml)): тесты,
`pyflakes` и проверка, что приложение импортируется. Секреты не нужны — тесты
не ходят в сеть и работают на заглушках.

## Структура

```
app/
  main.py              точка входа: логи, БД, роутеры, планировщик, polling
  core/
    config.py          настройки через pydantic-settings (.env)
    database.py        модели NewsItem / DigestHistory, async-движок
    constants.py       эмодзи источников
    utils.py           normalize_url
    server.py          health-check на aiohttp
    loader.py          bot и dispatcher
  services/
    relevance.py       релевантность и скоринг важности — ядро логики
    digest.py          сборка и отправка дайджеста
    alerts.py          мгновенные алерты
    scheduler.py       APScheduler: парсеры, дайджест, утренний крон
    parser/            BaseParser, RssParser + 7 источников
  bot/handlers/        /start и /admin
data/                  ключевики, блоклист, БД
tests/                 pytest
```

## Корпус и замеры

Бот пишет каждый увиденный заголовок — и принятый, и отклонённый — в
`data/corpus/auto-<дата>.jsonl`. Отклонённые нужны обязательно: без них в
выборке нет пропусков фильтра, и recall посчитать нечем, а по базе бота этого
не увидеть — туда попадает только прошедшее фильтр.

```
data/corpus/auto-2026-09-10.jsonl      сырьё, в git не хранится
data/corpus/labeled-2026-09-09.jsonl   размеченное, версионируется
```

Как замерить качество:

1. проставить в сыром файле `relevant` и `important` (true / false);
2. переименовать в `labeled-<дата>.jsonl`;
3. `.venv/bin/python scripts/evaluate.py data/corpus/labeled-*.jsonl`

Текущие цифры и разбор ошибок — в [`docs/BASELINE.md`](docs/BASELINE.md).
Отключается флагом `ENABLE_CORPUS_RECORDING=false`.

## Настройка фильтрации

| Файл | Что содержит |
|---|---|
| `data/markers_extra.txt` | маркеры принадлежности: клуб, стадион, тренеры, хэштеги |
| `data/players_men.txt`, `players_women.txt` | фамилии игроков |
| `data/importance_extra.txt` | слова, делающие новость **важной** (события) |
| `data/blocklist.txt` | стоп-слова: другие виды спорта и т.п. |

⚠️ Не смешивайте маркеры принадлежности со словами важности: если «зенит»
попадёт в `importance_extra.txt`, важной станет каждая новость и мгновенные
алерты потеряют смысл.

Сравнение идёт по подстроке без учёта регистра, поэтому склонения нужно
добавлять отдельными строками («хоккей» не покрывает «хоккею»).

## Как добавить источник

1. Если у источника есть RSS — наследник `RssParser` с `FEED_URLS` (и, если
   фид общий по сайту, `SECTION`); это буквально десяток строк. Иначе —
   наследник `BaseParser` с методом `poll()`, возвращающим
   `list[(link, title, dt_utc)]`.
2. Зарегистрировать в `app/services/scheduler.py` с флагом `ENABLE_*` и
   интервалом в `app/core/config.py`.
3. Добавить эмодзи в `SOURCE_EMOJI_MAP` (`app/core/constants.py`).

Фильтрация, дедупликация и алерты уже в `BaseParser.save_items()` — их
переопределять не нужно.

## Переменные окружения

Полный список с комментариями — в [`.env.example`](.env.example).
Обязательны только `BOT_TOKEN` и `TELEGRAM_CHANNEL`.
