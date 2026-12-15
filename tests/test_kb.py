"""Tests for the Machine KB consumer (kb, kb_format, kb_fetch, server tools)."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import threading
import urllib.request
from pathlib import Path

import pytest

from openwebnet_mcp import kb as kb_mod
from openwebnet_mcp import kb_fetch, server
from openwebnet_mcp import _paths as paths_mod
from openwebnet_mcp._paths import get_kb_dir
from openwebnet_mcp.kb import KBError, MachineKB, clean_statement
from openwebnet_mcp.kb_format import format_record, format_status

_APP = {"domain": "protocol", "state": "applies", "target": "OpenWebNet WHO 2", "version": {"state": "unknown"}}


def _rec(kind: str, rid: str, **extra):
    base = {
        "id": rid,
        "kind": kind,
        "label": extra.pop("label", rid),
        "applicability": _APP,
        "epistemic_status": extra.pop("epistemic_status", "specified"),
        "confidence": "high",
        "provenance": [
            {
                "evidence_class": "canonical_documentation",
                "location": {"path": "functional/who-2/dimensions.md", "section_id": "ownkb:section:d1:s1"},
            }
        ],
        "cautions": [],
        "questions": [],
        "relationships": [],
    }
    base.update(extra)
    return base


def _write_jsonl(path: Path, records: list[dict]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = "".join(json.dumps(r, sort_keys=True) + "\n" for r in records).encode()
    path.write_bytes(data)  # bytes: text mode would rewrite newlines on Windows and change the hash
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def kb_dir(tmp_path: Path) -> Path:
    root = tmp_path / "knowledge"
    chunk = {
        "id": "ownkb:chunk:r000001",
        "kind": "retrieval_chunk",
        "label": "Shutter level",
        "section_id": "ownkb:section:d1:s1",
        "section_path": ["DIMENSION 10", "Shutter level"],
        "source_path": "functional/who-2/dimensions.md",
        "namespace_context": {"area": "functional"},
        "provenance": {"evidence_class": "canonical_documentation"},
        "qualification_cues": {"uncertainty_cues": ["unknown"], "caution_cues": [], "applicability_cues": []},
        "reference_ids": [],
        "text": "| `255` | Unknown position |",
    }
    claims = [
        _rec("claim", "ownkb:claim:c000001", label="Target level", statement="255 is not a target position.",
             cautions=["ownkb:caution:k000001"], questions=["ownkb:question:q000001"], value={"state": "known"}),
        _rec("claim", "ownkb:claim:c000002", label="Open volume", statement="Volume step size is unresolved.",
             epistemic_status="unresolved", value={"state": "unresolved", "reason": "no capture"}),
        _rec("claim", "ownkb:claim:c000003", label="Leaky table",
             statement="Table context: {'text': 'Scope', 'inline': []} | more", value={"state": "known"}),
    ]
    refs = {
        "cautions": [_rec("caution", "ownkb:caution:k000001", text="Do not merge namespaces.")],
        "questions": [_rec("question", "ownkb:question:q000001", text="Which capture?", resolution_state="open")],
    }
    hashes = {
        "retrieval/chunks.jsonl": _write_jsonl(root / "retrieval" / "chunks.jsonl", [chunk]),
        "claims/claims.jsonl": _write_jsonl(root / "claims" / "claims.jsonl", claims),
    }
    artifacts = [
        {"kind": "retrieval_chunks", "path": "knowledge/retrieval/chunks.jsonl", "sha256": hashes["retrieval/chunks.jsonl"]},
        {"kind": "claim_records", "path": "knowledge/claims/claims.jsonl", "sha256": hashes["claims/claims.jsonl"]},
        {"kind": "schema", "path": "knowledge/schema/record.schema.json", "sha256": "0" * 64},
    ]
    for name in ("cautions", "entities", "glossary", "namespaces", "questions", "relationships", "sources"):
        digest = _write_jsonl(root / "reference" / f"{name}.jsonl", refs.get(name, []))
        artifacts.append({"kind": "reference_registry", "path": f"knowledge/reference/{name}.jsonl", "sha256": digest})
    manifest = {
        "schema_compatibility_version": "0.1.0",
        "generator_version": "test",
        "input_content_sha256": "abc",
        "artifacts": artifacts,
    }
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return root


def test_load_search_and_lookup(kb_dir):
    kb = MachineKB(kb_dir)
    assert kb.load() and kb.hashes_verified
    hits = kb.search("shutter unknown position 255")
    assert hits[0]["id"] == "ownkb:chunk:r000001"
    assert kb.search("volume", kind="claim", epistemic_status="unresolved")[0]["id"] == "ownkb:claim:c000002"
    assert kb.search("volume", epistemic_status="specified") == []
    assert kb.search("255", area="functional", kind="chunk")
    assert kb.search("255", area="protocol") == []
    assert kb.search("!!!") == []
    assert kb.get("ownkb:caution:k000001")["text"].startswith("Do not")
    assert kb.get("ownkb:missing") is None
    status = kb.status()
    assert status["claims"] == 3 and status["claims_with_degraded_statement"] == 1


def test_degraded_statement_points_to_chunk(kb_dir):
    kb = MachineKB(kb_dir)
    kb.load()
    text, degraded = clean_statement(kb.claims["ownkb:claim:c000003"]["statement"])
    assert degraded and "{'text'" not in text
    assert clean_statement("plain")[1] is False
    assert kb.chunk_for_claim(kb.claims["ownkb:claim:c000003"])["id"] == "ownkb:chunk:r000001"


def test_hash_mismatch_warns_but_strict_refuses(kb_dir):
    (kb_dir / "reference" / "sources.jsonl").write_bytes(b'{"id":"ownkb:source:s1","kind":"source"}\n')
    kb = MachineKB(kb_dir)
    assert kb.load() and not kb.hashes_verified
    assert kb.hash_mismatches == ["knowledge/reference/sources.jsonl"]
    strict = MachineKB(kb_dir, strict=True)
    assert not strict.load() and "SHA-256 mismatch" in strict.load_error


def test_unsupported_version_and_missing(kb_dir, tmp_path, monkeypatch):
    manifest = json.loads((kb_dir / "manifest.json").read_text())
    manifest["schema_compatibility_version"] = "1.0.0"
    (kb_dir / "manifest.json").write_text(json.dumps(manifest))
    kb = MachineKB(kb_dir)
    assert not kb.load() and "not supported" in kb.load_error

    monkeypatch.setattr("openwebnet_mcp.kb.get_kb_dir", lambda: None)
    missing = MachineKB()
    assert not missing.load() and "OPENWEBNET_KB_PATH" in missing.load_error
    assert "false" in format_status(missing.status())

    with pytest.raises(KBError):
        MachineKB(tmp_path)._load_from(tmp_path)


def test_get_kb_dir_env(kb_dir, monkeypatch):
    monkeypatch.setenv("OPENWEBNET_KB_PATH", str(kb_dir))
    assert get_kb_dir() == kb_dir
    monkeypatch.setenv("OPENWEBNET_KB_PATH", str(kb_dir.parent))  # Encyclopedia-root style
    assert get_kb_dir() == kb_dir


class _FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class _ChunkCheckedResponse:
    """Enforces bounded reads and optionally injects a mid-stream failure."""

    def __init__(self, data: bytes, *, fail_after_first: Exception | None = None) -> None:
        self._buf = io.BytesIO(data)
        self._fail_after_first = fail_after_first
        self._reads = 0

    def read(self, size: int = -1) -> bytes:
        assert size > 0, "unbounded read() is forbidden during streaming download"
        if self._fail_after_first is not None and self._reads >= 1:
            raise self._fail_after_first
        self._reads += 1
        return self._buf.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self._buf.close()


def _kb_raw_files(kb_dir: Path, tag: str) -> dict[str, bytes]:
    manifest = (kb_dir / "manifest.json").read_bytes()
    urls = {kb_fetch.RAW_URL.format(tag=tag, path="knowledge/manifest.json"): manifest}
    for art in json.loads(manifest)["artifacts"]:
        if art["kind"] != "schema":
            urls[kb_fetch.RAW_URL.format(tag=tag, path=art["path"])] = (kb_dir.parent / art["path"]).read_bytes()
    return urls


def _lfs_pointer(oid: str, size: int) -> bytes:
    return (
        "version https://git-lfs.github.com/spec/v1\n"
        f"oid sha256:{oid}\n"
        f"size {size}\n"
    ).encode("utf-8")


def test_kb_fetch_default_tag():
    assert kb_fetch.DEFAULT_TAG == "machine-kb-v0.2.0"


def test_kb_fetch_verifies_and_writes(kb_dir, tmp_path, monkeypatch):
    monkeypatch.setattr(kb_fetch, "get_cache_dir", lambda: tmp_path / "cache")
    urls = _kb_raw_files(kb_dir, "t1")
    seen: list[str] = []

    def fake_open(url: str):
        seen.append(url)
        return _FakeResponse(urls[url])

    monkeypatch.setattr(kb_fetch, "_urlopen", fake_open)
    out = kb_fetch.fetch("t1")
    assert (out / "claims" / "claims.jsonl").is_file()
    assert MachineKB(out, strict=True).load()  # schema entries are skipped on load
    assert seen and all(u.startswith("https://raw.githubusercontent.com/") for u in seen)

    # Identical retry reuses the verified cache in place without calling os.rename.
    renames: list[tuple] = []
    monkeypatch.setattr(kb_fetch.os, "rename", lambda src, dst: renames.append((src, dst)))
    assert kb_fetch.main(["t1"]) == 0
    assert renames == []

    urls_t2 = _kb_raw_files(kb_dir, "t2")
    urls_t2[kb_fetch.RAW_URL.format(tag="t2", path="knowledge/claims/claims.jsonl")] = b"tampered"
    monkeypatch.setattr(kb_fetch, "_urlopen", lambda url: _FakeResponse(urls_t2[url]))
    with pytest.raises(ValueError, match="mismatch"):
        kb_fetch.fetch("t2")
    assert not (tmp_path / "cache" / "machine-kb" / "t2").exists()
    assert kb_fetch.main(["t2"]) == 1


def test_kb_fetch_lfs_pointer_fallback_and_mismatch(kb_dir, tmp_path, monkeypatch):
    monkeypatch.setattr(kb_fetch, "get_cache_dir", lambda: tmp_path / "cache")
    claims_path = "knowledge/claims/claims.jsonl"
    claims_bytes = (kb_dir / "claims" / "claims.jsonl").read_bytes()
    claims_sha = hashlib.sha256(claims_bytes).hexdigest()
    pointer = _lfs_pointer(claims_sha, len(claims_bytes))

    # LFS pointer on raw.githubusercontent.com triggers media.githubusercontent.com fallback and verifies.
    urls = _kb_raw_files(kb_dir, "lfs-ok")
    raw_claims_url = kb_fetch.RAW_URL.format(tag="lfs-ok", path=claims_path)
    media_claims_url = kb_fetch.MEDIA_URL.format(tag="lfs-ok", path=claims_path)
    urls[raw_claims_url] = pointer
    urls[media_claims_url] = claims_bytes
    seen: list[str] = []

    def fake_open(url: str):
        seen.append(url)
        return _FakeResponse(urls[url])

    monkeypatch.setattr(kb_fetch, "_urlopen", fake_open)
    out = kb_fetch.fetch("lfs-ok")
    assert (out / "claims" / "claims.jsonl").read_bytes() == claims_bytes
    assert MachineKB(out, strict=True).load()
    assert [u for u in seen if u.startswith("https://media.githubusercontent.com/")] == [media_claims_url]
    assert seen.index(raw_claims_url) < seen.index(media_claims_url)

    # Wrong pointer OID fails even when media bytes match the manifest.
    bad_oid_urls = _kb_raw_files(kb_dir, "lfs-bad-oid")
    bad_oid_urls[kb_fetch.RAW_URL.format(tag="lfs-bad-oid", path=claims_path)] = _lfs_pointer("0" * 64, len(claims_bytes))
    bad_oid_urls[kb_fetch.MEDIA_URL.format(tag="lfs-bad-oid", path=claims_path)] = claims_bytes
    monkeypatch.setattr(kb_fetch, "_urlopen", lambda url: _FakeResponse(bad_oid_urls[url]))
    with pytest.raises(ValueError, match="Git LFS object mismatch"):
        kb_fetch.fetch("lfs-bad-oid")
    assert not (tmp_path / "cache" / "machine-kb" / "lfs-bad-oid").exists()

    # Wrong pointer size fails even when media bytes match both pointer OID and manifest.
    bad_size_urls = _kb_raw_files(kb_dir, "lfs-bad-size")
    bad_size_urls[kb_fetch.RAW_URL.format(tag="lfs-bad-size", path=claims_path)] = _lfs_pointer(claims_sha, len(claims_bytes) + 1)
    bad_size_urls[kb_fetch.MEDIA_URL.format(tag="lfs-bad-size", path=claims_path)] = claims_bytes
    monkeypatch.setattr(kb_fetch, "_urlopen", lambda url: _FakeResponse(bad_size_urls[url]))
    with pytest.raises(ValueError, match="Git LFS object mismatch"):
        kb_fetch.fetch("lfs-bad-size")
    assert not (tmp_path / "cache" / "machine-kb" / "lfs-bad-size").exists()

    # Pointer-backed manifest rejects media that disagrees with the pointer.
    manifest_bytes = (kb_dir / "manifest.json").read_bytes()
    bad_manifest_urls = _kb_raw_files(kb_dir, "lfs-bad-manifest")
    bad_manifest_urls[kb_fetch.RAW_URL.format(tag="lfs-bad-manifest", path="knowledge/manifest.json")] = _lfs_pointer(
        "f" * 64, len(manifest_bytes)
    )
    bad_manifest_urls[kb_fetch.MEDIA_URL.format(tag="lfs-bad-manifest", path="knowledge/manifest.json")] = manifest_bytes
    monkeypatch.setattr(kb_fetch, "_urlopen", lambda url: _FakeResponse(bad_manifest_urls[url]))
    with pytest.raises(ValueError, match="Git LFS object mismatch"):
        kb_fetch.fetch("lfs-bad-manifest")
    assert not (tmp_path / "cache" / "machine-kb" / "lfs-bad-manifest").exists()

    # Media matching the pointer but disagreeing with the manifest fails the manifest SHA-256 check.
    other_bytes = b"corrupted lfs payload"
    bad_manifest_match = _kb_raw_files(kb_dir, "lfs-manifest-mismatch")
    bad_manifest_match[kb_fetch.RAW_URL.format(tag="lfs-manifest-mismatch", path=claims_path)] = _lfs_pointer(
        hashlib.sha256(other_bytes).hexdigest(), len(other_bytes)
    )
    bad_manifest_match[kb_fetch.MEDIA_URL.format(tag="lfs-manifest-mismatch", path=claims_path)] = other_bytes
    monkeypatch.setattr(kb_fetch, "_urlopen", lambda url: _FakeResponse(bad_manifest_match[url]))
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        kb_fetch.fetch("lfs-manifest-mismatch")
    assert not (tmp_path / "cache" / "machine-kb" / "lfs-manifest-mismatch").exists()


def test_parse_lfs_pointer_cases():
    valid = (
        "version https://git-lfs.github.com/spec/v1\r\n"
        f"oid sha256:{'a' * 64}\r\n"
        "size 42\r\n"
        "ext-0-foo bar\r\n"
        "\r\n"
    ).encode("utf-8")
    assert kb_fetch._parse_lfs_pointer(valid) == ("a" * 64, 42)
    assert kb_fetch._parse_lfs_pointer(b"") is None
    assert kb_fetch._parse_lfs_pointer(b"x" * 2048) is None
    assert kb_fetch._parse_lfs_pointer(b"\xff\xfe") is None
    assert kb_fetch._parse_lfs_pointer(b"not a pointer\n") is None
    assert kb_fetch._parse_lfs_pointer(b"version https://git-lfs.github.com/spec/v1\nnospace\n") is None
    assert kb_fetch._parse_lfs_pointer(b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"a" * 64) is None
    # Reject malformed or duplicate reserved fields.
    base = f"version https://git-lfs.github.com/spec/v1\noid sha256:{'a' * 64}\nsize 42\n"
    assert kb_fetch._parse_lfs_pointer((base + f"oid sha256:{'b' * 64}\n").encode()) is None
    assert kb_fetch._parse_lfs_pointer((base + "oid invalid\n").encode()) is None
    assert kb_fetch._parse_lfs_pointer((base + "size 99\n").encode()) is None
    assert kb_fetch._parse_lfs_pointer((base + "size -1\n").encode()) is None
    assert kb_fetch._parse_lfs_pointer((base + "version https://git-lfs.github.com/spec/v1\n").encode()) is None
    assert kb_fetch._parse_lfs_pointer((base + "NotAValidKeyLine value\n").encode()) is None


def test_kb_fetch_publication_atomicity_and_repair(kb_dir, tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    monkeypatch.setattr(kb_fetch, "get_cache_dir", lambda: cache)
    monkeypatch.setattr(paths_mod, "get_cache_dir", lambda: cache)
    monkeypatch.setattr(paths_mod, "get_project_root", lambda: tmp_path / "empty-repo" / "x")
    monkeypatch.delenv("OPENWEBNET_KB_PATH", raising=False)

    # Fresh install rename failure leaves nothing discoverable.
    urls_v1 = _kb_raw_files(kb_dir, "v1")
    monkeypatch.setattr(kb_fetch, "_urlopen", lambda url: _FakeResponse(urls_v1[url]))
    real_rename = os.rename

    def fail_first_rename(src, dst):
        raise OSError("simulated publish failure")

    monkeypatch.setattr(kb_fetch.os, "rename", fail_first_rename)
    with pytest.raises(OSError, match="simulated publish failure"):
        kb_fetch.fetch("v1")
    assert get_kb_dir() is None
    assert not (cache / "machine-kb" / "v1").exists()

    # Successful fresh install.
    monkeypatch.setattr(kb_fetch.os, "rename", real_rename)
    out = kb_fetch.fetch("v1")
    original_claims = (out / "claims" / "claims.jsonl").read_bytes()
    assert get_kb_dir() == out and MachineKB(out, strict=True).load()

    # Build a changed snapshot for the same tag and fail the second rename during swap -> rollback preserves v1.
    updated_claims = original_claims + b"\n"
    manifest_v2 = json.loads((kb_dir / "manifest.json").read_text())
    for art in manifest_v2["artifacts"]:
        if art["path"] == "knowledge/claims/claims.jsonl":
            art["sha256"] = hashlib.sha256(updated_claims).hexdigest()
    urls_v2 = dict(urls_v1)
    urls_v2[kb_fetch.RAW_URL.format(tag="v1", path="knowledge/manifest.json")] = json.dumps(manifest_v2).encode()
    urls_v2[kb_fetch.RAW_URL.format(tag="v1", path="knowledge/claims/claims.jsonl")] = updated_claims
    monkeypatch.setattr(kb_fetch, "_urlopen", lambda url: _FakeResponse(urls_v2[url]))

    calls = 0

    def fail_second_rename(src, dst):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("simulated swap failure")
        return real_rename(src, dst)

    monkeypatch.setattr(kb_fetch.os, "rename", fail_second_rename)
    with pytest.raises(OSError, match="simulated swap failure"):
        kb_fetch.fetch("v1")
    assert (out / "claims" / "claims.jsonl").read_bytes() == original_claims
    assert MachineKB(out, strict=True).load()

    # Repairing a damaged cache where an artifact path is a directory replaces the whole tree cleanly.
    monkeypatch.setattr(kb_fetch.os, "rename", real_rename)
    (out / "claims" / "claims.jsonl").unlink()
    (out / "claims" / "claims.jsonl").mkdir()
    repaired = kb_fetch.fetch("v1")
    assert (repaired / "claims" / "claims.jsonl").is_file()
    assert (repaired / "claims" / "claims.jsonl").read_bytes() == updated_claims
    assert MachineKB(repaired, strict=True).load()

    # KeyboardInterrupt before the second rename rolls back to the previous snapshot.
    monkeypatch.setattr(kb_fetch, "_urlopen", lambda url: _FakeResponse(urls_v1[url]))
    calls = 0

    def interrupt_second_rename(src, dst):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise KeyboardInterrupt()
        return real_rename(src, dst)

    monkeypatch.setattr(kb_fetch.os, "rename", interrupt_second_rename)
    with pytest.raises(KeyboardInterrupt):
        kb_fetch.fetch("v1")
    assert (out / "claims" / "claims.jsonl").read_bytes() == updated_claims
    assert MachineKB(out, strict=True).load()

    # If both install and rollback renames fail, the backup survives outside TemporaryDirectory and is named in the error.
    calls = 0

    def fail_install_and_rollback(src, dst):
        nonlocal calls
        calls += 1
        if calls in (2, 3):
            raise OSError(f"rename failure #{calls}")
        return real_rename(src, dst)

    monkeypatch.setattr(kb_fetch.os, "rename", fail_install_and_rollback)
    with pytest.raises(OSError, match="previous cache retained at"):
        kb_fetch.fetch("v1")
    backups = list((cache / "machine-kb" / ".staging").glob("backup-v1-*"))
    assert len(backups) == 1
    assert (backups[0] / "knowledge" / "claims" / "claims.jsonl").read_bytes() == updated_claims
    assert MachineKB(backups[0] / "knowledge", strict=True).load()

    # Cleanup failure after a successful swap logs a warning and still returns success.
    monkeypatch.setattr(kb_fetch.os, "rename", real_rename)
    real_rename(backups[0], cache / "machine-kb" / "v1")
    monkeypatch.setattr(kb_fetch, "_remove_path", lambda p: (_ for _ in ()).throw(OSError("busy backup")))
    assert kb_fetch.main(["v1"]) == 0
    assert (out / "claims" / "claims.jsonl").read_bytes() == original_claims


@pytest.mark.parametrize("mode", ["default", "env_tag", "env_knowledge", "explicit_legacy"])
def test_kb_fetch_reader_consistency_during_same_tag_refresh(kb_dir, tmp_path, monkeypatch, mode):
    writer_cache = tmp_path / "writer-cache"
    reader_cache = writer_cache if mode == "default" else tmp_path / "reader-cache"
    monkeypatch.setattr(kb_fetch, "get_cache_dir", lambda: writer_cache)
    monkeypatch.setattr(paths_mod, "get_cache_dir", lambda: reader_cache)
    monkeypatch.setattr(paths_mod, "get_project_root", lambda: tmp_path / "empty-repo" / "x")
    monkeypatch.delenv("OPENWEBNET_KB_PATH", raising=False)

    # Install snapshot A into writer_cache.
    urls_a = _kb_raw_files(kb_dir, "same-tag")
    monkeypatch.setattr(kb_fetch, "_urlopen", lambda url: _FakeResponse(urls_a[url]))
    out_a = kb_fetch.fetch("same-tag")
    if mode == "explicit_legacy":
        # Simulate a legacy cache created before .staging existed.
        import shutil

        shutil.rmtree(writer_cache / "machine-kb" / ".staging")
    elif mode == "env_tag":
        monkeypatch.setenv("OPENWEBNET_KB_PATH", str(out_a.parent))
    elif mode == "env_knowledge":
        monkeypatch.setenv("OPENWEBNET_KB_PATH", str(out_a))

    # Prepare snapshot B under the same tag with distinct chunk and claim IDs.
    chunk_b = json.loads((kb_dir / "retrieval" / "chunks.jsonl").read_text(encoding="utf-8").strip())
    chunk_b["id"] = "ownkb:chunk:r999999"
    chunks_b = (json.dumps(chunk_b, sort_keys=True) + "\n").encode("utf-8")
    claim_b = _rec("claim", "ownkb:claim:c999999", label="Snapshot B", statement="From snapshot B.")
    claims_b = (json.dumps(claim_b, sort_keys=True) + "\n").encode("utf-8")
    manifest_b = json.loads((kb_dir / "manifest.json").read_text(encoding="utf-8"))
    for art in manifest_b["artifacts"]:
        if art["path"] == "knowledge/retrieval/chunks.jsonl":
            art["sha256"] = hashlib.sha256(chunks_b).hexdigest()
        elif art["path"] == "knowledge/claims/claims.jsonl":
            art["sha256"] = hashlib.sha256(claims_b).hexdigest()
    urls_b = dict(urls_a)
    urls_b[kb_fetch.RAW_URL.format(tag="same-tag", path="knowledge/manifest.json")] = json.dumps(manifest_b).encode()
    urls_b[kb_fetch.RAW_URL.format(tag="same-tag", path="knowledge/retrieval/chunks.jsonl")] = chunks_b
    urls_b[kb_fetch.RAW_URL.format(tag="same-tag", path="knowledge/claims/claims.jsonl")] = claims_b
    monkeypatch.setattr(kb_fetch, "_urlopen", lambda url: _FakeResponse(urls_b[url]))

    # Pause a strict reader right after reading chunks.jsonl, trigger refresh to B in another thread,
    # synchronize on the writer actually entering acquire_write(), then resume the reader.
    chunks_read = threading.Event()
    writer_entered_lock = threading.Event()
    publish_finished = threading.Event()
    resume_reader = threading.Event()
    real_read_jsonl = kb_mod._read_jsonl
    real_publish = kb_fetch._publish_directory
    real_acquire_write = paths_mod._RWLock.acquire_write

    def pausing_read_jsonl(path: Path):
        rows = real_read_jsonl(path)
        if path.name == "chunks.jsonl" and not chunks_read.is_set():
            chunks_read.set()
            assert resume_reader.wait(timeout=10)
        return rows

    def tracking_acquire_write(self):
        if chunks_read.is_set():
            writer_entered_lock.set()
        return real_acquire_write(self)

    def tracking_publish(*args, **kwargs):
        real_publish(*args, **kwargs)
        publish_finished.set()

    monkeypatch.setattr(kb_mod, "_read_jsonl", pausing_read_jsonl)
    monkeypatch.setattr(paths_mod._RWLock, "acquire_write", tracking_acquire_write)
    monkeypatch.setattr(kb_fetch, "_publish_directory", tracking_publish)

    reader_kb = MachineKB(out_a if mode == "explicit_legacy" else None, strict=True)
    reader_ok: list[bool] = []
    reader_thread = threading.Thread(target=lambda: reader_ok.append(reader_kb.load()))
    reader_thread.start()
    assert chunks_read.wait(timeout=10)

    refresh_err: list[BaseException] = []

    def run_refresh():
        try:
            kb_fetch.fetch("same-tag")
        except BaseException as err:  # pragma: no cover
            refresh_err.append(err)

    refresh_thread = threading.Thread(target=run_refresh)
    refresh_thread.start()
    assert writer_entered_lock.wait(timeout=10)
    assert not publish_finished.wait(timeout=0.05)

    resume_reader.set()
    reader_thread.join(timeout=10)
    refresh_thread.join(timeout=10)

    assert not refresh_err
    assert reader_ok == [True] and reader_kb.hashes_verified
    # In-flight reader saw pure snapshot A (never mixed A chunks + B claims).
    assert "ownkb:chunk:r000001" in reader_kb.chunks
    assert "ownkb:claim:c000001" in reader_kb.claims
    assert "ownkb:claim:c999999" not in reader_kb.claims

    # Subsequent reader sees pure snapshot B.
    monkeypatch.setattr(kb_mod, "_read_jsonl", real_read_jsonl)
    after_kb = MachineKB(out_a if mode == "explicit_legacy" else None, strict=True)
    assert after_kb.load() and after_kb.hashes_verified
    assert "ownkb:chunk:r999999" in after_kb.chunks
    assert "ownkb:claim:c999999" in after_kb.claims
    assert "ownkb:claim:c000001" not in after_kb.claims


@pytest.mark.asyncio
async def test_kb_lock_error_handling_and_readonly_lock(kb_dir, tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    monkeypatch.setattr(kb_fetch, "get_cache_dir", lambda: cache)
    monkeypatch.setattr(paths_mod, "get_cache_dir", lambda: cache)
    monkeypatch.setattr(paths_mod, "get_project_root", lambda: tmp_path / "empty-repo" / "x")
    monkeypatch.delenv("OPENWEBNET_KB_PATH", raising=False)

    urls = _kb_raw_files(kb_dir, "lock-test")
    monkeypatch.setattr(kb_fetch, "_urlopen", lambda url: _FakeResponse(urls[url]))
    kb_fetch.fetch("lock-test")

    # Lock failure is caught inside load(), setting load_error instead of raising.
    def failing_lock(cache_root: Path, *, exclusive: bool):
        raise PermissionError("lock denied")

    monkeypatch.setattr(kb_mod, "kb_cache_lock", failing_lock)
    kb = MachineKB()
    assert not kb.load() and "lock denied" in (kb.load_error or "")
    server._kb_cache.clear()
    assert "error" in json.loads(await server.resource_kb_manifest())

    # An external non-cache checkout succeeds without touching the unwritable default cache lock.
    monkeypatch.setenv("OPENWEBNET_KB_PATH", str(kb_dir))
    ext_kb = MachineKB()
    assert ext_kb.load() and ext_kb.hashes_verified

    # Shared reader opens an existing read-only lock file without needing write permission on POSIX.
    monkeypatch.delenv("OPENWEBNET_KB_PATH", raising=False)
    monkeypatch.setattr(kb_mod, "kb_cache_lock", paths_mod.kb_cache_lock)
    lock_file = cache / "machine-kb" / ".staging" / ".lock"
    if os.name != "nt":
        lock_file.chmod(0o444)
        try:
            ro_kb = MachineKB(strict=True)
            assert ro_kb.load() and ro_kb.hashes_verified
        finally:
            lock_file.chmod(0o644)

    # If cache selection flips across both lock retries, load() fails explicitly rather than serving an empty KB.
    other_cache = tmp_path / "other-cache"
    monkeypatch.setattr(kb_fetch, "get_cache_dir", lambda: other_cache)
    other_urls = _kb_raw_files(kb_dir, "override-tag")
    monkeypatch.setattr(kb_fetch, "_urlopen", lambda url: _FakeResponse(other_urls[url]))
    other_kb = kb_fetch.fetch("override-tag")
    default_kb = cache / "machine-kb" / "lock-test" / "knowledge"
    monkeypatch.setenv("OPENWEBNET_KB_PATH", str(other_kb))
    selections = iter([default_kb, other_kb])
    monkeypatch.setattr(kb_mod, "get_kb_dir", lambda: next(selections))
    flapping = MachineKB(strict=True)
    assert not flapping.load() and not flapping.loaded
    assert "selection changed" in (flapping.load_error or "")


def test_kb_fetch_rejects_and_repairs_symlink_escape(kb_dir, tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    monkeypatch.setattr(kb_fetch, "get_cache_dir", lambda: cache)
    urls = _kb_raw_files(kb_dir, "sym")
    monkeypatch.setattr(kb_fetch, "_urlopen", lambda url: _FakeResponse(urls[url]))
    out = kb_fetch.fetch("sym")
    claims = out / "claims" / "claims.jsonl"
    extras = out.parent / "extras" / "claims.jsonl"
    extras.parent.mkdir(parents=True, exist_ok=True)
    extras.write_bytes(claims.read_bytes())
    claims.unlink()
    try:
        claims.symlink_to(extras)
    except OSError:
        pytest.skip("symlinks unavailable on this platform")
    assert not MachineKB(out, strict=True).load()
    repaired = kb_fetch.fetch("sym")
    assert not (repaired / "claims" / "claims.jsonl").is_symlink()
    assert MachineKB(repaired, strict=True).load()


def test_kb_fetch_chunked_streaming_and_incomplete_read(kb_dir, tmp_path, monkeypatch):
    monkeypatch.setattr(kb_fetch, "get_cache_dir", lambda: tmp_path / "cache")
    big_claims = (kb_dir / "claims" / "claims.jsonl").read_bytes()
    pad_claim = json.dumps(_rec("claim", "ownkb:claim:big", statement="x" * 2048), sort_keys=True).encode() + b"\n"
    while len(big_claims) <= kb_fetch._CHUNK_SIZE + 4:
        big_claims += pad_claim
    manifest = json.loads((kb_dir / "manifest.json").read_text())
    for art in manifest["artifacts"]:
        if art["path"] == "knowledge/claims/claims.jsonl":
            art["sha256"] = hashlib.sha256(big_claims).hexdigest()
    urls = _kb_raw_files(kb_dir, "chunked")
    urls[kb_fetch.RAW_URL.format(tag="chunked", path="knowledge/manifest.json")] = json.dumps(manifest).encode()
    urls[kb_fetch.RAW_URL.format(tag="chunked", path="knowledge/claims/claims.jsonl")] = big_claims

    monkeypatch.setattr(kb_fetch, "_urlopen", lambda url: _ChunkCheckedResponse(urls[url]))
    out = kb_fetch.fetch("chunked")
    assert (out / "claims" / "claims.jsonl").read_bytes() == big_claims

    # Mid-stream IncompleteRead is caught cleanly by main() and leaves no cache entry.
    claims_url = kb_fetch.RAW_URL.format(tag="incomplete", path="knowledge/claims/claims.jsonl")
    urls_inc = {u.replace("/chunked/", "/incomplete/"): data for u, data in urls.items()}

    def open_incomplete(url: str):
        err = http.client.IncompleteRead(b"partial", expected=100) if url == claims_url else None
        return _ChunkCheckedResponse(urls_inc[url], fail_after_first=err)

    monkeypatch.setattr(kb_fetch, "_urlopen", open_incomplete)
    assert kb_fetch.main(["incomplete"]) == 1
    assert not (tmp_path / "cache" / "machine-kb" / "incomplete").exists()


def test_kb_fetch_redirect_handler_enforces_trusted_https_hosts():
    handler = kb_fetch._TrustedRedirectHandler()
    req = urllib.request.Request(kb_fetch.RAW_URL.format(tag="t", path="knowledge/manifest.json"))
    allowed = handler.redirect_request(
        req, None, 302, "Found", {}, kb_fetch.MEDIA_URL.format(tag="t", path="knowledge/claims/claims.jsonl")
    )
    assert allowed is not None and allowed.full_url.startswith("https://media.githubusercontent.com/")
    for bad_url in (
        "http://raw.githubusercontent.com/OpenWebNet-HA/OpenWebNet-Encyclopedia/t/x",
        "https://evil.example/payload",
    ):
        with pytest.raises(ValueError, match="untrusted URL"):
            handler.redirect_request(req, None, 302, "Found", {}, bad_url)


@pytest.mark.asyncio
async def test_server_tools(kb_dir, monkeypatch):
    monkeypatch.setenv("OPENWEBNET_KB_PATH", str(kb_dir))
    res = await server.search_knowledge("target level 255", kind="claim")
    assert "ownkb:claim:c000001" in res and "Do not merge namespaces." in res and "Which capture?" in res

    res = await server.search_knowledge("volume step", kind="claim")
    assert "an open question, not an established fact" in res and "no capture" in res

    res = await server.search_knowledge("leaky table", kind="claim")
    assert "known Machine KB 0.1.0 rendering defect" in res and "ownkb:chunk:r000001" in res

    assert "**Error**" in await server.search_knowledge("x", kind="bogus")
    assert "absence of a record is not a negative assertion" in await server.search_knowledge("zzzqqq")
    assert "shutter" in (await server.get_knowledge_record("ownkb:chunk:r000001")).lower()
    assert "Do not merge" in await server.get_knowledge_record("ownkb:caution:k000001")
    assert "**Error**" in await server.get_knowledge_record("ownkb:nope")
    assert "`true`" in await server.get_knowledge_status()
    assert json.loads(await server.resource_kb_manifest())["generator_version"] == "test"

    summary = await server.rescan_documentation()
    assert "Machine KB" in summary and "loaded" in summary


@pytest.mark.asyncio
async def test_server_tools_without_kb(monkeypatch):
    monkeypatch.setattr("openwebnet_mcp.kb.get_kb_dir", lambda: None)
    assert "**Error**" in await server.search_knowledge("anything")
    assert "**Error**" in await server.get_knowledge_record("ownkb:claim:c1")
    assert "error" in json.loads(await server.resource_kb_manifest())
    assert "`false`" in await server.get_knowledge_status()


def test_format_keeps_version_expression_and_namespace(kb_dir):
    kb = MachineKB(kb_dir)
    kb.load()
    claim = dict(kb.claims["ownkb:claim:c000001"])
    claim["applicability"] = {**_APP, "version": {"state": "specified", "expression": "ZigBee spec 4.0"}}
    claim["context"] = {"description": "WHAT selector", "namespace_id": "ownkb:namespace:who"}
    out = format_record(claim, kb)
    assert "specified: ZigBee spec 4.0" in out and "`ownkb:namespace:who`" in out
    claim["applicability"] = {**_APP, "state": "not_applicable", "reason": "MH200 only"}
    assert "MH200 only" in format_record(claim, kb)


def test_cache_prefers_newest_release(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENWEBNET_KB_PATH", raising=False)
    monkeypatch.setattr(paths_mod, "get_project_root", lambda: tmp_path / "repo" / "x")
    monkeypatch.setattr(paths_mod, "get_cache_dir", lambda: tmp_path / "cache")
    for tag in ("machine-kb-v0.9.0", "machine-kb-v0.10.0"):
        d = tmp_path / "cache" / "machine-kb" / tag / "knowledge"
        d.mkdir(parents=True)
        (d / "manifest.json").write_text("{}")
    assert get_kb_dir().parent.name == "machine-kb-v0.10.0"
    sibling = tmp_path / "repo" / "OpenWebNet-Encyclopedia" / "knowledge"
    sibling.mkdir(parents=True)
    (sibling / "manifest.json").write_text("{}")
    assert get_kb_dir().parent.name == "machine-kb-v0.10.0"  # verified cache beats an unverified checkout
    monkeypatch.setattr(paths_mod, "get_cache_dir", lambda: tmp_path / "empty-cache")
    assert get_kb_dir() == sibling


def test_known_gap_only_for_matching_release(kb_dir):
    kb = MachineKB(kb_dir)
    kb.load()
    assert "Not covered" not in format_status(kb.status())
    status = kb.status()
    status["input_content_sha256"] = "4b652103102613bf8d1c83deabf174364e311e35f88feda453e19845a171aa2c"
    assert "DALI / WHO 24" in format_status(status)


def test_second_leak_shape_is_truncated():
    assert clean_statement('Table: {"text": "Scope"} | more')[1] is True


def test_id_registry_aliases_and_lifecycle(kb_dir):
    registry = {
        "aliases": [{"alias": "ownkb:claim:old", "canonical_id": "ownkb:claim:c000001", "reason": "merged", "first_release": "0.2.0"}],
        "ids": [
            {"id": "ownkb:claim:c000002", "lifecycle": "deprecated", "reason": "superseded wording", "first_release": "0.1.0"},
            {"id": "ownkb:claim:gone", "lifecycle": "retired", "reason": "split", "first_release": "0.1.0",
             "last_release": "0.1.0", "replaced_by": ["ownkb:claim:c000001"]},
        ],
    }
    data = json.dumps(registry).encode()
    (kb_dir / "id-registry.json").write_bytes(data)
    manifest = json.loads((kb_dir / "manifest.json").read_text())
    manifest["artifacts"].append(
        {"kind": "id_registry", "path": "knowledge/id-registry.json", "sha256": hashlib.sha256(data).hexdigest()}
    )
    (kb_dir / "manifest.json").write_text(json.dumps(manifest))
    kb = MachineKB(kb_dir)
    assert kb.load() and kb.hashes_verified
    rec, note = kb.lookup("ownkb:claim:old")
    assert rec["id"] == "ownkb:claim:c000001" and "alias" in note
    rec, note = kb.lookup("ownkb:claim:c000002")
    assert rec["id"] == "ownkb:claim:c000002" and "deprecated" in note
    rec, note = kb.lookup("ownkb:claim:gone")
    assert rec["id"] == "ownkb:claim:c000001" and "retired" in note and "replacement" in note
    assert kb.lookup("ownkb:claim:c000001") == (kb.claims["ownkb:claim:c000001"], None)
    assert kb.lookup("ownkb:claim:nope") == (None, None)


def _set_artifact(kb_dir, kind, path=None):
    manifest = json.loads((kb_dir / "manifest.json").read_text())
    if path is None:
        manifest["artifacts"] = [a for a in manifest["artifacts"] if a["kind"] != kind]
    else:
        for art in manifest["artifacts"]:
            if art["kind"] == kind:
                art["path"] = path
    (kb_dir / "manifest.json").write_text(json.dumps(manifest))


def test_manifest_paths_are_contained_and_required(kb_dir):
    _set_artifact(kb_dir, "claim_records", "knowledge/../../evil.jsonl")
    kb = MachineKB(kb_dir)
    assert not kb.load() and "escapes" in kb.load_error
    _set_artifact(kb_dir, "claim_records", "elsewhere/claims.jsonl")
    assert "outside knowledge/" in _load_error(kb_dir)
    _set_artifact(kb_dir, "claim_records")
    assert "no claim_records" in _load_error(kb_dir)


def _load_error(kb_dir):
    kb = MachineKB(kb_dir)
    assert not kb.load()
    return kb.load_error


def test_manifest_path_is_followed_when_layout_moves(kb_dir):
    (kb_dir / "moved").mkdir()
    (kb_dir / "claims" / "claims.jsonl").rename(kb_dir / "moved" / "c.jsonl")
    _set_artifact(kb_dir, "claim_records", "knowledge/moved/c.jsonl")
    assert MachineKB(kb_dir).load()


def test_kb_fetch_rejects_bad_tag_and_paths(kb_dir, tmp_path, monkeypatch):
    monkeypatch.setattr(kb_fetch, "get_cache_dir", lambda: tmp_path / "cache")
    for tag in ("../x", "a/b", ""):
        with pytest.raises(ValueError, match="invalid tag"):
            kb_fetch.fetch(tag)
    bad = {"artifacts": [{"kind": "claim_records", "path": "knowledge/../../x", "sha256": "0"}]}
    monkeypatch.setattr(kb_fetch, "_urlopen", lambda url: _FakeResponse(json.dumps(bad).encode()))
    with pytest.raises(ValueError, match="unsafe manifest path"):
        kb_fetch.fetch("t3")
    assert not (tmp_path / "cache" / "machine-kb" / "t3").exists()

    # Malformed manifests raise ValueError and preserve an existing cache.
    good_urls = _kb_raw_files(kb_dir, "keep")
    monkeypatch.setattr(kb_fetch, "_urlopen", lambda url: _FakeResponse(good_urls[url]))
    kept = kb_fetch.fetch("keep")
    bad_manifests = [
        (b'{"artifacts": null}', "malformed manifest"),
        (b'{"artifacts": [123]}', "malformed manifest artifact entry"),
        (b'{"artifacts": [{"kind": "claim_records", "path": "knowledge/a.jsonl"}]}', "malformed manifest artifact fields"),
        (b'{"artifacts": [{"kind": "unknown_kind", "path": "knowledge/a.jsonl", "sha256": "a"}]}', "unsupported manifest artifact kind"),
        (b'{"artifacts": [{"kind": "claim_records", "path": "knowledge/manifest.json", "sha256": "a"}]}', "reserved manifest path"),
        (
            json.dumps(
                {
                    "artifacts": [
                        {"kind": "claim_records", "path": "knowledge/claims/claims.jsonl", "sha256": "a"},
                        {"kind": "retrieval_chunks", "path": "knowledge/./claims/claims.jsonl", "sha256": "b"},
                    ]
                }
            ).encode(),
            "duplicate manifest path",
        ),
        (b'{"artifacts": [], "artifacts": []}', "duplicate JSON key"),
        (b'{"artifacts": []}', "missing required artifact kind"),
        (
            json.dumps(
                {
                    "artifacts": [
                        {"kind": "claim_records", "path": "knowledge/claims/claims.jsonl", "sha256": "a"},
                        {"kind": "retrieval_chunks", "path": "knowledge/retrieval/chunks.jsonl", "sha256": "b"},
                    ]
                }
            ).encode(),
            "unreadable schema_compatibility_version",
        ),
        (
            json.dumps(
                {
                    "schema_compatibility_version": "1.2.0",
                    "artifacts": [
                        {"kind": "claim_records", "path": "knowledge/claims/claims.jsonl", "sha256": "a"},
                        {"kind": "retrieval_chunks", "path": "knowledge/retrieval/chunks.jsonl", "sha256": "b"},
                    ],
                }
            ).encode(),
            "not supported",
        ),
    ]
    for payload, pattern in bad_manifests:
        monkeypatch.setattr(kb_fetch, "_urlopen", lambda url, p=payload: _FakeResponse(p))
        with pytest.raises(ValueError, match=pattern):
            kb_fetch.fetch("keep")
    assert MachineKB(kept, strict=True).load()


@pytest.mark.asyncio
async def test_failed_first_load_is_retried(kb_dir, monkeypatch):
    monkeypatch.setattr("openwebnet_mcp.kb.get_kb_dir", lambda: None)
    assert "**Error**" in await server.search_knowledge("shutter")
    monkeypatch.setattr("openwebnet_mcp.kb.get_kb_dir", lambda: kb_dir)
    server._kb_cache.clear()
    assert "ownkb:chunk:r000001" in await server.search_knowledge("shutter")


def test_exact_what_and_dimension_references_are_boosted():
    kb = MachineKB()
    kb.claims = {
        # Plenty of bare 19s, but not the reference being asked for.
        "ownkb:claim:noise": _rec("claim", "ownkb:claim:noise", label="Counter 19 19 19",
                                  statement="channel 19 counts 19 events; what happens at 19 is logged; who cares"),
        "ownkb:claim:hit": _rec("claim", "ownkb:claim:hit", label="Fault", statement="WHAT 19 signals a fault."),
        "ownkb:claim:dim": _rec("claim", "ownkb:claim:dim", label="Setpoint", statement="`DIMENSION 14` writes the setpoint."),
        "ownkb:claim:who14": _rec("claim", "ownkb:claim:who14", label="Lock", statement="WHO 14 setpoint setpoint lock."),
    }
    kb.chunks = {
        "ownkb:chunk:c4": {"id": "ownkb:chunk:c4", "kind": "retrieval_chunk", "label": "Overview", "section_id": "s",
                           "section_path": ["Overview"], "source_path": "functional/who-4-temperature-control/x.md",
                           "text": "Thermoregulation overview."},
    }
    kb._build_index()
    assert kb.search("WHAT 19")[0]["id"] == "ownkb:claim:hit"
    assert kb.search("dim 14 setpoint")[0]["id"] == "ownkb:claim:dim"
    assert kb.search("WHO 4 overview")[0]["id"] == "ownkb:chunk:c4"  # WHO taken from the source path
    assert kb.search("WHAT-19")[0]["id"] == "ownkb:claim:hit"


def test_catalog_who1_timed_and_blink_commands():
    who1 = next(f for f in json.loads(
        (Path(paths_mod.__file__).parent / "data" / "who_catalog.json").read_text(encoding="utf-8")
    )["families"] if f["who"] == 1)
    what = who1["what_commands"]
    assert what["11"] == "Timed ON for 1 minute" and what["15"] == "Timed ON for 5 minutes"
    assert "unresolved" in what["17"] and what["30"].startswith("Increase") and what["31"].startswith("Decrease")
    assert "Dim UP" not in json.dumps(what) and "Toggle" not in json.dumps(what)


def test_schema_v2_compatibility_and_formatting(kb_dir):
    manifest = json.loads((kb_dir / "manifest.json").read_text())
    manifest["schema_compatibility_version"] = "2.0.0"
    (kb_dir / "manifest.json").write_text(json.dumps(manifest))
    kb = MachineKB(kb_dir)
    assert kb.load()
    claim = kb.claims["ownkb:claim:c000001"]
    claim["provenance"].append(
        {
            "evidence_class": "implementation_artifact",
            "location": {"path": "functional/who-2-automation/dimensions.md", "section_id": "s1"},
            "source_id": "ownkb:source:s000001",
            "examination": {
                "method": "source_inspection",
                "implementation_role": "library",
                "conclusion_kind": "direct",
                "relationship": "corroborates",
                "finding_id": "moc-e0001",
                "code_location": {"symbol": "Shutter::setLevel"},
                "execution": {"result": "passed"},
            },
        }
    )
    rendered_claim = format_record(claim, kb, detail=True)
    assert "method=`source_inspection`" in rendered_claim
    assert "finding=`moc-e0001`" in rendered_claim
    assert "symbol=`Shutter::setLevel`" in rendered_claim
    assert "execution=`passed`" in rendered_claim

    chunk = kb.chunks["ownkb:chunk:r000001"]
    chunk["evidence_support"] = [
        {
            "finding_id": "moc-e0001",
            "disposition": "claimed",
            "summary": "Shutter level check",
            "reason": "Reviewed implementation finding",
        }
    ]
    rendered_chunk = format_record(chunk, kb, detail=True)
    assert "Evidence support" in rendered_chunk and "moc-e0001" in rendered_chunk

    src = _rec(
        "source",
        "ownkb:source:s000001",
        artifact_locator={
            "kind": "git_file",
            "repository": "MyOpenCommunity/libqtdevices",
            "path": "shutter.cpp",
            "revision": "deadbeef",
        },
    )
    rendered_src = format_record(src, kb, detail=True)
    assert "Artifact locator" in rendered_src and "MyOpenCommunity/libqtdevices" in rendered_src


@pytest.mark.network
@pytest.mark.skipif(os.environ.get("OPENWEBNET_LIVE_TESTS") != "1", reason="set OPENWEBNET_LIVE_TESTS=1 to hit GitHub")
def test_kb_fetch_live_release(tmp_path, monkeypatch):
    monkeypatch.setattr(kb_fetch, "get_cache_dir", lambda: tmp_path)
    out = kb_fetch.fetch()  # machine-kb-v0.2.0 (including Git LFS claims.jsonl), every artifact hash-verified
    kb = MachineKB(out, strict=True)
    assert kb.load() and kb.hashes_verified
    assert (len(kb.chunks), len(kb.claims)) == (7929, 73915)
    top = kb.search("WHO 1 WHAT 17", kind="claim", limit=2)
    assert "WHAT 17" in kb.claims[top[0]["id"]]["label"]

