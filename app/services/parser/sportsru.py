from app.services.parser.rss_base import RssParser


class SportsRuParser(RssParser):
    """
    Sports.ru football feed (rubric 208).

    Sports.ru has no per-club feed — team pages carry no RSS autodiscovery and
    the /rss/<team>/ paths answer 404 — so the football rubric is the narrowest
    feed available and Zenit items are picked out by the relevance filter.
    """
    FEED_URLS = ["https://www.sports.ru/rss/rubric.xml?s=208"]
