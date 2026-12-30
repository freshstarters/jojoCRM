import hashlib
import hmac
import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from ..models import (
    AuditLog,
    SeatBillingPayment,
    TrialEmailRegistry,
    User,
    Workspace,
    WorkspaceInvite,
    WorkspaceSeatSubscription,
)
from ..service.role_service import ensure_workspace_default_roles
from ..service.seat_billing_service import (
    advance_billing_datetime,
    process_due_seat_billing,
)


def _sign_paystack_body(body_bytes: bytes, secret: str) -> str:
    return hmac.new(secret.encode('utf-8'), body_bytes, hashlib.sha512).hexdigest()


@override_settings(
    PAYSTACK_SECRET_KEY='sk_test_seat_billing',
    PAYSTACK_WEBHOOK_SECRET='',
    SEAT_PRICE_MONTHLY_GHS='40.00',
    SEAT_PRICE_YEARLY_GHS='400.00',
    SEAT_MINIMUM_BILLABLE_SEATS=5,
    SEAT_TRIAL_DAYS=60,
    SEAT_TRIAL_CARD_AUTH_AMOUNT_GHS='1.00',
    SEAT_TRIAL_CARD_AUTH_AUTO_REFUND=True,
    APP_BASE_URL='http://localhost:5173',
)
class SeatBillingTests(TestCase):
    def setUp(self):
        self.workspace = Workspace.objects.create(
            name='Kora Billing Ltd',
            slug='kora-billing',
            business_type='general_services',
            business_type_label='General services',
        )
        self.owner_role, self.staff_role = ensure_workspace_default_roles(self.workspace)
        self.owner = User.objects.create_user(
            email='owner@korabilling.example',
            workspace=self.workspace,
            role=self.owner_role,
            password='StrongPassword123!',
            email_verified=True,
        )
        self.workspace.created_by = self.owner
        self.workspace.save(update_fields=['created_by'])

        self.staff = User.objects.create_user(
            email='staff@korabilling.example',
            workspace=self.workspace,
            role=self.staff_role,
            password='StrongPassword123!',
            email_verified=True,
        )

    def _login(self, user):
        self.client.force_login(user)

    def test_public_seat_pricing_reflects_config(self):
        res = self.client.get('/api/v1/public/seat-pricing/')
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body['currency'], 'GHS')
        self.assertEqual(body['monthly_price_ghs'], '40.00')
        self.assertEqual(body['yearly_price_ghs'], '400.00')
        self.assertEqual(body['minimum_billable_seats'], 5)
        self.assertEqual(body['minimum_monthly_total_ghs'], '200.00')
        self.assertEqual(body['minimum_yearly_total_ghs'], '2000.00')
        self.assertEqual(body['trial_days'], 60)
        self.assertTrue(body['all_features_included'])
        self.assertFalse(body['free_plan_available'])
        self.assertTrue(body['billing_ready'])

    @override_settings(PAYSTACK_SECRET_KEY='')
    def test_missing_paystack_key_fails_closed(self):
        self._login(self.owner)
        res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/billing/trial/',
            data=json.dumps({'billing_interval': 'monthly'}),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 503)

    @override_settings(SEAT_PRICE_MONTHLY_GHS='')
    def test_missing_seat_price_fails_closed(self):
        self._login(self.owner)
        res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/billing/trial/',
            data=json.dumps({'billing_interval': 'monthly'}),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 503)

    def test_seat_count_includes_verified_members_excludes_unaccepted_invites(self):
        # Owner + Staff = 2 active seats
        User.objects.create_user(
            email='inactive@korabilling.example',
            workspace=self.workspace,
            role=self.staff_role,
            password='StrongPassword123!',
            email_verified=True,
            is_active=False,
        )
        WorkspaceInvite.objects.create(
            workspace=self.workspace,
            email='pending@korabilling.example',
            role=self.staff_role,
            token_hash='a' * 64,
            expires_at=timezone.now() + timedelta(days=7),
            invited_by=self.owner,
        )
        self._login(self.owner)
        res = self.client.get(f'/api/v1/workspaces/{self.workspace.slug}/billing/')
        self.assertEqual(res.status_code, 200)
        seats = res.json()['seats']
        self.assertEqual(seats['active_seat_count'], 2)
        self.assertEqual(seats['pending_invite_count'], 1)
        self.assertEqual(seats['minimum_billable_seats'], 5)
        self.assertEqual(seats['billable_seat_count'], 5)
        self.assertEqual(seats['estimated_next_total_ghs'], '200.00')

    def test_non_owner_visibility_toggle_and_write_refusal(self):
        # Default: read-only visible to non-Owner without card or payments
        self._login(self.staff)
        get_res = self.client.get(f'/api/v1/workspaces/{self.workspace.slug}/billing/')
        self.assertEqual(get_res.status_code, 200)
        self.assertFalse(get_res.json()['permissions']['can_manage_seat_plan'])
        self.assertIsNone(get_res.json()['card'])
        self.assertEqual(get_res.json()['payments'], [])

        # Staff cannot mutate billing
        patch_res = self.client.patch(
            f'/api/v1/workspaces/{self.workspace.slug}/billing/',
            data=json.dumps({'billing_interval': 'yearly'}),
            content_type='application/json',
        )
        self.assertEqual(patch_res.status_code, 403)

        # Owner hides billing tab from non-Owners
        self._login(self.owner)
        hide_res = self.client.patch(
            f'/api/v1/workspaces/{self.workspace.slug}/billing/',
            data=json.dumps({'hide_billing_from_non_owners': True}),
            content_type='application/json',
        )
        self.assertEqual(hide_res.status_code, 200)
        self.assertTrue(hide_res.json()['subscription']['hide_billing_from_non_owners'])

        self._login(self.staff)
        hidden_res = self.client.get(f'/api/v1/workspaces/{self.workspace.slug}/billing/')
        self.assertEqual(hidden_res.status_code, 403)

    @patch('mainapp.service.seat_billing_service.refund_paystack_transaction')
    @patch('mainapp.service.seat_billing_service.verify_paystack_transaction')
    @patch('mainapp.service.seat_billing_service.initialize_paystack_transaction')
    def test_60_day_card_trial_auto_refund_and_duplicate_email_refused(
        self, mock_init, mock_verify, mock_refund
    ):
        mock_init.return_value = {
            'authorization_url': 'https://checkout.paystack.com/trial-test',
            'access_code': 'acc_trial_1',
            'reference': 'seat_trial_ref_1',
        }
        mock_verify.return_value = {
            'id': 9001,
            'status': 'success',
            'amount': 100,
            'currency': 'GHS',
            'channel': 'card',
            'authorization': {
                'authorization_code': 'AUTH_test_card_1',
                'reusable': True,
                'brand': 'Visa',
                'last4': '4081',
                'exp_month': '12',
                'exp_year': '2030',
                'bank': 'TEST BANK',
            },
            'customer': {'customer_code': 'CUS_test_1'},
        }
        mock_refund.return_value = {'status': 'pending', 'id': 'ref_123'}

        self._login(self.owner)
        init_res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/billing/trial/',
            data=json.dumps({'billing_interval': 'monthly'}),
            content_type='application/json',
        )
        self.assertEqual(init_res.status_code, 201)
        reference = init_res.json()['reference']

        verify_res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/billing/verify/',
            data=json.dumps({'reference': reference}),
            content_type='application/json',
        )
        self.assertEqual(verify_res.status_code, 200)
        body = verify_res.json()
        self.assertTrue(body['verified'])
        self.assertEqual(body['subscription']['status'], WorkspaceSeatSubscription.STATUS_TRIALING)
        self.assertTrue(body['subscription']['auto_renew'])
        self.assertEqual(body['card']['last4'], '4081')
        self.assertEqual(body['card']['brand'], 'Visa')
        mock_refund.assert_called_once()

        sub = WorkspaceSeatSubscription.objects.get(workspace=self.workspace)
        self.assertEqual(sub.paystack_authorization_code, 'AUTH_test_card_1')
        self.assertTrue(TrialEmailRegistry.objects.filter(email=self.owner.email).exists())

        # Second trial on the exact same email in a DIFFERENT workspace is refused (409)
        ws2 = Workspace.objects.create(
            name='Second Workspace',
            slug='second-ws',
            business_type='general_services',
            business_type_label='General services',
        )
        owner_role_2, _ = ensure_workspace_default_roles(ws2)
        self.owner.workspace = ws2
        self.owner.role = owner_role_2
        self.owner.save(update_fields=['workspace', 'role'])
        self._login(self.owner)

        refused = self.client.post(
            f'/api/v1/workspaces/{ws2.slug}/billing/trial/',
            data=json.dumps({'billing_interval': 'monthly'}),
            content_type='application/json',
        )
        self.assertEqual(refused.status_code, 409)

    @patch('mainapp.service.seat_billing_service.charge_paystack_authorization')
    def test_day_60_charge_success_and_failure_no_retry(self, mock_charge):
        now = timezone.now()
        sub = WorkspaceSeatSubscription.objects.create(
            workspace=self.workspace,
            status=WorkspaceSeatSubscription.STATUS_TRIALING,
            billing_interval=WorkspaceSeatSubscription.INTERVAL_MONTHLY,
            payment_method=WorkspaceSeatSubscription.METHOD_CARD,
            auto_renew=True,
            trial_email=self.owner.email,
            trial_started_at=now - timedelta(days=60),
            trial_ends_at=now - timedelta(minutes=5),
            current_period_start=now - timedelta(days=60),
            current_period_end=now - timedelta(minutes=5),
            paystack_authorization_code='AUTH_day60',
            card_brand='Mastercard',
            card_last4='1234',
        )

        # Success charges minimum 5 seats * 40.00 = 200.00 GHS (even with 2 active seats)
        mock_charge.return_value = {'status': 'success', 'id': 7777}
        res_ok = process_due_seat_billing(workspace=self.workspace, as_of=now)
        self.assertEqual(res_ok['charged'], 1)
        sub.refresh_from_db()
        self.assertEqual(sub.status, WorkspaceSeatSubscription.STATUS_ACTIVE)
        self.assertEqual(sub.last_charge_status, WorkspaceSeatSubscription.CHARGE_STATUS_SUCCEEDED)
        self.assertEqual(sub.last_charge_amount_ghs, Decimal('200.00'))
        self.assertEqual(sub.last_billed_seat_count, 5)

        # Move to next renewal and simulate card failure -> unpaid, single attempt, no retry
        sub.current_period_end = now - timedelta(minutes=1)
        sub.save(update_fields=['current_period_end'])
        mock_charge.reset_mock()
        mock_charge.return_value = {
            'status': 'failed',
            'id': 7778,
            'gateway_response': 'Insufficient funds',
        }
        res_fail = process_due_seat_billing(workspace=self.workspace, as_of=now)
        self.assertEqual(res_fail['failed'], 1)
        self.assertEqual(mock_charge.call_count, 1)
        sub.refresh_from_db()
        self.assertEqual(sub.status, WorkspaceSeatSubscription.STATUS_UNPAID)
        self.assertEqual(sub.last_charge_status, WorkspaceSeatSubscription.CHARGE_STATUS_FAILED)
        self.assertEqual(sub.last_charge_error, 'Insufficient funds')

    @patch('mainapp.service.seat_billing_service.verify_paystack_transaction')
    @patch('mainapp.service.seat_billing_service.initialize_paystack_transaction')
    def test_mobile_money_prepay_extends_once_and_does_not_auto_renew(
        self, mock_init, mock_verify
    ):
        mock_init.return_value = {
            'authorization_url': 'https://checkout.paystack.com/momo-test',
            'access_code': 'acc_momo_1',
            'reference': 'seat_momo_ref_1',
        }
        mock_verify.return_value = {
            'id': 8888,
            'status': 'success',
            'amount': 20000,
            'currency': 'GHS',
            'channel': 'mobile_money',
            'authorization': {'bank': 'MTN', 'channel': 'mobile_money'},
        }

        self._login(self.owner)
        init_res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/billing/mobile-money-prepay/',
            data=json.dumps({'provider': 'mtn', 'billing_interval': 'monthly'}),
            content_type='application/json',
        )
        self.assertEqual(init_res.status_code, 201)
        ref = init_res.json()['reference']

        verify_res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/billing/verify/',
            data=json.dumps({'reference': ref}),
            content_type='application/json',
        )
        self.assertEqual(verify_res.status_code, 200)
        sub = WorkspaceSeatSubscription.objects.get(workspace=self.workspace)
        self.assertEqual(sub.status, WorkspaceSeatSubscription.STATUS_ACTIVE)
        self.assertEqual(sub.payment_method, WorkspaceSeatSubscription.METHOD_MOBILE_MONEY)
        self.assertEqual(sub.mobile_money_provider, WorkspaceSeatSubscription.MOMO_MTN)
        self.assertFalse(sub.auto_renew)
        self.assertIsNotNone(sub.current_period_end)

        # When the prepaid period ends, it transitions to unpaid and does not charge/renew
        future = sub.current_period_end + timedelta(minutes=5)
        with patch('mainapp.service.seat_billing_service.charge_paystack_authorization') as mock_charge:
            res_exp = process_due_seat_billing(workspace=self.workspace, as_of=future)
            self.assertEqual(res_exp['expired_to_unpaid'], 1)
            mock_charge.assert_not_called()

        sub.refresh_from_db()
        self.assertEqual(sub.status, WorkspaceSeatSubscription.STATUS_UNPAID)

    def test_paystack_webhook_rejects_bad_signature_and_handles_seat_failure(self):
        sub = WorkspaceSeatSubscription.objects.create(
            workspace=self.workspace,
            status=WorkspaceSeatSubscription.STATUS_ACTIVE,
            payment_method=WorkspaceSeatSubscription.METHOD_CARD,
            auto_renew=True,
        )
        payment = SeatBillingPayment.objects.create(
            workspace=self.workspace,
            subscription=sub,
            reference='seat_wh_fail_1',
            kind=SeatBillingPayment.KIND_CARD_PAYMENT,
            billing_interval=WorkspaceSeatSubscription.INTERVAL_MONTHLY,
            payment_channel='card',
            seat_count=5,
            unit_price_ghs=Decimal('40.00'),
            amount_ghs=Decimal('200.00'),
            status=SeatBillingPayment.STATUS_PENDING,
        )
        body = json.dumps(
            {
                'event': 'charge.failed',
                'data': {
                    'reference': payment.reference,
                    'gateway_response': 'Declined by bank',
                },
            }
        ).encode('utf-8')

        bad = self.client.post(
            '/api/v1/webhooks/paystack/',
            data=body,
            content_type='application/json',
            HTTP_X_PAYSTACK_SIGNATURE='deadbeef',
        )
        self.assertEqual(bad.status_code, 401)

        good_sig = _sign_paystack_body(body, 'sk_test_seat_billing')
        ok = self.client.post(
            '/api/v1/webhooks/paystack/',
            data=body,
            content_type='application/json',
            HTTP_X_PAYSTACK_SIGNATURE=good_sig,
        )
        self.assertEqual(ok.status_code, 200)
        sub.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(sub.status, WorkspaceSeatSubscription.STATUS_UNPAID)
        self.assertEqual(payment.status, SeatBillingPayment.STATUS_FAILED)
        self.assertEqual(payment.failure_reason, 'Declined by bank')
        self.assertTrue(
            AuditLog.objects.filter(
                workspace=self.workspace,
                object_type='seat_subscription',
                new_value='unpaid',
            ).exists()
        )

    @patch('mainapp.service.seat_billing_service.charge_paystack_authorization')
    def test_high_water_mark_blocks_deactivate_before_bill_gaming(self, mock_charge):
        from ..service.seat_billing_service import record_active_seat_high_water_mark

        # Add 5 more verified users -> total 7 active seats (above minimum 5)
        extra_users = []
        for idx in range(5):
            extra_users.append(
                User.objects.create_user(
                    email=f'member{idx}@korabilling.example',
                    workspace=self.workspace,
                    role=self.staff_role,
                    password='StrongPassword123!',
                    email_verified=True,
                )
            )
        peak = record_active_seat_high_water_mark(self.workspace)
        self.assertEqual(peak, 7)

        now = timezone.now()
        sub = WorkspaceSeatSubscription.objects.get(workspace=self.workspace)
        sub.status = WorkspaceSeatSubscription.STATUS_ACTIVE
        sub.billing_interval = WorkspaceSeatSubscription.INTERVAL_MONTHLY
        sub.payment_method = WorkspaceSeatSubscription.METHOD_CARD
        sub.auto_renew = True
        sub.current_period_end = now - timedelta(minutes=1)
        sub.paystack_authorization_code = 'AUTH_hwm'
        sub.save()

        # Owner deactivates 3 users right before billing (drops active to 4)
        for u in extra_users[:3]:
            u.is_active = False
            u.save(update_fields=['is_active'])

        # Renewal still bills the cycle peak of 7 seats (7 * 40.00 = 280.00 GHS)
        mock_charge.return_value = {'status': 'success', 'id': 9991}
        res = process_due_seat_billing(workspace=self.workspace, as_of=now)
        self.assertEqual(res['charged'], 1)
        sub.refresh_from_db()
        self.assertEqual(sub.last_billed_seat_count, 7)
        self.assertEqual(sub.last_charge_amount_ghs, Decimal('280.00'))
        # Peak resets to actual active count (4) for the next cycle
        self.assertEqual(sub.period_peak_active_seats, 4)

    def test_failed_optional_checkout_does_not_lock_active_workspace(self):
        from ..service.seat_billing_service import handle_seat_billing_paystack_webhook

        now = timezone.now()
        sub = WorkspaceSeatSubscription.objects.create(
            workspace=self.workspace,
            status=WorkspaceSeatSubscription.STATUS_ACTIVE,
            billing_interval=WorkspaceSeatSubscription.INTERVAL_MONTHLY,
            payment_method=WorkspaceSeatSubscription.METHOD_MOBILE_MONEY,
            auto_renew=False,
            current_period_start=now - timedelta(days=2),
            current_period_end=now + timedelta(days=28),
        )
        momo_payment = SeatBillingPayment.objects.create(
            workspace=self.workspace,
            subscription=sub,
            reference='seat_opt_momo_fail',
            kind=SeatBillingPayment.KIND_MOBILE_MONEY_PREPAY,
            billing_interval=WorkspaceSeatSubscription.INTERVAL_MONTHLY,
            payment_channel='mobile_money',
            seat_count=5,
            unit_price_ghs=Decimal('40.00'),
            amount_ghs=Decimal('200.00'),
            status=SeatBillingPayment.STATUS_PENDING,
        )
        res = handle_seat_billing_paystack_webhook(
            {
                'event': 'charge.failed',
                'data': {'reference': momo_payment.reference, 'gateway_response': 'Insufficient funds'},
            }
        )
        self.assertTrue(res['ok'])
        self.assertFalse(res['marked_unpaid'])
        sub.refresh_from_db()
        momo_payment.refresh_from_db()
        self.assertEqual(sub.status, WorkspaceSeatSubscription.STATUS_ACTIVE)
        self.assertEqual(momo_payment.status, SeatBillingPayment.STATUS_FAILED)

    def test_early_card_payment_preserves_trial_days_and_momo_card_update_keeps_autorenew_off(self):
        from ..service.seat_billing_service import apply_seat_billing_payment_success

        now = timezone.now()
        trial_end = now + timedelta(days=40)
        sub = WorkspaceSeatSubscription.objects.create(
            workspace=self.workspace,
            status=WorkspaceSeatSubscription.STATUS_TRIALING,
            billing_interval=WorkspaceSeatSubscription.INTERVAL_MONTHLY,
            payment_method=WorkspaceSeatSubscription.METHOD_CARD,
            auto_renew=True,
            trial_started_at=now - timedelta(days=20),
            trial_ends_at=trial_end,
            current_period_start=now - timedelta(days=20),
            current_period_end=trial_end,
        )
        card_pay = SeatBillingPayment.objects.create(
            workspace=self.workspace,
            subscription=sub,
            reference='seat_early_card_pay',
            kind=SeatBillingPayment.KIND_CARD_PAYMENT,
            billing_interval=WorkspaceSeatSubscription.INTERVAL_MONTHLY,
            payment_channel='card',
            seat_count=5,
            unit_price_ghs=Decimal('40.00'),
            amount_ghs=Decimal('200.00'),
            status=SeatBillingPayment.STATUS_PENDING,
        )
        apply_seat_billing_payment_success(
            reference=card_pay.reference,
            tx_data={
                'id': 501,
                'currency': 'GHS',
                'amount': 20000,
                'channel': 'card',
                'authorization': {'authorization_code': 'AUTH_early', 'reusable': True, 'last4': '1111'},
                'customer': {'customer_code': 'CUS_early'},
            },
        )
        sub.refresh_from_db()
        self.assertEqual(sub.status, WorkspaceSeatSubscription.STATUS_ACTIVE)
        self.assertGreater(sub.current_period_end, trial_end + timedelta(days=25))

        # Switch to active MoMo prepay, then update card -> auto_renew must remain False
        sub.payment_method = WorkspaceSeatSubscription.METHOD_MOBILE_MONEY
        sub.auto_renew = False
        sub.current_period_end = now + timedelta(days=20)
        sub.save()
        upd = SeatBillingPayment.objects.create(
            workspace=self.workspace,
            subscription=sub,
            reference='seat_momo_card_upd',
            kind=SeatBillingPayment.KIND_CARD_AUTH_UPDATE,
            billing_interval=WorkspaceSeatSubscription.INTERVAL_MONTHLY,
            payment_channel='card',
            seat_count=5,
            unit_price_ghs=Decimal('40.00'),
            amount_ghs=Decimal('1.00'),
            status=SeatBillingPayment.STATUS_PENDING,
        )
        with patch('mainapp.service.seat_billing_service.refund_paystack_transaction', return_value={'status': 'pending', 'id': 1}):
            apply_seat_billing_payment_success(
                reference=upd.reference,
                tx_data={
                    'id': 502,
                    'currency': 'GHS',
                    'amount': 100,
                    'channel': 'card',
                    'authorization': {'authorization_code': 'AUTH_newcard', 'reusable': True, 'last4': '2222'},
                    'customer': {'customer_code': 'CUS_early'},
                },
            )
        sub.refresh_from_db()
        self.assertEqual(sub.paystack_authorization_code, 'AUTH_newcard')
        self.assertEqual(sub.payment_method, WorkspaceSeatSubscription.METHOD_MOBILE_MONEY)
        self.assertFalse(sub.auto_renew)

    def test_selected_seat_count_floor_respects_active_seats(self):
        self._login(self.owner)
        # 2 active seats, 5 min -> allowed to set 8
        r_ok = self.client.patch(
            f'/api/v1/workspaces/{self.workspace.slug}/billing/',
            data=json.dumps({'selected_seat_count': 8}),
            content_type='application/json',
        )
        self.assertEqual(r_ok.status_code, 200)
        self.assertEqual(r_ok.json()['seats']['selected_seat_count'], 8)
        self.assertEqual(r_ok.json()['seats']['billable_seat_count'], 8)

        # Add 4 more verified users -> 6 active seats; setting 5 must fail (below active 6)
        for idx in range(4):
            User.objects.create_user(
                email=f'floor{idx}@korabilling.example',
                workspace=self.workspace,
                role=self.staff_role,
                password='StrongPassword123!',
                email_verified=True,
            )
        r_bad = self.client.patch(
            f'/api/v1/workspaces/{self.workspace.slug}/billing/',
            data=json.dumps({'selected_seat_count': 5}),
            content_type='application/json',
        )
        self.assertEqual(r_bad.status_code, 400)
        r_min = self.client.patch(
            f'/api/v1/workspaces/{self.workspace.slug}/billing/',
            data=json.dumps({'selected_seat_count': 6}),
            content_type='application/json',
        )
        self.assertEqual(r_min.status_code, 200)
        self.assertEqual(r_min.json()['seats']['selected_seat_count'], 6)

    @override_settings(SEAT_PENDING_SETUP_GRACE_HOURS=48)
    def test_pending_setup_grace_expiry_marks_setup_grace_expired(self):
        from ..service.seat_billing_service import is_workspace_unpaid, serialize_seat_billing_summary

        sub = WorkspaceSeatSubscription.objects.create(
            workspace=self.workspace,
            status=WorkspaceSeatSubscription.STATUS_PENDING_SETUP,
        )
        # Within 48h -> still writable
        self.assertFalse(is_workspace_unpaid(self.workspace))
        # Past 48h -> locks to unpaid with setup_grace_expired reason
        WorkspaceSeatSubscription.objects.filter(pk=sub.pk).update(
            created_at=timezone.now() - timedelta(hours=49)
        )
        self.assertTrue(is_workspace_unpaid(self.workspace))
        summary = serialize_seat_billing_summary(self.workspace, is_owner=True)
        self.assertEqual(summary['status'], WorkspaceSeatSubscription.STATUS_UNPAID)
        self.assertEqual(summary['unpaid_reason'], 'setup_grace_expired')
        self.assertTrue(
            AuditLog.objects.filter(
                workspace=self.workspace,
                object_type='seat_subscription',
                previous_value='pending_setup',
                new_value='unpaid',
            ).exists()
        )

