"""Structural contracts for the tag-driven release workflow."""

from __future__ import annotations

import re
from fnmatch import fnmatchcase
from pathlib import Path

from tests._repo_only import requires_repo_paths

ROOT = Path(__file__).parents[1]
WORKFLOW = ROOT / ".github/workflows/cicd.yaml"
MANUAL_DOCS = ROOT / ".github/workflows/docs.yml"
RELEASE_DOCS = ROOT / "docs/releasing.md"
CONTRIBUTING_DOCS = ROOT / "docs/contributing.md"
DOCS_CONFIG = ROOT / "zensical.yml"
PRODUCTION_REF_GUARD = (
    "github.event_name == 'push' && startsWith(github.ref, 'refs/tags/v')"
)


def _workflow() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def _job(name: str) -> str:
    match = re.search(
        rf"(?ms)^  {re.escape(name)}:\n(.*?)(?=^  [a-z][a-z0-9-]*:\n|\Z)",
        _workflow(),
    )
    assert match, f"workflow job {name!r} not found"
    return match.group(1)


@requires_repo_paths(".github/workflows/cicd.yaml", ".github/workflows/docs.yml")
def test_security_patch_child_pr_runs_ci_without_widening_release_triggers() -> None:
    """Run CI for the selected child base without changing release triggers.

    Only pull-request bases expand; push and publication restrictions remain.
    """
    workflow = _workflow()
    triggers = workflow.split("on:\n", 1)[1].split("\npermissions:", 1)[0]
    pull_request = triggers.split("  pull_request:\n", 1)[1].split(
        "  workflow_dispatch:", 1
    )[0]
    branches = set(re.findall(r"(?m)^    - '?([^'\n]+)'?$", pull_request))

    assert {"main", "v*.*.*", "codex/v3.1.1-*"} <= branches
    assert any(fnmatchcase("codex/v3.1.1-security", branch) for branch in branches)
    assert "    - 'codex/v3.1.1-*'" not in triggers.split("  pull_request:\n", 1)[0]


@requires_repo_paths(".github/workflows/cicd.yaml", ".github/workflows/docs.yml")
def test_graphql_core_migration_branches_run_ci_without_widening_publish() -> None:
    """Admit only the migration integration and child bases to CI.

    The existing release tag and manual publication triggers stay separate.
    """
    triggers = _workflow().split("on:\n", 1)[1].split("\npermissions:", 1)[0]
    push = triggers.split("  push:\n", 1)[1].split("  pull_request:\n", 1)[0]
    pull_request = triggers.split("  pull_request:\n", 1)[1].split(
        "  workflow_dispatch:", 1
    )[0]
    push_branches, push_tags = push.split("    tags:\n", 1)
    branch_pattern = r"(?m)^    - '?([^'\n]+)'?$"
    assert set(re.findall(branch_pattern, push_branches)) == {
        "main",
        "v*.*.*",
        "codex/graphql-core-3.3",
    }
    assert set(re.findall(branch_pattern, pull_request)) == {
        "main",
        "v*.*.*",
        "codex/v3.1.1-*",
        "codex/graphql-core-3.3",
        "codex/graphql-core-3.3-*",
    }
    assert push_tags.strip() == "- 'v*.*.*'"
    assert "  workflow_dispatch:" in triggers
    for base in ("codex/graphql-core-3.3", "codex/graphql-core-3.3-t1"):
        assert any(
            fnmatchcase(base, branch)
            for branch in re.findall(branch_pattern, pull_request)
        )
    assert not any(
        fnmatchcase("codex/unrelated-feature", branch)
        for branch in re.findall(branch_pattern, pull_request)
    )


@requires_repo_paths(".github/workflows/cicd.yaml", ".github/workflows/docs.yml")
def test_release_artifact_builds_and_validates_one_distribution_pair() -> None:
    """Verify one job builds and validates the distribution pair.

    The workflow must create the reusable, checksummed artifact only once.
    """
    workflow = _workflow()
    artifact = _job("release-artifact")
    assert workflow.count("uv build") == 1
    assert "needs: [ get-version ]" in artifact
    assert "find dist -maxdepth 1 -type f -name '*.whl'" in artifact
    assert "find dist -maxdepth 1 -type f -name '*.tar.gz'" in artifact
    assert "check_wheel_install.py" in artifact
    assert "release_audit.py" in artifact
    assert "SHA256SUMS" in artifact
    assert "name: python-dist" in artifact
    assert "actions/upload-artifact@" in artifact


