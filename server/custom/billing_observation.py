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


def observe(response):
    """Read only known response categories. Classification never trusts an error page."""
    event = _current.get()
    if event is None:
        return
    status = response.status_code
    if type(status) is not int or not 100 <= status <= 599:
        return
    event.clear()
    event['http'] = status
    if status == 429:
        event['kind'] = 'limited'
        return
    if status == 407 or status >= 500 or status in (408, 425):
        event['kind'] = 'temporary'
        return
    try:
        body = response.json()
    except Exception:
        body = None
    obj = body if isinstance(body, dict) else {}
    raw = obj.get('code')
    code = str(raw).strip() if type(raw) in (int, str) else ''
    if code in _CODES:
        event['code'] = code
    if not 200 <= status < 300 and status not in (400, 401, 403):
        event['kind'] = 'denied'
        return
    error = obj.get('error')
    if error == 'invalid_grant':
        event.update(code='invalid_grant', kind='session')
    elif code == '12153' or code == 'invalid_grant':
        event['kind'] = 'session'
    elif code == '429':
        event['kind'] = 'limited'
    elif code == '11140':
        # This code also represents model throttling. Require specific ban semantics.
        message = ' '.join(v[:1024] for k in ('msg', 'message', 'error_description')
                           if isinstance(v := obj.get(k), str))
        event['kind'] = 'restricted' if re.search(
            r'\brequest illegal\b|\baccount banned\b|账号存在异常行为|已被限制使用', message, re.I
        ) else 'limited'
    elif status == 401 or code == '401':
        challenge = str((getattr(response, 'headers', None) or {}).get('www-authenticate', ''))
        if error == 'access_token_revoked' or re.search(r'\baccess_token_revoked\b', challenge, re.I):
            event.update(code='revoked', kind='session')
        else:
            event['kind'] = 'gateway'
    elif status == 403 or code == '403':
        event['kind'] = 'denied'


def failure(event, message, *, renewal=False):
    if event.get('kind') in _KINDS:
        return event['kind']
    if not event.get('http'):
        # Compatibility with built-in adapters that return only the normalized message.
        if not renewal:
            m = re.fullmatch(r'(?:企业额度)?查询失败 code=(401|12153)', message or '')
            if m:
                event['code'] = m[1]
                return 'gateway' if m[1] == '401' else 'session'
        if (message or '').startswith(('查询异常', '企业额度查询异常', '刷新异常')):
            return 'network'
    return 'invalid'


def _key(uid):
    return hashlib.sha256(str(uid).encode()).hexdigest()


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


def recent(uid, data=None):
    try:
        rows = (history() if data is None else data).get(_key(uid), [])
        now = int(time.time())
        return [v for x in rows[-_DEPTH:] if (v := _clean(x, now))]
    except Exception:
        return []


def remember(uid, source, category, observation=None, *, was_held=False):
    """At most four observations per opaque UID, bounded globally and on reads."""
    if not uid or category not in _KINDS:
        return
    now = int(time.time())
    try:
        entry = _clean(dict(observation or {}, at=now, kind=category,
                            source=source if source in _SOURCES else 'balance'), now)
        if not entry:
            return
        key = _key(uid)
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
        accountcache.clear()
    except Exception:
        logger.warning('Billing diagnostic not saved')


def forget(uid):
    with db._lock:
        rows = history()
        if rows.pop(_key(uid), None) is not None:
            db.set_setting(_KEY, rows)
