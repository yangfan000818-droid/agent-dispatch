from __future__ import annotations

import difflib
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
from typing import Any, Optional, Sequence, TypedDict

from . import state
from .state import (
    MAX_DIFF_CHARS_FOR_REVIEW,
    clean_git_env,
    is_sensitive_filename,
    redact_secrets,
    strip_dot_slash_prefix,
    write_private_bytes,
)


BULKY_REVIEW_NAMES = {
    'package-lock.json', 'pnpm-lock.yaml', 'yarn.lock', 'Cargo.lock',
    'uv.lock', 'poetry.lock', 'Gemfile.lock', 'composer.lock', 'go.sum',
}
BULKY_REVIEW_EXTS = ('.min.js', '.min.css', '.snap', '.map')


MAX_FILES = 2000
MAX_HASH_FILE_BYTES = 10 * 1024 * 1024
MAX_HASH_TOTAL_BYTES = 100 * 1024 * 1024
MAX_BACKUP_BYTES = 2 * 1024 * 1024
MAX_TOTAL_BACKUP_BYTES = 20 * 1024 * 1024
MAX_NEW_FILE_CHARS = 12_000
IGNORED_NON_GIT_DIRS = {
    '.git', 'node_modules', '.venv', 'venv', '__pycache__', '.pytest_cache', '.mypy_cache',
    '.ruff_cache', 'dist', 'build', 'target', '.next', '.nuxt', '.cache', '.idea', '.vscode',
    '.gradle', 'coverage', '.tox', '.eggs',
}


class _SnapshotFields(TypedDict):
    is_git: bool
    root: str
    cwd_prefix: str
    head: Optional[str]
    files: dict[str, dict[str, Any]]
    coverage: str
    hash_skipped: bool
    warnings: list[str]


class WorkspaceSnapshot(_SnapshotFields, total=False):
    audit_reasons: list[str]
    file_limit: int
    subrepos: dict[str, WorkspaceSnapshot]
    git_identity: str
    gitlinks: dict[str, str]


def run_git(cwd: Path, args: list[str], check: bool = False, literal_pathspecs: bool = False,
            timeout: int = 120, *, input_bytes: Optional[bytes] = None,
            index: Optional[Path] = None, text_errors: Optional[str] = None,
            extra_env: Optional[dict[str, str]] = None) -> subprocess.CompletedProcess:
    command = ['git', '-c', 'core.quotepath=false']
    if literal_pathspecs:
        command.append('--literal-pathspecs')
    try:
        env = {**clean_git_env(), 'LC_ALL': 'C', 'GIT_OPTIONAL_LOCKS': '0'}
        if index is not None:
            env['GIT_INDEX_FILE'] = str(index)
        if extra_env:
            env.update(extra_env)
        result = subprocess.run(command + args, cwd=str(cwd), env=env, timeout=timeout,
                                capture_output=True, input=input_bytes, check=check)
        result.stdout = (os.fsdecode(result.stdout) if text_errors is None
                         else result.stdout.decode('utf-8', text_errors))
        result.stderr = result.stderr.decode('utf-8', 'replace')
        return result
    except subprocess.TimeoutExpired as exc:
        raise SystemExit(f'git {args[0]} timed out after {timeout}s in {cwd}') from exc


def _git_output(root: Path, args: list[str], operation: str, *, index: Optional[Path] = None,
                literal_pathspecs: bool = True, text_errors: Optional[str] = None) -> str:
    result = run_git(root, args, literal_pathspecs=literal_pathspecs, index=index, text_errors=text_errors)
    if result.returncode:
        raise SystemExit(f'git {operation} failed in {root}: {result.stderr.strip() or result.returncode}')
    return result.stdout


def is_git_repo(cwd: Path) -> bool:
    result = run_git(cwd, ['rev-parse', '--is-inside-work-tree'])
    return result.returncode == 0 and result.stdout.strip() == 'true'


def git_root(cwd: Path) -> Optional[Path]:
    result = run_git(cwd, ['rev-parse', '--show-toplevel'])
    if result.returncode == 0 and result.stdout:
        return Path(result.stdout.removesuffix('\n')).resolve()
    if result.returncode and result.stderr.startswith('fatal: not a git repository ('):
        return None
    raise SystemExit(f'git rev-parse failed in {cwd}: {result.stderr.strip() or result.returncode}')


def git_empty_tree(cwd: Path) -> str:
    return _git_output(cwd, ['hash-object', '-t', 'tree', os.devnull], 'hash-object').strip()


def get_git_head(cwd: Path) -> Optional[str]:
    result = run_git(cwd, ['rev-parse', '--verify', '--quiet', 'HEAD'])
    if result.returncode == 1:
        return None
    if result.returncode:
        raise SystemExit(f'git rev-parse failed in {cwd}: {result.stderr.strip()}')
    return result.stdout.strip()


def _git_status(cwd: Path, *, separate_submodules: bool = False) -> dict[str, tuple[str, Optional[str]]]:
    """Read status and staged changes relative to HEAD in the same Git scan."""
    args = ['status', '--porcelain=v2', '--no-renames', '-z', '-uall']
    if separate_submodules:
        # Inspect each validated submodule separately, including those hidden by Git config.
        args = ['-c', 'core.fsmonitor=false', *args, '--ignore-submodules=all']
    output = _git_output(cwd, args, 'status')
    entries = {}
    for record in output.split('\0'):
        if not record or record.startswith('# '):
            continue
        if record.startswith('? '):
            # A staged deletion may also have an untracked replacement at the same path.
            path = record[2:]
            entries[path] = ('??', entries.get(path, ('', None))[1])
            continue
        try:
            if record.startswith('1 '):
                _, xy, _, _, mode, _, _, oid, path = record.split(' ', 8)
                index = f'{mode} {oid}' if xy[0] != '.' or xy == '.A' else None
            elif record.startswith('u '):
                _, xy, _, m1, m2, m3, _, h1, h2, h3, path = record.split(' ', 10)
                index = f'{m1} {h1} {m2} {h2} {m3} {h3}'
            else:
                raise ValueError
        except (ValueError, IndexError) as exc:
            raise SystemExit('git status failed: invalid porcelain output') from exc
        entries[path] = (xy.replace('.', ' '), index)
    return entries


