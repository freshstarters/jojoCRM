from django.db import models

from .core import User, Workspace


class DashboardLayout(models.Model):
    """Persisted dashboard widget layout (workspace default when user is NULL, or per-user override)."""

    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        related_name='dashboard_layouts',
    )
    user = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name='dashboard_layouts',
    )
    widgets = models.JSONField(default=list)
    updated_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='updated_dashboard_layouts',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['workspace'],
                condition=models.Q(user__isnull=True),
                name='unique_workspace_default_dashboard_layout',
            ),
            models.UniqueConstraint(
                fields=['workspace', 'user'],
                condition=models.Q(user__isnull=False),
                name='unique_user_dashboard_layout',
            ),
        ]
        indexes = [
            models.Index(fields=['workspace', 'user'], name='dash_layout_ws_user_idx'),
        ]

    def __str__(self):
        scope = f'user:{self.user_id}' if self.user_id else 'default'
        return f'{self.workspace_id}:{scope}'


class RecordLayout(models.Model):
    """Persisted ordered sections and fields for a record page in a workspace."""

    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        related_name='record_layouts',
    )
    object_key = models.CharField(max_length=80)
    sections = models.JSONField(default=list)
    updated_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='updated_record_layouts',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['workspace', 'object_key'],
                name='unique_workspace_record_layout',
            ),
        ]
        indexes = [
            models.Index(fields=['workspace', 'object_key'], name='rec_layout_ws_obj_idx'),
        ]

    def __str__(self):
        return f'{self.workspace_id}:{self.object_key}'
