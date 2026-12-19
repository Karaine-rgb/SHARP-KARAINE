"""Groq chat completions (OpenAI-compatible). Free-tier limits for the default model, from Groq's rate-limit page:
10 requests a minute, 100 a day, 8K tokens a minute. Nothing is retried; one request per Ask AI click."""
from __future__ import annotations

import httpx

from app.ai_budget import AiError, UsageLedger
from app.config import settings


class GroqClient:
    def __init__(self, key: str, model: str, ledger: UsageLedger, base_url: str = "https://api.groq.com/openai/v1", transport=None):
        self.key, self.model, self.ledger, self.base_url, self._transport = key, model, ledger, base_url.rstrip("/"), transport

    @property
    def configured(self) -> bool:
        return bool(self.key)

    async def chat(self, system: str, user: str, *, max_tokens: int = 1400, temperature: float = 0.3) -> dict:
        if not self.configured:
            raise AiError("GROQ_API_KEY is not set on the server")
        await self.ledger.reserve(1, self.model)
        body = {"model": self.model, "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "temperature": temperature, "max_completion_tokens": max_tokens}
        if self.model.startswith("openai/gpt-oss"):
            body["reasoning_effort"] = "low"            # supported values: low, medium, high (Groq docs); less reasoning = fewer tokens
        try:
            async with httpx.AsyncClient(timeout=90.0, transport=self._transport) as c:
                r = await c.post(f"{self.base_url}/chat/completions", json=body, headers={"Authorization": f"Bearer {self.key}"})
        except httpx.HTTPError as exc:
            raise AiError(f"Groq request failed: {type(exc).__name__}") from exc
        if r.status_code != 200:
            detail = ""
            try:
                detail = str((r.json().get("error") or {}).get("message") or "")[:240]
            except ValueError:
                pass
            if r.status_code in (401, 403):
                self.ledger.block("Groq rejected the key (check GROQ_API_KEY); the AI is off until the server restarts")
                raise AiError(self.ledger.blocked)
            if r.status_code == 429:
                wait = r.headers.get("retry-after")
                raise AiError(f"Groq says a limit is reached (429){f'; retry in {wait} s' if wait else ''}: {detail}")
            raise AiError(f"Groq HTTP {r.status_code}: {detail}")
        j = r.json()
        text = ((j.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        if not text.strip():
            raise AiError("the model returned no text (it may have used its whole token allowance on reasoning); try again")
        return {"text": text.strip(), "usage": j.get("usage") or {}, "model": j.get("model") or self.model}


ledger = UsageLedger("groq", "requests", daily_cap=settings.groq_daily_cap, min_gap_s=7.0)
client = GroqClient(settings.groq_api_key, settings.groq_model, ledger, settings.groq_base_url)
