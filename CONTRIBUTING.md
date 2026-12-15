# Contributing

Thanks for helping improve `ctxd`. This guide covers the local development
workflow, pull request expectations, and release notes specific to this
repository.

## Development Setup

Clone the repository, then install the project and development dependencies with
`uv`:

```bash
uv sync
```

Verify the CLI is available through the local environment:

```bash
uv run ctxd --version
```

This project supports Python 3.11 and 3.12.

## Running Tests

Run the test suite before opening a pull request:

```bash
uv run pytest tests -v
```

Add or update tests when changing SDK behavior, CLI behavior, configuration
handling, or error handling.

## Pull Requests

Keep pull requests focused on one change or closely related set of changes.
Before opening a PR:

- Create a branch for the change.
- Add or update tests for behavior changes.
- Update `README.md` or other docs for user-facing changes.
- Run `uv run pytest tests -v`.
- Mention any tests you could not run in the PR description.

Maintainers may ask for revisions before merging. Documentation-only PRs usually
do not need a package version bump.

## Bug Reports and Feature Requests

When filing a bug report, include:

- The installed `ctxd` version.
- Your Python version and operating system.
- The command or code snippet that reproduces the issue.
- Expected behavior and actual behavior.
- Relevant traceback or command output.

For feature requests, describe the use case, the current limitation, and the
interface affected, such as the Python SDK, CLI, MCP, or REST API.

## Security Reports

Do not open a public issue for security vulnerabilities, leaked credentials, or
bugs that could expose private data. Contact the maintainers privately with the
details and enough information to reproduce or assess the issue.

## Bumping the Package Version

The package version is defined in four places:

- `project.version`
- `tool.bumpversion.current_version`
- `npm/package.json` (and its generated `npm/package-lock.json`)
- `rust/ctxd-cli/Cargo.toml` (and its generated `Cargo.lock`)

PyPI and npm do not allow re-publishing the same version. Any PR that should
publish a new package must bump all values to the next version before merging.
Maintainers may ask for a version bump when a change should be released.

### Manual Version Bump

For a patch release, update `pyproject.toml`:

```toml
[project]
version = "0.1.14"

[tool.bumpversion]
current_version = "0.1.14"
```

Then run the test suite:

```bash
uv run pytest tests -v
```

Commit the version bump with the code change:

```bash
git add pyproject.toml
git commit -m "Bump version to 0.1.14"
```

### Using bump-my-version

This repository includes `tool.bumpversion` configuration. If
`bump-my-version` is installed, you can bump the patch version with:

```bash
uv tool run bump-my-version bump patch
```

Review the resulting `pyproject.toml` change before committing it.

After any version bump, update the npm lockfile and verify that the Python and
npm versions match:

```bash
cd npm
npm install --package-lock-only --ignore-scripts
npm test
cd ../rust/ctxd-cli
cargo test --locked
```

### Publishing

Publishing is handled by GitHub Actions. Pull requests run tests and build the
package, install the built wheel in a clean environment, and test the npm
wrapper, but do not publish to PyPI or npm.

After a PR is merged, a push to `main` runs the full test job. If the tests pass,
each publish job checks whether the current version already exists in its
registry:

- If the version does not exist in that registry, the package is published.
- If the version already exists, publishing is skipped.

Do not push release tags to publish. Releases are published from `main` after
the merge commit passes CI.

PyPI authentication uses Trusted Publishing (OIDC), so the repository does not
store a PyPI API token. Configure the publisher for the `ctxd` PyPI project with:

- GitHub owner: `ctxd-dev`
- Repository: `ctxd`
- Workflow: `ci.yaml`
- Environment: `pypi`

The publish job needs `id-token: write`; it does not need any PyPI secret. Keep
the GitHub `pypi` environment protected so only approved release branches and
maintainers can publish.

npm also uses Trusted Publishing without an npm token. Configure the npm package
publisher with GitHub owner `ctxd-dev`, repository `ctxd`, workflow `ci.yaml`,
and environment `npm`. The trusted publisher must allow `npm publish`, and the
GitHub `npm` environment should have the same release protections as `pypi`.

The `ctxd-cli` crate uses crates.io Trusted Publishing. Configure its GitHub
publisher with owner `ctxd-dev`, repository `ctxd`, workflow `ci.yaml`, and
environment `crates-io`. The workflow exchanges GitHub's OIDC identity for a
short-lived crates.io token; do not store a crates.io API token in GitHub.
