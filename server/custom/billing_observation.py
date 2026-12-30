"""Small allowlisted billing/renewal observations. Never store response text or headers."""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import logging
import re
import time

from .. import db

_KEY = 'billing_diagnostics_v1'
_LIMIT = 512
_DEPTH = 4
_TTL = 7 * 86400
_SOURCES = {'dashboard', 'panel', 'batch', 'verify', 'pool', 'balance', 'checkin',
            'queue', 'init', 'renew', 'batch_renew', 'scheduled', 'group'}
_KINDS = {'gateway', 'restricted', 'session', 'expired', 'limited', 'temporary',
          'network', 'denied', 'invalid', 'recovered'}
_CODES = {'401', '403', '407', '429', '11140', '12153', 'invalid_grant', 'revoked'}
_current = contextvars.ContextVar('billing_observation', default=None)
logger = logging.getLogger(__name__)


@contextlib.contextmanager
def capture():
    event = {}
    token = _current.set(event)
    try:
        yield event
    finally:
        _current.reset(token)


def observe(response, signal='', *, limited=False):
    """Record upstream-normalized evidence. Only allowlisted fields leave this call."""
    event = _current.get()
    if event is None:
        return
    status = getattr(response, 'status_code', None)
    if type(status) is not int or not 100 <= status < 600:
        return
    event.clear()
    event['http'] = status
    if status == 429 or limited:
        event['kind'] = 'limited'
        return
    if status == 407 or status >= 500 or status in (408, 425):
        event['kind'] = 'temporary'
        return
    try:
        body = response.json()
    except (ValueError, AttributeError, TypeError, RecursionError):
        body = None
    if isinstance(body, dict):
        code = str(body.get('code', '')).strip()
        if code in _CODES:
            event['code'] = code
        if body.get('error') == 'invalid_grant' and status in (200, 400, 401):
            event['code'] = 'invalid_grant'
    # 查分已校验业务码和 Bearer 挑战。续期单独使用 category，保留其临时保护。
    kind = 'session' if signal == 'auth_rejected' else category(signal)
    if kind:
        event['kind'] = kind


def category(signal):
    return {'account_restricted': 'restricted', 'auth_gateway_unavailable': 'gateway',
            'auth_rejected': 'gateway', 'token_expired': 'expired',
            'token_revoked': 'session', 'session_dead': 'session'}.get(signal)


def failure(event, message):
    if event.get('kind'):
        return event['kind']
    if event.get('http') == 403:
        return 'denied'
    if not event.get('http') and str(message).startswith(('查询异常', '企业额度查询异常', '刷新异常')):
        return 'network'
    return 'invalid'


def _key(uid, directory=None):
    from ..services.credits import session_scope
    return hashlib.sha256((session_scope(directory) + ':' + str(uid)).encode()).hexdigest()


def _clean(raw, now):
    if (not isinstance(raw, dict) or not isinstance(raw.get('kind'), str)
            or not isinstance(raw.get('source'), str) or raw['kind'] not in _KINDS
            or raw['source'] not in _SOURCES):
        return None
    ts = raw.get('at')
    if type(ts) is not int or not 0 <= now - ts <= _TTL:
        return None
    event = dict(kind=raw['kind'], source=raw['source'], at=ts)
    if type(raw.get('http')) is int and 100 <= raw['http'] <= 599:
        event['http'] = raw['http']
    if isinstance(raw.get('code'), str) and raw['code'] in _CODES:
        event['code'] = raw['code']
    return event


def history():
    try:
        raw = db.get_setting(_KEY)
    except Exception:
        return {}
    return raw if isinstance(raw, dict) else {}


def recent(uid, data=None, directory=None):
    try:
        rows = (history() if data is None else data).get(_key(uid, directory), [])
        now = int(time.time())
        return [v for x in rows[-_DEPTH:] if (v := _clean(x, now))]
    except Exception:
        return []


def remember(uid, source, category, observation=None, *, was_held=False, directory=None):
    """At most four observations per opaque UID, bounded globally and on reads."""
    if not uid or category not in _KINDS:
        return
    now = int(time.time())
    try:
        entry = _clean(dict(observation or {}, at=now, kind=category,
                            source=source if source in _SOURCES else 'balance'), now)
        if not entry:
            return
        key = _key(uid, directory)
        with db._lock:
            data = history()
            records = {}
            for k, values in data.items():
                if not re.fullmatch('[0-9a-f]{64}', k) or not isinstance(values, list):
                    continue
                keep = [r for x in values[-_DEPTH:] if (r := _clean(x, now))]
                if keep:
                    records[k] = keep
            previous = records.pop(key, [])
            if category == 'recovered' and not was_held and (not previous or previous[-1]['kind'] == 'recovered'):
                return
            records[key] = (previous + [entry])[-_DEPTH:]
            db.set_setting(_KEY, dict(list(records.items())[-_LIMIT:]))
        from ..services import accountcache
        accountcache.invalidate_billing()
    except Exception:
        logger.warning('Billing diagnostic not saved')


def forget(uid, directory=None):
    with db._lock:
        rows = history()
        if rows.pop(_key(uid, directory), None) is not None:
            db.set_setting(_KEY, rows)
