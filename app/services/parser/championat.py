from app.services.parser.rss_base import RssParser


class ChampionatParser(RssParser):
    """
    Championat.com news feed.

    The previous URL (/rss/football) started answering 404 and the source went
    silent unnoticed. The site-wide /rss/news/ also works but mixes in hockey,
    boxing and cinema, which only feeds false positives into the keyword filter.
    """

    FEED_URLS = ["https://www.championat.com/rss/news/football/"]
    MAX_ENTRIES = 30

    # Тревога о тишине. Худшая дневная пауза без нового адреса — 1.84 ч
    # (сб 03.10 07:24 → 09:15), запас 1.6×. Подогнано на 12.3 суток корпуса,
    # пересчитать ~11.11 по журналу пауз, docs/BASELINE.md.
    SILENCE_HOURS = 3
