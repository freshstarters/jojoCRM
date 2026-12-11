from datetime import date

from celery import shared_task

from .models import Workspace
from .service.automation_service import run_scheduled_automations


@shared_task(name='mainapp.tasks.run_scheduled_automations_task')
def run_scheduled_automations_task(workspace_slug: str | None = None, as_of_date: str | None = None) -> dict:
    workspace = None
    if workspace_slug:
        workspace = Workspace.objects.filter(slug=workspace_slug).first()
    parsed_date = date.fromisoformat(as_of_date) if as_of_date else None
    return run_scheduled_automations(workspace=workspace, as_of_date=parsed_date)
