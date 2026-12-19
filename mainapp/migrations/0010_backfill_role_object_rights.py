from django.db import migrations

from mainapp.catalog import ALL_OBJECTS


def _build_rights(is_owner: bool) -> dict:
    return {
        obj.key: {
            'create': True,
            'read': True,
            'update': True,
            'delete': bool(is_owner),
        }
        for obj in ALL_OBJECTS
    }


def backfill_role_object_rights(apps, schema_editor):
    Role = apps.get_model('mainapp', 'Role')
    owner_defaults = _build_rights(True)
    staff_defaults = _build_rights(False)

    for role in Role.objects.all().iterator():
        base = owner_defaults if role.is_owner else staff_defaults
        existing = role.object_rights if isinstance(role.object_rights, dict) else {}
        if role.is_owner:
            if existing != owner_defaults:
                role.object_rights = owner_defaults
                role.save(update_fields=['object_rights'])
            continue

        merged = {}
        changed = False
        for obj_key, default_actions in base.items():
            raw_entry = existing.get(obj_key)
            if not isinstance(raw_entry, dict):
                merged[obj_key] = dict(default_actions)
                changed = True
                continue
            entry = {}
            for action, default_val in default_actions.items():
                val = raw_entry.get(action)
                if isinstance(val, bool):
                    entry[action] = val
                else:
                    entry[action] = default_val
                    changed = True
            merged[obj_key] = entry
        if changed or not existing:
            role.object_rights = merged
            role.save(update_fields=['object_rights'])


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('mainapp', '0009_account_activity_contact_appointment_deal_job_lead_and_more'),
    ]

    operations = [
        migrations.RunPython(
            backfill_role_object_rights,
            reverse_code=noop_reverse,
        ),
    ]
