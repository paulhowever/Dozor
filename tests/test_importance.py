"""
Тесты прослойки важности.

Через неё проходит решение «слать ли мгновенный алерт», то есть каждое
сообщение в канале. Главное требование — отказ модели не должен ничего
ломать: правила обязаны работать всегда.
"""
import json

import pytest

from app.services import importance, relevance


@pytest.fixture(autouse=True)
def _reset_model(tmp_path, monkeypatch):
    """Каждый тест начинает без загруженной модели."""
    monkeypatch.setattr(importance, "MODEL_PATH", str(tmp_path / "importance.json"))
    importance.reset_model_cache()
    yield
    importance.reset_model_cache()


def _write_model(monkeypatch, tmp_path, weights, bias=0.0, threshold=0.5):
    path = tmp_path / "importance.json"
    path.write_text(
        json.dumps({"weights": weights, "bias": bias, "threshold": threshold,
                    "trained_on": 500, "positives": 100}),
        encoding="utf-8",
    )
    monkeypatch.setattr(importance, "MODEL_PATH", str(path))
    importance.reset_model_cache()


# ---------- без модели работают правила ----------

def test_without_model_falls_back_to_rules():
    assert importance.model_probability("Зенит подписал контракт") is None
    score, _ = importance.score("Зенит официально подписал контракт с нападающим")
    assert score == 4
    assert importance.should_alert("Зенит официально подписал контракт с нападающим") is True


def test_without_model_routine_news_is_not_alerted():
    assert importance.should_alert("В Зените рассказали о погоде на стадионе") is False


def test_broken_model_file_does_not_break_scoring(tmp_path, monkeypatch):
    """Битый файл модели не должен ронять бота — алерты идут по правилам."""
    path = tmp_path / "importance.json"
    path.write_text("{ это не json", encoding="utf-8")
    monkeypatch.setattr(importance, "MODEL_PATH", str(path))
    importance.reset_model_cache()

    assert importance.model_probability("Зенит подписал контракт") is None
    assert importance.should_alert("Зенит официально подписал контракт") is True


def test_model_without_weights_is_rejected(tmp_path, monkeypatch):
    path = tmp_path / "importance.json"
    path.write_text(json.dumps({"bias": 1.0}), encoding="utf-8")
    monkeypatch.setattr(importance, "MODEL_PATH", str(path))
    importance.reset_model_cache()
    assert importance.model_probability("Зенит подписал контракт") is None


# ---------- модель дополняет правила ----------

def test_model_can_raise_a_miss_to_alert(tmp_path, monkeypatch):
    """
    Правила молчат на перефразировке, модель добавляет алерт.
    Это и есть смысл прослойки.
    """
    title = "Зенит окончательно распрощался с легионером"
    importance.reset_model_cache()
    assert importance.should_alert(title) is False, "иначе тест ничего не проверяет"

    _write_model(monkeypatch, tmp_path, {"распрощаться": 10.0}, bias=-1.0)
    assert importance.should_alert(title) is True
    assert importance.score(title) == (3, "🔥")


def test_model_never_lowers_the_rule_score(tmp_path, monkeypatch):
    """
    Модель не понижает оценку правил: ложный алерт заметнее пропущенного,
    и правила здесь консервативнее.
    """
    title = "Зенит официально подписал контракт с нападающим"
    _write_model(monkeypatch, tmp_path, {"подписать": -10.0}, bias=-10.0)
    score, _ = importance.score(title)
    assert score == 4, "правила дали 4 — модель не должна это отменять"


def test_model_below_threshold_keeps_the_rule_score(tmp_path, monkeypatch):
    title = "Зенит провёл открытую тренировку"
    _write_model(monkeypatch, tmp_path, {"тренировка": -5.0}, bias=-5.0)
    assert importance.should_alert(title) is False


def test_threshold_from_model_file_is_honoured(tmp_path, monkeypatch):
    title = "Зенит провёл открытую тренировку"
    _write_model(monkeypatch, tmp_path, {"тренировка": 0.5}, bias=0.0, threshold=0.99)
    assert importance.should_alert(title) is False

    _write_model(monkeypatch, tmp_path, {"тренировка": 0.5}, bias=0.0, threshold=0.4)
    assert importance.should_alert(title) is True


# ---------- признаки ----------

def test_features_are_lemmas():
    feats = importance.features("Зенита подписали контракты")
    assert "зенит" in feats
    assert "контракт" in feats


def test_features_of_empty_title():
    assert importance.features("") == set()


def test_probability_is_between_zero_and_one(tmp_path, monkeypatch):
    _write_model(monkeypatch, tmp_path, {"зенит": 100.0}, bias=100.0)
    p = importance.model_probability("Зенит " * 50)
    assert 0.0 <= p <= 1.0, "сигмоида не должна переполняться на больших весах"


def test_alert_threshold_comes_from_settings(monkeypatch):
    """
    Порог алерта настраивается через ALERT_MIN_LEVEL, а не захардкожен.

    Заголовок ниже даёт уровень 3 — «игрок + ключевик». При пороге 4 он в
    срочное не идёт, при пороге 3 идёт. Замеры, по которым выбрано значение
    по умолчанию, — в комментарии к настройке.
    """
    title = "Глушенков, Кривцов, Жубал и Овсянников – лучшие в РПЛ на своих позициях по индексу ГОЛа"
    level, _ = relevance.calculate_importance(title)
    assert level == 3, "фикстура устарела: заголовок должен давать ровно 3"

    monkeypatch.setattr(importance.settings, "ALERT_MIN_LEVEL", 4)
    assert importance.should_alert(title) is False

    monkeypatch.setattr(importance.settings, "ALERT_MIN_LEVEL", 3)
    assert importance.should_alert(title) is True
