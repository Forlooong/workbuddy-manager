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


@router.get('/v1/pool-balance')
async def pool_balance(request: Request):
    global _cached, _cached_at
    error = gateway.authorize_read(request)
    if error is not None:
        return error
    async with _lock:
        if _cached is not None and time.monotonic() - _cached_at < 300:
            return JSONResponse(_cached)
        try:
            result = await asyncio.wait_for(
                balances.collect(upstreamsvc.list_upstreams(), accounts.query_account_credits),
                timeout=50,
            )
        except Exception:
            return JSONResponse(
                {'error': {'message': '号池余额查询暂不可用，请稍后重试'}},
                status_code=503,
            )
        _cached, _cached_at = result, time.monotonic()
        return JSONResponse(result)
