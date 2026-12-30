import re

from django.contrib.auth import logout
from django.http import JsonResponse

from .service.role_service import compute_user_permissions_version
from .service.seat_billing_service import is_workspace_unpaid, workspace_unpaid_payload
from .service.session_service import SESSION_VERSION_KEY, touch_user_session

SAFE_METHODS = frozenset({'GET', 'HEAD', 'OPTIONS'})

PUBLIC_STATELESS_PATHS = frozenset(
    {
        '/api/v1/catalog/business-types/',
        '/api/v1/hello/',
        '/api/v1/public/privacy-notice/',
        '/api/v1/public/seat-pricing/',
    }
)

_WORKSPACE_API_RE = re.compile(r'^/api/v1/workspaces/([^/]+)/(.*)$')
_MAILBOX_MUTATION_PATHS = frozenset(
    {
        '/api/v1/mailbox/sync/',
        '/api/v1/mailbox/mode/',
        '/api/v1/mailbox/disconnect/',
    }
)


class ActiveSessionEnforcementMiddleware:
    """Log out sessions immediately when deactivated and emit live X-Permissions-Version headers."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path in PUBLIC_STATELESS_PATHS:
            return self.get_response(request)

        user = getattr(request, 'user', None)
        if user is not None and getattr(user, 'is_authenticated', False):
            session_ver = request.session.get(SESSION_VERSION_KEY)
            # A session without a stored version predates versioning and is treated as version 1,
            # so any rotation above 1 also revokes it.
            expected_ver = session_ver if session_ver is not None else 1
            user_ver = getattr(user, 'session_version', 1)
            if not getattr(user, 'is_active', False) or expected_ver != user_ver:
                logout(request)
            else:
                try:
                    touch_user_session(request, user)
                except Exception:
                    pass

        response = self.get_response(request)

        user = getattr(request, 'user', None)
        if (
            user is not None
            and getattr(user, 'is_authenticated', False)
            and getattr(user, 'is_active', False)
            and getattr(user, 'email_verified', False)
            and getattr(user, 'workspace_id', None) is not None
        ):
            try:
                version = compute_user_permissions_version(user, user.workspace)
                if version:
                    response['X-Permissions-Version'] = version
            except Exception:
                pass
        return response


class UnpaidWorkspaceEnforcementMiddleware:
    """Block mutating workspace requests with HTTP 402 while the workspace subscription is unpaid.

    Allowed while unpaid:
    - All safe methods (GET, HEAD, OPTIONS), including viewing records and exporting CSV/PDF/files.
    - Auth and personal account security routes (/login/, /logout/, /csrf/, /auth/*, /account/*).
    - Personal light/dark appearance toggle (/api/v1/workspaces/<slug>/theme/personal/).
    - Seat billing endpoints (/api/v1/workspaces/<slug>/billing/*) so Owners can restore payment.
    - External webhooks (/api/v1/webhooks/*).
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def _is_blocked_unpaid_path(self, path: str) -> bool:
        if path in _MAILBOX_MUTATION_PATHS:
            return True
        match = _WORKSPACE_API_RE.match(path)
        if not match:
            return False
        rest = match.group(2)
        # Allow seat billing management & payment recovery endpoints.
        if rest == 'billing' or rest.startswith('billing/'):
            return False
        # Allow personal light/dark appearance preference toggle.
        if rest == 'theme/personal' or rest == 'theme/personal/':
            return False
        # Allow permanent workspace deletion even while unpaid (S8.3).
        if rest == 'delete' or rest == 'delete/':
            return False
        return True

    def __call__(self, request):
        if request.method in SAFE_METHODS:
            return self.get_response(request)

        if not self._is_blocked_unpaid_path(request.path):
            return self.get_response(request)

        user = getattr(request, 'user', None)
        if (
            user is None
            or not getattr(user, 'is_authenticated', False)
            or not getattr(user, 'is_active', False)
            or not getattr(user, 'email_verified', False)
        ):
            return self.get_response(request)

        workspace = getattr(user, 'workspace', None)
        if workspace is None:
            return self.get_response(request)

        match = _WORKSPACE_API_RE.match(request.path)
        if match and match.group(1) != workspace.slug:
            return self.get_response(request)

        if is_workspace_unpaid(workspace):
            return JsonResponse(workspace_unpaid_payload(), status=402)

        return self.get_response(request)
