import io
import json
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from ..models import Account, CustomField, CustomRecord, CustomTable, Role, Tag, User, Workspace
from ..service.role_service import ensure_workspace_default_roles


class CustomTablesTests(TestCase):
    def setUp(self):
        self.workspace = Workspace.objects.create(
            name='Kora Industrial',
            slug='kora-industrial',
            business_type='general_services',
            business_type_label='General services',
        )
        self.owner = User.objects.create_user(
            email='owner@kora.test',
            workspace=self.workspace,
            password='Password123!',
            email_verified=True,
        )
        self.workspace.created_by = self.owner
        self.workspace.save(update_fields=['created_by'])
        self.owner_role, self.staff_role = ensure_workspace_default_roles(self.workspace)
        self.owner.role = self.owner_role
        self.owner.save(update_fields=['role'])

        self.staff = User.objects.create_user(
            email='staff@kora.test',
            workspace=self.workspace,
            password='Password123!',
            email_verified=True,
            role=self.staff_role,
        )

        self.account = Account.objects.create(
            workspace=self.workspace,
            name='Kora Industrial Ltd',
            city='Accra',
            owner=self.owner,
            created_by=self.owner,
        )

    def _login(self, user):
        self.client.force_login(user)

    def test_custom_table_schema_permissions_and_field_types(self):
        # Staff cannot create a custom table by default
        self._login(self.staff)
        res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/custom-tables/',
            data=json.dumps({'name': 'Site Inspection'}),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 403)

        # Owner creates custom table with default_staff_access='crud' and sidebar pin
        self._login(self.owner)
        res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/custom-tables/',
            data=json.dumps({
                'name': 'Site Inspection',
                'plural_name': 'Site Inspections',
                'primary_field_label': 'Site Name',
                'show_in_sidebar': True,
                'default_staff_access': 'crud',
            }),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 201, res.content)
        table_data = res.json()['custom_table']
        table_key = table_data['object_key']
        self.assertTrue(table_key.startswith('custom_'))
        self.assertTrue(table_data['show_in_sidebar'])
        # Built-in primary text field is created automatically
        self.assertEqual(len(table_data['fields']), 1)
        self.assertTrue(table_data['fields'][0]['is_primary'])
        self.assertEqual(table_data['fields'][0]['label'], 'Site Name')

        # Many-to-many field type is refused
        res_m2m = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/custom-tables/{table_key}/fields/',
            data=json.dumps({'label': 'Tags', 'field_type': 'many_to_many'}),
            content_type='application/json',
        )
        self.assertEqual(res_m2m.status_code, 400)

        # Add all 7 non-script field types + script field
        fields_to_add = [
            {'label': 'Notes', 'field_type': 'long_text'},
            {'label': 'Score', 'field_type': 'number'},
            {'label': 'Inspection Date', 'field_type': 'date'},
            {'label': 'Result', 'field_type': 'single_select', 'options': ['Pass', 'Pending', 'Fail']},
            {'label': 'Verified', 'field_type': 'checkbox'},
            {
                'label': 'Account',
                'field_type': 'relation',
                'relation_target_object_key': 'account',
                'relation_on_delete': 'restrict',
            },
            {
                'label': 'Status Formula',
                'field_type': 'script',
                'script_expression': "IF(score >= 80, 'Pass', 'Review')",
            },
        ]
        for payload in fields_to_add:
            add_res = self.client.post(
                f'/api/v1/workspaces/{self.workspace.slug}/custom-tables/{table_key}/fields/',
                data=json.dumps(payload),
                content_type='application/json',
            )
            self.assertEqual(add_res.status_code, 201, add_res.content)

        # Staff without scripts switch cannot add a script field even if granted custom_table.update
        self.staff_role.object_rights['custom_table'] = {
            'create': True, 'read': True, 'update': True, 'delete': False,
        }
        self.staff_role.save(update_fields=['object_rights'])
        self._login(self.staff)
        res_no_script = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/custom-tables/{table_key}/fields/',
            data=json.dumps({'label': 'Blocked Script', 'field_type': 'script'}),
            content_type='application/json',
        )
        self.assertEqual(res_no_script.status_code, 403)

    def test_rows_many_to_one_account_and_on_delete_policies(self):
        self._login(self.owner)
        res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/custom-tables/',
            data=json.dumps({
                'name': 'Site Inspection',
                'fields': [
                    {'label': 'Notes', 'field_type': 'long_text'},
                    {'label': 'Score', 'field_type': 'number'},
                    {'label': 'Date', 'field_type': 'date'},
                    {'label': 'Result', 'field_type': 'single_select', 'options': ['Pass', 'Pending']},
                    {'label': 'Cleared', 'field_type': 'checkbox'},
                    {
                        'label': 'Account',
                        'field_type': 'relation',
                        'relation_target_object_key': 'account',
                        'relation_on_delete': 'restrict',
                    },
                ],
            }),
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 201, res.content)
        table_key = res.json()['custom_table']['object_key']
        rel_field = next(
            f for f in res.json()['custom_table']['fields'] if f['field_type'] == 'relation'
        )

        # Create two rows pointing at the same Account (many-to-one)
        for idx, site in enumerate(('Tema Yard', 'Takoradi Depot'), start=1):
            row_res = self.client.post(
                f'/api/v1/workspaces/{self.workspace.slug}/records/{table_key}/',
                data=json.dumps({
                    'values': {
                        'name': site,
                        'notes': f'Inspection #{idx}',
                        'score': 92.5,
                        'date': '2026-11-30',
                        'result': 'Pass',
                        'cleared': True,
                        'account': self.account.id,
                    }
                }),
                content_type='application/json',
            )
            self.assertEqual(row_res.status_code, 201, row_res.content)
            rec = row_res.json()['record']
            self.assertEqual(rec['relations']['account']['id'], self.account.id)
            self.assertEqual(rec['relations']['account']['label'], 'Kora Industrial Ltd')

        # Deleting the Account is refused while restrict relation rows remain
        del_acc = self.client.delete(
            f'/api/v1/workspaces/{self.workspace.slug}/records/account/{self.account.id}/'
        )
        self.assertEqual(del_acc.status_code, 409)

        # Switch relation_on_delete to set_null and delete the Account -> clears reference cleanly
        patch_field = self.client.patch(
            f'/api/v1/workspaces/{self.workspace.slug}/custom-tables/{table_key}/fields/{rel_field["id"]}/',
            data=json.dumps({'relation_on_delete': 'set_null'}),
            content_type='application/json',
        )
        self.assertEqual(patch_field.status_code, 200)

        del_acc2 = self.client.delete(
            f'/api/v1/workspaces/{self.workspace.slug}/records/account/{self.account.id}/'
        )
        self.assertEqual(del_acc2.status_code, 200, del_acc2.content)

        list_res = self.client.get(
            f'/api/v1/workspaces/{self.workspace.slug}/records/{table_key}/'
        )
        self.assertEqual(list_res.status_code, 200)
        for rec in list_res.json()['records']:
            self.assertIsNone(rec['values']['account'])

    def test_saved_views_bulk_actions_tags_search_and_csv(self):
        self._login(self.owner)
        res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/custom-tables/',
            data=json.dumps({
                'name': 'Asset Check',
                'fields': [
                    {'label': 'Priority', 'field_type': 'single_select', 'options': ['High', 'Low']},
                    {'label': 'Account', 'field_type': 'relation', 'relation_target_object_key': 'account'},
                ],
            }),
            content_type='application/json',
        )
        table_key = res.json()['custom_table']['object_key']

        # CSV Import
        csv_content = 'Name,Priority,Account\nGenerator A,High,Kora Industrial Ltd\nPump B,Low,Kora Industrial Ltd\n'
        upload = SimpleUploadedFile('assets.csv', csv_content.encode('utf-8'), content_type='text/csv')
        imp_res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/records/{table_key}/import/',
            data={
                'file': upload,
                'mapping': json.dumps({'Name': 'name', 'Priority': 'priority', 'Account': 'account'}),
            },
        )
        self.assertEqual(imp_res.status_code, 200, imp_res.content)
        self.assertEqual(imp_res.json()['created_count'], 2)
        created_ids = imp_res.json()['created_ids']

        # CSV Export
        exp_res = self.client.get(
            f'/api/v1/workspaces/{self.workspace.slug}/records/{table_key}/export/'
        )
        self.assertEqual(exp_res.status_code, 200)
        self.assertIn('Generator A', exp_res.content.decode('utf-8'))

        # Global Search finds the custom table record with deep-link targets
        search_res = self.client.get(
            f'/api/v1/workspaces/{self.workspace.slug}/search/?q=Generator'
        )
        self.assertEqual(search_res.status_code, 200)
        hits = search_res.json()['results']
        gen_hit = next((h for h in hits if h['object_type'] == table_key and h['title'] == 'Generator A'), None)
        self.assertIsNotNone(gen_hit)
        self.assertEqual(gen_hit['inspect_pane_id'], 'custom-tables')
        self.assertEqual(gen_hit['inspect_subtab_id'], table_key)
        self.assertEqual(gen_hit['inspect_record_id'], created_ids[0])

        # Saved View
        sv_res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/saved-views/{table_key}/',
            data=json.dumps({
                'name': 'High Priority',
                'columns': ['name', 'priority'],
                'sort_by': 'primary_label',
                'sort_dir': 'asc',
            }),
            content_type='application/json',
        )
        self.assertEqual(sv_res.status_code, 201, sv_res.content)

        # Bulk Action: add tag & delete one
        tag = Tag.objects.create(workspace=self.workspace, name='Urgent', color='amber')
        bulk_tag_res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/records/{table_key}/bulk-action/',
            data=json.dumps({
                'action': 'add_tags',
                'record_ids': created_ids,
                'payload': {'tag_ids': [tag.id]},
            }),
            content_type='application/json',
        )
        self.assertEqual(bulk_tag_res.status_code, 200, bulk_tag_res.content)
        self.assertEqual(bulk_tag_res.json()['updated_count'], 2)

        # Staff without delete right cannot bulk delete
        self._login(self.staff)
        bulk_del_denied = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/records/{table_key}/bulk-action/',
            data=json.dumps({'action': 'delete', 'record_ids': [created_ids[0]]}),
            content_type='application/json',
        )
        self.assertEqual(bulk_del_denied.status_code, 403)

        # Owner bulk deletes
        self._login(self.owner)
        bulk_del_ok = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/records/{table_key}/bulk-action/',
            data=json.dumps({'action': 'delete', 'record_ids': [created_ids[0]]}),
            content_type='application/json',
        )
        self.assertEqual(bulk_del_ok.status_code, 200)
        self.assertEqual(CustomRecord.objects.filter(table__object_key=table_key).count(), 1)

    def test_incoming_custom_record_links_respect_visibility(self):
        self._login(self.owner)
        table_res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/custom-tables/',
            data=json.dumps({
                'name': 'Service Order',
                'plural_name': 'Service Orders',
                'code_prefix': 'SRV',
                'default_staff_access': 'crud',
            }),
            content_type='application/json',
        )
        self.assertEqual(table_res.status_code, 201)
        table_key = table_res.json()['custom_table']['object_key']

        self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/custom-tables/{table_key}/fields/',
            data=json.dumps({
                'label': 'Account',
                'field_type': 'relation',
                'relation_target_object_key': 'account',
                'relation_on_delete': 'set_null',
            }),
            content_type='application/json',
        )

        acc = Account.objects.create(workspace=self.workspace, name='Volta Grid', owner=self.owner)
        public_row = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/records/{table_key}/',
            data=json.dumps({'values': {'name': 'Public Order', 'account': acc.id}, 'visibility': 'workspace'}),
            content_type='application/json',
        )
        self.assertEqual(public_row.status_code, 201)
        private_row = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/records/{table_key}/',
            data=json.dumps({'values': {'name': 'Owner Secret Order', 'account': acc.id}, 'visibility': 'owner'}),
            content_type='application/json',
        )
        self.assertEqual(private_row.status_code, 201)

        owner_detail = self.client.get(
            f'/api/v1/workspaces/{self.workspace.slug}/records/account/{acc.id}/'
        )
        self.assertEqual(owner_detail.status_code, 200)
        owner_custom_links = owner_detail.json()['record']['linked_records']['custom_records']
        self.assertEqual(len(owner_custom_links), 2)

        self._login(self.staff)
        staff_detail = self.client.get(
            f'/api/v1/workspaces/{self.workspace.slug}/records/account/{acc.id}/'
        )
        self.assertEqual(staff_detail.status_code, 200)
        staff_custom_links = staff_detail.json()['record']['linked_records']['custom_records']
        self.assertEqual([item['label'] for item in staff_custom_links], ['Public Order'])

    def test_custom_table_icon_key_default_create_update_validation_and_catalog(self):
        self._login(self.owner)

        # Default icon_key is 'table'
        default_res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/custom-tables/',
            data=json.dumps({'name': 'Default Icon Table', 'plural_name': 'Default Icon Tables'}),
            content_type='application/json',
        )
        self.assertEqual(default_res.status_code, 201)
        self.assertEqual(default_res.json()['custom_table']['icon_key'], 'table')

        # Create with explicit preset icon_key
        create_res = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/custom-tables/',
            data=json.dumps({
                'name': 'Fleet Vehicle',
                'plural_name': 'Fleet Vehicles',
                'icon_key': 'truck',
                'show_in_sidebar': True,
            }),
            content_type='application/json',
        )
        self.assertEqual(create_res.status_code, 201)
        tbl = create_res.json()['custom_table']
        self.assertEqual(tbl['icon_key'], 'truck')
        tbl_key = tbl['object_key']

        # Invalid icon_key rejected with 400 on create and update
        bad_create = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/custom-tables/',
            data=json.dumps({'name': 'Bad Icon Table', 'icon_key': 'not-a-real-icon'}),
            content_type='application/json',
        )
        self.assertEqual(bad_create.status_code, 400)

        bad_patch = self.client.patch(
            f'/api/v1/workspaces/{self.workspace.slug}/custom-tables/{tbl_key}/',
            data=json.dumps({'icon_key': 'evil-svg'}),
            content_type='application/json',
        )
        self.assertEqual(bad_patch.status_code, 400)

        # Valid PATCH updates icon_key
        patch_res = self.client.patch(
            f'/api/v1/workspaces/{self.workspace.slug}/custom-tables/{tbl_key}/',
            data=json.dumps({'icon_key': 'wrench'}),
            content_type='application/json',
        )
        self.assertEqual(patch_res.status_code, 200)
        self.assertEqual(patch_res.json()['custom_table']['icon_key'], 'wrench')

        # Exposed in workspace catalog payload (/api/v1/workspaces/<slug>/)
        ws_res = self.client.get(f'/api/v1/workspaces/{self.workspace.slug}/')
        self.assertEqual(ws_res.status_code, 200)
        ws_custom_tables = ws_res.json()['workspace']['custom_tables']
        matched = next(item for item in ws_custom_tables if item['object_key'] == tbl_key)
        self.assertEqual(matched['icon_key'], 'wrench')
        self.assertTrue(matched['show_in_sidebar'])
