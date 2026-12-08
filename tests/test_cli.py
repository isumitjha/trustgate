import io
import json
import os
import subprocess

import pytest
from conftest import (
    FIXTURES,
    Registry,
    npm_body,
    npm_url,
    pypi_body,
    pypi_url,
    write_npm_lock,
    write_uv_lock,
)

from trustgate import registry
from trustgate.cli import main
from trustgate.registry import RegistryError

PUBLISHER = "https://github.com/example-org/example-http-client .github/workflows/release.yml"


def run(*args, fetch=None):
    return main([str(arg) for arg in args], fetch=fetch if fetch is not None else Registry())


@pytest.fixture
def npm_pair(tmp_path):
    """example-http-client 2.4.1 -> 2.4.2 and tiny-glob-lite 1.0.3 -> 1.1.0."""
    old = write_npm_lock(
        tmp_path / "old.json", {"example-http-client": "2.4.1", "tiny-glob-lite": "1.0.3"}
    )
    new = write_npm_lock(
        tmp_path / "package-lock.json",
        {"example-http-client": "2.4.2", "tiny-glob-lite": "1.1.0", "new-dep": "1.0.0"},
    )
    return old, new


def test_downgrade_is_reported_and_exits_zero_by_default(npm_pair, capsys):
    fake = Registry()
    fake.npm("example-http-client", "2.4.1")  # 2.4.2 answers 404: no provenance
    assert run("diff", *npm_pair, fetch=fake) == 0
    out = capsys.readouterr().out.splitlines()
    assert out == [
        f"{npm_pair[1]}: 2 changed packages",
        "  downgrade    example-http-client  2.4.1 -> 2.4.2  provenance yes -> no",
        "  same         tiny-glob-lite       1.0.3 -> 1.1.0  provenance no -> no",
        "Checked 2 of 2 changed packages: 1 provenance downgrade, 0 publisher changes.",
        "Missing or changed provenance is a reason to look closer, not proof of an attack.",
    ]
    # Every old and new version was asked for once; the newly added package was not.
    assert fake.urls == sorted(
        npm_url(n, v)
        for n, v in [
            ("example-http-client", "2.4.1"),
            ("example-http-client", "2.4.2"),
            ("tiny-glob-lite", "1.0.3"),
            ("tiny-glob-lite", "1.1.0"),
        ]
    )


def test_fail_on_downgrade_exits_one(npm_pair):
    fake = Registry()
    fake.npm("example-http-client", "2.4.1")
    assert run("diff", *npm_pair, "--fail-on", "downgrade", fetch=fake) == 1
    assert run("diff", *npm_pair, "--fail-on", "publisher", fetch=fake) == 0


def test_gained_and_kept_provenance_are_not_warnings(npm_pair, capsys):
    fake = Registry()
    fake.npm("example-http-client", "2.4.1")
    fake.npm("example-http-client", "2.4.2")
    fake.npm("tiny-glob-lite", "1.1.0")
    assert (
        run("diff", *npm_pair, "--fail-on", "downgrade", "--fail-on", "publisher", fetch=fake) == 0
    )
    out = capsys.readouterr().out
    assert "  same         example-http-client  2.4.1 -> 2.4.2  provenance yes -> yes" in out
    assert "  gained       tiny-glob-lite       1.0.3 -> 1.1.0  provenance no -> yes" in out
    assert "0 provenance downgrades, 0 publisher changes." in out
    assert "look closer" not in out


def test_publisher_change_is_reported_when_both_sides_have_provenance(npm_pair, capsys):
    fake = Registry()
    fake.npm("example-http-client", "2.4.1")
    other = "https://github.com/someone-else/example-http-client"
    fake.npm("example-http-client", "2.4.2", npm_body(repository=other))
    assert run("diff", *npm_pair, fetch=fake) == 0
    assert run("diff", *npm_pair, "--fail-on", "publisher", fetch=fake) == 1
    assert run("diff", *npm_pair, "--fail-on", "downgrade", fetch=fake) == 0
    out = capsys.readouterr().out.splitlines()
    at = out.index("  publisher    example-http-client  2.4.1 -> 2.4.2  provenance yes -> yes")
    assert out[at + 1 : at + 3] == [
        f"               was {PUBLISHER}",
        f"               now {other} .github/workflows/release.yml",
    ]


def test_workflow_change_alone_is_a_publisher_change(npm_pair):
    fake = Registry()
    fake.npm("example-http-client", "2.4.1")
    fake.npm("example-http-client", "2.4.2", npm_body(workflow=".github/workflows/other.yml"))
    assert run("diff", *npm_pair, "--fail-on", "publisher", fetch=fake) == 1


def test_unknown_publisher_is_not_a_publisher_change(npm_pair):
    fake = Registry()
    fake.npm("example-http-client", "2.4.1")
    unreadable = {"attestations": [{"predicateType": "https://slsa.dev/provenance/v1"}]}
    fake.npm("example-http-client", "2.4.2", json.dumps(unreadable).encode())
    assert run("diff", *npm_pair, "--fail-on", "publisher", fetch=fake) == 0


def test_network_failure_is_an_error_never_no_provenance(npm_pair, capsys):
    fake = Registry()
    fake.npm("example-http-client", "2.4.1")
    fake.answers[npm_url("example-http-client", "2.4.2")] = RegistryError("timed out")
    assert run("diff", *npm_pair, "--fail-on", "downgrade", fetch=fake) == 2
    captured = capsys.readouterr()
    assert (
        "  error        example-http-client  2.4.1 -> 2.4.2  could not check 2.4.2: timed out"
        in captured.out
    )
    assert "Checked 1 of 2 changed packages: 0 provenance downgrades" in captured.out
    assert captured.err == "trustgate: 1 package could not be checked\n"


def test_error_on_the_old_side_is_an_error_too(npm_pair, capsys):
    fake = Registry()
    fake.npm("example-http-client", "2.4.1", b"", status=503)
    assert run("diff", *npm_pair, fetch=fake) == 2
    assert "could not check 2.4.1: registry.npmjs.org answered HTTP 503" in capsys.readouterr().out


def test_errors_win_over_fail_on(npm_pair):
    fake = Registry()
    fake.npm("example-http-client", "2.4.1")  # a downgrade
    fake.answers[npm_url("tiny-glob-lite", "1.1.0")] = RegistryError("connection reset")
    assert run("diff", *npm_pair, "--fail-on", "downgrade", fetch=fake) == 2