@requires_repo_paths(".github/workflows/cicd.yaml", ".github/workflows/docs.yml")
def test_release_consumers_download_and_verify_the_same_artifact() -> None:
    """Verify every publisher reuses the checksummed artifact.

    Publishing and GitHub Release must consume the bytes from the build job.
    """
    for job_name in ("publish", "create-release"):
        job = _job(job_name)
        assert "actions/download-artifact@" in job
        assert "name: python-dist" in job
        assert "sha256sum -c SHA256SUMS" in job
        assert "uv build" not in job

    publish = _job("publish")
    assert "uv publish dist/*.whl dist/*.tar.gz" in publish
    create_release = _job("create-release")
    assert "dist/*" in create_release


@requires_repo_paths(".github/workflows/cicd.yaml", ".github/workflows/docs.yml")
def test_checkout_free_publisher_does_not_restore_a_package_cache() -> None:
    """Avoid cache dependency lookup when the publisher has no checkout.

    Only jobs that install project dependencies should restore a package cache.
    """
    publish = _job("publish")
    setup_uv = publish.split("    - name: Install uv\n", 1)[1].split(
        "\n    - name:", 1
    )[0]

    assert "        enable-cache: false\n" in setup_uv
    assert "cache-suffix:" not in setup_uv
    for job_name, suffix in (
        ("release-artifact", "release-artifact"),
        ("docs-build", "docs-build"),
    ):
        producer = _job(job_name)
        assert "        enable-cache: true\n" in producer
        assert f"        cache-suffix: {suffix}\n" in producer


@requires_repo_paths(".github/workflows/cicd.yaml", ".github/workflows/docs.yml")
def test_checkout_free_publisher_allows_its_intentionally_empty_workdir() -> None:
    """Skip only the expected empty-workdir warning in the publisher.

    The publisher consumes immutable artifacts without checking out source.
    """
    publish = _job("publish")
    setup_uv = publish.split("    - name: Install uv\n", 1)[1].split(
        "\n    - name:", 1
    )[0]

    assert "        ignore-empty-workdir: true\n" in setup_uv
    assert "actions/checkout@" not in publish


def test_immutable_artifact_contract_is_published_in_the_docs() -> None:
    """Verify maintainers can discover the build-once release contract.

    The documentation navigation must expose every immutable-artifact invariant.
    """
    documentation = RELEASE_DOCS.read_text(encoding="utf-8")
    navigation = DOCS_CONFIG.read_text(encoding="utf-8")
    assert "Release process: releasing.md" in navigation
    for requirement in (
        "one wheel and one source distribution",
        "SHA256SUMS",
        "python-dist",
        "must not rebuild",
    ):
        assert requirement in documentation


@requires_repo_paths(".github/workflows/cicd.yaml", ".github/workflows/docs.yml")
def test_publish_waits_for_every_release_gate() -> None:
    """Publication cannot bypass tests, packaging, docs, or example-project gates.

    This test protects the corresponding regression contract.
    """
    publish = _job("publish")
    needs_match = re.search(r"needs: \[([^]]+)]", publish)
    assert needs_match
    actual = {item.strip() for item in needs_match.group(1).split(",")}
    assert actual == {
        "test",
        "base-install",
        "lint-and-security",
        "diff-check",
        "coverage",
        "postgresql",
        "docs-build",
        "playground",
        "release-artifact",
        "get-version",
    }


@requires_repo_paths(".github/workflows/cicd.yaml", ".github/workflows/docs.yml")
def test_release_branch_has_a_cumulative_diff_check_gate() -> None:
    """Reject whitespace errors accumulated anywhere on the release branch.

    The gate compares HEAD with the shared main-branch merge base, rather than
    checking only the latest child PR, and must block publication.
    """
    command = "python3 scripts/check_docstrings.py . --strict-public --strict-content"
    diff_check = _job("diff-check")
    publish = _job("publish")
    documentation = CONTRIBUTING_DOCS.read_text(encoding="utf-8")

    assert "fetch-depth: 0" in diff_check
    assert "git merge-base origin/main HEAD" in diff_check
    assert 'git diff --check "$BASE_COMMIT"..HEAD' in diff_check
    assert "diff-check" in publish.split("needs: [", 1)[1].split("]", 1)[0]
    assert command in diff_check
    assert "RATCHET_BASE" not in diff_check
    assert "--diff-base" not in diff_check
    assert command in documentation
    requirements = "|".join(
        (
            "A. **Complete public Google style.**",
            "B. **Signature-owned types.**",
            "C. **Plain-text docstrings.**",
            "benchmarks",
            "examples/playground",
        )
    )
    assert all(item in documentation for item in requirements.split("|"))


