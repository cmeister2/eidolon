"""Tests for resolver parsing, merging, filtering and tiering."""

from eidolon.filter import (
    Resolver,
    build_pool,
    merge_resolvers,
    parse_ip_list,
    parse_pdns_csv,
)


def _pdns(
    ip: str,
    reliability: float,
    country: str | None = None,
    dnssec: bool | None = None,
) -> Resolver:
    """Build a pdns-source resolver with defaults filled in."""
    return Resolver(
        ip=ip,
        reliability=reliability,
        country=country,
        dnssec=dnssec,
        sources=("pdns",),
    )


def _open(ip: str) -> Resolver:
    """Build an openresolvers-source resolver."""
    return Resolver(ip=ip, sources=("openresolvers",))


def test_parse_pdns_csv(sample_csv: str) -> None:
    """Parse the legacy fixture and verify metadata is extracted."""
    resolvers = parse_pdns_csv(sample_csv)
    assert len(resolvers) == 6
    assert resolvers[0] == Resolver(
        ip="1.2.3.4",
        reliability=1.0,
        country="us",
        dnssec=False,
        sources=("pdns",),
    )


def test_parse_pdns_csv_real_format(sample_real_format_csv: str) -> None:
    """The real public-dns.info columns (ip_address, country_code) are read."""
    resolvers = parse_pdns_csv(sample_real_format_csv)
    assert len(resolvers) == 4
    assert resolvers[0].ip == "1.2.3.4"
    assert resolvers[0].country == "US"
    assert resolvers[2].dnssec is True


def test_parse_pdns_csv_empty() -> None:
    """Empty input and header-only CSV both produce empty lists."""
    assert parse_pdns_csv("") == []
    assert parse_pdns_csv("ip,reliability\n") == []


def test_parse_pdns_csv_malformed_reliability() -> None:
    """Rows with non-numeric reliability are kept with reliability=None."""
    csv_text = "ip,reliability\n1.2.3.4,bad\n5.6.7.8,0.99\n"
    resolvers = parse_pdns_csv(csv_text)
    assert len(resolvers) == 2
    assert resolvers[0].reliability is None
    assert resolvers[1].reliability == 0.99


def test_parse_pdns_csv_missing_ip() -> None:
    """Rows without an IP address are skipped."""
    csv_text = "ip_address,reliability\n,1.00\n1.2.3.4,0.99\n"
    resolvers = parse_pdns_csv(csv_text)
    assert [r.ip for r in resolvers] == ["1.2.3.4"]


def test_parse_ip_list(openresolvers_text: str) -> None:
    """A plain IP list is parsed, skipping blank and comment lines."""
    resolvers = parse_ip_list(openresolvers_text)
    assert [r.ip for r in resolvers] == [
        "1.2.3.4",
        "9.10.11.12",
        "203.0.113.7",
        "2001:db8::1",
        "203.0.113.8",
        "10.0.0.9",
    ]
    assert all(r.sources == ("openresolvers",) for r in resolvers)
    assert all(r.reliability is None for r in resolvers)


def test_parse_ip_list_empty() -> None:
    """Empty and comment-only lists produce no resolvers."""
    assert parse_ip_list("") == []
    assert parse_ip_list("# nothing here\n\n") == []


def test_merge_resolvers_union_and_dedup() -> None:
    """Resolvers sharing an IP are merged with a union of sources."""
    merged = merge_resolvers(
        [_pdns("1.2.3.4", 1.0), _open("1.2.3.4"), _open("5.6.7.8")]
    )
    by_ip = {r.ip: r for r in merged}
    assert len(merged) == 2
    assert by_ip["1.2.3.4"].sources == ("openresolvers", "pdns")
    assert by_ip["5.6.7.8"].sources == ("openresolvers",)


def test_merge_resolvers_prefers_pdns_metadata() -> None:
    """Merged resolvers keep the metadata that only pdns carries."""
    merged = merge_resolvers(
        [
            _pdns("1.2.3.4", 1.0, country="us", dnssec=True),
            _open("1.2.3.4"),
        ]
    )
    assert merged[0].reliability == 1.0
    assert merged[0].country == "us"
    assert merged[0].dnssec is True


