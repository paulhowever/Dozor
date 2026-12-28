#!/usr/bin/env python
"""
Померить текущие правила на размеченном корпусе.

Это бейзлайн, с которым надо сравнивать любую будущую модель. Без него нельзя
сказать, помогла она или навредила.

Запуск:
    .venv/bin/python scripts/evaluate.py data/corpus/2026-09-09.jsonl
    .venv/bin/python scripts/evaluate.py data/corpus/*.jsonl --errors 20

Печатает precision / recall / F1 отдельно для релевантности и важности, а
также сами ошибки — по ним видно, что чинить.
"""

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("BOT_TOKEN", "123456789:AAEevaluatePlaceholderTokenXXXXXXX")
os.environ.setdefault("TELEGRAM_CHANNEL", "@placeholder")

from app.services import corpus, importance, relevance  # noqa: E402
from app.services.survey import ORIGIN as BLIND_ORIGIN  # noqa: E402


def alerts_as_the_bot_sends_them(title: str) -> bool:
    """
    Уйдёт ли по этому заголовку мгновенный алерт на самом деле.

    Раньше важность мерилась одной importance.should_alert — в отрыве от
    пайплайна. Но алерт шлётся только по СОХРАНЁННОЙ новости, а сохраняется
    лишь прошедшая фильтр релевантности. В результате в ложные срабатывания
    попадали заголовки вроде «Педро Нету продлил контракт с „Челси"», которых
    бот никогда не видел: 53 алерта вместо 40, precision 0.470 вместо 0.625.

    С 9 по 12 сентября 2026 мы считали важность хуже, чем она есть, и по этой
    заниженной цифре решали, что чинить. Меряем то, что работает.
    """
    return relevance.is_relevant(title) and importance.should_alert(title)


def load(paths):
    """
    Читаем через общий загрузчик: одна новость — один голос.

    Раньше здесь был свой обход файлов, и журнал оценок владельца читался
    сырым. Важная новость получает две кнопки — под алертом и под блоком
    «Главное», — и на боевых данных это давало 41 строку против 26 новостей.
    Заголовок входил в метрику по нескольку раз, причём перекос доставался
    ровно важным.
    """
    return corpus.load_labelled(paths)


def origins(rows) -> dict:
    """
    Сколько размеченных строк какого происхождения. Без origin — прежние
    кнопочные строки и разметка чтением.
    """
    counts = {}
    for r in rows:
        if isinstance(r.get("important"), bool) or isinstance(r.get("relevant"), bool):
            key = r.get("origin") or "—"
            counts[key] = counts.get(key, 0) + 1
    return counts


def score(rows, label_key, predict):
    """
    Считаем по размеченным строкам; неразмеченные пропускаем.

    У строки может стоять `weight` — сколько строк корпуса она представляет.
    Так размечают расслоённую выборку: редкий класс берут целиком, частый —
    долей, и без веса метрика окажется смещённой в пользу редкого. Без поля
    вес равен единице, то есть сплошная разметка считается как раньше.
    """
    labeled = [r for r in rows if isinstance(r.get(label_key), bool)]
    tp = fp = fn = tn = 0.0
    errors = {"fp": [], "fn": []}

    for r in labeled:
        truth = r[label_key]
        guess = predict(r["title"])
        w = float(r.get("weight", 1.0))
        if guess and truth:
            tp += w
        elif guess and not truth:
            fp += w
            errors["fp"].append(r)
        elif not guess and truth:
            fn += w
            errors["fn"].append(r)
        else:
            tn += w

    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {
        "labeled": len(labeled),
        "positives": tp + fn,
        "weighted": any(r.get("weight", 1.0) != 1.0 for r in labeled),
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "precision": precision,
        "recall": recall,
        "f1": f1,
        "errors": errors,
    }


