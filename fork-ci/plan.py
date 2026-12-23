"""Prepare a release candidate without running any code from the incoming tree."""
import json
import os
from pathlib import Path
import re
import subprocess
import urllib.request

UPSTREAM = 'ithtelab/workbuddy-manager'
FORK = 'Forlooong/workbuddy-manager'
VERSION = r'v(\d+)\.(\d+)\.(\d+)'


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def git(*args):
    return subprocess.check_output(['git', *args], text=True).strip()


def output(**values):
    with open(os.environ['GITHUB_OUTPUT'], 'a') as out:
        for key, value in values.items():
            print(f'{key}={value}', file=out)
            print(f'{key}={value}')


def version(tag):
    match = re.fullmatch(VERSION, tag)
    require(match, 'Expected a stable upstream version')
    return tuple(map(int, match.groups()))


def plan():
    base = git('rev-parse', 'HEAD')
    require(base == git('rev-parse', 'origin/main'), 'Outdated workflow revision')
    with urllib.request.urlopen(f'https://api.github.com/repos/{UPSTREAM}/releases/latest', timeout=30) as res:
        rel = json.load(res)
    tag = rel['tag_name']
    target = version(tag)
    require(not rel['draft'] and not rel['prerelease'], 'Not a stable release')
    pkg, = [a for a in rel['assets'] if a['name'] == f'workbuddy-manager-{tag}.tar.gz']
    digest = pkg['digest']
    require(re.fullmatch(r'sha256:[a-f0-9]{64}', digest), 'Missing official package digest')
    git('fetch', '--no-tags', f'https://github.com/{UPSTREAM}.git', 'refs/tags/' + tag)
    upstream = git('rev-parse', 'FETCH_HEAD^{commit}')
    versions = []
    for ref in git('tag', '--list', 'v*').splitlines():
        if re.fullmatch(VERSION + r'\.\d+', ref):
            versions.append(tuple(map(int, ref[1:].split('.'))))
    previous = max(versions, default=(0, 0, 0, 0))
    require(target >= previous[:3], 'Upstream version moved backwards')
    contained = subprocess.run(['git', 'merge-base', '--is-ancestor', upstream, base]).returncode == 0
    if target == previous[:3]:
        require(contained, 'Upstream tag changed after publication')
        if os.getenv('REBUILD') != 'true':
            print('Already published', tag)
            return
    rev = previous[-1] + 1 if previous[:3] == target else 1
    release = f'{tag}.{rev}'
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
        # The fork retains its own automation. No incoming workflow can be activated by a release.
        git('restore', '--source=HEAD', '--staged', '--worktree', '--', '.github/workflows')
        conflicts = set(git('diff', '--name-only', '--diff-filter=U').splitlines())
        require(not git('diff', '--cached', '--name-only', '--', 'fork-ci'), 'Reserved CI path changed')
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
