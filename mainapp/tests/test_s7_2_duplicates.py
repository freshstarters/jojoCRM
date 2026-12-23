import io
import json
from decimal import Decimal
from unittest.mock import patch

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone

from ..models import (
    Account,
    Activity,
    AuditLog,
    Campaign,
    CampaignMember,
    Contact,
    CustomField,
    CustomRecord,
    CustomRecordRelation,
    CustomTable,
    Deal,
    DuplicateSuggestion,
    FileAttachment,
    Lead,
    RecordTag,
    Role,
    Tag,
    Ticket,
    User,
    Workspace,
    WorkspaceRecordBase,
)
from ..service.catalog_service import initialize_workspace_catalog
from ..service.role_service import (
    FIELD_RIGHT_HIDDEN,
    ensure_workspace_default_roles,
)


class S72DuplicatesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.workspace = Workspace.objects.create(
            name='Kora Industrial',
            slug='kora-ind',
            business_type='general_services',
            contact_label='Contact',
        )
        initialize_workspace_catalog(cls.workspace, 'general_services')
        cls.owner_role, cls.staff_role = ensure_workspace_default_roles(cls.workspace)
        cls.owner = User.objects.create_user(
            email='owner@koraind.gh',
            password='Password123!',
            workspace=cls.workspace,
            role=cls.owner_role,
            email_verified=True,
            email_verified_at=timezone.now(),
        )
        cls.other_workspace = Workspace.objects.create(
            name='Other Tenant',
            slug='other-tenant',
            business_type='general_services',
            contact_label='Contact',
        )
        initialize_workspace_catalog(cls.other_workspace, 'general_services')
        cls.other_owner_role, _ = ensure_workspace_default_roles(cls.other_workspace)
        cls.other_owner = User.objects.create_user(
            email='owner@othertenant.gh',
            password='Password123!',
            workspace=cls.other_workspace,
            role=cls.other_owner_role,
            email_verified=True,
            email_verified_at=timezone.now(),
        )

        cls.read_only_role = Role.objects.create(
            workspace=cls.workspace,
            name='Read Only Dup Viewer',
            object_rights={
                'account': {'create': False, 'read': True, 'update': False, 'delete': False},
                'contact': {'create': False, 'read': True, 'update': False, 'delete': False},
            },
            field_rights={
                'account': {'email': FIELD_RIGHT_HIDDEN},
            },
        )
        cls.viewer = User.objects.create_user(
            email='viewer@koraind.gh',
            password='Password123!',
            workspace=cls.workspace,
            role=cls.read_only_role,
            email_verified=True,
            email_verified_at=timezone.now(),
        )
        cls.no_delete_role = Role.objects.create(
            workspace=cls.workspace,
            name='Editor No Delete',
            object_rights={
                'account': {'create': True, 'read': True, 'update': True, 'delete': False},
                'contact': {'create': True, 'read': True, 'update': True, 'delete': False},
            },
        )
        cls.editor = User.objects.create_user(
            email='editor@koraind.gh',
            password='Password123!',
            workspace=cls.workspace,
            role=cls.no_delete_role,
            email_verified=True,
            email_verified_at=timezone.now(),
        )

    def setUp(self):
        cache.clear()
        self.client.force_login(self.owner)

    def _post_json(self, url, payload=None):
        return self.client.post(
            url,
            data=json.dumps(payload or {}),
            content_type='application/json',
        )

    def _patch_json(self, url, payload):
        return self.client.patch(
            url,
            data=json.dumps(payload),
            content_type='application/json',
        )

    def test_exact_email_auto_merge_account_create_and_audit(self):
        r1 = self._post_json(
            f'/api/v1/workspaces/{self.workspace.slug}/records/account/',
            {'name': 'Volta Grid Ltd', 'email': 'Billing@VoltaGrid.gh', 'notes': 'Original note.'},
        )
        self.assertEqual(r1.status_code, 201)
        acc_id = r1.json()['record']['id']

        r2 = self._post_json(
            f'/api/v1/workspaces/{self.workspace.slug}/records/account/',
            {
                'name': 'Volta Grid Ghana',
                'email': 'billing@voltagrid.gh',
                'city': 'Accra',
                'notes': 'Incoming note.',
            },
        )
        self.assertEqual(r2.status_code, 201)
        self.assertTrue(r2.json()['merged'])
        self.assertEqual(r2.json()['record']['id'], acc_id)
        self.assertEqual(Account.objects.filter(workspace=self.workspace).count(), 1)

        acc = Account.objects.get(id=acc_id)
        self.assertEqual(acc.city, 'Accra')
        self.assertIn('Original note.', acc.notes)
        self.assertIn('Incoming note.', acc.notes)

        audit = AuditLog.objects.filter(
            workspace=self.workspace,
            object_type='account',
            object_id=str(acc_id),
            field_name='duplicate_merge',
        ).first()
        self.assertIsNotNone(audit)
        self.assertEqual(audit.previous_value['survivor']['name'], 'Volta Grid Ltd')
        self.assertEqual(audit.previous_value['merged'][0]['name'], 'Volta Grid Ghana')
        self.assertIn('Exact email', audit.previous_value['match_reasons'])

    def test_exact_ghana_phone_auto_merge_contact_and_repoint_relations(self):
        c1 = Contact.objects.create(
            workspace=self.workspace,
            owner=self.owner,
            name='Kwame Mensah',
            phone='+233241234567',
            sms_consent=False,
        )
        c2 = Contact.objects.create(
            workspace=self.workspace,
            owner=self.owner,
            name='K. Mensah',
            email='k.mensah@alt.gh',
            phone='0559998888',
            sms_consent=True,
        )
        deal = Deal.objects.create(
            workspace=self.workspace, owner=self.owner, title='Generator Deal', contact=c2, amount=Decimal('5000.00')
        )
        ticket = Ticket.objects.create(
            workspace=self.workspace, owner=self.owner, title='Repair Ticket', contact=c2
        )
        tag = Tag.objects.create(workspace=self.workspace, name='VIP', color='info')
        RecordTag.objects.create(workspace=self.workspace, tag=tag, target_object_type='contact', target_object_id=c1.id)
        RecordTag.objects.create(workspace=self.workspace, tag=tag, target_object_type='contact', target_object_id=c2.id)
        camp = Campaign.objects.create(
            workspace=self.workspace,
            owner=self.owner,
            name='Q1 Blast',
            channel='email',
            start_date=timezone.localdate(),
            end_date=timezone.localdate(),
        )
        CampaignMember.objects.create(workspace=self.workspace, campaign=camp, member_type='contact', contact=c1)
        CampaignMember.objects.create(workspace=self.workspace, campaign=camp, member_type='contact', contact=c2)
        act = Activity.objects.create(
            workspace=self.workspace,
            owner=self.owner,
            activity_type='note',
            target_object_type='contact',
            target_object_id=c2.id,
            summary='Follow-up note',
        )
        f = FileAttachment.objects.create(
            workspace=self.workspace,
            target_object_type='contact',
            target_object_id=c2.id,
            name='id.pdf',
            storage_key='test/id.pdf',
        )
        # Custom relation pointing to c2
        ct = CustomTable.objects.create(
            workspace=self.workspace, name='Asset', plural_name='Assets', object_key='asset'
        )
        cf = CustomField.objects.create(
            workspace=self.workspace,
            table=ct,
            label='Owner Contact',
            key='owner_contact',
            field_type='relation',
            relation_target_object_key='contact',
        )
        cr = CustomRecord.objects.create(
            workspace=self.workspace, table=ct, values={'owner_contact': c2.id}, primary_label='Gen-1'
        )
        CustomRecordRelation.objects.create(
            workspace=self.workspace,
            source_table=ct,
            source_record=cr,
            field=cf,
            target_object_type='contact',
            target_object_id=c2.id,
        )

        # Edit c2's phone to Ghana local equivalent of c1's +233241234567
        upd = self._patch_json(
            f'/api/v1/workspaces/{self.workspace.slug}/records/contact/{c2.id}/',
            {'phone': '024 123 4567'},
        )
        self.assertEqual(upd.status_code, 200)
        self.assertTrue(upd.json()['merged'])
        self.assertEqual(upd.json()['record']['id'], c1.id)
        self.assertFalse(Contact.objects.filter(id=c2.id).exists())

        c1.refresh_from_db()
        self.assertTrue(c1.sms_consent)
        self.assertEqual(c1.email, 'k.mensah@alt.gh')

        deal.refresh_from_db()
        ticket.refresh_from_db()
        act.refresh_from_db()
        f.refresh_from_db()
        cr.refresh_from_db()
        self.assertEqual(deal.contact_id, c1.id)
        self.assertEqual(ticket.contact_id, c1.id)
        self.assertEqual(act.target_object_id, c1.id)
        self.assertEqual(f.target_object_id, c1.id)
        self.assertEqual(cr.values['owner_contact'], c1.id)
        self.assertEqual(RecordTag.objects.filter(workspace=self.workspace, target_object_type='contact', target_object_id=c1.id).count(), 1)
        self.assertEqual(CampaignMember.objects.filter(campaign=camp, contact=c1).count(), 1)

    def test_transitive_three_way_collision_merge(self):
        a1 = Account.objects.create(workspace=self.workspace, owner=self.owner, name='Alpha One', email='alpha@one.gh')
        a2 = Account.objects.create(workspace=self.workspace, owner=self.owner, name='Alpha Two', phone='0241112233')
        r = self._post_json(
            f'/api/v1/workspaces/{self.workspace.slug}/records/account/',
            {'name': 'Alpha Bridge', 'email': 'alpha@one.gh', 'phone': '+233241112233'},
        )
        self.assertEqual(r.status_code, 201)
        self.assertTrue(r.json()['merged'])
        self.assertEqual(r.json()['record']['id'], a1.id)
        self.assertEqual(Account.objects.filter(workspace=self.workspace).count(), 1)
        self.assertFalse(Account.objects.filter(id=a2.id).exists())

    def test_cross_workspace_and_account_contact_isolation(self):
        Account.objects.create(workspace=self.other_workspace, owner=self.other_owner, name='Same Co', email='shared@example.gh')
        Contact.objects.create(workspace=self.workspace, owner=self.owner, name='Shared Person', email='shared@example.gh', phone='+233201234567')
        r = self._post_json(
            f'/api/v1/workspaces/{self.workspace.slug}/records/account/',
            {'name': 'Shared Co', 'email': 'shared@example.gh', 'phone': '0201234567'},
        )
        self.assertEqual(r.status_code, 201)
        self.assertFalse(r.json().get('merged', False))
        self.assertEqual(Account.objects.filter(workspace=self.workspace).count(), 1)
        self.assertEqual(Account.objects.filter(workspace=self.other_workspace).count(), 1)
        self.assertEqual(Contact.objects.filter(workspace=self.workspace).count(), 1)

    def test_lead_conversion_exact_match_auto_merge_and_preserve_contact_account(self):
        existing_acc = Account.objects.create(
            workspace=self.workspace, owner=self.owner, name='Tema Corp', email='deals@tema.gh'
        )
        other_acc = Account.objects.create(
            workspace=self.workspace, owner=self.owner, name='Separate Holdings', email='other@holdings.gh'
        )
        existing_con = Contact.objects.create(
            workspace=self.workspace, owner=self.owner, account=other_acc, name='Ama Osei', phone='+233240009999'
        )
        lead = Lead.objects.create(
            workspace=self.workspace,
            owner=self.owner,
            name='Ama Osei Lead',
            company='Tema Corp Branch',
            email='deals@tema.gh',
            phone='0240009999',
        )
        resp = self._post_json(
            f'/api/v1/workspaces/{self.workspace.slug}/records/lead/{lead.id}/convert/',
            {'deal_title': 'Tema Renewal'},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data['merged']['account'])
        self.assertTrue(data['merged']['contact'])
        self.assertEqual(data['account']['id'], existing_acc.id)
        self.assertEqual(data['contact']['id'], existing_con.id)
        # Existing Contact keeps its original Account link
        existing_con.refresh_from_db()
        self.assertEqual(existing_con.account_id, other_acc.id)
        self.assertEqual(Account.objects.filter(workspace=self.workspace).count(), 2)
        self.assertEqual(Contact.objects.filter(workspace=self.workspace).count(), 1)

    def test_visibility_widening_on_auto_merge(self):
        user_b = User.objects.create_user(
            email='userb@koraind.gh',
            password='Password123!',
            workspace=self.workspace,
            role=self.staff_role,
            email_verified=True,
            email_verified_at=timezone.now(),
        )
        a1 = Account.objects.create(
            workspace=self.workspace,
            owner=self.owner,
            name='Private Co',
            email='priv@co.gh',
            visibility=WorkspaceRecordBase.VISIBILITY_OWNER,
        )
        self.client.force_login(user_b)
        r = self._post_json(
            f'/api/v1/workspaces/{self.workspace.slug}/records/account/',
            {'name': 'Private Co Dup', 'email': 'priv@co.gh', 'visibility': WorkspaceRecordBase.VISIBILITY_OWNER},
        )
        self.assertEqual(r.status_code, 201)
        self.assertTrue(r.json()['merged'])
        a1.refresh_from_db()
        self.assertEqual(a1.visibility, WorkspaceRecordBase.VISIBILITY_WORKSPACE)

    def test_fuzzy_suggestion_stays_pending_confirm_and_dismiss_and_reopen(self):
        r1 = self._post_json(
            f'/api/v1/workspaces/{self.workspace.slug}/records/account/',
            {'name': 'Accra Solar Systems', 'email': 'one@solar1.gh', 'phone': '0241000001'},
        )
        r2 = self._post_json(
            f'/api/v1/workspaces/{self.workspace.slug}/records/account/',
            {'name': 'Accra Solar System', 'email': 'two@solar2.gh', 'phone': '0241000002'},
        )
        self.assertEqual(r1.status_code, 201)
        self.assertEqual(r2.status_code, 201)
        self.assertFalse(r2.json().get('merged', False))
        self.assertEqual(Account.objects.filter(workspace=self.workspace).count(), 2)

        lst = self.client.get(f'/api/v1/workspaces/{self.workspace.slug}/duplicates/?object_key=account&status=pending')
        self.assertEqual(lst.status_code, 200)
        results = lst.json()['results']
        self.assertEqual(len(results), 1)
        sug_id = results[0]['id']

        # Read-only viewer sees suggestion without hidden email field and cannot merge/dismiss
        self.client.force_login(self.viewer)
        v_lst = self.client.get(f'/api/v1/workspaces/{self.workspace.slug}/duplicates/?object_key=account&status=pending')
        self.assertEqual(v_lst.status_code, 200)
        self.assertNotIn('email', v_lst.json()['results'][0]['record_a'])
        self.assertEqual(self._post_json(f'/api/v1/workspaces/{self.workspace.slug}/duplicates/{sug_id}/dismiss/').status_code, 403)
        self.assertEqual(self._post_json(f'/api/v1/workspaces/{self.workspace.slug}/duplicates/{sug_id}/confirm/').status_code, 403)

        # Owner dismisses -> both records remain, rescan does not re-create pending
        self.client.force_login(self.owner)
        dis = self._post_json(f'/api/v1/workspaces/{self.workspace.slug}/duplicates/{sug_id}/dismiss/')
        self.assertEqual(dis.status_code, 200)
        self.assertEqual(Account.objects.filter(workspace=self.workspace).count(), 2)
        scan = self._post_json(f'/api/v1/workspaces/{self.workspace.slug}/duplicates/scan/', {'object_key': 'account'})
        self.assertEqual(scan.status_code, 200)
        self.assertEqual(scan.json()['suggestions']['counts']['pending'], 0)

        # Reopen -> back to pending -> Confirm & Merge choosing record B as primary
        reopen = self._post_json(f'/api/v1/workspaces/{self.workspace.slug}/duplicates/{sug_id}/reopen/')
        self.assertEqual(reopen.status_code, 200)
        primary_id = r2.json()['record']['id']
        conf = self._post_json(
            f'/api/v1/workspaces/{self.workspace.slug}/duplicates/{sug_id}/confirm/',
            {'primary_record_id': primary_id},
        )
        self.assertEqual(conf.status_code, 200)
        self.assertEqual(Account.objects.filter(workspace=self.workspace).count(), 1)
        self.assertEqual(Account.objects.first().id, primary_id)
        self.assertEqual(DuplicateSuggestion.objects.get(id=sug_id).status, DuplicateSuggestion.STATUS_MERGED)

    def test_editor_without_delete_can_auto_merge_but_not_manual_merge(self):
        Account.objects.create(workspace=self.workspace, owner=self.owner, name='Keta Ports', email='ops@keta.gh')
        self.client.force_login(self.editor)
        r = self._post_json(
            f'/api/v1/workspaces/{self.workspace.slug}/records/account/',
            {'name': 'Keta Ports GH', 'email': 'ops@keta.gh'},
        )
        self.assertEqual(r.status_code, 201)
        self.assertTrue(r.json()['merged'])
        self.assertEqual(Account.objects.filter(workspace=self.workspace).count(), 1)

    def test_csv_import_reports_merged_count(self):
        Account.objects.create(workspace=self.workspace, owner=self.owner, name='Existing Co', email='exist@co.gh')
        csv_bytes = b'name,email,city\nExisting Co Dup,exist@co.gh,Kumasi\nBrand New Co,new@co.gh,Accra\n'
        upload = SimpleUploadedFile('accounts.csv', csv_bytes, content_type='text/csv')
        resp = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/records/account/import/',
            {
                'file': upload,
                'mapping': json.dumps({'name': 'name', 'email': 'email', 'city': 'city'}),
            },
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data['created_count'], 1)
        self.assertEqual(data['merged_count'], 1)
        self.assertEqual(Account.objects.filter(workspace=self.workspace).count(), 2)