def parse_git_status_porcelain(cwd: Path) -> dict[str, str]:
    return {path: status for path, (status, _) in _git_status(cwd).items()}


DIFF_ARGS = ['-c', 'diff.noprefix=false', '-c', 'diff.mnemonicPrefix=false', '-c', 'color.diff=never',
             '-c', 'diff.submodule=short', 'diff', '--no-ext-diff', '--no-textconv', '--no-renames',
             '--src-prefix=a/', '--dst-prefix=b/']


def _git_diff(root: Path, args: list[str]) -> str:
    options = args[:args.index('--')] if '--' in args else args
    names_only = '--name-only' in options or '--name-status' in options
    return _git_output(root, DIFF_ARGS + args, 'diff', text_errors=None if names_only else 'replace')


def net_changed_paths(root: Path, base: str, candidates: set[str]) -> list[str]:
    """Recheck observed paths absent from the patch against a clean index without cached stat data."""
    paths = sorted(candidates)
    changed = set()
    with tempfile.TemporaryDirectory() as temporary:
        index = Path(temporary) / 'index'
        _git_output(root, ['read-tree', base], 'read-tree', index=index)
        for offset in range(0, len(paths), 100):
            batch = paths[offset:offset + 100]
            tracked = [*DIFF_ARGS, '--name-only', '-z', base, '--', *batch]
            others = ['ls-files', '--others', '-z', '--', *batch]
            changed.update(_git_output(root, tracked, 'diff', index=index).split('\0'))
            changed.update(_git_output(root, others, 'ls-files', index=index).split('\0'))
    return sorted(candidates.intersection(changed))


def compute_cwd_prefix(cwd: Path, root: Optional[Path]) -> str:
    if root is None:
        return ''
    relative = state.canonical_path(cwd).relative_to(state.canonical_path(root)).as_posix()
    return '' if relative == '.' else relative


def same_workspace_identity(before: WorkspaceSnapshot, after: WorkspaceSnapshot) -> bool:
    if (before.get('is_git') != after.get('is_git')
            or ('subrepos' in before) != ('subrepos' in after)):
        return False
    if before.get('root') == after.get('root') and before.get('cwd_prefix') == after.get('cwd_prefix'):
        return True
    # Old snapshots can retain the caller's APFS spelling, but not a redirected workspace.
    try:
        roots = [Path(item['root']) for item in (before, after)]
        if any(not root.is_absolute() or root.resolve() != root for root in roots):
            return False
        root = state.canonical_path(roots[0])
        if root != state.canonical_path(roots[1]) or not os.path.samefile(*roots):
            return False
        cwds = []
        for base, item in zip(roots, (before, after)):
            prefix = Path(item['cwd_prefix'])
            if prefix.is_absolute() or '..' in prefix.parts:
                return False
            cwd = state.canonical_path(base / prefix)
            if not cwd.is_relative_to(root):
                return False
            cwds.append(cwd)
        return cwds[0] == cwds[1]
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        return False


def _normalize_scope_pattern(pattern: str) -> str:
    normalized = strip_dot_slash_prefix(re.sub(r'/{2,}', '/', pattern.strip()))
    return re.sub(r'(?:/\.)+(?=/|$)', '', normalized)


@lru_cache(maxsize=256)
def _compile_scope_regex(raw: str) -> re.Pattern:
    pattern = _normalize_scope_pattern(raw)
    trimmed = pattern.rstrip('/')
    glob = any(token in pattern for token in '*?[')
    prefix = '(?:.*/)?' if glob and '/' not in pattern and not raw.startswith('./') else ''
    suffix = ''
    if not glob or pattern.endswith('/'):
        suffix = '/.*' if trimmed == '*' or trimmed.endswith('/*') else '(?:/.*)?'
    pieces = []
    for match in re.finditer(r'/\*\*$|\*\*/|\*\*|\*|\?|\[[!^]?\]?[^\]]+\]|.', trimmed, re.DOTALL):
        token = match.group()
        if token.startswith('[') and len(token) > 1:
            body = token[1:-1].replace('\\', '\\\\')
            if body.startswith('!'):
                body = '^' + body[1:]
            pieces.append(f'(?!/)[{body}]')
        else:
            pieces.append({'/**': '(?:/.*)?', '**/': '(?:.*/)?', '**': '.*', '*': '[^/]*',
                           '?': '[^/]'}.get(token, re.escape(token)))
    try:
        return re.compile(prefix + ''.join(pieces) + suffix, re.DOTALL)
    except re.error as exc:
        raise SystemExit(f'Invalid scope glob pattern {raw!r}: {exc}') from exc


def validate_scope_patterns(scopes: Sequence[str]) -> None:
    for scope in scopes:
        raw = scope.strip()
        if not raw or raw in ('.', './', './.'):
            continue
        if raw.startswith('/'):
            raise SystemExit(f'Invalid scope pattern {raw!r}: paths must be relative to --cwd.')
        if '..' in raw.replace('\\', '/').split('/'):
            raise SystemExit(f"Invalid scope pattern {raw!r}: parent directory traversal '..' is not allowed.")
        if not _normalize_scope_pattern(raw):
            raise SystemExit(f'Invalid scope pattern {raw!r}')
        _compile_scope_regex(raw)


def matches_scope(rel_path: str, scopes: Sequence[str], cwd_prefix: str = '') -> bool:
    if not scopes:
        return True
    path = strip_dot_slash_prefix(rel_path)
    prefix = cwd_prefix.strip('/')
    if prefix:
        if path != prefix and not path.startswith(prefix + '/'):
            return False
        path = path[len(prefix) + 1:]
    for scope in scopes:
        raw = scope.strip()
        if raw in ('.', './', './.'):
            return True
        if not raw or raw.startswith('/') or '..' in raw.replace('\\', '/').split('/'):
            continue
        if path and _compile_scope_regex(raw).fullmatch(path):
            return True
    return False