@requires_repo_paths(".github/workflows/cicd.yaml", ".github/workflows/docs.yml")
def test_docs_are_built_before_publish_and_deployed_afterward() -> None:
    """Pages deploys the documentation artifact already validated before PyPI.

    This test protects the corresponding regression contract.
    """
    workflow = _workflow()
    docs = _job("docs-build")
    deploy = _job("deploy-docs")
    assert workflow.index("  docs-build:") < workflow.index("  publish:")
    assert "zensical build --clean" in docs
    assert "actions/upload-pages-artifact@" in docs
    assert "needs: [ publish, docs-build ]" in deploy
    assert "actions/deploy-pages@" in deploy
    assert "zensical build" not in deploy
    assert "actions/checkout@" not in deploy


@requires_repo_paths(".github/workflows/cicd.yaml", ".github/workflows/docs.yml")
def test_manual_docs_deploy_pages_only_from_main() -> None:
    """The manual docs workflow deploys Pages from main and nowhere else.

    The Pages upload and deploy are guarded by the main ref, the preview
    artifact stays available for any ref, and both deploy jobs share the
    pages concurrency group so a manual and a release deploy never overlap.
    """
    manual = MANUAL_DOCS.read_text(encoding="utf-8")
    guard = "if: github.ref == 'refs/heads/main'"
    build, deploy = manual.split("\n  deploy:", 1)
    assert "name: docs-preview" in build and guard not in build.split("Upload")[0]
    assert re.search(rf"{guard}\n\s+uses: actions/upload-pages-artifact@", build)
    # configure-pages would need a Pages permission the preview build must not hold.
    assert "actions/configure-pages@" not in manual
    assert guard in deploy.split("steps:", 1)[0]
    assert "actions/deploy-pages@" in deploy
    assert "pages: write" in deploy and "id-token: write" in deploy
    assert "pages: write" not in build
    assert "name: github-pages" in deploy
    assert "url: ${{ steps.deployment.outputs.page_url }}" in deploy
    assert "group: pages" in deploy and "cancel-in-progress: false" in deploy
    release_deploy = _job("deploy-docs")
    assert 'group: "pages"' in release_deploy
    assert PRODUCTION_REF_GUARD in release_deploy


@requires_repo_paths(".github/workflows/cicd.yaml", ".github/workflows/docs.yml")
def test_manual_publish_is_testpypi_only_and_tags_are_production_only() -> None:
    """Manual runs stay in staging even when dispatched from a version tag.

    Production requires both a tag ref and a push event; neither alone suffices.
    """
    workflow = _workflow()
    dispatch = workflow.split("  workflow_dispatch:", 1)[1].split(
        "\n\npermissions:", 1
    )[0]
    publish = _job("publish")
    assert "inputs:" not in dispatch
    assert "github.event.inputs" not in publish
    routing = publish.split("    if: |\n", 1)[1].split("    environment:", 1)[0]
    assert " ".join(routing.split()) == (
        f"({PRODUCTION_REF_GUARD}) || github.event_name == 'workflow_dispatch'"
    )
    assert f"{PRODUCTION_REF_GUARD} && 'production' || 'staging'" in publish
    pypi = re.search(r"name: Publish to PyPI\n\s+if: ([^\n]+)", publish)
    assert pypi and pypi.group(1) == PRODUCTION_REF_GUARD
    assert re.search(
        r"name: Publish to TestPyPI\n\s+if: github\.event_name == 'workflow_dispatch'",
        publish,
    )
    for event, ref, production in (
        ("push", "refs/tags/v4.1.0", True),
        ("push", "refs/heads/main", False),
        ("workflow_dispatch", "refs/tags/v4.1.0", False),
        ("workflow_dispatch", "refs/heads/main", False),
    ):
        assert (event == "push" and ref.startswith("refs/tags/v")) is production
    assert "manual dispatch from a version tag" in RELEASE_DOCS.read_text(
        encoding="utf-8"
    )


