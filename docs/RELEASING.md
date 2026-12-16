# Releasing

A pushed version tag starts the release workflow. It validates the tag and
changelog, then runs the same Python test matrix and wheel smoke test as CI.
GitHub Actions publishes the resulting sdist and wheel to PyPI using Trusted
Publishing and attaches those same files to the GitHub release.

## Where the version lives

The version is declared in `src/ai_crontab/__init__.py`:

```python
__version__ = "0.2.0"
```

`pyproject.toml` declares `dynamic = ["version"]` and reads that attribute, so
the packaging metadata, `ai-crontab --version` and the tag all come from the
same place. A test in `tests/test_release.py` checks the first two still agree,
because a broken dynamic version produces a wheel that says `0.0.0` in its
metadata and something else on the command line.

## Making a release

1. **Move the notes.** In `CHANGELOG.md`, rename `## Unreleased` to the version
   and the date, and put a fresh empty `## Unreleased` above it:

   ```markdown
   ## Unreleased

   Nothing yet.

   ## 0.2.0 - 2026-12-16
   ```

2. **Bump `__version__`** in `src/ai_crontab/__init__.py` to match.

3. **Rehearse it.** This prints exactly what the release page will say, or
   exits with the reason it cannot:

   ```bash
   python scripts/release-check.py v0.2.0
   ```

4. **Commit and push**, and wait for the `tests` workflow to come back green.
   Both the test matrix and the package check must pass before publishing.

5. **Tag and push the tag:**

   ```bash
   git tag -a v0.2.0 -m "ai-crontab 0.2.0"
   git push origin v0.2.0
   ```

6. **Watch it land:**

   ```bash
   gh run watch
   gh release view v0.2.0
   python -m pip index versions ai-crontab
   ```

## When it goes wrong

The workflow checks the tag before it builds or publishes anything, so the
tag can be corrected before anything is published.

| Symptom | What happened | Fix |
|---------|---------------|-----|
| `tag v0.2.0 does not match version 0.1.0` | Tagged without bumping `__version__` | `git tag -d v0.2.0 && git push --delete origin v0.2.0`, bump, retag |
| `CHANGELOG.md has no section for 0.2.0` | Bumped the version, did not write the notes | Same: delete the tag, add the section, retag |
| Tests fail at the tag | The test matrix blocked publication | Rerun failed jobs if the failure was transient. For a code fix, correct the unpublished tag. |
| PyPI rejects the publisher | The PyPI settings do not match the workflow identity | Check the publisher settings below and rerun failed jobs. |
| PyPI succeeds but GitHub release creation fails | The distributions are already public on PyPI | Rerun the failed GitHub job. |
| A published distribution needs a fix | PyPI versions are immutable | Publish a new version. |

## Prereleases

Any tag with something after the third number, such as `v0.2.0rc1`, is
published as a prerelease and does not become the release people are shown as
Latest. Everything else about the flow is identical.

## PyPI

The [PyPI Trusted Publisher](https://docs.pypi.org/trusted-publishers/)
authorizes owner `ThinkerYzu`, repository `ai-crontab`, workflow `release.yml`,
and GitHub Actions environment `pypi`. The environment permits deployment
from `v*` tags. GitHub Actions uses a short-lived credential for each upload.
