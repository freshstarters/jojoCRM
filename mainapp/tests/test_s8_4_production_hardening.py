"""Comprehensive automated test suite for S8.4 Production Hardening."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
import json
from unittest.mock import patch

from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.utils import timezone
from io import StringIO

from jojoCRM.settings import validate_production_settings
from mainapp.management.commands.check_production_readiness import audit_card_fields_absent
from mainapp.models import (
    Account,
    AuditLog,
    CustomField,
    CustomRecord,
    CustomTable,
    InAppNotification,
    ReminderDismissal,
    Role,
    SeatBillingPayment,
    Supplier,
    User,
    UserSession,
    Workspace,
    WorkspaceSeatSubscription,
)
from mainapp.service.role_service import ensure_workspace_default_roles
from mainapp.service.seat_billing_service import (
    compute_seat_billing_expiry_warning,
    ensure_seat_billing_expiry_notifications,
    process_due_seat_billing,
)
from mainapp.service.session_service import parse_device_label
from mainapp.tests.helpers import (
    CLEAR_GH_PAYLOAD,
    extract_token_from_email_body,
    make_mock_urlopen,
)


@override_settings(
    IPINFO_TOKEN='test-token-do-not-log',
    GEO_LOOKUP_IP='',
    TRUSTED_PROXY_IPS=[],
    BYPASS_GEO_CHECK=False,
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    DEFAULT_FROM_EMAIL='noreply@jojocrm.example',
    EMAIL_HOST_USER='noreply@jojocrm.example',
    APP_BASE_URL='http://localhost:5173',
    PAYSTACK_SECRET_KEY='sk_test_s84_fake_key',
    SEAT_PRICE_MONTHLY_GHS='40.00',
    SEAT_PRICE_YEARLY_GHS='400.00',
    SEAT_MINIMUM_BILLABLE_SEATS=5,
)
class S84ProductionHardeningTests(TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.gh_patcher = patch(
            'mainapp.integrations.geolocation.urllib.request.urlopen',
            side_effect=lambda *args, **kwargs: make_mock_urlopen(
                json.dumps(CLEAR_GH_PAYLOAD).encode('utf-8')
            ),
        )
        self.gh_patcher.start()
        self.addCleanup(self.gh_patcher.stop)
        self.addCleanup(cache.clear)

    def _create_verified_workspace(
        self,
        *,
        client: Client | None = None,
        workspace_name: str = 'Accra Hardening Ltd',
        business_type: str = 'retail_trading',
        email: str = 'owner@hardening.example',
        password: str = 'StrongPass!2026',
    ) -> tuple[Workspace, User, Client]:
        target = client or self.client
        mail.outbox.clear()
        signup_res = target.post(
            '/api/v1/signup/',
            data=json.dumps(
                {
                    'workspace_name': workspace_name,
                    'privacy_terms_accepted': True,
                    'business_type': business_type,
                    'email': email,
                    'password': password,
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(signup_res.status_code, 201, signup_res.content)
        token = extract_token_from_email_body(mail.outbox[0].body)
        verify_res = target.post(
            '/api/v1/verify-email/',
            data=json.dumps({'token': token}),
            content_type='application/json',
        )
        self.assertEqual(verify_res.status_code, 200, verify_res.content)
        body = verify_res.json()
        ws = Workspace.objects.get(slug=body['workspace']['slug'])
        user = User.objects.get(email=email.lower())
        return ws, user, target

    def _create_staff_client(
        self,
        ws: Workspace,
        *,
        email: str = 'staff@hardening.example',
        password: str = 'StaffPass!2026',
    ) -> tuple[User, Client]:
        _owner_role, staff_role = ensure_workspace_default_roles(ws)
        user = User.objects.create_user(
            email=email,
            workspace=ws,
            role=staff_role,
            password=password,
            email_verified=True,
            is_active=True,
        )
        c = Client()
        res = c.post(
            '/api/v1/login/',
            data=json.dumps({'email': email, 'password': password}),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 200, res.content)
        return user, c

    # 1. Production security settings & readiness audit
    def test_validate_production_settings_fails_closed(self):
        with self.assertRaises(ImproperlyConfigured):
            validate_production_settings(
                debug=False,
                running_tests=False,
                secret_key='django-insecure-short',
                allowed_hosts=['app.jojocrm.gh'],
                bypass_geo_check=False,
            )

        with self.assertRaises(ImproperlyConfigured):
            validate_production_settings(
                debug=False,
                running_tests=False,
                secret_key='a' * 48,
                allowed_hosts=['*'],
                bypass_geo_check=False,
            )

        with self.assertRaises(ImproperlyConfigured):
            validate_production_settings(
                debug=False,
                running_tests=False,
                secret_key='a' * 48,
                allowed_hosts=['app.jojocrm.gh'],
                bypass_geo_check=True,
            )

        # Passes cleanly when all invariants hold.
        self.assertEqual(
            validate_production_settings(
                debug=False,
                running_tests=False,
                secret_key='x' * 48,
                allowed_hosts=['app.jojocrm.gh'],
                bypass_geo_check=False,
            ),
            [],
        )

    def test_zero_card_pan_or_cvv_fields_and_readiness_command(self):
        audit = audit_card_fields_absent()
        self.assertTrue(audit['ok'], f'Unexpected card fields: {audit["flagged_fields"]}')

        out = StringIO()
        call_command('check_production_readiness', '--json', stdout=out)
        report = json.loads(out.getvalue())
        self.assertTrue(report['card_storage_audit']['ok'])
        self.assertIn('conn_max_age', report['infrastructure'])
        self.assertIn('conn_health_checks', report['infrastructure'])
        self.assertIn('paystack_seat_billing', report['integrations'])

    # 2. Redis list caching, ?q= bypass, ETag/304, tenant isolation, & S7.7 invalidation
    def test_list_crm_records_redis_caching_bypass_and_invalidation(self):
        ws_a, _owner_a, client_a = self._create_verified_workspace(
            workspace_name='Alpha Retail', email='alpha@example.com'
        )
        ws_b, _owner_b, client_b = self._create_verified_workspace(
            client=Client(), workspace_name='Beta Retail', email='beta@example.com'
        )

        Account.objects.create(workspace=ws_a, name='Alpha One')
        Account.objects.create(workspace=ws_b, name='Beta Secret Corp')

        url_a = f'/api/v1/workspaces/{ws_a.slug}/records/account/?page=1&page_size=25'
        r1 = client_a.get(url_a)
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1['X-Cache'], 'MISS')
        self.assertEqual(r1['Cache-Control'], 'private, no-cache')
        self.assertIn('Cookie', r1['Vary'])
        etag = r1['ETag']

        r2 = client_a.get(url_a)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2['X-Cache'], 'HIT')
        self.assertEqual(r2['ETag'], etag)

        # Conditional 304 Not Modified
        r3 = client_a.get(url_a, HTTP_IF_NONE_MATCH=etag)
        self.assertEqual(r3.status_code, 304)

        # Free-text search bypasses Redis
        rs = client_a.get(f'/api/v1/workspaces/{ws_a.slug}/records/account/?q=Alpha')
        self.assertEqual(rs.status_code, 200)
        self.assertEqual(rs['X-Cache'], 'BYPASS')

        # Strict tenant isolation
        rb = client_b.get(f'/api/v1/workspaces/{ws_b.slug}/records/account/?page=1&page_size=25')
        self.assertEqual(rb.status_code, 200)
        names_b = [row['name'] for row in rb.json()['results']]
        self.assertEqual(names_b, ['Beta Secret Corp'])

        # Write invalidates workspace A immediately without polluting workspace B
        create_res = client_a.post(
            f'/api/v1/workspaces/{ws_a.slug}/records/account/',
            data=json.dumps({'name': 'Alpha Two'}),
            content_type='application/json',
        )
        self.assertEqual(create_res.status_code, 201, create_res.content)
        r4 = client_a.get(url_a)
        self.assertEqual(r4['X-Cache'], 'MISS')
        names_a = [row['name'] for row in r4.json()['results']]
        self.assertIn('Alpha Two', names_a)

        # Workspace B cache remains valid HIT!
        rb2 = client_b.get(f'/api/v1/workspaces/{ws_b.slug}/records/account/?page=1&page_size=25')
        self.assertEqual(rb2['X-Cache'], 'HIT')

        # S7.7 pack object signal invalidation (Supplier)
        sup_url = f'/api/v1/workspaces/{ws_a.slug}/records/supplier/?page=1&page_size=25'
        s1 = client_a.get(sup_url)
        self.assertEqual(s1.status_code, 200)
        self.assertEqual(s1['X-Cache'], 'MISS')
        s2 = client_a.get(sup_url)
        self.assertEqual(s2['X-Cache'], 'HIT')
        Supplier.objects.create(workspace=ws_a, name='Kumasi Supply Co')
        s3 = client_a.get(sup_url)
        self.assertEqual(s3['X-Cache'], 'MISS')

        # Custom table list caching & invalidation
        ct = CustomTable.objects.create(
            workspace=ws_a,
            name='Assets Extra',
            object_key='custom_assets_extra',
        )
        CustomField.objects.create(
            workspace=ws_a,
            table=ct,
            label='Serial',
            key='serial',
            field_type=CustomField.TYPE_TEXT,
        )
        ct_url = f'/api/v1/workspaces/{ws_a.slug}/records/{ct.object_key}/?page=1&page_size=25'
        c1 = client_a.get(ct_url)
        self.assertEqual(c1.status_code, 200)
        self.assertEqual(c1['X-Cache'], 'MISS')
        c2 = client_a.get(ct_url)
        self.assertEqual(c2['X-Cache'], 'HIT')
        CustomRecord.objects.create(workspace=ws_a, table=ct, primary_label='SN-001', values={'serial': 'SN-001'})
        c3 = client_a.get(ct_url)
        self.assertEqual(c3['X-Cache'], 'MISS')

    # 3. Active sessions & sign out all other devices
    def test_active_sessions_list_revoke_single_and_sign_out_others(self):
        self.assertEqual(
            parse_device_label('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/120.0.0.0'),
            'Chrome on macOS',
        )
        ws, owner, client1 = self._create_verified_workspace(
            email='sessions@example.com', password='StrongPass!2026'
        )
        # Second device session
        client2 = Client(HTTP_USER_AGENT='Mozilla/5.0 (iPhone; CPU iPhone OS 17_0) Safari/604.1')
        res2 = client2.post(
            '/api/v1/login/',
            data=json.dumps({'email': 'sessions@example.com', 'password': 'StrongPass!2026'}),
            content_type='application/json',
        )
        self.assertEqual(res2.status_code, 200)

        # Third device session
        client3 = Client(HTTP_USER_AGENT='Mozilla/5.0 (Windows NT 10.0; Win64; x64) Firefox/122.0')
        res3 = client3.post(
            '/api/v1/login/',
            data=json.dumps({'email': 'sessions@example.com', 'password': 'StrongPass!2026'}),
            content_type='application/json',
        )
        self.assertEqual(res3.status_code, 200)

        list_res = client1.get('/api/v1/account/sessions/')
        self.assertEqual(list_res.status_code, 200)
        data = list_res.json()
        self.assertEqual(data['active_count'], 3)
        self.assertEqual(data['other_sessions_count'], 2)

        current = next(s for s in data['sessions'] if s['is_current'])
        others = [s for s in data['sessions'] if not s['is_current']]

        # Cannot revoke current device via single-delete endpoint
        bad_del = client1.delete(f'/api/v1/account/sessions/{current["id"]}/')
        self.assertEqual(bad_del.status_code, 400)

        # Revoke one specific other session
        one_del = client1.delete(f'/api/v1/account/sessions/{others[0]["id"]}/')
        self.assertEqual(one_del.status_code, 200)
        self.assertEqual(one_del.json()['other_sessions_count'], 1)

        # Sign out all remaining other devices
        so_res = client1.post(
            '/api/v1/account/sessions/sign-out-others/',
            data=json.dumps({}),
            content_type='application/json',
        )
        self.assertEqual(so_res.status_code, 200)
        self.assertEqual(so_res.json()['other_sessions_count'], 0)

        # Current session stays signed in
        still_in = client1.get('/api/v1/auth/session/')
        self.assertTrue(still_in.json()['authenticated'])

        # Other devices are revoked
        self.assertFalse(client2.get('/api/v1/auth/session/').json()['authenticated'])
        self.assertFalse(client3.get('/api/v1/auth/session/').json()['authenticated'])

        # Works even when workspace is unpaid
        WorkspaceSeatSubscription.objects.filter(workspace=ws).update(
            status=WorkspaceSeatSubscription.STATUS_UNPAID
        )
        unpaid_sess = client1.get('/api/v1/account/sessions/')
        self.assertEqual(unpaid_sess.status_code, 200)

        # Audit entry recorded
        self.assertTrue(
            AuditLog.objects.filter(workspace=ws, field_name='active_sessions').exists()
        )
        self.assertTrue(UserSession.objects.filter(user=owner).exists())

    # 4. Proactive 7d / 3d billing warnings (Owner-only + deduplicated notifications)
    def test_proactive_billing_warnings_7d_and_3d_owner_only(self):
        ws, owner, owner_client = self._create_verified_workspace(email='warn@example.com')
        _staff, staff_client = self._create_staff_client(ws, email='staff-warn@example.com')

        now = timezone.now()
        sub, _ = WorkspaceSeatSubscription.objects.get_or_create(workspace=ws)
        sub.status = WorkspaceSeatSubscription.STATUS_TRIALING
        sub.trial_started_at = now - timedelta(days=54)
        sub.trial_ends_at = now + timedelta(days=6)
        sub.payment_method = WorkspaceSeatSubscription.METHOD_CARD
        sub.auto_renew = True
        sub.save()

        w7 = compute_seat_billing_expiry_warning(sub, ws, now=now)
        self.assertIsNotNone(w7)
        self.assertEqual(w7['milestone'], '7d')
        self.assertTrue(w7['dismissible'])
        self.assertEqual(w7['severity'], 'warn')

        # Deduplicated notification creation
        ensure_seat_billing_expiry_notifications(ws, now=now)
        ensure_seat_billing_expiry_notifications(ws, now=now)
        self.assertEqual(
            InAppNotification.objects.filter(
                workspace=ws, recipient=owner, category=InAppNotification.CATEGORY_BILLING
            ).count(),
            1,
        )

        # Non-Owner does NOT receive expiry_warning
        staff_res = staff_client.get(f'/api/v1/workspaces/{ws.slug}/billing/')
        self.assertEqual(staff_res.status_code, 200)
        self.assertNotIn('expiry_warning', staff_res.json())

        # Move inside 3 days: non-dismissible danger warning creates a second milestone notification
        sub.trial_ends_at = now + timedelta(days=2)
        sub.save(update_fields=['trial_ends_at'])
        process_due_seat_billing(workspace=ws, as_of=now)

        w3 = compute_seat_billing_expiry_warning(sub, ws, now=now)
        self.assertEqual(w3['milestone'], '3d')
        self.assertFalse(w3['dismissible'])
        self.assertEqual(w3['severity'], 'danger')
        self.assertEqual(
            InAppNotification.objects.filter(
                workspace=ws, recipient=owner, category=InAppNotification.CATEGORY_BILLING
            ).count(),
            2,
        )

        # Mobile-money prepay and paused card also trigger warnings
        sub.status = WorkspaceSeatSubscription.STATUS_ACTIVE
        sub.payment_method = WorkspaceSeatSubscription.METHOD_MOBILE_MONEY
        sub.mobile_money_provider = WorkspaceSeatSubscription.MOMO_MTN
        sub.auto_renew = False
        sub.current_period_end = now + timedelta(days=5)
        sub.save()
        wm = compute_seat_billing_expiry_warning(sub, ws, now=now)
        self.assertEqual(wm['kind'], 'prepaid_expiring')
        self.assertIn('MTN', wm['title'])

        owner_res = owner_client.get(f'/api/v1/workspaces/{ws.slug}/billing/')
        self.assertEqual(owner_res.status_code, 200)
        self.assertEqual(owner_res.json()['expiry_warning']['kind'], 'prepaid_expiring')

        # Paused card
        sub.payment_method = WorkspaceSeatSubscription.METHOD_CARD
        sub.auto_renew = False
        sub.save(update_fields=['payment_method', 'auto_renew'])
        wc = compute_seat_billing_expiry_warning(sub, ws, now=now)
        self.assertEqual(wc['kind'], 'card_paused_expiring')

    # 5. Printable GHS seat billing receipt PDFs
    def test_seat_billing_receipt_pdf_authorization_and_content(self):
        ws, owner, owner_client = self._create_verified_workspace(email='rcpt@example.com')
        _staff, staff_client = self._create_staff_client(ws, email='staff-rcpt@example.com')
        other_ws, _other_owner, other_client = self._create_verified_workspace(
            client=Client(), workspace_name='Other Co', email='other-rcpt@example.com'
        )

        sub, _ = WorkspaceSeatSubscription.objects.get_or_create(workspace=ws)
        sub.status = WorkspaceSeatSubscription.STATUS_ACTIVE
        sub.card_brand = 'Visa'
        sub.card_last4 = '4242'
        sub.save()

        paid_payment = SeatBillingPayment.objects.create(
            workspace=ws,
            subscription=sub,
            initiated_by=owner,
            reference='seat_paid_123',
            kind=SeatBillingPayment.KIND_CARD_PAYMENT,
            billing_interval=WorkspaceSeatSubscription.INTERVAL_MONTHLY,
            payment_channel='card',
            seat_count=5,
            unit_price_ghs=Decimal('40.00'),
            amount_ghs=Decimal('200.00'),
            currency='GHS',
            status=SeatBillingPayment.STATUS_SUCCEEDED,
            paystack_transaction_id='pstx_999',
            paid_at=timezone.now(),
        )
        refunded_auth = SeatBillingPayment.objects.create(
            workspace=ws,
            subscription=sub,
            initiated_by=owner,
            reference='seat_auth_456',
            kind=SeatBillingPayment.KIND_TRIAL_AUTH,
            payment_channel='card',
            seat_count=1,
            unit_price_ghs=Decimal('1.00'),
            amount_ghs=Decimal('1.00'),
            currency='GHS',
            status=SeatBillingPayment.STATUS_SUCCEEDED,
            refund_status=SeatBillingPayment.REFUND_STATUS_SUCCEEDED,
            paid_at=timezone.now(),
        )
        failed_payment = SeatBillingPayment.objects.create(
            workspace=ws,
            subscription=sub,
            initiated_by=owner,
            reference='seat_fail_789',
            kind=SeatBillingPayment.KIND_CARD_RENEWAL,
            payment_channel='card',
            seat_count=5,
            unit_price_ghs=Decimal('40.00'),
            amount_ghs=Decimal('200.00'),
            currency='GHS',
            status=SeatBillingPayment.STATUS_FAILED,
            failure_reason='Insufficient funds',
        )

        # Owner downloads succeeded PDF
        pdf_res = owner_client.get(
            f'/api/v1/workspaces/{ws.slug}/billing/payments/{paid_payment.id}/receipt/'
        )
        self.assertEqual(pdf_res.status_code, 200)
        self.assertEqual(pdf_res['Content-Type'], 'application/pdf')
        self.assertTrue(pdf_res.content.startswith(b'%PDF-1.4'))
        self.assertIn(b'GHS 200.00', pdf_res.content)
        self.assertIn(b'seat_paid_123', pdf_res.content)
        self.assertIn(b'4242', pdf_res.content)

        # Refunded verification authorization clearly labeled
        auth_res = owner_client.get(
            f'/api/v1/workspaces/{ws.slug}/billing/payments/{refunded_auth.id}/receipt/'
        )
        self.assertEqual(auth_res.status_code, 200)
        self.assertIn(b'Verification Charge \\(Refunded\\)', auth_res.content)

        # Failed payment returns 400
        fail_res = owner_client.get(
            f'/api/v1/workspaces/{ws.slug}/billing/payments/{failed_payment.id}/receipt/'
        )
        self.assertEqual(fail_res.status_code, 400)

        # Non-Owner returns 403
        staff_res = staff_client.get(
            f'/api/v1/workspaces/{ws.slug}/billing/payments/{paid_payment.id}/receipt/'
        )
        self.assertEqual(staff_res.status_code, 403)

        # Cross-tenant returns 404 (or 403 depending on workspace access middleware)
        cross_res = other_client.get(
            f'/api/v1/workspaces/{other_ws.slug}/billing/payments/{paid_payment.id}/receipt/'
        )
        self.assertEqual(cross_res.status_code, 404)

    # 6. Notification Center reminder Snooze 1d/3d & due-date resurface
    def test_reminder_snooze_3d_dismiss_and_due_date_resurface(self):
        ws, owner, client = self._create_verified_workspace(email='rem@example.com')

        ack_res = client.post(
            f'/api/v1/workspaces/{ws.slug}/notifications/reminders/ack/',
            data=json.dumps(
                {
                    'reminder_id': 'expiring-contract-101',
                    'due_date': '2027-01-10',
                    'action': 'snooze',
                    'snooze_days': 3,
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(ack_res.status_code, 200, ack_res.content)
        row = ReminderDismissal.objects.get(
            workspace=ws, user=owner, reminder_id='expiring-contract-101'
        )
        self.assertEqual(row.action, ReminderDismissal.ACTION_SNOOZED)
        self.assertIsNotNone(row.snoozed_until)
        delta_days = (row.snoozed_until - timezone.now()).total_seconds() / 86400
        self.assertGreater(delta_days, 2.8)
        self.assertLess(delta_days, 3.1)
