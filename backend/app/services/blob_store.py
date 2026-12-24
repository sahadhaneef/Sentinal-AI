"""Manager-owned content-addressed immutable blob store.

Stores artifact bytes strictly under content-addressed SHA-256 keys inside a
private configured directory using atomic create-only writes. Never accepts
caller-supplied paths or falls back to mutable database text columns.
"""

from __future__ import annotations

import os
import re
import uuid
from hashlib import sha256
from pathlib import Path

from ..core.config import get_settings
from ..diagnosis.contracts import verify_content_bytes

_BLOB_KEY_PATTERN = re.compile(r"^sha256/([0-9a-f]{2})/([0-9a-f]{2})/([0-9a-f]{64})$")


class BlobStoreError(ValueError):
    """Raised when blob custody, integrity, or bounds fail closed."""


class ContentAddressedBlobStore:
    """Immutable SHA-256 content-addressed byte store under a private root."""

    def __init__(self, root_dir: str | Path | None = None) -> None:
        raw_root = root_dir if root_dir is not None else get_settings().artifact_store_path
        if not raw_root:
            raise BlobStoreError("Configured artifact_store_path must be non-empty.")
        self._root = Path(raw_root).resolve()

    @property
    def root(self) -> Path:
        return self._root

    @staticmethod
    def key_for_digest(digest: str) -> str:
        if not re.fullmatch(r"^[0-9a-f]{64}$", digest):
            raise BlobStoreError("Digest must be 64 lowercase hexadecimal characters.")
        return f"sha256/{digest[:2]}/{digest[2:4]}/{digest}"

    def _resolve_blob_path(self, blob_key: str, *, expected_sha256: str | None = None) -> Path:
        match = _BLOB_KEY_PATTERN.fullmatch(blob_key)
        if not match:
            raise BlobStoreError("Blob key is not a canonical SHA-256 storage key.")
        p1, p2, digest = match.groups()
        if p1 != digest[:2] or p2 != digest[2:4]:
            raise BlobStoreError("Blob key prefix does not match digest.")
        if expected_sha256 is not None and digest != expected_sha256:
            raise BlobStoreError("Blob key digest does not match expected SHA-256.")
        target = (self._root / blob_key).resolve()
        if not target.is_relative_to(self._root):
            raise BlobStoreError("Resolved blob path escapes private store root.")
        return target

    def put_bytes(self, content: bytes) -> tuple[str, str, int]:
        """Persist immutable bytes atomically using content-addressed create-only semantics."""
        if not isinstance(content, (bytes, bytearray)):
            raise BlobStoreError("Blob content must be raw bytes.")
        raw = bytes(content)
        digest = sha256(raw).hexdigest()
        size_bytes = len(raw)
        blob_key = self.key_for_digest(digest)
        target = self._resolve_blob_path(blob_key, expected_sha256=digest)
        target.parent.mkdir(parents=True, exist_ok=True)

        if target.exists():
            if target.is_symlink() or not target.is_file():
                raise BlobStoreError("Existing blob target is not a regular file.")
            existing = target.read_bytes()
            try:
                verify_content_bytes(existing, expected_sha256=digest, expected_size=size_bytes)
            except ValueError as exc:
                raise BlobStoreError("Existing content-addressed blob failed integrity check.") from exc
            return blob_key, digest, size_bytes

        tmp_path = target.parent / f".tmp-{uuid.uuid4().hex}"
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                # Create-only hardlink preserves immutability without overwriting existing content.
                os.link(tmp_path, target)
            except FileExistsError:
                if target.is_symlink() or not target.is_file():
                    raise BlobStoreError("Existing blob target is not a regular file.")
                existing = target.read_bytes()
                verify_content_bytes(existing, expected_sha256=digest, expected_size=size_bytes)
            except OSError:
                if not target.exists():
                    os.replace(tmp_path, target)
                else:
                    existing = target.read_bytes()
                    verify_content_bytes(existing, expected_sha256=digest, expected_size=size_bytes)
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

        return blob_key, digest, size_bytes

    def read_bytes(
        self,
        blob_key: str,
        *,
        expected_sha256: str,
        expected_size_bytes: int,
        max_bytes: int,
    ) -> bytes:
        """Read and verify immutable bytes bounded by max_bytes."""
        if expected_size_bytes < 0 or max_bytes <= 0 or expected_size_bytes > max_bytes:
            raise BlobStoreError("Requested artifact exceeds allowed byte bounds.")
        target = self._resolve_blob_path(blob_key, expected_sha256=expected_sha256)
        if not target.exists() or target.is_symlink() or not target.is_file():
            raise BlobStoreError("Content-addressed artifact blob is missing.")
        stat = target.stat()
        if stat.st_size > max_bytes or stat.st_size != expected_size_bytes:
            raise BlobStoreError("Stored blob size does not match authoritative metadata or read limit.")
        data = target.read_bytes()
        verify_content_bytes(data, expected_sha256=expected_sha256, expected_size=expected_size_bytes)
        return data