def test_json_output(npm_pair, capsys):
    fake = Registry()
    fake.npm("example-http-client", "2.4.1")
    fake.answers[npm_url("tiny-glob-lite", "1.1.0")] = RegistryError("timed out")
    assert run("diff", *npm_pair, "--json", fetch=fake) == 2
    report = json.loads(capsys.readouterr().out)
    assert report == {
        "lockfiles": [
            {
                "path": str(npm_pair[1]),
                "ecosystem": "npm",
                "note": None,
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
                                "publishers": [PUBLISHER],
                            }
                        ],
                        "after": {
                            "version": "2.4.2",
                            "provenance": "no",
                            "files": 1,
                            "files_with_provenance": 0,
                            "publishers": [],
                        },
                        "new_files": [],
                    },
                    {
                        "name": "tiny-glob-lite",
                        "status": "error",
                        "before": [
                            {
                                "version": "1.0.3",
                                "provenance": "no",
                                "files": 1,
                                "files_with_provenance": 0,
                                "publishers": [],
                            }
                        ],
                        "after": {"version": "1.1.0", "provenance": None, "error": "timed out"},
                        "new_files": [],
                    },
                ],
                "not_checked": [],
            }
        ],
        "downgrades": 1,
        "allowed_downgrades": 0,
        "publisher_changes": 0,
        "checked": 1,
        "not_checked": 0,
        "new_lockfiles": 0,
        "errors": 1,
    }


def test_no_changes(tmp_path, capsys):
    lock = write_npm_lock(tmp_path / "package-lock.json", {"example-http-client": "2.4.1"})
    fake = Registry()
    assert run("diff", lock, lock, "--fail-on", "downgrade", fetch=fake) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"{lock}: 0 changed packages",
        "No registry package changed version.",
    ]
    assert fake.asked == []


def test_compares_with_the_best_of_several_earlier_versions(tmp_path, capsys):
    old = FIXTURES / "package-lock-v3.json"  # example-http-client 1.9.0 (alias) and 2.4.1
    data = json.loads(old.read_text())
    entry = data["packages"]["node_modules/example-http-client"]
    entry["version"] = "2.5.0"
    entry["resolved"] = entry["resolved"].replace("2.4.1", "2.5.0")
    new = tmp_path / "package-lock.json"
    new.write_text(json.dumps(data))
    fake = Registry()
    fake.npm("example-http-client", "2.4.1")
    assert run("diff", old, new, fetch=fake) == 0
    out = capsys.readouterr().out
    assert "  downgrade    example-http-client  1.9.0, 2.4.1 -> 2.5.0  provenance yes -> no" in out


def test_publisher_seen_on_any_earlier_version_is_not_a_change(tmp_path):
    old = FIXTURES / "package-lock-v3.json"  # example-http-client 1.9.0 (alias) and 2.4.1
    data = json.loads(old.read_text())
    entry = data["packages"]["node_modules/example-http-client"]
    entry["version"] = "2.5.0"
    entry["resolved"] = entry["resolved"].replace("2.4.1", "2.5.0")
    new = tmp_path / "package-lock.json"
    new.write_text(json.dumps(data))
    moved = npm_body(repository="https://github.com/example-org/http-client-next")
    fake = Registry()
    fake.npm("example-http-client", "1.9.0")
    fake.npm("example-http-client", "2.4.1", moved)
    fake.npm("example-http-client", "2.5.0", moved)
    assert run("diff", old, new, "--fail-on", "publisher", fetch=fake) == 0


def test_uv_lock_downgrade_and_partial(tmp_path, capsys):
    old = write_uv_lock(
        tmp_path / "old.lock",
        {
            "demo-sdk": ("0.9.0", ["demo_sdk-0.9.0-py3-none-any.whl"]),
            "fast-parse": ("1.2.0", ["fast_parse-1.2.0-cp313-abi3-a.whl"]),
        },
    )
    new = write_uv_lock(
        tmp_path / "uv.lock",
        {
            "demo-sdk": ("0.10.0", ["demo_sdk-0.10.0-py3-none-any.whl"]),
            "fast-parse": (
                "1.3.0",
                ["fast_parse-1.3.0-cp313-abi3-a.whl", "fast_parse-1.3.0-cp313-abi3-b.whl"],
            ),
        },
    )
    fake = Registry()
    fake.pypi("demo-sdk", "0.9.0", "demo_sdk-0.9.0-py3-none-any.whl")
    fake.pypi("fast-parse", "1.2.0", "fast_parse-1.2.0-cp313-abi3-a.whl")
    fake.pypi("fast-parse", "1.3.0", "fast_parse-1.3.0-cp313-abi3-a.whl")
    assert run("diff", old, new, "--fail-on", "downgrade", fetch=fake) == 1
    out = capsys.readouterr().out.splitlines()
    assert out[1:3] == [
        "  downgrade    demo-sdk    0.9.0 -> 0.10.0  provenance yes -> no",
        "  downgrade    fast-parse  1.2.0 -> 1.3.0  provenance yes -> partial (1/2 files)",
    ]


def test_file_added_to_a_locked_version_is_looked_up(tmp_path, capsys):
    """PyPI accepts new files for a published release, as a stolen token could upload."""
    old = write_uv_lock(tmp_path / "old.lock", {"demo-sdk": ("1.0.0", ["demo_sdk-1.0.0.tar.gz"])})
    wheel = "demo_sdk-1.0.0-cp313-cp313-manylinux_2_17_x86_64.whl"
    new = write_uv_lock(
        tmp_path / "uv.lock", {"demo-sdk": ("1.0.0", ["demo_sdk-1.0.0.tar.gz", wheel])}
    )
    fake = Registry()
    fake.pypi("demo-sdk", "1.0.0", "demo_sdk-1.0.0.tar.gz")
    assert run("diff", old, new, "--fail-on", "downgrade", fetch=fake) == 1
    out = capsys.readouterr().out
    assert "  downgrade    demo-sdk  1.0.0 -> 1.0.0, 1 new file  provenance yes -> no" in out
    assert fake.urls == sorted(
        [
            pypi_url("demo-sdk", "1.0.0", "demo_sdk-1.0.0.tar.gz"),
            pypi_url("demo-sdk", "1.0.0", wheel),
        ]
    )
    assert run("diff", old, new, "--json", fetch=fake) == 0
    report = json.loads(capsys.readouterr().out)
    [package] = report["lockfiles"][0]["packages"]
    assert (package["status"], package["new_files"]) == ("downgrade", [wheel])


