"""OS Copy-on-Write tree cloning primitives, racy-git-safe diff, and fast Git status."""

from __future__ import annotations

import ctypes
import errno
import fcntl
import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def validate_identifier(value: str, label: str = "identifier") -> str:
    """Enforce ``^[a-zA-Z0-9_-]{1,64}$`` on IDs (``tx_id``, ``agent_id``)."""
    if not isinstance(value, str) or not SAFE_ID_RE.match(value):
        raise ValueError(
            f"Invalid {label}: {value!r} (must match ^[a-zA-Z0-9_-]{{1,64}}$)"
        )
    return value


def validate_rel_path(rel_path: str) -> str:
    """Reject empty paths, NUL bytes, absolute paths, and ``..`` traversal segments."""
    if not rel_path or "\x00" in rel_path:
        raise ValueError(f"Invalid relative path: {rel_path!r}")
    norm = rel_path.replace("\\", "/")
    if norm.startswith("/"):
        raise ValueError(f"Absolute path not permitted: {rel_path!r}")
    parts = norm.split("/")
    if any(p == ".." for p in parts):
        raise ValueError(f"Path traversal not permitted: {rel_path!r}")
    return norm


def assert_within(path: Path, root: Path) -> Path:
    """Verify canonical ``path`` resolves inside canonical ``root``."""
    resolved_root = Path(os.path.realpath(root))
    resolved_path = Path(os.path.realpath(path))
    if not (resolved_path == resolved_root or resolved_path.is_relative_to(resolved_root)):
        raise ValueError(f"Path escapes root directory: {path} (root={root})")
    return resolved_path


def _check_no_nul(path: Path) -> None:
    if "\x00" in str(path):
        raise ValueError(f"Path contains NUL byte: {path!r}")


def _get_clonefile_fn():
    libc = ctypes.CDLL(None, use_errno=True)
    fn = libc.clonefile
    fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32]
    fn.restype = ctypes.c_int
    return fn


def _get_renamex_np_fn():
    libc = ctypes.CDLL(None, use_errno=True)
    fn = libc.renamex_np
    fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
    fn.restype = ctypes.c_int
    return fn


def _get_renameat2_fn():
    libc = ctypes.CDLL(None, use_errno=True)
    fn = libc.renameat2
    fn.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    fn.restype = ctypes.c_int
    return fn

CloneBackend = Literal["apfs_clonefile", "linux_ficlone", "linux_overlayfs", "copy_fallback"]

# macOS <sys/clonefile.h> flags
CLONE_NOFOLLOW = 0x0001  # Do not follow symlinks at source path
CLONE_NOOWNERCOPY = 0x0002  # Do not copy ownership metadata

# macOS <sys/stdio.h> renamex_np flags
RENAME_SWAP = 0x00000002

# Linux <linux/fs.h> ioctl for reflink / CoW clone & renameat2 flags
FICLONE = 0x40049409
AT_FDCWD = -100
RENAME_EXCHANGE = 2

_FALLBACK_ERRNOS = frozenset(
    {
        errno.EXDEV,
        errno.ENOTSUP,
        errno.EOPNOTSUPP,
        errno.EINVAL,
    }
)


@dataclass(frozen=True)
class CloneResult:
    """Result metadata returned by :func:`cow_clone_tree`."""

    backend: CloneBackend
    elapsed_ms: float
    files_cloned: int


@dataclass(frozen=True)
class TreeDiff:
    """Sorted relative POSIX paths differing between two directory trees."""

    added: list[str]
    modified: list[str]
    deleted: list[str]

    def is_empty(self) -> bool:
        return not (self.added or self.modified or self.deleted)

    def all_changed(self) -> list[str]:
        return sorted(set(self.added) | set(self.modified) | set(self.deleted))


def _count_entries(root: Path) -> int:
    """Count regular files and symlinks under ``root`` using ``os.scandir``."""
    count = 0
    stack: list[Path] = [root]
    while stack:
        current = stack.pop()
        with os.scandir(current) as it:
            for entry in it:
                if entry.is_symlink():
                    count += 1
                elif entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
                else:
                    count += 1
    return count


