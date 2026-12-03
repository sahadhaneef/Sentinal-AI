"""Regression tests for strict, byte-exact unified diff validation."""

import pytest

from backend.app.agents.repair.patch_validation import PatchError, changed_files

HEADERS = b"--- a/example.py\n+++ b/example.py\n"
EDIT = b"@@ -1 +1 @@\n-old\n+new\n"
MARKER = b"\\ No newline at end of file\n"


def test_multiple_files_and_hunks_with_header_like_content() -> None:
    diff = (
        HEADERS
        + b"@@ -1,2 +1,3 @@ section\n first\n--- old\n+++ new\n+added\n"
        + b"@@ -4,2 +4,0 @@\n-remove\n-also remove\n"
        + b"--- second.py\n+++ second.py\n@@ -0,0 +1 @@\n+first line\n"
    )
    sources = {
        "example.py": b"first\n-- old\nkeep\nremove\nalso remove\n",
        "second.py": b"",
    }
    assert changed_files(diff, sources) == ("example.py", "second.py")


def test_crlf_and_missing_final_newline() -> None:
    diff = (
        HEADERS + b"@@ -1,2 +1,2 @@\n context\r\n-old\n" + MARKER + b"+new\n" + MARKER
    )
    assert changed_files(diff, {"example.py": b"context\r\nold"}) == ("example.py",)
    for source in (b"context\nold", b"context\r\nold\n", b"context\r\ndifferent"):
        with pytest.raises(PatchError, match="source mismatch"):
            changed_files(diff, {"example.py": source})


def test_final_unterminated_output_can_precede_a_pure_deletion() -> None:
    diff = HEADERS + EDIT + MARKER + b"@@ -2 +1,0 @@\n-remove\n"
    assert changed_files(diff, {"example.py": b"old\nremove\n"}) == ("example.py",)


@pytest.mark.parametrize(
    "diff",
    [
        b"",
        HEADERS,
        HEADERS + EDIT[:-1],
        HEADERS + b"@@ -1 +1 @@\n-old\n",
        HEADERS + EDIT + b"+extra\n",
        HEADERS + EDIT + HEADERS + EDIT,
        HEADERS + EDIT + EDIT,
        HEADERS + EDIT + b"\n",
        HEADERS + EDIT + MARKER * 2,
        HEADERS + b"@@ -0 +1 @@\n-old\n+new\n",
        HEADERS + b"@@ -1 +2 @@\n-old\n+new\n",
        HEADERS + b"@@ -2 +2 @@\n-old\n+new\n",
        HEADERS + b"@@ -1, +1 @@\n-old\n+new\n",
        HEADERS + b"@@ -1 +1 @@bad\n-old\n+new\n",
        HEADERS + b"@@ -1 +1 @@\n?old\n+new\n",
        HEADERS + b"@@ -1 +1 @@\n-old\n+old\n",
        HEADERS + b"@@ -1 +1 @@\n old\n",
        HEADERS + b"@@ -1 +1 @@\n-old\n+new\x00\n",
        HEADERS + b"@@ -1 +1 @@\n-old\n+\xff\n",
        b"diff --git a/example.py b/example.py\n" + HEADERS + EDIT,
        b"GIT binary patch\nliteral 5\n",
        b"--- a/example.py\n+++ b/rename.py\n" + EDIT,
        b"--- /dev/null\n+++ b/example.py\n" + EDIT,
        b"--- a/example.py\n+++ /dev/null\n" + EDIT,
        b"--- example.py\tstamp\n+++ example.py\n" + EDIT,
        b"--- example.py\r\n+++ example.py\r\n" + EDIT,
        b"--- Example.py\n+++ Example.py\n" + EDIT,
        b"--- other.py\n+++ other.py\n" + EDIT,
    ],
)
def test_rejects_malformed_truncated_or_unsupported_diff(diff: bytes) -> None:
    with pytest.raises(PatchError):
        changed_files(diff, {"example.py": b"old\n"})


@pytest.mark.parametrize(
    "path",
    [
        "../example.py",
        "src/../example.py",
        "src//example.py",
        "./example.py",
        "src/./example.py",
        "/example.py",
        "//server/share/example.py",
        r"\\server\share\example.py",
        r"src\example.py",
        "C:/example.py",
        "C:example.py",
        "example.py:stream",
        "example.py.",
        "example.py ",
        "EXAMPL~1.PY",
        "CON.py",
        "src/LPT1.py",
        ".Git/config",
        "\u212a.py",
    ],
)
def test_rejects_invalid_path_even_if_listed_as_source(path: str) -> None:
    diff = f"--- {path}\n+++ {path}\n".encode() + EDIT
    with pytest.raises(PatchError, match="path"):
        changed_files(diff, {path: b"old\n"})


def test_unterminated_output_must_be_last() -> None:
    with pytest.raises(PatchError, match="must be last"):
        changed_files(HEADERS + EDIT + MARKER, {"example.py": b"old\nnext\n"})


def test_insertion_cannot_follow_unterminated_source() -> None:
    diff = HEADERS + b"@@ -1,0 +2 @@\n+new\n"
    with pytest.raises(PatchError, match="unterminated source"):
        changed_files(diff, {"example.py": b"old"})
