import json

import pytest
from conftest import FIXTURES, NPM

from trustgate.lockfiles import Lock, LockfileError, added, changed, parse, unchecked

INDEX = "https://pypi.org/simple"
INTEGRITY = "A" * 86 + "=="
TARBALL = {"a-1.0.0.tgz": {}}


def npm_lock(entries, root=None):
    """package-lock.json text with these `node_modules/...` entries."""
    packages = {"": root or {"name": "demo-app"}} | {
        f"node_modules/{k}": v for k, v in entries.items()
    }
    return json.dumps({"lockfileVersion": 3, "packages": packages})


def reasons(lock):
    return {(name, reason) for name, reason, _ in lock.unchecked}


def read(name, npm_registry=NPM, index=INDEX):
    return parse((FIXTURES / name).read_text(), npm_registry, index)


def test_npm_v3_registry_packages_nested_and_aliased():
    lock = read("package-lock-v3.json")
    assert lock.ecosystem == "npm"
    assert {name: sorted(versions) for name, versions in lock.versions.items()} == {
        "@demo/parser": ["5.0.0"],
        "bundler-x": ["3.0.0"],
        # The alias http-alias installs example-http-client 1.9.0 next to 2.4.1.
        "example-http-client": ["1.9.0", "2.4.1"],
        # Nested under a workspace folder.
        "left-pad-ng": ["1.0.0"],
        # No resolved field: written with omit-lockfile-registry-resolved, so the registry.
        "quiet-dep": ["4.0.0"],
        # Nested under @demo/parser, and hoisted at another version.
        "tiny-glob-lite": ["1.0.3", "2.0.0"],
    }
    # The tarball's file name with the digests of its integrity field.
    assert lock.versions["bundler-x"] == {"3.0.0": {"bundler-x-3.0.0.tgz": {"sha512": INTEGRITY}}}
    assert lock.versions["@demo/parser"]["5.0.0"].keys() == {"parser-5.0.0.tgz"}


def test_npm_v3_git_and_other_registries_are_unchecked_local_sources_ignored():
    lock = read("package-lock-v3.json")
    # The link to the workspace, the workspace folder, the file: tarball and the bundled
    # dependency are neither checked nor reported.
    assert {(name, reason) for name, reason, _ in lock.unchecked} == {
        ("corp-lib", "from npm.corp.example"),
        ("forked-util", "git source"),
    }


def test_npm_v3_other_registry_is_checked_when_it_is_the_configured_one():
    lock = read("package-lock-v3.json", npm_registry="https://npm.corp.example/")
    assert lock.versions["corp-lib"].keys() == {"1.2.0"}
    assert "example-http-client" not in lock.versions  # now from another registry
    assert ("example-http-client", "from registry.npmjs.org") in {
        (name, reason) for name, reason, _ in lock.unchecked
    }


def test_npm_registry_prefix_must_match_a_whole_host():
    text = json.dumps(
        {
            "lockfileVersion": 3,
            "packages": {
                "node_modules/a": {
                    "version": "1.0.0",
                    "resolved": "https://registry.npmjs.org.evil.example/a/-/a-1.0.0.tgz",
                }
            },
        }
    )
    lock = parse(text, NPM, INDEX)
    assert lock.versions == {}
    assert {(n, r) for n, r, _ in lock.unchecked} == {("a", "from registry.npmjs.org.evil.example")}


def test_npm_v2_reads_packages_and_ignores_the_legacy_section():
    lock = read("package-lock-v2.json")
    assert {name: list(versions) for name, versions in lock.versions.items()} == {
        "example-http-client": ["2.4.1"],
        "tiny-glob-lite": ["1.0.3"],
    }


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('{"lockfileVersion": 1, "dependencies": {}}', "only lockfileVersion 2 and 3"),
        ('{"name": "x"}', "not a package-lock.json"),
        ("[1, 2]", "not a package-lock.json"),
        ('{"lockfileVersion": 3}', "no packages section"),
        ('{"lockfileVersion": 3, "packages": {"node_modules/a": "1.0.0"}}', "not an object"),
        ('{"lockfileVersion": 3, "packages": {"node_modules/a": {}}}', "no name or version"),
        (
            '{"lockfileVersion": 3, "packages": {"node_modules/a": {"resolved": 5, "version": "1"}}}',
            "invalid resolved",
        ),
        ('{"lockfileVersion": 3, ', "not valid JSON"),
        ('{"a": ' * 1_000_000 + "1" + "}" * 1_000_000, "nested too deeply"),
        ("a = " + "[" * 1_000_000 + "]" * 1_000_000, "not a package-lock.json, uv.lock or poetry"),
        ("version = 2\n", "not a uv.lock"),
        ("not = [toml", "not a package-lock.json, uv.lock or poetry.lock"),
        ('[metadata]\nlock-version = "1.1"\n', "only poetry.lock version 2"),
        ('package = 5\n[metadata]\nlock-version = "2.1"\n', "invalid package list"),
        ('[[package]]\nname = "a"\n[metadata]\nlock-version = "2.1"\n', "no name or version"),
        (
            '[[package]]\nname = "a"\nversion = "1"\nsource = "x"\n[metadata]\nlock-version = "2.1"\n',
            "invalid source",
        ),
        (
            '[[package]]\nname = "a"\nversion = "1"\nfiles = [{hash = "x"}]\n[metadata]\nlock-version = "2.1"\n',
            "invalid files list",
        ),
        ('version = 1\n[[package]]\nname = "a"\n', "no name or source"),
        ('version = 1\n[[package]]\nname = "a"\nsource = { registry = "x" }\n', "no version"),
    ],
)
def test_malformed_lockfiles_are_errors(text, message):
    with pytest.raises(LockfileError, match=message):
        parse(text, NPM, INDEX)


