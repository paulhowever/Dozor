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
    },
}


async def _add_missing_columns(conn):
    for table, columns in _ADDED_COLUMNS.items():
        existing = {row[1] for row in await conn.execute(text(f"PRAGMA table_info({table})"))}
        if not existing:
            # PRAGMA на несуществующей таблице возвращает пусто. Достраивать
            # в ней нечего — её создаст create_all по метаданным.
            continue
        for name, ddl in columns.items():
            if name not in existing:
                await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))


async def init_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await _add_missing_columns(conn)
