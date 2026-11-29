"""Contracts for the 4.4.0 release metadata, notes and upgrade guide."""

import tomllib
from pathlib import Path

from tests._repo_only import requires_repo_paths

ROOT = Path(__file__).resolve().parents[1]
VERSION = "4.4.0"
DATE = "2026-11-28"
FLOOR = "graphql-core>=3.3.1,<3.4"


def _toml(path: Path) -> dict:
    """Read a TOML document.

    Args:
        path: Project or lock path to parse.

    Returns:
        Parsed TOML document.
    """
    return tomllib.loads(path.read_text(encoding="utf-8"))


@requires_repo_paths("examples/playground/uv.lock")
def test_version_agrees_with_both_local_locks() -> None:
    """Keep the package and both editable lock entries on one version.

    The graphql-core floor and the locked 3.3.x release are checked too.
    """
    project = _toml(ROOT / "pyproject.toml")["project"]
    assert project["version"] == VERSION
    assert FLOOR in project["dependencies"]
    for path, source in (
        (ROOT / "uv.lock", "."),
        (ROOT / "examples/playground/uv.lock", "../../"),
    ):
        packages = {p["name"]: p for p in _toml(path)["package"]}
        assert packages["django-graphex"]["version"] == VERSION
        assert packages["django-graphex"]["source"] == {"editable": source}
        locked = tuple(int(n) for n in packages["graphql-core"]["version"].split("."))
        assert locked[:2] == (3, 3)
        assert locked >= (3, 3, 1)


def test_install_snippets_name_the_current_version() -> None:
    """Reject install commands that pin the previous release.

    The README, the installation page and the 4.4 guide carry them.
    """
    for relative in ("README.md", "docs/installation.md", "docs/UPGRADE-4.4.md"):
        text = (ROOT / relative).read_text(encoding="utf-8")
        assert f'pip install "django-graphex=={VERSION}"' in text
        assert 'django-graphex==4.3.1"' not in text
        assert FLOOR in text
    for relative in ("README.md", "docs/installation.md"):
        text = (ROOT / relative).read_text(encoding="utf-8")
        assert f'uv add "django-graphex[subscriptions]=={VERSION}"' in text
        assert 'django-graphex[subscriptions]==4.3.1"' not in text


def test_changelog_dates_the_release_above_4_3_1() -> None:
    """Date the 4.4.0 section and keep 4.3.1 directly below it.

    Both changelog copies list 4.4.0 and then 4.3.1, and the section names the
    new setting, both pull requests and the upgrade note.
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
