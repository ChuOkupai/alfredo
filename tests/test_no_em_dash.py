"""Project writing rule: no em dash (U+2014) anywhere in tracked text files."""

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EM_DASH = "\u2014"


def test_no_em_dash_in_tracked_files() -> None:
    files = subprocess.run(
        ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.splitlines()
    offenders = []
    for name in files:
        if name == "uv.lock":
            continue
        path = ROOT / name
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if EM_DASH in line:
                offenders.append(f"{name}:{lineno}")
    assert not offenders, "Em dashes found (use a comma, colon or parentheses): " + ", ".join(offenders)
