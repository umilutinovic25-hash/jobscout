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
