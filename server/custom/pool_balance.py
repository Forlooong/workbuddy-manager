"""Optional partial totals for clients that explicitly render incomplete data."""
import asyncio
import math


def _valid(value):
    return type(value) in (int, float) and 0 <= value < math.inf


async def collect(groups, query, *, partial=False) -> dict:
    balances = {}
    seen = set()
    unavailable = 0
    deadline = asyncio.get_running_loop().time() + 46
    for pos, group in enumerate(groups):
        try:
            if not group.get('auth_dir'):
                raise ValueError('unmanaged pool')
            if partial:
                remaining = max(0, deadline - asyncio.get_running_loop().time())
                budget = remaining / (len(groups) - pos)
                result = await asyncio.wait_for(
                    query(group['id'], force=False, source='partial_pool',
                          budget=max(0.0, budget - 0.3)), budget)
            else:
                result = await query(group['id'], force=False)
                if result['succeeded'] != result['total']:
                    raise ValueError('incomplete balances')
            values = result['credits']
            if len(values) != result['total'] or not isinstance(values, dict):
                raise ValueError('unmatched account count')
            for uid, raw in values.items():
                ident = str(uid or '').strip()
                if not ident:
                    raise ValueError('missing account')
                seen.add(ident)
                if not _valid(raw) or not math.isfinite(float(raw)):
                    if partial:
                        continue
                    raise ValueError('invalid balance')
                # A UID present in two folders contributes at most once.
                balances.setdefault(ident, float(raw))
        except Exception:
            if not partial:
                raise
            unavailable += 1

    if partial and not balances:
        raise ValueError('no confirmed balance')
    result = {'remaining': math.fsum(balances.values()), 'unit': '积分'}
    if partial:
        result.update(partial=bool(unavailable or len(balances) < len(seen)),
                      covered=len(balances), total=len(seen), incomplete_groups=unavailable)
    return result
