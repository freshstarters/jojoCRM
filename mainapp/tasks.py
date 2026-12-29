from datetime import date, datetime

from celery import shared_task
from django.utils import timezone

from .models import Workspace
from .service.automation_service import run_scheduled_automations
from .service.seat_billing_service import process_due_seat_billing


@shared_task(name='mainapp.tasks.run_scheduled_automations_task')
def run_scheduled_automations_task(workspace_slug: str | None = None, as_of_date: str | None = None) -> dict:
    workspace = None
    if workspace_slug:
        workspace = Workspace.objects.filter(slug=workspace_slug).first()
    parsed_date = date.fromisoformat(as_of_date) if as_of_date else None
    return run_scheduled_automations(workspace=workspace, as_of_date=parsed_date)


@shared_task(name='mainapp.tasks.process_due_seat_billing_task')
def process_due_seat_billing_task(workspace_slug: str | None = None, as_of: str | None = None) -> dict:
    workspace = None
    if workspace_slug:
        workspace = Workspace.objects.filter(slug=workspace_slug).first()
    parsed_dt = None
    if as_of:
        parsed_dt = datetime.fromisoformat(as_of)
        if timezone.is_naive(parsed_dt):
            parsed_dt = timezone.make_aware(parsed_dt, timezone.get_current_timezone())
    return process_due_seat_billing(workspace=workspace, as_of=parsed_dt)
