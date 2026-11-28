"""Contracts for the 4.3.1 release metadata, notes and upgrade guide."""

import tomllib
from pathlib import Path

from tests._repo_only import requires_repo_paths

ROOT = Path(__file__).resolve().parents[1]
VERSION = "4.3.1"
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

    The README, the installation page and the 4.3 guide carry them.
    """
    for relative in ("README.md", "docs/installation.md", "docs/UPGRADE-4.3.md"):
        text = (ROOT / relative).read_text(encoding="utf-8")
        assert f'pip install "django-graphex=={VERSION}"' in text
        assert 'django-graphex==4.3.0"' not in text
        assert FLOOR in text
    for relative in ("README.md", "docs/installation.md"):
        text = (ROOT / relative).read_text(encoding="utf-8")
        assert f'uv add "django-graphex[subscriptions]=={VERSION}"' in text
        assert 'django-graphex[subscriptions]==4.3.0"' not in text


def test_changelog_dates_the_release_above_4_3_0() -> None:
    """Date the 4.3.1 section and keep 4.3.0 directly below it.

    Both changelog copies list 4.3.1 and then 4.3.0, and the section names the
    two test fixes by pull request number.
    """
    for relative in ("CHANGELOG.md", "docs/changelog.md"):
        notes = (ROOT / relative).read_text(encoding="utf-8")
        headings = [
            line
            for line in notes.splitlines()
            if line.startswith("## ") and line != "## Unreleased"
        ]
        assert headings[:2] == [f"## {VERSION} — {DATE}", "## 4.3.0 — 2026-11-26"]
        section = notes.split(headings[0], maxsplit=1)[1].split(headings[1])[0]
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
