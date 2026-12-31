from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import unittest
from unittest import mock

if __package__:
    from .support import DispatchTestBase, _git, _init_git_repo
else:
    from support import DispatchTestBase, _git, _init_git_repo
from dispatch_lib import subrepos, workspace


def _make_repo(path: Path) -> str:
    path.mkdir(parents=True)
    return _init_git_repo(path)


def _add_submodule(repo: Path, source: Path, path: str) -> None:
    _git(repo, '-c', 'protocol.file.allow=always', 'submodule', 'add', '-q', str(source), path)


def _head(repo: Path) -> str:
    return _git(repo, 'rev-parse', 'HEAD').stdout.strip()


def _gitlink_oid(repo: Path, path: str) -> str:
    for line in _git(repo, 'ls-files', '--stage').stdout.splitlines():
        if line.startswith('160000 ') and line.endswith(f'\t{path}'):
            return line.split()[1]
    raise AssertionError(f'no gitlink {path}')


class TestSubrepos(DispatchTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.root = self.tmp_path / 'root'
        self.root.mkdir()
        self.task = self.tmp_path / 'task'

    def test_direct_repo_captures_status_identity_and_backups(self):
        repo = self.root / 'a'
        _make_repo(repo)
        (repo / '.gitignore').write_text('ignored/\n')
        _git(repo, 'add', '.gitignore')
        _git(repo, 'commit', '-m', 'ignore')
        head = _head(repo)
        (repo / 'ignored').mkdir()
        (repo / 'ignored' / 'private.txt').write_text('ignored\n')
        (repo / 'app' / 'main.py').write_text('changed\n')
        (repo / 'README.md').write_text('# Staged\n')
        _git(repo, 'add', 'README.md')
        (repo / 'new.txt').write_text('new\n')
        created = []
        repos, errors = subrepos.capture(self.root, ['a'], self.task, created)
        self.assertEqual(errors, [])
        self.assertEqual(list(repos), ['a'])
        snap = repos['a']
        self.assertEqual(snap['is_git'], True)
        self.assertEqual(snap['root'], str(repo.resolve()))
        self.assertEqual(snap['cwd_prefix'], '')
        self.assertEqual(snap['head'], head)
        self.assertEqual(snap['coverage'], 'full')
        self.assertFalse(snap['hash_skipped'])
        self.assertEqual(snap['warnings'], [])
        self.assertEqual(snap['gitlinks'], {})
        self.assertIsInstance(snap['git_identity'], str)
        self.assertEqual(snap['files']['app/main.py']['status'], ' M')
        self.assertEqual(snap['files']['README.md']['status'], 'M ')
        self.assertEqual(snap['files']['new.txt']['status'], '??')
        self.assertNotIn('ignored/private.txt', snap['files'])
        backup = self.task / 'baseline_files' / 'a' / 'app' / 'main.py'
        self.assertEqual(backup.read_text(), 'changed\n')
        self.assertIn(backup, created)
        self.assertEqual((self.task / 'baseline_files' / 'a' / 'README.md').read_text(), '# Staged\n')

    def test_nested_submodules_dirty_gitlinks_ignore_all_and_backups(self):
        leaf_src = self.tmp_path / 'src' / 'leaf'
        _make_repo(leaf_src)
        dep_src = self.tmp_path / 'src' / 'dep'
        _make_repo(dep_src)
        _add_submodule(dep_src, leaf_src, 'leaf')
        _git(dep_src, 'commit', '-m', 'add leaf')
        repo = self.root / 'a'
        _make_repo(repo)
        _add_submodule(repo, dep_src, 'dep')
        _git(repo, 'commit', '-m', 'add dep')
        _git(repo, '-c', 'protocol.file.allow=always', 'submodule', 'update', '--init', '--recursive')
        dep = repo / 'dep'
        (dep / 'README.md').write_text('dirty dep\n')
        (dep / 'untracked.txt').write_text('u\n')
        created = []
        repos, errors = subrepos.capture(self.root, ['a'], self.task, created)
        self.assertEqual(errors, [])
        self.assertEqual(list(repos), ['a', 'a/dep', 'a/dep/leaf'])
        parent = repos['a']
        self.assertFalse(parent['hash_skipped'])
        self.assertEqual(parent['warnings'], [])
        self.assertEqual(parent['gitlinks'], {'dep': _gitlink_oid(repo, 'dep')})
        self.assertEqual(parent['files'], {})
        dep_snap = repos['a/dep']
        self.assertEqual(dep_snap['gitlinks'], {'leaf': _gitlink_oid(dep, 'leaf')})
        self.assertEqual(sorted(dep_snap['files']), ['README.md', 'untracked.txt'])
        self.assertFalse(dep_snap['hash_skipped'])
        self.assertEqual(repos['a/dep/leaf']['files'], {})
        self.assertEqual(repos['a/dep/leaf']['gitlinks'], {})
        backup = self.task / 'baseline_files' / 'a' / 'dep' / 'README.md'
        self.assertEqual(backup.read_text(), 'dirty dep\n')
        self.assertIn(backup, created)
        _git(repo, 'config', 'submodule.dep.ignore', 'all')
        again, errors = subrepos.capture(self.root, ['a'], None, None)
        self.assertEqual(errors, [])
        self.assertEqual(list(again), ['a', 'a/dep', 'a/dep/leaf'])
        self.assertEqual(again['a']['gitlinks'], {'dep': _gitlink_oid(repo, 'dep')})
        self.assertEqual(again['a']['files'], {})

    def test_submodule_head_change_keeps_parent_gitlink_index_oid(self):
        source = self.tmp_path / 'src' / 'dep'
        _make_repo(source)
        repo = self.root / 'a'
        _make_repo(repo)
        _add_submodule(repo, source, 'dep')
        _git(repo, 'commit', '-m', 'add dep')
        old_oid = _gitlink_oid(repo, 'dep')
        dep = repo / 'dep'
        (dep / 'README.md').write_text('# Advanced\n')
        _git(dep, 'add', 'README.md')
        _git(dep, '-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '-m', 'advance')
        new_head = _head(dep)
        self.assertNotEqual(new_head, old_oid)
        repos, errors = subrepos.capture(self.root, ['a'], None, None)
        self.assertEqual(errors, [])
        self.assertEqual(repos['a']['gitlinks'], {'dep': old_oid})
        self.assertEqual(repos['a']['files'], {})
        self.assertFalse(repos['a']['hash_skipped'])
        self.assertEqual(repos['a/dep']['head'], new_head)
        self.assertEqual(repos['a/dep']['files'], {})

    def test_uninitialized_gitlinks_are_reported_as_incomplete(self):
        repo = self.root / 'a'
        _make_repo(repo)
        leaf_head = _make_repo(self.tmp_path / 'leaf')
        for path in ('vendor', 'absent'):
            _git(repo, 'update-index', '--add', '--cacheinfo', f'160000,{leaf_head},{path}')
        _git(repo, 'commit', '-m', 'gitlinks')
        (repo / 'vendor').mkdir()
        (repo / 'vendor' / 'file.txt').write_text('not a repo\n')
        repos, errors = subrepos.capture(self.root, ['a'], None, None)
        self.assertCountEqual(errors, ['a/absent: missing worktree', 'a/vendor: missing .git marker'])
        self.assertEqual(list(repos), ['a'])
        self.assertEqual(repos['a']['gitlinks'], {'absent': leaf_head, 'vendor': leaf_head})
        self.assertEqual(repos['a']['files'], {})
        self.assertFalse(repos['a']['hash_skipped'])
        self.assertEqual(repos['a']['warnings'], [])

    def test_conflicting_gitlink_index_is_reported_without_hash_skipped(self):
        repo = self.root / 'a'
        _make_repo(repo)
        oid = _head(repo)
        payload = (f'0 {"0" * 40}\tvendor\n'
                   f'160000 {oid} 1\tvendor\n'
                   f'160000 {oid} 2\tvendor\n'
                   f'160000 {oid} 3\tvendor\n')
        subprocess.run(['git', 'update-index', '--index-info'], cwd=str(repo), input=payload,
                       capture_output=True, text=True, check=True)
        repos, errors = subrepos.capture(self.root, ['a'], None, None)
        self.assertIn('a/vendor: unmerged gitlink', errors)
        self.assertEqual(list(repos), ['a'])
        self.assertEqual(repos['a']['gitlinks'], {})
        self.assertEqual(repos['a']['files'], {})
        self.assertFalse(repos['a']['hash_skipped'])
        self.assertEqual(repos['a']['warnings'], [])

    def test_bad_markers_symlinks_corrupt_gitdirs_and_external_pointers(self):
        good = self.root / 'good'
        _make_repo(good)
        other = self.tmp_path / 'other'
        _make_repo(other)
        (self.root / 'link').symlink_to(good)
        broken = self.root / 'broken'
        broken.mkdir()
        (broken / '.git').write_text('gitdir: ../missing\n')
        linked = self.root / 'symlinkgit'
        linked.mkdir()
        (linked / '.git').symlink_to(other / '.git')
        external = self.root / 'external'
        external.mkdir()
        (external / '.git').write_text(f'gitdir: {(other / ".git").resolve()}\n')
        corrupt = self.root / 'corrupt'
        corrupt.mkdir()
        (corrupt / '.git' / 'objects').mkdir(parents=True)
        (corrupt / '.git' / 'refs').mkdir()
        (self.root / 'file').write_text('not a repo\n')
        repos, errors = subrepos.capture(
            self.root, ['good', 'link', 'broken', 'symlinkgit', 'external', 'corrupt', 'missing', 'file'], None, None)
        self.assertEqual(list(repos), ['good'])
        for expected in ('link: symlink not allowed', 'broken: missing gitdir', 'symlinkgit: symlink not allowed',
                         'external: unsafe .git pointer', 'corrupt: invalid gitdir',
                         'missing: missing worktree', 'file: not a directory'):
            self.assertIn(expected, errors)
        for message in errors:
            self.assertNotIn(str(self.tmp_path), message)
        repos, errors = subrepos.capture(self.root, ['../escape', 'a/b', ''], None, None)
        self.assertEqual(repos, {})
        self.assertEqual(errors, ['invalid candidate'])

    def test_submodule_path_and_marker_safety(self):
        source = self.tmp_path / 'src' / 'dep'
        _make_repo(source)
        external = self.tmp_path / 'external'
        _make_repo(external)
        repos = {}
        for name in ('a', 'b', 'c', 'd'):
            repo = self.root / name
            _make_repo(repo)
            _add_submodule(repo, source, 'dep')
            _git(repo, 'commit', '-m', 'add dep')
            repos[name] = repo
        shutil.rmtree(repos['a'] / 'dep')
        (repos['a'] / 'dep').symlink_to(external)
        (repos['b'] / 'dep' / '.git').unlink()
        (repos['b'] / 'dep' / '.git').symlink_to(external / '.git')
        (repos['c'] / 'dep' / '.git').write_text(f'gitdir: {(external / ".git").resolve()}\n')
        (repos['d'] / 'dep' / '.git').write_text('gitdir: ../missing\n')
        captured, errors = subrepos.capture(self.root, ['a', 'b', 'c', 'd'], None, None)
        self.assertEqual(list(captured), ['a', 'b', 'c', 'd'])
        for expected in ('a/dep: symlink not allowed', 'b/dep: symlink not allowed',
                         'c/dep: unsafe .git pointer', 'd/dep: missing gitdir'):
            self.assertIn(expected, errors)
        for name, repo in repos.items():
            snap = captured[name]
            self.assertNotIn('dep', snap['files'])
            self.assertFalse(snap['hash_skipped'])
            self.assertEqual(snap['gitlinks'], {'dep': _gitlink_oid(repo, 'dep')})
        for message in errors:
            self.assertNotIn(str(self.tmp_path), message)

    def test_linked_worktree_validation_and_backpointer(self):
        main = self.tmp_path / 'main'
        _make_repo(main)
        worktree = self.root / 'a'
        _git(main, 'worktree', 'add', '-q', str(worktree), '-b', 'wt')
        repos, errors = subrepos.capture(self.root, ['a'], None, None)
        self.assertEqual(errors, [])
        self.assertEqual(list(repos), ['a'])
        self.assertEqual(repos['a']['root'], str(worktree.resolve()))
        self.assertEqual(repos['a']['head'], _head(worktree))
        self.assertFalse(repos['a']['hash_skipped'])
        gitdir = Path(_git(worktree, 'rev-parse', '--absolute-git-dir').stdout.strip())
        original = (gitdir / 'gitdir').read_text()
        (gitdir / 'gitdir').write_text(str(self.tmp_path / 'elsewhere' / '.git') + '\n')
        repos, errors = subrepos.capture(self.root, ['a'], None, None)
        self.assertEqual(repos, {})
        self.assertTrue(any(e.startswith('a: ') and 'invalid gitdir' in e for e in errors))
        (gitdir / 'gitdir').write_text(original)
        plain = self.root / 'plain'
        plain.mkdir()
        (plain / '.git').write_text(f'gitdir: {(main / ".git").resolve()}\n')
        repos, errors = subrepos.capture(self.root, ['plain'], None, None)
        self.assertEqual(repos, {})
        self.assertEqual(errors, ['plain: unsafe .git pointer'])

    def test_duplicate_gitdir_cycle_is_reported(self):
        source = self.tmp_path / 'src' / 'dep'
        _make_repo(source)
        repo = self.root / 'a'
        _make_repo(repo)
        _add_submodule(repo, source, 'dep')
        _git(repo, 'commit', '-m', 'add dep')
        oid = _gitlink_oid(repo, 'dep')
        _git(repo, 'update-index', '--add', '--cacheinfo', f'160000,{oid},dep2')
        (repo / 'dep2').mkdir()
        (repo / 'dep2' / '.git').write_text('gitdir: ../.git/modules/dep\n')
        repos, errors = subrepos.capture(self.root, ['a'], None, None)
        self.assertEqual(list(repos), ['a', 'a/dep'])
        self.assertIn('a/dep2: cycle detected', errors)
        self.assertFalse(repos['a']['hash_skipped'])
        self.assertEqual(repos['a']['files'], {})

    def test_invalid_gitlink_path_output_is_rejected(self):
        repo = self.root / 'a'
        _make_repo(repo)
        real_run_git = workspace.run_git
        extra = f'160000 {_head(repo)} 0\t../escape\0'

        def fake_run_git(cwd, args, *a, **kw):
            result = real_run_git(cwd, args, *a, **kw)
            if 'ls-files' in args and '--stage' in args:
                result.stdout += extra
            return result

        with mock.patch.object(workspace, 'run_git', side_effect=fake_run_git):
            repos, errors = subrepos.capture(self.root, ['a'], None, None)
        self.assertEqual(list(repos), ['a'])
        self.assertEqual(errors, ['a: invalid gitlink path'])
        self.assertEqual(repos['a']['gitlinks'], {})

    def test_repository_limit_bounds_capture(self):
        self.assertEqual(subrepos.MAX_REPOS, 32)
        for name in ('a', 'b', 'c'):
            repo = self.root / name
            repo.mkdir()
            _git(repo, 'init', '-q')
        with mock.patch.object(subrepos, 'MAX_REPOS', 2):
            repos, errors = subrepos.capture(self.root, ['c', 'b', 'a'], None, None)
        self.assertEqual(sorted(repos), ['a', 'b'])
        self.assertTrue(any('limit' in message and '2' in message for message in errors))

    def test_git_failures_are_concise_and_isolated(self):
        good = self.root / 'good'
        _make_repo(good)
        bad = self.root / 'bad'
        _make_repo(bad)
        real_run_git = workspace.run_git

        def failing_run_git(cwd, args, *a, **kw):
            if Path(cwd).resolve() == bad.resolve():
                raise SystemExit('fatal: https://user:TOPSECRET@example.com/repo')
            return real_run_git(cwd, args, *a, **kw)

        with mock.patch.object(workspace, 'run_git', side_effect=failing_run_git):
            repos, errors = subrepos.capture(self.root, ['good', 'bad'], None, None)
        self.assertEqual(list(repos), ['good'])
        self.assertEqual(errors, ['bad: git command failed'])
        self.assertNotIn('TOPSECRET', ' '.join(errors))
        self.assertNotIn(str(self.tmp_path), ' '.join(errors))

        def failing_ls_files(cwd, args, *a, **kw):
            if Path(cwd).resolve() == bad.resolve() and 'ls-files' in args:
                return subprocess.CompletedProcess(args, 128, '', 'fatal: https://user:TOPSECRET@example.com/repo')
            return real_run_git(cwd, args, *a, **kw)

        with mock.patch.object(workspace, 'run_git', side_effect=failing_ls_files):
            repos, errors = subrepos.capture(self.root, ['good', 'bad'], None, None)
        self.assertEqual(list(repos), ['good'])
        self.assertEqual(errors, ['bad: git discovery failed'])
        self.assertNotIn('TOPSECRET', ' '.join(errors))

        with mock.patch.object(workspace, '_observe_git',
                               side_effect=SystemExit('git status failed in /secret/path token=TOPSECRET')):
            repos, errors = subrepos.capture(self.root, ['good'], None, None)
        self.assertEqual(repos, {})
        self.assertEqual(errors, ['good: git status failed'])
        self.assertNotIn('TOPSECRET', ' '.join(errors))

        (bad / 'README.md').write_text('dirty\n')
        destination = self.task / 'baseline_files' / 'bad' / 'README.md'
        destination.parent.mkdir(parents=True)
        destination.write_text('existing\n')
        repos, errors = subrepos.capture(self.root, ['bad'], self.task, [])
        self.assertEqual(repos, {})
        self.assertEqual(errors, ['bad: backup failed'])
        self.assertNotIn(str(self.tmp_path), ' '.join(errors))

    def test_backup_budget_is_shared_and_linked_destination_is_rejected(self):
        for name in ('a', 'b'):
            repo = self.root / name
            _make_repo(repo)
            (repo / 'README.md').write_text('dirty')
        with mock.patch.object(workspace, 'MAX_TOTAL_BACKUP_BYTES', 5):
            repos, errors = subrepos.capture(self.root, ['a', 'b'], self.task, None)
        self.assertEqual(errors, [])
        self.assertEqual(repos['a']['head'], _head(self.root / 'a'))
        self.assertEqual(repos['a']['files']['README.md']['backup'], 'README.md')
        self.assertIsNone(repos['b']['files']['README.md']['backup'])
        self.assertIn('Git backup budget exceeded', repos['b']['warnings'])
        outside = self.tmp_path / 'outside'
        outside.mkdir()
        (self.task / 'baseline_files/b').symlink_to(outside)
        repos, errors = subrepos.capture(self.root, ['a', 'b'], self.task, None)
        self.assertEqual(repos, {})
        self.assertEqual(errors, ['a: backup failed', 'b: backup failed'])
        self.assertEqual(list(outside.iterdir()), [])

    def test_git_identity_detects_same_path_replacement(self):
        repo = self.root / 'a'
        _make_repo(repo)
        first, errors = subrepos.capture(self.root, ['a'], None, None)
        self.assertEqual(errors, [])
        (repo / '.git').rename(self.tmp_path / 'old_git')
        _git(repo, 'init', '-q')
        second, errors = subrepos.capture(self.root, ['a'], None, None)
        self.assertEqual(errors, [])
        self.assertNotEqual(first['a']['git_identity'], second['a']['git_identity'])
        repo.rename(self.tmp_path / 'old_repo')
        _make_repo(repo)
        third, errors = subrepos.capture(self.root, ['a'], None, None)
        self.assertEqual(errors, [])
        self.assertNotEqual(third['a']['git_identity'], second['a']['git_identity'])
        self.assertNotEqual(third['a']['git_identity'], first['a']['git_identity'])

    def test_root_validation(self):
        repos, errors = subrepos.capture(Path('relative'), ['a'], None, None)
        self.assertEqual(repos, {})
        self.assertEqual(errors, ['root must be absolute'])
        repos, errors = subrepos.capture(self.tmp_path / 'nope', ['a'], None, None)
        self.assertEqual(repos, {})
        self.assertEqual(errors, ['root is not a directory'])


if __name__ == '__main__':
    unittest.main()
