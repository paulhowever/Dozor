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
    assert evaluate.alerts_as_the_bot_sends_them(NOT_OURS) is False, \
        "заголовок не про «Зенит» не может дать алерт — его не сохранят"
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
        f"вес не учтён: precision {result['precision']:.3f}, "
        f"без весов получилось бы 0.5")
def test_an_undefined_metric_is_not_reported_as_zero():
    """
    «F1 0.000» на выборке без положительных примеров читается как «всё плохо»,
    хотя мерить там нечего.
    """
    rows = [{"title": "Погода в Москве", "important": False, "weight": 1.0}]
    result = evaluate.score(rows, "important", evaluate.alerts_as_the_bot_sends_them)
    assert result["tp"] + result["fn"] == 0
