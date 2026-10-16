import time
from pathlib import Path

from sqlalchemy import Boolean, Float, Integer, String, UniqueConstraint, text
from sqlalchemy.ext.asyncio import AsyncAttrs, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.core.config import settings


class Base(AsyncAttrs, DeclarativeBase):
    pass


class NewsItem(Base):
    __tablename__ = "news_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    url: Mapped[str] = mapped_column(String, unique=True, index=True)
    source: Mapped[str] = mapped_column(String)
    title: Mapped[str] = mapped_column(String)
    dt_pub_utc: Mapped[float] = mapped_column(Float, index=True)
    dt_detect_utc: Mapped[float] = mapped_column(Float, default=time.time)
    is_strict: Mapped[bool] = mapped_column(Boolean, default=False)

    # Долг по мгновенному алерту: True значит «отправить обязаны, но ещё не
    # отправили». Ставится только там, где алерт действительно собираются
    # слать, и снимается ровно после успешной отправки.
    #
    # Отдельно от is_strict намеренно. is_strict говорит «новость важная» и
    # остаётся True навсегда, в том числе при холодном старте и при выключенных
    # ENABLE_INSTANT_ALERTS, когда слать ничего не надо. Считать по нему долг
    # означало бы при включении рубильника вывалить в канал всю историю.
    alert_pending: Mapped[bool] = mapped_column(Boolean, default=False, index=True)

    # Имя автора, если источник его отдал. Пустая строка, если нет — половина
    # наших лент автора не публикует вовсе.
    #
    # Хранится ради указания при цитировании: это обязательное условие ст. 1274
    # ГК и лицензии CC BY, под которой отдаёт тексты Sovsport. Ссылку бот ставил
    # с самого начала; не хватало ровно этого поля.
    author: Mapped[str] = mapped_column(String, default="")

    # Уровень важности 0..4 на момент сохранения. Отдельно от is_strict:
    # is_strict отвечает на «слать ли алерт» и зависит от порога ALERT_MIN_LEVEL,
    # а уровень — сама оценка, и по нему различаются тарифы подписки
    # («только срочное» = 4, «важное» >= 3, «всё» без фильтра).
    #
    # Хранится, а не считается на лету, именно ради тарифа: фильтровать выборку
    # запросом по колонке можно, а по функции от заголовка — нет.
    importance_level: Mapped[int] = mapped_column(Integer, default=0, index=True)

    # For digest tracking
    in_digest: Mapped[bool] = mapped_column(Boolean, default=False)


class RivalNews(Base):
    """
    Кадровый факт у соперника по РПЛ — для блока «У соперников» в дайджесте (P-44).

    Отдельная таблица, а не флаг на NewsItem. В news_items лежат новости о
    «Зените», и всё, что их читает, — счётчики «Найдено о Зените», слепая
    разметка, подписки, чистка нерелевантного, повтор алертов — увидело бы
    чужие новости и начало бы врать. Здесь же нет ни важности, ни долга по
    алерту: соперники идут только в дайджест.
    """

    __tablename__ = "rival_news"

    id: Mapped[int] = mapped_column(primary_key=True)
    url: Mapped[str] = mapped_column(String, unique=True, index=True)
    source: Mapped[str] = mapped_column(String)
    title: Mapped[str] = mapped_column(String)
    dt_pub_utc: Mapped[float] = mapped_column(Float)
    dt_detect_utc: Mapped[float] = mapped_column(Float, default=time.time, index=True)
    # Ушло в выпуск — или списано: вышло из окна, так и не попав ни в один.
    in_digest: Mapped[bool] = mapped_column(Boolean, default=False, index=True)


class DigestHistory(Base):
    __tablename__ = "digest_history"

    id: Mapped[int] = mapped_column(primary_key=True)
    dt_created: Mapped[float] = mapped_column(Float, default=time.time)
    items_count: Mapped[int] = mapped_column(Integer)


