"""
Linking NFC tags to placards — the only place NfcTag.placard is written, so
every change is checked and logged (PairingLog).

Pre-encoded (Seritag) tags are paired by hand. Chips encoded with the placard's own URL
(?via=nfc, kind 'inline') work without a record; import_chips adds one to note the chip's UID.
"""
from collections import Counter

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
    PairingLog.objects.create(action=action, tag_uid=tag.id, chip_uid=tag.chip_uid or '',
                              short_code=placard.short_code, user=user)


def _forget_chip(tag, user):
    """Drop an inline chip's record. It means nothing without its placard, so it isn't kept."""
    _log('unpaired', tag, tag.placard, user)
    tag.delete()


def _clear(tag, user):
    placard = tag.placard
    tag.placard = tag.organization = tag.claimed_at = None
    tag.save(update_fields=['placard', 'organization', 'claimed_at'])
    # The tap check has to be repeated for whatever tag comes next.
    Placard.objects.filter(id=placard.id).update(last_nfc_at=None)
    _log('unpaired', tag, placard, user)


def tag_problem(tag):
    """Why this tag can't start a new pairing, or None."""
    if tag.kind == NfcTag.INLINE:
        return 'This chip is encoded with its own placard’s link, so it can’t be paired.'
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

    if tag.location_id or tag.kind == NfcTag.INLINE:
        raise PairingConflict(tag_problem(tag))
    if tag.product and tag.product != placard.product:
        raise PairingConflict('This tag is allocated to the other product.')

    current = NfcTag.objects.select_for_update().filter(placard=placard).first()
    if not repair:
        if current and current.kind == NfcTag.INLINE:
            raise PairingConflict(f'{placard.short_code} already has its own chip, {current.chip_uid}.', can_repair=True)
        if current:
            raise PairingConflict(f'{placard.short_code} is already paired with another tag.', can_repair=True)
        if tag.placard_id:
            raise PairingConflict(tag_problem(tag), can_repair=True)
    if current:
        (_forget_chip if current.kind == NfcTag.INLINE else _clear)(current, user)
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
    if tag and tag.kind == NfcTag.INLINE:
        raise PairingConflict('This chip is encoded with the placard’s own link, so it can’t be unpaired. '
                              'To stop it working, retire the placard.')
    if tag:
        _clear(tag, user)


@transaction.atomic
def import_chips(batch, rows, user, replace=False, save=False):
    """
    Record which chip is on which placard of a batch, from chip_import.read_chip_file's rows.
    Fills in each row's `status` — new, same, replaced, blank (no UID) or error — and saves the
    good ones if `save`. `replace` lets a row change a UID that is already recorded.
    Last taps are kept: the chip on the placard hasn't changed, only what we know about it.
    """
    placards = list(Placard.objects.select_for_update().filter(batch=batch).order_by('id'))
    by_code  = {p.short_code: p for p in placards}
    by_id    = {str(p.id): p for p in placards}
    current  = {t.placard_id: t for t in NfcTag.objects.select_for_update().filter(placard__batch=batch)}

    def fail(row, detail):
        row['status'], row['error'] = 'error', detail

    for row in rows:
        named = {by_id.get(i) for i in row['placard_ids']}
        if row['short_code']:
            named.add(by_code.get(row['short_code']))
        row['placard'] = placard = next(iter(named)) if len(named) == 1 else None
        if placard:
            row['short_code'] = placard.short_code
        if row['error']:
            row['status'] = 'error'
        elif not row['uid']:
            row['status'] = 'blank'
        elif len(named) > 1:
            fail(row, 'The code and link in this row are for different placards.')
        elif not named:
            fail(row, 'No code or link says which placard this is.')
        elif not placard:
            fail(row, 'This placard isn’t in this batch.')
        else:
            row['status'] = 'new'

    with_uid = [r for r in rows if r['status'] == 'new']
    uids     = Counter(r['uid'] for r in with_uid)
    codes    = Counter(r['placard'].id for r in with_uid)
    for row in with_uid:
        placard, tag = row['placard'], current.get(row['placard'].id)
        if codes[placard.id] > 1:
            fail(row, f'{placard.short_code} is in this file more than once.')
        elif uids[row['uid']] > 1:
            fail(row, 'This UID is in this file more than once.')
        elif tag and tag.chip_uid == row['uid']:
            row['status'] = 'same'
        elif placard.retired_at:
            fail(row, f'{placard.short_code} is out of service.')
        elif tag and tag.kind != NfcTag.INLINE:
            fail(row, f'{placard.short_code} is paired with a Seritag tag.')
        elif tag and not replace:
            fail(row, f'{placard.short_code} already has a different UID, {tag.chip_uid}.')
        elif tag:
            row['status'] = 'replaced'

    # A UID may only come from another placard if this file moves that one to a new UID too
    # (a log that slipped by a row). Turning one row down can block the next, so repeat.
    holders = {t.chip_uid: t for t in NfcTag.objects.select_related('placard').filter(chip_uid__in=list(uids))}
    while True:
        good    = [r for r in rows if r['status'] in ('new', 'replaced')]
        freed   = {r['placard'].id for r in good if r['status'] == 'replaced'}
        blocked = [r for r in good if r['uid'] in holders and holders[r['uid']].placard_id not in freed]
        if not blocked:
            break
        for row in blocked:
            other = holders[row['uid']].placard
            fail(row, f'This UID is already recorded for {other.short_code if other else "another placard"}.')

    if save:
        for row in good:
            if row['status'] == 'replaced':
                _forget_chip(current[row['placard'].id], user)
        for row in good:
            placard = row['placard']
            tag = NfcTag.objects.create(
                kind=NfcTag.INLINE, chip_uid=row['uid'], placard=placard, product=placard.product,
                organization=placard.organization, claimed_at=placard.claimed_at,
            )
            _log('paired', tag, placard, user)
    return rows


def record_use(placard_id, via):
    """A phone tapped this placard's chip ('nfc') or scanned its code ('qr'), assigned or not."""
    field = 'last_nfc_at' if via == 'nfc' else 'last_qr_at'
    Placard.objects.filter(id=placard_id).update(**{field: timezone.now()})
