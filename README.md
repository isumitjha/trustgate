# trustgate

[![CI](https://github.com/isumitjha/trustgate/actions/workflows/ci.yml/badge.svg)](https://github.com/isumitjha/trustgate/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

npm and PyPI can record where a release was built: a signed statement, made by the CI job that published it, naming the source repository and the workflow file. npm calls it [provenance](https://docs.npmjs.com/generating-provenance-statements); PyPI stores it per file as [PEP 740](https://peps.python.org/pep-0740/) attestations. Several hijacked releases in the last two years had the same shape: a package whose releases had all come from CI, with provenance, suddenly got a release uploaded from a stolen token, without it. An open npm feature request ([npm/cli#9242](https://github.com/npm/cli/issues/9242)) asks npm to refuse such installs. Neither npm nor uv warns about it today.

`trustgate` looks at a lockfile change, finds the packages whose version changed, and asks the registry whether the old and the new version have provenance. It warns when a package goes from a release that had provenance to one that has none, and when the repository or workflow that built it changes. It reads `package-lock.json` (npm 7 and later), `uv.lock` and `poetry.lock`, and uses only the Python standard library.

## Install

Requires Python 3.13+.

```sh
uv tool install git+https://github.com/isumitjha/trustgate
```

## Usage

Compare two lockfiles:

```console
$ trustgate diff old-package-lock.json package-lock.json
package-lock.json: 4 changed packages
  publisher    @demo/parser         5.0.0 -> 5.1.0  provenance yes -> yes
               was https://github.com/demo/parser .github/workflows/release.yml
               now https://github.com/demo-fork/parser .github/workflows/publish.yml
  same         date-helpers         3.1.0 -> 3.2.0  provenance yes -> yes
  downgrade    example-http-client  2.4.1 -> 2.4.2  provenance yes -> no
  gained       tiny-glob-lite       1.0.3 -> 1.1.0  provenance no -> yes
  not checked  forked-util          (git source)
Checked 4 of 4 changed packages: 1 provenance downgrade, 1 publisher change. 1 package not checked.
Missing or changed provenance is a reason to look closer, not proof of an attack.
```

Or compare the lockfiles in the working tree with a git revision, such as the branch a pull request targets. Without file names, `--git` checks `npm-shrinkwrap.json`, `package-lock.json`, `uv.lock` and `poetry.lock` in the current folder, whichever exist (npm installs from `npm-shrinkwrap.json` when there is one). A lockfile that did not exist at the revision has nothing to compare; it is noted and counted as not checked:

```console
$ trustgate diff --git origin/main
$ trustgate diff --git origin/main web/package-lock.json api/uv.lock
```

For a PyPI package every locked file is checked, so a version can also have provenance on only some of them:

```console
$ trustgate diff old-uv.lock uv.lock --fail-on downgrade
uv.lock: 2 changed packages
  same         demo-sdk    0.9.0 -> 0.10.0  provenance yes -> yes
  downgrade    fast-parse  1.2.0 -> 1.3.0  provenance yes -> partial (1/2 files)
Checked 2 of 2 changed packages: 1 provenance downgrade, 0 publisher changes.
Missing or changed provenance is a reason to look closer, not proof of an attack.
$ echo $?
1
```

| Status | Meaning |
| ------ | ------- |
| `downgrade` | The new version has less provenance than the best of the versions locked before: `yes -> no`, or for a PyPI package `yes -> partial` when only some of its files have it |
| `allowed` | A downgrade of a package listed with `--allow`; it does not count as a downgrade |
| `publisher` | Both have provenance, but the new version was built by a repository or workflow that built none of the earlier ones. A downgrade can come with a publisher change; it then counts for both |
| `gained` | The new version has provenance and the earlier ones did not |
| `same` | No change in provenance |
| `error` | A version could not be checked; the reason is shown |
| `not checked` | A package new or changed in this diff that cannot be checked, with the reason: from git, a URL or another registry, a lockfile entry that does not match its own URL, a file that differs from the one locked before for the same version, or a 404 from a custom registry; see [What is checked](#what-is-checked) |

A package counts as changed when the new lockfile has it at a version the old one did not, or lists files for a version that it did not list before: PyPI accepts new files for a release that is already published, so those files are looked up and compared with the version's earlier files (`1.0.0 -> 1.0.0, 1 new file`). Packages added by the change have no earlier version to compare with and are not listed.

### Exit codes: warnings by default

Provenance is a disputed signal. Plenty of well-run packages publish from a maintainer's machine, a project can move its release job to another repository for good reasons, and a release built by CI can still contain malicious code. So `trustgate` warns and exits 0, even when it finds a downgrade. Use `--fail-on` when you want a CI job to stop.

| Exit code | Meaning |
| --------- | ------- |
| 0 | The check ran, whatever it found (unless `--fail-on` says otherwise) |
| 1 | `--fail-on` named something that was found: `downgrade`, `publisher` (a publisher change) or `unchecked` (a package that is not checked) |
| 2 | An error: invalid options, an unreadable lockfile, a git problem, or any version that could not be checked |

A version that could not be checked is never treated as having no provenance, or as fine: it is listed as `error` and the exit code is 2, even when `--fail-on` also matched. Packages that are not checked are listed and counted in the last line; `--fail-on unchecked` makes them fail the run.

### Options

| Option | Default | Meaning |
| ------ | ------- | ------- |
| `--git REF` | | Compare each lockfile with its content at REF |
| `--allow FILE` | | Package names whose downgrades are expected; see [Expected downgrades](#expected-downgrades) |
| `--fail-on KIND` | | Exit 1 when KIND is found: `downgrade`, `publisher` or `unchecked`; repeatable |
| `--json` | | Print the result as JSON |
| `--markdown` | | Print the result as Markdown, for a CI job summary |
| `--npm-registry URL` | `https://registry.npmjs.org/` | npm registry to ask, for lockfiles resolved from a mirror |
| `--pypi-url URL` | `https://pypi.org/` | PyPI-compatible server to ask; packages are checked when the lockfile names `URL/simple` as their index |
| `--timeout SECONDS` | 15 | How long to wait for each answer |

### Expected downgrades

Some packages publish most releases from CI and some by hand, so every update can look like a downgrade. List them in a file, one name per line; `#` starts a comment:

```text
# Releases are sometimes published from a maintainer's machine.
example-http-client
demo-sdk
```

```console
$ trustgate diff --git origin/main --allow .trustgate-allow --fail-on downgrade
package-lock.json: 1 changed package
  allowed      example-http-client  2.4.1 -> 2.4.2  provenance yes -> no
Checked 1 of 1 changed package: 0 provenance downgrades, 0 publisher changes, 1 allowed downgrade.
```

An allowed downgrade is still listed, but it does not count for `--fail-on downgrade`. The list covers downgrades only: publisher changes and packages that are not checked are reported as before. npm names must match exactly; Python names are compared as PEP 503 normalises them. With `--git`, the file is read as it is at REF, not from the working tree, so a change cannot allow its own downgrade; a list that is not in REF allows nothing.

### JSON output

`--json` prints one object, with the same exit codes. Each changed package has its status, every earlier version (`before`) and the new one (`after`):

```json
{
  "lockfiles": [
    {
      "path": "package-lock.json",
      "ecosystem": "npm",
      "note": null,
      "packages": [
        {
          "name": "example-http-client",
          "status": "downgrade",
          "before": [
            {
              "version": "2.4.1",
              "provenance": "yes",
              "files": 1,
              "files_with_provenance": 1,
              "publishers": ["https://github.com/example-org/example-http-client .github/workflows/release.yml"]
            }
          ],
          "after": {
            "version": "2.4.2",
            "provenance": "no",
            "files": 1,
            "files_with_provenance": 0,
            "publishers": []
          },
          "new_files": []
        }
      ],
      "not_checked": [{"name": "forked-util", "reason": "git source"}]
    }
  ],
  "downgrades": 1,
  "allowed_downgrades": 0,
  "publisher_changes": 0,
  "checked": 1,
  "not_checked": 1,
  "new_lockfiles": 0,
  "errors": 0
}
```

- `provenance`: `yes`, `no`, `partial` (only some of a PyPI version's files), or `null` with an `error`, or with `not_checked` when a custom registry answered 404.
- `files`: how many files were checked: 1 for npm, every sdist and wheel the lockfile lists for PyPI.
- `publishers`: who built it, when the registry says: the repository and workflow file for npm; for PyPI the trusted publisher's kind and its repository and workflow (GitHub, GitLab) or account (Google), plus its deployment environment if any.
- `checked`: how many changed packages were compared. `not_checked`: in each lockfile, the packages from other sources or with inconsistent entries, and why; at the top, how many packages were not checked in all, counting each lockfile with nothing to compare as one.
- `new_files`: for a version that was locked before, the files added to it; `after` is their provenance.
- `note` and `new_lockfiles`: a lockfile that did not exist at the `--git` revision, so there was nothing to compare, and how many.

### In GitHub Actions

On a pull request, `actions/checkout` checks out a merge commit whose first parent is the head of the base branch, so `--git HEAD^1` compares the lockfiles as they would be after the merge with the base branch. `--markdown` prints a table for the job summary page:

```yaml
name: Provenance

on: pull_request

permissions:
  contents: read

jobs:
  trustgate:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          fetch-depth: 2 # the merge commit and its parents
          persist-credentials: false
      - uses: astral-sh/setup-uv@1c37ad07a6a961277cf70c0d37d6f313000f5884 # v10.3.0
      - name: Check provenance of changed packages
        shell: bash # with pipefail, so trustgate's exit code is the step's
        run: |
          uvx --from git+https://github.com/isumitjha/trustgate@v0.2.0 \
            trustgate diff --git HEAD^1 --markdown | tee -a "$GITHUB_STEP_SUMMARY"
```

The job only warns. Add `--fail-on downgrade` to the command to make it fail on a downgrade, and `--fail-on unchecked` to fail on packages that could not be checked. Names and versions from the lockfile appear as code in the table, so a hostile lockfile cannot add links or HTML to the summary page.

## How it works

- **npm.** Each version's attestations are at `https://registry.npmjs.org/-/npm/v1/attestations/NAME@VERSION`, the URL the registry links from the version's `dist.attestations` field. The answer lists Sigstore bundles by `predicateType`. A version has provenance when one of them is a SLSA provenance statement (`https://slsa.dev/provenance/v1`, or `v0.2` from older builds). npm's own publish attestation, which comes with every version published with provenance, says nothing about how the package was built and is not counted. The publisher is the workflow's repository and file from the statement. npm's documentation does not describe this endpoint; this is how it answers, and for a version published without provenance it answers 404. See [Generating provenance statements](https://docs.npmjs.com/generating-provenance-statements) and [Viewing package provenance](https://docs.npmjs.com/viewing-package-provenance).
- **PyPI.** Provenance is kept per file, so every sdist and wheel that `uv.lock` or `poetry.lock` lists for the version is looked up with the [Integrity API](https://docs.pypi.org/api/integrity/): `https://pypi.org/integrity/PROJECT/VERSION/FILENAME/provenance`, with `Accept: application/vnd.pypi.integrity.v1+json`. A 404 means the file has no provenance. The publisher is each attestation bundle's publisher: its `kind`, then `repository` and `workflow` (GitHub), `repository` and `workflow_filepath` (GitLab) or `email` (Google), and `environment` when set ([index hosted attestations](https://packaging.python.org/en/latest/specifications/index-hosted-attestations/)). A version is `yes` when every file has provenance and `partial` when some do.
- **A 404 is "no provenance" only from npm and PyPI.** PyPI documents it ("the file has no provenance"); npm does not document the endpoint, but answers 404 for every version published without provenance, and also for one that has since been unpublished. Many mirrors do not serve these endpoints and answer 404 to everything, which would hide every downgrade, so a 404 from a registry given with `--npm-registry` or `--pypi-url` makes the package `not checked`, with the reason, in the text and in `--json`.
- Up to 8 lookups run at once. Any other HTTP status, a timeout, a dropped connection or an answer of an unexpected shape is an error for that package.

`trustgate` only asks whether provenance exists. It does not verify the signatures; `npm audit signatures` does that for installed npm packages, and PyPI verifies attestations when they are uploaded.

## What is checked

- **Registry packages only.** npm entries whose `resolved` URL is the registry's tarball for that same name and version (scheme and host compared as URLs), or that have no `resolved` field, which means the configured registry. `uv.lock` packages whose index is PyPI and whose files are all on `files.pythonhosted.org` (for `--pypi-url`, on that server's host). `poetry.lock` packages with no `source`, which come from PyPI, or with a `legacy` source at `--pypi-url`. Aliases (`"x": "npm:real@1.0.0"`) are checked under the real package name, and nested copies in `node_modules` count as versions of the same package.
- **Not checked, and listed when new or changed:** git dependencies, tarballs or wheels from a URL, and packages from another registry or index (use `--npm-registry` or `--pypi-url` if that registry serves the same API). Also lockfile entries that do not add up, since then the registry's answer would be about a different package than the one installed: an npm `resolved` URL that is not the registry's tarball of the entry's name and version, an entry whose `name` differs from its `node_modules` folder without an `npm:` alias for it, and `uv.lock` files on another host than the index's.
- **Same version, different file.** Registries never change a published file, so when a version stays the same but its file's digest changes (npm's `integrity`, or the `hash` of a `uv.lock` or `poetry.lock` file with the same name), the new file is not the registry's. It is listed as not checked with the reason `same version, different file`. Digests are compared only for an algorithm both lockfiles have. A file added to a version is not a changed file: it is looked up, as above.
- **Ignored:** your own code: workspace folders and links, `file:` tarballs, dependencies bundled inside another package's tarball, `uv.lock` editable, virtual, path and directory sources, and `poetry.lock` file and directory sources. A `resolved` value without a scheme is not local code to npm (it reads `owner/repo` as a GitHub repository) and is not checked.
- **Lockfiles.** `package-lock.json` and `npm-shrinkwrap.json` with `lockfileVersion` 2 or 3 (npm 7 and later), `uv.lock` version 1, and `poetry.lock` lock-version 2 (Poetry 1.5 and later). The kind is read from the content, so the files can have any name.

## Safety

- **Only the registries.** Requests go to `https://registry.npmjs.org/` and `https://pypi.org/`, or to the `https://` URLs you pass with `--npm-registry` and `--pypi-url`. Nothing in a lockfile can change the host: its URLs and indexes are only compared, never contacted. Redirects are errors, not followed. The standard `HTTPS_PROXY` variables are honoured.
- **Names are checked before they go into a URL.** npm names (with an optional `@scope/`), versions and PyPI file names must be plain names: no `/` (other than the scope's), `%`, spaces or leading `.`, so `..` and encoded paths are refused. PyPI project names are normalised as in PEP 503. A refused name is an error for that package and is never requested.
- **Bounded answers.** A request is given up once it takes longer than the timeout, even if data keeps trickling in. An answer must be at most 1 MiB and complete: a body shorter than its `Content-Length` is an error.
- **No credentials.** `trustgate` reads no `.npmrc`, `pip.conf` or `uv.toml`, sends no tokens, and refuses registry URLs that contain credentials, a query string or a fragment. A registry that requires a login answers 401 or 403, which is reported as an error. Lockfile URLs are never printed, since they can carry tokens; only their host is.
- **git.** `--git` runs `git rev-parse`, `git ls-tree` and `git show --no-textconv` from an absolute `PATH` entry only, with an argument list instead of a shell, literal paths, no stdin and a timeout. A revision that starts with `-` is refused. A partial clone is not allowed to fetch missing objects (`GIT_NO_LAZY_FETCH`, git 2.45 and later), and any git failure is an error, never "the lockfile was not there".
- **Read-only.** Nothing is written. Control characters from lockfiles and registry answers are replaced before printing.

## Development

```sh
uv sync
uv run ruff check . && uv run ruff format --check . && uv run ty check
uv run pytest
```

Tests make no network requests. The registry is a stand-in that answers with fixtures in the shape of real npm and PyPI answers, with made-up package names and shortened signatures. See [CONTRIBUTING.md](CONTRIBUTING.md) and [CHANGELOG.md](CHANGELOG.md).

## License

[MIT](LICENSE)
