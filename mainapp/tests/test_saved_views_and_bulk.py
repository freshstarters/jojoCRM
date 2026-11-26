import json
from unittest.mock import patch

from django.core import mail
from django.test import Client, TestCase, override_settings

from ..models import (
    Account,
    AuditLog,
    Contact,
    Deal,
    Lead,
    Membership,
    Role,
    SavedView,
    Tag,
    User,
    Workspace,
)
from .helpers import (
    CLEAR_GH_PAYLOAD,
    extract_token_from_email_body,
    make_mock_urlopen,
)


@override_settings(
    IPINFO_TOKEN="test-ipinfo-token",
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    DEFAULT_FROM_EMAIL="no-reply@jojocrm.example",
)
class SavedViewsAndBulkActionTests(TestCase):
    def _create_verified_workspace(
        self,
        *,
        email: str,
        workspace_name: str,
        business_type: str = "general_services",
        password: str = "StrongPass123!",
    ) -> tuple[Client, Workspace, User]:
        client = Client()
        mail.outbox.clear()
        with patch(
            "mainapp.integrations.geolocation.urllib.request.urlopen",
            return_value=make_mock_urlopen(json.dumps(CLEAR_GH_PAYLOAD).encode("utf-8")),
        ):
            res = client.post(
                "/api/v1/signup/",
                data=json.dumps(
                    {
                        "email": email,
                        "password": password,
                        "workspace_name": workspace_name,
                        "business_type": business_type,
                    }
                ),
                content_type="application/json",
                REMOTE_ADDR="154.160.1.1",
            )
        self.assertEqual(res.status_code, 201, res.content)
        token = extract_token_from_email_body(mail.outbox[-1].body)
        verify_res = client.post(
            "/api/v1/verify-email/",
            data=json.dumps({"token": token}),
            content_type="application/json",
        )
        self.assertEqual(verify_res.status_code, 200, verify_res.content)
        slug = verify_res.json()["workspace"]["slug"]
        workspace = Workspace.objects.get(slug=slug)
        user = User.objects.get(email=email.lower())
        return client, workspace, user

    def _create_member_with_role(
        self,
        workspace: Workspace,
        *,
        email: str,
        role_name: str,
        permissions: dict,
        password: str = "StrongPass123!",
    ) -> tuple[Client, User, Role]:
        role = Role.objects.create(
            workspace=workspace,
            name=role_name,
            permissions=permissions,
        )
        user = User.objects.create_user(
            username=email,
            email=email,
            password=password,
            email_verified=True,
        )
        Membership.objects.create(workspace=workspace, user=user, role=role)
        client = Client()
        with patch(
            "mainapp.integrations.geolocation.urllib.request.urlopen",
            return_value=make_mock_urlopen(json.dumps(CLEAR_GH_PAYLOAD).encode("utf-8")),
        ):
            res = client.post(
                "/api/v1/login/",
                data=json.dumps({"email": email, "password": password}),
                content_type="application/json",
                REMOTE_ADDR="154.160.1.1",
            )
        self.assertEqual(res.status_code, 200, res.content)
        return client, user, role

    def test_saved_view_crud_and_user_isolation(self):
        owner_client, workspace, owner = self._create_verified_workspace(
            email="owner-sv@example.com",
            workspace_name="SavedView Co",
        )
        staff_client, staff, _ = self._create_member_with_role(
            workspace,
            email="staff-sv@example.com",
            role_name="Sales Rep",
            permissions={
                "objects": {
                    "account": {"read": True, "create": True, "update": True, "delete": False},
                }
            },
        )

        # Owner creates a personal saved view
        create_res = owner_client.post(
            f"/api/v1/workspaces/{workspace.slug}/saved-views/account/",
            data=json.dumps(
                {
                    "name": "Accra Accounts",
                    "columns": ["name", "city", "email", "sharing", "action"],
                    "filters": {"city": "Accra"},
                    "sort_by": "name",
                    "sort_dir": "asc",
                    "is_default": True,
                    "is_shared": False,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(create_res.status_code, 201, create_res.content)
        owner_view = create_res.json()["saved_view"]
        self.assertEqual(owner_view["name"], "Accra Accounts")
        self.assertTrue(owner_view["is_default"])
        self.assertFalse(owner_view["is_shared"])

        # Staff creates their own private saved view
        staff_res = staff_client.post(
            f"/api/v1/workspaces/{workspace.slug}/saved-views/account/",
            data=json.dumps(
                {
                    "name": "Kumasi Accounts",
                    "columns": ["name", "city", "action"],
                    "filters": {"city": "Kumasi"},
                    "sort_by": "city",
                    "sort_dir": "desc",
                    "is_default": True,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(staff_res.status_code, 201, staff_res.content)
        staff_view = staff_res.json()["saved_view"]

        # Staff only sees their own private view, not owner's private view
        list_staff = staff_client.get(
            f"/api/v1/workspaces/{workspace.slug}/saved-views/account/"
        )
        self.assertEqual(list_staff.status_code, 200)
        staff_ids = [v["id"] for v in list_staff.json()["saved_views"]]
        self.assertIn(staff_view["id"], staff_ids)
        self.assertNotIn(owner_view["id"], staff_ids)

        # Staff cannot view or delete owner's private view
        detail_forbidden = staff_client.get(
            f"/api/v1/workspaces/{workspace.slug}/saved-views/account/{owner_view['id']}/"
        )
        self.assertEqual(detail_forbidden.status_code, 404)

        # Owner updates their view and shares it; staff's own view remains intact
        patch_res = owner_client.patch(
            f"/api/v1/workspaces/{workspace.slug}/saved-views/account/{owner_view['id']}/",
            data=json.dumps({"is_shared": True, "name": "Shared Accra Accounts"}),
            content_type="application/json",
        )
        self.assertEqual(patch_res.status_code, 200)
        self.assertTrue(patch_res.json()["saved_view"]["is_shared"])

        # Now staff sees both their own view and the shared view, and cannot delete owner's shared view
        list_staff_after = staff_client.get(
            f"/api/v1/workspaces/{workspace.slug}/saved-views/account/"
        )
        staff_ids_after = [v["id"] for v in list_staff_after.json()["saved_views"]]
        self.assertIn(staff_view["id"], staff_ids_after)
        self.assertIn(owner_view["id"], staff_ids_after)

        del_denied = staff_client.delete(
            f"/api/v1/workspaces/{workspace.slug}/saved-views/account/{owner_view['id']}/"
        )
        self.assertEqual(del_denied.status_code, 403)

        # Owner deletes their view; staff's view is still present
        del_ok = owner_client.delete(
            f"/api/v1/workspaces/{workspace.slug}/saved-views/account/{owner_view['id']}/"
        )
        self.assertEqual(del_ok.status_code, 200)
        self.assertTrue(SavedView.objects.filter(id=staff_view["id"]).exists())

    def test_hidden_field_stripped_from_saved_view_and_sort(self):
        owner_client, workspace, owner = self._create_verified_workspace(
            email="owner-hf@example.com",
            workspace_name="HiddenField Co",
        )
        staff_client, staff, _ = self._create_member_with_role(
            workspace,
            email="staff-hf@example.com",
            role_name="Restricted Rep",
            permissions={
                "objects": {
                    "contact": {"read": True, "create": True, "update": True, "delete": False},
                },
                "field_rights": {
                    "contact": {
                        "email": "hidden",
                        "phone": "read_only",
                    }
                },
            },
        )

        # Owner creates a shared view that includes email column, email filter, and sort_by=email
        create_res = owner_client.post(
            f"/api/v1/workspaces/{workspace.slug}/saved-views/contact/",
            data=json.dumps(
                {
                    "name": "All Contacts Shared",
                    "columns": ["name", "email", "phone", "action"],
                    "filters": {"email": "foo@bar.com"},
                    "sort_by": "email",
                    "sort_dir": "asc",
                    "is_shared": True,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(create_res.status_code, 201, create_res.content)
        shared_id = create_res.json()["saved_view"]["id"]

        # When staff fetches saved views, hidden field "email" is stripped from columns, filters, and sort_by
        staff_list = staff_client.get(
            f"/api/v1/workspaces/{workspace.slug}/saved-views/contact/"
        )
        self.assertEqual(staff_list.status_code, 200)
        sv = next(v for v in staff_list.json()["saved_views"] if v["id"] == shared_id)
        self.assertNotIn("email", sv["columns"])
        self.assertIn("name", sv["columns"])
        self.assertNotIn("email", sv["filters"])
        self.assertEqual(sv["sort_by"], "")

        # Also test server-side sorting: sorting by hidden field 'email' does not leak email ordering
        Contact.objects.create(workspace=workspace, created_by=owner, name="Zara", email="aaa@example.com")
        Contact.objects.create(workspace=workspace, created_by=owner, name="Aaron", email="zzz@example.com")

        sort_by_name = staff_client.get(
            f"/api/v1/workspaces/{workspace.slug}/records/contact/?sort_by=name&sort_dir=asc"
        )
        self.assertEqual(sort_by_name.status_code, 200)
        names = [r["name"] for r in sort_by_name.json()["results"]]
        self.assertEqual(names, ["Aaron", "Zara"])

        sort_by_hidden = staff_client.get(
            f"/api/v1/workspaces/{workspace.slug}/records/contact/?sort_by=email&sort_dir=asc"
        )
        self.assertEqual(sort_by_hidden.status_code, 200)
        # Should ignore hidden email sort and fall back to default ordering (not aaa before zzz if default differs)
        for rec in sort_by_hidden.json()["results"]:
            self.assertNotIn("email", rec)

    def test_bulk_actions_permissions_audit_and_partial_skip(self):
        owner_client, workspace, owner = self._create_verified_workspace(
            email="owner-bulk@example.com",
            workspace_name="Bulk Co",
        )
        staff_client, staff, _ = self._create_member_with_role(
            workspace,
            email="staff-bulk@example.com",
            role_name="Lead Editor",
            permissions={
                "objects": {
                    "lead": {"read": True, "create": True, "update": True, "delete": False},
                    "tag": {"read": True, "create": True, "update": True, "delete": False},
                }
            },
        )

        lead1 = Lead.objects.create(workspace=workspace, created_by=staff, name="Lead One", status="New")
        lead2 = Lead.objects.create(workspace=workspace, created_by=staff, name="Lead Two", status="New")
        private_lead = Lead.objects.create(
            workspace=workspace,
            created_by=owner,
            name="Owner Private Lead",
            status="New",
            visibility="private",
        )
        vip_tag = Tag.objects.create(workspace=workspace, created_by=owner, name="VIP", color="emerald")

        # Staff runs bulk status update across lead1, lead2, and private_lead (should update 2, skip 1)
        bulk_status_res = staff_client.post(
            f"/api/v1/workspaces/{workspace.slug}/records/lead/bulk-action/",
            data=json.dumps(
                {
                    "action": "set_status",
                    "record_ids": [lead1.id, lead2.id, private_lead.id],
                    "payload": {"status": "Qualified"},
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(bulk_status_res.status_code, 200, bulk_status_res.content)
        body = bulk_status_res.json()
        self.assertEqual(body["updated_count"], 2)
        self.assertEqual(body["skipped_count"], 1)

        lead1.refresh_from_db()
        lead2.refresh_from_db()
        private_lead.refresh_from_db()
        self.assertEqual(lead1.status, "Qualified")
        self.assertEqual(lead2.status, "Qualified")
        self.assertEqual(private_lead.status, "New")

        # Audit log recorded for updated leads
        self.assertEqual(
            AuditLog.objects.filter(
                workspace=workspace,
                object_type="lead",
                action=AuditLog.ACTION_UPDATED,
                object_id__in=[str(lead1.id), str(lead2.id)],
            ).count(),
            2,
        )

        # Staff runs bulk add_tags
        bulk_tag_res = staff_client.post(
            f"/api/v1/workspaces/{workspace.slug}/records/lead/bulk-action/",
            data=json.dumps(
                {
                    "action": "add_tags",
                    "record_ids": [lead1.id, lead2.id],
                    "payload": {"tag_ids": [vip_tag.id]},
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(bulk_tag_res.status_code, 200, bulk_tag_res.content)
        self.assertEqual(bulk_tag_res.json()["updated_count"], 2)

        # Staff cannot run bulk delete because role lacks delete permission
        bulk_del_denied = staff_client.post(
            f"/api/v1/workspaces/{workspace.slug}/records/lead/bulk-action/",
            data=json.dumps(
                {
                    "action": "delete",
                    "record_ids": [lead1.id],
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(bulk_del_denied.status_code, 403)

        # Owner can run bulk delete
        bulk_del_ok = owner_client.post(
            f"/api/v1/workspaces/{workspace.slug}/records/lead/bulk-action/",
            data=json.dumps(
                {
                    "action": "delete",
                    "record_ids": [lead1.id, lead2.id],
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(bulk_del_ok.status_code, 200, bulk_del_ok.content)
        self.assertEqual(bulk_del_ok.json()["updated_count"], 2)
        self.assertFalse(Lead.objects.filter(id__in=[lead1.id, lead2.id]).exists())

    def test_global_search_commands_and_quick_create_shortcuts(self):
        owner_client, workspace, owner = self._create_verified_workspace(
            email="owner-gs@example.com",
            workspace_name="GlobalSearch Co",
        )
        staff_client, staff, _ = self._create_member_with_role(
            workspace,
            email="staff-gs@example.com",
            role_name="Read Only Contact Viewer",
            permissions={
                "objects": {
                    "contact": {"read": True, "create": False, "update": False, "delete": False},
                    "account": {"read": True, "create": True, "update": False, "delete": False},
                },
                "audit_log_read": False,
            },
        )

        # Owner gets commands including Audit Log and zero-match quick_create shortcuts with email prefill
        owner_search = owner_client.get(
            f"/api/v1/workspaces/{workspace.slug}/search/?q=newclient@example.com"
        )
        self.assertEqual(owner_search.status_code, 200, owner_search.content)
        owner_data = owner_search.json()
        cmd_ids = [c["id"] for c in owner_data["commands"]]
        self.assertIn("nav_dashboard", cmd_ids)
        self.assertIn("nav_deals_board", cmd_ids)
        self.assertIn("nav_audit", cmd_ids)

        qc_objects = {q["object_key"]: q for q in owner_data["quick_create"]}
        self.assertIn("contact", qc_objects)
        self.assertEqual(qc_objects["contact"]["prefill"].get("email"), "newclient@example.com")

        # Staff without contact.create does NOT get contact quick_create, but gets account quick_create with phone prefill
        staff_search = staff_client.get(
            f"/api/v1/workspaces/{workspace.slug}/search/?q=0244123456"
        )
        self.assertEqual(staff_search.status_code, 200, staff_search.content)
        staff_data = staff_search.json()
        staff_cmd_ids = [c["id"] for c in staff_data["commands"]]
        self.assertIn("nav_dashboard", staff_cmd_ids)
        self.assertNotIn("nav_deals_board", staff_cmd_ids)

        staff_qc_objects = {q["object_key"]: q for q in staff_data["quick_create"]}
        self.assertNotIn("contact", staff_qc_objects)
        self.assertIn("account", staff_qc_objects)
        self.assertEqual(staff_qc_objects["account"]["prefill"].get("phone"), "0244123456")
