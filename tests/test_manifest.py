from __future__ import annotations

import hashlib
import os
import unittest
from unittest import mock

if __package__:
    from .support import DispatchTestBase
else:
    from support import DispatchTestBase
from dispatch_lib import manifest, workspace


class TestManifest(DispatchTestBase):
    def setUp(self):
        super().setUp()
        self.root = self.tmp_path / 'parent'
        self.root.mkdir()
        self.outside = self.tmp_path / 'outside'
        self.outside.mkdir()

    def _snapshot(self, excluded=()):
        snapshot = {'files': {}, 'coverage': 'full', 'hash_skipped': False, 'warnings': []}
        manifest.scan(snapshot, self.root, set(excluded))
        return snapshot

    def test_skips_excluded_subrepos_ignored_dirs_and_keeps_order(self):
        (self.root / 'plain.txt').write_text('plain')
        (self.root / '.DS_Store').write_text('junk')
        (self.root / 'docs').mkdir()
        (self.root / 'docs' / 'guide.md').write_text('guide')
        (self.root / 'docs' / 'repo-a').mkdir()
        (self.root / 'docs' / 'repo-a' / 'nested.txt').write_text('nested')
        (self.root / 'node_modules').mkdir()
        (self.root / 'node_modules' / 'pkg.js').write_text('ignored')
        (self.root / 'repo-a').mkdir()
        (self.root / 'repo-a' / 'hidden.txt').write_text('hidden')
        (self.root / 'repo-b').mkdir()
        (self.root / 'repo-b' / 'other.txt').write_text('other')
        (self.root / 'sub').mkdir()
        (self.root / 'sub' / '.DS_Store').write_text('junk')
        (self.root / 'sub' / 'keep.txt').write_text('keep')

        snapshot = self._snapshot({'repo-a', 'repo-b'})

        self.assertEqual(list(snapshot['files']),
                         ['plain.txt', 'docs/guide.md', 'docs/repo-a/nested.txt', 'sub/keep.txt'])
        self.assertEqual(snapshot['coverage'], 'full')
        self.assertFalse(snapshot['hash_skipped'])
        self.assertEqual(snapshot['warnings'], [])
        self.assertNotIn('audit_reasons', snapshot)
        info = (self.root / 'plain.txt').lstat()
        self.assertEqual(snapshot['files']['plain.txt'], {
            'file_type': 'file', 'is_exec': False, 'exists': True,
            'sha256': hashlib.sha256(b'plain').hexdigest(),
            'fingerprint_kind': 'sha256', 'hash_skipped': False,
            'size': info.st_size, 'mtime_ns': info.st_mtime_ns,
        })

        minimal = {}
        manifest.scan(minimal, self.root, {'repo-a', 'repo-b'})
        self.assertEqual(list(minimal['files']), list(snapshot['files']))
        self.assertEqual(minimal['coverage'], 'full')
        self.assertFalse(minimal['hash_skipped'])
        self.assertEqual(minimal['warnings'], [])

    def test_hash_budget_keeps_inventory_and_full_coverage(self):
        (self.root / 'a').write_text('abc')
        (self.root / 'b').write_text('defg')
        (self.root / 'c').write_text('x')
        (self.root / 'sub').mkdir()
        (self.root / 'sub' / 'd').write_text('yz')
        with mock.patch.object(workspace, 'MAX_HASH_TOTAL_BYTES', 5):
            snapshot = self._snapshot()

        self.assertEqual(list(snapshot['files']), ['a', 'b', 'c', 'sub/d'])
        self.assertEqual(snapshot['coverage'], 'full')
        self.assertTrue(snapshot['hash_skipped'])
        self.assertEqual(snapshot['audit_reasons'], ['hash_budget_exceeded'])
        self.assertEqual(snapshot['warnings'], ['Hash budget exceeded (5 bytes)'])
        self.assertNotIn('file_limit', snapshot)
        for rel in ('a', 'b', 'c', 'sub/d'):
            entry = snapshot['files'][rel]
            info = (self.root / rel).lstat()
            self.assertEqual(entry['size'], info.st_size)
            self.assertEqual(entry['mtime_ns'], info.st_mtime_ns)
        for rel, content in (('a', b'abc'), ('c', b'x')):
            entry = snapshot['files'][rel]
            self.assertEqual(entry['sha256'], hashlib.sha256(content).hexdigest())
            self.assertFalse(entry['hash_skipped'])
        for rel in ('b', 'sub/d'):
            entry = snapshot['files'][rel]
            self.assertIsNone(entry['sha256'])
            self.assertEqual(entry['fingerprint_kind'], 'metadata')
            self.assertTrue(entry['hash_skipped'])

    def test_large_file_skips_hash_without_reading(self):
        (self.root / 'large').write_text('0123456789')
        (self.root / 'small').write_text('ab')
        real_open = os.open

        def guarded_open(path, flags, mode=0o777, *, dir_fd=None):
            if path == 'large' and not flags & os.O_DIRECTORY:
                raise AssertionError('large file must not be read')
            return real_open(path, flags, mode, dir_fd=dir_fd)

        with mock.patch.object(workspace, 'MAX_HASH_FILE_BYTES', 5), \
                mock.patch.object(os, 'open', side_effect=guarded_open):
            snapshot = self._snapshot()

        self.assertEqual(snapshot['coverage'], 'full')
        self.assertTrue(snapshot['hash_skipped'])
        self.assertEqual(snapshot['audit_reasons'], ['large_file_hash_skipped'])
        self.assertEqual(snapshot['warnings'], [])
        large = snapshot['files']['large']
        info = (self.root / 'large').lstat()
        self.assertIsNone(large['sha256'])
        self.assertEqual(large['fingerprint_kind'], 'metadata')
        self.assertTrue(large['hash_skipped'])
        self.assertEqual((large['size'], large['mtime_ns']), (info.st_size, info.st_mtime_ns))
        small = snapshot['files']['small']
        self.assertEqual(small['sha256'], hashlib.sha256(b'ab').hexdigest())
        self.assertFalse(small['hash_skipped'])
        self.assertEqual(small['size'], 2)

    def test_symlinks_hash_link_text_only_including_broken_and_unicode(self):
        (self.root / 'target.txt').write_text('content')
        (self.outside / 'secret.txt').write_text('outside marker')
        (self.root / 'link').symlink_to('target.txt')
        (self.root / 'broken').symlink_to('missing-target')
        (self.root / 'unicode').symlink_to('目标.txt')
        (self.root / 'dir-link').symlink_to(self.outside, target_is_directory=True)

        snapshot = self._snapshot()

        self.assertEqual(snapshot['coverage'], 'full')
        self.assertFalse(snapshot['hash_skipped'])
        self.assertNotIn('audit_reasons', snapshot)
        self.assertEqual(snapshot['warnings'], [])
        self.assertNotIn('dir-link/secret.txt', snapshot['files'])
        self.assertNotIn('secret.txt', snapshot['files'])
        for name, target in (('link', 'target.txt'), ('broken', 'missing-target'),
                             ('unicode', '目标.txt'), ('dir-link', str(self.outside))):
            entry = snapshot['files'][name]
            info = (self.root / name).lstat()
            self.assertEqual(entry['file_type'], 'symlink')
            self.assertEqual(entry['sha256'],
                             hashlib.sha256(os.fsencode('symlink:' + target)).hexdigest())
            self.assertEqual(entry['fingerprint_kind'], 'sha256')
            self.assertFalse(entry['hash_skipped'])
            self.assertTrue(entry['exists'])
            self.assertEqual((entry['size'], entry['mtime_ns']), (info.st_size, info.st_mtime_ns))
        self.assertEqual(snapshot['files']['target.txt']['sha256'],
                         hashlib.sha256(b'content').hexdigest())

    def test_read_failure_special_file_and_swap_do_not_block(self):
        (self.root / 'denied').write_text('abc')
        (self.root / 'ok').write_text('ok')
        os.mkfifo(self.root / 'pipe')
        (self.root / 'swap').write_text('xyz')
        swap_info = (self.root / 'swap').lstat()
        real_open = os.open

        def flaky_open(path, flags, mode=0o777, *, dir_fd=None):
            if dir_fd is not None and not flags & os.O_DIRECTORY:
                if path == 'denied':
                    raise PermissionError('denied file')
                if path == 'swap':
                    os.unlink(self.root / 'swap')
                    os.mkfifo(self.root / 'swap')
                if path == 'pipe':
                    raise AssertionError('special file must not be opened')
            return real_open(path, flags, mode, dir_fd=dir_fd)

        with mock.patch.object(os, 'open', side_effect=flaky_open):
            snapshot = self._snapshot()

        self.assertEqual(list(snapshot['files']), ['denied', 'ok', 'pipe', 'swap'])
        self.assertEqual(snapshot['coverage'], 'full')
        self.assertTrue(snapshot['hash_skipped'])
        self.assertCountEqual(snapshot['audit_reasons'], ['read_failed', 'hash_unavailable'])
        self.assertEqual(snapshot['warnings'], [])
        for name, size in (('denied', 3), ('swap', 3)):
            entry = snapshot['files'][name]
            expected = swap_info if name == 'swap' else (self.root / name).lstat()
            self.assertIsNone(entry['sha256'])
            self.assertEqual(entry['fingerprint_kind'], 'metadata')
            self.assertTrue(entry['hash_skipped'])
            self.assertEqual(entry['size'], size)
            self.assertEqual(entry['mtime_ns'], expected.st_mtime_ns)
        pipe = snapshot['files']['pipe']
        self.assertEqual(pipe['file_type'], 'special')
        self.assertIsNone(pipe['sha256'])
        self.assertTrue(pipe['hash_skipped'])
        self.assertIsInstance(pipe['size'], int)
        self.assertIsInstance(pipe['mtime_ns'], int)
        ok = snapshot['files']['ok']
        self.assertEqual(ok['sha256'], hashlib.sha256(b'ok').hexdigest())
        self.assertFalse(ok['hash_skipped'])
        self.assertEqual(ok['size'], 2)

    def test_parent_directory_replacement_is_not_followed(self):
        (self.root / 'keep.txt').write_text('keep')
        (self.root / 'sub').mkdir()
        (self.root / 'sub' / 'inside.txt').write_text('inside')
        (self.outside / 'secret.txt').write_text('outside marker')
        real_stat = os.stat
        replaced = False

        def replacing_stat(path, *args, **kwargs):
            nonlocal replaced
            result = real_stat(path, *args, **kwargs)
            if (not replaced and path == 'sub' and kwargs.get('dir_fd') is not None
                    and kwargs.get('follow_symlinks') is False):
                replaced = True
                os.rename(self.root / 'sub', self.tmp_path / 'moved_sub')
                (self.root / 'sub').symlink_to(self.outside, target_is_directory=True)
            return result

        with mock.patch.object(os, 'stat', side_effect=replacing_stat):
            snapshot = self._snapshot()

        self.assertTrue(replaced)
        self.assertEqual(snapshot['coverage'], 'partial')
        self.assertEqual(snapshot['audit_reasons'], ['scan_failed'])
        self.assertEqual(list(snapshot['files']), ['keep.txt'])
        self.assertTrue(any(f'Cannot scan {self.root / "sub"}' in warning
                            for warning in snapshot['warnings']))

    def test_directory_open_and_inspect_failures_are_recorded(self):
        (self.root / 'bad').write_text('bad')
        (self.root / 'locked').mkdir()
        (self.root / 'locked' / 'inside.txt').write_text('inside')
        (self.root / 'visible.txt').write_text('visible')
        real_open, real_stat = os.open, os.stat

        def locked_open(path, flags, mode=0o777, *, dir_fd=None):
            if path == 'locked' and flags & os.O_DIRECTORY:
                raise PermissionError('denied dir')
            return real_open(path, flags, mode, dir_fd=dir_fd)

        def broken_stat(path, *args, **kwargs):
            if (path == 'bad' and kwargs.get('dir_fd') is not None
                    and kwargs.get('follow_symlinks') is False):
                raise PermissionError('denied file')
            return real_stat(path, *args, **kwargs)

        with mock.patch.object(os, 'open', side_effect=locked_open), \
                mock.patch.object(os, 'stat', side_effect=broken_stat):
            snapshot = self._snapshot()

        self.assertEqual(snapshot['coverage'], 'partial')
        self.assertFalse(snapshot['hash_skipped'])
        self.assertEqual(snapshot['audit_reasons'], ['scan_failed'])
        self.assertEqual(list(snapshot['files']), ['visible.txt'])
        warnings = ' '.join(snapshot['warnings'])
        self.assertIn(f'Cannot scan {self.root / "locked"}: denied dir', warnings)
        self.assertIn('Cannot inspect bad: denied file', warnings)

    def test_file_limit_truncates_only_after_exceeding_limit(self):
        for name in ('a', 'b', 'c'):
            (self.root / name).write_text(name)
        with mock.patch.object(workspace, 'MAX_FILES', 3):
            exact = self._snapshot()
        self.assertEqual(list(exact['files']), ['a', 'b', 'c'])
        self.assertEqual(exact['coverage'], 'full')
        self.assertFalse(exact['hash_skipped'])
        self.assertNotIn('file_limit', exact)
        self.assertNotIn('audit_reasons', exact)
        self.assertEqual(exact['warnings'], [])

        with mock.patch.object(workspace, 'MAX_FILES', 2):
            limited = self._snapshot()
        self.assertEqual(list(limited['files']), ['a', 'b'])
        self.assertEqual(limited['coverage'], 'partial')
        self.assertFalse(limited['hash_skipped'])
        self.assertEqual(limited['file_limit'], 2)
        self.assertEqual(limited['audit_reasons'], ['file_limit_exceeded'])
        self.assertEqual(limited['warnings'], ['File limit exceeded (2)'])
        self.assertEqual(limited['files']['a']['sha256'], hashlib.sha256(b'a').hexdigest())

    def test_missing_root_is_reported(self):
        missing = self.tmp_path / 'missing'
        snapshot = {'files': {}, 'coverage': 'full', 'hash_skipped': False, 'warnings': []}
        manifest.scan(snapshot, missing, set())
        self.assertEqual(snapshot['files'], {})
        self.assertEqual(snapshot['coverage'], 'partial')
        self.assertFalse(snapshot['hash_skipped'])
        self.assertEqual(snapshot['audit_reasons'], ['scan_failed'])
        self.assertTrue(any(warning.startswith(f'Cannot scan {missing}:')
                            for warning in snapshot['warnings']))


if __name__ == '__main__':
    unittest.main()
