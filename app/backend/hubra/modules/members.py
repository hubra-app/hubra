"""Members: directory, membership applications and tiers."""

from hubra.core.contracts import query_contract
from hubra.core.modules import Blueprint, Module, NavItem, Schedule
from hubra.core.contracts.search import search_contract
from celery.schedules import crontab

_C = "hubra.api.members.contracts"

module = Module(
    code="members",
    name="Members",
    description="Member directory, profiles, applications and membership tiers",
    required=True,
    depends_on=("core",),
    blueprints=(
        Blueprint(
            "hubra.api.members.routes",
            "members_bp",
            "/api/v1/app/members",
        ),
        Blueprint(
            "hubra.api.applications.routes",
            "applications_bp",
            "/api/v1/app/applications",
        ),
        Blueprint(
            "hubra.api.tiers.routes",
            "tiers_bp",
            "/api/v1/app/tiers",
        ),
    ),
    nav=(
        NavItem(
            "/app/members",
            "shell.nav.members",
            "users",
            order=10,
            perms=("members.members.read",),
        ),
        NavItem(
            "/app/members/applications",
            "shell.nav.applications",
            "user-plus",
            order=12,
            perms=("applications.applications.read",),
        ),
        NavItem(
            "/app/members/tiers",
            "shell.nav.membershipTiers",
            "stairs",
            order=13,
            perms=("tiers.tiers.read",),
            parent="/app/members",
        ),
    ),
    tables=(
        "members",
        "member_consents",
        "member_groups",
        "member_roles",
        "membership_tiers",
        "payment_plans",
        "member_fee_adjustments",
        "applications",
        "signup_sources",
    ),
    tasks=("hubra.core.tasks.digest_tasks", "hubra.core.tasks.privacy_tasks"),
    # The weekly digest goes out on Monday morning, club time; the hourly
    # run finds the hour in each club's time zone.
    schedule=(
        Schedule(
            "weekly-digest",
            "hubra.core.tasks.digest_tasks.send_weekly_digests_task",
            3600,
        ),
        # Former members past the club's retention period (off by default).
        Schedule(
            "privacy-retention",
            "hubra.core.tasks.privacy_tasks.purge_former_members_task",
            crontab(hour=2, minute=35),
        ),
    ),
    # What plugins use instead of the members services (docs/contracts.md).
    provides=(
        search_contract(
            "members", "hubra.api.search.sources:members", perm="members.members.read"
        ),
        query_contract(
            "members.badge.lookup",
            f"{_C}:lookup",
            input=f"{_C}:BadgeRef",
            output=f"{_C}:BadgeMember",
            description="The club member behind a member badge number",
        ),
    ),
)
