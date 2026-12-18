"""Recognize only regular Markdown changes in the exact PR merge tree."""

import re
import subprocess
import sys


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], stderr=subprocess.DEVNULL)


def docs_only(base: str, head: str) -> bool:
    if not all(re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (base, head)):
        return False

    # Read the object headers directly so a shallow checkout cannot rewrite
    # the parent list. Fail closed if checkout/event commits disagree.
    header = git("cat-file", "-p", "HEAD").split(b"\n\n", 1)[0].splitlines()
    parents = [
        line[7:].decode("ascii") for line in header if line.startswith(b"parent ")
    ]
    if parents != [base, head]:
        return False

    raw = git(
        "diff",
        "--raw",
        "--no-renames",
        "--no-abbrev",
        "--no-ext-diff",
        "--ignore-submodules=none",
        "-z",
        base,
        "HEAD",
        "--",
    )
    fields = raw.split(b"\0")
    if len(fields) < 3 or fields.pop() != b"" or len(fields) % 2:
        return False
    for metadata, path in zip(fields[::2], fields[1::2], strict=True):
        if not re.fullmatch(
            rb":(100644|000000) (100644|000000) [0-9a-f]{40} [0-9a-f]{40} [AMD]",
            metadata,
        ):
            return False
        segments = path.split(b"/")
        if (
            len(segments) < 2
            or segments[0] != b"docs"
            or any(not part or part.startswith(b".") for part in segments[1:])
            or not path.endswith(b".md")
        ):
            return False
    return True


if __name__ == "__main__":
    try:
        result = len(sys.argv) == 3 and docs_only(*sys.argv[1:])
    except (OSError, ValueError, subprocess.SubprocessError):
        result = False
    print(str(result).lower())
