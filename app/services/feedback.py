"""
Оценка важности от владельца канала.

Замер 11 сентября показал, что важность правилами решена плохо: F1 0.638 при
подогнанном словаре. Обучить классификатор (P-17) не на чем — размеченных
положительных примеров шестнадцать, и это не редакционная разметка, тогда как важность
редакционна и судить о ней должен владелец.

Кнопка под мгновенным алертом закрывает ровно это: каждое нажатие — строка
обучающей выборки, размеченная тем, чьё мнение и есть истина.

Формат совпадает с размеченными корпусами, так что scripts/evaluate.py читает
эти файлы без переделки. Поля `relevant` здесь нет намеренно: алерт уже прошёл
фильтр релевантности, а кнопка отвечает только на вопрос о важности — записывать
суждение фильтра как мнение владельца было бы подлогом.

Кнопка под алертом или «Главным» оценивает новость, которую уже выбрали
правила. Поэтому каждая строка несёт `origin` — под чем её поставили,
«alert» или «digest», — и `level`, страту из базы: по ним кнопочную оценку
отличают от слепой разметки P-39 и склеивают с ней по url. Прежние строки
этих полей не имеют.

Сама слепая разметка живёт в своём журнале `survey-*` (app/services/survey.py)
и сюда намеренно не пишет. Иначе её подхватили бы кнопочные счётчики —
`stats()`, `count_between()`, «Оценено вами» в панели и «Оценено кнопками» в
вечерней карточке, — на которых держится вывод P-44, а прогресс к обучению
P-17 снова смешал бы новости, выбранные правилами, с выбранными по хешу.
"""

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from app.core.config import settings

log = logging.getLogger("Feedback")

FEEDBACK_DIR = Path(settings.DATA_DIR) / "corpus"


def _path(day: str) -> Path:
    return FEEDBACK_DIR / f"feedback-{day}.jsonl"


def record(
    source: str,
    url: str,
    title: str,
    important: bool,
    user_id: int = 0,
    *,
    origin: str,
    level: int | None = None,
) -> bool:
    """
    Записать оценку. Возвращает True, если записана.

    Никогда не бросает: сбой записи не должен ломать ответ на нажатие кнопки —
    иначе владелец увидит ошибку вместо подтверждения, а причина будет в файле,
    к отправке сообщения отношения не имеющем.

    `origin` — «alert» или «digest», под чем стояла кнопка. Без умолчания
    намеренно: забытый аргумент падает с TypeError в тесте, а умолчание молча
    записало бы «alert» под оценкой из дайджеста. `level` — уровень из базы,
    то есть страта на момент сохранения, а не пересчёт по нынешним словарям.
    """
    if not url or not title:
        return False
    try:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        FEEDBACK_DIR.mkdir(parents=True, exist_ok=True)
        # Telegram-id оценивающего не пишем. Оценивающий здесь один, так что
        # поле не несёт информации, а журнал уезжает с сервера в ночной архив и
        # на мак: прямого доступа id не даёт, но деанонимизирует владельца
        # закрытого канала. user_id обработчики по-прежнему передают — он
        # нужен им для проверки прав, и до файла просто не доходит.
        row = {
            "source": source,
            "url": url,
            "title": title,
            "important": important,
            "origin": origin,
            "level": level,
            "labeled_at": datetime.now(timezone.utc).isoformat(),
        }
        with _path(day).open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return True
    except Exception as e:
        log.error(f"Failed to record feedback: {type(e).__name__}: {e}", exc_info=True)
        return False


def load_rows() -> list[dict]:
    """
    Все оценки, по одной на новость: при совпадении url побеждает последняя.

    Одну новость можно оценить дважды — кнопкой под мгновенным алертом и
    кнопкой под блоком «Главное» в дайджесте, а важная новость штатно попадает
    и туда, и туда. Журнал остаётся дописываемым (по нему видно, как владелец
    передумал), но выборка обязана считать заголовок один раз: иначе он входит
    в метрику дважды, а при расхождении оценок даёт гарантированную пару
    ошибок на одном и том же тексте.
    """
    by_url = {}
    try:
        for path in sorted(FEEDBACK_DIR.glob("feedback-*.jsonl")):
            for line in path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                row = json.loads(line)
                # Строка без url схлопыванию не подлежит: ключ у всех таких был
                # бы один, и они стёрли бы друг друга. record() пустой url не
                # пишет, но журнал правят и руками.
                key = row.get("url") or f"<no-url>:{len(by_url)}"
                by_url[key] = row
    except Exception as e:
        log.error(f"Failed to read feedback: {type(e).__name__}: {e}", exc_info=True)
    return list(by_url.values())


def stats() -> dict:
    """Сколько оценок накоплено. Показывается в панели администратора."""
    rows = load_rows()
    return {"total": len(rows), "important": sum(1 for r in rows if r.get("important"))}


def count_between(start_ts: float, end_ts: float) -> dict:
    """
    Сколько оценок поставлено в промежутке. Границы — unix-время.

    Файлы названы по дате UTC, а «сутки» в панели и вечернем опросе — местные.
    Для Москвы это три часа расхождения: нажатия с полуночи до трёх ночи лежат
    во вчерашнем файле. Поэтому решает метка времени внутри строки, а не имя
    файла; файлы читаются все — их по одному на сутки, и промах на границе
    обошёлся бы дороже лишнего чтения.
    """
    total = important = 0
    try:
        for row in load_rows():
            stamp = row.get("labeled_at")
            if not stamp:
                continue
            when = datetime.fromisoformat(stamp).timestamp()
            if start_ts <= when < end_ts:
                total += 1
                if row.get("important"):
                    important += 1
    except Exception as e:
        log.error(f"Failed to count feedback: {type(e).__name__}: {e}", exc_info=True)
    return {"total": total, "important": important}
