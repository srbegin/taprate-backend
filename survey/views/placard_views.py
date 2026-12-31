"""
Placards — the physical signs a business claims (see models.Placard).

Public:
  GET  placards/<id>/              status for the /p and /t entry pages
  POST placards/<id>/session/      mint a survey session (customer scan/tap)
  POST placards/<id>/tap/          note a tap or scan that starts no session
  GET/POST placards/check/         "is it still up?" email link (signed token, no sign-in)
Business (signed in):
  GET  placards/code/<code>/       look up a placard by its printed short code
  POST placards/<id>/claim/        attach to a location (existing or new), or replace a placard
  GET  dashboard/placards/, PATCH dashboard/placards/<id>/ (stall, steps),
  POST dashboard/placards/<id>/report/ · /restore/   (see displays.py)
Staff:
  admin/placard-batches/ (+ export.csv, audit.csv, qr.zip, chips = import chip UIDs), admin/placards/ (+ unpair,
  release, retire, restore, sent), admin/pairing/ (pair a placard with an NFC tag from a phone)
"""
import csv
import io
import json
import os
import uuid
import zipfile

import qrcode
import qrcode.image.svg
from django.core.cache import cache
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAdminUser, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from ..chip_import import ChipFileError, read_chip_file
from ..defaults import default_survey_for
from ..displays import (
    DAMAGED, IN_SERVICE, MISSING, REPLACEMENT_NEEDED, STEP_FIELDS, DisplayConflict,
    clean_position, confirm_still_up, hand_over, mark_sent, placard_for_token, report_problem, restore, retire,
    set_steps,
)
from ..models import Location, NfcTag, Placard, PlacardBatch, User
from ..pairing import PairingConflict, import_chips, pair, record_use, tag_problem, unpair
from ..permissions import HasActiveAccess
from ..products import CLEANPULSE, PRODUCTS, get_brand, get_product
from ..utils.responses import list_response
from .billing_views import _sync_overage_quantity
from .tag_views import RATE_LIMIT_WINDOW, SESSION_TTL, _get_client_ip

MAX_BATCH_SIZE    = 500
PAIRING_TTL       = 60 * 10          # a tapped tag waits 10 minutes for its placard
CODE_LOOKUP_LIMIT = 20               # short-code lookups per user per minute
OUT_OF_SERVICE    = 'This display is no longer in service.'


def placard_url(placard):
    return f"{get_brand(placard.product).frontend_url}/p/{placard.id}"


def _public(placard):
    return {
        'id':         str(placard.id),
        'short_code': placard.short_code,
        'product':    placard.product,
        'claimed':    placard.is_claimed,
        'has_nfc':    hasattr(placard, 'nfc_tag'),
        'retired':    placard.retired_at is not None,
    }


def _conflict(error):
    return Response({'detail': str(error)}, status=status.HTTP_409_CONFLICT)


def _tag_type(placard):
    """
    'seritag' = paired pre-encoded tag · 'inline' = chip encoded with the placard's own
    URL, known from its imported UID or from a tap · '' = neither seen.
    """
    if hasattr(placard, 'nfc_tag'):
        return placard.nfc_tag.kind
    return 'inline' if placard.last_nfc_at else ''


def _admin(placard):
    tag    = getattr(placard, 'nfc_tag', None)
    paired = tag and tag.kind == NfcTag.SERITAG
    return {
        **_public(placard),
        'url':           placard_url(placard),
        'batch_id':      str(placard.batch_id) if placard.batch_id else None,
        'nfc_tag_id':    str(tag.id) if paired else None,   # what can be unpaired
        'chip_uid':      tag.chip_uid if tag else None,
        'tag_type':      _tag_type(placard),
        'last_nfc_at':   placard.last_nfc_at,
        'last_qr_at':    placard.last_qr_at,
        'position':      placard.position,
        'ask_rating':    placard.ask_rating,
        'ask_issues':    placard.ask_issues,
        'ask_comments':  placard.ask_comments,
        'retired_at':    placard.retired_at,
        'problem':       placard.problem,
        'problem_at':    placard.problem_at,
        'replacement_sent_at': placard.replacement_sent_at,
        'replaced_by':   placard.replaced_by.short_code if placard.replaced_by else None,
        'org_id':        str(placard.organization_id) if placard.organization_id else None,
        'org_name':      placard.organization.name if placard.organization else None,
        'location_name': placard.location.name if placard.location else None,
        'claimed_at':    placard.claimed_at,
    }


