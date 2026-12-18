from django.db import models
from django.db.models.functions import Lower

from .crm import WorkspaceRecordBase


class CustomTable(models.Model):
    """Tenant-created custom CRM table definition scoped to one workspace."""

    ACCESS_CRUD = 'crud'
    ACCESS_READ_ONLY = 'read_only'
    ACCESS_NONE = 'none'

    DEFAULT_ACCESS_CHOICES = [
        (ACCESS_CRUD, 'Create, read, update'),
        (ACCESS_READ_ONLY, 'Read only'),
        (ACCESS_NONE, 'No access'),
    ]

    workspace = models.ForeignKey(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='custom_tables',
    )
    object_key = models.CharField(max_length=64)
    name = models.CharField(max_length=80)
    plural_name = models.CharField(max_length=100)
    description = models.CharField(max_length=255, blank=True, default='')
    code_prefix = models.CharField(max_length=8, default='CT')
    icon_key = models.CharField(max_length=40, default='table')
    show_in_sidebar = models.BooleanField(default=False)
    default_staff_access = models.CharField(
        max_length=20,
        choices=DEFAULT_ACCESS_CHOICES,
        default=ACCESS_CRUD,
    )
    created_by = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='created_custom_tables',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name', 'id']
        constraints = [
            models.UniqueConstraint(
                fields=['workspace', 'object_key'],
                name='unique_custom_table_object_key_per_workspace',
            ),
            models.UniqueConstraint(
                Lower('name'),
                'workspace',
                name='unique_custom_table_name_ci_per_workspace',
            ),
            models.CheckConstraint(
                condition=models.Q(default_staff_access__in=['crud', 'read_only', 'none']),
                name='valid_custom_table_default_staff_access',
            ),
        ]
        indexes = [
            models.Index(fields=['workspace', 'object_key'], name='ct_ws_obj_key_idx'),
        ]

    def __str__(self):
        return f"{self.name} ({self.workspace_id})"


class CustomField(models.Model):
    """Typed field definition belonging to a workspace CustomTable."""

    TYPE_TEXT = 'text'
    TYPE_LONG_TEXT = 'long_text'
    TYPE_NUMBER = 'number'
    TYPE_DATE = 'date'
    TYPE_SINGLE_SELECT = 'single_select'
    TYPE_CHECKBOX = 'checkbox'
    TYPE_RELATION = 'relation'
    TYPE_SCRIPT = 'script'

    FIELD_TYPE_CHOICES = [
        (TYPE_TEXT, 'Text'),
        (TYPE_LONG_TEXT, 'Long text'),
        (TYPE_NUMBER, 'Number'),
        (TYPE_DATE, 'Date'),
        (TYPE_SINGLE_SELECT, 'Single-select'),
        (TYPE_CHECKBOX, 'Checkbox'),
        (TYPE_RELATION, 'Many-to-one relation'),
        (TYPE_SCRIPT, 'Script'),
    ]

    ON_DELETE_RESTRICT = 'restrict'
    ON_DELETE_SET_NULL = 'set_null'
    ON_DELETE_CHOICES = [
        (ON_DELETE_RESTRICT, 'Block delete'),
        (ON_DELETE_SET_NULL, 'Clear reference'),
    ]

    workspace = models.ForeignKey(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='custom_fields',
    )
    table = models.ForeignKey(
        CustomTable,
        on_delete=models.CASCADE,
        related_name='fields',
    )
    key = models.CharField(max_length=64)
    label = models.CharField(max_length=100)
    field_type = models.CharField(max_length=32, choices=FIELD_TYPE_CHOICES)
    is_required = models.BooleanField(default=False)
    is_primary = models.BooleanField(default=False)
    position = models.PositiveIntegerField(default=0)
    options = models.JSONField(default=list, blank=True)
    relation_target_object_key = models.CharField(max_length=64, blank=True, default='')
    relation_on_delete = models.CharField(
        max_length=16,
        choices=ON_DELETE_CHOICES,
        default=ON_DELETE_RESTRICT,
    )
    script_expression = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['position', 'id']
        constraints = [
            models.UniqueConstraint(
                fields=['table', 'key'],
                name='unique_custom_field_key_per_table',
            ),
            models.UniqueConstraint(
                fields=['table'],
                condition=models.Q(is_primary=True),
                name='unique_primary_field_per_custom_table',
            ),
            models.CheckConstraint(
                condition=models.Q(
                    field_type__in=[
                        'text',
                        'long_text',
                        'number',
                        'date',
                        'single_select',
                        'checkbox',
                        'relation',
                        'script',
                    ]
                ),
                name='valid_custom_field_type',
            ),
            models.CheckConstraint(
                condition=models.Q(relation_on_delete__in=['restrict', 'set_null']),
                name='valid_custom_field_relation_on_delete',
            ),
        ]
        indexes = [
            models.Index(fields=['workspace', 'table', 'position'], name='cf_ws_tbl_pos_idx'),
            models.Index(fields=['workspace', 'relation_target_object_key'], name='cf_ws_rel_tgt_idx'),
        ]

    def __str__(self):
        return f"{self.table.object_key}.{self.key} ({self.field_type})"


