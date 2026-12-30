"""Build the panel archive from tracked code, static output and a matching verified release."""
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile

from go_overlay import prepare_go, verify_go_archive
from plan import require, version

ROOT = Path.cwd()


def package(work):
    tag = os.environ['UPSTREAM']
    release = os.environ['RELEASE']
    version(tag)
    require(re.fullmatch(re.escape(tag) + r'\.[1-9]\d*', release), 'Invalid build number')
    official = work / 'official.tar.gz'
    url = f'https://github.com/ithtelab/workbuddy-manager/releases/download/{tag}/workbuddy-manager-{tag}.tar.gz'
    subprocess.run(['curl', '-fsSL', '--proto', '=https', '--retry', '3', '--max-time', '180',
                    '-o', official, url], check=True)
    require(hashlib.file_digest(official.open('rb'), 'sha256').hexdigest() == os.environ['EXPECTED'],
            'Unexpected upstream package')
    with tarfile.open(official) as tar:
        for item in tar:
            require(item.name.split('/')[0] == 'workbuddy-manager-' + tag
                    and (item.isfile() or item.isdir()), 'Unexpected package layout')
        tar.extractall(work, filter='data')
    original = work / ('workbuddy-manager-' + tag)
    require((original / '.version').read_text().strip() == tag, 'Wrong upstream tag')
    dest = work / ('workbuddy-manager-' + release)
    dest.mkdir()
    for part in ('upstream', 'docs'):
        shutil.copytree(original / part, dest / part)
    go_id = prepare_go(dest / 'upstream')
    # Read the committed tree, never package a test database or generated credentials.
    paths = ['server', 'deploy', 'CHANGELOG.md', 'LICENSE', 'README.md', 'README.en.md',
             '.env.example', 'Dockerfile', 'docker-compose.yml', 'docker-compose.full.yml']
    with (work / 'source.tar').open('wb') as out:
        subprocess.run(['git', 'archive', os.environ['CANDIDATE'], '--', *paths], stdout=out, check=True)
    with tarfile.open(work / 'source.tar') as tar:
        tar.extractall(dest, filter='data')
    web = ROOT / 'web/out'
    require(not any(p.is_symlink() for p in web.rglob('*')), 'Static symlink')
    shutil.copytree(web, dest / 'web/out')
    (dest / 'server/deploy').mkdir(exist_ok=True)
    shutil.copy2(dest / 'deploy/update.py', dest / 'server/deploy/update.py')
    shutil.copy2(dest / 'CHANGELOG.md', dest / 'server/CHANGELOG.md')
    main = dest / 'server/main.py'
    source = main.read_text()
    needle = f"version='{tag[1:]}'"
    require(source.count(needle) == 1, 'Manager version and stable tag disagree')
    main.write_text(source.replace(needle, f"version='{release[1:]}'"))
    compile(main.read_bytes(), str(main), 'exec')
    (dest / '.version').write_text(release + '\n')
    for name in ('server/custom/billing_observation.py', 'server/custom/pool_balance.py',
                 'server/custom/shared_pool.py', 'upstream/internal/pool/shared.go',
                 'upstream/internal/auth/auth.go', 'server/custom/task_gate.py', 'server/custom/diagnostics.py',
                 'server/custom/import_check.py', 'server/custom/video_catalog.py', 'web/out/accounts/index.html',
                 'server/custom/stream_result.py', 'server/custom/credit_hold.py',
                 'upstream/internal/server/coordination.go', 'web/out/logs/index.html',
                 'server/custom/daily_credit.py', 'server/custom/large_payload.py',
                 'server/routers/poolbalance.py', 'upstream/go.mod', 'web/out/index.html',
                 'web/out/keys/index.html', 'web/out/settings/index.html'):
        require((dest / name).is_file(), 'Missing ' + name)
    for p in dest.rglob('*'):
        require(not p.is_symlink() and p.name not in ('.env', '.git', 'users.json', '__pycache__')
                and p.suffix not in ('.pem', '.key', '.pfx', '.db', '.sqlite3', '.log', '.map'),
                'Unexpected private or generated file in release')
    out = ROOT / 'dist'
    out.mkdir()
    archive = out / (dest.name + '.tar.gz')
    subprocess.run(['tar', '--sort=name', '--mtime=@0', '--owner=0', '--group=0', '--numeric-owner',
                    '-czf', archive, '-C', work, dest.name], check=True)
    with tarfile.open(archive) as tar:
        require(tar.extractfile(dest.name + '/.version').read().decode().strip() == release,
                'Version failed round trip')
        verify_go_archive(tar, dest.name, go_id)
    with archive.open('rb') as file:
        digest = hashlib.file_digest(file, 'sha256').hexdigest()
    (out / 'SHA256SUMS').write_text(f'{digest}  {archive.name}\n')
    with open(os.environ['GITHUB_OUTPUT'], 'a') as file:
        print('digest=' + digest, file=file)


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as tmp:
        package(Path(tmp))
