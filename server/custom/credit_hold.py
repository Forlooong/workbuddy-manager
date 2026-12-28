"""A short-lived admission estimate, kept separate from all spend counters."""
import logging
import time
from uuid import uuid4

from fastapi import Request

from .. import db
from .daily_credit import daily_credit_period

_HOLD = '_daily_credit_hold'
_log = logging.getLogger(__name__)


def reserve(request, key):
    from ..keysvc import Rejection
    if not key or not key.get('daily_quota_credit') or request.scope.get(_HOLD):
        return None
    ident = key['id']
    with db._lock:
        conn = db.connect()
        with conn:
            # Serialize the live ledger read, pending total and insert across workers.
            conn.execute('BEGIN IMMEDIATE')
            now = int(time.time())
            day, reset = daily_credit_period(now)
            conn.execute('DELETE FROM credit_inflight WHERE expires<=?', (now,))
            row = conn.execute('SELECT daily_quota_credit FROM api_keys WHERE id=?', (ident,)).fetchone()
            if row is None:
                return Rejection('密钥已变更', 403, 'permission_error', 'forbidden')
            limit = row[0]
            if not limit:
                return None
            used = conn.execute('SELECT used_credit FROM api_key_daily_credit WHERE key_id=? AND day=?',
                                (ident, day)).fetchone()
            left = limit - (used[0] if used else 0)
            if left <= 0:
                reason = Rejection('密钥今日积分额度已用尽，北京时间次日 00:00 恢复',
                                   429, 'insufficient_quota', 'daily_credit_quota_exhausted')
                reason.retry_after = max(1, reset - now)
                return reason
            # Active requests crossing midnight are charged when they finish.
            pending = conn.execute('SELECT coalesce(sum(amount),0) FROM credit_inflight WHERE key_id=?',
                                   (ident,)).fetchone()[0]
            recent = conn.execute('SELECT max(credit) FROM (SELECT credit FROM request_logs '
                                  'WHERE key_id=? AND credit>0 ORDER BY id DESC LIMIT 32)', (ident,)).fetchone()[0]
            estimate = max(1., recent or 0.)
            if pending and pending + estimate > left:
                reason = Rejection('剩余积分已为进行中的请求预留，请稍后重试', 429,
                                   'rate_limit_error', 'daily_credit_inflight')
                reason.retry_after = 3
                return reason
            token = uuid4().hex
            conn.execute('INSERT INTO credit_inflight(id,key_id,amount,expires) VALUES(?,?,?,?)',
                         (token, ident, min(estimate, left), now + 7200))
        request.scope[_HOLD] = key[_HOLD] = token
    return None


def settle(conn, key):
    token = key.get(_HOLD)
    if token:
        conn.execute('DELETE FROM credit_inflight WHERE key_id=? AND id=?', (key['id'], token))


def release(scope):
    token = scope.pop(_HOLD, None)
    if token:
        try:
            db.execute('DELETE FROM credit_inflight WHERE id=?', (token,))
        except Exception:
            _log.error('Credit reservation release failed, expiry remains active')


async def lifetime(request: Request):
    """Runs even if a response failed to initialize, start, iterate or close."""
    try:
        yield
    finally:
        release(request.scope)
