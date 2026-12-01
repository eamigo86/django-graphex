"""Contracts for the 4.5.0 release metadata and notes."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = "4.5.0"
DATE = "2026-11-30"


def test_changelog_dates_the_release_above_4_4_0() -> None:
    """Date the 4.5.0 section and keep 4.4.0 directly below it.

    Both changelog copies list 4.5.0 and then 4.4.0, and the section names the
    speedups markers and the middleware scoping by pull request number. A 4.6.0
    heading may sit above.
    """
    for relative in ("CHANGELOG.md", "docs/changelog.md"):
        notes = (ROOT / relative).read_text(encoding="utf-8")
        headings = [line for line in notes.splitlines() if line.startswith("## ")]
        start = headings.index(f"## {VERSION} — {DATE}")
        assert headings[start : start + 2] == [
            f"## {VERSION} — {DATE}",
            "## 4.4.0 — 2026-11-28",
        ]
        section = notes.split(headings[start], maxsplit=1)[1].split(
            headings[start + 1]
        )[0]
        assert "#271" in section
        assert "#273" in section
