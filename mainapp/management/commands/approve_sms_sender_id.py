"""Operator CLI command to record Arkesel Sender ID approval or rejection for a workspace."""

from django.core.management.base import BaseCommand, CommandError

from mainapp.helpers.crm_errors import CrmDomainError
from mainapp.models import AuditLog, Workspace
from mainapp.service.sms_wallet_service import resolve_sender_id_review


class Command(BaseCommand):
    help = 'Mark a workspace pending SMS Sender ID as approved or rejected after Arkesel review.'

    def add_arguments(self, parser):
        parser.add_argument('workspace_slug', type=str, help='Slug of the target workspace.')
        parser.add_argument(
            '--sender-id',
            type=str,
            default='',
            help='Optional explicit Sender ID (<= 11 chars) to approve/reject instead of pending_sender_id.',
        )
        parser.add_argument(
            '--reject',
            action='store_true',
            help='Reject the pending Sender ID instead of approving it.',
        )
        parser.add_argument(
            '--reason',
            type=str,
            default='',
            help='Rejection reason when --reject is supplied.',
        )

    def handle(self, *args, **options):
        slug = (options['workspace_slug'] or '').strip()
        workspace = Workspace.objects.filter(slug=slug).first()
        if workspace is None:
            raise CommandError(f'Workspace "{slug}" not found.')

        try:
            wallet = resolve_sender_id_review(
                workspace,
                approved=not options['reject'],
                reason=options['reason'] or '',
                sender_id=options['sender_id'] or '',
                actor_label='Arkesel Operator CLI',
                actor_kind=AuditLog.ACTOR_KIND_PROVIDER,
            )
        except CrmDomainError as exc:
            raise CommandError(exc.message) from exc

        if options['reject']:
            self.stdout.write(
                self.style.WARNING(
                    f'[{workspace.slug}] Rejected Sender ID "{wallet.pending_sender_id}": '
                    f'{wallet.pending_sender_id_rejection_reason}'
                )
            )
        else:
            self.stdout.write(
                self.style.SUCCESS(
                    f'[{workspace.slug}] Approved Sender ID "{wallet.approved_sender_id}".'
                )
            )
