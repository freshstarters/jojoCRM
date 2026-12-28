import json
from datetime import date, timedelta
from decimal import Decimal

from django.test import TestCase

from ..models import (
    Account,
    Booking,
    Contact,
    Enrollment,
    Membership,
    Program,
    User,
    Workspace,
)
from ..service.catalog_service import initialize_workspace_catalog
from ..service.demo_seed_service import DemoSeedContext
from ..service.duplicate_service import merge_crm_records
from ..service.pack_objects_seed_service import seed_pack_objects_batch1
from ..service.role_service import ensure_workspace_default_roles


def _make_ws(business_type='education', slug='edu-s77-b2'):
    ws = Workspace.objects.create(
        name=f'Test {slug}',
        slug=slug,
        business_type=business_type,
        contact_label='Student or Guardian' if business_type == 'education' else 'Contact',
    )
    owner_role, staff_role = ensure_workspace_default_roles(ws)
    initialize_workspace_catalog(ws, business_type)
    owner = User.objects.create_user(
        email=f'owner@{slug}.gh',
        password='Password123!',
        workspace=ws,
        role=owner_role,
        email_verified=True,
    )
    staff = User.objects.create_user(
        email=f'staff@{slug}.gh',
        password='Password123!',
        workspace=ws,
        role=staff_role,
        email_verified=True,
    )
    return ws, owner, staff, owner_role, staff_role