# SQLite needs the directory to exist. On a fresh deploy (or an empty mounted
# volume) data/ may be missing and the engine would fail with "unable to open
# database file" only at the first query.
DB_PATH = Path(settings.DATA_DIR) / "zenit.db"
DB_PATH.parent.mkdir(parents=True, exist_ok=True)

engine = create_async_engine(
    f"sqlite+aiosqlite:///{DB_PATH.as_posix()}",
    echo=False,
    # Сколько ждать занятую базу, прежде чем сдаться с «database is locked».
    # Задано ЯВНО и здесь, а не PRAGMA в init_db: busy_timeout живёт на
    # соединении, пул у нас NullPool, и каждая сессия берёт новое — PRAGMA из
    # init_db до них не доходит вовсе.
    #
    # Замер 7 октября 2026: свежая сессия и так показывала 5000, но не из-за
    # PRAGMA, а потому что это умолчание sqlite3.connect. То есть защита
    # держалась на чужом умолчании, а комментарий приписывал её нам.
    connect_args={"timeout": 5.0},
)
async_session = async_sessionmaker(engine, expire_on_commit=False)


class Subscriber(Base):
    """
    Кто получает персональную ленту в личке.

    Отдельно от ADMIN_IDS намеренно: админ — это право управлять ботом, а
    подписчик — оплаченный доступ к ленте. Пересекаться они могут, но это
    разные вопросы, и смешать их значило бы раздавать доступ правами.
    """

    __tablename__ = "subscribers"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, unique=True, index=True)

    # Тариф — это МИНИМАЛЬНЫЙ уровень важности, а не запись в справочнике.
    # «Только срочное» = 4, «важное» = 3, «всё» = 0. Одно число вместо
    # перечисления и таблицы соответствий: предикат доставки становится
    # сравнением, и добавить тариф можно, не трогая код.
    min_level: Mapped[int] = mapped_column(Integer, default=0)

    # До какого момента оплачено, в epoch. Ноль значит «не платил ни разу».
    paid_until: Mapped[float] = mapped_column(Float, default=0.0, index=True)

    # Момент подписки — граница доставки. Без неё подписавшийся сегодня получил
    # бы либо весь архив разом, либо ничего: «не доставлено» у новой строки
    # выглядит одинаково и для вчерашней новости, и для минутной.
    created_at: Mapped[float] = mapped_column(Float, default=time.time)

    # Заблокировал бота. Это НЕ неоплата: платящий подписчик, нажавший «Стоп»,
    # остаётся платящим — слать перестаём, подписку не снимаем, денег не
    # возвращаем. Смешать эти два события значит наказать того, кто заплатил.
    blocked: Mapped[bool] = mapped_column(Boolean, default=False)

    # Сказали ли ему, что подписка кончилась. Одноразовость в пределах периода,
    # а не навсегда: при продлении флаг снимается, иначе о следующем истечении
    # мы промолчим. Без него оплаченный продукт просто перестаёт работать в
    # тишине, и подписчик решает, что бот сломался.
    expiry_notified: Mapped[bool] = mapped_column(Boolean, default=False)

    # Чем платил: stars или внешний провайдер. На доступ не влияет — оба
    # контура пишут в одно paid_until, — но нужно для разбора платежей.
    source: Mapped[str] = mapped_column(String, default="")


