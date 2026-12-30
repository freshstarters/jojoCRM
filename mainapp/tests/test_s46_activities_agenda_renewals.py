"""S4.6 — Activities & Tasks View: backend tests."""
import json
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import Client, TestCase, override_settings
from django.utils import timezone

from mainapp.models import (
    Activity,
    AuditLog,
    Contract,
    LineItem,
    Policy,
    User,
    Workspace,
)
from mainapp.tests.helpers import CLEAR_GH_PAYLOAD, make_mock_urlopen


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    DEFAULT_FROM_EMAIL='noreply@jojocrm.example',
    EMAIL_HOST_USER='noreply@jojocrm.example',
    IPINFO_TOKEN='test-token',
    GEO_LOOKUP_IP='',
    TRUSTED_PROXY_IPS=[],
    BYPASS_GEO_CHECK=False,
    PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'],
)
class S46ActivitiesTests(TestCase):
    # ------------------------------------------------------------------ setup

    def _signup_workspace(self, *, slug, workspace_name, email,
                          business_type='wholesale_distribution'):
        client = Client()
        with patch(
            'mainapp.integrations.geolocation.urllib.request.urlopen',
            return_value=make_mock_urlopen(
                json.dumps(CLEAR_GH_PAYLOAD).encode('utf-8')
            ),
        ):
            resp = client.post(
                '/api/v1/signup/',
                data=json.dumps({
                    'workspace_name': workspace_name,
                    'privacy_terms_accepted': True,
                    'slug': slug,
                    'business_type': business_type,
                    'email': email,
                    'password': 'StrongPassword123!',
                }),
                content_type='application/json',
                REMOTE_ADDR='154.160.1.1',
            )
        self.assertEqual(resp.status_code, 201, resp.content)
        ws = Workspace.objects.get(slug=slug)
        user = User.objects.get(email=email)
        user.email_verified = True
        user.save(update_fields=['email_verified'])
        client.post(
            '/api/v1/login/',
            data=json.dumps({'email': email, 'password': 'StrongPassword123!'}),
            content_type='application/json',
        )
        return client, ws, user

    def _create(self, client, slug, object_key, payload):
        """POST a record. Returns (status_code, record_dict)."""
        resp = client.post(
            f'/api/v1/workspaces/{slug}/records/{object_key}/',
            data=json.dumps(payload),
            content_type='application/json',
        )
        data = resp.json()
        record = data.get('record', data)
        return resp.status_code, record

    def _list(self, client, slug, object_key, params=''):
        return client.get(f'/api/v1/workspaces/{slug}/records/{object_key}/{params}')

    def _post_action(self, client, slug, path, payload=None):
        """POST to an action endpoint. Returns (status_code, json_data)."""
        resp = client.post(
            f'/api/v1/workspaces/{slug}/{path}',
            data=json.dumps(payload or {}),
            content_type='application/json',
        )
        return resp.status_code, resp.json()

    # -------------------------------------------------------- Model constants

    def test_contract_has_renewed_status(self):
        self.assertIn('Renewed', Contract.DEFAULT_STATUSES)
        self.assertEqual(Contract.STATUS_RENEWED, 'Renewed')

    def test_policy_has_renewed_status(self):
        self.assertIn('Renewed', Policy.DEFAULT_STATUSES)
        self.assertEqual(Policy.STATUS_RENEWED, 'Renewed')

    # -------------------------------------------------- Activity listing

    def test_activity_listing_is_completed_filter(self):
        """is_completed=false returns only open tasks; is_completed=true returns completed."""
        client, ws, user = self._signup_workspace(
            slug='act-filter', workspace_name='Act Filter', email='a@test.com'
        )
        status, acc = self._create(client, 'act-filter', 'account', {'name': 'Acme'})
        self.assertEqual(status, 201)

        _, t1 = self._create(client, 'act-filter', 'activity', {
            'activity_type': 'task', 'summary': 'Open task',
            'target_object_type': 'account', 'target_object_id': acc['id'],
        })
        _, t2 = self._create(client, 'act-filter', 'activity', {
            'activity_type': 'task', 'summary': 'Done task',
            'target_object_type': 'account', 'target_object_id': acc['id'],
            'is_completed': True,
        })

        resp_open = self._list(client, 'act-filter', 'activity', '?is_completed=false')
        self.assertEqual(resp_open.status_code, 200)
        ids_open = [r['id'] for r in resp_open.json()['results']]
        self.assertIn(t1['id'], ids_open)
        self.assertNotIn(t2['id'], ids_open)

        resp_done = self._list(client, 'act-filter', 'activity', '?is_completed=true')
        self.assertEqual(resp_done.status_code, 200)
        ids_done = [r['id'] for r in resp_done.json()['results']]
        self.assertIn(t2['id'], ids_done)
        self.assertNotIn(t1['id'], ids_done)

    def test_activity_listing_no_filter_returns_all(self):
        client, ws, user = self._signup_workspace(
            slug='act-all', workspace_name='Act All', email='b@test.com'
        )
        _, acc = self._create(client, 'act-all', 'account', {'name': 'Corp'})
        for i in range(3):
            self._create(client, 'act-all', 'activity', {
                'activity_type': 'task', 'summary': f'Task {i}',
                'target_object_type': 'account', 'target_object_id': acc['id'],
            })

        resp = self._list(client, 'act-all', 'activity')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['total_count'], 3)

    def test_target_pane_id_in_serialized_activity(self):
        """Serialized activities include target_pane_id mapped from target_object_type."""
        client, ws, user = self._signup_workspace(
            slug='act-pane', workspace_name='Act Pane', email='c@test.com'
        )
        _, acc = self._create(client, 'act-pane', 'account', {'name': 'Corp'})
        self._create(client, 'act-pane', 'activity', {
            'activity_type': 'note', 'summary': 'Note',
            'target_object_type': 'account', 'target_object_id': acc['id'],
        })

        resp = self._list(client, 'act-pane', 'activity')
        self.assertEqual(resp.status_code, 200)
        results = resp.json()['results']
        self.assertTrue(len(results) > 0)
        self.assertIn('target_pane_id', results[0])
        self.assertEqual(results[0]['target_pane_id'], 'accounts')

    # ------------------------------------------------- Activity summary

    def test_activity_list_summary_has_expected_keys(self):
        """Activity list response summary includes open_task_count and by_type."""
        client, ws, user = self._signup_workspace(
            slug='act-sum', workspace_name='Act Sum', email='sum@test.com'
        )
        _, acc = self._create(client, 'act-sum', 'account', {'name': 'Corp'})
        self._create(client, 'act-sum', 'activity', {
            'activity_type': 'task', 'summary': 'T1',
            'target_object_type': 'account', 'target_object_id': acc['id'],
        })
        self._create(client, 'act-sum', 'activity', {
            'activity_type': 'note', 'summary': 'N1',
            'target_object_type': 'account', 'target_object_id': acc['id'],
        })

        resp = self._list(client, 'act-sum', 'activity')
        self.assertEqual(resp.status_code, 200)
        summary = resp.json()['summary']
        self.assertIn('total_count', summary)
        self.assertIn('open_task_count', summary)
        self.assertIn('by_type', summary)
        self.assertEqual(summary['by_type'].get('task', 0), 1)
        self.assertEqual(summary['by_type'].get('note', 0), 1)

    # ------------------------------------------------- Dashboard

    def test_task_summary_has_can_create_and_creatable_target_types(self):
        """Dashboard bundle task_summary includes can_create and creatable_target_types."""
        client, ws, user = self._signup_workspace(
            slug='dash-create', workspace_name='Dash Create', email='d@test.com'
        )
        resp = client.get('/api/v1/workspaces/dash-create/dashboard/')
        self.assertEqual(resp.status_code, 200)
        ts = resp.json().get('task_summary', {})
        self.assertIn('can_create', ts)
        self.assertIn('creatable_target_types', ts)
        self.assertIsInstance(ts['creatable_target_types'], list)
        self.assertTrue(ts['can_create'])

    # ------------------------------------------ Appointment date filter

    def test_appointment_scheduled_from_filter(self):
        """Appointments can be filtered by scheduled_from date."""
        client, ws, user = self._signup_workspace(
            slug='appt-df', workspace_name='Appt Date', email='e@test.com',
            business_type='healthcare_wellness',
        )
        status, con = self._create(client, 'appt-df', 'contact', {
            'name': 'Patient A', 'email': 'p@a.com',
        })
        self.assertEqual(status, 201)

        past_dt = (timezone.now() - timedelta(days=5)).isoformat()
        _, a1 = self._create(client, 'appt-df', 'appointment', {
            'title': 'Old appt', 'scheduled_at': past_dt, 'contact_id': con['id'],
        })

        future_dt = (timezone.now() + timedelta(days=5)).isoformat()
        _, a2 = self._create(client, 'appt-df', 'appointment', {
            'title': 'Future appt', 'scheduled_at': future_dt, 'contact_id': con['id'],
        })

        from_dt = timezone.now().isoformat()
        resp = self._list(client, 'appt-df', 'appointment', f'?scheduled_from={from_dt}')
        self.assertEqual(resp.status_code, 200)
        ids = [r['id'] for r in resp.json()['results']]
        self.assertIn(a2['id'], ids)
        self.assertNotIn(a1['id'], ids)

    def test_visit_date_from_filter(self):
        """Visits can be filtered by date_from."""
        client, ws, user = self._signup_workspace(
            slug='visit-df', workspace_name='Visit Date', email='f@test.com',
            business_type='healthcare_wellness',
        )
        status, con = self._create(client, 'visit-df', 'contact', {
            'name': 'Patient B', 'email': 'pb@a.com',
        })
        self.assertEqual(status, 201)

        old_date = (date.today() - timedelta(days=10)).isoformat()
        _, v1 = self._create(client, 'visit-df', 'visit', {
            'reason': 'Check-up', 'date': old_date, 'contact_id': con['id'],
        })

        recent_date = date.today().isoformat()
        _, v2 = self._create(client, 'visit-df', 'visit', {
            'reason': 'Follow-up', 'date': recent_date, 'contact_id': con['id'],
        })

        from_date = (date.today() - timedelta(days=1)).isoformat()
        resp = self._list(client, 'visit-df', 'visit', f'?date_from={from_date}')
        self.assertEqual(resp.status_code, 200)
        ids = [r['id'] for r in resp.json()['results']]
        self.assertIn(v2['id'], ids)
        self.assertNotIn(v1['id'], ids)

    # ------------------------------------------ Contract renewal

    def _make_contract_workspace(self, slug, email):
        client, ws, user = self._signup_workspace(
            slug=slug, workspace_name=f'WS {slug}', email=email
        )
        _, acc = self._create(client, slug, 'account', {'name': 'Corp'})
        _, con = self._create(client, slug, 'contact', {
            'name': 'J Doe', 'email': f'j@{slug}.com', 'account_id': acc['id'],
        })
        status, ctr = self._create(client, slug, 'contract', {
            'title': 'Main Contract',
            'account_id': acc['id'], 'contact_id': con['id'],
            'start_date': '2025-01-01', 'end_date': '2025-12-31',
            'value': '10000.00',
        })
        self.assertEqual(status, 201, ctr)
        return client, ws, user, ctr['id']

    def test_renew_contract_marks_prior_renewed_and_creates_successor(self):
        client, ws, user, ctr_id = self._make_contract_workspace('ctr-renew', 'ctr@t.com')
        status, data = self._post_action(
            client, 'ctr-renew', f'records/contract/{ctr_id}/renew/', {}
        )
        self.assertEqual(status, 201, data)
        record = data.get('record', data)
        self.assertEqual(record.get('status'), 'Draft')

        prior = Contract.objects.get(id=ctr_id)
        self.assertEqual(prior.status, 'Renewed')

        successor_id = record['id']
        self.assertTrue(
            Activity.objects.filter(target_object_type='contract', target_object_id=ctr_id).exists()
        )
        self.assertTrue(
            Activity.objects.filter(target_object_type='contract', target_object_id=successor_id).exists()
        )

    def test_renew_contract_copies_line_items(self):
        client, ws, user, ctr_id = self._make_contract_workspace('ctr-li', 'li@t.com')
        contract = Contract.objects.get(id=ctr_id)
        LineItem.objects.create(
            workspace=contract.workspace, owner=user, created_by=user,
            visibility=contract.visibility, contract=contract,
            product_name='Service A', quantity=Decimal('1.00'),
            unit_price=Decimal('500.00'), line_total=Decimal('500.00'), position=1,
        )

        status, data = self._post_action(
            client, 'ctr-li', f'records/contract/{ctr_id}/renew/', {}
        )
        self.assertEqual(status, 201, data)
        successor_id = data.get('record', data)['id']
        self.assertEqual(LineItem.objects.filter(contract_id=successor_id).count(), 1)
        self.assertEqual(LineItem.objects.get(contract_id=successor_id).product_name, 'Service A')

    def test_renew_contract_already_renewed_returns_400(self):
        client, ws, user, ctr_id = self._make_contract_workspace('ctr-dup', 'dup@t.com')
        s1, _ = self._post_action(client, 'ctr-dup', f'records/contract/{ctr_id}/renew/', {})
        self.assertEqual(s1, 201)
        s2, err = self._post_action(client, 'ctr-dup', f'records/contract/{ctr_id}/renew/', {})
        self.assertEqual(s2, 400)
        self.assertIn('already been renewed', err.get('error', ''))

    def test_renew_contract_advances_dates(self):
        client, ws, user, ctr_id = self._make_contract_workspace('ctr-dates', 'dates@t.com')
        status, data = self._post_action(
            client, 'ctr-dates', f'records/contract/{ctr_id}/renew/', {}
        )
        self.assertEqual(status, 201, data)
        record = data.get('record', data)
        self.assertEqual(record.get('start_date'), '2026-01-01')
        self.assertEqual(record.get('end_date'), '2026-12-31')

    # ------------------------------------------ Policy renewal

    def _make_policy_workspace(self, slug, email):
        client, ws, user = self._signup_workspace(
            slug=slug, workspace_name=f'WS {slug}', email=email,
            business_type='financial_services',
        )
        _, acc = self._create(client, slug, 'account', {'name': 'Policy Corp'})
        _, con = self._create(client, slug, 'contact', {
            'name': 'P Holder', 'email': f'ph@{slug}.com', 'account_id': acc['id'],
        })
        status, pol = self._create(client, slug, 'policy', {
            'product_name': 'Life Cover',
            'account_id': acc['id'], 'contact_id': con['id'],
            'effective_date': '2025-01-01', 'expiry_date': '2025-12-31',
            'renewal_date': '2026-01-01', 'premium': '1200.00',
        })
        self.assertEqual(status, 201, pol)
        return client, ws, user, pol['id']

    def test_renew_policy_marks_prior_renewed_and_creates_active_successor(self):
        client, ws, user, pol_id = self._make_policy_workspace('pol-renew', 'pol@t.com')
        status, data = self._post_action(
            client, 'pol-renew', f'records/policy/{pol_id}/renew/', {}
        )
        self.assertEqual(status, 201, data)
        record = data.get('record', data)
        self.assertEqual(record.get('status'), 'Active')

        prior = Policy.objects.get(id=pol_id)
        self.assertEqual(prior.status, 'Renewed')

        successor_id = record['id']
        self.assertTrue(
            Activity.objects.filter(target_object_type='policy', target_object_id=pol_id).exists()
        )
        self.assertTrue(
            Activity.objects.filter(target_object_type='policy', target_object_id=successor_id).exists()
        )

    def test_renew_policy_carries_forward_premium(self):
        client, ws, user, pol_id = self._make_policy_workspace('pol-prem', 'prem@t.com')
        status, data = self._post_action(
            client, 'pol-prem', f'records/policy/{pol_id}/renew/', {}
        )
        self.assertEqual(status, 201)
        successor = Policy.objects.get(id=data.get('record', data)['id'])
        self.assertEqual(successor.premium, Decimal('1200.00'))

    def test_renew_policy_already_renewed_returns_400(self):
        client, ws, user, pol_id = self._make_policy_workspace('pol-dup', 'pdup@t.com')
        s1, _ = self._post_action(client, 'pol-dup', f'records/policy/{pol_id}/renew/', {})
        self.assertEqual(s1, 201)
        s2, err = self._post_action(client, 'pol-dup', f'records/policy/{pol_id}/renew/', {})
        self.assertEqual(s2, 400)
        self.assertIn('already been renewed', err.get('error', ''))