@requires_repo_paths(".github/workflows/cicd.yaml", ".github/workflows/docs.yml")
def test_release_and_pages_require_a_pushed_version_tag() -> None:
    """Keep manual tag dispatches out of downstream production actions.

    The release and Pages jobs must not infer production from a tag ref alone.
    """
    create_release = _job("create-release")
    release_guard = create_release.split("    if: |\n", 1)[1].split("    steps:", 1)[0]
    assert " ".join(release_guard.split()) == (
        f"needs.publish.result == 'success' && {PRODUCTION_REF_GUARD}"
    )
    docs = _job("docs-build")
    for step in (
        "Setup Pages for a tagged release",
        "Upload tagged documentation artifact",
    ):
        match = re.search(rf"name: {step}\n\s+if: ([^\n]+)", docs)
        assert match and match.group(1) == PRODUCTION_REF_GUARD
    deploy = _job("deploy-docs")
    assert f"    if: {PRODUCTION_REF_GUARD}\n" in deploy


@requires_repo_paths(".github/workflows/cicd.yaml", ".github/workflows/docs.yml")
def test_only_the_github_release_job_can_write_to_the_repository() -> None:
    """Keep the write token away from every job that runs project code.

    Tests and builds execute third-party packages, so the workflow default is
    read-only and only the job that creates the GitHub Release opts into write.
    """
    workflow = _workflow()
    default = workflow.split("\npermissions:\n", 1)[1].split("\njobs:", 1)[0]
    assert default.split() == ["contents:", "read"]
    assert workflow.count("contents: write") == 1
    assert "    permissions:\n      contents: write\n" in _job("create-release")
    assert "packages: write" not in workflow


@requires_repo_paths(".github/workflows/cicd.yaml", ".github/workflows/docs.yml")
def test_tag_version_is_rejected_before_the_artifact_build() -> None:
    """A mismatched tag fails in get-version before any releasable bytes exist.

    This test protects the corresponding regression contract.
    """
    workflow = _workflow()
    version = _job("get-version")
    publish = _job("publish")
    assert "GITHUB_REF_NAME#v" in version
    assert "does not match pyproject.toml version" in version
    assert "GITHUB_REF_NAME#v" not in publish
    assert workflow.index("Verify tag matches the package version") < workflow.index(
        "uv build"
    )


@requires_repo_paths(".github/workflows/cicd.yaml", ".github/workflows/docs.yml")
def test_codecov_upload_pins_pypi_cli_and_fails_closed() -> None:
    """Use the pinned supported acquisition route without swallowing errors.

    Exact step inputs preserve authentication and reports while rejecting
    alternate binaries, TLS bypasses, validation overrides and skipped uploads.
    """
    coverage = _job("coverage")
    marker = "    - name: Upload coverage to Codecov\n"
    assert coverage.count(marker) == 1
    upload = coverage.split(marker, maxsplit=1)[1]
    assert (
        upload.strip()
        == "\n".join(
            (
                "      uses: codecov/codecov-action@fb8b3582c8e4def4969c97caa2f19720cb33a72f # v7",
                "      with:",
                "        token: ${{ secrets.CODECOV_TOKEN }}",
                "        files: ./coverage.xml",
                "        use_pypi: true",
                "        version: v11.3.1",
                "        fail_ci_if_error: true",
                "        verbose: true",
            )
        ).strip()
    )


def test_codecov_distribution_tradeoff_and_acceptance_are_documented() -> None:
    """Explain the acquisition trust change and real hosted acceptance.

    A version pin and a green job do not prove a complete upload or signed
    standalone-binary provenance for a Python-package installation.
    """
    documents = [CONTRIBUTING_DOCS.read_text(encoding="utf-8")]
    for path in (ROOT / "CHANGELOG.md", ROOT / "docs/changelog.md"):
        documents.append(
            path.read_text(encoding="utf-8").split("## 3.1.1", maxsplit=1)[0]
        )
    for document in documents:
        for requirement in (
            "codecov-cli",
            "11.3.1",
            "PyPI",
            "HTTPS",
            "GPG/checksum",
            "fail_ci_if_error",
        ):
            assert requirement in document
    guidance = documents[0]
    for requirement in (
        "use_pypi: true",
        "version: v11.3.1",
        "fail_ci_if_error: true",
        "not equivalent",
        "transitive dependencies",
        "both Codecov project and patch checks",
        "exact commit",
    ):
        assert requirement in guidance