def test_a_downgrade_with_a_publisher_change_counts_for_both(tmp_path, capsys):
    old = write_uv_lock(tmp_path / "old.lock", {"demo-sdk": ("0.9.0", ["demo_sdk-0.9.0.tar.gz"])})
    files = ["demo_sdk-1.0.0.tar.gz", "demo_sdk-1.0.0-py3-none-any.whl"]
    new = write_uv_lock(tmp_path / "uv.lock", {"demo-sdk": ("1.0.0", files)})
    fake = Registry()
    fake.pypi("demo-sdk", "0.9.0", "demo_sdk-0.9.0.tar.gz")
    fake.pypi("demo-sdk", "1.0.0", files[0], pypi_body(repository="fork/demo-sdk"))
    assert run("diff", old, new, "--fail-on", "publisher", fetch=fake) == 1
    out = capsys.readouterr().out
    assert "  downgrade    demo-sdk  0.9.0 -> 1.0.0  provenance yes -> partial (1/2 files)" in out
    assert "now GitHub fork/demo-sdk release.yml" in out
    assert "1 provenance downgrade, 1 publisher change." in out


def test_uv_lock_publisher_change(tmp_path, capsys):
    old = write_uv_lock(tmp_path / "old.lock", {"demo-sdk": ("0.9.0", ["demo_sdk-0.9.0.tar.gz"])})
    new = write_uv_lock(tmp_path / "uv.lock", {"demo-sdk": ("1.0.0", ["demo_sdk-1.0.0.tar.gz"])})
    fake = Registry()
    fake.pypi("demo-sdk", "0.9.0", "demo_sdk-0.9.0.tar.gz")
    fake.pypi("demo-sdk", "1.0.0", "demo_sdk-1.0.0.tar.gz", pypi_body(repository="fork/demo-sdk"))
    assert run("diff", old, new, "--fail-on", "publisher", fetch=fake) == 1
    out = capsys.readouterr().out
    assert "was GitHub example-org/demo-sdk release.yml" in out
    assert "now GitHub fork/demo-sdk release.yml" in out


def test_uv_lock_other_index_and_git_are_listed_as_not_checked(tmp_path, capsys):
    old = FIXTURES / "uv.lock"
    text = old.read_text().replace("#0000000000000000000000000000000000000000", "#" + "1" * 40)
    text = text.replace('version = "3.1.0"', 'version = "3.2.0"')
    new = tmp_path / "uv.lock"
    new.write_text(text)
    fake = Registry()
    assert run("diff", old, new, fetch=fake) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"{new}: 0 changed packages",
        "  not checked  corp-auth   (from pypi.corp.example)",
        "  not checked  forked-lib  (git source)",
        "No registry package changed version. 2 packages not checked.",
    ]
    assert fake.asked == []


def test_custom_registries(tmp_path):
    corp = "https://npm.corp.example/api/npm/"
    old = write_npm_lock(tmp_path / "old.json", {"corp-lib": "1.0.0"}, registry=corp)
    new = write_npm_lock(tmp_path / "new.json", {"corp-lib": "1.1.0"}, registry=corp)
    fake = Registry()
    fake.npm("corp-lib", "1.0.0", registry=corp)
    fake.npm("corp-lib", "1.1.0", npm_body(slsa=False), registry=corp)
    args = ("diff", old, new, "--npm-registry", corp.rstrip("/"), "--fail-on", "downgrade")
    assert run(*args, fetch=fake) == 1
    assert all(url.startswith(corp) for url in fake.urls)

    pypi_old = write_uv_lock(
        tmp_path / "old.lock", {"a": ("1.0", ["a-1.0.tar.gz"])}, "https://py.corp.example/simple"
    )
    pypi_new = write_uv_lock(
        tmp_path / "new.lock", {"a": ("1.1", ["a-1.1.tar.gz"])}, "https://py.corp.example/simple"
    )
    fake = Registry()
    assert run("diff", pypi_old, pypi_new, "--pypi-url", "https://py.corp.example", fetch=fake) == 0
    assert fake.urls == [
        "https://py.corp.example/integrity/a/1.0/a-1.0.tar.gz/provenance",
        "https://py.corp.example/integrity/a/1.1/a-1.1.tar.gz/provenance",
    ]


def test_404_for_the_old_version_from_a_custom_registry_is_not_checked(tmp_path, capsys):
    corp = "https://npm.corp.example/"
    old = write_npm_lock(tmp_path / "old.json", {"corp-lib": "1.0.0"}, registry=corp)
    new = write_npm_lock(tmp_path / "new.json", {"corp-lib": "1.1.0"}, registry=corp)
    fake = Registry()
    fake.npm("corp-lib", "1.1.0", registry=corp)  # 1.0.0 answers 404
    assert run("diff", old, new, "--npm-registry", corp, "--fail-on", "unchecked", fetch=fake) == 1
    assert (
        "  not checked  corp-lib  1.0.0 -> 1.1.0  could not check 1.0.0" in capsys.readouterr().out
    )


def test_no_publisher_change_is_claimed_when_an_earlier_version_was_not_checked(tmp_path):
    """The version that could not be checked may have been built by the new publisher."""
    corp = "https://npm.corp.example/"
    old = tmp_path / "old.json"
    data = json.loads(write_npm_lock(old, {"corp-lib": "1.0.0"}, registry=corp).read_text())
    data["packages"]["node_modules/x/node_modules/corp-lib"] = {
        "version": "2.0.0",
        "resolved": f"{corp}corp-lib/-/corp-lib-2.0.0.tgz",
    }
    old.write_text(json.dumps(data))
    new = write_npm_lock(tmp_path / "new.json", {"corp-lib": "3.0.0"}, registry=corp)
    fake = Registry()
    fake.npm("corp-lib", "1.0.0", registry=corp)  # 2.0.0 answers 404
    other = npm_body(repository="https://github.com/someone-else/corp-lib")
    fake.npm("corp-lib", "3.0.0", other, registry=corp)
    args = ("diff", old, new, "--npm-registry", corp)
    assert run(*args, "--fail-on", "publisher", fetch=fake) == 0
    assert run(*args, "--fail-on", "unchecked", fetch=fake) == 1