def has_symlink_parent(root: Path, rel_path: str) -> bool:
    relative = Path(rel_path)
    if relative.is_absolute() or '..' in relative.parts:
        return True
    parent = root
    try:
        for part in relative.parts[:-1]:
            parent = parent / part
            if parent.is_symlink():
                return True
        parent.resolve().relative_to(root.resolve())
    except (OSError, RuntimeError, ValueError):
        return True
    return False


def sha256_file(path: Path, *, root: Optional[Path] = None) -> Optional[str]:
    try:
        if root is not None and has_symlink_parent(root, str(path.relative_to(root))):
            return None
        if path.is_symlink():
            return hashlib.sha256(os.fsencode('symlink:' + os.readlink(path))).hexdigest()
        if not path.is_file():
            return None
        digest = hashlib.sha256()
        with path.open('rb') as stream:
            while chunk := stream.read(65536):
                digest.update(chunk)
        return digest.hexdigest()
    except (OSError, ValueError):
        return None


def is_probably_text(data: bytes) -> bool:
    return b'\0' not in data[:8192]


def _file_type(mode: int) -> str:
    if stat.S_ISLNK(mode):
        return 'symlink'
    if stat.S_ISREG(mode):
        return 'file'
    return 'dir' if stat.S_ISDIR(mode) else 'special'


def _entry(mode: int, kind: str, digest: Optional[str]) -> dict[str, Any]:
    return {'file_type': kind, 'is_exec': bool(mode & 0o111), 'exists': kind != 'missing',
            'sha256': digest, 'fingerprint_kind': 'missing' if kind == 'missing' else 'sha256' if digest else 'metadata',
            'hash_skipped': digest is None and kind != 'missing'}


def _git_entry(root: Path, rel: str) -> dict[str, Any]:
    missing = _entry(0, 'missing', None)
    if has_symlink_parent(root, rel):
        return missing
    path = root / rel
    try:
        mode = path.lstat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return missing
    except OSError as exc:
        raise SystemExit(f'Cannot inspect git path {rel}: {exc}') from exc
    kind = _file_type(mode)
    if kind == 'dir':
        indexed = _git_output(root, ['ls-files', '--stage', '-z', '--', rel], 'ls-files').split('\0')[0]
        if indexed.startswith('160000 ') and indexed.partition('\t')[2] == rel:
            kind = 'gitlink'
    return _entry(mode, kind, sha256_file(path, root=root))


def _small_text(root: Path, rel: str, limit: int) -> Optional[bytes]:
    path = root / rel
    if root.is_symlink() or has_symlink_parent(root, rel) or is_sensitive_filename(rel):
        return None
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return None
        with path.open('rb') as stream:
            data = stream.read(limit + 1)
        return data if len(data) <= limit and is_probably_text(data) else None
    except OSError:
        return None


def _observe_git(snapshot: WorkspaceSnapshot, root: Path, *, gitlinks: Optional[set[str]] = None) -> None:
    snapshot['head'] = get_git_head(root)
    for rel, (status, index) in _git_status(root, separate_submodules=gitlinks is not None).items():
        if gitlinks and rel in gitlinks:
            continue
        entry = _git_entry(root, rel)
        entry.update(status=status, index=index, backup=None)
        snapshot['files'][rel] = entry
        if entry['hash_skipped']:
            snapshot['hash_skipped'] = True


def _backup_git(snapshot: WorkspaceSnapshot, backup_root: Path, created_files: Optional[list[Path]],
                remaining: int) -> int:
    root = Path(snapshot['root'])
    for rel, entry in snapshot['files'].items():
        if entry['file_type'] != 'file':
            continue
        data = _small_text(root, rel, MAX_BACKUP_BYTES)
        if data is None:
            continue
        if len(data) > remaining:
            if 'Git backup budget exceeded' not in snapshot['warnings']:
                snapshot['warnings'].append('Git backup budget exceeded')
            continue
        if backup_root.is_symlink() or has_symlink_parent(backup_root, rel):
            raise SystemExit(f'Unsafe backup path: {rel}')
        destination = backup_root / rel
        if created_files is not None:
            if os.path.lexists(destination):
                raise SystemExit(f'Backup destination already exists: {destination}')
            created_files.append(destination)
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_private_bytes(destination, data)
        entry['backup'] = rel
        remaining -= len(data)
    return remaining


def _add_audit_reason(snapshot: WorkspaceSnapshot, reason: str) -> None:
    reasons = snapshot.setdefault('audit_reasons', [])
    if reason not in reasons:
        reasons.append(reason)


