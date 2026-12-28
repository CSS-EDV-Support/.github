#!/usr/bin/env python3
"""
Converts README.md to a BookStack Portable ZIP and optionally publishes it.
Optionally bundles a Bruno API test collection as downloadable attachment.

Unified script for all MesoXPO repositories. Repository-specific values
(book name, product tag, instance ID) are passed via CLI arguments.

The --upload mode uses an **upsert strategy**: the book is identified by name.
If it already exists, pages are updated in-place (preserving IDs, URLs,
permissions and comments).  New pages are created, obsolete pages deleted.
If no book exists yet, it is created from scratch.
Images are recognised by name and page.  A changed image is replaced in place
and keeps its URL.

Usage:
  python publish_to_bookstack.py --upload                          # Publish with defaults from H1
  python publish_to_bookstack.py --upload --book-name "MESO API"   # Override book name
  python publish_to_bookstack.py --upload --product-tag "MesoXPO,developer-docs"  # Multi-tag (comma-separated)
  python publish_to_bookstack.py --no-collection                   # Skip API test collection
  python publish_to_bookstack.py --readme OTHER.md                 # Use different source file

Environment variables for --upload:
  BOOKSTACK_URL          - BookStack instance URL (e.g. https://docs.example.com)
  BOOKSTACK_TOKEN_ID     - API token ID
  BOOKSTACK_TOKEN_SECRET - API token secret
"""

import argparse
import io
import json
import os
import re
import sys
import time
import unicodedata
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urljoin
from urllib.request import Request, urlopen


# ---------------------------------------------------------------------------
# Markdown inline -> HTML helpers (for book description which doesn't render MD)
# ---------------------------------------------------------------------------

def _md_inline_to_html(text: str) -> str:
    """Convert basic Markdown inline formatting to HTML."""
    # Code-Spans zuerst extrahieren und durch Platzhalter schuetzen: Sternchen
    # in Code (z.B. Wildcard-Muster wie `*.pdf;*.tif`) duerfen nicht von der
    # Bold-/Italic-Konvertierung als Hervorhebung interpretiert werden.
    code_spans: list[str] = []

    def _stash_code(m: re.Match) -> str:
        code_spans.append(m.group(1))
        return f"\x00{len(code_spans) - 1}\x00"

    text = re.sub(r'`(.+?)`', _stash_code, text)
    # Bold: **text** -> <strong>text</strong>
    text = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', text)
    # Italic: *text* -> <em>text</em>
    text = re.sub(r'\*(.+?)\*', r'<em>\1</em>', text)
    # Links: [text](url) -> <a href="url">text</a>
    text = re.sub(r'\[(.+?)\]\((.+?)\)', r'<a href="\2">\1</a>', text)

    # Inline code: `text` -> <code>text</code> (HTML-Sonderzeichen escapen,
    # damit z.B. Generics wie `List<int>` nicht als Tags interpretiert werden)
    def _restore_code(m: re.Match) -> str:
        code = code_spans[int(m.group(1))]
        code = code.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        return f"<code>{code}</code>"

    return re.sub(r'\x00(\d+)\x00', _restore_code, text)


def _description_to_html(description: str) -> str:
    """Convert book description (Markdown) to HTML."""
    if not description:
        return ""
    paragraphs = [p.strip() for p in description.split("\n\n") if p.strip()]
    html_parts: list[str] = []
    for para in paragraphs:
        if para == "---":
            continue
        if para.startswith("> "):
            inner = _md_inline_to_html(para[2:])
            html_parts.append(f"<blockquote><p>{inner}</p></blockquote>")
        else:
            html_parts.append(f"<p>{_md_inline_to_html(para)}</p>")
    return "".join(html_parts)


# ---------------------------------------------------------------------------
# README parsing
# ---------------------------------------------------------------------------

# Marker, ab dem der Rest der Datei vom Publish ausgenommen wird. Als HTML-
# Kommentar auf GitHub unsichtbar. Nuetzlich, wenn eine README zugleich
# ausfuehrliches Repo-README/Handbuch UND knappe Kunden-Produktseite ist:
# alles unterhalb des Markers bleibt in der Quelldatei, erscheint aber nicht
# im BookStack-Buch.
BOOKSTACK_IGNORE_BELOW_MARKER = "<!-- bookstack:ignore-below -->"


# YAML-Frontmatter am Dateianfang (--- ... ---) ist Metadaten, kein Inhalt. Er
# wird beim Lesen jeder Markdown-Quelle als Allererstes entfernt, noch vor dem
# Abschneiden am 'ignore-below'-Marker und vor jeder Aufteilung in Abschnitte.
# So landet er weder in der Buchbeschreibung noch auf einer Seite und stoert
# auch den Anker-Abgleich fuer Querbuch-Links nicht. Dateien ohne Frontmatter
# bleiben unveraendert.

def _split_frontmatter(text: str, source: str) -> tuple[list[str] | None, str]:
    """Trennt ein YAML-Frontmatter vom Text ab.

    Liefert (zeilen_zwischen_den_trennern, rest) oder (None, text), wenn die erste
    Zeile kein '---' ist (nachgestellte Leerzeichen erlaubt; eine BOM davor wird
    nur dann uebergangen, wenn Frontmatter folgt). Das Ende ist die naechste Zeile
    '---' oder '...'. Fehlt sie, wird ValueError geworfen: Ein Block, dessen Ende
    unbekannt ist, darf nie als Inhalt veroeffentlicht werden.
    """
    lines = text.split("\n")
    if lines[0].removeprefix("﻿").rstrip() != "---":
        return None, text
    for end in range(1, len(lines)):
        if lines[end].rstrip() in ("---", "..."):
            return lines[1:end], "\n".join(lines[end + 1:])
    raise ValueError(
        f"YAML frontmatter in {source} is not closed (missing '---' or '...')."
    )


def read_source_text(path: str) -> str:
    """Liest eine Markdown-Quelle (UTF-8) ohne YAML-Frontmatter."""
    return _split_frontmatter(Path(path).read_text(encoding="utf-8"), path)[1]


# Aus dem Frontmatter werden genau vier Felder zu BookStack-Tags (gleicher Name,
# Reihenfolge = Tag-Reihenfolge). Alle anderen Felder (title, description, ...)
# werden ignoriert. Getrennt wird nur bei Skalarwerten der ersten drei Felder.
FRONTMATTER_TAG_FIELDS = ("audience", "article-type", "applies-to", "updated")
FRONTMATTER_SPLIT_FIELDS = ("audience", "article-type", "applies-to")

_FRONTMATTER_KEY_LINE = re.compile(r"([A-Za-z0-9_-]+):(.*)")
_FRONTMATTER_LIST_LINE = re.compile(r"\s*-(?:\s+(.*))?")


def _unquote(value: str) -> str:
    """Entquotet einen YAML-Wert in "..." oder '...'; sonst unveraendert."""
    if len(value) >= 2 and value[0] == value[-1] == '"':
        return re.sub(r'\\(["\\])', r"\1", value[1:-1])
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1].replace("''", "'")
    return value


def _parse_frontmatter(lines: list[str], source: str) -> dict[str, str | list[str]]:
    """Liest eine kleine YAML-Teilmenge: 'schluessel: wert' und Blocklisten.

    Kein vollstaendiger YAML-Parser. Nicht unterstuetzte Konstrukte (Flow-Listen,
    Blockskalare, Verschachtelung, Zeilen ohne ':') machen das betroffene Feld
    ungueltig: Es fehlt im Ergebnis, bei einem der Tag-Felder mit WARNUNG. Der
    Block selbst wird in jedem Fall entfernt, nichts davon landet im Inhalt.
    """
    fields: dict[str, str | list[str]] = {}
    seen: set[str] = set()
    current: str | None = None

    def invalid(key: str) -> None:
        fields.pop(key, None)
        if key in FRONTMATTER_TAG_FIELDS:
            print(f"  WARNUNG: Frontmatter-Feld '{key}' in {source} nicht unterstuetzt, "
                  "wird ignoriert.")

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key_match = _FRONTMATTER_KEY_LINE.fullmatch(line)
        if key_match:
            key, rest = key_match.group(1), key_match.group(2).strip()
            if key in seen and key in FRONTMATTER_TAG_FIELDS:
                print(f"  WARNUNG: Frontmatter-Feld '{key}' in {source} mehrfach angegeben, "
                      "der letzte Wert gilt.")
            seen.add(key)
            if not rest:
                fields[key] = []
                current = key
            elif rest[0] in "[{|>&*!":
                invalid(key)
                current = None
            else:
                fields[key] = _unquote(rest)
                current = key
            continue
        list_match = _FRONTMATTER_LIST_LINE.fullmatch(line)
        if list_match and current is not None and isinstance(fields.get(current), list):
            fields[current].append(_unquote((list_match.group(1) or "").strip()))
            continue
        if current is not None:
            invalid(current)
            current = None
    return fields


def _split_tag_values(value: str) -> list[str]:
    """Trennt einen Skalarwert an Kommas ausserhalb runder Klammern."""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in value:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        if ch == "," and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf).strip())
    return parts


def _frontmatter_tags(fields: dict[str, str | list[str]]) -> list[dict]:
    """Leitet die BookStack-Tags aus den geparsten Feldern ab.

    Feste Feldreihenfolge, darin die Reihenfolge der Werte. Werte werden
    getrimmt, leere und doppelte (je Tag-Name) verworfen. Keine Laengenpruefung:
    Werte ueber 191 Zeichen kuerzt BookStack selbst.
    """
    tags: list[dict] = []
    for name in FRONTMATTER_TAG_FIELDS:
        if name not in fields:
            continue
        value = fields[name]
        if isinstance(value, list):
            items = value
        elif name in FRONTMATTER_SPLIT_FIELDS:
            items = _split_tag_values(value)
        else:
            items = [value]
        seen: set[str] = set()
        for item in items:
            item = item.strip()
            if item and item not in seen:
                seen.add(item)
                tags.append({"name": name, "value": item})
    return tags


def read_frontmatter_tags(path: str) -> list[dict]:
    """Liest die Tags aus dem Frontmatter einer Quelldatei.

    [] ohne Frontmatter oder ohne Tag-Felder, sonst [{"name", "value"}, ...].
    ValueError bei nicht geschlossenem Frontmatter. Warnungen des Parsers
    erscheinen bei jedem Aufruf.
    """
    lines, _ = _split_frontmatter(Path(path).read_text(encoding="utf-8"), path)
    if lines is None:
        return []
    return _frontmatter_tags(_parse_frontmatter(lines, path))


