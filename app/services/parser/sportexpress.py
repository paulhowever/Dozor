from app.services.parser.rss_base import RssParser


class SportExpressParser(RssParser):
    """
    Sport-Express materials feed.

    Scraping the site is not possible any more: every public page answers 403,
    including through curl_cffi with a spoofed TLS fingerprint. This feed is
    served without that protection and carries real publication dates.

    It is site-wide (football, hockey, tennis, cybersport...), hence SECTION.
    """
    FEED_URLS = ["https://www.sport-express.ru/services/materials/news/se/"]
    SECTION = "/football/"
