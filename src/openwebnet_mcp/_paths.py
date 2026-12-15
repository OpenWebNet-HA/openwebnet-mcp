"""Path resolution and environment configuration for openwebnet-mcp."""

from __future__ import annotations

import contextlib
import logging
import os
import re
import sys
import threading
from pathlib import Path
from typing import Iterator

logger = logging.getLogger("openwebnet_mcp.paths")

_APP_NAME = "openwebnet-mcp"


class _RWLock:
    """In-process reader-writer lock paired with OS file locks for cache access."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._readers = 0
        self._writer = False

    def acquire_read(self) -> None:
        with self._cond:
            while self._writer:
                self._cond.wait()
            self._readers += 1

    def release_read(self) -> None:
        with self._cond:
            self._readers -= 1
            if self._readers == 0:
                self._cond.notify_all()

    def acquire_write(self) -> None:
        with self._cond:
            while self._writer or self._readers > 0:
                self._cond.wait()
            self._writer = True

    def release_write(self) -> None:
        with self._cond:
            self._writer = False
            self._cond.notify_all()


_CACHE_LOCKS_GUARD = threading.Lock()
_CACHE_LOCKS: dict[Path, _RWLock] = {}


def _get_rwlock(lock_path: Path) -> _RWLock:
    key = lock_path.resolve()
    with _CACHE_LOCKS_GUARD:
        lock = _CACHE_LOCKS.get(key)
        if lock is None:
            lock = _RWLock()
            _CACHE_LOCKS[key] = lock
        return lock


def managed_cache_root(path: Path) -> Path | None:
    """Return the managed ``machine-kb`` cache root owning ``path``, or ``None`` for external trees."""
    tag_dir = path.parent if path.name == "knowledge" else path
    cache_root = tag_dir.parent
    if cache_root == tag_dir:
        return None
    if cache_root.name == "machine-kb" or (cache_root / ".staging").is_dir():
        return cache_root
    return None


@contextlib.contextmanager
def kb_cache_lock(cache_root: Path, *, exclusive: bool) -> Iterator[None]:
    """Coordinate Machine KB cache readers (shared) and publishers (exclusive)."""
    lock_path = cache_root / ".staging" / ".lock"
    rwlock = _get_rwlock(lock_path)
    # Windows msvcrt.locking is exclusive only, so serialize in-process threads there too.
    use_write = exclusive or sys.platform == "win32"
    if use_write:
        rwlock.acquire_write()
    else:
        rwlock.acquire_read()
    try:
        if not exclusive and sys.platform != "win32" and lock_path.exists():
            fh = lock_path.open("rb")
        else:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            fh = lock_path.open("a+b")
        with fh:
            fh.seek(0)
            if sys.platform == "win32":  # pragma: no cover - Windows-only branch
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            else:  # pragma: no cover - POSIX-only branch
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            try:
                yield
            finally:
                fh.seek(0)
                if sys.platform == "win32":  # pragma: no cover - Windows-only branch
                    import msvcrt

                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:  # pragma: no cover - POSIX-only branch
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        if use_write:
            rwlock.release_write()
        else:
            rwlock.release_read()



def get_package_root() -> Path:
    """Return the path to src/openwebnet_mcp."""
    return Path(__file__).resolve().parent


def get_project_root() -> Path:
    """Return the repository root (2 levels up from package root)."""
    return Path(__file__).resolve().parents[2]


def get_data_dir() -> Path:
    """Return the path to the internal data directory."""
    return get_package_root() / "data"


def get_who_catalog_path() -> Path:
    """Return path to who_catalog.json (env overrideable)."""
    env_path = os.environ.get("OPENWEBNET_WHO_CATALOG_PATH")
    if env_path:
        return Path(env_path)
    return get_data_dir() / "who_catalog.json"


def get_protocol_grammar_path() -> Path:
    """Return path to protocol_grammar.json (env overrideable)."""
    env_path = os.environ.get("OPENWEBNET_GRAMMAR_PATH")
    if env_path:
        return Path(env_path)
    return get_data_dir() / "protocol_grammar.json"


def get_embedded_docs_dir() -> Path:
    """Return path to embedded documentation directory."""
    return get_data_dir() / "docs"


def get_cache_dir() -> Path:
    """Return the platform-specific runtime cache directory.

    - Windows: %LOCALAPPDATA%/openwebnet-mcp/
    - Linux: $XDG_CACHE_HOME/openwebnet-mcp/ (defaults to ~/.cache/openwebnet-mcp/)
    - macOS: ~/Library/Caches/openwebnet-mcp/
    """
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Caches"
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))

    cache = base / _APP_NAME
    cache.mkdir(parents=True, exist_ok=True)
    return cache


def get_log_dir() -> Path:
    """Return directory where server logs are stored.

    Resolution order:
    1. OPENWEBNET_LOG_DIR environment variable
    2. Platform cache directory (<cache_dir>/logs)
    """
    env_log = os.environ.get("OPENWEBNET_LOG_DIR")
    if env_log:
        p = Path(env_log)
        p.mkdir(parents=True, exist_ok=True)
        return p

    log_dir = get_cache_dir() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir


def get_external_docs_paths() -> list[Path]:
    """Return list of candidate external documentation directories to index."""
    candidates: list[Path] = []
    seen: set[str] = set()

    def _add(cand: Path):
        norm = str(cand.resolve()) if cand.exists() else str(cand)
        if cand.exists() and norm not in seen:
            candidates.append(cand)
            seen.add(norm)

    # Explicit env override
    env_docs = os.environ.get("OPENWEBNET_DOCS_PATH")
    if env_docs:
        for p in env_docs.split(os.pathsep):
            cand = Path(p.strip())
            _add(cand)

    # Standard adjacent directories
    project_root = get_project_root()
    parent_dir = project_root.parent

    if parent_dir.exists():
        _add(parent_dir / "OpenWebNet-Encyclopedia")
        _add(parent_dir / "MyHOME" / "docs")
        _add(parent_dir / "MyHOME")
        _add(parent_dir / "OpenWebNet-HA_wiki")
        _add(parent_dir / "who16_doc.txt")

    return candidates


def get_kb_dir() -> Path | None:
    """Return the Machine KB ``knowledge`` directory (the one holding manifest.json), if available.

    Resolution order:
    1. OPENWEBNET_KB_PATH environment variable (the knowledge dir, or an Encyclopedia checkout)
    2. The hash-verified download cache filled by ``python -m openwebnet_mcp.kb_fetch`` (newest release)
    3. A sibling ``OpenWebNet-Encyclopedia/knowledge`` checkout (an unverified working tree)
    """
    candidates: list[Path] = []
    env_kb = os.environ.get("OPENWEBNET_KB_PATH")
    if env_kb:
        candidates += [Path(env_kb), Path(env_kb) / "knowledge"]
    cache_root = get_cache_dir() / "machine-kb"
    if cache_root.is_dir():
        # Newest release first; compare numerically so v0.10.0 sorts above v0.9.0.
        candidates += sorted(
            cache_root.glob("*/knowledge"),
            key=lambda p: [int(n) for n in re.findall(r"\d+", p.parent.name)],
            reverse=True,
        )
    candidates.append(get_project_root().parent / "OpenWebNet-Encyclopedia" / "knowledge")
    for cand in candidates:
        if (cand / "manifest.json").is_file():
            return cand
    return None


def get_myhome_repo_path() -> Path | None:
    """Return path to MyHOME custom component repo if available."""
    env_repo = os.environ.get("MYHOME_REPO_PATH")
    if env_repo:
        p = Path(env_repo)
        if p.exists():
            return p

    cand = get_project_root().parent / "MyHOME"
    if cand.exists():
        return cand
    return None


def get_ownd_repo_path() -> Path | None:
    """Return path to OWNd repository if available."""
    env_repo = os.environ.get("OWND_REPO_PATH")
    if env_repo:
        p = Path(env_repo)
        if p.exists():
            return p

    cand = get_project_root().parent / "OWNd"
    if cand.exists():
        return cand
    return None


def resolve_oracle_index() -> tuple[Path | None, str]:
    """Resolve path to oracle index and its source tier ('env', 'sibling', 'bundled', or 'none')."""
    env_path = os.environ.get("OPENWEBNET_ORACLE_INDEX")
    if env_path:
        p = Path(env_path)
        if p.is_file():
            return p, "env"
        logger.warning(
            "OPENWEBNET_ORACLE_INDEX is set to '%s' but the file does not exist; falling back to sibling/bundled index.",
            env_path,
        )

    sibling_index = get_project_root().parent / "own-firmware-oracle" / "results" / "mcp_index.json"
    if sibling_index.is_file():
        return sibling_index, "sibling"

    bundled = get_data_dir() / "oracle_index.json"
    if bundled.is_file():
        return bundled, "bundled"

    return None, "none"


def get_oracle_index_path() -> Path | None:
    """Return path to own-firmware-oracle mcp_index.json if available.

    Resolution order:
    1. OPENWEBNET_ORACLE_INDEX environment variable (explicit file path)
    2. Sibling own-firmware-oracle checkout: <parent>/own-firmware-oracle/results/mcp_index.json
    3. Bundled internal data fallback if present: get_data_dir() / "oracle_index.json"
    """
    path, _ = resolve_oracle_index()
    return path

