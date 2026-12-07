"""Ask npm and PyPI whether a package version was published with build provenance."""

import json
import re
import time
from base64 import b64decode
from collections.abc import Callable
from dataclasses import dataclass
from http.client import HTTPException
from importlib.metadata import version as installed_version
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

VERSION = installed_version("isumitjha-trustgate")
NPM = "https://registry.npmjs.org/"
PYPI = "https://pypi.org/"
NPM_ACCEPT = "application/json"
PYPI_ACCEPT = "application/vnd.pypi.integrity.v1+json"
SLSA = "https://slsa.dev/provenance/"
# An npm answer with both bundles is about 15 KB, a PyPI one about 10 KB per file.
MAX_BYTES = 1024 * 1024
TIMEOUT = 15.0

# What may go into a request path. None of them allows "/", "%" or a leading ".", so a name from
# a lockfile cannot point the request at another path, and "." and ".." never match.
NPM_NAME = re.compile(r"(?:@[\w~!*'()-][\w.~!*'()-]*/)?[\w~!*'()-][\w.~!*'()-]*", re.ASCII)
SEMVER = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?", re.ASCII)
PYTHON_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?", re.ASCII)
PEP440 = re.compile(r"[0-9A-Za-z][0-9A-Za-z.!+_-]*", re.ASCII)
DIST_FILE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._+!-]*", re.ASCII)

# fetch(url, accept) -> (HTTP status, body)
Fetch = Callable[[str, str], tuple[int, bytes]]


class RegistryError(Exception):
    pass


class NotChecked(RegistryError):
    """A 404 from a registry other than npm's or PyPI's: many mirrors do not serve provenance
    at all, so it cannot be read as "no provenance"."""


@dataclass(frozen=True)
class Provenance:
    """Of one locked version: how many of its files have provenance, and who built them."""

    files: int
    attested: int
    publishers: frozenset[str] = frozenset()

    @property
    def rank(self) -> int:
        return 0 if not self.attested else 2 if self.attested == self.files else 1

    @property
    def level(self) -> str:
        return ("no", "partial", "yes")[self.rank]

    @property
    def label(self) -> str:
        return f"partial ({self.attested}/{self.files} files)" if self.rank == 1 else self.level


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # a redirect is reported as an error, never followed to another host


OPENER = build_opener(NoRedirects)


def http_fetch(
    url: str, accept: str, timeout: float = TIMEOUT, opener: Callable = OPENER.open
) -> tuple[int, bytes]:
    """GET `url` and return its status and at most MAX_BYTES of body. No credentials are sent.
    `timeout` limits each network wait and also the whole request, so a server that sends its
    answer a byte at a time cannot hold it open."""
    request = Request(url, headers={"Accept": accept, "User-Agent": f"trustgate/{VERSION}"})
    deadline = time.monotonic() + timeout
    try:
        with opener(request, timeout=timeout) as response:
            status, length = response.status, response.headers.get("Content-Length")
            body = bytearray()
            # read1() returns what one network read gives, so the deadline is checked between.
            while len(body) <= MAX_BYTES and (chunk := response.read1(MAX_BYTES + 1 - len(body))):
                body += chunk
                if time.monotonic() > deadline:
                    raise TimeoutError
    except HTTPError as exc:
        exc.close()
        return exc.code, b""
    except TimeoutError as exc:
        raise RegistryError("timed out") from exc
    except URLError as exc:
        raise RegistryError(str(exc.reason)) from exc
    except (HTTPException, ValueError) as exc:
        raise RegistryError(type(exc).__name__) from exc
    except OSError as exc:
        raise RegistryError(str(exc) or type(exc).__name__) from exc
    if len(body) > MAX_BYTES:
        raise RegistryError(f"response is larger than {MAX_BYTES // 1024} KiB")
    # http.client returns a body cut short by a dropped connection without an error.
    if length and length.isdecimal() and int(length) != len(body):
        raise RegistryError("the connection closed before the whole response arrived")
    return status, bytes(body)


def get(fetch: Fetch, url: str, accept: str) -> dict | None:
    """The JSON object at `url`, or None when npm or PyPI answers 404 (no provenance)."""
    where = urlsplit(url).hostname
    status, body = fetch(url, accept)
    if status == 404 and url.startswith((NPM, PYPI)):
        return None
    if status == 404:
        raise NotChecked(f"{where} answered 404, and may not serve provenance at all")
    if status != 200:
        raise RegistryError(f"{where} answered HTTP {status}")
    try:
        data = json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise RegistryError(f"{where} sent a response that is not JSON") from exc
    if not isinstance(data, dict):
        raise RegistryError(f"{where} sent an unexpected response")
    return data