# ── Public ────────────────────────────────────────────────────────────────────

class PlacardDetailView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, pk):
        return Response(_public(get_object_or_404(Placard, id=pk)))


class PlacardSessionView(APIView):
    """
    POST /api/placards/<id>/session/  { "via": "qr" | "nfc" }

    A customer scanned or tapped a placard: mint a single-use survey session
    for the placard's location. Rate-limited per placard per IP like NFC taps.
    """
    permission_classes = [AllowAny]

    def post(self, request, pk):
        placard  = get_object_or_404(Placard.objects.select_related('location__survey'), id=pk)
        via      = 'nfc' if request.data.get('via') == 'nfc' else 'qr'
        record_use(placard.id, via)
        if placard.retired_at:
            return Response({'detail': OUT_OF_SERVICE, 'code': 'retired'}, status=status.HTTP_410_GONE)

        location = placard.location
        if not location or not location.active:
            return Response({'detail': 'This placard has not been set up yet.'}, status=status.HTTP_404_NOT_FOUND)
        if not location.survey:
            return Response({'detail': 'No survey is configured for this location.'}, status=status.HTTP_404_NOT_FOUND)

        if os.environ.get('DISABLE_RATE_LIMIT') != 'true':
            rate_key = f'placard_session_rate:{placard.id}:{_get_client_ip(request)}'
            if cache.get(rate_key):
                return Response(
                    {'detail': 'Too many survey sessions. Please try again later.'},
                    status=status.HTTP_429_TOO_MANY_REQUESTS,
                )
            cache.set(rate_key, 1, RATE_LIMIT_WINDOW)

        token = str(uuid.uuid4())
        cache.set(f'survey_session:{token}', json.dumps({
            'location_id': str(location.id),
            'tag_id':      None,
            'placard_id':  str(placard.id),
            'source':      'placard',
            'via':         via,
        }), SESSION_TTL)
        return Response({'token': token}, status=status.HTTP_201_CREATED)


class PlacardTapView(APIView):
    """
    POST /api/placards/<id>/tap/  { "via": "nfc" (default) | "qr" }
    A tap or scan that doesn't start a survey (not assigned yet, retired, or staff
    checking it). Session mints record their own.
    """
    permission_classes = [AllowAny]

    def post(self, request, pk):
        via = 'qr' if request.data.get('via') == 'qr' else 'nfc'
        record_use(get_object_or_404(Placard, id=pk).id, via)
        return Response(status=status.HTTP_204_NO_CONTENT)


class PlacardCheckView(APIView):
    """
    The "is it still up?" email's link; the signed token stands in for signing in.
      GET  ?token=…                                 what it's asking about
      POST { token, "answer": "yes" | "gone" }      gone = the Missing button
    """
    permission_classes     = [AllowAny]
    authentication_classes = []

    def _reply(self, placard):
        return Response({
            'short_code':   placard.short_code,
            'location':     placard.location.name if placard.location else '',
            'position':     placard.position,
            'last_used_at': placard.last_used_at,
            'retired':      placard.retired_at is not None,
        })

    def _expired(self):
        return Response({'detail': 'This link has expired.'}, status=status.HTTP_404_NOT_FOUND)

    def get(self, request):
        placard = placard_for_token(request.query_params.get('token'))
        return self._reply(placard) if placard else self._expired()

    def post(self, request):
        placard = placard_for_token(request.data.get('token'))
        if not placard:
            return self._expired()
        answer = request.data.get('answer')
        try:
            if answer == 'gone':
                placard = report_problem(placard.id, MISSING)
            elif answer != 'yes':
                return Response({'detail': 'Answer yes or gone.'}, status=status.HTTP_400_BAD_REQUEST)
            elif placard.retired_at:
                return Response({'detail': 'It’s already out of service. You can put it back from Restrooms.'},
                                status=status.HTTP_409_CONFLICT)
            else:
                confirm_still_up(placard)
        except DisplayConflict as e:
            return _conflict(e)
        return self._reply(placard)


