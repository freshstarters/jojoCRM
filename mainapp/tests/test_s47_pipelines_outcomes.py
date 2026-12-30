import json
from datetime import timedelta
from unittest.mock import patch

from django.test import Client, TestCase, override_settings
from django.utils import timezone

from mainapp.models import AuditLog, Deal, Pipeline, PipelineStage, Role, User, Workspace
from mainapp.tests.helpers import CLEAR_GH_PAYLOAD, make_mock_urlopen


@override_settings(
    IPINFO_TOKEN="test-token-do-not-log",
    GEO_LOOKUP_IP="",
    TRUSTED_PROXY_IPS=[],
    BYPASS_GEO_CHECK=False,
    DEBUG=False,
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    DEFAULT_FROM_EMAIL="noreply@jojocrm.example",
    EMAIL_HOST_USER="noreply@jojocrm.example",
    APP_BASE_URL="http://localhost:5173",
)
class S47PipelinesAndOutcomesTests(TestCase):
    def _create_verified_workspace(
        self,
        *,
        workspace_name="Accra Solar Works",
        business_type="general_services",
        email="owner@accrasolar.example",
    ):
        client = Client()
        with patch("mainapp.integrations.geolocation.urllib.request.urlopen") as mock_urlopen:
            mock_urlopen.return_value = make_mock_urlopen(
                json.dumps(CLEAR_GH_PAYLOAD).encode("utf-8")
            )
            res = client.post(
                "/api/v1/signup/",
                data=json.dumps(
                    {
                        "email": email,
                        "password": "StrongPassword123!",
                        "workspace_name": workspace_name,
                        "privacy_terms_accepted": True,
                        "business_type": business_type,
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(res.status_code, 201)
        user = User.objects.get(email=email)
        user.email_verified = True
        user.email_verified_at = timezone.now()
        user.save(update_fields=["email_verified", "email_verified_at"])
        login_res = client.post(
            "/api/v1/login/",
            data=json.dumps({"email": email, "password": "StrongPassword123!"}),
            content_type="application/json",
        )
        self.assertEqual(login_res.status_code, 200)
        workspace = Workspace.objects.get(slug=res.json()["workspace"]["slug"])
        return client, workspace, user

    def test_multi_pipeline_crud_default_switch_and_delete_guards(self):
        client, workspace, _owner = self._create_verified_workspace()
        slug = workspace.slug

        # List initially has 1 default pipeline
        list_res = client.get(f"/api/v1/workspaces/{slug}/pipelines/")
        self.assertEqual(list_res.status_code, 200)
        list_data = list_res.json()
        self.assertEqual(len(list_data["pipelines"]), 1)
        default_id = list_data["default_pipeline_id"]

        # Cannot delete the sole default pipeline
        del_only = client.delete(
            f"/api/v1/workspaces/{slug}/pipelines/{default_id}/",
            data=json.dumps({}),
            content_type="application/json",
        )
        self.assertEqual(del_only.status_code, 400)

        # Create second pipeline "Renewals"
        create_res = client.post(
            f"/api/v1/workspaces/{slug}/pipelines/",
            data=json.dumps({"name": "Renewals"}),
            content_type="application/json",
        )
        self.assertEqual(create_res.status_code, 201)
        renewals_id = create_res.json()["pipeline"]["id"]
        self.assertFalse(create_res.json()["pipeline"]["is_default"])
        self.assertEqual(
            [(s["name"], s["outcome"]) for s in create_res.json()["stages"]],
            [
                ("New", "open"),
                ("Qualified", "open"),
                ("Proposal", "open"),
                ("Won", "won"),
                ("Lost", "lost"),
            ],
        )

        # Duplicate pipeline name rejected
        dup_res = client.post(
            f"/api/v1/workspaces/{slug}/pipelines/",
            data=json.dumps({"name": "renewals"}),
            content_type="application/json",
        )
        self.assertEqual(dup_res.status_code, 400)

        # Create a deal on Renewals
        deal_res = client.post(
            f"/api/v1/workspaces/{slug}/records/deal/",
            data=json.dumps(
                {
                    "title": "Annual Maintenance Renewal",
                    "amount": "18000.00",
                    "pipeline_id": renewals_id,
                    "stage": "Proposal",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(deal_res.status_code, 201)
        deal_id = deal_res.json()["record"]["id"]
        self.assertEqual(deal_res.json()["record"]["pipeline_id"], renewals_id)
        self.assertEqual(deal_res.json()["record"]["pipeline_name"], "Renewals")

        # Deleting Renewals without moving deals is blocked
        del_blocked = client.delete(
            f"/api/v1/workspaces/{slug}/pipelines/{renewals_id}/",
            data=json.dumps({}),
            content_type="application/json",
        )
        self.assertEqual(del_blocked.status_code, 400)

        # Cannot delete default pipeline even when second pipeline exists
        del_default = client.delete(
            f"/api/v1/workspaces/{slug}/pipelines/{default_id}/",
            data=json.dumps({}),
            content_type="application/json",
        )
        self.assertEqual(del_default.status_code, 400)

        # Set Renewals as default, then set Sales Pipeline back as default
        set_def = client.post(
            f"/api/v1/workspaces/{slug}/pipelines/{renewals_id}/set-default/"
        )
        self.assertEqual(set_def.status_code, 200)
        self.assertTrue(set_def.json()["pipeline"]["is_default"])

        set_back = client.post(
            f"/api/v1/workspaces/{slug}/pipelines/{default_id}/set-default/"
        )
        self.assertEqual(set_back.status_code, 200)

        # Delete Renewals and move its deal to default pipeline's Qualified stage
        default_detail = client.get(f"/api/v1/workspaces/{slug}/pipelines/{default_id}/").json()
        qualified_stage = next(s for s in default_detail["stages"] if s["name"] == "Qualified")
        del_ok = client.delete(
            f"/api/v1/workspaces/{slug}/pipelines/{renewals_id}/",
            data=json.dumps(
                {
                    "move_to_pipeline_id": default_id,
                    "move_to_stage_id": qualified_stage["id"],
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(del_ok.status_code, 200)
        self.assertEqual(del_ok.json()["moved_deals_count"], 1)
        deal = Deal.objects.get(id=deal_id)
        self.assertEqual(deal.pipeline_id, default_id)
        self.assertEqual(deal.pipeline_stage_id, qualified_stage["id"])

    def test_lead_conversion_to_second_pipeline_and_board_isolation(self):
        client, workspace, _owner = self._create_verified_workspace()
        slug = workspace.slug

        renewals_res = client.post(
            f"/api/v1/workspaces/{slug}/pipelines/",
            data=json.dumps({"name": "Renewals"}),
            content_type="application/json",
        )
        renewals_id = renewals_res.json()["pipeline"]["id"]
        # Add custom stage to Renewals
        add_st = client.post(
            f"/api/v1/workspaces/{slug}/pipelines/{renewals_id}/stages/",
            data=json.dumps({"name": "Terms Sent", "tone": "indigo", "outcome": "open"}),
            content_type="application/json",
        )
        self.assertEqual(add_st.status_code, 201)

        lead_res = client.post(
            f"/api/v1/workspaces/{slug}/records/lead/",
            data=json.dumps({"name": "Kofi Mensah", "company": "Tema Logistics"}),
            content_type="application/json",
        )
        lead_id = lead_res.json()["record"]["id"]

        preview = client.get(
            f"/api/v1/workspaces/{slug}/records/lead/{lead_id}/conversion-preview/"
        ).json()
        self.assertEqual(len(preview["pipelines"]), 2)
        self.assertIn("Renewals", [p["name"] for p in preview["pipelines"]])

        convert_res = client.post(
            f"/api/v1/workspaces/{slug}/records/lead/{lead_id}/convert/",
            data=json.dumps(
                {
                    "deal_pipeline_id": renewals_id,
                    "deal_stage": "Terms Sent",
                    "deal_amount": "45000.00",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(convert_res.status_code, 200)
        converted_deal = convert_res.json()["deal"]
        self.assertEqual(converted_deal["pipeline_id"], renewals_id)
        self.assertEqual(converted_deal["stage"], "Terms Sent")

        # Default board does NOT show the Renewals deal; Renewals board DOES
        default_board = client.get(f"/api/v1/workspaces/{slug}/deals/board/").json()
        self.assertEqual(default_board["total_count"], 0)

        renewals_board = client.get(
            f"/api/v1/workspaces/{slug}/deals/board/?pipeline_id={renewals_id}"
        ).json()
        self.assertEqual(renewals_board["pipeline"]["id"], renewals_id)
        self.assertEqual(renewals_board["total_count"], 1)
        terms_col = next(s for s in renewals_board["stages"] if s["name"] == "Terms Sent")
        self.assertEqual(terms_col["deal_count"], 1)

    def test_custom_outcome_stages_closed_at_analytics_and_permissions(self):
        client, workspace, owner = self._create_verified_workspace()
        slug = workspace.slug
        pipe_id = client.get(f"/api/v1/workspaces/{slug}/pipelines/").json()["default_pipeline_id"]
        stages = client.get(f"/api/v1/workspaces/{slug}/pipelines/{pipe_id}/").json()["stages"]

        won_stage = next(s for s in stages if s["name"] == "Won")
        lost_stage = next(s for s in stages if s["name"] == "Lost")

        # Rename Won -> "Signed & Active" and Lost -> "Disqualified" while preserving outcomes
        self.assertEqual(
            client.patch(
                f"/api/v1/workspaces/{slug}/pipelines/{pipe_id}/stages/{won_stage['id']}/",
                data=json.dumps({"name": "Signed & Active"}),
                content_type="application/json",
            ).status_code,
            200,
        )
        self.assertEqual(
            client.patch(
                f"/api/v1/workspaces/{slug}/pipelines/{pipe_id}/stages/{lost_stage['id']}/",
                data=json.dumps({"name": "Disqualified"}),
                content_type="application/json",
            ).status_code,
            200,
        )

        # Cannot change sole Won stage outcome to open
        self.assertEqual(
            client.patch(
                f"/api/v1/workspaces/{slug}/pipelines/{pipe_id}/stages/{won_stage['id']}/",
                data=json.dumps({"outcome": "open"}),
                content_type="application/json",
            ).status_code,
            400,
        )

        # Create 3 deals: 1 open, 1 won (with reason), 1 lost (with reason)
        d1 = client.post(
            f"/api/v1/workspaces/{slug}/records/deal/",
            data=json.dumps({"title": "Open Deal", "amount": "50000.00", "stage": "Proposal"}),
            content_type="application/json",
        ).json()["record"]
        d2 = client.post(
            f"/api/v1/workspaces/{slug}/records/deal/",
            data=json.dumps({"title": "Won Deal", "amount": "30000.00", "stage": "Qualified"}),
            content_type="application/json",
        ).json()["record"]
        d3 = client.post(
            f"/api/v1/workspaces/{slug}/records/deal/",
            data=json.dumps({"title": "Lost Deal", "amount": "20000.00", "stage": "New"}),
            content_type="application/json",
        ).json()["record"]

        # Move d2 to Signed & Active (won) and d3 to Disqualified (lost)
        r2 = client.patch(
            f"/api/v1/workspaces/{slug}/records/deal/{d2['id']}/",
            data=json.dumps(
                {"stage": "Signed & Active", "close_reason": "Product Fit"}
            ),
            content_type="application/json",
        )
        self.assertEqual(r2.status_code, 200)
        self.assertIsNotNone(r2.json()["record"]["closed_at"])
        self.assertEqual(r2.json()["record"]["close_reason"], "Product Fit")
        self.assertEqual(r2.json()["record"]["stage_outcome"], "won")

        r3 = client.patch(
            f"/api/v1/workspaces/{slug}/records/deal/{d3['id']}/",
            data=json.dumps({"stage": "Disqualified", "close_reason": "Price"}),
            content_type="application/json",
        )
        self.assertEqual(r3.status_code, 200)
        self.assertIsNotNone(r3.json()["record"]["closed_at"])
        self.assertEqual(r3.json()["record"]["stage_outcome"], "lost")

        # Adjust created_at on d2 to 4 days earlier for predictable cycle velocity check
        Deal.objects.filter(id=d2["id"]).update(
            created_at=timezone.now() - timedelta(days=4)
        )

        # Dashboard separates open_pipeline_value from won_revenue and lost_revenue
        dash = client.get(f"/api/v1/workspaces/{slug}/dashboard/").json()
        ds = dash["deal_summary"]
        self.assertEqual(ds["open_pipeline_value"], "50000.00")
        self.assertEqual(ds["won_revenue"], "30000.00")
        self.assertEqual(ds["lost_revenue"], "20000.00")
        self.assertEqual(ds["open_count"], 1)
        self.assertEqual(ds["won_count"], 1)
        self.assertEqual(ds["lost_count"], 1)
        self.assertEqual(ds["win_rate"], 50)
        self.assertEqual(ds["cycle_velocity"]["closed_count"], 2)
        self.assertGreaterEqual(ds["cycle_velocity"]["avg_days"], 1.5)
        self.assertEqual(ds["win_loss_reasons"]["won"][0]["reason"], "Product Fit")
        self.assertEqual(ds["win_loss_reasons"]["lost"][0]["reason"], "Price")

        # Funnel checks
        funnel = ds["pipeline_funnels"][0]
        self.assertEqual(len(funnel["steps"]), 4)  # New, Qualified, Proposal, Signed & Active
        self.assertEqual(funnel["steps"][0]["cumulative_count"], 2)  # Open (Proposal) + Won

        # Re-open d2 back to Proposal -> clears closed_at and close_reason
        reopen = client.patch(
            f"/api/v1/workspaces/{slug}/records/deal/{d2['id']}/",
            data=json.dumps({"stage": "Proposal"}),
            content_type="application/json",
        )
        self.assertEqual(reopen.status_code, 200)
        self.assertIsNone(reopen.json()["record"]["closed_at"])
        self.assertEqual(reopen.json()["record"]["close_reason"], "")
        self.assertEqual(reopen.json()["record"]["stage_outcome"], "open")
