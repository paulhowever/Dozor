#!/usr/bin/env bash
# Выкатка на боевом сервере: обновить код, пересобрать, ДОКАЗАТЬ, что поехало.
#
#   scripts/deploy.sh           git pull, сборка, проверка
#   scripts/deploy.sh --check   только проверка того, что уже запущено
#
# Зачем скрипт, а не строчка в инструкции. 7 октября `docker compose up -d` без
# `--build` отрапортовал «Container Running» и оставил внутри старый код: код
# КОПИРУЕТСЯ в образ, и без пересборки его не обновляет ничто. Ловушку закрывает
# не память о флаге, а проверка содержимого контейнера после выкатки.
#
# Почему не реестр образов (P-43): замер 7 октября показал, что пересборка с
# новым кодом стоит 2–3 секунды и ~3 МБ диска — слой pip берётся из кеша. Цифры
# в docs/BASELINE.md.
#
# Проверка, которая считается доказательством, — три пункта, и каждый ловит
# своё:
#   1. файлы app/ и profiles/ в контейнере совпадают с рабочей копией по
#      sha256 — ловит выкатку без пересборки, в том числе правку словаря:
#      словари запечены в образ вместе с кодом;
#   2. контейнер жив, не перезапускался и пульс опроса сдвинулся после его
#      старта — ловит падение на старте, которое `restart: unless-stopped`
#      крутит по кругу, а снаружи это выглядит как тихий день;
#   3. пользователь контейнера может писать в базу и её каталог — ловит
#      «readonly database», которая падает на первой записи, а не при старте.
set -euo pipefail

# Корень репозитория — через git, а не через "$(dirname "$0")/..": при откате
# скрипт читается из main конвейером (`git show ... | bash -s`), $0 там равен
# "bash", и dirname уводил бы на каталог выше репозитория.
if [ -f "$0" ]; then cd "$(dirname "$0")"; fi
cd "$(git rev-parse --show-toplevel)"

CONTAINER=zenit-watcher
# Опрос стартует сразу при запуске процесса; три минуты — запас на медленный
# источник, а не ожидаемое время.
PULSE_TIMEOUT=${PULSE_TIMEOUT:-180}

fail() { echo "ПРОВАЛ: $*" >&2; exit 1; }

if [ "${1:-}" != "--check" ]; then
    git pull --ff-only
    docker compose up -d --build
fi

# Правка прямо на сервере уедет в образ и совпадёт с рабочей копией по хешам,
# то есть проверка её не заметит. В git её нет — следующий pull её либо
# сотрёт, либо упадёт. Говорим вслух.
if [ -n "$(git status --porcelain -- app profiles requirements.txt)" ]; then
    echo "ВНИМАНИЕ: в app/, profiles/ или requirements.txt незакоммиченные правки — они в образе, но не в git" >&2
fi

echo "== код в контейнере"
# Хеши считаются на хосте и сверяются внутри контейнера одним вызовом:
# sha256sum -c читает те же строки «хеш  путь», что выдаёт sha256sum.
git ls-files -z -- app profiles requirements.txt | xargs -0 sha256sum \
    | docker exec -i "$CONTAINER" sh -c 'cd /app && sha256sum -c --quiet' \
    || fail "код в контейнере не совпадает с $(git rev-parse --short HEAD) — образ не пересобран?"
echo "совпадает с $(git rev-parse --short HEAD)"

echo "== процесс и пульс"
started=$(docker inspect -f '{{.State.StartedAt}}' "$CONTAINER")
started_ts=$(date -d "$started" +%s)
restarts=$(docker inspect -f '{{.RestartCount}}' "$CONTAINER")
pulse() {
    docker exec "$CONTAINER" python -c '
import json
d = json.load(open("/app/data/alive.json"))
print(int(d.get("polled_at", 0)), int(d.get("committed_at", 0)))'
}
deadline=$(( $(date +%s) + PULSE_TIMEOUT ))
while :; do
    [ "$(docker inspect -f '{{.State.Running}}' "$CONTAINER")" = true ] \
        || fail "контейнер не работает: docker compose logs --tail=50 bot"
    [ "$(docker inspect -f '{{.RestartCount}}' "$CONTAINER")" = "$restarts" ] \
        || fail "контейнер перезапустился — падает на старте: docker compose logs --tail=50 bot"
    read -r polled committed < <(pulse 2>/dev/null || echo "0 0")
    [ "$polled" -gt "$started_ts" ] && break
    [ "$(date +%s)" -lt "$deadline" ] \
        || fail "за ${PULSE_TIMEOUT} с после старта ни одного опроса: docker compose logs --tail=50 bot"
    sleep 5
done
echo "опрос $(( $(date +%s) - polled )) с назад, процесс запущен $(( $(date +%s) - started_ts )) с назад"
# Отметка записи — не условие: при тихом потоке она законно стоит часами.
if [ "$committed" -gt 0 ]; then
    echo "последняя запись новостей $(( ($(date +%s) - committed) / 60 )) мин назад (справочно)"
fi

echo "== запись в базу"
docker exec "$CONTAINER" sh -c 'test -w /app/data/zenit.db && test -w /app/data' \
    || fail "пользователь контейнера ($(docker exec "$CONTAINER" id -u)) не может писать в data/ — HOST_UID в .env?"
echo "база и каталог доступны на запись"

echo "ВЫКАТКА ПРОВЕРЕНА: $(git rev-parse --short HEAD)"
