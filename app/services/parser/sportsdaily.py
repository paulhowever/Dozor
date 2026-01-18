import httpx
from datetime import datetime, timezone
from selectolax.parser import HTMLParser
from app.services.parser.base import BaseParser
from app.core.config import settings

class SportsdailyParser(BaseParser):
    """
    Sportsdaily.ru HTML parser.
    Parses football news from the main football section.
    """
    URLS = [
        "https://www.sportsdaily.ru/football/",
        "https://www.sportsdaily.ru/news/",
    ]

    HEADERS = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
    }

    def _norm(self, href: str) -> str:
        if href.startswith("//"): return "https:" + href
        if href.startswith("/"):  return "https://www.sportsdaily.ru" + href
        return href

    async def poll(self):
        items = []
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            for url in self.URLS:
                try:
                    r = await client.get(url, headers=self.HEADERS)
                    r.raise_for_status()
                    
                    html = HTMLParser(r.text)
                    
                    # Find article links - sportsdaily uses various link structures
                    for a in html.css("a[href*='/articles/'], a[href*='/news/']"):
                        href = a.attributes.get("href", "")
                        title = (a.text() or "").strip()
                        
                        if not href or not title:
                            continue
                        if len(title) < 15:  # Skip navigation links
                            continue
                        
                        href = self._norm(href)
                        if "sportsdaily.ru" not in href:
                            continue
                        
                        items.append((href, title, datetime.now(timezone.utc)))
                        
                except Exception as e:
                    self.log.error(f"Error polling Sportsdaily ({url}): {e}")
        
        # Deduplicate
        seen = set()
        unique = []
        for item in items:
            if item[0] not in seen:
                seen.add(item[0])
                unique.append(item)
        
        return unique