def split_readme_into_sections(readme_path: str) -> tuple[str, str, list[dict]]:
    """Split README.md by H2 headings. Returns (book_name, description, sections)."""
    content = read_source_text(readme_path)
    # Alles ab dem 'ignore-below'-Marker abschneiden (bleibt in der Quelldatei).
    content = content.split(BOOKSTACK_IGNORE_BELOW_MARKER, 1)[0]
    lines = content.split("\n")

    book_name = ""
    description_lines: list[str] = []
    sections: list[dict] = []
    current_title: str | None = None
    current_lines: list[str] = []
    in_intro = True
    in_html_img_block = False
    intro_image_html: list[str] = []

    for line in lines:
        if in_intro and line.startswith("# "):
            book_name = line.lstrip("# ").strip()
            continue

        if line.startswith("## "):
            if in_intro:
                description_lines = current_lines[:]
                in_intro = False
            elif current_title is not None:
                sections.append(
                    {"title": current_title, "content": "\n".join(current_lines).strip()}
                )
            current_title = line[3:].strip()
            current_lines = []
            continue

        if in_intro:
            stripped = line.strip()
            if stripped.startswith("[!["):
                continue
            # HTML-Bild-Bloecke (z.B. zentriertes Logo) erkennen und separat
            # erfassen, damit sie nicht in der Buchbeschreibung landen
            if stripped.startswith("<p") and "align" in stripped:
                in_html_img_block = True
                intro_image_html.append(line)
                continue
            if in_html_img_block:
                intro_image_html.append(line)
                if "</p>" in stripped:
                    in_html_img_block = False
                continue
            current_lines.append(line)
        else:
            current_lines.append(line)

    if current_title:
        sections.append(
            {"title": current_title, "content": "\n".join(current_lines).strip()}
        )

    # Erfasstes Logo-HTML an den Anfang der ersten Seite setzen
    if intro_image_html and sections:
        logo_block = "\n".join(intro_image_html).strip()
        sections[0]["content"] = logo_block + "\n\n" + sections[0]["content"]

    description = "\n".join(description_lines).strip()
    return book_name, description, sections


# ---------------------------------------------------------------------------
# API test collection bundling
# ---------------------------------------------------------------------------

def bundle_collection(collection_dir: str) -> tuple[bytes | None, str | None]:
    """ZIP a Bruno API collection directory. Returns (zip_bytes, filename) or (None, None)."""
    collection_path = Path(collection_dir)
    if not collection_path.exists():
        return None, None

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for file in sorted(collection_path.rglob("*")):
            if file.is_file():
                zf.write(file, file.relative_to(collection_path.parent))

    filename = f"{collection_path.name}.zip"
    return buf.getvalue(), filename


# ---------------------------------------------------------------------------
# BookStack Portable ZIP (offline export)
# ---------------------------------------------------------------------------

# Marker, mit dem eine H2-Sektion vom Publish ausgenommen wird. Als HTML-
# Kommentar auf GitHub unsichtbar, hier ausgewertet — nuetzlich, wenn eine
# README zugleich Repo-README (mit Entwickler-Abschnitten) und Kunden-
# Produktseite ist.
BOOKSTACK_IGNORE_MARKER = "<!-- bookstack:ignore -->"


def _section_ignored(section: dict) -> bool:
    """True, wenn die Sektion nicht publiziert werden soll.

    Ausgenommen sind das Inhaltsverzeichnis sowie jede Sektion, deren Inhalt
    den Marker ``<!-- bookstack:ignore -->`` enthaelt.
    """
    if section.get("title") == "Inhaltsverzeichnis":
        return True
    return BOOKSTACK_IGNORE_MARKER in section.get("content", "")


def _book_tags(product_tag: str, extra_tags: list[dict] | None = None) -> list[dict]:
    """Tags des Buchs: product (je Kommawert), source, generated, danach extra_tags.

    extra_tags sind die Tags aus dem YAML-Frontmatter der Quelldatei.
    """
    return [
        *[{"name": "product", "value": t.strip()} for t in product_tag.split(",") if t.strip()],
        {"name": "source", "value": "README.md"},
        {"name": "generated", "value": datetime.now().strftime("%Y-%m-%d")},
        *(extra_tags or []),
    ]


def build_data_json(
    book_name: str, description: str, sections: list[dict],
    product_tag: str, instance_id: str,
    attachment_files: list[dict] | None = None,
    images: dict[str, dict] | None = None,
    datei_anhaenge: dict[str, dict] | None = None,
    frontmatter_tags: list[dict] | None = None,
) -> dict:
    """Build the BookStack Portable ZIP data.json structure.

    ``images`` maps the path as written in the markdown to the entry produced by
    ``_collect_local_images``.  Inside the ZIP those references become
    ``[[bsexport:image:<id>]]`` tokens, the same mechanism the attachments use;
    the bytes travel in ``files/<name>`` (see ``create_zip``).

    ``datei_anhaenge`` does the same for links to local non-Markdown files
    (``_collect_local_attachments``): they become page attachments, and the link
    turns into ``[[bsexport:attachment:<id>]]``.

    ``frontmatter_tags`` (aus ``read_frontmatter_tags``) werden hinter den
    Buch-Tags product/source/generated angehaengt.
    """
    attachment_files = attachment_files or []
    images = images or {}
    datei_anhaenge = datei_anhaenge or {}
    # Fortlaufende IDs -- muessen nur innerhalb des Exports eindeutig sein.
    image_ids = {src: i + 1 for i, src in enumerate(images)}
    image_url_map = {src: f"[[bsexport:image:{i}]]" for src, i in image_ids.items()}
    # Anhang-IDs teilen sich den Nummernkreis mit der Bruno-Collection.
    anhang_basis = len(attachment_files)
    anhang_ids = {src: anhang_basis + i + 1 for i, src in enumerate(datei_anhaenge)}
    anhang_url_map = {src: f"[[bsexport:attachment:{i}]]" for src, i in anhang_ids.items()}
    pages = []
    priority = 1

    for section in sections:
        if _section_ignored(section):
            continue

        page_attachments = [
            {"id": a["id"], "name": a["display_name"], "file": a["filename"]}
            for a in attachment_files
            if a["target_page"] == section["title"]
        ]
        # Verlinkte Dateien: wie Bilder genau einmal deklariert, bei der ersten
        # verwendenden Seite. Sie bekommen KEINEN Downloads-Block -- der Link
        # steht ja schon im Text und wird unten umgeschrieben.
        verlinkte_anhaenge = [
            {"id": anhang_ids[src], "name": eintrag["name"], "file": eintrag["name"]}
            for src, eintrag in datei_anhaenge.items()
            if eintrag["pages"][0] == section["title"]
        ]

        # Native Markdown-Pipe-Tabellen an BookStack durchreichen: BookStacks
        # eigener Renderer stylt sie (Rahmen, responsives Umbrechen). Roh-HTML-
        # Tabellen blieben ungestylt (rahmenlos) — daher bewusst KEINE HTML-
        # Umwandlung mehr.
        # Ein Bild wird genau einmal deklariert -- bei der ersten Seite, die es
        # verwendet. BookStacks Import verlangt eindeutige Bild-IDs; eine zweite
        # Deklaration derselben ID (Bild auf mehreren Seiten) verletzt das. Der
        # [[bsexport:image:N]]-Verweis funktioniert seitenuebergreifend, weil die
        # IDs fuer den gesamten Export gelten.
        page_images = [
            {"id": image_ids[src], "name": eintrag["name"],
             "file": eintrag["name"], "type": "gallery"}
            for src, eintrag in images.items()
            if eintrag["pages"][0] == section["title"]
        ]

        markdown = _rewrite_image_links(section["content"], image_url_map)
        markdown = _rewrite_file_links(markdown, anhang_url_map)
        if page_attachments:
            download_lines = ["\n\n---\n", "### Downloads\n"]
            for a in page_attachments:
                download_lines.append(
                    f"- [{a['name']}]([[bsexport:attachment:{a['id']}]])"
                )
            markdown += "\n".join(download_lines) + "\n"

        pages.append({
            "name": section["title"],
            "markdown": markdown,
            "priority": priority,
            "attachments": page_attachments + verlinkte_anhaenge,
            "images": page_images,
            "tags": [],
        })
        priority += 1

    desc_html = _description_to_html(description)

    return {
        "instance": {"id": instance_id, "version": ""},
        "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000000Z"),
        "book": {
            "name": book_name,
            "description_html": desc_html,
            "pages": pages,
            "tags": _book_tags(product_tag, frontmatter_tags),
        },
    }


