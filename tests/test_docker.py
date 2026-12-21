"""Integration tests that build and query a live Docker container."""

import os
import random
import shutil
import subprocess
import time
from collections.abc import Generator

import pytest

pytestmark = pytest.mark.docker

DOCKER = shutil.which("docker")
DIG = shutil.which("dig")


def _docker_available() -> bool:
    """Check whether the Docker daemon is reachable."""
    if DOCKER is None:
        return False
    try:
        subprocess.run(
            [DOCKER, "info"],
            capture_output=True,
            check=True,
            timeout=10,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        return False
    return True


skip_no_docker = pytest.mark.skipif(
    not _docker_available(), reason="Docker not available"
)
skip_no_dig = pytest.mark.skipif(DIG is None, reason="dig not installed")

IMAGE_NAME = "eidolon-integration-test"


@pytest.fixture(scope="module")
def container_port() -> Generator[int, None, None]:
    """Build the image, start a container on a random port, yield it, then clean up."""
    assert DOCKER is not None

    if global_csv := os.environ.get("EIDOLON_GLOBAL_CSV"):
        source_args = ["--file", global_csv]
    else:
        source_args = ["--tag", "global"]
    source_args += ["--sources", "pdns,openresolvers"]
    if openresolvers_file := os.environ.get("EIDOLON_OPENRESOLVERS_FILE"):
        source_args += ["--openresolvers-file", openresolvers_file]

    subprocess.run(
        ["eidolon", *source_args, "--output", "nginx.conf"],
        check=True,
        timeout=120,
    )

    subprocess.run(
        [DOCKER, "build", "-t", IMAGE_NAME, "."],
        check=True,
        timeout=300,
    )

    # Validate the generated config inside the image before starting it.
    subprocess.run(
        [DOCKER, "run", "--rm", IMAGE_NAME, "nginx", "-t"],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )

    port = random.randint(10000, 60000)
    container_id = subprocess.run(
        [
            DOCKER,
            "run",
            "--rm",
            "-d",
            "-p",
            f"127.0.0.1:{port}:5353/udp",
            "-p",
            f"127.0.0.1:{port}:5353/tcp",
            IMAGE_NAME,
        ],
        capture_output=True,
        check=True,
        text=True,
    ).stdout.strip()

    # Wait for nginx to be ready
    for _ in range(20):
        result = subprocess.run(
            [DOCKER, "inspect", "-f", "{{.State.Running}}", container_id],
            check=False,
            capture_output=True,
            text=True,
        )
        if result.stdout.strip() == "true":
            break
        time.sleep(0.5)
    else:
        subprocess.run([DOCKER, "stop", container_id], check=False, capture_output=True)
        pytest.fail("Container did not start in time")

    # Brief pause for nginx to bind
    time.sleep(1)

    yield port

    subprocess.run(
        [DOCKER, "stop", container_id], check=False, capture_output=True, timeout=30
    )


def _dig(
    port: int, domain: str, record_type: str = "A", *flags: str
) -> subprocess.CompletedProcess[str]:
    """Run a dig query against the container."""
    assert DIG is not None
    return subprocess.run(
        [
            DIG,
            "@127.0.0.1",
            "-p",
            str(port),
            domain,
            record_type,
            "+time=2",
            "+tries=1",
            *flags,
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )


def _dig_with_retry(port: int, domain: str, retries: int = 10, *flags: str) -> bool:
    """Try resolving a domain multiple times, succeeding if any attempt works.

    With a round-robin of public resolvers, some upstreams may be unresponsive.
    Each retry hits a different upstream.
    """
    for _ in range(retries):
        result = _dig(port, domain, "A", *flags)
        if result.returncode == 0 and "ANSWER SECTION" in result.stdout:
            return True
    return False


def _has_tc(stdout: str) -> bool:
    """Return whether dig reported a truncated (TC=1) response."""
    for line in stdout.splitlines():
        if line.startswith(";; flags:"):
            return " tc" in line
    return False


@skip_no_docker
@skip_no_dig
def test_resolves_a_record(container_port: int) -> None:
    """The container should resolve an A record for google.com."""
    assert _dig_with_retry(container_port, "google.com"), "Failed to resolve A record"


@skip_no_docker
@skip_no_dig
def test_resolves_txt_record(container_port: int) -> None:
    """The container should resolve a TXT record for google.com."""
    for _ in range(5):
        result = _dig(container_port, "google.com", "TXT")
        if result.returncode == 0 and "ANSWER SECTION" in result.stdout:
            return
    pytest.fail("Failed to resolve TXT record after retries")


@skip_no_docker
@skip_no_dig
def test_resolves_over_tcp(container_port: int) -> None:
    """The TCP listener should answer queries that arrive over TCP."""
    assert _dig_with_retry(container_port, "google.com", 10, "+tcp"), (
        "Failed to resolve A record over TCP"
    )


@skip_no_docker
@skip_no_dig
def test_truncation_retries_over_tcp(container_port: int) -> None:
    """A >512-byte response is truncated over UDP and completes over TCP.

    The root DNSKEY RRset reliably exceeds 512 bytes, so a +bufsize=512 query
    comes back with TC=1 over UDP (``+ignore`` stops dig retrying TCP on its
    own) and then succeeds over TCP.
    """
    truncated = False
    for _ in range(5):
        result = _dig(container_port, ".", "DNSKEY", "+bufsize=512", "+ignore")
        if _has_tc(result.stdout):
            truncated = True
            break
    assert truncated, "Expected a truncated (TC=1) response over UDP"

    for _ in range(5):
        result = _dig(container_port, ".", "DNSKEY", "+bufsize=512", "+tcp")
        if result.returncode == 0 and "ANSWER SECTION" in result.stdout:
            return
    pytest.fail("Failed to resolve DNSKEY over TCP after retries")
