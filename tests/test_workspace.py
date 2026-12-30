from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest import mock

if __package__:
    from .support import DispatchTestBase, _git, _init_git_repo
else:
    from support import DispatchTestBase, _git, _init_git_repo
from dispatch_lib import workspace
from dispatch_lib.workspace import compare_snapshots, matches_scope, observe_workspace, render_diff, snapshot_freshness


class TestScopeMatching(unittest.TestCase):
    def test_glob_depth_and_anchor(self):
        self.assertTrue(matches_scope('src/foo.py', ['src/*.py']))
        self.assertFalse(matches_scope('src/sub/foo.py', ['src/*.py']))
        self.assertTrue(matches_scope('src/a.py', ['src/**/*.py']))
        self.assertTrue(matches_scope('src/x/y/a.py', ['src/**/*.py']))
        self.assertFalse(matches_scope('other/a.py', ['src/**/*.py']))
        self.assertTrue(matches_scope('pkg/sub/test_app.py', ['test_*.py']))
        self.assertTrue(matches_scope('test_app.py', ['./test_*.py']))
        self.assertFalse(matches_scope('pkg/test_app.py', ['./test_*.py']))
        self.assertTrue(matches_scope('pkg/test_a.py', ['test_[a-c].py']))
        self.assertFalse(matches_scope('pkg/test_a.py', ['test_[!a-c].py']))
        self.assertTrue(matches_scope('src', ['src/**']))
        self.assertTrue(matches_scope('src/a/b', ['src/**']))

    def test_subdir_cwd_prefix_no_double_prefix_ambiguity(self):
        self.assertFalse(matches_scope('app/main.py', ['app/main.py'], cwd_prefix='app'))
        self.assertTrue(matches_scope('app/app/main.py', ['app/main.py'], cwd_prefix='app'))
        self.assertTrue(matches_scope('app/main.py', ['main.py'], cwd_prefix='app'))
        self.assertFalse(matches_scope('other/main.py', ['.'], cwd_prefix='app'))

    def test_directory_glob_and_invalid_patterns(self):
        self.assertTrue(matches_scope('foobar', ['foo*/']))
        self.assertTrue(matches_scope('foobar/a', ['foo*/']))
        self.assertFalse(matches_scope('nested/foobar/a', ['foo*/']))
        self.assertTrue(matches_scope('nested/foobar', ['nested/foo*/']))
        self.assertFalse(matches_scope('README.md', ['*/']))
        self.assertTrue(matches_scope('docs/a.md', ['*/']))
        self.assertTrue(matches_scope('docs/sub/a.md', ['docs/*/']))
        self.assertFalse(matches_scope('docs/a.md', ['docs/*/']))
        for pattern in ('docs/[z-a].md', '/app/*.py', 'app/../etc', '..\\etc'):
            with self.subTest(pattern=pattern), self.assertRaises(SystemExit):
                workspace.validate_scope_patterns([pattern])