def create_zip(data: dict, output_path: str,
               bundled_files: dict[str, bytes] | None = None) -> str:
    """Create the BookStack Portable ZIP file."""
    bundled_files = bundled_files or {}
    with zipfile.ZipFile(output_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("data.json", json.dumps(data, ensure_ascii=False, indent=2))
        for name, content in bundled_files.items():
            zf.writestr(f"files/{name}", content)
    return output_path


# ---------------------------------------------------------------------------
# BookStack REST API helpers (stdlib only, no external dependencies)
# ---------------------------------------------------------------------------

def _api_headers(token_id: str, token_secret: str, user_agent: str) -> dict:
    return {
        "Authorization": f"Token {token_id}:{token_secret}",
        "User-Agent": user_agent,
    }


# BookStack drosselt je API-Token (Standard: 180 Anfragen je Minute). Laeufe, die
# gleichzeitig mit demselben Token publizieren, teilen sich dieses Kontingent.
RATE_LIMIT_ATTEMPTS = 8
RATE_LIMIT_MAX_WAIT = 120

# Voruebergehende Stoerungen des Servers oder eines vorgeschalteten Dienstes. Bei GET und PUT fuehrt eine Wiederholung
# zum selben Ergebnis; ein POST koennte trotz Fehler schon gewirkt haben und legte die Seite dann doppelt an.
SERVER_ERROR_CODES = (500, 502, 503, 504)
SERVER_ERROR_METHODS = ("GET", "PUT")
SERVER_ERROR_ATTEMPTS = 4


class UnerwarteteAntwort(Exception):
    """BookStack antwortet mit 2xx, aber nicht mit dem erwarteten JSON (z. B. Wartungsseite)."""


def _rate_limit_wait(error: HTTPError, attempt: int) -> int:
    """Wartezeit in Sekunden vor einer Wiederholung: Retry-After, sonst zunehmend."""
    retry_after = str((error.headers or {}).get("Retry-After") or "").strip()
    if retry_after.isdigit():
        wait = int(retry_after) + 1
    else:
        wait = 5 * 2 ** (attempt - 1)
    return min(wait, RATE_LIMIT_MAX_WAIT)


def _api_request(method: str, url: str, headers: dict, data: bytes | None = None,
                 content_type: str | None = None) -> dict | bytes:
    """Make an HTTP request and return parsed JSON (or raw bytes).

    Ein 429 wird abgewartet und wiederholt: die Drossel weist die Anfrage ab,
    bevor BookStack sie verarbeitet, deshalb ist das auch bei POST unbedenklich.
    Voruebergehende Serverfehler (5xx) werden nur bei GET und PUT und seltener wiederholt.
    """
    req = Request(url, data=data, method=method)
    for k, v in headers.items():
        req.add_header(k, v)
    if content_type:
        req.add_header("Content-Type", content_type)

    gedrosselt = gestoert = 0
    while True:
        try:
            with urlopen(req, timeout=120) as resp:
                body = resp.read()
                ct = resp.headers.get("Content-Type", "")
                if "application/json" in ct:
                    return json.loads(body)
                return body
        except HTTPError as error:
            if error.code == 429:
                gedrosselt += 1
                versuch, grenze, grund = gedrosselt, RATE_LIMIT_ATTEMPTS, "BookStack drosselt (429)"
            elif error.code in SERVER_ERROR_CODES and method in SERVER_ERROR_METHODS:
                gestoert += 1
                versuch, grenze, grund = gestoert, SERVER_ERROR_ATTEMPTS, f"BookStack ist gestoert ({error.code})"
            else:
                raise
            if versuch == grenze:
                raise
            wait = _rate_limit_wait(error, versuch)
            print(f"  {grund}, neuer Versuch in {wait} s ({versuch}/{grenze - 1}).", flush=True)
            time.sleep(wait)


def _api_json(method: str, url: str, headers: dict, payload: dict) -> dict:
    """Convenience: send JSON body and return parsed JSON."""
    body = json.dumps(payload, ensure_ascii=False).encode()
    return _api_request(method, url, headers, data=body,
                        content_type="application/json")


def _build_multipart(fields: dict, files: dict) -> tuple[bytes, str]:
    """Build a multipart/form-data body from fields and files."""
    boundary = uuid.uuid4().hex
    parts: list[bytes] = []

    for name, value in fields.items():
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode()
        )

    for name, (filename, filedata, mime) in files.items():
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
            f"Content-Type: {mime}\r\n\r\n".encode()
            + filedata
            + b"\r\n"
        )

    parts.append(f"--{boundary}--\r\n".encode())
    body = b"".join(parts)
    content_type = f"multipart/form-data; boundary={boundary}"
    return body, content_type


def _api_get_all(url: str, headers: dict) -> list[dict]:
    """Paginate through a BookStack listing endpoint and return all items."""
    items: list[dict] = []
    offset = 0
    count = 100
    while True:
        sep = "&" if "?" in url else "?"
        page_url = f"{url}{sep}count={count}&offset={offset}"
        result = _api_request("GET", page_url, headers)
        if not isinstance(result, dict):
            anfang = result[:80].decode("utf-8", "replace") if isinstance(result, bytes) else str(result)[:80]
            raise UnerwarteteAntwort(f"BookStack liefert fuer {url} keine Liste im JSON-Format. "
                                     f"Die Antwort beginnt mit: {anfang!r}")
        data = result.get("data", [])
        items.extend(data)
        total = result.get("total", len(items))
        if len(items) >= total or not data:
            break
        offset += count
    return items


# ---------------------------------------------------------------------------
# Internal link rewriting for BookStack cross-page references
# ---------------------------------------------------------------------------

def _heading_slug(text: str) -> str:
    """Generate a GitHub-compatible heading anchor slug.

    Matches GitHub's algorithm: lowercase, strip punctuation (keep Unicode
    letters, digits, spaces, hyphens), replace spaces with hyphens.

    Every single whitespace character becomes one hyphen, and consecutive
    hyphens are **not** collapsed -- that is what github-slugger does::

        .replace(/[^\\w\\s-]/g, '').replace(/\\s/g, '-')

    ``## Anmeldung & Sitzung`` therefore yields ``anmeldung--sitzung``: removing
    the ``&`` leaves two spaces, and each becomes its own hyphen.  That is the
    form the links in the markdown use.  Collapsing whitespace runs (``\\s+``)
    made every heading containing ``&`` unresolvable, so those links were
    silently left untouched and ended up dead in BookStack.
    """
    slug = text.lower().strip()
    slug = re.sub(r'[^\w\s-]', '', slug, flags=re.UNICODE)
    return re.sub(r'\s', '-', slug).strip('-')


def _php_strtolower(text: str) -> str:
    """Lowercase ASCII letters only -- what PHP's byte-wise ``strtolower`` does.

    BookStack lowercases heading text with ``strtolower``, not ``mb_strtolower``,
    so non-ASCII uppercase letters survive: ``Änderungen`` stays ``Änderungen``.
    """
    return ''.join(c.lower() if 'A' <= c <= 'Z' else c for c in text)


def _bookstack_anchor_id(heading_text: str, used_ids: set[str]) -> str:
    """Reproduce the element id BookStack assigns to a heading.

    From ``PageContent::setUniqueId``::

        $contentId = 'bkmrk-' . mb_substr(strtolower(preg_replace('/\\s+/', '-',
                                trim($element->nodeValue))), 0, 20);
        $newId = urlencode($contentId);
        while (isset($idMap[$newId])) { $newId = urlencode($contentId . '-' . $i++); }

    So: whitespace to hyphens, lowercase (ASCII only), cut to 20 characters,
    prefix ``bkmrk-``, url-encode, disambiguate duplicates with a counter.

    Two caveats this cannot fully model, both rare:

    * BookStack numbers duplicates across **all** block elements of a page, not
      just headings.  If a paragraph and a heading share their first 20
      characters, the counter suffix can differ from what we compute here.
    * ``nodeValue`` is the rendered text.  A heading carrying inline markup
      (``### Der **wichtige** Teil``) renders without the markers, while we see
      the raw markdown.
    """
    base = 'bkmrk-' + _php_strtolower(re.sub(r'\s+', '-', heading_text.strip()))[:20]
    candidate = quote(base, safe='-_.')
    loop_index = 1
    while candidate in used_ids:
        candidate = quote(f'{base}-{loop_index}', safe='-_.')
        loop_index += 1
    used_ids.add(candidate)
    return candidate


def _build_heading_page_map(sections: list[dict]) -> dict[str, dict]:
    """Map every heading anchor slug to its target page and BookStack anchor.

    Returns ``{github_slug: {"page": <H2 page title>, "anchor": <bkmrk id|None>}}``.
    Covers H2 titles themselves as well as H3–H6 sub-headings found in each
    section's markdown content.  ``anchor`` is ``None`` for the H2 titles: they
    become the page name and are not part of the page body, so there is no
    element to jump to.
    """
    heading_map: dict[str, dict] = {}
    for section in sections:
        page_title = section["title"]
        heading_map[_heading_slug(page_title)] = {"page": page_title, "anchor": None}
        # Anchor ids are handed out per page in document order -- same as BookStack.
        used_ids: set[str] = set()
        for m in re.finditer(r'^#{3,6}\s+(.+)$', section["content"], re.MULTILINE):
            heading_text = m.group(1).strip()
            heading_map[_heading_slug(heading_text)] = {
                "page": page_title,
                "anchor": _bookstack_anchor_id(heading_text, used_ids),
            }
    return heading_map


def _rewrite_internal_links(
    markdown: str,
    current_page_title: str,
    heading_map: dict[str, dict],
    page_slugs: dict[str, str],
    book_slug: str,
) -> str:
    """Rewrite ``](#anchor)`` links so they keep working inside BookStack.

    GitHub heading slugs do not exist in BookStack -- it assigns its own
    ``bkmrk-*`` ids -- so links are rewritten in every case:

    * same page, sub-heading  -> ``#bkmrk-...``
    * same page, own H2 title -> ``/books/{book}/page/{page}`` (top of page)
    * other page              -> ``/books/{book}/page/{page}[#bkmrk-...]``

    Anchors whose target heading is unknown are left untouched.
    """
    def _replace(m: re.Match) -> str:
        link_text, anchor = m.group(1), m.group(2)
        target = heading_map.get(anchor)
        if target is None:
            return m.group(0)  # unknown target -> leave as-is
        if target["page"] == current_page_title:
            if target["anchor"]:
                return f"[{link_text}](#{target['anchor']})"
            # Link to the page's own title: nothing to jump to, point at the page.
            page_slug = page_slugs.get(current_page_title)
            if not page_slug:
                return m.group(0)
            return f"[{link_text}](/books/{book_slug}/page/{page_slug})"
        page_slug = page_slugs.get(target["page"])
        if not page_slug:
            return m.group(0)
        fragment = f"#{target['anchor']}" if target["anchor"] else ""
        return f"[{link_text}](/books/{book_slug}/page/{page_slug}{fragment})"

    return re.sub(r'\[([^\]]+)\]\(#([^)]+)\)', _replace, markdown)


def _strip_html_anchors(markdown: str) -> str:
    """Remove ``<a id="..."></a>`` anchor tags (used for GitHub compatibility)."""
    return re.sub(r'<a\s+id="[^"]*"\s*>\s*</a>\s*\n?', '', markdown)


# ---------------------------------------------------------------------------
# Local images: upload to BookStack instead of leaving relative paths behind
# ---------------------------------------------------------------------------

# ``![alt](pfad/bild.png "optionaler Titel")`` -- the title part is preserved.
IMAGE_PATTERN = re.compile(r'!\[([^\]]*)\]\(\s*([^)\s]+)((?:\s+"[^"]*")?)\s*\)')

# BookStack only accepts these in its image gallery (ZipExportImage validation).
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}

IMAGE_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


def _is_local_image_path(path: str) -> bool:
    """True for paths that point at a file next to the markdown source.

    Absolute URLs (``https://``), protocol-relative (``//``), root-relative
    (``/img/x.png``) and data URIs are left alone -- they already resolve.
    """
    if not path or path.startswith(("http://", "https://", "//", "/", "data:", "#")):
        return False
    return "://" not in path


