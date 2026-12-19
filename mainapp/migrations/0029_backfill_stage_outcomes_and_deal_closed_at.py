from django.db import migrations
from django.db.models import F, Q


def backfill_stage_outcomes_and_deal_closed_at(apps, schema_editor):
    PipelineStage = apps.get_model('mainapp', 'PipelineStage')
    Deal = apps.get_model('mainapp', 'Deal')

    PipelineStage.objects.filter(name__iexact='won').update(outcome='won')
    PipelineStage.objects.filter(name__iexact='lost').update(outcome='lost')

    closed_deals = Deal.objects.filter(closed_at__isnull=True).filter(
        Q(pipeline_stage__outcome__in=['won', 'lost'])
        | Q(pipeline_stage__isnull=True, stage__iexact='won')
        | Q(pipeline_stage__isnull=True, stage__iexact='lost')
    )
    closed_deals.update(closed_at=F('updated_at'))


def reverse_noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('mainapp', '0028_pipelinestage_outcome_deal_closed_fields'),
    ]

    operations = [
        migrations.RunPython(
            backfill_stage_outcomes_and_deal_closed_at,
            reverse_noop,
        ),
    ]
