import json
from decimal import Decimal

from django.test import TestCase

from ..catalog import BUSINESS_TYPES
from ..models import (
    Account,
    Asset,
    Contact,
    Invoice,
    Property,
    Shipment,
    User,
    Vehicle,
    Workspace,
)
from ..service.bulk_action_service import execute_bulk_action
from ..service.catalog_service import OBJECT_MODEL_NAMES, initialize_workspace_catalog
from ..service.crm_service import CRM_MODELS_BY_KEY
from ..service.demo_seed_service import DemoSeedContext
from ..service.duplicate_service import merge_crm_records
from ..service.pack_objects_seed_service import seed_pack_objects_batch1
from ..service.role_service import S2_4_CONFIGURABLE_OBJECT_KEYS, ensure_workspace_default_roles
from ..service.search_service import SEARCH_SPEC_BY_KEY


def _make_ws(business_type='transport_logistics_storage', slug='ops-s77-b3'):
    ws = Workspace.objects.create(
        name=f'Test {slug}',
        slug=slug,
        business_type=business_type,
        contact_label='Contact',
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


class S77Batch3OpsAssetsTests(TestCase):
    def _post_json(self, path, data):
        return self.client.post(path, data=json.dumps(data), content_type='application/json')

    def test_vehicle_property_asset_crud_assignee_reverse_links_and_merge(self):
        ws, owner, staff, owner_role, staff_role = _make_ws('energy_fuel', 'energy-b3')
        self.client.force_login(owner)
        acc = Account.objects.create(workspace=ws, owner=owner, created_by=owner, name='Gold Coast Energy')
        con = Contact.objects.create(workspace=ws, owner=owner, created_by=owner, name='Kojo Asante', account=acc)
        inv = Invoice.objects.create(
            workspace=ws, owner=owner, created_by=owner,
            invoice_number='INV-B3-1', account=acc,
            issue_date='2026-12-01', due_date='2026-12-31',
        )
        shp = Shipment.objects.create(
            workspace=ws, owner=owner, created_by=owner,
            reference='SHP-B3-1', invoice=inv, account=acc,
        )

        # Duplicate registration_number allowed on Vehicle
        v1 = self._post_json(
            f'/api/v1/workspaces/{ws.slug}/records/vehicle/',
            {'name': 'Tanker 1', 'registration_number': 'GT-999-24', 'vehicle_type': 'Tanker', 'contact_id': con.id, 'assignee_id': staff.id},
        )
        self.assertEqual(v1.status_code, 201, v1.content)
        self.assertEqual(v1.json()['record']['account_id'], acc.id)
        self.assertEqual(v1.json()['record']['assignee_id'], staff.id)
        v2 = self._post_json(
            f'/api/v1/workspaces/{ws.slug}/records/vehicle/',
            {'name': 'Tanker 2', 'registration_number': 'GT-999-24'},
        )
        self.assertEqual(v2.status_code, 201, v2.content)

        # Duplicate serial_number allowed on Asset
        a1 = self._post_json(
            f'/api/v1/workspaces/{ws.slug}/records/asset/',
            {'name': 'Pump Alpha', 'serial_number': 'SN-DUP', 'value': '12000.00', 'account_id': acc.id, 'contact_id': con.id},
        )
        self.assertEqual(a1.status_code, 201, a1.content)
        a2 = self._post_json(
            f'/api/v1/workspaces/{ws.slug}/records/asset/',
            {'name': 'Pump Beta', 'serial_number': 'SN-DUP'},
        )
        self.assertEqual(a2.status_code, 201, a2.content)

        # Property on construction_real_estate
        cws, cowner, cstaff, _, _ = _make_ws('construction_real_estate', 'const-b3')
        self.client.force_login(cowner)
        prop = self._post_json(
            f'/api/v1/workspaces/{cws.slug}/records/property/',
            {'name': 'Ridge Office Block', 'city': 'Accra', 'property_type': 'Commercial', 'assignee_id': cstaff.id},
        )
        self.assertEqual(prop.status_code, 201, prop.content)
        self.assertEqual(prop.json()['record']['assignee_id'], cstaff.id)

        # Bulk set_assignee works on Asset
        self.client.force_login(owner)
        bulk_res = execute_bulk_action(
            ws, owner, 'asset', action='set_assignee',
            raw_record_ids=[a1.json()['record']['id'], a2.json()['record']['id']],
            payload={'assignee_id': staff.id},
        )
        self.assertEqual(bulk_res['updated_count'], 2)

        # Bidirectional reverse links on Account, Contact, and Invoice
        acc_detail = self.client.get(f'/api/v1/workspaces/{ws.slug}/records/account/{acc.id}/').json()['record']
        self.assertIn('shipments', acc_detail['linked_records'])
        self.assertIn('vehicles', acc_detail['linked_records'])
        self.assertIn('assets', acc_detail['linked_records'])

        con_detail = self.client.get(f'/api/v1/workspaces/{ws.slug}/records/contact/{con.id}/').json()['record']
        self.assertIn('vehicles', con_detail['linked_records'])
        self.assertIn('assets', con_detail['linked_records'])

        inv_detail = self.client.get(f'/api/v1/workspaces/{ws.slug}/records/invoice/{inv.id}/').json()['record']
        self.assertIn('shipments', inv_detail['linked_records'])
        self.assertEqual(inv_detail['linked_records']['shipments'][0]['id'], shp.id)

        # Account & Contact duplicate merges reparent Vehicle & Asset
        acc2 = Account.objects.create(workspace=ws, owner=owner, created_by=owner, name='Gold Coast Primary')
        merge_crm_records(ws, owner, 'account', acc2, [acc], match_reasons=['exact_name'], mode='manual')
        self.assertEqual(Vehicle.objects.filter(account=acc2).count(), 1)
        self.assertEqual(Asset.objects.filter(account=acc2).count(), 1)

        con2 = Contact.objects.create(workspace=ws, owner=owner, created_by=owner, name='Kojo Primary', account=acc2)
        merge_crm_records(ws, owner, 'contact', con2, [con], match_reasons=['exact_name'], mode='manual')
        self.assertEqual(Vehicle.objects.filter(contact=con2).count(), 1)
        self.assertEqual(Asset.objects.filter(contact=con2).count(), 1)

        # Idempotent demo seed
        ctx = DemoSeedContext(
            workspace=ws, business_type=None, owner=owner, staff=staff,
            coordinator=None, owner_role=owner_role, staff_role=staff_role,
            custom_role=None, enabled_tables={'vehicle', 'asset'},
            accounts=[acc2], contacts=[con2], leads=[], deals=[], jobs=[],
            appointments=[], visits=[], tickets=[], reset=False,
        )
        first = seed_pack_objects_batch1(ctx)
        self.assertGreater(first['vehicles'], 0)
        self.assertGreater(first['assets'], 0)
        second = seed_pack_objects_batch1(ctx)
        self.assertEqual(second['vehicles'], 0)
        self.assertEqual(second['assets'], 0)

    def test_all_20_business_types_pack_parity(self):
        self.assertEqual(len(BUSINESS_TYPES), 20)
        for bt in BUSINESS_TYPES:
            for obj_key in bt.pack_objects:
                self.assertIn(obj_key, OBJECT_MODEL_NAMES, f'{bt.key}: {obj_key} missing from OBJECT_MODEL_NAMES')
                if obj_key in ('line_item', 'inventory'):
                    continue
                self.assertIn(obj_key, S2_4_CONFIGURABLE_OBJECT_KEYS, f'{bt.key}: {obj_key} missing from S2_4_CONFIGURABLE_OBJECT_KEYS')
                self.assertIn(obj_key, CRM_MODELS_BY_KEY, f'{bt.key}: {obj_key} missing from CRM_MODELS_BY_KEY')
                self.assertIn(obj_key, SEARCH_SPEC_BY_KEY, f'{bt.key}: {obj_key} missing from SEARCH_SPEC_BY_KEY')

        # Spot-check live 200 API response across ALL 10 new objects via Education + Retail + Energy + Construction
        edu_ws, edu_owner, _, _, _ = _make_ws('education', 'parity-edu')
        self.client.force_login(edu_owner)
        for key in ('program', 'enrollment', 'membership'):
            self.assertEqual(self.client.get(f'/api/v1/workspaces/{edu_ws.slug}/records/{key}/').status_code, 200)

        ret_ws, ret_owner, _, _, _ = _make_ws('retail_trading', 'parity-ret')
        self.client.force_login(ret_owner)
        for key in ('supplier', 'purchase', 'shipment'):
            self.assertEqual(self.client.get(f'/api/v1/workspaces/{ret_ws.slug}/records/{key}/').status_code, 200)

        eng_ws, eng_owner, _, _, _ = _make_ws('energy_fuel', 'parity-eng')
        self.client.force_login(eng_owner)
        for key in ('vehicle', 'asset'):
            self.assertEqual(self.client.get(f'/api/v1/workspaces/{eng_ws.slug}/records/{key}/').status_code, 200)

        con_ws, con_owner, _, _, _ = _make_ws('construction_real_estate', 'parity-con')
        self.client.force_login(con_owner)
        self.assertEqual(self.client.get(f'/api/v1/workspaces/{con_ws.slug}/records/property/').status_code, 200)

        hos_ws, hos_owner, _, _, _ = _make_ws('hospitality_tourism', 'parity-hos')
        self.client.force_login(hos_owner)
        self.assertEqual(self.client.get(f'/api/v1/workspaces/{hos_ws.slug}/records/booking/').status_code, 200)