def _collect_local_images(sections: list[dict], source_dir: Path) -> dict[str, dict]:
    """Find every local image referenced by the published sections.

    Returns ``{path_as_written: {"path": Path, "name": str, "bytes": bytes,
    "mime": str, "pages": [page title, ...]}}``.  Missing files and formats
    BookStack rejects are reported and left untouched, so a broken reference
    stays visible instead of silently disappearing.
    """
    found: dict[str, dict] = {}
    used_names: set[str] = set()

    for section in sections:
        if _section_ignored(section):
            continue
        for match in IMAGE_PATTERN.finditer(section["content"]):
            src = match.group(2)
            if not _is_local_image_path(src):
                continue
            if src in found:
                if section["title"] not in found[src]["pages"]:
                    found[src]["pages"].append(section["title"])
                continue

            datei = (source_dir / src).resolve()
            suffix = datei.suffix.lower()
            if not datei.is_file():
                print(f"  WARNUNG: Bild nicht gefunden, Referenz bleibt unveraendert: {src}")
                continue
            if suffix not in IMAGE_EXTENSIONS:
                print(f"  WARNUNG: Format von BookStack nicht unterstuetzt ({suffix}), "
                      f"Referenz bleibt unveraendert: {src}")
                continue

            # Dateiname muss innerhalb des Exports eindeutig sein -- gleiche
            # Basisnamen aus verschiedenen Ordnern sonst ueberschreiben sich.
            name = datei.name
            stamm, endung = datei.stem, datei.suffix
            zaehler = 1
            while name in used_names:
                name = f"{stamm}-{zaehler}{endung}"
                zaehler += 1
            used_names.add(name)

            found[src] = {
                "path": datei,
                "name": name,
                "bytes": datei.read_bytes(),
                "mime": IMAGE_MIME_TYPES[suffix],
                "pages": [section["title"]],
            }

    return found


def _rewrite_image_links(markdown: str, url_map: dict[str, str]) -> str:
    """Replace local image paths with whatever ``url_map`` provides for them."""
    def _replace(m: re.Match) -> str:
        alt, src, titel = m.group(1), m.group(2), m.group(3)
        ziel = url_map.get(src)
        return m.group(0) if ziel is None else f"![{alt}]({ziel}{titel})"

    return IMAGE_PATTERN.sub(_replace, markdown)


# ---------------------------------------------------------------------------
# Local file links: attach to the page instead of leaving a dead relative link
# ---------------------------------------------------------------------------

# ``[Text](pfad/datei.html)`` -- ohne fuehrendes ``!`` (das waere ein Bild).
LINK_PATTERN = re.compile(r'(?<!!)\[([^\]]+)\]\(\s*([^)\s]+)((?:\s+"[^"]*")?)\s*\)')

# Diese Typen werden vor dem Anhaengen in ein ZIP verpackt. Grund: Browser
# fuehren sie aus. Als blanker Anhang auf der Doku-Domain waere das je nach
# BookStack-Konfiguration entweder blockiert oder unerwuenscht aktiv; als ZIP
# laedt die Datei sauber herunter und wird lokal geoeffnet -- genau der
# Nutzungsweg, den die Dokumentation ohnehin beschreibt.
ZIP_VOR_ANHANG = {".html", ".htm", ".js", ".svg"}


def _collect_local_attachments(sections: list[dict], source_dir: Path) -> dict[str, dict]:
    """Find local non-Markdown files that the published sections link to.

    Markdown-Ziele bleiben aussen vor -- die behandelt das Cross-Book-Rewriting.
    Returns ``{path_as_written: {"name": str, "bytes": bytes, "pages": [...]}}``.
    """
    found: dict[str, dict] = {}
    used_names: set[str] = set()

    for section in sections:
        if _section_ignored(section):
            continue
        for match in LINK_PATTERN.finditer(section["content"]):
            src = match.group(2)
            if not _is_local_image_path(src):   # gleiche Regeln: nur lokale Pfade
                continue
            # Anker abtrennen: ``nachbar.md#abschnitt`` ist ein Markdown-Ziel,
            # keine Datei. Ohne das Abtrennen liefe es hier als "Datei nicht
            # gefunden" auf und das Cross-Book-Rewriting bekaeme eine Warnung
            # untergeschoben, die nicht seine ist.
            pfad_teil = src.split("#", 1)[0]
            if not pfad_teil or pfad_teil.lower().endswith(".md"):
                continue
            if src in found:
                if section["title"] not in found[src]["pages"]:
                    found[src]["pages"].append(section["title"])
                continue

            datei = (source_dir / pfad_teil).resolve()
            if not datei.is_file():
                print(f"  WARNUNG: Verlinkte Datei nicht gefunden, "
                      f"Link bleibt unveraendert: {src}")
                continue

            if datei.suffix.lower() in ZIP_VOR_ANHANG:
                puffer = io.BytesIO()
                with zipfile.ZipFile(puffer, "w", zipfile.ZIP_DEFLATED) as zf:
                    zf.writestr(datei.name, datei.read_bytes())
                inhalt, name = puffer.getvalue(), f"{datei.stem}.zip"
            else:
                inhalt, name = datei.read_bytes(), datei.name

            zaehler, stamm, endung = 1, Path(name).stem, Path(name).suffix
            while name in used_names:
                name = f"{stamm}-{zaehler}{endung}"
                zaehler += 1
            used_names.add(name)

            found[src] = {"name": name, "bytes": inhalt, "pages": [section["title"]]}

    return found


def _rewrite_file_links(markdown: str, url_map: dict[str, str]) -> str:
    """Replace local file links with whatever ``url_map`` provides for them."""
    def _replace(m: re.Match) -> str:
        text, src, titel = m.group(1), m.group(2), m.group(3)
        ziel = url_map.get(src)
        return m.group(0) if ziel is None else f"[{text}]({ziel}{titel})"

    return LINK_PATTERN.sub(_replace, markdown)


# ---------------------------------------------------------------------------
# Cross-book link rewriting (links to other MD files that are also published)
# ---------------------------------------------------------------------------

def _parse_link_map(link_map_str: str) -> dict[str, str]:
    """Parse newline-separated ``file.md = book-name`` entries.

    Lines starting with ``#`` or empty lines are ignored.  Returns
    ``{filename: book-name}``.
    """
    result: dict[str, str] = {}
    if not link_map_str:
        return result
    for raw_line in link_map_str.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        src, target = line.split("=", 1)
        src = src.strip()
        target = target.strip()
        if src and target:
            result[src] = target
    return result


def _bookstack_slug(name: str) -> str:
    """Reproduce the slug BookStack derives from a book or page name.

    BookStack uses Laravel's ``Str::slug($name)`` (language ``en``)::

        ascii()                       -> transliterate (ä -> a, ß -> ss, é -> e)
        '_' -> '-', '@' -> '-at-'
        lowercase
        drop everything except letters, digits, whitespace and '-'
        collapse runs of '-' and whitespace into one '-', trim '-'

    Punctuation is **dropped**, not turned into a hyphen: ``Version 12.36``
    becomes ``version-1236``.  Only a fallback -- in upload mode the real
    slugs come from the API, because BookStack appends a random suffix when a
    slug is already taken in the book.
    """
    translit = {
        "ä": "a", "ö": "o", "ü": "u", "ß": "ss",
        "Ä": "a", "Ö": "o", "Ü": "u",
        # Str::ascii maps typographic dashes to a plain hyphen.
        "–": "-", "—": "-",
    }
    text = "".join(translit.get(c, c) for c in name)
    # Remaining diacritics (é, ç, ...): Str::ascii strips them as well.
    text = "".join(c for c in unicodedata.normalize("NFKD", text)
                   if not unicodedata.combining(c))
    text = text.replace("_", "-").replace("@", "-at-").lower()
    text = re.sub(r"[^\w\s-]", "", text, flags=re.UNICODE)
    text = re.sub(r"[-\s]+", "-", text)
    return text.strip("-")


def _book_name_to_slug(name: str) -> str:
    """Deterministic slug of a book name (see ``_bookstack_slug``)."""
    return _bookstack_slug(name)


def _load_heading_map_of_file(path: Path) -> dict[str, dict]:
    """Heading map of another published file, split exactly as its own run does.

    Same H2 split, same ``ignore-below``/``ignore`` handling, same anchor ids --
    so a link from book A to ``b.md#abschnitt`` lands on the page and heading
    that the publish run of book B creates.  Empty if the file is missing.
    """
    if not path.is_file():
        return {}
    _, _, sections = split_readme_into_sections(str(path))
    return _build_heading_page_map([s for s in sections if not _section_ignored(s)])


def _resolve_link_map_targets(
    link_map: dict[str, str],
    base_url: str | None,
    headers: dict | None,
    root: Path,
) -> dict[str, dict]:
    """For each ``file.md -> book-name`` entry, resolve what a link needs.

    Returns ``{filename: {"book_slug": str, "heading_map": {...},
    "page_slugs": {page title: slug}}}``.

    * ``heading_map`` comes from the target file in the checkout (``root`` is
      the directory the link-map paths are relative to -- the repository root
      in the action).
    * With API access, book and page slugs are the real ones; books and pages
      are each listed **once** for all entries (BookStack throttles bursts).
      Without API access, or while a book or page does not exist yet, the
      slugs are derived deterministically from the names.
    """
    books_by_name: dict[str, dict] = {}
    pages_by_book: dict[int, dict[str, str]] = {}
    if base_url and headers:
        try:
            books_by_name = {b.get("name"): b
                             for b in _api_get_all(urljoin(base_url, "/api/books"), headers)}
            for p in _api_get_all(urljoin(base_url, "/api/pages"), headers):
                pages_by_book.setdefault(p.get("book_id"), {})[p.get("name")] = p.get("slug")
        except Exception as e:  # API trouble must not stop the publish run
            print(f"  WARNUNG: Buecher/Seiten fuer Cross-Book-Links nicht abrufbar ({e}), "
                  f"Slugs werden aus den Namen abgeleitet.")
            books_by_name, pages_by_book = {}, {}

    result: dict[str, dict] = {}
    for filename, book_name in link_map.items():
        book = books_by_name.get(book_name)
        result[filename] = {
            "book_slug": (book or {}).get("slug") or _book_name_to_slug(book_name),
            "heading_map": _load_heading_map_of_file(root / filename),
            "page_slugs": pages_by_book.get((book or {}).get("id"), {}),
        }
    return result


