from datetime import date

from django.core.management.base import BaseCommand, CommandError

from mainapp.models import Workspace
from mainapp.service.automation_service import run_scheduled_automations


class Command(BaseCommand):
    help = 'Run due date-offset and daily-schedule automations across workspaces.'

    def add_arguments(self, parser):
        parser.add_argument('--workspace', type=str, default='', help='Optional workspace slug')
        parser.add_argument('--as-of', type=str, default='', help='Optional YYYY-MM-DD date override')

    def handle(self, *args, **options):
        slug = (options.get('workspace') or '').strip()
        workspace = None
        if slug:
            workspace = Workspace.objects.filter(slug=slug).first()
            if workspace is None:
                raise CommandError(f'Workspace "{slug}" not found.')

        as_of_raw = (options.get('as_of') or '').strip()
        as_of_date = None
        if as_of_raw:
            try:
                as_of_date = date.fromisoformat(as_of_raw)
            except ValueError as exc:
                raise CommandError('--as-of must be YYYY-MM-DD.') from exc

        result = run_scheduled_automations(workspace=workspace, as_of_date=as_of_date)
        self.stdout.write(
            self.style.SUCCESS(
                f"Scheduled automations as of {result['as_of']}: "
                f"executed={result['executed']}, skipped={result['skipped']}"
            )
        )
