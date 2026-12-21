"""Finance Celery tasks — periodic invoice generation and overdue reminders."""

from __future__ import annotations

import base64
import logging
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING


from hubra.core.extensions import db
from hubra.core.modules import emit, per_tenant_job
from hubra.core.modules.events import INVOICE_OVERDUE
from hubra.core.tasks import celery_app
from hubra.core.tasks.club_time import run_on_club_day
from hubra.core.services.mail_format import mail_date
from hubra.core.pricing import (
    billing_cycle_for,
    calculate_invoice_amount,
    deductions_by_tier,
    first_fee_share,
    membership_period,
    period_window,
    prorate,
)
from hubra.core.services.email import DEFAULT_LANG
from hubra.core.services.mail_i18n import render_mail_template

if TYPE_CHECKING:
    from hubra.core.models.finance import Invoice

logger = logging.getLogger(__name__)


def _render_invoice_generated(
    name: str,
    invoice_id: int,
    amount: float,
    due_date: date,
    portal_url: str,
    *,
    lang: str = DEFAULT_LANG,
) -> tuple[str, str, str]:
    """Render invoice_generated email templates, returning (subject, html, text)."""
    from hubra.core.services.email import club_display_name

    club_name = club_display_name()
    # render_mail_template returns (html, text, subject).
    body_html, body_text, subject = render_mail_template(
        "invoice_generated",
        locale=lang,
        name=name,
        club_name=club_name,
        invoice_id=invoice_id,
        amount_formatted=f"CHF {amount:.2f}",
        due_date=mail_date(due_date, lang),
        portal_url=portal_url,
    )
    return subject, body_html, body_text


def _render_invoice_reminder(
    name: str,
    invoice_id: int,
    amount: float,
    due_date: date,
    portal_url: str,
    *,
    lang: str = DEFAULT_LANG,
) -> tuple[str, str, str]:
    """Render invoice_reminder email templates, returning (subject, html, text)."""
    from hubra.core.services.email import club_display_name

    club_name = club_display_name()
    # render_mail_template returns (html, text, subject).
    body_html, body_text, subject = render_mail_template(
        "invoice_reminder",
        locale=lang,
        name=name,
        club_name=club_name,
        invoice_id=invoice_id,
        amount_formatted=f"CHF {amount:.2f}",
        due_date=mail_date(due_date, lang),
        portal_url=portal_url,
    )
    return subject, body_html, body_text


def _dispatch_invoice_email(
    invoice: Invoice,
    member: object,
    subject: str,
    body_html: str,
    body_text: str,
    reminder_type: str,
    attachments: list | None = None,
) -> None:
    """Dispatch invoice email via Celery and record in InvoiceReminderHistory.

    Must be called *after* the invoice has been flushed so it has an ID.

    Email dispatch failures are caught and logged — the InvoiceReminderHistory
    entry is still recorded so the audit trail is complete.
    """
    if not member.email:  # type: ignore[attr-defined]
        _record_reminder_history(
            invoice, member, reminder_type, False, "no email address"
        )
        return

    from hubra.core.tasks.after_commit import delay_after_commit
    from hubra.core.tasks.email_tasks import send_email_task

    try:
        # Sent once the invoice is committed: a club whose run fails later
        # rolls the invoice back, and the next run would bill (and mail) again.
        delay_after_commit(
            send_email_task,
            to_email=member.email,  # type: ignore[attr-defined]
            to_name=member.name,  # type: ignore[attr-defined]
            subject=subject,
            body_html=body_html,
            body_text=body_text,
            attachments=attachments,
        )
        success = True
        error_message = None
    except Exception as exc:
        logger.warning(
            "invoice_email_dispatch_failed invoice_id=%s error=%s",
            invoice.id,
            exc,
        )
        success = False
        error_message = str(exc)

    _record_reminder_history(invoice, member, reminder_type, success, error_message)


# Days before the due date a member hears that an invoice is due soon.
DUE_SOON_DAYS = 3
INVOICES_LINK = "/app/account/settings/membership"


