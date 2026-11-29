"""Contracts for the 4.3.1 release metadata, notes and upgrade guide."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = "4.3.1"
DATE = "2026-11-28"


def test_changelog_dates_the_release_above_4_3_0() -> None:
    """Date the 4.3.1 section and keep 4.3.0 directly below it.

    Both changelog copies list 4.3.1 and then 4.3.0, and the section names the
    two test fixes by pull request number. A 4.4.0 heading may sit above.
    """
    for relative in ("CHANGELOG.md", "docs/changelog.md"):
        notes = (ROOT / relative).read_text(encoding="utf-8")
        headings = [line for line in notes.splitlines() if line.startswith("## ")]
        start = headings.index(f"## {VERSION} — {DATE}")
        assert headings[start : start + 2] == [
            f"## {VERSION} — {DATE}",
            "## 4.3.0 — 2026-11-26",
        ]
        section = notes.split(headings[start], maxsplit=1)[1].split(
            headings[start + 1]
        )[0]
        assert "#262" in section
        assert "#263" in section


def test_upgrade_guide_has_a_4_3_1_section_after_4_3_0() -> None:
    """Tell 4.3.0 users that the patch needs no migration.

    The section follows the 4.3.0 section in the 4.3 guide.
    """
    guide = (ROOT / "docs/UPGRADE-4.3.md").read_text(encoding="utf-8")
    first = "\n## Upgrading to 4.3.0\n"
    second = "\n## Upgrading to 4.3.1\n"
    assert first in guide
    assert second in guide
    assert guide.index(first) < guide.index(second)
