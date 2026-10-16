"""
Unified Relevance Service - Single source of truth for Zenit-related keywords and scoring.
Used by AlertService, DigestService, and BaseParser.
"""

import logging
import os
import re
import threading
from functools import lru_cache

from app.core.config import settings
from app.core.constants import importance_emoji

log = logging.getLogger("RelevanceService")

# ============== MORPHOLOGY ==============
#
# Matching used to be a plain substring test, which fails in both directions on
# Russian:
#   ложные срабатывания — "вега" (фамилия) находится внутри "Лас-Вегасе",
#                         "гол" внутри "голосование";
#   пропуски            — "хоккей" из блоклиста не находится в "хоккею".
# Comparing lemmas fixes both: words are matched as words, and any inflected
# form maps back to the dictionary form. Costs ~0.5 ms per headline.

_TOKEN_RE = re.compile(r"[а-яёa-z]+")

# Multi-word keywords must not match across a sentence boundary. Dropping all
# punctuation would glue "…была единая. Лига Европы…" into ("единый", "лига")
# and the blocklist phrase "единая лига" would silently kill a headline that
# names Zenit outright. A sentinel that can never equal a lemma separates them.
_SEGMENT_RE = re.compile(r"[.!?;:\n\r]+")
_BREAK = frozenset()  # пустое множество не пересечётся ни с чем

_morph = None
_morph_lock = threading.Lock()


def _analyzer():
    global _morph
    if _morph is None:
        with _morph_lock:
            if _morph is None:
                import pymorphy3

                _morph = pymorphy3.MorphAnalyzer()
    return _morph


@lru_cache(maxsize=8192)
def _lemma(word: str) -> frozenset:
    """
    Все нормальные формы слова из ТЕКСТА.

    pymorphy3 не знает фамилий и на редких промахивается: для «Семаке» лучший
    разбор даёт «семаке» (score 0.06), а верный «семак» лежит третьим. По той
    же причине «Венделом» превращалось в «вендело». Поэтому со стороны текста
    берём все формы.
    """
    return frozenset(p.normal_form for p in _analyzer().parse(word))


@lru_cache(maxsize=8192)
def _canonical(word: str) -> frozenset:
    """
    Форма слова из СЛОВАРЯ ключевиков: лучший разбор ПЛЮС само слово.

    Асимметрия с текстовой стороной намеренная. Ключевик человек пишет в
    начальной форме, и разворачивать его во все разборы вредно: «гол» имеет
    низкоскоровый разбор как краткое прилагательное «голый», после чего «голым
    составом» начинало считаться важной новостью, а «Ростов» с формой «рост»
    превращал «рост результативности» в упоминание чужого клуба.

    Но одного лучшего разбора мало, и это стоило двух пропусков на корпусе.
    pymorphy3 не знает фамилий: «Вендел» он разбирает как форму несуществующего
    глагола и нормализует в «вендеть», «Мостовой» — в «мостовая». Словарь хранил
    именно эту выдумку. В именительном падеже совпадение всё же случалось —
    слово разбиралось так же и со стороны текста, — но в косвенных «вендеть»
    среди разборов «Венделом» не появляется, и игрок основного состава
    переставал существовать для фильтра. Отказ тихий: в логе ничего, новость
    просто не доходит.

    Поэтому к разбору добавляется само слово, а НЕ все его разборы. Выдуманных
    форм это не добавляет, поэтому защиты выше целы: «голый» в словарь
    по-прежнему не попадает.

    Честная оговорка о величине эффекта. Замер после правки: на 650 размеченных
    строках релевантность и важность НЕ изменились (F1 0.982 и 0.735), на 3762
    живых заголовках вердикт не сменился ни у одного, ложные самоотказы
    пересказа остались теми же 27. Правка чинит механизм, а не цифру: сегодня
    задетые фамилии либо стоят рядом с клубным маркером, либо рядом с чужим
    клубом, и обе ветки решают исход раньше. Она снимает ловушку, а не
    улучшает качество, — и записана здесь именно так, чтобы завтра её не
    пересказали как улучшение.
    """
    return frozenset({_analyzer().parse(word)[0].normal_form, word})


def lemmatize(text: str) -> tuple:
    """
    Text -> tuple of lemma sets, in order, with _BREAK between sentences.

    Digits and punctuation are dropped; sentence terminators become a separator
    so that a multi-word keyword cannot be assembled from two unrelated clauses.
    """
    out = []
    for segment in _SEGMENT_RE.split((text or "").lower()):
        words = _TOKEN_RE.findall(segment)
        if not words:
            continue
        if out:
            out.append(_BREAK)
        out.extend(_lemma(w) for w in words)
    return tuple(out)


