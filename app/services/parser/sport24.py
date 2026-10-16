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

    # Не охраняется, и это явно, а не по умолчанию. Тишина здесь — норма:
    # 37.7 ч без нового адреса по published (пт 11.09 20:05 → вс 13.09 09:45),
    # 12.42 ч в окнах жизни бота; порог в 4 дневных часа дал бы на истории
    # 8 ложных тревог. Судьбу источника решает P-46.
    SILENCE_HOURS = None
