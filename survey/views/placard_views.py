"""
Placards — the physical signs a business claims (see models.Placard).

Public:
  GET  placards/<id>/              status for the /p and /t entry pages
  POST placards/<id>/session/      mint a survey session (customer scan/tap)
Business (signed in):
  GET  placards/code/<code>/       look up a placard by its printed short code
  POST placards/<id>/claim/        attach to a location (existing or new)
Staff:
  admin/placard-batches/ (+ export.csv, qr.zip), admin/placards/ (+ unpair,
  release), admin/pairing/ (pair a placard with an NFC tag from a phone)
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

from ..defaults import default_survey_for
from ..models import Location, NfcTag, Placard, PlacardBatch
from ..permissions import HasActiveAccess
from ..products import CLEANPULSE, PRODUCTS, get_brand, get_product
from ..utils.responses import list_response
from .billing_views import _sync_overage_quantity
from .tag_views import RATE_LIMIT_WINDOW, SESSION_TTL, _get_client_ip

MAX_BATCH_SIZE    = 500
PAIRING_TTL       = 60 * 10          # a pending pairing waits 10 minutes for its other half
CODE_LOOKUP_LIMIT = 20               # short-code lookups per user per minute


def placard_url(placard):
    return f"{get_brand(placard.product).frontend_url}/p/{placard.id}"


def _public(placard):
    return {
        'id':         str(placard.id),
        'short_code': placard.short_code,
        'product':    placard.product,
        'claimed':    placard.is_claimed,
        'has_nfc':    hasattr(placard, 'nfc_tag'),
    }


def _admin(placard):
    tag = getattr(placard, 'nfc_tag', None)
    return {
        **_public(placard),
        'url':           placard_url(placard),
        'batch_id':      str(placard.batch_id) if placard.batch_id else None,
        'nfc_tag_id':    str(tag.id) if tag else None,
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

        via = request.data.get('via') if request.data.get('via') in ('qr', 'nfc') else 'qr'
        token = str(uuid.uuid4())
        cache.set(f'survey_session:{token}', json.dumps({
            'location_id': str(location.id),
            'tag_id':      None,
            'placard_id':  str(placard.id),
            'source':      'placard',
            'via':         via,
        }), SESSION_TTL)
        return Response({'token': token}, status=status.HTTP_201_CREATED)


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
      { "location_name": "Men's Room" } create a location (default survey)

    Re-claiming a placard the org already owns moves it to the new location.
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
        if placard.organization_id and placard.organization_id != org.id:
            return Response({'detail': 'This placard is registered to another business.'},
                            status=status.HTTP_403_FORBIDDEN)

        location_id   = request.data.get('location_id')
        location_name = (request.data.get('location_name') or '').strip()
        if not location_id and not location_name:
            return Response({'detail': 'Choose a location or enter a name.'}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            created = False
            if location_id:
                location = get_object_or_404(Location, id=location_id, organization=org, product=product)
            else:
                location = Location.objects.create(
                    organization=org, product=product, name=location_name[:200],
                    survey=default_survey_for(org, product),
                )
                created = True

            now = timezone.now()
            placard.organization = org
            placard.location     = location
            placard.claimed_at   = placard.claimed_at or now
            placard.save(update_fields=['organization', 'location', 'claimed_at'])

            NfcTag.objects.filter(placard=placard).update(organization=org, product=product, claimed_at=now)

        if created:
            _sync_overage_quantity(org, product)

        return Response({
            'placard':          _public(placard),
            'location':         {'id': str(location.id), 'name': location.name},
            'created_location': created,
        })


class BusinessPlacardListView(APIView):
    """GET /api/dashboard/placards/ — the business's placards and where each one reports."""
    permission_classes = [IsAuthenticated, HasActiveAccess]

    def get(self, request):
        placards = (
            Placard.objects
            .filter(organization=request.user.organization, product=get_product(request))
            .select_related('location', 'nfc_tag')
            .order_by('location__name', 'short_code')
        )
        data = [
            {
                'id':         str(p.id),
                'short_code': p.short_code,
                'has_nfc':    hasattr(p, 'nfc_tag'),
                'location':   {'id': str(p.location.id), 'name': p.location.name} if p.location else None,
                'claimed_at': p.claimed_at,
            }
            for p in placards
        ]
        return Response(list_response(data))


# ── Staff: batches ────────────────────────────────────────────────────────────

