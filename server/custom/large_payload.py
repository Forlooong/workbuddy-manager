"""Limit duplicate buffers for large JSON requests without changing native transport."""
import json

THRESHOLD = 1024 * 1024


def decode(data: bytearray, state):
    if len(data) < THRESHOLD:
        return json.loads(data)
    from pydantic_core import from_json
    body = from_json(data, cache_strings=False, allow_inf_nan=False)
    state.wb_large_json = True
    return body


def request_body(payload: dict, state, *, native: bool) -> dict:
    # Native clients consume a Python object. Only HTTPX accepts encoded bytes.
    if not native and getattr(state, 'wb_large_json', False):
        from pydantic_core import to_json
        return {'content': to_json(payload)}
    return {'json': payload}
