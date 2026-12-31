"""Prepare a release candidate without running any code from the incoming tree."""
import json
import os
from pathlib import Path
import re
import subprocess
import time
import urllib.error
import urllib.request

UPSTREAM = 'ithtelab/workbuddy-manager'
FORK = 'Forlooong/workbuddy-manager'
VERSION = r'v(\d+)\.(\d+)\.(\d+)'


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def git(*args):
    # Only origin writes need authentication. Let gh use the job token for
    # this process, without persisting it in the checkout or passing it on argv.
    if args[:2] == ('push', 'origin'):
        args = ('-c', 'credential.helper=', '-c', 'credential.helper=!gh auth git-credential', *args)
    return subprocess.check_output(['git', *args], encoding='utf-8').strip()


def output(**values):
    with open(os.environ['GITHUB_OUTPUT'], 'a') as out:
        for key, value in values.items():
            print(f'{key}={value}', file=out)
            print(f'{key}={value}')


def version(tag):
    match = re.fullmatch(VERSION, tag)
    require(match, 'Expected a stable upstream version')
    return tuple(map(int, match.groups()))


def official_release(ref):
    token = os.environ.get('GH_TOKEN')
    require(token, 'Missing Actions token for the upstream release check')
    request = urllib.request.Request(f'https://api.github.com/repos/{UPSTREAM}/releases/{ref}')
    request.add_unredirected_header('Authorization', f'Bearer {token}')
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            if error.code not in (403, 429):
                raise
            retry_after = error.headers.get('Retry-After')
            exhausted = error.headers.get('X-RateLimit-Remaining') == '0'
            if error.code == 403 and not (retry_after or exhausted or b'rate limit' in error.read(1024).lower()):
                raise
            reset_at = error.headers.get('X-RateLimit-Reset') if exhausted else None
            wait = max(1, int(retry_after or 0))
            if reset_at:
                wait = max(wait, int(reset_at) - int(time.time()) + 1)
            elif not retry_after:
                wait = 60 * 2 ** attempt
            # Leave time for the merge within the ten-minute prepare job.
            require(attempt < 2 and wait <= 180,
                    'GitHub API rate limit persists. Retry on the next scheduled run.')
            print(f'::warning::Upstream release lookup rate limited. Retrying in {wait}s.', flush=True)
            time.sleep(wait)


def verification_base():
    # A resolved merge can contain the next Manager before its first fork tag.
    versions = re.findall(r"^\s*version='(\d+\.\d+\.\d+)',", git('show', 'HEAD:server/main.py'), re.M)
    require(len(versions) == 1, 'Expected one stable Manager version')
    stable = 'v' + versions[0]
    tags = git('tag', '--merged', 'HEAD', '--list', stable + '.*').splitlines()
    revision = max((int(tag.rsplit('.', 1)[1]) for tag in tags
                    if re.fullmatch(re.escape(stable) + r'\.\d+', tag)), default=0)
    return stable, revision


def restore_fork_workflows():
    # restore refuses an unmerged path absent from HEAD (deleted here, edited
    # upstream). Collapse only tracked workflow entries before restoring both
    # the index and working tree, including removal of new upstream files.
    git('add', '--update', '--', '.github/workflows')
    git('restore', '--source=HEAD', '--staged', '--worktree', '--', '.github/workflows')


