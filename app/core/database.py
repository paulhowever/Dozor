from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncAttrs
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy import String, Float, Integer, Boolean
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

engine = create_async_engine(
    f"sqlite+aiosqlite:///{settings.DATA_DIR}/zenit.db",
    echo=False,
)
async_session = async_sessionmaker(engine, expire_on_commit=False)

async def init_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