def _observe_plain(snapshot: WorkspaceSnapshot, root: Path) -> None:
    files = snapshot['files']
    remaining = MAX_HASH_TOTAL_BYTES
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            children = sorted(directory.iterdir())
        except OSError as exc:
            snapshot['coverage'] = 'partial'
            snapshot['warnings'].append(f'Cannot scan {directory}: {exc}')
            _add_audit_reason(snapshot, 'scan_failed')
            continue
        subdirs = []
        for path in children:
            rel = path.relative_to(root).as_posix()
            try:
                info = path.lstat()
            except OSError as exc:
                snapshot['coverage'] = 'partial'
                snapshot['warnings'].append(f'Cannot inspect {rel}: {exc}')
                _add_audit_reason(snapshot, 'scan_failed')
                continue
            kind = _file_type(info.st_mode)
            if kind == 'dir':
                if path.name not in IGNORED_NON_GIT_DIRS:
                    subdirs.append(path)
                continue
            if path.name == '.DS_Store':
                continue
            if len(files) >= MAX_FILES:
                snapshot['coverage'] = 'partial'
                snapshot['warnings'].append(f'File limit exceeded ({MAX_FILES})')
                snapshot['file_limit'] = MAX_FILES
                _add_audit_reason(snapshot, 'file_limit_exceeded')
                return
            digest = None
            reason = None
            if kind in ('file', 'symlink'):
                if info.st_size > MAX_HASH_FILE_BYTES:
                    reason = 'large_file_hash_skipped'
                elif info.st_size > remaining:
                    snapshot['coverage'] = 'partial'
                    snapshot['hash_skipped'] = True
                    snapshot['warnings'].append(f'Hash budget exceeded ({MAX_HASH_TOTAL_BYTES} bytes)')
                    _add_audit_reason(snapshot, 'hash_budget_exceeded')
                    return
                else:
                    remaining -= info.st_size
                    digest = sha256_file(path, root=root)
                    reason = None if digest is not None else 'read_failed'
            else:
                reason = 'hash_unavailable'
            entry = _entry(info.st_mode, kind, digest)
            if digest is None:
                entry.update(size=info.st_size, mtime_ns=info.st_mtime_ns)
                snapshot['hash_skipped'] = True
                _add_audit_reason(snapshot, reason or 'hash_unavailable')
            files[rel] = entry
        pending.extend(reversed(subdirs))


def _direct_repos(root: Path) -> list[str]:
    names = []
    with os.scandir(root) as entries:
        for item in entries:
            if item.name in IGNORED_NON_GIT_DIRS or not item.is_dir(follow_symlinks=False):
                continue
            try:
                (root / item.name / '.git').lstat()
            except FileNotFoundError:
                continue
            names.append(item.name)
    return sorted(names)


def _observe_composite(snapshot: WorkspaceSnapshot, root: Path, candidates: list[str],
                       backup_root: Optional[Path], created_files: Optional[list[Path]]) -> None:
    from . import manifest, subrepos

    repos, errors = subrepos.capture(root, candidates, backup_root, created_files)
    snapshot['subrepos'] = repos
    if errors:
        snapshot['coverage'] = 'partial'
        snapshot['warnings'].extend(errors)
        _add_audit_reason(snapshot, 'scan_failed')
    for child in repos.values():
        snapshot['warnings'].extend(child['warnings'])
        if child['coverage'] != 'full':
            snapshot['coverage'] = 'partial'
            _add_audit_reason(snapshot, 'scan_failed')
        if child['hash_skipped']:
            snapshot['hash_skipped'] = True
            _add_audit_reason(snapshot, 'hash_unavailable')
    manifest.scan(snapshot, root, set(candidates).intersection(repos))


def observe_workspace(cwd: Path, backup_root: Optional[Path] = None, *,
                      created_files: Optional[list[Path]] = None,
                      composite: Optional[bool] = False) -> WorkspaceSnapshot:
    """Capture HEAD and visible Git changes (tracked and non-ignored untracked paths),
    or a bounded manifest outside Git. Only initial dirty Git files get backups.
    """
    cwd = cwd.resolve()
    root = git_root(cwd)
    snapshot = WorkspaceSnapshot(is_git=root is not None, root=str(root or cwd), head=None,
                                 cwd_prefix=compute_cwd_prefix(cwd, root), files={}, coverage='full',
                                 hash_skipped=False, warnings=[])
    if root is not None:
        _observe_git(snapshot, root)
        if backup_root is not None:
            _backup_git(snapshot, backup_root / 'baseline_files', created_files, MAX_TOTAL_BACKUP_BYTES)
    else:
        # None selects the strategy at init. Subsequent observations pin it,
        # even when all child repositories disappear or a legacy task gains one.
        try:
            candidates = _direct_repos(cwd) if composite is not False else []
        except OSError as exc:
            candidates = []
            snapshot['coverage'] = 'partial'
            snapshot['warnings'].append(f'Cannot scan {cwd}: {exc}')
            _add_audit_reason(snapshot, 'scan_failed')
        if candidates or composite:
            _observe_composite(snapshot, cwd, candidates, backup_root, created_files)
        else:
            _observe_plain(snapshot, cwd)
    if snapshot['hash_skipped']:
        snapshot['warnings'].append('Some content hashes unavailable; metadata alone cannot establish freshness.')
    return snapshot


def _repo_identities(snapshot: WorkspaceSnapshot) -> dict[str, str]:
    return {name: repo['git_identity'] for name, repo in snapshot.get('subrepos', {}).items()}


def observe_task(task: dict, cwd: Path) -> WorkspaceSnapshot:
    composite = task['state_version'] == state.COMPOSITE_VERSION
    current = observe_workspace(cwd, composite=composite)
    if composite:
        baseline = task['baseline']
        if not same_workspace_identity(baseline, current):
            raise SystemExit('Workspace identity changed since init')
        if _repo_identities(baseline) != _repo_identities(current):
            current['coverage'] = 'partial'
            current['warnings'].append('Workspace identity changed: child repository set or location')
            _add_audit_reason(current, 'snapshot_failed')
    return current


def round_head(snapshot: WorkspaceSnapshot) -> Optional[str]:
    if snapshot['is_git']:
        return snapshot['head']
    material = snapshot['files']
    if 'subrepos' in snapshot:
        material = {'files': material, 'subrepos': snapshot['subrepos']}
    return hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()


def dirty_files(snapshot: WorkspaceSnapshot) -> list[str]:
    if snapshot['is_git']:
        return sorted(snapshot['files'])
    return sorted(f'{prefix}/{rel}' for prefix, repo in snapshot.get('subrepos', {}).items()
                  for rel in repo['files'])


def _committed_changes(before: WorkspaceSnapshot, after: WorkspaceSnapshot) -> dict[str, str]:
    if before['head'] == after['head']:
        return {}
    root = Path(after['root'])
    start = before['head'] or git_empty_tree(root)
    end = after['head'] or git_empty_tree(root)
    output = _git_diff(root, ['--name-status', '-z', start, end, '--'])
    tokens = output.split('\0')
    if tokens[-1] or len(tokens) % 2 != 1:
        raise SystemExit('git diff failed: invalid --name-status output')
    return dict(zip(tokens[1::2], tokens[::2]))