class AdminPlacardBatchListView(APIView):
    """GET list batches (with counts) · POST { quantity, note?, product? } create a batch."""
    permission_classes = [IsAdminUser]

    def get(self, request):
        data = []
        for batch in PlacardBatch.objects.all():
            placards = batch.placards.all()
            data.append({
                'id':         str(batch.id),
                'product':    batch.product,
                'quantity':   batch.quantity,
                'note':       batch.note,
                'created_at': batch.created_at,
                'paired':     placards.filter(nfc_tag__isnull=False).count(),
                'claimed':    placards.filter(location__isnull=False).count(),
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

        with transaction.atomic():
            batch = PlacardBatch.objects.create(
                product=product, quantity=quantity,
                note=(request.data.get('note') or '')[:200], created_by=request.user,
            )
            codes = set()
            while len(codes) < quantity:
                codes.add(Placard.new_short_code(product))
            Placard.objects.bulk_create([Placard(short_code=c, product=product, batch=batch) for c in codes])

        return Response({'id': str(batch.id), 'quantity': quantity, 'product': product},
                        status=status.HTTP_201_CREATED)


class AdminPlacardBatchExportView(APIView):
    """
    GET admin/placard-batches/<id>/export.csv — url,short_code,nfc_url per placard. The printer
                                                generates each QR from column A and prints column B
                                                beside it; nfc_url (QR URL + ?via=nfc) is what the
                                                chip gets encoded with in-house.
    GET admin/placard-batches/<id>/qr.zip     — one QR SVG per placard, named by short code
    """
    permission_classes = [IsAdminUser]

    def get(self, request, pk, fmt):
        batch    = get_object_or_404(PlacardBatch, id=pk)
        placards = list(batch.placards.order_by('short_code'))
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
    """GET admin/placards/?batch=<id>&status=unpaired|paired|claimed"""
    permission_classes = [IsAdminUser]

    def get(self, request):
        qs = Placard.objects.select_related('organization', 'location', 'nfc_tag')
        if request.query_params.get('batch'):
            qs = qs.filter(batch_id=request.query_params['batch'])
        status_filter = request.query_params.get('status')
        if status_filter == 'unpaired':
            qs = qs.filter(nfc_tag__isnull=True)
        elif status_filter == 'paired':
            qs = qs.filter(nfc_tag__isnull=False, location__isnull=True)
        elif status_filter == 'claimed':
            qs = qs.filter(location__isnull=False)
        return Response(list_response([_admin(p) for p in qs[:1000]]))


class AdminPlacardActionView(APIView):
    """POST admin/placards/<id>/unpair/ · POST admin/placards/<id>/release/"""
    permission_classes = [IsAdminUser]

    def post(self, request, pk, action):
        placard = get_object_or_404(Placard, id=pk)
        if action == 'unpair':
            NfcTag.objects.filter(placard=placard).update(placard=None, organization=None, claimed_at=None)
        else:   # release: back to unclaimed stock (pairing kept)
            placard.organization = None
            placard.location     = None
            placard.claimed_at   = None
            placard.save(update_fields=['organization', 'location', 'claimed_at'])
            NfcTag.objects.filter(placard=placard).update(organization=None, claimed_at=None)
        placard.refresh_from_db()
        return Response(_admin(placard))


# ── Staff: pairing ────────────────────────────────────────────────────────────

class AdminPairingView(APIView):
    """
    Pair a placard with an NFC tag from a phone, in either order:
      POST { "placard_id": … } or { "tag_id": … }
    The first half waits (per staff user, 10 min); the second completes it.
      GET → what's waiting · DELETE → cancel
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
        placard_id = request.data.get('placard_id')
        tag_id     = request.data.get('tag_id')
        if bool(placard_id) == bool(tag_id):
            return Response({'detail': 'Send placard_id or tag_id.'}, status=status.HTTP_400_BAD_REQUEST)

        placard = tag = None
        if placard_id:
            placard = get_object_or_404(Placard, id=placard_id)
            if hasattr(placard, 'nfc_tag'):
                return Response({'detail': f'{placard.short_code} is already paired.', 'placard': _admin(placard)},
                                status=status.HTTP_409_CONFLICT)
        else:
            tag = get_object_or_404(NfcTag, id=tag_id)
            error = self._tag_problem(tag)
            if error:
                return Response({'detail': error}, status=status.HTTP_409_CONFLICT)

        waiting = cache.get(self._key(request)) or {}
        if placard and waiting.get('tag_id'):
            tag = NfcTag.objects.filter(id=waiting['tag_id']).first()
        elif tag and waiting.get('placard_id'):
            placard = Placard.objects.filter(id=waiting['placard_id']).first()

        if placard and tag and not self._tag_problem(tag) and not hasattr(placard, 'nfc_tag'):
            if tag.product and tag.product != placard.product:
                return Response({'detail': 'This tag is allocated to the other product.'},
                                status=status.HTTP_409_CONFLICT)
            tag.placard      = placard
            tag.product      = placard.product
            tag.organization = placard.organization
            tag.claimed_at   = timezone.now() if placard.is_claimed else None
            tag.save(update_fields=['placard', 'product', 'organization', 'claimed_at'])
            cache.delete(self._key(request))
            placard.refresh_from_db()
            return Response({'status': 'paired', 'placard': _admin(placard), 'tag_id': str(tag.id)})

        # First half — wait for the other one
        if placard:
            pending = {'placard_id': str(placard.id), 'short_code': placard.short_code}
            waiting_for = 'tag'
        else:
            pending = {'tag_id': str(tag.id)}
            waiting_for = 'placard'
        cache.set(self._key(request), pending, PAIRING_TTL)
        return Response({'status': 'waiting', 'waiting_for': waiting_for, **pending})

    @staticmethod
    def _tag_problem(tag):
        if tag.placard_id:
            return 'This tag is already paired with a placard.'
        if tag.location_id:
            return 'This tag is claimed directly to a location — release it first.'
        return None
