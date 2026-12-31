from __future__ import annotations

from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import fcntl
import glob
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

STATE_VERSION = 2
COMPOSITE_VERSION = 3
SUPPORTED_VERSIONS = (STATE_VERSION, COMPOSITE_VERSION)
SKILL_DIR = Path(__file__).resolve().parent.parent.parent
REVIEW_SCHEMA_PATH = SKILL_DIR / "resources" / "review-schema.json"
MAX_DIFF_CHARS_FOR_REVIEW = 60_000

TASK_KINDS = ("general", "code", "docs", "research")
TASK_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
SENSITIVE_BACKUP_EXACT = {
    ".env",
    ".envrc",
    ".npmrc",
    ".pypirc",
    ".netrc",
    ".htpasswd",
    "kubeconfig",
    "credentials",
    "secrets.json",
    "secrets.yaml",
    "secrets.yml",
    "secrets.toml",
    "credentials.json",
    "id_rsa",
    "id_ed25519",
    "id_dsa",
    "id_ecdsa",
}
SENSITIVE_BACKUP_ENV_ALLOWLIST = {
    ".env.example",
    ".env.sample",
    ".env.template",
    ".env.dist",
}
SENSITIVE_BACKUP_EXTS = (".pem", ".key", ".p12", ".pfx", ".p8", ".jks", ".keystore", ".secret", ".tfvars")


class LockContentionError(SystemExit):
    """Raised when a dispatch file lock cannot be acquired due to contention."""


def as_list(val: Any) -> List[Any]:
    return val if isinstance(val, list) else []


def as_str(val: Any) -> str:
    if isinstance(val, str):
        return val
    return "" if val is None else str(val)


def is_sensitive_filename(rel_path: str) -> bool:
    """Return True if basename looks like secrets/keys whose plaintext must not be backed up or diffed."""
    base = Path(rel_path).name.lower()
    if base in SENSITIVE_BACKUP_ENV_ALLOWLIST:
        return False
    if base in SENSITIVE_BACKUP_EXACT or base.startswith(".env."):
        return True
    return any(base.endswith(ext) for ext in SENSITIVE_BACKUP_EXTS)


def get_state_root() -> Path:
    custom = os.environ.get("AGENT_DISPATCH_HOME", "").strip()
    if custom:
        # Preserve symlink path without .resolve() so ensure_dir_private can reject symlinks.
        return Path(os.path.abspath(os.path.expanduser(custom)))
    return Path.home() / ".cache" / "agent-dispatch"


def _nvm_version_key(bin_path: str) -> Tuple[Tuple[int, ...], str]:
    ver_dir = Path(bin_path).parent.name
    nums = tuple(int(part) for part in re.findall(r"\d+", ver_dir))
    return nums, ver_dir


def _extra_bin_dirs() -> List[str]:
    dirs = [
        "/opt/homebrew/bin",
        "/usr/local/bin",
        os.path.expanduser("~/.local/bin"),
        os.path.expanduser("~/.opencode/bin"),
        os.path.expanduser("~/.volta/bin"),
        os.path.expanduser("~/.npm-global/bin"),
        os.path.expanduser("~/.fnm/current/bin"),
    ]
    nvm_glob = os.path.expanduser("~/.nvm/versions/node/*/bin")
    nvm_bins = sorted(glob.glob(nvm_glob), key=_nvm_version_key, reverse=True)
    dirs.extend(nvm_bins)
    return dirs


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


SESSION_ENV_VARS = (
    "AGENT_DISPATCH_SESSION_ID",
    "CODEX_THREAD_ID",
    "CODEX_SESSION_ID",
    "OPENCODE_SESSION_ID",
    "ANTIGRAVITY_ROOT_CONVERSATION_ID",
    "ANTIGRAVITY_CONVERSATION_ID",
)


def detect_main_session(explicit: Optional[str] = None) -> Tuple[Optional[str], Optional[str]]:
    if explicit is not None:
        return explicit, "--session"
    for name in SESSION_ENV_VARS:
        value = os.getenv(name)
        if value:
            return value, name
    return None, None


def main_session_id(explicit: Optional[str] = None, *, required: bool = False) -> Optional[str]:
    value, _ = detect_main_session(explicit)
    if value is None:
        if required:
            raise SystemExit("No main session detected. Supply --session ID or AGENT_DISPATCH_SESSION_ID.")
        return None
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", value):
        raise SystemExit("Invalid main session ID. Use 1-128 letters, digits, dots, underscores, colons or hyphens.")
    return value


