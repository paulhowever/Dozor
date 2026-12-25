#!/usr/bin/env python
"""
Померить правила по меткам, в которых нет текстов.

Заголовки изданий в репозиторий не входят, поэтому метка хранится рядом с
SHA-256 заголовка: файл можно опубликовать, а пересчитать цифру сможет тот, у
кого есть сами заголовки. Формат — docs/LABELS.md.

Запуск:
    .venv/bin/python scripts/score_labels.py
    .venv/bin/python scripts/score_labels.py --labels data/labels.jsonl \\
        --corpus 'data/corpus/*.jsonl'

Печатает F1 со знаменателем и 95% интервал бутстрэпом, а также метки, для
которых в корпусе нет заголовка, и повторы. Меток нет — «no labels» и выход 0.
"""

import argparse
import glob
import hashlib
import json
import os
import random
import re
import sys
from typing import NamedTuple

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(HERE), HERE]

os.environ.setdefault("BOT_TOKEN", "123456789:AAEscoreLabelsPlaceholderTokenXXX")
os.environ.setdefault("TELEGRAM_CHANNEL", "@placeholder")

# Счёт и определение «уйдёт алерт» — из evaluate.py: второй формулы F1 и
# второго «что делает бот» здесь быть не должно.
import evaluate  # noqa: E402

from app.services import corpus, relevance  # noqa: E402
from app.services.parser.base import BaseParser  # noqa: E402

DEFAULT_LABELS = "data/labels.jsonl"
DEFAULT_CORPUS = "data/corpus/*.jsonl"

RESAMPLES = 2000
SEED = 20260911

TASKS = (
    ("relevant", "Релевантность (про предмет профиля?)", relevance.is_relevant),
    ("important", "Важность (слать алерт?)", evaluate.alerts_as_the_bot_sends_them),
)
SHA256 = re.compile(r"[0-9a-f]{64}")


class BadLabels(ValueError):
    """Строка файла меток не по формату."""


class Labels(NamedTuple):
    rows: dict  # sha256 -> строка файла
    repeated: int
    changed: int


class Interval(NamedTuple):
    low: float
    high: float
    undefined: int  # перевыборок без положительных


def title_hash(title: str) -> str:
    """SHA-256 заголовка в том виде, в каком его сохраняет бот."""
    return hashlib.sha256(BaseParser.clean_title(title).encode("utf-8")).hexdigest()


def _checked(line: str) -> dict:
    try:
        row = json.loads(line)
    except ValueError as e:
        raise BadLabels("не JSON") from e
    if not isinstance(row, dict):
        raise BadLabels("не объект JSON")
    if not isinstance(row.get("sha256"), str) or not SHA256.fullmatch(row["sha256"]):
        raise BadLabels("sha256 — это 64 строчные шестнадцатеричные цифры")
    given = [key for key, _, _ in TASKS if key in row]
    if not given or not all(isinstance(row[key], bool) for key in given):
        raise BadLabels("нужна метка relevant или important: true либо false")
    weight = row.get("weight", 1)
    if isinstance(weight, bool) or not isinstance(weight, (int, float)) or not 0 < weight < 1e9:
        raise BadLabels("weight — число больше нуля")
    return row


def load_labels(path: str) -> Labels:
    """
    Прочитать метки: один заголовок — один голос, последняя метка побеждает,
    как в corpus.load_labelled. Строка не по формату останавливает счёт:
    пропущенная молча, она сдвинула бы цифру.
    """
    rows, repeated, changed = {}, 0, 0
    if not os.path.exists(path):
        return Labels(rows, repeated, changed)
    with open(path, encoding="utf-8") as f:
        for number, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                row = _checked(line)
            except BadLabels as e:
                raise BadLabels(f"{path}, строка {number}: {e}") from e
            before = rows.get(row["sha256"])
            if before is not None:
                repeated += 1
                changed += any(before.get(key) != row.get(key) for key, _, _ in TASKS)
            rows[row["sha256"]] = row
    return Labels(rows, repeated, changed)


