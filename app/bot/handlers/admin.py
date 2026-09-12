from aiogram import Router, F
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery
from aiogram.filters import Command
from app.core.config import settings
from app.core.constants import get_source_emoji
from app.services.digest import DigestService, DigestOutcome
from app.services import feedback, relevance
from app.services.scheduler import source_health
from app.core.database import async_session, NewsItem, DigestHistory
from sqlalchemy import select, func
import logging
import time
import pytz
from datetime import datetime

# Часовой пояс канала. Всё, что панель показывает человеку, считается в нём:
# на сервере часы хоста почти наверняка в UTC.
TZ = pytz.timezone(settings.TZ)

log = logging.getLogger("AdminPanel")

router = Router()

# Reusable keyboard for admin panel
ADMIN_KB = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text="📢 Отправить дайджест", callback_data="admin_force_digest")],
    [InlineKeyboardButton(text="🧹 Очистить нерелевантные", callback_data="admin_cleanup")],
    [InlineKeyboardButton(text="🔄 Обновить статистику", callback_data="admin_refresh")],
])


def is_admin(user_id: int) -> bool:
    """Check if user is in admin list."""
    return user_id in settings.ADMIN_IDS


async def deny_if_not_admin(callback: CallbackQuery) -> bool:
    """
    Guard for admin callbacks. Returns True if the press must be ignored.

    The admin panel keyboard travels with the message, so anyone who can see
    that message (e.g. every member of a group where /admin was used) can press
    its buttons. Callbacks must re-check the sender, not trust the keyboard.
    """
    if not callback.from_user or not is_admin(callback.from_user.id):
        await callback.answer("Недостаточно прав.", show_alert=True)
        return True
    return False


async def build_admin_panel() -> tuple[str, InlineKeyboardMarkup]:
    """Build admin panel text and keyboard (shared for /admin and refresh)."""
    digest_service = DigestService()
    async with async_session() as session:
        total_news = await session.scalar(select(func.count(NewsItem.id)))
        total_digests = await session.scalar(select(func.count(DigestHistory.id)))
        last_digest_row = await session.scalar(
            select(DigestHistory).order_by(DigestHistory.dt_created.desc()).limit(1)
        )
        # «В очереди» считаем по окну дайджеста. Раньше брались все строки с
        # in_digest = 0, и панель показывала 44 там, где в канал уходила одна:
        # хвосты старше окна не отправятся никогда, но в счётчике сидели.
        cutoff = time.time() - DigestService.WINDOW_HOURS * 3600
        in_window = select(NewsItem).where(
            NewsItem.in_digest == False,
            NewsItem.dt_detect_utc > cutoff,
        )
        pending_all = await session.scalar(
            select(func.count()).select_from(in_window.subquery())
        )
        stale = await session.scalar(
            select(func.count(NewsItem.id)).where(
                NewsItem.in_digest == False,
                NewsItem.dt_detect_utc <= cutoff,
            )
        )
        # Релевантность считается в Python, поэтому строки надо поднять — но
        # только те, что в окне, а не всю очередь.
        pending_items = (await session.execute(in_window)).scalars().all()
        pending_zenit = sum(1 for item in pending_items if relevance.is_zenit_relevant(item.title))
        # Сутки — по настроенному часовому поясу, а не по часам хоста. На
        # сервере хост почти наверняка в UTC, и «сегодня» уехало бы на три часа.
        today_start = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        news_today = await session.scalar(
            select(func.count(NewsItem.id)).where(NewsItem.dt_detect_utc > today_start)
        )
        sources_stmt = select(NewsItem.source, func.count(NewsItem.id)).group_by(NewsItem.source)
        sources_result = await session.execute(sources_stmt)
        sources_stats = dict(sources_result.fetchall())

    last_digest_time = "Никогда"
    if last_digest_row:
        last_digest_time = datetime.fromtimestamp(
            last_digest_row.dt_created, TZ).strftime("%d.%m.%Y %H:%M")
    night_status = "🌙 Ночной режим" if digest_service.is_night_mode() else "☀️ Дневной режим"
    sources_text = "".join(
        f"  {get_source_emoji(source)} {source}: {count}\n"
        for source, count in sources_stats.items()
    )

    # Молчащий источник по статистике неотличим от затишья в новостях —
    # показываем его отдельно, иначе поломку замечают спустя месяцы.
    marks = feedback.stats()
    silent = source_health()
    if silent:
        sources_text += "\n⚠️ <b>Молчат:</b>\n" + "".join(
            f"  {get_source_emoji(source)} {source}: {n} пустых опросов подряд\n"
            for source, n in sorted(silent.items(), key=lambda kv: -kv[1])
        )
    text = (
        f"🔧 <b>Панель администратора</b>\n\n"
        f"📊 <b>Статистика:</b>\n"
        f"• Всего новостей: {total_news}\n"
        f"• Новостей сегодня: {news_today}\n"
        f"• Дайджестов отправлено: {total_digests}\n"
        f"• Последний дайджест: {last_digest_time}\n\n"
        f"📬 <b>Ожидают отправки</b> (окно {DigestService.WINDOW_HOURS} ч):\n"
        f"• В очереди: {pending_all}\n"
        f"• Релевантных Зениту: {pending_zenit}\n"
        + (f"• Протухло вне окна: {stale} — не уйдут никогда\n" if stale else "")
        + "\n"
        f"📡 <b>Источники:</b>\n{sources_text}\n"
        f"⏰ <b>Режим:</b> {night_status}\n"
        f"🔔 <b>Порог алерта:</b> {settings.ALERT_MIN_LEVEL} "
        f"(4 строже, 1 мягче)\n"
        f"🏷 <b>Ваших оценок:</b> {marks['total']} "
        f"(важных {marks['important']})\n"
    )
    return text, ADMIN_KB


