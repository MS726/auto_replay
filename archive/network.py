import ipaddress
import sys
from urllib.parse import urlsplit

from requests.utils import get_environ_proxies, select_proxy, should_bypass_proxies


def windows_proxy(url):
    """Honor explicit proxy settings before consulting Windows proxy discovery."""
    if sys.platform != "win32" or select_proxy(url, get_environ_proxies(url)):
        return None
    if should_bypass_proxies(url, no_proxy=None):
        return None

    from PySide6.QtCore import QUrl
    from PySide6.QtNetwork import QNetworkProxy, QNetworkProxyFactory, QNetworkProxyQuery

    for proxy in QNetworkProxyFactory.systemProxyForQuery(QNetworkProxyQuery(QUrl(url))):
        kind = proxy.type()
        if kind == QNetworkProxy.ProxyType.NoProxy:
            return None
        if kind not in {QNetworkProxy.ProxyType.HttpProxy, QNetworkProxy.ProxyType.HttpCachingProxy}:
            continue
        host = proxy.hostName()
        if not host or not proxy.port() or any(c in host for c in "/@?#\\"):
            continue
        if ":" in host:
            try:
                host = f"[{ipaddress.IPv6Address(host.strip('[]'))}]"
            except ValueError:
                continue
        return f"http://{host}:{proxy.port()}"
    return None


def proxies_for(url):
    proxy = windows_proxy(url)
    return {urlsplit(url).scheme: proxy} if proxy else None


class BrowserTransportError(Exception):
    pass
