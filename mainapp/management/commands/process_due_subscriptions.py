"""Generate Draft invoices for customer subscriptions whose interval is due."""

from datetime import date

from django.core.management.base import BaseCommand, CommandError

from mainapp.service.subscription_service import run_due_for_all_workspaces


class Command(BaseCommand):
    help = (
        'Create one Draft invoice per Active customer subscription due on or before the as-of date. '
        'Invoices stay Draft and never move stock until a person issues them.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--workspace', dest='workspace', default=None, help='Limit to one workspace slug.')
        parser.add_argument('--as-of', dest='as_of', default=None, help='YYYY-MM-DD (defaults to today).')

    def handle(self, *args, **options):
        as_of = None
        if options.get('as_of'):
            try:
                as_of = date.fromisoformat(options['as_of'])
            except ValueError as exc:
                raise CommandError('--as-of must be formatted as YYYY-MM-DD.') from exc
        summary = run_due_for_all_workspaces(as_of=as_of, workspace_slug=options.get('workspace'))
        self.stdout.write(
            self.style.SUCCESS(
                f"Workspaces billed: {summary['workspaces']}; "
                f"Draft invoices generated: {summary['generated']}; skipped: {summary['skipped']}."
            )
        )