# ── Business ──────────────────────────────────────────────────────────────────

class PlacardByCodeView(APIView):
    """GET /api/placards/code/<code>/ — find a placard by the code printed on it."""
    permission_classes = [IsAuthenticated]

    def get(self, request, code):
        key = f'placard_code_lookup:{request.user.id}'
        count = cache.get(key, 0)
        if count >= CODE_LOOKUP_LIMIT:
            return Response({'detail': 'Too many lookups. Try again in a minute.'},
                            status=status.HTTP_429_TOO_MANY_REQUESTS)
        cache.set(key, count + 1, 60)
        placard = get_object_or_404(Placard, short_code=Placard.normalize_code(code))
        return Response(_public(placard))


class PlacardClaimView(APIView):
    """
    POST /api/placards/<id>/claim/
      { "location_id": "<uuid>" }       add to an existing location, or
      { "location_name": "Men's Room" } create a location (default survey), or
      { "replaces": "<uuid>" }          take over another placard's location, stall and steps,
                                        and retire that one
    Optional: "position" = which stall (blank = whole room); "ask_rating" / "ask_issues" /
    "ask_comments" = the survey steps it opens (at least the rating or the issues).

    Re-claiming a placard the org already owns moves it to the new location, and
    clears its position unless a new one is sent.
    """
    permission_classes = [IsAuthenticated, HasActiveAccess]

    def post(self, request, pk):
        org     = request.user.organization
        product = get_product(request)
        placard = get_object_or_404(Placard, id=pk)

        if placard.product != product:
            return Response(
                {'detail': f'This placard belongs to {get_brand(placard.product).name}.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if placard.retired_at:
            return Response({'detail': OUT_OF_SERVICE}, status=status.HTTP_409_CONFLICT)
        if placard.organization_id and placard.organization_id != org.id:
            return Response({'detail': 'This placard is registered to another business.'},
                            status=status.HTTP_403_FORBIDDEN)

        location_id   = request.data.get('location_id')
        location_name = (request.data.get('location_name') or '').strip()
        replaces      = request.data.get('replaces')
        if not location_id and not location_name and not replaces:
            return Response({'detail': 'Choose a location or enter a name.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            set_steps(placard, request.data)      # checked before a location is created
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            created  = False
            old      = None
            # Lock in a fixed order: two people may be swapping the same pair
            locked   = {str(p.id): p for p in Placard.objects.select_for_update()
                        .filter(id__in=[i for i in (pk, replaces) if i]).order_by('id')}
            placard  = locked[str(pk)]
            if placard.retired_at or (placard.organization_id and placard.organization_id != org.id):
                return Response({'detail': OUT_OF_SERVICE if placard.retired_at
                                 else 'This placard is registered to another business.'},
                                status=status.HTTP_409_CONFLICT)
            if replaces:
                old = locked.get(str(replaces))
                if not old or old.id == placard.id or old.organization_id != org.id or old.product != product:
                    return Response({'detail': 'The placard to replace wasn’t found.'}, status=status.HTTP_404_NOT_FOUND)
                if old.replaced_by_id or not old.location_id:
                    return Response({'detail': f'{old.short_code} has already been replaced.'},
                                    status=status.HTTP_409_CONFLICT)
                location = old.location
            elif location_id:
                location = get_object_or_404(Location, id=location_id, organization=org, product=product)
            else:
                location = Location.objects.create(
                    organization=org, product=product, name=location_name[:200],
                    survey=default_survey_for(org, product),
                )
                created = True

            now = timezone.now()
            if old:
                placard.position = old.position
                for field in STEP_FIELDS:
                    setattr(placard, field, getattr(old, field))
            else:
                set_steps(placard, request.data)
                if 'position' in request.data:
                    placard.position = clean_position(request.data['position'])
                elif placard.location_id != location.id:
                    placard.position = ''
            placard.organization = org
            placard.location     = location
            placard.claimed_at   = placard.claimed_at or now
            placard.save(update_fields=['organization', 'location', 'claimed_at', 'position', *STEP_FIELDS])
            if old:
                hand_over(old, placard)

            NfcTag.objects.filter(placard=placard).update(organization=org, product=product, claimed_at=now)

        if created:
            _sync_overage_quantity(org, product)

        return Response({
            'placard':          _public(placard),
            'location':         {'id': str(location.id), 'name': location.name},
            'position':         placard.position,
            'replaced':         old.short_code if old else None,
            'created_location': created,
        })


def _business(p):
    return {
        'id':           str(p.id),
        'short_code':   p.short_code,
        'has_nfc':      bool(_tag_type(p)),
        'location':     {'id': str(p.location.id), 'name': p.location.name} if p.location else None,
        'position':     p.position,
        'ask_rating':   p.ask_rating,
        'ask_issues':   p.ask_issues,
        'ask_comments': p.ask_comments,
        'claimed_at':   p.claimed_at,
        'last_used_at': p.last_used_at,
        'retired_at':   p.retired_at,
        'problem':      p.problem,
        'problem_at':   p.problem_at,
        'replacement_sent_at': p.replacement_sent_at,
    }


class BusinessPlacardListView(APIView):
    """
    GET /api/dashboard/placards/ — the business's placards and where each one reports.
    Includes missing ones until they're replaced; replaced ones are left out.
    """
    permission_classes = [IsAuthenticated, HasActiveAccess]

    def get(self, request):
        placards = (
            Placard.objects
            .filter(organization=request.user.organization, product=get_product(request), replaced_by__isnull=True)
            .select_related('location', 'nfc_tag')
            .order_by('location__name', 'position', 'short_code')
        )
        return Response(list_response([_business(p) for p in placards]))


class BusinessPlacardView(APIView):
    """
    PATCH dashboard/placards/<id>/           { "position": "Stall 2", "ask_rating": false, "ask_issues": true, "ask_comments": false }
    POST  dashboard/placards/<id>/report/    { "problem": "missing" | "damaged" }
    POST  dashboard/placards/<id>/restore/   it turned up / it's fine
    """
    permission_classes = [IsAuthenticated, HasActiveAccess]

    def _get(self, request, pk):
        return get_object_or_404(Placard, id=pk, organization=request.user.organization, product=get_product(request))

    def patch(self, request, pk, action=None):
        if action:
            return Response(status=status.HTTP_405_METHOD_NOT_ALLOWED)
        placard = self._get(request, pk)
        if 'position' in request.data:
            placard.position = clean_position(request.data['position'])
        try:
            set_steps(placard, request.data)
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        placard.save(update_fields=['position', *STEP_FIELDS])
        return Response(_business(placard))

    def post(self, request, pk, action=None):
        placard = self._get(request, pk)
        try:
            if action == 'report':
                problem = request.data.get('problem')
                if problem not in (MISSING, DAMAGED):
                    return Response({'detail': 'Say whether it is missing or damaged.'},
                                    status=status.HTTP_400_BAD_REQUEST)
                placard = report_problem(placard.id, problem)
            elif action == 'restore':
                placard = restore(placard.id)
            else:
                return Response(status=status.HTTP_405_METHOD_NOT_ALLOWED)
        except DisplayConflict as e:
            return _conflict(e)
        return Response(_business(placard))


def _csv_text(value):
    """Business-entered text for a CSV; the quote stops spreadsheets running it as a formula."""
    value = value or ''
    return f"'{value}" if value[:1] in ('=', '+', '-', '@', '\t', '\r') else value


# ── Staff: batches ────────────────────────────────────────────────────────────

def _form_factor(value):
    """'' (not set) or one of PlacardBatch.FORM_FACTORS; None if it's neither."""
    value = value or ''
    return value if value == '' or value in dict(PlacardBatch.FORM_FACTORS) else None


class AdminPlacardBatchListView(APIView):
    """
    GET list batches (with counts; `paired` = has an NFC record, Seritag or chip UID)
    POST { quantity, form_factor?, note?, product? } create a batch.
    """
    permission_classes = [IsAdminUser]

    def get(self, request):
        data = []
        for batch in PlacardBatch.objects.all():
            placards = batch.placards.filter(IN_SERVICE)
            data.append({
                'id':         str(batch.id),
                'product':    batch.product,
                'quantity':   batch.quantity,
                'form_factor': batch.form_factor,
                'note':       batch.note,
                'created_at': batch.created_at,
                'paired':     placards.filter(nfc_tag__isnull=False).count(),
                'tapped':     placards.filter(last_nfc_at__isnull=False).count(),
                'claimed':    placards.filter(location__isnull=False).count(),
                'retired':    batch.placards.exclude(IN_SERVICE).count(),
            })
        return Response(list_response(data))

    def post(self, request):
        try:
            quantity = int(request.data.get('quantity', 0))
        except (TypeError, ValueError):
            quantity = 0
        if not 1 <= quantity <= MAX_BATCH_SIZE:
            return Response({'detail': f'Quantity must be between 1 and {MAX_BATCH_SIZE}.'},
                            status=status.HTTP_400_BAD_REQUEST)
        product = request.data.get('product') or CLEANPULSE
        if product not in PRODUCTS:
            return Response({'detail': 'Unknown product.'}, status=status.HTTP_400_BAD_REQUEST)
        form_factor = _form_factor(request.data.get('form_factor'))
        if form_factor is None:
            return Response({'detail': 'Unknown form factor.'}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            batch = PlacardBatch.objects.create(
                product=product, quantity=quantity, form_factor=form_factor,
                note=(request.data.get('note') or '')[:200], created_by=request.user,
            )
            codes = set()
            while len(codes) < quantity:
                codes.add(Placard.new_short_code(product))
            Placard.objects.bulk_create([Placard(short_code=c, product=product, batch=batch) for c in codes])

        return Response({'id': str(batch.id), 'quantity': quantity, 'product': product},
                        status=status.HTTP_201_CREATED)


class AdminPlacardBatchView(APIView):
    """PATCH admin/placard-batches/<id>/ { "form_factor": "decal" | "placard" | "" }"""
    permission_classes = [IsAdminUser]

    def patch(self, request, pk):
        batch       = get_object_or_404(PlacardBatch, id=pk)
        form_factor = _form_factor(request.data.get('form_factor'))
        if form_factor is None:
            return Response({'detail': 'Unknown form factor.'}, status=status.HTTP_400_BAD_REQUEST)
        batch.form_factor = form_factor
        batch.save(update_fields=['form_factor'])
        return Response({'id': str(batch.id), 'form_factor': form_factor})


class AdminPlacardBatchChipsView(APIView):
    """
    POST admin/placard-batches/<id>/chips/  { "csv": "<file text>", "replace": false, "save": false }
    Record each chip's UID (see chip_import, pairing.import_chips). Without `save` it only
    reports what would happen. Rows with problems are left out; the rest are saved.
    """
    permission_classes = [IsAdminUser]

    def post(self, request, pk):
        batch = get_object_or_404(PlacardBatch, id=pk)
        text  = request.data.get('csv')
        save  = request.data.get('save') is True
        try:
            rows = read_chip_file(text if isinstance(text, str) else '')
        except ChipFileError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        rows = import_chips(batch, rows, request.user, replace=request.data.get('replace') is True, save=save)

        counts = {key: 0 for key in ('new', 'same', 'replaced', 'blank', 'error')}
        for row in rows:
            counts[row['status']] += 1
        return Response({
            'saved':    save,
            'counts':   counts,
            'problems': [{'line': r['line'], 'short_code': r['short_code'], 'uid': r['uid'], 'detail': r['error']}
                         for r in rows if r['status'] == 'error'],
        })


class AdminPlacardBatchExportView(APIView):
    """
    GET admin/placard-batches/<id>/export.csv — url,short_code,nfc_url per placard. The printer
                                                generates each QR from column A and prints column B
                                                beside it; nfc_url (QR URL + ?via=nfc) is what the
                                                chip gets encoded with in-house.
    GET admin/placard-batches/<id>/audit.csv  — tag, chip UID and last tap per placard, for checking stock
    GET admin/placard-batches/<id>/qr.zip     — one QR SVG per placard, named by short code
    """
    permission_classes = [IsAdminUser]

    def get(self, request, pk, fmt):
        batch    = get_object_or_404(PlacardBatch, id=pk)
        placards = list(batch.placards.select_related('nfc_tag', 'organization', 'location', 'replaced_by').order_by('short_code'))
        stamp    = batch.created_at.strftime('%Y%m%d')

        if fmt == 'csv':
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(['url', 'short_code', 'nfc_url'])
            for p in placards:
                url = placard_url(p)
                writer.writerow([url, p.short_code, f'{url}?via=nfc'])
            response = HttpResponse(buf.getvalue(), content_type='text/csv')
            response['Content-Disposition'] = f'attachment; filename="placards-{stamp}-{batch.product}.csv"'
            return response

        if fmt == 'audit':
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(['short_code', 'tag_type', 'nfc_tag_id', 'last_nfc_at', 'business', 'location',
                             'position', 'last_qr_at', 'retired_at', 'problem', 'replaced_by', 'chip_uid',
                             'form_factor'])
            for p in placards:
                row = _admin(p)
                writer.writerow([
                    row['short_code'], row['tag_type'] or 'none', row['nfc_tag_id'] or '',
                    p.last_nfc_at.isoformat(timespec='seconds') if p.last_nfc_at else '',
                    _csv_text(row['org_name']), _csv_text(row['location_name']), _csv_text(p.position),
                    p.last_qr_at.isoformat(timespec='seconds') if p.last_qr_at else '',
                    p.retired_at.isoformat(timespec='seconds') if p.retired_at else '',
                    p.problem, row['replaced_by'] or '', row['chip_uid'] or '', batch.form_factor,
                ])
            response = HttpResponse(buf.getvalue(), content_type='text/csv')
            response['Content-Disposition'] = f'attachment; filename="placard-audit-{stamp}-{batch.product}.csv"'
            return response

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
            for p in placards:
                img = qrcode.make(placard_url(p), image_factory=qrcode.image.svg.SvgPathImage,
                                  error_correction=qrcode.constants.ERROR_CORRECT_M, border=4)
                svg = io.BytesIO()
                img.save(svg)
                zf.writestr(f'{p.short_code}.svg', svg.getvalue())
        response = HttpResponse(buf.getvalue(), content_type='application/zip')
        response['Content-Disposition'] = f'attachment; filename="placard-qr-{stamp}-{batch.product}.zip"'
        return response


# ── Staff: placards ───────────────────────────────────────────────────────────

class AdminPlacardListView(APIView):
    """
    GET admin/placards/?org=<id>&batch=<id>&paired=yes|no&tapped=yes|no&claimed=yes|no&retired=yes|no
    The filters are independent: a placard at a business is still paired.
    paired = has an NFC record: a Seritag tag or an imported chip UID.
    ?replacement=needed → only those waiting for staff to send a new one, with the owner's email.
    """
    FILTERS = {'paired': 'nfc_tag', 'tapped': 'last_nfc_at', 'claimed': 'location', 'retired': 'retired_at'}

    permission_classes = [IsAdminUser]

    def get(self, request):
        qs = Placard.objects.select_related('organization', 'location', 'nfc_tag', 'replaced_by')
        if request.query_params.get('replacement') == 'needed':
            placards = list(qs.filter(REPLACEMENT_NEEDED).order_by('problem_at'))
            owners   = dict(User.objects.filter(organization__in=[p.organization_id for p in placards], role='owner')
                            .order_by('-date_joined').values_list('organization_id', 'email'))
            return Response(list_response([
                {**_admin(p), 'owner_email': owners.get(p.organization_id)} for p in placards
            ]))
        if request.query_params.get('batch'):
            qs = qs.filter(batch_id=request.query_params['batch'])
        if request.query_params.get('org'):
            qs = qs.filter(organization_id=request.query_params['org'])
        for param, field in self.FILTERS.items():
            value = request.query_params.get(param)
            if value in ('yes', 'no'):
                qs = qs.filter(**{f'{field}__isnull': value == 'no'})
        return Response(list_response([_admin(p) for p in qs[:1000]]))


class AdminPlacardDetailView(APIView):
    """GET admin/placards/<id>/ — what staff see after tapping a placard to check it."""
    permission_classes = [IsAdminUser]

    def get(self, request, pk):
        return Response(_admin(get_object_or_404(Placard, id=pk)))


class AdminPlacardActionView(APIView):
    """
    POST admin/placards/<id>/<action>/
      unpair   remove its Seritag tag (a chip encoded with the placard's own link can't be)
      release  take it off the business. In service → back to stock; retired → stays retired
      retire   out of service, no replacement
      restore  back in service where it was (or back to stock)
      sent     its replacement is in the post
    """
    permission_classes = [IsAdminUser]

    def post(self, request, pk, action):
        placard = get_object_or_404(Placard, id=pk)
        if action == 'unpair':
            try:
                unpair(placard, request.user)
            except PairingConflict as e:
                return _conflict(e)
        elif action == 'retire':
            retire(placard.id)
        elif action == 'restore':
            restore(placard.id, staff=True)
        elif action == 'sent':
            try:
                mark_sent(placard.id)
            except DisplayConflict as e:
                return _conflict(e)
        else:   # release (pairing kept)
            placard.organization = placard.location = placard.claimed_at = None
            placard.problem_at   = placard.replacement_sent_at = None
            placard.position     = placard.problem = ''
            placard.ask_rating   = placard.ask_issues = True
            placard.ask_comments = False
            placard.save(update_fields=['organization', 'location', 'claimed_at', 'position', *STEP_FIELDS,
                                        'problem', 'problem_at', 'replacement_sent_at'])
            NfcTag.objects.filter(placard=placard).update(organization=None, claimed_at=None)
        return Response(_admin(Placard.objects.get(id=pk)))


# ── Staff: pairing ────────────────────────────────────────────────────────────

class AdminPairingView(APIView):
    """
    Pair a pre-encoded NFC tag with a placard, always starting from the tag:
      POST { tag_id }                      tag tapped: hold it (per staff user, 10 min)
      POST { placard_id }                  placard scanned: pair it with the held tag. With no
                                           held tag, only reports the placard — nothing is held.
      POST { tag_id, code | placard_id }   pair in one step
    Add "repair": true to replace existing links; without it a conflict is a 409
    carrying can_repair, the placard, and the tag that was going to be paired.
      GET → held tag · DELETE → cancel
    """
    permission_classes = [IsAdminUser]

    def _key(self, request):
        return f'placard_pairing:{request.user.id}'

    def get(self, request):
        return Response({'waiting': cache.get(self._key(request))})

    def delete(self, request):
        cache.delete(self._key(request))
        return Response({'waiting': None})

    def post(self, request):
        tag_id     = request.data.get('tag_id')
        placard_id = request.data.get('placard_id')
        code       = (request.data.get('code') or '').strip()
        repair     = request.data.get('repair') is True

        placard = None
        if placard_id:
            placard = get_object_or_404(Placard, id=placard_id)
        elif code:
            placard = Placard.objects.filter(short_code=Placard.normalize_code(code)).first()
            if not placard:
                return Response({'detail': f'No decal has the code {Placard.normalize_code(code)}.'},
                                status=status.HTTP_404_NOT_FOUND)
        elif not tag_id:
            return Response({'detail': 'Send tag_id or placard_id.'}, status=status.HTTP_400_BAD_REQUEST)

        # Tag only: hold it until its placard is scanned
        if not placard:
            tag   = get_object_or_404(NfcTag.objects.select_related('placard'), id=tag_id)
            error = tag_problem(tag)
            if error:
                return Response({'detail': error}, status=status.HTTP_409_CONFLICT)
            cache.set(self._key(request), {'tag_id': str(tag.id)}, PAIRING_TTL)
            return Response({'status': 'waiting', 'tag_id': str(tag.id)})

        if not tag_id:
            tag_id = (cache.get(self._key(request)) or {}).get('tag_id')
            if not tag_id:
                return Response({'status': 'already_paired' if hasattr(placard, 'nfc_tag') else 'no_tag',
                                 'placard': _admin(placard)})

        tag = get_object_or_404(NfcTag, id=tag_id)
        try:
            pair(tag.id, placard.id, request.user, repair=repair)
        except PairingConflict as e:
            return Response({'detail': e.detail, 'can_repair': e.can_repair,
                             'placard': _admin(placard), 'tag_id': str(tag.id)},
                            status=status.HTTP_409_CONFLICT)
        cache.delete(self._key(request))
        placard = Placard.objects.get(id=placard.id)
        return Response({'status': 'paired', 'placard': _admin(placard), 'tag_id': str(tag.id)})
