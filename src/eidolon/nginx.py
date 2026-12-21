"""Render nginx stream configuration for DNS load balancing."""

from collections.abc import Sequence
from pathlib import Path

from eidolon.filter import PooledResolver

NGINX_TEMPLATE = """\
{header}user  nginx;
# One worker per CPU plus a high connection cap: each in-flight UDP query holds
# two sockets (client + upstream), so the stock 1024 connections ~= 512
# concurrent queries per worker and becomes the throughput ceiling.
worker_processes  auto;
worker_rlimit_nofile  65535;

error_log  /var/log/nginx/error.log warn;
pid        /var/run/nginx.pid;

events {{
    worker_connections  8192;
}}

stream {{
{log_format}    upstream dns_upstreams {{
        # max_fails=2 / fail_timeout=30s: a single 1s timeout on a lossy path
        # must not evict a healthy resolver for 10s (nginx default max_fails=1).
{servers}
    }}

    server {{
        listen 5353 udp;
        listen 5353;
        proxy_pass dns_upstreams;
        proxy_timeout {proxy_timeout};
        # proxy_responses 1 is load-bearing: it finalises the UDP session after
        # one reply so the next query round-robins to a different upstream.
        proxy_responses 1;
        # proxy_requests 1 releases the client->session binding after one
        # datagram, surviving anyone tidying proxy_responses away.
        proxy_requests 1;
{access_log}        error_log /var/log/nginx/dns_error.log;
    }}
}}
"""


def render_nginx_conf(
    resolvers: Sequence[PooledResolver],
    *,
    proxy_timeout: str = "1s",
    access_log: bool = False,
    header: str = "",
) -> str:
    """Render the nginx stream config from a tiered resolver list."""
    servers = "\n".join(
        f"        server {r.ip}:53 weight={r.weight} max_fails=2 fail_timeout=30s;"
        for r in resolvers
    )
    log_format = (
        "    log_format dns '$remote_addr $upstream_addr "
        "$upstream_bytes_received $session_time';\n"
        if access_log
        else ""
    )
    access_log_line = (
        "        access_log /var/log/nginx/dns_access.log dns;\n"
        if access_log
        else "        access_log off;\n"
    )
    return NGINX_TEMPLATE.format(
        header=header,
        log_format=log_format,
        servers=servers,
        proxy_timeout=proxy_timeout,
        access_log=access_log_line,
    )


def write_nginx_conf(content: str, output_path: str) -> None:
    """Write the rendered nginx configuration to a file."""
    Path(output_path).write_text(content, encoding="utf-8")