def _fingerprint(entry: dict[str, Any]) -> tuple:
    return entry.get('file_type'), entry.get('is_exec'), entry.get('sha256')


def _plain_changed(old: dict, new: dict) -> bool:
    if old.get('sha256') and new.get('sha256'):
        return _fingerprint(old) != _fingerprint(new)
    # A shift in the hash budget is not evidence that this file changed.
    return any(old[key] != new[key] for key in ('file_type', 'is_exec', 'size', 'mtime_ns')
               if key in old and key in new)


def _index_changed(old: dict, new: dict) -> Optional[bool]:
    if 'index' in old and 'index' in new:
        return old['index'] != new['index']
    # Older snapshots only recorded XY status. A matching staged code cannot prove equality.
    previous = old.get('status', ' ')[:1].strip(' ?')
    current = new.get('status', ' ')[:1].strip(' ?')
    if previous != current:
        return True
    return None if previous else False


def _file_changes(before: WorkspaceSnapshot, after: WorkspaceSnapshot) -> dict[str, str]:
    git = before['is_git']
    previous, current = before['files'], after['files']
    committed = _committed_changes(before, after) if git else {}
    changes = {}
    for rel in sorted(previous.keys() | current.keys() | committed.keys()):
        old, new = previous.get(rel), current.get(rel)
        if not git:
            if old is None:
                if before['coverage'] == 'full':
                    changes[rel] = 'A'
            elif new is None:
                if after['coverage'] == 'full':
                    changes[rel] = 'D'
            elif _plain_changed(old, new):
                changes[rel] = 'M'
            continue
        if old is not None:
            if new is None:
                new = _git_entry(Path(after['root']), rel)
                new['index'] = None
            if (rel not in committed and not old['hash_skipped'] and not _index_changed(old, new)
                    and _fingerprint(old) == _fingerprint(new)):
                continue
            changes[rel] = 'D' if old['exists'] and not new['exists'] else 'M'
        elif new is None:
            changes[rel] = committed[rel] if committed[rel] in ('A', 'D') else 'M'
        elif not new['exists']:
            changes[rel] = 'D'
        elif committed.get(rel) == 'A' or (rel not in committed and new['status'] in ('??', 'A ', 'AM')):
            changes[rel] = 'A'
        else:
            changes[rel] = 'M'
    old_links, new_links = before.get('gitlinks', {}), after.get('gitlinks', {})
    for rel in old_links.keys() | new_links.keys():
        if old_links.get(rel) != new_links.get(rel):
            changes[rel] = 'M'
    return changes


def compare_snapshots(before: WorkspaceSnapshot, after: WorkspaceSnapshot,
                      scopes: Sequence[str] = ()) -> dict[str, Any]:
    if not same_workspace_identity(before, after):
        raise SystemExit('Workspace identity changed; cannot compare snapshots')
    changes = _file_changes(before, after)
    head_changed = before['head'] != after['head']
    partial = 'partial' in (before['coverage'], after['coverage'])
    warnings = before['warnings'] + after['warnings']
    audit_reasons = []
    for snapshot in (before, after):
        reasons = snapshot.get('audit_reasons', [])
        if not isinstance(reasons, list) or not all(isinstance(code, str) for code in reasons):
            reasons = ['unknown']
        audit_reasons.extend(reasons)
    previous, current = before.get('subrepos', {}), after.get('subrepos', {})
    for prefix in sorted(previous.keys() | current.keys()):
        old, new = previous.get(prefix), current.get(prefix)
        if not old or not new or old['git_identity'] != new['git_identity']:
            # Never ask a replacement repository to resolve the previous HEAD.
            changes[prefix] = 'A' if not old else 'D' if not new else 'M'
            partial = True
            warnings.append(f'Workspace identity changed: {prefix}')
            audit_reasons.append('snapshot_failed')
            continue
        if old['head'] != new['head']:
            head_changed = True
            changes[prefix] = 'M'
        try:
            local = _file_changes(old, new)
        except (OSError, SystemExit):
            partial = True
            warnings.append(f'Cannot inspect history for {prefix}')
            audit_reasons.append('scan_failed')
            continue
        for rel, change in local.items():
            changes[f'{prefix}/{rel}'] = change
    changes = dict(sorted(changes.items()))
    dirty = set(dirty_files(before))
    result = {
        'is_git': before['is_git'], 'base_head': before['head'], 'current_head': after['head'],
        'head_changed': head_changed, 'changed_files': list(changes),
        'added_files': [path for path in changes if changes[path] == 'A'],
        'modified_files': [path for path in changes if changes[path] == 'M'],
        'deleted_files': [path for path in changes if changes[path] == 'D'],
        'pre_dirty_touched': sorted(dirty & changes.keys()),
        'pre_dirty_untouched': sorted(dirty - changes.keys()),
        'out_of_scope_files': [path for path in changes if not matches_scope(path, scopes, after['cwd_prefix'])],
        'coverage': 'partial' if partial else 'full',
        'hash_skipped': before['hash_skipped'] or after['hash_skipped'],
        'warnings': list(dict.fromkeys(warnings)),
        'audit_reasons': list(dict.fromkeys(audit_reasons)),
        'diff_stat': '\n'.join(f'{code}  {path}' for path, code in changes.items()),
    }
    file_limit = after.get('file_limit', before.get('file_limit'))
    if type(file_limit) is int and file_limit > 0:
        result['file_limit'] = file_limit
    return result