def _tell_member(invoice: Invoice, title: str, topic: str) -> None:
    """A notice about one of the member's invoices: the bell, and a Discord
    direct message when they turned *topic* on there."""
    from hubra.core.notifications.services import notify_member

    if not invoice.member_id:
        return
    notify_member(
        invoice.member_id,
        "warning" if "overdue" in title else "info",
        title,
        f"CHF {float(invoice.amount):,.2f} · {invoice.due:%d.%m.%Y}".replace(",", "'"),
        link=INVOICES_LINK,
        topic=topic,
    )


def _notify_due_soon(today: date) -> int:
    """Members' open invoices due in ``DUE_SOON_DAYS`` days (the daily run
    finds each once)."""
    from sqlalchemy import select
    from hubra.core.models.finance import Invoice

    rows = db.session.scalars(
        select(Invoice)
        .where(Invoice.status == "Open")
        .where(Invoice.member_id.is_not(None))
        .where(Invoice.due == today + timedelta(days=DUE_SOON_DAYS))
    ).all()
    for invoice in rows:
        _tell_member(invoice, "Invoice due soon", "payments")
    return len(rows)


def _record_reminder_history(
    invoice: Invoice,
    member: object,
    reminder_type: str,
    success: bool,
    error_message: str | None,
) -> None:
    """Insert an InvoiceReminderHistory row."""
    from hubra.core.models.invoice_reminder import InvoiceReminderHistory

    history = InvoiceReminderHistory(
        invoice_id=invoice.id,
        reminder_type=reminder_type,
        recipient_email=member.email or "",  # type: ignore[attr-defined]
        recipient_name=member.name,  # type: ignore[attr-defined]
        success=success,
        error_message=error_message,
    )
    db.session.add(history)


def _membership_invoice_in(
    member_id: int, start: date, end: date, cycle: str | None
) -> int | None:
    """A membership invoice of the member, paid or not, that covers part of
    the period start..end. One from before invoices kept their period covers
    the calendar period it was issued in; so a club that moves its billing
    date bills nobody twice for the same months."""
    from sqlalchemy import select
    from hubra.core.models.finance import Invoice

    rows = db.session.execute(
        select(Invoice.id, Invoice.issued, Invoice.period_start, Invoice.period_end)
        .where(Invoice.member_id == member_id)
        .where(Invoice.purpose == "membership")
        .where(Invoice.issued >= start - timedelta(days=366))
    ).all()
    for invoice_id, issued, covered_from, covered_to in rows:
        if covered_from is None or covered_to is None:
            covered_from, covered_to = period_window(issued, cycle)
        if covered_from <= end and covered_to >= start:
            return invoice_id
    return None


def plan_fee_run(today: date) -> tuple[list[dict], list[dict]]:
    """What the invoice run on *today* would bill, without writing anything:
    ``(planned, skipped)``. Each planned line has the member, tier, cycle,
    the billed period and the amount (``prorated`` for a first fee that
    covers only part of the period); each skipped one the member and why.
    The run (_generate_invoices) and its preview (Finanzen › Rechnungen)
    both use it, so the preview shows exactly what the run will do."""
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload
    from hubra.core.models.member import Member
    from hubra.api.finance.services import billing_settings

    billing = billing_settings()
    planned: list[dict] = []
    skipped: list[dict] = []

    def skip(member, reason: str, **extra) -> None:
        logger.info(
            "invoice_generation_skipped member_id=%s reason=%s%s",
            member.id,
            reason,
            "".join(f" {k}={v}" for k, v in extra.items()),
        )
        skipped.append({"member": member, "reason": reason, **extra})

    active_members: list[Member] = db.session.scalars(  # type: ignore[assignment]
        select(Member)
        .options(selectinload(Member.fee_adjustment))
        .where(Member.status == "active")
        .where(Member.archived_at.is_(None))
        .where(Member.tier_id.isnot(None))
    ).all()

    # Each formula tier deducts the yearly fees of its own deduct_tier_ids.
    deducted_for = deductions_by_tier(db.session)

    for member in active_members:
        tier = member.tier
        if tier is None or not tier.billing_cycle:
            skip(member, "no_billable_tier")
            continue
        if member.joined is not None and member.joined > today:
            skip(member, "not_joined_yet")
            continue

        cycle = billing_cycle_for(member, tier)
        period_start, period_end = membership_period(member, today, cycle, billing)

        existing = _membership_invoice_in(member.id, period_start, period_end, cycle)
        if existing is not None:
            skip(member, "invoice_exists_for_period", invoice_id=existing)
            continue

        amount = calculate_invoice_amount(
            member, tier, deducted_for(tier), on=period_start
        )
        billed_from = period_start
        prorated = False
        share = first_fee_share(member, period_start, period_end, billing)
        if share is not None:
            billed_from, months = share
            amount = prorate(amount, months)
            prorated = True
        if amount <= 0:
            skip(member, "amount_zero_or_negative")
            continue
        planned.append(
            {
                "member": member,
                "tier": tier,
                "cycle": cycle,
                "period_start": billed_from,
                "period_end": period_end,
                "amount": amount,
                "prorated": prorated,
            }
        )
    return planned, skipped


