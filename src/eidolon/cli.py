"""CLI entrypoint for generating nginx DNS load-balancer config."""

import argparse
import hashlib
import json
import logging
import re
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from requests import RequestException

from eidolon.fetch import FetchResult, build_url, fetch
from eidolon.filter import Pool, Resolver, build_pool
from eidolon.nginx import render_nginx_conf, write_nginx_conf
from eidolon.sources import OPENRESOLVERS_URL, SOURCES, resolve_source_names

log = logging.getLogger(__name__)

_GLOBAL_CSV_PATH = "nameservers.csv"
_DIGEST_RE = re.compile(r"@sha256:[0-9a-f]{64}")


@dataclass(frozen=True)
class TagConfig:
    """How a tags.json entry maps to a source and optional country filter."""

    csv_path: str
    country: str | None = None
    source: str = "pdns"


def resolve_tag_value(value: object) -> TagConfig:
    """Convert a tags.json value (string or object) into a TagConfig."""
    if isinstance(value, str):
        return TagConfig(csv_path=value)
    if isinstance(value, dict):
        source = value.get("source", "pdns")
        if source != "pdns":
            raise ValueError(
                f"Tag source {source!r} is unsupported for country tags; only "
                "'pdns' carries per-country metadata."
            )
        country = value.get("country")
        if not isinstance(country, str) or not country.strip():
            raise ValueError("Country tag objects require a non-empty 'country'.")
        return TagConfig(
            csv_path=_GLOBAL_CSV_PATH, country=country.strip(), source=source
        )
    raise ValueError(f"Unsupported tags.json value type: {type(value).__name__}")


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser for the eidolon CLI."""
    parser = argparse.ArgumentParser(
        description="Generate nginx DNS load-balancer config"
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--tag", help="Tag name from tags.json (e.g. global, gb, us)")
    source.add_argument("--url", help="Explicit public-dns.info CSV URL to download")
    parser.add_argument(
        "--file", help="Read a local CSV, optionally applying the rules for --tag"
    )
    parser.add_argument("--tags-file", default="tags.json", help="Path to tags.json")
    parser.add_argument("--output", required=True, help="Output path for nginx.conf")
    parser.add_argument(
        "--min-reliability",
        type=float,
        default=0.99,
        help="Minimum reliability threshold, pdns source only (default: 0.99)",
    )
    parser.add_argument(
        "--sources",
        default="pdns",
        help="Comma-separated resolver sources: pdns,openresolvers (default: pdns)",
    )
    parser.add_argument(
        "--require",
        choices=("any", "all"),
        default="any",
        help="Require any (default) or all of the selected sources",
    )
    parser.add_argument(
        "--require-dnssec",
        action="store_true",
        help="Keep only resolvers with DNSSEC validation enabled",
    )
    parser.add_argument(
        "--country",
        help="Keep only addresses with a matching pdns country_code (e.g. 'de')",
    )
    parser.add_argument(
        "--max-age-days",
        type=int,
        default=30,
        help="Warn when a local input file is older than this many days (default: 30)",
    )
    parser.add_argument(
        "--txt-output",
        help="Write a one-IP-per-line list for massdns/puredns/dnsx",
    )
    parser.add_argument("--manifest", help="Write a build manifest JSON file")
    parser.add_argument(
        "--proxy-timeout", default="1s", help="nginx proxy_timeout (default: 1s)"
    )
    parser.add_argument(
        "--access-log",
        action="store_true",
        help="Enable the nginx stream access log with per-resolver metrics",
    )
    parser.add_argument("--openresolvers-url", help="Override the openresolvers URL")
    parser.add_argument(
        "--openresolvers-file", help="Read the openresolvers list from a local file"
    )
    return parser


def _load_tags(tags_file: str) -> dict[str, object] | None:
    """Load tags.json, returning None on missing or malformed file."""
    path = Path(tags_file)
    if not path.exists():
        log.error("Tags file not found: %s", path)
        return None
    try:
        return cast("dict[str, object]", json.loads(path.read_text(encoding="utf-8")))
    except json.JSONDecodeError:
        log.error("Invalid JSON in tags file: %s", path)
        return None


def _warn_if_stale(path: Path, max_age_days: int) -> None:
    """Warn when a local input file is older than max_age_days."""
    try:
        mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
    except OSError:
        return
    age_days = (datetime.now(UTC) - mtime).days
    if age_days > max_age_days:
        log.warning(
            "Local file %s is %d days old (max-age-days=%d); resolver data may "
            "be stale.",
            path,
            age_days,
            max_age_days,
        )


def _read_local_file(path: str, max_age_days: int) -> str:
    """Read a local input file, warning if it is stale."""
    file_path = Path(path)
    text = file_path.read_text(encoding="utf-8")
    _warn_if_stale(file_path, max_age_days)
    return text


def _http_provenance(url: str, result: FetchResult) -> dict[str, str | None]:
    """Omit credentials, signed query parameters and fragments from manifests."""
    parts = urlsplit(url)
    public_url = parts._replace(
        netloc=parts.netloc.rsplit("@", 1)[-1], query="", fragment=""
    ).geturl()
    return {
        "url": public_url,
        "etag": result.etag,
        "fetched_at": result.fetched_at,
    }


def _source_error(exc: OSError) -> str:
    """Keep HTTP errors useful without logging a request URL."""
    if isinstance(exc, RequestException):
        if exc.response is not None:
            return f"HTTP {exc.response.status_code}"
        return type(exc).__name__
    return str(exc)


def _log_counts(pool: Pool) -> None:
    """Log per-stage counts for the build."""
    counts = pool.counts
    log.info("Parsed %d resolvers", counts["parsed_total"])
    log.info("After dedup: %d", counts["deduped"])
    for stage in (
        "dropped_country",
        "dropped_duplicates",
        "dropped_non_ipv4",
        "dropped_qualification",
        "dropped_dnssec",
    ):
        dropped = counts.get(stage, 0)
        if dropped:
            log.info("Dropped (%s): %d", stage.removeprefix("dropped_"), dropped)
    log.info("Final pool: %d resolvers", counts["final"])
    log.info(
        "Tiers: %s",
        ", ".join(f"{k}={v}" for k, v in pool.tier_counts.items()),
    )


def _read_nginx_digest(dockerfile: str = "Dockerfile") -> str | None:
    """Extract the digest-pinned nginx image reference from the Dockerfile."""
    try:
        text = Path(dockerfile).read_text(encoding="utf-8")
    except OSError:
        return None
    match = _DIGEST_RE.search(text)
    return match.group(0)[1:] if match else None


def _build_manifest(
    *,
    built_at: str,
    tag: str | None,
    source_names: list[str],
    country: str | None,
    min_reliability: float,
    require: str,
    require_dnssec: bool,
    max_age_days: int,
    proxy_timeout: str,
    pool: Pool,
    provenance: dict[str, dict[str, str | None]],
    sha256: str,
) -> dict[str, object]:
    """Assemble the manifest dict for a build."""
    return {
        "built_at": built_at,
        "tag": tag,
        "sources": source_names,
        "filters": {
            "min_reliability": min_reliability,
            "require": require,
            "require_dnssec": require_dnssec,
            "max_age_days": max_age_days,
            "country": country,
            "proxy_timeout": proxy_timeout,
        },
        "counts": pool.counts,
        "tiers": pool.tier_counts,
        "countries": pool.countries,
        "provenance": provenance,
        "nginx_image_digest": _read_nginx_digest(),
        "sha256": sha256,
        "tier_a": [r.ip for r in pool.resolvers if r.tier == "A"],
    }


def main(argv: list[str] | None = None) -> int:
    """Fetch resolver data, build a tiered pool, and write outputs."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-5.5s %(message)s",
    )

    parser = build_parser()
    args = parser.parse_args(argv)
    if args.file is None and args.url is None and args.tag is None:
        parser.error("one of --tag, --url or --file is required")
    if args.file is not None and args.url is not None:
        parser.error("--file and --url cannot be used together")

    try:
        source_names = resolve_source_names(args.sources.split(","))
    except ValueError as exc:
        log.error("%s", exc)
        return 1

    country: str | None = args.country
    pdns_url: str | None = args.url
    pdns_file: str | None = args.file

    if args.tag is not None:
        tags = _load_tags(args.tags_file)
        if tags is None:
            return 1
        if args.tag not in tags:
            log.error("Unknown tag %r. Available: %s", args.tag, ", ".join(tags.keys()))
            return 1
        try:
            tag_config = resolve_tag_value(tags[args.tag])
        except ValueError as exc:
            log.error("Invalid tag %r: %s", args.tag, exc)
            return 1
        if tag_config.country is not None:
            if source_names != [tag_config.source]:
                log.error(
                    "Country tag %r requires --sources %s", args.tag, tag_config.source
                )
                return 1
            if country is not None and country.upper() != tag_config.country.upper():
                log.error("--country conflicts with country tag %r", args.tag)
                return 1
            country = tag_config.country
        if pdns_file is None:
            pdns_url = build_url(tag_config.csv_path)

    parsed: dict[str, list[Resolver]] = {}
    provenance: dict[str, dict[str, str | None]] = {}

    if "pdns" in source_names:
        try:
            if pdns_file is not None:
                text = _read_local_file(pdns_file, args.max_age_days)
                provenance["pdns"] = {"location": f"file:{pdns_file}"}
            elif pdns_url is not None:
                result = fetch(pdns_url)
                text = result.text
                provenance["pdns"] = _http_provenance(pdns_url, result)
            else:
                log.error("No pdns input given (use --tag, --url or --file).")
                return 1
            parsed["pdns"] = SOURCES["pdns"].parser(text)
        except OSError as exc:
            log.error("Failed to read pdns source: %s", _source_error(exc))
            return 1

    if "openresolvers" in source_names:
        try:
            if args.openresolvers_file is not None:
                text = _read_local_file(args.openresolvers_file, args.max_age_days)
                provenance["openresolvers"] = {
                    "location": f"file:{args.openresolvers_file}"
                }
            else:
                url = args.openresolvers_url or OPENRESOLVERS_URL
                result = fetch(url)
                text = result.text
                provenance["openresolvers"] = _http_provenance(url, result)
            parsed["openresolvers"] = SOURCES["openresolvers"].parser(text)
        except OSError as exc:
            log.error("Failed to read openresolvers source: %s", _source_error(exc))
            return 1

    pool = build_pool(
        parsed,
        min_reliability=args.min_reliability,
        require=args.require,
        require_dnssec=args.require_dnssec,
        country=country,
    )
    _log_counts(pool)

    if not pool.resolvers:
        log.error("No valid resolvers found after filtering")
        return 1

    if len(pool.resolvers) < 1000 and "openresolvers" in source_names:
        log.warning(
            "Merged pool has only %d resolvers (below the 1,000 floor).",
            len(pool.resolvers),
        )

    ips = [r.ip for r in pool.resolvers]
    txt = "\n".join(ips) + "\n"
    sha256 = hashlib.sha256(txt.encode("utf-8")).hexdigest()
    built_at = datetime.now(UTC).isoformat()

    header = (
        f"# eidolon built {built_at} sources={','.join(source_names)} "
        f"n={len(ips)} sha256={sha256}\n"
    )

    conf = render_nginx_conf(
        pool.resolvers,
        proxy_timeout=args.proxy_timeout,
        access_log=args.access_log,
        header=header,
    )
    write_nginx_conf(conf, args.output)
    log.info("Wrote nginx config to %s", args.output)

    if args.txt_output:
        Path(args.txt_output).write_text(txt, encoding="utf-8")
        log.info("Wrote resolver list to %s", args.txt_output)

    if args.manifest:
        manifest = _build_manifest(
            built_at=built_at,
            tag=args.tag,
            source_names=source_names,
            country=country,
            min_reliability=args.min_reliability,
            require=args.require,
            require_dnssec=args.require_dnssec,
            max_age_days=args.max_age_days,
            proxy_timeout=args.proxy_timeout,
            pool=pool,
            provenance=provenance,
            sha256=sha256,
        )
        Path(args.manifest).write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        log.info("Wrote manifest to %s", args.manifest)

    return 0


if __name__ == "__main__":
    sys.exit(main())