def test_duplicate_rows_cannot_supply_each_others_missing_fields() -> None:
    """A DNSSEC flag on a rejected row cannot qualify another observation."""
    rows = parse_pdns_csv("ip,reliability,dnssec\n192.0.2.1,1.0,\n192.0.2.1,0.2,true\n")
    for order in (rows, rows[::-1]):
        pool = build_pool({"pdns": order}, require_dnssec=True)
        assert not pool.resolvers
        assert pool.counts["dropped_duplicates"] == 1
        assert pool.counts["dropped_qualification"] == 1
        assert pool.counts["parsed_total"] == 2


def test_duplicate_pdns_rows_must_agree_on_dnssec() -> None:
    """An independent listing cannot override conflicting DNSSEC observations."""
    ip = "192.0.2.1"
    rows = [_pdns(ip, 1.0, dnssec=True), _pdns(ip, 0.99, dnssec=False)]
    for order in (rows, rows[::-1]):
        parsed = {"openresolvers": [_open(ip)], "pdns": order}
        pool = build_pool(parsed, require_dnssec=True)
        assert not pool.resolvers
        assert pool.counts["dropped_duplicates"] == 2
        assert pool.counts["dropped_dnssec"] == 1
        assert build_pool(parsed).tier_counts["A"] == 1


def test_duplicate_pdns_rows_require_valid_scores() -> None:
    """A missing or nonfinite score cannot inherit a valid duplicate's score."""
    for score in ("", "NaN", "inf"):
        rows = parse_pdns_csv(f"ip,reliability\n192.0.2.1,1.0\n192.0.2.1,{score}\n")
        for order in (rows, rows[::-1]):
            assert not build_pool({"pdns": order}).resolvers


def test_build_pool_low_reliability_both_is_tier_b() -> None:
    """A resolver in both raw sources but below pdns threshold is tier B."""
    pool = build_pool(
        {
            "pdns": [_pdns("1.2.3.4", 0.50)],
            "openresolvers": [_open("1.2.3.4"), _open("9.10.11.12")],
        },
        min_reliability=0.99,
        require="any",
    )
    by_ip = {r.ip: r for r in pool.resolvers}
    assert by_ip["1.2.3.4"].tier == "B"
    assert by_ip["1.2.3.4"].weight == 1
    assert by_ip["9.10.11.12"].tier == "B"


def test_build_pool_ipv4_only() -> None:
    """IPv6 addresses are excluded regardless of source."""
    pool = build_pool({"pdns": [_pdns("1.2.3.4", 1.0), _pdns("2001:db8::1", 1.0)]})
    assert [r.ip for r in pool.resolvers] == ["1.2.3.4"]


def test_build_pool_qualification_any() -> None:
    """Any keeps pdns-above-threshold OR openresolvers resolvers."""
    pool = build_pool(
        {
            "pdns": [_pdns("1.2.3.4", 1.0), _pdns("5.6.7.8", 0.50)],
            "openresolvers": [_open("9.10.11.12"), _open("1.2.3.4")],
        },
        min_reliability=0.99,
        require="any",
    )
    assert {r.ip for r in pool.resolvers} == {"1.2.3.4", "9.10.11.12"}


def test_build_pool_qualification_all() -> None:
    """All keeps only the intersection of pdns-above-threshold and openresolvers."""
    pool = build_pool(
        {
            "pdns": [_pdns("1.2.3.4", 1.0), _pdns("5.6.7.8", 1.0)],
            "openresolvers": [_open("1.2.3.4"), _open("9.10.11.12")],
        },
        min_reliability=0.99,
        require="all",
    )
    assert [r.ip for r in pool.resolvers] == ["1.2.3.4"]


def test_require_all_uses_only_selected_sources() -> None:
    """One selected source differs from two selected sources with one empty."""
    ip = "192.0.2.1"
    pdns = [_pdns(ip, 1.0), _pdns("192.0.2.2", 0.5)]
    for parsed in ({"pdns": pdns}, {"openresolvers": [_open(ip)]}):
        pool = build_pool(parsed, require="all")
        assert [r.ip for r in pool.resolvers] == [ip]
    assert not build_pool({"pdns": pdns, "openresolvers": []}, require="all").resolvers


