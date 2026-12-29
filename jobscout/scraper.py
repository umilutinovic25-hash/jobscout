"""Fetch a job posting URL and reduce it to clean text."""
from __future__ import annotations

import ipaddress
import socket

import httpx
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9,sr;q=0.8",
}

# Below this many characters the page is almost certainly JS-rendered
# and the HTML we got contains no real posting.
MIN_USEFUL_CHARS = 400
MAX_PAGE_BYTES = 5_000_000
MAX_REDIRECTS = 5

STRIP_TAGS = ["script", "style", "noscript", "header", "footer", "nav", "svg", "iframe"]


class ScrapeError(Exception):
    pass


def html_to_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(STRIP_TAGS):
        tag.decompose()
    lines = (line.strip() for line in soup.get_text("\n").splitlines())
    return "\n".join(line for line in lines if line)


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.partition("%")[0])
    if ip.version == 6:
        nat64 = ip in ipaddress.ip_network("64:ff9b::/96")
        embedded = ipaddress.ip_address(int(ip) & 0xFFFFFFFF) if nat64 else ip.ipv4_mapped or ip.sixtofour
        ip = embedded or ip
    return ip.is_global and not ip.is_multicast


def _public_address(host: str, port: int) -> str:
    """Resolve a host, refusing it if any of its addresses is not public."""
    try:
        found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise ScrapeError(f"Failed to resolve {host}: {exc}") from exc
    addresses = [str(entry[4][0]) for entry in found]
    if not addresses or not all(_is_public(address) for address in addresses):
        raise ScrapeError(f"Refusing to fetch {host}: it is not a public address")
    return addresses[0]


def _transport() -> httpx.BaseTransport:
    return httpx.HTTPTransport()


def _download(url: str, timeout: float) -> str:
    """GET a public page. Each hop connects to the exact address that was checked,
    so neither a redirect nor a DNS change can reach the local network."""
    try:
        target = httpx.URL(url)
        with httpx.Client(transport=_transport(), timeout=timeout, trust_env=False) as client:
            for _ in range(MAX_REDIRECTS + 1):
                if target.scheme not in {"http", "https"} or not target.host:
                    raise ScrapeError(f"Not an http(s) URL: {target}")
                port = target.port or (443 if target.scheme == "https" else 80)
                pinned = target.copy_with(host=_public_address(target.host, port), userinfo=b"")
                client.cookies.clear()  # hops share an IP-based URL, never share cookies
                with client.stream(
                    "GET", pinned,
                    headers={**HEADERS, "Host": target.netloc.decode("ascii")},
                    extensions={"sni_hostname": target.raw_host.decode("ascii")},
                ) as resp:
                    if resp.has_redirect_location:
                        target = target.join(resp.headers["location"])
                        continue
                    if resp.is_error:
                        raise ScrapeError(f"Failed to fetch {target}: HTTP {resp.status_code}")
                    body = bytearray()
                    for chunk in resp.iter_bytes():
                        body += chunk
                        if len(body) > MAX_PAGE_BYTES:
                            raise ScrapeError(f"Page is too large: {target}")
                    content_type = resp.headers.get("content-type", "text/html")
                    return httpx.Response(200, headers={"content-type": content_type}, content=bytes(body)).text
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise ScrapeError(f"Failed to fetch {url}: {exc}") from exc
    raise ScrapeError(f"Too many redirects: {url}")


def fetch_job_text(url: str, timeout: float = 20.0) -> str:
    text = html_to_text(_download(url, timeout))
    if len(text) < MIN_USEFUL_CHARS:
        raise ScrapeError(
            f"Page returned only {len(text)} characters of text — it is probably "
            "rendered with JavaScript. Copy the posting text and use: "
            "jobscout add --file posting.txt (or --text '...')"
        )
    return text
