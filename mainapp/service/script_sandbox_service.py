from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
import math
import time
from typing import Any

from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from ..helpers.crm_errors import CrmDomainError
from ..integrations.script_http_client import (
    DEFAULT_HTTP_TIMEOUT_SECONDS,
    ScriptHttpError,
    fetch_allowlisted_https,
    is_url_private_or_local,
    normalize_allowlist_url,
)
from ..models import (
    AuditLog,
    CustomField,
    CustomRecord,
    CustomRecordRelation,
    CustomTable,
    ScriptAllowedUrl,
)
from .audit_service import record_audit_event
from .role_service import (
    FIELD_RIGHT_HIDDEN,
    get_user_field_rights,
    is_workspace_owner,
    user_can_see_record,
    user_has_role_switch,
)

SCRIPT_TIMEOUT_SECONDS = 1.0
MAX_EXPRESSION_LENGTH = 4000
MAX_AST_DEPTH = 50
MAX_EVAL_STEPS = 5000
MAX_STRING_LENGTH = 65536
MAX_POW_EXPONENT = 1000
MAX_HTTP_CALLS = 2

BLOCKED_WRITE_SYSTEM_FIELDS = frozenset({
    'id',
    'workspace',
    'workspace_id',
    'table',
    'table_id',
    'owner',
    'owner_id',
    'created_by',
    'created_by_id',
    'visibility',
    'shared_role',
    'shared_role_id',
    'script_meta',
    'created_at',
    'updated_at',
})

PROTECTED_OBJECT_KEYS = frozenset({
    'workspace',
    'workspace_pack',
    'workspace_table',
    'role',
    'user',
    'workspace_invite',
    'external_identity',
    'passkey',
    'audit_log',
    'script_allowed_url',
    'custom_table',
    'custom_field',
    'billing',
    'subscription',
    'seat_subscription',
    'sms_wallet',
})


class ScriptSandboxError(Exception):
    """Raised when script parsing, security validation, or runtime execution fails."""


# ---------------------------------------------------------------------------
# Tokenizer & Recursive-Descent Parser
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Token:
    kind: str
    value: Any
    pos: int


def _tokenize(source: str) -> list[_Token]:
    tokens: list[_Token] = []
    i = 0
    n = len(source)
    while i < n:
        ch = source[i]
        if ch in (' ', '\t', '\r'):
            i += 1
            continue
        if ch == '\n':
            tokens.append(_Token('NEWLINE', '\n', i))
            i += 1
            continue
        if ch == ';':
            tokens.append(_Token('SEMI', ';', i))
            i += 1
            continue
        if ch == '/' and i + 1 < n and source[i + 1] == '/':
            while i < n and source[i] != '\n':
                i += 1
            continue
        if ch in ('(', ')', ','):
            tokens.append(_Token(ch, ch, i))
            i += 1
            continue
        if ch in ('+', '-', '*', '/', '%'):
            tokens.append(_Token('OP', ch, i))
            i += 1
            continue
        if ch in ('=', '!', '<', '>', '&', '|'):
            two = source[i : i + 2]
            if two in ('==', '!=', '<=', '>=', '&&', '||'):
                tokens.append(_Token('OP', two, i))
                i += 2
                continue
            if ch in ('=', '<', '>', '!'):
                tokens.append(_Token('OP', ch, i))
                i += 1
                continue
            raise ScriptSandboxError(f'Unexpected operator "{ch}" at position {i}.')
        if ch in ('"', "'"):
            quote = ch
            i += 1
            buf: list[str] = []
            closed = False
            while i < n:
                c = source[i]
                if c == '\\' and i + 1 < n:
                    nxt = source[i + 1]
                    escapes = {'n': '\n', 't': '\t', 'r': '\r', '\\': '\\', '"': '"', "'": "'"}
                    buf.append(escapes.get(nxt, nxt))
                    i += 2
                    continue
                if c == quote:
                    closed = True
                    i += 1
                    break
                buf.append(c)
                i += 1
            if not closed:
                raise ScriptSandboxError('Unterminated string literal.')
            tokens.append(_Token('STRING', ''.join(buf), i))
            continue
        if ch.isdigit() or (ch == '.' and i + 1 < n and source[i + 1].isdigit()):
            start = i
            has_dot = ch == '.'
            i += 1
            while i < n:
                c = source[i]
                if c.isdigit():
                    i += 1
                elif c == '.' and not has_dot:
                    has_dot = True
                    i += 1
                else:
                    break
            raw_num = source[start:i]
            try:
                num_val = float(raw_num) if has_dot else int(raw_num)
            except ValueError as exc:
                raise ScriptSandboxError(f'Invalid number "{raw_num}".') from exc
            tokens.append(_Token('NUMBER', num_val, start))
            continue
        if ch.isalpha() or ch == '_':
            start = i
            i += 1
            while i < n and (source[i].isalnum() or source[i] == '_'):
                i += 1
            ident = source[start:i]
            upper = ident.upper()
            if upper == 'TRUE':
                tokens.append(_Token('BOOL', True, start))
            elif upper == 'FALSE':
                tokens.append(_Token('BOOL', False, start))
            elif upper == 'NULL':
                tokens.append(_Token('NULL', None, start))
            elif upper in ('AND', 'OR', 'NOT'):
                tokens.append(_Token('OP', upper, start))
            else:
                tokens.append(_Token('IDENT', ident, start))
            continue
        raise ScriptSandboxError(f'Unexpected character "{ch}" at position {i}.')

    tokens.append(_Token('EOF', None, n))
    return tokens


@dataclass(frozen=True)
class _Literal:
    value: Any


@dataclass(frozen=True)
class _Identifier:
    name: str


@dataclass(frozen=True)
class _UnaryOp:
    op: str
    operand: Any


@dataclass(frozen=True)
class _BinaryOp:
    op: str
    left: Any
    right: Any


@dataclass(frozen=True)
class _Call:
    name: str
    args: list[Any]


