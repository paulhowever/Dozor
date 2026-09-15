from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncAttrs
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy import String, Float, Integer, Boolean, text
from pathlib import Path
import time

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
)
async_session = async_sessionmaker(engine, expire_on_commit=False)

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
        for name, ddl in columns.items():
            if name not in existing:
                await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))

    for index, (table, column) in _ADDED_INDEXES.items():
        await conn.execute(
            text(f"CREATE INDEX IF NOT EXISTS {index} ON {table} ({column})"))


async def init_db():
    async with engine.begin() as conn:
        # Шесть парсеров опрашивают источники раз в минуту и коммитят в одну
        # базу, а рядом идут повтор алертов, списание протухшего и дайджест. В
        # журнальном режиме по умолчанию писатель блокирует читателей, и
        # таймаут aiosqlite — пять секунд: на медленном диске это
        # «database is locked» посреди работы. WAL разводит читателей с
        # писателем, busy_timeout даёт им дождаться вместо падения.
        await conn.execute(text("PRAGMA journal_mode=WAL"))
        await conn.execute(text("PRAGMA busy_timeout=5000"))
        await conn.run_sync(Base.metadata.create_all)
        await _add_missing_columns(conn)
