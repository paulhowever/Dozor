"""
Тесты разбора дат из русской вёрстки.

Пока дата не разобрана, парсер подставляет now(), и тогда фильтр
MAX_NEWS_AGE_HOURS перестаёт отсекать старьё, а окно времени в шапке дайджеста
показывает момент обнаружения вместо публикации.
"""

from datetime import datetime, timezone

import pytest
import pytz

from app.services.parser import dates

TZ = "Europe/Moscow"
MSK = pytz.timezone(TZ)

# Опорный момент для форматов без года: 10 сентября 2026, 12:00 по Москве.
NOW = MSK.localize(datetime(2026, 9, 10, 12, 0))


def _msk(*args):
    return MSK.localize(datetime(*args)).astimezone(timezone.utc)


# ---------- полный формат: 17:30 · 07.09.2026 ----------


def test_full_format():
    got = dates.parse_russian_datetime("17:30 · 07.09.2026Футбол", TZ, NOW)
    assert got == _msk(2026, 9, 7, 17, 30)


def test_full_format_converts_moscow_to_utc():
    got = dates.parse_russian_datetime("17:30 · 07.09.2026", TZ, NOW)
    assert got.astimezone(timezone.utc).hour == 14  # 17:30 MSK = 14:30 UTC


def test_full_format_ignores_the_reference_moment():
    """С годом в разметке гадать не нужно — берём как есть, даже если это давно."""
    got = dates.parse_russian_datetime("10:00 · 01.03.2024", TZ, NOW)
    assert got == _msk(2024, 3, 1, 10, 0)


# ---------- месяц словом: 18:00, 08 сентября ----------


def test_month_name_format():
    got = dates.parse_russian_datetime("18:00, 08 сентябряФутбол", TZ, NOW)
    assert got == _msk(2026, 9, 8, 18, 0)


@pytest.mark.parametrize(
    "name, month",
    [("января", 1), ("мая", 5), ("августа", 8), ("декабря", 12)],
)
def test_all_month_names_are_known(name, month):
    got = dates.parse_russian_datetime(f"10:00, 05 {name}", TZ, NOW)
    assert got is not None
    assert got.astimezone(MSK).month == month


def test_future_month_is_read_as_last_year():
    """
    Года в разметке нет. «31 декабря», увиденное 2 января, — прошлый год,
    иначе новость окажется из будущего и фильтр возраста пропустит её как свежую.
    """
    january = MSK.localize(datetime(2026, 1, 2, 10, 0))
    got = dates.parse_russian_datetime("23:00, 31 декабря", TZ, january)
    assert got.astimezone(MSK).year == 2025


def test_unknown_month_word_is_rejected():
    assert dates.parse_russian_datetime("18:00, 08 брюмера", TZ, NOW) is None


# ---------- только время: 09:04 ----------


def test_time_only_means_today():
    got = dates.parse_russian_datetime("09:04ФутболЗаголовок", TZ, NOW)
    assert got == _msk(2026, 9, 10, 9, 4)


def test_time_in_the_future_means_yesterday():
    """«23:50», увиденное в 00:30, — вчерашняя новость, а не завтрашняя."""
    past_midnight = MSK.localize(datetime(2026, 9, 10, 0, 30))
    got = dates.parse_russian_datetime("23:50", TZ, past_midnight)
    assert got.astimezone(MSK).day == 9


def test_any_time_past_now_means_yesterday():
    """
    Допуск на расхождение часов использовался как порог перехода суток: голое
    время считалось сегодняшним, пока оно ≤ now + 6ч. При now = 12:00 шесть
    часов из двадцати четырёх уезжали в будущее.

    Новость с будущей датой не просто неверна — is_news_too_old сравнивает
    `dt < cutoff`, поэтому она не устаревает никогда.
    """
    got = dates.parse_russian_datetime("16:30", TZ, NOW)
    assert got.astimezone(MSK).day == 9, "16:30 при now=12:00 — вчерашняя новость"
    assert got <= NOW.astimezone(timezone.utc)


def test_small_clock_skew_is_still_today():
    """
    Порог перехода суток — не ноль: сайт ставит время с точностью до минуты, и
    пара минут расхождения часов не повод объявлять новость вчерашней.
    """
    got = dates.parse_russian_datetime("12:03", TZ, NOW)
    assert got.astimezone(MSK).day == 10


def test_today_with_a_later_time_does_not_jump_a_year_back():
    """
    Откат из будущего в ветке месяца делался на ГОД безусловно. Для сегодняшней
    даты с более поздним временем это промах на 365 дней вместо скоса часов.
    """
    got = dates.parse_russian_datetime("23:00, 10 сентября", TZ, NOW)
    assert got.astimezone(MSK).year == 2026
    assert got.astimezone(MSK).day == 10


# ---------- время в теле заголовка — не дата публикации ----------


