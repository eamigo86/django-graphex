"""Contracts for the 4.3.0 release metadata, notes and upgrade guide."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = "4.3.0"
DATE = "2026-11-26"


def test_changelog_dates_the_release_above_4_2_0() -> None:
    """Date the 4.3.0 section and keep 4.2.0 directly below it.

    Both changelog copies list 4.3.0 and then 4.2.0, and the section names the
    new error code and links to the upgrade note. A 4.3.1 heading may sit above.
    """
    for relative in ("CHANGELOG.md", "docs/changelog.md"):
        notes = (ROOT / relative).read_text(encoding="utf-8")
        headings = [line for line in notes.splitlines() if line.startswith("## ")]
        start = headings.index(f"## {VERSION} — {DATE}")
        assert headings[start : start + 2] == [
            f"## {VERSION} — {DATE}",
            "## 4.2.0 — 2026-11-26",
        ]
        section = notes.split(headings[start], maxsplit=1)[1].split(
            headings[start + 1]
        )[0]
        assert "OPERATION_NOT_SUPPORTED" in section
        assert "UPGRADE-4.3.md#upgrading-to-430" in section


def test_upgrade_guide_has_a_4_3_0_section() -> None:
    """Tell 4.2 users what the SSE error body and the filter check change.

    The section lives in its own 4.3 guide and names the new error code, the
    content type switch and the transport.
    """
    guide = (ROOT / "docs/UPGRADE-4.3.md").read_text(encoding="utf-8")
    assert guide.startswith("# Upgrading to django-graphex 4.3\n")
    assert "\n## Upgrading to 4.3.0\n" in guide
    section = guide.split("\n## Upgrading to 4.3.0\n", maxsplit=1)[1]
    section = section.split("\n## ", maxsplit=1)[0]
    for needle in ("OPERATION_NOT_SUPPORTED", "application/json", "text/plain", "SSE"):
        assert needle in section


def test_upgrade_guides_link_in_order() -> None:
    """Link the 4.2 guide to the 4.3 guide and list the newer guide first.

    The navigation puts the 4.3 entry above the 4.2 entry.
    """
    old = (ROOT / "docs/UPGRADE-4.2.md").read_text(encoding="utf-8")
    assert "[4.3 upgrade guide](UPGRADE-4.3.md)" in old
    nav = (ROOT / "zensical.yml").read_text(encoding="utf-8")
    assert "Upgrading to django-graphex 4.3: UPGRADE-4.3.md" in nav
    assert nav.index("UPGRADE-4.3.md") < nav.index("UPGRADE-4.2.md")