@celery_app.task(
    name="hubra.core.tasks.finance_tasks.generate_invoices_task",
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
)
def generate_invoices_task(self) -> dict:
    """Generate invoices for every club with finance on (see _generate_invoices)."""
    return _generate_invoices()


@per_tenant_job("finance")
def _generate_invoices(today: date | None = None) -> dict:
    """Generate invoices for all active members whose tier has a billing cycle.

    Handles three price types:
      - fixed:      price_chf per billing period
      - percentage: percentage_value/100 * baseline per member per year, divided into periods
      - formula:    (baseline - coefficient * sum(deducted_tier_annual_fees)) / members_in_tier
                    per year, divided into periods, rounded up to round_to

    Billing periods start on the club's billing date (finance setting
    fee_anchor_month/fee_anchor_day, 1 January by default) or, with
    fee_anchor "join_date", on the day and month each member joined. A
    member who joined during a period pays the months left of it, the join
    month counting in full (prorate_first_fee).

    Idempotency guard: skips a member if a membership invoice (in any status)
    already covers part of the current period.

    Sends an invoice_generated email for each created invoice and records the
    dispatch in InvoiceReminderHistory.

    Returns a summary dict with counts for created/skipped invoices.
    """
    from hubra.core.models.finance import Invoice
    from hubra.core.models.member import Member, MembershipTier
    from hubra.api.finance.services import billing_settings
    from hubra.core.services.email import MY_INVOICES_PATH, club_app_url

    billing = billing_settings()
    today = today or date.today()
    portal_url = club_app_url(MY_INVOICES_PATH) or "the member portal"
    planned, skipped_rows = plan_fee_run(today)
    created = 0
    skipped = len(skipped_rows)

    for line in planned:
        member: Member = line["member"]
        tier: MembershipTier = line["tier"]
        amount = line["amount"]
        billed_from = line["period_start"]
        period_end = line["period_end"]
        due_date = today + timedelta(days=billing["payment_term_days"])
        invoice = Invoice(
            member_id=member.id,
            issued=today,
            due=due_date,
            amount=amount,
            status="Open",
            purpose="membership",
            period_start=billed_from,
            period_end=period_end,
        )
        db.session.add(invoice)
        db.session.flush()

        from hubra.api.finance.services import _link_pending_transaction

        _link_pending_transaction(invoice)
        # The renewal: the fee for the new period is out.
        _tell_member(invoice, "Membership fee for the new period", "membership")

        logger.info(
            "invoice_generated member_id=%s tier=%s price_type=%s amount=%s invoice_id=%s",
            member.id,
            tier.name,
            tier.price_type,
            amount,
            invoice.id,
        )
        created += 1

        if not billing["email_new_invoices"]:
            continue

        # Generate QR-bill PDF attachment (best-effort)
        pdf_attachments = None
        try:
            from hubra.core.services.qr_bill import generate_invoice_pdf

            # Celery serialises task args as JSON, so ship the PDF as base64.
            pdf_b64 = base64.b64encode(generate_invoice_pdf(invoice)).decode("ascii")
            pdf_attachments = [
                {"name": f"invoice-{invoice.id}.pdf", "content": pdf_b64}
            ]
        except Exception:
            logger.warning("Failed to generate QR-bill PDF for invoice %s", invoice.id)

        # Dispatch email (async via Celery) and record history
        subject, body_html, body_text = _render_invoice_generated(
            name=member.name,
            invoice_id=invoice.id,
            amount=float(amount),
            due_date=due_date,
            portal_url=portal_url,
            lang=getattr(member, "language", DEFAULT_LANG) or DEFAULT_LANG,
        )
        _dispatch_invoice_email(
            invoice=invoice,
            member=member,
            subject=subject,
            body_html=body_html,
            body_text=body_text,
            reminder_type="generation",
            attachments=pdf_attachments,
        )

    db.session.commit()
    logger.info("invoice_generation_complete created=%s skipped=%s", created, skipped)
    return {"created": created, "skipped": skipped}


