# Release process

django-graphex publishes from GitHub Actions. Maintainers do not build or
upload distributions from a local checkout.

## Pinned CI tooling

GitHub Actions pins the `uv` executable itself to **0.12.9** in every
`astral-sh/setup-uv` step. That version was proven by the successful coverage
retry in [Actions run 33723354526](https://github.com/eamigo86/django-graphex/actions/runs/33723354526/job/100547717444).
The exact pin trades automatic upgrades for reproducible CI: review and update
it deliberately alongside the tool dependency bounds, in every workflow and
the structural test, rather than using `latest` or a version range.

## Immutable Python distribution

The `release-artifact` job is the only release job allowed to build the
package. It produces exactly one wheel and one source distribution, then:

1. smoke-tests the installed wheel outside the source checkout;
2. audits that same prebuilt wheel's dependency closure;
3. records both files in `SHA256SUMS`; and
4. uploads the files and checksums together as `python-dist`.

The PyPI publisher and GitHub Release jobs download `python-dist`, verify
`SHA256SUMS`, and must not rebuild either distribution. The GitHub Release
attaches the wheel, source distribution, and checksum manifest that passed the
release checks.

The publisher intentionally does not check out the repository: it only installs
`uv`, downloads the immutable distribution and verifies its checksums before
uploading. Its `setup-uv` step disables the package cache because there are no
project dependency files to key it, and explicitly allows the expected empty
working directory. Other jobs that install project dependencies keep caching.

This build-once flow means the bytes that were tested are the bytes that get
published. If a consumer job fails, rerun the workflow for the same immutable
tag; never replace an already published tag or artifact.

## Production event boundary

A manual dispatch from a branch or version tag stays in staging and publishes
only to TestPyPI. A manual dispatch from a version tag is not a production
release. Production PyPI publication, the GitHub Release and Pages deployment
require both a push event and a version-tag ref. The same condition selects
the production environment and the tagged Pages artifact; a tag name alone
cannot promote a manual run. The version-match check still rejects a tag that
does not match the package metadata before an artifact is built.

The workflow token is read-only by default. Only `create-release` has
`contents: write`; jobs that run tests or builds must not request it.

## Publishing the docs between releases

Release tags deploy the docs to GitHub Pages after PyPI. To publish them
between releases, run Actions → Documentation validation (manual) → Run
workflow with branch `main`: that run builds, checks and deploys the site. Any
other branch only builds the `docs-preview` artifact. Both deploys share the
`pages` concurrency group, so they never overlap.

A manual deploy from `main` can publish docs for changes not yet on PyPI; the
next release deploy overwrites it.

## Cumulative release-branch diff check

Every release run finds the shared merge base of `origin/main` and `HEAD`, then
runs `git diff --check` across that complete range. This catches whitespace
errors inherited from an earlier child PR instead of checking only the latest
slice. The gate blocks publication alongside tests, security and coverage.
