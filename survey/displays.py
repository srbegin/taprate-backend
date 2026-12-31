"""
A placard's life after it's put up: reported missing or damaged, retired,
replaced, put back. The only place retired_at / problem / replaced_by change.

  missing  → retired at once; a replacement is queued for staff to send
  damaged  → keeps working; retired when its replacement is set up
  replaced → the new placard takes over the restroom, stall and steps; reports
             stay with the old one

A placard that was in use and then goes quiet may be gone without anyone noticing,
so the business is asked once by email (see quiet() and tasks.check_quiet_displays).
"""
import re
from datetime import timedelta

from django.core import signing
from django.db import transaction
from django.db.models import F, Q
from django.db.models.functions import Greatest
from django.utils import timezone

from .models import Placard

MISSING, DAMAGED = 'missing', 'damaged'

IN_SERVICE = Q(retired_at__isnull=True)
# Staff still have to send a new one.
REPLACEMENT_NEEDED = Q(
    organization__isnull=False, replaced_by__isnull=True, replacement_sent_at__isnull=True,
) & ~Q(problem='')

QUIET_AFTER  = timedelta(days=14)    # no scan or tap for this long…
QUIET_WINDOW = timedelta(days=30)    # …after one within this long
SNOOZE       = timedelta(days=30)    # "it's still up": ask again after this, if it's still quiet
CHECK_SALT   = 'display-check'
CHECK_DAYS   = 30                    # the email's links work this long

STATE_FIELDS = ['retired_at', 'problem', 'problem_at', 'replacement_sent_at', 'replaced_by']


class DisplayConflict(Exception):
    """The placard's current state doesn't allow this. str(e) is shown to the user."""


def by_room_and_place(placard):
    """Sort key: room, then place in it, with Stall 2 before Stall 10. No room = last."""
    def natural(text):
        return [int(part) if i % 2 else part.casefold() for i, part in enumerate(re.split(r'(\d+)', text))]
    room = placard.location.name if placard.location else ''
    return not placard.location, natural(room), natural(placard.position), placard.short_code


def clean_position(value):
    return ' '.join(str(value or '').split())[:Placard._meta.get_field('position').max_length]


STEP_FIELDS = ['ask_rating', 'ask_issues', 'ask_comments']


def set_steps(placard, data):
    """Apply any STEP_FIELDS in `data` (unsaved). ValueError if neither the rating nor the issues would be left on."""
    for field in STEP_FIELDS:
        if field in data:
            if not isinstance(data[field], bool):
                raise ValueError(f'{field} must be true or false.')
            setattr(placard, field, data[field])
    if not (placard.ask_rating or placard.ask_issues):
        raise ValueError('Keep at least one step on: the rating or the issues.')


def _lock(placard_id):
    return Placard.objects.select_for_update().get(id=placard_id)


@transaction.atomic
def report_problem(placard_id, problem):
    """The business says a placard is missing or damaged. Staff are emailed once per problem."""
    placard = _lock(placard_id)
    if placard.replaced_by_id:
        raise DisplayConflict(f'{placard.short_code} has already been replaced.')
    if placard.retired_at:
        if placard.problem:
            return placard      # already reported
        raise DisplayConflict(f'{placard.short_code} is already out of service.')

    first_report = not placard.problem
    placard.problem = problem
    if first_report:
        placard.problem_at = timezone.now()
    if problem == MISSING:
        placard.retired_at = timezone.now()
    placard.save(update_fields=STATE_FIELDS)

    if first_report:
        from .tasks import send_replacement_request
        # robust: the staff list is the record, so a mail queue failure mustn't fail the report
        transaction.on_commit(lambda: send_replacement_request.delay(str(placard.id)), robust=True)
    return placard


@transaction.atomic
def restore(placard_id, staff=False):
    """Back in service (it turned up, or it's fine after all). Only staff can undo a replacement."""
    placard = _lock(placard_id)
    if not staff:
        if placard.replaced_by_id:
            raise DisplayConflict(f'{placard.short_code} has already been replaced.')
        if placard.retired_at and not placard.problem:
            raise DisplayConflict(f'{placard.short_code} was taken out of service by Cleanpulse. Contact us to use it again.')
    placard.retired_at = placard.problem_at = placard.replacement_sent_at = placard.replaced_by = None
    placard.problem = ''
    placard.snoozed_until = timezone.now() + SNOOZE      # someone just said it's up
    placard.save(update_fields=[*STATE_FIELDS, 'snoozed_until'])
    return placard


@transaction.atomic
def retire(placard_id):
    """Staff: take a placard out of service without sending another (misprint, returned stock…)."""
    placard = _lock(placard_id)
    if not placard.retired_at:
        placard.retired_at = timezone.now()
        placard.save(update_fields=['retired_at'])
    return placard


@transaction.atomic
def mark_sent(placard_id):
    placard = _lock(placard_id)
    if not placard.problem or placard.replaced_by_id:
        raise DisplayConflict(f'No replacement is needed for {placard.short_code}.')
    placard.replacement_sent_at = placard.replacement_sent_at or timezone.now()
    placard.save(update_fields=['replacement_sent_at'])
    return placard


def hand_over(old, new):
    """Retire `old` in favour of `new`. Call inside a transaction with both rows locked."""
    old.retired_at  = old.retired_at or timezone.now()
    old.replaced_by = new
    old.save(update_fields=['retired_at', 'replaced_by'])


# ── Quiet placards ────────────────────────────────────────────────────────────

def quiet():
    """
    Placards to ask about. Used since the business put it up, then nothing for
    QUIET_AFTER; one email per quiet spell. After "it's still up" we ask once more
    when the snooze ends, if it still hasn't been used.
    """
    now = timezone.now()
    return (
        Placard.objects
        .annotate(last_used=Greatest('last_nfc_at', 'last_qr_at'))      # Postgres ignores nulls
        .filter(IN_SERVICE, problem='', organization__isnull=False, organization__is_test=False,
                location__active=True, claimed_at__lt=F('last_used'), last_used__lte=now - QUIET_AFTER)
        .filter(Q(snoozed_until__isnull=True) | Q(snoozed_until__lte=now))
        .filter(
            Q(last_used__gte=now - QUIET_WINDOW)
            & (Q(quiet_email_at__isnull=True) | Q(quiet_email_at__lt=F('last_used')))
            | Q(snoozed_until__isnull=False, quiet_email_at__lt=F('snoozed_until'))
        )
    )


def check_token(placard):
    """Signed link for the email: answers for this placard, while this business has it."""
    return signing.dumps([str(placard.id), str(placard.organization_id)], salt=CHECK_SALT)


def placard_for_token(token):
    """The placard a link is about, or None if the link is invalid, too old or out of date."""
    try:
        placard_id, org_id = signing.loads(token or '', salt=CHECK_SALT, max_age=CHECK_DAYS * 86400)
    except (signing.BadSignature, ValueError):
        return None
    return Placard.objects.select_related('location').filter(
        id=placard_id, organization_id=org_id, replaced_by__isnull=True,
    ).first()


def confirm_still_up(placard):
    placard.snoozed_until = timezone.now() + SNOOZE
    placard.save(update_fields=['snoozed_until'])