@router.message(Command("admin"))
async def cmd_admin(message: Message):
    if not message.from_user or not is_admin(message.from_user.id):
        return
    try:
        text, kb = await build_admin_panel()
    except Exception as e:
        log.error(f"Admin: building the panel failed: {type(e).__name__}: {e}")
        await message.answer(f"⚠️ Не удалось собрать панель: {type(e).__name__}. Подробности в логе.")
        return
    await message.answer(text, reply_markup=kb)


@router.callback_query(F.data == "admin_refresh")
async def cb_refresh(callback: CallbackQuery):
    if await deny_if_not_admin(callback):
        return
    await callback.answer("Обновляю...")
    msg = callback.message
    try:
        text, kb = await build_admin_panel()
    except Exception as e:
        log.error(f"Admin: refreshing the panel failed: {type(e).__name__}: {e}")
        if msg:
            await msg.answer(f"⚠️ Не удалось обновить: {type(e).__name__}. Подробности в логе.")
        return
    if msg:
        try:
            await msg.edit_text(text, reply_markup=kb)
        except Exception:
            await msg.answer(text, reply_markup=kb)

@router.callback_query(F.data == "admin_force_digest")
async def cb_force_digest(callback: CallbackQuery):
    if await deny_if_not_admin(callback):
        return
    await callback.answer("Генерирую дайджест...")

    # Считаем по тому же окну, что и сам дайджест. Раньше брались все строки с
    # in_digest = 0, включая хвосты старше окна: кнопка видела «32 ожидающих»,
    # рапортовала об успехе, а в канал не уходило ничего.
    cutoff = time.time() - DigestService.WINDOW_HOURS * 3600
    async with async_session() as session:
        pending = await session.scalar(
            select(func.count(NewsItem.id)).where(
                NewsItem.in_digest == False,
                NewsItem.dt_detect_utc > cutoff,
            )
        )

    msg = callback.message
    if not msg:
        return

    if pending == 0:
        await msg.answer("❌ Нет новых новостей для дайджеста.")
        return

    try:
        outcome = await DigestService().generate_digest(force=True)
    except Exception as e:
        log.error(f"Admin: forced digest failed: {type(e).__name__}: {e}")
        await msg.answer(f"⚠️ Дайджест упал: {type(e).__name__}. Подробности в логе.")
        return
    await msg.answer({
        DigestOutcome.SENT: "✅ Дайджест отправлен!",
        DigestOutcome.NOTHING: "❌ Нечего отправлять: всё уже в канале или нерелевантно.",
        DigestOutcome.FAILED: "⚠️ Не удалось отправить дайджест. Подробности в логе.",
        DigestOutcome.NIGHT: "🌙 Ночной режим.",
    }.get(outcome, f"⚠️ Неизвестный исход: {outcome}"))

