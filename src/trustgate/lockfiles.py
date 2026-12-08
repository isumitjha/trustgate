"""Read the registry packages in package-lock.json (lockfileVersion 2 and 3), uv.lock and
poetry.lock (lock-version 2)."""

import json
import tomllib
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

# file name -> {hash algorithm: digest}
Files = dict[str, dict[str, str]]
DIFFERENT_FILE = "same version, different file"
GIT = ("git+", "git:", "github:", "gitlab:", "bitbucket:")


class LockfileError(Exception):
    pass


@dataclass(frozen=True)
class Lock:
    ecosystem: str  # "npm" or "pypi"
    # name -> version -> its files: the npm tarball, or the sdist and wheels in uv.lock
    versions: dict[str, dict[str, Files]] = field(default_factory=dict)
    # Packages that cannot be checked: (name, reason, source). The source is only compared
    # between lockfiles, never printed, since such URLs can carry credentials.
    unchecked: frozenset[tuple[str, str, str]] = frozenset()


def parse(text: str, npm_registry: str, pypi_index: str) -> Lock:
    """Either kind of lockfile, told apart by its content."""
    if text.lstrip().startswith("{"):  # TOML can start with "[[package]]"
        try:
            return npm(json.loads(text), npm_registry)
        except (ValueError, RecursionError) as exc:
            raise LockfileError("not valid JSON, or nested too deeply") from exc
    try:
        data = tomllib.loads(text)
    except (ValueError, RecursionError) as exc:  # TOMLDecodeError is a ValueError
        raise LockfileError("not a package-lock.json, uv.lock or poetry.lock") from exc
    metadata = data.get("metadata")
    if isinstance(metadata, dict) and "lock-version" in metadata:
        return poetry(data, pypi_index)
    return uv(data, pypi_index)


def split(url: object) -> tuple[str, str, int | None, str]:
    """Scheme and host (both in lower case), port and path; empty when `url` is not a URL."""
    try:
        parts = urlsplit(url) if isinstance(url, str) else None
        if parts:
            return parts.scheme, parts.hostname or "", parts.port, parts.path
    except ValueError:
        pass
    return "", "", None, ""


def host(url: object) -> str:
    return split(url)[1]


def digests(value: object, separator: str) -> dict[str, str]:
    """{algorithm: digest} from npm's `sha512-... sha1-...` or uv's `sha256:...`."""
    if not isinstance(value, str):
        return {}
    pairs = (token.partition(separator) for token in value.split())
    return {algorithm.lower(): digest for algorithm, found, digest in pairs if found}


def aliases(packages: dict) -> set[tuple[str, str]]:
    """(folder, real name) for every `"folder": "npm:real@range"` dependency in the lockfile."""
    found = set()
    for entry in packages.values():
        for kind in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
            specs = entry.get(kind) if isinstance(entry, dict) else None
            for folder, spec in specs.items() if isinstance(specs, dict) else ():
                if isinstance(spec, str) and spec.startswith("npm:"):
                    real = spec.removeprefix("npm:")
                    at = real.find("@", 1)
                    found.add((folder, real[:at] if at > 0 else real))
    return found


def tarball(resolved: str, registry: str) -> tuple[str, str] | None:
    """(package, file) from `REGISTRY/NAME/-/FILE`, or None if `resolved` is not on the
    registry. Scheme and host are compared as URLs, so case does not matter."""
    scheme, where, port, path = split(resolved)
    base = split(registry)
    if (scheme, where, port) != base[:3] or not path.startswith(base[3]):
        return None
    package, found, file = path[len(base[3]) :].partition("/-/")
    return (unquote(package), file) if found else ("", "")