@celery_app.task(
    name="hubra.core.tasks.finance_tasks.send_overdue_reminders_task",
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
)
def send_overdue_reminders_task(self) -> dict:
    """Send overdue reminders in every club with finance on."""
    return _send_overdue_reminders()


@per_tenant_job("finance")
def _send_overdue_reminders(today: date | None = None) -> dict:
    """Send overdue reminders for unpaid invoices past their due date.

    Two reminder rounds (the day counts are the club's finance settings,
    7 and 14 unless changed; the history keeps the original type names):
      - overdue_7d:  sent when an invoice is first_reminder_days past due
      - overdue_14d: sent when it is second_reminder_days past due (if still unpaid)

    A club that switched reminders off gets none, and no ``invoice.overdue``.

    Idempotency: each reminder_type is sent at most once per invoice, tracked
    via InvoiceReminderHistory.

    The first reminder for an invoice also emits ``invoice.overdue`` so other
    modules can react (for example keys tells the key managers).

    Returns a summary dict with counts per round.
    """
    from sqlalchemy import select
    from hubra.core.models.external_party import ExternalParty
    from hubra.core.models.finance import Invoice
    from hubra.core.models.invoice_reminder import InvoiceReminderHistory
    from hubra.core.models.member import Member
    from hubra.api.finance.services import billing_settings
    from hubra.core.services.email import MY_INVOICES_PATH, club_app_url

    billing = billing_settings()
    if not billing["reminders_enabled"]:
        return {"overdue_7d": 0, "overdue_14d": 0, "skipped_no_email": 0}

    today = today or date.today()
    portal_url = club_app_url(MY_INVOICES_PATH) or "the member portal"
    due_soon = _notify_due_soon(today)
    if due_soon:
        db.session.commit()
        logger.info("due_soon_notices sent=%s", due_soon)

    overdue_7d = 0
    overdue_14d = 0
    skipped_no_email = 0

    # Fetch all open invoices that are past due
    overdue_invoices: list[Invoice] = db.session.scalars(  # type: ignore[assignment]
        select(Invoice)
        # "Overdue" is also unpaid (an admin may set it by hand).
        .where(Invoice.status.in_(("Open", "Overdue")))
        .where(Invoice.due < today)
        .order_by(Invoice.due.asc())
    ).all()

    # Pre-fetch all existing reminder history for these invoices
    invoice_ids = [inv.id for inv in overdue_invoices]
    if not invoice_ids:
        return {"overdue_7d": 0, "overdue_14d": 0, "skipped_no_email": 0}

    existing_history: list[InvoiceReminderHistory] = db.session.scalars(  # type: ignore[assignment]
        select(InvoiceReminderHistory).where(
            InvoiceReminderHistory.invoice_id.in_(invoice_ids)
        )
    ).all()

    # Build a lookup: invoice_id -> set of sent reminder_types
    sent_types: dict[int, set[str]] = {}
    for h in existing_history:
        sent_types.setdefault(h.invoice_id, set()).add(h.reminder_type)

    for invoice in overdue_invoices:
        # The same rule as a manual reminder (InvoiceService.dispatch_reminder):
        # a member only at a verified address, an external party at its
        # address; no portal link for an external party.
        member = (
            db.session.get(Member, invoice.member_id) if invoice.member_id else None
        )
        party = (
            db.session.get(ExternalParty, invoice.external_party_id)
            if member is None and invoice.external_party_id
            else None
        )
        if member is not None and member.email and member.private_email_verified:
            recipient = member
            lang = getattr(member, "language", DEFAULT_LANG) or DEFAULT_LANG
            link = portal_url
        elif member is None and party is not None and party.email:
            recipient = party
            lang = DEFAULT_LANG
            link = ""
        else:
            skipped_no_email += 1
            logger.info(
                "overdue_reminder_skipped invoice_id=%s reason=no_verified_address",
                invoice.id,
            )
            continue

        sent = sent_types.get(invoice.id, set())

        # The second round first: an invoice found late gets only that one.
        if "overdue_14d" not in sent and invoice.due <= today - timedelta(
            days=billing["second_reminder_days"]
        ):
            reminder_type = "overdue_14d"
        elif "overdue_7d" not in sent and invoice.due <= today - timedelta(
            days=billing["first_reminder_days"]
        ):
            reminder_type = "overdue_7d"
        else:
            continue

        subject, body_html, body_text = _render_invoice_reminder(
            name=recipient.name,
            invoice_id=invoice.id,
            amount=float(invoice.amount),
            due_date=invoice.due,
            portal_url=link,
            lang=lang,
        )
        _dispatch_invoice_email(
            invoice=invoice,
            member=recipient,
            subject=subject,
            body_html=body_html,
            body_text=body_text,
            reminder_type=reminder_type,
        )
        if reminder_type == "overdue_14d":
            overdue_14d += 1
        else:
            overdue_7d += 1
        # The first overdue round for this invoice (its send history also
        # holds the "generation" and "manual" mails). Members only: the
        # event names a member.
        if member is not None and "overdue_7d" not in sent:
            emit(INVOICE_OVERDUE, member_id=member.id, invoice_id=invoice.id)
        if member is not None:
            _tell_member(invoice, "Invoice overdue", "payments")
        logger.info(
            "overdue_reminder_sent invoice_id=%s member_id=%s party_id=%s round=%s",
            invoice.id,
            member.id if member else None,
            party.id if party else None,
            reminder_type,
        )

    db.session.commit()
    logger.info(
        "overdue_reminders_complete overdue_7d=%s overdue_14d=%s skipped=%s",
        overdue_7d,
        overdue_14d,
        skipped_no_email,
    )
    return {
        "overdue_7d": overdue_7d,
        "overdue_14d": overdue_14d,
        "skipped_no_email": skipped_no_email,
    }