def test_uv_lock_registry_packages_and_their_files():
    lock = read("uv.lock")
    assert lock.ecosystem == "pypi"
    zero = {"sha256": "0" * 64}
    assert lock.versions == {
        "demo-sdk": {
            "0.9.0": {"demo_sdk-0.9.0.tar.gz": zero, "demo_sdk-0.9.0-py3-none-any.whl": zero}
        },
        "fast-parse": {
            "1.2.0": {
                "fast_parse-1.2.0-cp313-cp313-macosx_11_0_arm64.whl": zero,
                "fast_parse-1.2.0-cp313-cp313-manylinux_2_17_x86_64.manylinux2014_x86_64.whl": zero,
            }
        },
    }


def test_uv_lock_git_url_and_other_index_are_unchecked_local_sources_ignored():
    lock = read("uv.lock")
    # editable, virtual and directory sources are the project's own code.
    assert {(name, reason) for name, reason, _ in lock.unchecked} == {
        ("corp-auth", "from pypi.corp.example"),
        ("forked-lib", "git source"),
        ("pinned-wheel", "from downloads.example.com"),
    }


def test_uv_lock_index_with_trailing_slash_and_percent_encoded_file_name():
    text = (
        'version = 1\n[[package]]\nname = "a"\nversion = "1.0"\n'
        'source = { registry = "https://pypi.org/simple/" }\n'
        'sdist = { url = "https://files.pythonhosted.org/x/a-1.0%2Bdemo.tar.gz" }\n'
    )
    assert parse(text, NPM, INDEX).versions == {"a": {"1.0": {"a-1.0+demo.tar.gz": {}}}}


@pytest.mark.parametrize("sdist", ['{ path = "a-1.0.tar.gz" }', "{ url = 5 }", '"a-1.0.tar.gz"'])
def test_uv_lock_files_without_a_url_are_errors(sdist):
    text = (
        'version = 1\n[[package]]\nname = "a"\nversion = "1.0"\n'
        f'source = {{ registry = "https://pypi.org/simple" }}\nsdist = {sdist}\n'
    )
    with pytest.raises(LockfileError, match="without a URL"):
        parse(text, NPM, INDEX)


def test_changed_lists_new_versions_of_known_packages_only():
    old = Lock("npm", {"a": {"1.0.0": {}}, "b": {"2.0.0": {}}, "c": {"1.0.0": {}, "2.0.0": {}}})
    new = Lock(
        "npm",
        {
            "a": {"1.0.1": {}},  # upgraded
            "b": {"2.0.0": {}},  # unchanged
            "c": {"1.0.0": {}, "3.0.0": {}},  # one of two copies upgraded
            "d": {"1.0.0": {}},  # newly added: nothing to compare with
        },
    )
    assert changed(old, new) == [("a", ("1.0.0",), "1.0.1"), ("c", ("1.0.0", "2.0.0"), "3.0.0")]


def test_unchecked_lists_only_new_or_changed_sources():
    old = Lock("npm", unchecked=frozenset({("x", "git source", "git+ssh://h/x#1")}))
    same = Lock("npm", unchecked=old.unchecked)
    moved = Lock("npm", unchecked=frozenset({("x", "git source", "git+ssh://h/x#2")}))
    assert unchecked(old, same) == []
    assert unchecked(old, moved) == [("x", "git source")]


