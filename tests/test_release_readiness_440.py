"""Contracts for the 4.4.0 release metadata, notes and upgrade guide."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = "4.4.0"
DATE = "2026-11-28"


def test_changelog_dates_the_release_above_4_3_1() -> None:
    """Date the 4.4.0 section and keep 4.3.1 directly below it.

    Both changelog copies list 4.4.0 and then 4.3.1, and the section names the
    new setting, both pull requests and the upgrade note. A 4.5.0 heading may sit
    above.
    """
    for relative in ("CHANGELOG.md", "docs/changelog.md"):
        notes = (ROOT / relative).read_text(encoding="utf-8")
        headings = [line for line in notes.splitlines() if line.startswith("## ")]
        start = headings.index(f"## {VERSION} — {DATE}")
        assert headings[start : start + 2] == [
            f"## {VERSION} — {DATE}",
            "## 4.3.1 — 2026-11-28",
        ]
        section = notes.split(headings[start], maxsplit=1)[1].split(
            headings[start + 1]
        )[0]
        for needle in ("COST_ROW_WEIGHT", "#266", "#265"):
            assert needle in section
        assert "UPGRADE-4.4.md#upgrading-to-440" in section


def test_upgrade_guide_has_a_4_4_0_section() -> None:
    """Tell 4.3 users what the row weight changes and how to adapt.

    The section lives in its own 4.4 guide and names the setting, the budget,
    the measuring switch and the per-type weight.
    """
    guide = (ROOT / "docs/UPGRADE-4.4.md").read_text(encoding="utf-8")
    assert guide.startswith("# Upgrading to django-graphex 4.4\n")
    assert "\n## Upgrading to 4.4.0\n" in guide
    section = guide.split("\n## Upgrading to 4.4.0\n", maxsplit=1)[1]
    section = section.split("\n## ", maxsplit=1)[0]
    for needle in (
        "COST_ROW_WEIGHT",
        "MAX_QUERY_COST",
        "EXPOSE_QUERY_COST",
        "Meta.complexity",
    ):
        assert needle in section


def test_upgrade_guides_link_in_order() -> None:
    """Link the 4.3 guide to the 4.4 guide and list the newer guide first.

    The navigation puts the 4.4 entry above the 4.3 entry.
    """
    old = (ROOT / "docs/UPGRADE-4.3.md").read_text(encoding="utf-8")
    assert "[4.4 upgrade guide](UPGRADE-4.4.md)" in old
    nav = (ROOT / "zensical.yml").read_text(encoding="utf-8")
    assert "Upgrading to django-graphex 4.4: UPGRADE-4.4.md" in nav
    assert nav.index("UPGRADE-4.4.md") < nav.index("UPGRADE-4.3.md")