@router.callback_query(F.data == "admin_cleanup")
async def cb_cleanup(callback: CallbackQuery):
    """
    Первое нажатие только спрашивает.

    Кнопка удаляет строки безвозвратно, а стояла в одном ряду с безобидным
    «Обновить статистику» — промах пальцем стоил бы базы. Сколько именно
    удалится, считаем заранее и показываем.
    """
    if await deny_if_not_admin(callback):
        return
    await callback.answer()

    msg = callback.message
    if not msg:
        return

    try:
        doomed = await DigestService().count_irrelevant_news()
    except Exception as e:
        log.error(f"Admin: counting irrelevant news failed: {type(e).__name__}: {e}")
        await msg.answer(f"⚠️ Не удалось посчитать: {type(e).__name__}. Подробности в логе.")
        return

    if not doomed:
        await msg.answer("✨ Нерелевантных новостей нет — чистить нечего.")
        return

    await msg.answer(
        f"🧹 Удалить <b>{doomed}</b> нерелевантных новостей? Это необратимо.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Да, удалить",
                                 callback_data=f"admin_cleanup_go:{doomed}"),
            InlineKeyboardButton(text="Отмена", callback_data="admin_cleanup_no"),
        ]]),
    )


@router.callback_query(F.data == "admin_cleanup_no")
async def cb_cleanup_cancel(callback: CallbackQuery):
    if await deny_if_not_admin(callback):
        return
    await callback.answer("Отменено")
    if callback.message:
        await callback.message.edit_text("Очистка отменена.")


@router.callback_query(F.data.startswith("admin_cleanup_go"))
async def cb_cleanup_confirmed(callback: CallbackQuery):
    if await deny_if_not_admin(callback):
        return
    await callback.answer("Очищаю...")

    msg = callback.message
    if not msg:
        return

    # Без этого сбой на середине оставлял админа с одним лишь «Очищаю…»:
    # часть страниц уже удалена, а сколько именно — не сказано нигде.
    try:
        deleted = await DigestService().cleanup_irrelevant_news()
    except Exception as e:
        log.error(f"Admin: cleanup interrupted: {type(e).__name__}: {e}")
        await msg.answer(
            f"⚠️ Очистка прервалась: {type(e).__name__}. Удалённое уже удалено, "
            f"остальное осталось. Подробности в логе."
        )
        return

    # Кнопка живёт вместе с сообщением: без снятия клавиатуры её можно нажать
    # и через час, уже по другим данным. Снимаем сразу после срабатывания.
    try:
        await msg.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    # Между вопросом и нажатием парсеры могли добавить новых нерелевантных.
    # Молча удалить больше, чем обещано, — то же самое враньё оператору, от
    # которого этот патч и избавлялся.
    _, _, promised = (callback.data or "").partition(":")
    note = ""
    if promised.isdigit() and int(promised) != deleted:
        note = f" (обещали {promised} — за это время база изменилась)"
    await msg.answer(f"🧹 Удалено {deleted} нерелевантных новостей{note}")