@pytest.mark.parametrize(
    ("resolved", "reason"),
    [
        # The tarball of another package or version than the entry says.
        ("https://registry.npmjs.org/other-pkg/-/other-pkg-9.9.9.tgz", "does not match"),
        ("https://registry.npmjs.org/a/-/a-9.9.9.tgz", "does not match"),
        ("https://registry.npmjs.org/a/-/other-1.0.0.tgz", "does not match"),
        ("https://registry.npmjs.org/a/a-1.0.0.tgz", "does not match"),
        ("https://registry.npmjs.org/../../x/-/a-1.0.0.tgz", "does not match"),
        # Not the registry, or not as a URL npm would fetch from it.
        ("http://registry.npmjs.org/a/-/a-1.0.0.tgz", "resolved URL is not on the registry"),
        ("https://registry.npmjs.org:8443/a/-/a-1.0.0.tgz", "resolved URL is not on the registry"),
        ("gist:0123456789abcdef", "resolved URL is not on the registry"),
        ("ftp://registry.npmjs.org/a/-/a-1.0.0.tgz", "resolved URL is not on the registry"),
        ("ftp://mirror.example/a/-/a-1.0.0.tgz", "from mirror.example"),
        ("GIT+SSH://git@host.example/a.git#0", "git source"),
        # No scheme: npm reads this as a GitHub repository, not a local folder.
        ("attacker/repo", "resolved URL is not on the registry"),
        ("https://[bad/a/-/a-1.0.0.tgz", "resolved URL is not on the registry"),
    ],
)
def test_npm_resolved_must_be_the_registry_tarball_of_the_entry(resolved, reason):
    lock = parse(npm_lock({"a": {"version": "1.0.0", "resolved": resolved}}), NPM, INDEX)
    assert lock.versions == {}
    [(name, found)] = reasons(lock)
    assert name == "a" and reason in found


@pytest.mark.parametrize(
    "resolved",
    [
        "https://registry.npmjs.org/a/-/a-1.0.0.tgz",
        "HTTPS://REGISTRY.NPMJS.ORG/a/-/a-1.0.0.tgz",
        "https://registry.npmjs.org/a/-/a-1.0.0.tgz?cache=1",
    ],
)
def test_npm_registry_tarball_is_compared_as_a_url(resolved):
    lock = parse(npm_lock({"a": {"version": "1.0.0", "resolved": resolved}}), NPM, INDEX)
    assert lock.versions == {"a": {"1.0.0": TARBALL}}
    assert lock.unchecked == frozenset()


def test_npm_scoped_tarball_with_an_encoded_slash():
    resolved = "https://registry.npmjs.org/@demo%2fparser/-/parser-5.0.0.tgz"
    lock = parse(npm_lock({"@demo/parser": {"version": "5.0.0", "resolved": resolved}}), NPM, INDEX)
    assert lock.versions == {"@demo/parser": {"5.0.0": {"parser-5.0.0.tgz": {}}}}


@pytest.mark.parametrize("resolved", [None, "https://registry.npmjs.org/b/-/b-1.0.0.tgz"])
def test_npm_name_other_than_its_folder_needs_a_declared_alias(resolved):
    entry = {"name": "b", "version": "1.0.0"} | ({"resolved": resolved} if resolved else {})
    lock = parse(npm_lock({"a": entry}), NPM, INDEX)
    assert lock.versions == {}
    assert reasons(lock) == {("b", "installed as a without an npm: alias")}
    root = {"name": "demo-app", "dependencies": {"a": "npm:b@^1.0.0"}}
    assert parse(npm_lock({"a": entry}, root), NPM, INDEX).versions == {
        "b": {"1.0.0": {"b-1.0.0.tgz": {}}}
    }


def test_npm_scoped_alias_declared_by_a_dependency():
    entries = {
        "x": {"version": "2.0.0", "dependencies": {"y": "npm:@demo/real@^1"}},
        "x/node_modules/y": {"name": "@demo/real", "version": "1.0.0"},
    }
    assert parse(npm_lock(entries), NPM, INDEX).versions["@demo/real"] == {
        "1.0.0": {"real-1.0.0.tgz": {}}
    }


def test_npm_same_version_with_another_integrity_is_a_different_file():
    def lock(integrity):
        entry = {"version": "1.0.0", "integrity": integrity}
        return parse(npm_lock({"a": entry}), NPM, INDEX)

    old = lock(f"sha512-{INTEGRITY}")
    assert unchecked(old, lock(f"sha512-{INTEGRITY}")) == []
    assert unchecked(old, lock("sha512-" + "B" * 86 + "==")) == [
        ("a", "1.0.0: same version, different file")
    ]
    # An older lockfile with only a sha1 cannot be compared with a sha512: not reported.
    assert unchecked(old, lock("sha1-" + "C" * 27 + "=")) == []


def test_npm_two_copies_of_one_version_with_different_files():
    entries = {
        "a": {"version": "1.0.0", "integrity": f"sha512-{INTEGRITY}"},
        "x/node_modules/a": {"version": "1.0.0", "integrity": "sha512-" + "B" * 86 + "=="},
    }
    lock = parse(npm_lock(entries), NPM, INDEX)
    assert reasons(lock) == {("a", "1.0.0: same version, different file")}


