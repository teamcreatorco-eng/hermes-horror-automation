"""Small Bot API adapter for owner binding and scene galleries with TLS-SNI IPv4 fallback."""
import ipaddress
import os
from pathlib import Path
import ssl
import time

from runtime.tls_bundle import tls_verify_context

_TELEGRAM_HOST = "api.telegram.org"
_SEED_FALLBACK_IPS = ("149.154.166.110", "149.154.167.220")


def _tls_verify():
    """Return a strict SSLContext using configured bundle, Windows-cached CA bundle, or certifi."""
    return tls_verify_context()


def _valid_ipv4(value: str) -> str | None:
    try:
        addr = ipaddress.ip_address(str(value).strip())
    except ValueError:
        return None
    if addr.version == 4 and not (addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_unspecified):
        return str(addr)
    return None


def _discover_fallback_ips(httpx_mod) -> list[str]:
    """Discover Telegram Bot API A-records over DoH when primary DNS/TCP fails."""
    ips: list[str] = []
    providers = (
        ("https://dns.google/resolve", {"name": _TELEGRAM_HOST, "type": "A"}, {}),
        ("https://cloudflare-dns.com/dns-query", {"name": _TELEGRAM_HOST, "type": "A"}, {"Accept": "application/dns-json"}),
    )
    try:
        with httpx_mod.Client(timeout=4.0, verify=_tls_verify()) as client:
            for url, params, headers in providers:
                try:
                    resp = client.get(url, params=params, headers=headers)
                    for ans in resp.json().get("Answer", []):
                        if ans.get("type") == 1:
                            ip = _valid_ipv4(ans.get("data", ""))
                            if ip and ip not in ips:
                                ips.append(ip)
                except Exception:
                    continue
    except Exception:
        pass
    for seed in _SEED_FALLBACK_IPS:
        if seed not in ips:
            ips.append(seed)
    return ips


class Telegram:
    def __init__(self, token):
        if not token or ':' not in token:
            raise ValueError('Set TELEGRAM_BOT_TOKEN in the local .env')
        self._base = 'https://api.telegram.org/bot'+token+'/'
        self._sticky_ip: str | None = None
        self._fallback_ips: list[str] | None = None
        self._verify = _tls_verify()
        self._http_client = None

    def _get_pooled_client(self, httpx_mod, timeout):
        """Reuse a persistent HTTP/TLS connection when httpx.Client is unpatched."""
        is_native = getattr(httpx_mod.Client, "__module__", "") == "httpx._client"
        if not is_native:
            return httpx_mod.Client(timeout=timeout, verify=self._verify), True
        if self._http_client is None or getattr(self._http_client, "is_closed", False):
            self._http_client = httpx_mod.Client(timeout=timeout, verify=self._verify)
        return self._http_client, False

    def _reset_pooled_client(self) -> None:
        if self._http_client is not None:
            try:
                self._http_client.close()
            except Exception:
                pass
            self._http_client = None

    def _candidates(self, httpx_mod) -> list[str | None]:
        order: list[str | None] = [self._sticky_ip, None] if self._sticky_ip else [None]
        if self._fallback_ips is None:
            self._fallback_ips = list(_SEED_FALLBACK_IPS)
        for ip in self._fallback_ips:
            if ip not in order:
                order.append(ip)
        # On repeated failure we also expand via DoH once.
        return order

    def call(self, method, data=None, files=None):
        import httpx

        positions = [(value[1], value[1].tell()) for value in (files or {}).values()]
        timeout = httpx.Timeout(240.0, connect=15.0, write=240.0) if files else httpx.Timeout(60.0, connect=10.0)
        doh_expanded = False
        net_attempts = 0
        flood_waits = 0

        while True:
            candidates = self._candidates(httpx)
            response = None
            payload = None
            idx = 0
            while idx < len(candidates):
                ip = candidates[idx]
                idx += 1
                for stream, position in positions:
                    stream.seek(position)
                client = None
                should_close = False
                try:
                    client, should_close = self._get_pooled_client(httpx, timeout)
                    req = client.build_request("POST", self._base + method, data=data or {}, files=files)
                    if ip is not None:
                        headers = req.headers.copy()
                        headers["host"] = _TELEGRAM_HOST
                        req = httpx.Request(
                            method=req.method,
                            url=req.url.copy_with(host=ip),
                            headers=headers,
                            stream=req.stream,
                            extensions={**req.extensions, "sni_hostname": _TELEGRAM_HOST},
                        )
                    response = client.send(req)
                    payload = response.json()
                    if ip is not None:
                        self._sticky_ip = ip
                    break
                except httpx.TransportError:
                    self._reset_pooled_client()
                    if ip is not None and ip == self._sticky_ip:
                        self._sticky_ip = None
                    if not doh_expanded:
                        doh_expanded = True
                        for discovered in _discover_fallback_ips(httpx):
                            if discovered not in candidates:
                                candidates.append(discovered)
                    response = None
                    continue
                except Exception:
                    response = None
                    break
                finally:
                    if should_close and client is not None:
                        try:
                            client.close()
                        except Exception:
                            pass

            if response is None:
                if net_attempts < 2:
                    net_attempts += 1
                    time.sleep(1.5 * net_attempts)
                    continue
                raise RuntimeError('Telegram ' + method + ' connection failed. Check network/TLS and retry this stage; credentials withheld.') from None
            if response.status_code == 429:
                if flood_waits < 6:
                    flood_waits += 1
                    retry_after = int((payload or {}).get('parameters', {}).get('retry_after', 2))
                    time.sleep(min(65, max(1, retry_after) + 1))
                    continue
                raise RuntimeError('Telegram rate limit persists; resume later.')
            if not response.is_success or not (payload or {}).get('ok'):
                raise RuntimeError('Telegram ' + method + ' failed (HTTP ' + str(response.status_code) + '). Credentials withheld.')
            return payload['result']
