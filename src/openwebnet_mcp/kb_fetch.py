"""Download a Machine KB release into the local cache.

Usage:  python -m openwebnet_mcp.kb_fetch [TAG]     (default: machine-kb-v0.2.0)

Fetches ``knowledge/manifest.json`` from the tagged Encyclopedia revision, then every
manifest-listed data artifact (schemas are skipped), verifying each SHA-256 before
publishing. Git LFS pointers served by ``raw.githubusercontent.com`` are transparently
resolved from ``media.githubusercontent.com`` and verified against both the pointer
metadata and the manifest. Nothing is published unless the whole set verifies.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

from openwebnet_mcp._paths import get_cache_dir, kb_cache_lock
from openwebnet_mcp.kb import KBError, check_schema_compatibility

logger = logging.getLogger("openwebnet_mcp.kb_fetch")

DEFAULT_TAG = "machine-kb-v0.2.0"
RAW_URL = "https://raw.githubusercontent.com/OpenWebNet-HA/OpenWebNet-Encyclopedia/{tag}/{path}"
MEDIA_URL = "https://media.githubusercontent.com/media/OpenWebNet-HA/OpenWebNet-Encyclopedia/{tag}/{path}"
_TRUSTED_HOSTS = frozenset({"raw.githubusercontent.com", "media.githubusercontent.com"})
_DATA_KINDS = {"claim_records", "id_registry", "llm_corpus", "reference_registry", "retrieval_chunks"}
_REQUIRED_KINDS = {"retrieval_chunks", "claim_records"}

_CHUNK_SIZE = 1 << 20  # 1 MiB
_TIMEOUT = 120
_LFS_POINTER_MAX_BYTES = 1024
_LFS_VERSION_LINE = "version https://git-lfs.github.com/spec/v1"
_LFS_OID_RE = re.compile(r"oid sha256:([0-9a-f]{64})")
_LFS_SIZE_RE = re.compile(r"size ([0-9]+)")
_LFS_KEY_RE = re.compile(r"[a-z0-9.-]+ .+")

_TAG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


class _TrustedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Allow redirects only over HTTPS within the fixed trusted GitHub hosts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urllib.parse.urlparse(newurl)
        if parsed.scheme != "https" or parsed.hostname not in _TRUSTED_HOSTS:
            raise ValueError(f"refusing redirect to untrusted URL {newurl!r}; nothing was written")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_TrustedRedirectHandler())


def _urlopen(url: str):
    return _OPENER.open(url, timeout=_TIMEOUT)


def _safe_target(target: Path, rel: str) -> Path:
    """Return ``target / rel``, refusing manifest paths that leave the ``knowledge/`` tree."""
    parts = Path(rel).parts
    out = (target / rel).resolve()
    if not parts or parts[0] != "knowledge" or ".." in parts or not out.is_relative_to(target.resolve()):
        raise ValueError(f"unsafe manifest path {rel!r}; nothing was written")
    return out


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r} in manifest; nothing was written")
        result[key] = value
    return result


def _parse_lfs_pointer(data: bytes) -> tuple[str, int] | None:
    """Return ``(sha256_hex, size)`` if ``data`` is a valid Git LFS pointer, else ``None``."""
    if not data or len(data) > _LFS_POINTER_MAX_BYTES:
        return None
    try:
        lines = data.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        return None
    if not lines or lines[0] != _LFS_VERSION_LINE:
        return None
    oid: str | None = None
    size: int | None = None
    for line in lines[1:]:
        if not line:
            continue
        key, sep, _ = line.partition(" ")
        if not sep:
            return None
        if key == "oid":
            match = _LFS_OID_RE.fullmatch(line)
            if oid is not None or match is None:
                return None
            oid = match.group(1)
        elif key == "size":
            match = _LFS_SIZE_RE.fullmatch(line)
            if size is not None or match is None:
                return None
            size = int(match.group(1))
        elif key == "version" or not _LFS_KEY_RE.fullmatch(line):
            return None
    if oid is None or size is None:
        return None
    return oid, size


def _stream_to_file(url: str, dest: Path) -> tuple[str, int]:
    """Stream ``url`` into ``dest`` in chunks, returning ``(sha256_hex, byte_count)``."""
    digest = hashlib.sha256()
    size = 0
    dest.parent.mkdir(parents=True, exist_ok=True)
    with _urlopen(url) as resp, dest.open("wb") as fh:
        while chunk := resp.read(_CHUNK_SIZE):
            fh.write(chunk)
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _download_to_file(tag: str, path: str, dest: Path) -> str:
    """Download ``path`` at ``tag`` into ``dest``, resolving Git LFS pointers via media.githubusercontent.com."""
    sha, size = _stream_to_file(RAW_URL.format(tag=tag, path=path), dest)
    if size <= _LFS_POINTER_MAX_BYTES:
        pointer = _parse_lfs_pointer(dest.read_bytes())
        if pointer is not None:
            expected_oid, expected_size = pointer
            sha, media_size = _stream_to_file(MEDIA_URL.format(tag=tag, path=path), dest)
            if sha != expected_oid or media_size != expected_size:
                raise ValueError(
                    f"Git LFS object mismatch for {path} at {tag} "
                    f"(expected sha256:{expected_oid} size {expected_size}, got sha256:{sha} size {media_size}); "
                    "nothing was written"
                )
    return sha


def _validate_manifest(manifest: object, target: Path) -> list[tuple[str, str]]:
    """Validate manifest structure and paths, returning ``[(path, sha256), ...]`` for data artifacts."""
    if not isinstance(manifest, dict) or not isinstance(manifest.get("artifacts"), list):
        raise ValueError("malformed manifest: expected object with 'artifacts' list; nothing was written")
    manifest_dest = _safe_target(target, "knowledge/manifest.json")
    seen_dests: set[Path] = set()
    seen_kinds: set[str] = set()
    entries: list[tuple[str, str]] = []
    for art in manifest["artifacts"]:
        if not isinstance(art, dict):
            raise ValueError("malformed manifest artifact entry; nothing was written")
        kind = art.get("kind")
        rel = art.get("path")
        expected_sha = art.get("sha256")
        if not isinstance(kind, str) or not isinstance(rel, str) or not isinstance(expected_sha, str) or not expected_sha:
            raise ValueError("malformed manifest artifact fields; nothing was written")
        if kind == "schema":
            continue
        if kind not in _DATA_KINDS:
            raise ValueError(f"unsupported manifest artifact kind {kind!r}; nothing was written")
        dest = _safe_target(target, rel)
        if dest == manifest_dest:
            raise ValueError(f"reserved manifest path {rel!r}; nothing was written")
        if dest in seen_dests:
            raise ValueError(f"duplicate manifest path {rel!r}; nothing was written")
        seen_dests.add(dest)
        seen_kinds.add(kind)
        entries.append((rel, expected_sha))
    if not _REQUIRED_KINDS.issubset(seen_kinds):
        missing = ", ".join(sorted(_REQUIRED_KINDS - seen_kinds))
        raise ValueError(f"manifest missing required artifact kind(s): {missing}; nothing was written")
    try:
        check_schema_compatibility(manifest)
    except KBError as err:
        raise ValueError(f"{err}; nothing was written") from err
    return entries


def _has_symlink_component(root: Path, rel: str) -> bool:
    cur = root
    for part in Path(rel).parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def _matches_existing(target: Path, expected: dict[str, str]) -> bool:
    if target.is_symlink() or not target.is_dir():
        return False
    kb_root = (target / "knowledge").resolve()
    for rel, expected_sha in expected.items():
        if _has_symlink_component(target, rel):
            return False
        raw_out = target / rel
        if not raw_out.is_file():
            return False
        if not raw_out.resolve().is_relative_to(kb_root):
            return False
        if _sha256_file(raw_out) != expected_sha:
            return False
    return True


def _remove_path(path: Path) -> None:
    if path.is_symlink() or not path.is_dir():
        path.unlink(missing_ok=True)
    else:
        shutil.rmtree(path)


def _publish_directory(stage_root: Path, target: Path, backup: Path, expected: dict[str, str]) -> None:
    """Publish ``stage_root`` to ``target`` on the same filesystem without exposing partial state."""
    if not target.exists() and not target.is_symlink():
        os.rename(stage_root, target)
        return
    if _matches_existing(target, expected):
        return
    os.rename(target, backup)
    try:
        os.rename(stage_root, target)
    except BaseException as err:
        try:
            os.rename(backup, target)
        except OSError as rollback_err:
            raise OSError(
                f"publication failed ({err}) and rollback failed ({rollback_err}); "
                f"previous cache retained at {backup}"
            ) from err
        raise
    try:
        _remove_path(backup)
    except OSError as cleanup_err:
        logger.warning("published %s, but failed to remove previous backup at %s: %s", target, backup, cleanup_err)


def fetch(tag: str = DEFAULT_TAG) -> Path:
    """Fetch and verify ``tag``; return the resulting ``knowledge`` directory."""
    if not _TAG_RE.fullmatch(tag) or ".." in tag:
        raise ValueError(f"invalid tag {tag!r}")
    cache_root = get_cache_dir() / "machine-kb"
    target = cache_root / tag
    # Stage under .staging/<tmp>/release/knowledge on the cache filesystem: invisible to
    # cache_root.glob("*/knowledge") and eligible for same-filesystem directory rename.
    staging_parent = cache_root / ".staging"
    staging_parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f"{tag}-", dir=staging_parent) as tmp:
        stage = Path(tmp)
        stage_root = stage / "release"
        manifest_stage = _safe_target(stage_root, "knowledge/manifest.json")
        manifest_sha = _download_to_file(tag, "knowledge/manifest.json", manifest_stage)
        manifest = json.loads(manifest_stage.read_bytes(), object_pairs_hook=_no_duplicate_keys)
        entries = _validate_manifest(manifest, target)

        expected: dict[str, str] = {"knowledge/manifest.json": manifest_sha}
        for rel, expected_sha in entries:
            stage_path = _safe_target(stage_root, rel)
            sha = _download_to_file(tag, rel, stage_path)
            if sha != expected_sha:
                raise ValueError(f"SHA-256 mismatch for {rel} at {tag}; nothing was written")
            expected[rel] = sha

        backup = staging_parent / f"backup-{stage.name}"
        with kb_cache_lock(cache_root, exclusive=True):
            _publish_directory(stage_root, target, backup, expected)
    return target / "knowledge"


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    tag = args[0] if args else DEFAULT_TAG
    try:
        kb_dir = fetch(tag)
    except (OSError, ValueError, http.client.HTTPException) as err:
        print(f"kb_fetch failed: {err}", file=sys.stderr)
        return 1
    print(f"Machine KB {tag} verified and stored in {kb_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
