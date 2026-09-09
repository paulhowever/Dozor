from app.services.parser.rss_base import RssParser


class Sport24Parser(RssParser):
    """
    Sport24.ru news feed.

    Covers all sports and its links carry no section marker, so nothing is
    filtered by URL — the relevance keywords and the blocklist do that job.
    Worth keeping despite the noise: it surfaces Zenit stories the other
    sources miss.
    """
    FEED_URLS = ["https://sport24.ru/rss"]
