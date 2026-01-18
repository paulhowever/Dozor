import asyncio
from datetime import datetime, timezone
from selectolax.parser import HTMLParser
from app.services.parser.base import BaseParser
from app.core.config import settings

class SportExpressParser(BaseParser):
    """
    SportExpress parser using curl_cffi to bypass Cloudflare.
    curl_cffi mimics browser TLS fingerprints (JA3/JA4).
    """
    URLS = [
        "https://m.sport-express.ru/football/",
        "https://m.sport-express.ru/search/?search_request=%D0%97%D0%B5%D0%BD%D0%B8%D1%82",
    ]

    def _norm(self, href: str) -> str:
        if href.startswith("//"): return "https:" + href
        if href.startswith("/"):  return "https://m.sport-express.ru" + href
        return href

    async def poll(self):
        items = []
        
        try:
            # Import curl_cffi for Cloudflare bypass
            from curl_cffi.requests import AsyncSession
        except ImportError:
            self.log.error("curl_cffi not installed, skipping SportExpress")
            return []
        
        async with AsyncSession(impersonate="chrome120") as session:
            for url in self.URLS:
                try:
                    # curl_cffi with Chrome impersonation bypasses Cloudflare
                    response = await session.get(
                        url,
                        timeout=30,
                        headers={
                            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                            "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
                        }
                    )
                    
                    if response.status_code == 403:
                        self.log.warning(f"403 Forbidden for {url} even with curl_cffi")
                        continue
                    
                    if response.status_code != 200:
                        self.log.warning(f"Status {response.status_code} for {url}")
                        continue
                    
                    html = HTMLParser(response.text)
                    
                    for a in html.css("a"):
                        href = a.attributes.get("href", "")
                        title = (a.text() or "").strip()
                        
                        if not href or not title:
                            continue
                        if len(title) < 10:
                            continue
                        
                        href = self._norm(href)
                        if "sport-express.ru" not in href:
                            continue
                        if "/football/" not in href:
                            continue
                        
                        items.append((href, title, datetime.now(timezone.utc)))
                        
                except Exception as e:
                    self.log.error(f"Error polling SportExpress ({url}): {e}")
        
        # Deduplicate by URL
        seen = set()
        unique_items = []
        for item in items:
            if item[0] not in seen:
                seen.add(item[0])
                unique_items.append(item)
        
        return unique_items