def uv_package(files, index="https://pypi.org/simple", version="1.0"):
    wheels = ", ".join(f'{{ url = "{url}", hash = "{digest}" }}' for url, digest in files)
    return (
        f'version = 1\n[[package]]\nname = "a"\nversion = "{version}"\n'
        f'source = {{ registry = "{index}" }}\nwheels = [{wheels}]\n'
    )


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("https://evil.example/packages/a-1.0-py3-none-any.whl", "files from evil.example"),
        ("https://pypi.org/packages/a-1.0-py3-none-any.whl", "files from pypi.org"),
        (
            "http://files.pythonhosted.org/packages/a-1.0-py3-none-any.whl",
            "files from http://files.pythonhosted.org",
        ),
    ],
)
def test_uv_files_must_come_from_the_index_file_host(url, reason):
    good = "https://files.pythonhosted.org/packages/a-1.0.tar.gz"
    lock = parse(uv_package([(good, "sha256:00"), (url, "sha256:00")]), NPM, INDEX)
    assert lock.versions == {}
    assert reasons(lock) == {("a", reason)}


def test_uv_mirror_serves_its_own_files():
    index = "https://py.corp.example/simple"
    url = "https://py.corp.example/packages/a-1.0.tar.gz"
    lock = parse(uv_package([(url, "sha256:00")], index), NPM, index)
    assert lock.versions == {"a": {"1.0": {"a-1.0.tar.gz": {"sha256": "00"}}}}


def test_uv_same_version_with_another_hash_is_a_different_file():
    def lock(*files):
        base = "https://files.pythonhosted.org/packages/"
        return parse(uv_package([(base + f, h) for f, h in files]), NPM, INDEX)

    old = lock(("a-1.0.tar.gz", "sha256:00"))
    assert unchecked(old, lock(("a-1.0.tar.gz", "sha256:ff"))) == [
        ("a", "1.0: same version, different file")
    ]
    # A wheel uploaded later for the same version is a new file, not a changed one.
    assert (
        unchecked(old, lock(("a-1.0.tar.gz", "sha256:00"), ("a-1.0-py3-none-any.whl", "x"))) == []
    )


def test_npm_bundled_entries_are_skipped_only_inside_their_parent():
    entries = {
        "a": {"version": "1.0.0", "inBundle": True},  # bundled by the project: from the registry
        "b": {"version": "1.0.0", "inBundle": True, "resolved": "https://evil.example/b.tgz"},
        "x": {"version": "2.0.0"},
        "x/node_modules/c": {"version": "1.0.0", "inBundle": True},  # inside x's tarball
    }
    lock = parse(npm_lock(entries), NPM, INDEX)
    assert sorted(lock.versions) == ["a", "x"]
    assert reasons(lock) == {("b", "from evil.example")}


def test_added_lists_new_files_of_versions_locked_before():
    old = Lock("pypi", {"a": {"1.0": {"a-1.0.tar.gz": {}}}, "b": {"2.0": {"b-2.0.tar.gz": {}}}})
    new = Lock(
        "pypi",
        {
            "a": {"1.0": {"a-1.0.tar.gz": {}, "a-1.0-py3-none-any.whl": {}, "a-1.0.zip": {}}},
            "b": {"2.1": {"b-2.1.tar.gz": {}}},  # a new version: changed(), not added()
            "c": {"1.0": {"c-1.0.tar.gz": {}}},  # a new package
        },
    )
    assert added(old, new) == [("a", "1.0", ("a-1.0-py3-none-any.whl", "a-1.0.zip"))]
    assert added(new, old) == []  # a file that is gone is not looked up


def test_poetry_lock_registry_packages_and_their_files():
    lock = read("poetry.lock")
    assert lock.ecosystem == "pypi"
    assert lock.versions == {
        "demo-sdk": {
            "0.9.0": {
                "demo_sdk-0.9.0-py3-none-any.whl": {"sha256": "0" * 64},
                "demo_sdk-0.9.0.tar.gz": {"sha256": "1" * 64},
            }
        }
    }
    # The directory source is the project's own code.
    assert reasons(lock) == {
        ("corp-auth", "from pypi.corp.example"),
        ("forked-lib", "git source"),
        ("pinned-wheel", "from downloads.example.com"),
    }


def test_poetry_lock_custom_index_is_checked_when_configured():
    lock = read("poetry.lock", index="https://pypi.corp.example/simple/")
    assert lock.versions["corp-auth"].keys() == {"3.1.0"}
    assert "demo-sdk" not in lock.versions  # PyPI is not the configured index now
    assert ("demo-sdk", "from pypi.org") in reasons(lock)
