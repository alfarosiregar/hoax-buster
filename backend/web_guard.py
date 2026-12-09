"""Validasi URL dan pengambilan HTML yang aman dari SSRF."""

import ipaddress
import socket
import urllib.parse
import urllib.request

MAX_BYTES = 250_000
TIMEOUT = 6.0
_BLOCKED_SUFFIXES = (".local", ".internal", ".localhost")


class UnsafeURLError(ValueError):
    """URL ditolak: skema terlarang atau mengarah ke jaringan internal."""


def _resolve(host: str, port: int) -> set:
    infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    return {info[4][0] for info in infos}


def _is_blocked(addr: ipaddress._BaseAddress) -> bool:
    return any(
        (
            addr.is_private,
            addr.is_loopback,
            addr.is_link_local,
            addr.is_reserved,
            addr.is_multicast,
            addr.is_unspecified,
        )
    )


def validate_url(url: str) -> str:
    """Tolak URL non-http(s) dan host yang menuju jaringan internal."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise UnsafeURLError("Hanya URL http/https yang diizinkan")
    host = (parsed.hostname or "").strip("[]").lower()
    if not host:
        raise UnsafeURLError("URL tanpa host")
    if host == "localhost" or host.endswith(_BLOCKED_SUFFIXES):
        raise UnsafeURLError("Host internal tidak diizinkan")

    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if _is_blocked(literal):
            raise UnsafeURLError("Alamat IP internal tidak diizinkan")
        return url

    try:
        addresses = _resolve(host, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror as exc:
        raise UnsafeURLError("Host tidak dapat di-resolve") from exc

    for address in addresses:
        if _is_blocked(ipaddress.ip_address(address)):
            raise UnsafeURLError("Host mengarah ke jaringan internal")
    return url


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validasi setiap lompatan redirect agar tidak lolos ke jaringan internal."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_SafeRedirectHandler)


def fetch_html(url: str, timeout: float = TIMEOUT, max_bytes: int = MAX_BYTES) -> str:
    """Ambil HTML setelah URL lolos validasi."""
    validate_url(url)
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "id-ID,id;q=0.9,en;q=0.7",
        },
    )
    with _OPENER.open(request, timeout=timeout) as response:
        validate_url(response.geturl())
        content_type = response.headers.get("Content-Type", "").lower()
        if "html" not in content_type and "xml" not in content_type:
            return ""
        return response.read(max_bytes).decode("utf-8", errors="ignore")