def test_404_from_a_custom_registry_is_not_checked(tmp_path, capsys):
    """A mirror without the endpoint answers 404 to everything; read as "no provenance", that
    would hide every downgrade."""
    corp = "https://npm.corp.example/"
    old = write_npm_lock(tmp_path / "old.json", {"corp-lib": "1.0.0"}, registry=corp)
    new = write_npm_lock(tmp_path / "new.json", {"corp-lib": "1.1.0"}, registry=corp)
    fake = Registry()
    fake.npm("corp-lib", "1.0.0", registry=corp)  # 1.1.0 answers 404
    args = ("diff", old, new, "--npm-registry", corp)
    assert run(*args, "--fail-on", "downgrade", fetch=fake) == 0
    out = capsys.readouterr().out
    assert (
        "  not checked  corp-lib  1.0.0 -> 1.1.0  could not check 1.1.0: "
        "npm.corp.example answered 404, and may not serve provenance at all"
    ) in out
    assert "Checked 0 of 1 changed package: 0 provenance downgrades, 0 publisher changes." in out
    assert "1 package not checked." in out
    assert run(*args, "--fail-on", "unchecked", fetch=fake) == 1
    capsys.readouterr()
    assert run(*args, "--json", fetch=fake) == 0
    report = json.loads(capsys.readouterr().out)
    assert (report["checked"], report["not_checked"], report["errors"]) == (0, 1, 0)
    [package] = report["lockfiles"][0]["packages"]
    assert package["status"] == "not checked"
    assert package["after"] == {
        "version": "1.1.0",
        "provenance": None,
        "not_checked": "npm.corp.example answered 404, and may not serve provenance at all",
    }


@pytest.mark.parametrize(
    "url",
    [
        "http://registry.npmjs.org/",
        "https://user:token@npm.corp.example/",
        "https://token@npm.corp.example/",
        "https://:token@npm.corp.example/",
        "https://npm.corp.example/?token=x",
        "https://npm.corp.example/#x",
        "https://npm.corp.example/?",
        "https://npm.corp.example/#",
        "https://npm.corp\n.example/",
        "https:///path",
        "file:///etc",
        "https://[::1/",
        "ftp://npm.corp.example/",
    ],
)
def test_registry_urls_must_be_plain_https(url, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["diff", "a", "b", "--npm-registry", url], fetch=Registry())
    assert exc.value.code == 2
    assert "token" not in capsys.readouterr().err


HOSTILE = ["../../-/user/org.couchdb.user:admin", "..", "%2F..%2Fadmin", "@scope/../../x"]


@pytest.mark.parametrize("name", HOSTILE)
def test_hostile_names_without_resolved_are_errors_and_never_requested(tmp_path, name, capsys):
    old = write_npm_lock(tmp_path / "old.json", {name: "1.0.0"}, resolved=False)
    new = write_npm_lock(tmp_path / "new.json", {name: "1.0.1"}, resolved=False)
    fake = Registry()
    assert run("diff", old, new, fetch=fake) == 2
    assert fake.asked == []
    assert "not a valid npm package name" in capsys.readouterr().out


@pytest.mark.parametrize("name", HOSTILE)
def test_hostile_names_with_resolved_are_never_requested_nor_fine(tmp_path, name):
    """A tarball URL that matches the hostile name gets as far as URL validation (an error);
    any other is not checked. Neither is requested, and neither passes --fail-on unchecked."""
    old = write_npm_lock(tmp_path / "old.json", {name: "1.0.0"})
    new = write_npm_lock(tmp_path / "new.json", {name: "1.0.1"})
    fake = Registry()
    assert run("diff", old, new, "--fail-on", "unchecked", fetch=fake) in (1, 2)
    assert fake.asked == []


def test_hostile_version_in_a_lockfile_is_an_error(tmp_path):
    old = write_npm_lock(tmp_path / "old.json", {"a": "1.0.0"}, resolved=False)
    new = write_npm_lock(tmp_path / "new.json", {"a": "1.0.0/../../../x"}, resolved=False)
    fake = Registry()
    assert run("diff", old, new, fetch=fake) == 2
    assert fake.urls == [npm_url("a", "1.0.0")]


def test_hostile_pypi_file_name_is_an_error(tmp_path):
    old = write_uv_lock(tmp_path / "old.lock", {"a": ("1.0", ["a-1.0.tar.gz"])})
    new = write_uv_lock(tmp_path / "new.lock", {"a": ("1.1", ["..%2F..%2Fadmin"])})
    fake = Registry()
    assert run("diff", old, new, fetch=fake) == 2
    assert fake.urls == [pypi_url("a", "1.0", "a-1.0.tar.gz")]


def test_control_characters_are_never_printed(tmp_path, capsys):
    old = write_npm_lock(tmp_path / "old.json", {"evil\x1b[2J": "1.0.0"})
    new = write_npm_lock(tmp_path / "new.json", {"evil\x1b[2J": "1.0.1"})
    assert run("diff", old, new) == 2
    out = capsys.readouterr().out
    assert "\x1b" not in out and "evil?[2J" in out


def test_publisher_from_the_registry_is_printed_without_control_characters(npm_pair, capsys):
    fake = Registry()
    fake.npm("example-http-client", "2.4.1")
    fake.npm("example-http-client", "2.4.2", npm_body(repository="https://x.example/\x1b]0;hi\x07"))
    run("diff", *npm_pair, fetch=fake)
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\x07" not in out


def test_timeout_reaches_the_default_fetcher(npm_pair, monkeypatch):
    seen = []

    def fetch(url, accept, timeout):
        seen.append(timeout)
        return 404, b""

    monkeypatch.setattr(registry, "http_fetch", fetch)
    assert main(["diff", *map(str, npm_pair), "--timeout", "2.5"]) == 0
    assert set(seen) == {2.5}


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "soon"])
def test_timeout_must_be_positive(value, npm_pair):
    with pytest.raises(SystemExit) as exc:
        run("diff", *npm_pair, "--timeout", value)
    assert exc.value.code == 2


