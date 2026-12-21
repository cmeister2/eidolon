"""Tests for the CLI entrypoint."""

import hashlib
import json
import logging
import os
import time
from pathlib import Path

import pytest
import responses

from eidolon.cli import TagConfig, main, resolve_tag_value

FIXTURES_DIR = Path(__file__).parent / "fixtures"


@responses.activate
def test_main_with_url(tmp_path: Path) -> None:
    """Fetch CSV via --url, generate nginx config with valid resolvers."""
    csv_text = (FIXTURES_DIR / "sample.csv").read_text()
    responses.add(
        responses.GET, "https://example.com/test.csv", body=csv_text, status=200
    )

    output = tmp_path / "nginx.conf"
    rc = main(["--url", "https://example.com/test.csv", "--output", str(output)])

    assert rc == 0
    content = output.read_text()
    assert "server 1.2.3.4:53 weight=1" in content
    assert "server 9.10.11.12:53 weight=1" in content
    assert "2001:db8::1" not in content


@responses.activate
def test_main_with_tag(tmp_path: Path) -> None:
    """Resolve a string tag via tags.json and fetch the correct URL."""
    csv_text = (FIXTURES_DIR / "sample.csv").read_text()
    responses.add(
        responses.GET,
        "https://public-dns.info/nameserver/gb.csv",
        body=csv_text,
        status=200,
    )

    tags_file = tmp_path / "tags.json"
    tags_file.write_text(json.dumps({"gb": "nameserver/gb.csv"}))

    output = tmp_path / "nginx.conf"
    rc = main(["--tag", "gb", "--tags-file", str(tags_file), "--output", str(output)])

    assert rc == 0
    assert output.exists()


@responses.activate
def test_main_with_country_tag(tmp_path: Path) -> None:
    """A country object tag resolves from the global CSV and filters by country."""
    csv_text = (
        "ip_address,country_code,dnssec,reliability\n"
        "1.2.3.4,DE,true,1.00\n"
        "5.6.7.8,US,false,1.00\n"
    )
    responses.add(
        responses.GET,
        "https://public-dns.info/nameservers.csv",
        body=csv_text,
        status=200,
    )

    tags_file = tmp_path / "tags.json"
    tags_file.write_text(json.dumps({"de": {"country": "de", "source": "pdns"}}))

    output = tmp_path / "nginx.conf"
    rc = main(["--tag", "de", "--tags-file", str(tags_file), "--output", str(output)])

    assert rc == 0
    content = output.read_text()
    assert "server 1.2.3.4:53" in content
    assert "5.6.7.8" not in content


@pytest.mark.parametrize(
    "override",
    [
        ["--sources", "pdns,openresolvers"],
        ["--sources", "openresolvers"],
        ["--country", "US"],
    ],
)
def test_country_tag_rejects_conflicts(tmp_path: Path, override: list[str]) -> None:
    """Reject a source or country that contradicts the tag before fetching."""
    tags = tmp_path / "tags.json"
    tags.write_text(json.dumps({"de": {"country": "DE"}}))
    output = tmp_path / "nginx.conf"
    with responses.RequestsMock() as http:
        rc = main(
            [
                "--tags-file",
                str(tags),
                "--tag",
                "de",
                "--output",
                str(output),
                *override,
            ]
        )
        assert not http.calls
    assert rc == 1
    assert not output.exists()


@responses.activate
def test_main_sources_union(tmp_path: Path) -> None:
    """Merging pdns + openresolvers produces a tiered union and txt output."""
    pdns_csv = (
        "ip_address,country_code,dnssec,reliability\n"
        "1.2.3.4,US,true,1.00\n"
        "5.6.7.8,GB,false,0.50\n"
    )
    openresolvers = "1.2.3.4\n9.10.11.12\n"
    responses.add(
        responses.GET, "https://example.com/pdns.csv", body=pdns_csv, status=200
    )
    responses.add(
        responses.GET,
        "https://example.com/openresolvers.txt",
        body=openresolvers,
        status=200,
    )

    output = tmp_path / "nginx.conf"
    txt = tmp_path / "resolvers.txt"
    rc = main(
        [
            "--url",
            "https://example.com/pdns.csv",
            "--sources",
            "pdns,openresolvers",
            "--openresolvers-url",
            "https://example.com/openresolvers.txt",
            "--output",
            str(output),
            "--txt-output",
            str(txt),
        ]
    )

    assert rc == 0
    content = output.read_text()
    assert "server 1.2.3.4:53 weight=4" in content
    assert "server 9.10.11.12:53 weight=1" in content
    assert "5.6.7.8" not in content
    assert txt.read_text() == "1.2.3.4\n9.10.11.12\n"


@responses.activate
def test_main_manifest(tmp_path: Path) -> None:
    """The manifest records counts, tiers, countries and a sha256."""
    csv_text = "ip_address,country_code,dnssec,reliability\n1.2.3.4,US,true,1.00\n"
    responses.add(
        responses.GET, "https://example.com/pdns.csv", body=csv_text, status=200
    )

    output = tmp_path / "nginx.conf"
    manifest_path = tmp_path / "manifest.json"
    rc = main(
        [
            "--url",
            "https://example.com/pdns.csv",
            "--output",
            str(output),
            "--manifest",
            str(manifest_path),
        ]
    )

    assert rc == 0
    data = json.loads(manifest_path.read_text())
    assert data["tag"] is None
    assert data["sources"] == ["pdns"]
    assert data["counts"]["final"] == 1
    assert data["tiers"] == {"A": 0, "B": 0, "C": 1}
    assert data["countries"] == {"US": 1}
    assert data["tier_a"] == []
    assert data["sha256"] == hashlib.sha256(b"1.2.3.4\n").hexdigest()
    assert (data["nginx_image_digest"] or "").startswith("sha256:")


