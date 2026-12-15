"""Download a Machine KB release into the local cache.

Usage:  python -m openwebnet_mcp.kb_fetch [TAG]     (default: machine-kb-v0.2.0)

Fetches ``knowledge/manifest.json`` from the tagged Encyclopedia revision, then every
manifest-listed data artifact (schemas are skipped), verifying each SHA-256 before it is
written. Git LFS pointers served by ``raw.githubusercontent.com`` are transparently
resolved from ``media.githubusercontent.com``. Nothing is written to the cache unless the
whole set verifies.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sys
import tempfile
import urllib.request
from pathlib import Path

from openwebnet_mcp._paths import get_cache_dir

DEFAULT_TAG = "machine-kb-v0.2.0"
RAW_URL = "https://raw.githubusercontent.com/OpenWebNet-HA/OpenWebNet-Encyclopedia/{tag}/{path}"
MEDIA_URL = "https://media.githubusercontent.com/media/OpenWebNet-HA/OpenWebNet-Encyclopedia/{tag}/{path}"
_DATA_KINDS = {"claim_records", "id_registry", "llm_corpus", "reference_registry", "retrieval_chunks"}

_CHUNK_SIZE = 1 << 20  # 1 MiB
_TIMEOUT = 120
_LFS_POINTER_MAX_BYTES = 1024
_LFS_VERSION_LINE = "version https://git-lfs.github.com/spec/v1"
_LFS_OID_RE = re.compile(r"oid sha256:([0-9a-f]{64})")
_LFS_SIZE_RE = re.compile(r"size ([0-9]+)")
_LFS_KEY_RE = re.compile(r"[a-z0-9.-]+ .+")

_TAG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def _safe_target(target: Path, rel: str) -> Path:
    """Return ``target / rel``, refusing manifest paths that leave the ``knowledge/`` tree."""
    parts = Path(rel).parts
    out = (target / rel).resolve()
    if not parts or parts[0] != "knowledge" or ".." in parts or not out.is_relative_to(target.resolve()):
        raise ValueError(f"unsafe manifest path {rel!r}; nothing was written")
    return out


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
        if match := _LFS_OID_RE.fullmatch(line):
            oid = match.group(1)
        elif match := _LFS_SIZE_RE.fullmatch(line):
            size = int(match.group(1))
        elif not _LFS_KEY_RE.fullmatch(line):
            return None
    if oid is None or size is None:
        return None
    return oid, size


def _stream_to_file(url: str, dest: Path) -> tuple[str, int]:
    """Stream ``url`` into ``dest`` in chunks, returning ``(sha256_hex, byte_count)``."""
    digest = hashlib.sha256()
    size = 0
    dest.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(url, timeout=_TIMEOUT) as resp, dest.open("wb") as fh:  # noqa: S310 - fixed https host
        while chunk := resp.read(_CHUNK_SIZE):
            fh.write(chunk)
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _download_to_file(tag: str, path: str, dest: Path) -> str:
    """Download ``path`` at ``tag`` into ``dest``, resolving Git LFS pointers via media.githubusercontent.com."""
    sha, size = _stream_to_file(RAW_URL.format(tag=tag, path=path), dest)
    if size <= _LFS_POINTER_MAX_BYTES and _parse_lfs_pointer(dest.read_bytes()) is not None:
        sha, _ = _stream_to_file(MEDIA_URL.format(tag=tag, path=path), dest)
    return sha


def fetch(tag: str = DEFAULT_TAG) -> Path:
    """Fetch and verify ``tag``; return the resulting ``knowledge`` directory."""
    if not _TAG_RE.fullmatch(tag) or ".." in tag:
        raise ValueError(f"invalid tag {tag!r}")
    target = get_cache_dir() / "machine-kb" / tag
    with tempfile.TemporaryDirectory(prefix="openwebnet-kb-") as tmp:
        stage = Path(tmp)
        manifest_stage = _safe_target(stage, "knowledge/manifest.json")
        _download_to_file(tag, "knowledge/manifest.json", manifest_stage)
        manifest = json.loads(manifest_stage.read_bytes())

        staged: dict[str, Path] = {}
        for art in manifest["artifacts"]:
            if art["kind"] not in _DATA_KINDS:
                continue
            _safe_target(target, art["path"])  # validate before downloading
            stage_path = _safe_target(stage, art["path"])
            sha = _download_to_file(tag, art["path"], stage_path)
            if sha != art["sha256"]:
                raise ValueError(f"SHA-256 mismatch for {art['path']} at {tag}; nothing was written")
            staged[art["path"]] = stage_path

        # Move data artifacts first and manifest.json last so get_kb_dir() never sees a partial cache.
        staged["knowledge/manifest.json"] = manifest_stage
        for rel, stage_path in staged.items():
            out = _safe_target(target, rel)
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(stage_path), str(out))
    return target / "knowledge"


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    tag = args[0] if args else DEFAULT_TAG
    try:
        kb_dir = fetch(tag)
    except (OSError, ValueError) as err:
        print(f"kb_fetch failed: {err}", file=sys.stderr)
        return 1
    print(f"Machine KB {tag} verified and stored in {kb_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
