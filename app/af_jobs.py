"""Background job: fetch full-time scores for linked matches once they should have finished."""
from __future__ import annotations

import asyncio
import logging

from app import af_service
from app.af_budget import BudgetExceeded
from app.af_client import AFError, AFNotConfigured
from app import af_client
from app.config import settings
from app.ws import manager

logger = logging.getLogger("af_jobs")


class ResultsJob:
    def __init__(self):
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        await af_client.budget.load_today()
        if settings.af_auto_results and af_client.client.configured:
            self._task = asyncio.get_running_loop().create_task(self._loop())
            logger.info("API-Football score job on: every %.0f min (daily cap %d)", settings.af_results_interval_min, settings.af_daily_cap)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def run_once(self) -> dict | None:
        try:
            report = await af_service.fetch_results(None, only_stale=True, max_requests=15)
        except (BudgetExceeded, AFNotConfigured) as exc:
            logger.info("score job skipped: %s", exc)
            return None
        except AFError as exc:
            logger.warning("score job: %s", exc)
            return None
        for u in report["updated"]:
            await manager.broadcast({"type": "match_update", "matchup_id": u["matchup_id"], "changed": True})
        if report["updated"] or report["errors"]:
            logger.info("score job: %d updated, %d request(s), errors %s", len(report["updated"]), report["requests_used"], report["errors"])
        return report

    async def _loop(self) -> None:
        await asyncio.sleep(90)
        while True:
            try:
                await self.run_once()
            except Exception:
                logger.exception("score job failed")
            await asyncio.sleep(max(300.0, settings.af_results_interval_min * 60))


results_job = ResultsJob()
