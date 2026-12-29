"""Run due day-60 trial charges, card auto-renewals, and non-renewing prepay expirations (S8.1)."""

import json
from datetime import datetime

from django.core.management.base import BaseCommand
from django.utils import timezone

from mainapp.models import Workspace
from mainapp.service.seat_billing_service import process_due_seat_billing


class Command(BaseCommand):
    help = 'Process due workspace seat billing charges (day-60 trials, card renewals, and prepay expirations).'

    def add_arguments(self, parser):
        parser.add_argument(
            '--workspace',
            dest='workspace_slug',
            default='',
            help='Optional workspace slug to process only one workspace.',
        )
        parser.add_argument(
            '--as-of',
            dest='as_of',
            default='',
            help='Optional ISO-8601 timestamp override for testing/backfill.',
        )

    def handle(self, *args, **options):
        workspace = None
        slug = (options.get('workspace_slug') or '').strip()
        if slug:
            workspace = Workspace.objects.filter(slug=slug).first()
            if workspace is None:
                self.stderr.write(self.style.ERROR(f'Workspace "{slug}" not found.'))
                return

        as_of = None
        raw_as_of = (options.get('as_of') or '').strip()
        if raw_as_of:
            parsed = datetime.fromisoformat(raw_as_of)
            if timezone.is_naive(parsed):
                parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
            as_of = parsed

        result = process_due_seat_billing(workspace=workspace, as_of=as_of)
        self.stdout.write(json.dumps(result, indent=2))