@lru_cache(maxsize=4096)
def _phrase(keyword: str) -> tuple:
    """A keyword as a lemma sequence — multi-word entries stay sequences."""
    return tuple(_canonical(w) for w in _TOKEN_RE.findall(keyword.lower()))


# Keyword sets change only when the caches above are reset, so their lemma form
# is memoised per loader instead of being rebuilt for every headline.
_phrase_sets = {}


def _phrases(loader) -> frozenset:
    """Lemma phrases for a keyword loader, e.g. _phrases(get_blocklist)."""
    cached = _phrase_sets.get(loader)
    if cached is None:
        cached = frozenset(p for p in (_phrase(k) for k in loader()) if p)
        _phrase_sets[loader] = cached
    return cached


def _contains(lemmas: tuple, phrase: tuple) -> bool:
    """
    Is `phrase` a contiguous run inside `lemmas`?

    Positions match when their lemma sets intersect: both sides may be
    ambiguous, and one shared normal form is enough.
    """
    n = len(phrase)
    if not n or n > len(lemmas):
        return False
    return any(all(lemmas[i + j] & phrase[j] for j in range(n)) for i in range(len(lemmas) - n + 1))


def _matches_any(lemmas: tuple, phrases) -> bool:
    return any(_contains(lemmas, p) for p in phrases)


# ============== CORE KEYWORDS ==============

# Core Zenit identifiers (for subject detection)
ZENIT_CORE = {"зенит", "zenit", "семак", "semak", "газпром арена"}

# The club counts as the headline's subject when it is named in the opening.
# Kept in characters, exactly as the substring implementation had it: counting
# lemmas instead would shift the window on headlines full of short words.
SUBJECT_ZONE_CHARS = 50

# Base importance keywords (extended from markers_extra.txt)
_BASE_IMPORTANCE_KEYWORDS = {
    "трансфер",
    "transfer",
    "контракт",
    "contract",
    "подписал",
    "signs",
    "аренда",
    "loan",
    "официально",
    "official",
    "confirmed",
    "срочно",
    "молния",
    "breaking",
    "announced",
    "травма",
    "injury",
    "выбыл",
    "дисквалификация",
    # «назначен» в одиночку срабатывало на судейство — «судья назначил
    # пенальти». Формулировки назначения на должность вынесены в
    # importance_extra.txt: одной фразы не хватает, их нужно несколько.
    "отставка",
    "уволен",
    "appointed",
    # «победа» убрана: это состояние, а не объявление о событии. В замере
    # 11 сентября она дала четыре ложные тревоги из двадцати восьми —
    # «Семаку нужна победа», «одной победы над «Зенитом» не хватит».
    "гол",
    "goal",
    "дебют",
    "debut",
    "win",
}

# Additional files
BLOCKLIST_FILE = "data/blocklist.txt"

# Optional user-supplied importance words (one per line, '#' for comments).
# Must contain only words that make a news item *important* — never club names,
# player names or other identity markers, see get_importance_keywords().
IMPORTANCE_EXTRA_FILE = "data/importance_extra.txt"

# Rival clubs, used to tell a Zenit player from his namesake elsewhere.
OTHER_CLUBS_FILE = "data/other_clubs.txt"

# Фамилии из ростера, которые сами по себе ничего не доказывают: распространённые
# фамилии, одиночные имена бразильцев, однофамильцы из мира футбола. Засчитываются
# только вместе с клубным маркером — см. is_zenit_relevant().
AMBIGUOUS_PLAYERS_FILE = "data/players_ambiguous.txt"

# ============== CACHES ==============

_player_names_cache = None
_importance_keywords_cache = None
_blocklist_cache = None
_club_markers_cache = None
_rival_clubs_cache = None
_ambiguous_players_cache = None


def reset_caches():
    """
    Сбросить все кэши словарей, включая производные фразы из лемм.

    Существует ради тестов: из app/ её не зовёт никто. Горячей перезагрузки
    словарей нет — работающий бот читает их один раз, и правка файла в data/
    вступает в силу только с перезапуском процесса (`scripts/deploy.sh`).
    Имя не должно читаться как обещание обратного.

    Сбросить одни строковые кэши мало: _phrase_sets строится из них и
    продолжал бы отдавать прежний словарь. Полноту сброса проверяет обход
    модуля в test_morphology.py.
    """
    global _player_names_cache, _importance_keywords_cache
    global _blocklist_cache, _club_markers_cache, _rival_clubs_cache
    global _ambiguous_players_cache
    _player_names_cache = None
    _importance_keywords_cache = None
    _blocklist_cache = None
    _club_markers_cache = None
    _rival_clubs_cache = None
    _ambiguous_players_cache = None
    _phrase_sets.clear()


