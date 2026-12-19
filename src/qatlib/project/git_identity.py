"""Bounded Git source identity checks using a private index, never build files."""
from pathlib import Path
import os
import subprocess
import tempfile
import time


def assert_clean_git_sources(root: Path, paths=(), *, expected_head=None,
                             reject_untracked=False, ignored_paths=(), derived_prefixes=(),
                             deadline=None) -> str:
    root = Path(root).resolve()
    environment = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    environment.update(GIT_NO_REPLACE_OBJECTS='1', GIT_OPTIONAL_LOCKS='0', GIT_NO_LAZY_FETCH='1')
    git = ['git', '-c', f'core.hooksPath={os.devnull}', '-c', 'core.fsmonitor=false',
           '-c', 'core.ignoreStat=false', '-c', 'core.sparseCheckout=false',
           '-c', 'core.splitIndex=false', '-c', 'index.sparse=false', '-C', str(root),
           '--work-tree=' + str(root)]
    def timeout():
        if deadline is None:
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(git, 0)
        return remaining

    def run(*args, env=environment):
        return subprocess.check_output([*git, *args], env=env, stderr=subprocess.PIPE, timeout=timeout())
    head = run('rev-parse', '--verify', 'HEAD^{commit}').decode().strip()
    if expected_head is not None and head != expected_head:
        raise ValueError('dependency HEAD differs from the lock')
    arguments = ['--', *paths]
    staged = subprocess.run([*git, 'diff', '--cached', '--quiet', '--no-ext-diff',
                             '--no-textconv', head, *arguments], env=environment, capture_output=True,
                            timeout=timeout())
    if staged.returncode == 1:
        raise ValueError('modified tracked sources or staged changes')
    staged.check_returncode()
    with tempfile.TemporaryDirectory(prefix='qatlas-source-index-') as temporary:
        private = {**environment, 'GIT_INDEX_FILE': str(Path(temporary) / 'index')}
        run('read-tree', head, env=private)
        changed = subprocess.run([*git, 'diff', '--quiet', '--no-ext-diff', '--no-textconv',
                                  head, *arguments], env=private, capture_output=True, timeout=timeout())
    if changed.returncode == 1:
        raise ValueError('modified tracked sources')
    changed.check_returncode()
    def has_sources(data):
        # ls-files can emit a nested Git repository as one directory
        # even when a pathspec excludes that directory's descendants.
        return any(path and not path.startswith(derived_prefixes) for path in data.split(b'\0'))

    if reject_untracked and has_sources(run('ls-files', '--others', '--exclude-standard', '-z', *arguments)):
        raise ValueError('untracked source inputs')
    if ignored_paths and has_sources(run('ls-files', '--others', '--ignored', '--exclude-standard',
                                         '-z', '--', *ignored_paths)):
        raise ValueError('ignored, untracked source inputs')
    if run('rev-parse', '--verify', 'HEAD^{commit}').decode().strip() != head:
        raise ValueError('source HEAD changed during identity check')
    return head
