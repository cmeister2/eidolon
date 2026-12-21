"""Tests for nginx config rendering."""

from pathlib import Path

from eidolon.filter import PooledResolver
from eidolon.nginx import render_nginx_conf

FIXTURES_DIR = Path(__file__).parent / "fixtures"


def _r(ip: str, weight: int = 1) -> PooledResolver:
    """Build a pooled resolver from an IP and weight."""
    return PooledResolver(ip=ip, tier="C", weight=weight)


def test_render_single_server() -> None:
    """A single resolver produces a weight=1 server line with fail params."""
    conf = render_nginx_conf([_r("1.2.3.4")])
    assert "server 1.2.3.4:53 weight=1 max_fails=2 fail_timeout=30s;" in conf


def test_render_weights() -> None:
    """Tier weights are rendered per server line."""
    conf = render_nginx_conf(
        [
            PooledResolver(ip="1.2.3.4", tier="A", weight=4),
            PooledResolver(ip="5.6.7.8", tier="B", weight=1),
            PooledResolver(ip="9.10.11.12", tier="C", weight=1),
        ]
    )
    assert "server 1.2.3.4:53 weight=4 max_fails=2 fail_timeout=30s;" in conf
    assert "server 5.6.7.8:53 weight=1 max_fails=2 fail_timeout=30s;" in conf
    assert "server 9.10.11.12:53 weight=1 max_fails=2 fail_timeout=30s;" in conf


def test_render_listens_udp_and_tcp() -> None:
    """The server listens on both UDP and TCP 5353."""
    conf = render_nginx_conf([_r("1.2.3.4")])
    assert "listen 5353 udp;" in conf
    assert "listen 5353;" in conf


def test_render_worker_tuning() -> None:
    """Worker and connection limits are raised for UDP throughput."""
    conf = render_nginx_conf([_r("1.2.3.4")])
    assert "worker_processes  auto;" in conf
    assert "worker_rlimit_nofile  65535;" in conf
    assert "worker_connections  8192;" in conf


def test_render_proxy_directives() -> None:
    """proxy_responses/requests and max_fails/fail_timeout are explicit."""
    conf = render_nginx_conf([_r("1.2.3.4")])
    assert "proxy_responses 1;" in conf
    assert "proxy_requests 1;" in conf
    assert "max_fails=2" in conf
    assert "fail_timeout=30s" in conf


def test_render_proxy_timeout() -> None:
    """proxy_timeout is configurable."""
    conf = render_nginx_conf([_r("1.2.3.4")], proxy_timeout="2s")
    assert "proxy_timeout 2s;" in conf


def test_render_access_log_default_off() -> None:
    """The access log is off by default with no log_format."""
    conf = render_nginx_conf([_r("1.2.3.4")])
    assert "access_log off;" in conf
    assert "log_format dns" not in conf


def test_render_access_log_enabled() -> None:
    """--access-log emits the per-resolver stream log format."""
    conf = render_nginx_conf([_r("1.2.3.4")], access_log=True)
    assert "log_format dns" in conf
    assert "$upstream_addr" in conf
    assert "$upstream_bytes_received" in conf
    assert "$session_time" in conf
    assert "access_log /var/log/nginx/dns_access.log dns;" in conf


def test_render_header() -> None:
    """The self-describing header comment is prepended."""
    conf = render_nginx_conf(
        [_r("1.2.3.4")], header="# eidolon built TEST n=1 sha256=abc\n"
    )
    assert conf.startswith("# eidolon built TEST n=1 sha256=abc\n")


def test_render_empty_list() -> None:
    """An empty resolver list yields no server lines."""
    conf = render_nginx_conf([])
    assert "upstream dns_upstreams {" in conf
    assert "server 1" not in conf


def test_render_golden() -> None:
    """The full render matches a checked-in golden file."""
    resolvers = [
        PooledResolver(ip="1.2.3.4", tier="C", weight=1),
        PooledResolver(ip="5.6.7.8", tier="B", weight=1),
        PooledResolver(ip="9.10.11.12", tier="A", weight=4),
    ]
    conf = render_nginx_conf(
        resolvers, header="# eidolon built TEST n=3 sha256=deadbeef\n"
    )
    assert conf == (FIXTURES_DIR / "nginx_golden.conf").read_text()