def _load_from_files(file_paths: list, longer_than: int = 2) -> set:
    """
    Собрать слова из словарей.

    Отсутствие файла кричит, а не молчит. Пути относительные, и при запуске не
    из корня репозитория — через launchd, systemd, cron — не находился ни один
    словарь: блоклист пуст, чужие клубы пусты, неоднозначные фамилии пусты. Бот
    продолжал работать, пропускал в канал то, что обязан был отсечь, и ни одной
    строки об этом в логе не появлялось. Замеры после такого запуска были бы
    ложными, а причина — невидима.
    """
    keywords = set()
    for fpath in file_paths:
        if not os.path.exists(fpath):
            log.warning(
                f"Dictionary {fpath} not found (cwd={os.getcwd()}); "
                f"the filter will run without it — relevance and importance will be wrong"
            )
            continue
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip().lower()
                    # Сравнение СТРОГОЕ, и имя параметра теперь об этом
                    # честно говорит. Раньше он звался min_length, то есть
                    # обещал «не короче двух», а на деле отбрасывал ровно
                    # двухбуквенные записи словаря.
                    #
                    # Поведение НЕ трогаем: словари и цифры BASELINE.md
                    # подбирались при нём, и «починка» off-by-one тихо сдвинула
                    # бы релевантность. Переименование как раз и страхует от
                    # такой починки в будущем.
                    if line and not line.startswith("#") and len(line) > longer_than:
                        keywords.add(line)
        except Exception as e:
            log.error(f"Error loading {fpath}: {type(e).__name__}: {e}", exc_info=True)
    return keywords


def get_blocklist() -> set:
    """Get blocked keywords (cached)"""
    global _blocklist_cache
    if _blocklist_cache is None:
        _blocklist_cache = _load_from_files([BLOCKLIST_FILE], longer_than=2)
    return _blocklist_cache


def get_club_markers() -> set:
    """
    Markers that name the club itself — not its players.

    Kept apart from the player list because a surname is a much
    weaker signal: surnames have namesakes, club names do not.
    """
    global _club_markers_cache
    if _club_markers_cache is None:
        _club_markers_cache = ZENIT_CORE | _load_from_files(
            [settings.MARKERS_EXTRA_FILE], longer_than=2
        )
    return _club_markers_cache


def _zenit_core() -> set:
    """ZENIT_CORE as a loader, so _phrases() can memoise it like the others."""
    return ZENIT_CORE


def get_ambiguous_players() -> set:
    """Фамилии, которых недостаточно без клубного маркера (кэш)."""
    global _ambiguous_players_cache
    if _ambiguous_players_cache is None:
        _ambiguous_players_cache = _load_from_files([AMBIGUOUS_PLAYERS_FILE], longer_than=2)
    return _ambiguous_players_cache


def get_strong_player_names() -> set:
    """
    Фамилии, которых достаточно самих по себе.

    Ростер минус неоднозначные. Отдельный загрузчик, а не вычитание на месте:
    результат кэшируется как фразы, и пересобирать его на каждый заголовок
    слишком дорого.
    """
    return get_player_names() - get_ambiguous_players()


def get_rival_clubs() -> set:
    """Other clubs (cached) — see OTHER_CLUBS_FILE for what they are for."""
    global _rival_clubs_cache
    if _rival_clubs_cache is None:
        _rival_clubs_cache = _load_from_files([OTHER_CLUBS_FILE], longer_than=2)
    return _rival_clubs_cache


def get_player_names() -> set:
    """Get player names only (cached)"""
    global _player_names_cache
    if _player_names_cache is None:
        _player_names_cache = _load_from_files(
            [
                settings.MARKERS_MEN_FILE,
                settings.MARKERS_WOMEN_FILE,
            ],
            longer_than=3,
        )
    return _player_names_cache


