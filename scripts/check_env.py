"""
Проверка файла настроек перед запуском бота руками (`./start.sh`).

Жила heredoc'ом внутри start.sh и переехала сюда, когда появилась проверка,
которую нельзя оставлять непроверенной: отказ стартовать с токеном БОЕВОГО бота.

Боевой бот работает на сервере. `.env` на маке исторически хранит тот же токен
(сверено по хешу 7 октября), и `./start.sh` поднимал второй экземпляр со своей
старой базой — дубли алертов и выпусков в канал. Замок в `app/core/
instance_lock.py` этого не видит: ядро мака не знает о процессе на сервере.

Печатает строки `WARN …` и `FAIL …` — их разбирает start.sh — и возвращает 1,
если есть хоть один FAIL.
"""
import os
import sys

from dotenv import dotenv_values

# Номер боевого бота — часть токена до двоеточия. Не секрет: он печатается в
# каждой строке «Run polling for bot … id=…» и открыт любому, кто знает имя
# бота. Секретна часть после двоеточия, её здесь нет.
PROD_BOT_ID = "0000000000"


def check(values: dict, allow_prod: bool) -> tuple[list[str], list[str]]:
    problems, warnings = [], []

    for key in ("BOT_TOKEN", "TELEGRAM_CHANNEL"):
        if not (values.get(key) or "").strip():
            problems.append(f"В .env не заполнено: {key}")

    channel = (values.get("TELEGRAM_CHANNEL") or "").strip()
    if channel.startswith(("http://", "https://", "t.me/")):
        problems.append(
            "TELEGRAM_CHANNEL должен быть вида @channel или числовой chat_id, а не ссылка."
        )

    if not (values.get("ADMIN_IDS") or "").strip():
        warnings.append("ADMIN_IDS пуст — команда /admin работать не будет.")

    bot_id = (values.get("BOT_TOKEN") or "").strip().split(":", 1)[0]
    if bot_id == PROD_BOT_ID and not allow_prod:
        problems.append(
            "BOT_TOKEN — от боевого бота, а он работает на сервере. Второй "
            "экземпляр продублирует алерты и выпуски в канал.\n"
            "Локально — тестовый бот: ENV_FILE=.env.dev ./start.sh\n"
            "Если сервер точно остановлен: ZENIT_ALLOW_PROD=1 ./start.sh"
        )

    return problems, warnings


def main(argv: list[str]) -> int:
    path = argv[0] if argv else ".env"
    problems, warnings = check(
        dotenv_values(path), allow_prod=os.getenv("ZENIT_ALLOW_PROD") == "1"
    )
    # Префикс на КАЖДОЙ строке: start.sh отбирает вывод построчно по началу.
    for text in warnings:
        for line in text.splitlines():
            print(f"WARN {line}")
    for text in problems:
        for line in text.splitlines():
            print(f"FAIL {line}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
