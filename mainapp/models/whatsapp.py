from django.db import models


class WhatsAppConnection(models.Model):
    """Per-workspace Meta WhatsApp Business Cloud API and Calling connection (S6.6)."""

    STATUS_CONNECTED = 'connected'
    STATUS_DISCONNECTED = 'disconnected'
    STATUS_ERROR = 'error'
    STATUS_CHOICES = [
        (STATUS_CONNECTED, 'Connected'),
        (STATUS_DISCONNECTED, 'Disconnected'),
        (STATUS_ERROR, 'Error'),
    ]

    workspace = models.OneToOneField(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='whatsapp_connection',
    )
    status = models.CharField(
        max_length=24,
        choices=STATUS_CHOICES,
        default=STATUS_DISCONNECTED,
        db_index=True,
    )
    phone_number_id = models.CharField(max_length=64, blank=True, default='', db_index=True)
    waba_id = models.CharField(max_length=64, blank=True, default='')
    display_phone_number = models.CharField(max_length=64, blank=True, default='')
    verified_name = models.CharField(max_length=255, blank=True, default='')
    calling_enabled = models.BooleanField(default=True)
    encrypted_access_token = models.TextField(blank=True, default='')
    encrypted_app_secret = models.TextField(blank=True, default='')
    encrypted_verify_token = models.TextField(blank=True, default='')
    connected_by = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='connected_whatsapp_accounts',
    )
    connected_at = models.DateTimeField(null=True, blank=True)
    disconnected_at = models.DateTimeField(null=True, blank=True)
    last_webhook_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=500, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['id']
        constraints = [
            models.UniqueConstraint(
                fields=['phone_number_id'],
                condition=models.Q(status='connected') & ~models.Q(phone_number_id=''),
                name='unique_connected_whatsapp_phone_number_id',
            ),
        ]

    def __str__(self):
        label = self.display_phone_number or self.phone_number_id or 'UNSET'
        return f"WhatsAppConnection({self.workspace.slug}: {label} [{self.status}])"