# ── Members' own fees: ask before the end date, tell when it ended ───────────


@celery_app.task(
    name="hubra.core.tasks.finance_tasks.fee_adjustment_reminders_task",
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
)
def fee_adjustment_reminders_task(self) -> dict:
    """Fee arrangement reminders in every club with finance on."""
    return _fee_adjustment_reminders()


def _render_fee_adjustment_reminder(
    name: str, valid_until: date, portal_url: str, *, lang: str = DEFAULT_LANG
) -> tuple[str, str, str]:
    from hubra.core.services.email import club_display_name

    body_html, body_text, subject = render_mail_template(
        "fee_adjustment_reminder",
        locale=lang,
        name=name,
        club_name=club_display_name(),
        valid_until=mail_date(valid_until, lang),
        portal_url=portal_url,
    )
    return subject, body_html, body_text


@per_tenant_job("finance")
def _fee_adjustment_reminders(today: date | None = None) -> dict:
    """Members with their own fee and an end date:

    - ``remind_days`` before the end date (30 unless the board changed it;
      0 asks nothing) the member is asked, in the bell and by mail, to
      confirm that the reason still applies. Once per end date.
    - The day after the end date the member and the board hear that it
      ended; from the next billing period the member pays the tier's fee.

    A new end date set by the board starts both again.
    """
    from datetime import datetime, timezone

    from sqlalchemy import select
    from hubra.core.models.fee_adjustment import (
        MY_FEE_LINK,
        MemberFeeAdjustment,
        member_link,
    )
    from hubra.core.models.member import Member
    from hubra.core.notifications.services import notify_member
    from hubra.core.notifications.staff import notify_permitted
    from hubra.core.services.email import club_app_url
    from hubra.core.tasks.after_commit import delay_after_commit
    from hubra.core.tasks.email_tasks import send_email_task

    today = today or date.today()
    now = datetime.now(timezone.utc)
    reminded = ended = 0
    rows = db.session.execute(
        select(MemberFeeAdjustment, Member)
        .join(Member, Member.id == MemberFeeAdjustment.member_id)
        .where(MemberFeeAdjustment.valid_until.is_not(None))
        .where(Member.archived_at.is_(None))
        .where(
            MemberFeeAdjustment.reminder_sent_at.is_(None)
            | MemberFeeAdjustment.ended_notice_at.is_(None)
        )
    ).all()
    for adj, member in rows:
        until = adj.valid_until
        if until is None:
            continue
        if until < today:
            if adj.ended_notice_at is None:
                adj.ended_notice_at = now
                # Asked and never answered, or too late: no question any more.
                adj.reminder_sent_at = adj.reminder_sent_at or now
                notify_member(
                    member.id,
                    "info",
                    "Fee arrangement ended",
                    f"{until:%d.%m.%Y}",
                    link=MY_FEE_LINK,
                    topic="membership",
                )
                notify_permitted(
                    "tiers.fee_adjustments.update",
                    "info",
                    "A member fee arrangement ended",
                    f"{member.name} · {until:%d.%m.%Y}",
                    skip_member_id=member.id,
                    link=member_link(member.id),
                )
                ended += 1
            continue
        if (
            adj.reminder_sent_at is not None
            or adj.remind_days <= 0
            or (until - today).days > adj.remind_days
        ):
            continue
        adj.reminder_sent_at = now
        notify_member(
            member.id,
            "warning",
            "Fee arrangement ends soon",
            f"{until:%d.%m.%Y}",
            link=MY_FEE_LINK,
            topic="membership",
        )
        if member.email:
            subject, body_html, body_text = _render_fee_adjustment_reminder(
                member.name,
                until,
                club_app_url(MY_FEE_LINK),
                lang=getattr(member, "language", DEFAULT_LANG) or DEFAULT_LANG,
            )
            delay_after_commit(
                send_email_task,
                to_email=member.email,
                to_name=member.name,
                subject=subject,
                body_html=body_html,
                body_text=body_text,
            )
        reminded += 1

    db.session.commit()
    logger.info("fee_adjustment_reminders reminded=%s ended=%s", reminded, ended)
    return {"reminded": reminded, "ended": ended}


