import logging
import time
from datetime import datetime

import pytz
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import func, select

from app.core import profile
from app.core.config import settings
from app.core.constants import SOURCE_SWITCHES, get_source_emoji
from app.core.database import DigestHistory, NewsItem, async_session
from app.core.utils import human_ago
from app.services import daily_review, feedback, maintenance, relevance, survey
from app.services.digest import DigestOutcome, DigestService, stale_outside_window
from app.services.importance import MIN_EXAMPLES, MIN_POSITIVES
from app.services.scheduler import scheduler, sick_sources

# Часовой пояс канала. Всё, что панель показывает человеку, считается в нём:
# на сервере часы хоста почти наверняка в UTC.
TZ = pytz.timezone(settings.TZ)

log = logging.getLogger("AdminPanel")

router = Router()

# Reusable keyboard for admin panel
ADMIN_KB = InlineKeyboardMarkup(
    inline_keyboard=[
        [InlineKeyboardButton(text="📢 Отправить дайджест", callback_data="admin_force_digest")],
        [InlineKeyboardButton(text="🧹 Очистить нерелевантные", callback_data="admin_cleanup")],
        [InlineKeyboardButton(text="🔄 Обновить статистику", callback_data="admin_refresh")],
        # Разметка вслепую (P-39): кнопку ловит label.cb_label по префиксу lbl:.
        [InlineKeyboardButton(text="🎯 Разметка вслепую", callback_data="lbl:go")],
    ]
)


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
    """
    Собрать панель.

    Правило отбора строк: показываем только то, на основании чего владелец
    может что-то решить. Пожизненные счётчики («всего новостей», «дайджестов
    отправлено») его не меняли ни разу — они монотонно растут и одинаково
    выглядят при здоровой работе и при поломке. Их здесь больше нет.
    """
    now = time.time()
    # Числа за сутки — у вечерней карточки, а не свои. Считали порознь: своё
    # «алерт ушёл», своё начало суток, и панель брала строго «после полуночи»,
    # а карточка «с полуночи» — новость в 00:00:00 была в одной и не было в
    # другой. Сутки там же по настроенному поясу, а не по часам хоста.
    _, today_start, today_end = daily_review.day_bounds(now)
    day = await daily_review.counters(today_start, today_end)

    async with async_session() as session:
        last_digest_row = await session.scalar(
            select(DigestHistory).order_by(DigestHistory.dt_created.desc()).limit(1)
        )

        # Очередь спрашиваем у самого дайджеста, а не повторяем его условие за
        # ним. Раньше здесь стояла копия предиката, и панель показывала 44 там,
        # где в канал уходила одна новость.
        pending_items = await DigestService()._pending_items(session)
        stale = await session.scalar(select(func.count(NewsItem.id)).where(*stale_outside_window()))

        fresh = await session.execute(
            select(NewsItem.source, func.max(NewsItem.dt_detect_utc)).group_by(NewsItem.source)
        )
        last_seen = dict(fresh.fetchall())

    pending_all = len(pending_items)
    # Раньше рядом печаталось «Релевантных Зениту», и почти всегда это была
    # копия строки выше: в базу и так попадает только прошедшее фильтр. Разница
    # появляется ровно тогда, когда между вставкой и показом правили словари, —
    # вот её и показываем, и только когда она есть.
    dropped_by_rules = sum(1 for item in pending_items if not relevance.is_relevant(item.title))

    marks_today = {"total": day["labeled"], "important": day["labeled_important"]}
    marks = feedback.stats()
    # Журнал разметки бросает на нечитаемом файле — так задумано для выдачи и
    # записи. Панели это стоит одной строки, а не здоровья источников и кнопок.
    try:
        blind = survey.stats()
    except Exception as e:
        logging.error(f"Survey journal unreadable: {type(e).__name__}: {e}", exc_info=True)
        blind = None
    day_scores = daily_review.stats()

    lines = [
        "🔧 <b>Панель администратора</b>",
        "",
        "📊 <b>Сегодня</b>",
        f"• Найдено {profile.text('about')}: {day['found']}",
        f"• 🔥 Ушло срочными: {day['alerts']}",
        f"• 📰 В дайджестах: {day['digested']}",
    ]
    if marks_today["total"]:
        junk = marks_today["total"] - marks_today["important"]
        lines.append(f"• 🏷 Оценено вами: {marks_today['total']}, из них неважными {junk}")

    lines += [
        "",
        f"📬 <b>Очередь</b> (окно {DigestService.WINDOW_HOURS} ч)",
        f"• Ждут отправки: {pending_all}",
    ]
    if stale:
        lines.append(f"• Протухло вне окна: {stale} — не уйдут никогда")
    if dropped_by_rules:
        lines.append(f"• По текущему словарю выпало: {dropped_by_rules} — есть что чистить")

    lines += ["", "📡 <b>Источники</b> — когда была последняя новость"]
    lines += _source_lines(last_seen, now)

    lines += ["", _digest_line(last_digest_row, now), _next_digest_line(), _night_line()]
    lines += ["", _alerts_line(), *_labels_lines(blind, marks), _day_score_line(day_scores)]
    return "\n".join(line for line in lines if line is not None), ADMIN_KB


