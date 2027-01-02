from types import SimpleNamespace

from django.core import mail
from django.test import TestCase, override_settings

from ..models import User, Workspace
from ..service.email_service import (
    LOGO_ASSET_PATH,
    LOGO_CONTENT_ID,
    send_contact_inquiry_email,
    send_password_reset_email,
    send_verification_email,
    send_workspace_invite_email,
)


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    DEFAULT_FROM_EMAIL="noreply@jojocrm.example",
    EMAIL_HOST_USER="noreply@jojocrm.example",
    APP_BASE_URL="http://localhost:5173",
)
class TransactionalEmailBrandingTests(TestCase):
    def setUp(self):
        self.workspace = Workspace.objects.create(
            name="Kora <Industrial> & Co",
            slug="kora-industrial",
            business_type="general_services",
        )
        self.user = User.objects.create_user(
            email="founder@kora.example",
            password="StrongPassword123!",
            workspace=self.workspace,
        )

    def _assert_branded_multipart(self, message):
        html_parts = [body for body, mime in message.alternatives if mime == "text/html"]
        self.assertEqual(len(html_parts), 1)
        html_body = html_parts[0]
        self.assertIn(f'src="cid:{LOGO_CONTENT_ID}"', html_body)
        self.assertTrue(LOGO_ASSET_PATH.is_file())

        mime = message.message()
        self.assertEqual(mime.get_content_type(), "multipart/alternative")
        related_parts = [
            part for part in mime.walk() if part.get_content_type() == "multipart/related"
        ]
        self.assertEqual(len(related_parts), 1)
        inline_logos = [
            part
            for part in related_parts[0].walk()
            if part.get_content_type() == "image/png"
            and part.get("Content-ID") == f"<{LOGO_CONTENT_ID}>"
        ]
        self.assertEqual(len(inline_logos), 1)
        self.assertIn("inline", inline_logos[0].get("Content-Disposition", ""))
        self.assertIn(
            'filename="jojocrm-logo.png"',
            inline_logos[0].get("Content-Disposition", ""),
        )
        return html_body

    def test_verification_email_has_inline_logo_cta_and_escaped_html(self):
        token = send_verification_email(self.user)
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertIn(token, msg.body)

        html_body = self._assert_branded_multipart(msg)
        self.assertIn("background-color:#2563eb", html_body)
        self.assertIn("Verify email address", html_body)
        self.assertIn(f"/verify-email?token={token}", html_body)
        self.assertIn("Kora &lt;Industrial&gt; &amp; Co", html_body)
        self.assertNotIn("Kora <Industrial>", html_body)

    def test_password_reset_email_has_inline_logo_and_cta(self):
        token = send_password_reset_email(self.user)
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertIn(token, msg.body)

        html_body = self._assert_branded_multipart(msg)
        self.assertIn("background-color:#2563eb", html_body)
        self.assertIn("Reset password", html_body)
        self.assertIn(f"/reset-password?token={token}", html_body)

    def test_workspace_invite_email_has_inline_logo_and_cta(self):
        _, token = send_workspace_invite_email(
            self.workspace,
            self.user,
            "invitee@example.com",
            enforce_cooldown=False,
        )
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertIn(token, msg.body)

        html_body = self._assert_branded_multipart(msg)
        self.assertIn("background-color:#2563eb", html_body)
        self.assertIn("Accept workspace invite", html_body)
        self.assertIn(f"/accept-invite?token={token}", html_body)

    def test_contact_inquiry_email_has_inline_logo_details_reply_to_and_xss_escaping(self):
        inquiry = SimpleNamespace(
            reference_code="INQ-TEST-1",
            full_name="Ama <script>alert(1)</script>",
            email="ama@example.com",
            company_name="Accra Trading Ltd",
            phone="+233201234567",
            business_type="retail",
            team_size="10-25",
            topic="sales",
            message="Hello\n<b>Need demo</b>",
            get_topic_display=lambda: "Sales",
        )
        send_contact_inquiry_email(inquiry, "support@jojocrm.example")
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertEqual(msg.reply_to, ["ama@example.com"])
        self.assertIn("INQ-TEST-1", msg.body)

        html_body = self._assert_branded_multipart(msg)
        self.assertIn("INQ-TEST-1", html_body)
        self.assertIn("Accra Trading Ltd", html_body)
        self.assertIn("Ama &lt;script&gt;alert(1)&lt;/script&gt;", html_body)
        self.assertIn("Hello<br />&lt;b&gt;Need demo&lt;/b&gt;", html_body)
        self.assertNotIn("<script>alert(1)</script>", html_body)
        self.assertNotIn("<b>Need demo</b>", html_body)
