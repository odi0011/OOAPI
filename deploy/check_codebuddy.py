"Read-only proxy health check: python -m deploy.check_codebuddy ACCOUNT_ID."
import argparse
import httpx
from app import chat, codebuddy_proxy, db


def check(account_id):
    account = db.get_account_secret(account_id)
    if not account or account["app"] != "codebuddy_ai":
        raise SystemExit("请选择 CodeBuddy AI 账户")
    proxy = chat._proxy_for(account["app"], account["profile"])
    if not proxy:
        raise SystemExit("未绑定代理")
    # Anonymous control and destination probes. Never send account credentials.
    for url in ("https://www.workbuddy.ai/", "https://www.codebuddy.ai/v3/config"):
        connected = False

        def trace(name, info):
            nonlocal connected
            if name.endswith("start_tls.started"):
                connected = True

        try:
            with httpx.Client(proxy=proxy, trust_env=False, timeout=8, mounts=codebuddy_proxy.mounts(url, proxy)) as client:
                with client.stream("GET", url, extensions={"trace":trace}) as response:
                    print(url, "HTTP", response.status_code)
        except httpx.HTTPError as exc:
            print(url, "TLS 握手阶段" if connected else "连接阶段", codebuddy_proxy.failure(exc, proxy))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("account_id", type=int)
    check(parser.parse_args().account_id)
