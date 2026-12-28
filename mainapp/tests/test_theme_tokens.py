from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils import timezone

from mainapp.models import AuditLog, Role, User, Workspace
from mainapp.service.catalog_service import initialize_workspace_catalog
from mainapp.service.role_service import ensure_workspace_default_roles

VALID_PNG_BYTES = (
    b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
    b'\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00'
    b'\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82'
)


class ThemeTokensTests(TestCase):
    def setUp(self):
        self.workspace = Workspace.objects.create(
            name='Theme Test Co',
            slug='theme-test-co',
            business_type='general_services',
        )
        initialize_workspace_catalog(self.workspace, 'general_services')
        self.owner = User.objects.create_user(
            email='owner@theme.test',
            workspace=self.workspace,
            password='Password123!',
            email_verified=True,
            email_verified_at=timezone.now(),
        )
        self.workspace.created_by = self.owner
        self.workspace.save(update_fields=['created_by'])
        self.owner_role, self.staff_role = ensure_workspace_default_roles(self.workspace)
        self.owner.refresh_from_db()

        self.staff = User.objects.create_user(
            email='staff@theme.test',
            workspace=self.workspace,
            password='Password123!',
            email_verified=True,
            email_verified_at=timezone.now(),
            role=self.staff_role,
        )

        self.theme_role = Role.objects.create(
            workspace=self.workspace,
            name='Brand Manager',
            theme_and_layouts=True,
        )
        self.brand_editor = User.objects.create_user(
            email='brand@theme.test',
            workspace=self.workspace,
            password='Password123!',
            email_verified=True,
            email_verified_at=timezone.now(),
            role=self.theme_role,
        )

    def test_personal_appearance_isolation_and_precedence(self):
        # Brand editor sets workspace custom primary color and dark mode
        self.client.force_login(self.brand_editor)
        res = self.client.patch(
            f'/api/v1/workspaces/{self.workspace.slug}/theme/',
            data={
                'mode': 'light',
                'primary_color': '#1E40AF',
                'accent_color': '#0284C7',
                'surface_color': '#E2E8F0',
                'font_key': 'jakarta',
            },
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['effective']['primary_color'], '#1E40AF')

        # Staff sets personal dark mode + emerald accent + system font
        self.client.force_login(self.staff)
        res_personal = self.client.patch(
            f'/api/v1/workspaces/{self.workspace.slug}/theme/personal/',
            data={
                'mode': 'dark',
                'accent_preset': 'emerald',
                'font_key': 'system',
            },
            content_type='application/json',
        )
        self.assertEqual(res_personal.status_code, 200)
        staff_effective = res_personal.json()['effective']
        self.assertEqual(staff_effective['mode'], 'dark')
        self.assertEqual(staff_effective['accent_preset'], 'emerald')
        self.assertEqual(staff_effective['font_key'], 'system')
        # Personal accent preset overrides workspace custom primary/accent for staff's view
        self.assertEqual(staff_effective['primary_color'], '')
        self.assertEqual(staff_effective['surface_color'], '#E2E8F0')

        # Owner's view is unaffected by staff's personal preferences
        self.client.force_login(self.owner)
        res_owner = self.client.get(f'/api/v1/workspaces/{self.workspace.slug}/theme/')
        self.assertEqual(res_owner.status_code, 200)
        owner_effective = res_owner.json()['effective']
        self.assertEqual(owner_effective['mode'], 'light')
        self.assertEqual(owner_effective['font_key'], 'jakarta')
        self.assertEqual(owner_effective['primary_color'], '#1E40AF')

        # Staff clears personal accent -> returns to workspace custom primary color
        self.client.force_login(self.staff)
        res_clear = self.client.patch(
            f'/api/v1/workspaces/{self.workspace.slug}/theme/personal/',
            data={'accent_preset': ''},
            content_type='application/json',
        )
        self.assertEqual(res_clear.status_code, 200)
        self.assertEqual(res_clear.json()['effective']['primary_color'], '#1E40AF')

    def test_theme_and_layouts_permission_enforced(self):
        self.client.force_login(self.staff)
        res = self.client.patch(
            f'/api/v1/workspaces/{self.workspace.slug}/theme/',
            data={'primary_color': '#059669'},
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 403)

        logo_file = SimpleUploadedFile('logo.png', VALID_PNG_BYTES, content_type='image/png')
        res_logo = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/theme/logo/',
            data={'logo': logo_file},
        )
        self.assertEqual(res_logo.status_code, 403)

    def test_pasted_css_rejected_in_color_and_font_controls(self):
        self.client.force_login(self.brand_editor)

        bad_colors = [
            'var(--brand-primary)',
            'rgb(255, 0, 0)',
            '#2563eb; background: url(https://evil.test)',
            'red !important',
            '#fff',
        ]
        for bad in bad_colors:
            res = self.client.patch(
                f'/api/v1/workspaces/{self.workspace.slug}/theme/',
                data={'primary_color': bad},
                content_type='application/json',
            )
            self.assertEqual(res.status_code, 400, msg=f'Expected 400 for {bad!r}')

        bad_fonts = [
            'Comic Sans MS, cursive',
            '"Inter", sans-serif; color: red',
            'url(https://evil.test/font.woff2)',
        ]
        for bad_font in bad_fonts:
            res = self.client.patch(
                f'/api/v1/workspaces/{self.workspace.slug}/theme/',
                data={'font_key': bad_font},
                content_type='application/json',
            )
            self.assertEqual(res.status_code, 400, msg=f'Expected 400 for {bad_font!r}')

        # Also rejected on personal appearance endpoint
        self.client.force_login(self.staff)
        res_personal = self.client.patch(
            f'/api/v1/workspaces/{self.workspace.slug}/theme/personal/',
            data={'font_key': 'Comic Sans MS; color: red'},
            content_type='application/json',
        )
        self.assertEqual(res_personal.status_code, 400)

    def test_logo_upload_serve_and_delete_and_svg_rejected(self):
        self.client.force_login(self.brand_editor)

        # SVG rejected
        svg_file = SimpleUploadedFile(
            'evil.svg',
            b'<svg xmlns="http://www.w3.org/2000/svg"><style>body{display:none}</style></svg>',
            content_type='image/svg+xml',
        )
        res_svg = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/theme/logo/',
            data={'logo': svg_file},
        )
        self.assertEqual(res_svg.status_code, 400)

        # Valid PNG uploaded
        png_file = SimpleUploadedFile('brand.png', VALID_PNG_BYTES, content_type='image/png')
        res_upload = self.client.post(
            f'/api/v1/workspaces/{self.workspace.slug}/theme/logo/',
            data={'logo': png_file},
        )
        self.assertEqual(res_upload.status_code, 200)
        body = res_upload.json()
        self.assertTrue(body['workspace_theme']['has_logo'])
        self.assertTrue(body['effective']['has_logo'])
        self.assertIn('/theme/logo/', body['effective']['logo_url'])

        # Serve logo
        res_get = self.client.get(f'/api/v1/workspaces/{self.workspace.slug}/theme/logo/')
        self.assertEqual(res_get.status_code, 200)
        self.assertEqual(res_get['Content-Type'], 'image/png')
        self.assertEqual(res_get['X-Content-Type-Options'], 'nosniff')
        self.assertEqual(res_get.content, VALID_PNG_BYTES)

        # Workspace detail includes theme bundle
        res_detail = self.client.get(f'/api/v1/workspaces/{self.workspace.slug}/')
        self.assertEqual(res_detail.status_code, 200)
        self.assertTrue(res_detail.json()['theme']['effective']['has_logo'])

        # Delete logo
        res_del = self.client.delete(f'/api/v1/workspaces/{self.workspace.slug}/theme/logo/')
        self.assertEqual(res_del.status_code, 200)
        self.assertFalse(res_del.json()['workspace_theme']['has_logo'])

        res_get_after = self.client.get(f'/api/v1/workspaces/{self.workspace.slug}/theme/logo/')
        self.assertEqual(res_get_after.status_code, 404)

        self.assertTrue(
            AuditLog.objects.filter(
                workspace=self.workspace,
                object_type='workspace_theme',
            ).exists()
        )

    def test_preset_theme_and_reset(self):
        self.client.force_login(self.owner)
        res = self.client.patch(
            f'/api/v1/workspaces/{self.workspace.slug}/theme/',
            data={'preset_key': 'emerald_ops'},
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 200)
        ws_theme = res.json()['workspace_theme']
        self.assertEqual(ws_theme['preset_key'], 'emerald_ops')
        self.assertEqual(ws_theme['primary_color'], '#059669')
        self.assertEqual(ws_theme['font_key'], 'jakarta')

        res_reset = self.client.patch(
            f'/api/v1/workspaces/{self.workspace.slug}/theme/',
            data={'reset': True},
            content_type='application/json',
        )
        self.assertEqual(res_reset.status_code, 200)
        self.assertEqual(res_reset.json()['workspace_theme']['preset_key'], 'default_blue')
        self.assertEqual(res_reset.json()['workspace_theme']['primary_color'], '#2563EB')

    def test_user_avatar_upload_get_delete_and_svg_rejection(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        self.client.force_login(self.staff)
        svg = SimpleUploadedFile('evil.svg', b'<svg onload="alert(1)"></svg>', content_type='image/svg+xml')
        bad = self.client.post('/api/v1/account/avatar/', {'avatar': svg})
        self.assertEqual(bad.status_code, 400)

        too_big = SimpleUploadedFile('huge.png', b'\x89PNG\r\n\x1a\n' + (b'\x00' * (2 * 1024 * 1024 + 1)), content_type='image/png')
        oversize_res = self.client.post('/api/v1/account/avatar/', {'avatar': too_big})
        self.assertEqual(oversize_res.status_code, 400)

        png_bytes = b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15c4'
        good = SimpleUploadedFile('me.png', png_bytes, content_type='image/png')
        up = self.client.post('/api/v1/account/avatar/', {'avatar': good})
        self.assertEqual(up.status_code, 200)
        self.assertTrue(up.json()['avatar_url'].startswith('/api/v1/account/avatar/'))
        self.assertEqual(up.json()['user']['avatar_url'], up.json()['avatar_url'])

        got = self.client.get('/api/v1/account/avatar/')
        self.assertEqual(got.status_code, 200)
        self.assertEqual(got['Content-Type'], 'image/png')

        self.client.force_login(self.owner)
        member_av = self.client.get(f'/api/v1/workspaces/{self.workspace.slug}/members/{self.staff.id}/avatar/')
        self.assertEqual(member_av.status_code, 200)

        self.client.force_login(self.staff)
        deleted = self.client.delete('/api/v1/account/avatar/')
        self.assertEqual(deleted.status_code, 200)
        self.assertIsNone(deleted.json()['avatar_url'])
        self.assertIsNone(deleted.json()['user']['avatar_url'])
        self.assertEqual(self.client.get('/api/v1/account/avatar/').status_code, 404)

    def test_expanded_accent_presets_and_typography_presets(self):
        from mainapp.service.theme_service import ALLOWED_ACCENT_PRESETS, ALLOWED_FONTS

        self.assertEqual(len(ALLOWED_ACCENT_PRESETS), 20)
        self.assertEqual(len(ALLOWED_FONTS), 15)

        self.client.force_login(self.owner)
        for accent in ALLOWED_ACCENT_PRESETS:
            res = self.client.patch(
                f'/api/v1/workspaces/{self.workspace.slug}/theme/',
                data={'accent_preset': accent},
                content_type='application/json',
            )
            self.assertEqual(res.status_code, 200, f'accent {accent} failed')
            self.assertEqual(res.json()['workspace_theme']['accent_preset'], accent)

        for font_key in ALLOWED_FONTS:
            res = self.client.patch(
                f'/api/v1/workspaces/{self.workspace.slug}/theme/personal/',
                data={'font_key': font_key},
                content_type='application/json',
            )
            self.assertEqual(res.status_code, 200, f'font {font_key} failed')
            self.assertEqual(res.json()['personal_preferences']['font_key'], font_key)

        bad_accent = self.client.patch(
            f'/api/v1/workspaces/{self.workspace.slug}/theme/personal/',
            data={'accent_preset': 'var(--evil)'},
            content_type='application/json',
        )
        self.assertEqual(bad_accent.status_code, 400)

        bad_font = self.client.patch(
            f'/api/v1/workspaces/{self.workspace.slug}/theme/',
            data={'font_key': 'Comic Sans; background:red'},
            content_type='application/json',
        )
        self.assertEqual(bad_font.status_code, 400)
