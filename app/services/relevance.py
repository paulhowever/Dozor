"""
Unified Relevance Service - Single source of truth for Zenit-related keywords and scoring.
Used by AlertService, DigestService, and BaseParser.
"""
import logging
import os
from app.core.config import settings

log = logging.getLogger("RelevanceService")

# ============== CORE KEYWORDS ==============

# Core Zenit identifiers (for subject detection)
ZENIT_CORE = {"зенит", "zenit", "семак", "semak", "газпром арена"}

# Base importance keywords (extended from markers_extra.txt)
_BASE_IMPORTANCE_KEYWORDS = {
    "трансфер", "transfer", "контракт", "contract", "подписал", "signs",
    "аренда", "loan", "официально", "official", "confirmed",
    "срочно", "молния", "breaking", "announced",
    "травма", "injury", "выбыл", "дисквалификация",
    "отставка", "назначен", "уволен", "appointed",
    "гол", "goal", "дебют", "debut", "победа", "win",
}

# Additional files
BLOCKLIST_FILE = "data/blocklist.txt"

# Optional user-supplied importance words (one per line, '#' for comments).
# Must contain only words that make a news item *important* — never club names,
# player names or other identity markers, see get_importance_keywords().
IMPORTANCE_EXTRA_FILE = "data/importance_extra.txt"

# ============== CACHES ==============

_zenit_keywords_cache = None
_player_names_cache = None
_importance_keywords_cache = None
_blocklist_cache = None

def _load_from_files(file_paths: list, min_length: int = 2) -> set:
    """Load keywords from multiple files"""
    keywords = set()
    for fpath in file_paths:
        if os.path.exists(fpath):
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip().lower()
                        if line and not line.startswith("#") and len(line) > min_length:
                            keywords.add(line)
            except Exception as e:
                log.error(f"Error loading {fpath}: {e}")
    return keywords

def get_blocklist() -> set:
    """Get blocked keywords (cached)"""
    global _blocklist_cache
    if _blocklist_cache is None:
        _blocklist_cache = _load_from_files([BLOCKLIST_FILE], min_length=2)
    return _blocklist_cache

def get_zenit_keywords() -> set:
    """Get all Zenit-related keywords (cached)"""
    global _zenit_keywords_cache
    if _zenit_keywords_cache is None:
        _zenit_keywords_cache = ZENIT_CORE.copy()
        _zenit_keywords_cache.update(_load_from_files([
            settings.MARKERS_MEN_FILE,
            settings.MARKERS_WOMEN_FILE,
            settings.MARKERS_EXTRA_FILE,
        ], min_length=2))
        
        # Also include keywords from X config to prevent filtering issues
        if settings.X_KEYWORDS:
            _zenit_keywords_cache.update([k.lower() for k in settings.X_KEYWORDS])
            
    return _zenit_keywords_cache

def get_player_names() -> set:
    """Get player names only (cached)"""
    global _player_names_cache
    if _player_names_cache is None:
        _player_names_cache = _load_from_files([
            settings.MARKERS_MEN_FILE,
            settings.MARKERS_WOMEN_FILE,
        ], min_length=3)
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
        _importance_keywords_cache.update(
            _load_from_files([IMPORTANCE_EXTRA_FILE], min_length=2)
        )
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
    title_lower = title.lower()
    
    # Check blocklist first (fast fail)
    for blocked in get_blocklist():
        if blocked in title_lower:
            return False
            
    # Check positive keywords
    return any(kw in title_lower for kw in get_zenit_keywords())

def calculate_importance(title: str) -> tuple[int, str]:
    """
    Calculate importance score.

    Returns (score, emoji):
    - 4: 🔥 Zenit is SUBJECT + keyword (ALERT)
    - 3: 🔥 Player + keyword (ALERT)
    - 2: ⚡️ Keyword + Zenit mentioned (digest priority)
    - 1: 👤 Zenit/player mentioned (digest)
    - 0: • Not relevant
    """
    if not title or not title.strip():
        return 0, "•"
    title_lower = title.lower()
    
    importance_kw = get_importance_keywords()
    has_keyword = any(kw in title_lower for kw in importance_kw)
    zenit_is_subject = any(kw in title_lower[:50] for kw in ZENIT_CORE)
    has_player = any(name in title_lower for name in get_player_names())
    has_zenit = any(kw in title_lower for kw in ZENIT_CORE)
    
    if has_keyword and zenit_is_subject:
        return 4, "🔥"
    elif has_keyword and has_player:
        return 3, "🔥"
    elif has_keyword and has_zenit:
        return 2, "⚡️"
    elif has_zenit or has_player:
        return 1, "👤"
    else:
        return 0, "•"

def should_alert(title: str) -> bool:
    """Check if news should trigger instant alert (score >= 3)"""
    score, _ = calculate_importance(title)
    return score >= 3
