from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db.models import Count, Exists, OuterRef, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response
from rest_framework.views import APIView

from ..displays import IN_SERVICE, REPLACEMENT_NEEDED
from ..models import Location, NfcTag, Organization, Placard, SurveyResponse
from ..products import TAPRATE
from ..utils.responses import list_response

# A tag is claimed if it links to a location directly or via its claimed placard.
TAG_CLAIMED = Q(location__isnull=False) | Q(placard__location__isnull=False)
# Tags that may be linked straight to a location: TapRate or unallocated, not on a placard.
TAG_ASSIGNABLE = Q(organization__isnull=True, location__isnull=True, placard__isnull=True, product__in=['', TAPRATE])


# Staff tag lists and counts are about Seritag tags. Inline chips are part of their placard,
# so they show in the placard lists only.
def _seritags():
    return NfcTag.objects.filter(kind=NfcTag.SERITAG)


def _tags_of(org):
    """An org's tags. A paired tag belongs to whoever its placard belongs to."""
    return _seritags().filter(
        Q(placard__organization=org) | Q(placard__isnull=True, organization=org)
    )


def _tag_owner(tag):
    """(organization, location) of a tag — its placard's when paired."""
    source = tag.placard or tag
    return source.organization, source.location

User = get_user_model()



def _subscriptions(org):
    """Per-product subscriptions for admin display."""
    return [
        {
            'product':                sub.product,
            'plan':                   sub.plan,
            'status':                 sub.status,
            'trial_ends_at':          sub.trial_ends_at,
            'stripe_subscription_id': sub.stripe_subscription_id,
        }
        for sub in org.subscriptions.all()
    ]


def _legacy_sub(org):
    """TapRate subscription, backing the pre-split plan/status keys the admin UI reads."""
    return next((sub for sub in org.subscriptions.all() if sub.product == TAPRATE), None)


def _legacy_plan(org):
    sub = _legacy_sub(org)
    return (sub.plan if sub else '') or 'free'

class AdminOverviewView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        thirty_days_ago = timezone.now() - timedelta(days=30)
        return Response({
            'orgs':              Organization.objects.count(),
            'locations':         Location.objects.count(),
            'responses_total':   SurveyResponse.objects.count(),
            'responses_30d':     SurveyResponse.objects.filter(
                                     created_at__gte=thirty_days_ago
                                 ).count(),
            'tags_total':        _seritags().count(),
            'tags_claimed':      _seritags().filter(TAG_CLAIMED).count(),
            'tags_unclaimed':    _seritags().exclude(TAG_CLAIMED).count(),
            'placards_total':    Placard.objects.filter(IN_SERVICE).count(),
            'placards_paired':   Placard.objects.filter(IN_SERVICE, nfc_tag__isnull=False).count(),
            'placards_claimed':  Placard.objects.filter(IN_SERVICE, location__isnull=False).count(),
            'replacements_needed': Placard.objects.filter(REPLACEMENT_NEEDED).count(),
        })


class AdminOrganizationListView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        orgs = (
            Organization.objects
            .annotate(
                location_count=Count('locations', distinct=True),
                response_count=Count('locations__responses', distinct=True),
                user_count=Count('members', distinct=True),
            )
            .prefetch_related('subscriptions')
            .order_by('-created_at')
        )
        data = [
            {
                'id':             str(org.id),
                'name':           org.name,
                'slug':           org.slug,
                'plan':           _legacy_plan(org),
                'subscriptions':  _subscriptions(org),
                'location_count': org.location_count,
                'response_count': org.response_count,
                'user_count':     org.user_count,
                'created_at':     org.created_at,
            }
            for org in orgs
        ]
        return Response(list_response(data))


class AdminTagListView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        tags = (
            _seritags()
            .select_related('organization', 'location', 'placard__location', 'placard__organization')
            .order_by('-created_at')
        )

        # Optional filter: ?status=claimed | unclaimed | assignable
        status_filter = request.query_params.get('status')
        if status_filter == 'unclaimed':
            tags = tags.exclude(TAG_CLAIMED)
        elif status_filter == 'claimed':
            tags = tags.filter(TAG_CLAIMED)
        elif status_filter == 'assignable':
            tags = tags.filter(TAG_ASSIGNABLE)

        data = []
        for tag in tags:
            org, location = _tag_owner(tag)
            data.append({
                'id':            str(tag.id),
                'product':       tag.product or None,
                'placard_code':  tag.placard.short_code if tag.placard else None,
                'claimed':       location is not None,
                'org_name':      org.name if org else None,
                'location_name': location.name if location else None,
                'claimed_at':    tag.claimed_at,
                'created_at':    tag.created_at,
            })
        return Response(list_response(data))


class AdminRecentSignupsView(APIView):
    permission_classes = [IsAdminUser]

    # Not converted — compound object with two named lists, not a single list endpoint.
    def get(self, request):
        recent_orgs = Organization.objects.prefetch_related('subscriptions').order_by('-created_at')[:15]
        recent_users = (
            User.objects
            .select_related('organization')
            .order_by('-date_joined')[:15]
        )
        return Response({
            'recent_orgs': [
                {
                    'id':         str(org.id),
                    'name':          org.name,
                    'plan':          _legacy_plan(org),
                    'subscriptions': _subscriptions(org),
                    'created_at':    org.created_at,
                }
                for org in recent_orgs
            ],
            'recent_users': [
                {
                    'id':       str(u.id),
                    'email':    u.email,
                    'name':     f"{u.first_name} {u.last_name}".strip(),
                    'org_name': u.organization.name if u.organization else '—',
                    'role':     u.role,
                    'joined':   u.date_joined,
                }
                for u in recent_users
            ],
        })


