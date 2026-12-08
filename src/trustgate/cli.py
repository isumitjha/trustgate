"""Compare two lockfiles and warn about packages whose new version has less build provenance."""

import argparse
import io
import json
import math
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

from trustgate import lockfiles, registry
from trustgate.lockfiles import Lock, LockfileError
from trustgate.registry import Fetch, NotChecked, Provenance, RegistryError

# npm uses npm-shrinkwrap.json instead of package-lock.json when both exist; check both.
LOCKFILES = ("npm-shrinkwrap.json", "package-lock.json", "uv.lock", "poetry.lock")
GIT_TIMEOUT = 60
WORKERS = 8


class GitError(Exception):
    pass


@dataclass(frozen=True)
class Finding:
    """A registry package now locked at a version it was not locked at before."""

    name: str
    before: dict[str, Provenance | RegistryError]  # every version locked before
    version: str
    after: Provenance | RegistryError
    added: tuple[str, ...] = ()  # files added to a version already locked: `after` is theirs
    allowed: bool = False  # listed with --allow: a downgrade is expected

    def failure(self, unanswered: bool) -> str | None:
        for version, result in [*self.before.items(), (self.version, self.after)]:
            if isinstance(result, RegistryError) and isinstance(result, NotChecked) == unanswered:
                return f"could not check {version}: {result}"
        return None

    @property
    def error(self) -> str | None:
        return self.failure(unanswered=False)

    @property
    def problem(self) -> str | None:
        """Why the package was not compared: an error, or a mirror that answered 404."""
        return self.error or self.failure(unanswered=True)

    @property
    def best(self) -> Provenance:
        """The most provenance any earlier version had."""
        known = [p for p in self.before.values() if isinstance(p, Provenance)]
        return max(known, key=lambda p: p.rank)

    @property
    def publishers(self) -> tuple[frozenset[str], frozenset[str]]:
        """Who built the earlier versions and the new one, when known."""
        before = [p.publishers for p in self.before.values() if isinstance(p, Provenance)]
        after = self.after.publishers if isinstance(self.after, Provenance) else frozenset()
        return frozenset().union(*before), after

    @property
    def publisher_changed(self) -> bool:
        """Whether a repository or workflow that built none of the earlier versions built this
        one. Counted on its own, since a downgrade can come with it."""
        before, after = self.publishers
        return not self.problem and bool(before and after - before)

    @property
    def change(self) -> str:
        files = f", {count(len(self.added), 'new file')}" if self.added else ""
        return f"{', '.join(self.before)} -> {self.version}{files}"

    @property
    def status(self) -> str:
        if self.error:
            return "error"
        if self.problem or not isinstance(self.after, Provenance):
            return "not checked"
        if self.after.rank < self.best.rank and not self.allowed:
            return "downgrade"
        if self.publisher_changed:  # before "allowed": the list covers downgrades only
            return "publisher"
        if self.after.rank < self.best.rank:
            return "allowed"
        return "gained" if self.after.rank > self.best.rank else "same"


@dataclass(frozen=True)
class Pair:
    label: str
    old: Lock
    new: Lock
    note: str | None = None


def printable(text: str) -> str:
    """Drop control characters, so a lockfile or registry cannot write escape codes."""
    return "".join(char if char.isprintable() else "?" for char in text)


def registry_url(value: str) -> str:
    """A registry URL given on the command line: https, with a host and nothing secret."""
    try:
        parts = urlsplit(value)
        hostname, _ = parts.hostname, parts.port
    except ValueError as exc:
        raise argparse.ArgumentTypeError("not a valid URL") from exc
    if not value.isprintable() or " " in value:
        raise argparse.ArgumentTypeError("must not contain spaces or control characters")
    if parts.scheme != "https" or not hostname:
        raise argparse.ArgumentTypeError("must be an https:// URL with a host")
    if "@" in parts.netloc:
        raise argparse.ArgumentTypeError("must not contain credentials")
    if "?" in value or "#" in value:
        raise argparse.ArgumentTypeError("must not have a query string or fragment")
    return value if value.endswith("/") else value + "/"


