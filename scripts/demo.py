#!/usr/bin/env python
"""
Показать работу Дозора без Telegram: ни токена, ни сети, ни корпуса.

Запуск:
    .venv/bin/python scripts/demo.py

Идут настоящие стадии: сохранение пачки (BaseParser.save_items — фильтр
релевантности, важность, факты у соперников, мгновенные алерты) и выпуск
(DigestService.generate_digest — склейка дублей и сборка текста). Подменено
одно: вместо бота Telegram сообщения собирает TerminalBot, и они печатаются.

Заголовки — profiles/demo/headlines.json, всё в них выдумано: клуб, лига, люди,
издания. `history` — прежняя лента: без сотни заголовков веса IDF бессмысленны,
и склейка на такой базе выключена (dedup.MIN_IDF_DOCS).

База, корпус и пульс пишутся во временный каталог, .env не читается.
"""

import asyncio
import html
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PROFILE_DIR = ROOT / "profiles" / "demo"
HEADLINES = PROFILE_DIR / "headlines.json"


def isolate(workdir: str) -> None:
    """
    Отвязать запуск от настроек и данных владельца. До первого импорта app.*:
    Settings и движок базы создаются при импорте.

    Окружение чистится целиком, а не дополняется: в оболочке может быть
    экспортирован боевой токен или другой порог, и демо показало бы не то, что
    описано в README. Рабочий каталог — временный: корпус и обученная модель
    важности ищутся по путям от него.
    """
    system = {k: os.environ[k] for k in ("PATH", "HOME", "SYSTEMROOT") if k in os.environ}
    os.environ.clear()
    os.environ.update(
        system,
        ENV_FILE=os.devnull,
        BOT_TOKEN="123456789:AAEdemoPlaceholderTokenXXXXXXXXXXXXX",
        TELEGRAM_CHANNEL="@placeholder",
        PROFILE_DIR=str(PROFILE_DIR),
        DATA_DIR=workdir,
        LOG_DIR=workdir,
        ENABLE_CORPUS_RECORDING="false",
    )
    os.chdir(workdir)


class TerminalBot:
    """Вместо Telegram: сообщения складываются в список."""

    def __init__(self):
        self.messages = []

    async def send_message(self, chat_id, text, **kwargs):
        self.messages.append(html.unescape(re.sub(r"<[^>]+>", "", text)))


def show(message: str) -> None:
    for line in message.splitlines():
        print(f"  │ {line}".rstrip())
    print()


async def run(data: dict) -> int:
    from sqlalchemy import select

    from app.core.database import NewsItem, RivalNews, async_session, engine, init_db
    from app.services import alerts, digest
    from app.services.parser.base import BaseParser

    class DemoSource(BaseParser):
        async def poll(self):
            return []

    bot = TerminalBot()
    alerts.bot = digest.bot = bot
    now = datetime.now(timezone.utc)
    fresh = [(f"https://example.com/demo/{n}", h) for n, h in enumerate(data["headlines"])]
    sources = sorted({h["source"] for _, h in fresh})

    await init_db()
    try:
        # Прежняя лента: уже отправлена, нужна весам IDF. Источники в ней те
        # же — иначе первая пачка считалась бы холодным стартом, без алертов.
        async with async_session() as session:
            for n, title in enumerate(data["history"]):
                seen = (now - timedelta(days=2, minutes=n)).timestamp()
                session.add(
                    NewsItem(
                        url=f"https://example.com/history/{n}",
                        source=sources[n % len(sources)],
                        title=title,
                        dt_pub_utc=seen,
                        dt_detect_utc=seen,
                        in_digest=True,
                    )
                )
            await session.commit()

        parser = DemoSource()
        for source in sources:
            await parser.save_items(
                source,
                [
                    (url, h["title"], now - timedelta(minutes=h["minutes_ago"]))
                    for url, h in fresh
                    if h["source"] == source
                ],
            )

        async with async_session() as session:
            ours = set((await session.execute(select(NewsItem.url))).scalars())
            rivals = set((await session.execute(select(RivalNews.url))).scalars())

        marks = {url: "✓" if url in ours else "↔" if url in rivals else "✗" for url, _ in fresh}
        count = list(marks.values()).count
        print(
            f"1. Фильтр: заголовков {len(fresh)} — про «Астероид» {count('✓')}, "
            f"кадровое у соперников {count('↔')}, отсеяно {count('✗')}\n"
        )
        for mark in "✓↔✗":
            for url, h in fresh:
                if marks[url] == mark:
                    print(f"  {mark} {h['title']} — {h['source']}")
        print()

        alerted, bot.messages = bot.messages, []
        print(f"2. Срочное: мгновенных алертов {len(alerted)}")
        print("   (алерт уходит сразу, поэтому об одной истории их может быть два;")
        print("   склейка работает в дайджесте)\n")
        for message in alerted:
            show(message)

        # force: демо запускают в любое время, а ночью автовыпуск молчит.
        outcome = await digest.DigestService().generate_digest(force=True)
        print("3. Дайджест: дубли склеены, рядом — кто ещё написал\n")
        for message in bot.messages:
            show(message)
    finally:
        await engine.dispose()

    print("Чего здесь нет: источники не опрашивались (RSS и HTML), в Telegram ничего не")
    print("ушло, обученная модель важности не подключалась — уровни считают правила.")
    return 0 if outcome is digest.DigestOutcome.SENT and alerted else 1


def main() -> int:
    data = json.loads(HEADLINES.read_text(encoding="utf-8"))
    print("Все заголовки, клубы, люди и издания в этом демо выдуманы.")
    print("Стадии настоящие, профиль — profiles/demo/.\n")
    home = os.getcwd()
    with tempfile.TemporaryDirectory() as workdir:
        isolate(workdir)
        try:
            return asyncio.run(run(data))
        finally:
            # Windows не удалит каталог, в котором стоит процесс.
            os.chdir(home)


if __name__ == "__main__":
    sys.exit(main())