def _rewrite_cross_book_links(
    markdown: str,
    targets: dict[str, dict | str],
    unresolved: list[str] | None = None,
) -> str:
    """Rewrite ``](file.md)`` and ``](file.md#anchor)`` links to other
    BookStack books.

    Targets are matched by exact path, by basename, or by suffix match,
    so both ``docs/foo.md`` and ``foo.md`` resolve to the same book.

    * ``file.md``                      -> ``/books/{book}``
    * ``file.md#h2-title``             -> ``/books/{book}/page/{page}``
    * ``file.md#sub-heading``          -> ``/books/{book}/page/{page}#bkmrk-...``
    * ``file.md#unknown``              -> ``/books/{book}`` (listed in ``unresolved``)

    ``targets`` values are entries from ``_resolve_link_map_targets``; a plain
    string is taken as the book slug alone (anchors then fall back to the book).
    """
    if not targets:
        return markdown

    entries: dict[str, dict] = {
        path: (value if isinstance(value, dict)
               else {"book_slug": value, "heading_map": {}, "page_slugs": {}})
        for path, value in targets.items()
    }

    # Build lookup variants: exact path AND basename for each entry
    lookup: dict[str, dict] = {}
    for path, entry in entries.items():
        lookup[path] = entry
        basename = path.rsplit("/", 1)[-1]
        lookup.setdefault(basename, entry)

    def _replace(m: re.Match) -> str:
        link_text, target = m.group(1), m.group(2)
        file_part, _, anchor = target.partition("#")

        entry = lookup.get(file_part)
        if entry is None:
            # Try suffix match (handles "docs/foo.md" vs "foo.md" mismatches)
            for path, candidate in entries.items():
                if file_part.endswith("/" + path) or path.endswith("/" + file_part):
                    entry = candidate
                    break

        if entry is None:
            return m.group(0)

        url = f"/books/{entry['book_slug']}"
        if anchor:
            hit = entry["heading_map"].get(anchor)
            if hit is None:
                if unresolved is not None:
                    unresolved.append(target)
            else:
                page_slug = entry["page_slugs"].get(hit["page"]) or _bookstack_slug(hit["page"])
                url += f"/page/{page_slug}"
                if hit["anchor"]:
                    url += f"#{hit['anchor']}"
        return f"[{link_text}]({url})"

    return re.sub(r"\[([^\]]+)\]\(([^)]+\.md(?:#[^)]*)?)\)", _replace, markdown)


# ---------------------------------------------------------------------------
# BookStack upsert logic
# ---------------------------------------------------------------------------

def find_book(base_url: str, headers: dict, book_name: str) -> tuple[int | None, str | None]:
    """Find an existing book by exact name match. Returns (book_id, slug) or (None, None)."""
    books = _api_get_all(urljoin(base_url, "/api/books"), headers)
    for book in books:
        if book.get("name") == book_name:
            return book["id"], book.get("slug", "")
    return None, None


def create_book(base_url: str, headers: dict, book_name: str,
                description_html: str, tags: list[dict]) -> tuple[int, str]:
    """Create a new book and return (book_id, slug)."""
    url = urljoin(base_url, "/api/books")
    payload = {"name": book_name, "description_html": description_html, "tags": tags}
    result = _api_json("POST", url, headers, payload)
    return result["id"], result.get("slug", "")


def update_book(base_url: str, headers: dict, book_id: int,
                description_html: str, tags: list[dict]) -> None:
    """Update an existing book's description and tags."""
    url = urljoin(base_url, f"/api/books/{book_id}")
    payload = {"description_html": description_html, "tags": tags}
    _api_json("PUT", url, headers, payload)


def get_book_pages(base_url: str, headers: dict, book_id: int) -> list[dict]:
    """Get all pages belonging to a specific book."""
    all_pages = _api_get_all(urljoin(base_url, "/api/pages"), headers)
    return [p for p in all_pages if p.get("book_id") == book_id]


def create_page(base_url: str, headers: dict, book_id: int,
                name: str, markdown: str, priority: int) -> dict:
    """Create a new page in a book."""
    url = urljoin(base_url, "/api/pages")
    payload = {
        "book_id": book_id,
        "name": name,
        "markdown": markdown,
        "priority": priority,
    }
    return _api_json("POST", url, headers, payload)


def update_page(base_url: str, headers: dict, page_id: int,
                name: str, markdown: str, priority: int) -> dict:
    """Update an existing page's content and priority."""
    url = urljoin(base_url, f"/api/pages/{page_id}")
    payload = {
        "name": name,
        "markdown": markdown,
        "priority": priority,
    }
    return _api_json("PUT", url, headers, payload)


def delete_page(base_url: str, headers: dict, page_id: int) -> None:
    """Delete a page."""
    url = urljoin(base_url, f"/api/pages/{page_id}")
    _api_request("DELETE", url, headers)


def get_page_attachments(base_url: str, headers: dict, page_id: int) -> list[dict]:
    """Get all attachments for a specific page."""
    all_attachments = _api_get_all(urljoin(base_url, "/api/attachments"), headers)
    return [a for a in all_attachments if a.get("uploaded_to") == page_id]


def upsert_attachment(base_url: str, headers: dict, page_id: int,
                      display_name: str, file_bytes: bytes, filename: str,
                      existing_attachments: list[dict]) -> dict:
    """Create or update an attachment on a page."""
    existing = None
    for a in existing_attachments:
        if a.get("name") == display_name:
            existing = a
            break

    if existing:
        url = urljoin(base_url, f"/api/attachments/{existing['id']}")
        body, ct = _build_multipart(
            {"name": display_name, "uploaded_to": str(page_id)},
            {"file": (filename, file_bytes, "application/zip")},
        )
        return _api_request("PUT", url, headers, data=body, content_type=ct)
    else:
        url = urljoin(base_url, "/api/attachments")
        body, ct = _build_multipart(
            {"name": display_name, "uploaded_to": str(page_id)},
            {"file": (filename, file_bytes, "application/zip")},
        )
        return _api_request("POST", url, headers, data=body, content_type=ct)


def get_gallery_images(base_url: str, headers: dict) -> list[dict]:
    """Get every image in the gallery (used to recognise earlier uploads)."""
    return _api_get_all(urljoin(base_url, "/api/image-gallery"), headers)


def _read_gallery_image(base_url: str, headers: dict, image_id: int) -> bytes | None:
    """Inhalt eines Bildes, oder None wenn BookStack ihn nicht liefert.

    Den Endpunkt gibt es ab v25.11. Eine aeltere Version antwortet mit 404,
    ebenso wenn die Datei auf dem Server fehlt. In beiden Faellen wird ersetzt.
    """
    try:
        return _api_request("GET", urljoin(base_url, f"/api/image-gallery/{image_id}/data"), headers)
    except HTTPError as error:
        if error.code != 404:
            raise
        error.close()
        return None


def _replace_gallery_image(base_url: str, headers: dict, image_id: int,
                           name: str, file_bytes: bytes, mime: str) -> None:
    """Ersetzt die Datei eines Bildes.

    Als POST mit ``_method=PUT``: PHP liest Dateien aus einem echten PUT nicht.
    """
    body, ct = _build_multipart(
        {"_method": "PUT", "name": name},
        {"image": (name, file_bytes, mime)},
    )
    _api_request("POST", urljoin(base_url, f"/api/image-gallery/{image_id}"), headers,
                 data=body, content_type=ct)


def upsert_gallery_image(base_url: str, headers: dict, page_id: int,
                         name: str, file_bytes: bytes, mime: str,
                         existing_images: list[dict]) -> str:
    """Upload an image to a page's gallery, or reuse the one already there.

    Ein vorhandenes Bild mit anderem Inhalt wird ersetzt und behaelt seine Adresse.

    Wiedererkennung ueber Name **und** Zielseite: Ohne sie legt jeder Publish-Lauf
    eine weitere Kopie an, weil BookStack den Dateinamen beim Upload eindeutig
    macht (``bild.png`` -> ``bild-2.png``).  Die Galerie liefe damit bei jedem
    Doku-Commit voll.

    Returns the image URL to put into the markdown.
    """
    for img in existing_images:
        if img.get("name") == name and img.get("uploaded_to") == page_id:
            # Je Lauf nur einmal vergleichen, auch wenn die Seite das Bild mehrfach zeigt.
            if not img.get("geprueft"):
                if _read_gallery_image(base_url, headers, img["id"]) != file_bytes:
                    _replace_gallery_image(base_url, headers, img["id"], name, file_bytes, mime)
                    print(f"  Bild ersetzt: {name}")
                img["geprueft"] = True
            return img["url"]

    url = urljoin(base_url, "/api/image-gallery")
    body, ct = _build_multipart(
        {"type": "gallery", "uploaded_to": str(page_id), "name": name},
        {"image": (name, file_bytes, mime)},
    )
    antwort = _api_request("POST", url, headers, data=body, content_type=ct)
    # Damit ein zweites Bild derselben Seite im selben Lauf nicht erneut hochlaedt.
    existing_images.append({
        "name": name, "uploaded_to": page_id, "url": antwort["url"], "geprueft": True,
    })
    return antwort["url"]


