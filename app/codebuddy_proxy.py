"HTTPS proxies receive hostnames via CONNECT. Never pin a local CDN IP."
from functools import lru_cache
from urllib.parse import urlsplit
import socket
import ssl
import httpx
import certifi

HOST = "www.codebuddy.ai"
# Published CNAME. Resolve only at the configured proxy, never pin an edge IP.
EDGE = "www.codebuddy.ai.eo.dnse2.com"


class _OriginTLS(ssl.SSLContext):
    # httpcore normally derives TLS identity from the CONNECT authority.
    # Only this dedicated pool dials the DNS alias, always verify the origin.
    def wrap_socket(self, sock, *, server_hostname=None, **kwargs):
        if server_hostname != EDGE:
            raise ssl.SSLError("unexpected CodeBuddy tunnel destination")
        return super().wrap_socket(sock, server_hostname=HOST, **kwargs)

    def wrap_bio(self, incoming, outgoing, *, server_hostname=None, **kwargs):
        if server_hostname != EDGE:
            raise ssl.SSLError("unexpected CodeBuddy tunnel destination")
        return super().wrap_bio(incoming, outgoing, server_hostname=HOST, **kwargs)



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
    if not proxy:
        raise ValueError("CodeBuddy requires a proxy")
    context = _OriginTLS(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=certifi.where())
    return httpx.HTTPTransport(proxy=proxy, trust_env=False, verify=context,
        limits=httpx.Limits(max_connections=48, max_keepalive_connections=8, keepalive_expiry=45))


class _Shared(httpx.BaseTransport):
    # Clients own headers and cookies. Only the TLS pool survives client.close().
    def __init__(self, proxy):
        self.pool = _pool(proxy)

    def handle_request(self, request):
        if request.url.host != HOST or request.url.scheme != "https" or request.url.port not in (None, 443):
            raise httpx.ConnectError("unexpected CodeBuddy origin", request=request)
        # Leave the original URL, HTTP Host, body and authentication unchanged.
        request = httpx.Request(request.method, request.url, headers=request.headers,
                                stream=request.stream, extensions=request.extensions)
        request.url = request.url.copy_with(host=EDGE)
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
