"""Opt in one managed directory to the default Go pool. No automatic discovery."""
import os
from pathlib import Path

from .. import config


def _paths() -> tuple[Path, ...]:
    raw = os.getenv('WB_SHARED_AUTH_DIR', '')
    gid = os.getenv('WB_SHARED_GROUP_ID', '')
    if not raw or not gid.isdecimal() or int(gid) < 1:
        return ()
    primary, extra = Path(config.AUTH_DIR).absolute(), Path(raw)
    if not extra.is_absolute() or extra == primary or extra.parent != primary.parent:
        return ()
    try:
        if all(p.is_dir() and p.resolve(strict=True) == p for p in (primary, extra)):
            return primary, extra
    except (ValueError, RuntimeError, OSError):
        pass
    return ()


def reserved(group: dict) -> bool:
    gid = os.getenv('WB_SHARED_GROUP_ID', '')
    return bool(os.getenv('WB_SHARED_AUTH_DIR') and gid.isdecimal()
                and int(gid) > 0 and str(int(gid)) == str(group.get('id')))


def member(group: dict) -> bool:
    from ..upstreamsvc import _same_base
    if not reserved(group):
        return False
    paths = _paths()
    return bool(paths and group.get('enabled') and not group.get('api_key')
                and not group.get('container') and group.get('auth_dir')
                and Path(group['auth_dir']) == paths[1]
                and _same_base(group.get('base_url'), config.WB2API_BASE))


def managed(group: dict) -> bool:
    return bool(_paths()) if group.get('is_default') else member(group)


def peers(directory, *, for_write=False) -> tuple[Path, ...]:
    paths = _paths()
    if for_write and not paths and directory:
        extra = os.getenv('WB_SHARED_AUTH_DIR')
        if (extra or os.getenv('WB_SHARED_GROUP_ID')) and (
                Path(directory).absolute() == Path(config.AUTH_DIR).absolute()
                or (extra and Path(directory).absolute() == Path(extra).absolute())):
            raise ValueError('共享账号目录不可用，无法确认是否重复')
    if not directory or not paths:
        return ()
    this = Path(directory).absolute()
    return tuple(p for p in paths if p != this) if this in paths else ()


def guard(current: dict, fields: dict) -> None:
    if reserved(current):
        if not member({**current, **fields}):
            raise ValueError('共享池分组只能修改名称和备注，解除共享后才能更改路由')
    elif fields.get('auth_dir') and _paths() and Path(fields['auth_dir']).resolve() in _paths():
        raise ValueError('账号目录已分配给共享池')


def legacy_owners():
    """Resolve UID-only records only inside the explicitly paired directories."""
    from ..services import wb2api
    from ..services.credits import session_scope
    owners = {}
    for path in _paths():
        for a in wb2api.list_auth_accounts(path):
            uid = str(a.get('uid') or '')
            owners[uid] = session_scope(path) if uid not in owners else None
    return owners


def sync_holds() -> None:
    """Publish only session alert hashes and their existing absolute deadlines."""
    import hashlib
    import json
    import tempfile
    from ..services import credits

    paths = _paths()
    if not paths:
        return
    target = paths[1] / '.shared-login-holds'
    held = {}
    for path in paths:
        for uid, rec in credits._active_holds(path).items():
            key = hashlib.sha256(uid.encode()).hexdigest()
            held[key] = max(held.get(key, 0), int(rec['at'] + credits._hold_ttl(rec)))
    raw = json.dumps(held, sort_keys=True).encode()
    if target.is_symlink():
        raise ValueError('Invalid shared login holds path')
    if target.exists() and target.read_bytes() == raw:
        return
    with tempfile.NamedTemporaryFile(dir=paths[1], prefix='.holds-', delete=False) as tmp:
        try:
            tmp.write(raw)
            tmp.close()
            os.replace(tmp.name, target)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def initialize() -> None:
    from .. import upstreamsvc
    if not os.getenv('WB_SHARED_GROUP_ID') and not os.getenv('WB_SHARED_AUTH_DIR'):
        return
    gid = os.getenv('WB_SHARED_GROUP_ID')
    if not _paths() or not member(upstreamsvc.get_upstream(gid) or {}):
        raise ValueError('Shared account pool configuration mismatch')
    sync_holds()
