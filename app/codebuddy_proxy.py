"""Resolve CodeBuddy's CDN locally for a loopback HTTP CONNECT proxy.

HTTPX uses the CONNECT target as the TLS hostname. Keep the original service
name for both SNI and certificate verification when the target is an IP.
"""

import ipaddress
import socket
import ssl
from urllib.parse import urlsplit

import httpx

HOST = 'www.codebuddy.ai'


class _ServiceTLS(ssl.SSLContext):
    def wrap_socket(self, sock, **kwargs):
        kwargs['server_hostname'] = HOST
        return super().wrap_socket(sock, **kwargs)


class _LocalConnect(httpx.HTTPTransport):
    def __init__(self, proxy: str):
        context = _ServiceTLS(ssl.PROTOCOL_TLS_CLIENT)
        context.load_default_certs()
        super().__init__(verify=context, proxy=proxy, trust_env=False)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.host != HOST or request.url.scheme != 'https' or request.url.port not in (None, 443):
            raise httpx.ConnectError('CodeBuddy 服务地址不匹配', request=request)
        try:
            addresses = socket.getaddrinfo(HOST, 443, socket.AF_INET, socket.SOCK_STREAM)
            ip = next(row[4][0] for row in addresses if ipaddress.ip_address(row[4][0]).is_global)
        except (OSError, StopIteration, ValueError):
            raise httpx.ConnectError('无法解析 CodeBuddy 国际版地址', request=request) from None
        # Retain the original URL for cookies and redirects on the outer client.
        headers = request.headers.copy()
        headers['Host'] = HOST
        pinned = httpx.Request(request.method, request.url.copy_with(host=ip), headers=headers,
                               stream=request.stream, extensions=request.extensions)
        return super().handle_request(pinned)


def mounts(url: str, proxy: str | None) -> dict:
    if not proxy or urlsplit(url).hostname != HOST:
        return {}
    parts = urlsplit(proxy)
    if parts.scheme != 'http' or parts.hostname not in ('127.0.0.1', 'localhost', '::1'):
        return {}
    return {f'https://{HOST}': _LocalConnect(proxy)}
