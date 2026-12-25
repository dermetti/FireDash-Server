# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Render only explicit application links. All other content is display text."""

from html import escape
from urllib.parse import urlsplit


def html_body(text: str, *, url: str | None = None, label: str = "") -> str:
    paragraphs = escape(text).replace("\r\n", "\n").replace("\r", "\n").split("\n\n")
    content = "".join("<p>" + part.replace("\n", "<br>") + "</p>" for part in paragraphs)
    if url is not None:
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or not label
        ):
            raise ValueError("Invalid transactional link.")
        content += (
            f'<p><a href="{escape(url)}" style="color:#0645ad;text-decoration:underline">'
            f"{escape(label)}</a></p>"
        )
    return (
        '<html lang="de"><body style="font:16px/1.5 Arial,Helvetica,sans-serif;'
        'color:#222;background:#fff;text-align:left">' + content + "</body></html>"
    )


def linked_body(text: str, url: str, label: str) -> tuple[str, str]:
    return text + "\n\n" + url, html_body(text, url=url, label=label)