def plan():
    base = git('rev-parse', 'HEAD')
    verify = os.getenv('VERIFY_ONLY') == 'true'
    main = git('rev-parse', 'origin/main')
    if verify and os.getenv('GITHUB_REF', '').startswith('refs/heads/codex/resolve-'):
        git('merge-base', '--is-ancestor', main, base)
    else:
        require(base == main, 'Outdated workflow revision')
    if verify:
        stable, revision = verification_base()
    rel = official_release('tags/' + stable if verify else 'latest')
    tag = rel['tag_name']
    target = version(tag)
    require(not rel['draft'] and not rel['prerelease'], 'Not a stable release')
    pkg, = [a for a in rel['assets'] if a['name'] == f'workbuddy-manager-{tag}.tar.gz']
    digest = pkg['digest']
    require(re.fullmatch(r'sha256:[a-f0-9]{64}', digest), 'Missing official package digest')
    git('fetch', '--no-tags', f'https://github.com/{UPSTREAM}.git', 'refs/tags/' + tag)
    upstream = git('rev-parse', 'FETCH_HEAD^{commit}')
    if verify:
        require(tag == stable, 'Wrong upstream version for verification')
        git('merge-base', '--is-ancestor', upstream, base)
        print('Testing the integrated tree including Go packaging, without publishing')
        output(candidate=base, upstream=tag, release=f'{tag}.{revision + 1}', digest=digest[7:])
        return
    versions = []
    for ref in git('tag', '--list', 'v*').splitlines():
        if re.fullmatch(VERSION + r'\.\d+', ref):
            versions.append(tuple(map(int, ref[1:].split('.'))))
    previous = max(versions, default=(0, 0, 0, 0))
    require(target >= previous[:3], 'Upstream version moved backwards')
    contained = subprocess.run(['git', 'merge-base', '--is-ancestor', upstream, base]).returncode == 0
    if target == previous[:3]:
        require(contained, 'Upstream tag changed after publication')
        print('Already published', tag)
        return
    release = f'{tag}.1'
    key = f'{tag}-{base[:12]}-{upstream[:12]}'
    candidate = base
    scratch = ''
    if not contained:
        require(subprocess.run(['git', 'merge-base', '--is-ancestor', 'c66b0f6d8ca2e41cd7564e9c51611ec2ee9356b2', upstream]).returncode == 0,
                'Upstream history is unrelated to this fork')
        git('config', 'user.name', 'github-actions[bot]')
        git('config', 'user.email', '41898282+github-actions[bot]@users.noreply.github.com')
        proc = subprocess.run(['git', '-c', 'merge.conflictStyle=diff3', 'merge', '--no-ff',
                               '--no-commit', upstream])
        conflicts = set(git('diff', '--name-only', '--diff-filter=U').splitlines())
        require(not proc.returncode or (proc.returncode == 1 and conflicts), 'Merge failed')
        restore_fork_workflows()
        conflicts = set(git('diff', '--name-only', '--diff-filter=U').splitlines())
        require(not git('diff', '--cached', '--name-only', '--', '.github/workflows', 'fork-ci'),
                'Protected path changed')
        if conflicts:
            resolve = 'codex/resolve-' + key
            require(all(re.fullmatch(r'(server|web)/[A-Za-z0-9_./()@+-]+\.(py|tsx?|js|json|mjs|css)', p)
                        and Path(p).is_file() and not Path(p).is_symlink()
                        and b'<<<<<<< ' in Path(p).read_bytes() for p in conflicts),
                    'Non-text or protected conflict requires manual review')
            if not git('ls-remote', '--heads', 'origin', 'refs/heads/' + resolve):
                # The handoff is a snapshot on top of the fork, not a completed merge.
                git('add', '--', *sorted(conflicts))
                tree = git('write-tree')
                snapshot = git('commit-tree', tree, '-p', base, '-m',
                               f'Resolve {tag} against {base} with upstream {upstream} [skip ci]')
                git('push', 'origin', f'{snapshot}:refs/heads/{resolve}')
                print('::warning::Pending conflict resolution on ' + resolve)
                output(pending=resolve)
                return
            git('fetch', '--no-tags', 'origin', 'refs/heads/' + resolve)
            tip = git('rev-parse', 'FETCH_HEAD')
            for path in sorted(conflicts):
                require(git('ls-tree', tip, '--', path).startswith('100644 blob'), 'Unsafe resolution mode')
                data = subprocess.check_output(['git', 'show', tip + ':' + path])
                if re.search(rb'^(<<<<<<< |\|\|\|\|\|\|\| |=======$|>>>>>>> )', data, re.M):
                    print('::warning::Waiting for resolution on ' + resolve)
                    output(pending=resolve)
                    return
            # Only import the exact conflict paths. Ignore any other edits on the handoff branch.
            git('restore', '--source=' + tip, '--staged', '--worktree', '--', *sorted(conflicts))
        require(not git('diff', '--cached', '--name-only', '--', '.github/workflows', 'fork-ci'),
                'Protected path changed')
        git('commit', '-m', f'Merge stable upstream {tag} [skip ci]')
        candidate = git('rev-parse', 'HEAD')
        scratch = 'codex/candidate-' + os.environ['GITHUB_RUN_ID'] + '-' + os.environ['GITHUB_RUN_ATTEMPT']
        git('push', 'origin', f'{candidate}:refs/heads/{scratch}')
    output(base=base, candidate=candidate, branch=scratch, upstream=tag, release=release,
           digest=digest[7:], resolution='codex/resolve-' + key)


if __name__ == '__main__':
    require(os.environ['GITHUB_REPOSITORY'] == FORK, 'Wrong fork')
    plan()
