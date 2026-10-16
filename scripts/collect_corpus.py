#!/usr/bin/env python
"""
Собрать заголовки со всех источников в файл для ручной разметки.

Разметка нужна раньше любого ML: без неё нельзя сказать, стало лучше или хуже.
Сохраняются ВСЕ заголовки, а не только прошедшие фильтр, — иначе в выборке не
будет пропусков (то, что фильтр ошибочно отбросил), и recall не посчитать.

Запуск:
    .venv/bin/python scripts/collect_corpus.py
    .venv/bin/python scripts/collect_corpus.py --out data/corpus/my.jsonl

Скрипт дописывает в файл, пропуская уже собранные ссылки, поэтому его можно
гонять несколько раз за разные дни и копить выборку.
"""

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("BOT_TOKEN", "123456789:AAEcollectCorpusPlaceholderTokenXXX")
os.environ.setdefault("TELEGRAM_CHANNEL", "@placeholder")

from app.services.parser.championat import ChampionatParser  # noqa: E402
from app.services.parser.sovsport import SovsportParser  # noqa: E402
from app.services.parser.sport24 import Sport24Parser  # noqa: E402
from app.services.parser.sportexpress import SportExpressParser  # noqa: E402
from app.services.parser.sportsdaily import SportsdailyParser  # noqa: E402
from app.services.parser.sportsru import SportsRuParser  # noqa: E402

SOURCES = [
    ("Championat", ChampionatParser),
    ("SportExpress", SportExpressParser),
    ("SportsRu", SportsRuParser),
    ("Sport24", Sport24Parser),
    ("Sportsdaily", SportsdailyParser),
    ("Sovsport", SovsportParser),
]


def load_seen(path):
    if not os.path.exists(path):
        return set()
    seen = set()
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                seen.add(json.loads(line)["url"])
    return seen


async def collect():
    rows = []
    for name, cls in SOURCES:
        try:
            items = await cls().poll()
            print(f"  {name:<14} {len(items):>3}")
            for url, title, dt in items:
                rows.append(
                    {
                        "source": name,
                        "url": url,
                        "title": title,
                        "published": dt.astimezone(timezone.utc).isoformat(),
                        # Проставляется руками: true / false.
                        "relevant": None,  # новость про ФК «Зенит»?
                        "important": None,  # заслуживает мгновенного алерта?
                    }
                )
        except Exception as e:
            print(f"  {name:<14} ОШИБКА: {e}")
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--out", default=None, help="куда писать (по умолчанию data/corpus/<дата>.jsonl)"
    )
    args = ap.parse_args()

    # Тот же файл, куда пишет боевой сборщик (app/services/corpus.py): сырое
    # отдельно от размеченного. Размеченные выборки лежат рядом как
    # labeled-<дата>.jsonl, и дописывать в них сырьё нельзя — однажды так уже
    # затесались 33 строки без меток.
    out = args.out or os.path.join(
        "data", "corpus", f"auto-{datetime.now(timezone.utc):%Y-%m-%d}.jsonl"
    )
    os.makedirs(os.path.dirname(out), exist_ok=True)

    print("Опрашиваю источники:")
    rows = asyncio.run(collect())

    seen = load_seen(out)
    added = 0
    with open(out, "a", encoding="utf-8") as f:
        for row in rows:
            if row["url"] in seen:
                continue
            seen.add(row["url"])
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
            added += 1

    print(f"\nСобрано {len(rows)}, новых {added}. Файл: {out}")
    print(f"Всего в файле: {len(seen)}")
    print("\nДальше: проставить relevant/important и запустить")
    print(f"    .venv/bin/python scripts/evaluate.py {out}")


if __name__ == "__main__":
    main()
