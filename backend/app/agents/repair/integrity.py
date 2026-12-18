"""Trust boundary between the Repair Agent and the Manager's snapshot store."""

import re
from dataclasses import dataclass
from hashlib import sha256
from typing import Literal, Protocol

from .models import RepairRequest

_COMPONENT = re.compile(r"[A-Za-z0-9_.-]{1,255}")
_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    ".GIT",
    *(f"COM{number}" for number in range(10)),
    *(f"LPT{number}" for number in range(10)),
}


class SnapshotError(ValueError):
    """The authoritative snapshot is unavailable or fails integrity checks."""


@dataclass(frozen=True, slots=True)
class SnapshotFile:
    path: str
    content: bytes
    kind: Literal["regular", "symlink", "junction", "reparse", "unknown"]
    ancestors_safe: bool


@dataclass(frozen=True, slots=True)
class TrustedSnapshot:
    application_id: str
    incident_id: str
    run_id: str
    base_revision: str
    files: tuple[SnapshotFile, ...]
    allowed_files: tuple[str, ...]


class SnapshotResolver(Protocol):
    async def resolve(
        self, application_id: str, incident_id: str, run_id: str
    ) -> TrustedSnapshot:
        """Resolve an authoritative immutable snapshot or raise SnapshotError.

        The Manager must reject stale/unavailable revisions. For filesystem-backed
        captures, attest regular files and safe ancestry only after verifying all
        components (including the configured root) without following links or
        reparse points and capturing the bytes without a check/read race.
        """
        ...


def digest(data: bytes) -> str:
    return f"sha256:{sha256(data).hexdigest()}"


def canonical_path(path: str) -> bool:
    """Accept portable literal paths with no Windows separator or alias syntax."""
    return all(
        _COMPONENT.fullmatch(part)
        and not part.endswith(".")
        and part.upper() != ".GIT"
        and part.split(".", 1)[0].upper() not in _RESERVED
        for part in path.split("/")
    )


def distinct_paths(paths: tuple[str, ...]) -> bool:
    """Detect case aliases and file/directory collisions at any path component."""
    nodes: dict[str, tuple[str, bool]] = {}
    for path in paths:
        if not isinstance(path, str) or not canonical_path(path):
            return False
        parts = path.split("/")
        for depth in range(1, len(parts) + 1):
            prefix = "/".join(parts[:depth])
            entry = (prefix, depth == len(parts))
            previous = nodes.setdefault(prefix.lower(), entry)
            if previous != entry:
                return False
    return len(set(paths)) == len(paths)


def verified_sources(
    request: RepairRequest, snapshot: TrustedSnapshot
) -> dict[str, bytes]:
    if (
        not isinstance(snapshot, TrustedSnapshot)
        or not isinstance(snapshot.files, tuple)
        or not isinstance(snapshot.allowed_files, tuple)
        or any(not isinstance(file, SnapshotFile) for file in snapshot.files)
    ):
        raise SnapshotError("Malformed snapshot")
    context = request.source_context
    if (
        snapshot.application_id,
        snapshot.incident_id,
        snapshot.run_id,
        snapshot.base_revision,
    ) != (
        request.application_id,
        request.incident_id,
        request.run_id,
        context.base_revision,
    ):
        raise SnapshotError("Snapshot identity mismatch")

    paths = tuple(file.path for file in snapshot.files)
    if not distinct_paths(paths) or not distinct_paths(snapshot.allowed_files):
        raise SnapshotError("Ambiguous snapshot paths")
    trusted_files = {file.path: file for file in snapshot.files}
    allowed = set(snapshot.allowed_files)
    if not set(context.allowed_files) <= allowed <= set(paths):
        raise SnapshotError("Snapshot scope mismatch")

    sources = {}
    for file in context.files:
        trusted = trusted_files.get(file.file_path)
        if (
            trusted is None
            or trusted.kind != "regular"
            or trusted.ancestors_safe is not True
            or not isinstance(trusted.content, bytes)
        ):
            raise SnapshotError("Source provenance unavailable")
        try:
            content = file.content.encode("utf-8")
        except UnicodeError:
            raise SnapshotError("Source is not UTF-8") from None
        if content != trusted.content or digest(trusted.content) != file.content_hash:
            raise SnapshotError("Source bytes or digest mismatch")
        if b"\0" in content or b"\r" in content.replace(b"\r\n", b""):
            raise SnapshotError("Unsupported source format")
        sources[file.file_path] = trusted.content

    return {path: sources[path] for path in context.allowed_files}