def _clone_darwin(src: Path, dst: Path) -> CloneResult | None:
    """Attempt a single atomic macOS APFS ``clonefile(2)`` syscall with ``CLONE_NOFOLLOW``."""
    _check_no_nul(src)
    _check_no_nul(dst)
    clonefile = _get_clonefile_fn()

    t0 = time.perf_counter()
    rc = clonefile(os.fsencode(src), os.fsencode(dst), CLONE_NOFOLLOW)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    if rc != 0:
        err = ctypes.get_errno()
        if err in _FALLBACK_ERRNOS:
            return None
        raise OSError(err, os.strerror(err), str(src), str(dst))

    files_cloned = _count_entries(dst)
    return CloneResult(
        backend="apfs_clonefile",
        elapsed_ms=round(elapsed_ms, 3),
        files_cloned=files_cloned,
    )


def _clone_linux_cp_reflink(src: Path, dst: Path) -> CloneResult | None:
    """Use GNU ``cp -a --reflink=always`` for C-speed reflink cloning on Linux.

    Fails fast without copying data on non-reflink filesystems (e.g. ext4).
    """
    if shutil.which("cp") is None:
        return None
    t0 = time.perf_counter()
    proc = subprocess.run(
        ["cp", "-a", "--reflink=always", "--", str(src), str(dst)],
        capture_output=True,
        text=False,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if proc.returncode != 0:
        shutil.rmtree(dst, ignore_errors=True)
        return None
    files_cloned = _count_entries(dst)
    return CloneResult(
        backend="linux_ficlone",
        elapsed_ms=round(elapsed_ms, 3),
        files_cloned=files_cloned,
    )


def _clone_linux_ficlone(src: Path, dst: Path) -> CloneResult | None:
    """Attempt per-file Linux ``FICLONE`` reflink cloning as fallback to ``cp``."""
    t0 = time.perf_counter()
    files_cloned = 0
    first_file = True

    try:
        dst.mkdir(parents=True, exist_ok=True)
        for root, dirs, files in os.walk(src, followlinks=False):
            rel = Path(root).relative_to(src)
            dst_root = dst / rel
            dst_root.mkdir(parents=True, exist_ok=True)

            for dname in dirs:
                src_dir = Path(root) / dname
                if src_dir.is_symlink():
                    os.symlink(os.readlink(src_dir), dst_root / dname)
                    files_cloned += 1

            for fname in files:
                src_file = Path(root) / fname
                dst_file = dst_root / fname
                if src_file.is_symlink():
                    os.symlink(os.readlink(src_file), dst_file)
                    files_cloned += 1
                    continue

                with (
                    open(src_file, "rb") as sfp,
                    open(dst_file, "wb") as dfp,
                ):
                    try:
                        fcntl.ioctl(dfp.fileno(), FICLONE, sfp.fileno())
                    except OSError as exc:
                        if first_file and exc.errno in _FALLBACK_ERRNOS:
                            shutil.rmtree(dst, ignore_errors=True)
                            return None
                        raise
                    first_file = False
                shutil.copystat(src_file, dst_file, follow_symlinks=False)
                files_cloned += 1
    except OSError:
        shutil.rmtree(dst, ignore_errors=True)
        raise

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return CloneResult(
        backend="linux_ficlone",
        elapsed_ms=round(elapsed_ms, 3),
        files_cloned=files_cloned,
    )


def _clone_copy_fallback(src: Path, dst: Path) -> CloneResult:
    """Standard recursive copy preserving symlinks safely."""
    t0 = time.perf_counter()
    shutil.copytree(src, dst, symlinks=True)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    files_cloned = _count_entries(dst)
    return CloneResult(
        backend="copy_fallback",
        elapsed_ms=round(elapsed_ms, 3),
        files_cloned=files_cloned,
    )


def _build_overlayfs_opts(src: Path, upper: Path, work: Path) -> str:
    """Build OverlayFS mount options, rejecting delimiter injection (``','`` / ``':'``)."""
    for p in (src, upper, work):
        s = str(p)
        if "\x00" in s or "," in s or ":" in s:
            raise ValueError(f"Unsafe OverlayFS path containing delimiter: {s!r}")
    return f"lowerdir={src},upperdir={upper},workdir={work},userxattr"


def _clone_linux_overlayfs(src: Path, dst: Path) -> CloneResult | None:
    """Attempt an O(1) unprivileged kernel OverlayFS mount (Linux 5.13+, ``userxattr``).

    Creates sibling ``.upper`` and ``.work`` directories next to ``dst``.
    Returns ``None`` if unavailable, unsafe delimiters are present, or mount is denied.
    """
    if not sys.platform.startswith("linux") or shutil.which("mount") is None:
        return None
    upper = dst.parent / f".{dst.name}.upper"
    work = dst.parent / f".{dst.name}.work"
    try:
        opts = _build_overlayfs_opts(src, upper, work)
    except ValueError:
        return None
    t0 = time.perf_counter()
    try:
        dst.mkdir(parents=True, exist_ok=True)
        upper.mkdir(parents=True, exist_ok=True)
        work.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(
            ["mount", "-t", "overlay", "overlay", "-o", opts, "--", str(dst)],
            capture_output=True,
            text=False,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if proc.returncode != 0:
            shutil.rmtree(dst, ignore_errors=True)
            shutil.rmtree(upper, ignore_errors=True)
            shutil.rmtree(work, ignore_errors=True)
            return None
        return CloneResult(
            backend="linux_overlayfs",
            elapsed_ms=round(elapsed_ms, 3),
            files_cloned=0,
        )
    except OSError:
        shutil.rmtree(dst, ignore_errors=True)
        shutil.rmtree(upper, ignore_errors=True)
        shutil.rmtree(work, ignore_errors=True)
        return None


def atomic_swap_dirs(path_a: Path, path_b: Path) -> None:
    """Atomically exchange two directory paths on the same volume.

    - macOS: ``renamex_np(path_a, path_b, RENAME_SWAP)``
    - Linux: ``renameat2(AT_FDCWD, path_a, AT_FDCWD, path_b, RENAME_EXCHANGE)``

    Intended strictly for headless CI / evaluation sandboxes; interactive shells
    and inode-bound file watchers (``inotify``) retain the old directory inode.
    """
    _check_no_nul(path_a)
    _check_no_nul(path_b)
    a_bytes = os.fsencode(path_a)
    b_bytes = os.fsencode(path_b)

    if sys.platform == "darwin":
        renamex_np = _get_renamex_np_fn()
        rc = renamex_np(a_bytes, b_bytes, RENAME_SWAP)
    elif sys.platform.startswith("linux"):
        renameat2 = _get_renameat2_fn()
        rc = renameat2(AT_FDCWD, a_bytes, AT_FDCWD, b_bytes, RENAME_EXCHANGE)
    else:
        raise NotImplementedError(f"atomic_swap_dirs unsupported on {sys.platform}")

    if rc != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), str(path_a), str(path_b))


