"""
Кадровые факты у соперников по РПЛ — блок «У соперников» в дайджесте (P-44).

Фильтр релевантности спрашивает «про „Зенит“ ли это», и кадровое у соперников
он отбрасывает правильно: замер 27 сентября — 257 таких новостей за 8 дней,
проходит ноль. А владельцу они нужны: смена тренера у прямого соперника — это
новость для болельщика «Зенита».

Решения владельца: только дайджест, отдельным блоком в конце, без алертов и
кнопок (27.09); только клубы РПЛ (11.10); не больше трёх строк на выпуск,
лишнее ждёт следующего (11.10). Только свершившееся: слухи и намерения сюда
не идут.

Факт — это клуб из rpl_clubs.txt, фраза из rival_facts.txt, ни одного слова
из rival_noise.txt (все три — файлы профиля) и ни одного глагола в будущем
времени.
Последнее — морфологией, а не словарём: по леммам «подписал» и «подпишет»
неразличимы, а «Альба подпишет контракт с „Родиной“» — ещё не факт.
"""

import logging
import os
import time
from functools import cache

from sqlalchemy import select, update

from app.core import profile
from app.core.constants import escape_attr, escape_html
from app.core.database import RivalNews
from app.services import dedup, relevance

# Решение владельца 11.10: блок не должен заслонять «Зенит».
MAX_LINES = 3

CLUBS_FILE = "rpl_clubs.txt"
FACTS_FILE = "rival_facts.txt"
NOISE_FILE = "rival_noise.txt"

log = logging.getLogger(__name__)


def reset_caches() -> None:
    """Для тестов, которые подменяют словари. Как relevance.reset_caches."""
    _phrases.cache_clear()


@cache
def _phrases(path: str) -> tuple:
    """
    Фразы словаря. Нет файла — пустой набор, и блок выключен: соперники — часть
    профиля, а не движка. Падать нельзя — is_fact зовётся из save_items, и
    FileNotFoundError терял бы всю пачку новостей, а не один блок.
    """
    if not os.path.exists(path):
        log.warning(f"Rival dictionary {path} not found; the rivals block is off")
        return ()
    lines = open(path, encoding="utf-8").read().splitlines()
    return tuple(
        relevance._phrase(line) for line in lines if line.strip() and not line.startswith("#")
    )


def _has_future_verb(title: str) -> bool:
    """«Подпишет», «возглавит», «будет назначен» — обещание, а не факт."""
    for word in relevance._TOKEN_RE.findall(title.lower()):
        tag = relevance._analyzer().parse(word)[0].tag
        if tag.POS == "VERB" and tag.tense == "futr":
            return True
    return False


def is_fact(title: str) -> bool:
    """Свершившийся кадровый факт у соперника по РПЛ, и не про «Зенит»."""
    if not title or relevance.is_relevant(title):
        return False
    lemmas = relevance.lemmatize(title)
    return (
        relevance._matches_any(lemmas, _phrases(profile.path(CLUBS_FILE)))
        and relevance._matches_any(lemmas, _phrases(profile.path(FACTS_FILE)))
        and not relevance._matches_any(lemmas, _phrases(profile.path(NOISE_FILE)))
        and not _has_future_verb(title)
    )


def _window_start(now: float | None) -> float:
    # Окно то же, что у новостей о «Зените»: соперники едут в том же выпуске.
    from app.services.digest import WINDOW_HOURS

    return (now if now is not None else time.time()) - WINDOW_HOURS * 3600


async def pending(session, now: float | None = None) -> list:
    """Не отправленные факты в окне дайджеста, старые первыми."""
    rows = await session.execute(
        select(RivalNews)
        .where(RivalNews.in_digest.is_(False), RivalNews.dt_detect_utc > _window_start(now))
        .order_by(RivalNews.dt_detect_utc)
    )
    return list(rows.scalars().all())


async def retire_stale(session, now: float | None = None) -> int:
    """Вышедшее из окна не уйдёт никогда — списать, как у новостей о «Зените»."""
    result = await session.execute(
        update(RivalNews)
        .where(RivalNews.in_digest.is_(False), RivalNews.dt_detect_utc <= _window_start(now))
        .values(in_digest=True)
    )
    return result.rowcount or 0


def block(rows: list, idf) -> tuple[list[str], list]:
    """
    Строки блока и все строки базы, которые он закрывает.

    Одно событие приходит из двух-трёх изданий («Спартак» продлил контракт с
    Барко — трижды за день), поэтому сначала склейка той же функцией, что у
    дубликатов «Зенита»; в блок идёт представитель группы, а помечаются
    отправленными все её участники. Группы сверх MAX_LINES ждут следующего
    выпуска целиком.
    """
    if not rows:
        return [], []
    groups = dedup.cluster(rows, idf, key=lambda row: row.title)[:MAX_LINES]
    lines = ["🔄 <b>У соперников</b>"]
    covered = []
    for group in groups:
        head = group[0]
        lines.append(
            f"• <a href='{escape_attr(head.url)}'>{escape_html(head.title)}</a> — {head.source}"
        )
        covered += group
    return lines, covered