def _source_lines(last_seen: dict, now: float) -> list[str]:
    """
    Возраст последней новости вместо пожизненного счётчика.

    «SportsRu: 431» выглядит одинаково и когда источник качает новости, и когда
    он умер неделю назад. Возраст переживает перезапуск бота, в отличие от
    счётчика пустых опросов в памяти процесса, и прямо разблокирует решение
    «идти смотреть, что сломалось».
    """
    sick = sick_sources()
    out = []
    for source, switch in SOURCE_SWITCHES:
        emoji = get_source_emoji(source)
        if not getattr(settings, switch, False):
            out.append(f"  {emoji} {source}: выключен")
            continue
        seen = last_seen.get(source)
        if seen is None:
            out.append(f"  {emoji} {source}: ни одной новости ⚠️")
            continue
        age = now - seen
        # Ответ тот же, что у report_sources: пустые опросы от порога, при
        # котором ругается лог (раньше панель кричала с первого, и
        # предупреждение от сетевой икоты через неделю перестали бы читать),
        # либо тревога о тишине, уже ушедшая владельцу в личку.
        alarm = " ⚠️" if source in sick else ""
        out.append(f"  {emoji} {source}: {human_ago(age)}{alarm}")
    return out


def _digest_line(row, now: float) -> str:
    if not row:
        return "⏱ Последний дайджест: <b>никогда</b>"
    when = datetime.fromtimestamp(row.dt_created, TZ).strftime("%H:%M")
    return f"⏱ Последний дайджест: {when} ({human_ago(now - row.dt_created)})"


def _next_digest_line() -> str | None:
    """Следующий запуск берём у самого планировщика, а не считаем в уме."""
    try:
        job = scheduler.get_job("digest")
        if job and job.next_run_time:
            return f"⏭ Следующий: {job.next_run_time.astimezone(TZ):%H:%M}"
    except Exception as e:
        log.debug(f"Admin: could not read the digest schedule: {type(e).__name__}: {e}")
    return None


def _night_line() -> str:
    """
    Что именно молчит ночью.

    «🌙 Ночной режим» читалось как «бот спит», и владелец разумно решал, что
    жать кнопку бесполезно. Молчит только автодайджест: алерты ночью идут, а
    кнопка отправляет принудительно, обходя проверку.
    """
    if DigestService().is_night_mode():
        return (
            f"🌙 Ночной режим до {settings.MORNING_DIGEST_HOUR}:00 — автодайджест молчит, "
            f"алерты идут, кнопка отправит принудительно"
        )
    return "☀️ Дневной режим"


def _alerts_line() -> str:
    """
    Порог вместе с его ценой.

    Печатать порог при выключенном рубильнике значило утверждать, что алерты
    идут, когда их нет вовсе. А сам по себе он не отвечает на вопрос «что
    будет, если сдвинуть» — замер лежал только в исходнике.
    """
    if not settings.ENABLE_INSTANT_ALERTS:
        return "🔕 <b>Мгновенные алерты выключены</b> (ENABLE_INSTANT_ALERTS)"
    # Ложных тревог в сутки по замеру на трёх слепых корпусах — числа живут
    # рядом с таблицей замера в config.py, здесь только их печать.
    cost = {lvl: f"~{n:.0f}" for lvl, n in settings.ALERT_FALSE_POSITIVES_PER_DAY.items()}
    level = settings.ALERT_MIN_LEVEL
    # Границы 1..4 явно, а не «есть ли уровень на шкале важности»: в
    # IMPORTANCE_SCALE есть 0, и порог 0 прошёл бы как допустимый. Печатать
    # «строже 4» при пороге 5 значило бы называть строгим более мягкое значение.
    if level > 4:
        return f"🔔 <b>Порог алерта:</b> {level} — вне шкалы 1–4, алерты не уйдут никогда"
    if level < 1:
        return f"🔔 <b>Порог алерта:</b> {level} — вне шкалы 1–4, алерт уйдёт на каждую новость"
    return (
        f"🔔 <b>Порог алерта:</b> {level} — по замеру {cost[level]} ложных "
        f"в сутки; строже 4 ({cost[4]}), мягче 2 ({cost[2]})"
    )


