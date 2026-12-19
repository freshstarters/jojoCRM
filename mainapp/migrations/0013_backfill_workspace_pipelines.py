from django.db import migrations

STARTER_STAGE_SPECS = (
    ('New', 'neutral'),
    ('Qualified', 'info'),
    ('Proposal', 'warn'),
    ('Won', 'success'),
    ('Lost', 'danger'),
)


def backfill_workspace_pipelines(apps, schema_editor):
    Workspace = apps.get_model('mainapp', 'Workspace')
    WorkspaceTable = apps.get_model('mainapp', 'WorkspaceTable')
    Pipeline = apps.get_model('mainapp', 'Pipeline')
    PipelineStage = apps.get_model('mainapp', 'PipelineStage')
    Deal = apps.get_model('mainapp', 'Deal')

    deal_enabled_ws_ids = set(
        WorkspaceTable.objects.filter(object_key='deal', is_enabled=True).values_list(
            'workspace_id', flat=True
        )
    )
    deal_record_ws_ids = set(Deal.objects.values_list('workspace_id', flat=True).distinct())
    target_ws_ids = deal_enabled_ws_ids | deal_record_ws_ids

    for workspace in Workspace.objects.filter(id__in=target_ws_ids).iterator():
        pipeline = Pipeline.objects.filter(workspace=workspace, is_default=True).first()
        if pipeline is None:
            pipeline = Pipeline.objects.create(
                workspace=workspace,
                name='Sales Pipeline',
                is_default=True,
            )

        existing_stages = list(
            PipelineStage.objects.filter(pipeline=pipeline).order_by('position', 'id')
        )
        if not existing_stages:
            for position, (stage_name, tone) in enumerate(STARTER_STAGE_SPECS, start=1):
                existing_stages.append(
                    PipelineStage.objects.create(
                        pipeline=pipeline,
                        workspace=workspace,
                        name=stage_name,
                        position=position,
                        tone=tone,
                    )
                )

        stages_by_lower = {stage.name.strip().lower(): stage for stage in existing_stages}
        next_pos = max((stage.position for stage in existing_stages), default=0) + 1

        for deal in Deal.objects.filter(workspace=workspace).iterator():
            stage_name = (deal.stage or '').strip() or existing_stages[0].name
            stage_obj = stages_by_lower.get(stage_name.lower())
            if stage_obj is None:
                stage_obj = PipelineStage.objects.create(
                    pipeline=pipeline,
                    workspace=workspace,
                    name=stage_name[:100],
                    position=next_pos,
                    tone='info',
                )
                next_pos += 1
                stages_by_lower[stage_obj.name.lower()] = stage_obj

            updates = []
            if deal.pipeline_id != pipeline.id:
                deal.pipeline = pipeline
                updates.append('pipeline')
            if deal.pipeline_stage_id != stage_obj.id:
                deal.pipeline_stage = stage_obj
                updates.append('pipeline_stage')
            if deal.stage != stage_obj.name:
                deal.stage = stage_obj.name
                updates.append('stage')
            if updates:
                deal.save(update_fields=updates)


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('mainapp', '0012_pipeline_deal_pipeline_pipelinestage_and_more'),
    ]

    operations = [
        migrations.RunPython(
            backfill_workspace_pipelines,
            reverse_code=noop_reverse,
        ),
    ]
