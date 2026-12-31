"""
Tests for the product layer (per-product subscriptions, X-Product scoping,
brand config, billing, NFC tag claims, brand-aware email, the 0018 data
migration), issues questions (builder, submit, deduped alerts, insights,
issue alert email) and placards (batches/exports, pairing, claim, sessions).

Run against Postgres (DATABASE_URL) with a Redis cache (REDIS_URL), e.g.:
    DATABASE_URL=postgresql://postgres:postgres@localhost:5432/taprate \\
    REDIS_URL=redis://localhost:6379/9 python manage.py test survey
"""
import os
import uuid
from datetime import timedelta
from unittest import mock

from django.core.cache import cache
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from . import tasks
from .models import (
    Alert, ContactSubmission, IssueOption, Location, NfcTag, Organization, PairingLog, Placard, PlacardBatch,
    Question, ResponseIssue, Subscription, Survey, SurveyResponse, User,
)
from .products import CLEANPULSE, TAPRATE
from .views import billing_views


# ── Helpers ──────────────────────────────────────────────────────────────────

def trial(days=10):
    return {'status': 'trialing', 'trial_ends_at': timezone.now() + timedelta(days=days)}


def expired_trial():
    return {'status': 'trialing', 'trial_ends_at': timezone.now() - timedelta(days=1)}


def make_org(name='Acme', **subscriptions):
    org = Organization.objects.create(name=name, slug=name.lower().replace(' ', '-'))
    for product, fields in subscriptions.items():
        Subscription.objects.create(organization=org, product=product, **fields)
    return org


def make_user(org, email='owner@example.com'):
    return User.objects.create_user(
        username=email, email=email, password='local-test-pw-1234',
        organization=org, role='owner',
    )


def api(user=None, product=None):
    client = APIClient()
    if user:
        client.force_authenticate(user)
    if product:
        client.credentials(HTTP_X_PRODUCT=product)
    return client


class FakeStripeEvent(dict):
    """Mimics the stripe.Event surface WebhookView uses."""
    def _to_dict_recursive(self):
        return dict(self)


def stripe_event(etype, obj):
    return FakeStripeEvent(type=etype, data={'object': obj})


# ── Access ───────────────────────────────────────────────────────────────────

class SubscriptionAccessTests(TestCase):

    def test_access_is_per_product(self):
        org = make_org(taprate=trial())
        self.assertTrue(org.has_access(TAPRATE))
        self.assertFalse(org.has_access(CLEANPULSE))

    def test_active_subscription_allows_access_after_trial(self):
        org = make_org(taprate={'status': 'active', 'plan': 'starter'})
        self.assertTrue(org.has_access(TAPRATE))

    def test_expired_trial_blocks(self):
        org = make_org(cleanpulse=expired_trial())
        self.assertFalse(org.has_access(CLEANPULSE))

    def test_dashboard_403_names_the_brand(self):
        user = make_user(make_org(taprate=trial()))
        res = api(user, CLEANPULSE).get('/api/dashboard/locations/')
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.data['code'], 'subscription_required')
        self.assertIn('Cleanpulse', str(res.data['detail']))

    def test_no_header_means_taprate(self):
        user = make_user(make_org(taprate=trial()))
        self.assertEqual(api(user).get('/api/dashboard/locations/').status_code, 200)

    def test_unknown_product_rejected(self):
        user = make_user(make_org(taprate=trial()))
        self.assertEqual(api(user, 'acme').get('/api/dashboard/locations/').status_code, 400)


# ── Scoping ──────────────────────────────────────────────────────────────────

class ProductScopingTests(TestCase):

    def setUp(self):
        self.org  = make_org(taprate=trial(), cleanpulse=trial())
        self.user = make_user(self.org)

    def test_location_created_with_request_product_and_listed_per_product(self):
        res = api(self.user, CLEANPULSE).post('/api/dashboard/locations/', {'name': "Men's Room"}, format='json')
        self.assertEqual(res.status_code, 201)
        self.assertEqual(Location.objects.get(id=res.data['id']).product, CLEANPULSE)

        cp = api(self.user, CLEANPULSE).get('/api/dashboard/locations/').data['items']
        tr = api(self.user).get('/api/dashboard/locations/').data['items']
        self.assertEqual([l['name'] for l in cp], ["Men's Room"])
        self.assertEqual(tr, [])

    def test_other_products_location_is_404(self):
        loc = Location.objects.create(organization=self.org, name='Front Desk', product=TAPRATE)
        self.assertEqual(api(self.user, CLEANPULSE).get(f'/api/dashboard/locations/{loc.id}/').status_code, 404)
        self.assertEqual(api(self.user).get(f'/api/dashboard/locations/{loc.id}/').status_code, 200)

    def test_cannot_assign_other_products_survey_to_location(self):
        survey = Survey.objects.create(organization=self.org, name='Sales follow-up', product=TAPRATE)
        res = api(self.user, CLEANPULSE).post(
            '/api/dashboard/locations/', {'name': 'Restroom', 'survey': str(survey.id)}, format='json',
        )
        self.assertEqual(res.status_code, 400)
        self.assertIn('survey', res.data)

    def test_surveys_listed_per_product(self):
        Survey.objects.create(organization=self.org, name='Restroom check', product=CLEANPULSE)
        Survey.objects.create(organization=self.org, name='Sales follow-up', product=TAPRATE)
        names = [s['name'] for s in api(self.user, CLEANPULSE).get('/api/dashboard/surveys/').data['items']]
        self.assertEqual(names, ['Restroom check'])

    def test_alerts_listed_per_product(self):
        for product, name in [(CLEANPULSE, 'Restroom'), (TAPRATE, 'Front Desk')]:
            survey = Survey.objects.create(organization=self.org, name=name, product=product)
            loc = Location.objects.create(organization=self.org, name=name, product=product, survey=survey)
            resp = SurveyResponse.objects.create(location=loc, survey=survey, rating=1)
            Alert.objects.create(survey_response=resp, location=loc, rating=1)
        alerts = api(self.user, CLEANPULSE).get('/api/dashboard/alerts/').data['items']
        self.assertEqual([a['location'] for a in alerts], ['Restroom'])

    def test_location_link_uses_brand_domain_and_qr_route(self):
        with mock.patch.dict(os.environ, {'FRONTEND_URL': 'https://taprate.app',
                                          'CLEANPULSE_FRONTEND_URL': 'https://cleanpulse.app'}):
            cp = Location.objects.create(organization=self.org, name='Restroom', product=CLEANPULSE)
            tr = Location.objects.create(organization=self.org, name='Desk', product=TAPRATE)
            self.assertEqual(api(self.user, CLEANPULSE).get(f'/api/dashboard/locations/{cp.id}/').data['nfc_url'],
                             f'https://cleanpulse.app/qr/{cp.id}')
            self.assertEqual(api(self.user).get(f'/api/dashboard/locations/{tr.id}/').data['nfc_url'],
                             f'https://taprate.app/qr/{tr.id}')

    def test_location_delete_resyncs_overage_for_its_product(self):
        loc = Location.objects.create(organization=self.org, name='Restroom', product=CLEANPULSE)
        with mock.patch('survey.views.dashboard_views._sync_overage_quantity') as sync:
            res = api(self.user, CLEANPULSE).delete(f'/api/dashboard/locations/{loc.id}/')
        self.assertEqual(res.status_code, 204)
        sync.assert_called_once_with(self.org, CLEANPULSE)


# ── Sessions and sign-in limits ──────────────────────────────────────────────

class SessionTests(TestCase):

    PASSWORD = 'local-test-pw-1234'

    def setUp(self):
        cache.clear()
        self.user = make_user(make_org(cleanpulse=trial()))

    def login(self, ip='203.0.113.1', email='owner@example.com', password=PASSWORD):
        return APIClient().post('/api/auth/login/', {'email': email, 'password': password},
                                format='json', HTTP_X_FORWARDED_FOR=f'{ip}, 198.51.100.9')

    def refresh(self, token):
        return APIClient().post('/api/auth/token/refresh/', {'refresh': token}, format='json').status_code

    def test_sign_in_lasts_30_days(self):
        from datetime import datetime, timezone as tz
        from unittest.mock import patch
        for days, status in ((29, 200), (31, 401)):
            signed_in = datetime.now(tz.utc) - timedelta(days=days)
            with patch('rest_framework_simplejwt.tokens.aware_utcnow', return_value=signed_in):
                token = self.login().data['tokens']['refresh']
            self.assertEqual(self.refresh(token), status, f'after {days} days')

    def test_password_change_signs_out_other_devices_only(self):
        other, mine = (self.login().data['tokens'] for _ in range(2))
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {mine['access']}")
        body = {'current_password': self.PASSWORD, 'new_password': 'another-test-pw-1', 'refresh': mine['refresh']}
        self.assertEqual(client.post('/api/auth/change-password/', body, format='json').status_code, 200)
        self.assertEqual((self.refresh(mine['refresh']), self.refresh(other['refresh'])), (200, 401))

    def test_password_reset_signs_out_every_device(self):
        from django.contrib.auth.tokens import PasswordResetTokenGenerator
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode
        token = self.login().data['tokens']['refresh']
        res = APIClient().post('/api/auth/password-reset/confirm/', {
            'uid': urlsafe_base64_encode(force_bytes(self.user.pk)),
            'token': PasswordResetTokenGenerator().make_token(self.user),
            'new_password': 'another-test-pw-1',
        }, format='json')
        self.assertEqual((res.status_code, self.refresh(token)), (200, 401))

    def test_login_limit_is_per_person_not_per_web_server(self):
        for _ in range(5):
            self.login(ip='203.0.113.1', email='someone@example.com', password='x')
        self.assertEqual(self.login(ip='203.0.113.1').status_code, 429)
        self.assertEqual(self.login(ip='203.0.113.2').status_code, 200)

    def test_login_limit_per_account_ignores_the_ip(self):
        for i in range(10):
            self.assertEqual(self.login(ip=f'203.0.113.{i}', password='wrong').status_code, 401)
        self.assertEqual(self.login(ip='203.0.113.99').status_code, 429)


# ── Registration, trials, /auth/me ───────────────────────────────────────────

class RegistrationAndTrialTests(TestCase):

    def test_register_starts_trial_for_requested_product(self):
        payload = {
            'email': 'new@example.com', 'password': 'local-test-pw-1234',
            'first_name': 'Pat', 'last_name': 'Lee', 'org_name': 'Bean There',
            'invite_code': 'test-invite',
        }
        with mock.patch.dict(os.environ, {'REGISTRATION_CODE': 'test-invite'}), \
             mock.patch('survey.tasks.send_welcome_email.delay') as welcome:
            res = api(product=CLEANPULSE).post('/api/auth/register/', payload, format='json')

        self.assertEqual(res.status_code, 201, res.data)
        org = User.objects.get(email='new@example.com').organization
        self.assertEqual([s.product for s in org.subscriptions.all()], [CLEANPULSE])
        sub = org.get_subscription(CLEANPULSE)
        self.assertEqual(sub.status, 'trialing')
        self.assertIn(sub.trial_days_remaining, (29, 30))
        welcome.assert_called_once()
        self.assertEqual(welcome.call_args.args[1], CLEANPULSE)
        self.assertEqual(res.data['user']['organization']['product'], CLEANPULSE)

    def test_start_trial_for_second_product_is_idempotent(self):
        org  = make_org(taprate={'status': 'active', 'plan': 'growth'})
        user = make_user(org)
        first  = api(user, CLEANPULSE).post('/api/billing/trial/')
        second = api(user, CLEANPULSE).post('/api/billing/trial/')
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.data['status'], 'trialing')
        self.assertEqual(org.subscriptions.filter(product=CLEANPULSE).count(), 1)
        self.assertEqual(org.get_subscription(TAPRATE).status, 'active')  # untouched

    def test_me_reports_billing_for_request_product_under_legacy_keys(self):
        org  = make_org(taprate={'status': 'active', 'plan': 'growth'}, cleanpulse=trial(days=12))
        user = make_user(org)
        Location.objects.create(organization=org, name='Desk', product=TAPRATE)

        tr = api(user).get('/api/auth/me/').data['organization']
        cp = api(user, CLEANPULSE).get('/api/auth/me/').data['organization']

        self.assertEqual((tr['product'], tr['plan'], tr['subscription_status'], tr['location_count']),
                         (TAPRATE, 'growth', 'active', 1))
        self.assertEqual((cp['product'], cp['plan'], cp['subscription_status'], cp['location_count']),
                         (CLEANPULSE, 'free', 'trialing', 0))
        self.assertIn(cp['trial_days_remaining'], (11, 12))
        self.assertEqual(sorted(s['product'] for s in cp['subscriptions']), [CLEANPULSE, TAPRATE])


