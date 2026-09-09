"""
Shared constants for Zenit Watcher (digest, admin panel, etc.).
"""

# Source name -> emoji for digest and admin stats
SOURCE_EMOJI_MAP = {
    "Championat": "🏆",
    "SportExpress": "📰",
    "Sportsdaily": "📋",
    "Sovsport": "⚽",
    "SportsRu": "🥅",
    "Sport24": "🕐",
    "X": "🐦",
}


def get_source_emoji(source: str) -> str:
    """Return emoji for source or default bullet."""
    return SOURCE_EMOJI_MAP.get(source, "🔹")
