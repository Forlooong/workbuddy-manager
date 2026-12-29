"""Small, opt-in view of the authenticated model list. No panel session or account data."""
from __future__ import annotations

import asyncio
import re

from .. import db, keysvc
from ..services import modelcatalog, modelmap, modelpromotions, tencent
from . import shared_pool


def requested(request) -> bool:
    return bool(getattr(request, 'scope', {}).get('query_string') and
                request.query_params.get('view') == 'video_capabilities')


def supported(upstream: dict) -> bool:
    # An independent upstream must never inherit the default account's catalog.
    return bool(upstream.get('is_default') or shared_pool.member(upstream))


def _capability(raw: object) -> dict | None:
    """Project only typed generation parameters. Ignore unrelated upstream fields."""
    if not isinstance(raw, dict) or raw.get('complete') is not True:
        return None
    out = {}
    for name, pattern in (('resolutions', r'[1-9][0-9]{1,4}[pP]|[1-9][0-9]?[Kk]'),
                          ('aspectRatios', r'adaptive|[1-9][0-9]{0,2}:[1-9][0-9]{0,2}')):
        values = raw.get(name)
        if not isinstance(values, list) or not 1 <= len(values) <= 32 or not all(
                isinstance(x, str) and re.fullmatch(pattern, x) for x in values):
            return None
        out[name] = list(dict.fromkeys(values))
    for name, options in (('defaultResolution', 'resolutions'), ('defaultAspectRatio', 'aspectRatios')):
        if raw.get(name) not in out[options]:
            return None
        out[name] = raw[name]
    if raw.get('audioMode') not in ('switchable', 'always-on', 'unsupported'):
        return None
    out['audioMode'] = raw['audioMode']
    for name in ('allowMixedReferenceMaterials', 'defaultEnableAudio', 'supportsFirstFrame',
                 'supportsFirstLastFrame', 'lastFrameRequiresFirstFrame',
                 'framesExclusiveWithReferenceMaterials', 'referenceAudioRequiresVisualMaterial'):
        if type(raw.get(name)) is not bool:
            return None
        out[name] = raw[name]
    for name in ('maxReferenceVideos', 'maxReferenceImages', 'maxReferenceAudios', 'maxReferenceMaterials'):
        if type(raw.get(name)) is not int or not 0 <= raw[name] <= 128:
            return None
        out[name] = raw[name]
    for name in ('minSeconds', 'maxSeconds', 'defaultSeconds', 'maxPromptLength'):
        if name not in raw and name in ('minSeconds', 'maxSeconds'):
            continue
        limit = 65536 if name == 'maxPromptLength' else 600
        if type(raw.get(name)) is not int or not 1 <= raw[name] <= limit:
            return None
        out[name] = raw[name]
    lo, hi = out.get('minSeconds', 1), out.get('maxSeconds', 600)
    if not lo <= out['defaultSeconds'] <= hi:
        return None
    if 'supportedSeconds' in raw:
        values = raw['supportedSeconds']
        if not isinstance(values, list) or not 1 <= len(values) <= 600 or not all(
                type(n) is int and lo <= n <= hi for n in values):
            return None
        out['supportedSeconds'] = sorted(set(values))
    out['complete'] = tencent._video_capability_complete(out)
    return out if out['complete'] else None


async def project(scoped: dict, key: dict) -> dict:
    """Combine only visible, routable models with the matching cached official catalog."""
    realm = keysvc._norm_realm(key.get('realm')) or 'cn'
    mapping = db.get_setting('model_map', {}) or {}
    targets = {}
    for item in scoped['data']:
        if not isinstance(item, dict) or modelcatalog._generation_kind(item) != 'video':
            continue
        name = item.get('id')
        if not modelpromotions.alias_target(name) or not keysvc.model_allowed(key, name):
            continue
        target = modelcatalog.catalog_key(modelmap.target_for(mapping, name))
        if target and target.startswith('global:') == (realm == 'global'):
            targets[name] = target
    result = dict(object='list', video_catalog=1, data=[], partial=False, cached=False, cache_age=0)
    if not targets:
        return result

    # Use the panel's existing single flight, 5-minute cache and Retry-After protection.
    # Never refresh per account or honor a caller-supplied force flag.
    try:
        catalog = await asyncio.wait_for(modelcatalog.catalog(realm, force=False), timeout=8)
    except Exception:
        catalog = None
    models = catalog.get('models') if isinstance(catalog, dict) else None
    verified = bool(isinstance(models, list) and models and catalog.get('source') == 'tencent'
                    and not catalog.get('partial'))
    by_id = {}
    if verified:
        for model in models:
            mid = modelcatalog.catalog_key(model.get('id'), realm) if isinstance(model, dict) else ''
            if not mid or mid in by_id:
                verified = False
                break
            by_id[mid] = model
        if not any(not modelcatalog._generation_kind(m) for m in by_id.values()):
            verified = False

    if verified:
        age = catalog.get('cache_age')
        result['cached'] = catalog.get('cached') is True
        result['cache_age'] = min(age, 86400) if type(age) is int and age >= 0 else 0
    for name, target in targets.items():
        model = by_id.get(target) if verified else None
        if verified and (not model or modelcatalog._generation_kind(model) != 'video'):
            continue  # Removed or reclassified in a complete catalog.
        cap = _capability(model.get('video_capability')) if model else None
        result['partial'] |= cap is None
        result['data'].append({
            'id': name, 'video_generation': True, 'video_capability': cap,
            'is_default_video': bool(model and model.get('is_default_video') is True),
        })
    return result
