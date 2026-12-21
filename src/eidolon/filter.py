"""Parse, merge, filter and tier DNS resolver data."""

import csv
import ipaddress
import math
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from itertools import chain
from typing import TypeVar

TIER_WEIGHTS = {"A": 4, "B": 1, "C": 1}

_TIER_ORDER = {"A": 0, "B": 1, "C": 2}

_T = TypeVar("_T")


@dataclass(frozen=True)
class Resolver:
    """A DNS resolver with its IP address and optional provenance metadata."""

    ip: str
    reliability: float | None = None
    country: str | None = None
    dnssec: bool | None = None
    checked_at: str | None = None
    sources: tuple[str, ...] = ()


@dataclass(frozen=True)
class PooledResolver:
    """A qualified resolver with its assigned tier and nginx weight."""

    ip: str
    tier: str
    weight: int
    country: str | None = None


@dataclass(frozen=True)
class Pool:
    """A built resolver pool: the resolvers plus stage accounting."""

    resolvers: list[PooledResolver]
    counts: dict[str, int]
    countries: dict[str, int]
    tier_counts: dict[str, int]


def _parse_bool(value: str | None) -> bool | None:
    """Parse a CSV boolean string into a bool, or None when unknown."""
    if value is None:
        return None
    text = value.strip().lower()
    if text in {"true", "1", "yes"}:
        return True
    if text in {"false", "0", "no"}:
        return False
    return None


def _parse_float(value: str | None) -> float | None:
    """Parse a string into a float, returning None for blank or invalid input."""
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _consensus(a: _T | None, b: _T | None) -> _T | None:
    """Keep only metadata that both pdns observations support."""
    return a if a == b else None


def _lowest_score(a: float | None, b: float | None) -> float | None:
    """Require a finite reliability score on every pdns observation."""
    if a is None or b is None or not math.isfinite(a) or not math.isfinite(b):
        return None
    return min(a, b)


def _is_ipv4(ip: str) -> bool:
    """Return whether an address string is a valid IPv4 address."""
    try:
        ipaddress.IPv4Address(ip)
    except ValueError:
        return False
    return True


def parse_pdns_csv(csv_text: str) -> list[Resolver]:
    """Parse public-dns.info CSV text into Resolver objects.

    Handles both the real column names (``ip_address``, ``country_code``) and
    the legacy fixture names (``ip``, ``country_id``). Rows without an IP are
    skipped; rows with missing or unparseable reliability are kept with
    ``reliability=None`` so the filter stage can account for them.
    """
    resolvers: list[Resolver] = []
    for row in csv.DictReader(csv_text.splitlines(), delimiter=","):
        ip = (row.get("ip") or row.get("ip_address") or "").strip()
        if not ip:
            continue
        country = (
            row.get("country_code") or row.get("country_id") or ""
        ).strip() or None
        checked_at = (row.get("checked_at") or "").strip() or None
        resolvers.append(
            Resolver(
                ip=ip,
                reliability=_parse_float(row.get("reliability")),
                country=country,
                dnssec=_parse_bool(row.get("dnssec")),
                checked_at=checked_at,
                sources=("pdns",),
            )
        )
    return resolvers


def parse_ip_list(text: str) -> list[Resolver]:
    """Parse a plain one-IP-per-line list into Resolver objects.

    Blank lines and ``#`` comments are ignored. Address validity is checked
    later in the filter stage so parse counts reconcile with the manifest.
    """
    resolvers: list[Resolver] = []
    for line in text.splitlines():
        ip = line.strip()
        if not ip or ip.startswith("#"):
            continue
        resolvers.append(Resolver(ip=ip, sources=("openresolvers",)))
    return resolvers


def merge_resolvers(resolvers: Iterable[Resolver]) -> list[Resolver]:
    """Merge by IP and require all pdns observations to support each filter.

    Only pdns supplies metadata. A listing in openresolvers contributes
    provenance without changing the reliability score or DNSSEC flag.
    """
    merged: dict[str, Resolver] = {}
    for resolver in resolvers:
        existing = merged.get(resolver.ip)
        if existing is None:
            merged[resolver.ip] = resolver
            continue
        sources = tuple(sorted(set(existing.sources) | set(resolver.sources)))
        if "pdns" not in existing.sources or "pdns" not in resolver.sources:
            row = existing if "pdns" in existing.sources else resolver
            merged[resolver.ip] = replace(row, sources=sources)
            continue
        merged[resolver.ip] = Resolver(
            ip=resolver.ip,
            reliability=_lowest_score(existing.reliability, resolver.reliability),
            country=_consensus(
                existing.country.upper() if existing.country else None,
                resolver.country.upper() if resolver.country else None,
            ),
            dnssec=_consensus(existing.dnssec, resolver.dnssec),
            checked_at=_consensus(existing.checked_at, resolver.checked_at),
            sources=sources,
        )
    return list(merged.values())


