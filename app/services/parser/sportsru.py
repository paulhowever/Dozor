from app.services.parser.rss_base import RssParser


class SportsRuParser(RssParser):
    """
    Sports.ru football feed (rubric 208).

    Sports.ru has no per-club feed — team pages carry no RSS autodiscovery and
    the /rss/<team>/ paths answer 404 — so the football rubric is the narrowest
    feed available and Zenit items are picked out by the relevance filter.
    """

    FEED_URLS = ["https://www.sports.ru/rss/rubric.xml?s=208"]

    # Тревога о тишине. Худшая дневная пауза без нового адреса — 1.13 ч, запас
    # 2.7×; ночные доходят до 6.6 ч, но ночь не копится. Подогнано на 12.3 суток
    # корпуса, пересчитать ~11.11 по журналу пауз, docs/BASELINE.md.
    SILENCE_HOURS = 3
