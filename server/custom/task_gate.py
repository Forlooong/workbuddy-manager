"""Coordinate billing work with the matching Go process. No account secrets cross this API."""
import asyncio
from contextvars import ContextVar
from datetime import timezone
from email.utils import parsedate_to_datetime
from functools import wraps
from hashlib import sha256
import logging
import math
import re
import time

import anyio

from .. import config, db

REASON = 'fork:all-tasks-paused:v1'
_MAX_WAIT = 9223372036
_observation: ContextVar[dict | None] = ContextVar('task_observation', default=None)
_log = logging.getLogger(__name__)


def full_pause(account):
    return bool(account.get('manual_disabled') and account.get('manual_reason') == REASON)


def _marker(directory, uid):
    from ..services.accountrisk import scope_of
    return 'task_pause.' + sha256((scope_of(directory) + '\0' + str(uid)).encode()).hexdigest()


def paused(directory, uid):
    return bool(uid and db.get_setting(_marker(directory, uid), False))


def remember(directory, uid, value):
    key = _marker(directory, uid)
    if value:
        db.set_setting(key, True)
    else:
        db.execute('DELETE FROM settings WHERE key=?', (key,))


async def ensure_mutable(group, uid):
    from fastapi import HTTPException
    from .. import upstreamsvc
    from ..services import wb2api
    if not uid:
        return
    blocked = paused(group.get('auth_dir'), uid)
    if not blocked and not upstreamsvc.uses_local_group_pool(group):
        key = upstreamsvc.forward_api_key(group)
        if key:
            status = await wb2api.get_status(base_url=group['base_url'], api_key=key)
            blocked = any(full_pause(a) and str(a.get('uid')) == uid
                          for a in status.get('accounts') or [])
    if blocked:
        raise HTTPException(409, '请先解除完全暂停')


def limited(resp):
    if getattr(resp, 'status_code', None) != 429:
        return ''
    raw = str((getattr(resp, 'headers', None) or {}).get('retry-after', '')).strip()
    seconds = 300
    try:
        if re.fullmatch('[0-9]+', raw):
            seconds = int(raw) if len(raw) <= 12 else _MAX_WAIT
        elif raw:
            stamp = parsedate_to_datetime(raw)
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            seconds = math.ceil(stamp.timestamp() - time.time())
    except (ValueError, TypeError, OverflowError, OSError):
        pass
    try:
        body = resp.json()
        extra = body.get('retry_after') or (body.get('retry_policy') or {}).get('retry_after')
        if isinstance(extra, (int, float, str)) and re.fullmatch('[0-9]{1,12}', str(extra)):
            seconds = max(seconds, int(extra))
    except (ValueError, TypeError, AttributeError, OverflowError):
        pass
    wait = min(_MAX_WAIT, max(300, seconds))
    observed = _observation.get()
    if observed is not None:
        observed['wait'] = wait
    return f'HTTP 429，已暂停相关后台请求，请在 {wait} 秒后重试'


class Unavailable(Exception):
    pass


class Conflict(Unavailable):
    pass


async def exchange(group, payload):
    from .. import upstreamsvc
    from ..services import wb2api
    if not group or upstreamsvc.uses_local_group_pool(group):
        return None
    key = upstreamsvc.forward_api_key(group)
    if not key:
        return None
    if payload['op'] in ('balance', 'checkin'):
        # A legacy upstream can answer /status yet have no coordinator.
        # Never POST account IDs to unverified admin routes.
        status = await wb2api.get_status(base_url=group['base_url'], api_key=key)
        if not status.get('connected'):
            raise Unavailable
        runtime = status.get('fork_runtime') or {}
        if not runtime.get('coordination'):
            return None
    try:
        async with config.http_client(4, connect=2) as client:
            resp = await client.post(group['base_url'].rstrip('/') + '/admin/task-coordination',
                                     headers=wb2api._auth_headers(key), json=payload)
        if resp.status_code == 409:
            raise Conflict
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict):
                return data
    except Conflict:
        raise
    except Exception:
        pass
    raise Unavailable


def _blocked(op, msg, code=-2):
    return (code, msg) if op == 'checkin' else (False, None, msg, [])


async def _finish(group, payload):
    try:
        with anyio.move_on_after(5, shield=True):
            if (await exchange(group, payload) or {}).get('ok') is True:
                return
    except (Unavailable, asyncio.CancelledError):
        pass
    # Never replay the user's request or log the UID, lease or response.
    _log.warning('Task completion could not be confirmed by the coordinator')


def coordinated(op):
    def wrap(fn):
        @wraps(fn)
        async def call(*args, **kwargs):
            auth = args[0] if args else kwargs.get('auth', kwargs.get('access_token'))
            directory = isinstance(auth, dict) and (auth.get('_risk_auth_dir') or auth.get('_task_dir'))
            uid = str(auth.get('uid') or '').strip() if directory else ''
            if not uid:
                return await fn(*args, **kwargs)
            from ..services import accountrisk
            if paused(directory, uid):
                return _blocked(op, '账号已完全暂停')
            group = accountrisk._group(directory)
            try:
                permit = await exchange(group, {'op': op, 'uid': uid})
            except Unavailable:
                return _blocked(op, '暂时无法确认后台任务状态，请稍后重试')
            if permit is None:
                return await fn(*args, **kwargs)
            if permit.get('paused'):
                return _blocked(op, '账号已完全暂停')
            if op == 'checkin' and permit.get('done'):
                return 10001, '今日已签到'
            wait = permit.get('wait')
            if type(wait) is int and wait > 0:
                return _blocked(op, f'后台操作正在执行或冷却，请在 {wait} 秒后重试', 429)
            lease = permit.get('lease')
            if not isinstance(lease, str) or not re.fullmatch('[1-9][0-9]{0,19}', lease):
                return _blocked(op, '后台任务状态异常，请稍后重试')
            observed = {'wait': 0}
            token = _observation.set(observed)
            ok = False
            try:
                if paused(directory, uid):
                    return _blocked(op, '账号已完全暂停')
                value = await fn(*args, **kwargs)
                ok = value[0] in (0, 10001) if op == 'checkin' else bool(value[0])
                return value
            finally:
                _observation.reset(token)
                wait = observed['wait']
                await _finish(group, {'op': 'finish', 'uid': uid, 'lease': lease,
                                      'result': 'limited' if wait else 'success' if ok else 'failed',
                                      'wait': wait})
        return call
    return wrap