def publish_to_bookstack(
    base_url: str, headers: dict, book_name: str,
    description_html: str, tags: list[dict],
    pages_data: list[dict],
    attachment_config: list[dict] | None = None,
    bundled_files: dict[str, bytes] | None = None,
    images: dict[str, dict] | None = None,
    datei_anhaenge: dict[str, dict] | None = None,
) -> int:
    """Publish content to BookStack using upsert strategy.

    Returns the book ID.

    pages_data: list of {"name": str, "markdown": str, "priority": int}
    attachment_config: list of {"display_name": str, "filename": str, "target_page": str}
    bundled_files: dict mapping filename -> bytes
    images: {path as written: entry from _collect_local_images}
    datei_anhaenge: {path as written: entry from _collect_local_attachments}
    """
    attachment_config = attachment_config or []
    bundled_files = bundled_files or {}
    images = images or {}
    datei_anhaenge = datei_anhaenge or {}

    # --- Step 1: Find or create book ---
    book_id, book_slug = find_book(base_url, headers, book_name)
    if book_id:
        print(f"  Buch gefunden: '{book_name}' (ID {book_id})")
        update_book(base_url, headers, book_id, description_html, tags)
        print(f"  Buch-Metadaten aktualisiert.")
    else:
        book_id, book_slug = create_book(base_url, headers, book_name, description_html, tags)
        print(f"  Neues Buch erstellt: '{book_name}' (ID {book_id})")

    # --- Step 2: Load existing pages for this book ---
    existing_pages = get_book_pages(base_url, headers, book_id)
    existing_by_name: dict[str, dict] = {p["name"]: p for p in existing_pages}
    desired_names = {p["name"] for p in pages_data}

    # --- Step 3: Upsert pages ---
    updated = 0
    created = 0
    for page in pages_data:
        name = page["name"]
        markdown = page["markdown"]
        priority = page["priority"]

        if name in existing_by_name:
            page_id = existing_by_name[name]["id"]
            update_page(base_url, headers, page_id, name, markdown, priority)
            updated += 1
            print(f"    Aktualisiert: {name} (ID {page_id})")
        else:
            result = create_page(base_url, headers, book_id, name, markdown, priority)
            created += 1
            print(f"    Neu erstellt: {name} (ID {result['id']})")

    # --- Step 4: Delete obsolete pages ---
    deleted = 0
    for name, page_info in existing_by_name.items():
        if name not in desired_names:
            delete_page(base_url, headers, page_info["id"])
            deleted += 1
            print(f"    Geloescht: {name} (ID {page_info['id']})")

    print(f"  Seiten: {updated} aktualisiert, {created} neu, {deleted} geloescht")

    # --- Step 4b: Ensure correct page order ---
    # BookStack may ignore priority on POST (page creation).
    # Re-apply priority via PUT on all newly created pages.
    if created > 0:
        all_pages = get_book_pages(base_url, headers, book_id)
        pages_by_name = {p["name"]: p for p in all_pages}
        reordered = 0
        for page in pages_data:
            existing = pages_by_name.get(page["name"])
            if existing and existing.get("priority") != page["priority"]:
                update_page(base_url, headers, existing["id"],
                            page["name"], page["markdown"], page["priority"])
                reordered += 1
        if reordered:
            print(f"  Reihenfolge korrigiert: {reordered} Seiten")

    # --- Step 5: Rewrite internal links and upload local images ---
    #
    # Beides in einem Durchgang, damit pro Seite nur ein update_page noetig ist.
    # Die Bilder brauchen die Seiten-IDs (uploaded_to), koennen also erst hier
    # hochgeladen werden -- nicht schon beim Anlegen der Seiten.
    if book_slug:
        heading_map = _build_heading_page_map(
            [{"title": p["name"], "content": p["markdown"]} for p in pages_data]
        )
        all_pages_for_links = get_book_pages(base_url, headers, book_id)
        page_slug_map = {p["name"]: p["slug"] for p in all_pages_for_links}
        page_id_map = {p["name"]: p["id"] for p in all_pages_for_links}

        image_url_map: dict[str, str] = {}
        if images:
            vorhandene = get_gallery_images(base_url, headers)
            vorher = len(vorhandene)
            for src, eintrag in images.items():
                # Ein Bild gehoert genau einer Seite (uploaded_to). Wird es auf
                # mehreren Seiten referenziert, laedt es die erste hoch; die
                # anderen binden dieselbe URL ein.
                ziel_seite = page_id_map.get(eintrag["pages"][0])
                if not ziel_seite:
                    print(f"  WARNUNG: Zielseite fuer {src} nicht gefunden, "
                          f"Referenz bleibt unveraendert.")
                    continue
                image_url_map[src] = upsert_gallery_image(
                    base_url, headers, ziel_seite, eintrag["name"],
                    eintrag["bytes"], eintrag["mime"], vorhandene,
                )
            neu = len(vorhandene) - vorher
            print(f"  Bilder: {len(image_url_map)} verlinkt "
                  f"({neu} neu hochgeladen, {len(image_url_map) - neu} wiederverwendet)")

        anhang_url_map: dict[str, str] = {}
        if datei_anhaenge:
            # Einmal alle Anhaenge holen statt je Datei -- get_page_attachments
            # laedt intern ohnehin die komplette Liste und filtert nur danach.
            alle_anhaenge = _api_get_all(urljoin(base_url, "/api/attachments"), headers)
            neu = ersetzt = 0
            for src, eintrag in datei_anhaenge.items():
                ziel_seite = page_id_map.get(eintrag["pages"][0])
                if not ziel_seite:
                    print(f"  WARNUNG: Zielseite fuer {src} nicht gefunden, "
                          f"Link bleibt unveraendert.")
                    continue
                seiten_anhaenge = [a for a in alle_anhaenge
                                   if a.get("uploaded_to") == ziel_seite]
                war_vorhanden = any(a.get("name") == eintrag["name"]
                                    for a in seiten_anhaenge)
                ergebnis = upsert_attachment(
                    base_url, headers, ziel_seite, eintrag["name"],
                    eintrag["bytes"], eintrag["name"], seiten_anhaenge,
                )
                if war_vorhanden:
                    ersetzt += 1
                else:
                    neu += 1
                    # Damit eine zweite Datei desselben Laufs sie schon sieht.
                    alle_anhaenge.append({"name": eintrag["name"],
                                          "uploaded_to": ziel_seite,
                                          "id": ergebnis["id"]})
                anhang_url_map[src] = f"/attachments/{ergebnis['id']}"
            print(f"  Verlinkte Dateien: {len(anhang_url_map)} als Anhang bereitgestellt "
                  f"({neu} neu, {ersetzt} vorhandene aktualisiert)")

        link_updates = 0
        for page in pages_data:
            original_md = page["markdown"]
            cleaned_md = _strip_html_anchors(original_md)
            cleaned_md = _rewrite_image_links(cleaned_md, image_url_map)
            cleaned_md = _rewrite_file_links(cleaned_md, anhang_url_map)
            rewritten_md = _rewrite_internal_links(
                cleaned_md, page["name"], heading_map, page_slug_map, book_slug
            )
            if rewritten_md != original_md:
                pid = page_id_map.get(page["name"])
                if pid:
                    update_page(base_url, headers, pid,
                                page["name"], rewritten_md, page["priority"])
                    link_updates += 1

        if link_updates:
            print(f"  Interne Links umgeschrieben: {link_updates} Seiten")

    # --- Step 6: Upsert attachments ---
    page_link_updates: dict[str, list[tuple[str, int]]] = {}
    if attachment_config and bundled_files:
        if created > 0:
            existing_pages = get_book_pages(base_url, headers, book_id)
            existing_by_name = {p["name"]: p for p in existing_pages}

        for att in attachment_config:
            target_page_name = att["target_page"]
            target_page = existing_by_name.get(target_page_name)
            if not target_page:
                print(f"    Zielseite '{target_page_name}' nicht gefunden, "
                      f"Attachment '{att['display_name']}' uebersprungen.")
                continue

            page_id = target_page["id"]
            file_bytes = bundled_files.get(att["filename"])
            if not file_bytes:
                continue

            page_atts = get_page_attachments(base_url, headers, page_id)
            att_result = upsert_attachment(
                base_url, headers, page_id,
                att["display_name"], file_bytes, att["filename"], page_atts,
            )
            print(f"    Attachment: {att['display_name']} -> {target_page_name}")

            if isinstance(att_result, dict) and att_result.get("id"):
                page_link_updates.setdefault(target_page_name, []).append(
                    (att["display_name"], att_result["id"])
                )

    # --- Step 7: Update page content with clickable attachment links ---
    if page_link_updates:
        all_pages_current = get_book_pages(base_url, headers, book_id)
        pages_by_name_current = {p["name"]: p for p in all_pages_current}
        for target_page_name, link_list in page_link_updates.items():
            target = pages_by_name_current.get(target_page_name)
            if not target:
                continue
            page_detail = _api_request(
                "GET", urljoin(base_url, f"/api/pages/{target['id']}"), headers
            )
            if not isinstance(page_detail, dict):
                continue
            current_md = page_detail.get("markdown", "")
            updated_md = current_md
            for display_name, att_id in link_list:
                updated_md = updated_md.replace(
                    f"- {display_name}",
                    f"- [{display_name}](/attachments/{att_id})",
                )
            if updated_md != current_md:
                update_page(base_url, headers, target["id"], target["name"],
                            updated_md, target.get("priority", 1))
                print(f"    Attachment-Link eingefuegt: {target_page_name}")

    return book_id


# ---------------------------------------------------------------------------
# Einzelseiten-Modus
# ---------------------------------------------------------------------------

def parse_page_target(text: str) -> tuple[str, int]:
    """Zerlegt --page-target ('book:<id>' oder 'chapter:<id>') in (art, id).

    Wirft ValueError mit dem ungekuerzten Originalwert, wenn das Format nicht
    passt. [0-9] statt \\d, damit keine Unicode-Ziffern durchgehen.
    """
    treffer = re.fullmatch(r"(book|chapter):([0-9]+)", text.strip())
    if not treffer:
        raise ValueError(
            f"Invalid --page-target '{text}': expected book:<id> or chapter:<id>"
        )
    return treffer.group(1), int(treffer.group(2))


def read_single_page(path: str) -> tuple[str, str]:
    """Liest eine Quelldatei als Einzelseite. Gibt (seitenname, markdown) zurueck.

    Ein YAML-Frontmatter am Dateianfang wird entfernt (ValueError, wenn es nicht
    geschlossen ist). Alles ab dem 'ignore-below'-Marker wird abgeschnitten. Die
    erste Zeile mit '# ' liefert den Seitennamen und wird aus dem Markdown
    entfernt; ohne H1 dient der Dateiname (ohne Endung) als Seitenname.
    """
    content = read_source_text(path)
    content = content.split(BOOKSTACK_IGNORE_BELOW_MARKER, 1)[0]
    lines = content.split("\n")

    name = Path(path).stem
    for i, line in enumerate(lines):
        if line.startswith("# "):
            name = line[2:].strip()
            del lines[i]
            break

    return name, "\n".join(lines).strip()


def _build_single_page_heading_map(name: str, markdown: str) -> dict[str, dict]:
    """Sprungmarken-Karte fuer genau eine Seite, Format wie _build_heading_page_map.

    Liefert {github_slug: {"page": name, "anchor": bkmrk-id | None}}. Der Seitenname
    steht ohne Anker darin; H2-H6 (die H1 ist der Seitenname und fehlt im Markdown)
    bekommen ihre IDs in Dokumentreihenfolge aus einem gemeinsamen used_ids-Set.
    """
    heading_map: dict[str, dict] = {_heading_slug(name): {"page": name, "anchor": None}}
    used_ids: set[str] = set()
    for m in re.finditer(r'^#{2,6}\s+(.+)$', markdown, re.MULTILINE):
        heading_text = m.group(1).strip()
        heading_map[_heading_slug(heading_text)] = {
            "page": name,
            "anchor": _bookstack_anchor_id(heading_text, used_ids),
        }
    return heading_map


def get_book(base_url: str, headers: dict, book_id: int) -> dict | None:
    """Liest ein Buch per ID. Gibt None zurueck, wenn es nicht existiert (HTTP 404)."""
    url = urljoin(base_url, f"/api/books/{book_id}")
    try:
        return _api_request("GET", url, headers)
    except HTTPError as fehler:
        if fehler.code == 404:
            return None
        raise