@responses.activate
def test_manifest_omits_url_secrets(tmp_path: Path) -> None:
    """Keep useful provenance without user info, query strings or fragments."""
    csv_url = "https://alice:secret@example.com:8443/input.csv?token=private"
    list_url = "https://example.com/list.txt?signature=hidden#fragment"
    responses.get(csv_url, body="ip,reliability\n192.0.2.1,1.0\n")
    responses.get(list_url, body="192.0.2.1\n")
    manifest = tmp_path / "manifest.json"
    rc = main(
        [
            "--url",
            csv_url,
            "--openresolvers-url",
            list_url,
            "--sources",
            "pdns,openresolvers",
            "--manifest",
            str(manifest),
            "--output",
            str(tmp_path / "nginx.conf"),
        ]
    )
    assert rc == 0
    provenance = json.loads(manifest.read_text())["provenance"]
    assert provenance["pdns"]["url"] == "https://example.com:8443/input.csv"
    assert provenance["openresolvers"]["url"] == "https://example.com/list.txt"


@responses.activate
def test_main_http_failure(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Report the HTTP status without disclosing credentials or writing output."""
    url = "https://example.com/fail.csv?token=secret"
    responses.add(responses.GET, url, status=500)

    output = tmp_path / "nginx.conf"
    rc = main(["--url", url, "--output", str(output)])

    assert rc == 1
    assert "HTTP 500" in caplog.text
    assert "secret" not in caplog.text
    assert not output.exists()


@responses.activate
def test_main_no_valid_resolvers(tmp_path: Path) -> None:
    """Exit code 1 when all resolvers are filtered out."""
    csv_text = "ip,reliability\n2001:db8::1,1.00\n"
    responses.add(
        responses.GET, "https://example.com/test.csv", body=csv_text, status=200
    )

    output = tmp_path / "nginx.conf"
    rc = main(["--url", "https://example.com/test.csv", "--output", str(output)])

    assert rc == 1


def test_main_unknown_tag(tmp_path: Path) -> None:
    """Exit code 1 when the requested tag is not in tags.json."""
    tags_file = tmp_path / "tags.json"
    tags_file.write_text(json.dumps({"gb": "nameserver/gb.csv"}))

    output = tmp_path / "nginx.conf"
    rc = main(["--tag", "xx", "--tags-file", str(tags_file), "--output", str(output)])

    assert rc == 1


def test_main_with_file(tmp_path: Path) -> None:
    """Read CSV from a local file without downloading it."""
    csv_file = tmp_path / "resolvers.csv"
    csv_file.write_text((FIXTURES_DIR / "sample.csv").read_text())

    output = tmp_path / "nginx.conf"
    rc = main(["--file", str(csv_file), "--output", str(output)])

    assert rc == 0
    assert "server 1.2.3.4:53 weight=1" in output.read_text()


def test_main_malformed_tags_json(tmp_path: Path) -> None:
    """Exit code 1 when tags.json contains invalid JSON."""
    tags_file = tmp_path / "tags.json"
    tags_file.write_text("{not valid json")

    output = tmp_path / "nginx.conf"
    rc = main(["--tag", "gb", "--tags-file", str(tags_file), "--output", str(output)])

    assert rc == 1


def test_main_max_age_days_warns(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A stale local file logs a warning but still builds."""
    stale = tmp_path / "old.csv"
    stale.write_text("ip,reliability\n1.2.3.4,1.00\n")
    old_time = time.time() - 100 * 86400
    os.utime(stale, (old_time, old_time))

    output = tmp_path / "nginx.conf"
    with caplog.at_level(logging.WARNING):
        rc = main(
            [
                "--file",
                str(stale),
                "--output",
                str(output),
                "--max-age-days",
                "30",
            ]
        )

    assert rc == 0
    assert any("stale" in message for message in caplog.messages)


def test_resolve_tag_value_string() -> None:
    """A bare string value is a pdns CSV path."""
    assert resolve_tag_value("nameserver/gb.csv") == TagConfig(
        csv_path="nameserver/gb.csv"
    )


def test_resolve_tag_value_country() -> None:
    """An object value yields a country filter over the global CSV."""
    assert resolve_tag_value({"country": "de", "source": "pdns"}) == TagConfig(
        csv_path="nameservers.csv", country="de", source="pdns"
    )


def test_resolve_tag_value_invalid_source() -> None:
    """A country tag can only use the pdns source."""
    with pytest.raises(ValueError, match="only 'pdns'"):
        resolve_tag_value({"country": "de", "source": "openresolvers"})


def test_resolve_tag_value_invalid_type() -> None:
    """Non-string/object tag values are rejected."""
    with pytest.raises(ValueError, match="Unsupported"):
        resolve_tag_value(123)
