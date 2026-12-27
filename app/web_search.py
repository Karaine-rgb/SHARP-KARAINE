"""Tavily web search (free plan: 1,000 credits a month, no card; a basic search costs 1 credit)."""
from __future__ import annotations

from datetime import datetime
from email.utils import parsedate_to_datetime

import httpx

from app.ai_budget import AiError, UsageLedger
from app.config import settings

MAX_SNIPPET = 900
MAX_PAGE = 2600          # characters kept from each page read in full (the passages most relevant to the query)
# Tavily's own "knowledge" pages (company profiles) and social posts came back as noise in a live test.
# Tips sites publish generated line-ups and betting copy, not reporting.
EXCLUDE_DOMAINS = ["tavily.com", "facebook.com", "instagram.com", "tiktok.com", "forebet.com", "feedinco.com", "footballdream.in", "predictz.com", "windrawwin.com", "freesupertips.com",
                   "oddspedia.com", "oddschecker.com", "betting.betfair.com", "sportytrader.com", "tips.gg", "saintpicks.com", "sportpesa.com"]


def iso_date(value) -> str | None:
    """Tavily gives dates as RFC 2822 ("Wed, 16 Dec 2026 06:03:00 GMT") or ISO; show them as YYYY-MM-DD."""
    if not value:
        return None
    text = str(value).strip()
    for parse in (lambda t: parsedate_to_datetime(t), lambda t: datetime.fromisoformat(t.replace("Z", "+00:00"))):
        try:
            return parse(text).date().isoformat()
        except (TypeError, ValueError, IndexError):
            continue
    return text[:10]


def parse_results(resp: dict, limit: int) -> list[dict]:
    out = []
    for r in (resp or {}).get("results") or []:
        url, content = r.get("url"), (r.get("content") or "").strip()
        if not url or not content:
            continue
        out.append({"title": (r.get("title") or url)[:160], "url": url, "content": content[:MAX_SNIPPET],
                    "published": iso_date(r.get("published_date"))})
        if len(out) >= limit:
            break
    return out


class TavilyClient:
    def __init__(self, key: str, ledger: UsageLedger, base_url: str = "https://api.tavily.com", transport=None):
        self.key, self.ledger, self.base_url, self._transport = key, ledger, base_url.rstrip("/"), transport

    @property
    def configured(self) -> bool:
        return bool(self.key)

    async def _post(self, path: str, body: dict, timeout: float = 30.0) -> httpx.Response:
        try:
            async with httpx.AsyncClient(timeout=timeout, transport=self._transport) as c:
                return await c.post(f"{self.base_url}{path}", json=body, headers={"Authorization": f"Bearer {self.key}"})
        except httpx.HTTPError as exc:
            raise AiError(f"Tavily request failed: {type(exc).__name__}") from exc

    async def extract(self, urls: list[str], query: str, *, chunks: int = 4) -> list[dict]:
        """The passages of each page most relevant to `query` (1 credit per 5 pages read). Pages that cannot be fetched are skipped."""
        if not self.configured:
            raise AiError("TAVILY_API_KEY is not set on the server")
        urls = urls[:10]
        if not urls:
            return []
        await self.ledger.reserve(-(-len(urls) // 5), f"extract {len(urls)}")
        r = await self._post("/extract", {"urls": urls, "query": query[:380], "chunks_per_source": chunks, "extract_depth": "basic", "format": "text"}, timeout=60.0)
        if r.status_code != 200:
            self._raise(r)
        out = []
        for x in (r.json().get("results") or []):
            text = (x.get("raw_content") or "").strip()
            if x.get("url") and text:
                out.append({"url": x["url"], "content": text[:MAX_PAGE]})
        return out

    def _raise(self, r: httpx.Response) -> None:
        detail = ""
        try:
            j = r.json()
            detail = str((j.get("detail") or {}).get("error") if isinstance(j.get("detail"), dict) else j.get("detail") or j.get("error") or "")[:200]
        except ValueError:
            pass
        if r.status_code in (401, 403):
            self.ledger.block("Tavily rejected the key (check TAVILY_API_KEY); searching is off until the server restarts")
            raise AiError(self.ledger.blocked)
        if r.status_code == 429 or r.status_code in (432, 433):
            raise AiError(f"Tavily says the plan's limit is reached ({r.status_code}): {detail}")
        raise AiError(f"Tavily HTTP {r.status_code}: {detail}")

    async def search(self, query: str, *, topic: str = "news", time_range: str = "week", max_results: int = 4, include_domains: list[str] | None = None,
                     country: str | None = None, language: str | None = None) -> list[dict]:
        """`country` / `language` boost local-media results (Tavily: only with topic "general"); `include_domains` restricts to those sites."""
        if not self.configured:
            raise AiError("TAVILY_API_KEY is not set on the server")
        await self.ledger.reserve(1, query)
        body = {"query": query[:380], "search_depth": "basic", "topic": topic, "max_results": max_results, "chunks_per_source": 2,
                "include_published_date": True, "time_range": time_range}
        if country:
            body["topic"] = "general"                  # Tavily's country boost exists only for the general topic
            body["country"] = country
        if language:
            body["language"] = language
        if include_domains:
            body["include_domains"] = include_domains
        else:
            body["exclude_domains"] = EXCLUDE_DOMAINS
        r = await self._post("/search", body)
        if r.status_code == 200:
            return parse_results(r.json(), max_results)
        self._raise(r)


ledger = UsageLedger("tavily", "credits", monthly_cap=settings.tavily_monthly_cap)
client = TavilyClient(settings.tavily_api_key, ledger, settings.tavily_base_url)