def get_chapter(base_url: str, headers: dict, chapter_id: int) -> dict | None:
    """Liest ein Kapitel per ID. Gibt None zurueck, wenn es nicht existiert (HTTP 404)."""
    url = urljoin(base_url, f"/api/chapters/{chapter_id}")
    try:
        return _api_request("GET", url, headers)
    except HTTPError as fehler:
        if fehler.code == 404:
            return None
        raise


def get_pages_in_book(base_url: str, headers: dict, book_id: int) -> list[dict]:
    """Liest die Seiten eines Buchs, mit Filter auf dem Server.

    Der Serverfilter kann ignoriert werden; deshalb wird lokal nochmals auf
    book_id geprueft, damit nie Seiten fremder Buecher zurueckkommen.
    """
    url = urljoin(base_url, f"/api/pages?filter[book_id]={book_id}")
    return [p for p in _api_get_all(url, headers) if p.get("book_id") == book_id]


def _find_page_in_target(pages: list[dict], name: str,
                         chapter_id: int | None) -> dict | None:
    """Sucht die Zielseite anhand des Namens im Buch (chapter_id None) oder Kapitel.

    Bei Buchziel zaehlen nur Seiten ohne Kapitel (chapter_id None oder 0). Gibt None
    zurueck, wenn nichts passt; wirft LookupError bei mehreren Treffern.
    """
    treffer = [
        p for p in pages
        if p.get("name") == name
        and (p.get("chapter_id") == chapter_id if chapter_id is not None
             else not p.get("chapter_id"))
    ]
    if len(treffer) > 1:
        ids = ", ".join(str(p["id"]) for p in treffer)
        raise LookupError(
            f"Multiple pages named '{name}' found in target (IDs {ids}), "
            "cannot decide which to update."
        )
    return treffer[0] if treffer else None


def create_single_page(base_url: str, headers: dict, name: str, markdown: str,
                       book_id: int | None = None,
                       chapter_id: int | None = None,
                       tags: list[dict] | None = None) -> dict:
    """Legt eine Einzelseite an, im Kapitel (chapter_id) oder sonst direkt im Buch.

    Die Nutzlast enthaelt bewusst keine priority und je nach Ziel nur chapter_id
    oder book_id; chapter_id hat Vorrang. tags werden nur bei nicht leerer Liste
    gesendet.
    """
    url = urljoin(base_url, "/api/pages")
    payload = ({"chapter_id": chapter_id} if chapter_id is not None
               else {"book_id": book_id})
    payload.update({"name": name, "markdown": markdown})
    if tags:
        payload["tags"] = tags
    return _api_json("POST", url, headers, payload)


def update_single_page(base_url: str, headers: dict, page_id: int,
                       name: str, markdown: str,
                       tags: list[dict] | None = None) -> dict:
    """Aktualisiert Name und Inhalt einer Einzelseite; die priority bleibt unberuehrt.

    Ohne tags (None oder leer) fehlt der Schluessel in der Anfrage, und BookStack
    laesst die Tags der Seite stehen. Mit tags ersetzt die Liste alle Tags.
    """
    url = urljoin(base_url, f"/api/pages/{page_id}")
    payload = {"name": name, "markdown": markdown}
    if tags:
        payload["tags"] = tags
    return _api_json("PUT", url, headers, payload)


def publish_single_page(base_url: str, headers: dict, source_path: str,
                        target: tuple[str, int],
                        link_targets: dict[str, dict | str] | None = None,
                        unresolved: list[str] | None = None) -> dict:
    """Veroeffentlicht eine Quelldatei als Einzelseite in einem Buch oder Kapitel.

    target ist (art, id) wie von parse_page_target. link_targets kommt aus
    _resolve_link_map_targets; nicht aufloesbare Anker landen in unresolved.
    Gibt {"id", "slug", "url"}
    zurueck, die URL relativ als /books/<buch-slug>/page/<seiten-slug>. Wirft
    ValueError bei <!-- bookstack:ignore --> oder Seitenname 'Inhaltsverzeichnis'
    (vor jedem API-Aufruf), ebenso bei nicht geschlossenem YAML-Frontmatter, und
    LookupError bei fehlendem Buch/Kapitel oder mehrdeutiger Zielseite;
    HTTPError wird durchgereicht.

    Die Tags kommen aus dem Frontmatter der Quelldatei. Das erste Schreiben der
    Seite sendet sie mit (ersetzt alle Tags der Seite), sofern mindestens einer
    entsteht; sonst bleiben die Tags der Seite unveraendert. Das zweite PUT
    (Links umschreiben) sendet keine Tags.
    """
    name, markdown = read_single_page(source_path)
    tags = read_frontmatter_tags(source_path)

    # Der Einzelseiten-Modus kennt weder ignorierte Abschnitte noch ein Inhaltsverzeichnis.
    if BOOKSTACK_IGNORE_MARKER in markdown:
        raise ValueError(
            f"{BOOKSTACK_IGNORE_MARKER} is not supported in single-page mode ({source_path})."
        )
    if name == "Inhaltsverzeichnis":
        raise ValueError(
            f"Page name 'Inhaltsverzeichnis' is not supported in single-page mode ({source_path})."
        )

    if link_targets:
        markdown = _rewrite_cross_book_links(markdown, link_targets, unresolved)

    # Ziel aufloesen; beim Kapitel kommt das Buch (und damit sein Slug) aus dem Kapitel.
    art, ziel_id = target
    if art == "chapter":
        chapter = get_chapter(base_url, headers, ziel_id)
        if chapter is None:
            raise LookupError(f"Chapter {ziel_id} not found.")
        book_id = chapter["book_id"]
        chapter_id = ziel_id
    else:
        book_id = ziel_id
        chapter_id = None
    book = get_book(base_url, headers, book_id)
    if book is None:
        raise LookupError(f"Book {book_id} not found.")
    if chapter_id is not None:
        print(f"  Target: chapter {chapter_id} (book {book_id})")
    else:
        print(f"  Target: book {book_id}")

    pages = get_pages_in_book(base_url, headers, book_id)
    existing = _find_page_in_target(pages, name, chapter_id)
    if existing is not None:
        page = update_single_page(base_url, headers, existing["id"], name, markdown,
                                  tags=tags)
        print(f"    Updated: {name} (ID {page['id']})")
    else:
        page = create_single_page(base_url, headers, name, markdown,
                                  book_id=book_id, chapter_id=chapter_id, tags=tags)
        print(f"    Created: {name} (ID {page['id']})")
    if tags:
        print(f"    Tags: {len(tags)} from frontmatter")

    # Zweiter Durchgang nach dem Muster von Step 5 in publish_to_bookstack, fuer genau
    # eine Seite: Bilder und Dateien brauchen die Seiten-ID (uploaded_to), die es erst
    # nach dem Schreiben gibt. Alle Umschreibungen laufen in einem Durchgang, damit
    # hoechstens ein weiteres PUT noetig ist.
    abschnitte = [{"title": name, "content": markdown}]
    quellverzeichnis = Path(source_path).resolve().parent

    bild_urls: dict[str, str] = {}
    bilder = _collect_local_images(abschnitte, quellverzeichnis)
    if bilder:
        vorhandene = get_gallery_images(base_url, headers)
        for src, eintrag in bilder.items():
            bild_urls[src] = upsert_gallery_image(
                base_url, headers, page["id"], eintrag["name"],
                eintrag["bytes"], eintrag["mime"], vorhandene,
            )

    datei_urls: dict[str, str] = {}
    dateien = _collect_local_attachments(abschnitte, quellverzeichnis)
    if dateien:
        anhaenge = get_page_attachments(base_url, headers, page["id"])
        for src, eintrag in dateien.items():
            ergebnis = upsert_attachment(
                base_url, headers, page["id"], eintrag["name"], eintrag["bytes"],
                eintrag["name"], anhaenge,
            )
            datei_urls[src] = f"/attachments/{ergebnis['id']}"

    umgeschrieben = _strip_html_anchors(markdown)
    umgeschrieben = _rewrite_image_links(umgeschrieben, bild_urls)
    umgeschrieben = _rewrite_file_links(umgeschrieben, datei_urls)
    umgeschrieben = _rewrite_internal_links(
        umgeschrieben, name, _build_single_page_heading_map(name, markdown),
        {name: page["slug"]}, book["slug"],
    )
    if umgeschrieben != markdown:
        update_single_page(base_url, headers, page["id"], name, umgeschrieben)

    return {
        "id": page["id"],
        "slug": page["slug"],
        "url": f"/books/{book['slug']}/page/{page['slug']}",
    }


