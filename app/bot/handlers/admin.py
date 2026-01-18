from aiogram import Router, F
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery
from aiogram.filters import Command
from app.core.config import settings
from app.services.digest import DigestService
from app.core.database import async_session, NewsItem, DigestHistory
from sqlalchemy import select, func
import time
from datetime import datetime, timedelta

router = Router()

def is_admin(user_id: int) -> bool:
    """Check if user is in admin list"""
    return user_id in settings.ADMIN_IDS

@router.message(Command("admin"))
async def cmd_admin(message: Message):
    if not is_admin(message.from_user.id):
        return

    digest_service = DigestService()
    
    async with async_session() as session:
        # Total stats
        total_news = await session.scalar(select(func.count(NewsItem.id)))
        total_digests = await session.scalar(select(func.count(DigestHistory.id)))
        last_digest_row = await session.scalar(select(DigestHistory).order_by(DigestHistory.dt_created.desc()).limit(1))
        
        # Pending items (not in digest)
        pending_all = await session.scalar(select(func.count(NewsItem.id)).where(NewsItem.in_digest == False))
        
        # Get pending items and filter Zenit-relevant
        pending_stmt = select(NewsItem).where(NewsItem.in_digest == False)
        pending_result = await session.execute(pending_stmt)
        pending_items = pending_result.scalars().all()
        pending_zenit = sum(1 for item in pending_items if digest_service.is_zenit_relevant(item.title))
        
        # News today
        today_start = datetime.now().replace(hour=0, minute=0, second=0).timestamp()
        news_today = await session.scalar(
            select(func.count(NewsItem.id)).where(NewsItem.dt_detect_utc > today_start)
        )
        
        # News by source
        sources_stmt = select(NewsItem.source, func.count(NewsItem.id)).group_by(NewsItem.source)
        sources_result = await session.execute(sources_stmt)
        sources_stats = dict(sources_result.fetchall())

    last_digest_time = "Никогда"
    if last_digest_row:
        last_digest_time = time.strftime("%d.%m.%Y %H:%M", time.localtime(last_digest_row.dt_created))

    # Night mode check
    night_status = "🌙 Ночной режим" if digest_service.is_night_mode() else "☀️ Дневной режим"

    # Format sources
    sources_text = ""
    emoji_map = {"Championat": "🏆", "SportExpress": "📰", "Sportsdaily": "📋", "Sovsport": "⚽", "X": "🐦"}
    for source, count in sources_stats.items():
        emoji = emoji_map.get(source, "🔹")
        sources_text += f"  {emoji} {source}: {count}\n"

    text = (
        f"🔧 <b>Панель администратора</b>\n\n"
        f"📊 <b>Статистика:</b>\n"
        f"• Всего новостей: {total_news}\n"
        f"• Новостей сегодня: {news_today}\n"
        f"• Дайджестов отправлено: {total_digests}\n"
        f"• Последний дайджест: {last_digest_time}\n\n"
        f"📬 <b>Ожидают отправки:</b>\n"
        f"• Всего в очереди: {pending_all}\n"
        f"• Релевантных Зениту: {pending_zenit}\n\n"
        f"📡 <b>Источники:</b>\n{sources_text}\n"
        f"⏰ <b>Режим:</b> {night_status}\n"
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📢 Отправить дайджест", callback_data="admin_force_digest")],
        [InlineKeyboardButton(text="🧹 Очистить нерелевантные", callback_data="admin_cleanup")],
        [InlineKeyboardButton(text="🔄 Обновить статистику", callback_data="admin_refresh")]
    ])

    await message.answer(text, reply_markup=kb)

@router.callback_query(F.data == "admin_refresh")
async def cb_refresh(callback: CallbackQuery):
    await callback.answer("Обновляю...")
    # Re-send the admin panel
    await cmd_admin(callback.message)

@router.callback_query(F.data == "admin_force_digest")
async def cb_force_digest(callback: CallbackQuery):
    await callback.answer("Генерирую дайджест...")
    
    async with async_session() as session:
        pending = await session.scalar(select(func.count(NewsItem.id)).where(NewsItem.in_digest == False))
    
    if pending == 0:
        await callback.message.answer("❌ Нет новых новостей для дайджеста.")
        return
        
    service = DigestService()
    await service.generate_digest(force=True)
    await callback.message.answer(f"✅ Дайджест отправлен!")

@router.callback_query(F.data == "admin_cleanup")
async def cb_cleanup(callback: CallbackQuery):
    await callback.answer("Очищаю...")
    service = DigestService()
    deleted = await service.cleanup_irrelevant_news()
    await callback.message.answer(f"🧹 Удалено {deleted} нерелевантных новостей")
