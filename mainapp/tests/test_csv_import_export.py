import csv
import io
import json

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase

from mainapp.models import (
    Account,
    Appointment,
    AuditLog,
    Contact,
    User,
    Workspace,
)
from mainapp.service.catalog_service import initialize_workspace_catalog
from mainapp.service.role_service import (
    FIELD_RIGHT_HIDDEN,
    FIELD_RIGHT_READ_ONLY,
    clone_role_from_source,
    ensure_workspace_default_roles,
)


class S44CsvImportExportTests(TestCase):
    def _create_workspace_and_users(
        self,
        *,
        slug: str = 's44-csv-ws',
        business_type: str = 'retail_trading',
    ):
        ws = Workspace.objects.create(
            name='Kora Retail Ltd',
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

    def _login(self, user: User) -> Client:
        client = Client()
        resp = client.post(
            '/api/v1/login/',
            data=json.dumps({'email': user.email, 'password': 'StrongPassword123!'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        return client

    @staticmethod
    def _csv_file(content: str, name: str = 'contacts.csv') -> SimpleUploadedFile:
        return SimpleUploadedFile(name, content.encode('utf-8'), content_type='text/csv')

    def test_contacts_csv_preview_import_and_export_round_trip(self):
        ws, owner, _staff, _owner_role, _staff_role = self._create_workspace_and_users()
        Account.objects.create(
            workspace=ws,
            owner=owner,
            created_by=owner,
            name='Kora Industrial Ltd',
            city='Accra',
        )
        client = self._login(owner)

        csv_body = (
            'Full Name,Email Address,Phone,Account,SMS Consent,Title\n'
            'Ama Mensah,ama@kora.example,+233244000111,Kora Industrial Ltd,yes,Procurement Lead\n'
            'Kojo Boateng,kojo@unlinked.example,+233200000222,Missing Account Co,no,Buyer\n'
        )

        # Step 1: Preview column mappings
        preview_resp = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/contact/import/preview/',
            data={'file': self._csv_file(csv_body)},
        )
        self.assertEqual(preview_resp.status_code, 200, preview_resp.content)
        preview = preview_resp.json()
        self.assertEqual(preview['total_rows'], 2)
        self.assertEqual(preview['suggested_mapping']['Full Name'], 'name')
        self.assertEqual(preview['suggested_mapping']['Email Address'], 'email')
        self.assertEqual(preview['suggested_mapping']['Phone'], 'phone')
        self.assertEqual(preview['suggested_mapping']['Account'], 'account')
        self.assertEqual(preview['suggested_mapping']['SMS Consent'], 'sms_consent')
        self.assertEqual(preview['suggested_mapping']['Title'], 'title')

        # Step 2: Execute import with confirmed mapping
        import_resp = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/contact/import/',
            data={
                'file': self._csv_file(csv_body),
                'mapping': json.dumps(preview['suggested_mapping']),
            },
        )
        self.assertEqual(import_resp.status_code, 200, import_resp.content)
        result = import_resp.json()
        self.assertEqual(result['created_count'], 2)
        self.assertEqual(result['failed_count'], 0)
        self.assertEqual(result['errors'], [])

        ama = Contact.objects.get(workspace=ws, email='ama@kora.example')
        self.assertEqual(ama.name, 'Ama Mensah')
        self.assertEqual(ama.account.name, 'Kora Industrial Ltd')
        self.assertTrue(ama.sms_consent)

        # Optional unresolved relation ("Missing Account Co") is skipped and record is still created.
        kojo = Contact.objects.get(workspace=ws, email='kojo@unlinked.example')
        self.assertIsNone(kojo.account)
        self.assertFalse(kojo.sms_consent)

        # Step 3: Export CSV and verify round-trip
        export_resp = client.get(f'/api/v1/workspaces/{ws.slug}/records/contact/export/')
        self.assertEqual(export_resp.status_code, 200, export_resp.content)
        self.assertIn('text/csv', export_resp['Content-Type'])
        exported_text = export_resp.content.decode('utf-8')
        rows = list(csv.DictReader(io.StringIO(exported_text)))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]['Full name'], 'Ama Mensah')
        self.assertEqual(rows[0]['Account'], 'Kora Industrial Ltd')
        self.assertEqual(rows[0]['SMS consent'], 'true')
        self.assertEqual(rows[1]['Full name'], 'Kojo Boateng')
        self.assertEqual(rows[1]['Account'], '')

        # Exported CSV can be previewed again cleanly for round-trip
        roundtrip_preview = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/contact/import/preview/',
            data={'file': self._csv_file(exported_text, name='roundtrip.csv')},
        )
        self.assertEqual(roundtrip_preview.status_code, 200, roundtrip_preview.content)
        rt_map = roundtrip_preview.json()['suggested_mapping']
        self.assertEqual(rt_map['Full name'], 'name')
        self.assertEqual(rt_map['Account'], 'account')
        self.assertEqual(rt_map['Email'], 'email')

        # Audit log recorded for export
        self.assertTrue(
            AuditLog.objects.filter(
                workspace=ws,
                object_type='contact',
                field_name='csv_export',
            ).exists()
        )

    def test_missing_required_value_and_invalid_rows_reported_and_not_created(self):
        ws, owner, _staff, _owner_role, _staff_role = self._create_workspace_and_users(
            slug='s44-errors-ws'
        )
        client = self._login(owner)

        csv_body = (
            'Full Name,Email,Phone\n'
            'Valid Contact,valid@kora.example,+233244111222\n'
            ',missing-name@kora.example,+233244111333\n'
            'Bad Email Contact,not-an-email,+233244111444\n'
        )
        mapping = {
            'Full Name': 'name',
            'Email': 'email',
            'Phone': 'phone',
        }
        resp = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/contact/import/',
            data={
                'file': self._csv_file(csv_body),
                'mapping': json.dumps(mapping),
            },
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        payload = resp.json()
        self.assertEqual(payload['total_rows'], 3)
        self.assertEqual(payload['created_count'], 1)
        self.assertEqual(payload['failed_count'], 2)
        self.assertEqual(Contact.objects.filter(workspace=ws).count(), 1)
        self.assertTrue(Contact.objects.filter(workspace=ws, name='Valid Contact').exists())
        self.assertFalse(
            Contact.objects.filter(workspace=ws, email='missing-name@kora.example').exists()
        )
        self.assertFalse(
            Contact.objects.filter(workspace=ws, name='Bad Email Contact').exists()
        )

        errors = payload['errors']
        self.assertEqual(len(errors), 2)
        self.assertEqual(errors[0]['row_number'], 3)
        self.assertEqual(errors[0]['field'], 'name')
        self.assertIn('required', errors[0]['reason'].lower())
        self.assertEqual(errors[1]['row_number'], 4)
        self.assertEqual(errors[1]['field'], 'email')
        self.assertIn('email', errors[1]['reason'].lower())

    def test_required_relation_missing_fails_row_with_structured_error(self):
        ws, owner, _staff, _owner_role, _staff_role = self._create_workspace_and_users(
            slug='s44-req-rel-ws',
            business_type='healthcare_wellness',
        )
        client = self._login(owner)
        csv_body = (
            'Title,Scheduled time,Contact\n'
            'Intro Call,2026-12-01T10:00:00Z,Unknown Contact\n'
        )
        mapping = {
            'Title': 'title',
            'Scheduled time': 'scheduled_at',
            'Contact': 'contact',
        }
        resp = client.post(
            f'/api/v1/workspaces/{ws.slug}/records/appointment/import/',
            data={
                'file': self._csv_file(csv_body, name='appointments.csv'),
                'mapping': json.dumps(mapping),
            },
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data['created_count'], 0)
        self.assertEqual(data['failed_count'], 1)
        self.assertEqual(data['errors'][0]['row_number'], 2)
        self.assertEqual(data['errors'][0]['field'], 'contact')
        self.assertEqual(Appointment.objects.filter(workspace=ws).count(), 0)

    def test_role_switches_and_field_rights_enforced(self):
        ws, owner, staff, _owner_role, staff_role = self._create_workspace_and_users(
            slug='s44-rbac-ws'
        )
        Contact.objects.create(
            workspace=ws,
            owner=owner,
            created_by=owner,
            name='Visible Person',
            email='visible@kora.example',
            notes='Internal note',
        )

        # Default staff role has allow_import=False and allow_export=False
        staff_client = self._login(staff)
        csv_body = 'Full Name,Email\nBlocked Person,blocked@kora.example\n'

        prev_resp = staff_client.post(
            f'/api/v1/workspaces/{ws.slug}/records/contact/import/preview/',
            data={'file': self._csv_file(csv_body)},
        )
        self.assertEqual(prev_resp.status_code, 403)

        imp_resp = staff_client.post(
            f'/api/v1/workspaces/{ws.slug}/records/contact/import/',
            data={'file': self._csv_file(csv_body), 'mapping': json.dumps({'Full Name': 'name'})},
        )
        self.assertEqual(imp_resp.status_code, 403)

        exp_resp = staff_client.get(f'/api/v1/workspaces/{ws.slug}/records/contact/export/')
        self.assertEqual(exp_resp.status_code, 403)

        # Grant switches + restrict notes=hidden and title=read_only
        data_role = clone_role_from_source(ws, name='CSV Operator', source_role=staff_role)
        data_role.allow_import = True
        data_role.allow_export = True
        field_rights = dict(data_role.field_rights or {})
        contact_rights = dict(field_rights.get('contact') or {})
        contact_rights['notes'] = FIELD_RIGHT_HIDDEN
        contact_rights['title'] = FIELD_RIGHT_READ_ONLY
        field_rights['contact'] = contact_rights
        data_role.field_rights = field_rights
        data_role.save(update_fields=['allow_import', 'allow_export', 'field_rights'])

        staff.role = data_role
        staff.save(update_fields=['role'])

        # Preview should exclude hidden/read_only fields from target_fields
        allowed_prev = staff_client.post(
            f'/api/v1/workspaces/{ws.slug}/records/contact/import/preview/',
            data={'file': self._csv_file(csv_body)},
        )
        self.assertEqual(allowed_prev.status_code, 200, allowed_prev.content)
        target_keys = {f['key'] for f in allowed_prev.json()['target_fields']}
        self.assertNotIn('notes', target_keys)
        self.assertNotIn('title', target_keys)
        self.assertIn('name', target_keys)

        # Attempting to map to read_only/hidden field is rejected
        bad_map_resp = staff_client.post(
            f'/api/v1/workspaces/{ws.slug}/records/contact/import/',
            data={
                'file': self._csv_file(csv_body),
                'mapping': json.dumps({'Full Name': 'name', 'Email': 'notes'}),
            },
        )
        self.assertEqual(bad_map_resp.status_code, 400)

        # Export excludes hidden 'notes' column
        allowed_exp = staff_client.get(f'/api/v1/workspaces/{ws.slug}/records/contact/export/')
        self.assertEqual(allowed_exp.status_code, 200)
        exported_csv = allowed_exp.content.decode('utf-8')
        header_line = exported_csv.splitlines()[0]
        self.assertNotIn('Notes', header_line)
        self.assertIn('Full name', header_line)

    def test_workspace_isolation_and_disabled_table(self):
        ws1, owner1, _, _, _ = self._create_workspace_and_users(
            slug='s44-iso-1',
            business_type='retail_trading',
        )
        ws2, owner2, _, _, _ = self._create_workspace_and_users(
            slug='s44-iso-2',
            business_type='food_beverage',  # does not include ticket
        )
        client1 = self._login(owner1)
        client2 = self._login(owner2)

        # Cross-workspace access blocked
        cross_resp = client1.get(f'/api/v1/workspaces/{ws2.slug}/records/contact/export/')
        self.assertEqual(cross_resp.status_code, 404)

        # Disabled table returns 404
        disabled_resp = client2.get(f'/api/v1/workspaces/{ws2.slug}/records/ticket/export/')
        self.assertEqual(disabled_resp.status_code, 404)
