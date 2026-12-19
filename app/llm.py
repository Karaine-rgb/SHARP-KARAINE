"""Groq chat completions (OpenAI-compatible). Free-tier limits for the default model, from Groq's rate-limit page:
10 requests a minute, 100 a day, 8K tokens a minute. Nothing is retried; one request per Ask AI click."""
from __future__ import annotations

import asyncio
import time
from collections import deque

import httpx

from app.ai_budget import AiError, UsageLedger
from app.config import settings


def estimate_tokens(*texts: str) -> int:
    return sum(len(t) for t in texts) // 3 + 50          # about 3 characters a token is a cautious guess for names and numbers


class GroqClient:
    def __init__(self, key: str, model: str, ledger: UsageLedger, base_url: str = "https://api.groq.com/openai/v1", transport=None, *,
                 token_ledger: UsageLedger | None = None, tpm: int = 7000, min_gap_s: float = 7.0, sleep=asyncio.sleep, clock=time.monotonic):
        self.key, self.model, self.ledger, self.base_url, self._transport = key, model, ledger, base_url.rstrip("/"), transport
        self.token_ledger, self.tpm, self.min_gap_s, self._sleep, self._clock = token_ledger, tpm, min_gap_s, sleep, clock
        self._window: deque = deque()          # (time, tokens) of calls in the last minute
        self._last: float | None = None
        self.on_wait = None                    # optional callback(seconds) so a caller can show "waiting for the per-minute limit"

    async def _pace(self, est: int) -> None:
        """Wait (never fail) until this call fits under the tokens-per-minute and requests-per-minute limits."""
        if est > self.tpm:
            raise AiError(f"the prompt is too large for the per-minute token limit ({est} > {self.tpm}); it was not sent")
        waited = 0.0
        while True:
            now = self._clock()
            while self._window and now - self._window[0][0] >= 60.0:
                self._window.popleft()
            wait = 0.0
            if self._window and sum(t for _, t in self._window) + est > self.tpm:
                wait = 60.0 - (now - self._window[0][0]) + 0.5
            if self._last is not None and now - self._last < self.min_gap_s:
                wait = max(wait, self.min_gap_s - (now - self._last))
            if wait <= 0:
                return
            if waited + wait > 150:
                raise AiError("Groq's per-minute limit kept the request waiting too long; try again in a minute")
            if self.on_wait:
                self.on_wait(wait)
            await self._sleep(wait)
            waited += wait

    @property
    def configured(self) -> bool:
        return bool(self.key)

    async def chat(self, system: str, user: str, *, max_tokens: int = 1400, temperature: float = 0.3, reasoning: str | None = None) -> dict:
        if not self.configured:
            raise AiError("GROQ_API_KEY is not set on the server")
        est = estimate_tokens(system, user) + max_tokens
        await self.ledger.check(1)
        if self.token_ledger:
            await self.token_ledger.check(est)
        await self._pace(est)
        await self.ledger.reserve(1, self.model)
        self._last = self._clock()
        self._window.append((self._last, est))
        body = {"model": self.model, "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "temperature": temperature, "max_completion_tokens": max_tokens}
        if self.model.startswith("openai/gpt-oss"):
            body["reasoning_effort"] = reasoning or settings.groq_reasoning if reasoning != "default" else None   # low | medium | high (Groq docs)
            if body["reasoning_effort"] is None:
                del body["reasoning_effort"]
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
        used = int((j.get("usage") or {}).get("total_tokens") or est)
        if self._window:
            self._window[-1] = (self._window[-1][0], used)            # replace the estimate with what Groq actually counted
        if self.token_ledger:
            await self.token_ledger.record(used, self.model)
        text = ((j.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        if not text.strip():
            raise AiError("the model returned no text (it may have used its whole token allowance on reasoning); try again")
        return {"text": text.strip(), "usage": j.get("usage") or {}, "model": j.get("model") or self.model,
                "truncated": ((j.get("choices") or [{}])[0].get("finish_reason") == "length")}


ledger = UsageLedger("groq", "requests", daily_cap=settings.groq_daily_cap)
token_ledger = UsageLedger("groq_tokens", "tokens", daily_cap=settings.groq_daily_tokens)
client = GroqClient(settings.groq_api_key, settings.groq_model, ledger, settings.groq_base_url, token_ledger=token_ledger, tpm=settings.groq_tpm)