def git_ref(value: str) -> str:
    if not value or value.startswith("-") or not value.isprintable():
        raise argparse.ArgumentTypeError("not a git revision")
    return value


def positive_seconds(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError:
        seconds = math.nan
    if not (math.isfinite(seconds) and seconds > 0):
        raise argparse.ArgumentTypeError("must be a positive number of seconds")
    return seconds


def git(*args: str, cwd: Path) -> subprocess.CompletedProcess[bytes]:
    """Run git from an absolute PATH entry, never `.` or another relative one."""
    entries = os.environ.get("PATH", "").split(os.pathsep)
    executable = shutil.which("git", path=os.pathsep.join(filter(os.path.isabs, entries)))
    if not executable:
        raise GitError("git was not found on PATH")
    # A partial clone would fetch missing objects from its remote; fail instead, read-only.
    env = os.environ | {"GIT_NO_LAZY_FETCH": "1"}
    try:
        return subprocess.run(
            [executable, "--no-pager", "--literal-pathspecs", *args],
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=GIT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitError(f"could not run git: {exc}") from exc


def at_revision(ref: str, path: Path) -> str | None:
    """The file's content at a git revision, or None if it did not exist there."""
    cwd = path.parent
    found = git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", cwd=cwd)
    if found.returncode:
        raise GitError(f"{ref} is not a commit in the git repository at {cwd}")
    commit = found.stdout.decode().strip()
    listed = git("ls-tree", "-z", "--name-only", commit, "--", path.name, cwd=cwd)
    if listed.returncode:
        raise GitError(f"git ls-tree failed for {path} at {ref}")
    if not listed.stdout:
        return None
    shown = git("show", "--no-textconv", f"{commit}:./{path.name}", cwd=cwd)
    if shown.returncode:
        message = shown.stderr.decode(errors="replace").strip().splitlines()
        raise GitError(f"git show failed for {path} at {ref}: {message[0] if message else ''}")
    try:
        return shown.stdout.decode()
    except UnicodeDecodeError as exc:
        raise LockfileError(f"{path} at {ref} is not UTF-8") from exc


def read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise LockfileError(f"{path} is not UTF-8") from exc


def parse(text: str, label: str, args: argparse.Namespace) -> Lock:
    try:
        return lockfiles.parse(text, args.npm_registry, f"{args.pypi_url}simple")
    except LockfileError as exc:
        raise LockfileError(f"{label}: {exc}") from exc


def load(args: argparse.Namespace) -> list[Pair]:
    """The lockfiles to compare, all read and parsed before any request is made."""
    if args.git is None:
        old_path, new_path = map(Path, args.lockfiles)
        old = parse(read(old_path), str(old_path), args)
        new = parse(read(new_path), str(new_path), args)
        if old.ecosystem != new.ecosystem:
            raise LockfileError(f"{old_path} and {new_path} are different kinds of lockfile")
        return [Pair(str(new_path), old, new)]
    paths = [Path(p) for p in args.lockfiles] or [Path(p) for p in LOCKFILES if Path(p).is_file()]
    if not paths:
        raise LockfileError("no npm, uv or Poetry lockfile here; name the lockfile to check")
    pairs = []
    for path in paths:
        new = parse(read(path), str(path), args)
        text = at_revision(args.git, path)
        if text is None:
            note = f"{path} is not in {args.git}, so there is nothing to compare"
            pairs.append(Pair(str(path), Lock(new.ecosystem), new, note))
            continue
        old = parse(text, f"{path} at {args.git}", args)
        if old.ecosystem != new.ecosystem:
            raise LockfileError(f"{path} is a different kind of lockfile in {args.git}")
        pairs.append(Pair(str(path), old, new))
    return pairs


def read_allowed(args: argparse.Namespace) -> frozenset[str]:
    """The package names listed in the --allow file. With --git it is read at REF, so a change
    cannot allow its own downgrade."""
    if args.allow is None:
        return frozenset()
    path = Path(args.allow)
    text = read(path) if args.git is None else at_revision(args.git, path)
    if text is None:
        print(f"trustgate: {path} is not in {args.git}, so nothing is allowed", file=sys.stderr)
        return frozenset()
    names = set()
    for number, line in enumerate(text.splitlines(), 1):
        name = line.partition("#")[0].strip()
        if not name:
            continue
        if not (registry.NPM_NAME.fullmatch(name) or registry.PYTHON_NAME.fullmatch(name)):
            raise LockfileError(f"{path}:{number}: not a package name")
        names.add(name)
    return frozenset(names)


def is_allowed(name: str, ecosystem: str, allowed: frozenset[str]) -> bool:
    if ecosystem == "pypi":
        return registry.normalize(name) in map(registry.normalize, allowed)
    return name in allowed


# (name, {earlier version: its files}, version, its files, files added to it)
Comparison = tuple[str, dict[str, tuple[str, ...]], str, tuple[str, ...], tuple[str, ...]]


def comparisons(pair: Pair) -> list[Comparison]:
    """Each version new to the lockfile against every version locked before, and each version
    that lists files it did not list before: its new files against its earlier ones."""
    old, new = pair.old.versions, pair.new.versions
    found: list[Comparison] = [
        (name, {v: tuple(old[name][v]) for v in before}, version, tuple(new[name][version]), ())
        for name, before, version in lockfiles.changed(pair.old, pair.new)
    ]
    found += [
        (name, {version: tuple(old[name][version])}, version, files, files)
        for name, version, files in lockfiles.added(pair.old, pair.new)
    ]
    return found


def check(
    pairs: list[Pair], fetch: Fetch, args: argparse.Namespace, allowed: frozenset[str]
) -> list[list[Finding]]:
    """Look up every version involved, a few at a time, and pair the results up. A lookup is
    keyed by its files too: two lockfiles can lock the same version with different files."""
    found = [comparisons(pair) for pair in pairs]
    jobs = sorted(
        {
            (pair.new.ecosystem, name, version, files)
            for pair, rows in zip(pairs, found, strict=True)
            for name, before, now, files_now, _ in rows
            for version, files in [*before.items(), (now, files_now)]
        }
    )

    def look(job: tuple[str, str, str, tuple[str, ...]]) -> Provenance | RegistryError:
        ecosystem, name, version, files = job
        try:
            if ecosystem == "npm":
                return registry.npm_provenance(fetch, args.npm_registry, name, version)
            return registry.pypi_provenance(fetch, args.pypi_url, name, version, files)
        except RegistryError as exc:
            return exc

    with ThreadPoolExecutor(WORKERS) as pool:
        results = dict(zip(jobs, pool.map(look, jobs), strict=True))
    return [
        [
            Finding(
                name,
                {v: results[pair.new.ecosystem, name, v, files] for v, files in before.items()},
                version,
                results[pair.new.ecosystem, name, version, files_now],
                added,
                allowed=is_allowed(name, pair.new.ecosystem, allowed),
            )
            for name, before, version, files_now, added in rows
        ]
        for pair, rows in zip(pairs, found, strict=True)
    ]


def count(number: int, thing: str) -> str:
    return f"{number} {thing}{'' if number == 1 else 's'}"


def text_report(pairs: list[Pair], results: list[list[Finding]]) -> list[str]:
    lines = []
    for pair, findings in zip(pairs, results, strict=True):
        unchecked = lockfiles.unchecked(pair.old, pair.new)
        lines.append(f"{printable(pair.label)}: {count(len(findings), 'changed package')}")
        if pair.note:
            lines.append(f"  {printable(pair.note)}")
        rows: list[tuple[str, str, str, Finding | None]] = [
            (f.status, f.name, f.change, f) for f in findings
        ]
        rows += [("not checked", name, f"({reason})", None) for name, reason in unchecked]
        width = max((len(printable(name)) for _, name, _, _ in rows), default=0)
        for status, name, change, finding in rows:
            line = f"  {status:<11}  {printable(name):<{width}}  {printable(change)}"
            if finding and finding.problem:
                line += f"  {printable(finding.problem)}"
            elif finding and isinstance(finding.after, Provenance):
                line += f"  provenance {finding.best.label} -> {finding.after.label}"
            lines.append(line)
            if finding and finding.publisher_changed:
                before, after = finding.publishers
                indent = " " * 15
                lines.append(f"{indent}was {printable(', '.join(sorted(before)))}")
                lines.append(f"{indent}now {printable(', '.join(sorted(after)))}")
    return lines


def summary(report: dict, total: int) -> str:
    found = f"{count(report['downgrades'], 'provenance downgrade')}, "
    found += count(report["publisher_changes"], "publisher change")
    if report["allowed_downgrades"]:
        found += f", {count(report['allowed_downgrades'], 'allowed downgrade')}"
    line = f"Checked {report['checked']} of {count(total, 'changed package')}: {found}."
    if not total:
        line = "No registry package changed version."
    if unchecked := report["not_checked"] - report["new_lockfiles"]:
        line += f" {count(unchecked, 'package')} not checked."
    if report["new_lockfiles"]:
        line += f" {count(report['new_lockfiles'], 'lockfile')} with nothing to compare."
    return line


def code(text: str) -> str:
    """Lockfile or registry text as a Markdown code span, so it cannot add links, HTML or
    table cells."""
    return "`" + printable(text).replace("`", "'").replace("|", "\\|") + "`"


def markdown_report(pairs: list[Pair], results: list[list[Finding]], report: dict) -> list[str]:
    """The result as Markdown, for CI job summaries such as GitHub Actions' step summary."""
    lines = ["## trustgate", "", summary(report, sum(map(len, results)))]
    for pair, findings in zip(pairs, results, strict=True):
        unchecked = lockfiles.unchecked(pair.old, pair.new)
        lines += ["", f"### {code(pair.label)}", ""]
        if pair.note:
            lines += [code(pair.note), ""]
        if not findings and not unchecked:
            lines.append("No changed packages.")
            continue
        lines += ["| Status | Package | Version | Provenance |", "| --- | --- | --- | --- |"]
        for f in findings:
            change = f"{', '.join(map(code, f.before))} → {code(f.version)}"
            if f.added:
                change += f", {count(len(f.added), 'new file')}"
            if f.problem or not isinstance(f.after, Provenance):
                provenance = code(f.problem or "")
            else:
                provenance = f"{f.best.label} → {f.after.label}"
            if f.publisher_changed:
                before, after = (", ".join(map(code, sorted(p))) for p in f.publishers)
                provenance += f"<br>was {before}<br>now {after}"
            lines.append(f"| {f.status} | {code(f.name)} | {change} | {provenance} |")
        lines += [f"| not checked | {code(name)} | | {code(why)} |" for name, why in unchecked]
    return lines


def version_record(version: str, result: Provenance | RegistryError) -> dict:
    if isinstance(result, NotChecked):
        return {"version": version, "provenance": None, "not_checked": str(result)}
    if isinstance(result, RegistryError):
        return {"version": version, "provenance": None, "error": str(result)}
    return {
        "version": version,
        "provenance": result.level,
        "files": result.files,
        "files_with_provenance": result.attested,
        "publishers": sorted(result.publishers),
    }


def json_report(pairs: list[Pair], results: list[list[Finding]]) -> dict:
    statuses = [f.status for findings in results for f in findings]
    return {
        "lockfiles": [
            {
                "path": pair.label,
                "ecosystem": pair.new.ecosystem,
                "note": pair.note,
                "packages": [
                    {
                        "name": f.name,
                        "status": f.status,
                        "before": [version_record(v, r) for v, r in f.before.items()],
                        "after": version_record(f.version, f.after),
                        "new_files": list(f.added),
                    }
                    for f in findings
                ],
                "not_checked": [
                    {"name": name, "reason": reason}
                    for name, reason in lockfiles.unchecked(pair.old, pair.new)
                ],
            }
            for pair, findings in zip(pairs, results, strict=True)
        ],
        "downgrades": statuses.count("downgrade"),
        "allowed_downgrades": statuses.count("allowed"),
        "publisher_changes": sum(f.publisher_changed for fs in results for f in fs),
        "checked": len(statuses) - statuses.count("error") - statuses.count("not checked"),
        # A lockfile that is new since --git REF has nothing to compare: it counts as not checked.
        "not_checked": statuses.count("not checked")
        + sum(len(lockfiles.unchecked(p.old, p.new)) + bool(p.note) for p in pairs),
        "new_lockfiles": sum(bool(pair.note) for pair in pairs),
        "errors": statuses.count("error"),
    }


def main(argv: list[str] | None = None, fetch: Fetch | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="trustgate",
        description="Warn when a lockfile change moves a package from a release with build "
        "provenance to one without.",
    )
    parser.add_argument("--version", action="version", version=registry.VERSION)
    commands = parser.add_subparsers(dest="command", required=True)
    diff = commands.add_parser(
        "diff",
        help="compare two lockfiles, or a lockfile with its version at a git revision",
        description="Compare OLD and NEW lockfiles, or with --git each LOCKFILE with its "
        "content at REF (default: npm-shrinkwrap.json, package-lock.json, uv.lock and "
        "poetry.lock in this folder, whichever exist).",
        epilog="Exit status: 0 when the check ran, even if it found something; 1 when it found "
        "what --fail-on names; 2 on errors, including any version that could not be checked.",
    )
    diff.add_argument("lockfiles", nargs="*", metavar="LOCKFILE")
    diff.add_argument("--git", type=git_ref, metavar="REF", help="compare with the lockfile at REF")
    output = diff.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="print the result as JSON")
    output.add_argument(
        "--markdown",
        action="store_true",
        help="print the result as Markdown, for a CI job summary",
    )
    diff.add_argument(
        "--fail-on",
        action="append",
        choices=("downgrade", "publisher", "unchecked"),
        default=[],
        help="exit 1 when a provenance downgrade, a publisher change or a package that could "
        "not be checked is found; repeatable",
    )
    diff.add_argument(
        "--allow",
        metavar="FILE",
        help="a file of package names whose provenance downgrades are expected, one per line; "
        "with --git it is read at REF",
    )
    diff.add_argument(
        "--npm-registry",
        type=registry_url,
        default=registry.NPM,
        metavar="URL",
        help=f"npm registry to ask (default: {registry.NPM})",
    )
    diff.add_argument(
        "--pypi-url",
        type=registry_url,
        default=registry.PYPI,
        metavar="URL",
        help=f"PyPI-compatible index to ask (default: {registry.PYPI})",
    )
    diff.add_argument(
        "--timeout",
        type=positive_seconds,
        default=registry.TIMEOUT,
        metavar="SECONDS",
        help=f"how long to wait for each registry answer (default: {registry.TIMEOUT:g})",
    )
    # Names from lockfiles and registries can hold characters a terminal's encoding lacks.
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="replace")
    args = parser.parse_args(argv)
    if args.git is None and len(args.lockfiles) != 2:
        diff.error("give OLD and NEW lockfiles, or --git REF")
    try:
        pairs, allowed = load(args), read_allowed(args)
    except (OSError, LockfileError, GitError) as exc:
        print(f"trustgate: {printable(str(exc))}", file=sys.stderr)
        return 2
    fetch = fetch or partial(registry.http_fetch, timeout=args.timeout)
    results = check(pairs, fetch, args, allowed)
    report = json_report(pairs, results)
    total = sum(map(len, results))
    if args.json:
        print(json.dumps(report, indent=2))
    elif args.markdown:
        print("\n".join(markdown_report(pairs, results, report)))
    else:
        print("\n".join(text_report(pairs, results)))
        print(summary(report, total))
        if report["downgrades"] or report["publisher_changes"]:
            print(
                "Missing or changed provenance is a reason to look closer, not proof of an attack."
            )
    sys.stdout.flush()
    if report["errors"]:
        print(
            f"trustgate: {count(report['errors'], 'package')} could not be checked",
            file=sys.stderr,
        )
        return 2
    fail = {
        "downgrade": report["downgrades"],
        "publisher": report["publisher_changes"],
        "unchecked": report["not_checked"],
    }
    return 1 if any(fail[kind] for kind in args.fail_on) else 0


if __name__ == "__main__":
    raise SystemExit(main())