class TestWorkspace(DispatchTestBase):
    def setUp(self):
        super().setUp()
        self.root = self.tmp_path / 'workspace'
        self.root.mkdir()
        self.task = self.tmp_path / 'task'

    def test_metadata_changes_and_freshness_in_git_and_non_git(self):
        target = self.root / 'pending'
        for git in (False, True):
            if git:
                _init_git_repo(self.root)
            target.write_text('symlink:relative')
            target.chmod(0o644)
            before = observe_workspace(self.root, self.task)
            self.assertEqual(snapshot_freshness(before, observe_workspace(self.root)), 'fresh')
            target.chmod(0o755)
            after = observe_workspace(self.root)
            self.assertTrue(after['files']['pending']['is_exec'])
            self.assertEqual(compare_snapshots(before, after)['modified_files'], ['pending'])
            self.assertEqual(snapshot_freshness(before, after), 'stale')
            target.unlink()
            target.symlink_to('relative')
            link = observe_workspace(self.root)
            self.assertEqual(link['files']['pending']['file_type'], 'symlink')
            self.assertEqual(compare_snapshots(after, link)['modified_files'], ['pending'])
            target.unlink()

    def test_plain_metadata_only_file_uses_size_and_mtime(self):
        self.assertEqual(workspace.MAX_FILES, 2000)
        self.assertEqual(workspace.MAX_HASH_FILE_BYTES, 10 * 1024 * 1024)
        self.assertEqual(workspace.MAX_HASH_TOTAL_BYTES, 100 * 1024 * 1024)
        target = self.root / 'large'
        target.write_text('abcdef')
        with mock.patch.object(workspace, 'MAX_HASH_FILE_BYTES', 5), \
                mock.patch.object(workspace, 'sha256_file') as sha256:
            before = observe_workspace(self.root, self.task)
            old = before['files']['large']
            self.assertEqual(old['fingerprint_kind'], 'metadata')
            self.assertTrue(old['hash_skipped'])
            self.assertEqual(old['size'], 6)
            self.assertEqual(before['coverage'], 'full')
            self.assertEqual(snapshot_freshness(before, before), 'unknown')
            os.utime(target, ns=(old['mtime_ns'], old['mtime_ns'] + 1_000_000_000))
            after = observe_workspace(self.root)
            self.assertEqual(compare_snapshots(before, after)['modified_files'], ['large'])
            sha256.assert_not_called()
        self.assertFalse(self.task.exists())

    def test_plain_partial_coverage_never_infers_missing_paths(self):
        for name in ('b', 'c'):
            (self.root / name).write_text('initial')
        full = observe_workspace(self.root)
        (self.root / 'a').write_text('added')
        (self.root / 'b').write_text('updated')
        for budget, limit, budget_reason in [('MAX_FILES', 2, 'file_limit_exceeded'),
                                             ('MAX_HASH_TOTAL_BYTES', 12, 'hash_budget_exceeded')]:
            with mock.patch.object(workspace, budget, limit):
                partial = observe_workspace(self.root)
            self.assertEqual(partial['coverage'], 'partial')
            self.assertEqual(sorted(partial['files']), ['a', 'b'])
            self.assertEqual(snapshot_freshness(partial, full), 'unknown')
            with mock.patch.object(Path, 'lstat', side_effect=AssertionError('unexpected disk recheck')):
                forward = compare_snapshots(full, partial)
                reverse = compare_snapshots(partial, full)
            self.assertEqual(forward['added_files'], ['a'])
            self.assertEqual(forward['modified_files'], ['b'])
            self.assertEqual(forward['deleted_files'], [])
            self.assertEqual(reverse['added_files'], [])
            self.assertEqual(reverse['deleted_files'], ['a'])
            self.assertEqual(reverse['coverage'], 'partial')
            self.assertEqual(forward['audit_reasons'], [budget_reason])
            self.assertEqual(reverse['audit_reasons'], [budget_reason])

    def test_plain_audit_reasons_distinguish_large_unreadable_and_special(self):
        (self.root / 'large').write_text('0123456789')
        (self.root / 'unreadable').write_text('abc')
        os.mkfifo(self.root / 'pipe')
        real_hash = workspace.sha256_file

        def fake_hash(path, *, root=None):
            return None if path.name == 'unreadable' else real_hash(path, root=root)

        with mock.patch.object(workspace, 'MAX_HASH_FILE_BYTES', 5), \
                mock.patch.object(workspace, 'sha256_file', side_effect=fake_hash):
            snapshot = observe_workspace(self.root)
        self.assertEqual(snapshot['coverage'], 'full')
        self.assertTrue(snapshot['hash_skipped'])
        self.assertCountEqual(snapshot['audit_reasons'],
                              ['large_file_hash_skipped', 'read_failed', 'hash_unavailable'])
        self.assertEqual(len(snapshot['audit_reasons']), 3)
        self.assertNotIn('file_limit', snapshot)
        for name in ('large', 'unreadable', 'pipe'):
            self.assertTrue(snapshot['files'][name]['hash_skipped'])
            self.assertIsNone(snapshot['files'][name]['sha256'])
        self.assertEqual(snapshot['warnings'],
                         ['Some content hashes unavailable; metadata alone cannot establish freshness.'])

    def test_plain_file_limit_records_reason_value_and_legacy_snapshots(self):
        for name in ('a', 'b', 'c'):
            (self.root / name).write_text('x')
        clean = observe_workspace(self.root)
        self.assertNotIn('audit_reasons', clean)
        self.assertNotIn('file_limit', clean)
        with mock.patch.object(workspace, 'MAX_FILES', 2):
            partial = observe_workspace(self.root)
        self.assertEqual(partial['coverage'], 'partial')
        self.assertFalse(partial['hash_skipped'])
        self.assertEqual(partial['audit_reasons'], ['file_limit_exceeded'])
        self.assertEqual(partial['file_limit'], 2)
        self.assertIn('File limit exceeded (2)', partial['warnings'])
        for before, after in ((clean, partial), (partial, clean), (partial, partial)):
            delta = compare_snapshots(before, after)
            self.assertEqual(delta['audit_reasons'], ['file_limit_exceeded'])
            self.assertEqual(delta['file_limit'], 2)
            self.assertEqual(delta['coverage'], 'partial')
        self.assertEqual(snapshot_freshness(partial, partial), 'unknown')
        clean_delta = compare_snapshots(clean, clean)
        self.assertEqual(clean_delta['audit_reasons'], [])
        self.assertNotIn('file_limit', clean_delta)
        self.assertNotIn('audit_reasons', workspace.WorkspaceSnapshot.__required_keys__)
        self.assertNotIn('file_limit', workspace.WorkspaceSnapshot.__required_keys__)

    def test_plain_hash_budget_and_scan_failures_record_structured_reasons(self):
        (self.root / 'a').write_text('abc')
        (self.root / 'b').write_text('def')
        with mock.patch.object(workspace, 'MAX_HASH_TOTAL_BYTES', 5):
            budget = observe_workspace(self.root)
        self.assertEqual(budget['coverage'], 'partial')
        self.assertTrue(budget['hash_skipped'])
        self.assertEqual(budget['audit_reasons'], ['hash_budget_exceeded'])
        self.assertNotIn('file_limit', budget)
        self.assertEqual(list(budget['files']), ['a'])
        self.assertIn('Hash budget exceeded (5 bytes)', budget['warnings'])

        (self.root / 'bad').write_text('bad')
        (self.root / 'sub').mkdir()
        (self.root / 'sub' / 'child').write_text('child')
        iterdir, lstat = Path.iterdir, Path.lstat

        def broken_iterdir(path):
            if path.name == 'sub':
                raise PermissionError('denied dir')
            return iterdir(path)

        def broken_lstat(path, *args, **kwargs):
            if path.name == 'bad':
                raise PermissionError('denied file')
            return lstat(path, *args, **kwargs)

        with mock.patch.object(Path, 'iterdir', broken_iterdir), \
                mock.patch.object(Path, 'lstat', broken_lstat):
            scanned = observe_workspace(self.root)
        self.assertEqual(scanned['coverage'], 'partial')
        self.assertFalse(scanned['hash_skipped'])
        self.assertEqual(scanned['audit_reasons'], ['scan_failed'])
        self.assertEqual(sorted(scanned['files']), ['a', 'b'])
        warnings = ' '.join(scanned['warnings'])
        self.assertIn('Cannot inspect bad', warnings)
        self.assertIn('Cannot scan', warnings)

    def test_compare_snapshots_merges_reasons_dedupes_and_accepts_legacy_snapshots(self):
        (self.root / 'large').write_text('0123456789')
        (self.root / 'other').write_text('ab')
        real_hash = workspace.sha256_file

        def failing_hash(path, *, root=None):
            return None if path.name == 'other' else real_hash(path, root=root)

        with mock.patch.object(workspace, 'MAX_HASH_FILE_BYTES', 5):
            before = observe_workspace(self.root)
            with mock.patch.object(workspace, 'sha256_file', side_effect=failing_hash):
                after = observe_workspace(self.root)
        self.assertEqual(before['audit_reasons'], ['large_file_hash_skipped'])
        self.assertCountEqual(after['audit_reasons'], ['large_file_hash_skipped', 'read_failed'])
        for first, second in ((before, after), (after, before), (after, after)):
            delta = compare_snapshots(first, second)
            self.assertEqual(len(delta['audit_reasons']), 2)
            self.assertCountEqual(delta['audit_reasons'],
                                  ['large_file_hash_skipped', 'read_failed'])
            self.assertNotIn('file_limit', delta)
        legacy_before = {key: value for key, value in before.items() if key != 'audit_reasons'}
        legacy_after = {key: value for key, value in after.items() if key != 'audit_reasons'}
        self.assertEqual(compare_snapshots(legacy_before, legacy_after)['audit_reasons'], [])
        malformed = dict(legacy_after, audit_reasons=[{}], file_limit='invalid')
        delta = compare_snapshots(legacy_before, malformed)
        self.assertEqual(delta['audit_reasons'], ['unknown'])
        self.assertNotIn('file_limit', delta)
        audited_path = self.tmp_path / 'audited.json'
        legacy_path = self.tmp_path / 'legacy.json'
        audited_path.write_text(json.dumps(before, ensure_ascii=False), encoding='utf-8')
        legacy_path.write_text(json.dumps(legacy_before, ensure_ascii=False), encoding='utf-8')
        self.assertEqual(workspace.read_snapshot(str(audited_path)), before)
        self.assertEqual(workspace.read_snapshot(str(legacy_path)), legacy_before)

    def test_plain_ignored_directories_symlinks_and_sensitive_preview(self):
        build = self.root / 'nested/build'
        build.mkdir(parents=True)
        (build / 'artifact').write_text('ignored')
        (self.root / 'link').symlink_to(build, target_is_directory=True)
        before = observe_workspace(self.root)
        self.assertEqual(list(before['files']), ['link'])
        (self.root / 'api.key').write_text('PLAIN-KEY')
        (self.root / 'file').write_text('public')
        after = observe_workspace(self.root)
        delta = compare_snapshots(before, after, ['file'])
        self.assertEqual(delta['out_of_scope_files'], ['api.key'])
        text = render_diff(before, after, delta)
        self.assertIn('public', text)
        self.assertNotIn('PLAIN-KEY', text)
        self.assertIn('sensitive file', text)

    def test_git_symlink_parent_skips_external_hash_backup_and_diff(self):
        _init_git_repo(self.root)
        (self.root / 'app/main.py').write_text('dirty')
        before = observe_workspace(self.root, self.task)
        outside = self.tmp_path / 'outside'
        (self.root / 'app').rename(outside)
        (outside / 'main.py').write_text('outside marker')
        (self.root / 'app').symlink_to(outside, target_is_directory=True)
        after = observe_workspace(self.root, self.tmp_path / 'second')
        entry = after['files']['app/main.py']
        self.assertIsNone(entry['sha256'])
        self.assertFalse(entry['exists'])
        self.assertIsNone(entry['backup'])
        delta = compare_snapshots(before, after)
        self.assertIn('app/main.py', delta['deleted_files'])
        self.assertNotIn('outside marker', render_diff(before, after, delta, self.task))

    def test_git_pre_dirty_hash_isolation_backup_and_subdir_scope(self):
        _init_git_repo(self.root)
        (self.root / 'README.md').write_text('pre-existing\n')
        app = self.root / 'app'
        (app / 'main.py').write_text('initial edits\n')
        before = observe_workspace(app, self.task)
        self.assertEqual(before['cwd_prefix'], 'app')
        (app / 'main.py').write_text('new edits\n')
        (app / 'broken').symlink_to('/nonexistent/target')
        (self.root / 'outside').write_text('out of scope')
        after = observe_workspace(app)
        delta = compare_snapshots(json.loads(json.dumps(before)), after, ['.'])
        self.assertEqual(delta['pre_dirty_untouched'], ['README.md'])
        self.assertEqual(delta['pre_dirty_touched'], ['app/main.py'])
        self.assertEqual(delta['out_of_scope_files'], ['outside'])
        text = render_diff(before, after, delta, self.task)
        self.assertNotIn('pre-existing', text)
        self.assertIn('-initial edits', text)
        self.assertIn('+new edits', text)
        self.assertIn('New symlink: app/broken -> /nonexistent/target', text)

    def test_git_status_skips_optional_headers_and_keeps_literal_filenames(self):
        _init_git_repo(self.root)
        _git(self.root, 'config', 'status.showStash', 'true')
        (self.root / 'README.md').write_text('temporary')
        _git(self.root, 'stash', 'push', '--quiet')
        (self.root / '# stash 1').touch()
        self.assertEqual(workspace.parse_git_status_porcelain(self.root), {'# stash 1': '??'})

    def test_replacing_staged_blob_with_unchanged_working_file_and_status(self):
        _init_git_repo(self.root)
        path = self.root / 'README.md'

        def staged(text):
            path.write_text(text)
            _git(self.root, 'add', 'README.md')
            path.write_text('same working copy')
            snapshot = observe_workspace(self.root)
            self.assertEqual(snapshot['files']['README.md']['status'], 'MM')
            return snapshot

        before = staged('first')
        self.assertEqual(snapshot_freshness(before, observe_workspace(self.root)), 'fresh')
        after = staged('replacement')
        delta = compare_snapshots(before, after, ['app/'])
        self.assertEqual(delta['pre_dirty_touched'], ['README.md'])
        self.assertEqual(delta['out_of_scope_files'], ['README.md'])
        self.assertEqual(snapshot_freshness(before, after), 'stale')
        text = render_diff(before, after, delta)
        self.assertIn('Index changed: README.md', text)
        self.assertNotIn('same working copy', text)
        self.assertNotIn('replacement', text)
        del before['files']['README.md']['index']
        self.assertEqual(compare_snapshots(before, after)['changed_files'], [])
        self.assertEqual(snapshot_freshness(before, after), 'unknown')

    def test_unstaging_with_unchanged_files_including_staged_deletion(self):
        _init_git_repo(self.root)
        name = ' spaced\nname\twith * '
        (self.root / name).write_text('new')
        _git(self.root, 'add', '--', name)
        _git(self.root, 'rm', '--cached', 'README.md')
        before = observe_workspace(self.root, self.task)
        _git(self.root, 'restore', '--staged', '--', '.')
        after = observe_workspace(self.root)
        delta = compare_snapshots(before, after)
        self.assertEqual(delta['pre_dirty_touched'], [name, 'README.md'])
        self.assertEqual(snapshot_freshness(before, after), 'stale')
        text = render_diff(before, after, delta, self.task)
        for path in (name, 'README.md'):
            self.assertIn(f'Index changed: {path}', text)
        self.assertNotIn('metadata change', text)

    def test_staged_diff_uses_literal_paths_and_omits_sensitive_and_duplicate_content(self):
        _init_git_repo(self.root)
        before = observe_workspace(self.root)
        for name, content in (('*.txt', b'selected\n'), ('file.txt', b'only once\n'),
                              ('.env', b'PRIVATE-KEY\n'), ('binary', b'\x00PRIVATE-BYTES')):
            (self.root / name).write_bytes(content)
        _git(self.root, 'add', '-A')
        for name in ('*.txt', '.env', 'binary'):
            (self.root / name).unlink()
        after = observe_workspace(self.root)
        text = render_diff(before, after, compare_snapshots(before, after))
        self.assertIn('Staged changes (index vs HEAD)', text)
        self.assertIn('+selected', text)
        self.assertEqual(text.count('+only once'), 1)
        self.assertIn('Binary files', text)
        self.assertIn('sensitive file', text)
        self.assertNotIn('PRIVATE-', text)

    def test_staging_existing_edits_uses_only_the_task_baseline(self):
        _init_git_repo(self.root)
        target = self.root / 'README.md'
        target.write_text('user edit\n')
        with mock.patch.object(workspace, 'MAX_BACKUP_BYTES', 1):
            unbacked = observe_workspace(self.root, self.task)
        backed = observe_workspace(self.root, self.task)
        target.write_text('user edit\nworker edit\n')
        _git(self.root, 'add', 'README.md')
        after = observe_workspace(self.root)
        for before in (unbacked, backed):
            text = render_diff(before, after, compare_snapshots(before, after), self.task)
            self.assertIn('Index changed: README.md', text)
            self.assertNotIn('+user edit', text)
            if before is unbacked:
                self.assertIn('diff unavailable', text)
                self.assertNotIn('user edit', text)
            else:
                self.assertIn('+worker edit', text)

    def test_file_to_directory_diff_cannot_reintroduce_skipped_children(self):
        _init_git_repo(self.root)
        before = observe_workspace(self.root)
        target = self.root / 'README.md'
        target.unlink()
        target.mkdir()
        (target / '.env').write_text('PRIVATE-KEY\n')
        (target / 'example').write_text('visible\n')
        _git(self.root, 'add', '-A')
        for restore in (False, True):
            if restore:
                (target / '.env').unlink()
                (target / 'example').unlink()
                target.rmdir()
                target.write_text('# Repo\n')
            after = observe_workspace(self.root)
            text = render_diff(before, after, compare_snapshots(before, after))
            self.assertIn('-# Repo', text)
            self.assertEqual(text.count('+visible'), 1)
            self.assertIn('sensitive file', text)
            self.assertNotIn('PRIVATE-KEY', text)

    def test_git_backup_cap_and_sensitive_files(self):
        _init_git_repo(self.root)
        for name in ('secrets.json', 'cert.key'):
            (self.root / name).write_text('PRIVATE-OLD')
        _git(self.root, 'add', '-A')
        _git(self.root, 'commit', '-m', 'tracked sensitive')
        for name in ('first', 'second'):
            (self.root / name).write_text('x' * 200)
        (self.root / '.env').write_text('PRIVATE-ENV')
        (self.root / 'link').symlink_to(self.root / '.env')
        with mock.patch.object(workspace, 'MAX_TOTAL_BACKUP_BYTES', 250):
            before = observe_workspace(self.root, self.task)
        self.assertEqual([name for name, entry in before['files'].items() if entry['backup']], ['first'])
        self.assertTrue(before['warnings'])
        (self.root / 'cert.key').unlink()
        for name in ('secrets.json', '.env', 'app/deploy.pem'):
            (self.root / name).write_text('PRIVATE-NEW')
        after = observe_workspace(self.root)
        text = render_diff(before, after, compare_snapshots(before, after), self.task)
        self.assertEqual(text.count('sensitive file'), 4)
        self.assertNotIn('PRIVATE-', text)

    def test_committed_rename_preserves_exact_paths_and_diff_errors(self):
        _init_git_repo(self.root)
        before = observe_workspace(self.root)
        special = ' name\nwith\ttabs '
        (self.root / 'README.md').rename(self.root / special)
        _git(self.root, 'add', '-A')
        _git(self.root, 'commit', '-m', 'rename')
        after = observe_workspace(self.root)
        delta = compare_snapshots(before, after)
        self.assertEqual(delta['changed_files'], [special, 'README.md'])
        self.assertEqual(delta['added_files'], [special])
        self.assertEqual(delta['deleted_files'], ['README.md'])
        self.assertEqual(snapshot_freshness(before, after), 'stale')
        with self.assertRaisesRegex(SystemExit, 'git diff failed'):
            compare_snapshots({**before, 'head': 'no-such-head'}, after)
        (self.root / 'README.md').write_text('recreated')
        _git(self.root, 'add', 'README.md')
        self.assertEqual(compare_snapshots(before, observe_workspace(self.root))['deleted_files'], [])

    def test_legacy_snapshot_identity_rejects_redirected_roots_and_prefixes(self):
        root = self.root.resolve()
        (root / 'app').mkdir()
        redirected = self.tmp_path.resolve() / 'redirected'
        redirected.symlink_to(root)
        (root / 'outside').symlink_to(self.state_home)
        current = dict(observe_workspace(root), cwd_prefix='app')
        for change in (dict(root=str(redirected)), dict(is_git=True), dict(cwd_prefix='outside'),
                       dict(cwd_prefix='../workspace/app'), dict(cwd_prefix=str(root / 'app'))):
            with self.subTest(change=change):
                old = dict(current, **change)
                self.assertEqual(snapshot_freshness(old, current), 'unknown')
                with self.assertRaisesRegex(SystemExit, 'Workspace identity changed'):
                    compare_snapshots(old, current)

    def test_non_utf8_diff_body_is_safe_for_review_and_paths_round_trip(self):
        _init_git_repo(self.root)
        before = observe_workspace(self.root)
        (self.root / 'README.md').write_bytes(b'not utf8: \xff\n')
        after = observe_workspace(self.root)
        delta = compare_snapshots(before, after)
        text, omitted = workspace.render_diff_for_review(before, after, delta)
        self.assertFalse(omitted)
        self.assertIn('+not utf8: \ufffd', text)
        text.encode('utf-8')
        # Simulate arbitrary Git path bytes even on filesystems that cannot create such names.
        raw = b'file-\xff\0'
        with mock.patch.object(subprocess, 'run', side_effect=lambda *a, **kw: subprocess.CompletedProcess(
                a, 0, stdout=raw, stderr=b'')):
            for option in ('--name-status', '--name-only'):
                names = workspace._git_diff(self.root, [option, '-z', 'HEAD', '--'])
                self.assertEqual(os.fsencode(names), raw)
            for parents in (set(), {'--name-only'}):
                patch = workspace._file_diff(self.root, 'HEAD', ['--name-only'], parents)
                self.assertEqual(patch, 'file-\ufffd\0')

    def test_review_budget_shifts_unused_bulk_allowance_to_code(self):
        _init_git_repo(self.root)
        for name in ('package-lock.json', 'app.js.map'):
            (self.root / name).write_text('old\n')
        _git(self.root, 'add', '-A')
        _git(self.root, 'commit', '-m', 'track generated files')
        before = observe_workspace(self.root)
        for name, marker in (('app/main.py', 'C'), ('package-lock.json', 'L'), ('app.js.map', 'M')):
            (self.root / name).write_text((marker * 80 + '\n') * 500)
        after = observe_workspace(self.root)
        text, omitted = workspace.render_diff_for_review(before, after, compare_snapshots(before, after),
                                                         max_chars=32_000)
        self.assertLessEqual(len(text), 32_000)
        self.assertGreater(text.count('C'), 22_000)
        for marker in ('L', 'M'):
            self.assertGreater(text.count(marker), 3_500)
            self.assertLessEqual(text.count(marker), 4_000)
        self.assertEqual(len(omitted), 3)

    def test_literal_git_diff_and_config_controls(self):
        self.assertIn(('-c', 'diff.submodule=short'), list(zip(workspace.DIFF_ARGS, workspace.DIFF_ARGS[1:])))
        _init_git_repo(self.root)
        for name in ('*.txt', 'other.txt'):
            (self.root / name).write_text('initial')
        _git(self.root, 'add', '-A')
        _git(self.root, 'commit', '-m', 'literal')
        for option, value in [('diff.noprefix', 'true'), ('color.diff', 'always'),
                              ('diff.mnemonicPrefix', 'true'), ('diff.external', 'no-such-program')]:
            _git(self.root, 'config', option, value)
        (self.root / 'other.txt').write_text('other marker')
        before = observe_workspace(self.root)
        (self.root / '*.txt').write_text('literal marker')
        after = observe_workspace(self.root)
        text = render_diff(before, after, compare_snapshots(before, after))
        self.assertIn('diff --git a/*.txt b/*.txt', text)
        self.assertIn('literal marker', text)
        self.assertNotIn('other marker', text)
        self.assertNotIn('\x1b', text)

    def test_unborn_staged_and_modified_then_first_commit(self):
        for algorithm in ('sha1', 'sha256'):
            repo = self.root / algorithm
            repo.mkdir()
            try:
                _git(repo, 'init', '--object-format=' + algorithm)
            except subprocess.CalledProcessError:
                self.skipTest('git lacks object format support')
            _git(repo, 'config', 'user.email', 'test@example.com')
            _git(repo, 'config', 'user.name', 'Test User')
            before = observe_workspace(repo)
            (repo / 'first').write_text('first line\n')
            (repo / 'second').write_text('second line\n')
            _git(repo, 'add', '-A')
            (repo / 'second').write_text('updated line\n')
            after = observe_workspace(repo)
            text = render_diff(before, after, compare_snapshots(before, after))
            self.assertEqual(text.count('+first line'), 1)
            self.assertIn('+updated line', text)
            self.assertIn('+second line', text)
            _git(repo, 'commit', '-am', 'first commit')
            self.assertEqual(compare_snapshots(before, observe_workspace(repo))['added_files'], ['first', 'second'])

    def test_git_hash_failure_and_timeout(self):
        _init_git_repo(self.root)
        (self.root / 'README.md').write_text('dirty')
        with mock.patch.object(workspace, 'sha256_file', return_value=None):
            before = observe_workspace(self.root)
            after = observe_workspace(self.root)
        self.assertEqual(compare_snapshots(before, after)['pre_dirty_touched'], ['README.md'])
        self.assertEqual(snapshot_freshness(before, after), 'unknown')
        with mock.patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired('git', 1)):
            with self.assertRaisesRegex(SystemExit, 'git status timed out'):
                workspace.parse_git_status_porcelain(self.root)

    def test_git_discovery_error_not_downgraded_to_plain(self):
        error = subprocess.CompletedProcess(['git'], 128, '', 'fatal: detected dubious ownership')
        with mock.patch.object(workspace, 'run_git', return_value=error):
            with self.assertRaisesRegex(SystemExit, 'dubious ownership'):
                observe_workspace(self.root)

    def test_untracked_ignored_omitted_but_tracked_visible(self):
        _init_git_repo(self.root)
        (self.root / '.gitignore').write_text('*.py\n')
        before = observe_workspace(self.root)
        (self.root / 'app/main.py').write_text('tracked')
        (self.root / 'app/other.py').write_text('ignored')
        after = observe_workspace(self.root)
        self.assertEqual(compare_snapshots(before, after)['changed_files'], ['app/main.py'])

    def test_preview_redacts_before_truncation(self):
        before = observe_workspace(self.root)
        (self.root / 'data').write_text('password="PRIVATE DATA"\n' + 'x' * 50)
        after = observe_workspace(self.root)
        with mock.patch.object(workspace, 'MAX_NEW_FILE_CHARS', 18):
            text = render_diff(before, after, compare_snapshots(before, after))
        self.assertNotIn('PRIVATE', text)
        self.assertIn('password=[REDACT', text)
        self.assertIn('[truncated]', text)
