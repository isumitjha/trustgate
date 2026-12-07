import base64
import json
import threading
from pathlib import Path
from urllib.parse import quote

FIXTURES = Path(__file__).with_name("fixtures")
NPM = "https://registry.npmjs.org/"
PYPI = "https://pypi.org/"


def npm_url(name, version, registry=NPM):
    return f"{registry}-/npm/v1/attestations/{quote(name, safe='@')}@{version}"


def pypi_url(name, version, filename, base=PYPI):
    return f"{base}integrity/{name}/{version}/{filename}/provenance"


def npm_body(
    repository="https://github.com/example-org/example-http-client",
    workflow=".github/workflows/release.yml",
    slsa=True,
):
    """The recorded shape of npm's attestations answer: npm's publish attestation, then the SLSA
    provenance statement with the repository and workflow that built the package."""
    data = json.loads((FIXTURES / "npm-attestations.json").read_text())
    if not slsa:
        del data["attestations"][1]
        return json.dumps(data).encode()
    envelope = data["attestations"][1]["bundle"]["dsseEnvelope"]
    statement = json.loads(base64.b64decode(envelope["payload"]))
    statement["predicate"]["buildDefinition"]["externalParameters"]["workflow"].update(
        repository=repository, path=workflow
    )
    envelope["payload"] = base64.b64encode(json.dumps(statement).encode()).decode()
    return json.dumps(data).encode()


def pypi_body(repository="example-org/demo-sdk", workflow="release.yml"):
    """The recorded shape of PyPI's Integrity API answer for one file."""
    data = json.loads((FIXTURES / "pypi-provenance.json").read_text())
    data["attestation_bundles"][0]["publisher"].update(repository=repository, workflow=workflow)
    return json.dumps(data).encode()


class Registry:
    """Stands in for both registries. Answers by URL, 404 (no provenance) for anything not set
    up, and records every request. An answer can be an exception to raise instead."""

    def __init__(self):
        self.answers = {}
        self.asked = []
        self._lock = threading.Lock()

    def __call__(self, url, accept):
        with self._lock:
            self.asked.append((url, accept))
        answer = self.answers.get(url, (404, b'{"error":"Not found"}'))
        if isinstance(answer, Exception):
            raise answer
        return answer

    def npm(self, name, version, body=None, status=200, registry=NPM):
        self.answers[npm_url(name, version, registry)] = (status, body or npm_body())

    def pypi(self, name, version, filename, body=None, status=200):
        self.answers[pypi_url(name, version, filename)] = (status, body or pypi_body())

    @property
    def urls(self):
        return sorted(url for url, _ in self.asked)


def write_npm_lock(path, packages, registry=NPM, resolved=True):
    """A lockfileVersion 3 file with each `name: version` installed at the top level."""
    entries = {"": {"name": "demo-app", "version": "1.0.0"}}
    for name, version in packages.items():
        tarball = f"{registry}{name}/-/{name.rpartition('/')[2]}-{version}.tgz"
        entries[f"node_modules/{name}"] = {"version": version}
        if resolved:
            entries[f"node_modules/{name}"]["resolved"] = tarball
    lock = {"name": "demo-app", "version": "1.0.0", "lockfileVersion": 3, "packages": entries}
    path.write_text(json.dumps(lock, indent=2) + "\n")
    return path


def write_uv_lock(path, packages, index="https://pypi.org/simple"):
    """A uv.lock with each `name: (version, [files])` from the given index, its files on the
    host that index serves them from."""
    files_host = "files.pythonhosted.org" if "//pypi.org/" in index else index.split("/")[2]
    lines = ['version = 1\nrevision = 3\nrequires-python = ">=3.13"\n']
    for name, (version, files) in packages.items():
        wheels = ", ".join(
            f'{{ url = "https://{files_host}/packages/{f}", hash = "sha256:00", size = 1 }}'
            for f in files
        )
        lines.append(
            f'[[package]]\nname = "{name}"\nversion = "{version}"\n'
            f'source = {{ registry = "{index}" }}\nwheels = [{wheels}]\n'
        )
    path.write_text("\n".join(lines))
    return path
