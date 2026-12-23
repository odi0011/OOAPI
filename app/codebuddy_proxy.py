"HTTPS proxies receive hostnames via CONNECT. Never pin a local CDN IP."
from functools import lru_cache
from urllib.parse import urlsplit
import socket
import ssl
import httpx


def failure(exc, proxy):
    route = "代理链路" if proxy else "直连"
    cause = exc
    while cause:
        if isinstance(cause, socket.gaierror):
            return route + " DNS 解析失败"
        if isinstance(cause, ssl.SSLCertVerificationError):
            return route + " TLS 证书验证失败"
        cause = cause.__cause__
    if isinstance(exc, httpx.ProxyError):
        return "代理拒绝连接或隧道建立失败"
    if isinstance(exc, httpx.ConnectTimeout):
        return route + "连接超时（TCP/TLS）"
    if isinstance(exc, httpx.TimeoutException):
        return route + "请求超时"
    return route + "连接失败（" + type(exc).__name__ + "）"


@lru_cache(maxsize=8)
def _pool(proxy):
    return httpx.HTTPTransport(proxy=proxy, trust_env=False,
        limits=httpx.Limits(max_connections=48, max_keepalive_connections=8, keepalive_expiry=45))


class _Shared(httpx.BaseTransport):
    # Clients own headers and cookies. Only the TLS pool survives client.close().
    def __init__(self, proxy):
        self.pool = _pool(proxy)

    def handle_request(self, request):
        try:
            return self.pool.handle_request(request)
        except (httpx.ConnectTimeout, httpx.ConnectError) as exc:
            if "CERTIFICATE_VERIFY_FAILED" in str(exc):
                raise
            return self.pool.handle_request(request)


def mounts(url, proxy):
    if proxy and urlsplit(url).hostname == "www.codebuddy.ai":
        return {"https://www.codebuddy.ai": _Shared(proxy)}
    return {}
