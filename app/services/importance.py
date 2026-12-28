"""
Оценка важности новости — точка, куда подключается обучаемая модель.

Зачем прослойка. Важность — единственная задача пайплайна, где правила
принципиально буксуют: событие можно описать десятком способов, и словарь за
ними не поспевает. Релевантность, наоборот, решается сопоставлением сущностей
и модели не требует (см. docs/PIPELINE_RESEARCH.md).

Как устроено. Наружу торчит одна функция score(). Внутри — правила и,
опционально, обученная модель. Модель не заменяет правила, а уточняет их:
она отвечает только на вопрос «слать ли мгновенный алерт», а уровни 0-4 и вся
остальная логика остаются на правилах. Так отказ модели ничего не ломает.

Почему не трансформер. На момент написания в размеченной выборке 12
положительных примеров. Это мало для любой модели, а для BERT — бессмысленно.
Когда данных станет достаточно, обучается логистическая регрессия на мешке
лемм: чистый Python, никаких torch и sklearn, веса лежат в JSON. Для текстов
такого объёма этого достаточно, а бот остаётся лёгким.
"""

import json
import logging
import math
import os

from app.core.config import settings
from app.core.constants import importance_emoji
from app.services import relevance

log = logging.getLogger("ImportanceService")

# Куда train_importance.py кладёт веса. Файла может не быть — это норма.
MODEL_PATH = "data/models/importance.json"

# Порог вероятности, выше которого модель голосует за алерт.
DEFAULT_PROBABILITY = 0.5

# Минимумы, ниже которых обучение бессмысленно. Живут здесь, а не в скрипте
# обучения: панель показывает по ним прогресс разметки, и тянуть их из
# scripts/ означало бы импортировать скрипт ради двух чисел.
MIN_POSITIVES = 80
MIN_EXAMPLES = 400

_model = None
_model_loaded = False


def _load_model():
    """Ленивая загрузка весов. Отсутствие файла — обычное состояние."""
    global _model, _model_loaded
    if _model_loaded:
        return _model
    _model_loaded = True
    if not os.path.exists(MODEL_PATH):
        return None
    try:
        with open(MODEL_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data.get("weights"), dict):
            raise ValueError("в файле модели нет словаря weights")
        _model = data
        log.info(
            f"Importance model loaded: {len(data['weights'])} features, "
            f"trained on {data.get('trained_on', '?')} examples"
        )
    except Exception as e:
        # Битая модель не должна ронять бота — правила работают всегда.
        log.error(
            f"Failed to load importance model from {MODEL_PATH}: {type(e).__name__}: {e}",
            exc_info=True,
        )
        _model = None
    return _model


def reset_model_cache():
    """Сбросить загруженную модель — для тестов и после переобучения."""
    global _model, _model_loaded
    _model, _model_loaded = None, False


def features(title: str) -> set[str]:
    """Признаки заголовка — мешок лемм: у каждого слова алфавитно первая
    из его лемм (min). Та же лемматизация, что в фильтре."""
    return {min(forms) for forms in relevance.lemmatize(title) if forms}


def model_probability(title: str) -> float | None:
    """
    Вероятность «важно» по обученной модели или None, если модели нет.

    Отдельная функция, чтобы её можно было мерить скриптом оценки, не трогая
    остальной скоринг.
    """
    model = _load_model()
    if not model:
        return None
    weights = model["weights"]
    z = model.get("bias", 0.0) + sum(weights.get(f, 0.0) for f in features(title))
    return 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, z))))


def score(title: str) -> tuple[int, str]:
    """
    Важность новости: (0..4, эмодзи).

    Правила дают уровень, модель может добавить алерт там, где словарь
    промолчал. Понижать оценку модели не даём: ложный алерт заметнее
    пропущенного, и правила здесь консервативнее.
    """
    level, emoji = relevance.calculate_importance(title)
    if level >= 3:
        return level, emoji

    probability = model_probability(title)
    if probability is None:
        return level, emoji

    threshold = _load_model().get("threshold", DEFAULT_PROBABILITY)
    if probability >= threshold:
        # Тот же значок, что у правила третьего уровня: читателю канала
        # безразлично, словарь его позвал или модель, а два разных значка на
        # один уровень сделали бы шкалу бессмысленной.
        return 3, importance_emoji(3)
    return level, emoji


def alerts_at(level: int) -> bool:
    """
    Достаточен ли уровень для мгновенного алерта.

    Единственный владелец порога. Отдельно от should_alert, потому что
    сохраняющий код уже знает уровень и пересчитывать его из заголовка значило
    бы лемматизировать дважды; а вписать сравнение по месту — значило бы завести
    второе определение «слать ли», которое разъедется с этим.
    """
    return level >= settings.ALERT_MIN_LEVEL


def should_alert(title: str) -> bool:
    """
    Слать ли мгновенный алерт.

    Порог настраивается через ALERT_MIN_LEVEL в .env — там же и замеры, по
    которым выбрано значение по умолчанию. Ниже порог — больше новостей
    доезжает срочными, но и больше шума.
    """
    return alerts_at(score(title)[0])
