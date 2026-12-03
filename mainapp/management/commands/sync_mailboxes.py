"""Sync two-way connected Gmail and Microsoft mailboxes onto matching Contact and Lead records."""

from django.core.management.base import BaseCommand

from mainapp.service.mailbox_service import sync_all_two_way_mailboxes


class Command(BaseCommand):
    help = (
        'Sync inbound and outbound messages from connected two-way mailboxes onto matching '
        'Contact and (when enabled) open Lead records without storing email file attachments.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--workspace',
            dest='workspace',
            default=None,
            help='Limit to one workspace slug.',
        )
        parser.add_argument(
            '--user',
            dest='user',
            default=None,
            help='Limit to one user email address.',
        )

    def handle(self, *args, **options):
        summary = sync_all_two_way_mailboxes(
            workspace_slug=options.get('workspace'),
            user_email=options.get('user'),
            force=True,
        )
        self.stdout.write(
            self.style.SUCCESS(
                f"Mailboxes checked: {summary['connections']}; "
                f"emails copied: {summary['synced']}; failed: {summary['failed']}."
            )
        )