def npm(data: object, registry: str) -> Lock:
    if not isinstance(data, dict) or "lockfileVersion" not in data:
        raise LockfileError("not a package-lock.json")
    if data["lockfileVersion"] not in (2, 3):
        raise LockfileError("only lockfileVersion 2 and 3 are supported (npm 7 and later)")
    packages = data.get("packages")
    if not isinstance(packages, dict):
        raise LockfileError("package-lock.json has no packages section")
    declared = aliases(packages)
    versions: dict[str, dict[str, Files]] = {}
    unchecked = set()
    for path, entry in packages.items():
        at = path.rfind("node_modules/")
        if at < 0 or (at and path[at - 1] != "/"):
            continue  # the project itself or a workspace folder
        if not isinstance(entry, dict):
            raise LockfileError(f"package-lock.json: {path} is not an object")
        resolved = entry.get("resolved")
        nested = path.count("node_modules/") > 1
        if entry.get("link") or (entry.get("inBundle") and nested and resolved is None):
            continue  # a local folder, or shipped inside its parent package's tarball
        folder = path[at + len("node_modules/") :]
        # An alias (`"folder": "npm:real@1.0.0"`) is installed in its folder but records the real
        # name; any other name that differs from its folder is not what gets installed.
        name = entry.get("name", folder)
        version = entry.get("version")
        if not (isinstance(name, str) and isinstance(version, str)):
            raise LockfileError(f"package-lock.json: {path} has no name or version")
        if resolved is not None and not isinstance(resolved, str):
            raise LockfileError(f"package-lock.json: {path} has an invalid resolved field")
        source = f"{resolved} {version} {folder}"
        file = f"{name.rpartition('/')[2]}-{version}.tgz"
        found = tarball(resolved, registry) if resolved is not None else (name, file)
        if resolved is not None and resolved.lower().startswith(GIT):
            unchecked.add((name, "git source", source))
        elif resolved is not None and split(resolved)[0] == "file":
            continue  # a local tarball
        elif name != folder and (folder, name) not in declared:
            unchecked.add((name, f"installed as {folder} without an npm: alias", source))
        elif found is None and host(resolved) not in ("", host(registry)):
            unchecked.add((name, f"from {host(resolved)}", source))
        elif found is None:
            unchecked.add((name, "resolved URL is not on the registry", source))
        elif found != (name, file):
            unchecked.add((name, "resolved URL does not match its name and version", source))
        else:
            hashes = digests(entry.get("integrity"), "-")
            before = versions.setdefault(name, {}).setdefault(version, {file: hashes})
            if differ(before[file], hashes):
                unchecked.add((name, f"{version}: {DIFFERENT_FILE}", source))
    return Lock("npm", versions, frozenset(unchecked))


def uv(data: dict, index: str) -> Lock:
    packages = data.get("package", [])
    if data.get("version") != 1 or not isinstance(packages, list):
        raise LockfileError("not a uv.lock (version 1)")
    # PyPI serves its files from another host; a mirror is expected to serve its own.
    file_host = "files.pythonhosted.org" if host(index) == "pypi.org" else host(index)
    versions: dict[str, dict[str, Files]] = {}
    unchecked = set()
    for entry in packages:
        name = entry.get("name") if isinstance(entry, dict) else None
        source = entry.get("source") if isinstance(entry, dict) else None
        if not isinstance(name, str) or not isinstance(source, dict):
            raise LockfileError("uv.lock: a package has no name or source")
        version = entry.get("version")
        if "registry" in source:
            if not isinstance(version, str):
                raise LockfileError(f"uv.lock: {name} has no version")
            registry = source["registry"]
            if not (isinstance(registry, str) and registry.rstrip("/") == index.rstrip("/")):
                reason = f"from {host(registry) or 'another index'}"
                unchecked.add((name, reason, f"{registry} {version}"))
                continue
            listed = files(name, entry)
            away = {split(url)[:2] for _, url, _ in listed} - {("https", file_host)}
            if away:
                where = sorted(h if s == "https" else f"{s}://{h}" for s, h in away)
                reason = f"files from {', '.join(where)}"
                unchecked.add((name, reason, " ".join(sorted(url for _, url, _ in listed))))
            else:
                versions.setdefault(name, {})[version] = {
                    file: hashes for file, _, hashes in listed
                }
        elif "git" in source:
            unchecked.add((name, "git source", f"{source['git']} {version}"))
        elif "url" in source:
            reason = f"from {host(source['url']) or 'a URL'}"
            unchecked.add((name, reason, f"{source['url']} {version}"))
        # editable, virtual, path and directory sources are local code
    return Lock("pypi", versions, frozenset(unchecked))


