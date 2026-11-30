import http.client
import ipaddress
import json
import socket
import ssl
from urllib.parse import urlparse, urlunparse


DEFAULT_HTTP_TIMEOUT_SECONDS = 0.8
MAX_HTTP_RESPONSE_BYTES = 64 * 1024
LOCAL_HOSTNAME_SUFFIXES = ('.localhost', '.local', '.internal')


class ScriptHttpError(Exception):
    """Raised when a script HTTP call is refused, times out, or exceeds caps."""


def _is_disallowed_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped is not None and _is_disallowed_ip(ip_obj.ipv4_mapped):
            return True
        if ip_obj.sixtofour is not None and _is_disallowed_ip(ip_obj.sixtofour):
            return True
        if ip_obj.teredo is not None:
            for teredo_ip in ip_obj.teredo:
                if _is_disallowed_ip(teredo_ip):
                    return True
    return bool(
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def _parse_ip_literal(hostname: str):
    cleaned = (hostname or '').strip().strip('[]')
    if not cleaned:
        return None
    try:
        return ipaddress.ip_address(cleaned)
    except ValueError:
        return None


def is_hostname_private_or_local(hostname: str) -> bool:
    """Return True if hostname is localhost, a local domain, or a private/loopback/link-local IP."""
    host = (hostname or '').strip().lower().rstrip('.')
    if not host:
        return True
    if host == 'localhost' or any(host.endswith(suffix) for suffix in LOCAL_HOSTNAME_SUFFIXES):
        return True
    ip_obj = _parse_ip_literal(host)
    if ip_obj is not None:
        return _is_disallowed_ip(ip_obj)
    return False


def is_url_private_or_local(url: str) -> bool:
    """Return True if a URL's host is localhost or a private/loopback/link-local literal."""
    try:
        parsed = urlparse(str(url or '').strip())
    except ValueError:
        return True
    return is_hostname_private_or_local(parsed.hostname or '')


def normalize_allowlist_url(raw_url: str) -> str:
    """Validate and normalize an Owner-managed HTTPS URL prefix."""
    text = str(raw_url or '').strip()
    if not text:
        raise ScriptHttpError('URL is required.')
    try:
        parsed = urlparse(text)
    except ValueError as exc:
        raise ScriptHttpError('Invalid URL format.') from exc

    if parsed.scheme.lower() != 'https':
        raise ScriptHttpError('Only https:// URLs can be added to the script allowlist.')
    if parsed.username or parsed.password:
        raise ScriptHttpError('URLs with embedded credentials are not allowed.')
    if parsed.fragment:
        raise ScriptHttpError('URLs with fragments are not allowed.')
    hostname = (parsed.hostname or '').strip().lower()
    if not hostname:
        raise ScriptHttpError('URL must include a valid hostname.')

    try:
        port = parsed.port
    except ValueError as exc:
        raise ScriptHttpError('URL port is invalid.') from exc

    host_netloc = f'[{hostname}]' if ':' in hostname else hostname
    if port and port != 443:
        netloc = f'{host_netloc}:{port}'
    else:
        netloc = host_netloc

    path = parsed.path or '/'
    if not path.startswith('/'):
        path = '/' + path
    if len(path) > 1:
        path = path.rstrip('/')

    return urlunparse(('https', netloc, path, '', '', ''))


def _validate_target_url(raw_url: str) -> tuple[str, str, int, str]:
    text = str(raw_url or '').strip()
    if not text:
        raise ScriptHttpError('HTTP_GET requires a URL.')
    try:
        parsed = urlparse(text)
    except ValueError as exc:
        raise ScriptHttpError('Invalid URL.') from exc

    if parsed.scheme.lower() != 'https':
        raise ScriptHttpError('Only HTTPS URLs are allowed in scripts.')
    if parsed.username or parsed.password:
        raise ScriptHttpError('URLs with embedded credentials are not allowed.')
    hostname = (parsed.hostname or '').strip().lower()
    if not hostname:
        raise ScriptHttpError('URL must include a valid hostname.')

    try:
        port = parsed.port or 443
    except ValueError as exc:
        raise ScriptHttpError('Invalid port in URL.') from exc

    path = parsed.path or '/'
    request_target = path + (f'?{parsed.query}' if parsed.query else '')
    return hostname, port, path, request_target


def _url_matches_allowlist(hostname: str, port: int, path: str, allowed_prefixes: list[str]) -> bool:
    for prefix in allowed_prefixes:
        try:
            p = urlparse(prefix)
        except ValueError:
            continue
        if p.scheme.lower() != 'https':
            continue
        p_host = (p.hostname or '').strip().lower()
        p_port = p.port or 443
        if p_host != hostname or p_port != port:
            continue
        p_path = p.path or '/'
        if p_path == '/':
            return True
        norm_p = p_path.rstrip('/')
        if path == norm_p or path.startswith(norm_p + '/'):
            return True
    return False


def _resolve_and_validate_ips(hostname: str, port: int) -> list[tuple[int, str]]:
    if is_hostname_private_or_local(hostname):
        raise ScriptHttpError('Private, loopback, and link-local addresses are refused.')

    ip_literal = _parse_ip_literal(hostname)
    if ip_literal is not None:
        if _is_disallowed_ip(ip_literal):
            raise ScriptHttpError('Private, loopback, and link-local addresses are refused.')
        family = socket.AF_INET6 if ip_literal.version == 6 else socket.AF_INET
        return [(family, str(ip_literal))]

    try:
        addr_info = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ScriptHttpError(f'Could not resolve host "{hostname}".') from exc

    resolved: list[tuple[int, str]] = []
    for family, _socktype, _proto, _canonname, sockaddr in addr_info:
        raw_ip = sockaddr[0]
        # Strip IPv6 scope id if present
        clean_ip = raw_ip.split('%')[0]
        try:
            ip_obj = ipaddress.ip_address(clean_ip)
        except ValueError as exc:
            raise ScriptHttpError('Invalid resolved IP address.') from exc
        if _is_disallowed_ip(ip_obj):
            raise ScriptHttpError('Private, loopback, and link-local addresses are refused.')
        resolved.append((family, clean_ip))

    if not resolved:
        raise ScriptHttpError(f'No valid public IP addresses found for "{hostname}".')
    return resolved


class _PinnedHttpsConnection(http.client.HTTPSConnection):
    """HTTPSConnection that connects to a pre-validated IP while preserving TLS SNI."""

    def __init__(self, target_ip: str, sni_hostname: str, port: int, timeout: float, context: ssl.SSLContext):
        super().__init__(sni_hostname, port=port, timeout=timeout, context=context)
        self._target_ip = target_ip
        self._sni_hostname = sni_hostname

    def connect(self):
        sock = socket.create_connection((self._target_ip, self.port), self.timeout, self.source_address)
        if self._tunnel_host:
            self.sock = sock
            self._tunnel()
        self.sock = self._context.wrap_socket(sock, server_hostname=self._sni_hostname)


def fetch_allowlisted_https(
    url: str,
    *,
    allowed_prefixes: list[str],
    timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    max_bytes: int = MAX_HTTP_RESPONSE_BYTES,
):
    """Fetch an allowlisted HTTPS URL with strict SSRF, timeout, and size caps."""
    hostname, port, path, request_target = _validate_target_url(url)

    # Always refuse private/loopback/link-local literals first, even if listed on the allowlist.
    if is_hostname_private_or_local(hostname):
        raise ScriptHttpError('Private, loopback, and link-local addresses are refused.')

    if not _url_matches_allowlist(hostname, port, path, allowed_prefixes):
        raise ScriptHttpError('URL is not on the workspace Owner script allowlist.')

    # Resolve DNS and verify every returned IP is public before connecting.
    resolved_ips = _resolve_and_validate_ips(hostname, port)

    capped_timeout = max(0.05, min(float(timeout_seconds), DEFAULT_HTTP_TIMEOUT_SECONDS))
    ssl_ctx = ssl.create_default_context()
    target_ip = resolved_ips[0][1]

    conn = _PinnedHttpsConnection(
        target_ip=target_ip,
        sni_hostname=hostname,
        port=port,
        timeout=capped_timeout,
        context=ssl_ctx,
    )
    try:
        host_header = hostname if port == 443 else f'{hostname}:{port}'
        conn.request(
            'GET',
            request_target,
            headers={
                'Host': host_header,
                'User-Agent': 'jojoCRM-ScriptSandbox/1.0',
                'Accept': 'application/json, text/plain;q=0.9, */*;q=0.5',
                'Connection': 'close',
            },
        )
        resp = conn.getresponse()
        if 300 <= resp.status < 400:
            raise ScriptHttpError('HTTP redirects are refused in scripts.')
        if resp.status >= 400:
            raise ScriptHttpError(f'HTTP request failed with status {resp.status}.')

        chunks: list[bytes] = []
        total_read = 0
        while True:
            chunk = resp.read(8192)
            if not chunk:
                break
            total_read += len(chunk)
            if total_read > max_bytes:
                raise ScriptHttpError(f'HTTP response exceeded {max_bytes} byte limit.')
            chunks.append(chunk)

        raw_body = b''.join(chunks)
        text_body = raw_body.decode('utf-8', errors='replace')
        content_type = (resp.getheader('Content-Type') or '').lower()
        if 'json' in content_type or text_body.lstrip().startswith(('{', '[')):
            try:
                return json.loads(text_body)
            except (json.JSONDecodeError, ValueError):
                return text_body
        return text_body
    except ScriptHttpError:
        raise
    except (TimeoutError, socket.timeout) as exc:
        raise ScriptHttpError('HTTP request timed out.') from exc
    except ssl.SSLError as exc:
        raise ScriptHttpError(f'TLS verification failed: {exc}') from exc
    except OSError as exc:
        raise ScriptHttpError(f'HTTP connection error: {exc}') from exc
    finally:
        try:
            conn.close()
        except Exception:
            pass
