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
