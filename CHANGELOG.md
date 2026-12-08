# Changelog

Notable changes to this project. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.2.0]

### Added

- `--markdown` prints the result as Markdown tables for a CI job summary, with names and versions from the lockfile shown as code.
- README: a GitHub Actions workflow that checks the lockfiles of each pull request against its base branch.
- `--allow FILE` lists packages whose provenance downgrades are expected: they are shown as `allowed` and do not count for `--fail-on downgrade`. With `--git` the file is read at the revision, so a change cannot allow its own downgrade.
- `poetry.lock` support (lock-version 2, written by Poetry 1.5 and later), including in the lockfiles `--git` looks for.

## [0.1.0]

### Added

- `trustgate diff OLD NEW` compares two lockfiles, and `trustgate diff --git REF [LOCKFILE ...]` compares lockfiles with their content at a git revision. Reads `package-lock.json` and `npm-shrinkwrap.json` (lockfileVersion 2 and 3, including nested copies and `npm:` aliases) and `uv.lock`.
- For every registry package now locked at a new version, asks npm's attestations endpoint or PyPI's Integrity API (every locked sdist and wheel) whether the earlier and the new versions have build provenance, and reports a `downgrade` when the new version has less, or a `publisher` change when a repository or workflow that built none of the earlier versions built the new one. Files added to a version that was already locked are looked up too.
- Packages from git, a URL or another registry are listed as not checked when they are new or changed, and so are lockfile entries that do not add up: an npm `resolved` URL that is not the registry's tarball of the entry's name and version, a `name` that differs from its folder without an `npm:` alias, `uv.lock` files on another host than the index's, and a file whose digest changed while its version stayed the same. Local sources are ignored. A 404 means no provenance only from npm and PyPI; from a mirror it makes the package not checked.
- Warnings only by default: exit 0 whatever is found, 1 with `--fail-on downgrade`, `publisher` or `unchecked` when that is found, and 2 on errors, including any version that could not be checked. `--json` for machine-readable output.
- Requests go only to `https://` registry URLs (`--npm-registry` and `--pypi-url` for mirrors), with no credentials, a timeout for each request as a whole, no redirects, and answers limited to 1 MiB and checked to be complete. Names, versions and file names from the lockfile are validated before they go into a URL. git runs from an absolute `PATH` entry only, never fetches, and any git failure is an error.
