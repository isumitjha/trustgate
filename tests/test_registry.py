import base64
import json
from email.message import Message
from http.client import IncompleteRead
from urllib.error import HTTPError, URLError

import pytest
from conftest import NPM, PYPI, Registry, npm_body, pypi_body, pypi_url

from trustgate import registry
from trustgate.registry import (
    MAX_BYTES,
    NoRedirects,
    Provenance,
    RegistryError,
    http_fetch,
    npm_provenance,
    npm_publisher,
    npm_url,
    pypi_provenance,
)

PUBLISHER = "https://github.com/example-org/example-http-client .github/workflows/release.yml"


class Response:
    """A urllib response that hands out its body a few bytes at a time, as sockets do."""

    def __init__(self, body, status=200, length=None, piece=7):
        self.status, self.body, self.piece = status, body, piece
        self.headers = Message()
        if length is not None:
            self.headers["Content-Length"] = str(length)

    def read1(self, size):
        chunk, self.body = self.body[: min(size, self.piece)], self.body[min(size, self.piece) :]
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


SEEN = {}


def opener(answer):
    """A stand-in for urllib's opener that records the request and gives `answer`."""

    def open(request, timeout):
        SEEN.update(request=request, timeout=timeout)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return open


def test_fetch_reads_short_reads_to_the_end_and_sends_no_credentials():
    body = b'{"attestations": []}'
    response = Response(body)
    accept = registry.PYPI_ACCEPT
    assert http_fetch("https://x.example/a", accept, 3, opener(response)) == (200, body)
    request = SEEN["request"]
    assert SEEN["timeout"] == 3
    assert request.get_header("Accept") == accept
    assert request.get_header("User-agent") == f"trustgate/{registry.VERSION}"
    assert not request.has_header("Authorization")


def test_fetch_refuses_an_oversized_response():
    big = Response(b"x" * (MAX_BYTES + 1), piece=MAX_BYTES)
    with pytest.raises(RegistryError, match="larger than 1024 KiB"):
        http_fetch("https://x.example/a", "application/json", 3, opener(big))
    exact = Response(b"x" * MAX_BYTES, length=MAX_BYTES, piece=MAX_BYTES)
    assert len(http_fetch("https://x.example/a", "application/json", 3, opener(exact))[1]) == (
        MAX_BYTES
    )


def test_fetch_refuses_a_body_shorter_than_its_content_length():
    cut = Response(b'{"attestations": [', length=500)
    with pytest.raises(RegistryError, match="closed before the whole response"):
        http_fetch("https://x.example/a", "application/json", 3, opener(cut))


def test_fetch_gives_up_on_an_answer_that_trickles_in(monkeypatch):
    clock = iter(range(0, 1000, 4))  # every read takes 4 seconds
    monkeypatch.setattr(registry.time, "monotonic", lambda: next(clock))
    slow = Response(b"x" * 100, piece=1)
    with pytest.raises(RegistryError, match="timed out"):
        http_fetch("https://x.example/a", "a", 15, opener(slow))


@pytest.mark.parametrize("code", [301, 302, 404, 500])
def test_fetch_returns_http_errors_and_redirects_as_statuses(code):
    error = HTTPError("https://x.example/a", code, "status", Message(), None)
    assert http_fetch("https://x.example/a", "a", 3, opener(error)) == (code, b"")


def test_redirects_are_never_followed():
    assert NoRedirects().redirect_request(None, None, 302, "Found", {}, "https://other") is None
    assert any(isinstance(handler, NoRedirects) for handler in vars(registry.OPENER)["handlers"])
    assert http_fetch.__defaults__ == (registry.TIMEOUT, registry.OPENER.open)


@pytest.mark.parametrize(
    ("exc", "message"),
    [
        (TimeoutError(), "timed out"),
        (URLError("nodename nor servname provided"), "nodename nor servname provided"),
        (IncompleteRead(b"abc", 10), "IncompleteRead"),
        (ConnectionResetError("connection reset by peer"), "connection reset by peer"),
        (OSError(), "OSError"),
    ],
)
def test_network_failures_are_errors(exc, message):
    with pytest.raises(RegistryError, match=message):
        http_fetch("https://x.example/a", "a", 3, opener(exc))