def _labels_lines(blind: dict | None, marks: dict) -> list[str]:
    """
    Слепые оценки — прогресс к обучению, кнопочные — отдельно и без ворот.

    Ворота P-17 считаются только по слепым строкам. Кнопки стоят лишь под тем,
    что правила уже назвали важным: их «важно» приближали порог, а на уровнях
    1–2, где модель и работает, оценок под кнопками нет по построению.

    `blind` равен None, когда журнал разметки не прочитался: это одна строка
    панели, а не вся панель.
    """
    if blind is None:
        gate = "🎯 <b>Вслепую:</b> журнал не читается — подробности в логе"
    else:
        gate = (
            f"🎯 <b>Вслепую:</b> {blind['rated']}/{MIN_EXAMPLES}, "
            f"важных {blind['important']}/{MIN_POSITIVES} "
            f"(ниже порога алерта — {blind['important_low']}) · "
            f"{profile.text('not_about')} {blind['not_zenit']} · не знаю {blind['skipped']}"
        )
    return [
        gate,
        (
            f"🏷 Под алертами и в «Главном»: {marks['total']} (важных {marks['important']}) "
            f"— с подсказкой правил, в ворота не входят"
        ),
    ]


def _day_score_line(day_scores: dict) -> str | None:
    if not day_scores["total"]:
        return None
    last = day_scores["last"]
    # Число дней в среднем — не украшение: «7.4 за 7 дней» и «7.4 за один день»
    # это разные утверждения, а подпись у них была одна.
    week = ""
    if day_scores.get("week_avg") is not None:
        days = day_scores.get("week_days", 0)
        week = f", среднее {day_scores['week_avg']} за {days} дн."
    return f"🗳 <b>Оценка дня:</b> {last['score']}/10 за {last['date']}{week}"


@router.message(Command("admin"))
async def cmd_admin(message: Message):
    if not message.from_user or not is_admin(message.from_user.id):
        return
    try:
        text, kb = await build_admin_panel()
    except Exception as e:
        log.error(f"Admin: building the panel failed: {type(e).__name__}: {e}", exc_info=True)
        await message.answer(
            f"⚠️ Не удалось собрать панель: {type(e).__name__}. Подробности в логе."
        )
        return
    await message.answer(text, reply_markup=kb)


@router.message(Command("chatid"))
async def cmd_chatid(message: Message):
    """
    ID беседы, где написана команда, — значение для ALERT_CHAT_ID.

    У обычной группы ссылок на сообщения нет, а ссылка-приглашение номера
    не содержит: узнать ID иначе можно только сторонним ботом. Постороннему
    не отвечаем ничего, как и на /admin.
    """
    if not message.from_user or not is_admin(message.from_user.id):
        return
    await message.answer(
        f"ID этой беседы: {message.chat.id}\n"
        f"Чтобы тревоги о молчащих источниках шли сюда, в .env: "
        f"ALERT_CHAT_ID={message.chat.id}"
    )


@router.callback_query(F.data == "admin_refresh")
async def cb_refresh(callback: CallbackQuery):
    if await deny_if_not_admin(callback):
        return
    await callback.answer("Обновляю...")
    msg = callback.message
    try:
        text, kb = await build_admin_panel()
    except Exception as e:
        log.error(f"Admin: refreshing the panel failed: {type(e).__name__}: {e}", exc_info=True)
        if msg:
            await msg.answer(f"⚠️ Не удалось обновить: {type(e).__name__}. Подробности в логе.")
        return
    if msg:
        try:
            await msg.edit_text(text, reply_markup=kb)
        except Exception:
            await msg.answer(text, reply_markup=kb)


