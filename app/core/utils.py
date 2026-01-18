"""
Core utilities for Zenit Watcher.
"""
from urllib.parse import urlparse, urlunparse


def normalize_url(url: str) -> str:
    """
    Normalize URL by removing query parameters, fragments, and trailing slashes.
    This prevents duplicate entries when the same article has different tracking params.
    
    Example:
        https://example.com/news/123?utm_source=telegram#comments
        -> https://example.com/news/123
    """
    parsed = urlparse(url)
    
    # Rebuild URL without query and fragment
    normalized = urlunparse((
        parsed.scheme,
        parsed.netloc,
        parsed.path.rstrip('/'),  # Remove trailing slash
        '',  # params (rarely used)
        '',  # query - removed
        ''   # fragment - removed
    ))
    
    return normalized
