from __future__ import annotations

import hashlib
import os
from pathlib import Path
import stat
from typing import Optional

from . import workspace


_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _open_directory(root_fd: int, rel_parts: tuple[str, ...]) -> int:
    fd = os.dup(root_fd)
    try:
        for part in rel_parts:
            child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _hash_regular(parent_fd: int, name: str, expected: os.stat_result) -> Optional[str]:
    try:
        fd = os.open(name, _READ_FLAGS, dir_fd=parent_fd)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode)
                or (info.st_dev, info.st_ino) != (expected.st_dev, expected.st_ino)):
            return None
        digest = hashlib.sha256()
        while chunk := os.read(fd, 65536):
            digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None
    finally:
        os.close(fd)


def _hash_symlink(parent_fd: int, name: str) -> Optional[str]:
    try:
        target = os.readlink(name, dir_fd=parent_fd)
    except OSError:
        return None
    return hashlib.sha256(os.fsencode('symlink:' + target)).hexdigest()


def _scan_failed(snapshot: dict, directory: Path, exc: OSError) -> None:
    snapshot['coverage'] = 'partial'
    snapshot['warnings'].append(f'Cannot scan {directory}: {exc}')
    workspace._add_audit_reason(snapshot, 'scan_failed')


def _inspect_failed(snapshot: dict, rel: str, exc: OSError) -> None:
    snapshot['coverage'] = 'partial'
    snapshot['warnings'].append(f'Cannot inspect {rel}: {exc}')
    workspace._add_audit_reason(snapshot, 'scan_failed')


def scan(snapshot: dict, root: Path, excluded: set[str]) -> None:
    """Inventory plain files outside the excluded direct sub-repository directories."""
    files = snapshot.setdefault('files', {})
    snapshot.setdefault('coverage', 'full')
    snapshot.setdefault('hash_skipped', False)
    warnings = snapshot.setdefault('warnings', [])
    try:
        root_fd = os.open(root, _DIR_FLAGS)
    except OSError as exc:
        _scan_failed(snapshot, root, exc)
        return
    remaining = workspace.MAX_HASH_TOTAL_BYTES
    pending = [()]
    try:
        while pending:
            rel_parts = pending.pop()
            directory = root.joinpath(*rel_parts)
            try:
                dir_fd = _open_directory(root_fd, rel_parts)
            except OSError as exc:
                _scan_failed(snapshot, directory, exc)
                continue
            try:
                try:
                    names = sorted(os.listdir(dir_fd))
                except OSError as exc:
                    _scan_failed(snapshot, directory, exc)
                    continue
                subdirs = []
                for name in names:
                    child_parts = rel_parts + (name,)
                    rel = '/'.join(child_parts)
                    try:
                        info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                    except OSError as exc:
                        _inspect_failed(snapshot, rel, exc)
                        continue
                    kind = workspace._file_type(info.st_mode)
                    if kind == 'dir':
                        if name in workspace.IGNORED_NON_GIT_DIRS:
                            continue
                        if not rel_parts and name in excluded:
                            continue
                        subdirs.append(child_parts)
                        continue
                    if name == '.DS_Store':
                        continue
                    if len(files) >= workspace.MAX_FILES:
                        snapshot['coverage'] = 'partial'
                        warnings.append(f'File limit exceeded ({workspace.MAX_FILES})')
                        snapshot['file_limit'] = workspace.MAX_FILES
                        workspace._add_audit_reason(snapshot, 'file_limit_exceeded')
                        return
                    digest = None
                    reason = None
                    if kind in ('file', 'symlink'):
                        if info.st_size > workspace.MAX_HASH_FILE_BYTES:
                            reason = 'large_file_hash_skipped'
                        elif info.st_size > remaining:
                            reason = 'hash_budget_exceeded'
                            warning = f'Hash budget exceeded ({workspace.MAX_HASH_TOTAL_BYTES} bytes)'
                            if warning not in warnings:
                                warnings.append(warning)
                        else:
                            remaining -= info.st_size
                            digest = (_hash_regular(dir_fd, name, info) if kind == 'file'
                                      else _hash_symlink(dir_fd, name))
                            reason = None if digest is not None else 'read_failed'
                    else:
                        reason = 'hash_unavailable'
                    entry = workspace._entry(info.st_mode, kind, digest)
                    entry.update(size=info.st_size, mtime_ns=info.st_mtime_ns)
                    if digest is None:
                        snapshot['hash_skipped'] = True
                        workspace._add_audit_reason(snapshot, reason or 'hash_unavailable')
                    files[rel] = entry
                pending.extend(reversed(subdirs))
            finally:
                os.close(dir_fd)
    finally:
        os.close(root_fd)