def report(name, s, show_errors):
    print(f"\n=== {name} ===")
    if not s["labeled"]:
        print("  нет размеченных строк — проставьте метки в корпусе")
        return
    weighted = " (с весами страт)" if s["weighted"] else ""
    print(f"  размечено: {s['labeled']}  (положительных: {s['positives']:.0f}){weighted}")
    print(f"  TP {s['tp']:.0f}   FP {s['fp']:.0f}   FN {s['fn']:.0f}   TN {s['tn']:.0f}")
    if not s["positives"]:
        # Ноль положительных — метрика не определена, а не равна нулю. Печатать
        # «F1 0.000» здесь значит соврать: делить не на что.
        print("  положительных в выборке нет — precision/recall/F1 не определены")
        print(f"  можно сказать одно: ложных срабатываний {s['fp']:.0f}")
    else:
        print(f"  precision {s['precision']:.3f}   recall {s['recall']:.3f}   F1 {s['f1']:.3f}")

    for kind, title in (
        ("fp", "Ложные срабатывания (лишнее пропустили)"),
        ("fn", "Пропуски (нужное отбросили)"),
    ):
        rows = s["errors"][kind]
        if not rows:
            continue
        print(f"\n  {title}: {len(rows)}")
        for r in rows[:show_errors]:
            print(f"    [{r['source']}] {r['title'][:88]}")
        if len(rows) > show_errors:
            print(f"    … ещё {len(rows) - show_errors}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("corpus", nargs="+", help="файлы .jsonl (можно с масками)")
    ap.add_argument(
        "--errors", type=int, default=10, help="сколько ошибок печатать (по умолчанию 10)"
    )
    args = ap.parse_args()

    rows = load(args.corpus)
    print(f"Строк в корпусе: {len(rows)}")

    unlabeled = sum(1 for r in rows if not isinstance(r.get("relevant"), bool))
    if unlabeled:
        print(f"Без метки relevant: {unlabeled}")

    # Слепые строки P-39 выбраны по хешу ссылки, кнопочные — правилами: кнопка
    # стоит только под тем, что правила уже сочли важным. Общая цифра по такой
    # смеси меряет не правила, а то, где висели кнопки.
    counts = origins(rows)
    print("Состав по происхождению: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    mixed = BLIND_ORIGIN in counts and len(counts) > 1
    if mixed:
        print(
            f"⚠️  смесь схем отбора, это не замер: слепые строки ({BLIND_ORIGIN}) "
            f"смешаны с метками другого происхождения"
        )

    report(
        "РЕЛЕВАНТНОСТЬ (про Зенит?)",
        score(rows, "relevant", relevance.is_relevant),
        args.errors,
    )
    report(
        "ВАЖНОСТЬ (слать алерт?)",
        score(rows, "important", alerts_as_the_bot_sends_them),
        args.errors,
    )

    # Та же важность, но в отрыве от фильтра: полезно при разборе словаря
    # важности, вредно как итоговая цифра. Печатается одной строкой, чтобы её
    # нельзя было принять за главную.
    isolated = score(rows, "important", importance.should_alert)
    print(
        f"\n  справочно, важность без фильтра релевантности: "
        f"precision {isolated['precision']:.3f}  recall {isolated['recall']:.3f}  "
        f"F1 {isolated['f1']:.3f}"
    )
    print("  (эта цифра ниже: в неё попадают заголовки, которые бот и так не сохраняет)")

    if mixed:
        blind = score(
            [r for r in rows if r.get("origin") == BLIND_ORIGIN],
            "important",
            alerts_as_the_bot_sends_them,
        )
        head = (
            f"\n  важность, только слепые ({BLIND_ORIGIN}): размечено {blind['labeled']}, "
            f"положительных {blind['positives']:.0f}, "
        )
        # То же правило, что в report(): без положительных метрика не
        # определена, а не равна нулю. В первые дни слепой разметки это
        # обычный случай, и «F1 0.000» читалось бы как приговор правилам.
        if not blind["positives"]:
            print(head + "precision/recall/F1 не определены")
        else:
            print(
                head + f"precision {blind['precision']:.3f}  "
                f"recall {blind['recall']:.3f}  F1 {blind['f1']:.3f}"
            )

    print("\nЭто бейзлайн правил. Любая модель должна сравниваться с ним,")
    print("а не с ощущением «стало лучше».")


if __name__ == "__main__":
    main()