class S77Batch2EduHospitalityTests(TestCase):
    def _post_json(self, path, data):
        return self.client.post(path, data=json.dumps(data), content_type='application/json')

    def _patch_json(self, path, data):
        return self.client.patch(path, data=json.dumps(data), content_type='application/json')

    def test_education_programs_enrollments_memberships(self):
        ws, owner, _, _, _ = _make_ws('education', 'edu-b2')
        self.client.force_login(owner)
        acc = Account.objects.create(workspace=ws, owner=owner, created_by=owner, name='Accra Academy')
        con = Contact.objects.create(workspace=ws, owner=owner, created_by=owner, name='Ama Mensah', account=acc)

        # Create Program with duplicate code allowed
        p1 = self._post_json(
            f'/api/v1/workspaces/{ws.slug}/records/program/',
            {'name': 'Data Science Cohort 1', 'code': 'DS-101', 'capacity': 1, 'fee': '2500.00', 'status': 'Active'},
        )
        self.assertEqual(p1.status_code, 201, p1.content)
        p1_id = p1.json()['record']['id']

        p2 = self._post_json(
            f'/api/v1/workspaces/{ws.slug}/records/program/',
            {'name': 'Data Science Cohort 2', 'code': 'DS-101', 'status': 'Completed'},
        )
        self.assertEqual(p2.status_code, 201, p2.content)
        p2_id = p2.json()['record']['id']

        # Pending enrollment does NOT count toward active capacity
        e_pending = self._post_json(
            f'/api/v1/workspaces/{ws.slug}/records/enrollment/',
            {'contact_id': con.id, 'program_id': p1_id, 'status': 'Pending'},
        )
        self.assertEqual(e_pending.status_code, 201, e_pending.content)
        self.assertIsNotNone(e_pending.json()['record']['start_date'])
        prg_check = self.client.get(f'/api/v1/workspaces/{ws.slug}/records/program/{p1_id}/').json()['record']
        self.assertEqual(prg_check['active_enrolled_count'], 0)
        self.assertFalse(prg_check['is_at_capacity'])

        # Active enrollment reaches capacity (soft warning only; second active enrollment still allowed)
        e_act1 = self._post_json(
            f'/api/v1/workspaces/{ws.slug}/records/enrollment/',
            {'contact_id': con.id, 'program_id': p1_id, 'status': 'Active'},
        )
        self.assertEqual(e_act1.status_code, 201, e_act1.content)
        e_act2 = self._post_json(
            f'/api/v1/workspaces/{ws.slug}/records/enrollment/',
            {'contact_id': con.id, 'program_id': p1_id, 'status': 'Active'},
        )
        self.assertEqual(e_act2.status_code, 201, e_act2.content)
        prg_check2 = self.client.get(f'/api/v1/workspaces/{ws.slug}/records/program/{p1_id}/').json()['record']
        self.assertEqual(prg_check2['active_enrolled_count'], 2)
        self.assertTrue(prg_check2['is_at_capacity'])

        # Enrolling into Completed program allowed
        e_hist = self._post_json(
            f'/api/v1/workspaces/{ws.slug}/records/enrollment/',
            {'contact_id': con.id, 'program_id': p2_id, 'status': 'Completed'},
        )
        self.assertEqual(e_hist.status_code, 201, e_hist.content)

        # Delete guards: Program & Contact return 409
        self.assertEqual(self.client.delete(f'/api/v1/workspaces/{ws.slug}/records/program/{p1_id}/').status_code, 409)
        self.assertEqual(self.client.delete(f'/api/v1/workspaces/{ws.slug}/records/contact/{con.id}/').status_code, 409)

        # Membership auto-links Contact.account + Renew modal API + lineage
        m_res = self._post_json(
            f'/api/v1/workspaces/{ws.slug}/records/membership/',
            {
                'plan_name': 'Annual Student Pass',
                'contact_id': con.id,
                'start_date': '2026-01-01',
                'end_date': '2026-12-31',
                'fee': '800.00',
            },
        )
        self.assertEqual(m_res.status_code, 201, m_res.content)
        mem = m_res.json()['record']
        self.assertEqual(mem['account_id'], acc.id)

        renew_res = self._post_json(
            f'/api/v1/workspaces/{ws.slug}/records/membership/{mem["id"]}/renew/',
            {'plan_name': 'Annual Student Pass 2027', 'fee': '900.00'},
        )
        self.assertEqual(renew_res.status_code, 201, renew_res.content)
        succ = renew_res.json()['record']
        self.assertEqual(succ['renewed_from_id'], mem['id'])
        self.assertEqual(succ['status'], 'Active')
        self.assertEqual(Membership.objects.get(id=mem['id']).status, Membership.STATUS_RENEWED)

        # Cannot renew already Renewed membership -> 400
        self.assertEqual(
            self._post_json(f'/api/v1/workspaces/{ws.slug}/records/membership/{mem["id"]}/renew/', {}).status_code,
            400,
        )

        # Cannot renew Cancelled membership -> 400
        self._patch_json(f'/api/v1/workspaces/{ws.slug}/records/membership/{succ["id"]}/', {'status': 'Cancelled'})
        self.assertEqual(
            self._post_json(f'/api/v1/workspaces/{ws.slug}/records/membership/{succ["id"]}/renew/', {}).status_code,
            400,
        )

        # Search & CSV export
        s_res = self.client.get(f'/api/v1/workspaces/{ws.slug}/search/?q=Data%20Science')
        self.assertEqual(s_res.status_code, 200)
        self.assertIn('program', {r['object_type'] for r in s_res.json().get('results', [])})
        csv_res = self.client.get(f'/api/v1/workspaces/{ws.slug}/records/program/export/')
        self.assertEqual(csv_res.status_code, 200)
        self.assertIn('Data Science Cohort 1', csv_res.content.decode('utf-8'))

        # Contact duplicate merge reparents Enrollment & Membership
        con2 = Contact.objects.create(workspace=ws, owner=owner, created_by=owner, name='Ama Mensah Primary', account=acc)
        merge_crm_records(ws, owner, 'contact', con2, [con], match_reasons=['exact_name'], mode='manual')
        self.assertEqual(Enrollment.objects.filter(contact=con2).count(), 4)
        self.assertEqual(Membership.objects.filter(contact=con2).count(), 2)

    def test_hospitality_bookings_overlap_agenda_and_seed(self):
        ws, owner, staff, owner_role, staff_role = _make_ws('hospitality_tourism', 'hosp-b2')
        self.client.force_login(owner)
        con = Contact.objects.create(workspace=ws, owner=owner, created_by=owner, name='Kofi Guest')

        # Overlapping bookings on the same resource allowed
        b1 = self._post_json(
            f'/api/v1/workspaces/{ws.slug}/records/booking/',
            {
                'title': 'Suite Stay A',
                'contact_id': con.id,
                'resource_name': 'Ocean Suite 1',
                'start_date': '2026-12-10',
                'end_date': '2026-12-14',
                'amount': '4000.00',
            },
        )
        self.assertEqual(b1.status_code, 201, b1.content)
        b2 = self._post_json(
            f'/api/v1/workspaces/{ws.slug}/records/booking/',
            {
                'title': 'Suite Stay B',
                'contact_id': con.id,
                'resource_name': 'Ocean Suite 1',
                'start_date': '2026-12-12',
                'end_date': '2026-12-15',
            },
        )
        self.assertEqual(b2.status_code, 201, b2.content)

        # Agenda overlap query picks up multi-day booking spanning 2026-12-13
        ag = self.client.get(
            f'/api/v1/workspaces/{ws.slug}/records/booking/?date_from=2026-12-13&date_to=2026-12-13'
        )
        self.assertEqual(ag.status_code, 200)
        self.assertEqual(len(ag.json()['results']), 2)

        # end_date < start_date rejected with 400
        bad = self._post_json(
            f'/api/v1/workspaces/{ws.slug}/records/booking/',
            {
                'title': 'Bad Dates',
                'contact_id': con.id,
                'start_date': '2026-12-15',
                'end_date': '2026-12-10',
            },
        )
        self.assertEqual(bad.status_code, 400)

        # Contact delete guard -> 409
        self.assertEqual(self.client.delete(f'/api/v1/workspaces/{ws.slug}/records/contact/{con.id}/').status_code, 409)

        # Idempotent seed
        ctx = DemoSeedContext(
            workspace=ws,
            business_type=None,
            owner=owner,
            staff=staff,
            coordinator=None,
            owner_role=owner_role,
            staff_role=staff_role,
            custom_role=None,
            enabled_tables={'booking', 'membership'},
            accounts=[],
            contacts=[con],
            leads=[],
            deals=[],
            jobs=[],
            appointments=[],
            visits=[],
            tickets=[],
            reset=False,
        )
        first = seed_pack_objects_batch1(ctx)
        self.assertGreater(first['bookings'], 0)
        self.assertGreater(first['memberships'], 0)
        second = seed_pack_objects_batch1(ctx)
        self.assertEqual(second['bookings'], 0)
        self.assertEqual(second['memberships'], 0)
