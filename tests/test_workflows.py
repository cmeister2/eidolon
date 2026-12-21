"""Offline checks for build artifacts, cache keys and package retention."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
pytestmark = pytest.mark.skipif(
    not shutil.which("bash") or not shutil.which("jq"),
    reason="Workflow commands require bash and jq",
)


def test_generated_manifests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Build from cached files and keep the tag, country and digest together."""
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent), prepend=os.pathsep)
    tags = {"global": "nameservers.csv", "de": {"country": "de", "source": "pdns"}}
    (tmp_path / "tags.json").write_text(json.dumps(tags))
    inputs = tmp_path / "csvs"
    inputs.mkdir()
    (inputs / "global.csv").write_text(
        "ip_address,country_code,reliability\n192.0.2.1,DE,1\n192.0.2.2,US,1\n"
    )
    (inputs / "openresolvers.txt").write_text("192.0.2.2\n")
    subprocess.run(
        ["bash", str(ROOT / "scripts/generate-configs.sh")], cwd=tmp_path, check=True
    )
    for tag in tags:
        directory = tmp_path / "configs" / tag
        manifest = json.loads((directory / "manifest.json").read_text())
        output = (directory / "resolvers.txt").read_bytes()
        assert manifest["tag"] == tag
        assert manifest["sha256"] == hashlib.sha256(output).hexdigest()
        if tag == "de":
            assert manifest["filters"]["country"] == "de"
            assert output == b"192.0.2.1\n"
        else:
            assert manifest["filters"]["country"] is None
            assert manifest["sources"] == ["pdns", "openresolvers"]


@pytest.mark.skipif(not shutil.which("sha256sum"), reason="Cache key uses sha256sum")
def test_revision_changes_cache_key(tmp_path: Path) -> None:
    """A change to the source pin must invalidate the cached files."""
    action = ROOT / ".github/actions/fetch-csvs/action.yml"
    steps = yaml.safe_load(action.read_text())["runs"]["steps"]
    command = next(step["run"] for step in steps if step.get("id") == "date")
    (tmp_path / "tags.json").write_text("{}")
    source = tmp_path / "src/eidolon/sources.py"
    source.parent.mkdir(parents=True)
    output = tmp_path / "output"
    for pin in ("a", "a", "b"):
        source.write_text(
            f'OPENRESOLVERS_URL = "https://example.com/{pin * 40}/resolvers.txt"\n'
        )
        subprocess.run(
            ["bash", "-ec", "date() { echo 20260101; }\n" + command],
            env={**os.environ, "GITHUB_OUTPUT": str(output)},
            cwd=tmp_path,
            check=True,
        )
    previous, same, updated = output.read_text().splitlines()
    assert previous == same
    assert previous != updated


@pytest.mark.parametrize("name", ["publish", "cleanup"])
def test_cleanup_per_tag(name: str, tmp_path: Path) -> None:
    """Run tag discovery and make sure each tag targets only its own package."""
    workflow = yaml.load(
        (WORKFLOWS / f"{name}.yml").read_text(), Loader=yaml.BaseLoader
    )
    discover = workflow["jobs"]["read-tags"]
    job = workflow["jobs"][name]
    tags = {"global": "nameservers.csv", "new": {"country": "de"}}
    (tmp_path / "tags.json").write_text(json.dumps(tags))
    output = tmp_path / "output"
    command = next(s["run"] for s in discover["steps"] if s.get("id") == "tags")
    subprocess.run(
        ["bash", "-ec", command],
        env={**os.environ, "GITHUB_OUTPUT": str(output)},
        cwd=tmp_path,
        check=True,
    )
    assert discover["outputs"]["tags"] == "${{ steps.tags.outputs.tags }}"
    assert (
        job["strategy"]["matrix"]["tag"]
        == "${{ fromJson(needs.read-tags.outputs.tags) }}"
    )
    assert job["strategy"]["fail-fast"] == "false"
    steps = job["steps"]
    cleanup = next(
        s for s in steps if "dataaxiom/ghcr-cleanup-action@" in s.get("uses", "")
    )
    package = cleanup["with"]["package"]
    matrix = json.loads(output.read_text().removeprefix("tags="))
    assert [package.replace("${{ matrix.tag }}", tag) for tag in matrix] == [
        "eidolon/global",
        "eidolon/new",
    ]
    assert cleanup["with"]["keep-n-tagged"] == "4"
    if name == "publish":
        push = next(
            s for s in steps if "docker/build-push-action@" in s.get("uses", "")
        )
        assert steps.index(push) < steps.index(cleanup)
        assert cleanup["if"] == "success() && github.ref == 'refs/heads/main'"
    else:
        assert set(workflow["on"]) == {"workflow_dispatch"}
        assert discover["if"] == "github.ref == 'refs/heads/main'"
