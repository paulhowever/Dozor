import httpx
from datetime import datetime, timezone
from selectolax.parser import HTMLParser
from app.services.parser.base import BaseParser


class SovsportParser(BaseParser):
    """
    Sovsport.ru (Советский Спорт) HTML parser.
    Parses football and RPL news.
    """
    BASE_URL = "https://www.sovsport.ru"

    URLS = [
        "https://www.sovsport.ru/football",
        "https://www.sovsport.ru/football/10015-rpl",  # RPL section
    ]

    HEADERS = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
    }

    async def poll(self):
        items = []
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            for url in self.URLS:
                try:
                    r = await client.get(url, headers=self.HEADERS)
                    r.raise_for_status()
                    
                    html = HTMLParser(r.text)
                    
                    # Find article links - sovsport uses various structures
                    for a in html.css("a[href*='/football/'], a[href*='/news/']"):
                        href = a.attributes.get("href", "")
                        title = (a.text() or "").strip()
                        
                        if not href or not title:
                            continue
                        if len(title) < 15:
                            continue
                        # Skip category/section links
                        if title.lower() in ["футбол", "рпл", "новости", "все новости"]:
                            continue
                        
                        href = self._norm(href)
                        if "sovsport.ru" not in href:
                            continue
                        
                        # Strict section check
                        if "/football/" not in href:
                            continue
                        
                        items.append((href, title, datetime.now(timezone.utc)))
                        
                except Exception as e:
                    self.log.error(f"Error polling Sovsport ({url}): {e}")

        return self._dedupe(items)