def test_npm_slsa_provenance_and_publisher_from_the_recorded_shape():
    fake = Registry()
    fake.npm("example-http-client", "2.4.1")
    assert npm_provenance(fake, NPM, "example-http-client", "2.4.1") == Provenance(
        1, 1, frozenset({PUBLISHER})
    )
    assert fake.asked == [
        (
            "https://registry.npmjs.org/-/npm/v1/attestations/example-http-client@2.4.1",
            "application/json",
        )
    ]


def test_npm_publish_attestation_alone_is_not_provenance():
    fake = Registry()
    fake.npm("example-http-client", "2.4.2", npm_body(slsa=False))
    assert npm_provenance(fake, NPM, "example-http-client", "2.4.2").level == "no"


def test_404_means_no_provenance_only_on_npm_and_pypi():
    with pytest.raises(registry.NotChecked, match="mirror.example answered 404"):
        npm_provenance(Registry(), "https://mirror.example/npm/", "a", "1.0.0")
    with pytest.raises(registry.NotChecked, match="mirror.example answered 404"):
        pypi_provenance(Registry(), "https://mirror.example/", "a", "1.0", ("a-1.0.tar.gz",))


def test_npm_404_means_no_provenance():
    assert npm_provenance(Registry(), NPM, "example-http-client", "2.4.2") == Provenance(1, 0)


def test_npm_scoped_name_and_custom_registry_url():
    fake = Registry()
    fake.npm("@demo/parser", "5.0.0-rc.1", registry="https://npm.corp.example/api/npm/")
    result = npm_provenance(fake, "https://npm.corp.example/api/npm/", "@demo/parser", "5.0.0-rc.1")
    assert result.level == "yes"
    assert fake.urls == [
        "https://npm.corp.example/api/npm/-/npm/v1/attestations/@demo%2Fparser@5.0.0-rc.1"
    ]


def statement_attestation(predicate, kind="https://slsa.dev/provenance/v0.2"):
    payload = base64.b64encode(json.dumps({"predicate": predicate}).encode()).decode()
    return {"predicateType": kind, "bundle": {"dsseEnvelope": {"payload": payload}}}


def test_npm_publisher_from_slsa_v02():
    attestation = statement_attestation(
        {
            "invocation": {
                "configSource": {
                    "uri": "git+https://github.com/example-org/tool@refs/heads/main",
                    "entryPoint": ".github/workflows/publish.yml",
                }
            }
        }
    )
    assert npm_publisher(attestation) == (
        "https://github.com/example-org/tool .github/workflows/publish.yml"
    )


@pytest.mark.parametrize(
    "attestation",
    [
        {"predicateType": "https://slsa.dev/provenance/v1"},
        {"bundle": {"dsseEnvelope": {"payload": "not base64!"}}},
        {"bundle": {"dsseEnvelope": {"payload": base64.b64encode(b"[1]").decode()}}},
        statement_attestation({"buildDefinition": {"externalParameters": {}}}),
        statement_attestation({"invocation": {"configSource": {"uri": 5, "entryPoint": "x"}}}),
        statement_attestation(
            {
                "buildDefinition": {
                    "externalParameters": {"workflow": {"repository": "", "path": ""}}
                }
            }
        ),
    ],
)
def test_npm_publisher_unknown_when_the_statement_is_unreadable(attestation):
    assert npm_publisher(attestation) is None


def test_npm_provenance_with_an_unreadable_statement_still_counts():
    fake = Registry()
    body = {"attestations": [{"predicateType": "https://slsa.dev/provenance/v1", "bundle": {}}]}
    fake.npm("a", "1.0.0", json.dumps(body).encode())
    assert npm_provenance(fake, NPM, "a", "1.0.0") == Provenance(1, 1, frozenset())


