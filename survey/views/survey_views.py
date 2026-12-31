import uuid
import json
import random
import string
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.permissions import AllowAny
from django.shortcuts import get_object_or_404
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac

from ..models import Location, Question, SurveyResponse, Alert, IncentiveWin, ResponseIssue, Placard
from ..products import CLEANPULSE
from ..serializers import SurveyPublicSerializer, SurveyResponseSubmitSerializer

# Session token TTL in seconds (30 minutes)
SESSION_TTL = 60 * 30  # 30 minutes


def _generate_win_code():
    """Generate a unique 8-character alphanumeric redemption code."""
    chars = string.ascii_uppercase + string.digits
    for _ in range(20):
        code = ''.join(random.choices(chars, k=8))
        if not IncentiveWin.objects.filter(code=code).exists():
            return code
    raise RuntimeError('Could not generate a unique win code after 20 attempts.')


def _resolve_session(session_token):
    """
    Look up a session token in Redis.

    Returns (location, session_data) if valid, or (None, None) if
    expired/missing. session_data includes 'tag_id' which is None for
    dashboard previews and a UUID string for real NFC taps.

    Does NOT delete the token — that happens on submit only.
    """
    raw = cache.get(f'survey_session:{session_token}')
    if not raw:
        return None, None
    try:
        data = json.loads(raw)
        location = (
            Location.objects
            .select_related('organization')
            .get(id=data['location_id'])
        )
        return location, data
    except (Location.DoesNotExist, KeyError, json.JSONDecodeError):
        return None, None


def _session_placard(session_data):
    return Placard.objects.filter(id=session_data.get('placard_id')).first()


def _hashed(kind, value):
    """Keyed one-way hash: matches repeat reports from one phone without storing the value."""
    return salted_hmac(f'survey-{kind}', value, algorithm='sha256').hexdigest() if value else ''


def _submitter_ip(request):
    # Phones post straight to Fly, which sets this header itself; X-Forwarded-For can be made up.
    from .tag_views import _get_client_ip
    return request.META.get('HTTP_FLY_CLIENT_IP') or _get_client_ip(request)


def _report(location, survey_response, rating=None, **match):
    """
    Raise an alert, or add this report to the open one for the same location and
    `match`. Returns the alert only when it is new (= email it).
    Call with the location locked, so two reports at once can't both be new.
    """
    now      = timezone.now()
    position = survey_response.position
    alert = (
        Alert.objects.filter(location=location, status__in=Alert.OPEN_STATUSES, **match)
        .order_by('created_at').first()
    )
    if not alert:
        option = match.get('issue_option')
        return Alert.objects.create(
            survey_response=survey_response, location=location, rating=rating,
            issue_label=option.label if option else '',
            positions=[position] if position else [], last_reported_at=now, **match,
        )
    alert.report_count    += 1
    alert.last_reported_at = now
    if rating is not None:
        alert.rating = min(rating, alert.rating or rating)
    if position and position not in alert.positions:
        alert.positions = [*alert.positions, position]
    alert.save(update_fields=['report_count', 'last_reported_at', 'rating', 'positions'])
    return None


def _lock_location(location):
    # no_key: don't hold up other responses being saved for this location
    Location.objects.select_for_update(no_key=True).get(pk=location.pk)


@transaction.atomic
def _record_low_rating(location, survey_response, rating):
    """Cleanpulse: at most one open low-rating alert per location. Returns it if new."""
    _lock_location(location)
    return _report(location, survey_response, rating, kind='low_rating')


@transaction.atomic
def _record_issue_alerts(location, survey_response, options):
    """
    Raise issue alerts for the selected alerting options. At most one open
    alert exists per location + issue: a repeat report bumps its count instead
    of alerting again. Returns the newly created alerts (to email).
    """
    if not options:
        return []
    _lock_location(location)
    alerts = [_report(location, survey_response, kind='issue', issue_option=o) for o in options]
    return [a for a in alerts if a]