@pytest.mark.parametrize(
    "args",
    [["diff"], ["diff", "one.json"], ["diff", "a", "b", "c"], ["diff", "a", "b", "--fail-on", "x"]],
)
def test_usage_errors_exit_two(args):
    with pytest.raises(SystemExit) as exc:
        main(args, fetch=Registry())
    assert exc.value.code == 2


def test_lockfile_errors_exit_two_before_any_request(tmp_path, capsys):
    good = write_npm_lock(tmp_path / "package-lock.json", {"a": "1.0.0"})
    (tmp_path / "bad.json").write_text('{"lockfileVersion": 1}')
    (tmp_path / "latin1.json").write_bytes(b'{"name": "\xe9"}')
    fake = Registry()
    for old, message in [
        (tmp_path / "missing.json", "No such file"),
        (tmp_path / "bad.json", "bad.json: only lockfileVersion 2 and 3"),
        (tmp_path / "latin1.json", "latin1.json is not UTF-8"),
        (FIXTURES / "uv.lock", "are different kinds of lockfile"),
    ]:
        assert run("diff", old, good, fetch=fake) == 2
        assert message in capsys.readouterr().err
    assert fake.asked == []


# --git


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A git repository with a committed package-lock.json, as the working folder."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for key in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{key}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{key}_EMAIL", "test@example.invalid")
    git(tmp_path, "init", "-q", "-b", "main")
    write_npm_lock(tmp_path / "package-lock.json", {"example-http-client": "2.4.1"})
    git(tmp_path, "add", "package-lock.json")
    git(tmp_path, "commit", "-q", "-m", "lock")
    write_npm_lock(tmp_path / "package-lock.json", {"example-http-client": "2.4.2"})
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_git_compares_the_working_lockfile_with_a_revision(repo, capsys):
    fake = Registry()
    fake.npm("example-http-client", "2.4.1")
    assert run("diff", "--git", "HEAD", "--fail-on", "downgrade", fetch=fake) == 1
    out = capsys.readouterr().out
    assert out.startswith("package-lock.json: 1 changed package\n")
    assert "downgrade    example-http-client  2.4.1 -> 2.4.2  provenance yes -> no" in out


def test_git_lockfile_in_a_subfolder_named_from_elsewhere(repo, tmp_path, monkeypatch):
    (repo / "web").mkdir()
    (repo / "package-lock.json").rename(repo / "web" / "package-lock.json")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "move")
    write_npm_lock(repo / "web" / "package-lock.json", {"example-http-client": "2.4.3"})
    monkeypatch.chdir(tmp_path.parent)
    fake = Registry()
    fake.npm("example-http-client", "2.4.2")
    assert run("diff", "--git", "HEAD", repo / "web" / "package-lock.json", fetch=fake) == 0
    assert npm_url("example-http-client", "2.4.2") in fake.urls


def test_git_lockfile_new_since_the_revision_is_noted(repo, capsys):
    write_uv_lock(repo / "uv.lock", {"demo-sdk": ("0.9.0", ["demo_sdk-0.9.0.tar.gz"])})
    fake = Registry()
    assert run("diff", "--git", "HEAD", fetch=fake) == 0
    out = capsys.readouterr().out
    assert (
        "uv.lock: 0 changed packages\n  uv.lock is not in HEAD, so there is nothing to compare"
        in out
    )
    assert "1 lockfile with nothing to compare." in out
    assert pypi_url("demo-sdk", "0.9.0", "demo_sdk-0.9.0.tar.gz") not in fake.urls
    assert run("diff", "--git", "HEAD", "--fail-on", "unchecked", fetch=fake) == 1


@pytest.mark.parametrize("ref", ["no-such-branch", "HEAD:package-lock.json", "HEAD~5"])
def test_git_unknown_revision_exits_two(repo, ref, capsys):
    assert run("diff", "--git", ref) == 2
    assert "is not a commit" in capsys.readouterr().err


@pytest.mark.parametrize("ref", ["--output=/tmp/x", "-p", "", "HEAD\n"])
def test_git_revision_cannot_be_an_option(repo, ref):
    with pytest.raises(SystemExit) as exc:
        run("diff", f"--git={ref}")
    assert exc.value.code == 2


def test_git_outside_a_repository_exits_two(tmp_path, monkeypatch, capsys):
    write_npm_lock(tmp_path / "package-lock.json", {"a": "1.0.0"})
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    monkeypatch.chdir(tmp_path)
    assert run("diff", "--git", "HEAD") == 2
    assert "not a commit" in capsys.readouterr().err