async def _pending_in_window() -> int:
    """
    Сколько уйдёт, если отправить прямо сейчас.

    Считаем по тому же окну, что и сам дайджест. Раньше брались все строки с
    in_digest = 0, включая хвосты старше окна: кнопка видела «32 ожидающих»,
    рапортовала об успехе, а в канал не уходило ничего.
    """
    async with async_session() as session:
        return len(await DigestService()._pending_items(session))


@router.callback_query(F.data == "admin_force_digest")
async def cb_force_digest(callback: CallbackQuery):
    """
    Первое нажатие только спрашивает.

    Публикация в канал необратима ровно так же, как удаление строк: сообщение
    не вынуть, а очередь съедена. Подтверждение для чистки написали именно
    из-за соседства кнопок — а эта стоит прямо над ней и уходила с одного тапа.
    """
    if await deny_if_not_admin(callback):
        return
    await callback.answer()

    msg = callback.message
    if not msg:
        return

    try:
        pending = await _pending_in_window()
    except Exception as e:
        log.error(
            f"Admin: counting the digest queue failed: {type(e).__name__}: {e}", exc_info=True
        )
        await msg.answer(f"⚠️ Не удалось посчитать очередь: {type(e).__name__}. Подробности в логе.")
        return

    if pending == 0:
        await msg.answer("❌ Нет новых новостей для дайджеста.")
        return

    await msg.answer(
        f"📢 Отправить дайджест сейчас? В канал уйдёт новостей: <b>{pending}</b>.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="✅ Отправить", callback_data="admin_digest_go"),
                    InlineKeyboardButton(text="↩️ Отмена", callback_data="admin_digest_no"),
                ]
            ]
        ),
    )


@router.callback_query(F.data == "admin_digest_no")
async def cb_digest_cancelled(callback: CallbackQuery):
    if await deny_if_not_admin(callback):
        return
    await callback.answer("Отменено.")
    if callback.message:
        try:
            await callback.message.edit_text("↩️ Отправка отменена.")
        except Exception as e:
            log.debug(f"Admin: could not edit the digest prompt: {type(e).__name__}: {e}")


@router.callback_query(F.data == "admin_digest_go")
async def cb_digest_confirmed(callback: CallbackQuery):
    if await deny_if_not_admin(callback):
        return
    await callback.answer("Генерирую дайджест...")

    msg = callback.message
    if not msg:
        return

    # Клавиатуру снимаем сразу: иначе подтверждение можно нажать второй раз и
    # получить в канал два выпуска подряд.
    try:
        await msg.edit_text("📢 Отправляю дайджест...")
    except Exception as e:
        log.debug(f"Admin: could not disarm the digest prompt: {type(e).__name__}: {e}")

    try:
        outcome = await DigestService().generate_digest(force=True)
    except Exception as e:
        log.error(f"Admin: forced digest failed: {type(e).__name__}: {e}", exc_info=True)
        await msg.answer(f"⚠️ Дайджест упал: {type(e).__name__}. Подробности в логе.")
        return
    await msg.answer(
        {
            DigestOutcome.SENT: "✅ Дайджест отправлен!",
            DigestOutcome.NOTHING: "❌ Нечего отправлять: всё уже в канале или нерелевантно.",
            DigestOutcome.FAILED: "⚠️ Не удалось отправить дайджест. Подробности в логе.",
            DigestOutcome.NIGHT: "🌙 Ночной режим.",
            DigestOutcome.WAITING: "⏳ Очередь ещё копится — новостей меньше порога.",
        }.get(outcome, f"⚠️ Неизвестный исход: {outcome}")
    )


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
        doomed = await maintenance.count_irrelevant()
    except Exception as e:
        log.error(f"Admin: counting irrelevant news failed: {type(e).__name__}: {e}", exc_info=True)
        await msg.answer(f"⚠️ Не удалось посчитать: {type(e).__name__}. Подробности в логе.")
        return

    if not doomed:
        await msg.answer("✨ Нерелевантных новостей нет — чистить нечего.")
        return

    await msg.answer(
        f"🧹 Удалить <b>{doomed}</b> нерелевантных новостей? Это необратимо.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Да, удалить", callback_data=f"admin_cleanup_go:{doomed}"
                    ),
                    InlineKeyboardButton(text="Отмена", callback_data="admin_cleanup_no"),
                ]
            ]
        ),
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
        deleted = await maintenance.cleanup_irrelevant()
    except Exception as e:
        log.error(f"Admin: cleanup interrupted: {type(e).__name__}: {e}", exc_info=True)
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