class _Parser:
    def __init__(self, tokens: list[_Token]):
        self.tokens = tokens
        self.pos = 0

    def _peek(self) -> _Token:
        return self.tokens[self.pos]

    def _advance(self) -> _Token:
        tok = self.tokens[self.pos]
        self.pos += 1
        return tok

    def _skip_separators(self) -> None:
        while self._peek().kind in ('NEWLINE', 'SEMI'):
            self._advance()

    def parse_program(self) -> list[Any]:
        stmts: list[Any] = []
        self._skip_separators()
        while self._peek().kind != 'EOF':
            stmts.append(self.parse_expr(depth=1))
            if self._peek().kind in ('NEWLINE', 'SEMI'):
                self._skip_separators()
            elif self._peek().kind != 'EOF':
                tok = self._peek()
                raise ScriptSandboxError(
                    f'Unexpected token "{tok.value}" at position {tok.pos}.'
                )
        if not stmts:
            raise ScriptSandboxError('Script expression cannot be empty.')
        return stmts

    def parse_expr(self, depth: int) -> Any:
        if depth > MAX_AST_DEPTH:
            raise ScriptSandboxError('Script expression exceeds maximum nesting depth.')
        return self._parse_or(depth)

    def _parse_or(self, depth: int) -> Any:
        node = self._parse_and(depth + 1)
        while self._peek().kind == 'OP' and self._peek().value in ('OR', '||'):
            self._advance()
            right = self._parse_and(depth + 1)
            node = _BinaryOp('OR', node, right)
        return node

    def _parse_and(self, depth: int) -> Any:
        node = self._parse_eq(depth + 1)
        while self._peek().kind == 'OP' and self._peek().value in ('AND', '&&'):
            self._advance()
            right = self._parse_eq(depth + 1)
            node = _BinaryOp('AND', node, right)
        return node

    def _parse_eq(self, depth: int) -> Any:
        node = self._parse_cmp(depth + 1)
        while self._peek().kind == 'OP' and self._peek().value in ('==', '=', '!='):
            op = self._advance().value
            if op == '=':
                op = '=='
            right = self._parse_cmp(depth + 1)
            node = _BinaryOp(op, node, right)
        return node

    def _parse_cmp(self, depth: int) -> Any:
        node = self._parse_add(depth + 1)
        while self._peek().kind == 'OP' and self._peek().value in ('<', '<=', '>', '>='):
            op = self._advance().value
            right = self._parse_add(depth + 1)
            node = _BinaryOp(op, node, right)
        return node

    def _parse_add(self, depth: int) -> Any:
        node = self._parse_mul(depth + 1)
        while self._peek().kind == 'OP' and self._peek().value in ('+', '-'):
            op = self._advance().value
            right = self._parse_mul(depth + 1)
            node = _BinaryOp(op, node, right)
        return node

    def _parse_mul(self, depth: int) -> Any:
        node = self._parse_unary(depth + 1)
        while self._peek().kind == 'OP' and self._peek().value in ('*', '/', '%'):
            op = self._advance().value
            right = self._parse_unary(depth + 1)
            node = _BinaryOp(op, node, right)
        return node

    def _parse_unary(self, depth: int) -> Any:
        if depth > MAX_AST_DEPTH:
            raise ScriptSandboxError('Script expression exceeds maximum nesting depth.')
        tok = self._peek()
        if tok.kind == 'OP' and tok.value in ('-', '+', 'NOT', '!'):
            op = self._advance().value
            if op == '!':
                op = 'NOT'
            return _UnaryOp(op, self._parse_unary(depth + 1))
        return self._parse_primary(depth + 1)

    def _parse_primary(self, depth: int) -> Any:
        if depth > MAX_AST_DEPTH:
            raise ScriptSandboxError('Script expression exceeds maximum nesting depth.')
        tok = self._peek()
        if tok.kind in ('NUMBER', 'STRING', 'BOOL', 'NULL'):
            self._advance()
            return _Literal(tok.value)
        if tok.kind == '(':
            self._advance()
            while self._peek().kind == 'NEWLINE':
                self._advance()
            inner = self.parse_expr(depth + 1)
            while self._peek().kind == 'NEWLINE':
                self._advance()
            if self._peek().kind != ')':
                raise ScriptSandboxError('Expected closing ")".')
            self._advance()
            return inner
        if tok.kind == 'IDENT':
            ident = self._advance().value
            if self._peek().kind == '(':
                self._advance()
                args: list[Any] = []
                while self._peek().kind == 'NEWLINE':
                    self._advance()
                if self._peek().kind != ')':
                    while True:
                        args.append(self.parse_expr(depth + 1))
                        while self._peek().kind == 'NEWLINE':
                            self._advance()
                        if self._peek().kind == ',':
                            self._advance()
                            while self._peek().kind == 'NEWLINE':
                                self._advance()
                            continue
                        break
                if self._peek().kind != ')':
                    raise ScriptSandboxError(f'Expected closing ")" in call to {ident}().')
                self._advance()
                return _Call(ident.upper(), args)
            return _Identifier(ident)
        raise ScriptSandboxError(f'Unexpected token "{tok.value}" at position {tok.pos}.')


def parse_script_program(source: str) -> list[Any]:
    text = str(source or '').strip()
    if not text:
        raise ScriptSandboxError('Script expression cannot be empty.')
    if len(text) > MAX_EXPRESSION_LENGTH:
        raise ScriptSandboxError(
            f'Script expression exceeds {MAX_EXPRESSION_LENGTH} character limit.'
        )
    tokens = _tokenize(text)
    return _Parser(tokens).parse_program()


def validate_script_expression(source: str) -> None:
    """Validate script syntax without executing it."""
    parse_script_program(source)


# ---------------------------------------------------------------------------
# Runtime Sandbox Evaluator
# ---------------------------------------------------------------------------