class CustomRecord(WorkspaceRecordBase):
    """Data row inside a tenant-created CustomTable with full sharing/ownership parity."""

    table = models.ForeignKey(
        CustomTable,
        on_delete=models.CASCADE,
        related_name='records',
    )
    values = models.JSONField(default=dict, blank=True)
    script_meta = models.JSONField(default=dict, blank=True)
    primary_label = models.CharField(max_length=255, blank=True, default='', db_index=True)

    class Meta:
        ordering = ['-updated_at', '-id']
        indexes = [
            models.Index(fields=['workspace', 'table', '-updated_at'], name='cr_ws_tbl_upd_idx'),
            models.Index(fields=['workspace', 'table', 'primary_label'], name='cr_ws_tbl_lbl_idx'),
        ]

    def __str__(self):
        return f"{self.primary_label or self.id} ({self.table.object_key})"


class CustomRecordRelation(models.Model):
    """Indexed many-to-one relation link from a CustomRecord field to any target CRM record."""

    workspace = models.ForeignKey(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='custom_record_relations',
    )
    source_table = models.ForeignKey(
        CustomTable,
        on_delete=models.CASCADE,
        related_name='outgoing_relations',
    )
    source_record = models.ForeignKey(
        CustomRecord,
        on_delete=models.CASCADE,
        related_name='outgoing_relations',
    )
    field = models.ForeignKey(
        CustomField,
        on_delete=models.CASCADE,
        related_name='record_relations',
    )
    target_object_type = models.CharField(max_length=64, db_index=True)
    target_object_id = models.PositiveBigIntegerField(db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['id']
        constraints = [
            models.UniqueConstraint(
                fields=['source_record', 'field'],
                name='unique_many_to_one_relation_per_record_field',
            ),
        ]
        indexes = [
            models.Index(
                fields=['workspace', 'target_object_type', 'target_object_id'],
                name='crr_ws_target_idx',
            ),
            models.Index(
                fields=['workspace', 'source_table', 'field', 'target_object_id'],
                name='crr_ws_src_fld_tgt_idx',
            ),
        ]

    def __str__(self):
        return (
            f"{self.source_record_id}.{self.field_id} -> "
            f"{self.target_object_type}:{self.target_object_id}"
        )


class ScriptAllowedUrl(models.Model):
    """Owner-managed HTTPS URL allowlist entries for workspace script execution."""

    workspace = models.ForeignKey(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='script_allowed_urls',
    )
    url_prefix = models.CharField(max_length=512)
    description = models.CharField(max_length=200, blank=True, default='')
    created_by = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='created_script_allowed_urls',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['url_prefix', 'id']
        constraints = [
            models.UniqueConstraint(
                fields=['workspace', 'url_prefix'],
                name='unique_script_allowed_url_per_workspace',
            ),
        ]
        indexes = [
            models.Index(fields=['workspace', 'url_prefix'], name='sau_ws_url_idx'),
        ]

    def __str__(self):
        return f"{self.workspace_id}:{self.url_prefix}"
