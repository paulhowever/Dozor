"""
Замер по меткам без текстов (scripts/score_labels.py).

Метки в открытом репозитории лежат хешами заголовков, сами заголовки — нет.
По цифре этого скрипта будут судить о фильтре, поэтому главное здесь — что он
говорит, когда считать не на чем: меток нет, корпуса нет, событий нет.

Заголовки выдуманы, профиль — profiles/demo/.
"""

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from app.core import profile
from app.core.config import settings
from app.services import relevance, rivals
from app.services.parser.base import BaseParser

REPO = Path(__file__).resolve().parent.parent


def _load_script():
    spec = importlib.util.spec_from_file_location(
        "score_labels", REPO / "scripts" / "score_labels.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["score_labels"] = module
    spec.loader.exec_module(module)
    return module


score_labels = _load_script()

# Вердикт правил на важность — справа. Первый тест держит его в силе.
HIT_1 = "«Астероид» подписал контракт с вратарём"  # алерт
HIT_2 = "«Астероид» объявил о трансфере защитника"  # алерт
FALSE_ALARM = "«Астероид» рассказал, как выбирают травму года в шуточном опросе"  # алерт
MISS = "Капитан «Астероида» сломал ногу на тренировке"  # не алерт
QUIET = "«Астероид» показал новую форму"  # не алерт

# TP 2, FP 1, FN 1 → F1 = 4/6.
FIVE = [(HIT_1, True), (HIT_2, True), (FALSE_ALARM, False), (MISS, True), (QUIET, False)]


@pytest.fixture(autouse=True)
def demo_profile(monkeypatch):
    monkeypatch.setattr(settings, "PROFILE_DIR", "profiles/demo")
    for module in (relevance, rivals, profile):
        module.reset_caches()
    yield
    for module in (relevance, rivals, profile):
        module.reset_caches()


def _sha(title):
    return hashlib.sha256(title.encode("utf-8")).hexdigest()


def _jsonl(path, rows):
    path.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8"
    )
    return str(path)


def _corpus(tmp_path, titles, name="auto-2026-01-01.jsonl"):
    rows = [
        {"source": "Выдуманный листок", "url": f"https://example.com/{name}/{i}", "title": t}
        for i, t in enumerate(titles)
    ]
    return _jsonl(tmp_path / name, rows)


def _labels(tmp_path, pairs, **extra):
    rows = [{"sha256": _sha(t), "important": v, **extra} for t, v in pairs]
    return _jsonl(tmp_path / "labels.jsonl", rows)


def _run(capsys, *argv):
    code = score_labels.main(list(argv))
    return code, capsys.readouterr().out


def test_the_sample_headlines_behave_as_the_tests_assume():
    evaluate = score_labels.evaluate
    verdicts = [evaluate.alerts_as_the_bot_sends_them(t) for t, _ in FIVE]
    assert verdicts == [True, True, True, False, False]


# ---------- меток нет ----------


def test_no_labels_file_is_said_plainly_and_is_not_an_error(tmp_path, capsys):
    code, out = _run(capsys, "--labels", str(tmp_path / "нет.jsonl"))
    assert code == 0
    assert "no labels" in out
    assert "F1" not in out


def test_an_empty_labels_file_is_no_labels_too(tmp_path, capsys):
    (tmp_path / "labels.jsonl").write_text("\n", encoding="utf-8")
    code, out = _run(capsys, "--labels", str(tmp_path / "labels.jsonl"))
    assert code == 0
    assert "no labels" in out


def test_without_arguments_the_default_paths_are_relative_to_the_cwd(tmp_path, monkeypatch, capsys):
    """Как у остальных скриптов. Чистый клон без разметки честен и без аргументов."""
    monkeypatch.chdir(tmp_path)
    code, out = _run(capsys)
    assert code == 0
    assert "no labels" in out


# ---------- счёт ----------


def test_five_rows_give_f1_with_its_denominator_and_interval(tmp_path, capsys):
    code, out = _run(
        capsys,
        "--labels",
        _labels(tmp_path, FIVE),
        "--corpus",
        _corpus(tmp_path, [t for t, _ in FIVE]),
    )
    assert code == 0
    assert "F1 0.667 = 4/6" in out
    assert "размечено 5" in out and "положительных 3" in out
    assert "95% ДИ" in out
    assert "seed" in out


def test_the_interval_is_repeatable_and_holds_the_estimate():
    rows = [{"title": t, "important": v, "source": "-"} for t, v in FIVE * 8]
    verdicts = {t: score_labels.evaluate.alerts_as_the_bot_sends_them(t) for t, _ in FIVE}
    first = score_labels.bootstrap(rows, "important", verdicts.__getitem__)
    again = score_labels.bootstrap(rows, "important", verdicts.__getitem__)
    assert first == again
    assert first.low < 4 / 6 < first.high
    assert 0.0 <= first.low and first.high <= 1.0


def test_resamples_without_positives_are_counted_not_scored_as_zero():
    """Одно событие на двадцать строк: треть перевыборок его не содержит."""
    rows = [{"title": HIT_1, "important": True, "source": "-"}]
    rows += [{"title": QUIET, "important": False, "source": "-"}] * 19
    interval = score_labels.bootstrap(rows, "important", lambda t: t == HIT_1)
    assert interval.undefined > 0
    assert interval.low == interval.high == 1.0


