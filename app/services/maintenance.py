"""
Обслуживание базы: удаление того, что перестало быть про «Зенит».

Жило внутри DigestService и к дайджесту отношения не имело. Имя
`DigestService().cleanup_irrelevant_news()` вдобавок врало: метод чистит всю
таблицу, а не очередь выпуска. Единственный вызывающий — кнопка в админке.

Почему это вообще нужно. Словари правятся без релиза, и после правки часть
сохранённых новостей перестаёт проходить фильтр. Они не отправятся, но
занимают место и портят счётчики; кнопка даёт убрать их осознанно, показав
число заранее.
"""

import logging

from sqlalchemy import delete, select

from app.core.database import NewsItem, async_session
from app.services import relevance

log = logging.getLogger("Maintenance")

# Сколько строк разбирать за раз. Релевантность считается в Python, а не в
# SQL, поэтому строки всё равно надо поднимать — но не все сразу.
CLEANUP_BATCH = 500


async def _pages():
    """
    Пройти таблицу страницами, отдавая список (id, заголовок).

    Общий обход для подсчёта и удаления. Раньше цикл был написан дважды, и
    любой новый фильтр в одном месте молча разошёлся бы с другим — а число
    в подтверждении «удалить N?» перестало бы совпадать с удалённым.
    """
    last_id = 0
    while True:
        async with async_session() as session:
            stmt = (
                select(NewsItem.id, NewsItem.title)
                .where(NewsItem.id > last_id)
                .order_by(NewsItem.id)
                .limit(CLEANUP_BATCH)
            )
            rows = (await session.execute(stmt)).all()
        if not rows:
            return
        last_id = rows[-1][0]
        yield rows


def _doomed(rows) -> list:
    """Идентификаторы строк, которые не про «Зенит»."""
    return [row_id for row_id, title in rows if not relevance.is_zenit_relevant(title)]


async def count_irrelevant() -> int:
    """
    Сколько строк удалит чистка. Ничего не меняет.

    Нужен админке: спрашивать «удалить N новостей?» без числа бессмысленно,
    а узнать его иначе, чем перебрав таблицу, нельзя — релевантность
    считается в Python, а не в SQL.
    """
    total = 0
    async for rows in _pages():
        total += len(_doomed(rows))
    return total


async def cleanup_irrelevant() -> int:
    """
    Удалить из базы всё, что не про «Зенит». Возвращает число удалённых.

    Раньше таблица поднималась целиком одним select() и удалялась по одной
    строке в Python. На нынешних объёмах незаметно, но расход памяти растёт
    линейно, а вызывается это кнопкой из админки — то есть в самый неудобный
    момент. Теперь идём страницами и удаляем одним запросом на страницу.
    """
    deleted = 0
    async for rows in _pages():
        doomed = _doomed(rows)
        if not doomed:
            continue
        async with async_session() as session:
            result = await session.execute(delete(NewsItem).where(NewsItem.id.in_(doomed)))
            await session.commit()
        # Считаем по факту удаления, а не по длине списка: при двух чистках
        # подряд часть строк уже не найдётся, и число в ответе оператору
        # оказалось бы завышенным.
        deleted += result.rowcount or 0

    log.info(f"Cleanup complete: deleted {deleted} irrelevant items")
    return deleted