def npm_url(registry: str, name: str, version: str) -> str:
    if len(name) > 214 or not NPM_NAME.fullmatch(name):
        raise RegistryError("not a valid npm package name")
    if len(version) > 256 or not SEMVER.fullmatch(version):
        raise RegistryError("not a valid npm version")
    return f"{registry}-/npm/v1/attestations/{quote(name, safe='@')}@{quote(version, safe='')}"


def npm_provenance(fetch: Fetch, registry: str, name: str, version: str) -> Provenance:
    """npm keeps a version's attestations at one URL: a SLSA provenance statement from the CI
    build, if there was one, and npm's own publish attestation, which says nothing about how
    the package was built."""
    data = get(fetch, npm_url(registry, name, version), NPM_ACCEPT)
    if data is None:
        return Provenance(1, 0)
    attestations = data.get("attestations")
    if not isinstance(attestations, list) or not all(isinstance(a, dict) for a in attestations):
        raise RegistryError("unexpected attestations response")
    slsa = [
        a
        for a in attestations
        if isinstance(kind := a.get("predicateType"), str) and kind.startswith(SLSA)
    ]
    publishers = frozenset(p for p in map(npm_publisher, slsa) if p)
    return Provenance(1, 1 if slsa else 0, publishers)


def npm_publisher(attestation: dict) -> str | None:
    """Repository and workflow file from a SLSA provenance statement (v1, or v0.2)."""
    try:
        payload = attestation["bundle"]["dsseEnvelope"]["payload"]
        predicate = json.loads(b64decode(payload, validate=True))["predicate"]
        if "buildDefinition" in predicate:
            workflow = predicate["buildDefinition"]["externalParameters"]["workflow"]
            parts = [workflow["repository"], workflow["path"]]
        else:
            source = predicate["invocation"]["configSource"]
            parts = [source["uri"].removeprefix("git+").partition("@")[0], source["entryPoint"]]
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
        return None
    return " ".join(parts) if all(isinstance(p, str) and p for p in parts) else None


def normalize(name: str) -> str:
    """A Python package name as PEP 503 compares them."""
    return re.sub(r"[-_.]+", "-", name).lower()


def pypi_url(base: str, name: str, version: str, filename: str) -> str:
    if len(name) > 200 or not PYTHON_NAME.fullmatch(name):
        raise RegistryError("not a valid Python package name")
    if len(version) > 128 or not PEP440.fullmatch(version):
        raise RegistryError("not a valid Python package version")
    if len(filename) > 255 or not DIST_FILE.fullmatch(filename):
        raise RegistryError("not a valid distribution file name")
    project, version, filename = normalize(name), quote(version, safe=""), quote(filename, safe="")
    return f"{base}integrity/{project}/{version}/{filename}/provenance"


def pypi_provenance(
    fetch: Fetch, base: str, name: str, version: str, files: tuple[str, ...]
) -> Provenance:
    """PyPI keeps provenance per file (PEP 740), so every locked sdist and wheel is asked for."""
    if not files:
        raise RegistryError("the lockfile lists no files for this version")
    attested, publishers = 0, set()
    for filename in files:
        data = get(fetch, pypi_url(base, name, version, filename), PYPI_ACCEPT)
        if data is None:
            continue
        bundles = data.get("attestation_bundles")
        if not isinstance(bundles, list) or not all(isinstance(b, dict) for b in bundles):
            raise RegistryError("unexpected provenance response")
        if any(isinstance(b.get("attestations"), list) and b["attestations"] for b in bundles):
            attested += 1
            publishers.update(p for b in bundles if (p := pypi_publisher(b.get("publisher"))))
    return Provenance(len(files), attested, frozenset(publishers))


def pypi_publisher(publisher: object) -> str | None:
    """The trusted publisher, such as `GitHub example-org/example release.yml`: the fields that
    identify GitHub, GitLab and Google publishers, and the deployment environment if any."""
    if not isinstance(publisher, dict):
        return None
    keys = ("kind", "repository", "workflow", "workflow_filepath", "email")
    parts = [value for key in keys if isinstance(value := publisher.get(key), str) and value]
    if isinstance(environment := publisher.get("environment"), str) and environment:
        parts.append(f"environment {environment}")
    return " ".join(parts) or None
