"""
Пульс наружу: чем бот доказывает, что жив и исправен.

Сегодня отказ и тихий день выглядят одинаково — молчанием в канале. Три класса
отказа невидимы полностью:

* сервер выключен или контейнер остановлен — сигнал обязан приходить СНАРУЖИ
  сервера, изнутри его подать некому;
* контейнер жив, но не пишет в базу — неверный HOST_UID или полный диск дают
  `Up` в `docker compose ps` и зелёный лог, потому что падает это на ПЕРВОЙ
  записи, а не при старте;
* замолчали все источники.

Отметок две, и это не избыточность. `polled_at` доказывает, что процесс
работает и сеть есть, но ничего не говорит про диск. `committed_at` доказывает
диск, но при тихом потоке может не обновляться часами — одна такая отметка
протухала бы без всякой аварии и приучила бы к ложным тревогам.

Внешний сторож смотрит на обе с разными порогами: опрос — минуты, запись —
часы. Поднимает тревогу тот, кто не умрёт вместе с сервером.

Ничего отсюда не бросает наружу: пульс существует ради наблюдаемости, и уронив
из-за него парсер, мы поменяли бы тихий отказ на громкий, но настоящий.
"""

import json
import logging
import os
import tempfile
import time
from pathlib import Path

from app.core.config import settings

log = logging.getLogger("Heartbeat")

PATH = Path(settings.DATA_DIR) / "alive.json"


def polled() -> None:
    """Отметить успешный опрос источника: процесс работает, сеть есть."""
    _touch("polled_at")


def committed() -> None:
    """
    Отметить успешную запись в базу: диск пишется.

    Зовётся ПОСЛЕ удачного коммита, а не до и не вместо: смысл отметки — «данные
    дошли», и поставить её раньше значит обещать то, чего не случилось.
    """
    _touch("committed_at")


def age(now: float | None = None) -> dict:
    """
    Сколько прошло с каждой отметки, в секундах.

    Отсутствующая отметка — это бесконечность, а не ноль: сторож, запущенный до
    первого опроса, обязан считать, что доказательств жизни нет, а не что всё
    в порядке.
    """
    moment = now if now is not None else time.time()
    data = _read()
    return {
        "polled": moment - data["polled_at"] if data.get("polled_at") else float("inf"),
        "committed": moment - data["committed_at"] if data.get("committed_at") else float("inf"),
    }


def _read() -> dict:
    try:
        return json.loads(PATH.read_text(encoding="utf-8"))
    except Exception:
        # Битый или отсутствующий файл — это «отметок нет», и читается он так же,
        # как пустой. Ругаться здесь незачем: писатель уже отругался.
        return {}


def _touch(field: str) -> None:
    try:
        data = _read()
        data[field] = time.time()
        PATH.parent.mkdir(parents=True, exist_ok=True)
        # Через временный файл: прерванная запись не должна оставить огрызок,
        # по которому сторож решит, что отметок нет, и поднимет ложную тревогу.
        #
        # Имя УНИКАЛЬНОЕ, а не PATH.with_suffix(".tmp"). Отметки ставятся из
        # разных мест — polled() после опроса, committed() после сохранения, —
        # и в одну секунду это бывает. При общем имени вторая запись затирала
        # незавершённую первую, а replace переносил огрызок на место настоящего
        # файла. Сторож такой файл не разбирает, получает age() = inf и поднимает
        # ЛОЖНУЮ тревогу: ломается ровно тот инструмент, ради которого заведён.
        # Так же сделано в daily_review._save.
        fd, tmp = tempfile.mkstemp(dir=str(PATH.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(data))
            os.replace(tmp, PATH)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except Exception as e:
        log.warning(f"Failed to update heartbeat {field}: {type(e).__name__}: {e}")
