"""
A placard's life after it's put up: reported missing or damaged, retired,
replaced, put back. The only place retired_at / problem / replaced_by change.

  missing  → retired at once; a replacement is queued for staff to send
  damaged  → keeps working; retired when its replacement is set up
  replaced → the new placard takes over the restroom and position; reports stay
             with the old one
"""
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import Placard

MISSING, DAMAGED = 'missing', 'damaged'

IN_SERVICE = Q(retired_at__isnull=True)
# Staff still have to send a new one.
REPLACEMENT_NEEDED = Q(
    organization__isnull=False, replaced_by__isnull=True, replacement_sent_at__isnull=True,
) & ~Q(problem='')

STATE_FIELDS = ['retired_at', 'problem', 'problem_at', 'replacement_sent_at', 'replaced_by']


class DisplayConflict(Exception):
    """The placard's current state doesn't allow this. str(e) is shown to the user."""


def clean_position(value):
    return ' '.join(str(value or '').split())[:Placard._meta.get_field('position').max_length]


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
    placard.save(update_fields=STATE_FIELDS)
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
