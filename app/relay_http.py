"""Destination policy shared by panel and gateway relay requests."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit

import httpx


def public_address(host: str) -> str:
    try:
        records = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise ValueError("无法解析中转站地址，请检查域名") from None
    addresses = [ipaddress.ip_address(record[4][0]) for record in records]
    for ip in addresses:
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise ValueError("请填写公网中转站地址")
    if not addresses:
        raise ValueError("无法解析中转站地址，请检查域名")
    return str(next((ip for ip in addresses if ip.version == 4), addresses[0]))


def request_hooks(proxy: str | None, *, asynchronous: bool = False) -> dict:
    def check(request: httpx.Request) -> None:
        url = request.url
        if url.scheme not in ('http', 'https') or not url.host or url.userinfo:
            raise httpx.ConnectError("中转站地址无效", request=request)
        host = url.raw_host.decode('ascii')
        try:
            address = public_address(host)
        except ValueError as exc:
            raise httpx.ConnectError(str(exc), request=request) from None
        request.headers['Host'] = url.netloc.decode('ascii')
        # HTTP CONNECT uses the original authority for TLS. Its configured proxy
        # must enforce the same outbound policy at its own resolver.
        if proxy and url.scheme == 'https' and urlsplit(proxy).scheme in ('http', 'https'):
            return
        request.extensions['sni_hostname'] = host
        request.url = url.copy_with(host=address)

    async def async_check(request: httpx.Request) -> None:
        await asyncio.to_thread(check, request)

    return {'request': [async_check if asynchronous else check]}