class PublicSurveyDetailView(APIView):
    """GET /api/survey/<session_token>/ — load survey for NFC tap."""
    permission_classes = [AllowAny]

    def get(self, request, session_token):
        location, session_data = _resolve_session(session_token)
        if location is None:
            return Response(
                {'detail': 'Survey session has expired or is invalid. Please tap again.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        if not location.survey:
            return Response({
                'location_id': str(location.id),
                'location_name': location.name,
                'survey': None,
            })

        placard = _session_placard(session_data)
        serializer = SurveyPublicSerializer(
            location.survey,
            context={'request': request, 'location': location, 'placard': placard,
                     'preview': session_data.get('source') == 'preview'},
        )
        return Response({
            'location_id':   str(location.id),
            'location_name': location.name,
            'placard_id':    str(placard.id) if placard else None,
            'position':      placard.position if placard else '',
            'survey':        serializer.data,
        })


class SurveyResponseView(APIView):
    """
    POST /api/survey/<session_token>/response/

    Accepts a full Survey submission:
    {
        "responses": [
            {"question_id": "<uuid>", "rating": 4},             # rating question
            {"question_id": "<uuid>", "issue_ids": ["<uuid>"]}  # issues question ([] = all good)
        ],
        "comment": "optional",
        "email": "optional",
        "marketing_opt_in": false,
        "recovery_comment": "optional — only present when recovery step was shown",
        "recovery_email":   "optional — only present when recovery step was shown"
    }

    Validates and deletes the session token (single-use).
    Creates one SurveyResponse per question, all sharing a session_id.
    Recovery fields are stored only on the first response.

    Test detection (is_test=True):
      - Dashboard preview: session tag_id is None (minted by LocationPreviewView)
      - Physical tap while org test_mode is enabled
    Test responses skip alert creation and incentive draws entirely.
    """
    permission_classes = [AllowAny]

    def post(self, request, session_token):
        location, session_data = _resolve_session(session_token)
        if location is None:
            return Response(
                {'detail': 'Survey session has expired or is invalid. Please tap again.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        survey = location.survey
        if not survey:
            return Response(
                {'detail': 'No survey is configured for this location.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = SurveyResponseSubmitSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        # ── Validate each answer against its (active) question ─────────────
        # Done before consuming the token so a bad payload doesn't burn it.
        # The placard's steps aren't rechecked: they may have changed since it loaded.
        valid_questions = {
            str(q.id): q
            for q in survey.questions.filter(active=True).prefetch_related('options')
        }
        answers = []   # (question, rating | None, [IssueOption, ...])
        for resp_data in serializer.validated_data['responses']:
            question = valid_questions.get(str(resp_data['question_id']))
            if question is None:
                return Response(
                    {'detail': f"Question {resp_data['question_id']} does not belong to this survey."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if question.question_type == 'issues':
                options_by_id = {str(o.id): o for o in question.options.all()}
                picked = {str(i) for i in resp_data.get('issue_ids') or []}
                if not picked <= options_by_id.keys():
                    return Response(
                        {'detail': f"Unknown issue for question {question.id}."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                answers.append((question, None, [o for o in question.options.all() if str(o.id) in picked]))
            else:
                if resp_data.get('rating') is None:
                    return Response(
                        {'detail': f"A rating is required for question {question.id}."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                answers.append((question, resp_data['rating'], []))

        # ── Consume the token before any writes ────────────────────────────
        cache.delete(f'survey_session:{session_token}')

        # ── Determine if this is a test submission ─────────────────────────
        # Preview sessions are minted with tag_id=None by LocationPreviewView.
        # Physical taps while org test_mode is on are also test responses.
        is_preview = session_data.get('source') == 'preview'
        # 'preview' is set by LocationPreviewView (dashboard).
        # QR scans set source='qr' — not a test response.
        # NFC taps set source='nfc' — not a test response.
        is_test    = is_preview or location.organization.test_mode

        validated        = serializer.validated_data
        comment          = validated.get('comment', '')
        email            = validated.get('email', '')
        marketing_opt_in = validated.get('marketing_opt_in', False)
        recovery_comment = validated.get('recovery_comment', '')
        recovery_email   = validated.get('recovery_email', '')

        # ── Determine recovery_triggered server-side ───────────────────────
        recovery_triggered = (
            survey.recovery_enabled
            and any(
                rating is not None and rating <= survey.recovery_threshold
                for _, rating, _ in answers
            )
        )

        # ── Incentive draw — skipped for test responses ────────────────────
        incentive_won     = False
        win_code          = None
        winning_prize     = None
        winning_incentive = None

        if not is_test:
            active_incentive = survey.incentives.filter(active=True).first()
            if active_incentive:
                won = random.randint(1, 100) <= active_incentive.win_rate
                if won:
                    incentive_won     = True
                    winning_prize     = active_incentive.prize_text
                    winning_incentive = active_incentive
                    win_code          = _generate_win_code()

        # ── Create responses ───────────────────────────────────────────────
        session_id        = uuid.uuid4()
        placard           = _session_placard(session_data)
        ip_hash           = _hashed('ip', _submitter_ip(request))
        device_hash       = _hashed('device', validated.get('device_hash', ''))
        via               = session_data.get('via') or ''
        created_responses = []
        new_issue_alerts  = []
        low_ratings       = []      # Cleanpulse: (rating, response)

        for question, rating, picked_options in answers:
            is_first = not created_responses

            response_obj = SurveyResponse.objects.create(
                session_id=session_id,
                location=location,
                survey=survey,
                question=question,
                placard=placard,
                via=via,
                position=placard.position if placard else '',
                rating=rating,
                is_test=is_test,
                ip_hash=ip_hash,
                device_hash=device_hash,
                # Standard feedback fields — only on first response
                comment=comment if is_first else '',
                email=email if is_first else '',
                marketing_opt_in=marketing_opt_in if is_first else False,
                incentive_won=incentive_won and is_first,
                # Recovery fields — only on first response, only when triggered
                recovery_triggered=recovery_triggered and is_first,
                recovery_comment=recovery_comment if (is_first and recovery_triggered) else '',
                recovery_email=recovery_email if (is_first and recovery_triggered) else '',
            )
            created_responses.append(response_obj)

            # ── Issues + issue alerts (deduped per location + issue) ──────
            if question.question_type == 'issues':
                ResponseIssue.objects.bulk_create([
                    ResponseIssue(survey_response=response_obj, option=o, label=o.label)
                    for o in picked_options
                ])
                if not is_test:
                    new_issue_alerts += _record_issue_alerts(
                        location, response_obj, [o for o in picked_options if o.alerts],
                    )

            # ── Low-rating alerts — skipped for test responses ────────────
            elif not is_test and rating <= survey.alert_threshold:
                if location.product == CLEANPULSE:
                    low_ratings.append((rating, response_obj))
                    continue
                # TapRate: one email per low rating — it can carry the customer's contact details
                alert = Alert.objects.create(
                    survey_response=response_obj,
                    location=location,
                    rating=rating,
                )
                from ..tasks import send_alert
                send_alert.delay(str(alert.id))

        # ── Cleanpulse: one open low-rating alert per restroom, one email per visit ──
        if low_ratings:
            rating, response_obj = min(low_ratings, key=lambda low: low[0])
            low_alert = _record_low_rating(location, response_obj, rating)
            if low_alert and new_issue_alerts:
                new_issue_alerts.append(low_alert)
            elif low_alert:
                from ..tasks import send_alert
                send_alert.delay(str(low_alert.id))

        if new_issue_alerts:
            from ..tasks import send_issue_alerts
            send_issue_alerts.delay([str(a.id) for a in new_issue_alerts])

        # ── IncentiveWin record — skipped for test responses ──────────────
        if not is_test and incentive_won and winning_incentive and created_responses:
            first_response = created_responses[0]
            IncentiveWin.objects.create(
                incentive=winning_incentive,
                survey_response=first_response,
                code=win_code,
                email=email,
                marketing_opt_in=marketing_opt_in,
            )

        payload = {
            'success':       True,
            'session_id':    str(session_id),
            'incentive_won': incentive_won,
            'is_test':       is_test,
        }
        if incentive_won:
            payload['win_code']   = win_code
            payload['prize_text'] = winning_prize

        return Response(payload, status=status.HTTP_201_CREATED)

class QrSessionView(APIView):
    """
    POST /api/survey/location/<location_id>/session/
 
    Public endpoint called when a customer scans a location's QR code.
    Mints a short-lived session token the same way TagSessionView does for
    NFC taps. No rate limiting — QR scans are manual and can't be spammed
    the way a tap-loop could be.
 
    Session source is 'qr' so SurveyResponseView does not mark the
    response as is_test (unlike 'preview' sessions from the dashboard).
    """
    permission_classes = [AllowAny]
 
    def post(self, request, location_id):
        location = get_object_or_404(Location, id=location_id, active=True)
 
        if not location.survey:
            return Response(
                {'detail': 'No survey is configured for this location.'},
                status=status.HTTP_404_NOT_FOUND,
            )
 
        token = str(uuid.uuid4())
        session_data = json.dumps({
            'location_id': str(location_id),
            'tag_id':      None,
            'source':      'qr',
            'via':         'qr',
        })
        cache.set(f'survey_session:{token}', session_data, SESSION_TTL)
        return Response({'token': token}, status=status.HTTP_201_CREATED)
 