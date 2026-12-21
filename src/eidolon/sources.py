"""Pluggable resolver sources."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from eidolon.filter import Resolver, parse_ip_list, parse_pdns_csv

OPENRESOLVERS_URL = "https://raw.githubusercontent.com/OpenResolversFoundation/openresolvers/1ccff0f469bb5b92fe6839156554254c7a648f2b/resolvers.txt"


@dataclass(frozen=True)
class Source:
    """A resolver source: a name, a parser, and an optional default URL."""

    name: str
    parser: Callable[[str], list[Resolver]]
    default_url: str | None


PDNS = Source("pdns", parse_pdns_csv, None)
OPENRESOLVERS = Source("openresolvers", parse_ip_list, OPENRESOLVERS_URL)

SOURCES: dict[str, Source] = {source.name: source for source in (PDNS, OPENRESOLVERS)}


def resolve_source_names(names: Sequence[str]) -> list[str]:
    """Validate and normalise a sequence of source names, preserving order."""
    result: list[str] = []
    for name in names:
        stripped = name.strip()
        if not stripped:
            continue
        if stripped not in SOURCES:
            raise ValueError(
                f"Unknown source {stripped!r}. Available: {', '.join(sorted(SOURCES))}"
            )
        if stripped not in result:
            result.append(stripped)
    return result