def test_git_no_lockfile_here_exits_two(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert run("diff", "--git", "HEAD") == 2
    assert "no npm, uv or Poetry lockfile here" in capsys.readouterr().err


def test_git_only_from_absolute_path_entries(repo, monkeypatch, capsys):
    fake_bin = repo / "bin"
    fake_bin.mkdir()
    (fake_bin / "git").write_text("#!/bin/sh\necho planted > planted.txt\n")
    (fake_bin / "git").chmod(0o755)
    monkeypatch.setenv("PATH", "bin")  # relative entries only
    assert run("diff", "--git", "HEAD") == 2
    assert "git was not found on PATH" in capsys.readouterr().err
    assert not (repo / "planted.txt").exists()


def test_not_checked_packages_are_counted_and_can_fail_the_run(tmp_path, capsys):
    old = write_npm_lock(tmp_path / "old.json", {"example-http-client": "2.4.1"})
    data = json.loads(old.read_text())
    # The entry claims 2.4.2 but its tarball is another package's.
    data["packages"]["node_modules/example-http-client"] = {
        "version": "2.4.2",
        "resolved": "https://registry.npmjs.org/other-pkg/-/other-pkg-9.9.9.tgz",
    }
    new = tmp_path / "new.json"
    new.write_text(json.dumps(data))
    fake = Registry()
    assert run("diff", old, new, fetch=fake) == 0
    assert run("diff", old, new, "--fail-on", "downgrade", fetch=fake) == 0
    assert run("diff", old, new, "--fail-on", "unchecked", fetch=fake) == 1
    assert run("diff", old, new, "--json", fetch=fake) == 0
    assert fake.asked == []
    out = capsys.readouterr().out
    line = "  not checked  example-http-client  (resolved URL does not match its name and version)"
    assert line in out
    assert "No registry package changed version. 1 package not checked." in out
    report = json.loads(out[out.index("{") :])
    assert report["not_checked"] == 1
    assert report["lockfiles"][0]["not_checked"] == [
        {
            "name": "example-http-client",
            "reason": "resolved URL does not match its name and version",
        }
    ]


def test_same_version_with_a_different_file_is_reported(tmp_path, capsys):
    old = write_npm_lock(tmp_path / "old.json", {"example-http-client": "2.4.1"})
    data = json.loads(old.read_text())
    data["packages"]["node_modules/example-http-client"]["integrity"] = "sha512-" + "A" * 86 + "=="
    old.write_text(json.dumps(data))
    data["packages"]["node_modules/example-http-client"]["integrity"] = "sha512-" + "B" * 86 + "=="
    new = tmp_path / "new.json"
    new.write_text(json.dumps(data))
    assert run("diff", old, new, "--fail-on", "unchecked") == 1
    out = capsys.readouterr().out
    assert "  not checked  example-http-client  (2.4.1: same version, different file)" in out


def test_npm_shrinkwrap_is_checked_too(repo, capsys):
    write_npm_lock(repo / "npm-shrinkwrap.json", {"example-http-client": "2.4.0"})
    git(repo, "add", "npm-shrinkwrap.json")
    git(repo, "commit", "-q", "-m", "shrinkwrap")
    write_npm_lock(repo / "npm-shrinkwrap.json", {"example-http-client": "2.4.3"})
    fake = Registry()
    fake.npm("example-http-client", "2.4.0")
    assert run("diff", "--git", "HEAD", "--fail-on", "downgrade", fetch=fake) == 1
    assert "npm-shrinkwrap.json: 1 changed package" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("missing", "message"),
    [
        ("HEAD:package-lock.json", "git show failed for package-lock.json at HEAD"),
        ("HEAD^{tree}", "git ls-tree failed for package-lock.json at HEAD"),
    ],
)
def test_git_failure_reading_the_old_lockfile_is_an_error_not_absent(
    repo, missing, message, capsys
):
    """As in a partial clone whose remote cannot be reached: the object is not there."""
    sha = subprocess.run(
        ["git", "rev-parse", missing], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()
    (repo / ".git" / "objects" / sha[:2] / sha[2:]).unlink()
    assert run("diff", "--git", "HEAD", "--fail-on", "downgrade") == 2
    captured = capsys.readouterr()
    assert message in captured.err
    assert "nothing to compare" not in captured.out


def test_errors_never_print_control_characters(tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"lockfileVersion": 3, "packages": {"node_modules/\x1b[2Jx": 1}}))
    assert run("diff", bad, bad) == 2
    err = capsys.readouterr().err
    assert "\x1b" not in err and "?[2Jx is not an object" in err


def test_output_that_cannot_encode_a_name_does_not_crash(tmp_path, monkeypatch):
    old = write_npm_lock(tmp_path / "old.json", {"ünïcode": "1.0.0"})
    new = write_npm_lock(tmp_path / "new.json", {"ünïcode": "1.0.1"})
    out = io.TextIOWrapper(io.BytesIO(), encoding="ascii")
    monkeypatch.setattr("sys.stdout", out)
    assert run("diff", old, new) == 2
    out.seek(0)
    assert "?n?code" in out.read()


def test_lockfiles_with_the_same_version_and_different_files_are_looked_up_apart(repo, capsys):
    """Two lockfiles in one run can lock one version with different files."""
    for folder in ("api", "web"):
        (repo / folder).mkdir()
        write_uv_lock(repo / folder / "uv.lock", {"demo-sdk": ("1.0.0", ["demo_sdk-1.0.0.tar.gz"])})
    git(repo, "add", "api", "web")
    git(repo, "commit", "-q", "-m", "two projects")
    wheel = "demo_sdk-1.1.0-py3-none-any.whl"
    write_uv_lock(
        repo / "api" / "uv.lock", {"demo-sdk": ("1.1.0", ["demo_sdk-1.1.0.tar.gz", wheel])}
    )
    write_uv_lock(repo / "web" / "uv.lock", {"demo-sdk": ("1.1.0", ["demo_sdk-1.1.0.tar.gz"])})
    fake = Registry()
    for version in ("1.0.0", "1.1.0"):
        fake.pypi("demo-sdk", version, f"demo_sdk-{version}.tar.gz")
    lockfiles = ("api/uv.lock", "web/uv.lock")
    assert run("diff", "--git", "HEAD", *lockfiles, "--fail-on", "downgrade", fetch=fake) == 1
    out = capsys.readouterr().out
    assert (
        "api/uv.lock: 1 changed package\n  downgrade    demo-sdk  1.0.0 -> 1.1.0  provenance yes -> partial (1/2 files)"
        in out
    )
    assert (
        "web/uv.lock: 1 changed package\n  same         demo-sdk  1.0.0 -> 1.1.0  provenance yes -> yes"
        in out
    )


def test_markdown_summary(npm_pair, capsys):
    fake = Registry()
    fake.npm("example-http-client", "2.4.1")
    fake.answers[npm_url("tiny-glob-lite", "1.1.0")] = RegistryError("timed out")
    assert run("diff", *npm_pair, "--markdown", fetch=fake) == 2
    assert capsys.readouterr().out.splitlines() == [
        "## trustgate",
        "",
        "Checked 1 of 2 changed packages: 1 provenance downgrade, 0 publisher changes.",
        "",
        f"### `{npm_pair[1]}`",
        "",
        "| Status | Package | Version | Provenance |",
        "| --- | --- | --- | --- |",
        "| downgrade | `example-http-client` | `2.4.1` → `2.4.2` | yes → no |",
        "| error | `tiny-glob-lite` | `1.0.3` → `1.1.0` | `could not check 1.1.0: timed out` |",
    ]


def test_markdown_publisher_change_and_exit_codes(npm_pair, capsys):
    fake = Registry()
    fake.npm("example-http-client", "2.4.1")
    fake.npm("example-http-client", "2.4.2", npm_body(workflow=".github/workflows/other.yml"))
    assert run("diff", *npm_pair, "--markdown", "--fail-on", "publisher", fetch=fake) == 1
    row = next(line for line in capsys.readouterr().out.splitlines() if "| publisher |" in line)
    assert row.endswith(
        f"| yes → yes<br>was `{PUBLISHER}`"
        "<br>now `https://github.com/example-org/example-http-client .github/workflows/other.yml` |"
    )


