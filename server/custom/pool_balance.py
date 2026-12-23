"""Deduplicate accounts across groups and reject incomplete snapshots."""
import math


async def collect(groups, query) -> dict:
    balances = {}
    for group in groups:
        # A remote group without account credentials cannot provide a reliable
        # account-pool total. Fail rather than silently return a partial sum.
        if not group.get('auth_dir'):
            raise ValueError('unmanaged pool')
        result = await query(group['id'], force=False)
        if result['succeeded'] != result['total']:
            raise ValueError('incomplete balances')
        for uid, raw in result['credits'].items():
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                raise ValueError('invalid balance')
            value = float(raw)
            if not math.isfinite(value) or value < 0:
                raise ValueError('invalid balance')
            # The same Tencent account registered in two groups counts once.
            balances[str(uid)] = value
    return {'remaining': math.fsum(balances.values()), 'unit': '积分'}