def test_build_pool_require_dnssec() -> None:
    """require_dnssec keeps only resolvers with dnssec=True."""
    pool = build_pool(
        {
            "pdns": [
                Resolver(ip="1.2.3.4", reliability=1.0, dnssec=True, sources=("pdns",)),
                Resolver(
                    ip="5.6.7.8", reliability=1.0, dnssec=False, sources=("pdns",)
                ),
                Resolver(
                    ip="9.10.11.12", reliability=1.0, dnssec=None, sources=("pdns",)
                ),
            ]
        },
        require_dnssec=True,
    )
    assert [r.ip for r in pool.resolvers] == ["1.2.3.4"]


def test_build_pool_country_case_insensitive() -> None:
    """The country filter matches country_code case-insensitively."""
    pool = build_pool(
        {
            "pdns": [
                Resolver(
                    ip="1.2.3.4", reliability=1.0, country="DE", sources=("pdns",)
                ),
                Resolver(
                    ip="5.6.7.8", reliability=1.0, country="de", sources=("pdns",)
                ),
                Resolver(
                    ip="9.10.11.12", reliability=1.0, country="US", sources=("pdns",)
                ),
            ]
        },
        country="de",
    )
    assert {r.ip for r in pool.resolvers} == {"1.2.3.4", "5.6.7.8"}


def test_country_filter_requires_unambiguous_metadata() -> None:
    """Reject missing or conflicting countries even with a second listing."""
    rows = [
        _pdns("192.0.2.1", 1, "de"),
        _pdns("192.0.2.1", 1, "DE"),
        _pdns("192.0.2.2", 1, "DE"),
        _pdns("192.0.2.2", 1, "US"),
        _pdns("192.0.2.3", 1, "US"),
    ]
    other = [_open("192.0.2.3"), _open("192.0.2.4")]
    pool = build_pool({"pdns": rows, "openresolvers": other}, country="de")
    assert [r.ip for r in pool.resolvers] == ["192.0.2.1"]
    assert pool.counts["dropped_duplicates"] == 3
    assert pool.counts["dropped_country"] == 3


def test_build_pool_tiers_sorted_contiguously() -> None:
    """Tiers are emitted contiguously (A, B, C), sorted within each tier."""
    pool = build_pool(
        {
            "pdns": [_pdns("9.9.9.9", 1.0), _pdns("1.1.1.1", 1.0)],
            "openresolvers": [_open("9.9.9.9"), _open("8.8.8.8")],
        },
        min_reliability=0.99,
        require="any",
    )
    # 9.9.9.9 corroborated (A), 8.8.8.8 openresolvers-only (B), 1.1.1.1 pdns-only (C)
    assert [r.ip for r in pool.resolvers] == ["9.9.9.9", "8.8.8.8", "1.1.1.1"]
    assert [r.tier for r in pool.resolvers] == ["A", "B", "C"]
    assert pool.tier_counts == {"A": 1, "B": 1, "C": 1}


def test_build_pool_counts_reconcile() -> None:
    """parsed_total equals final plus the sum of every dropped stage."""
    pool = build_pool(
        {
            "pdns": [
                _pdns("1.2.3.4", 1.0),
                _pdns("5.6.7.8", 0.50),
                _pdns("2001:db8::1", 1.0),
                _pdns("1.2.3.4", 1.0),  # duplicate
            ],
            "openresolvers": [_open("9.10.11.12"), _open("1.2.3.4")],
        },
        min_reliability=0.99,
        require="any",
    )
    counts = pool.counts
    dropped = sum(v for k, v in counts.items() if k.startswith("dropped_"))
    assert counts["parsed_total"] == counts["final"] + dropped
    assert counts["final"] == len(pool.resolvers)


def test_build_pool_empty_after_filter() -> None:
    """A pool with no qualifying resolvers is empty."""
    pool = build_pool({"pdns": [_pdns("5.6.7.8", 0.50)]}, min_reliability=0.99)
    assert pool.resolvers == []
    assert pool.counts["final"] == 0
