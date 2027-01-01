"""Prepare a new, isolated Seerr build context. Never use a live app tree."""
import argparse
from pathlib import Path
import subprocess

BASE = '18a90b4ed962cc56abc9087e305da5c18a3c7275'
ROOT = Path(__file__).resolve().parents[1]


def prepare(target, source, patch):
    target.mkdir(exist_ok=False)
    def git(*args):
        return subprocess.check_output(['git', *args], cwd=target, text=True).strip()
    git('init', '-q')
    git('fetch', '--quiet', '--depth=1', source, 'refs/tags/v3.5.2')
    if git('rev-parse', 'FETCH_HEAD') != BASE:
        raise RuntimeError('Unexpected Seerr base')
    git('checkout', '-q', '--detach', BASE)
    git('apply', '--check', str(patch))
    git('apply', '--index', str(patch))
    git('diff', '--cached', '--check')
    print('Patched tree:', git('write-tree'))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('target', type=Path)
    parser.add_argument('--source', default='https://github.com/seerr-team/seerr.git')
    args = parser.parse_args()
    prepare(args.target, args.source, ROOT / 'seerr.patch')
