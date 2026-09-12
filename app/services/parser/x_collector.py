import logging
import httpx
from datetime import datetime
from app.services.parser.base import BaseParser
from app.core.config import settings

class XParser(BaseParser):
    API_URL = "https://api.twitter.com/2/tweets/search/recent"

    async def poll(self):
        if not settings.X_BEARER:
            return []

        items = []
        headers = {"Authorization": f"Bearer {settings.X_BEARER}"}
        
        # Build query parts
        parts = []
        
        if settings.ACCOUNTS_X:
            # from:user1 OR from:user2
            accounts_part = " OR ".join([f"from:{acc}" for acc in settings.ACCOUNTS_X])
            parts.append(f"({accounts_part})")
            
        if settings.X_KEYWORDS:
            # keyword1 OR keyword2
            keywords_part = " OR ".join(settings.X_KEYWORDS)
            parts.append(f"({keywords_part})")
            
        if not parts:
            self.log.warning("XParser: No accounts or keywords configured.")
            return []
            
        # Combine with logic
        # If we have both accounts and keywords, generic logic is:
        # (accounts) (keywords) -> strict AND (tweet must be from account AND contain keyword)
        # However, to avoid "silent failures" if user wants ALL tweets from accounts,
        # we log what we are doing.
        query = " ".join(parts)
        
        self.log.info(f"XParser polling with query: '{query}'")

        params = {
            "query": query,
            "max_results": 10,
            "tweet.fields": "created_at,id,text"
        }

        try:
            async with httpx.AsyncClient(timeout=20) as client:
                r = await client.get(self.API_URL, headers=headers, params=params)
                
                if r.status_code != 200:
                    self.log.error(f"X API Error: {r.status_code} {r.text}")
                    return []
                
                data = r.json()
                meta = data.get("meta", {})
                result_count = meta.get("result_count", 0)
                
                if result_count == 0 or "data" not in data:
                    self.log.info(f"XParser: No new tweets found (count={result_count})")
                    return []

                self.log.info(f"XParser: Found {result_count} tweets")

                for tweet in data["data"]:
                    tid = tweet["id"]
                    text = tweet["text"]
                    created_at = tweet["created_at"] # ISO 8601
                    
                    # Parse date
                    dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
                    
                    link = f"https://twitter.com/i/web/status/{tid}"
                    items.append((link, text, dt))

        except Exception as e:
            self.log.error(f"Error polling X: {type(e).__name__}: {e}",
                           exc_info=self.log.isEnabledFor(logging.DEBUG, exc_info=True))

        return items
