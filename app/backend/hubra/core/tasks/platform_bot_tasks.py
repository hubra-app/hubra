"""Background jobs of the platform bot (``services.platform_bot``).

* ``tick`` (every minute): tells club servers when planned maintenance starts
  or ends, marks alerts resolved,
  installs /plattform and /wartung on the platform server, announces a new
  release, keeps the platform server's roles up to date, and once a day at 08:00 (platform time zone) posts the digest
  and the key-rotation reminder; reads the support threads
  (``services.support_discord``).
* ``approve_request``: Approve on a club request in Discord (setting the
  club up can take longer than Discord waits for an answer).
* ``post_security``: one security ping.
* ``sync_roles``: platform server roles of one person who just linked
  Discord (``services.platform_roles``; the tick syncs everyone every ten
  minutes, and in full once a day).
* ``club_notice``: maintenance notices to the clubs' servers.
* ``post_changelog``: one release note (Hubra or a plugin) in the changelog
  channel on Hubra's own server (``services.changelogs``; the tick finds
  new versions and sends them to the clubs as events).

None of them raise: a Discord problem is logged and must not turn into a
failed-task alert about itself.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from hubra.core.tasks import celery_app

_log = logging.getLogger(__name__)

DIGEST_HOUR = 8


def _step(name: str, fn, *args) -> None:
    try:
        fn(*args)
    except Exception as exc:  # noqa: BLE001
        _log.warning("platform bot tick: %s failed: %s", name, exc)
        try:
            from hubra.core.extensions import db

            db.session.rollback()
        except Exception:  # noqa: BLE001
            pass


def _maintenance() -> None:
    from hubra.core.services import platform_bot

    # Windows start and end by themselves; club servers hear about it here.
    platform_bot.window_notices()


def _daily(now: datetime) -> None:
    from hubra.core.services import platform_bot, platform_discord, platform_monitor

    local = now.astimezone(platform_bot._zone())
    if local.hour < DIGEST_HOUR:
        return
    channel, token = platform_discord._settings()
    if not channel or not token:
        return
    day = f"{local:%Y-%m-%d}"
    # Once per day, even with several workers and processes: the event log
    # says whether today's round ran, and a short Redis lock keeps two
    # processes from starting it in the same minute. When Redis times out
    # (a slow tick) the round waits for the next tick instead of falling
    # back to process memory, which a recycled worker child no longer has.
    # The lock is short so that a lost reply only delays the round.
    if platform_bot.daily_done(day):
        return
    if not platform_bot._claim(f"platform_bot:daily-lock:{day}", ex=120):
        return
    if platform_bot.daily_done(day):
        return
    platform_monitor.record("system", platform_bot.DAILY_KIND, day)
    _step("digest", platform_bot.send_digest, now)
    _step("keys", platform_bot.key_reminder, now)
    _step("roles (full)", _roles, True)


def _changelogs() -> None:
    from hubra.core.services import changelogs

    changelogs.announce()


def _support_threads() -> None:
    from hubra.core.services import support_discord

    support_discord.sync()


def _roles(force: bool = False) -> None:
    from hubra.core.services import platform_roles

    if force or platform_roles.due():
        platform_roles.sync(force=force)


@celery_app.task(name="hubra.core.tasks.platform_bot_tasks.tick", ignore_result=True)
def tick() -> None:
    from hubra.core.services import platform_bot, platform_discord

    now = datetime.now(timezone.utc)
    _step("maintenance", _maintenance)
    # New Hubra and plugin versions reach the clubs whether or not the
    # platform has a Discord log of its own.
    _step("changelogs", _changelogs)
    _step("support threads", _support_threads)
    channel, token = platform_discord._settings()
    if not channel or not token:
        return
    _step("resolve alerts", platform_bot.resolve_alerts)
    _step("commands", platform_bot.register_commands)
    _step("release", platform_bot.announce_release)
    _step("roles", _roles)
    _step("daily", _daily, now)


@celery_app.task(
    name="hubra.core.tasks.platform_bot_tasks.approve_request", ignore_result=True
)
def approve_request(req_id: int, user_id: int, interaction_token: str = "") -> None:
    from hubra.core.services import platform_bot

    try:
        text = platform_bot.approve_now(int(req_id), int(user_id))
    except Exception:  # noqa: BLE001
        _log.exception("platform bot: approving request %s failed", req_id)
        from hubra.core.extensions import db

        db.session.rollback()
        text = "Das hat nicht geklappt; der Fehler ist im Log."
    platform_bot.follow_up(interaction_token, text)


@celery_app.task(
    name="hubra.core.tasks.platform_bot_tasks.post_changelog", ignore_result=True
)
def post_changelog(kind: str, payload: dict, nonce: str = "") -> None:
    from hubra.core.services import changelogs

    try:
        changelogs.post_to_platform(kind, dict(payload), nonce)
    except Exception as exc:  # noqa: BLE001
        _log.warning("platform bot: changelog %s not posted: %s", kind, exc)


@celery_app.task(
    name="hubra.core.tasks.platform_bot_tasks.send_shipped_mails", ignore_result=True
)
def send_shipped_mails(item_id: str, version: str, user_ids: list) -> None:
    """The "shipped" mails of one roadmap item (``services.shipped``)."""
    from hubra.core.services import shipped

    try:
        shipped.send_mails(item_id, version, [int(u) for u in user_ids])
    except Exception as exc:  # noqa: BLE001
        _log.warning("shipped mails for %s not sent: %s", item_id, exc)


@celery_app.task(
    name="hubra.core.tasks.platform_bot_tasks.post_security", ignore_result=True
)
def post_security(title: str, lines: list, level: str = "warning") -> None:
    from hubra.core.services import platform_bot

    try:
        platform_bot.post_security_now(title, list(lines), level)
    except Exception as exc:  # noqa: BLE001
        _log.warning("platform bot: security ping not posted: %s", exc)


@celery_app.task(
    name="hubra.core.tasks.platform_bot_tasks.club_notice", ignore_result=True
)
def club_notice(kind: str, payload: dict) -> None:
    from hubra.core.services import platform_bot

    try:
        sent = platform_bot.send_club_notices(kind, payload or {})
        _log.info("platform notice %s went to %s club servers", kind, sent)
    except Exception:  # noqa: BLE001
        _log.warning("platform bot: club notice %s failed", kind, exc_info=True)


@celery_app.task(
    name="hubra.core.tasks.platform_bot_tasks.sync_roles", ignore_result=True
)
def sync_roles(user_id: int) -> None:
    from hubra.core.services import platform_roles

    try:
        platform_roles.sync([int(user_id)], force=True)
    except Exception as exc:  # noqa: BLE001
        _log.warning("platform bot: roles of user %s not synced: %s", user_id, exc)
