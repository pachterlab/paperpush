"""Copy paperpush.__version__ into the files that repeat it.

``paperpush/__init__.py`` is the single source of the version (pyproject.toml
reads it from there, so it is what PyPI gets). The Claude Code and Codex plugin
manifests carry their own ``version``, which the agents use to decide whether an
installed plugin is out of date, and the docs keep a fallback for when the
package cannot be imported. This script rewrites those to match.

    python scripts/sync_version.py           # rewrite the files that differ
    python scripts/sync_version.py --check   # exit 1 if any differ (CI)

The pre-commit hook runs it whenever paperpush/__init__.py is in a commit.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# (file, pattern whose group 2 is the version). Each is replaced in place so
# the file's formatting is left alone.
TARGETS = [
    (".claude-plugin/plugin.json", r'("version"\s*:\s*")([^"]+)(")'),
    (".codex-plugin/plugin.json", r'("version"\s*:\s*")([^"]+)(")'),
    ("docs/conf.py", r'(\n\s*_version = ")([^"]+)(")'),
]


def package_version() -> str:
    text = (REPO_ROOT / "paperpush" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'^__version__ = "([^"]+)"', text, re.MULTILINE)
    if not match:
        raise SystemExit("paperpush/__init__.py: no __version__ found")
    return match.group(1)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="report drift instead of fixing it")
    args = parser.parse_args(argv)

    version = package_version()
    stale = []
    for rel, pattern in TARGETS:
        path = REPO_ROOT / rel
        text = path.read_text(encoding="utf-8")
        matches = list(re.finditer(pattern, text))
        if len(matches) != 1:
            print(f"{rel}: expected one version string, found {len(matches)}", file=sys.stderr)
            return 1
        if matches[0].group(2) == version:
            continue
        stale.append(f"{rel}: {matches[0].group(2)} -> {version}")
        if not args.check:
            path.write_text(re.sub(pattern, lambda m: m.group(1) + version + m.group(3), text), encoding="utf-8")

    for line in stale:
        print(("out of date: " if args.check else "updated: ") + line, file=sys.stderr if args.check else sys.stdout)
    if args.check and stale:
        print("run: python scripts/sync_version.py", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
