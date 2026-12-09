#!/usr/bin/env python3
"""Fail if any tracked file matches a private denylist of personal data patterns.

The denylist itself is never committed. Patterns are loaded from, in order:

1. the file given with --denylist (default: `.pii-denylist` at the repository root, git-ignored);
2. the ALFREDO_PII_DENYLIST_FILE environment variable (path to a file);
3. the ALFREDO_PII_DENYLIST environment variable (newline-separated patterns, handy as a CI secret).

File format: one case-insensitive Python regular expression per line. Blank lines and lines
starting with `#` are ignored. Prefix a line with `literal:` to match it as plain text.

Usage:
    uv run scripts/check_pii.py            # scan tracked files
    uv run scripts/check_pii.py --require  # also fail when no pattern is configured (CI)

Exit codes: 0 clean, 1 matches found, 2 configuration error.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

DEFAULT_DENYLIST = ".pii-denylist"
SKIPPED_FILES = {DEFAULT_DENYLIST, "uv.lock"}


def repo_root() -> Path:
    out = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=True
    )
    return Path(out.stdout.strip())


def parse_patterns(lines: list[str]) -> list[re.Pattern[str]]:
    patterns: list[re.Pattern[str]] = []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("literal:"):
            patterns.append(re.compile(re.escape(line[len("literal:"):].strip()), re.I))
        else:
            patterns.append(re.compile(line, re.I))
    return patterns


def load_patterns(root: Path, denylist: str | None) -> list[re.Pattern[str]]:
    lines: list[str] = []
    candidates = [Path(denylist) if denylist else root / DEFAULT_DENYLIST]
    env_file = os.environ.get("ALFREDO_PII_DENYLIST_FILE")
    if env_file:
        candidates.append(Path(env_file))
    for path in candidates:
        if path.is_file():
            lines += path.read_text(encoding="utf-8").splitlines()
    lines += os.environ.get("ALFREDO_PII_DENYLIST", "").splitlines()
    return parse_patterns(lines)


def tracked_files(root: Path) -> list[Path]:
    out = subprocess.run(
        ["git", "ls-files", "-z"], cwd=root, capture_output=True, check=True
    ).stdout
    return [root / name for name in out.decode("utf-8").split("\0") if name]


def mask(text: str) -> str:
    """Keep the first two characters so the report itself does not leak the value."""
    if len(text) <= 2:
        return "*" * len(text)
    return text[:2] + "*" * (len(text) - 2)


def scan(root: Path, patterns: list[re.Pattern[str]]) -> list[str]:
    findings: list[str] = []
    for path in tracked_files(root):
        rel = path.relative_to(root).as_posix()
        if rel in SKIPPED_FILES or not path.is_file():
            continue
        data = path.read_bytes()
        if b"\0" in data[:8192]:
            continue  # binary
        text = data.decode("utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), start=1):
            for pat in patterns:
                for match in pat.finditer(line):
                    findings.append(f"{rel}:{lineno}: {mask(match.group(0))}")
        for pat in patterns:
            if pat.search(rel):
                findings.append(f"{rel}: file path matches a denylisted pattern")
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--denylist", help=f"Path to the denylist file (default: {DEFAULT_DENYLIST})")
    parser.add_argument(
        "--require", action="store_true", help="Exit with an error when no pattern is configured"
    )
    args = parser.parse_args(argv)

    root = repo_root()
    try:
        patterns = load_patterns(root, args.denylist)
    except re.error as exc:
        print(f"check_pii: invalid pattern in denylist: {exc}", file=sys.stderr)
        return 2
    if not patterns:
        msg = "check_pii: no denylist patterns configured (see scripts/check_pii.py --help)"
        print(msg, file=sys.stderr)
        return 2 if args.require else 0

    findings = scan(root, patterns)
    if findings:
        print(f"check_pii: {len(findings)} denylisted match(es) in tracked files:", file=sys.stderr)
        for finding in findings:
            print(f"  {finding}", file=sys.stderr)
        return 1
    print(f"check_pii: OK ({len(patterns)} pattern(s), no match in tracked files)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
