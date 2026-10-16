#!/usr/bin/env python
"""
Обучить модель важности на размеченном корпусе.

Логистическая регрессия на мешке лемм, чистый Python: ни torch, ни sklearn.
Для нескольких сотен коротких заголовков этого достаточно, а бот остаётся
лёгким — см. app/services/importance.py, там же объяснено, почему не BERT.

Что лежит в data/corpus:
    survey-*.jsonl              слепая разметка P-39 (origin "survey"): новость
                                выбрана по хешу ссылки, а не правилами
    feedback-*.jsonl            кнопки под алертом и «Главным» (origin "alert" и
                                "digest", прежние строки без origin): новость
                                уже выбрали правила
    feedback-recovered-*.jsonl  те же кнопочные оценки, возвращённые из канала
    labeled-*.jsonl             разметка чтением, сентябрь, не редакционная
    dedup-pairs-*.jsonl         пары для замера дедупликации, меток важности нет
    auto-*.jsonl                сырой автокорпус, меток нет

Запуск — с явным перечнем файлов; какие из них брать в обучение, решает P-17:
    .venv/bin/python scripts/train_importance.py ФАЙЛ [ФАЙЛ ...] [--out ПУТЬ] [--force]

Скрипт ОТКАЗЫВАЕТСЯ обучаться на малой выборке. Это не перестраховка: на
десятке положительных примеров модель запоминает конкретные фамилии, показывает
прекрасные метрики на своей же выборке и разваливается на живом потоке.

Ворота считаются только по слепым строкам. Кнопочные оценки стоят лишь под
тем, что правила уже назвали важным, и прогон по data/corpus/*.jsonl проходил
ворота на этих перекошенных данных, записывая модель прямо в путь, который
читает бот. Учится скрипт по-прежнему на всём, что ему передали.
"""

import argparse
import json
import math
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("BOT_TOKEN", "123456789:AAEtrainImportancePlaceholderXXXX")
os.environ.setdefault("TELEGRAM_CHANNEL", "@placeholder")

from app.services import corpus, importance, relevance  # noqa: E402
from app.services.survey import ORIGIN as BLIND_ORIGIN  # noqa: E402

# Минимумы, ниже которых обучение бессмысленно. Определены в сервисе — панель
# показывает по ним прогресс разметки, и двух источников правды быть не должно.
MIN_POSITIVES = importance.MIN_POSITIVES
MIN_EXAMPLES = importance.MIN_EXAMPLES

LEARNING_RATE = 0.5
EPOCHS = 300
L2 = 0.01


def load(patterns):
    """
    Одна новость — один голос, последняя оценка побеждает.

    Свой обход файлов давал новости, оценённой и под алертом, и под дайджестом,
    два-три голоса при обучении. Перекос не случайный: лишний вес получали
    именно важные — класс, который модель и должна научиться отличать.
    """
    return [r for r in corpus.load_labelled(patterns) if isinstance(r.get("important"), bool)]


def composition(rows) -> str:
    """
    Сколько меток какого происхождения. Без origin — прежние кнопочные
    строки и разметка чтением.
    """
    counts = {}
    for r in rows:
        key = r.get("origin") or "—"
        counts[key] = counts.get(key, 0) + 1
    order = [BLIND_ORIGIN, "alert", "digest", "—"]
    extra = sorted(k for k in counts if k not in order)
    return ", ".join(f"{k} {counts.get(k, 0)}" for k in order + extra)


def train(rows, seed=0):
    """Логистическая регрессия с L2. Возвращает (веса, смещение)."""
    data = [(importance.features(r["title"]), 1.0 if r["important"] else 0.0) for r in rows]
    weights, bias = {}, 0.0

    # Положительный класс редкий: без веса модель выучивает «всегда нет».
    positives = sum(1 for _, y in data if y)
    positive_weight = (len(data) - positives) / positives if positives else 1.0

    rng = random.Random(seed)
    order = list(range(len(data)))
    for _ in range(EPOCHS):
        rng.shuffle(order)
        for index in order:
            feats, y = data[index]
            z = bias + sum(weights.get(f, 0.0) for f in feats)
            prediction = 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, z))))
            error = (prediction - y) * (positive_weight if y else 1.0)
            bias -= LEARNING_RATE * error
            for f in feats:
                current = weights.get(f, 0.0)
                weights[f] = current - LEARNING_RATE * (error + L2 * current)

    return {f: round(w, 6) for f, w in weights.items() if abs(w) > 1e-4}, round(bias, 6)


def evaluate(rows, predict):
    tp = fp = fn = 0
    for r in rows:
        guess, truth = predict(r["title"]), r["important"]
        tp += guess and truth
        fp += guess and not truth
        fn += not guess and truth
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return precision, recall, f1


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("corpus", nargs="+")
    ap.add_argument("--out", default=importance.MODEL_PATH)
    ap.add_argument("--force", action="store_true", help="обучить вопреки нехватке данных")
    args = ap.parse_args(argv)

    rows = load(args.corpus)
    positives = sum(1 for r in rows if r["important"])
    print(f"Размечено примеров: {len(rows)}, из них важных: {positives}")
    print(f"Состав по происхождению: {composition(rows)}")

    blind = [r for r in rows if r.get("origin") == BLIND_ORIGIN]
    blind_positives = sum(1 for r in blind if r["important"])
    print(
        f"В воротах (только слепые): {len(blind)}/{MIN_EXAMPLES}, "
        f"важных {blind_positives}/{MIN_POSITIVES}"
    )

    if (blind_positives < MIN_POSITIVES or len(blind) < MIN_EXAMPLES) and not args.force:
        print(
            f"\nОтказываюсь обучать: нужно минимум {MIN_EXAMPLES} слепых примеров и "
            f"{MIN_POSITIVES} положительных среди них.\n"
            "На меньшем модель запоминает фамилии из выборки и разваливается\n"
            "на живом потоке. Кнопочные оценки в ворота не входят: кнопка стоит\n"
            "только под тем, что правила уже сочли важным. Размечайте вслепую —\n"
            "/label в личке с ботом. Обучить вопреки — флаг --force."
        )
        return 1

    # Базовая точка отсчёта: правила на тех же данных.
    rules = evaluate(rows, relevance.alerts_by_rules_only)
    print(f"Правила:  precision {rules[0]:.3f}  recall {rules[1]:.3f}  F1 {rules[2]:.3f}")

    weights, bias = train(rows)
    model = {
        "weights": weights,
        "bias": bias,
        "threshold": importance.DEFAULT_PROBABILITY,
        "trained_on": len(rows),
        "positives": positives,
    }
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(model, f, ensure_ascii=False, indent=1, sort_keys=True)

    importance.MODEL_PATH = args.out
    importance.reset_model_cache()
    model_scores = evaluate(rows, importance.should_alert)
    print(
        f"С моделью: precision {model_scores[0]:.3f}  recall {model_scores[1]:.3f}  F1 {model_scores[2]:.3f}"
    )
    print(f"\nМодель сохранена: {args.out} ({len(weights)} признаков)")
    print("ВНИМАНИЕ: метрики выше посчитаны на обучающей выборке и завышены.")
    print("Настоящую оценку даст свежий корпус, собранный после обучения.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