# ── The daily runs, at the club's hour ───────────────────────────────────────
# Beat sends these every hour; each club acts once a day from the hour below,
# club time (club_time.py). The tasks above stay for runs started by hand.

INVOICE_HOUR = 8
OVERDUE_REMINDER_HOUR = 9
FEE_ADJUSTMENT_REMINDER_HOUR = 9


@celery_app.task(
    name="hubra.core.tasks.finance_tasks.generate_invoices_club_time_task",
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
)
def generate_invoices_club_time_task(self) -> dict:
    """The daily invoice run, at INVOICE_HOUR in each club's time zone."""
    return _generate_invoices_club_time()


@per_tenant_job("finance")
def _generate_invoices_club_time(now: datetime | None = None) -> dict:
    return run_on_club_day(
        "generate-invoices",
        INVOICE_HOUR,
        lambda day: _generate_invoices.__wrapped__(today=day),
        now,
    )


@celery_app.task(
    name="hubra.core.tasks.finance_tasks.send_overdue_reminders_club_time_task",
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
)
def send_overdue_reminders_club_time_task(self) -> dict:
    """The daily overdue reminders, at OVERDUE_REMINDER_HOUR club time."""
    return _send_overdue_reminders_club_time()


@per_tenant_job("finance")
def _send_overdue_reminders_club_time(now: datetime | None = None) -> dict:
    # Due-soon notices go out with this run and are not tracked per invoice,
    # so it must stay once a day.
    return run_on_club_day(
        "send-overdue-reminders",
        OVERDUE_REMINDER_HOUR,
        lambda day: _send_overdue_reminders.__wrapped__(today=day),
        now,
    )


@celery_app.task(
    name="hubra.core.tasks.finance_tasks.fee_adjustment_reminders_club_time_task",
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
)
def fee_adjustment_reminders_club_time_task(self) -> dict:
    """The daily fee arrangement reminders, at FEE_ADJUSTMENT_REMINDER_HOUR club time."""
    return _fee_adjustment_reminders_club_time()


@per_tenant_job("finance")
def _fee_adjustment_reminders_club_time(now: datetime | None = None) -> dict:
    return run_on_club_day(
        "fee-adjustment-reminders",
        FEE_ADJUSTMENT_REMINDER_HOUR,
        lambda day: _fee_adjustment_reminders.__wrapped__(today=day),
        now,
    )
