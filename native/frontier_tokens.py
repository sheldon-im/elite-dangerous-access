"""Shared recursive-descent Frontier localization expression parser and fail-closed cleaner.

Frontier's Cobra Engine writes untranslated localization expressions into ``DataStore``
properties (for example ``$Mission_DeliverGoods:#CommodityName=$ConsumerTechnology_name;:...;``,
``$$PRICE:#value=28720;:#commanderName=CMDR;``, or ``$MISSIONUTIL_MONEYIFY:#value=265744;``),
while Scaleform ``TextField`` nodes hold text already translated by the game engine.

This module replaces ad-hoc regex token strippers across ``native/`` with one exact parser:
- Properly handles nested ``$...;`` expressions and spaces/punctuation inside parameter values.
- Never strips ``$`` and ``:#...;`` off an unresolved key (preventing bare ``MISSIONUTIL_*`` leaks).
- Fails closed (drops unresolved token nodes cleanly) when formatting player-facing text.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import math
import re

_IDENT_FIRST_CHARS = frozenset('ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_#')
_IDENT_CHARS = frozenset('ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-')
_PLACEHOLDER_SUB_RE = re.compile(r'\$(#[^;]+);')
_ORPHAN_COMMA_RE = re.compile(r'\s*,\s*(?:,\s*)+')
_BARE_INTERNAL_TOKEN_RE = re.compile(
    r'\b(?:MISSIONUTIL|MissionUtil|Mission)_[A-Za-z0-9_]+(?::#[^\s,;()]+)?'
    r'|\bLIGHT_YEAR_DISTANCE[A-Z0-9_]*\b',
)
_DATASTORE_LITERAL_AMP_RE = re.compile(
    r'(^|(?<=[\s,;(]))&(?!amp;|lt;|gt;|quot;|apos;)([A-Za-z0-9])',
)


@dataclass(frozen=True)
class ParsedFrontierToken:
    """One parsed ``$Key[:#k=v...];`` or double-wrapped ``$$Inner:...;:#k=v;`` span."""

    start: int
    end: int
    raw: str
    closed: bool
    key: str  # Empty for double-wrapped ``$$...`` tokens
    inner_expr: str | None  # Raw inner ``$...;`` when double-wrapped
    params_raw: tuple[tuple[str, str], ...]


def is_frontier_token_start(text: str, pos: int) -> bool:
    """Return True if ``text[pos]`` begins a Frontier ``$Key`` or ``$$Inner`` token (never ``$500``)."""
    n = len(text)
    if pos < 0 or pos >= n or text[pos] != '$':
        return False
    if pos + 1 >= n:
        return False
    nxt = text[pos + 1]
    if nxt == '$':
        return pos + 2 < n and text[pos + 2] in _IDENT_FIRST_CHARS
    return nxt in _IDENT_FIRST_CHARS


def _parse_params_balanced(raw: str) -> tuple[tuple[str, str], ...]:
    """Split ``#k1=v1:#k2=$Inner:#a=b;:...`` at top-level ``:#`` or ``;`` boundaries."""
    if not raw:
        return ()
    parts: list[str] = []
    cur: list[str] = []
    depth = 0
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == '$' and is_frontier_token_start(raw, i):
            if i + 1 < n and raw[i + 1] == '$':
                depth += 2
                cur.append('$$')
                i += 2
            else:
                depth += 1
                cur.append('$')
                i += 1
            continue
        if ch == ';':
            if depth > 0:
                depth -= 1
                cur.append(ch)
            else:
                parts.append(''.join(cur))
                cur = []
            i += 1
            continue
        if depth == 0 and ch == ':' and i + 1 < n and raw[i + 1] == '#':
            parts.append(''.join(cur))
            cur = ['#']
            i += 2
            continue
        cur.append(ch)
        i += 1
    if cur:
        parts.append(''.join(cur))

    out: list[tuple[str, str]] = []
    for part in parts:
        p = part.strip()
        if not p or '=' not in p:
            continue
        k, v = p.split('=', 1)
        k_clean = k.lstrip('#').strip()
        if k_clean:
            out.append((k_clean, v.strip()))
    return tuple(out)


def parse_frontier_token_at(text: str, start: int) -> ParsedFrontierToken | None:
    """Parse one balanced (or truncated parameterized) Frontier token starting at ``start``."""
    if not is_frontier_token_start(text, start):
        return None
    n = len(text)

    # Case 1: Double-wrapped ``$$Inner:...;:#outerParam=val;``
    if start + 1 < n and text[start + 1] == '$':
        inner = parse_frontier_token_at(text, start + 1)
        if inner is None or not inner.closed:
            return None
        pos = inner.end
        if pos < n and text[pos] == ':':
            param_start = pos + 1
            depth = 0
            i = param_start
            while i < n:
                ch = text[i]
                if ch == '$' and is_frontier_token_start(text, i):
                    if i + 1 < n and text[i + 1] == '$':
                        depth += 2
                        i += 2
                    else:
                        depth += 1
                        i += 1
                    continue
                if ch == ';':
                    if depth == 0:
                        params_str = text[param_start:i]
                        return ParsedFrontierToken(
                            start=start,
                            end=i + 1,
                            raw=text[start:i + 1],
                            closed=True,
                            key='',
                            inner_expr=inner.raw,
                            params_raw=_parse_params_balanced(params_str),
                        )
                    depth -= 1
                i += 1
            # Truncated double-wrapped expression (no closing outer ';')
            return ParsedFrontierToken(
                start=start,
                end=n,
                raw=text[start:n],
                closed=False,
                key='',
                inner_expr=inner.raw,
                params_raw=_parse_params_balanced(text[param_start:n]),
            )
        if pos < n and text[pos] == ';':
            return ParsedFrontierToken(
                start=start,
                end=pos + 1,
                raw=text[start:pos + 1],
                closed=True,
                key='',
                inner_expr=inner.raw,
                params_raw=(),
            )
        return None

    # Case 2: Standard ``$Key;`` / ``$Key:#k=v...;`` / ``$#param:mods;``
    pos = start + 1
    if text[pos] == '#':
        key_start = pos
        pos += 1
        while pos < n and text[pos] in _IDENT_CHARS:
            pos += 1
        key = text[key_start:pos]
    else:
        key_start = pos
        while pos < n and text[pos] in _IDENT_CHARS:
            pos += 1
        key = text[key_start:pos]
    if not key or key == '#':
        return None

    if pos < n and text[pos] == ';':
        return ParsedFrontierToken(
            start=start,
            end=pos + 1,
            raw=text[start:pos + 1],
            closed=True,
            key=key,
            inner_expr=None,
            params_raw=(),
        )

    if pos < n and text[pos] == ':':
        param_start = pos + 1
        depth = 0
        i = param_start
        while i < n:
            ch = text[i]
            if ch == '$' and is_frontier_token_start(text, i):
                if i + 1 < n and text[i + 1] == '$':
                    depth += 2
                    i += 2
                else:
                    depth += 1
                    i += 1
                continue
            if ch == ';':
                if depth == 0:
                    params_str = text[param_start:i]
                    return ParsedFrontierToken(
                        start=start,
                        end=i + 1,
                        raw=text[start:i + 1],
                        closed=True,
                        key=key,
                        inner_expr=None,
                        params_raw=_parse_params_balanced(params_str),
                    )
                depth -= 1
            elif depth == 0 and ch in ('\r', '\n'):
                break
            i += 1
        # Unclosed parameterized token (e.g. truncated ``$MissionUtil_RewardUnits:#name=``
        # or ``$MissionUtil_Contract_...:#commodity= (54)``). Only treat as token if ``:#``
        # parameter syntax is present so random prose with ``$foo: bar`` is unaffected.
        if param_start < n and text[param_start] == '#':
            end_i = param_start
            while end_i < n:
                ch = text[end_i]
                if ch in ('\r', '\n', '(', ')'):
                    break
                if ch == ' ' and end_i + 1 < n and text[end_i:end_i + 3] == ' / ':
                    break
                if ch == ',' and (end_i + 1 >= n or text[end_i + 1] == ' '):
                    break
                end_i += 1
            return ParsedFrontierToken(
                start=start,
                end=end_i,
                raw=text[start:end_i],
                closed=False,
                key=key,
                inner_expr=None,
                params_raw=_parse_params_balanced(text[param_start:end_i]),
            )
    return None


def format_frontier_number(
    raw_val: str,
    *,
    decimals: int | None = None,
    currency: bool = False,
    signed: bool = False,
) -> str:
    try:
        num = float(raw_val)
    except ValueError:
        return raw_val
    if not math.isfinite(num):
        return raw_val
    if decimals is not None:
        decimals = max(0, min(6, decimals))
    if decimals is None:
        if abs(num - round(num)) < 1e-4:
            txt = f'{int(round(num)):,}'
        else:
            txt = f'{num:,.2f}'.rstrip('0').rstrip('.')
    elif decimals == 0:
        txt = f'{int(round(num)):,}'
    else:
        txt = f'{num:,.{decimals}f}'
    if signed and num > 0 and not txt.startswith('+'):
        txt = '+' + txt
    if currency:
        return f'{txt} CR'
    return txt


def substitute_frontier_params(template: str, params: dict[str, str]) -> str:
    """Substitute Frontier ``$#name:format;`` placeholders inside a resolved OVL template."""
    params_ci = {k.lower(): v for k, v in params.items()}

    def _sub(m: re.Match[str]) -> str:
        body = m.group(1)
        segs = body.split(':')
        name = segs[0].lstrip('#').strip()
        raw_val = params.get(name)
        if raw_val is None:
            raw_val = params_ci.get(name.lower())
        if raw_val is None:
            return m.group(0)
        mods = {
            s.split('=')[0].strip(): (s.split('=')[1].strip() if '=' in s else True)
            for s in segs[1:]
        }
        decimals = None
        if 'decimalPlaces' in mods:
            try:
                decimals = int(str(mods['decimalPlaces']))
            except ValueError:
                decimals = None
        is_currency = 'currency' in mods
        is_signed = 'showSign' in mods or 'sign' in mods
        if is_currency or decimals is not None or 'number' in mods or 'float' in mods or 'int' in mods:
            return format_frontier_number(raw_val, decimals=decimals, currency=is_currency, signed=is_signed)
        return raw_val

    return _PLACEHOLDER_SUB_RE.sub(_sub, template)


def format_builtin_frontier_token(token_key: str, params: dict[str, str]) -> str | None:
    """Format verified numeric/value Frontier built-in tokens without inventing localized prose."""
    up = token_key.upper()
    if up == 'LOCATION_SYSTEM_NAME':
        name = (params.get('name') or '').strip()
        if name and '$' not in name:
            return name
        return None
    if 'value' not in params:
        return None
    val = params['value']
    if not val or '$' in val:
        return None
    if up in ('PRICE', 'MISSIONUTIL_MONEYIFY'):
        return format_frontier_number(val, decimals=0, currency=True)
    if up == 'PERCENT_DIFF':
        return format_frontier_number(val, decimals=1, signed=True) + '%'
    if up in ('UNIT', 'MASS_NO_SYMBOL_W_DECIMAL', 'DISTANCE'):
        return format_frontier_number(val)
    if up == 'WEAPON_RATE_OF_FIRE':
        return format_frontier_number(val, decimals=1) + '/s'
    return None


def resolve_frontier_text(
    text: str,
    lookup_key: Callable[[str], str | None],
    *,
    drop_unresolved: bool = False,
    max_depth: int = 6,
) -> str:
    """Resolve nested Frontier ``$Token[:#k=v];`` expressions via recursive-descent parsing.

    Unlike regex unwrapping, unresolved keys NEVER have their ``$`` or ``:#...;`` stripped
    into bare internal identifiers: they either fail closed to ``''`` (when ``drop_unresolved``
    is True) or remain intact for explicit diagnostic inspection.
    """
    if not text or '$' not in text:
        return text

    def _resolve_span(src: str, depth: int) -> tuple[str, bool]:
        if depth >= max_depth or '$' not in src:
            return src, False
        out: list[str] = []
        any_resolved = False
        i = 0
        n = len(src)
        while i < n:
            if src[i] == '$' and is_frontier_token_start(src, i):
                tok = parse_frontier_token_at(src, i)
                if tok is not None:
                    resolved_text, ok = _eval_token(tok, depth + 1)
                    if ok:
                        out.append(resolved_text)
                        any_resolved = True
                    elif drop_unresolved:
                        any_resolved = True
                    else:
                        out.append(tok.raw)
                    i = tok.end
                    continue
            out.append(src[i])
            i += 1
        return ''.join(out), any_resolved

    def _eval_token(tok: ParsedFrontierToken, depth: int) -> tuple[str, bool]:
        # Resolve parameter values first (fail-closed inside params if drop_unresolved).
        resolved_params: dict[str, str] = {}
        for k, raw_v in tok.params_raw:
            rv, _ = _resolve_span(raw_v, depth + 1)
            resolved_params[k] = rv

        # Double-wrapped ``$$Inner:...;:#outerParams;``: ONLY unwrap if inner actually resolved!
        if tok.inner_expr is not None:
            inner_tok = parse_frontier_token_at(tok.inner_expr, 0)
            if inner_tok is None:
                return '', False
            inner_val, inner_ok = _eval_token(inner_tok, depth + 1)
            if not inner_ok:
                return '', False
            if resolved_params:
                inner_val = substitute_frontier_params(inner_val, resolved_params)
                if '$' in inner_val:
                    inner_val, _ = _resolve_span(inner_val, depth + 1)
            return inner_val, True

        # Unclosed truncated token can never be trusted as a valid key lookup.
        if not tok.closed:
            return '', False

        # Bare parameter placeholder ``$#name;`` outside a resolved template
        if tok.key.startswith('#'):
            return '', False

        tmpl = lookup_key(tok.key)
        if tmpl is None:
            builtin = format_builtin_frontier_token(tok.key, resolved_params)
            if builtin is not None:
                return builtin, True
            return '', False

        val = substitute_frontier_params(tmpl, resolved_params) if resolved_params else tmpl
        if '$' in val:
            val, _ = _resolve_span(val, depth + 1)
        return val, True

    result, _ = _resolve_span(text, 0)
    return result


def strip_unresolved_frontier_tokens(text: str) -> tuple[str, bool]:
    """Strip all unresolved Frontier token spans (nested, space-bearing, or truncated) from ``text``.

    Returns ``(cleaned_text, had_removed_token)``. Preserves normal currency like ``$500 CR``.
    """
    if not text:
        return '', False
    had_token = False
    cur = text
    if '$' in cur:
        out: list[str] = []
        i = 0
        n = len(cur)
        while i < n:
            if cur[i] == '$' and is_frontier_token_start(cur, i):
                tok = parse_frontier_token_at(cur, i)
                if tok is not None:
                    had_token = True
                    i = tok.end
                    continue
            out.append(cur[i])
            i += 1
        cur = ''.join(out)

    cur, bare_cnt = _BARE_INTERNAL_TOKEN_RE.subn('', cur)
    if bare_cnt:
        had_token = True

    if '&' in cur:
        cur = _DATASTORE_LITERAL_AMP_RE.sub(r'\2', cur)

    return cur, had_token


def clean_frontier_text(text: str) -> str:
    """Strip Frontier UI control bytes, unresolved/leaked tokens, and orphan punctuation."""
    if not isinstance(text, str) or not text:
        return ''
    cleaned = ''.join(ch for ch in text if ord(ch) >= 32 or ch in ('\t', '\n'))
    cleaned, had_token = strip_unresolved_frontier_tokens(cleaned)
    cleaned = ' '.join(cleaned.split())
    if had_token:
        # Clean up empty parentheticals like "( )" left when a token inside parens was removed
        cleaned = re.sub(r'\(\s*\)', '', cleaned)
        cleaned = _ORPHAN_COMMA_RE.sub(', ', cleaned)
        cleaned = cleaned.strip(' ,;:/')
        cleaned = ' '.join(cleaned.split())
    return cleaned
