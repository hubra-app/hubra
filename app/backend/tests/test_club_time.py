"""Daily club jobs at the club's own hour (hubra.core.tasks.club_time)."""

from datetime import date, datetime, timezone
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from celery.schedules import crontab

from hubra.core.tasks import club_time

WINTER_8_LOCAL = datetime(2026, 1, 15, 7, 0, tzinfo=timezone.utc)  # 08:00 CET
SUMMER_8_LOCAL = datetime(2026, 7, 15, 6, 0, tzinfo=timezone.utc)  # 08:00 CEST


class FakeRedis:
    def __init__(self):
        self.keys = {}

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.keys:
            return None
        self.keys[key] = value
        return True

    def delete(self, key):
        self.keys.pop(key, None)


@pytest.fixture
def redis(app):
    fake = FakeRedis()
    with (
        app.app_context(),
        patch.object(club_time, "_redis_configured", return_value=True),
        patch("hubra.core.redis_client.get_redis_client", return_value=fake),
    ):
        yield fake


@pytest.fixture
def no_redis(app):
    with (
        app.app_context(),
        patch.object(club_time, "_redis_configured", return_value=False),
    ):
        yield


def _zone(name):
    return patch(
        "hubra.core.tasks.reminder_tasks.club_zone", return_value=ZoneInfo(name)
    )


# ── Club time ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("now", [WINTER_8_LOCAL, SUMMER_8_LOCAL])
def test_eight_club_time_in_winter_and_summer(app, now):
    with app.app_context(), _zone("Europe/Zurich"):
        assert club_time.club_now(now).hour == 8


def test_naive_times_count_as_utc(app):
    with app.app_context(), _zone("Europe/Zurich"):
        assert club_time.club_now(datetime(2026, 1, 15, 7, 0)).hour == 8


@pytest.mark.parametrize(
    ("utc_hour", "due"),
    [(6, False), (7, True), (8, False)],
)
def test_winter_zurich_club_runs_at_seven_utc(no_redis, utc_hour, due):
    now = datetime(2026, 1, 15, utc_hour, 0, tzinfo=timezone.utc)
    with _zone("Europe/Zurich"):
        day = club_time.claim_club_day("job", 8, now)
    assert (day == date(2026, 1, 15)) is due


@pytest.mark.parametrize(
    ("utc_hour", "due"),
    [(5, False), (6, True), (7, False)],
)
def test_summer_zurich_club_runs_at_six_utc(no_redis, utc_hour, due):
    now = datetime(2026, 7, 15, utc_hour, 0, tzinfo=timezone.utc)
    with _zone("Europe/Zurich"):
        day = club_time.claim_club_day("job", 8, now)
    assert (day == date(2026, 7, 15)) is due


def test_club_day_is_the_local_date(no_redis):
    # 08:00 in Auckland is still the evening before in UTC.
    now = datetime(2026, 1, 14, 19, 0, tzinfo=timezone.utc)
    with _zone("Pacific/Auckland"):
        assert club_time.claim_club_day("job", 8, now) == date(2026, 1, 15)


# ── Once a day ───────────────────────────────────────────────────────────────


def test_claimed_once_per_club_day(redis):
    with _zone("Europe/Zurich"):
        assert club_time.claim_club_day("job", 8, WINTER_8_LOCAL) == date(2026, 1, 15)
        # A beat restart or a late task in the same hour, and the next hours.
        assert club_time.claim_club_day("job", 8, WINTER_8_LOCAL) is None
        later = datetime(2026, 1, 15, 15, 0, tzinfo=timezone.utc)
        assert club_time.claim_club_day("job", 8, later) is None
        next_day = datetime(2026, 1, 16, 7, 0, tzinfo=timezone.utc)
        assert club_time.claim_club_day("job", 8, next_day) == date(2026, 1, 16)


