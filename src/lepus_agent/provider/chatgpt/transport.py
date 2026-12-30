"""HTTP transport for the two fixed ChatGPT origins."""

from urllib.parse import urlsplit
from urllib.request import getproxies_environment, proxy_bypass_environment

import httpx2

from lepus_agent.provider.base import ProviderError


def client(origin: str, *, timeout: float = 15) -> httpx2.AsyncClient:
    # Only opt in to the process HTTPS proxy. Never read workspace settings,
    # override the TLS trust store, or forward credentials on a redirect.
    proxies = getproxies_environment()
    proxy = proxies.get("https")
    if proxy and proxy_bypass_environment(urlsplit(origin).netloc, proxies):
        proxy = None
    try:
        return httpx2.AsyncClient(
            proxy=proxy, trust_env=False, follow_redirects=False, timeout=timeout
        )
    except ValueError, ImportError, httpx2.InvalidURL:
        # Parsing errors can include the proxy username and password.
        raise ProviderError("无法连接 ChatGPT，请检查终端的 HTTPS 代理设置") from None