def cow_clone_tree(
    src: Path,
    dst: Path,
    *,
    prefer_backend: Literal["auto", "overlayfs", "copy"] = "auto",
) -> CloneResult:
    """Clone ``src`` directory tree into non-existent ``dst`` using OS CoW."""
    src_path = Path(src)
    dst_path = Path(dst)
    _check_no_nul(src_path)
    _check_no_nul(dst_path)

    if not src_path.exists():
        raise FileNotFoundError(f"Source directory does not exist: {src_path}")
    if dst_path.exists():
        raise FileExistsError(f"Destination already exists: {dst_path}")

    dst_path.parent.mkdir(parents=True, exist_ok=True)

    if prefer_backend == "copy":
        return _clone_copy_fallback(src_path, dst_path)

    if sys.platform == "darwin":
        result = _clone_darwin(src_path, dst_path)
        if result is not None:
            return result
    elif sys.platform.startswith("linux"):
        if prefer_backend == "overlayfs":
            result = _clone_linux_overlayfs(src_path, dst_path)
            if result is not None:
                return result
        result = _clone_linux_cp_reflink(src_path, dst_path)
        if result is not None:
            return result
        result = _clone_linux_ficlone(src_path, dst_path)
        if result is not None:
            return result

    return _clone_copy_fallback(src_path, dst_path)


@dataclass(frozen=True)
class _EntryMeta:
    kind: Literal["file", "symlink"]
    size: int
    mtime_ns: int
    path: Path


