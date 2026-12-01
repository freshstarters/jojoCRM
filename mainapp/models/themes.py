from django.db import models


class WorkspaceTheme(models.Model):
    """Workspace-wide branding logo, preset theme, and appearance token defaults."""

    workspace = models.OneToOneField(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='theme',
    )
    preset_key = models.CharField(max_length=40, default='default_blue')
    mode = models.CharField(max_length=16, default='light')
    accent_preset = models.CharField(max_length=24, default='blue')
    primary_color = models.CharField(max_length=16, blank=True, default='')
    accent_color = models.CharField(max_length=16, blank=True, default='')
    surface_color = models.CharField(max_length=16, blank=True, default='')
    font_key = models.CharField(max_length=24, default='inter')
    logo_bytes = models.BinaryField(null=True, blank=True)
    logo_mime_type = models.CharField(max_length=64, blank=True, default='')
    logo_filename = models.CharField(max_length=255, blank=True, default='')
    logo_updated_at = models.DateTimeField(null=True, blank=True)
    updated_by = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='updated_workspace_themes',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['id']

    def __str__(self):
        return f"{self.workspace.slug}:theme:{self.preset_key}"


class UserAppearancePreference(models.Model):
    """Per-user appearance overrides (mode, accent preset, and font) without altering other members."""

    user = models.OneToOneField(
        'mainapp.User',
        on_delete=models.CASCADE,
        related_name='appearance_preference',
    )
    mode = models.CharField(max_length=16, blank=True, default='')
    accent_preset = models.CharField(max_length=24, blank=True, default='')
    font_key = models.CharField(max_length=24, blank=True, default='')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['id']

    def __str__(self):
        return f"{self.user_id}:appearance"