def _source_flags(resolver: Resolver, min_reliability: float) -> tuple[bool, bool]:
    """Return (pdns_ok, openresolvers_ok) for a resolver.

    ``pdns_ok`` means the resolver passed the reliability threshold. openresolvers
    carries no score, so membership in a validated list is the only test.
    """
    pdns_ok = (
        "pdns" in resolver.sources
        and resolver.reliability is not None
        and math.isfinite(resolver.reliability)
        and resolver.reliability >= min_reliability
    )
    openresolvers_ok = "openresolvers" in resolver.sources
    return pdns_ok, openresolvers_ok


def _qualifies(
    resolver: Resolver, min_reliability: float, require: str, selected: Collection[str]
) -> bool:
    """Return whether a resolver passes the source qualification rules.

    ``any`` keeps a resolver that passes either source: pdns at or above the
    reliability threshold, or a validated source (openresolvers). ``all`` keeps
    only the intersection. openresolvers carries no reliability score, so the
    threshold applies to pdns only.
    """
    pdns_ok, openresolvers_ok = _source_flags(resolver, min_reliability)
    flags = {"pdns": pdns_ok, "openresolvers": openresolvers_ok}
    matches = (flags[name] for name in selected)
    return all(matches) if require == "all" else any(matches)


def _tier_and_weight(pdns_ok: bool, openresolvers_ok: bool) -> tuple[str, int]:
    """Assign a tier and weight from qualified source membership.

    Tier A is corroborated by both qualified sources, B is openresolvers-only
    (which includes resolvers present in pdns but below its threshold), and C is
    pdns-only.
    """
    if pdns_ok and openresolvers_ok:
        return "A", TIER_WEIGHTS["A"]
    if openresolvers_ok:
        return "B", TIER_WEIGHTS["B"]
    return "C", TIER_WEIGHTS["C"]


def build_pool(
    parsed: Mapping[str, Sequence[Resolver]],
    *,
    min_reliability: float = 0.99,
    require: str = "any",
    require_dnssec: bool = False,
    country: str | None = None,
) -> Pool:
    """Merge, filter and tier resolvers, returning a Pool with stage counts.

    Counts reconcile: ``parsed_total`` equals the final pool size plus the sum
    of every ``dropped_*`` stage.
    """
    counts: dict[str, int] = {}
    parsed_total = 0
    for name, resolvers in parsed.items():
        counts[f"parsed_{name}"] = len(resolvers)
        parsed_total += len(resolvers)
    counts["parsed_total"] = parsed_total

    # Apply country restrictions to the complete record. Otherwise a second
    # source can reintroduce an IP or hide a conflicting pdns observation.
    merged = merge_resolvers(chain.from_iterable(parsed.values()))
    counts["deduped"] = len(merged)
    counts["dropped_duplicates"] = parsed_total - len(merged)

    if country:
        target = country.upper()
        kept = [
            r for r in merged if r.country is not None and r.country.upper() == target
        ]
        counts["dropped_country"] = len(merged) - len(kept)
        merged = kept
    else:
        counts["dropped_country"] = 0

    ipv4 = [r for r in merged if _is_ipv4(r.ip)]
    counts["dropped_non_ipv4"] = len(merged) - len(ipv4)

    qualified = [
        r for r in ipv4 if _qualifies(r, min_reliability, require, parsed.keys())
    ]
    counts["dropped_qualification"] = len(ipv4) - len(qualified)

    if require_dnssec:
        kept = [r for r in qualified if r.dnssec is True]
        counts["dropped_dnssec"] = len(qualified) - len(kept)
        qualified = kept
    else:
        counts["dropped_dnssec"] = 0

    pooled: list[PooledResolver] = []
    for resolver in qualified:
        pdns_ok, openresolvers_ok = _source_flags(resolver, min_reliability)
        tier, weight = _tier_and_weight(pdns_ok, openresolvers_ok)
        pooled.append(
            PooledResolver(
                ip=resolver.ip, tier=tier, weight=weight, country=resolver.country
            )
        )

    pooled.sort(key=lambda p: (_TIER_ORDER[p.tier], ipaddress.ip_address(p.ip)))
    counts["final"] = len(pooled)

    tier_counts = {"A": 0, "B": 0, "C": 0}
    countries: dict[str, int] = {}
    for pooled_resolver in pooled:
        tier_counts[pooled_resolver.tier] += 1
        if pooled_resolver.country:
            countries[pooled_resolver.country] = (
                countries.get(pooled_resolver.country, 0) + 1
            )

    return Pool(
        resolvers=pooled,
        counts=counts,
        countries=dict(sorted(countries.items())),
        tier_counts=tier_counts,
    )