def require_task_owner(task: Dict[str, Any], session_id: Optional[str]) -> None:
    """Standalone callers can still operate on their own unassigned tasks."""
    if task.get("main_session_id") != session_id:
        raise SystemExit(
            f"Task {task['task_id']} does not belong to this main session. "
            f"Use dispatch attach {task['task_id']} for an explicit handoff."
        )


def check_recursion_guard(allow_nested: bool) -> None:
    if allow_nested:
        return
    depth_raw = os.environ.get("AGENT_DISPATCH_DEPTH", "0").strip()
    try:
        depth = int(depth_raw)
    except ValueError:
        depth = 1
    if depth != 0:
        role = os.environ.get("AGENT_DISPATCH_ROLE", "delegated")
        raise SystemExit(
            f"Refusing nested dispatch: current process is already running as "
            f"AGENT_DISPATCH_ROLE={role} (AGENT_DISPATCH_DEPTH={depth}). "
            f"Pass --allow-nested before the subcommand (e.g. `dispatch.py --allow-nested ...`) only if explicitly intended."
        )


def resolve_bin(name: str) -> Optional[str]:
    found = shutil.which(name)
    if found:
        return found
    for d in _extra_bin_dirs():
        candidate = os.path.join(d, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def parse_scope_arg(value: Optional[str]) -> List[str]:
    if value is None:
        return []
    scopes = [part.strip() for part in value.split(",") if part.strip()]
    if not scopes:
        raise SystemExit("Explicit --scope must not be empty")
    return scopes


def normalize_exit_code(rc: int) -> int:
    return 128 + abs(rc) if rc < 0 else rc


def redact_secrets(text: str) -> str:
    text = re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", text)
    text = re.sub(r"(?i)(://)[^/\s@]+:[^/\s@]*@", r"\1[REDACTED]@", text)
    text = re.sub(r'''(?i)\b(authorization["']?\s*[:=]\s*["']?(?:(?:bearer|basic)\s+)?|(?:bearer|basic)\s+)[^\s,;]+''',
                  r"\1[REDACTED]", text)
    text = re.sub(r'''(?i)\b((?:[\w.-]+_)?(?:key|token|secret|password)["']?\s*[:=]\s*)(?:"[^"]*"|'[^']*'|[^\s,;]+)''',
                  r"\1[REDACTED]", text)
    return re.sub(r"\b(?:sk-|gh[po]_|github_pat_|xox[baprs]-|AKIA)[\w.-]+", "[REDACTED]", text)


def clean_git_env(base_env: Optional[Dict[str, str]] = None, *, keep_index: bool = False) -> Dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
                "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_SUPER_PREFIX", "GIT_NAMESPACE",
                "GIT_EXTERNAL_DIFF", "GIT_DIFF_OPTS", "GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS",
                "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS"):
        env.pop(key, None)
    for key in list(env):
        if key.startswith("GIT_CONFIG"):
            del env[key]
    if not keep_index:
        env.pop("GIT_INDEX_FILE", None)
    return env


def git_isolated_child_env(root: Path) -> Dict[str, str]:
    resolved = Path(root).resolve()
    return {
        "GIT_ALLOW_PROTOCOL": "file",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GCM_INTERACTIVE": "never",
        "GIT_CEILING_DIRECTORIES": str(resolved.parent),
        "GIT_DISCOVERY_ACROSS_FILESYSTEM": "0",
    }


def _git_isolation_probe_env() -> Dict[str, str]:
    env = clean_git_env()
    for key in list(env):
        if key.startswith("GIT_"):
            del env[key]
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "LC_ALL": "C",
    })
    return env


def _git_isolation_probe(root: Path) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--is-bare-repository"],
            capture_output=True, text=True, env=_git_isolation_probe_env(), timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"Cannot validate git-isolated root {root}: {exc}") from exc


def _git_isolation_dir_stat(root: Path) -> os.stat_result:
    try:
        info = root.lstat()
    except OSError as exc:
        raise SystemExit(f"git-isolated root is missing or unreadable: {root} ({exc})") from exc
    if stat.S_ISLNK(info.st_mode):
        raise SystemExit(f"git-isolated root must not be a symlink: {root}")
    if not stat.S_ISDIR(info.st_mode):
        raise SystemExit(f"git-isolated root must be a directory: {root}")
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        raise SystemExit(f"git-isolated root must be owned by the current user: {root}")
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise SystemExit(f"git-isolated root must be private (chmod 700): {root}")
    return info


