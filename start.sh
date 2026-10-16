#!/usr/bin/env bash
#
# Запуск бота одной командой: ./start.sh
#
# Сам создаёт окружение, доставляет зависимости и проверяет настройки, чтобы
# не приходилось вспоминать последовательность после перерыва.
#
set -euo pipefail
cd "$(dirname "$0")"

VENV=".venv"
PYTHON="$VENV/bin/python"

say()  { printf '\033[1;36m%s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m%s\033[0m\n' "$*"; }
die()  { printf '\033[1;31m%s\033[0m\n' "$*" >&2; exit 1; }

# --- окружение ---------------------------------------------------------------
if [ ! -x "$PYTHON" ]; then
    say "Создаю виртуальное окружение..."
    python3 -m venv "$VENV" || die "Не удалось создать venv. Нужен Python 3.11+."
fi

# Зависимости переустанавливаем только когда файл блокировки поменялся:
# сверяем его хеш с сохранённым от прошлой установки.
STAMP="$VENV/.requirements-hash"
CURRENT="$(shasum requirements.lock | cut -d' ' -f1)"
if [ ! -f "$STAMP" ] || [ "$(cat "$STAMP")" != "$CURRENT" ]; then
    say "Ставлю зависимости..."
    "$PYTHON" -m pip install --quiet --upgrade pip
    "$PYTHON" -m pip install --quiet -r requirements.lock || die "Не удалось поставить зависимости."
    echo "$CURRENT" > "$STAMP"
fi

# --- настройки ---------------------------------------------------------------
# Тот же выбор файла, что в app/core/config.py: ENV_FILE=.env.dev ./start.sh
# поднимает тестового бота. Экспорт — чтобы приложение прочло тот же файл,
# который здесь проверен.
ENV_FILE="${ENV_FILE:-.env}"
export ENV_FILE

if [ ! -f "$ENV_FILE" ]; then
    [ "$ENV_FILE" = .env ] || die "Нет файла настроек $ENV_FILE."
    cp .env.example .env
    die "Создал .env из примера. Впишите BOT_TOKEN и TELEGRAM_CHANNEL и запустите снова."
fi

# Разбираем файл тем же кодом, что и приложение (dotenv), — ручной grep
# обходился кавычками. Там же отказ стартовать с токеном боевого бота: он
# работает на сервере, и второй экземпляр отсюда дублировал бы канал.
# `|| true`: код возврата не нужен, отказ читается из строк FAIL ниже, а без
# этого set -e убил бы скрипт раньше, чем он покажет причину.
env_check="$("$PYTHON" scripts/check_env.py "$ENV_FILE" || true)"

# `|| true` обязателен: без совпадений grep возвращает 1, а set -e тогда молча
# убивает скрипт — причём ровно до того, как будет напечатана сама ошибка.
warnings="$(printf '%s\n' "$env_check" | grep '^WARN ' | sed 's/^WARN //' || true)"
[ -n "$warnings" ] && warn "$warnings"

failures="$(printf '%s\n' "$env_check" | grep '^FAIL ' | sed 's/^FAIL //' || true)"
[ -n "$failures" ] && die "$failures"

# --- запуск ------------------------------------------------------------------
say "Запускаю Zenit Watcher. Остановить — Ctrl+C."
exec "$PYTHON" -m app.main
