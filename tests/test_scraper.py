import httpx
import pytest

from jobscout import scraper
from jobscout.scraper import html_to_text

HTML = """
<html>
  <head><title>Job</title><style>body { color: red }</style></head>
  <body>
    <nav>Home | Jobs | About</nav>
    <script>console.log('tracking');</script>
    <main>
      <h1>AI Engineer</h1>
      <p>We are hiring an AI Engineer in Belgrade.</p>
      <ul><li>Python</li><li>RAG experience</li></ul>
    </main>
    <footer>© 2026 ACME</footer>
  </body>
</html>
"""


def test_strips_chrome_and_scripts():
    text = html_to_text(HTML)
    assert "AI Engineer" in text
    assert "RAG experience" in text
    assert "console.log" not in text
    assert "color: red" not in text
    assert "Home | Jobs" not in text
    assert "© 2026" not in text


def test_no_blank_lines():
    text = html_to_text(HTML)
    assert "" not in text.splitlines()


PAGE = "<html><body><main>" + "AI Engineer in Belgrade. " * 40 + "</main></body></html>"


def _serve(monkeypatch, addresses, handler):
    seen = []

    def resolve(host, port, *_args, **_kwargs):
        return [(0, 0, 0, "", (ip, port)) for ip in addresses[host]]

    def handle(request):
        seen.append(request)
        return handler(request)

    monkeypatch.setattr(scraper.socket, "getaddrinfo", resolve)
    monkeypatch.setattr(scraper, "_transport", lambda: httpx.MockTransport(handle))
    return seen


def test_fetch_connects_to_the_checked_address(monkeypatch):
    seen = _serve(monkeypatch, {"jobs.test": ["93.184.215.14"]}, lambda _r: httpx.Response(200, html=PAGE))
    assert "AI Engineer" in scraper.fetch_job_text("https://jobs.test/a?b=1")
    assert str(seen[0].url) == "https://93.184.215.14/a?b=1"
    assert seen[0].headers["host"] == "jobs.test"
    assert seen[0].extensions["sni_hostname"] == "jobs.test"


@pytest.mark.parametrize("address", [
    "127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "100.64.0.1", "0.0.0.0", "224.0.0.1",
    "::1", "fd00::1", "fe80::1", "::ffff:127.0.0.1", "64:ff9b::7f00:1",
])
def test_fetch_refuses_non_public_addresses(monkeypatch, address):
    seen = _serve(monkeypatch, {"jobs.test": ["93.184.215.14", address]}, lambda _r: httpx.Response(200, html=PAGE))
    with pytest.raises(scraper.ScrapeError, match="public"):
        scraper.fetch_job_text("http://jobs.test/")
    assert seen == []


def test_fetch_checks_every_redirect(monkeypatch):
    seen = _serve(monkeypatch, {"jobs.test": ["93.184.215.14"], "inside.test": ["127.0.0.1"]},
                  lambda _r: httpx.Response(302, headers={"Location": "http://inside.test/admin"}))
    with pytest.raises(scraper.ScrapeError, match="public"):
        scraper.fetch_job_text("https://jobs.test/")
    assert len(seen) == 1


def test_fetch_follows_relative_redirects_and_limits_loops(monkeypatch):
    def handler(request):
        return httpx.Response(200, html=PAGE) if request.url.path == "/new" else httpx.Response(301, headers={"Location": "/new"})

    _serve(monkeypatch, {"jobs.test": ["93.184.215.14"]}, handler)
    assert "AI Engineer" in scraper.fetch_job_text("https://jobs.test/old")
    _serve(monkeypatch, {"jobs.test": ["93.184.215.14"]}, lambda _r: httpx.Response(301, headers={"Location": "/again"}))
    with pytest.raises(scraper.ScrapeError, match="redirects"):
        scraper.fetch_job_text("https://jobs.test/")


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://jobs.test/", "jobs.test", "http://", "http://[bad"])
def test_fetch_accepts_only_http_urls(url):
    with pytest.raises(scraper.ScrapeError):
        scraper.fetch_job_text(url)


def test_fetch_stops_at_the_size_limit(monkeypatch):
    monkeypatch.setattr(scraper, "MAX_PAGE_BYTES", 1000, raising=False)
    _serve(monkeypatch, {"jobs.test": ["93.184.215.14"]}, lambda _r: httpx.Response(200, html="x" * 5000))
    with pytest.raises(scraper.ScrapeError, match="too large"):
        scraper.fetch_job_text("https://jobs.test/")
