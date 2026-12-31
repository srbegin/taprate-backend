"""
Linking NFC tags to placards — the only place NfcTag.placard is written, so
every change is checked and logged (PairingLog).

Only pre-encoded (Seritag) tags need this. Chips encoded with the placard's own
URL (?via=nfc) have no NfcTag record and nothing to pair.
"""
from django.db import transaction
from django.utils import timezone

from .models import NfcTag, PairingLog, Placard


class PairingConflict(Exception):
    """The tag or placard is already linked. can_repair: an explicit re-pair may proceed."""

    def __init__(self, detail, can_repair=False):
        super().__init__(detail)
        self.detail     = detail
        self.can_repair = can_repair


def _log(action, tag, placard, user):
    PairingLog.objects.create(action=action, tag_uid=tag.id, short_code=placard.short_code, user=user)


def _clear(tag, user):
    placard = tag.placard
    tag.placard = tag.organization = tag.claimed_at = None
    tag.save(update_fields=['placard', 'organization', 'claimed_at'])
    # The tap check has to be repeated for whatever tag comes next.
    Placard.objects.filter(id=placard.id).update(last_nfc_at=None)
    _log('unpaired', tag, placard, user)


def tag_problem(tag):
    """Why this tag can't start a new pairing, or None."""
    if tag.placard_id:
        return f'This tag is already paired with {tag.placard.short_code}.'
    if tag.location_id:
        return 'This tag is claimed directly to a location — release it first.'
    return None


@transaction.atomic
def pair(tag_id, placard_id, user, repair=False):
    """Link a tag to a placard; with repair=True, existing links on either side are cleared first."""
    placard = Placard.objects.select_for_update().get(id=placard_id)
    tag     = NfcTag.objects.select_for_update().get(id=tag_id)
    if placard.retired_at:
        raise PairingConflict(f'{placard.short_code} is out of service.')
    if tag.placard_id == placard.id:
        return tag, placard

    if tag.location_id:
        raise PairingConflict(tag_problem(tag))
    if tag.product and tag.product != placard.product:
        raise PairingConflict('This tag is allocated to the other product.')

    current = NfcTag.objects.select_for_update().filter(placard=placard).first()
    if not repair:
        if current:
            raise PairingConflict(f'{placard.short_code} is already paired with another tag.', can_repair=True)
        if tag.placard_id:
            raise PairingConflict(tag_problem(tag), can_repair=True)
    if current:
        _clear(current, user)
    if tag.placard_id:
        _clear(tag, user)

    tag.placard      = placard
    tag.product      = placard.product
    tag.organization = placard.organization
    tag.claimed_at   = timezone.now() if placard.is_claimed else None
    tag.save(update_fields=['placard', 'product', 'organization', 'claimed_at'])
    placard.last_nfc_at = None      # set by the first tap after pairing
    placard.save(update_fields=['last_nfc_at'])
    _log('paired', tag, placard, user)
    return tag, placard


@transaction.atomic
def unpair(placard, user):
    tag = NfcTag.objects.select_for_update().filter(placard=placard).first()
    if tag:
        _clear(tag, user)


def record_use(placard_id, via):
    """A phone tapped this placard's chip ('nfc') or scanned its code ('qr'), assigned or not."""
    field = 'last_nfc_at' if via == 'nfc' else 'last_qr_at'
    Placard.objects.filter(id=placard_id).update(**{field: timezone.now()})