def require_non_git_directory(root: Path, label: str = "git-isolated root") -> None:
    probe = _git_isolation_probe(root)
    if probe.returncode == 0:
        if probe.stdout.strip() == "true":
            raise SystemExit(f"{label} must not be a bare Git repository: {root}")
        raise SystemExit(
            f"{label} must be a non-Git directory outside any Git repository: {root}"
        )
    error = (probe.stderr or "").strip()
    if (probe.returncode != 128 or not error.startswith("fatal: not a git repository (")
            or os.path.lexists(root / ".git")):
        raise SystemExit(
            f"Cannot validate {label} {root}: {error or probe.returncode}"
        )


def validate_git_isolated_root(root: Path) -> Dict[str, Any]:
    raw = Path(root)
    info = _git_isolation_dir_stat(raw)
    canonical = raw.resolve()
    require_non_git_directory(canonical)
    identity = {"root": str(canonical), "dev": info.st_dev, "ino": info.st_ino}
    # An empty workspace snapshot alone does not exclude ignored files or directories.
    if not any(canonical.iterdir()):
        identity["initially_empty"] = True
    return identity


def git_isolation_root(state: Dict[str, Any]) -> Optional[Path]:
    identity = state.get("git_isolated")
    return Path(identity["root"]) if identity is not None else None


def validate_git_isolation(state: Dict[str, Any]) -> Optional[Path]:
    identity = state.get("git_isolated")
    if identity is None:
        return None
    root = Path(identity["root"])
    info = _git_isolation_dir_stat(root)
    if info.st_dev != identity["dev"] or info.st_ino != identity["ino"]:
        raise SystemExit(f"git-isolated root was replaced (directory identity changed): {root}")
    if root.resolve() != root:
        raise SystemExit(f"git-isolated root path now resolves elsewhere: {root}")
    if state.get("cwd") != str(root):
        raise SystemExit(
            f"Task cwd must equal the recorded git-isolated root: {state.get('cwd')!r} != {str(root)!r}"
        )
    require_non_git_directory(root)
    return root


def make_child_env(
    role: str, task_id: str, *, git_isolated_root: Optional[Path] = None,
) -> Dict[str, str]:
    env = clean_git_env()
    try:
        cur_depth = int(env.get("AGENT_DISPATCH_DEPTH", "0"))
    except ValueError:
        cur_depth = 0
    env["AGENT_DISPATCH_DEPTH"] = str(max(0, cur_depth) + 1)
    env["AGENT_DISPATCH_ROLE"] = role
    env["AGENT_DISPATCH_TASK_ID"] = task_id
    path_parts = env.get("PATH", "").split(os.pathsep)
    for d in _extra_bin_dirs():
        if os.path.isdir(d) and d not in path_parts:
            path_parts.append(d)
    env["PATH"] = os.pathsep.join(p for p in path_parts if p)
    if git_isolated_root is not None:
        env.update(git_isolated_child_env(git_isolated_root))
    return env


def ensure_dir_private(path: Path) -> None:
    if path.is_symlink():
        raise SystemExit(f"Refusing symlink state directory: {path}")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise SystemExit(f"Refusing symlink state directory: {path}")
    try:
        st = path.lstat()
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise SystemExit(
                f"Refusing state directory not owned by current user: {path} (uid={st.st_uid})"
            )
        if stat.S_IMODE(st.st_mode) & 0o077:
            os.chmod(path, 0o700)
    except OSError as exc:
        raise SystemExit(f"Cannot verify state directory permissions for {path}: {exc}")


