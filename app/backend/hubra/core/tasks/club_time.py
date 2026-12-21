"""Daily club jobs at the club's own hour, not at a UTC hour.

Beat runs these jobs every hour. A club acts once per day of its own, at the
first run at or after the job's hour in the club's time zone (Settings ›
Verein, Zurich by default; ``club_zone``). So the hour follows daylight
saving time, and a worker that was down at that hour catches up later the
same day.

A Redis key per job, club and local day keeps it to one run: a beat that
restarted, a task that arrived late or a second worker finds the day taken.
A run that fails gives the day back, so the next hour tries again. Without
Redis configured (tests, a bare development setup) only the run in the hour
itself acts, which an hourly beat sends once.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date, datetime, timezone
from typing import Any

from flask import current_app

from hubra.core.timeutil import as_utc

logger = logging.getLogger(__name__)

_KEY_PREFIX = "hubra:club-day"
# Long enough to outlive the local day in every time zone.
_TTL = 2 * 86400


def club_now(now: datetime | None = None) -> datetime:
    """*now* (default: the current time) in the current club's time zone."""
    from hubra.core.tasks.reminder_tasks import club_zone

    return as_utc(now or datetime.now(timezone.utc)).astimezone(club_zone())


def _club_key() -> str:
    from hubra.core.tenant.context import current_tenant

    tenant = current_tenant()
    return str(tenant.id) if tenant is not None else "public"


def _day_key(job: str, day: date) -> str:
    return f"{_KEY_PREFIX}:{job}:{_club_key()}:{day.isoformat()}"


def _redis_configured() -> bool:
    url = current_app.config.get("REDIS_URL") or ""
    return bool(url) and not url.startswith("memory")


def claim_club_day(job: str, hour: int, now: datetime | None = None) -> date | None:
    """The club's local date if *job* should run now, else None.

    Due from *hour* (club time) to the end of the club's day, once.
    """
    local = club_now(now)
    if local.hour < hour:
        return None
    day = local.date()
    if not _redis_configured():
        return day if local.hour == hour else None

    from hubra.core.redis_client import get_redis_client, mark_redis_down

    client = get_redis_client(timeout=2)
    if client is None:
        # Fail closed: a missed hour is caught up, a second run is not undone.
        logger.warning("club_day: Redis unavailable, %s waits for the next run", job)
        return None
    try:
        claimed = client.set(_day_key(job, day), "1", nx=True, ex=_TTL)
    except Exception:
        mark_redis_down()
        logger.warning("club_day: Redis failed, %s waits for the next run", job)
        return None
    return day if claimed else None


def release_club_day(job: str, day: date) -> None:
    """Give *day* back so the next hourly run tries *job* again."""
    if not _redis_configured():
        return
    from hubra.core.redis_client import get_redis_client

    client = get_redis_client(timeout=2)
    if client is None:
        return
    try:
        client.delete(_day_key(job, day))
    except Exception:
        logger.warning("club_day: could not release %s for %s", job, day, exc_info=True)


def run_on_club_day(
    job: str,
    hour: int,
    fn: Callable[[date], Any],
    now: datetime | None = None,
) -> Any:
    """Run ``fn(local_date)`` once per club day from *hour* club time.

    Call it inside one club (``per_tenant_job``).
    """
    day = claim_club_day(job, hour, now)
    if day is None:
        return {"skipped": "not due"}
    try:
        return fn(day)
    except Exception:
        release_club_day(job, day)
        raise
