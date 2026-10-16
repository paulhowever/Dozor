"""
Скрипт замера — такой же код, как остальной.
По его цифрам принимаются решения, что чинить. Полгода важность мерилась в
отрыве от пайплайна и выглядела на 0.12 F1 хуже, чем работает бот; на этой
заниженной цифре строились планы.
"""

import importlib.util
import pathlib
import sys

from app.core.config import settings
from app.services import importance, relevance

REPO = pathlib.Path(__file__).resolve().parent.parent


def _load_script():
    spec = importlib.util.spec_from_file_location("evaluate", REPO / "scripts" / "evaluate.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["evaluate"] = module
    spec.loader.exec_module(module)
    return module


evaluate = _load_script()
# Заголовок про чужой клуб: ключевик «продлил контракт» есть, «Зенита» нет.
# Важность его пропускает, фильтр релевантности — нет.
NOT_OURS = "Педро Нету продлил контракт с «Челси» на шесть лет"
OURS = "Зенит официально подписал контракт с нападающим"


def test_the_sample_headlines_still_behave_as_the_test_assumes():
    """Иначе тест ниже проверяет не то, что думает."""
    assert importance.should_alert(NOT_OURS), "образец перестал проходить порог важности"
    assert not relevance.is_zenit_relevant(NOT_OURS), "образец стал релевантным"
    assert relevance.is_zenit_relevant(OURS) and importance.should_alert(OURS)


def test_importance_is_measured_through_the_filter():
    """
    Алерт уходит только по СОХРАНЁННОЙ новости, а сохраняется лишь прошедшая
    фильтр. Считать важность в отрыве значит записывать в ложные срабатывания
    заголовки, которых бот никогда не видел.
    """
    assert evaluate.alerts_as_the_bot_sends_them(OURS) is True
    assert evaluate.alerts_as_the_bot_sends_them(NOT_OURS) is False, (
        "заголовок не про «Зенит» не может дать алерт — его не сохранят"
    )


def test_the_reported_number_follows_the_alert_threshold(monkeypatch):
    """Порог один на весь репозиторий, замер обязан ходить по нему же."""
    monkeypatch.setattr(settings, "ALERT_MIN_LEVEL", 5)
    assert evaluate.alerts_as_the_bot_sends_them(OURS) is False


def test_weighted_scoring_respects_strata():
    """
    Вес строки — сколько строк корпуса она представляет. Расслоённую выборку
    размечают так: редкий класс целиком, частый — долей. Без веса метрика
    смещена в пользу редкого.

    Числа подобраны так, чтобы вес МЕНЯЛ ответ: одно верное срабатывание с
    весом 1 против одного ложного с весом 100. По весам precision ≈ 0.01, без
    них — 0.5. Тест на выборке без ложных был бы верен при любом коде.
    """
    rows = [
        {"title": OURS, "important": True, "weight": 1.0},
        # Тот же заголовок по другой ссылке, но размеченный как неважный:
        # для замера это ложное срабатывание с большим весом.
        {"title": OURS, "important": False, "weight": 100.0},
    ]
    result = evaluate.score(rows, "important", evaluate.alerts_as_the_bot_sends_them)
    assert result["weighted"] is True
    assert result["precision"] < 0.05, (
        f"вес не учтён: precision {result['precision']:.3f}, без весов получилось бы 0.5"
    )


def test_an_undefined_metric_is_not_reported_as_zero():
    """
    «F1 0.000» на выборке без положительных примеров читается как «всё плохо»,
    хотя мерить там нечего.
    """
    rows = [{"title": "Погода в Москве", "important": False, "weight": 1.0}]
    result = evaluate.score(rows, "important", evaluate.alerts_as_the_bot_sends_them)
    assert result["tp"] + result["fn"] == 0


def test_the_measurement_counts_one_vote_per_news(tmp_path):
    """
    Скрипт замера читал журнал оценок сырым, и заголовок входил в метрику
    столько раз, сколько раз по нему нажали. Важная новость получает две
    кнопки — под алертом и под блоком «Главное», — так что перекос доставался
    ровно важным: на боевых данных 41 строка против 26 новостей.
    """
    import json

    path = tmp_path / "feedback-2026-09-12.jsonl"
    path.write_text(
        "\n".join(
            json.dumps(r, ensure_ascii=False)
            for r in [
                {"url": "https://a.test/1", "title": OURS, "important": True},
                {"url": "https://a.test/1", "title": OURS, "important": True},
                {"url": "https://a.test/1", "title": OURS, "important": True},
                {"url": "https://a.test/2", "title": "Погода в Москве", "important": False},
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    rows = evaluate.load([str(path)])
    assert len(rows) == 2, f"одна новость — один голос, а загружено {len(rows)}"

    # И то же на уровне метрики: тройной вес у единственного важного заголовка
    # поднял бы recall на ровном месте.
    result = evaluate.score(rows, "important", evaluate.alerts_as_the_bot_sends_them)
    assert result["tp"] == 1.0, f"важный заголовок обязан войти один раз, вошёл {result['tp']}"


def test_evaluate_warns_on_mixed_origins(tmp_path, monkeypatch, capsys):
    """
    Слепые строки P-39 и кнопочные — две разные схемы отбора. Кнопки стоят
    только под тем, что правила уже назвали важным, и общая цифра по смеси
    меряет не правила, а то, где висели кнопки. Скрипт обязан сказать это вслух
    и отдельно напечатать цифру по одним слепым строкам.
    """
    import json

    def put(name, rows):
        path = tmp_path / name
        path.write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8"
        )
        return str(path)

    blind = put(
        "survey-2026-10-05.jsonl",
        [
            {
                "url": "https://a.test/b1",
                "title": OURS,
                "important": True,
                "relevant": True,
                "origin": "survey",
            },
            {
                "url": "https://a.test/b2",
                "title": "Зенит провёл открытую тренировку",
                "important": False,
                "relevant": True,
                "origin": "survey",
            },
        ],
    )
    buttons = put(
        "feedback-2026-10-05.jsonl",
        [
            {"url": "https://a.test/f1", "title": OURS, "important": True, "origin": "alert"},
        ],
    )

    monkeypatch.setattr(sys, "argv", ["evaluate.py", buttons, blind])
    evaluate.main()
    mixed = capsys.readouterr().out
    assert "смесь схем отбора, это не замер" in mixed, mixed
    survey_lines = [line for line in mixed.split("\n") if "только слепые" in line]
    assert len(survey_lines) == 1, f"нет отдельной строки по слепым:\n{mixed}"
    assert "размечено 2" in survey_lines[0], survey_lines[0]

    monkeypatch.setattr(sys, "argv", ["evaluate.py", blind])
    evaluate.main()
    pure = capsys.readouterr().out
    assert "смесь схем" not in pure, "одни слепые строки — не смесь"


def test_the_blind_line_does_not_report_an_undefined_metric_as_zero(tmp_path, monkeypatch, capsys):
    """
    Первые дни слепой разметки почти наверняка без единого «важно» на уровнях
    1–2. Строка по слепым обязана сказать «не определены», как report(), а не
    «F1 0.000»: ноль читается как «правила всё пропускают», а мерить ещё нечего.
    """
    import json

    def put(name, rows):
        path = tmp_path / name
        path.write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8"
        )
        return str(path)

    blind = put(
        "survey-2026-10-05.jsonl",
        [
            {
                "url": "https://a.test/b1",
                "title": "Зенит провёл открытую тренировку",
                "important": False,
                "relevant": True,
                "origin": "survey",
            },
        ],
    )
    buttons = put(
        "feedback-2026-10-05.jsonl",
        [
            {"url": "https://a.test/f1", "title": OURS, "important": True, "origin": "alert"},
        ],
    )
    monkeypatch.setattr(sys, "argv", ["evaluate.py", buttons, blind])
    evaluate.main()
    line = [s for s in capsys.readouterr().out.split("\n") if "только слепые" in s]
    assert len(line) == 1
    assert "не определены" in line[0] and "0.000" not in line[0], line[0]
