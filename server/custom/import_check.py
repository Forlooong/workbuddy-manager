"""Local admission rules for administrator uploads. No network or staged credentials."""
import hashlib
import hmac
import json
from pathlib import Path
import re
import secrets
import time

from .. import config
from ..services import credits, wb2api
from ..services.realm import routable_realm
from . import shared_pool, task_gate

# A restart invalidates outstanding confirmations. No ticket or upload is stored.
_KEY = secrets.token_bytes(32)
_WINDOW = 300


class Rejected(ValueError):
    """Messages are fixed strings safe to return to the administrator."""


def inventory(directory: Path) -> tuple[dict, dict]:
    """One scan of each participating directory, including disabled accounts."""
    rows = {}
    for folder in (directory, *shared_pool.peers(directory, for_write=True)):
        for row in wb2api.list_auth_accounts(folder):
            rows.setdefault(row['uid'], []).append((folder, row))
    return rows, credits.hold_kinds(directory)


def check(account: dict, directory: Path, rows: dict, holds: dict, overwrite: bool) -> tuple[str, str]:
    """Return the exact target expected by the upstream locked writer."""
    uid = account['uid']
    if not re.fullmatch(r'[0-9A-Za-z_-]{1,80}', uid):
        raise Rejected('账号标识无效')
    if routable_realm(account) is None:
        raise Rejected('账号版本或域名不可用')
    if account['proxy']:
        try:
            config.account_proxy({'proxy': account['proxy']})
        except ValueError:
            raise Rejected('账号线路无效') from None
    now = int(time.time())
    expires, issued = account['expires_at'], account['refresh_succeeded_at']
    if not expires:
        raise Rejected('无法确定到期时间，请重新导出包含绝对到期时间的授权')
    if expires <= now:
        raise Rejected('授权已过期，请重新登录')
    if issued > now or expires - (issued or now) >= 10 * 365 * 86400:
        raise Rejected('授权时间超出有效范围')
    if not account['refresh_token']:
        raise Rejected('缺少续期凭据，请重新授权')
    # Local token metadata can veto contradictory dates, never establish validity.
    times = wb2api._jwt_times(account['access_token'])
    if times and (times[0] > now or times[1] <= now or expires > times[1] + 30):
        raise Rejected('凭据时间与导出信息不符，请重新授权')
    matches = rows.get(uid, [])
    if len(matches) > 1 or any(folder != directory for folder, _ in matches):
        raise Rejected('共享池中已有同一账号或存在重复文件，请在原分组处理')
    if task_gate.paused(directory, uid) or holds.get(uid) == 'restricted':
        raise Rejected('账号已暂停或受限，未更改授权')
    if not matches:
        name = f'workbuddy-{uid}.json'
        paths = (directory / name, directory / (name + '.disabled'))
        if any(p.exists() or p.is_symlink() for p in paths):
            raise Rejected('目标文件冲突，未更改授权')
        return name, ''

    _, old = matches[0]
    if not overwrite:
        raise Rejected('账号已存在，未覆盖')
    if (not old.get('account_revision') or old['realm'] != account['realm']
            or str(old.get('enterprise_id') or '') != account['enterprise_id']):
        raise Rejected('现有账号的版本或企业身份不一致，未覆盖')
    # Never infer an authorization timestamp from upload time or file mtime.
    previous = old['refresh_succeeded_at']
    if not previous and old['is_expired']:
        previous = old['expires_at']
    if not previous or not previous < issued <= now:
        raise Rejected('无法确认授权更新，保留原文件，请在原分组重新登录')
    return old['file'], old['account_revision']


def confirm(user: dict, group: dict, overwrite: bool, manifest: list, targets: list,
            ticket: str = '') -> str:
    """Bind the file sequence, eligible rows and file revisions to this preview."""
    now = int(time.time())
    stamp = now
    if ticket:
        prefix = ticket.partition('.')[0]
        if not re.fullmatch(r'[0-9]{1,12}', prefix) or not 0 <= now - int(prefix) < _WINDOW:
            return ''
        stamp = int(prefix)
    fields = [stamp, user.get('username'), group.get('id'), str(Path(group['auth_dir']).resolve()),
              overwrite, manifest, targets]
    signature = hmac.new(_KEY, json.dumps(fields, separators=(',', ':')).encode(), hashlib.sha256)
    expected = f'{stamp}.{signature.hexdigest()}'
    if ticket and (not ticket.isascii() or not hmac.compare_digest(expected, ticket)):
        return ''
    return expected
