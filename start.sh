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

# Зависимости переустанавливаем только когда requirements.txt поменялся:
# сверяем его хеш с сохранённым от прошлой установки.
STAMP="$VENV/.requirements-hash"
CURRENT="$(shasum requirements.txt | cut -d' ' -f1)"
if [ ! -f "$STAMP" ] || [ "$(cat "$STAMP")" != "$CURRENT" ]; then
    say "Ставлю зависимости..."
    "$PYTHON" -m pip install --quiet --upgrade pip
    "$PYTHON" -m pip install --quiet -r requirements.txt || die "Не удалось поставить зависимости."
    echo "$CURRENT" > "$STAMP"
fi

# --- настройки ---------------------------------------------------------------
if [ ! -f .env ]; then
    cp .env.example .env
    die "Создал .env из примера. Впишите BOT_TOKEN и TELEGRAM_CHANNEL и запустите снова."
fi

missing=""
for key in BOT_TOKEN TELEGRAM_CHANNEL; do
    value="$(grep -E "^${key}=" .env | head -1 | cut -d= -f2- || true)"
    [ -z "$value" ] && missing="$missing $key"
done
[ -n "$missing" ] && die "В .env не заполнено:$missing"

if grep -qE '^TELEGRAM_CHANNEL=https?://' .env; then
    die "TELEGRAM_CHANNEL должен быть вида @channel или числовой chat_id, а не ссылка."
fi

grep -qE '^ADMIN_IDS=.+' .env || warn "ADMIN_IDS пуст — команда /admin работать не будет."

# --- запуск ------------------------------------------------------------------
say "Запускаю Zenit Watcher. Остановить — Ctrl+C."
exec "$PYTHON" -m app.main
