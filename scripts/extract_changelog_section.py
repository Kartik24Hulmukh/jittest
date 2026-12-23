#!/usr/bin/env python3
"""Extract exactly one version section from CHANGELOG.md.

Used by `.github/workflows/release.yml` so GitHub Releases publish only the
tagged version's notes — never `## Unreleased`, never older versions, and never
ambiguous duplicate headings.
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path


def _normalize_version(raw: str) -> str:
    ver = (raw or "").strip()
    if ver.startswith("refs/tags/"):
        ver = ver.removeprefix("refs/tags/")
    if ver.startswith("v"):
        ver = ver[1:]
    if not ver or not re.fullmatch(r"\d+\.\d+\.\d+(?:[-+A-Za-z0-9.]+)?", ver):
        raise ValueError(f"invalid release version: {raw!r}")
    return ver


def extract_section(changelog_text: str, version: str) -> str:
    ver = _normalize_version(version)
    heading_re = re.compile(rf"^##\s+\[?{re.escape(ver)}\]?(?:\s|$)", re.M)
    matches = list(heading_re.finditer(changelog_text))
    if not matches:
        raise ValueError(f"version {ver!r} not found in CHANGELOG.md")
    if len(matches) > 1:
        raise ValueError(f"version {ver!r} appears {len(matches)} times in CHANGELOG.md")

    start = matches[0].start()
    next_heading = re.search(r"^##\s+", changelog_text[matches[0].end():], re.M)
    end = matches[0].end() + next_heading.start() if next_heading else len(changelog_text)
    section = changelog_text[start:end]
    if not next_heading:
        footer = re.search(
            r"^All notable changes to this project are documented here\.",
            section,
            re.M,
        )
        if footer:
            section = section[:footer.start()]
    section = section.strip()
    if not section:
        raise ValueError(f"empty changelog section for version {ver!r}")
    return section + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Extract one version section from CHANGELOG.md.")
    parser.add_argument("--changelog", default="CHANGELOG.md")
    parser.add_argument("--version", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)

    text = Path(args.changelog).read_text(encoding="utf-8")
    section = extract_section(text, args.version)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(section, encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
