# Contributing

## Setup

You need Python 3.14 or later and [uv](https://docs.astral.sh/uv/). `uv sync` installs the app along with the dev tools.

## Checks

CI runs these checks on the oldest Python that `requires-python` in `pyproject.toml` allows, currently 3.14. The tests use fakes for the MOTU and the panel, so they need neither device nor a config file.

```bash
uv run ruff check .
uv run ruff format --check .
uv run pytest --cov --cov-report=term-missing
```

The coverage report lists the lines and branches that the tests miss. CI fails when total branch coverage drops below 90%, shows the same table in the run summary, and each run on master updates the coverage badge in the README.

Pull requests also run a dependency review, which fails if the change introduces a high or critical vulnerability. CI also builds the Docker image for linux/amd64, without pushing it.

## Pull requests

Keep each pull request focused on one change, and open separate pull requests for unrelated changes. Pull requests are squash-merged, so the title becomes the commit subject on master and the description becomes the commit body.

The title follows [Conventional Commits](https://www.conventionalcommits.org/), and CI checks it:

- The type is lowercase: `feat`, `fix`, `perf`, `refactor`, `test`, `ci`, `docs`, `build`, `style`, `chore` or `revert`
- The description is lowercase, as in `feat: add fader hold` or `fix: keep solo override on reconnect`
- A `!` after the type marks a breaking change, as in `refactor!: rename the level API`. A `BREAKING CHANGE:` footer in the description does the same.

A pull request with a single change keeps a plain description. When a pull request contains several changes, list each one as its own conventional entry in the description, separated by blank lines, so each gets a changelog entry:

```text
feat: add ring presets

fix: keep solo override on reconnect
```

The maintainer may edit the title and description before merging.

Pull requests don't change the version. Releases are handled by [release-please](https://github.com/googleapis/release-please), which bumps the version and writes [CHANGELOG.md](CHANGELOG.md) from the merged titles and descriptions.

Dependabot version-update pull requests use a `chore(deps):` title, or `ci(deps):` for GitHub Actions, so they follow this convention and stay out of the changelog. Retitle a security-update pull request to `fix(deps):` before merging so it appears in the changelog. Python minor and major Docker image updates are ignored so the builder and runner stay on the same Python version; bump both images together by hand.

Trivy scans the published image every week and after each release, and lists the fixable high and critical findings in code scanning. A fixable critical finding fails the run. For a finding in the base image, merge the Dependabot Docker pull request with a `fix(deps):` title, so the next release rebuilds the image.

OSV-Scanner checks `uv.lock` against the OSV database every week and when it changes, and lists each finding from master in code scanning with the package, its version and the fixed version when there is one. A pull request fails only on findings it adds. Fix a finding by updating the dependency, either by merging the Dependabot security pull request retitled to `fix(deps):` or by upgrading it by hand.

## Security issues

Report vulnerabilities privately, as described in [SECURITY.md](SECURITY.md), not in public issues or pull requests.
