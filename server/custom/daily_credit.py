"""Beijing calendar and credit policy, independent of protocol and token quotas."""
import math
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import credit_ledger

DAILY_TIMEZONE = ZoneInfo('Asia/Shanghai')


def daily_credit_period(ts: float | None = None) -> tuple[str, int]:
    now = datetime.fromtimestamp(time.time() if ts is None else ts, DAILY_TIMEZONE)
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return now.date().isoformat(), int(tomorrow.timestamp())


def daily_credit_used(key_id: int, day: str | None = None) -> float:
    return credit_ledger.used(key_id, day or daily_credit_period()[0])


def normalize(value: object) -> float:
    amount = float(value or 0)
    if not math.isfinite(amount) or amount < 0:
        raise ValueError('每日积分上限必须为非负有限数值')
    return amount


def fields(row) -> dict:
    day, reset_at = daily_credit_period()
    return {
        'daily_quota_credit': row['daily_quota_credit'],
        'daily_used_credit': daily_credit_used(row['id'], day),
        'daily_reset_at': reset_at,
    }


def allowance(key: dict) -> dict:
    used = key['daily_used_credit']
    limit = key['daily_quota_credit'] or None
    return {
        'used': used, 'limit': limit,
        'remaining': max(0, limit - used) if limit else None,
        'reset_at': key['daily_reset_at'], 'timezone': DAILY_TIMEZONE.key,
    }


def check(key: dict, rejection):
    """Read the live balance even if the caller holds a stale key snapshot."""
    daily_limit = key.get('daily_quota_credit') or 0
    if daily_limit:
        day, reset_at = daily_credit_period()
        used = daily_credit_used(key['id'], day)
        if used >= daily_limit:
            reason = rejection(
                f'密钥今日积分额度已用尽（已用 {used:g} / 上限 {daily_limit:g}），'
                '北京时间次日 00:00 恢复',
                429, 'insufficient_quota', 'daily_credit_quota_exhausted')
            reason.retry_after = max(1, reset_at - int(time.time()))
            return reason
    return None
