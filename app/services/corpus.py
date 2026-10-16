"""
Сбор корпуса из боевого потока.

Зачем. Бот выбрасывает нерелевантные заголовки, они не доходят до БД. Значит по
его базе нельзя посчитать recall: там нет ни отрицательных примеров, ни
пропусков фильтра. Без этого невозможно честно сказать, стало лучше или хуже
после очередной правки — и тем более обучить модель.

Поэтому пишем сюда всё, что видел парсер: и принятое, и отклонённое. Метки
relevant/important остаются пустыми, их проставляют руками, а дальше файл
годится и для scripts/evaluate.py, и для scripts/train_importance.py — формат
тот же, что у ручного scripts/collect_corpus.py.

Важно про дедупликацию. Проверка релевантности в save_items идёт РАНЬШЕ
проверки дубликата по URL, поэтому отклонённый заголовок переоценивается
каждый цикл опроса. Без собственной дедупликации одна новость попала бы в файл
больше тысячи раз за сутки и перекосила бы любую метрику.
"""

import glob
import json
import logging
import os
from datetime import datetime, timezone

from app.core.config import settings

log = logging.getLogger("CorpusRecorder")

CORPUS_DIR = "data/corpus"

# Дневной предел на случай, если источник начнёт отдавать мусор пачками.
MAX_RECORDS_PER_DAY = 5000

_seen_urls = set()
_current_day = None
_records_today = 0

# Про достижение дневного предела говорим один раз за сутки.
_limit_announced = False


def _path_for(day: str) -> str:
    return os.path.join(CORPUS_DIR, f"auto-{day}.jsonl")


def _rollover(day: str):
    """
    Переключиться на файл нового дня и вспомнить, что в нём уже записано.

    Перечитывание нужно после перезапуска бота: иначе он заново запишет всё,
    что уже собрал сегодня.
    """
    global _seen_urls, _current_day, _records_today
    _current_day = day
    _seen_urls = set()
    _records_today = 0
    global _limit_announced
    _limit_announced = False

    path = _path_for(day)
    if not os.path.exists(path):
        return
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    _seen_urls.add(json.loads(line)["url"])
        _records_today = len(_seen_urls)
    except Exception as e:
        log.error(
            f"Failed to read {path}, corpus may get duplicates: {type(e).__name__}: {e}",
            exc_info=True,
        )


def reset():
    """Сбросить состояние — для тестов."""
    global _seen_urls, _current_day, _records_today
    _seen_urls, _current_day, _records_today = set(), None, 0


def record(source: str, url: str, title: str, published: datetime = None):
    """
    Записать заголовок в корпус за сегодня, если он там ещё не был.

    Никогда не бросает: сбор данных не должен мешать боту сохранять новости.
    """
    global _records_today, _limit_announced

    if not settings.ENABLE_CORPUS_RECORDING:
        return
    if not url or not title:
        log.debug(f"Corpus: skipped a record from {source} without a url or a title")
        return

    try:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if day != _current_day:
            _rollover(day)

        if url in _seen_urls:
            return
        if _records_today >= MAX_RECORDS_PER_DAY:
            # Молча обрывать сбор нельзя: замеры полноты считаются по корпусу,
            # и после этой отсечки цифра будет посчитана по обрезанной выборке
            # без единого следа о том, что часть дня в неё не попала. Кричим
            # один раз за сутки — отсечка одна, повторять её незачем.
            if not _limit_announced:
                _limit_announced = True
                log.warning(
                    f"Corpus for {day} reached the cap of {MAX_RECORDS_PER_DAY} records; "
                    f"the rest of the day is NOT collected — recall measured on this file "
                    f"will be computed on a truncated sample"
                )
            return

        row = {
            "source": source,
            "url": url,
            "title": title,
            "published": (published or datetime.now(timezone.utc))
            .astimezone(timezone.utc)
            .isoformat(),
            # Проставляются руками: true / false.
            "relevant": None,
            "important": None,
        }
        os.makedirs(CORPUS_DIR, exist_ok=True)
        with open(_path_for(day), "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

        _seen_urls.add(url)
        _records_today += 1
    except Exception as e:
        log.error(f"Failed to record a corpus row: {type(e).__name__}: {e}", exc_info=True)


def load_labelled(patterns) -> list:
    """
    Прочитать размеченные выборки: одна новость — один голос.

    Одну новость можно оценить дважды: кнопкой под мгновенным алертом и кнопкой
    под блоком «Главное» в дайджесте. Важная новость штатно попадает и туда, и
    туда, поэтому в журнале на неё копится несколько строк — на боевых данных
    41 строка против 26 новостей.

    Журнал остаётся дописываемым: по нему видно, как владелец передумал. А вот
    выборка обязана считать заголовок один раз, иначе он входит в метрику
    несколько раз, а при обучении получает несколько голосов. Хуже того,
    перекос не случайный: двойной и тройной вес достаётся ровно тем новостям,
    что прошли и алертом, и блоком, — то есть важным. Выборка раздувалась бы в
    сторону класса, который и надо научиться отличать.

    Побеждает последняя оценка: владелец вправе передумать.

    Строка без ссылки схлопыванию не подлежит — ключ у всех таких был бы один,
    и они стёрли бы друг друга. В размеченных вручную корпусах ссылка есть
    всегда, но выборки правят и руками.
    """
    by_key = {}
    for pattern in patterns:
        for path in sorted(glob.glob(pattern)) or [pattern]:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    row = json.loads(line)
                    key = row.get("url") or f"<no-url>:{len(by_key)}"
                    by_key[key] = row
    return list(by_key.values())
