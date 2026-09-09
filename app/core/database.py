from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncAttrs
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy import String, Float, Integer, Boolean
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

async def init_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
