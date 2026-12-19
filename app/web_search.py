"""Tavily web search (free plan: 1,000 credits a month, no card; a basic search costs 1 credit)."""
from __future__ import annotations

import httpx

from app.ai_budget import AiError, UsageLedger
from app.config import settings

MAX_SNIPPET = 900


def parse_results(resp: dict, limit: int) -> list[dict]:
    out = []
    for r in (resp or {}).get("results") or []:
        url, content = r.get("url"), (r.get("content") or "").strip()
        if not url or not content:
            continue
        out.append({"title": (r.get("title") or url)[:160], "url": url, "content": content[:MAX_SNIPPET],
                    "published": (r.get("published_date") or None)})
        if len(out) >= limit:
            break
    return out


class TavilyClient:
    def __init__(self, key: str, ledger: UsageLedger, base_url: str = "https://api.tavily.com", transport=None):
        self.key, self.ledger, self.base_url, self._transport = key, ledger, base_url.rstrip("/"), transport

    @property
    def configured(self) -> bool:
        return bool(self.key)

    async def search(self, query: str, *, topic: str = "news", time_range: str = "week", max_results: int = 4) -> list[dict]:
        if not self.configured:
            raise AiError("TAVILY_API_KEY is not set on the server")
        await self.ledger.reserve(1, query)
        body = {"query": query[:380], "search_depth": "basic", "topic": topic, "max_results": max_results, "chunks_per_source": 2,
                "include_published_date": True, "time_range": time_range}
        try:
            async with httpx.AsyncClient(timeout=30.0, transport=self._transport) as c:
                r = await c.post(f"{self.base_url}/search", json=body, headers={"Authorization": f"Bearer {self.key}"})
        except httpx.HTTPError as exc:
            raise AiError(f"Tavily search failed: {type(exc).__name__}") from exc
        if r.status_code == 200:
            return parse_results(r.json(), max_results)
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


ledger = UsageLedger("tavily", "credits", monthly_cap=settings.tavily_monthly_cap)
client = TavilyClient(settings.tavily_api_key, ledger, settings.tavily_base_url)