def titles_by_hash(patterns) -> dict:
    """
    Заголовки корпуса по хешу. Один заголовок по двум ссылкам — одна запись.

    Рядом с корпусом бот пишет и журналы, где заголовка нет (итоги дня), —
    такие строки пропускаются.
    """
    paths = [path for pattern in patterns for path in sorted(glob.glob(pattern))]
    titles = [row["title"] for row in corpus.load_labelled(paths) if row.get("title")]
    return {title_hash(title): title for title in titles}


def bootstrap(rows, label_key: str, predict) -> Interval | None:
    """
    95% интервал F1: перевыборка размеченных заголовков с возвращением.

    Перевыборка без единого положительного F1 не имеет — такие считаются
    отдельно, а не нулём: то же правило, что у evaluate.report.
    """
    rng = random.Random(SEED)
    values, undefined = [], 0
    for _ in range(RESAMPLES):
        result = evaluate.score(rng.choices(rows, k=len(rows)), label_key, predict)
        if result["positives"]:
            values.append(result["f1"])
        else:
            undefined += 1
    if not values:
        return None
    values.sort()
    last = len(values) - 1
    return Interval(values[round(0.025 * last)], values[round(0.975 * last)], undefined)


def report(name: str, rows, label_key: str, predict) -> None:
    # Правила детерминированы, а перевыборка спрашивает один заголовок тысячи раз.
    verdicts = {r["title"]: predict(r["title"]) for r in rows}
    s = evaluate.score(rows, label_key, verdicts.__getitem__)
    weighted = " (с весами страт)" if s["weighted"] else ""
    print(f"\n{name}")
    print(f"  размечено {s['labeled']}, положительных {s['positives']:g}{weighted}")
    print(f"  TP {s['tp']:g}   FP {s['fp']:g}   FN {s['fn']:g}   TN {s['tn']:g}")
    if not s["positives"]:
        print("  F1 не определён: положительных в выборке нет")
        return
    top = 2 * s["tp"]
    print(f"  F1 {s['f1']:.3f} = {top:g}/{top + s['fp'] + s['fn']:g}   (2·TP / (2·TP + FP + FN))")
    interval = bootstrap(rows, label_key, verdicts.__getitem__)
    print(
        f"  95% ДИ {interval.low:.2f} – {interval.high:.2f}   "
        f"(бутстрэп: {RESAMPLES} перевыборок, seed {SEED})"
    )
    if interval.undefined:
        print(f"  перевыборок без положительных, в интервал не вошли: {interval.undefined}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--labels", default=DEFAULT_LABELS, help=f"по умолчанию {DEFAULT_LABELS}")
    ap.add_argument(
        "--corpus",
        nargs="+",
        default=[DEFAULT_CORPUS],
        help=f"файлы .jsonl с заголовками, можно маской; по умолчанию {DEFAULT_CORPUS}",
    )
    args = ap.parse_args(argv)

    try:
        labels = load_labels(args.labels)
    except BadLabels as e:
        print(f"Метки не по формату: {e}")
        return 2
    if not labels.rows:
        print(f"no labels — меток нет ({args.labels}), считать нечего")
        return 0

    titles = titles_by_hash(args.corpus)
    rows = [
        {**row, "title": titles[sha], "source": "-"}
        for sha, row in labels.rows.items()
        if sha in titles
    ]
    print(f"Меток: {len(labels.rows)}; заголовков в корпусе: {len(titles)}")
    if labels.repeated:
        print(f"повторов: {labels.repeated}, из них с другой меткой: {labels.changed}")
    if len(rows) < len(labels.rows):
        print(
            f"нет в корпусе: {len(labels.rows) - len(rows)} из {len(labels.rows)} — в счёт не вошли"
        )
    if not rows:
        print("ни одной метке не нашлось заголовка: проверьте --corpus")
        return 1

    for key, name, predict in TASKS:
        labelled = [r for r in rows if key in r]
        if labelled:
            report(name, labelled, key, predict)
    return 0


if __name__ == "__main__":
    sys.exit(main())
