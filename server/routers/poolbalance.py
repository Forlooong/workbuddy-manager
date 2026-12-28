"""Local extension: authenticated aggregate pool credits, no account details."""
import asyncio
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .. import upstreamsvc
from ..custom import pool_balance as balances
from . import accounts, gateway

router = APIRouter()
_lock = asyncio.Lock()
_cached = None
_cached_at = 0.0
_partial = None
_partial_at = 0.0
_generation = 0


def invalidate():
    global _cached, _cached_at, _partial, _partial_at, _generation
    _generation += 1
    _partial = None
    _partial_at = 0.0
    _cached = None
    _cached_at = 0.0


@router.get('/v1/pool-balance')
async def pool_balance(request: Request, partial: bool = False):
    global _cached, _cached_at, _partial, _partial_at
    error = gateway.authorize_read(request)
    if error is not None:
        return error
    async with _lock:
        cached, stamp = (_partial, _partial_at) if partial else (_cached, _cached_at)
        if cached is not None and time.monotonic() - stamp < 300:
            return JSONResponse(cached)
        generation = _generation
        try:
            result = await asyncio.wait_for(
                balances.collect(upstreamsvc.list_upstreams(), accounts.query_account_credits,
                                 partial=partial),
                timeout=50,
            )
        except Exception:
            return JSONResponse(
                {'error': {'message': '号池余额查询暂不可用，请稍后重试'}},
                status_code=503,
            )
        if generation == _generation:
            if partial:
                _partial, _partial_at = result, time.monotonic()
            else:
                _cached, _cached_at = result, time.monotonic()
        return JSONResponse(result)
