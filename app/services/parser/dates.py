"""
Разбор дат из русской вёрстки новостных сайтов.

Три формата на двух источниках, и ни один не машиночитаемый:

    17:30 · 07.09.2026     Sportsdaily
    18:00, 08 сентября     Sovsport — год не указан
    09:04                  Sovsport — сегодняшняя новость, только время

Пока дата не разобрана, парсер подставляет now(). Это не косметика: фильтр
MAX_NEWS_AGE_HOURS перестаёт отсекать старьё, а окно времени в шапке дайджеста
показывает момент обнаружения вместо публикации.

Всё время на сайтах московское, без указания зоны; наружу отдаём UTC.
"""
import re
from datetime import datetime, timedelta, timezone

import pytz

MONTHS = {
    "января": 1, "февраля": 2, "марта": 3, "апреля": 4,
    "мая": 5, "июня": 6, "июля": 7, "августа": 8,
    "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12,
}

# "17:30 · 07.09.2026"
_FULL_RE = re.compile(r"(\d{1,2}):(\d{2})\s*[·•,]?\s*(\d{1,2})\.(\d{1,2})\.(\d{4})")
# "18:00, 08 сентября". Месяц перечисляем явно: жадная группа [а-яё]+ съедала
# приклеенную следом рубрику и получала «сентябряфутбол».
_MONTH_NAMES = "|".join(MONTHS)
_MONTH_RE = re.compile(
    rf"(\d{{1,2}}):(\d{{2}})\s*[·•,]?\s*(\d{{1,2}})\s+({_MONTH_NAMES})", re.I
)
# Похоже на дату с месяцем словом, но слово нам неизвестно. Такую строку мы не
# поняли — лучше вернуть None, чем молча выдать сегодняшнее число: подстановка
# «сегодня» отправила бы старую новость в свежие.
_MONTH_LIKE_RE = re.compile(r"(\d{1,2}):(\d{2})\s*[·•,]?\s*(\d{1,2})\s+[а-яё]{3,}", re.I)

# "09:04" — только время. Привязка к началу обязательна: в разметке дата
# публикации всегда открывает блок, а вот в ТЕЛЕ заголовка время встречается
# сплошь и рядом («трансляция начнётся в 19:45 мск»), и без якоря разборщик
# принимал бы его за дату публикации и выдавал уверенное «сегодня в 19:45».
_TIME_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})(?!\d)")

# Насколько дата может уйти в будущее, прежде чем счесть её прошлогодней.
# Небольшой запас на расхождение часов сайта и машины.
_FUTURE_TOLERANCE = timedelta(hours=6)


def parse_russian_datetime(text: str, tz_name: str, now: datetime = None):
    """
    Вытащить момент публикации из фрагмента разметки. UTC или None.

    `now` подменяется в тестах: без него разбор «08 сентября» и «09:04»
    невозможно проверить детерминированно.
    """
    if not text:
        return None

    tz = pytz.timezone(tz_name)
    now = now.astimezone(tz) if now else datetime.now(tz)
    horizon = now.astimezone(timezone.utc) + _FUTURE_TOLERANCE

    match = _FULL_RE.match(text.lstrip())
    if match:
        hh, mm, day, month, year = (int(g) for g in match.groups())
        moment = _build(tz, year, month, day, hh, mm)
        # Год здесь указан явно, но опечатка в разметке дала бы новость «из
        # будущего» — а такая вечно свежая для фильтра возраста. Прошлое
        # принимаем любое: старые материалы в списках попадаются законно.
        if moment and moment > horizon:
            return None
        return moment

    match = _MONTH_RE.match(text.lstrip())
    if match:
        hh, mm, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
        month = MONTHS.get(match.group(4).lower())
        if month:
            moment = _build(tz, now.year, month, day, hh, mm)
            # Года в разметке нет. «31 декабря», увиденное 2 января, — прошлый
            # год, иначе новость окажется из будущего и фильтр возраста
            # пропустит её как свежую.
            if moment and moment > horizon:
                moment = _build(tz, now.year - 1, month, day, hh, mm)
            return moment

    if _MONTH_LIKE_RE.match(text.lstrip()):
        return None

    match = _TIME_RE.search(text)
    if match:
        hh, mm = int(match.group(1)), int(match.group(2))
        moment = _build(tz, now.year, now.month, now.day, hh, mm)
        # «23:50», увиденное в 00:30, — вчерашняя новость.
        if moment and moment > horizon:
            yesterday = now - timedelta(days=1)
            moment = _build(tz, yesterday.year, yesterday.month, yesterday.day, hh, mm)
        return moment

    return None


def _build(tz, year, month, day, hour, minute):
    """Собрать московский момент и перевести в UTC. None, если даты не существует."""
    try:
        naive = datetime(year, month, day, hour, minute)
    except ValueError:
        # 31 февраля, 25:00 и прочая вёрстка.
        return None
    return tz.localize(naive).astimezone(timezone.utc)


def strip_date_prefix(text: str) -> str:
    """
    Убрать из заголовка приклеенные дату и рубрику.

    Sovsport отдаёт текст ссылки целиком: «20:10, 06 сентябряФутболКарседо
    разгадали…». Такая строка уходила в дайджест и добавляла шум в матчинг
    ключевиков.
    """
    if not text:
        return ""
    # Дата с рубрикой стоит либо перед заголовком (Sovsport), либо после него
    # (Sportsdaily), но НИКОГДА не в середине. Резать по всему тексту нельзя:
    # так из «трансляция начнётся в 19:45 мск» пропадало время матча.
    #
    # У рубрики нужна граница слова, иначе «Футболиста Карецаса
    # госпитализировали» превращалось в «иста Карецаса госпитализировали».
    date = (rf"(?:{_FULL_RE.pattern}|{_MONTH_RE.pattern}|"
            rf"(?<!\d)\d{{1,2}}:\d{{2}}(?!\d))")
    section = r"(?:Футбол|Хоккей|Теннис|Баскетбол|Волейбол)(?![а-яё])"

    cleaned = re.sub(rf"^\s*{date}\s*(?:{section})?\s*", "", text)
    cleaned = re.sub(rf"\s*{date}\s*(?:{section})?\s*$", "", cleaned)
    return cleaned.strip(" ·•,–—\n\t ")