def poetry(data: dict, index: str) -> Lock:
    if not str(data["metadata"]["lock-version"]).startswith("2."):
        raise LockfileError("only poetry.lock version 2 is supported (Poetry 1.5 and later)")
    packages = data.get("package", [])
    if not isinstance(packages, list):
        raise LockfileError("poetry.lock has an invalid package list")
    versions: dict[str, dict[str, Files]] = {}
    unchecked = set()
    for entry in packages:
        name = entry.get("name") if isinstance(entry, dict) else None
        version = entry.get("version") if isinstance(entry, dict) else None
        if not (isinstance(name, str) and isinstance(version, str)):
            raise LockfileError("poetry.lock: a package has no name or version")
        # PyPI packages have no source; other indexes are "legacy" sources.
        source = entry.get("source", {"type": "legacy", "url": "https://pypi.org/simple"})
        if not isinstance(source, dict):
            raise LockfileError(f"poetry.lock: {name} has an invalid source")
        kind, url = source.get("type"), source.get("url")
        if kind == "legacy" and isinstance(url, str) and url.rstrip("/") == index.rstrip("/"):
            listed = entry.get("files", [])
            if not isinstance(listed, list) or not all(
                isinstance(f, dict) and isinstance(f.get("file"), str) for f in listed
            ):
                raise LockfileError(f"poetry.lock: {name} has an invalid files list")
            versions.setdefault(name, {})[version] = {
                f["file"]: digests(f.get("hash"), ":") for f in listed
            }
        elif kind == "git":
            detail = f"{url} {source.get('resolved_reference')} {version}"
            unchecked.add((name, "git source", detail))
        elif kind not in ("file", "directory"):  # those are local code
            unchecked.add((name, f"from {host(url) or 'another source'}", f"{url} {version}"))
    return Lock("pypi", versions, frozenset(unchecked))


def files(name: str, entry: dict) -> list[tuple[str, str, dict[str, str]]]:
    """(file name, URL, hashes) for each of a registry package's sdist and wheels."""
    sdist, wheels = entry.get("sdist"), entry.get("wheels", [])
    if not isinstance(wheels, list):
        raise LockfileError(f"uv.lock: {name} has an invalid wheels list")
    found = []
    for item in [sdist, *wheels] if sdist is not None else wheels:
        url = item.get("url") if isinstance(item, dict) else None
        if not isinstance(url, str):
            raise LockfileError(f"uv.lock: {name} has a file without a URL")
        try:
            path = urlsplit(url).path
        except ValueError as exc:
            raise LockfileError(f"uv.lock: {name} has a file with an invalid URL") from exc
        found.append((unquote(path.rpartition("/")[2]), url, digests(item.get("hash"), ":")))
    return found


def differ(before: dict[str, str], after: dict[str, str]) -> bool:
    """Whether two files' digests differ for an algorithm both have."""
    return any(before[algorithm] != after[algorithm] for algorithm in before.keys() & after.keys())


def changed(old: Lock, new: Lock) -> list[tuple[str, tuple[str, ...], str]]:
    """(name, versions locked before, version locked now) for each registry package that is now
    locked at a version it was not locked at before. Newly added packages are not included."""
    return [
        (name, tuple(sorted(old.versions[name])), version)
        for name in sorted(new.versions)
        if name in old.versions
        for version in sorted(new.versions[name].keys() - old.versions[name].keys())
    ]


def added(old: Lock, new: Lock) -> list[tuple[str, str, tuple[str, ...]]]:
    """(name, version, new files) for versions locked in both that now list files they did not
    list before. PyPI accepts new files for a release that is already published."""
    found = []
    for name in sorted(new.versions):
        for version, files in sorted(new.versions[name].items()):
            before = old.versions.get(name, {}).get(version)
            if before is not None and (extra := files.keys() - before.keys()):
                found.append((name, version, tuple(sorted(extra))))
    return found


def unchecked(old: Lock, new: Lock) -> list[tuple[str, str]]:
    """(name, reason) for packages that are new or changed and cannot be checked: from git, a URL
    or another registry, inconsistent entries, and a file that differs from the one locked before
    for the same version. Registries never change a published file, so that one is not theirs."""
    found = {(name, reason) for name, reason, _ in new.unchecked - old.unchecked}
    for name, versions in new.versions.items():
        for version, now in versions.items():
            before = old.versions.get(name, {}).get(version, {})
            if any(differ(before[file], now[file]) for file in before.keys() & now.keys()):
                found.add((name, f"{version}: {DIFFERENT_FILE}"))
    return sorted(found)
