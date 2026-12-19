"""Background jobs: scores, team news and consensus odds, each within the daily request cap."""
from __future__ import annotations

import asyncio
import logging

from app import bsd_client, bsd_extra, bsd_service
from app.bsd_budget import BudgetExceeded
from app.bsd_client import BsdError, BsdNotConfigured
from app.config import settings
from app.ws import manager

logger = logging.getLogger("bsd_jobs")


class BsdJobs:
    def __init__(self):
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        await bsd_client.budget.load_today()
        if bsd_client.client.configured and (settings.bsd_auto_results or settings.bsd_auto_news or settings.bsd_auto_odds):
            self._task = asyncio.get_running_loop().create_task(self._loop())
            logger.info("BSD jobs on (results %s, news %s, odds %s), every %.0f min, daily cap %d",
                        settings.bsd_auto_results, settings.bsd_auto_news, settings.bsd_auto_odds, settings.bsd_job_interval_min, settings.bsd_daily_cap)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def run_once(self) -> dict:
        out: dict = {}
        steps = []
        if settings.bsd_auto_results:
            steps.append(("results", lambda: bsd_service.fetch_results(None, only_stale=True, max_requests=60)))
        if settings.bsd_auto_news:
            steps.append(("news", lambda: bsd_service.refresh_news_round(None)))
        if settings.bsd_auto_odds:
            steps.append(("odds", lambda: bsd_service.fetch_odds_round(None)))
        if settings.bsd_auto_odds:      # the forecast, Polymarket, schedule and context reads share the odds switch
            steps.append(("forecasts", lambda: bsd_extra.refresh_forecasts_round(None)))
            steps.append(("schedule", lambda: bsd_extra.check_schedule_round(None)))
            steps.append(("context", lambda: bsd_extra.refresh_context_round(None)))
        for name, call in steps:
            try:
                out[name] = await call()
            except (BudgetExceeded, BsdNotConfigured) as exc:
                logger.info("%s skipped: %s", name, exc)
                break
            except BsdError as exc:
                logger.warning("%s: %s", name, exc)
        for u in (out.get("results") or {}).get("updated", []):
            await manager.broadcast({"type": "match_update", "matchup_id": u["matchup_id"], "changed": True})
        for key in ("refreshed", "fetched", "checked"):
            for part in ("news", "odds", "forecasts", "schedule", "context"):
                for f in (out.get(part) or {}).get(key, []):
                    await manager.broadcast({"type": "match_update", "matchup_id": f["matchup_id"], "changed": True})
        return out

    async def _loop(self) -> None:
        await asyncio.sleep(90)
        while True:
            try:
                await self.run_once()
            except Exception:
                logger.exception("BSD job pass failed")
            await asyncio.sleep(max(300.0, settings.bsd_job_interval_min * 60))


jobs = BsdJobs()
