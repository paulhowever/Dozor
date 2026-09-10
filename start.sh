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

# Разбираем .env тем же кодом, что и приложение. Ручной grep обходился
# кавычками (TELEGRAM_CHANNEL="https://t.me/x" не ловился как ссылка) и
# спотыкался о пробелы вокруг «=».
env_check="$("$PYTHON" - <<'PY'
from dotenv import dotenv_values

values = dotenv_values(".env")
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

for line in warnings:
    print(f"WARN {line}")
for line in problems:
    print(f"FAIL {line}")
PY
)"

# `|| true` обязателен: без совпадений grep возвращает 1, а set -e тогда молча
# убивает скрипт — причём ровно до того, как будет напечатана сама ошибка.
warnings="$(printf '%s\n' "$env_check" | grep '^WARN ' | sed 's/^WARN //' || true)"
[ -n "$warnings" ] && warn "$warnings"

failures="$(printf '%s\n' "$env_check" | grep '^FAIL ' | sed 's/^FAIL //' || true)"
[ -n "$failures" ] && die "$failures"

# --- запуск ------------------------------------------------------------------
say "Запускаю Zenit Watcher. Остановить — Ctrl+C."
exec "$PYTHON" -m app.main