def test_time_inside_a_headline_is_not_a_date():
    """
    Регрессия: разбор искал время по всему тексту, поэтому «трансляция
    начнётся в 19:45 мск» давала уверенное «сегодня в 19:45». Такой заголовок
    получал выдуманную дату вместо честного отката на now().
    """
    text = "«Барселона» — «Фейеноорд»: трансляция начнётся в 19:45 мск"
    assert dates.parse_russian_datetime(text, TZ, NOW) is None


def test_date_at_the_start_of_the_block_is_still_read():
    """Проверка позиции не должна ломать нормальный случай."""
    assert dates.parse_russian_datetime("09:04ФутболЗаголовок", TZ, NOW) is not None
    assert dates.parse_russian_datetime("17:30 · 07.09.2026Футбол", TZ, NOW) is not None


def test_future_year_in_markup_is_rejected():
    """Опечатка в годе дала бы новость из будущего — вечно свежую для фильтра."""
    assert dates.parse_russian_datetime("10:00 · 01.03.2099", TZ, NOW) is None


# ---------- мусор на входе ----------


@pytest.mark.parametrize("text", ["", None, "Футбол", "Зенит подписал контракт"])
def test_garbage_returns_none(text):
    assert dates.parse_russian_datetime(text, TZ, NOW) is None


def test_impossible_date_returns_none():
    """32 февраля не должно ронять цикл парсинга."""
    assert dates.parse_russian_datetime("10:00 · 32.02.2026", TZ, NOW) is None


# ---------- очистка заголовка ----------


@pytest.mark.parametrize(
    "raw, expected",
    [
        (
            "20:10, 06 сентябряФутболКарседо разгадали, «Динамо» в топ-3",
            "Карседо разгадали, «Динамо» в топ-3",
        ),
        ("09:04ФутболПолузащитник перешёл в «Локомотив»", "Полузащитник перешёл в «Локомотив»"),
        (
            "Трансфер Головина: что известно\n17:30 · 07.09.2026Футбол",
            "Трансфер Головина: что известно",
        ),
    ],
)
def test_strip_date_prefix(raw, expected):
    assert dates.strip_date_prefix(raw) == expected


def test_strip_does_not_eat_words_starting_like_a_section():
    """
    Регрессия: рубрика вырезалась без границы слова, и «Футболиста Карецаса
    госпитализировали» превращалось в «иста Карецаса госпитализировали».

    Заголовок обязан идти С ДАТОЙ. Без даты подстановка не срабатывает вовсе —
    дата в шаблоне обязательна, — и тест проходит независимо от границы слова.
    Именно поэтому прежняя версия пропускала удаление `(?![а-яё])`.
    """
    title = "Футболиста «Боруссии» Карецаса госпитализировали после матча"
    assert dates.strip_date_prefix("17:30 · 07.09.2026" + title) == title
    # Без даты строка обязана остаться нетронутой.
    assert dates.strip_date_prefix(title) == title


def test_strip_keeps_a_time_at_the_very_end():
    """
    Время в конце заголовка — это время матча, а не дата публикации.

    Хвостовая альтернатива голого времени срезала его вместе со смыслом:
    «Игра начнется в 19:45» превращалось в «Игра начнется в». Выживало только
    когда после времени шло слово («в 19:45 мск»).
    """
    title = "«Барселона» примет «Фейеноорд». Игра начнется в 19:45"
    assert dates.strip_date_prefix(title) == title


def test_strip_handles_a_bullet_between_the_date_and_the_section():
    """
    Формат подборок Sovsport: «21:00, 08 сентября · ФутболЗаголовок».

    Между датой и рубрикой стоит разделитель, а шаблон допускал только пробелы —
    рубрика оставалась приклеенной к заголовку и шла в дайджест и в матчинг
    ключевиков. Заголовок взят из корпуса дословно.
    """
    raw = (
        "21:00, 08 сентября · ФутболОлейников – недооценённая угроза. "
        "ЦСКА получает топ-игрока в атаку"
    )
    assert dates.strip_date_prefix(raw) == (
        "Олейников – недооценённая угроза. ЦСКА получает топ-игрока в атаку"
    )


def test_strip_understands_a_capitalised_month():
    """
    `_MONTH_RE` скомпилирован с re.I, но в strip_date_prefix подставлялся его
    .pattern в re.sub без флагов — и функции расходились: parse разбирал
    «08 Сентября», а strip оставлял дату в заголовке.
    """
    assert (
        dates.strip_date_prefix("18:00, 08 СентябряФутболОлейников – недооценённая угроза")
        == "Олейников – недооценённая угроза"
    )


def test_strip_keeps_time_inside_the_title():
    """
    Регрессия: время резалось по всему тексту, и из анонса пропадало время
    матча. Дата публикации стоит по краям, в середине её не бывает.
    """
    title = "«Барселона» — «Фейеноорд»: трансляция начнётся в 19:45 мск"
    assert dates.strip_date_prefix(title) == title


def test_strip_leaves_a_clean_title_alone():
    title = "«Зенит» нашел замену Венделу"
    assert dates.strip_date_prefix(title) == title


def test_strip_handles_empty_input():
    assert dates.strip_date_prefix("") == ""
    assert dates.strip_date_prefix(None) == ""
