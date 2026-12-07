"""Save a fetched email to a self-contained .html file.

Inline images referenced by cid: are embedded as base64 data URIs so the file
renders correctly offline. Non-inline attachments are written next to the html
and linked at the top of the page.
"""
from __future__ import annotations

import base64
import html as html_lib
import re
from datetime import datetime
from pathlib import Path

from .imap_client import FetchedEmail

_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def _slug(text: str, maxlen: int = 40) -> str:
    # Windows forbids names ending in '.' or ' ', so strip those too (not just '_').
    s = _SAFE.sub("_", text or "").strip("._- ")
    s = s[:maxlen].strip("._- ")   # trim again after truncation
    return s or "mail"


def export_email(mail: FetchedEmail, account_email: str, out_dir: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    folder = out_dir / _slug(account_email) / f"{stamp}_{_slug(mail.subject)}"
    folder.mkdir(parents=True, exist_ok=True)

    body = mail.html or f"<pre>{html_lib.escape(mail.text)}</pre>"
    saved_links: list[str] = []

    for att in mail.attachments:
        payload = att.payload
        if not payload:
            continue
        if att.content_id and att.content_disposition != "attachment":
            # inline image -> embed as data URI
            cid = att.content_id.strip("<>")
            mime = att.content_type or "application/octet-stream"
            data = base64.b64encode(payload).decode()
            body = body.replace(f"cid:{cid}", f"data:{mime};base64,{data}")
        else:
            # real attachment -> write to disk, link it
            name = _slug(att.filename or "attachment")
            (folder / name).write_bytes(payload)
            saved_links.append(name)

    header = (
        "<div style='font-family:sans-serif;border-bottom:1px solid #ccc;"
        "padding:8px;margin-bottom:8px;color:#333'>"
        f"<b>From:</b> {html_lib.escape(mail.from_)}<br>"
        f"<b>Subject:</b> {html_lib.escape(mail.subject)}<br>"
        f"<b>Date:</b> {html_lib.escape(mail.date)}<br>"
        f"<b>Account:</b> {html_lib.escape(account_email)}"
    )
    if saved_links:
        links = " ".join(f"<a href='{n}'>{html_lib.escape(n)}</a>" for n in saved_links)
        header += f"<br><b>Attachments:</b> {links}"
    header += "</div>"

    page = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        "</head><body>" + header + body + "</body></html>"
    )
    html_path = folder / "email.html"
    html_path.write_text(page, encoding="utf-8")
    return html_path
