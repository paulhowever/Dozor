"""
Один процесс бота на машину.

Второй экземпляр с тем же токеном — это не только `TelegramConflictError`.
Каждый опрашивает источники и шлёт в канал сам, из своей памяти о том, что уже
отправлено: замер ревью 2 октября — два алерта на одну новость и два выпуска
дайджеста на двенадцать новостей.

flock, а не файл-метка с pid: блокировку держит ядро и снимает её со смертью
процесса — при kill -9, OOM и `docker kill`. Метка в этих случаях осталась бы
лежать и не пустила бы законный перезапуск.

Видит только одну машину: ядро мака не знает о блокировке на сервере. Второй
экземпляр на маке при живом сервере ловит `start.sh` — по номеру бота в токене.
"""

import fcntl
from pathlib import Path


class AlreadyRunning(RuntimeError):
    pass


# Держим открытым до конца процесса: закрытие файла снимает блокировку.
_held = None


def acquire(path: Path):
    """Занять блокировку или бросить AlreadyRunning, не дожидаясь."""
    global _held
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise AlreadyRunning(
            f"бот уже запущен на этой машине: {path} занят другим процессом"
        ) from None
    _held = handle
    return handle