class Delivery(Base):
    """
    Что и кому уже ушло в личку.

    Отдельная сущность, а не флаг на новости, и это принципиально. `in_digest`
    несёт сразу три смысла — «отправлено», «нерелевантно по словарю», «протухло
    вне окна», — и при нескольких адресатах первый становится свойством ПАРЫ, а
    два других остаются свойствами новости. Слить их в одну колонку нельзя: вышло
    бы либо по строке «нерелевантно» на каждого подписчика, либо повторная
    рассылка протухшего каждому новому.

    Уникальность пары — последняя защита от дубля: даже если джоба ошибётся в
    отборе, база не даст отправить дважды.
    """

    __tablename__ = "deliveries"
    __table_args__ = (UniqueConstraint("news_id", "subscriber_id", name="uq_delivery"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    news_id: Mapped[int] = mapped_column(Integer, index=True)
    subscriber_id: Mapped[int] = mapped_column(Integer, index=True)

    # sending   — попытка отмечена, исход неизвестен;
    # sent      — дошло;
    # failed    — не дошло, причина в error, попытку надо повторить;
    # duplicate — то же событие уже дошло другим сообщением; в error записано,
    #             дублем какой новости она признана. Отдельно от failed
    #             намеренно: провал повторяют, дубль повторять нечего.
    #
    # Состояние «попытка отмечена» существует не для красоты. Без него решение
    # о повторе принимается по ОТСУТСТВИЮ записи об успехе, и падение между
    # «ушло» и «записали» даёт повтор на каждом следующем прогоне — ровно та
    # авария, что дала сорок две карточки дня подряд.
    state: Mapped[str] = mapped_column(String, default="sending", index=True)

    # Сколько раз пытались. Без счётчика повтор упавшей доставки превращается
    # в вечный долбёж: адресат, у которого отправка падает всегда, получал бы
    # попытку каждые две минуты до конца окна.
    attempts: Mapped[int] = mapped_column(Integer, default=0)

    created_at: Mapped[float] = mapped_column(Float, default=time.time)
    sent_at: Mapped[float] = mapped_column(Float, default=0.0)
    error: Mapped[str] = mapped_column(String, default="")


class Payment(Base):
    """
    Журнал платежей. Отдельно от подписки, и не ради красоты.

    Во-первых, `charge_id` с уникальным ограничением — это защита от двойного
    начисления на уровне БАЗЫ, а не только кода. Telegram вправе повторить
    доставку апдейта; без такой защиты повтор дарит подписчику лишний месяц, а
    при внешнем провайдере — наоборот, скрывает недоплату.

    Во-вторых, это след. Деньги отличаются от новостей тем, что при споре надо
    предъявить, кто, когда и сколько заплатил. По одному полю `paid_until`
    этого не восстановить.
    """

    __tablename__ = "payments"
    __table_args__ = (UniqueConstraint("charge_id", name="uq_payment_charge"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)

    # Идентификатор платежа у провайдера. Для звёзд это
    # telegram_payment_charge_id, для внешнего — его номер операции. Именно по
    # нему и только по нему решается, начислять или нет.
    charge_id: Mapped[str] = mapped_column(String, index=True)

    source: Mapped[str] = mapped_column(String, default="")
    stars: Mapped[int] = mapped_column(Integer, default=0)
    days: Mapped[int] = mapped_column(Integer, default=0)
    paid_at: Mapped[float] = mapped_column(Float, default=time.time)

    # Возвращён ли платёж. Отдельным полем, а не удалением строки: журнал
    # платежей — это след, и возврат из него не должен стирать сам факт оплаты.
    # Оно же делает возврат идемпотентным: повтор события ничего не отберёт.
    refunded_at: Mapped[float] = mapped_column(Float, default=0.0)


# Столбцы, добавленные после первого релиза. create_all() их не доносит: она
# создаёт недостающие ТАБЛИЦЫ, а существующую не трогает вовсе. На живой базе
# новый столбец так и не появился бы, и первый же запрос упал бы с
# OperationalError — причём не при старте, а посреди работы.
#
# Значение по умолчанию для уже лежащих строк выбрано «долга нет»: всё, что
# записано до миграции, либо давно отправлено, либо безнадёжно просрочено.
# Обратное решение вывалило бы в канал всю историю важных новостей разом.
_ADDED_COLUMNS = {
    "news_items": {
        "alert_pending": "BOOLEAN NOT NULL DEFAULT 0",
        # Уже лежащим строкам ставим 0, а не пересчитываем их уровень. Дороже
        # backfill тут не окупается: окно доставки двенадцать часов, и до
        # новостей, записанных до миграции, ни один тариф не дотянется.
        "importance_level": "INTEGER NOT NULL DEFAULT 0",
        "author": "VARCHAR NOT NULL DEFAULT ''",
    },
    # Таблицы подписки. Их create_all создаёт целиком, если их ещё нет, — но
    # ровно один раз. Дальше каждый новый столбец обязан появиться ЗДЕСЬ, иначе
    # на базе, где таблица уже есть с прошлого выката, он не заведётся, и
    # первый же запрос упадёт на «no such column» посреди работы.
    #
    # Поймано вживую: expiry_notified уронил тестового бота именно так.
    "subscribers": {
        "expiry_notified": "BOOLEAN NOT NULL DEFAULT 0",
    },
    "deliveries": {
        "attempts": "INTEGER NOT NULL DEFAULT 0",
    },
    "payments": {
        "refunded_at": "FLOAT NOT NULL DEFAULT 0",
    },
}

# Индексы для этих столбцов. ALTER TABLE ADD COLUMN индекс не создаёт, а
# create_all существующую таблицу не трогает вовсе — объявленный в модели
# index=True на живой базе так и остался бы обещанием. Джоба повтора ходит
# ровно по alert_pending, и без индекса это полный скан.
_ADDED_INDEXES = {
    "ix_news_items_alert_pending": ("news_items", "alert_pending"),
    # Почти все запросы бота фильтруют по времени обнаружения: очередь
    # дайджеста, списание протухшего, счётчики панели, итоги дня, история для
    # IDF. Без индекса это полный скан — проверено EXPLAIN QUERY PLAN: три из
    # пяти самых частых запросов сканировали таблицу целиком.
    "ix_news_items_dt_detect_utc": ("news_items", "dt_detect_utc"),
    # Составной под самый частый предикат «ждёт отправки в окне».
    "ix_news_items_queue": ("news_items", "in_digest, dt_detect_utc"),
    # Тариф подписки — предикат по уровню, и ходить по нему будет джоба
    # доставки на каждого подписчика. Объявленный в модели index=True на живой
    # базе остался бы обещанием: create_all существующую таблицу не трогает.
    "ix_news_items_importance_level": ("news_items", "importance_level"),
}


async def _add_missing_columns(conn):
    for table, columns in _ADDED_COLUMNS.items():
        existing = {row[1] for row in await conn.execute(text(f"PRAGMA table_info({table})"))}
        if not existing:
            # Таблицы нет вовсе — значит её создаст create_all, сразу со всеми
            # столбцами. PRAGMA на несуществующую таблицу возвращает пусто, и
            # без этой проверки мы пытались бы добавить в неё колонку и падали
            # на «no such table».
            continue
        for name, ddl in columns.items():
            if name not in existing:
                await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))

    for index, (table, column) in _ADDED_INDEXES.items():
        await conn.execute(text(f"CREATE INDEX IF NOT EXISTS {index} ON {table} ({column})"))


async def init_db():
    async with engine.begin() as conn:
        # Шесть парсеров опрашивают источники раз в минуту и коммитят в одну
        # базу, а рядом идут повтор алертов, списание протухшего и дайджест. В
        # журнальном режиме по умолчанию писатель блокирует читателей: на
        # медленном диске это «database is locked» посреди работы. WAL разводит
        # читателей с писателем.
        #
        # journal_mode остаётся ЗДЕСЬ намеренно: это свойство файла базы, оно
        # записывается один раз и действует для всех соединений. А вот
        # busy_timeout — свойство СОЕДИНЕНИЯ, и отсюда он не доходил никуда,
        # кроме этого одного; он задан в connect_args движка.
        await conn.execute(text("PRAGMA journal_mode=WAL"))
        await conn.run_sync(Base.metadata.create_all)
        await _add_missing_columns(conn)
