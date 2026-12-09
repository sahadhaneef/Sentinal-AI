"""Read-only validation of unified diffs against immutable UTF-8 source bytes."""

import re
from dataclasses import dataclass

from .integrity import canonical_path

_HUNK = re.compile(
    rb"@@ -(\d{1,9})(?:,(\d{1,9}))? \+(\d{1,9})(?:,(\d{1,9}))? @@(?: [^\r\n]*)?"
)
_NO_NEWLINE = b"\\ No newline at end of file"
_MAX_DIFF_BYTES = 64_000


class PatchError(ValueError):
    """The diff does not conform to the supported patch format."""


@dataclass(frozen=True, slots=True)
class Hunk:
    old_offset: int
    new_offset: int
    old: tuple[bytes, ...]
    new: tuple[bytes, ...]


def changed_files(diff: bytes, sources: dict[str, bytes]) -> tuple[str, ...]:
    """Validate every byte of the diff and return paths in section order."""
    if len(diff) > _MAX_DIFF_BYTES or not diff.endswith(b"\n") or b"\0" in diff:
        raise PatchError("Unsupported patch encoding or size")
    try:
        diff.decode("utf-8")
    except UnicodeError:
        raise PatchError("Unsupported patch encoding") from None
    lines = diff[:-1].split(b"\n")
    paths: dict[str, None] = {}
    index = 0

    while index < len(lines):
        if index + 1 >= len(lines):
            raise PatchError("Incomplete file headers")
        path = _file_path(lines[index], lines[index + 1])
        if path in paths or path not in sources:
            raise PatchError("Duplicate or unauthorized file")
        index += 2
        hunks = []
        while index < len(lines) and lines[index].startswith(b"@@"):
            hunk, index = _read_hunk(lines, index)
            hunks.append(hunk)
        _check_hunks(hunks, sources[path])
        paths[path] = None

    return tuple(paths)


def _file_path(old_header: bytes, new_header: bytes) -> str:
    if not old_header.startswith(b"--- ") or not new_header.startswith(b"+++ "):
        raise PatchError("Expected paired unified diff headers")
    old, new = old_header[4:], new_header[4:]
    if old.startswith(b"a/") and new.startswith(b"b/"):
        old, new = old[2:], new[2:]
    if old != new or not old.isascii():
        raise PatchError("Expected matching literal paths for an existing file")
    path = old.decode("ascii")
    if not canonical_path(path):
        raise PatchError("Invalid file path")
    return path


def _range(start_text: bytes, count_text: bytes | None) -> tuple[int, int]:
    start = int(start_text)
    count = 1 if count_text is None else int(count_text)
    if count and not start:
        raise PatchError("Nonempty range starts at line zero")
    return (start - 1 if count else start), count


def _read_hunk(lines: list[bytes], index: int) -> tuple[Hunk, int]:
    header = _HUNK.fullmatch(lines[index])
    if header is None:
        raise PatchError("Malformed hunk header")
    old_start, old_count, new_start, new_count = header.groups()
    old_offset, old_size = _range(old_start, old_count)
    new_offset, new_size = _range(new_start, new_count)
    old: list[bytes] = []
    new: list[bytes] = []
    index += 1

    while len(old) < old_size or len(new) < new_size:
        if index == len(lines):
            raise PatchError("Truncated hunk")
        prefix, content = lines[index][:1], lines[index][1:]
        index += 1
        if prefix not in (b" ", b"-", b"+"):
            raise PatchError("Unexpected hunk record")
        if index < len(lines) and lines[index] == _NO_NEWLINE:
            index += 1
        else:
            content += b"\n"
        if b"\r" in content.removesuffix(b"\r\n"):
            raise PatchError("Unsupported line ending")
        if prefix != b"+":
            old.append(content)
        if prefix != b"-":
            new.append(content)
        if len(old) > old_size or len(new) > new_size:
            raise PatchError("Hunk line count mismatch")

    if old == new:
        raise PatchError("Hunk does not change source")
    return Hunk(old_offset, new_offset, tuple(old), tuple(new)), index


def _source_lines(source: bytes) -> tuple[bytes, ...]:
    *terminated, tail = source.split(b"\n")
    lines = tuple(line + b"\n" for line in terminated)
    return (*lines, tail) if tail else lines


def _check_hunks(hunks: list[Hunk], source: bytes) -> None:
    if not hunks:
        raise PatchError("File has no hunks")
    source_lines = _source_lines(source)
    old_end = delta = 0
    unterminated_output_line = None
    previous_offset = -1

    for hunk in hunks:
        end = hunk.old_offset + len(hunk.old)
        if (
            hunk.old_offset < old_end
            or hunk.old_offset <= previous_offset
            or end > len(source_lines)
            or hunk.new_offset != hunk.old_offset + delta
            or source_lines[hunk.old_offset : end] != hunk.old
        ):
            raise PatchError("Hunk range or source mismatch")
        if unterminated_output_line is not None and (
            old_end != hunk.old_offset or hunk.new
        ):
            raise PatchError("Output follows an unterminated line")
        if (
            hunk.old_offset == len(source_lines)
            and source_lines
            and not source_lines[-1].endswith(b"\n")
            and old_end < hunk.old_offset
        ):
            raise PatchError("Insertion follows an unterminated source line")
        for offset, line in enumerate(hunk.new):
            if not line.endswith(b"\n"):
                if not line or offset != len(hunk.new) - 1:
                    raise PatchError("Invalid unterminated output line")
                unterminated_output_line = hunk.new_offset + offset + 1

        previous_offset = hunk.old_offset
        old_end = end
        delta += len(hunk.new) - len(hunk.old)

    if (
        unterminated_output_line is not None
        and unterminated_output_line != len(source_lines) + delta
    ):
        raise PatchError("Unterminated output line must be last")
