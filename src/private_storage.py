"""Private operational storage, outside git by construction.

Operational state (approvals, audit trail, run state, history) belongs in
private storage, never in a tracked path. This adapter is the single door
for that state:

* The root is configurable (``PRIVATE_STORAGE_DIR``) and defaults to a
  per-user data directory outside any checkout.
* A root inside a git worktree is refused, always. That covers the public
  release and a private copy alike: operational data committed to a private
  repository still lives in git history forever, so "private repo" is not
  private enough for this state.
* Writes are atomic (temp file + rename) with owner-only permissions.
* Names are sanitized: no path traversal out of a namespace.

No external service is invented here. The private copy points
``PRIVATE_STORAGE_DIR`` at a mounted private volume, an encrypted folder,
or a synced private directory; the code only needs a local path.
"""
import hashlib
import json
import os
import re
import shutil

ENV_VAR = "PRIVATE_STORAGE_DIR"
NAMESPACES = ("approvals", "audit", "state", "trace", "history",
              "notifications", "shadow")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class PrivateStorageError(Exception):
    """Base error for private-storage refusals and failures."""


class UnsafeStoragePath(PrivateStorageError):
    """The configured root would put operational data inside git."""


def _is_inside_git_worktree(path):
    """True when `path` or any ancestor contains a `.git` entry."""
    current = os.path.abspath(path)
    while True:
        if os.path.exists(os.path.join(current, ".git")):
            return True
        parent = os.path.dirname(current)
        if parent == current:
            return False
        current = parent


def default_storage_root(env=None):
    env = os.environ if env is None else env
    configured = (env.get(ENV_VAR) or "").strip()
    if configured:
        return os.path.abspath(os.path.expanduser(configured))
    xdg = (env.get("XDG_DATA_HOME") or "").strip()
    base = os.path.expanduser(xdg) if xdg else os.path.expanduser("~/.local/share")
    return os.path.join(base, "job-hunt-pipeline")


def resolve_storage_root(env=None, root=None):
    """Resolve and validate the storage root, refusing git worktrees."""
    resolved = os.path.abspath(os.path.expanduser(root)) if root \
        else default_storage_root(env)
    if _is_inside_git_worktree(resolved):
        raise UnsafeStoragePath(
            f"refusing operational storage inside a git worktree: {resolved}. "
            f"Point {ENV_VAR} at a private directory outside any checkout.")
    return resolved


class PrivateStorage:
    """JSON/JSONL state under a validated private root.

    Construction validates the root but creates nothing; directories appear
    on first write, so read-only checks never mutate the filesystem.
    """

    def __init__(self, root=None, env=None):
        self.root = resolve_storage_root(env=env, root=root)

    def _namespace_dir(self, namespace):
        if namespace not in NAMESPACES:
            raise PrivateStorageError(
                f"unknown namespace {namespace!r}; expected one of {NAMESPACES}")
        return os.path.join(self.root, namespace)

    def _path(self, namespace, name):
        if not _NAME_RE.match(name or "") or ".." in name:
            raise PrivateStorageError(f"unsafe storage name: {name!r}")
        return os.path.join(self._namespace_dir(namespace), name)

    def _ensure_dir(self, path):
        os.makedirs(path, mode=0o700, exist_ok=True)
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass

    def write_json(self, namespace, name, payload):
        path = self._path(namespace, name)
        self._ensure_dir(os.path.dirname(path))
        tmp = f"{path}.tmp-{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, sort_keys=True)
            f.write("\n")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
        return path

    def read_json(self, namespace, name, default=None):
        path = self._path(namespace, name)
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return default

    def append_jsonl(self, namespace, name, record):
        path = self._path(namespace, name)
        self._ensure_dir(os.path.dirname(path))
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, (json.dumps(record, sort_keys=True) + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        return path

    def read_jsonl(self, namespace, name):
        path = self._path(namespace, name)
        try:
            with open(path, encoding="utf-8") as f:
                return [json.loads(line) for line in f if line.strip()]
        except FileNotFoundError:
            return []

    def list_names(self, namespace):
        directory = self._namespace_dir(namespace)
        try:
            return sorted(n for n in os.listdir(directory)
                          if not n.startswith(".") and ".tmp-" not in n)
        except FileNotFoundError:
            return []


LEGACY_OPERATIONAL_DIRS = ("data", "digests", "tracker", "generated_docs")


def _file_manifest(source_root):
    """Metadata-only manifest of legacy operational files (no content)."""
    entries = []
    for dirname in LEGACY_OPERATIONAL_DIRS:
        base = os.path.join(source_root, dirname)
        if not os.path.isdir(base):
            continue
        for dirpath, _dirnames, filenames in os.walk(base):
            for filename in sorted(filenames):
                path = os.path.join(dirpath, filename)
                digest = hashlib.sha256()
                with open(path, "rb") as f:
                    for chunk in iter(lambda: f.read(65536), b""):
                        digest.update(chunk)
                entries.append({
                    "relative_path": os.path.relpath(path, source_root),
                    "bytes": os.path.getsize(path),
                    "sha256": digest.hexdigest(),
                })
    return entries


def migrate_legacy_operational_data(source_root, storage, dry_run=True):
    """Copy legacy in-repo operational dirs into private storage.

    Dry-run by default: returns the metadata manifest and copies nothing.
    The source is never deleted or modified; removing the old copies (and
    dealing with git history that already contains them) stays a deliberate
    human step, documented in docs/PRIVACY.md. The destination is the
    validated private root, so migration can never target a git worktree.
    """
    source_root = os.path.abspath(source_root)
    if os.path.commonpath([source_root, storage.root]) == source_root:
        raise UnsafeStoragePath(
            "private storage root must not live inside the legacy source tree")
    manifest = _file_manifest(source_root)
    copied = 0
    if not dry_run:
        for entry in manifest:
            src = os.path.join(source_root, entry["relative_path"])
            dst = os.path.join(storage.root, "history", "legacy",
                               entry["relative_path"])
            os.makedirs(os.path.dirname(dst), mode=0o700, exist_ok=True)
            shutil.copy2(src, dst)
            try:
                os.chmod(dst, 0o600)
            except OSError:
                pass
            copied += 1
    return {"dry_run": dry_run, "files": manifest, "copied": copied,
            "total_bytes": sum(e["bytes"] for e in manifest)}
