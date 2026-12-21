# eidolon

A DNS server that load-balances DNS queries among a set of public DNS nameservers.

DNS queries are proxied via nginx's stream module to a round-robin pool of public resolvers. The pool is a tiered union of two sources — [public-dns.info](https://public-dns.info) and [openresolvers](https://github.com/OpenResolversFoundation/openresolvers) — so it is larger and more diverse than either source alone. It is designed for use with subdomain brute-forcers, abstracting away resolver management.

## Quick start

```sh
docker run --rm -d \
  -p 127.0.0.1:53:5353/udp -p 127.0.0.1:53:5353/tcp \
  ghcr.io/cmeister2/eidolon:global
dig @127.0.0.1 google.com
```

The container listens on UDP **and** TCP port 5353, so truncated responses can be retried over TCP.

## Supported tags

| Tag      | Source                                    |
|----------|-------------------------------------------|
| `global` | https://public-dns.info/nameservers.csv + openresolvers (tiered union) |
| `gb`     | global CSV filtered to `country_code=GB`  |
| `us`     | global CSV filtered to `country_code=US`  |
| `de`     | global CSV filtered to `country_code=DE`  |

`tags.json` entries may be either a string (a public-dns.info CSV path, used as-is) or an object (a country tag derived from the global CSV):

```json
{
  "global": "nameservers.csv",
  "de": {"country": "de", "source": "pdns"}
}
```

Images are rebuilt weekly with fresh resolver data. Two variants are published for each tag:

- **Rolling**: `ghcr.io/cmeister2/eidolon:<tag>` — always the latest weekly build
- **Date-stamped**: `ghcr.io/cmeister2/eidolon/<tag>:<YYYYMMDD>` — pinned to a specific weekly build, retained for 4 weeks

### Adding a country

Add an object entry to `tags.json`:

```json
{
  "de": {"country": "de", "source": "pdns"}
}
```

Country tags use the global CSV's `country_code` and accept only the `pdns` source. The CLI rejects a conflicting `--country` or `--sources` value. The CI, publish and cleanup workflows pick up new tags automatically.

## Resolver sources

Two sources are merged by IP and deduplicated:

| Source | What it provides |
|--------|------------------|
| `pdns` | public-dns.info — reliability score, `country_code`, DNSSEC flag, AS/org metadata |
| `openresolvers` | a plain, daily-validated list of public IPv4 resolvers (no score or metadata) |

If several `pdns` rows share an IP, each row must meet the reliability threshold for that IP to qualify through `pdns`. With `--require-dnssec`, every `pdns` row for the IP must report DNSSEC support. An IP with no DNSSEC data fails this filter.

Each resolver is assigned a tier that becomes its nginx `weight=`:

- **A** — corroborated (present in both sources) → `weight=4`
- **B** — openresolvers-only → `weight=1`
- **C** — pdns-only → `weight=1`

The pool today is ~9,980 resolvers (up from ~2,540 pdns-only), with ~40% of round-robin traffic going to the corroborated tier A. openresolvers carries no reliability score, so `--min-reliability` gates the `pdns` source only — that is deliberate, not a missing feature.

## CLI

```sh
eidolon --tag global --output nginx.conf \
         --txt-output resolvers.txt --manifest manifest.json
```

| Flag | Meaning |
|------|---------|
| `--tag` / `--url` / `--file` | Tag name, CSV URL, or local CSV. Use `--tag` with `--file` to apply the tag rules to a cached CSV. Use `--url` on its own. |
| `--tags-file` | Path to tags.json (default `tags.json`) |
| `--output` | Output path for `nginx.conf` (required) |
| `--sources` | Comma-separated sources: `pdns`, `openresolvers` (default `pdns`) |
| `--require` | Require `any` (default) or `all` of the selected sources. With one source, both options give the same result. |
| `--min-reliability` | Minimum reliability, pdns only (default `0.99`) |
| `--require-dnssec` | Keep only resolvers with DNSSEC validation enabled |
| `--country` | Keep only IPs with a matching `pdns` country code. Exclude IPs with missing or conflicting country codes. |
| `--max-age-days` | Warn when a local input file is older than N days (default `30`) |
| `--txt-output` | One-IP-per-line list for `massdns` / `puredns` / `dnsx` |
| `--manifest` | Write a build manifest JSON (counts, tiers, provenance, sha256) |
| `--proxy-timeout` | nginx `proxy_timeout` (default `1s`) |
| `--access-log` | Enable the nginx stream access log with per-resolver metrics |
| `--openresolvers-url` / `--openresolvers-file` | Override the openresolvers source |

CI uploads a manifest for each tag alongside `nginx.conf` and `resolvers.txt`. The manifest records the tag even when CI reads the CSV from a local file. For HTTP sources, the manifest omits the username, password, query string and fragment from each URL. The generated `nginx.conf` carries a header comment (`# eidolon built … sources=… n=… sha256=…`).

## nginx tuning

The generated config makes several deliberate choices over nginx's stock defaults:

- `worker_processes auto` + `worker_connections 8192`: each in-flight UDP query holds two sockets (client + upstream), so the default 1024 connections caps throughput at ~512 concurrent queries per worker.
- `proxy_responses 1` is load-bearing — it finalises the UDP session after one reply so the next query round-robins to a different upstream. `proxy_requests 1` releases the client binding after one datagram.
- `max_fails 2` / `fail_timeout 30s`: nginx's default `max_fails 1` evicts a healthy resolver for 10s on a single lossy timeout.
- A TCP listener answers truncated queries; `+bufsize=512` responses that exceed 512 bytes return TC=1 and can be retried over TCP.
- `proxy_timeout 1s` was measured to cost only ~0.5% of answered queries (see the brief's §5.1/V3); `--proxy-timeout` exposes it if you prefer a different trade-off.

## Development

```sh
pip install -e ".[dev]"
pytest
ruff check src/ tests/
mypy src/
```

### Building locally

```sh
pip install .
eidolon --tag gb --output nginx.conf
docker build -t eidolon:gb .
docker run --rm -d -p 127.0.0.1:5353:5353/udp -p 127.0.0.1:5353:5353/tcp eidolon:gb
dig @127.0.0.1 -p 5353 google.com
```

## How it works

1. The `eidolon` CLI downloads resolver data from the configured sources
2. Filters to IPv4 addresses (pdns rows must also meet `--min-reliability`)
3. Merges by IP, deduplicates, and assigns tiers
4. Generates an nginx stream config with all valid resolvers as weighted upstreams
5. The config is copied into an `nginx:alpine` Docker image

## CI/CD

- **CI**: Runs on every push/PR - lint, type check, tests, Docker build smoke test
- **Publish**: Weekly scheduled build pushes multi-arch images (amd64/arm64) to GHCR
- **Cleanup**: After each successful publication from `main`, the publish job keeps the four latest date-stamped versions of that package. You can also run the Cleanup workflow manually on `main`. It runs a separate job for each tag in `tags.json` so that a missing package cannot block the other jobs.