@pytest.mark.parametrize(
    ("status", "body", "message"),
    [
        (200, b"<html>", "not JSON"),
        (200, b"[" * 1_000_000 + b"]" * 1_000_000, "not JSON"),
        (200, b"[]", "unexpected response"),
        (200, b'{"attestations": {}}', "unexpected attestations response"),
        (200, b'{"attestations": ["x"]}', "unexpected attestations response"),
        (200, b'{"error": "x"}', "unexpected attestations response"),
        (500, b"", "registry.npmjs.org answered HTTP 500"),
        (429, b"", "answered HTTP 429"),
        (301, b"", "answered HTTP 301"),
        (401, b"", "answered HTTP 401"),
    ],
)
def test_npm_bad_answers_are_errors_not_no_provenance(status, body, message):
    fake = Registry()
    fake.npm("a", "1.0.0", body, status)
    with pytest.raises(RegistryError, match=message):
        npm_provenance(fake, NPM, "a", "1.0.0")


@pytest.mark.parametrize(
    "name",
    [
        "..",
        ".",
        "../../-/user/org.couchdb.user:admin",
        "a/../../b",
        "@scope/../x",
        "%2F..%2Fadmin",
        "a%2Fb",
        "@scope/a/b",
        "a?b=c",
        "a#b",
        "a b",
        "a\nb",
        ".hidden",
        "@/x",
        "",
        "x" * 215,
        "ünïcode",
    ],
)
def test_hostile_npm_names_never_reach_a_url(name):
    with pytest.raises(RegistryError, match="not a valid npm package name"):
        npm_url(NPM, name, "1.0.0")


@pytest.mark.parametrize("version", ["1.0", "../1.0.0", "1.0.0/../../x", "1.0.0%2F", "latest", ""])
def test_hostile_npm_versions_never_reach_a_url(version):
    with pytest.raises(RegistryError, match="not a valid npm version"):
        npm_url(NPM, "a", version)


@pytest.mark.parametrize("name", ["JSONStream", "@types/node", "lodash.merge", "_private", "a~b"])
def test_real_world_npm_names_are_accepted(name):
    assert npm_url(NPM, name, "1.0.0+build.1").endswith("@1.0.0%2Bbuild.1")


def test_pypi_every_file_with_provenance_is_yes():
    fake = Registry()
    files = ("demo_sdk-0.9.0.tar.gz", "demo_sdk-0.9.0-py3-none-any.whl")
    for name in files:
        fake.pypi("demo-sdk", "0.9.0", name)
    result = pypi_provenance(fake, PYPI, "demo-sdk", "0.9.0", files)
    assert result == Provenance(2, 2, frozenset({"GitHub example-org/demo-sdk release.yml"}))
    assert {accept for _, accept in fake.asked} == {"application/vnd.pypi.integrity.v1+json"}
    assert fake.urls == sorted(pypi_url("demo-sdk", "0.9.0", f) for f in files)


def test_pypi_some_files_without_provenance_is_partial():
    fake = Registry()
    fake.pypi("demo-sdk", "0.9.0", "demo_sdk-0.9.0.tar.gz")
    files = ("demo_sdk-0.9.0.tar.gz", "demo_sdk-0.9.0-py3-none-any.whl")
    result = pypi_provenance(fake, PYPI, "demo-sdk", "0.9.0", files)
    assert (result.level, result.label) == ("partial", "partial (1/2 files)")


def test_pypi_404_means_no_provenance():
    result = pypi_provenance(Registry(), PYPI, "demo-sdk", "0.9.0", ("demo_sdk-0.9.0.tar.gz",))
    assert result == Provenance(1, 0)


