"""Admin-only, read-only telemetry. Keep a single daily summary, never rewrite spend."""
import asyncio
import logging
import math
import re
import time
from collections import Counter
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends

from .. import db, security, upstreamsvc
from ..services import wb2api
from .daily_credit import DAILY_TIMEZONE

router = APIRouter()
_AUDIT = 'daily_credit_check_v1'
_INTERVAL = 86400 * 7
_SAMPLE = 20000
_log = logging.getLogger(__name__)
_task = None


def reconcile(day: date):
    start = datetime.combine(day, datetime.min.time(), tzinfo=DAILY_TIMEZONE)
    end = start + timedelta(days=1)
    # Compare only keys that still exist. A deleted key's spend may be purged
    # independently. NULL charges, pending video work and cleared logs are gaps.
    rows = db.query("""
        WITH totals AS (
          SELECT key_id, count(*) AS records, sum(CASE WHEN credit>=0 THEN credit ELSE 0 END) amount,
                 sum(CASE WHEN status BETWEEN 200 AND 299 AND coalesce(model,'')<>''
                       AND (credit IS NULL OR credit<0 OR settled=0) THEN 1 ELSE 0 END) missing
          FROM request_logs WHERE ts>=? AND ts<? GROUP BY key_id
        )
        SELECT k.id, d.used_credit, t.records, t.amount, t.missing FROM api_keys k
        LEFT JOIN api_key_daily_credit d ON k.id=d.key_id AND d.day=?
        LEFT JOIN totals t ON k.id=t.key_id
    """, (int(start.timestamp()), int(end.timestamp()), day.isoformat()))
    mismatches = incomplete = missing = checked = 0
    for row in rows:
        used, amount = row['used_credit'] or 0, row['amount'] or 0
        if not row['records'] and not used:
            continue
        checked += 1
        missing += row['missing'] or 0
        same = math.isclose(used, amount, rel_tol=1e-10, abs_tol=1e-6)
        if row['missing'] or (not same and used > amount):
            incomplete += 1
        if not same:
            mismatches += 1
    return dict(day=day.isoformat(), checked=checked, missing=missing, incomplete=incomplete,
                mismatches=mismatches, at=int(time.time()))


def daily_check():
    now = datetime.now(DAILY_TIMEZONE)
    yesterday = now.date() - timedelta(days=1)
    last = db.get_setting(_AUDIT) or {}
    if last.get('day') != yesterday.isoformat() and (now.hour or now.minute >= 5):
        result = reconcile(yesterday)
        db.set_setting(_AUDIT, result)
        if result['incomplete'] or result['mismatches']:
            _log.warning('Daily credit review: %s', result)
    db.execute('DELETE FROM credit_inflight WHERE expires<=?', (int(time.time()),))


async def _run():
    while True:
        try:
            await asyncio.to_thread(daily_check)
        except Exception:
            _log.warning('Daily credit review unavailable')
        now = datetime.now(DAILY_TIMEZONE)
        tomorrow = now.replace(hour=0, minute=5, second=0, microsecond=0)
        if now >= tomorrow:
            tomorrow += timedelta(days=1)
        await asyncio.sleep(min(3600, max(1, (tomorrow - now).total_seconds())))


def start():
    global _task
    if _task is None or _task.done():
        _task = asyncio.create_task(_run())


async def stop():
    global _task
    if _task:
        _task.cancel()
        await asyncio.gather(_task, return_exceptions=True)
        _task = None


def _p95(values):
    return sorted(values)[math.ceil(len(values) * .95) - 1] if values else None


def _bucket(rows):
    tokens = sum(r['prompt_tokens'] for r in rows)
    known = [r for r in rows if r['cache_hit_tokens'] is not None]
    covered = sum(r['prompt_tokens'] for r in known)
    hits = sum(r['cache_hit_tokens'] for r in known)
    ttft = [r['first_token_ms'] for r in rows if r['first_token_ms'] is not None]
    frames = [r['first_frame_ms'] for r in rows if r['first_frame_ms'] is not None]
    return dict(count=len(rows), prompt_tokens=tokens, first_token_p95=_p95(ttft),
                first_frame_p95=_p95(frames), measured=len(ttft),
                hit_rate=round(100 * hits / covered, 2) if covered else None)


def stats():
    rows = db.query("""SELECT prompt_tokens, first_token_ms, first_frame_ms, cache_hit_tokens,
                     credit
                     FROM request_logs WHERE ts>=? AND status BETWEEN 200 AND 299
                     AND protocol IN ('chat','responses','anthropic') AND coalesce(model,'')<>''
                     ORDER BY id DESC LIMIT ?""", (int(time.time()) - _INTERVAL, _SAMPLE + 1))
    capped = len(rows) > _SAMPLE
    rows = rows[:_SAMPLE]
    known = [r for r in rows if r['prompt_tokens'] is not None and r['prompt_tokens'] > 0]
    results = Counter()
    for row in db.query('''SELECT coalesce(stream_outcome, CASE WHEN error='client disconnected'
                                THEN 'cancelled' ELSE 'unknown' END) AS outcome, count(*) AS n
                         FROM request_logs WHERE ts>=? AND stream=1
                         AND protocol IN ('chat','responses','anthropic') AND coalesce(model,'')<>''
                         AND (stream_outcome IS NOT NULL OR status BETWEEN 200 AND 299)
                         GROUP BY outcome''', (int(time.time()) - _INTERVAL,)):
        results[row['outcome']] += row['n']
    return dict(long=_bucket([r for r in known if r['prompt_tokens'] >= 100000]),
                short=_bucket([r for r in known if r['prompt_tokens'] < 100000]),
                maximum=max((r['prompt_tokens'] for r in known), default=None),
                missing=db.query_one('''SELECT count(*) AS n FROM request_logs
                    WHERE ts>=? AND status BETWEEN 200 AND 299 AND credit IS NULL
                    AND protocol IN ('chat','responses','anthropic') AND coalesce(model,'')<>'' ''',
                    (int(time.time()) - _INTERVAL,))['n'],
                outcomes=dict(results), capped=capped, audit=db.get_setting(_AUDIT),
                holds=db.query_one('SELECT count(*) AS n FROM credit_inflight WHERE expires>?',
                                   (int(time.time()),))['n'])


def runtime(status):
    raw = status.get('fork_runtime') or {}
    if not isinstance(raw, dict) or not raw or not status.get('connected'):
        return None
    # Do not serialize the source response: it includes account identities.
    schedule = raw.get('schedule') or {}
    source = raw.get('source')
    result = {key: raw.get(key) for key in ('gateway401', 'tasks429', 'cooled', 'wait', 'active')
              if type(raw.get(key)) is int}
    pause = status.get('gateway401_pause_seconds')
    return dict(**result, coordination=raw.get('coordination') is True,
                source=source if isinstance(source, str) and re.fullmatch('[0-9a-f]{12}', source) else None,
                pause=pause if type(pause) is int else None,
                schedule={k: schedule[k] for k in ('activity', 'checkin', 'keepalive', 'travel')
                          if isinstance(schedule, dict) and type(schedule.get(k)) is bool})


@router.get('/api/logs/runtime')
async def report(user: dict = Depends(security.require_admin)):
    group = upstreamsvc.default_upstream()
    status = await wb2api.get_status(base_url=group['base_url'], api_key=upstreamsvc.forward_api_key(group))
    return dict(go=runtime(status), **await asyncio.to_thread(stats))