def snapshot_freshness(before: Optional[WorkspaceSnapshot], after: Optional[WorkspaceSnapshot]) -> str:
    if not before or not after:
        return 'unknown'
    if not same_workspace_identity(before, after):
        return 'unknown'
    if _repo_identities(before) != _repo_identities(after):
        return 'stale'
    if any(item.get('coverage') != 'full' or item.get('hash_skipped', True) for item in (before, after)):
        return 'unknown'
    if any(entry.get('fingerprint_kind') == 'metadata' for item in (before, after) for entry in item['files'].values()):
        return 'unknown'
    if (before['head'] != after['head'] or before['files'].keys() != after['files'].keys()
            or before.get('gitlinks') != after.get('gitlinks')):
        return 'stale'
    for prefix, child in before.get('subrepos', {}).items():
        status = snapshot_freshness(child, after['subrepos'][prefix])
        if status != 'fresh':
            return status
    unknown_index = False
    for rel, entry in before['files'].items():
        current = after['files'][rel]
        index_changed = _index_changed(entry, current) if before['is_git'] else False
        if index_changed or _fingerprint(entry) != _fingerprint(current):
            return 'stale'
        if index_changed is None:
            unknown_index = True
    return 'unknown' if unknown_index else 'fresh'


def activate_pending_task(task: dict, current: WorkspaceSnapshot) -> None:
    """A planning-only task must not inherit edits from the previous workspace owner."""
    if not task.get("workspace_pending"):
        return
    if snapshot_freshness(task["baseline"], current) != "fresh":
        raise SystemExit("Workspace changed or cannot be verified since init. Start a new task with a fresh baseline.")
    del task["workspace_pending"]


def read_snapshot(path: Optional[str]) -> Optional[WorkspaceSnapshot]:
    if not isinstance(path, str):
        return None
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
        if (isinstance(data, dict) and WorkspaceSnapshot.__required_keys__ <= data.keys()
                and ('subrepos' not in data or state.valid_subrepos(data))
                and isinstance(data['files'], dict) and all(isinstance(entry, dict) for entry in data['files'].values())):
            return data
    except (OSError, ValueError, RecursionError):
        pass
    return None


def evidence_summary(state: dict, current: Optional[WorkspaceSnapshot], *, refresh: bool = False) -> dict:
    summary = {'verify': None, 'review': None}
    for role in summary:
        latest = next((record for record in reversed(state['rounds']) if record['role'] == role), None)
        if latest is None:
            continue
        audit = latest.get('observation') or {}
        freshness = 'unknown' if refresh or current is not None else 'not_checked'
        if current is not None and audit.get('audit_complete') and audit.get('touched_files') == []:
            before = read_snapshot(audit.get('pre_snapshot'))
            after = read_snapshot(audit.get('post_snapshot'))
            if snapshot_freshness(before, after) == 'fresh':
                freshness = snapshot_freshness(after, current)
        key = 'outcome' if role == 'verify' else 'verdict'
        summary[role] = {'round': latest['round'], key: latest.get('outcome'), 'freshness': freshness}
    return summary


def _preview(root: Path, rel: str, label: str) -> str:
    path = root / rel
    try:
        if path.is_symlink():
            return f'{label} symlink: {rel} -> {redact_secrets(os.readlink(path))}\n'
        if not path.is_file():
            return f'{label} file: {rel}\n'
        with path.open('rb') as stream:
            data = stream.read(MAX_NEW_FILE_CHARS * 4 + 1)
        if not is_probably_text(data):
            return f'{label} binary file: {rel}\n'
        lines = data.decode('utf-8', errors='replace').split('\n')
        text = '\n'.join(redact_secrets(line) for line in lines)
        truncated = len(data) > MAX_NEW_FILE_CHARS * 4 or len(text) > MAX_NEW_FILE_CHARS
        note = '\n[truncated]' if truncated else ''
        return f'{label} file: {rel}\n{text[:MAX_NEW_FILE_CHARS]}{note}\n'
    except OSError as exc:
        return f'{label} file: {rel} (unreadable: {exc})\n'


def _dirty_diff(root: Path, backup_root: Path, rel: str, deleted: bool) -> str:
    old = _small_text(backup_root, rel, MAX_BACKUP_BYTES)
    new = b'' if deleted else _small_text(root, rel, MAX_BACKUP_BYTES)
    if old is None or new is None:
        return f'Pre-dirty file: {rel} (diff unavailable)\n'
    patch = difflib.unified_diff(old.decode('utf-8', 'replace').splitlines(keepends=True),
                                 new.decode('utf-8', 'replace').splitlines(keepends=True),
                                 fromfile=f'a/{rel} (pre-task dirty baseline)', tofile=f'b/{rel}')
    return ''.join(patch) or f'Pre-dirty file: {rel} (metadata change)\n'


def _file_diff(root: Path, revision: str, paths: list[str], parents: set[str]) -> str:
    patches = []
    files = []
    for path in paths:
        if path in parents:
            # Even literal Git pathspecs include descendants. Keep skipped children out of both diffs.
            args = [*DIFF_ARGS, revision, '--', f':(literal){path}', f':(exclude,literal){path}/']
            patches.append(_git_output(root, args, 'diff', literal_pathspecs=False, text_errors='replace'))
        else:
            files.append(path)
    for offset in range(0, len(files), 100):
        patches.append(_git_diff(root, [revision, '--', *files[offset:offset + 100]]))
    return ''.join(patches)


def _is_bulky_diff_file(rel: str) -> bool:
    name = Path(rel).name
    lower = name.lower()
    return name in BULKY_REVIEW_NAMES or any(lower.endswith(ext) for ext in BULKY_REVIEW_EXTS)


