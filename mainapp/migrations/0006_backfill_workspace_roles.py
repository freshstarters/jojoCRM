from django.db import migrations


def backfill_workspace_roles(apps, schema_editor):
    Workspace = apps.get_model('mainapp', 'Workspace')
    Role = apps.get_model('mainapp', 'Role')
    User = apps.get_model('mainapp', 'User')

    for workspace in Workspace.objects.all().iterator():
        owner_role, _ = Role.objects.get_or_create(
            workspace=workspace,
            is_owner=True,
            defaults={
                'name': 'Owner',
                'is_default_staff': False,
                'description': (
                    'Permanent workspace creator role. Cannot be deactivated or removed, '
                    'and exclusively manages the seat plan and SMS wallet.'
                ),
                'can_manage_seat_plan': True,
                'can_manage_sms_wallet': True,
                'allow_import': True,
                'allow_export': True,
                'automations': True,
                'scripts': True,
                'users_and_roles': True,
                'theme_and_layouts': True,
                'unattended_agent': True,
            },
        )
        staff_role, _ = Role.objects.get_or_create(
            workspace=workspace,
            is_default_staff=True,
            defaults={
                'name': 'Staff',
                'is_owner': False,
                'description': (
                    'Default team member role. Stored as the template for cloning '
                    'custom roles and fine-grained field permissions.'
                ),
                'can_manage_seat_plan': False,
                'can_manage_sms_wallet': False,
                'allow_import': False,
                'allow_export': False,
                'automations': False,
                'scripts': False,
                'users_and_roles': False,
                'theme_and_layouts': False,
                'unattended_agent': False,
            },
        )

        if workspace.created_by_id is not None:
            User.objects.filter(
                workspace=workspace,
                id=workspace.created_by_id,
            ).update(role=owner_role)

        User.objects.filter(
            workspace=workspace,
            role__isnull=True,
        ).exclude(id=workspace.created_by_id).update(role=staff_role)


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('mainapp', '0005_user_session_version_role_user_role_auditlog_and_more'),
    ]

    operations = [
        migrations.RunPython(backfill_workspace_roles, reverse_code=noop_reverse),
    ]
