import json

from django.test import Client, TestCase

from mainapp.models import (
    Account,
    AuditLog,
    Contact,
    Ticket,
    TicketStatus,
    User,
    Workspace,
    WorkspaceTable,
)
from mainapp.service.catalog_service import initialize_workspace_catalog
from mainapp.service.role_service import clone_role_from_source, ensure_workspace_default_roles


class S41TicketTests(TestCase):
    def _create_workspace_and_users(
        self,
        *,
        slug: str = 'accra-clinic',
        name: str = 'Accra Wellness Clinic',
        business_type: str = 'healthcare_wellness',
    ):
        ws = Workspace.objects.create(
            name=name,
            slug=slug,
            business_type=business_type,
        )
        bt = initialize_workspace_catalog(ws, business_type)
        ws.business_type_label = bt.label
        ws.contact_label = bt.default_contact_label
        ws.save(update_fields=['business_type_label', 'contact_label'])

        owner_role, staff_role = ensure_workspace_default_roles(ws)
        owner = User.objects.create_user(
            email=f'owner@{slug}.example',
            password='StrongPassword123!',
            workspace=ws,
            role=owner_role,
            email_verified=True,
        )
        staff = User.objects.create_user(
            email=f'staff@{slug}.example',
            password='StrongPassword123!',
            workspace=ws,
            role=staff_role,
            email_verified=True,
        )
        return ws, owner, staff, owner_role, staff_role

    def _login_client(self, user: User) -> Client:
        client = Client()
        resp = client.post(
            '/api/v1/login/',
            data=json.dumps({'email': user.email, 'password': 'StrongPassword123!'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        return client

    def test_healthcare_ticket_defaults_and_status_progression(self):
        ws, owner, _staff, _or, _sr = self._create_workspace_and_users(
            slug='korle-clinic',
            name='Korle Wellness Center',
            business_type='healthcare_wellness',
        )
        self.assertEqual(ws.contact_label, 'Patient')
        client = self._login_client(owner)

        # Default statuses seeded in order
        status_resp = client.get(f'/api/v1/workspaces/{ws.slug}/ticket-statuses/')
        self.assertEqual(status_resp.status_code, 200, status_resp.content)
        status_data = status_resp.json()
        self.assertEqual(
            [s['name'] for s in status_data['statuses']],
            ['New', 'Open', 'Pending', 'Resolved', 'Closed'],
        )
        self.assertEqual(
            [s['is_closed'] for s in status_data['statuses']],
            [False, False, False, True, True],
        )

        # crm/options constants include dynamic ticket_statuses
        opts_resp = client.get(f'/api/v1/workspaces/{ws.slug}/crm/options/')
        self.assertEqual(opts_resp.status_code, 200)
        opts_statuses = opts_resp.json()['constants']['ticket_statuses']
        self.assertEqual(
            [s['name'] for s in opts_statuses],
            ['New', 'Open', 'Pending', 'Resolved', 'Closed'],
        )

        account = Account.objects.create(
            workspace=ws,
            owner=owner,
            created_by=owner,
            name='Tema Medical HMO',
        )
        patient = Contact.objects.create(
            workspace=ws,
            owner=owner,
            created_by=owner,
            account=account,
            name='Abena Mensah',
            phone='+233201112233',
        )

        # New ticket without explicit status starts at New
        create_resp = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/ticket/',
            data=json.dumps({
                'title': 'Lab result follow-up callback',
                'priority': 'High',
                'account_id': account.id,
                'contact_id': patient.id,
                'description': 'Patient requested callback on blood panel timing.',
            }),
            content_type='application/json',
        )
        self.assertEqual(create_resp.status_code, 201, create_resp.content)
        ticket = create_resp.json()['record']
        self.assertEqual(ticket['status'], 'New')
        self.assertFalse(ticket['status_is_closed'])
        self.assertIsNotNone(ticket['ticket_status_id'])
        ticket_id = ticket['id']

        # Move ticket through all default statuses
        for next_status, expect_closed in (
            ('Open', False),
            ('Pending', False),
            ('Resolved', True),
            ('Closed', True),
        ):
            patch_resp = client.patch(
                f'/api/v1/workspaces/{ws.slug}/records/ticket/{ticket_id}/',
                data=json.dumps({'status': next_status}),
                content_type='application/json',
            )
            self.assertEqual(patch_resp.status_code, 200, patch_resp.content)
            updated = patch_resp.json()['record']
            self.assertEqual(updated['status'], next_status)
            self.assertEqual(updated['status_is_closed'], expect_closed)

        # List summary & dashboard counts reflect closed status
        list_resp = client.get(f'/api/v1/workspaces/{ws.slug}/records/ticket/')
        self.assertEqual(list_resp.status_code, 200)
        summary = list_resp.json()['summary']
        self.assertEqual(summary['open_count'], 0)
        self.assertEqual(summary['resolved_count'], 1)

        # Patient inspector includes linked ticket
        patient_resp = client.get(f'/api/v1/workspaces/{ws.slug}/records/contact/{patient.id}/')
        self.assertEqual(patient_resp.status_code, 200)
        linked_tickets = patient_resp.json()['record']['linked_records']['tickets']
        self.assertEqual(len(linked_tickets), 1)
        self.assertEqual(linked_tickets[0]['status'], 'Closed')

    def test_ticket_status_crud_rename_sync_reorder_and_removal_guard(self):
        ws, owner, _staff, _or, _sr = self._create_workspace_and_users(
            slug='osu-clinic',
            name='Osu Wellness',
            business_type='healthcare_wellness',
        )
        client = self._login_client(owner)

        # Create ticket on Pending and one on New
        t1 = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/ticket/',
            data=json.dumps({'title': 'Pending prescription refill'}),
            content_type='application/json',
        ).json()['record']
        client.patch(
            f'/api/v1/workspaces/{ws.slug}/records/ticket/{t1["id"]}/',
            data=json.dumps({'status': 'Pending'}),
            content_type='application/json',
        )
        t2 = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/ticket/',
            data=json.dumps({'title': 'New intake question'}),
            content_type='application/json',
        ).json()['record']

        # Add a custom status
        add_resp = client.post(
            f'/api/v1/workspaces/{ws.slug}/ticket-statuses/',
            data=json.dumps({
                'name': 'Triage',
                'tone': 'indigo',
                'is_closed': False,
            }),
            content_type='application/json',
        )
        self.assertEqual(add_resp.status_code, 201, add_resp.content)
        statuses = add_resp.json()['statuses']
        self.assertEqual(statuses[-1]['name'], 'Triage')

        # Rename Pending -> Waiting on Patient; existing ticket syncs & logs audit
        pending_status = next(s for s in statuses if s['name'] == 'Pending')
        open_status = next(s for s in statuses if s['name'] == 'Open')
        rename_resp = client.patch(
            f'/api/v1/workspaces/{ws.slug}/ticket-statuses/{pending_status["id"]}/',
            data=json.dumps({'name': 'Waiting on Patient', 'tone': 'orange'}),
            content_type='application/json',
        )
        self.assertEqual(rename_resp.status_code, 200, rename_resp.content)
        self.assertEqual(rename_resp.json()['synced_tickets'], 1)

        t1_ref = Ticket.objects.get(id=t1['id'])
        self.assertEqual(t1_ref.status, 'Waiting on Patient')
        self.assertEqual(t1_ref.ticket_status_id, pending_status['id'])
        self.assertTrue(
            AuditLog.objects.filter(
                workspace=ws,
                object_type='ticket',
                object_id=str(t1['id']),
                field_name='status',
                previous_value='Pending',
                new_value='Waiting on Patient',
            ).exists()
        )

        # Reorder statuses
        ordered_ids = [s['id'] for s in rename_resp.json()['statuses']]
        reversed_ids = list(reversed(ordered_ids))
        reorder_resp = client.post(
            f'/api/v1/workspaces/{ws.slug}/ticket-statuses/reorder/',
            data=json.dumps({'status_ids': reversed_ids}),
            content_type='application/json',
        )
        self.assertEqual(reorder_resp.status_code, 200, reorder_resp.content)
        self.assertEqual(
            [s['id'] for s in reorder_resp.json()['statuses']],
            reversed_ids,
        )

        # Removing a status with tickets without replacement returns 409 Conflict
        blocked_del = client.delete(
            f'/api/v1/workspaces/{ws.slug}/ticket-statuses/{pending_status["id"]}/',
        )
        self.assertEqual(blocked_del.status_code, 409, blocked_del.content)
        self.assertIn('Select a replacement status', blocked_del.json()['error'])

        # Removing with replacement reassigns ticket and deletes status
        reassign_del = client.delete(
            f'/api/v1/workspaces/{ws.slug}/ticket-statuses/{pending_status["id"]}/',
            data=json.dumps({'replacement_status_id': open_status['id']}),
            content_type='application/json',
        )
        self.assertEqual(reassign_del.status_code, 200, reassign_del.content)
        self.assertEqual(reassign_del.json()['moved_tickets'], 1)

        t1_after = Ticket.objects.get(id=t1['id'])
        self.assertEqual(t1_after.status, 'Open')
        self.assertEqual(t1_after.ticket_status_id, open_status['id'])
        self.assertFalse(TicketStatus.objects.filter(id=pending_status['id']).exists())

        # Removing an unused status succeeds without replacement
        triage_status = next(s for s in reassign_del.json()['statuses'] if s['name'] == 'Triage')
        unused_del = client.delete(
            f'/api/v1/workspaces/{ws.slug}/ticket-statuses/{triage_status["id"]}/',
        )
        self.assertEqual(unused_del.status_code, 200, unused_del.content)

        # Cannot remove the very last remaining status
        remaining = unused_del.json()['statuses']
        for st in remaining[:-1]:
            res = client.delete(
                f'/api/v1/workspaces/{ws.slug}/ticket-statuses/{st["id"]}/',
                data=json.dumps({'replacement_status_id': remaining[-1]['id']}),
                content_type='application/json',
            )
            self.assertEqual(res.status_code, 200, res.content)
        last_id = remaining[-1]['id']
        last_del = client.delete(f'/api/v1/workspaces/{ws.slug}/ticket-statuses/{last_id}/')
        self.assertEqual(last_del.status_code, 400, last_del.content)
        # Ensure t2 still intact
        t2_after = Ticket.objects.get(id=t2['id'])
        self.assertEqual(t2_after.ticket_status_id, last_id)

    def test_role_without_update_rights_cannot_change_ticket_status(self):
        ws, owner, _staff, _or, staff_role = self._create_workspace_and_users(
            slug='tamale-health',
            name='Tamale Care',
            business_type='healthcare_wellness',
        )
        read_only_role = clone_role_from_source(
            ws,
            name='Ticket Reader Only',
            description='Can read and create tickets but cannot update them',
            source_role=staff_role,
        )
        read_only_role.object_rights = {
            **(read_only_role.object_rights or {}),
            'ticket': {'create': True, 'read': True, 'update': False, 'delete': False},
        }
        read_only_role.save(update_fields=['object_rights'])
        viewer = User.objects.create_user(
            email='viewer@tamale-health.example',
            password='StrongPassword123!',
            workspace=ws,
            role=read_only_role,
            email_verified=True,
        )

        # Field-level read-only role on ticket.status
        field_locked_role = clone_role_from_source(
            ws,
            name='Ticket Status Locked',
            description='Can update ticket notes/title but ticket status is read_only',
            source_role=staff_role,
        )
        field_locked_role.object_rights = {
            **(field_locked_role.object_rights or {}),
            'ticket': {'create': True, 'read': True, 'update': True, 'delete': False},
        }
        field_locked_role.field_rights = {
            **(field_locked_role.field_rights or {}),
            'ticket': {'status': 'read_only'},
        }
        field_locked_role.save(update_fields=['object_rights', 'field_rights'])
        locked_staff = User.objects.create_user(
            email='locked@tamale-health.example',
            password='StrongPassword123!',
            workspace=ws,
            role=field_locked_role,
            email_verified=True,
        )

        owner_client = self._login_client(owner)
        ticket = owner_client.post(
            f'/api/v1/workspaces/{ws.slug}/records/ticket/',
            data=json.dumps({'title': 'Appointment rescheduling help'}),
            content_type='application/json',
        ).json()['record']

        # Role without update right cannot change status (403)
        viewer_client = self._login_client(viewer)
        resp = viewer_client.patch(
            f'/api/v1/workspaces/{ws.slug}/records/ticket/{ticket["id"]}/',
            data=json.dumps({'status': 'Open'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 403, resp.content)
        self.assertEqual(Ticket.objects.get(id=ticket['id']).status, 'New')

        # Role without settings permission cannot edit ticket statuses (403)
        cfg_resp = viewer_client.post(
            f'/api/v1/workspaces/{ws.slug}/ticket-statuses/',
            data=json.dumps({'name': 'Escalated', 'tone': 'danger', 'is_closed': False}),
            content_type='application/json',
        )
        self.assertEqual(cfg_resp.status_code, 403, cfg_resp.content)

        # Role with read_only ticket.status cannot modify status or ticket_status_id (403)
        locked_client = self._login_client(locked_staff)
        open_id = TicketStatus.objects.get(workspace=ws, name='Open').id
        resp_ro = locked_client.patch(
            f'/api/v1/workspaces/{ws.slug}/records/ticket/{ticket["id"]}/',
            data=json.dumps({'ticket_status_id': open_id}),
            content_type='application/json',
        )
        self.assertEqual(resp_ro.status_code, 403, resp_ro.content)
        self.assertEqual(Ticket.objects.get(id=ticket['id']).status, 'New')

    def test_food_and_beverage_does_not_offer_ticket(self):
        ws, owner, _staff, _or, _sr = self._create_workspace_and_users(
            slug='accra-bistro',
            name='Accra Bistro',
            business_type='food_beverage',
        )
        self.assertFalse(
            WorkspaceTable.objects.filter(
                workspace=ws,
                object_key='ticket',
                is_enabled=True,
            ).exists()
        )
        client = self._login_client(owner)

        ws_resp = client.get(f'/api/v1/workspaces/{ws.slug}/')
        self.assertEqual(ws_resp.status_code, 200)
        self.assertNotIn('ticket', ws_resp.json()['workspace']['enabled_object_keys'])

        opts_resp = client.get(f'/api/v1/workspaces/{ws.slug}/crm/options/')
        self.assertEqual(opts_resp.status_code, 200)
        self.assertEqual(opts_resp.json()['constants']['ticket_statuses'], [])

        rec_resp = client.get(f'/api/v1/workspaces/{ws.slug}/records/ticket/')
        self.assertEqual(rec_resp.status_code, 404)

        cfg_resp = client.get(f'/api/v1/workspaces/{ws.slug}/ticket-statuses/')
        self.assertEqual(cfg_resp.status_code, 404)