class OrganizationSettingsTests(TestCase):

    def test_logo_url_validation(self):
        user = make_user(make_org(taprate=trial()))
        ok  = api(user).patch('/api/dashboard/organization/', {'logo_url': 'https://example.com/logo.png'}, format='json')
        bad = api(user).patch('/api/dashboard/organization/', {'logo_url': 'http://example.com/logo.png'}, format='json')
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(bad.status_code, 400)


# ── Billing ──────────────────────────────────────────────────────────────────

class BillingTests(TestCase):

    def test_cleanpulse_checkout_disabled_until_priced(self):
        user = make_user(make_org(cleanpulse=trial()))
        with mock.patch('stripe.checkout.Session.create') as create:
            res = api(user, CLEANPULSE).post('/api/billing/checkout/', {'plan': 'starter'}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertIn('Cleanpulse', res.data['detail'])
        create.assert_not_called()

    def test_checkout_refused_when_product_already_active(self):
        user = make_user(make_org(taprate={'status': 'active', 'plan': 'starter'}))
        with mock.patch.dict(billing_views.PRICE_IDS[TAPRATE], {'starter': 'price_s'}), \
             mock.patch('stripe.checkout.Session.create') as create:
            res = api(user).post('/api/billing/checkout/', {'plan': 'starter'}, format='json')
        self.assertEqual(res.status_code, 400)
        create.assert_not_called()

    def test_checkout_metadata_carries_product(self):
        org  = make_org(taprate=trial())
        user = make_user(org)
        org.stripe_customer_id = 'cus_test'
        org.save()
        with mock.patch.dict(billing_views.PRICE_IDS[TAPRATE], {'growth': 'price_g'}), \
             mock.patch('stripe.checkout.Session.create', return_value=mock.Mock(url='https://stripe.test/x')) as create:
            res = api(user).post('/api/billing/checkout/', {'plan': 'growth'}, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(create.call_args.kwargs['metadata']['product'], TAPRATE)

    def _post_webhook(self, event):
        with mock.patch('stripe.Webhook.construct_event', return_value=event):
            return APIClient().post('/api/billing/webhook/', b'{}', content_type='application/json',
                                    HTTP_STRIPE_SIGNATURE='t=1,v1=x')

    def test_webhook_checkout_completed_creates_product_subscription(self):
        org = make_org(taprate={'status': 'active', 'plan': 'growth', 'stripe_subscription_id': 'sub_tr'})
        res = self._post_webhook(stripe_event('checkout.session.completed', {
            'subscription': 'sub_cp',
            'metadata': {'org_id': str(org.id), 'plan': 'starter', 'product': CLEANPULSE},
        }))
        self.assertEqual(res.status_code, 200)
        cp = org.get_subscription(CLEANPULSE)
        self.assertEqual((cp.status, cp.plan, cp.stripe_subscription_id), ('active', 'starter', 'sub_cp'))
        self.assertEqual(org.get_subscription(TAPRATE).stripe_subscription_id, 'sub_tr')

    def test_webhook_update_matches_by_stripe_id_and_maps_plan(self):
        org = make_org(taprate={'status': 'active', 'plan': 'starter', 'stripe_subscription_id': 'sub_tr'})
        with mock.patch.dict(billing_views.PRICE_IDS[TAPRATE], {'starter': 'price_s', 'growth': 'price_g'}):
            self._post_webhook(stripe_event('customer.subscription.updated', {
                'id': 'sub_tr', 'status': 'past_due', 'metadata': {},
                'items': {'data': [{'price': {'id': 'price_g'}}]},
            }))
        sub = org.get_subscription(TAPRATE)
        self.assertEqual((sub.status, sub.plan), ('past_due', 'growth'))

    def test_webhook_without_product_metadata_is_taprate(self):
        org = make_org()
        self._post_webhook(stripe_event('customer.subscription.deleted', {
            'id': 'sub_legacy', 'status': 'canceled', 'metadata': {'org_id': str(org.id)},
            'items': {'data': []},
        }))
        sub = org.get_subscription(TAPRATE)
        self.assertEqual((sub.status, sub.stripe_subscription_id), ('canceled', 'sub_legacy'))

    def test_overage_counts_only_that_products_locations(self):
        org = make_org(taprate={'status': 'active', 'plan': 'starter', 'stripe_subscription_id': 'sub_tr'})
        for i in range(4):
            Location.objects.create(organization=org, name=f'Desk {i}', product=TAPRATE)
        for i in range(2):
            Location.objects.create(organization=org, name=f'Restroom {i}', product=CLEANPULSE)

        with mock.patch.dict(billing_views.OVERAGE_PRICE_IDS, {TAPRATE: 'price_over'}), \
             mock.patch('stripe.Subscription.retrieve', return_value={'items': {'data': []}}), \
             mock.patch('stripe.SubscriptionItem.create') as create:
            billing_views._sync_overage_quantity(org, TAPRATE)

        create.assert_called_once()
        self.assertEqual(create.call_args.kwargs['quantity'], 1)  # 4 TapRate locations - 3 included


# ── NFC tags ─────────────────────────────────────────────────────────────────

class NfcTagProductTests(TestCase):

    def setUp(self):
        self.org  = make_org(taprate=trial(), cleanpulse=trial())
        self.user = make_user(self.org)

    def test_claim_sets_tag_product_and_get_reports_it(self):
        tag = NfcTag.objects.create()
        loc = Location.objects.create(organization=self.org, name='Desk', product=TAPRATE)
        res = api(self.user, TAPRATE).post(f'/api/tags/{tag.id}/', {'location_id': str(loc.id)}, format='json')
        self.assertEqual(res.status_code, 200)
        tag.refresh_from_db()
        self.assertEqual(tag.product, TAPRATE)
        self.assertEqual(APIClient().get(f'/api/tags/{tag.id}/').data['product'], TAPRATE)

    def test_cleanpulse_tags_cannot_be_tied_straight_to_a_location(self):
        tag = NfcTag.objects.create(product=CLEANPULSE)
        loc = Location.objects.create(organization=self.org, name='Restroom', product=CLEANPULSE)
        body = {'location_id': str(loc.id), 'tag_id': str(tag.id)}
        self.assertEqual(api(self.user, CLEANPULSE).post(f'/api/tags/{tag.id}/', body, format='json').status_code, 409)
        res = api(make_staff()).post(f'/api/admin/orgs/{self.org.id}/tags/', body, format='json')
        self.assertEqual(res.status_code, 409)
        tag.refresh_from_db()
        self.assertIsNone(tag.location)

    def test_unclaimed_tag_reports_no_product(self):
        tag = NfcTag.objects.create()
        self.assertIsNone(APIClient().get(f'/api/tags/{tag.id}/').data['product'])

    def test_tag_allocated_to_other_product_cannot_be_claimed(self):
        tag = NfcTag.objects.create(product=CLEANPULSE)
        loc = Location.objects.create(organization=self.org, name='Desk', product=TAPRATE)
        res = api(self.user, TAPRATE).post(f'/api/tags/{tag.id}/', {'location_id': str(loc.id)}, format='json')
        self.assertEqual(res.status_code, 403)


# ── Brand-aware email ────────────────────────────────────────────────────────

class BrandEmailTests(TestCase):

    def setUp(self):
        cache.clear()   # contact form rate limit lives in the cache
        env = {k: v for k, v in os.environ.items() if k != 'CLEANPULSE_EMAIL_ENABLED'}
        env.update({'RESEND_API_KEY': 're_test', 'ALERTS_FROM_EMAIL': 'alerts@taprate.app',
                    'TAPRATE_HELLO_EMAIL': 'hello@taprate.app'})
        env.pop('CONTACT_NOTIFY_EMAIL', None)
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_cleanpulse_email_off_until_enabled(self):
        with mock.patch('resend.Emails.send') as send:
            result = tasks._send_email(to='a@b.com', subject='s', html_body='h', text_body='t', product=CLEANPULSE)
        self.assertIsNone(result)
        send.assert_not_called()

    def test_taprate_email_sent_from_taprate(self):
        with mock.patch('resend.Emails.send', return_value={'id': 'em_1'}) as send:
            result = tasks._send_email(to='a@b.com', subject='s', html_body='h', text_body='t', product=TAPRATE)
        self.assertTrue(result)
        self.assertEqual(send.call_args.args[0]['from'], 'TapRate <alerts@taprate.app>')

    def test_cleanpulse_alert_not_sent_and_not_marked_notified_while_disabled(self):
        org = make_org(cleanpulse=trial())
        org.alert_email = 'ops@example.com'
        org.save()
        survey = Survey.objects.create(organization=org, name='Restroom', product=CLEANPULSE)
        loc    = Location.objects.create(organization=org, name='Restroom', product=CLEANPULSE, survey=survey)
        resp   = SurveyResponse.objects.create(location=loc, survey=survey, rating=1)
        alert  = Alert.objects.create(survey_response=resp, location=loc, rating=1)
        with mock.patch('resend.Emails.send') as send:
            tasks.send_alert(str(alert.id))
        send.assert_not_called()
        alert.refresh_from_db()
        self.assertEqual(alert.status, 'pending')

    def test_contact_lead_from_cleanpulse_notifies_ops_and_skips_autoreply(self):
        with mock.patch('resend.Emails.send', return_value={'id': 'em_1'}) as send:
            res = api(product=CLEANPULSE).post('/api/contact/', {
                'name': 'Sam', 'business_name': 'Gas & Go', 'email': 'sam@example.com',
            }, format='json')
        self.assertEqual(res.status_code, 201)
        self.assertEqual(ContactSubmission.objects.get().product, CLEANPULSE)
        self.assertEqual(send.call_count, 1)  # ops notification only — auto-reply is off for Cleanpulse
        msg = send.call_args.args[0]
        self.assertEqual(msg['to'], ['hello@taprate.app'])
        self.assertTrue(msg['subject'].startswith('[Cleanpulse]'))


# ── 0018 data migration ──────────────────────────────────────────────────────

class BillingDataMigrationTests(TransactionTestCase):
    before = [('survey', '0017_subscription_and_product')]
    after  = [('survey', '0018_copy_billing_to_subscriptions')]

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())

    def test_org_billing_copied_to_taprate_subscription(self):
        executor = MigrationExecutor(connection)
        executor.migrate(self.before)
        apps = executor.loader.project_state(self.before).apps
        Org      = apps.get_model('survey', 'Organization')
        Loc      = apps.get_model('survey', 'Location')
        Tag      = apps.get_model('survey', 'NfcTag')

        trial_end = timezone.now() + timedelta(days=5)
        paid  = Org.objects.create(name='Paid', slug='paid', plan='growth',
                                   subscription_status='active', stripe_subscription_id='sub_1')
        tryer = Org.objects.create(name='Trial', slug='trial', plan='free',
                                   subscription_status='trialing', trial_ends_at=trial_end)
        loc = Loc.objects.create(organization=paid, name='Desk')
        Tag.objects.create(organization=paid, location=loc)
        Tag.objects.create()

        executor = MigrationExecutor(connection)
        executor.migrate(self.after)
        apps = executor.loader.project_state(self.after).apps
        Sub = apps.get_model('survey', 'Subscription')
        Tag = apps.get_model('survey', 'NfcTag')

        p = Sub.objects.get(organization_id=paid.id)
        t = Sub.objects.get(organization_id=tryer.id)
        self.assertEqual((p.product, p.plan, p.status, p.stripe_subscription_id), ('taprate', 'growth', 'active', 'sub_1'))
        self.assertEqual((t.product, t.plan, t.status), ('taprate', '', 'trialing'))   # 'free' never carried over
        self.assertEqual(t.trial_ends_at, trial_end)
        self.assertEqual(sorted(Tag.objects.values_list('product', flat=True)), ['', 'taprate'])


# ── Issues questions ─────────────────────────────────────────────────────────

class IssueQuestionFixture:
    """A TapRate org with a restroom survey: a rating question then an issues question."""

    def setUp(self):
        cache.clear()
        self.org  = make_org(taprate=trial())
        self.user = make_user(self.org)
        self.survey = Survey.objects.create(organization=self.org, name='Restroom Check', alert_threshold=2)
        self.rating_q = Question.objects.create(
            organization=self.org, survey=self.survey, question='How clean?', scale_type='stars', position=0,
        )
        self.issues_q = Question.objects.create(
            organization=self.org, survey=self.survey, question='Anything need attention?',
            question_type='issues', position=1,
        )
        self.soap   = IssueOption.objects.create(question=self.issues_q, label='Out of soap', position=0)
        self.trash  = IssueOption.objects.create(question=self.issues_q, label='Trash is full', position=1)
        self.odor   = IssueOption.objects.create(question=self.issues_q, label='Bad odor', position=2, alerts=False)
        self.location = Location.objects.create(organization=self.org, name='Restroom 2', survey=self.survey)

    def token(self):
        res = APIClient().post(f'/api/survey/location/{self.location.id}/session/')
        self.assertEqual(res.status_code, 201)
        return res.data['token']

    def submit(self, issue_ids=(), rating=4, token=None):
        token = token or self.token()
        payload = {'responses': [
            {'question_id': str(self.rating_q.id), 'rating': rating},
            {'question_id': str(self.issues_q.id), 'issue_ids': [str(i) for i in issue_ids]},
        ]}
        return APIClient().post(f'/api/survey/{token}/response/', payload, format='json')


@mock.patch('survey.tasks.send_alert.delay')
@mock.patch('survey.tasks.send_issue_alerts.delay')
class IssueSubmitTests(IssueQuestionFixture, TestCase):

    def test_public_survey_includes_options_and_hides_inactive_questions(self, issue_mail, rating_mail):
        Question.objects.create(organization=self.org, survey=self.survey, question='Hidden', position=2, active=False)
        survey = APIClient().get(f'/api/survey/{self.token()}/').data['survey']
        self.assertEqual([q['question'] for q in survey['questions']], ['How clean?', 'Anything need attention?'])
        issues = survey['questions'][1]
        self.assertEqual(issues['question_type'], 'issues')
        self.assertEqual([o['label'] for o in issues['options']], ['Out of soap', 'Trash is full', 'Bad odor'])
        self.assertNotIn('alerts', issues['options'][0])   # internal flag stays private

    def test_issues_recorded_and_alerting_ones_alert(self, issue_mail, rating_mail):
        res = self.submit([self.soap.id, self.odor.id])
        self.assertEqual(res.status_code, 201, res.data)

        answer = SurveyResponse.objects.get(question=self.issues_q)
        self.assertIsNone(answer.rating)
        self.assertEqual(sorted(answer.issues.values_list('label', flat=True)), ['Bad odor', 'Out of soap'])

        alert = Alert.objects.get(kind='issue')            # 'Bad odor' has alerts off
        self.assertEqual((alert.issue_label, alert.report_count, alert.status), ('Out of soap', 1, 'pending'))
        issue_mail.assert_called_once_with([str(alert.id)])
        rating_mail.assert_not_called()

    def test_repeat_report_bumps_open_alert_without_new_email(self, issue_mail, rating_mail):
        self.submit([self.soap.id])
        self.submit([self.soap.id, self.trash.id])

        soap = Alert.objects.get(issue_label='Out of soap')
        self.assertEqual(soap.report_count, 2)
        self.assertEqual(Alert.objects.filter(kind='issue').count(), 2)
        self.assertEqual(issue_mail.call_count, 2)
        self.assertEqual(issue_mail.call_args_list[1].args[0],
                         [str(Alert.objects.get(issue_label='Trash is full').id)])   # only the new issue

    def test_resolving_rearms_the_issue(self, issue_mail, rating_mail):
        self.submit([self.soap.id])
        Alert.objects.filter(kind='issue').update(status='resolved')
        self.submit([self.soap.id])
        self.assertEqual(Alert.objects.filter(issue_label='Out of soap').count(), 2)
        self.assertEqual(issue_mail.call_count, 2)

    def test_nothing_selected_is_recorded_as_all_good(self, issue_mail, rating_mail):
        self.assertEqual(self.submit([]).status_code, 201)
        answer = SurveyResponse.objects.get(question=self.issues_q)
        self.assertEqual(answer.issues.count(), 0)
        self.assertFalse(Alert.objects.exists())
        issue_mail.assert_not_called()

    def test_low_rating_alert_still_works_alongside_issues(self, issue_mail, rating_mail):
        self.submit([self.trash.id], rating=1)
        self.assertEqual(sorted(Alert.objects.values_list('kind', flat=True)), ['issue', 'low_rating'])
        rating_mail.assert_called_once()

    def test_unknown_issue_rejected_without_burning_the_token(self, issue_mail, rating_mail):
        token = self.token()
        other = IssueOption.objects.create(
            question=Question.objects.create(organization=self.org, question_type='issues', question='x'),
            label='Elsewhere',
        )
        self.assertEqual(self.submit([other.id], token=token).status_code, 400)
        self.assertEqual(self.submit([self.soap.id], token=token).status_code, 201)

    def test_rating_question_requires_rating(self, issue_mail, rating_mail):
        token = self.token()
        payload = {'responses': [{'question_id': str(self.rating_q.id)}]}
        res = APIClient().post(f'/api/survey/{token}/response/', payload, format='json')
        self.assertEqual(res.status_code, 400)

    def test_inactive_question_rejected(self, issue_mail, rating_mail):
        self.issues_q.active = False
        self.issues_q.save()
        self.assertEqual(self.submit([self.soap.id]).status_code, 400)

    def test_test_mode_records_issues_but_raises_no_alerts(self, issue_mail, rating_mail):
        self.org.test_mode = True
        self.org.save()
        self.submit([self.soap.id], rating=1)
        self.assertEqual(ResponseIssue.objects.count(), 1)
        self.assertFalse(Alert.objects.exists())


class IssueBuilderTests(TestCase):

    def setUp(self):
        self.org    = make_org(taprate=trial())
        self.user   = make_user(self.org)
        self.survey = Survey.objects.create(organization=self.org, name='Restroom Check')
        self.url    = f'/api/dashboard/surveys/{self.survey.id}/questions/'

    def test_create_issues_question_with_options(self):
        res = api(self.user).post(self.url, {
            'question': 'Anything need attention?', 'question_type': 'issues',
            'options': [{'label': 'Out of soap'}, {'label': 'Trash is full', 'alerts': False}],
        }, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual([(o['label'], o['alerts']) for o in res.data['options']],
                         [('Out of soap', True), ('Trash is full', False)])

    def test_issues_question_needs_options_and_unique_labels(self):
        empty = api(self.user).post(self.url, {'question': 'Q', 'question_type': 'issues', 'options': []}, format='json')
        dupes = api(self.user).post(self.url, {
            'question': 'Q', 'question_type': 'issues', 'options': [{'label': 'Soap'}, {'label': 'soap'}],
        }, format='json')
        self.assertEqual((empty.status_code, dupes.status_code), (400, 400))

    def test_update_options_keeps_ids_adds_and_removes_but_history_survives(self):
        q = Question.objects.create(organization=self.org, survey=self.survey, question='Q', question_type='issues')
        soap  = IssueOption.objects.create(question=q, label='Out of soap', position=0)
        trash = IssueOption.objects.create(question=q, label='Trash is full', position=1)
        resp  = SurveyResponse.objects.create(survey=self.survey, question=q)
        ResponseIssue.objects.create(survey_response=resp, option=trash, label=trash.label)

        res = api(self.user).patch(f'{self.url}{q.id}/', {'options': [
            {'id': str(soap.id), 'label': 'No soap'},
            {'label': 'Wet floor'},
        ]}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual([o['label'] for o in res.data['options']], ['No soap', 'Wet floor'])
        self.assertEqual(res.data['options'][0]['id'], str(soap.id))
        self.assertEqual(ResponseIssue.objects.get().label, 'Trash is full')   # snapshot kept

    def test_switch_question_off(self):
        q = Question.objects.create(organization=self.org, survey=self.survey, question='Q')
        res = api(self.user).patch(f'{self.url}{q.id}/', {'active': False}, format='json')
        self.assertEqual((res.status_code, res.data['active']), (200, False))

    def test_new_survey_with_nested_issues_question(self):
        res = api(self.user).post('/api/dashboard/surveys/', {
            'name': 'Restroom', 'questions': [
                {'question': 'How clean?', 'scale_type': 'stars'},
                {'question': 'Issues?', 'question_type': 'issues', 'options': [{'label': 'Out of soap'}]},
            ],
        }, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual([q['question_type'] for q in res.data['questions']], ['rating', 'issues'])
        self.assertEqual(res.data['questions'][1]['options'][0]['label'], 'Out of soap')


@mock.patch('survey.tasks.send_alert.delay')
@mock.patch('survey.tasks.send_issue_alerts.delay')
class IssueInsightsTests(IssueQuestionFixture, TestCase):

    def test_rating_metrics_ignore_issue_answers_and_issues_block_reports(self, issue_mail, rating_mail):
        self.submit([self.soap.id, self.trash.id], rating=4)
        self.submit([self.soap.id], rating=2)
        self.submit([], rating=5)

        data = api(self.user).get('/api/dashboard/insights/').data
        self.assertEqual(data['summary']['total_responses'], 3)          # rated answers only
        self.assertEqual(data['summary']['avg_rating'], round(11 / 3, 2))
        self.assertNotIn('None', data['distribution'])
        self.assertEqual(data['issues']['answered'], 3)
        self.assertEqual(data['issues']['with_issues'], 2)
        self.assertEqual(data['issues']['top'][0], {'label': 'Out of soap', 'count': 2})

        soap = next(a for a in data['pending_alerts'] if a['kind'] == 'issue' and a['issue_label'] == 'Out of soap')
        self.assertEqual(soap['report_count'], 2)


class IssueAlertEmailTests(IssueQuestionFixture, TestCase):

    def setUp(self):
        super().setUp()
        self.org.alert_email = 'ops@example.com'
        self.org.save()
        env = {k: v for k, v in os.environ.items()}
        env.update({'RESEND_API_KEY': 're_test', 'ALERTS_FROM_EMAIL': 'alerts@taprate.app'})
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _alerts(self, comment=''):
        resp = SurveyResponse.objects.create(location=self.location, survey=self.survey,
                                             question=self.issues_q, comment=comment)
        return [
            Alert.objects.create(survey_response=resp, location=self.location, kind='issue',
                                 issue_option=o, issue_label=o.label)
            for o in (self.soap, self.trash)
        ]

    def test_one_email_lists_issues_escapes_comment_and_marks_notified(self):
        alerts = self._alerts(comment='<a href="http://evil">click</a>')
        with mock.patch('resend.Emails.send', return_value={'id': 'em_1'}) as send:
            tasks.send_issue_alerts([str(a.id) for a in alerts])
        send.assert_called_once()
        msg = send.call_args.args[0]
        self.assertEqual(msg['to'], ['ops@example.com'])
        self.assertIn('Out of soap, Trash is full', msg['subject'])
        self.assertNotIn('<a href="http://evil">', msg['html'])
        self.assertEqual(set(Alert.objects.values_list('status', flat=True)), {'owner_notified'})

    def test_alerts_disabled_sends_nothing(self):
        self.org.alerts_enabled = False
        self.org.save()
        alerts = self._alerts()
        with mock.patch('resend.Emails.send') as send:
            tasks.send_issue_alerts([str(a.id) for a in alerts])
        send.assert_not_called()


# ── Placards ─────────────────────────────────────────────────────────────────

def make_staff():
    return User.objects.create_user(username='staff@example.com', email='staff@example.com',
                                    password='local-test-pw-1234', is_staff=True)


class PlacardBatchTests(TestCase):

    def setUp(self):
        self.staff = make_staff()

    def test_create_batch_makes_unique_readable_codes(self):
        res = api(self.staff).post('/api/admin/placard-batches/', {'quantity': 25, 'note': 'Oct run'}, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        codes = list(Placard.objects.values_list('short_code', flat=True))
        self.assertEqual(len(codes), 25)
        self.assertEqual(len(set(codes)), 25)
        for code in codes:
            self.assertRegex(code, r'^CP-[ABCDEFGHJKMNPQRSTUVWXYZ23456789]{4}$')
        self.assertTrue(all(p == 'cleanpulse' for p in Placard.objects.values_list('product', flat=True)))

    def test_batch_size_limits_and_staff_only(self):
        self.assertEqual(api(self.staff).post('/api/admin/placard-batches/', {'quantity': 0}, format='json').status_code, 400)
        self.assertEqual(api(self.staff).post('/api/admin/placard-batches/', {'quantity': 501}, format='json').status_code, 400)
        owner = make_user(make_org(cleanpulse=trial()))
        self.assertEqual(api(owner).post('/api/admin/placard-batches/', {'quantity': 2}, format='json').status_code, 403)

    def test_exports_csv_and_qr_zip(self):
        import csv, io, zipfile
        with mock.patch.dict(os.environ, {'CLEANPULSE_FRONTEND_URL': 'https://cleanpulse.app'}):
            batch_id = api(self.staff).post('/api/admin/placard-batches/', {'quantity': 3}, format='json').data['id']
            csv_res = api(self.staff).get(f'/api/admin/placard-batches/{batch_id}/export.csv')
            zip_res = api(self.staff).get(f'/api/admin/placard-batches/{batch_id}/qr.zip')
        lines = csv_res.content.decode().splitlines()
        self.assertEqual(lines[0], 'url,short_code,nfc_url')   # printer: QR from column A, code in B
        rows = list(csv.DictReader(io.StringIO(csv_res.content.decode())))
        self.assertEqual(len(rows), 3)
        placard = Placard.objects.get(short_code=rows[0]['short_code'])
        self.assertEqual(rows[0]['url'], f'https://cleanpulse.app/p/{placard.id}')
        self.assertEqual(rows[0]['nfc_url'], f'https://cleanpulse.app/p/{placard.id}?via=nfc')
        names = zipfile.ZipFile(io.BytesIO(zip_res.content)).namelist()
        self.assertEqual(sorted(names), sorted(f"{r['short_code']}.svg" for r in rows))


class PlacardPairingTests(TestCase):

    def setUp(self):
        cache.clear()
        self.staff   = make_staff()
        self.placard = Placard.objects.create(short_code='CP-AAAA')
        self.tag     = NfcTag.objects.create(product='cleanpulse')

    def pair(self, **body):
        return api(self.staff).post('/api/admin/pairing/', body, format='json')

    def log(self):
        return list(PairingLog.objects.order_by('created_at').values_list('action', 'short_code', 'tag_uid'))

    def test_tag_then_placard(self):
        self.assertEqual(self.pair(tag_id=str(self.tag.id)).data['status'], 'waiting')
        res = self.pair(placard_id=str(self.placard.id))
        self.assertEqual((res.data['status'], res.data['placard']['nfc_tag_id'], res.data['placard']['tag_type']),
                         ('paired', str(self.tag.id), 'seritag'))
        self.assertIsNone(api(self.staff).get('/api/admin/pairing/').data['waiting'])
        self.assertEqual(self.log(), [('paired', 'CP-AAAA', self.tag.id)])

    def test_scanning_a_placard_first_holds_nothing(self):
        other = Placard.objects.create(short_code='CP-DDDD')
        self.assertEqual(self.pair(placard_id=str(self.placard.id)).data['status'], 'no_tag')
        self.assertEqual(self.pair(tag_id=str(self.tag.id)).data['status'], 'waiting')   # not paired to CP-AAAA
        self.assertEqual(self.pair(placard_id=str(other.id)).data['placard']['short_code'], 'CP-DDDD')
        self.assertFalse(NfcTag.objects.filter(placard=self.placard).exists())

    def test_pair_by_typed_code(self):
        self.assertEqual(self.pair(tag_id=str(self.tag.id), code='cp zzzz').status_code, 404)
        self.assertEqual(self.pair(tag_id=str(self.tag.id), code='cp aaaa').data['status'], 'paired')

    def test_held_tag_meeting_a_paired_placard_is_a_conflict_until_repaired(self):
        self.pair(tag_id=str(self.tag.id), code='CP-AAAA')
        new = NfcTag.objects.create(product='cleanpulse')
        self.pair(tag_id=str(new.id))
        res = self.pair(placard_id=str(self.placard.id))
        self.assertEqual((res.status_code, res.data['can_repair'], res.data['tag_id'], res.data['placard']['nfc_tag_id']),
                         (409, True, str(new.id), str(self.tag.id)))
        self.assertEqual(self.pair(tag_id=str(new.id), placard_id=str(self.placard.id), repair=True).data['status'], 'paired')
        self.tag.refresh_from_db()
        self.assertIsNone(self.tag.placard)
        self.assertEqual(self.log(), [('paired', 'CP-AAAA', self.tag.id), ('unpaired', 'CP-AAAA', self.tag.id),
                                      ('paired', 'CP-AAAA', new.id)])

    def test_paired_tag_cannot_take_a_second_placard_until_repaired(self):
        other = Placard.objects.create(short_code='CP-DDDD')
        self.pair(tag_id=str(self.tag.id), code='CP-AAAA')
        self.assertEqual(self.pair(tag_id=str(self.tag.id)).status_code, 409)
        self.assertEqual(self.pair(tag_id=str(self.tag.id), code='CP-DDDD').status_code, 409)
        self.assertEqual(self.pair(tag_id=str(self.tag.id), code='CP-DDDD', repair=True).status_code, 200)
        self.tag.refresh_from_db()
        self.assertEqual(self.tag.placard, other)

    def test_repair_never_overrides_location_or_product(self):
        at_desk = NfcTag.objects.create(location=Location.objects.create(
            organization=make_org(taprate=trial()), name='Desk'))
        taprate = NfcTag.objects.create(product='taprate')
        for tag in (at_desk, taprate):
            res = self.pair(tag_id=str(tag.id), code='CP-AAAA', repair=True)
            self.assertEqual((res.status_code, res.data['can_repair']), (409, False))

    def test_unpair_is_logged(self):
        self.pair(tag_id=str(self.tag.id), code='CP-AAAA')
        res = api(self.staff).post(f'/api/admin/placards/{self.placard.id}/unpair/')
        self.assertIsNone(res.data['nfc_tag_id'])
        self.assertEqual(self.log()[-1], ('unpaired', 'CP-AAAA', self.tag.id))

    def test_tap_check_restarts_when_the_tag_changes(self):
        tap = lambda: APIClient().post(f'/api/placards/{self.placard.id}/tap/')
        self.assertEqual(tap().status_code, 204)
        get = lambda: api(self.staff).get(f'/api/admin/placards/{self.placard.id}/').data
        self.assertEqual(get()['tag_type'], 'inline')       # tapped without a paired tag
        self.pair(tag_id=str(self.tag.id), code='CP-AAAA')
        self.assertEqual((get()['tag_type'], get()['last_nfc_at']), ('seritag', None))
        tap()
        self.assertIsNotNone(get()['last_nfc_at'])

    def test_staff_only(self):
        owner = make_user(make_org(cleanpulse=trial()))
        self.assertEqual(api(owner).post('/api/admin/pairing/', {'placard_id': str(self.placard.id)},
                                         format='json').status_code, 403)


class ChipImportTests(TestCase):
    """Recording the UID of each chip encoded in-house (admin/placard-batches/<id>/chips/)."""
    A, B, C = '04A22B9C6F6180', '04A22B9C6F6181', '04A22B9C6F6182'

    def setUp(self):
        cache.clear()
        self.staff = make_staff()
        self.org   = make_org(cleanpulse=trial())
        self.batch = PlacardBatch.objects.create(quantity=3, form_factor='decal')
        self.p1, self.p2, self.p3 = (Placard.objects.create(short_code=c, batch=self.batch)
                                     for c in ('CP-AAAA', 'CP-BBBB', 'CP-CCCC'))

    def send(self, *lines, header='short_code,uid', status=200, **body):
        res = api(self.staff).post(f'/api/admin/placard-batches/{self.batch.id}/chips/',
                                   {'csv': '\n'.join([header, *lines]), 'save': True, **body}, format='json')
        self.assertEqual(res.status_code, status, res.data)
        return res.data

    def uids(self):
        return dict(NfcTag.objects.filter(kind='inline').values_list('placard__short_code', 'chip_uid'))

    def problems(self, data):
        return [(p['line'], p['short_code']) for p in data['problems']]

    def test_preview_saves_nothing(self):
        data = self.send(f'CP-AAAA,{self.A}', 'CP-BBBB,', save=False)
        self.assertEqual((data['saved'], data['counts']['new'], data['counts']['blank']), (False, 1, 1))
        self.assertEqual(self.uids(), {})

    def test_import_and_reimport(self):
        rows = [f'cp aaaa,{self.A}', 'CP-BBBB,04:a2:2b:9c:6f:61:81', 'CP-CCCC,']
        self.assertEqual(self.send(*rows)['counts'], {'new': 2, 'same': 0, 'replaced': 0, 'blank': 1, 'error': 0})
        self.assertEqual(self.uids(), {'CP-AAAA': self.A, 'CP-BBBB': self.B})
        retired = Placard.objects.get(id=self.p1.id)
        api(self.staff).post(f'/api/admin/placards/{retired.id}/retire/')
        self.assertEqual(self.send(*rows)['counts'], {'new': 0, 'same': 2, 'replaced': 0, 'blank': 1, 'error': 0})
        self.assertEqual(sorted(PairingLog.objects.values_list('action', 'short_code', 'chip_uid')),
                         [('paired', 'CP-AAAA', self.A), ('paired', 'CP-BBBB', self.B)])

    def test_copy_of_the_print_csv_with_a_uid_column(self):
        export = api(self.staff).get(f'/api/admin/placard-batches/{self.batch.id}/export.csv').content.decode().splitlines()
        self.send(f'{export[1]},{self.A}', header=f'\ufeff{export[0]},UID')
        self.assertEqual(self.uids(), {'CP-AAAA': self.A})

    def test_matches_by_link_in_any_column_and_other_separators(self):
        self.send(f'1\t{self.A}\thttps://cleanpulse.app/p/{self.p2.id}?via=nfc', header='#\tTag UID\tRecord 1')
        self.assertEqual(self.uids(), {'CP-BBBB': self.A})

    def test_code_and_link_must_agree(self):
        data = self.send(f'CP-AAAA,https://cleanpulse.app/p/{self.p2.id},{self.A}', header='short_code,url,uid')
        self.assertEqual((self.problems(data), self.uids()), ([(2, 'CP-AAAA')], {}))

    def test_bad_rows_are_listed_and_good_ones_saved(self):
        other = Placard.objects.create(short_code='CP-ZZZZ', batch=PlacardBatch.objects.create(quantity=1))
        data = self.send(f'CP-AAAA,{self.A}', f'{other.short_code},{self.B}', 'CP-BBBB,80616F9C2BA204',
                         'CP-CCCC,4.12346E+12', f',{self.C}')
        self.assertEqual(self.problems(data), [(3, 'CP-ZZZZ'), (4, 'CP-BBBB'), (5, 'CP-CCCC'), (6, '')])
        self.assertIn('as text', data['problems'][2]['detail'])
        self.assertEqual(self.uids(), {'CP-AAAA': self.A})

    def test_repeats_in_the_file_are_rejected(self):
        data = self.send(f'CP-AAAA,{self.A}', f'CP-AAAA,{self.B}', f'CP-BBBB,{self.C}', f'CP-CCCC,{self.C}')
        self.assertEqual((data['counts']['error'], self.uids()), (4, {}))

    def test_unreadable_files(self):
        self.send(f'CP-AAAA,{self.A}', header='short_code,serial', status=400)
        self.send(header='short_code,uid', status=400)
        self.send(header='PK\x03\x04', status=400)
        self.send(csv=None, status=400)

    def test_replacing_needs_asking_for(self):
        self.send(f'CP-AAAA,{self.A}')
        self.assertEqual(self.problems(self.send(f'CP-AAAA,{self.B}')), [(2, 'CP-AAAA')])
        self.assertEqual(self.problems(self.send(f'CP-BBBB,{self.A}', replace=True)), [(2, 'CP-BBBB')])
        self.assertEqual(self.uids(), {'CP-AAAA': self.A})
        self.assertEqual(self.send(f'CP-AAAA,{self.B}', replace=True)['counts']['replaced'], 1)
        self.assertEqual(self.uids(), {'CP-AAAA': self.B})
        self.assertIn(('unpaired', self.A), PairingLog.objects.values_list('action', 'chip_uid'))

    def test_a_log_that_slipped_a_row_can_be_corrected(self):
        self.send(f'CP-AAAA,{self.A}', f'CP-BBBB,{self.B}')
        self.assertEqual(self.send(f'CP-AAAA,{self.B}', f'CP-BBBB,{self.C}', f'CP-CCCC,{self.A}', replace=True)['counts'],
                         {'new': 1, 'same': 0, 'replaced': 2, 'blank': 0, 'error': 0})
        self.assertEqual(self.uids(), {'CP-AAAA': self.B, 'CP-BBBB': self.C, 'CP-CCCC': self.A})

    def test_one_rejected_row_blocks_the_rows_that_need_its_uid(self):
        self.send(f'CP-AAAA,{self.A}', f'CP-BBBB,{self.B}')
        api(self.staff).post(f'/api/admin/placards/{self.p2.id}/retire/')
        data = self.send(f'CP-AAAA,{self.B}', f'CP-BBBB,{self.C}', f'CP-CCCC,{self.A}', replace=True)
        self.assertEqual((data['counts']['error'], self.uids()), (3, {'CP-AAAA': self.A, 'CP-BBBB': self.B}))

    def test_seritag_and_retired_placards_are_left_alone(self):
        tag = NfcTag.objects.create(product='cleanpulse', placard=self.p1)
        api(self.staff).post(f'/api/admin/placards/{self.p2.id}/retire/')
        data = self.send(f'CP-AAAA,{self.A}', f'CP-BBBB,{self.B}', replace=True)
        self.assertEqual(self.problems(data), [(2, 'CP-AAAA'), (3, 'CP-BBBB')])
        self.assertEqual(NfcTag.objects.get(placard=self.p1), tag)

    def test_what_staff_and_the_business_see(self):
        room = Location.objects.create(organization=self.org, name='Restroom', product=CLEANPULSE)
        Placard.objects.filter(id=self.p1.id).update(organization=self.org, location=room, claimed_at=timezone.now())
        owner   = make_user(self.org)
        has_nfc = lambda: api(owner, CLEANPULSE).get('/api/dashboard/placards/').data['items'][0]['has_nfc']
        self.assertFalse(has_nfc())
        self.send(f'CP-AAAA,{self.A}')
        self.assertTrue(has_nfc())                                       # before its first tap

        APIClient().post(f'/api/placards/{self.p2.id}/tap/')             # checked before its UID was imported
        self.send(f'CP-BBBB,{self.B}')
        row = api(self.staff).get(f'/api/admin/placards/{self.p2.id}/').data
        self.assertEqual((row['tag_type'], row['chip_uid'], row['nfc_tag_id']), ('inline', self.B, None))
        self.assertIsNotNone(row['last_nfc_at'])

        batch = api(self.staff).get('/api/admin/placard-batches/').data['items'][0]
        self.assertEqual((batch['paired'], batch['form_factor']), (2, 'decal'))
        audit = api(self.staff).get(f'/api/admin/placard-batches/{self.batch.id}/audit.csv').content.decode()
        self.assertIn(f'{self.A},decal', audit)
        # Tag lists and counts stay about Seritag tags
        self.assertEqual(api(self.staff).get('/api/admin/tags/').data['items'], [])
        self.assertEqual(api(self.staff).get('/api/admin/overview/').data['tags_total'], 0)
        self.assertEqual(api(self.staff).get(f'/api/admin/orgs/{self.org.id}/').data['stats']['tags'], 0)

    def test_inline_chip_cannot_be_unpaired_or_moved(self):
        self.send(f'CP-AAAA,{self.A}')
        chip = NfcTag.objects.get()
        self.assertEqual(api(self.staff).post(f'/api/admin/placards/{self.p1.id}/unpair/').status_code, 409)
        res = api(self.staff).post('/api/admin/pairing/', {'tag_id': str(chip.id), 'code': 'CP-BBBB', 'repair': True}, format='json')
        self.assertEqual((res.status_code, res.data['can_repair']), (409, False))
        self.assertEqual(self.uids(), {'CP-AAAA': self.A})

    def test_seritag_can_take_over_from_a_dead_chip(self):
        self.send(f'CP-AAAA,{self.A}')
        tag  = NfcTag.objects.create(product='cleanpulse')
        body = {'tag_id': str(tag.id), 'code': 'CP-AAAA'}
        res  = api(self.staff).post('/api/admin/pairing/', body, format='json')
        self.assertEqual((res.status_code, res.data['can_repair']), (409, True))
        res = api(self.staff).post('/api/admin/pairing/', {**body, 'repair': True}, format='json')
        self.assertEqual((res.data['placard']['tag_type'], res.data['placard']['nfc_tag_id']), ('seritag', str(tag.id)))
        self.assertEqual(self.uids(), {})

    def test_form_factor(self):
        create = lambda **body: api(self.staff).post('/api/admin/placard-batches/', {'quantity': 1, **body}, format='json')
        self.assertEqual(create(form_factor='poster').status_code, 400)
        batch = PlacardBatch.objects.get(id=create(form_factor='decal').data['id'])
        self.assertEqual(batch.form_factor, 'decal')
        url = f'/api/admin/placard-batches/{batch.id}/'
        self.assertEqual(api(self.staff).patch(url, {'form_factor': 'poster'}, format='json').status_code, 400)
        self.assertEqual(api(self.staff).patch(url, {'form_factor': 'placard'}, format='json').data['form_factor'], 'placard')

    def test_staff_only(self):
        owner = api(make_user(self.org))
        base  = f'/api/admin/placard-batches/{self.batch.id}/'
        self.assertEqual(owner.post(base + 'chips/', {'csv': 'uid'}, format='json').status_code, 403)
        self.assertEqual(owner.patch(base, {'form_factor': 'decal'}, format='json').status_code, 403)


class StaffHardwareListTests(TestCase):
    """Paired tags follow their placard in every staff list, however they were linked."""

    def setUp(self):
        self.staff = make_staff()
        self.org   = make_org(cleanpulse=trial())
        self.batch = PlacardBatch.objects.create(quantity=3)
        self.room  = Location.objects.create(organization=self.org, name='=Staff Restroom', product=CLEANPULSE)
        self.claimed = Placard.objects.create(short_code='CP-AAAA', batch=self.batch, organization=self.org, location=self.room)
        self.stock   = Placard.objects.create(short_code='CP-BBBB', batch=self.batch)
        Placard.objects.create(short_code='CP-CCCC', batch=self.batch)
        # Linked by hand in Django admin after the claim: tag.organization was never set
        self.tag = NfcTag.objects.create(product='cleanpulse', placard=self.claimed)
        NfcTag.objects.create(product='cleanpulse', placard=self.stock)

    def codes(self, query):
        return [p['short_code'] for p in api(self.staff).get(f'/api/admin/placards/?{query}').data['items']]

    def test_filters_are_independent(self):
        self.assertEqual(self.codes('paired=yes'), ['CP-AAAA', 'CP-BBBB'])   # includes the claimed one
        self.assertEqual(self.codes('paired=no'), ['CP-CCCC'])
        self.assertEqual(self.codes('paired=yes&claimed=no'), ['CP-BBBB'])
        APIClient().post(f'/api/placards/{self.stock.id}/tap/')
        self.assertEqual(self.codes('paired=yes&tapped=no'), ['CP-AAAA'])

    def test_filter_by_business(self):
        other = make_org(name='Other', cleanpulse=trial())
        self.assertEqual(self.codes(f'org={self.org.id}'), ['CP-AAAA'])
        self.assertEqual(self.codes(f'org={self.org.id}&paired=no'), [])
        self.assertEqual(self.codes(f'org={other.id}'), [])
        self.assertEqual(api(self.staff).get(f'/api/admin/placards/{self.claimed.id}/').data['org_id'], str(self.org.id))
        self.assertEqual(api(self.staff).get(f'/api/admin/orgs/{self.org.id}/').data['stats']['placards'], 1)
        # Retired: still listed for the business, not counted as one it has
        api(self.staff).post(f'/api/admin/placards/{self.claimed.id}/retire/')
        self.assertEqual(self.codes(f'org={self.org.id}'), ['CP-AAAA'])
        self.assertEqual(api(self.staff).get(f'/api/admin/orgs/{self.org.id}/').data['stats']['placards'], 0)
        # Released: off the business's list
        api(self.staff).post(f'/api/admin/placards/{self.claimed.id}/release/')
        self.assertEqual(self.codes(f'org={self.org.id}'), [])

    def test_org_page_shows_the_placards_location(self):
        base = f'/api/admin/orgs/{self.org.id}/'
        tags = api(self.staff).get(base + 'tags/').data['items']
        self.assertEqual([(t['placard_code'], t['location_name']) for t in tags], [('CP-AAAA', '=Staff Restroom')])
        self.assertEqual(api(self.staff).get(base).data['stats']['tags'], 1)
        self.assertTrue(api(self.staff).get(base + 'locations/').data['items'][0]['has_tag'])
        listed = {t['placard_code']: t for t in api(self.staff).get('/api/admin/tags/?status=claimed').data['items']}
        self.assertEqual(listed['CP-AAAA']['org_name'], 'Acme')
        self.assertEqual(api(self.staff).get('/api/admin/tags/?status=assignable').data['items'], [])

    def test_placard_tag_cannot_be_released_on_its_own(self):
        self.assertEqual(api(self.staff).post(f'/api/admin/tags/{self.tag.id}/release/').status_code, 409)

    def test_audit_csv(self):
        import csv, io
        res = api(self.staff).get(f'/api/admin/placard-batches/{self.batch.id}/audit.csv')
        rows = {r['short_code']: r for r in csv.DictReader(io.StringIO(res.content.decode()))}
        self.assertEqual((rows['CP-AAAA']['tag_type'], rows['CP-AAAA']['nfc_tag_id'], rows['CP-AAAA']['location']),
                         ('seritag', str(self.tag.id), "'=Staff Restroom"))
        self.assertEqual((rows['CP-CCCC']['tag_type'], rows['CP-CCCC']['last_nfc_at']), ('none', ''))


class PlacardClaimAndSessionTests(TestCase):

    def setUp(self):
        cache.clear()
        self.org  = make_org(cleanpulse=trial())
        self.user = make_user(self.org)
        self.placard = Placard.objects.create(short_code='CP-BBBB')
        self.tag     = NfcTag.objects.create(product='cleanpulse', placard=self.placard)

    def claim(self, user=None, product=CLEANPULSE, **body):
        return api(user or self.user, product).post(f'/api/placards/{self.placard.id}/claim/', body, format='json')

    def test_claim_new_location_gets_default_restroom_survey(self):
        res = self.claim(location_name="Men's Room")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(res.data['created_location'])
        location = Location.objects.get(id=res.data['location']['id'])
        self.assertEqual((location.product, location.name), (CLEANPULSE, "Men's Room"))
        survey = location.survey
        self.assertEqual(survey.name, 'Restroom Check')
        self.assertEqual([q.question_type for q in survey.questions.all()], ['rating', 'issues'])
        self.assertEqual(survey.questions.get(question_type='issues').options.count(), 5)
        self.tag.refresh_from_db()
        self.assertEqual((self.tag.organization, self.tag.location), (self.org, None))   # tag follows the placard

    def test_second_location_reuses_the_survey_and_reclaim_moves(self):
        first = self.claim(location_name='Restroom 1').data['location']['id']
        other = Placard.objects.create(short_code='CP-CCCC')
        api(self.user, CLEANPULSE).post(f'/api/placards/{other.id}/claim/', {'location_name': 'Restroom 2'}, format='json')
        self.assertEqual(Survey.objects.filter(organization=self.org, product=CLEANPULSE).count(), 1)
        moved = self.claim(location_id=str(Location.objects.get(name='Restroom 2').id))
        self.assertEqual(moved.status_code, 200)
        self.placard.refresh_from_db()
        self.assertNotEqual(str(self.placard.location_id), first)

    def test_claim_rules(self):
        self.assertEqual(self.claim(product=TAPRATE, location_name='x').status_code, 403)    # no TapRate access…
        both = make_user(make_org(name='Both', cleanpulse=trial(), taprate=trial()), email='b@example.com')
        self.assertEqual(self.claim(user=both, product=TAPRATE, location_name='x').status_code, 400)   # wrong brand
        self.assertEqual(self.claim().status_code, 400)                                        # nothing chosen
        self.claim(location_name='Mine')
        self.assertEqual(self.claim(user=both, location_name='Theirs').status_code, 403)      # someone else's

    def test_lookup_by_printed_code(self):
        res = api(self.user).get('/api/placards/code/cp bbbb/')
        self.assertEqual((res.status_code, res.data['id']), (200, str(self.placard.id)))
        self.assertEqual(api().get('/api/placards/code/CP-BBBB/').status_code, 401)

    def test_sessions_by_qr_and_tag_follow_the_placard(self):
        self.assertEqual(APIClient().post(f'/api/placards/{self.placard.id}/session/').status_code, 404)  # unclaimed
        self.claim(location_name='Restroom')
        qr = APIClient().post(f'/api/placards/{self.placard.id}/session/', {'via': 'qr'}, format='json')
        self.assertEqual(qr.status_code, 201)
        survey = APIClient().get(f"/api/survey/{qr.data['token']}/").data
        self.assertEqual(survey['location_name'], 'Restroom')
        tap = APIClient().post(f'/api/tags/{self.tag.id}/session/')
        self.assertEqual(tap.status_code, 201)
        status_ = APIClient().get(f'/api/tags/{self.tag.id}/').data
        self.assertEqual((status_['claimed'], status_['placard_id'], status_['product']),
                         (True, str(self.placard.id), 'cleanpulse'))

    def test_responses_record_placard_and_qr_or_nfc(self):
        self.claim(location_name='Restroom')
        question = Question.objects.get(question_type='rating')
        def submit(url, body=None):
            token = APIClient().post(url, body or {}, format='json').data['token']
            res = APIClient().post(f'/api/survey/{token}/response/',
                                   {'responses': [{'question_id': str(question.id), 'rating': 5}]}, format='json')
            self.assertEqual(res.status_code, 201, res.data)
            r = SurveyResponse.objects.order_by('-created_at').first()
            return r.placard, r.via, r.is_test
        placard_url = f'/api/placards/{self.placard.id}/session/'
        self.assertEqual(submit(placard_url), (self.placard, 'qr', False))
        self.placard.refresh_from_db()
        self.assertIsNone(self.placard.last_nfc_at)
        self.assertEqual(submit(placard_url, {'via': 'nfc'}), (self.placard, 'nfc', False))
        self.assertEqual(submit(f'/api/tags/{self.tag.id}/session/'), (self.placard, 'nfc', False))
        self.placard.refresh_from_db()
        self.assertIsNotNone(self.placard.last_nfc_at)

    def test_placard_session_rate_limited_per_ip(self):
        self.claim(location_name='Restroom')
        url = f'/api/placards/{self.placard.id}/session/'
        with mock.patch.dict(os.environ, {'DISABLE_RATE_LIMIT': 'false'}):
            self.assertEqual(APIClient().post(url).status_code, 201)
            self.assertEqual(APIClient().post(url).status_code, 429)

    def test_inactive_location_stops_sessions(self):
        location_id = self.claim(location_name='Restroom').data['location']['id']
        Location.objects.filter(id=location_id).update(active=False)
        self.assertEqual(APIClient().post(f'/api/placards/{self.placard.id}/session/').status_code, 404)
        self.assertEqual(APIClient().post(f'/api/tags/{self.tag.id}/session/').status_code, 404)

    def test_taprate_tag_claim_refuses_placard_tags(self):
        both = make_user(make_org(name='T', taprate=trial()), email='t@example.com')
        loc = Location.objects.create(organization=both.organization, name='Desk')
        res = api(both).post(f'/api/tags/{self.tag.id}/', {'location_id': str(loc.id)}, format='json')
        self.assertEqual(res.status_code, 409)


# ── Placard steps and Cleanpulse alerts ──────────────────────────────────────

@mock.patch('survey.tasks.send_alert.delay')
@mock.patch('survey.tasks.send_issue_alerts.delay')
class PlacardStepsAndAlertTests(TestCase):
    """Whole-room and stall placards, the steps each one asks, and what they alert."""

    def setUp(self):
        cache.clear()
        self.org  = make_org(cleanpulse=trial())
        self.user = make_user(self.org)
        self.room   = Placard.objects.create(short_code='CP-AAAA')
        self.stall1 = Placard.objects.create(short_code='CP-BBBB')
        self.stall3 = Placard.objects.create(short_code='CP-CCCC')
        self.tag    = NfcTag.objects.create(product='cleanpulse', placard=self.stall3)
        self.location = Location.objects.get(id=self.claim(self.room, location_name="Men's Room").data['location']['id'])
        for placard, stall in ((self.stall1, 'Stall 1'), (self.stall3, 'Stall 3')):
            res = self.claim(placard, location_id=str(self.location.id), position=stall, ask_rating=False, ask_issues=True)
            self.assertEqual(res.status_code, 200, res.data)
        self.rating_q = self.location.survey.questions.get(question_type='rating')
        self.issues_q = self.location.survey.questions.get(question_type='issues')
        self.paper = self.issues_q.options.get(label='Out of toilet paper')
        self.soap  = self.issues_q.options.get(label='Out of soap')

    def claim(self, placard, **body):
        return api(self.user, CLEANPULSE).post(f'/api/placards/{placard.id}/claim/', body, format='json')

    def patch(self, placard, **body):
        return api(self.user, CLEANPULSE).patch(f'/api/dashboard/placards/{placard.id}/', body, format='json')

    def scan(self, placard):
        return APIClient().post(f'/api/placards/{placard.id}/session/', {'via': 'qr'}, format='json').data['token']

    def load(self, token):
        return APIClient().get(f'/api/survey/{token}/').data

    def steps(self, token):
        return [q['question_type'] for q in self.load(token)['survey']['questions']]

    def send(self, placard, issues=None, rating=None, **extra):
        answers = []
        if rating is not None:
            answers.append({'question_id': str(self.rating_q.id), 'rating': rating})
        if issues is not None:
            answers.append({'question_id': str(self.issues_q.id), 'issue_ids': [str(o.id) for o in issues]})
        res = APIClient().post(f'/api/survey/{self.scan(placard)}/response/', {'responses': answers, **extra},
                               format='json', HTTP_FLY_CLIENT_IP=extra.pop('ip', '203.0.113.9'))
        self.assertEqual(res.status_code, 201, res.data)

    # Steps

    def test_each_placard_opens_its_own_steps_by_qr_and_tag(self, issue_mail, rating_mail):
        self.assertEqual(self.steps(self.scan(self.room)), ['rating', 'issues'])
        for token in (self.scan(self.stall3), APIClient().post(f'/api/tags/{self.tag.id}/session/').data['token']):
            self.assertEqual(self.steps(token), ['issues'])
            data = self.load(token)
            self.assertEqual((data['position'], data['placard_id']), ('Stall 3', str(self.stall3.id)))
        self.patch(self.room, ask_issues=False)
        self.assertEqual(self.steps(self.scan(self.room)), ['rating'])

    def test_one_step_always_stays_on(self, issue_mail, rating_mail):
        self.assertEqual(self.patch(self.stall1, ask_issues=False).status_code, 400)
        self.assertEqual(self.patch(self.stall1, ask_issues='no').status_code, 400)
        self.assertEqual(self.patch(self.stall1, ask_rating=True, ask_issues=False).status_code, 200)
        new = Placard.objects.create(short_code='CP-DDDD')
        self.assertEqual(self.claim(new, location_name='Extra', ask_rating=False, ask_issues=False).status_code, 400)
        self.assertFalse(Location.objects.filter(name='Extra').exists())

    def test_editing_steps_keeps_the_stall_and_the_reverse(self, issue_mail, rating_mail):
        self.assertEqual(self.patch(self.stall1, ask_rating=True).data['position'], 'Stall 1')
        self.assertTrue(self.patch(self.stall1, position='Stall 9').data['ask_rating'])

    def test_replacement_inherits_steps_and_release_resets_them(self, issue_mail, rating_mail):
        new = Placard.objects.create(short_code='CP-DDDD')
        self.claim(new, replaces=str(self.stall1.id))
        new.refresh_from_db()
        self.assertEqual((new.position, new.ask_rating, new.ask_issues), ('Stall 1', False, True))
        api(make_staff()).post(f'/api/admin/placards/{new.id}/release/')
        new.refresh_from_db()
        self.assertEqual((new.position, new.ask_rating, new.ask_issues), ('', True, True))

    def test_comments_are_off_until_switched_on_for_a_placard(self, issue_mail, rating_mail):
        asks = lambda token: self.load(token)['survey']['comments_enabled']
        Survey.objects.filter(id=self.location.survey_id).update(comments_enabled=True)   # no say in Cleanpulse
        self.assertFalse(asks(self.scan(self.room)))
        self.assertTrue(self.patch(self.stall3, ask_comments=True).data['ask_comments'])
        self.assertTrue(asks(self.scan(self.stall3)))
        self.assertTrue(asks(APIClient().post(f'/api/tags/{self.tag.id}/session/').data['token']))
        self.assertFalse(asks(self.scan(self.room)))
        # Comments alone aren't enough to ask
        self.assertEqual(self.patch(self.stall3, ask_issues=False).status_code, 400)
        # Previews: one placard shows its own steps, the survey itself shows all of them
        client, url = api(self.user, CLEANPULSE), f'/api/dashboard/locations/{self.location.id}/preview/'
        self.assertTrue(asks(client.post(url).data['token']))
        self.assertFalse(asks(client.post(url, {'placard_id': str(self.room.id)}, format='json').data['token']))
        # Moving with new settings in one go
        res = self.claim(self.stall3, location_name='Annex', position='Stall 3', ask_comments=False)
        self.stall3.refresh_from_db()
        self.assertEqual((res.status_code, self.stall3.position, self.stall3.ask_comments), (200, 'Stall 3', False))
        # Replacing and releasing
        self.patch(self.room, ask_comments=True)
        new = Placard.objects.create(short_code='CP-DDDD')
        self.claim(new, replaces=str(self.room.id))
        new.refresh_from_db()
        self.assertTrue(new.ask_comments)
        api(make_staff()).post(f'/api/admin/placards/{new.id}/release/')
        new.refresh_from_db()
        self.assertFalse(new.ask_comments)

    def test_taprate_comments_still_come_from_the_survey(self, issue_mail, rating_mail):
        org = make_org(name='Shop', taprate=trial())
        survey = Survey.objects.create(organization=org, name='S', product='taprate', comments_enabled=True)
        loc = Location.objects.create(organization=org, name='Desk', survey=survey)
        for on in (True, False):
            Survey.objects.filter(id=survey.id).update(comments_enabled=on)
            token = APIClient().post(f'/api/survey/location/{loc.id}/session/').data['token']
            self.assertEqual(self.load(token)['survey']['comments_enabled'], on)

    def test_a_survey_is_never_empty(self, issue_mail, rating_mail):
        Question.objects.filter(id=self.issues_q.id).update(active=False)
        self.assertEqual(self.steps(self.scan(self.stall1)), ['rating'])

    def test_preview_shows_what_the_placard_opens(self, issue_mail, rating_mail):
        client, url = api(self.user, CLEANPULSE), f'/api/dashboard/locations/{self.location.id}/preview/'
        self.assertEqual(self.steps(client.post(url).data['token']), ['rating', 'issues'])
        token = client.post(url, {'placard_id': str(self.stall1.id)}, format='json').data['token']
        self.assertEqual(self.steps(token), ['issues'])
        APIClient().post(f'/api/survey/{token}/response/', {'responses': [
            {'question_id': str(self.issues_q.id), 'issue_ids': [str(self.soap.id)]}]}, format='json')
        self.assertTrue(SurveyResponse.objects.get().is_test)
        self.assertFalse(Alert.objects.exists())
        elsewhere = Placard.objects.create(short_code='CP-DDDD')
        self.assertEqual(client.post(url, {'placard_id': str(elsewhere.id)}, format='json').status_code, 404)

    # Alerts

    def test_stalls_combine_on_one_alert(self, issue_mail, rating_mail):
        for placard in (self.stall1, self.stall3, self.stall1, self.room):
            self.send(placard, [self.paper])
        alert = Alert.objects.get()
        self.assertEqual((alert.report_count, alert.positions), (4, ['Stall 1', 'Stall 3']))
        issue_mail.assert_called_once_with([str(alert.id)])

    def test_nothing_picked_at_a_stall_alerts_nobody(self, issue_mail, rating_mail):
        self.send(self.stall1, [])
        self.assertFalse(Alert.objects.exists())

    def test_low_ratings_share_one_open_alert_until_done(self, issue_mail, rating_mail):
        self.send(self.room, rating=2)
        self.send(self.room, rating=1)
        self.send(self.room, rating=2)
        alert = Alert.objects.get()
        self.assertEqual((alert.kind, alert.report_count, alert.rating), ('low_rating', 3, 1))
        rating_mail.assert_called_once_with(str(alert.id))
        api(self.user, CLEANPULSE).post(f'/api/dashboard/locations/{self.location.id}/resolve-alerts/')
        self.send(self.room, rating=1)
        self.assertEqual((Alert.objects.count(), rating_mail.call_count), (2, 2))

    def test_one_visit_sends_one_email(self, issue_mail, rating_mail):
        self.send(self.room, [self.soap], rating=1)
        self.assertEqual({str(i) for i in Alert.objects.values_list('id', flat=True)}, set(issue_mail.call_args.args[0]))
        self.assertEqual(Alert.objects.count(), 2)
        issue_mail.assert_called_once()
        rating_mail.assert_not_called()

    def test_today_lists_stalls_and_unsent_comments(self, issue_mail, rating_mail):
        self.send(self.room, rating=5, comment='Before anything was wrong')
        self.send(self.room, [self.paper], rating=1, comment='First')
        self.send(self.stall3, [self.paper], comment='Second')
        row = api(self.user, CLEANPULSE).get('/api/dashboard/status/').data['locations'][0]
        paper = next(a for a in row['open_alerts'] if a['kind'] == 'issue')
        self.assertEqual((paper['positions'], paper['report_count']), (['Stall 3'], 2))
        self.assertEqual([(c['comment'], c['position']) for c in row['comments']], [('Second', 'Stall 3'), ('First', '')])

    # Hashes

    def test_ip_and_device_are_stored_only_as_keyed_hashes(self, issue_mail, rating_mail):
        self.send(self.stall1, [], device_hash='abc123')
        self.send(self.stall1, [], device_hash='abc123')
        self.send(self.stall1, [], device_hash='other', ip='203.0.113.10')
        a, b, c = SurveyResponse.objects.order_by('created_at')
        self.assertEqual((a.ip_hash, a.device_hash), (b.ip_hash, b.device_hash))
        self.assertNotEqual(a.ip_hash, c.ip_hash)
        self.assertNotEqual(a.device_hash, c.device_hash)
        self.assertEqual({len(a.ip_hash), len(a.device_hash)}, {64})
        self.assertEqual(a.user_agent, '')


class CleanpulseAlertEmailTests(TestCase):

    def setUp(self):
        self.org = make_org(cleanpulse=trial(), taprate=trial())
        make_user(self.org)

    def alert(self, product=CLEANPULSE, position='Stall 2', name="<b>Men's</b>", comment='', kind='low_rating', response=None, **fields):
        location = Location.objects.create(organization=self.org, product=product, name=name)
        response = response or SurveyResponse.objects.create(location=location, position=position, comment=comment, **fields)
        return Alert.objects.create(survey_response=response, location=location, kind=kind, rating=1,
                                    issue_label='Out of soap' if kind == 'issue' else '')

    def sent(self, task, arg):
        with mock.patch.object(tasks, '_send_email', return_value=True) as send:
            task(arg)
        send.assert_called_once()
        return send.call_args.kwargs

    def test_low_rating_email_names_the_placard_and_escapes_everything_typed(self):
        evil = '<img src=x>'
        msg = self.sent(tasks.send_alert, str(self.alert(
            comment=evil, recovery_triggered=True, recovery_comment=evil, recovery_email='"<i>"@example.com').id))
        self.assertEqual(msg['subject'], "Low rating alert — <b>Men's</b> (1/5, from Stall 2)")
        self.assertIn('Rated from: Stall 2', msg['text_body'])
        self.assertIn('rated from Stall 2', msg['html_body'])
        for raw in (evil, '<b>Men', '<i>'):
            self.assertNotIn(raw, msg['html_body'])
        self.assertIn('until you mark it done', msg['text_body'])

    def test_taprate_low_rating_email_has_no_repeat_note(self):
        msg = self.sent(tasks.send_alert, str(self.alert(product=TAPRATE, position='', name='Desk').id))
        self.assertEqual(msg['subject'], 'Low rating alert — Desk (1/5)')
        self.assertNotIn('ated from', msg['text_body'] + msg['html_body'])
        self.assertNotIn('mark it done', msg['text_body'] + msg['html_body'])

    def test_issue_email_has_place_rating_and_the_visits_comment(self):
        session = uuid.uuid4()
        low = self.alert(name='Room', comment='No soap at all', session_id=session)
        answer = SurveyResponse.objects.create(location=low.location, position='Stall 2', session_id=session)
        issue = self.alert(name='Room', kind='issue', response=answer)
        msg = self.sent(tasks.send_issue_alerts, [str(issue.id), str(low.id)])
        self.assertEqual(msg['subject'], 'Issue reported — Room: Out of soap (reported from Stall 2)')
        for body in (msg['text_body'], msg['html_body']):
            self.assertIn('No soap at all', body)
            self.assertIn('They also rated it', body)
            self.assertIn('other placards in the room', body)
            self.assertRegex(body, 'Reported from:? Stall 2')
            self.assertIn('until you mark it done', body)
        self.assertEqual(set(Alert.objects.values_list('status', flat=True)), {'owner_notified'})


@mock.patch('survey.tasks.send_alert.delay')
@mock.patch('survey.tasks.send_issue_alerts.delay')
class TapRateAlertsUnchangedTests(IssueQuestionFixture, TestCase):

    def test_every_low_rating_still_emails(self, issue_mail, rating_mail):
        self.submit([self.soap.id], rating=1)
        self.submit([], rating=2)
        self.assertEqual(Alert.objects.filter(kind='low_rating').count(), 2)
        self.assertEqual((rating_mail.call_count, issue_mail.call_count), (2, 1))


# ── Cleanpulse dashboard endpoints ───────────────────────────────────────────

class DisplayLifecycleTests(TestCase):
    """Missing, damaged, retired, replaced, put back (displays.py)."""

    def setUp(self):
        cache.clear()
        self.org   = make_org(cleanpulse=trial())
        self.user  = make_user(self.org)
        self.staff = make_staff()
        self.old   = Placard.objects.create(short_code='CP-AAAA')
        self.new   = Placard.objects.create(short_code='CP-BBBB')
        self.tag   = NfcTag.objects.create(product='cleanpulse', placard=self.old)
        self.claim(self.old, location_name="Men's Room", position='  Stall   2 ')
        self.old.refresh_from_db()

    def claim(self, placard, user=None, **body):
        return api(user or self.user, CLEANPULSE).post(f'/api/placards/{placard.id}/claim/', body, format='json')

    def business(self, action, placard=None, user=None, **body):
        return api(user or self.user, CLEANPULSE).post(
            f'/api/dashboard/placards/{(placard or self.old).id}/{action}/', body, format='json')

    def admin(self, action, placard=None):
        return api(self.staff).post(f'/api/admin/placards/{(placard or self.old).id}/{action}/')

    def queue(self):
        return [p['short_code'] for p in api(self.staff).get('/api/admin/placards/?replacement=needed').data['items']]

    def mint(self, placard=None):
        return APIClient().post(f'/api/placards/{(placard or self.old).id}/session/', {'via': 'qr'}, format='json').status_code

    def test_business_list_is_by_room_then_place(self):
        room = self.old.location
        for i, (place, loc) in enumerate([('Stall 10', room), ('', None), ('entrance', room), ('', room)]):
            Placard.objects.create(short_code=f'CP-Z{i}', organization=self.org, location=loc, position=place)
        listed = api(self.user, CLEANPULSE).get('/api/dashboard/placards/').data['items']
        self.assertEqual([(p['location'] and p['location']['name'], p['position']) for p in listed], [
            ("Men's Room", ''), ("Men's Room", 'entrance'), ("Men's Room", 'Stall 2'), ("Men's Room", 'Stall 10'), (None, '')])

    def test_position_is_set_edited_and_cleared_by_a_move(self):
        self.assertEqual(self.old.position, 'Stall 2')
        client = api(self.user, CLEANPULSE)
        res = client.patch(f'/api/dashboard/placards/{self.old.id}/', {'position': 'Exit'}, format='json')
        self.assertEqual(res.data['position'], 'Exit')
        self.claim(self.old, location_id=str(self.old.location_id))
        self.old.refresh_from_db()
        self.assertEqual(self.old.position, 'Exit')          # same restroom: kept
        self.claim(self.old, location_name='Staff')
        self.old.refresh_from_db()
        self.assertEqual(self.old.position, '')

    def test_missing_stops_every_way_in(self):
        self.assertEqual(self.mint(), 201)
        with mock.patch.object(tasks.send_replacement_request, 'delay') as mail, self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.business('report', problem='missing').status_code, 200)
            self.business('report', problem='missing')        # tapped twice
        mail.assert_called_once_with(str(self.old.id))
        self.assertEqual(self.mint(), 410)
        self.assertEqual(APIClient().post(f'/api/tags/{self.tag.id}/session/').status_code, 410)
        self.assertTrue(APIClient().get(f'/api/placards/{self.old.id}/').data['retired'])
        self.assertTrue(APIClient().get(f'/api/tags/{self.tag.id}/').data['retired'])
        # Whoever holds it can't claim it, nor can its owner move it or staff pair it
        thief = make_user(make_org('Other', cleanpulse=trial()), 'other@example.com')
        self.assertEqual(self.claim(self.old, thief, location_name='Mine').status_code, 409)
        self.assertEqual(self.claim(self.old, location_name='Elsewhere').status_code, 409)
        res = api(self.staff).post('/api/admin/pairing/', {
            'tag_id': str(NfcTag.objects.create(product='cleanpulse').id), 'code': 'CP-AAAA', 'repair': True}, format='json')
        self.assertEqual(res.status_code, 409)
        self.assertEqual(self.queue(), ['CP-AAAA'])
        status_row = api(self.user, CLEANPULSE).get('/api/dashboard/status/').data['locations'][0]
        self.assertEqual(status_row['placard_count'], 0)

    def test_damaged_keeps_working_until_replaced(self):
        self.business('report', problem='damaged')
        self.assertEqual((self.mint(), self.queue()), (201, ['CP-AAAA']))
        res = self.claim(self.new, replaces=str(self.old.id))
        self.assertEqual((res.status_code, res.data['position'], res.data['replaced'], res.data['location']['name']),
                         (200, 'Stall 2', 'CP-AAAA', "Men's Room"))
        self.assertEqual((self.mint(), self.mint(self.new), self.queue()), (410, 201, []))

    def test_replacement_leaves_reports_with_the_old_placard(self):
        survey = Location.objects.get().survey
        answer = SurveyResponse.objects.create(location=self.old.location, survey=survey, placard=self.old, rating=2)
        self.business('report', problem='missing')
        self.claim(self.new, replaces=str(self.old.id))
        answer.refresh_from_db()
        self.assertEqual(answer.placard, self.old)
        listed = [p['short_code'] for p in api(self.user, CLEANPULSE).get('/api/dashboard/placards/').data['items']]
        self.assertEqual(listed, ['CP-BBBB'])
        self.assertEqual(self.business('restore').status_code, 409)
        third = Placard.objects.create(short_code='CP-CCCC')
        self.assertEqual(self.claim(third, replaces=str(self.old.id)).status_code, 409)     # one successor only

    def test_replace_rules(self):
        self.assertEqual(self.claim(self.old, replaces=str(self.old.id)).status_code, 404)
        other = make_user(make_org('Other', cleanpulse=trial()), 'other@example.com')
        self.assertEqual(self.claim(self.new, other, replaces=str(self.old.id)).status_code, 404)
        self.assertEqual(self.business('report', user=other, problem='missing').status_code, 404)
        self.assertEqual(self.business('report', problem='ugly').status_code, 400)

    def test_found_again(self):
        self.business('report', problem='missing')
        self.assertEqual(self.business('restore').data['retired_at'], None)
        self.old.refresh_from_db()
        self.assertEqual((self.mint(), self.queue(), self.old.position), (201, [], 'Stall 2'))

    def test_staff_actions(self):
        self.assertEqual(self.admin('sent').status_code, 409)                 # nothing reported
        self.business('report', problem='missing')
        self.assertEqual((self.admin('sent').status_code, self.queue()), (200, []))
        self.admin('release')
        self.old.refresh_from_db()
        self.assertEqual((self.old.organization, self.old.problem), (None, ''))
        self.assertIsNotNone(self.old.retired_at)                             # never claimable again by accident
        self.admin('restore')
        self.assertEqual(self.claim(self.old, location_name='Back').status_code, 200)

        self.admin('retire')
        self.assertEqual((self.mint(), self.queue(), self.business('restore').status_code), (410, [], 409))
        overview = api(self.staff).get('/api/admin/overview/').data
        self.assertEqual((overview['placards_total'], overview['replacements_needed']), (1, 0))
        codes = [p['short_code'] for p in api(self.staff).get('/api/admin/placards/?retired=yes').data['items']]
        self.assertEqual(codes, ['CP-AAAA'])
        self.assertEqual(api(self.user).post(f'/api/admin/placards/{self.old.id}/restore/').status_code, 403)

    def test_qr_and_nfc_use_are_kept_apart(self):
        self.mint()
        self.old.refresh_from_db()
        self.assertIsNone(self.old.last_nfc_at)
        self.assertEqual(self.old.last_used_at, self.old.last_qr_at)
        self.business('report', problem='missing')
        APIClient().post(f'/api/placards/{self.old.id}/tap/', {'via': 'nfc'}, format='json')
        self.old.refresh_from_db()
        self.assertGreater(self.old.last_used_at, self.old.retired_at)        # someone has it

    def test_request_email(self):
        self.org.name = '<b>Acme</b>'
        self.org.save()
        with mock.patch.object(tasks, '_send_email', return_value=True) as send:
            tasks.send_replacement_request(str(self.old.id))
            send.assert_not_called()                                          # nothing reported
            self.business('report', problem='missing')
            tasks.send_replacement_request(str(self.old.id))
        kwargs = send.call_args.kwargs
        self.assertEqual((kwargs['product'], kwargs['reply_to']), (TAPRATE, 'owner@example.com'))
        self.assertIn('Men&#x27;s Room · Stall 2', kwargs['html_body'])
        self.assertNotIn('<b>Acme', kwargs['html_body'])


class QuietDisplayTests(TestCase):
    """The "is it still up?" email (displays.quiet)."""

    def setUp(self):
        self.org      = make_org(cleanpulse=trial())
        self.user     = make_user(self.org)
        self.location = Location.objects.create(organization=self.org, product=CLEANPULSE, name='<i>Men</i>')
        self.placard  = self.place('CP-AAAA', used=20)

    def ago(self, days):
        return timezone.now() - timedelta(days=days) if days is not None else None

    def place(self, code, used=None, claimed=60, **fields):
        return Placard.objects.create(**{
            'short_code': code, 'organization': self.org, 'location': self.location, 'position': 'Stall 2',
            'claimed_at': self.ago(claimed), 'last_qr_at': self.ago(used), **fields})

    def codes(self):
        from .displays import quiet
        return sorted(quiet().values_list('short_code', flat=True))

    def send(self, result=True):
        with mock.patch.object(tasks, '_send_email', return_value=result) as send:
            tasks.send_quiet_display_email(str(self.org.id), CLEANPULSE)
        return send

    def token(self):
        from .displays import check_token
        return check_token(self.placard)

    def answer(self, answer, token=None):
        return APIClient().post('/api/placards/check/', {'token': token or self.token(), 'answer': answer}, format='json')

    def test_who_is_asked_about(self):
        self.place('CP-USED', used=20, last_nfc_at=self.ago(3))        # tapped lately, though not scanned
        self.place('CP-LONG', used=45)                                 # quiet too long to be news
        self.place('CP-NEVR')                                          # never used
        self.place('CP-CHCK', used=20, claimed=1)                      # only our check tap, before it was put up
        self.place('CP-GONE', used=20, retired_at=self.ago(5))
        self.place('CP-DMGD', used=20, problem='damaged')
        self.place('CP-STCK', used=20, organization=None, location=None)
        closed = Location.objects.create(organization=self.org, product=CLEANPULSE, name='Closed', active=False)
        self.place('CP-CLSD', used=20, location=closed)
        self.assertEqual(self.codes(), ['CP-AAAA'])

    def test_one_email_per_business_and_quiet_spell(self):
        self.place('CP-BBBB', used=16)
        with mock.patch.object(tasks.send_quiet_display_email, 'delay') as delay:
            tasks.check_quiet_displays()
        delay.assert_called_once_with(str(self.org.id), CLEANPULSE)
        self.assertIn('CP-BBBB', self.send().call_args.kwargs['text_body'])
        self.send().assert_not_called()
        # Used again, then quiet again: a new spell
        Placard.objects.filter(short_code='CP-AAAA').update(last_qr_at=self.ago(15), quiet_email_at=self.ago(18))
        self.assertEqual(self.codes(), ['CP-AAAA'])

    def test_failed_or_disabled_email_is_not_counted_as_sent(self):
        self.send(result=None)
        self.assertEqual(self.codes(), ['CP-AAAA'])

    def test_respects_alert_switch_and_access(self):
        Organization.objects.update(alerts_enabled=False)
        self.send().assert_not_called()
        Organization.objects.update(alerts_enabled=True)
        Subscription.objects.update(**expired_trial())
        self.send().assert_not_called()

    def test_email_escapes_names_and_links_to_the_check_page(self):
        kwargs = self.send().call_args.kwargs
        self.assertEqual(kwargs['to'], 'owner@example.com')
        self.assertNotIn('<i>Men', kwargs['html_body'])
        self.assertIn('/check?token=', kwargs['text_body'])

    def test_opening_the_link_changes_nothing(self):
        res = APIClient().get('/api/placards/check/', {'token': self.token()})
        self.assertEqual((res.data['position'], res.data['retired']), ('Stall 2', False))
        self.placard.refresh_from_db()
        self.assertEqual((self.placard.retired_at, self.placard.snoozed_until), (None, None))

    def test_yes_snoozes_then_asks_once_more(self):
        self.send()
        self.assertEqual(self.answer('yes').status_code, 200)
        self.assertEqual(self.codes(), [])
        Placard.objects.update(last_qr_at=self.ago(51), quiet_email_at=self.ago(31), snoozed_until=self.ago(1))
        self.assertEqual(self.codes(), ['CP-AAAA'])
        self.send()
        self.assertEqual(self.codes(), [])

    def test_gone_is_the_missing_button(self):
        with mock.patch.object(tasks.send_replacement_request, 'delay') as mail, self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(self.answer('gone').data['retired'])
            self.assertEqual(self.answer('gone').status_code, 200)       # clicked twice
        mail.assert_called_once()
        self.assertEqual(self.answer('yes').status_code, 409)

    def test_putting_it_back_counts_as_still_up(self):
        self.answer('gone')
        api(self.user, CLEANPULSE).post(f'/api/dashboard/placards/{self.placard.id}/restore/')
        self.assertEqual(self.codes(), [])

    def test_bad_expired_and_outdated_links(self):
        token = self.token()
        self.assertEqual(self.answer('gone', token=token + 'x').status_code, 404)
        self.assertEqual(self.answer('gone', token='nonsense').status_code, 404)
        self.assertEqual(APIClient().get('/api/placards/check/').status_code, 404)
        with mock.patch('django.core.signing.time.time', return_value=(timezone.now() + timedelta(days=31)).timestamp()):
            self.assertEqual(self.answer('gone', token=token).status_code, 404)
        Placard.objects.update(organization=make_org('Other'))
        self.assertEqual(self.answer('gone', token=token).status_code, 404)
        self.assertIsNone(Placard.objects.get().retired_at)


class CleanpulseDashboardTests(TestCase):

    def setUp(self):
        self.org  = make_org(cleanpulse=trial(), taprate=trial())
        self.user = make_user(self.org)
        self.survey = Survey.objects.create(organization=self.org, product=CLEANPULSE, name='Restroom Check')
        self.rating_q = Question.objects.create(organization=self.org, survey=self.survey, question='Clean?')
        self.mens   = Location.objects.create(organization=self.org, product=CLEANPULSE, name="Men's", survey=self.survey)
        self.womens = Location.objects.create(organization=self.org, product=CLEANPULSE, name="Women's", survey=self.survey)

    def answer(self, location, rating, days_ago=0, is_test=False):
        r = SurveyResponse.objects.create(location=location, survey=self.survey, question=self.rating_q,
                                          rating=rating, is_test=is_test)
        if days_ago:
            SurveyResponse.objects.filter(pk=r.pk).update(created_at=timezone.now() - timedelta(days=days_ago))
        return r

    def test_status_groups_open_alerts_and_stats_per_location(self):
        for rating in (4, 2):
            self.answer(self.mens, rating)
        self.answer(self.mens, 1, days_ago=10)                      # outside the 7-day window
        self.answer(self.womens, 1, is_test=True)                   # test — ignored
        open_alert = Alert.objects.create(survey_response=self.answer(self.mens, 1), location=self.mens,
                                          kind='issue', issue_label='Out of soap', report_count=3)
        Alert.objects.create(survey_response=self.answer(self.mens, 1), location=self.mens,
                             rating=1, status='resolved')
        Placard.objects.create(short_code='CP-AAAA', organization=self.org, location=self.mens)
        Location.objects.create(organization=self.org, product=TAPRATE, name='Front desk')   # other product

        data = api(self.user, CLEANPULSE).get('/api/dashboard/status/').data
        names = [l['name'] for l in data['locations']]
        self.assertEqual(names, ["Men's", "Women's"])
        mens = data['locations'][0]
        self.assertEqual([a['id'] for a in mens['open_alerts']], [str(open_alert.id)])
        self.assertEqual(mens['open_alerts'][0]['report_count'], 3)
        self.assertEqual(mens['placard_count'], 1)
        self.assertEqual(mens['ratings_7d'], 4)                     # 4, 2, 1, 1 (not the 10-day-old one)
        self.assertEqual(mens['avg_rating_7d'], 2.0)
        self.assertIsNotNone(mens['last_response_at'])
        womens = data['locations'][1]
        self.assertEqual((womens['open_alerts'], womens['ratings_7d'], womens['last_response_at']), ([], 0, None))
        self.assertEqual((data['needs_attention'], data['open_alert_count']), (1, 1))

    def test_mark_done_resolves_only_that_locations_open_alerts(self):
        a1 = Alert.objects.create(survey_response=self.answer(self.mens, 1), location=self.mens, rating=1)
        a2 = Alert.objects.create(survey_response=self.answer(self.mens, 1), location=self.mens,
                                  kind='issue', issue_label='Trash is full', status='owner_notified')
        other = Alert.objects.create(survey_response=self.answer(self.womens, 1), location=self.womens, rating=1)
        res = api(self.user, CLEANPULSE).post(f'/api/dashboard/locations/{self.mens.id}/resolve-alerts/')
        self.assertEqual(res.data, {'resolved': 2})
        statuses = dict(Alert.objects.values_list('id', 'status'))
        self.assertEqual((statuses[a1.id], statuses[a2.id], statuses[other.id]), ('resolved', 'resolved', 'pending'))
        stranger = make_user(make_org(name='Other', cleanpulse=trial()), email='x@example.com')
        self.assertEqual(api(stranger, CLEANPULSE).post(
            f'/api/dashboard/locations/{self.mens.id}/resolve-alerts/').status_code, 404)

    def test_placard_list_is_scoped_to_business_and_product(self):
        Placard.objects.create(short_code='CP-BBBB', organization=self.org, location=self.womens)
        Placard.objects.create(short_code='CP-CCCC', organization=self.org, location=self.mens)
        Placard.objects.create(short_code='TR-DDDD', product=TAPRATE, organization=self.org)
        Placard.objects.create(short_code='CP-EEEE')                                          # unclaimed stock
        items = api(self.user, CLEANPULSE).get('/api/dashboard/placards/').data['items']
        self.assertEqual([(p['short_code'], p['location']['name']) for p in items],
                         [('CP-CCCC', "Men's"), ('CP-BBBB', "Women's")])

    def test_new_cleanpulse_location_gets_the_default_survey(self):
        bare = make_user(make_org(name='Fresh', cleanpulse=trial(), taprate=trial()), email='f@example.com')
        cp = api(bare, CLEANPULSE).post('/api/dashboard/locations/', {'name': 'Restroom'}, format='json')
        tr = api(bare, TAPRATE).post('/api/dashboard/locations/', {'name': 'Desk'}, format='json')
        self.assertEqual(Location.objects.get(id=cp.data['id']).survey.name, 'Restroom Check')
        self.assertIsNone(Location.objects.get(id=tr.data['id']).survey)