def test_markdown_cannot_be_broken_by_names_from_a_lockfile(tmp_path, capsys):
    name = "x|y`<img src=z>[a](https://evil.example)\x1b"
    old = write_npm_lock(tmp_path / "old.json", {name: "1.0.0"})
    new = write_npm_lock(tmp_path / "new.json", {name: "1.0.1"})
    run("diff", old, new, "--markdown")
    rows = [line for line in capsys.readouterr().out.splitlines() if line.startswith("| ")]
    assert rows[-1].startswith("| error | `x\\|y'<img src=z>[a](https://evil.example)?` |")
    assert all(line.count("|") - line.count("\\|") == 5 for line in rows)


def test_markdown_note_and_no_changes(repo, capsys):
    write_uv_lock(repo / "uv.lock", {"demo-sdk": ("0.9.0", ["demo_sdk-0.9.0.tar.gz"])})
    write_npm_lock(repo / "package-lock.json", {"example-http-client": "2.4.1"})
    assert run("diff", "--git", "HEAD", "--markdown") == 0
    out = capsys.readouterr().out
    assert "### `package-lock.json`\n\nNo changed packages." in out
    assert "### `uv.lock`\n\n`uv.lock is not in HEAD, so there is nothing to compare`\n\n" in out


def test_json_and_markdown_are_exclusive(npm_pair):
    with pytest.raises(SystemExit) as exc:
        run("diff", *npm_pair, "--json", "--markdown")
    assert exc.value.code == 2


def test_markdown_shows_why_a_mirror_package_was_not_checked(tmp_path, capsys):
    corp = "https://npm.corp.example/"
    old = write_npm_lock(tmp_path / "old.json", {"corp-lib": "1.0.0"}, registry=corp)
    new = write_npm_lock(tmp_path / "new.json", {"corp-lib": "1.1.0"}, registry=corp)
    assert run("diff", old, new, "--npm-registry", corp, "--markdown") == 0
    out = capsys.readouterr().out
    assert "Checked 0 of 1 changed package: 0 provenance downgrades, 0 publisher changes." in out
    assert (
        "| not checked | `corp-lib` | `1.0.0` → `1.1.0` | `could not check 1.0.0: "
        "npm.corp.example answered 404, and may not serve provenance at all` |"
    ) in out


def test_markdown_shows_new_files_and_a_publisher_change_with_a_downgrade(tmp_path, capsys):
    old = write_uv_lock(tmp_path / "old.lock", {"demo-sdk": ("1.0.0", ["demo_sdk-1.0.0.tar.gz"])})
    wheel = "demo_sdk-1.0.0-py3-none-any.whl"
    new = write_uv_lock(
        tmp_path / "uv.lock",
        {"demo-sdk": ("1.0.0", ["demo_sdk-1.0.0.tar.gz", wheel, "demo_sdk-1.0.0.zip"])},
    )
    fake = Registry()
    fake.pypi("demo-sdk", "1.0.0", "demo_sdk-1.0.0.tar.gz")
    fake.pypi("demo-sdk", "1.0.0", wheel, pypi_body(repository="fork/demo-sdk"))
    assert run("diff", old, new, "--markdown", "--fail-on", "publisher", fetch=fake) == 1
    row = next(line for line in capsys.readouterr().out.splitlines() if "`demo-sdk`" in line)
    assert row == (
        "| downgrade | `demo-sdk` | `1.0.0` → `1.0.0`, 2 new files | yes → partial (1/2 files)"
        "<br>was `GitHub example-org/demo-sdk release.yml`"
        "<br>now `GitHub fork/demo-sdk release.yml` |"
    )


ALLOW = "# packages that publish some releases from a laptop\n\nexample-http-client  # see #12\n"


def test_allowed_downgrade_is_listed_but_does_not_fail(npm_pair, tmp_path, capsys):
    allow = tmp_path / "allow.txt"
    allow.write_text(ALLOW)
    fake = Registry()
    fake.npm("example-http-client", "2.4.1")
    fake.npm("tiny-glob-lite", "1.0.3")
    args = ("diff", *npm_pair, "--allow", allow, "--fail-on", "downgrade")
    assert run(*args, fetch=fake) == 1  # tiny-glob-lite is not listed
    out = capsys.readouterr().out
    assert "  allowed      example-http-client  2.4.1 -> 2.4.2  provenance yes -> no" in out
    assert "  downgrade    tiny-glob-lite       1.0.3 -> 1.1.0  provenance yes -> no" in out
    assert "1 provenance downgrade, 0 publisher changes, 1 allowed downgrade." in out
    allow.write_text(ALLOW + "tiny-glob-lite\n")
    assert run(*args, fetch=fake) == 0
    capsys.readouterr()
    assert run("diff", *npm_pair, "--allow", allow, "--json", fetch=fake) == 0
    report = json.loads(capsys.readouterr().out)
    assert (report["downgrades"], report["allowed_downgrades"]) == (0, 2)
    assert {p["status"] for p in report["lockfiles"][0]["packages"]} == {"allowed"}


def test_allow_does_not_cover_publisher_changes(npm_pair, tmp_path):
    allow = tmp_path / "allow.txt"
    allow.write_text(ALLOW)
    fake = Registry()
    fake.npm("example-http-client", "2.4.1")
    fake.npm("example-http-client", "2.4.2", npm_body(repository="https://github.com/x/y"))
    assert run("diff", *npm_pair, "--allow", allow, "--fail-on", "publisher", fetch=fake) == 1


def test_allow_matches_python_names_as_pep_503_does(tmp_path, capsys):
    old = write_uv_lock(tmp_path / "old.lock", {"demo-sdk": ("0.9.0", ["demo_sdk-0.9.0.tar.gz"])})
    new = write_uv_lock(tmp_path / "uv.lock", {"demo-sdk": ("1.0.0", ["demo_sdk-1.0.0.tar.gz"])})
    allow = tmp_path / "allow.txt"
    allow.write_text("Demo_SDK\n")
    fake = Registry()
    fake.pypi("demo-sdk", "0.9.0", "demo_sdk-0.9.0.tar.gz")
    assert run("diff", old, new, "--allow", allow, "--fail-on", "downgrade", fetch=fake) == 0
    assert "  allowed" in capsys.readouterr().out


