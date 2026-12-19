from django.db import migrations

from mainapp.catalog import BUSINESS_TYPES_BY_KEY, CORE_OBJECT_KEYS


def backfill_workspace_packs_and_tables(apps, schema_editor):
    Workspace = apps.get_model('mainapp', 'Workspace')
    WorkspacePack = apps.get_model('mainapp', 'WorkspacePack')
    WorkspaceTable = apps.get_model('mainapp', 'WorkspaceTable')

    default_bt = BUSINESS_TYPES_BY_KEY['general_services']

    for workspace in Workspace.objects.all().iterator():
        bt = BUSINESS_TYPES_BY_KEY.get(workspace.business_type) or default_bt
        changed_fields = []
        if workspace.business_type != bt.key:
            workspace.business_type = bt.key
            changed_fields.append('business_type')
        if not (workspace.business_type_label or '').strip():
            workspace.business_type_label = bt.label
            changed_fields.append('business_type_label')
        if not (workspace.contact_label or '').strip():
            workspace.contact_label = bt.default_contact_label
            changed_fields.append('contact_label')
        if changed_fields:
            workspace.save(update_fields=changed_fields)

        if not WorkspacePack.objects.filter(workspace=workspace, is_primary=True).exists():
            WorkspacePack.objects.get_or_create(
                workspace=workspace,
                pack_key=bt.key,
                defaults={
                    'is_primary': True,
                    'enabled_by_id': workspace.created_by_id,
                },
            )

        for core_key in CORE_OBJECT_KEYS:
            WorkspaceTable.objects.get_or_create(
                workspace=workspace,
                object_key=core_key,
                defaults={
                    'is_core': True,
                    'is_enabled': True,
                    'source_pack_key': '',
                },
            )

        for pack_obj_key in bt.pack_objects:
            WorkspaceTable.objects.get_or_create(
                workspace=workspace,
                object_key=pack_obj_key,
                defaults={
                    'is_core': False,
                    'is_enabled': True,
                    'source_pack_key': bt.key,
                },
            )


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('mainapp', '0007_workspace_business_type_and_more'),
    ]

    operations = [
        migrations.RunPython(
            backfill_workspace_packs_and_tables,
            reverse_code=noop_reverse,
        ),
    ]
