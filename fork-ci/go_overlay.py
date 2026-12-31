"""Apply the fork's Go protections to the verified release source before packaging."""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import subprocess
import sys
import tempfile

from plan import require

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from dev.pack_upstream_src import _iter_files

REQUIRED = {
    'pool': ('TestGateway401BackoffAndRecovery', 'TestGateway401PersistAndBoundaries',
             'TestGateway401Window', 'TestGateway401ConcurrentRestart', 'TestFullPauseIndependent',
             'TestSharedPoolOptIn', 'TestSharedPoolReload', 'TestSharedPoolConflicts',
             'TestSharedPoolLoginHold', 'TestSharedPoolWatch', 'TestDelayed401AfterAccountReplacement',
             'TestActiveAccountLateMountAndSnapshot'),
    'server': ('TestGateway401Pool', 'TestGateway401Boundaries', 'TestGateway401ObservedPrefix',
               'TestGateway401Sanitized', 'TestGateway401InFlight', 'TestGateway401SingleRecovery',
               'TestChatSessionDeadDisables', 'TestTaskCoordination',
               'TestEarlyAccessExpiryNextIndependentRequest', 'TestConcurrentEarlyAccessExpirySharesRefresh',
               'TestEarlyAccessExpiryIgnoresReplacement', 'TestEarlyAccessExpiryWaitAndRejection',
               'TestEarlyAccessExpiryCannotForceRepeatedExchange', 'TestConcurrentEarlyAccessExpiryUnchangedAccess',
               'TestConcurrentEarlyAccessExpiryRejectedOnce'),
    'upstream': ('TestGateway401Classification', 'TestTask429Cluster', 'TestTask429Window',
                 'TestTask429State', 'TestTask429Concurrent', 'TestTaskLeaseExpiry'),
    'scheduler': ('TestTask429StopsChain', 'TestTask429BalanceOnly', 'TestTaskCheckinOnce',
                  'TestTaskTravelOff', 'TestTask429PreRefresh', 'TestTask429Batch',
                  'TestTaskPauseAtDispatch', 'TestActivityOffNoRewards',
                  'TestTaskReceiptScope', 'TestSharedTaskFile'),
}


def tree_id(src, order=PurePosixPath):
    # dev/pack_upstream_src.py sorts native Path objects. Official releases
    # can use either Windows or POSIX ordering. Always emit POSIX in the fork.
    digest = hashlib.sha256()
    for path in sorted(_iter_files(src), key=lambda p: order(p.relative_to(src).as_posix())):
        name = path.relative_to(src).as_posix()
        if name not in ('.upstream-id', 'UPSTREAM-SRC.txt'):
            digest.update(name.encode('utf-8') + b'\0')
            digest.update(path.read_bytes())
            digest.update(b'\0')
    return digest.hexdigest()


def test_go(src, env):
    # go test succeeds even if a named test disappeared or was skipped.
    run = subprocess.run(['go', 'test', '-mod=readonly', '-count=1', '-timeout=3m', '-json', './...'],
                         cwd=src, env=env, stdout=subprocess.PIPE, check=False)
    missing = {('workbuddy2api/internal/' + pkg, test)
               for pkg, tests in REQUIRED.items() for test in tests}
    for line in run.stdout.splitlines():
        event = json.loads(line)
        key = (event.get('Package'), event.get('Test'))
        if event['Action'] == 'pass' and key in missing:
            print('PASS', *key)
            missing.remove(key)
        elif event['Action'] in ('fail', 'build-fail'):
            print('FAIL', *key, event.get('ImportPath', ''))
        elif event['Action'] == 'build-output':
            print(event['Output'], end='')
    run.check_returncode()
    require(not missing, f'Go regression tests missing or skipped: {sorted(missing)}')


def prepare_go(src):
    marker = src / '.upstream-id'
    original = marker.read_text(encoding='ascii').strip()
    pristine = tree_id(src)
    require(re.fullmatch('[0-9a-f]{64}', original) and
            (original == pristine or original == tree_id(src, PureWindowsPath)),
            'Official Go source does not match its identifier')
    # Never search a parent checkout or patch its index, even with a nested TMPDIR.
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env['GIT_CEILING_DIRECTORIES'] = str(src.resolve().parent)
    apply = ['git', '-c', 'core.autocrlf=false', 'apply', '--whitespace=error']
    patch = HERE / 'go.patch'
    subprocess.run([*apply, '--check', patch], cwd=src, env=env, check=True)
    subprocess.run([*apply, patch], cwd=src, env=env, check=True)
    patched = tree_id(src)
    require(patched != pristine, 'Go patch was not applied')

    # Bind the runtime to the exact patched tree, excluding the stamp itself.
    code = src / 'internal/server/coordination.go'
    body = code.read_bytes()
    require(body.count(b'var forkSource string') == 1, 'Missing runtime build marker')
    code.write_bytes(body.replace(b'var forkSource string',
                                  f'var forkSource = "{patched[:12]}"'.encode('ascii')))
    patched = tree_id(src)
    env.update(GOWORK='off', GOENV='off', GOFLAGS='', CGO_ENABLED='0')
    subprocess.run(['go', 'mod', 'verify'], cwd=src, env=env, check=True)
    test_go(src, env)
    subprocess.run([sys.executable, '-I', '-B', HERE.parent / 'dev/verify_credit_contract.py', src],
                   cwd=HERE.parent, env=env, check=True)
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(['go', 'build', '-mod=readonly', '-trimpath', '-buildvcs=false',
                        '-o', Path(tmp) / 'wb2api', './cmd/server'], cwd=src, check=True,
                       env=dict(env, GOOS='linux', GOARCH='amd64'))
    require(tree_id(src) == patched, 'Go checks changed packaged source')
    marker.write_bytes((patched + '\n').encode('ascii'))
    print(f'Go 401 and task 429 verified: {original} -> {patched}')
    return patched


def verify_go_archive(tar, root, expected):
    # Check the actual files in the final archive, including both modified handlers.
    with tempfile.TemporaryDirectory() as tmp:
        members = [m for m in tar if m.name.startswith(root + '/upstream/')]
        tar.extractall(tmp, members=members, filter='data')
        src = Path(tmp) / root / 'upstream'
        require((src / '.upstream-id').read_text().strip() == expected == tree_id(src),
                'Packaged Go source differs from the tested source')