def get_importance_keywords() -> set:
    """
    Get importance keywords - base + optional data/importance_extra.txt (cached).

    NOTE: markers_extra.txt is deliberately NOT loaded here. It holds identity
    markers ("зенит", "газпром арена", "семак"), so mixing it in made every
    Zenit headline score 4 and fire an instant "СРОЧНО!" alert — even
    "Зенит рассказал о погоде". Importance must be a separate signal from
    relevance, otherwise calculate_importance() cannot rank anything.
    """
    global _importance_keywords_cache
    if _importance_keywords_cache is None:
        _importance_keywords_cache = _BASE_IMPORTANCE_KEYWORDS.copy()
        _importance_keywords_cache.update(_load_from_files([IMPORTANCE_EXTRA_FILE], longer_than=2))
    return _importance_keywords_cache


# ============== RELEVANCE CHECKS ==============


def is_zenit_relevant(title: str) -> bool:
    """
    Check if news is related to Zenit (for parsing/saving).
    1. Must contain Zenit keyword.
    2. Must NOT contain any blocklist keyword.
    """
    if not title or not title.strip():
        return False

    lemmas = lemmatize(title)

    # Check blocklist first (fast fail)
    if _matches_any(lemmas, _phrases(get_blocklist)):
        return False

    # A club marker (name, stadium, coach) is unambiguous — accept at once.
    if _matches_any(lemmas, _phrases(get_club_markers)):
        return True

    # Only a player surname matched. Surnames have namesakes: "Соболев" is in
    # the Zenit roster, but "Леонид Соболев — о стадионе «Торпедо»" is about
    # someone else entirely. If another club is named and ours is not, the news
    # belongs to that club.
    # Часть ростера вдобавок неоднозначна: «Мостовой» — и Андрей из «Зенита», и
    # Александр-эксперт; «Педро» — и бразилец, и просто имя. Такие фамилии
    # засчитываются только при клубном маркере ГДЕ-ЛИБО в заголовке, а его выше
    # уже не нашлось — значит здесь их можно просто не рассматривать.
    #
    # Цена решения: заголовок, называющий только неоднозначную фамилию, теперь
    # отклоняется. «Соболев забил победный гол» в канал не попадёт. Это
    # осознанный размен точности на полноту — см. docs/BASELINE.md.
    if _matches_any(lemmas, _phrases(get_strong_player_names)):
        return not _matches_any(lemmas, _phrases(get_rival_clubs))

    return False


def calculate_importance(title: str) -> tuple[int, str]:
    """
    Calculate importance score.

    Returns (score, emoji):
    - 4: «Зенит» подлежащее + ключевик (алерт)
    - 3: игрок + ключевик (алерт)
    - 2: ключевик и «Зенит» упомянут (приоритет в дайджесте)
    - 1: упомянут клуб или игрок (дайджест)
    - 0: не про нас

    Значки берутся из constants.IMPORTANCE_SCALE — той же шкалы, по которой
    подписывается шапка алерта. Держать их здесь списком означало бы, что
    канал и дайджест однажды разъедутся.
    """
    if not title or not title.strip():
        return 0, importance_emoji(0)

    lemmas = lemmatize(title)
    zenit_core = _phrases(_zenit_core)

    has_keyword = _matches_any(lemmas, _phrases(get_importance_keywords))
    # "Subject" means the club is what the headline is about, so look only at
    # its opening — roughly the first 50 characters the substring version used.
    zenit_is_subject = _matches_any(lemmatize(title[:SUBJECT_ZONE_CHARS]), zenit_core)
    has_player = _matches_any(lemmas, _phrases(get_player_names))
    has_zenit = _matches_any(lemmas, zenit_core)

    if has_keyword and zenit_is_subject:
        level = 4
    elif has_keyword and has_player:
        level = 3
    elif has_keyword and has_zenit:
        level = 2
    elif has_zenit or has_player:
        level = 1
    else:
        level = 0
    return level, importance_emoji(level)


def alerts_by_rules_only(title: str) -> bool:
    """
    Ушёл бы алерт по одним правилам, без модели.

    Порог тот же, что у боевого importance.should_alert: две разные границы
    «важного» в одном репозитории означали бы, что замер меряет не то, что
    работает. Здесь отличается только отсутствие модели — это нужно
    train_importance.py, чтобы сравнить её с правилами.

    Имя намеренно НЕ should_alert: так называется функция в importance.py, и
    это то, что бот делает на самом деле. Две одноимённые функции в двух
    модулях, обе зовомые из измерительного кода, — уже стрелявший здесь класс
    ошибки: коммит 3ec97c5 чинил замер важности в отрыве от пайплайна, и
    полгода цифра была занижена (F1 0.616 против 0.735).
    """
    level, _ = calculate_importance(title)
    return level >= settings.ALERT_MIN_LEVEL
