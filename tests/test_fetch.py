"""Tests for CSV fetching."""

import responses

from eidolon.fetch import USER_AGENT, fetch, fetch_csv


@responses.activate
def test_fetch_csv_sends_user_agent() -> None:
    """public-dns.info receives an identifying User-Agent."""
    url = "https://example.com/resolvers.csv"
    responses.add(responses.GET, url, body="ip,reliability\n", status=200)

    assert fetch_csv(url) == "ip,reliability\n"
    assert responses.calls[0].request.headers["User-Agent"] == USER_AGENT


@responses.activate
def test_fetch_returns_provenance() -> None:
    """Fetch returns text plus etag and a fetch timestamp."""
    url = "https://example.com/resolvers.csv"
    responses.add(
        responses.GET,
        url,
        body="ip,reliability\n",
        status=200,
        headers={"ETag": '"abc123"'},
    )

    result = fetch(url)

    assert result.text == "ip,reliability\n"
    assert result.etag == '"abc123"'
    assert result.fetched_at