def _render_single_path_diff(
    rel: str,
    before: WorkspaceSnapshot,
    after: WorkspaceSnapshot,
    delta: dict[str, Any],
    parents: set[str],
    backup_root: Optional[Path] = None,
    *,
    prefix: str = '',
) -> str:
    root = Path(after['root'])
    added, deleted = set(delta['added_files']), set(delta['deleted_files'])
    label = 'New' if rel in added else 'Deleted' if rel in deleted else 'Modified'
    if is_sensitive_filename(rel):
        return f'{label} file: {rel} (diff skipped: sensitive file)\n'
    if has_symlink_parent(root, rel):
        return f'{label} file: {rel} (diff skipped: symlink parent)\n'
    if not before['is_git']:
        return f'Deleted file: {rel}\n' if rel in deleted else _preview(root, rel, label)

    chunks: list[str] = []
    staged = False
    old = before['files'].get(rel)
    new = after['files'].get(rel, {'index': None})
    if old and _index_changed(old, new):
        chunks.append(f'# Index changed: {rel} (pre-existing edits, staged content omitted)\n')
        if 'status' not in new:
            new = _git_entry(root, rel)
        if not old['hash_skipped'] and _fingerprint(old) == _fingerprint(new):
            return '\n'.join(chunks)
        if not old.get('backup') or backup_root is None:
            chunks.append(f'Pre-dirty file: {rel} (diff unavailable)\n')
            return '\n'.join(chunks)
    elif not old and new.get('index') and new['status'][1] != ' ':
        staged = True

    if old and old.get('backup') and backup_root is not None:
        chunks.append(_dirty_diff(root, backup_root / 'baseline_files' / prefix, rel, rel in deleted))
    elif new.get('status') == '??':
        chunks.append(_preview(root, rel, label))
    else:
        if old:
            chunks.append(f'# Note: {rel} had pre-existing edits before this task\n')
        base = before['head'] or git_empty_tree(root)
        patch = _file_diff(root, base, [rel], parents)
        if patch:
            chunks.append(patch)
    if staged:
        patch = _file_diff(root, '--cached', [rel], parents)
        if patch:
            chunks.append('# Staged changes (index vs HEAD)\n' + patch)
    return '\n'.join(chunks)


def _split_unified_git_diff(patch: str, expected_paths: list[str]) -> Optional[dict[str, str]]:
    if not patch:
        return {}
    if any(any(ch in path for ch in ('\n', '\r', '"', '\\')) for path in expected_paths):
        return None
    header_map = {f'diff --git a/{path} b/{path}': path for path in expected_paths}
    sections: dict[str, str] = {}
    current_path: Optional[str] = None
    buf: list[str] = []
    for line in patch.splitlines(keepends=True):
        if line.startswith('diff --git '):
            if current_path is not None:
                sections[current_path] = ''.join(buf)
                buf = []
            header = line.rstrip('\r\n')
            matched = header_map.get(header)
            if matched is None or matched in sections:
                return None
            current_path = matched
        elif current_path is None:
            return None
        buf.append(line)
    if current_path is not None:
        sections[current_path] = ''.join(buf)
    return sections


def _child_diff_parts(before: WorkspaceSnapshot, after: WorkspaceSnapshot, delta: dict,
                      backup_root: Optional[Path]) -> dict[str, list[str]]:
    previous, current = before['subrepos'], after['subrepos']
    names = previous.keys() | current.keys()
    added, deleted = set(delta['added_files']), set(delta['deleted_files'])
    groups: dict[str, list[str]] = {}
    result = {}
    for path in delta['changed_files']:
        if path in names:
            old, new = previous.get(path, {}), current.get(path, {})
            if old.get('git_identity') != new.get('git_identity'):
                description = 'added' if not old else 'removed' if not new else 'replaced'
            elif old['head'] != new['head']:
                description = f"HEAD {old['head']} -> {new['head']}"
            else:
                description = 'index gitlink changed'
            result[path] = [f'# Repository {path}: {description}\n']
            continue
        prefix = next((str(p) for p in Path(path).parents if str(p) in names), None)
        if prefix is not None:
            groups.setdefault(prefix, []).append(path[len(prefix) + 1:])
    for prefix, paths in groups.items():
        old, new = previous.get(prefix), current.get(prefix)
        if not old or not new or old['git_identity'] != new['git_identity']:
            for rel in paths:
                result[f'{prefix}/{rel}'] = [f'# {prefix}/{rel}: repository changed, diff unavailable\n']
            continue
        local = {
            'changed_files': paths,
            'added_files': [p for p in paths if f'{prefix}/{p}' in added],
            'deleted_files': [p for p in paths if f'{prefix}/{p}' in deleted],
        }
        _, inline, tracked, staged, patch, staged_patch, parents = _render_diff_parts(
            old, new, local, backup_root, prefix=prefix,
        )
        tracked_map = _split_unified_git_diff(patch, tracked)
        staged_map = _split_unified_git_diff(staged_patch, staged)
        for rel in paths:
            path = f'{prefix}/{rel}'
            parts = [f'# {path}']
            if tracked_map is None or staged_map is None:
                parts.append(_render_single_path_diff(rel, old, new, local, parents, backup_root, prefix=prefix))
            else:
                parts.extend(inline.get(rel, []))
                if rel in tracked_map:
                    parts.append(tracked_map[rel])
                if rel in staged_map:
                    parts.append('# Staged changes (index vs HEAD)\n' + staged_map[rel])
            result[path] = parts
    return result