def test_weights_of_a_stratified_sample_are_respected(tmp_path, capsys):
    labels = _jsonl(
        tmp_path / "labels.jsonl",
        [
            {"sha256": _sha(HIT_1), "important": True, "weight": 1},
            {"sha256": _sha(FALSE_ALARM), "important": False, "weight": 8},
        ],
    )
    code, out = _run(
        capsys, "--labels", labels, "--corpus", _corpus(tmp_path, [HIT_1, FALSE_ALARM])
    )
    assert code == 0
    assert "F1 0.200 = 2/10" in out
    assert "с весами" in out


def test_without_positives_f1_is_undefined_not_zero(tmp_path, capsys):
    pairs = [(QUIET, False), (FALSE_ALARM, False)]
    code, out = _run(
        capsys,
        "--labels",
        _labels(tmp_path, pairs),
        "--corpus",
        _corpus(tmp_path, [t for t, _ in pairs]),
    )
    assert code == 0
    assert "не определён" in out
    assert "F1 0" not in out


def test_relevance_is_scored_when_it_is_labelled(tmp_path, capsys):
    other = "«Болид» показал новую форму"
    labels = _jsonl(
        tmp_path / "labels.jsonl",
        [{"sha256": _sha(QUIET), "relevant": True}, {"sha256": _sha(other), "relevant": False}],
    )
    code, out = _run(capsys, "--labels", labels, "--corpus", _corpus(tmp_path, [QUIET, other]))
    assert code == 0
    assert "Релевантность" in out and "F1 1.000 = 2/2" in out
    assert "Важность" not in out


# ---------- хеши ----------


def test_the_hash_is_taken_after_the_projects_own_normalisation():
    raw = "  «Астероид»\n   показал\tновую форму "
    assert score_labels.title_hash(raw) == _sha(BaseParser.clean_title(raw)) == _sha(QUIET)


def test_labels_outside_the_corpus_are_reported_and_left_out(tmp_path, capsys):
    corpus = _corpus(tmp_path, [t for t, _ in FIVE])
    stranger = ("Заголовок, которого в корпусе нет", True)
    code, out = _run(capsys, "--labels", _labels(tmp_path, FIVE + [stranger]), "--corpus", corpus)
    assert code == 0
    assert "нет в корпусе: 1 из 6" in out
    assert "F1 0.667 = 4/6" in out


def test_labels_with_no_corpus_at_all_give_no_number(tmp_path, capsys):
    """Метки есть, заголовков нет: считать не на чем, и это не успех."""
    missing = str(tmp_path / "corpus" / "*.jsonl")
    code, out = _run(capsys, "--labels", _labels(tmp_path, FIVE), "--corpus", missing)
    assert code == 1
    assert "нет в корпусе: 5 из 5" in out
    assert "F1" not in out


def test_a_repeated_label_votes_once_and_the_last_one_wins(tmp_path, capsys):
    """То же правило, что у corpus.load_labelled: владелец вправе передумать."""
    pairs = [(HIT_1, False)] + FIVE + [(HIT_2, True)]
    code, out = _run(
        capsys,
        "--labels",
        _labels(tmp_path, pairs),
        "--corpus",
        _corpus(tmp_path, [t for t, _ in FIVE]),
    )
    assert code == 0
    assert "повторов: 2, из них с другой меткой: 1" in out
    assert "F1 0.667 = 4/6" in out


def test_journals_without_headlines_next_to_the_corpus_are_skipped(tmp_path, capsys):
    """data/corpus/ хранит и вечерние оценки дня — в них заголовка нет."""
    corpus = _corpus(tmp_path, [t for t, _ in FIVE])
    journal = _jsonl(tmp_path / "daily-review.jsonl", [{"day": "2026-01-01", "verdict": "ok"}])
    code, out = _run(capsys, "--labels", _labels(tmp_path, FIVE), "--corpus", corpus, journal)
    assert code == 0
    assert "заголовков в корпусе: 5" in out


def test_one_headline_under_two_links_votes_once(tmp_path, capsys):
    titles = [t for t, _ in FIVE]
    corpus = [_corpus(tmp_path, titles), _corpus(tmp_path, titles[:2], "auto-2026-01-02.jsonl")]
    code, out = _run(capsys, "--labels", _labels(tmp_path, FIVE), "--corpus", *corpus)
    assert code == 0
    assert "размечено 5" in out


@pytest.mark.parametrize(
    "row",
    [
        '{"important": true}',
        '{"sha256": "abc", "important": true}',
        '{"sha256": "%s", "important": "да"}' % _sha(QUIET),
        '{"sha256": "%s"}' % _sha(QUIET),
        '{"sha256": "%s", "important": true, "weight": 0}' % _sha(QUIET),
        "[]",
        "{обрыв",
    ],
)
def test_a_broken_line_stops_the_count_and_is_named(tmp_path, capsys, row):
    """Молча пропущенная строка сдвинула бы цифру, и по выводу это не видно."""
    good = json.dumps({"sha256": _sha(HIT_1), "important": True})
    path = tmp_path / "labels.jsonl"
    path.write_text(f"{good}\n{row}\n", encoding="utf-8")
    code, out = _run(capsys, "--labels", str(path), "--corpus", _corpus(tmp_path, [HIT_1]))
    assert code == 2
    assert "строка 2" in out
    assert "F1" not in out