def test_allow_npm_names_are_exact(npm_pair, tmp_path):
    allow = tmp_path / "allow.txt"
    allow.write_text("Example-HTTP-Client\nexample.http.client\n")
    fake = Registry()
    fake.npm("example-http-client", "2.4.1")
    assert run("diff", *npm_pair, "--allow", allow, "--fail-on", "downgrade", fetch=fake) == 1


@pytest.mark.parametrize("line", ["../x", "a b", "@scope/a/b", "x%2Fy"])
def test_allow_file_with_a_bad_name_exits_two(npm_pair, tmp_path, line, capsys):
    allow = tmp_path / "allow.txt"
    allow.write_text(f"ok-name\n{line}\n")
    fake = Registry()
    assert run("diff", *npm_pair, "--allow", allow, fetch=fake) == 2
    assert f"{allow}:2: not a package name" in capsys.readouterr().err
    assert fake.asked == []


def test_allow_missing_file_exits_two(npm_pair, tmp_path, capsys):
    assert run("diff", *npm_pair, "--allow", tmp_path / "missing.txt") == 2
    assert "No such file" in capsys.readouterr().err


def test_allow_is_read_at_the_git_revision(repo, capsys):
    """A change cannot allow its own downgrade: the list in the working tree is not used."""
    fake = Registry()
    fake.npm("example-http-client", "2.4.1")
    (repo / "allow.txt").write_text("example-http-client\n")
    args = ("diff", "--git", "HEAD", "--allow", "allow.txt", "--fail-on", "downgrade")
    assert run(*args, fetch=fake) == 1
    assert "allow.txt is not in HEAD, so nothing is allowed" in capsys.readouterr().err
    git(repo, "add", "allow.txt")
    git(repo, "commit", "-q", "-m", "allow")
    (repo / "allow.txt").write_text("# emptied in the working tree\n")
    assert run(*args, fetch=fake) == 0
    assert "  allowed" in capsys.readouterr().out


def test_allow_never_hides_a_publisher_change(tmp_path, capsys):
    """An allowed package whose attested file now comes from another repository."""
    old = write_uv_lock(tmp_path / "old.lock", {"demo-sdk": ("0.9.0", ["demo_sdk-0.9.0.tar.gz"])})
    files = ["demo_sdk-1.0.0.tar.gz", "demo_sdk-1.0.0-py3-none-any.whl"]
    new = write_uv_lock(tmp_path / "uv.lock", {"demo-sdk": ("1.0.0", files)})
    allow = tmp_path / "allow.txt"
    allow.write_text("demo-sdk\n")
    fake = Registry()
    fake.pypi("demo-sdk", "0.9.0", "demo_sdk-0.9.0.tar.gz")
    fake.pypi("demo-sdk", "1.0.0", files[0], pypi_body(repository="fork/demo-sdk"))
    args = ("diff", old, new, "--allow", allow)
    assert run(*args, "--fail-on", "publisher", fetch=fake) == 1
    assert run(*args, "--fail-on", "downgrade", fetch=fake) == 0
    out = capsys.readouterr().out
    assert "  publisher    demo-sdk  0.9.0 -> 1.0.0  provenance yes -> partial (1/2 files)" in out
    assert "now GitHub fork/demo-sdk release.yml" in out


def test_poetry_lock_downgrade(tmp_path, capsys):
    old = FIXTURES / "poetry.lock"
    new = tmp_path / "poetry.lock"
    new.write_text(
        old.read_text()
        .replace("demo_sdk-0.9.0", "demo_sdk-1.0.0")
        .replace('version = "0.9.0"', 'version = "1.0.0"')
    )
    fake = Registry()
    fake.pypi("demo-sdk", "0.9.0", "demo_sdk-0.9.0-py3-none-any.whl")
    fake.pypi("demo-sdk", "0.9.0", "demo_sdk-0.9.0.tar.gz")
    assert run("diff", old, new, "--fail-on", "downgrade", fetch=fake) == 1
    assert (
        "  downgrade    demo-sdk  0.9.0 -> 1.0.0  provenance yes -> no" in capsys.readouterr().out
    )
    assert fake.urls == sorted(
        pypi_url("demo-sdk", v, f"demo_sdk-{v}{ext}")
        for v in ("0.9.0", "1.0.0")
        for ext in ("-py3-none-any.whl", ".tar.gz")
    )


def test_poetry_lock_found_by_git(repo, capsys):
    (repo / "package-lock.json").unlink()
    (repo / "poetry.lock").write_text((FIXTURES / "poetry.lock").read_text())
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "poetry")
    text = (repo / "poetry.lock").read_text().replace("1111111111", "2222222222")
    (repo / "poetry.lock").write_text(text)
    assert run("diff", "--git", "HEAD", "--fail-on", "unchecked") == 1
    assert (
        "  not checked  demo-sdk  (0.9.0: same version, different file)" in capsys.readouterr().out
    )


def test_poetry_lock_file_added_to_a_locked_version(tmp_path, capsys):
    old = FIXTURES / "poetry.lock"
    wheel = "demo_sdk-0.9.0-cp313-cp313-manylinux_2_17_x86_64.whl"
    new = tmp_path / "poetry.lock"
    new.write_text(
        old.read_text().replace(
            '    {file = "demo_sdk-0.9.0.tar.gz"',
            f'    {{file = "{wheel}", hash = "sha256:{"2" * 64}"}},\n    {{file = "demo_sdk-0.9.0.tar.gz"',
        )
    )
    fake = Registry()
    fake.pypi("demo-sdk", "0.9.0", "demo_sdk-0.9.0-py3-none-any.whl")
    fake.pypi("demo-sdk", "0.9.0", "demo_sdk-0.9.0.tar.gz")
    assert run("diff", old, new, "--fail-on", "downgrade", fetch=fake) == 1
    out = capsys.readouterr().out
    assert "  downgrade    demo-sdk  0.9.0 -> 0.9.0, 1 new file  provenance yes -> no" in out
