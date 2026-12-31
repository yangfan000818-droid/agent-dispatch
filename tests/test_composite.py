from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from unittest import mock

if __package__:
    from .support import DispatchTestBase, _git, _init_git_repo
else:
    from support import DispatchTestBase, _git, _init_git_repo
from dispatch_lib import board, cli, reporting, state, workspace, worktree


class CompositeTests(DispatchTestBase):
    def setUp(self):
        super().setUp()
        self.root = self.tmp_path / 'parent'
        self.repo = self.root / 'child'
        self.repo.mkdir(parents=True)
        _init_git_repo(self.repo)
        self.parser = cli.build_parser()

    def command(self, *argv):
        args = self.parser.parse_args(argv)
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            args.func(args)
        return out.getvalue()

    def test_version_pinned_and_ancestor_reservations(self):
        summary = self._run_init(self.root)
        self.assertEqual(summary['state_version'], 3)
        task = state.load_state('t1')
        task['main_session_id'] = 'owner'
        state.save_state(task)
        for target in (self.repo, self.root, self.root.parent):
            self.assertIn('task t1', state.workspace_conflict(target, 'other'))
        self.assertIsNone(state.workspace_conflict(self.repo, 'owner'))
        with mock.patch.object(workspace, 'run_git', side_effect=AssertionError):
            board = json.loads(self.command('board', '--json', '--session', 'owner'))
            self.assertEqual(board['tasks'][0]['task_id'], 't1')
        with self.assertRaises(ValueError):
            state.validate_state(dict(task, state_version=2), 't1')
        future = dict(task, state_version=4)
        path = state.task_dir_for('t1') / 'state.json'
        path.write_text(json.dumps(future))
        self.assertIn('task t1', state.workspace_conflict(self.repo, 'other'))
        with self.assertRaisesRegex(SystemExit, 'unsupported'):
            state.load_state('t1')
        path.write_text(json.dumps(dict(future, session_finished_round=0)))
        self.assertIsNone(state.workspace_conflict(self.repo, 'other'))

    def test_v2_and_isolation_keep_plain_strategy(self):
        empty = self.tmp_path / 'legacy'
        empty.mkdir(mode=0o700)
        self.assertEqual(self._run_init(empty)['state_version'], 2)
        self.repo.rename(empty / 'child')
        task = state.load_state('t1')
        current, delta = reporting.observe(task)
        self.assertNotIn('subrepos', current)
        self.assertIn('child/README.md', delta['added_files'])
        isolated = json.loads(self.command('init', '--task-id', 'iso', '--cwd', str(empty),
                                           '--git-isolated', '--title', 'iso', '--spec', 'test'))
        self.assertEqual(isolated['state_version'], 2)
        self.assertNotIn('subrepos', state.load_state('iso')['baseline'])
        self.assertEqual(self._run_init(empty / 'child', task_id='single')['state_version'], 2)

    def test_staging_dirty_backups_and_review_paths(self):
        file = self.repo / 'README.md'
        file.write_text('prior edits\n')
        self._run_init(self.root, scope='child/README.md')
        task = state.load_state('t1')
        file.write_text('new edits\n')
        _git(self.repo, 'add', 'README.md')
        (self.repo / '.env').write_text('do not preview')
        (self.root / 'extra').write_text('plain')
        first, delta = reporting.observe(task)
        self.assertEqual(delta['pre_dirty_touched'], ['child/README.md'])
        self.assertEqual(delta['out_of_scope_files'], ['child/.env', 'extra'])
        patch = self.command('diff', 't1')
        review, omitted = workspace.render_diff_for_review(
            task['baseline'], first, delta, state.task_dir_for('t1'))
        self.assertEqual(omitted, [])
        for text in (patch, review):
            self.assertIn('child/README.md', text)
            self.assertIn('-prior edits', text)
            self.assertIn('+new edits', text)
            self.assertNotIn('do not preview', text)
            self.assertIn('extra', text)
        _git(self.repo, 'reset', '--quiet', 'HEAD', '--', 'README.md')
        second, _ = reporting.observe(task)
        self.assertEqual(workspace.compare_snapshots(first, second)['changed_files'], ['child/README.md'])
        self.assertEqual(workspace.snapshot_freshness(first, second), 'stale')
        self.assertNotEqual(worktree.observation_digest(first), worktree.observation_digest(second))

    def test_clean_head_change_and_same_head_replacement(self):
        self._run_init(self.root)
        task = state.load_state('t1')
        _git(self.repo, 'commit', '--allow-empty', '-m', 'empty')
        before, delta = reporting.observe(task)
        self.assertTrue(delta['head_changed'])
        self.assertEqual(delta['changed_files'], ['child'])
        self.assertIn('HEAD', self.command('diff', 't1'))
        self.assertEqual(workspace.snapshot_freshness(task['baseline'], before), 'stale')
        self.repo.rename(self.tmp_path / 'original')
        _git(self.root, 'clone', '--local', str(self.tmp_path / 'original'), 'child')
        with mock.patch.object(workspace, '_committed_changes', side_effect=AssertionError):
            after, delta = reporting.observe(task)
        self.assertEqual(delta['coverage'], 'partial')
        self.assertIn('child', delta['changed_files'])
        self.assertEqual(workspace.snapshot_freshness(before, after), 'stale')
        self.assertIsNone(worktree.observation_digest(after))
        self.repo.rename(self.tmp_path / 'moved')
        after, delta = reporting.observe(task)
        self.assertEqual(after['subrepos'], {})
        self.assertIn('child', delta['deleted_files'])
        with self.assertRaisesRegex(SystemExit, 'incomplete'):
            self.command('finalize', 't1', '--decision', 'accepted', '--evidence', 'changed')

    def test_submodule_readonly_reconcile_and_finalization(self):
        source = self.tmp_path / 'source'
        source.mkdir()
        _init_git_repo(source)
        _git(self.repo, '-c', 'protocol.file.allow=always', 'submodule', 'add', str(source), 'dep')
        _git(self.repo, 'commit', '-am', 'add dependency')
        _git(self.repo, 'config', 'submodule.dep.ignore', 'all')
        self._run_init(self.root, scope='child/app')
        self.command('verify', 't1', '--readonly', '--cmd', 'true')
        self.command('finalize', 't1', '--decision', 'accepted', '--evidence', 'clean')
        status = json.loads(self.command('status', 't1', '--refresh'))
        self.assertEqual(status['finalization']['freshness'], 'fresh')
        (self.repo / 'dep/app/main.py').write_text('changed\n')
        stale = json.loads(self.command('status', 't1', '--refresh'))
        self.assertEqual(stale['finalization']['freshness'], 'stale')
        self.assertEqual(stale['evidence_summary']['verify']['freshness'], 'stale')
        path = 'child/dep/app/main.py'
        self.assertEqual(stale['current_changed_files'], [path])
        self.assertIn(path, self.command('diff', 't1'))
        self.command('verify', 't1', '--readonly', '--cmd', 'echo again >> child/dep/app/main.py')
        task = state.load_state('t1')
        record = task['rounds'][-1]
        for key in ('touched_files', 'out_of_scope_files', 'unexpected_edits'):
            self.assertEqual(record['observation'][key], [path])
        self.assertTrue(record['observation']['audit_complete'])
        original_head = record['head']
        record.update(status='running', outcome=None)
        state.save_state(task)
        (self.repo / 'dep/note').write_text('during recovery')
        self.command('reconcile', 't1', '--confirm-stopped')
        recovered = state.load_state('t1')['rounds'][-1]
        self.assertNotEqual(recovered['head'], original_head)
        self.assertIn('child/dep/note', recovered['observation']['unexpected_edits'])
        self.assertFalse(recovered['observation']['audit_complete'])

    def test_budget_shift_preserves_inventory_without_false_edits(self):
        (self.root / 'a').write_text('a')
        (self.root / 'b').write_text('unchanged')
        self._run_init(self.root)
        task = state.load_state('t1')
        (self.root / 'a').write_text('bigger')
        with mock.patch.object(workspace, 'MAX_HASH_TOTAL_BYTES', 10):
            current, delta = reporting.observe(task)
        self.assertEqual(delta['coverage'], 'full')
        self.assertTrue(delta['hash_skipped'])
        self.assertEqual(delta['changed_files'], ['a'])
        self.assertEqual(workspace.compare_snapshots(current, task['baseline'])['changed_files'], ['a'])
        self.assertIsNone(worktree.observation_digest(current))
        self.assertEqual(workspace.snapshot_freshness(task['baseline'], current), 'unknown')
        observation = dict(delta, audit_complete=False, pre_snapshot='before', post_snapshot='after',
                           touched_files=delta['changed_files'], unexpected_edits=[])
        record = dict(role='work', status='completed', observation=observation, warnings=delta['warnings'],
                      policy={'readonly': False})
        self.assertEqual(board._round_audit(task, record).level, 'limited')

    def test_staged_gitlink_change_independent_of_checked_out_head(self):
        source = self.tmp_path / 'source'
        source.mkdir()
        initial = _init_git_repo(source)
        _git(source, 'commit', '--allow-empty', '-m', 'advance')
        _git(self.repo, '-c', 'protocol.file.allow=always', 'submodule', 'add', str(source), 'vendor/dep')
        _git(self.repo, 'commit', '-am', 'add dependency')
        self._run_init(self.root)
        task = state.load_state('t1')
        _git(self.repo, 'update-index', '--cacheinfo', f'160000,{initial},vendor/dep')
        after, delta = reporting.observe(task)
        self.assertFalse(delta['head_changed'])
        self.assertEqual(delta['changed_files'], ['child/vendor/dep'])
        self.assertIn('index gitlink changed', self.command('diff', 't1'))
        self.assertNotEqual(worktree.observation_digest(task['baseline']), worktree.observation_digest(after))
        self.assertEqual(workspace.snapshot_freshness(task['baseline'], after), 'stale')
        del after['subrepos']['child/vendor/dep']
        self.assertIsNone(worktree.observation_digest(after))

    def test_invalid_child_fallback_is_partial_and_blocks_finalization(self):
        broken = self.root / 'broken'
        broken.mkdir()
        (broken / '.git').write_text('gitdir: ../missing')
        (broken / 'file').write_text('local')
        summary = self._run_init(self.root)
        self.assertEqual(summary['subrepo_count'], 1)
        self.assertEqual(summary['coverage'], 'partial')
        task = state.load_state('t1')
        self.assertIn('broken/file', task['baseline']['files'])
        self.assertIsNone(worktree.observation_digest(task['baseline']))
        with self.assertRaisesRegex(SystemExit, 'incomplete'):
            self.command('finalize', 't1', '--decision', 'accepted', '--evidence', 'test')