def _main_einzelseite(args: argparse.Namespace, readme_path: Path) -> None:
    """Einzelseiten-Modus von main(): veroeffentlicht readme_path als eine Seite.

    Alle Pruefungen laufen vor dem ersten API-Aufruf und enden mit Exit 1. --output
    bleibt bewusst ohne Wirkung; es wird weder geprueft noch eine Datei erzeugt.
    """
    # 1. Optionen des Buchmodus sind mit --page-target nicht vertraeglich.
    unvertraeglich = [
        option for option, wert in (
            ("--book-name", args.book_name),
            ("--product-tag", args.product_tag),
            ("--instance-id", args.instance_id),
            ("--collection", args.collection),
            ("--collection-name", args.collection_name),
            ("--collection-target-page", args.collection_target_page),
        ) if wert is not None
    ]
    if unvertraeglich:
        print(
            f"Error: --page-target cannot be combined with {', '.join(unvertraeglich)}.",
            file=sys.stderr,
        )
        sys.exit(1)

    # 2. Ziel zerlegen.
    try:
        target = parse_page_target(args.page_target)
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    # 3. Ohne --upload gibt es im Einzelseiten-Modus nichts zu tun.
    if not args.upload:
        print("Error: --page-target requires --upload.", file=sys.stderr)
        sys.exit(1)

    # 4. Zugangsdaten wie im Buchmodus.
    base_url = os.environ.get("BOOKSTACK_URL", "").rstrip("/")
    token_id = os.environ.get("BOOKSTACK_TOKEN_ID", "")
    token_secret = os.environ.get("BOOKSTACK_TOKEN_SECRET", "")

    if not all([base_url, token_id, token_secret]):
        print(
            "Error: Set BOOKSTACK_URL, BOOKSTACK_TOKEN_ID, and "
            "BOOKSTACK_TOKEN_SECRET environment variables.",
            file=sys.stderr,
        )
        sys.exit(1)

    headers = _api_headers(token_id, token_secret, args.user_agent)

    # 5. Link-Map wie im Buchmodus (Datei oder Inline-Text). Der Modus laedt immer
    # hoch, also echte Buch- und Seiten-Slugs per API; die link-map-Pfade sind
    # relativ zum Arbeitsverzeichnis (Repo-Wurzel).
    link_map_raw = args.link_map or ""
    if link_map_raw:
        candidate = Path(link_map_raw)
        if candidate.is_file():
            link_map_raw = candidate.read_text(encoding="utf-8")
    link_map = _parse_link_map(link_map_raw)
    # Eine Link-Map-Datei mit nicht geschlossenem Frontmatter bricht den Lauf ab.
    try:
        link_targets = (_resolve_link_map_targets(link_map, base_url, headers, Path.cwd())
                        if link_map else None)
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    unresolved: list[str] = []

    # 6. Veroeffentlichen.
    try:
        ergebnis = publish_single_page(
            base_url, headers, str(readme_path), target, link_targets, unresolved,
        )
    except HTTPError as e:
        body = e.read().decode() if hasattr(e, "read") else ""
        print(f"Error: {e.code} {e.reason}", file=sys.stderr)
        if body:
            print(body, file=sys.stderr)
        sys.exit(1)
    except (ValueError, LookupError, UnerwarteteAntwort) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    # 7. Ausgabe wie im Buchmodus.
    for ziel in sorted(set(unresolved)):
        print(f"  WARNUNG: Anker im Zielbuch nicht gefunden, Link zeigt auf "
              f"den Buchanfang: {ziel}")
    print(f"  Page ID: {ergebnis['id']}")
    print(f"  Page URL: {base_url}{ergebnis['url']}")
    print("Done.")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Convert README.md to BookStack Portable ZIP and optionally publish."
    )
    parser.add_argument(
        "--readme", default="README.md",
        help="Path to the README.md file (default: README.md)",
    )
    parser.add_argument(
        "--output", default="bookstack-import.zip",
        help="Output ZIP file path (default: bookstack-import.zip)",
    )
    parser.add_argument(
        "--book-name", default=None,
        help="Override the book name (default: extracted from H1)",
    )
    parser.add_argument(
        "--product-tag", default=None,
        help="Product tag(s) for BookStack — comma-separated for multi-tag (default: same as book name)",
    )
    parser.add_argument(
        "--instance-id", default=None,
        help="Instance ID for portable ZIP (default: derived from book name)",
    )
    parser.add_argument(
        "--user-agent", default="MesoXPO-DocPublisher/2.0",
        help="User-Agent header for API requests",
    )
    parser.add_argument(
        "--upload", action="store_true",
        help="Publish to BookStack via REST API (upsert: create or update)",
    )
    parser.add_argument(
        "--collection", default=None,
        help="Path to Bruno API collection directory (optional)",
    )
    parser.add_argument(
        "--collection-name", default=None,
        help="Display name for the collection attachment",
    )
    parser.add_argument(
        "--collection-target-page", default=None,
        help="Target page name for the collection attachment",
    )
    parser.add_argument(
        "--link-map", default=None,
        help=(
            "Map cross-MD-file links to other BookStack books. "
            "Either a path to a file or an inline string with one "
            "'filename.md = Book Name' entry per line."
        ),
    )
    parser.add_argument(
        "--page-target", default=None,
        help=(
            "Publish the source file as a single page into an existing book or "
            "chapter: 'book:<id>' or 'chapter:<id>'. Requires --upload; cannot be "
            "combined with --book-name, --product-tag, --instance-id, --collection, "
            "--collection-name or --collection-target-page; --output is ignored."
        ),
    )
    args = parser.parse_args()

    readme_path = Path(args.readme)
    if not readme_path.exists():
        print(f"Error: {readme_path} not found.", file=sys.stderr)
        sys.exit(1)

    if args.page_target:
        _main_einzelseite(args, readme_path)
        return

    # 1. Parse and split README (YAML-Frontmatter ist dabei bereits entfernt)
    try:
        book_name, description, sections = split_readme_into_sections(str(readme_path))
        frontmatter_tags = read_frontmatter_tags(str(readme_path))
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    if args.book_name:
        book_name = args.book_name

    product_tag = args.product_tag or book_name
    instance_id = args.instance_id or book_name.lower().replace(" ", "-").replace(".", "-") + "-docs"

    page_sections = [s for s in sections if not _section_ignored(s)]
    print(f"Book: {book_name}")
    print(f"Product tag(s): {product_tag}")
    print(f"Instance ID: {instance_id}")
    print(f"Pages: {len(page_sections)}")
    if frontmatter_tags:
        print(f"Frontmatter tags: {len(frontmatter_tags)}")

    # 1b. Cross-book link rewriting: ](other.md) -> ](/books/<slug>)
    link_map_raw = args.link_map or ""
    if link_map_raw:
        candidate = Path(link_map_raw)
        if candidate.is_file():
            link_map_raw = candidate.read_text(encoding="utf-8")
    link_map = _parse_link_map(link_map_raw)
    if link_map:
        # Im Upload-Modus die echten Buch- und Seiten-Slugs per API holen; sonst
        # (ZIP-Lauf, fehlende Zugangsdaten) aus den Namen ableiten. Die
        # link-map-Pfade sind relativ zum Arbeitsverzeichnis (Repo-Wurzel).
        api_url = os.environ.get("BOOKSTACK_URL", "").rstrip("/") if args.upload else ""
        api_id = os.environ.get("BOOKSTACK_TOKEN_ID", "")
        api_secret = os.environ.get("BOOKSTACK_TOKEN_SECRET", "")
        api_headers = (_api_headers(api_id, api_secret, args.user_agent)
                       if api_url and api_id and api_secret else None)
        # Eine Link-Map-Datei mit nicht geschlossenem Frontmatter bricht den Lauf ab.
        try:
            targets = _resolve_link_map_targets(
                link_map, api_url or None, api_headers, Path.cwd())
        except ValueError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
        unresolved: list[str] = []
        for section in sections:
            section["content"] = _rewrite_cross_book_links(
                section["content"], targets, unresolved)
        description = _rewrite_cross_book_links(description, targets, unresolved)
        herkunft = "Slugs per API" if api_headers else "deterministische Slugs"
        print(f"Cross-book links: {len(targets)} target(s) mapped ({herkunft})")
        for ziel in sorted(set(unresolved)):
            print(f"  WARNUNG: Anker im Zielbuch nicht gefunden, Link zeigt auf "
                  f"den Buchanfang: {ziel}")

    # 2. Bundle API test collection (optional)
    attachment_config: list[dict] = []
    bundled_files: dict[str, bytes] = {}

    if args.collection:
        collection_bytes, collection_filename = bundle_collection(args.collection)
        if collection_bytes:
            display_name = args.collection_name or f"Bruno API Test Collection ({product_tag})"
            target_page = args.collection_target_page or page_sections[0]["title"] if page_sections else ""
            bundled_files[collection_filename] = collection_bytes
            attachment_config.append({
                "filename": collection_filename,
                "display_name": display_name,
                "target_page": target_page,
            })
            print(f"Collection: {args.collection} -> {collection_filename} "
                  f"({len(collection_bytes):,} bytes)")
        else:
            print(f"Collection: {args.collection} not found, skipping.")

    # 3. Collect local images (relative paths resolve against the source file)
    quell_dir = Path(args.readme).resolve().parent
    images = _collect_local_images(sections, quell_dir)
    datei_anhaenge = _collect_local_attachments(sections, quell_dir)
    if datei_anhaenge:
        namen = ", ".join(e["name"] for e in datei_anhaenge.values())
        print(f"Verlinkte Dateien: {len(datei_anhaenge)} ({namen})")
    if images:
        gesamt = sum(len(i["bytes"]) for i in images.values())
        print(f"Bilder: {len(images)} lokale Datei(en) gefunden ({gesamt:,} Bytes)")

    # 4. Build Portable ZIP (always, for artifact/offline use)
    zip_attachment_files = [
        {**a, "id": i + 1} for i, a in enumerate(attachment_config)
    ]
    zip_files = {**bundled_files,
                 **{i["name"]: i["bytes"] for i in images.values()},
                 **{a["name"]: a["bytes"] for a in datei_anhaenge.values()}}
    data = build_data_json(book_name, description, sections, product_tag, instance_id,
                           zip_attachment_files, images, datei_anhaenge,
                           frontmatter_tags)
    output_path = create_zip(data, args.output, zip_files)
    zip_size = Path(output_path).stat().st_size
    print(f"ZIP created: {output_path} ({zip_size:,} bytes)")

    # 5. Publish via REST API
    if args.upload:
        base_url = os.environ.get("BOOKSTACK_URL", "").rstrip("/")
        token_id = os.environ.get("BOOKSTACK_TOKEN_ID", "")
        token_secret = os.environ.get("BOOKSTACK_TOKEN_SECRET", "")

        if not all([base_url, token_id, token_secret]):
            print(
                "Error: Set BOOKSTACK_URL, BOOKSTACK_TOKEN_ID, and "
                "BOOKSTACK_TOKEN_SECRET environment variables.",
                file=sys.stderr,
            )
            sys.exit(1)

        headers = _api_headers(token_id, token_secret, args.user_agent)

        desc_html = _description_to_html(description)

        tags = _book_tags(product_tag, frontmatter_tags)

        # Build pages list (without TOC, with download section for attachments)
        pages_data: list[dict] = []
        priority = 1
        for section in page_sections:
            # Native Markdown-Tabellen durchreichen (s. Kommentar in build_data_json).
            markdown = section["content"]

            page_atts = [a for a in attachment_config
                         if a["target_page"] == section["title"]]
            if page_atts:
                download_lines = ["\n\n---\n", "### Downloads\n"]
                for a in page_atts:
                    download_lines.append(f"- {a['display_name']}")
                markdown += "\n".join(download_lines) + "\n"

            pages_data.append({
                "name": section["title"],
                "markdown": markdown,
                "priority": priority,
            })
            priority += 1

        try:
            book_id = publish_to_bookstack(
                base_url, headers, book_name,
                desc_html, tags, pages_data,
                attachment_config, bundled_files, images, datei_anhaenge,
            )
            book_url = f"{base_url}/books/{book_id}"
            print(f"  Book URL: {book_url}")
        except HTTPError as e:
            body = e.read().decode() if hasattr(e, "read") else ""
            print(f"Error: {e.code} {e.reason}", file=sys.stderr)
            if body:
                print(body, file=sys.stderr)
            sys.exit(1)
        except UnerwarteteAntwort as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)

    print("Done.")


if __name__ == "__main__":
    main()