def _scan_tree(root: Path, ignore_dirs: frozenset[str]) -> dict[str, _EntryMeta]:
    """Scan ``root`` into a mapping of relative POSIX path -> entry metadata."""
    entries: dict[str, _EntryMeta] = {}
    root_str = str(root)
    stack: list[str] = [root_str]

    while stack:
        current = stack.pop()
        with os.scandir(current) as it:
            for entry in it:
                name = entry.name
                st = entry.stat(follow_symlinks=False)
                mode = st.st_mode
                if stat.S_ISLNK(mode):
                    rel = os.path.relpath(entry.path, root_str).replace(os.sep, "/")
                    entries[rel] = _EntryMeta(
                        kind="symlink",
                        size=st.st_size,
                        mtime_ns=st.st_mtime_ns,
                        path=Path(entry.path),
                    )
                elif stat.S_ISDIR(mode):
                    if name in ignore_dirs:
                        continue
                    stack.append(entry.path)
                elif stat.S_ISREG(mode):
                    rel = os.path.relpath(entry.path, root_str).replace(os.sep, "/")
                    entries[rel] = _EntryMeta(
                        kind="file",
                        size=st.st_size,
                        mtime_ns=st.st_mtime_ns,
                        path=Path(entry.path),
                    )
    return entries


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        for chunk in iter(lambda: fp.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def files_equal_fast(
    base: Path,
    target: Path,
    *,
    snapshot_mtime_ns: int | None = None,
) -> bool:
    """Compare two regular files or symlinks using stat fast path + racy-git guard + SHA-256."""
    bst = base.lstat()
    tst = target.lstat()
    b_is_link = stat.S_ISLNK(bst.st_mode)
    t_is_link = stat.S_ISLNK(tst.st_mode)
    if b_is_link != t_is_link:
        return False
    if b_is_link:
        return os.readlink(base) == os.readlink(target)
    if bst.st_size != tst.st_size:
        return False
    if bst.st_mtime_ns == tst.st_mtime_ns:
        # Racy-git guard: if timestamp falls on or after snapshot creation,
        # an in-place same-size edit may share the same tick; verify by hash.
        if snapshot_mtime_ns is None or tst.st_mtime_ns < snapshot_mtime_ns:
            return True
    return _sha256_file(base) == _sha256_file(target)


def diff_trees(
    base_dir: Path,
    target_dir: Path,
    ignore_dirs: frozenset[str] = frozenset({".git"}),
    *,
    snapshot_mtime_ns: int | None = None,
) -> TreeDiff:
    """Compute added, modified, and deleted relative POSIX paths.

    Uses ``(st_size, st_mtime_ns)`` as a fast path so untouched CoW-cloned
    files never have their bytes read. Applies Git's racy-git rule when
    ``snapshot_mtime_ns`` is supplied: same-size files with
    ``mtime_ns >= snapshot_mtime_ns`` are always verified with SHA-256.
    """
    base_entries = _scan_tree(Path(base_dir), ignore_dirs)
    target_entries = _scan_tree(Path(target_dir), ignore_dirs)

    added: list[str] = []
    modified: list[str] = []
    deleted: list[str] = []

    for rel, tmeta in target_entries.items():
        bmeta = base_entries.get(rel)
        if bmeta is None:
            added.append(rel)
            continue

        if bmeta.kind != tmeta.kind:
            modified.append(rel)
            continue

        if bmeta.kind == "symlink":
            if os.readlink(bmeta.path) != os.readlink(tmeta.path):
                modified.append(rel)
            continue

        if bmeta.size != tmeta.size:
            modified.append(rel)
            continue

        if bmeta.size == tmeta.size and bmeta.mtime_ns == tmeta.mtime_ns:
            if snapshot_mtime_ns is None or tmeta.mtime_ns < snapshot_mtime_ns:
                continue

        if _sha256_file(bmeta.path) != _sha256_file(tmeta.path):
            modified.append(rel)

    for rel in base_entries:
        if rel not in target_entries:
            deleted.append(rel)

    added.sort()
    modified.sort()
    deleted.sort()
    return TreeDiff(added=added, modified=modified, deleted=deleted)


def load_include_patterns(repo_root: Path) -> list[str]:
    """Load allowlisted untracked/ignored patterns from ``.worktreeinclude`` and ``.cowtxinclude``.

    Always includes default runtime files ``[".env", ".env.local"]`` without duplicates.
    Strips whitespace, ignores blank lines and ``#`` comments.
    """
    defaults = [".env", ".env.local"]
    seen: set[str] = set()
    patterns: list[str] = []

    def _add(pat: str) -> None:
        norm = pat.strip().replace("\\", "/")
        if not norm or norm.startswith("#"):
            return
        if norm not in seen:
            seen.add(norm)
            patterns.append(norm)

    for default in defaults:
        _add(default)

    for filename in (".worktreeinclude", ".cowtxinclude"):
        cfg = Path(repo_root) / filename
        if not cfg.is_file():
            continue
        for line in cfg.read_text(encoding="utf-8", errors="replace").splitlines():
            _add(line)

    return patterns


def _expand_include_paths(repo_root: Path, patterns: tuple[str, ...] | list[str]) -> list[str]:
    """Resolve explicit relative paths and simple globs without walking ``node_modules/``."""
    resolved: list[str] = []
    seen: set[str] = set()
    negated: list[str] = []
    positives: list[str] = []

    for pat in patterns:
        if pat.startswith("!"):
            negated.append(pat[1:].lstrip("/"))
        else:
            positives.append(pat.lstrip("/"))

    def _is_negated(rel: str) -> bool:
        from fnmatch import fnmatch

        return any(fnmatch(rel, neg) for neg in negated)

    for pat in positives:
        if any(ch in pat for ch in "*?["):
            # Glob safely only within matched parent (never ** across node_modules).
            for match in sorted(repo_root.glob(pat)):
                if "node_modules" in match.parts or ".git" in match.parts:
                    continue
                if match.is_file() or match.is_symlink():
                    rel = match.relative_to(repo_root).as_posix()
                    if rel not in seen and not _is_negated(rel):
                        seen.add(rel)
                        resolved.append(rel)
        else:
            if pat not in seen and not _is_negated(pat):
                seen.add(pat)
                resolved.append(pat)

    return resolved


def fast_git_dirty_signature(
    repo_root: Path,
    *,
    include_allowlist: tuple[str, ...] | list[str] | None = None,
) -> str | None:
    """Compute a fast dirty-state signature using ``git status --porcelain=v2 -z``.

    Skips ignored dependency caches (``node_modules/``, ``target/``, ``.venv/``)
    in C while still capturing dirty tracked/untracked edits and allowlisted
    runtime files from ``.worktreeinclude`` / ``.cowtxinclude`` via direct
    ``lstat()`` + SHA-256 when present.

    Returns ``None`` if ``repo_root`` is not a Git repository.
    """
    git_dir = repo_root / ".git"
    if not git_dir.exists():
        return None

    proc = subprocess.run(
        ["git", "status", "--porcelain=v2", "--branch", "-z"],
        cwd=str(repo_root),
        capture_output=True,
        text=False,
    )
    if proc.returncode != 0:
        return None

    h = hashlib.sha256()
    h.update(proc.stdout)

    # Also hash any dirty tracked/untracked files listed in porcelain output
    # so content edits on an already-modified file bump the signature.
    tokens = proc.stdout.split(b"\0")
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if not tok:
            i += 1
            continue
        text = tok.decode("utf-8", errors="surrogateescape")
        rel: str | None = None
        if text.startswith(("1 ", "2 ")):
            # Ordinary or renamed entry: path is after the 8th/9th space.
            parts = text.split(" ", 8 if text.startswith("1 ") else 9)
            rel = parts[-1]
            if text.startswith("2 "):
                i += 1  # skip origPath token
        elif text.startswith("? "):
            rel = text[2:]
        if rel is not None:
            p = repo_root / rel
            try:
                st = p.lstat()
                if stat.S_ISREG(st.st_mode):
                    h.update(f"\0{rel}:{st.st_size}:{st.st_mtime_ns}".encode())
                    h.update(_sha256_file(p).encode())
                elif stat.S_ISLNK(st.st_mode):
                    h.update(f"\0{rel}:L:{os.readlink(p)}".encode())
            except OSError:
                h.update(f"\0{rel}:MISSING".encode())
        i += 1

    # Explicitly check allowlisted ignored runtime files (.env, .worktreeinclude, .cowtxinclude).
    patterns = (
        list(include_allowlist)
        if include_allowlist is not None
        else load_include_patterns(repo_root)
    )
    for rel_inc in _expand_include_paths(repo_root, patterns):
        p = repo_root / rel_inc
        if p.exists() or p.is_symlink():
            try:
                st = p.lstat()
                if stat.S_ISREG(st.st_mode):
                    h.update(f"\0INC:{rel_inc}:{st.st_size}:{st.st_mtime_ns}".encode())
                    h.update(_sha256_file(p).encode())
                elif stat.S_ISLNK(st.st_mode):
                    h.update(f"\0INC:{rel_inc}:L:{os.readlink(p)}".encode())
            except OSError:
                pass

    return h.hexdigest()
