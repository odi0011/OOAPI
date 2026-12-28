"""Destination policy shared by panel and gateway relay requests."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import threading
import time
from urllib.parse import urlsplit

import httpx


_cache = {}
_lock = threading.Lock()


def _proxy_addresses(host, proxy):
    # Only the domain leaves this process. Never attach upstream credentials.
    key = (proxy, host)
    with _lock:
        cached = _cache.get(key)
        if cached and time.monotonic() < cached[0]:
            return cached[1]
    addresses = []
    ttl = 60
    try:
        with httpx.Client(proxy=proxy, trust_env=False, timeout=5) as client:
            for kind in ("A", "AAAA"):
                response = client.get("https://cloudflare-dns.com/dns-query",
                                      params={"name": host, "type": kind},
                                      headers={"Accept": "application/dns-json"})
                data = response.raise_for_status().json()
                if data.get("Status") != 0 or data.get("TC"):
                    raise ValueError
                for record in data.get("Answer", []):
                    ttl = min(ttl, int(record.get("TTL", 0)))
                    if record["type"] in (1, 28):
                        addresses.append(ipaddress.ip_address(record["data"]))
    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
        raise ValueError("代理 DNS 校验失败，请检查中转站域名和代理节点") from None
    if addresses and ttl > 0:
        with _lock:
            if len(_cache) >= 512:
                _cache.pop(next(iter(_cache)))
            _cache[key] = (time.monotonic() + ttl, addresses)
    return addresses


def public_address(host: str, proxy=None) -> str:
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        if proxy:
            addresses = _proxy_addresses(host, proxy)
        else:
            try:
                records = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
            except (OSError, UnicodeError):
                raise ValueError("无法解析中转站地址，请检查域名") from None
            addresses = [ipaddress.ip_address(record[4][0]) for record in records]
    if not addresses:
        raise ValueError("无法解析中转站地址，请检查域名")
    for ip in addresses:
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise ValueError("请填写公网中转站地址")
    return str(next((ip for ip in addresses if ip.version == 4), addresses[0]))


def _host_allowlist(allowed_hosts) -> set[str] | None:
    if allowed_hosts is None:
        return None
    if isinstance(allowed_hosts, str):
        allowed_hosts = (allowed_hosts,)
    return {str(host).strip().lower() for host in allowed_hosts if str(host).strip()}


def request_hooks(proxy: str | None, *, asynchronous: bool = False,
                  allowed_hosts=None, validate_proxy_dns: bool = True) -> dict:
    """Return httpx request hooks enforcing the shared destination policy.

    ``allowed_hosts`` optionally pins the destination hostname allowlist for
    fixed-origin clients.  For those clients ``validate_proxy_dns=False`` may
    be used when an HTTP(S) proxy tunnels TLS via CONNECT: the proxy resolves
    the allowlisted hostname, the request never carries a user-controlled URL,
    and TLS still verifies the original hostname.  Generic/relay callers keep
    the full proxy DoH validation and IP pinning by default.
    """
    allowed = _host_allowlist(allowed_hosts)

    def check(request: httpx.Request) -> None:
        url = request.url
        if url.scheme not in ('http', 'https') or not url.host or url.userinfo:
            raise httpx.ConnectError("中转站地址无效", request=request)
        host = url.raw_host.decode('ascii')
        if allowed is not None and host.lower() not in allowed:
            raise httpx.ConnectError("目标地址不在允许的固定域名内", request=request)
        proxy_tunnel = bool(
            proxy and url.scheme == 'https' and urlsplit(proxy).scheme in ('http', 'https')
        )
        if proxy_tunnel and not validate_proxy_dns:
            request.headers['Host'] = url.netloc.decode('ascii')
            return
        try:
            address = public_address(host, proxy)
        except ValueError as exc:
            raise httpx.ConnectError(str(exc), request=request) from None
        request.headers['Host'] = url.netloc.decode('ascii')
        # HTTP CONNECT uses the original authority for TLS. Its configured proxy
        # must enforce the same outbound policy at its own resolver.
        if proxy_tunnel:
            return
        request.extensions['sni_hostname'] = host
        request.url = url.copy_with(host=address)

    async def async_check(request: httpx.Request) -> None:
        await asyncio.to_thread(check, request)

    return {'request': [async_check if asynchronous else check]}
