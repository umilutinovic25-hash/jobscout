"""Small dependency-free HTML renderer for the local approval review screen."""
from __future__ import annotations

import html
import json
from typing import Any


def _text(value: Any) -> str:
    return html.escape(str(value), quote=True)


def render_review_page(
    run: dict[str, Any],
    requests: list[dict[str, Any]],
    artifacts: dict[str, dict[str, Any] | None],
    *,
    can_decide: bool,
) -> str:
    """Render a redacted, owner-scoped review page with no raw CV input."""
    sections: list[str] = []
    for request in requests:
        artifact = artifacts.get(request.get("artifact_id"))
        preview = json.dumps(request.get("preview", {}), ensure_ascii=False, sort_keys=True, indent=2)
        artifact_content = str((artifact or {}).get("content", ""))[:20_000]
        form = ""
        if can_decide and request.get("kind") == "artifact_approval" and request.get("status") == "pending":
            request_id = _text(request["id"])
            version = int(request.get("version", 1))
            form = f"""
              <form method=\"post\" action=\"/review/{_text(run['id'])}/approvals/{request_id}\">
                <input type=\"hidden\" name=\"expected_request_version\" value=\"{version}\">
                <input type=\"hidden\" name=\"idempotency_key\" value=\"ui-{request_id}-{version}\">
                <label>Reason <input name=\"reason\" maxlength=\"2000\"></label>
                <button name=\"decision\" value=\"approve\" type=\"submit\">Approve exact artifact</button>
                <button name=\"decision\" value=\"reject\" type=\"submit\">Reject</button>
              </form>
            """
        sections.append(f"""
          <section>
            <h2>{_text(request.get('kind'))} — {_text(request.get('status'))}</h2>
            <p>Request version: {_text(request.get('version'))}; expires: {_text(request.get('expires_at'))}</p>
            <h3>Redacted preview</h3><pre>{_text(preview)}</pre>
            <h3>Immutable artifact</h3><pre>{_text(artifact_content)}</pre>
            {form}
          </section>
        """)
    if not sections:
        sections.append("<p>No human requests.</p>")
    return f"""<!doctype html>
<html lang=\"en\"><head><meta charset=\"utf-8\"><title>JobScout review</title>
<style>body{{font-family:system-ui;max-width:960px;margin:2rem auto;padding:0 1rem}}pre{{white-space:pre-wrap;background:#f4f4f4;padding:1rem;border-radius:6px}}section{{border:1px solid #ddd;padding:1rem;margin:1rem 0}}button{{margin:1rem .5rem 0 0;padding:.5rem .8rem}}</style>
</head><body>
<h1>JobScout review</h1>
<p>Run <code>{_text(run.get('id'))}</code> · status <strong>{_text(run.get('status'))}</strong> · role {_text('approver' if can_decide else 'viewer')}</p>
{''.join(sections)}
</body></html>"""