@contextmanager
def acquire_lock(
    lock_path: Path,
    label: str,
    *,
    shared: bool = False,
    wait_sec: float = 0.0,
) -> Iterator[None]:
    ensure_dir_private(lock_path.parent)
    mode = (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB
    deadline = time.monotonic() + max(0.0, wait_sec)
    stale_retries = 3
    while True:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "r+", encoding="utf-8") as fobj:
            try:
                fcntl.flock(fobj.fileno(), mode)
            except BlockingIOError:
                pass
            else:
                try:
                    current = os.path.samestat(os.fstat(fobj.fileno()), os.lstat(lock_path))
                except FileNotFoundError:
                    current = False
                if current:
                    try:
                        yield
                    finally:
                        fcntl.flock(fobj.fileno(), fcntl.LOCK_UN)
                    return
                # A concurrent purge can unlink the inode between open and flock.
                if stale_retries:
                    stale_retries -= 1
                    continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise LockContentionError(
                f"{label} is currently locked by another dispatch process ({lock_path}). Wait for it to finish."
            )
        time.sleep(min(remaining, 0.05))


def task_lock_path(task_id: str) -> Path:
    return get_state_root() / ".locks" / f"task-{validate_task_id(task_id)}.lock"


def unlink_task_lock(task_id: str) -> None:
    """Best-effort removal of a task lock file; call only while holding exclusive task_lock."""
    try:
        task_lock_path(task_id).unlink(missing_ok=True)
    except OSError:
        pass


@contextmanager
def task_lock(task_id: str, *, shared: bool = False, wait_sec: float = 0.0) -> Iterator[None]:
    root = get_state_root()
    ensure_dir_private(root)
    valid_id = validate_task_id(task_id)
    with acquire_lock(
        task_lock_path(valid_id),
        f"Task {valid_id}",
        shared=shared,
        wait_sec=wait_sec,
    ):
        yield


def canonical_path(path: Path) -> Path:
    """Resolve links and recover on-disk spelling on case-insensitive Darwin volumes."""
    resolved = path.resolve()
    if sys.platform != "darwin" or not hasattr(fcntl, "F_GETPATH"):
        return resolved
    ancestor = resolved
    try:
        while not ancestor.exists() and ancestor != ancestor.parent:
            ancestor = ancestor.parent
        fd = os.open(ancestor, os.O_RDONLY | os.O_NONBLOCK)
        try:
            raw = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0]
        finally:
            os.close(fd)
        if raw.startswith(b"/"):
            return Path(os.fsdecode(raw)) / resolved.relative_to(ancestor)
    except (OSError, ValueError):
        pass
    return resolved


def paths_overlap(a: Path, b: Path) -> bool:
    a, b = canonical_path(a), canonical_path(b)
    return a == b or a in b.parents or b in a.parents


def is_within_dir(child: Path, parent: Path) -> bool:
    try:
        return canonical_path(child).is_relative_to(canonical_path(parent))
    except (OSError, RuntimeError, ValueError):
        return False


def is_same_child_path(actual: Path, expected_parent: Path, child_name: str) -> bool:
    return canonical_path(actual.parent) == canonical_path(expected_parent) and actual.name == child_name


def _directory_key(path: Path) -> str:
    # resolve() can preserve distinct spellings on case-insensitive volumes.
    try:
        info = path.stat()
    except (OSError, ValueError):
        return str(path)
    return f"{info.st_dev}:{info.st_ino}"


@contextmanager
def cwd_lock(cwd: Path, *, shared: bool = False, wait_sec: float = 0.0) -> Iterator[None]:
    root = get_state_root()
    ensure_dir_private(root)
    target = cwd.resolve()
    # Shared ancestor locks allow siblings to run concurrently while excluding
    # an in-place writer at any parent of this directory.
    with ExitStack() as locks:
        for path in (*reversed(target.parents), target):
            digest = hashlib.sha256(_directory_key(path).encode("utf-8")).hexdigest()[:16]
            locks.enter_context(acquire_lock(
                root / ".locks" / f"cwd-{digest}.lock", f"Workspace {path}",
                shared=shared or path != target, wait_sec=wait_sec,
            ))
        yield


@contextmanager
def worktree_meta_lock(repo_root: Path, *, wait_sec: float = 10.0) -> Iterator[None]:
    root = get_state_root()
    ensure_dir_private(root)
    digest = hashlib.sha256(_directory_key(repo_root.resolve()).encode("utf-8")).hexdigest()[:16]
    with acquire_lock(
        root / ".locks" / f"wtmeta-{digest}.lock",
        f"Worktree metadata for {repo_root}",
        shared=False,
        wait_sec=wait_sec,
    ):
        yield


def workspace_lock_target(state: Dict[str, Any], cwd: Path) -> Path:
    baseline = state.get("baseline") or {}
    if baseline.get("is_git") and baseline.get("root"):
        return Path(baseline["root"])
    return cwd