class AdminTagDetailView(APIView):
    permission_classes = [IsAdminUser]

    def post(self, request, tag_id):
        """Release a claimed tag back to fully unclaimed state (no org, no location)."""
        tag = get_object_or_404(NfcTag, id=tag_id)
        if tag.placard_id:
            return Response({'detail': 'This tag is on a placard — release or unpair the placard instead.'},
                            status=status.HTTP_409_CONFLICT)
        tag.organization = None
        tag.location = None
        tag.claimed_at = None
        tag.save()
        return Response({'id': str(tag.id), 'claimed': False})


# ── Org detail ────────────────────────────────────────────────────────────────

class AdminOrgDetailView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request, org_id):
        """Full org record for the admin detail page."""
        org = get_object_or_404(Organization, id=org_id)
        legacy = _legacy_sub(org)
        return Response({
            'id':                     str(org.id),
            'name':                   org.name,
            'slug':                   org.slug,
            'plan':                   _legacy_plan(org),
            'subscription_status':    legacy.status if legacy else '',
            'trial_ends_at':          legacy.trial_ends_at if legacy else None,
            'stripe_customer_id':     org.stripe_customer_id,
            'stripe_subscription_id': legacy.stripe_subscription_id if legacy else '',
            'subscriptions':          _subscriptions(org),
            'alert_email':            org.alert_email,
            'alerts_enabled':         org.alerts_enabled,
            'timezone':               org.timezone,
            'created_at':             org.created_at,
            'stats': {
                'locations': org.locations.count(),
                'users':     org.members.count(),
                'tags':      _tags_of(org).count(),
                'placards':  Placard.objects.filter(IN_SERVICE, organization=org).count(),
                'responses': SurveyResponse.objects.filter(
                                 location__organization=org
                             ).count(),
            },
        })


class AdminOrgLocationsView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request, org_id):
        org = get_object_or_404(Organization, id=org_id)
        locations = (
            Location.objects
            .filter(organization=org)
            .annotate(has_tag=Exists(NfcTag.objects.filter(
                Q(location_id=OuterRef('pk'))
                | Q(placard__location_id=OuterRef('pk'), placard__retired_at__isnull=True)
            )))
            .order_by('name')
        )
        data = [
            {
                'id':      str(loc.id),
                'name':    loc.name,
                'product': loc.product,
                'has_tag': loc.has_tag,
            }
            for loc in locations
        ]
        return Response(list_response(data))


class AdminOrgTagsView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request, org_id):
        """List tags currently owned by this org."""
        org = get_object_or_404(Organization, id=org_id)
        tags = (
            _tags_of(org)
            .select_related('organization', 'location', 'placard__location', 'placard__organization')
            .order_by('placard__short_code', '-claimed_at')
        )
        data = []
        for tag in tags:
            _, location = _tag_owner(tag)
            data.append({
                'id':            str(tag.id),
                'placard_code':  tag.placard.short_code if tag.placard else None,
                'retired':       bool(tag.placard and tag.placard.retired_at),
                'location_id':   str(location.id) if location else None,
                'location_name': location.name if location else None,
                'claimed_at':    tag.placard.claimed_at if tag.placard else tag.claimed_at,
                'last_nfc_at':   tag.placard.last_nfc_at if tag.placard else None,
                'created_at':    tag.created_at,
            })
        return Response(list_response(data))

    def post(self, request, org_id):
        """
        Assign an unowned tag directly to one of this org's TapRate locations in one
        step. Cleanpulse tags report through a placard instead (see pairing.py).

        Body: { "tag_id": "<uuid>", "location_id": "<uuid>" }

        Returns 409 if the tag already belongs to any org, or if the location
        already has a tag assigned.
        """
        org = get_object_or_404(Organization, id=org_id)

        tag_id      = request.data.get('tag_id')
        location_id = request.data.get('location_id')

        if not tag_id:
            return Response(
                {'detail': 'tag_id is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not location_id:
            return Response(
                {'detail': 'location_id is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        tag      = get_object_or_404(NfcTag, id=tag_id)
        location = get_object_or_404(Location, id=location_id, organization=org)

        if location.product != TAPRATE or tag.product not in ('', TAPRATE) or tag.placard_id:
            return Response(
                {'detail': 'Cleanpulse tags are paired with a placard, not assigned to a location.'},
                status=status.HTTP_409_CONFLICT,
            )

        if tag.organization is not None:
            return Response(
                {'detail': 'Tag is already assigned to an organization.'},
                status=status.HTTP_409_CONFLICT,
            )

        if NfcTag.objects.filter(location=location).exists():
            return Response(
                {'detail': 'This location already has a tag assigned.'},
                status=status.HTTP_409_CONFLICT,
            )

        tag.organization = org
        tag.location     = location
        tag.product      = location.product
        tag.claimed_at   = timezone.now()
        tag.save()

        return Response(
            {
                'id':            str(tag.id),
                'location_id':   str(location.id),
                'location_name': location.name,
                'claimed_at':    tag.claimed_at,
                'created_at':    tag.created_at,
            },
            status=status.HTTP_201_CREATED,
        )