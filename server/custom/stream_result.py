"""Read-only observations of the existing parser. No buffering or frame rewriting."""
import asyncio
import logging

import anyio
import httpx
from fastapi.responses import StreamingResponse

_log = logging.getLogger(__name__)


class Observation:
    def __init__(self):
        self.started = self.done = self.output = False
        self.failure = None

    def frame(self, obj):
        err = obj.get('error')
        if err or obj.get('type') == 'error':
            code = err.get('code') if isinstance(err, dict) else None
            self.failure = ('interrupted' if code == 'upstream_truncated' else
                            'timeout' if code in ('timeout', 'upstream_timeout') else 'stream_error')
        choices = obj.get('choices')
        if not isinstance(choices, list):
            return
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            finish = choice.get('finish_reason')
            if finish:
                self.done = True
                if finish in ('length', 'content_filter'):
                    self.failure = self.failure or 'truncated'
                if finish == 'error':
                    self.failure = 'stream_error'
            delta = choice.get('delta') or choice.get('message')
            if isinstance(delta, dict) and any(v for k, v in delta.items() if k != 'role'):
                self.output = True

    def result(self, error_text, credit):
        if self.failure:
            return self.failure
        if error_text == 'client disconnected':
            return 'cancelled'
        if error_text:
            return 'timeout' if error_text.startswith('upstream idle for ') else 'stream_error'
        if not self.output:
            return 'empty'
        if not self.done:
            return 'interrupted'
        if credit is None:
            return 'missing_usage'
        return 'complete'


def exception_result(exc):
    return 'timeout' if isinstance(exc, (TimeoutError, httpx.TimeoutException)) else 'interrupted'


def tokens(value):
    try:
        amount = int(value)
        return amount if 0 <= amount < 2**63 else 0
    except (TypeError, ValueError, OverflowError):
        return 0


async def close(*resources):
    for resource in resources:
        try:
            with anyio.move_on_after(5, shield=True):
                await resource.aclose()
        except (Exception, asyncio.CancelledError):
            _log.warning('Stream resource close failed')


class ObservedResponse(StreamingResponse):
    """Close the iterator even when the ASGI send failed before the first chunk."""
    def __init__(self, iterator, observation, response, client, on_unstarted, **kwargs):
        super().__init__(iterator, **kwargs)
        self.observation = observation
        self.resources = (response, client)
        self.on_unstarted = on_unstarted

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                if self.observation.started:
                    await self.body_iterator.aclose()
                else:
                    await close(*self.resources)
                    self.on_unstarted()