def _render_diff_parts(
    before: WorkspaceSnapshot,
    after: WorkspaceSnapshot,
    delta: dict[str, Any],
    backup_root: Optional[Path] = None,
    *,
    prefix: str = '',
) -> tuple[list[str], dict[str, list[str]], list[str], list[str], str, str, set[str]]:
    root = Path(after['root'])
    added, deleted = set(delta['added_files']), set(delta['deleted_files'])
    chunks: list[str] = []
    inline_by_path: dict[str, list[str]] = {}
    if 'subrepos' in before:
        inline_by_path = _child_diff_parts(before, after, delta, backup_root)
    tracked: list[str] = []
    staged: list[str] = []
    for rel in delta['changed_files']:
        if rel in inline_by_path:
            chunks.extend(inline_by_path[rel])
            continue
        label = 'New' if rel in added else 'Deleted' if rel in deleted else 'Modified'
        local: list[str] = []
        if is_sensitive_filename(rel):
            msg = f'{label} file: {rel} (diff skipped: sensitive file)\n'
            chunks.append(msg)
            inline_by_path[rel] = [msg]
            continue
        if has_symlink_parent(root, rel):
            msg = f'{label} file: {rel} (diff skipped: symlink parent)\n'
            chunks.append(msg)
            inline_by_path[rel] = [msg]
            continue
        if not before['is_git']:
            msg = f'Deleted file: {rel}\n' if rel in deleted else _preview(root, rel, label)
            chunks.append(msg)
            inline_by_path[rel] = [msg]
            continue

        old = before['files'].get(rel)
        new = after['files'].get(rel, {'index': None})
        if old and _index_changed(old, new):
            msg = f'# Index changed: {rel} (pre-existing edits, staged content omitted)\n'
            chunks.append(msg)
            local.append(msg)
            if 'status' not in new:
                new = _git_entry(root, rel)
            if not old['hash_skipped'] and _fingerprint(old) == _fingerprint(new):
                inline_by_path[rel] = local
                continue
            if not old.get('backup') or backup_root is None:
                msg2 = f'Pre-dirty file: {rel} (diff unavailable)\n'
                chunks.append(msg2)
                local.append(msg2)
                inline_by_path[rel] = local
                continue
        elif not old and new.get('index') and new['status'][1] != ' ':
            # The working file may undo part or all of the staged patch.
            staged.append(rel)

        if old and old.get('backup') and backup_root is not None:
            msg = _dirty_diff(root, backup_root / 'baseline_files' / prefix, rel, rel in deleted)
            chunks.append(msg)
            local.append(msg)
        elif new.get('status') == '??':
            msg = _preview(root, rel, label)
            chunks.append(msg)
            local.append(msg)
        else:
            if old:
                msg = f'# Note: {rel} had pre-existing edits before this task\n'
                chunks.append(msg)
                local.append(msg)
            tracked.append(rel)
        if local:
            inline_by_path[rel] = local

    parents: set[str] = set()
    tracked_patch = ''
    staged_patch = ''
    if tracked or staged:
        paths = after['files'].keys() | set(delta['changed_files'])
        parents = {str(parent) for path in paths for parent in Path(path).parents}
    if tracked:
        base = before['head'] or git_empty_tree(root)
        tracked_patch = _file_diff(root, base, tracked, parents)
        if tracked_patch:
            chunks.append(tracked_patch)
    if staged:
        staged_patch = _file_diff(root, '--cached', staged, parents)
        if staged_patch:
            chunks.append('# Staged changes (index vs HEAD)\n' + staged_patch)
    return chunks, inline_by_path, tracked, staged, tracked_patch, staged_patch, parents


def render_diff_for_review(
    before: WorkspaceSnapshot,
    after: WorkspaceSnapshot,
    delta: dict[str, Any],
    backup_root: Optional[Path] = None,
    *,
    max_chars: int = MAX_DIFF_CHARS_FOR_REVIEW,
) -> tuple[str, list[str]]:
    chunks, inline_by_path, tracked, staged, tracked_patch, staged_patch, parents = _render_diff_parts(
        before, after, delta, backup_root,
    )
    full = '\n'.join(chunks)
    redacted_full = '\n'.join(redact_secrets(line) for line in full.splitlines())
    if len(redacted_full) <= max_chars:
        return redacted_full, []

    changed = list(delta['changed_files'])
    out_of_scope = set(delta.get('out_of_scope_files', []))
    ordered = sorted(
        changed,
        key=lambda p: (2 if _is_bulky_diff_file(p) else (1 if p in out_of_scope else 0), p),
    )
    tracked_set = set(tracked)
    staged_set = set(staged)
    tracked_map = _split_unified_git_diff(tracked_patch, tracked) if tracked else {}
    staged_map = _split_unified_git_diff(staged_patch, staged) if staged else {}
    selected: list[str] = []
    manifest: list[str] = []
    used = 0
    total = len(ordered)
    bulky_count = sum(_is_bulky_diff_file(rel) for rel in ordered)
    for idx, rel in enumerate(ordered):
        remaining_files = total - idx
        remaining = max_chars - used - (1 if selected else 0)
        if remaining < 500:
            manifest.append(f'{rel} (omitted)')
            continue
        needs_fallback = (rel in tracked_set and tracked_map is None) or (rel in staged_set and staged_map is None)
        if needs_fallback:
            raw_chunk = _render_single_path_diff(rel, before, after, delta, parents, backup_root)
        else:
            parts = list(inline_by_path.get(rel, ()))
            if rel in tracked_set and tracked_map and rel in tracked_map:
                parts.append(tracked_map[rel])
            if rel in staged_set and staged_map and rel in staged_map:
                parts.append('# Staged changes (index vs HEAD)\n' + staged_map[rel])
            raw_chunk = '\n'.join(parts)
        chunk = '\n'.join(redact_secrets(line) for line in raw_chunk.splitlines())
        if not chunk:
            continue
        # Bulky files sort last; share their unused allowance among the earlier files.
        available = remaining - (remaining_files - 1)
        share = available // remaining_files
        if remaining_files <= bulky_count:
            share = min(4_000, share)
        elif share > 4_000:
            share = (available - 4_000 * bulky_count) // (remaining_files - bulky_count)
        cap = min(remaining, max(500, share))
        if len(chunk) > cap:
            marker = '\n... [file diff truncated]'
            slice_len = max(0, cap - len(marker))
            piece = chunk[:slice_len] + marker if slice_len else marker.lstrip()
            selected.append(piece)
            used += len(piece) + (1 if len(selected) > 1 else 0)
            manifest.append(f'{rel} (truncated at {slice_len}/{len(chunk)} chars)')
        else:
            selected.append(chunk)
            used += len(chunk) + (1 if len(selected) > 1 else 0)
    return '\n'.join(selected), manifest


def render_diff(before: WorkspaceSnapshot, after: WorkspaceSnapshot, delta: dict[str, Any],
                backup_root: Optional[Path] = None) -> str:
    chunks, *_ = _render_diff_parts(before, after, delta, backup_root)
    return '\n'.join(chunks)