def workspace_conflict(target: Path, session_id: Optional[str], task_id: Optional[str] = None) -> Optional[str]:
    """Check saved reservations while holding the target's exclusive cwd_lock.

    State files are replaced atomically. Taking other task locks here would
    invert the task -> workspace lock order.
    """
    def candidate(task: dict) -> bool:
        return (task.get("task_id") != task_id and not task.get("use_worktree")
                and not task.get("workspace_pending") and task.get("main_session_id") != session_id
                and isinstance(task.get("rounds"), list) and not session_finished(task))

    target = target.resolve()
    target_key = _directory_key(target)
    ancestors = {_directory_key(parent) for parent in target.parents}
    ancestors.add(target_key)
    for entry, task, supported in saved_tasks(prefilter=candidate):
        if not supported:
            # A newer writer may still own this directory between rounds. Read
            # only the reservation fields, never open its snapshots for work.
            version = task.get("state_version")
            if (type(version) is not int or version <= max(SUPPORTED_VERSIONS)
                    or not candidate(task) or task.get("task_id") != entry.name
                    or not isinstance(task.get("cwd"), str) or not Path(task["cwd"]).is_absolute()
                    or not isinstance(task.get("baseline"), dict)):
                continue
            if task["baseline"].get("is_git") and not isinstance(task["baseline"].get("root"), str):
                continue
        owner = task.get("main_session_id")
        # Older standalone tasks have no finish operation. Only an interrupted
        # runner with a potentially live child can still hold this workspace.
        if not owner and not any(isinstance(item, dict) and item.get("status") == "running"
                                 for item in task["rounds"]):
            continue
        root = workspace_lock_target(task, Path(task["cwd"]))
        if _directory_key(root) in ancestors or any(_directory_key(p) == target_key for p in root.parents):
            details = [f"task {entry.name}"]
            if owner:
                details.append(f"session={owner}")
            if task.get("updated_at"):
                details.append(f"updated_at={task['updated_at']}")
            return (f"Workspace reserved by another main session ({', '.join(details)}). "
                    f"Inspect with dispatch status {entry.name}. "
                    "Wait for its owner to finish, or use --worktree or a separate directory.")
    return None


@contextmanager
def _workspace_write_guards(state: Dict[str, Any], cwd: Path, *, recovery: bool = False) -> Iterator[None]:
    if state.get("use_worktree"):
        yield
    else:
        target = workspace_lock_target(state, cwd)
        with cwd_lock(target):
            if not recovery:
                conflict = workspace_conflict(target, state.get("main_session_id"), state["task_id"])
                if conflict:
                    raise SystemExit(conflict)
            yield


@contextmanager
def _workspace_read_guards(state: Dict[str, Any], cwd: Path) -> Iterator[None]:
    if state.get("use_worktree"):
        yield
    else:
        with cwd_lock(workspace_lock_target(state, cwd), shared=True):
            yield


def validate_task_id(task_id: str) -> str:
    if (
        not task_id
        or ".." in task_id
        or "/" in task_id
        or "\\" in task_id
        or "\n" in task_id
        or "\r" in task_id
        or not TASK_ID_RE.fullmatch(task_id)
    ):
        raise SystemExit(f"Invalid task_id: {task_id!r}")
    return task_id


def validate_timeout(timeout: int) -> int:
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        raise SystemExit(f"Invalid --timeout value: {timeout!r} (must be > 0)")
    return timeout


def validate_git_ref(ref: str, label: str = "git ref") -> str:
    val = (ref or "").strip()
    if not val or val.startswith("-"):
        raise SystemExit(f"Invalid {label}: {ref!r}")
    return val


def strip_dot_slash_prefix(path: str) -> str:
    s = path
    while s.startswith("./"):
        s = s[2:]
    return s.lstrip("/")


