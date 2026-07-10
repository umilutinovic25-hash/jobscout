"""Fetch a job posting URL and reduce it to clean text."""
from __future__ import annotations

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

STRIP_TAGS = ["script", "style", "noscript", "header", "footer", "nav", "svg", "iframe"]


class ScrapeError(Exception):
    pass


def html_to_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(STRIP_TAGS):
        tag.decompose()
    lines = (line.strip() for line in soup.get_text("\n").splitlines())
    return "\n".join(line for line in lines if line)


def fetch_job_text(url: str, timeout: float = 20.0) -> str:
    try:
        resp = httpx.get(url, headers=HEADERS, timeout=timeout, follow_redirects=True)
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        raise ScrapeError(f"Failed to fetch {url}: {exc}") from exc

    text = html_to_text(resp.text)
    if len(text) < MIN_USEFUL_CHARS:
        raise ScrapeError(
            f"Page returned only {len(text)} characters of text — it is probably "
            "rendered with JavaScript. Copy the posting text and use: "
            "jobscout add --file posting.txt (or --text '...')"
        )
    return text