def _to_number(val: Any) -> float | int:
    if isinstance(val, bool):
        return 1 if val else 0
    if isinstance(val, (int, float)):
        if isinstance(val, float) and not math.isfinite(val):
            raise ScriptSandboxError('Non-finite numeric value.')
        return val
    if val is None or val == '':
        return 0
    try:
        dec = Decimal(str(val).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ScriptSandboxError(f'Expected a number, got "{val}".') from exc
    if not dec.is_finite():
        raise ScriptSandboxError('Non-finite numeric value.')
    return int(dec) if dec == dec.to_integral_value() else float(dec)


def _normalize_number(val: float | int) -> float | int:
    if isinstance(val, float):
        if not math.isfinite(val):
            raise ScriptSandboxError('Numeric result is not finite.')
        if val.is_integer():
            return int(val)
        return round(val, 10)
    return val


def _to_text(val: Any) -> str:
    if val is None:
        return ''
    if isinstance(val, bool):
        return 'true' if val else 'false'
    text = str(val)
    if len(text) > MAX_STRING_LENGTH:
        raise ScriptSandboxError('Text value exceeds maximum string length.')
    return text


def _is_empty(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, str):
        return val.strip() == ''
    if isinstance(val, (list, dict)):
        return len(val) == 0
    return False


def _to_date(val: Any) -> date:
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    if isinstance(val, str):
        text = val.strip()
        d = parse_date(text)
        if d is not None:
            return d
        dt = parse_datetime(text)
        if dt is not None:
            return dt.date()
    raise ScriptSandboxError(f'Expected a valid date (YYYY-MM-DD), got "{val}".')


def _json_safe_result(val: Any):
    if val is None or isinstance(val, (bool, int, str)):
        return val
    if isinstance(val, float):
        return _normalize_number(val)
    if isinstance(val, (date, datetime)):
        return val.isoformat()
    if isinstance(val, Decimal):
        return float(val)
    if isinstance(val, list):
        return [_json_safe_result(x) for x in val[:200]]
    if isinstance(val, dict):
        return {str(k): _json_safe_result(v) for k, v in list(val.items())[:200]}
    return str(val)


class ScriptExecutionContext:
    """Isolated per-execution context enforcing workspace scoping and resource caps."""

    def __init__(
        self,
        *,
        workspace,
        table: CustomTable,
        record: CustomRecord,
        fields: list[CustomField],
        persist_writes: bool = False,
        user=None,
    ):
        self.workspace = workspace
        self.table = table
        self.record = record
        self.fields = fields
        self.fields_by_key = {f.key: f for f in fields}
        self.persist_writes = persist_writes
        self.user = user
        self.deadline = time.monotonic() + SCRIPT_TIMEOUT_SECONDS
        self.steps = 0
        self.http_calls = 0
        self.in_script_execution = True
        self.pending_self_writes: dict[str, Any] = {}
        self.external_writes: list[dict] = []
        self._allowed_urls_cache: list[str] | None = None

    def check_limits(self) -> None:
        self.steps += 1
        if self.steps > MAX_EVAL_STEPS:
            raise ScriptSandboxError('Script exceeded maximum evaluation steps.')
        if time.monotonic() > self.deadline:
            raise ScriptSandboxError('Script execution timed out (1 second limit).')

    def remaining_seconds(self) -> float:
        return max(0.0, self.deadline - time.monotonic())

    def _get_allowed_urls(self) -> list[str]:
        if self._allowed_urls_cache is None:
            self._allowed_urls_cache = list(
                ScriptAllowedUrl.objects.filter(workspace=self.workspace).values_list(
                    'url_prefix', flat=True
                )
            )
        return self._allowed_urls_cache

    def _current_values(self) -> dict:
        vals = dict(self.record.values) if isinstance(self.record.values, dict) else {}
        vals.update(self.pending_self_writes)
        return vals

    def eval_node(self, node: Any) -> Any:
        self.check_limits()

        if isinstance(node, _Literal):
            return node.value

        if isinstance(node, _Identifier):
            return self._read_self_field(node.name)

        if isinstance(node, _UnaryOp):
            val = self.eval_node(node.operand)
            if node.op == 'NOT':
                return not bool(val)
            if node.op == '-':
                return _normalize_number(-_to_number(val))
            if node.op == '+':
                return _normalize_number(_to_number(val))
            raise ScriptSandboxError(f'Unknown unary operator "{node.op}".')

        if isinstance(node, _BinaryOp):
            if node.op == 'AND':
                left = self.eval_node(node.left)
                return bool(left) and bool(self.eval_node(node.right))
            if node.op == 'OR':
                left = self.eval_node(node.left)
                return bool(left) or bool(self.eval_node(node.right))

            left = self.eval_node(node.left)
            right = self.eval_node(node.right)

            if node.op == '==':
                return left == right
            if node.op == '!=':
                return left != right
            if node.op in ('<', '<=', '>', '>='):
                if left is None or right is None:
                    return False
                if isinstance(left, (int, float)) or isinstance(right, (int, float)):
                    lv, rv = _to_number(left), _to_number(right)
                else:
                    lv, rv = str(left), str(right)
                if node.op == '<':
                    return lv < rv
                if node.op == '<=':
                    return lv <= rv
                if node.op == '>':
                    return lv > rv
                return lv >= rv
            if node.op == '+':
                if isinstance(left, str) or isinstance(right, str):
                    return _to_text(left) + _to_text(right)
                return _normalize_number(_to_number(left) + _to_number(right))
            if node.op == '-':
                return _normalize_number(_to_number(left) - _to_number(right))
            if node.op == '*':
                return _normalize_number(_to_number(left) * _to_number(right))
            if node.op == '/':
                denom = _to_number(right)
                if denom == 0:
                    raise ScriptSandboxError('Division by zero.')
                return _normalize_number(_to_number(left) / denom)
            if node.op == '%':
                denom = _to_number(right)
                if denom == 0:
                    raise ScriptSandboxError('Modulo by zero.')
                return _normalize_number(_to_number(left) % denom)
            raise ScriptSandboxError(f'Unknown operator "{node.op}".')

        if isinstance(node, _Call):
            return self._eval_call(node.name, node.args)

        raise ScriptSandboxError('Unsupported AST node.')

    def _read_self_field(self, field_key: str) -> Any:
        key = str(field_key or '').strip()
        if key == 'id':
            return self.record.id
        if key == 'primary_label':
            return self.record.primary_label
        vals = self._current_values()
        if key in vals:
            return vals[key]
        # Case-insensitive fallback on field label/key
        lowered = key.lower()
        for f in self.fields:
            if f.key.lower() == lowered:
                return vals.get(f.key)
        return None

    def _eval_call(self, name: str, raw_args: list[Any]) -> Any:
        # Short-circuiting conditional functions
        if name == 'IF':
            if len(raw_args) not in (2, 3):
                raise ScriptSandboxError('IF requires 2 or 3 arguments.')
            cond = bool(self.eval_node(raw_args[0]))
            if cond:
                return self.eval_node(raw_args[1])
            return self.eval_node(raw_args[2]) if len(raw_args) == 3 else None

        if name == 'IF_EMPTY':
            if len(raw_args) != 2:
                raise ScriptSandboxError('IF_EMPTY requires 2 arguments.')
            val = self.eval_node(raw_args[0])
            return self.eval_node(raw_args[1]) if _is_empty(val) else val

        args = [self.eval_node(arg) for arg in raw_args]

        # Empty checks
        if name in ('IS_EMPTY', 'ISEMPTY'):
            self._expect_args(name, args, 1)
            return _is_empty(args[0])
        if name in ('IS_NOT_EMPTY', 'ISNOTEMPTY'):
            self._expect_args(name, args, 1)
            return not _is_empty(args[0])
        if name == 'COALESCE':
            for val in args:
                if not _is_empty(val):
                    return val
            return None

        # Arithmetic
        if name == 'ROUND':
            if len(args) not in (1, 2):
                raise ScriptSandboxError('ROUND requires 1 or 2 arguments.')
            digits = int(_to_number(args[1])) if len(args) == 2 else 0
            digits = max(-6, min(digits, 10))
            val = round(_to_number(args[0]), digits)
            return int(val) if digits <= 0 and isinstance(val, float) and val.is_integer() else val
        if name == 'ABS':
            self._expect_args(name, args, 1)
            return _normalize_number(abs(_to_number(args[0])))
        if name == 'FLOOR':
            self._expect_args(name, args, 1)
            return math.floor(_to_number(args[0]))
        if name == 'CEIL':
            self._expect_args(name, args, 1)
            return math.ceil(_to_number(args[0]))
        if name == 'POW':
            self._expect_args(name, args, 2)
            base = _to_number(args[0])
            exp = _to_number(args[1])
            if abs(exp) > MAX_POW_EXPONENT:
                raise ScriptSandboxError(f'POW exponent exceeds {MAX_POW_EXPONENT}.')
            try:
                return _normalize_number(math.pow(base, exp))
            except OverflowError as exc:
                raise ScriptSandboxError('POW result overflowed.') from exc
        if name == 'NUMBER':
            self._expect_args(name, args, 1)
            return _to_number(args[0])
        if name == 'MIN_VAL':
            if not args:
                raise ScriptSandboxError('MIN_VAL requires at least 1 argument.')
            nums = [_to_number(a) for a in args if a is not None]
            return min(nums) if nums else None
        if name == 'MAX_VAL':
            if not args:
                raise ScriptSandboxError('MAX_VAL requires at least 1 argument.')
            nums = [_to_number(a) for a in args if a is not None]
            return max(nums) if nums else None

        # Text
        if name == 'CONCAT':
            out = ''.join(_to_text(a) for a in args)
            if len(out) > MAX_STRING_LENGTH:
                raise ScriptSandboxError('CONCAT result exceeds maximum string length.')
            return out
        if name == 'TEXT':
            self._expect_args(name, args, 1)
            return _to_text(args[0])
        if name == 'UPPER':
            self._expect_args(name, args, 1)
            return _to_text(args[0]).upper()
        if name == 'LOWER':
            self._expect_args(name, args, 1)
            return _to_text(args[0]).lower()
        if name == 'TRIM':
            self._expect_args(name, args, 1)
            return _to_text(args[0]).strip()
        if name == 'LEN':
            self._expect_args(name, args, 1)
            return len(_to_text(args[0]))
        if name == 'LEFT':
            self._expect_args(name, args, 2)
            n = max(0, int(_to_number(args[1])))
            return _to_text(args[0])[:n]
        if name == 'RIGHT':
            self._expect_args(name, args, 2)
            n = max(0, int(_to_number(args[1])))
            s = _to_text(args[0])
            return s[-n:] if n > 0 else ''
        if name == 'SUBSTR':
            if len(args) not in (2, 3):
                raise ScriptSandboxError('SUBSTR requires 2 or 3 arguments.')
            s = _to_text(args[0])
            start = max(0, int(_to_number(args[1])))
            if len(args) == 3:
                length = max(0, int(_to_number(args[2])))
                return s[start : start + length]
            return s[start:]
        if name == 'REPLACE':
            self._expect_args(name, args, 3)
            return _to_text(args[0]).replace(_to_text(args[1]), _to_text(args[2]))
        if name == 'CONTAINS':
            self._expect_args(name, args, 2)
            return _to_text(args[1]) in _to_text(args[0])
        if name == 'STARTS_WITH':
            self._expect_args(name, args, 2)
            return _to_text(args[0]).startswith(_to_text(args[1]))
        if name == 'ENDS_WITH':
            self._expect_args(name, args, 2)
            return _to_text(args[0]).endswith(_to_text(args[1]))

        # Date math
        if name == 'TODAY':
            self._expect_args(name, args, 0)
            return timezone.localdate().isoformat()
        if name == 'NOW':
            self._expect_args(name, args, 0)
            return timezone.now().isoformat()
        if name == 'DATE':
            self._expect_args(name, args, 3)
            try:
                d = date(int(_to_number(args[0])), int(_to_number(args[1])), int(_to_number(args[2])))
            except ValueError as exc:
                raise ScriptSandboxError(f'Invalid date: {exc}') from exc
            return d.isoformat()
        if name == 'PARSE_DATE':
            self._expect_args(name, args, 1)
            return _to_date(args[0]).isoformat()
        if name == 'DATE_ADD':
            self._expect_args(name, args, 2)
            d = _to_date(args[0])
            days = int(_to_number(args[1]))
            return (d + timedelta(days=days)).isoformat()
        if name == 'DATE_DIFF':
            self._expect_args(name, args, 2)
            d1 = _to_date(args[0])
            d2 = _to_date(args[1])
            return (d1 - d2).days
        if name == 'YEAR':
            self._expect_args(name, args, 1)
            return _to_date(args[0]).year
        if name == 'MONTH':
            self._expect_args(name, args, 1)
            return _to_date(args[0]).month
        if name == 'DAY':
            self._expect_args(name, args, 1)
            return _to_date(args[0]).day
        if name == 'FORMAT_DATE':
            if len(args) not in (1, 2):
                raise ScriptSandboxError('FORMAT_DATE requires 1 or 2 arguments.')
            d = _to_date(args[0])
            fmt = _to_text(args[1]) if len(args) == 2 else '%Y-%m-%d'
            return d.strftime(fmt)

        # Record & Relation functions
        if name == 'FIELD':
            self._expect_args(name, args, 1)
            return self._read_self_field(_to_text(args[0]))

        if name == 'SET':
            self._expect_args(name, args, 2)
            return self._set_self_field(_to_text(args[0]), args[1])

        if name == 'LOOKUP':
            self._expect_args(name, args, 2)
            return self._lookup_relation(_to_text(args[0]), _to_text(args[1]))

        if name == 'COUNT':
            if len(args) not in (1, 2):
                raise ScriptSandboxError('COUNT requires 1 or 2 arguments.')
            rel_key = _to_text(args[1]) if len(args) == 2 else None
            return self._rollup_children('COUNT', _to_text(args[0]), None, rel_key)

        if name in ('SUM', 'MIN', 'MAX'):
            if len(args) not in (2, 3):
                raise ScriptSandboxError(f'{name} requires 2 or 3 arguments.')
            rel_key = _to_text(args[2]) if len(args) == 3 else None
            return self._rollup_children(name, _to_text(args[0]), _to_text(args[1]), rel_key)

        if name == 'GET_RECORD':
            self._expect_args(name, args, 3)
            return self._get_workspace_record_field(
                _to_text(args[0]), args[1], _to_text(args[2])
            )

        if name == 'WRITE_RECORD':
            self._expect_args(name, args, 4)
            return self._write_workspace_record_field(
                _to_text(args[0]), args[1], _to_text(args[2]), args[3]
            )

        # Allowlisted HTTPS
        if name == 'HTTP_GET':
            self._expect_args(name, args, 1)
            return self._http_get(_to_text(args[0]))

        if name == 'JSON_GET':
            self._expect_args(name, args, 2)
            return self._json_get(args[0], _to_text(args[1]))

        raise ScriptSandboxError(f'Unknown function "{name}".')

    @staticmethod
    def _expect_args(name: str, args: list[Any], count: int) -> None:
        if len(args) != count:
            raise ScriptSandboxError(f'{name} requires {count} argument(s).')

    def _is_field_hidden_for_user(self, object_key: str, field_key: str) -> bool:
        if self.user is None:
            return False
        rights = get_user_field_rights(self.user, self.workspace, object_key)
        return rights.get(field_key) == FIELD_RIGHT_HIDDEN

    def _set_self_field(self, field_key: str, value: Any) -> Any:
        key = field_key.strip()
        if key in BLOCKED_WRITE_SYSTEM_FIELDS:
            raise ScriptSandboxError(f'Cannot write protected field "{key}".')
        field = self.fields_by_key.get(key)
        if field is None:
            raise ScriptSandboxError(f'Field "{key}" does not exist on {self.table.name}.')
        if field.field_type == CustomField.TYPE_SCRIPT:
            raise ScriptSandboxError('A script cannot write to a script field or chain scripts.')
        self.pending_self_writes[field.key] = _json_safe_result(value)
        return value

    def _resolve_model_and_table(self, raw_object_key: str):
        from .crm_service import CRM_MODELS_BY_KEY

        key = (raw_object_key or '').strip().lower()
        if not key or key in PROTECTED_OBJECT_KEYS:
            raise ScriptSandboxError(
                f'Access to "{raw_object_key}" is not allowed in the script sandbox.'
            )
        if key in CRM_MODELS_BY_KEY:
            return CRM_MODELS_BY_KEY[key], None
        target_table = (
            CustomTable.objects.filter(workspace=self.workspace, object_key=key)
            .prefetch_related('fields')
            .first()
        )
        if target_table is not None:
            return CustomRecord, target_table
        raise ScriptSandboxError(f'Unknown object "{raw_object_key}" in this workspace.')

    def _read_model_field(self, target_record, target_table: CustomTable | None, field_key: str):
        if target_table is not None:
            if field_key == 'id':
                return target_record.id
            if field_key == 'primary_label':
                return target_record.primary_label
            vals = target_record.values if isinstance(target_record.values, dict) else {}
            return vals.get(field_key)

        if field_key in BLOCKED_WRITE_SYSTEM_FIELDS and field_key != 'id':
            raise ScriptSandboxError(f'Cannot read protected field "{field_key}".')
        if not hasattr(target_record, field_key):
            return None
        attr = getattr(target_record, field_key)
        if callable(attr):
            return None
        return _json_safe_result(attr)

    def _lookup_relation(self, relation_field_key: str, target_field_key: str) -> Any:
        rel_field = self.fields_by_key.get(relation_field_key.strip())
        if rel_field is None or rel_field.field_type != CustomField.TYPE_RELATION:
            raise ScriptSandboxError(
                f'"{relation_field_key}" is not a relation field on {self.table.name}.'
            )
        vals = self._current_values()
        target_id = vals.get(rel_field.key)
        if not target_id:
            return None
        try:
            target_pk = int(target_id)
        except (TypeError, ValueError):
            return None

        model_cls, target_table = self._resolve_model_and_table(rel_field.relation_target_object_key)
        qs = model_cls.objects.filter(workspace=self.workspace, id=target_pk)
        if target_table is not None:
            qs = qs.filter(table=target_table)
        target_record = qs.first()
        if target_record is None:
            return None
        if self.user is not None:
            if not user_can_see_record(self.user, self.workspace, target_record):
                raise ScriptSandboxError('You do not have permission to access the related record.')
            target_key = rel_field.relation_target_object_key
            if self._is_field_hidden_for_user(target_key, target_field_key.strip()):
                raise ScriptSandboxError(f'Field "{target_field_key.strip()}" is hidden for your role.')
        return self._read_model_field(target_record, target_table, target_field_key.strip())

    def _rollup_children(
        self,
        agg: str,
        child_table_key: str,
        value_field_key: str | None,
        relation_field_key: str | None,
    ) -> Any:
        child_table = (
            CustomTable.objects.filter(
                workspace=self.workspace,
                object_key=child_table_key.strip().lower(),
            )
            .prefetch_related('fields')
            .first()
        )
        if child_table is None:
            raise ScriptSandboxError(
                f'Child custom table "{child_table_key}" not found in this workspace.'
            )

        links = CustomRecordRelation.objects.select_related('source_record', 'field').filter(
            workspace=self.workspace,
            source_table=child_table,
            target_object_type=self.table.object_key,
            target_object_id=self.record.id,
        )
        if relation_field_key:
            links = links.filter(field__key=relation_field_key.strip())

        child_records = [
            link.source_record
            for link in links
            if self.user is None or user_can_see_record(self.user, self.workspace, link.source_record)
        ]
        if agg == 'COUNT':
            return len(child_records)

        if not value_field_key:
            raise ScriptSandboxError(f'{agg} requires a value field key.')

        val_key = value_field_key.strip()
        numbers: list[float | int] = []
        for rec in child_records:
            self.check_limits()
            vals = rec.values if isinstance(rec.values, dict) else {}
            raw_val = vals.get(val_key)
            if raw_val is None or raw_val == '':
                continue
            numbers.append(_to_number(raw_val))

        if agg == 'SUM':
            return _normalize_number(sum(numbers)) if numbers else 0
        if agg == 'MIN':
            return min(numbers) if numbers else None
        if agg == 'MAX':
            return max(numbers) if numbers else None
        raise ScriptSandboxError(f'Unsupported rollup "{agg}".')

    def _get_workspace_record_field(self, object_key: str, record_id: Any, field_key: str) -> Any:
        try:
            pk = int(record_id)
        except (TypeError, ValueError) as exc:
            raise ScriptSandboxError('GET_RECORD requires an integer record ID.') from exc
        model_cls, target_table = self._resolve_model_and_table(object_key)
        qs = model_cls.objects.filter(workspace=self.workspace, id=pk)
        if target_table is not None:
            qs = qs.filter(table=target_table)
        target_record = qs.first()
        if target_record is None:
            raise ScriptSandboxError('Record not found in this workspace.')
        if self.user is not None:
            if not user_can_see_record(self.user, self.workspace, target_record):
                raise ScriptSandboxError('Record not found in this workspace.')
            if self._is_field_hidden_for_user(object_key.strip().lower(), field_key.strip()):
                raise ScriptSandboxError(f'Field "{field_key.strip()}" is hidden for your role.')
        return self._read_model_field(target_record, target_table, field_key.strip())

    def _write_workspace_record_field(
        self, object_key: str, record_id: Any, field_key: str, value: Any
    ) -> Any:
        key = field_key.strip()
        if key in BLOCKED_WRITE_SYSTEM_FIELDS:
            raise ScriptSandboxError(f'Cannot write protected field "{key}".')
        try:
            pk = int(record_id)
        except (TypeError, ValueError) as exc:
            raise ScriptSandboxError('WRITE_RECORD requires an integer record ID.') from exc

        model_cls, target_table = self._resolve_model_and_table(object_key)
        qs = model_cls.objects.filter(workspace=self.workspace, id=pk)
        if target_table is not None:
            qs = qs.filter(table=target_table)
        target_record = qs.first()
        if target_record is None:
            raise ScriptSandboxError('Record not found in this workspace.')
        norm_obj_key = object_key.strip().lower()
        if self.user is not None:
            if not user_can_see_record(self.user, self.workspace, target_record):
                raise ScriptSandboxError('Record not found in this workspace.')
            if self._is_field_hidden_for_user(norm_obj_key, key):
                raise ScriptSandboxError(f'Field "{key}" is hidden for your role.')

        safe_val = _json_safe_result(value)

        if target_table is not None:
            target_field = target_table.fields.filter(key=key).first()
            if target_field is None:
                raise ScriptSandboxError(
                    f'Field "{key}" does not exist on {target_table.name}.'
                )
            if target_field.field_type == CustomField.TYPE_SCRIPT:
                raise ScriptSandboxError('A script cannot write to another script field.')
            prev_vals = dict(target_record.values) if isinstance(target_record.values, dict) else {}
            prev_val = prev_vals.get(key)
            if self.persist_writes and prev_val != safe_val:
                prev_vals[key] = safe_val
                target_record.values = prev_vals
                if target_field.is_primary:
                    target_record.primary_label = str(safe_val or '')[:255]
                target_record.save()
                record_audit_event(
                    workspace=self.workspace,
                    object_type=target_table.object_key,
                    object_id=target_record.id,
                    record_label=target_record.primary_label or f'{target_table.name} #{target_record.id}',
                    action=AuditLog.ACTION_UPDATE,
                    field_name=key,
                    previous_value=prev_val,
                    new_value=safe_val,
                    actor_kind=AuditLog.ACTOR_KIND_SCRIPT,
                    actor_label='Script sandbox',
                    record=target_record,
                )
            self.external_writes.append(
                {
                    'object_key': target_table.object_key,
                    'record_id': target_record.id,
                    'field_key': key,
                    'value': safe_val,
                }
            )
            return safe_val

        # Starter / pack CRM model write (non-relational scalar field only)
        if norm_obj_key == 'policy':
            from .crm_service import FORBIDDEN_POLICY_SENSITIVE_KEYS
            if key.lower() in FORBIDDEN_POLICY_SENSITIVE_KEYS:
                raise ScriptSandboxError(f'Field "{key}" is prohibited on Policy records.')
        if norm_obj_key == 'invoice':
            locked_invoice_fields = {
                'total_amount',
                'amount_paid',
                'status',
                'invoice_status',
                'invoice_status_id',
                'invoice_number',
                'warehouse',
                'warehouse_id',
            }
            inv_status = getattr(target_record, 'invoice_status', None)
            is_draft = (
                inv_status.category == 'draft'
                if inv_status is not None
                else str(getattr(target_record, 'status', '')).strip().lower() == 'draft'
            )
            if not is_draft and key in locked_invoice_fields:
                raise ScriptSandboxError(
                    f'Cannot modify "{key}" on a non-Draft invoice via script.'
                )
        if not hasattr(target_record, key):
            raise ScriptSandboxError(f'Field "{key}" does not exist on {object_key}.')
        model_field = target_record._meta.get_field(key)
        if model_field.is_relation:
            raise ScriptSandboxError(f'Cannot directly write relation field "{key}".')
        prev_val = _json_safe_result(getattr(target_record, key))
        if self.persist_writes and prev_val != safe_val:
            setattr(target_record, key, safe_val)
            target_record.save(update_fields=[key, 'updated_at'] if hasattr(target_record, 'updated_at') else [key])
            record_audit_event(
                workspace=self.workspace,
                object_type=object_key.strip().lower(),
                object_id=target_record.id,
                record_label=str(getattr(target_record, 'name', None) or getattr(target_record, 'title', None) or f'#{target_record.id}'),
                action=AuditLog.ACTION_UPDATE,
                field_name=key,
                previous_value=prev_val,
                new_value=safe_val,
                actor_kind=AuditLog.ACTOR_KIND_SCRIPT,
                actor_label='Script sandbox',
                record=target_record,
            )
        self.external_writes.append(
            {
                'object_key': object_key.strip().lower(),
                'record_id': target_record.id,
                'field_key': key,
                'value': safe_val,
            }
        )
        return safe_val

    def _http_get(self, url: str) -> Any:
        if self.http_calls >= MAX_HTTP_CALLS:
            raise ScriptSandboxError(f'Script exceeded maximum of {MAX_HTTP_CALLS} HTTP calls.')
        remaining = self.remaining_seconds()
        if remaining <= 0.05:
            raise ScriptSandboxError('Script execution timed out before HTTP call.')
        self.http_calls += 1
        timeout = min(DEFAULT_HTTP_TIMEOUT_SECONDS, remaining)
        try:
            return fetch_allowlisted_https(
                url,
                allowed_prefixes=self._get_allowed_urls(),
                timeout_seconds=timeout,
            )
        except ScriptHttpError as exc:
            raise ScriptSandboxError(str(exc)) from exc

    @staticmethod
    def _json_get(data: Any, path: str) -> Any:
        current = data
        for part in [p for p in path.split('.') if p != '']:
            if isinstance(current, dict):
                current = current.get(part)
            elif isinstance(current, list) and part.isdigit():
                idx = int(part)
                current = current[idx] if 0 <= idx < len(current) else None
            else:
                return None
        return _json_safe_result(current)


def evaluate_script_expression(
    workspace,
    table: CustomTable,
    record: CustomRecord,
    expression: str,
    *,
    fields: list[CustomField] | None = None,
    persist_writes: bool = False,
    user=None,
) -> dict:
    """Evaluate a single script expression in the sandbox."""
    start = time.monotonic()
    field_list = fields if fields is not None else list(table.fields.all())
    ctx = ScriptExecutionContext(
        workspace=workspace,
        table=table,
        record=record,
        fields=field_list,
        persist_writes=persist_writes,
        user=user,
    )
    try:
        stmts = parse_script_program(expression)
        result = None
        for stmt in stmts:
            result = ctx.eval_node(stmt)
        duration_ms = int(round((time.monotonic() - start) * 1000))
        return {
            'ok': True,
            'value': _json_safe_result(result),
            'error': '',
            'duration_ms': duration_ms,
            'self_writes': ctx.pending_self_writes,
            'external_writes': ctx.external_writes,
        }
    except ScriptSandboxError as exc:
        duration_ms = int(round((time.monotonic() - start) * 1000))
        return {
            'ok': False,
            'value': None,
            'error': str(exc),
            'duration_ms': duration_ms,
            'self_writes': {},
            'external_writes': [],
        }


def run_record_script_fields(
    workspace,
    table: CustomTable,
    record: CustomRecord,
    *,
    fields: list[CustomField] | None = None,
    user=None,
) -> bool:
    """Evaluate all script fields on a CustomRecord and persist computed values & metadata."""
    from .seat_billing_service import is_workspace_unpaid

    if is_workspace_unpaid(workspace):
        return False
    field_list = fields if fields is not None else list(table.fields.all())
    script_fields = [f for f in field_list if f.field_type == CustomField.TYPE_SCRIPT]
    if not script_fields:
        return False

    values = dict(record.values) if isinstance(record.values, dict) else {}
    script_meta = dict(record.script_meta) if isinstance(record.script_meta, dict) else {}
    fields_by_key = {f.key: f for f in field_list}
    changes: list[tuple[str, Any, Any]] = []
    changed = False

    for sfield in script_fields:
        expr = (sfield.script_expression or '').strip()
        if not expr:
            if values.get(sfield.key) is not None or sfield.key in script_meta:
                values[sfield.key] = None
                script_meta.pop(sfield.key, None)
                changed = True
            continue

        outcome = evaluate_script_expression(
            workspace,
            table,
            record,
            expr,
            fields=field_list,
            persist_writes=True,
            user=user,
        )
        ran_at = timezone.now().isoformat()
        if outcome['ok']:
            # Apply any SET(...) writes on non-script fields of this record
            for write_key, write_val in outcome['self_writes'].items():
                if write_key in fields_by_key and fields_by_key[write_key].field_type != CustomField.TYPE_SCRIPT:
                    prev_w = values.get(write_key)
                    if prev_w != write_val:
                        values[write_key] = write_val
                        changes.append((write_key, prev_w, write_val))
                        changed = True

            prev_val = values.get(sfield.key)
            next_val = outcome['value']
            if prev_val != next_val:
                values[sfield.key] = next_val
                changes.append((sfield.key, prev_val, next_val))
                changed = True

            new_meta = {
                'status': 'ok',
                'error': '',
                'duration_ms': outcome['duration_ms'],
                'ran_at': ran_at,
            }
        else:
            new_meta = {
                'status': 'error',
                'error': outcome['error'],
                'duration_ms': outcome['duration_ms'],
                'ran_at': ran_at,
            }

        if script_meta.get(sfield.key) != new_meta:
            script_meta[sfield.key] = new_meta
            changed = True

    if changed:
        primary_field = next((f for f in field_list if f.is_primary), None)
        record.values = values
        record.script_meta = script_meta
        update_fields = ['values', 'script_meta', 'updated_at']
        if primary_field:
            record.primary_label = str(values.get(primary_field.key) or '')[:255]
            update_fields.append('primary_label')
        record.save(update_fields=update_fields)

        label = record.primary_label or f'{table.name} #{record.id}'
        for field_name, prev_val, next_val in changes:
            record_audit_event(
                workspace=workspace,
                object_type=table.object_key,
                object_id=record.id,
                record_label=label,
                action=AuditLog.ACTION_UPDATE,
                field_name=field_name,
                previous_value=prev_val,
                new_value=next_val,
                actor_kind=AuditLog.ACTOR_KIND_SCRIPT,
                actor_label='Script sandbox',
                record=record,
            )
    return changed


# ---------------------------------------------------------------------------
# Owner-managed HTTPS Allowlist Service
# ---------------------------------------------------------------------------


def _serialize_allowed_url(entry: ScriptAllowedUrl) -> dict:
    return {
        'id': entry.id,
        'url_prefix': entry.url_prefix,
        'description': entry.description or '',
        'is_private_or_local': is_url_private_or_local(entry.url_prefix),
        'created_by_email': entry.created_by.email if entry.created_by else '',
        'created_at': entry.created_at.isoformat() if entry.created_at else None,
        'updated_at': entry.updated_at.isoformat() if entry.updated_at else None,
    }


def list_script_allowed_urls(workspace, user) -> dict:
    is_owner = is_workspace_owner(user, workspace)
    if not is_owner and not user_has_role_switch(user, workspace, 'scripts'):
        raise CrmDomainError(
            'Your role does not have the Scripts switch enabled.',
            status_code=403,
        )
    entries = ScriptAllowedUrl.objects.filter(workspace=workspace).select_related('created_by')
    return {
        'allowed_urls': [_serialize_allowed_url(e) for e in entries],
        'can_edit': is_owner,
    }


@transaction.atomic
def add_script_allowed_url(workspace, user, payload: dict) -> dict:
    if not is_workspace_owner(user, workspace):
        raise CrmDomainError(
            'Only the workspace Owner can edit the script HTTPS allowlist.',
            status_code=403,
        )
    raw_url = str(payload.get('url_prefix') or payload.get('url') or '').strip()
    description = str(payload.get('description') or '').strip()[:200]
    try:
        normalized = normalize_allowlist_url(raw_url)
    except ScriptHttpError as exc:
        raise CrmDomainError(str(exc), status_code=400) from exc

    try:
        entry = ScriptAllowedUrl.objects.create(
            workspace=workspace,
            url_prefix=normalized,
            description=description,
            created_by=user,
        )
    except IntegrityError as exc:
        raise CrmDomainError('This HTTPS URL is already on the allowlist.', status_code=400) from exc

    record_audit_event(
        workspace=workspace,
        object_type='script_allowed_url',
        object_id=entry.id,
        record_label=entry.url_prefix,
        action=AuditLog.ACTION_CREATE,
        field_name='url_prefix',
        previous_value=None,
        new_value=entry.url_prefix,
        actor_kind=AuditLog.ACTOR_KIND_PERSON,
        actor_user=user,
    )
    serialized = _serialize_allowed_url(entry)
    warning = (
        'Note: Private, loopback, and link-local addresses are still refused at script runtime.'
        if serialized['is_private_or_local']
        else ''
    )
    return {
        'allowed_url': serialized,
        'warning': warning,
        'message': f'Added {entry.url_prefix} to the script allowlist.',
    }


@transaction.atomic
def delete_script_allowed_url(workspace, user, entry_id: int) -> dict:
    if not is_workspace_owner(user, workspace):
        raise CrmDomainError(
            'Only the workspace Owner can edit the script HTTPS allowlist.',
            status_code=403,
        )
    entry = ScriptAllowedUrl.objects.filter(workspace=workspace, id=entry_id).first()
    if entry is None:
        raise CrmDomainError('Allowlist entry not found.', status_code=404)

    url_prefix = entry.url_prefix
    eid = entry.id
    entry.delete()

    record_audit_event(
        workspace=workspace,
        object_type='script_allowed_url',
        object_id=eid,
        record_label=url_prefix,
        action=AuditLog.ACTION_DELETE,
        field_name='url_prefix',
        previous_value=url_prefix,
        new_value=None,
        actor_kind=AuditLog.ACTOR_KIND_PERSON,
        actor_user=user,
    )
    return {
        'deleted': True,
        'id': eid,
        'message': f'Removed {url_prefix} from the script allowlist.',
    }