def test_late_run_catches_up_the_same_day(redis):
    # The worker was down at 08:00; the 11:00 run does the day's work.
    eleven = datetime(2026, 1, 15, 10, 0, tzinfo=timezone.utc)
    with _zone("Europe/Zurich"):
        assert club_time.claim_club_day("job", 8, eleven) == date(2026, 1, 15)


def test_not_before_the_hour(redis):
    seven = datetime(2026, 1, 15, 6, 0, tzinfo=timezone.utc)
    with _zone("Europe/Zurich"):
        assert club_time.claim_club_day("job", 8, seven) is None
    assert redis.keys == {}


def test_jobs_and_clubs_claim_separately(redis):
    with _zone("Europe/Zurich"):
        assert club_time.claim_club_day("a", 8, WINTER_8_LOCAL)
        assert club_time.claim_club_day("b", 8, WINTER_8_LOCAL)
        with patch.object(club_time, "_club_key", return_value="7"):
            assert club_time.claim_club_day("a", 8, WINTER_8_LOCAL)


def test_redis_failure_waits_for_the_next_run(app):
    broken = MagicMock()
    broken.set.side_effect = ConnectionError("down")
    with (
        app.app_context(),
        _zone("Europe/Zurich"),
        patch.object(club_time, "_redis_configured", return_value=True),
        patch("hubra.core.redis_client.get_redis_client", return_value=broken),
    ):
        assert club_time.claim_club_day("job", 8, WINTER_8_LOCAL) is None


def test_failed_run_gives_the_day_back(redis):
    def boom(day):
        raise RuntimeError("smtp down")

    with _zone("Europe/Zurich"):
        with pytest.raises(RuntimeError):
            club_time.run_on_club_day("job", 8, boom, WINTER_8_LOCAL)
        ran = []
        club_time.run_on_club_day("job", 8, ran.append, WINTER_8_LOCAL)
    assert ran == [date(2026, 1, 15)]


# ── The finance jobs ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("runner", "inner", "utc_hour"),
    [
        ("_generate_invoices_club_time", "_generate_invoices", 7),
        ("_send_overdue_reminders_club_time", "_send_overdue_reminders", 8),
        ("_fee_adjustment_reminders_club_time", "_fee_adjustment_reminders", 8),
    ],
)
def test_finance_jobs_run_once_at_the_club_hour(db, redis, runner, inner, utc_hour):
    from hubra.core.tasks import finance_tasks

    body = MagicMock(return_value={"done": 1})
    before = datetime(2026, 1, 15, utc_hour - 1, 0, tzinfo=timezone.utc)
    at = datetime(2026, 1, 15, utc_hour, 0, tzinfo=timezone.utc)
    with (
        _zone("Europe/Zurich"),
        patch.object(getattr(finance_tasks, inner), "__wrapped__", body),
    ):
        run = getattr(finance_tasks, runner)
        run(now=before)
        run(now=at)
        run(now=at)
    body.assert_called_once_with(today=date(2026, 1, 15))


def test_beat_sends_the_club_jobs_hourly(app):
    from hubra.core.tasks import celery_app

    beat = celery_app.conf.beat_schedule
    for name in (
        "generate-invoices-club-time",
        "send-overdue-reminders-club-time",
        "fee-adjustment-reminders-club-time",
    ):
        schedule = beat[name]["schedule"]
        assert schedule.hour == set(range(24)), name
    for old in (
        "generate-invoices-daily",
        "send-overdue-reminders-daily",
        "fee-adjustment-reminders-daily",
    ):
        assert old not in beat


@pytest.mark.parametrize(
    "name", ["collect-open-items", "trial-signups-purge", "privacy-retention"]
)
def test_daily_module_jobs_run_at_a_fixed_hour(app, name):
    from hubra.core.tasks import celery_app

    schedule = celery_app.conf.beat_schedule[name]["schedule"]
    assert isinstance(schedule, crontab)
    assert len(schedule.hour) == 1 and len(schedule.minute) == 1
