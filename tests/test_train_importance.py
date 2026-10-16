"""
Скрипт обучения P-17 — такой же код, как остальной.

Он пишет модель прямо в путь, который читает бот, поэтому его ворота — не
вежливость, а защита работающего канала от модели, обученной на перекошенных
данных.
"""

import importlib.util
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def _load_script():
    spec = importlib.util.spec_from_file_location(
        "train_importance", REPO / "scripts" / "train_importance.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["train_importance"] = module
    spec.loader.exec_module(module)
    return module


train_importance = _load_script()


def test_train_gate_counts_blind_rows_only(tmp_path, monkeypatch):
    """
    400 кнопочных строк, из них 80 важных, слепых нет — обучение отказывается.

    Кнопки стоят только под тем, что правила уже сочли важным: пропущенного
    словарём в таких данных нет по построению, а модель задумана ровно для
    него. Ворота считаются по слепым строкам; учиться скрипт по-прежнему
    будет на всём, что ему передали, — что брать в обучение, решает P-17.
    """
    corpus = tmp_path / "feedback-2026-10-05.jsonl"
    rows = [
        {
            "source": "Championat",
            "url": f"https://a.test/gate-{i}",
            "title": f"Зенит провёл тренировку {i}",
            "important": i < 80,
        }
        for i in range(400)
    ]
    corpus.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8"
    )

    # 300 эпох набору не нужны: проверяются ворота, а не обучение.
    trained = []

    def fake_train(rows, seed=0):
        trained.append(len(rows))
        return {}, 0.0

    monkeypatch.setattr(train_importance, "train", fake_train)
    out = tmp_path / "model.json"

    assert train_importance.main([str(corpus), "--out", str(out)]) == 1, (
        "обучение прошло ворота на одних кнопочных оценках"
    )
    assert not out.exists(), "модель записана, хотя слепых оценок нет"
    assert trained == []