def sanitize_task_id(raw: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", raw.strip())
    cleaned = re.sub(r"\.{2,}", "-", cleaned)
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-._")
    return cleaned[:64] or "task"


def generate_task_id(title: str) -> str:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    slug = sanitize_task_id(title.lower())[:24] if title else "task"
    return f"{stamp}-{secrets.token_hex(2)}-{slug}"


def task_dir_for(task_id: str) -> Path:
    return get_state_root() / validate_task_id(task_id)


def valid_subrepos(snapshot: dict) -> bool:
    """Check stored child paths lexically, without touching a workspace from board/list."""
    repos = snapshot.get("subrepos")
    if (not isinstance(repos, dict) or snapshot.get("is_git") is not False
            or not isinstance(snapshot.get("root"), str) or not Path(snapshot["root"]).is_absolute()):
        return False
    for name, repo in repos.items():
        path = Path(name)
        if (not name or name == "." or path.is_absolute() or ".." in path.parts or str(path) != name
                or not isinstance(repo, dict) or repo.get("is_git") is not True
                or repo.get("root") != str(Path(snapshot["root"]) / path) or repo.get("cwd_prefix") != ""
                or not isinstance(repo.get("git_identity"), str) or not repo["git_identity"]
                or "subrepos" in repo or not isinstance(repo.get("gitlinks"), dict)
                or not all(isinstance(oid, str) for oid in repo["gitlinks"].values())
                or not isinstance(repo.get("files"), dict)
                or not all(isinstance(entry, dict) for entry in repo["files"].values())
                or repo.get("coverage") not in ("full", "partial") or type(repo.get("hash_skipped")) is not bool
                or not isinstance(repo.get("warnings"), list) or "head" not in repo):
            return False
        if snapshot.get("coverage") == "full" and (
            repo["coverage"] != "full" or any(f"{name}/{link}" not in repos for link in repo["gitlinks"])
        ):
            return False
    return True


def validate_state(state: Dict[str, Any], task_id: str) -> None:
    if not isinstance(state, dict):
        raise ValueError("state must be a JSON object")
    version = state.get("state_version", 1)
    tree = state.get("worktree")
    if type(version) is not int or version not in SUPPORTED_VERSIONS:
        path = tree.get("path") if isinstance(tree, dict) else tree
        raise ValueError(f"[legacy v{version} - unsupported] task_dir={task_dir_for(task_id)} "
                         f"worktree={path or task_dir_for(task_id) / 'worktree'}; inspect manually")
    if (state.get("task_id") != task_id or not isinstance(state.get("cwd"), str)
            or not Path(state["cwd"]).is_absolute() or not isinstance(state.get("rounds"), list)
            or not isinstance(state.get("baseline"), dict) or type(state.get("use_worktree")) is not bool
            or "worktree" not in state
            or (state["use_worktree"] and not isinstance(tree, dict))
            or (not state["use_worktree"] and tree is not None)):
        raise ValueError(f"Invalid v{version} state for {task_id}")
    baseline = state["baseline"]
    if (not all(isinstance(state.get(key), str) for key in
                ("title", "created_at", "updated_at", "source_cwd", "default_worker", "default_reviewer"))
            or state.get("kind") not in TASK_KINDS or not isinstance(state.get("scope"), list)
            or not all(isinstance(pattern, str) for pattern in state["scope"])
            or not isinstance(baseline.get("files"), dict) or not isinstance(baseline.get("root"), str)
            or type(baseline.get("is_git")) is not bool or baseline.get("coverage") not in ("full", "partial")
            or not all(isinstance(entry, dict) for entry in baseline["files"].values())
            or not isinstance(baseline.get("cwd_prefix"), str) or not isinstance(baseline.get("warnings"), list)
            or type(baseline.get("hash_skipped")) is not bool or "head" not in baseline):
        raise ValueError(f"Invalid task metadata for {task_id}")
    if version == COMPOSITE_VERSION:
        if state["use_worktree"] or state.get("git_isolated") is not None or not valid_subrepos(baseline):
            raise ValueError(f"Invalid composite workspace for {task_id}")
    elif "subrepos" in baseline:
        raise ValueError(f"Invalid v2 workspace for {task_id}")
    if tree is not None and (not all(isinstance(tree.get(key), str) and tree[key] for key in
                                     ("path", "base_ref", "base_commit", "repo_root"))
                             or tree.get("apply_state") not in ("pending", "applying", "uncertain", "applied")
                             or type(tree.get("cleaned")) is not bool or type(tree.get("applied")) is not bool):
        raise ValueError(f"Invalid worktree metadata for {task_id}")
    isolated = state.get("git_isolated")
    if isolated is not None and (
        state["use_worktree"] or not isinstance(isolated, dict)
        or not isinstance(isolated.get("root"), str) or not isolated["root"]
        or not Path(isolated["root"]).is_absolute()
        or type(isolated.get("dev")) is not int or isolated["dev"] < 0
        or type(isolated.get("ino")) is not int or isolated["ino"] < 0
    ):
        raise ValueError(f"Invalid git isolation metadata for {task_id}")
    for number, record in enumerate(state["rounds"], 1):
        if (not isinstance(record, dict) or type(record.get("round")) is not int or record["round"] != number
                or record.get("role") not in ("work", "rework", "verify", "review")
                or record.get("status") not in ("running", "completed", "failed", "timeout", "interrupted")
                or "outcome" not in record or record["outcome"] not in (None, "PASS", "FAIL", "REQUEST_CHANGES", "BLOCKED", "ERROR")
                or not isinstance(record.get("observation"), dict)
                or (record["status"] != "completed" and record.get("outcome") == "PASS")):
            raise ValueError(f"Invalid round {number} for {task_id}")


def load_state(task_id: str) -> Dict[str, Any]:
    state_path = task_dir_for(task_id) / "state.json"
    if state_path.parent.is_symlink() or state_path.is_symlink():
        raise SystemExit(f"Refusing symlink task state: {state_path}")
    if not state_path.is_file():
        raise SystemExit(f"Task not found: {task_id} (expected {state_path})")
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        validate_state(data, task_id)
        return data
    except (OSError, ValueError, RecursionError) as exc:
        raise SystemExit(f"Cannot load {state_path}: {exc}") from exc


def session_finished(task: dict) -> bool:
    finished = task.get("session_finished_round")
    return type(finished) is int and finished == len(task["rounds"])


def saved_tasks(session_id: Optional[str] = None, *, include_finished: bool = False,
                prefilter: Optional[Callable[[dict], bool]] = None) -> Iterator[tuple[Path, dict, bool]]:
    root = get_state_root()
    for entry in root.iterdir() if root.is_dir() else ():
        path = entry / "state.json"
        if entry.name.startswith(".") or entry.is_symlink() or path.is_symlink() or not path.is_file():
            continue
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                continue
            version = state.get("state_version", 1)
            supported = type(version) is int and version in SUPPORTED_VERSIONS
            if session_id and (not supported or state.get("main_session_id") != session_id):
                continue
            if supported:
                if prefilter is not None and not prefilter(state):
                    continue
                validate_state(state, entry.name)
                if session_id and not include_finished and session_finished(state):
                    continue
        except (OSError, ValueError, RecursionError):
            continue
        yield entry, state, supported


def save_state(state: Dict[str, Any], *, touch_updated_at: bool = True) -> None:
    validate_state(state, state["task_id"])
    root = get_state_root()
    ensure_dir_private(root)
    tdir = task_dir_for(state["task_id"])
    ensure_dir_private(tdir)
    if touch_updated_at or not state.get("updated_at"):
        state["updated_at"] = utc_now()
    payload = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
    write_private_text(tdir / "state.json", payload)


def write_private_text(path: Path, text: str) -> None:
    write_private_bytes(path, text.encode("utf-8"))


def write_private_bytes(path: Path, data: bytes) -> None:
    tmp_path = path.with_name(f".dispatch-{secrets.token_hex(16)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(tmp_path), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(str(tmp_path), str(path))
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def ensure_cwd_exists(state: Dict[str, Any]) -> Path:
    validate_git_isolation(state)
    cwd = Path(state["cwd"])
    if not cwd.is_dir():
        hint = " (worktree may already have been cleaned up)" if state.get("use_worktree") else ""
        raise SystemExit(f"Task workspace directory does not exist: {cwd}{hint}")
    wt = state.get("worktree") or {}
    if state.get("use_worktree") and wt.get("path"):
        if not is_within_dir(cwd, Path(wt["path"])):
            raise SystemExit(f"Task workspace escapes worktree: {cwd}")
    return cwd


def read_text_arg(value: Optional[str], file_path: Optional[str], label: str) -> str:
    if value is not None and file_path is not None:
        raise SystemExit(f"Cannot provide both {label} text and {label} file.")
    if value is not None:
        return value
    if file_path is not None:
        if file_path == "-":
            return sys.stdin.read()
        p = Path(file_path)
        if not p.is_file():
            raise SystemExit(f"{label} file not found: {file_path}")
        return p.read_text(encoding="utf-8")
    raise SystemExit(f"Must provide {label} text or file.")