def test_pypi_name_is_normalised_and_the_url_quoted():
    fake = Registry()
    pypi_provenance(fake, PYPI, "Demo.SDK_extra", "1!2.0+local", ("Demo.SDK_extra-2.0.zip",))
    assert fake.urls == [
        "https://pypi.org/integrity/demo-sdk-extra/1%212.0%2Blocal/Demo.SDK_extra-2.0.zip/provenance"
    ]


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (b'{"attestation_bundles": "x"}', "unexpected provenance response"),
        (b'{"attestation_bundles": [1]}', "unexpected provenance response"),
        (b'{"message": "x"}', "unexpected provenance response"),
        (b"null", "unexpected response"),
    ],
)
def test_pypi_bad_answers_are_errors(body, message):
    fake = Registry()
    fake.pypi("demo-sdk", "0.9.0", "demo_sdk-0.9.0.tar.gz", body)
    with pytest.raises(RegistryError, match=message):
        pypi_provenance(fake, PYPI, "demo-sdk", "0.9.0", ("demo_sdk-0.9.0.tar.gz",))


def test_pypi_empty_bundles_are_no_provenance_and_unknown_publisher_is_ignored():
    fake = Registry()
    empty = {"attestation_bundles": [{"attestations": [], "publisher": {"kind": "GitHub"}}]}
    fake.pypi("a", "1.0", "a-1.0.tar.gz", json.dumps(empty).encode())
    body = json.loads(pypi_body())
    body["attestation_bundles"][0]["publisher"] = None
    fake.pypi("a", "1.0", "a-1.0-py3-none-any.whl", json.dumps(body).encode())
    result = pypi_provenance(fake, PYPI, "a", "1.0", ("a-1.0.tar.gz", "a-1.0-py3-none-any.whl"))
    assert result == Provenance(2, 1, frozenset())


@pytest.mark.parametrize(
    ("publisher", "expected"),
    [
        (
            {
                "kind": "GitLab",
                "repository": "group/sub/demo",
                "workflow_filepath": ".gitlab-ci.yml",
            },
            "GitLab group/sub/demo .gitlab-ci.yml",
        ),
        (
            {"kind": "Google", "email": "release@demo.iam.example"},
            "Google release@demo.iam.example",
        ),
        (
            {"kind": "GitHub", "repository": "o/r", "workflow": "r.yml", "environment": "pypi"},
            "GitHub o/r r.yml environment pypi",
        ),
        ({"kind": "GitHub", "repository": 5, "claims": {"x": "y"}}, "GitHub"),
        ({}, None),
    ],
)
def test_pypi_publishers_of_every_kind(publisher, expected):
    assert registry.pypi_publisher(publisher) == expected


def test_pypi_403_is_an_error():
    fake = Registry()
    fake.pypi("a", "1.0", "a-1.0.tar.gz", b"", status=403)
    with pytest.raises(RegistryError, match="pypi.org answered HTTP 403"):
        pypi_provenance(fake, PYPI, "a", "1.0", ("a-1.0.tar.gz",))


def test_pypi_no_files_is_an_error():
    with pytest.raises(RegistryError, match="no files"):
        pypi_provenance(Registry(), PYPI, "a", "1.0", ())


@pytest.mark.parametrize(
    ("name", "version", "filename", "message"),
    [
        ("..", "1.0", "a-1.0.tar.gz", "package name"),
        ("a/b", "1.0", "a-1.0.tar.gz", "package name"),
        ("a%2Fb", "1.0", "a-1.0.tar.gz", "package name"),
        ("-a", "1.0", "a-1.0.tar.gz", "package name"),
        ("a", "../1.0", "a-1.0.tar.gz", "package version"),
        ("a", "1.0/..", "a-1.0.tar.gz", "package version"),
        ("a", "1.0", "..", "file name"),
        ("a", "1.0", "../../admin", "file name"),
        ("a", "1.0", "a%2F..", "file name"),
        ("a", "1.0", "", "file name"),
        ("a", "1.0", "a b.whl", "file name"),
    ],
)
def test_hostile_python_names_never_reach_a_url(name, version, filename, message):
    fake = Registry()
    with pytest.raises(RegistryError, match=message):
        pypi_provenance(fake, PYPI, name, version, (filename,))
    assert fake.asked == []
