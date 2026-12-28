#!/usr/bin/env python3
"""Unit tests for the link rewriting in publish_to_bookstack.

Run from this directory::

    python -m unittest test_publish_to_bookstack -v

These cover the two defects that made links dead in BookStack:

* headings containing ``&`` were unresolvable because consecutive hyphens
  were collapsed, so their links were never rewritten;
* same-page anchors were left untouched although BookStack replaces GitHub
  heading slugs with its own ``bkmrk-*`` ids.
"""

import base64
import io
import tempfile
import zipfile
import unittest
from pathlib import Path
from unittest import mock
import contextlib
import os
import sys
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import publish_to_bookstack as pub
from publish_to_bookstack import (
    _bookstack_anchor_id,
    _build_heading_page_map,
    _collect_local_images,
    _heading_slug,
    _is_local_image_path,
    _rewrite_image_links,
    _rewrite_internal_links,
    build_data_json,
)

# Kleinstes gueltiges PNG (1x1 transparent) -- reicht, es wird nur durchgereicht.
PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)

# Frontmatter der beiden Praxisbeispiele (Repo AurumX-ERPConnectors, Stand 27.11.2026).
KB_FRONTMATTER = (
    "---\n"
    'title: "Grafiken: Prozessablauf von der WinLine bis ins aurumX-Frontend"\n'
    'description: "Beschreibt, wie Grafiken aus mesonic WinLine über den aurumX '
    'ERP-Connector und das aurumX-Backend ins Frontend gelangen."\n'
    "article-type: Konzept, Konfiguration, Problembehandlung\n"
    "audience: Support, Implementierung, Administration\n"
    "applies-to:\n"
    "  - aurumX ERP-Connector\n"
    "  - aurumX Backend\n"
    "  - aurumX Frontend\n"
    "  - mesonic WinLine\n"
    "updated: 2026-11-27\n"
    "---\n"
)
EXT_FRONTMATTER = (
    "---\n"
    'title: "Bilder im aurumX-Portal: So gelangen Ihre Grafiken aus der WinLine ins Portal"\n'
    'description: "Anwenderhilfe: Wie Bilder für Konten und Artikel ins aurumX-Portal kommen."\n'
    "audience: Anwenderinnen und Anwender (WinLine, aurumX Backend, aurumX Portal)\n"
    "updated: 2026-11-27\n"
    "---\n"
)
KB_TAGS = [
    {"name": "audience", "value": "Support"},
    {"name": "audience", "value": "Implementierung"},
    {"name": "audience", "value": "Administration"},
    {"name": "article-type", "value": "Konzept"},
    {"name": "article-type", "value": "Konfiguration"},
    {"name": "article-type", "value": "Problembehandlung"},
    {"name": "applies-to", "value": "aurumX ERP-Connector"},
    {"name": "applies-to", "value": "aurumX Backend"},
    {"name": "applies-to", "value": "aurumX Frontend"},
    {"name": "applies-to", "value": "mesonic WinLine"},
    {"name": "updated", "value": "2026-11-27"},
]
EXT_TAGS = [
    {"name": "audience",
     "value": "Anwenderinnen und Anwender (WinLine, aurumX Backend, aurumX Portal)"},
    {"name": "updated", "value": "2026-11-27"},
]


class HeadingSlugTests(unittest.TestCase):
    def test_matches_github_for_plain_heading(self):
        self.assertEqual(_heading_slug("Lizenz prüfen"), "lizenz-prüfen")

    def test_keeps_double_hyphen_from_removed_ampersand(self):
        # GitHub does not collapse the two hyphens the removed "&" leaves behind.
        self.assertEqual(_heading_slug("Anmeldung & Sitzung"), "anmeldung--sitzung")

    def test_strips_punctuation_but_keeps_digits(self):
        self.assertEqual(_heading_slug("1. Konfigurationsübersicht"), "1-konfigurationsübersicht")


class BookstackAnchorIdTests(unittest.TestCase):
    def test_url_encodes_umlauts(self):
        self.assertEqual(_bookstack_anchor_id("Lizenz prüfen", set()), "bkmrk-lizenz-pr%C3%BCfen")

    def test_truncates_text_to_twenty_characters(self):
        # "rollen-und-berechtig" is exactly 20 characters.
        self.assertEqual(
            _bookstack_anchor_id("Rollen und Berechtigungen einrichten", set()),
            "bkmrk-rollen-und-berechtig",
        )

    def test_lowercases_ascii_only(self):
        # PHP strtolower is byte-wise: a leading "Ä" survives unchanged.
        self.assertEqual(_bookstack_anchor_id("Änderungen", set()), "bkmrk-%C3%84nderungen")

    def test_appends_counter_for_duplicates(self):
        used: set[str] = set()
        self.assertEqual(_bookstack_anchor_id("Überblick", used), "bkmrk-%C3%9Cberblick")
        self.assertEqual(_bookstack_anchor_id("Überblick", used), "bkmrk-%C3%9Cberblick-1")
        self.assertEqual(_bookstack_anchor_id("Überblick", used), "bkmrk-%C3%9Cberblick-2")

    def test_counter_uses_truncated_base(self):
        used: set[str] = set()
        lang = "Konfiguration der Schnittstelle"
        # 20 characters of "konfiguration-der-schnittstelle" -> "konfiguration-der-sc"
        self.assertEqual(_bookstack_anchor_id(lang, used), "bkmrk-konfiguration-der-sc")
        self.assertEqual(_bookstack_anchor_id(lang, used), "bkmrk-konfiguration-der-sc-1")


SECTIONS = [
    {
        "title": "Ersteinrichtung (Administratoren)",
        "content": "### Lizenz prüfen\ntext\n\n### Mandanten freischalten\ntext\n",
    },
    {
        "title": "Anmeldung & Sitzung",
        "content": "### Zwei-Faktor\ntext\n",
    },
]


class RewriteInternalLinksTests(unittest.TestCase):
    def setUp(self):
        self.heading_map = _build_heading_page_map(SECTIONS)
        self.page_slugs = {
            "Ersteinrichtung (Administratoren)": "ersteinrichtung-administratoren",
            "Anmeldung & Sitzung": "anmeldung-sitzung",
        }

    def _rewrite(self, markdown, page="Ersteinrichtung (Administratoren)"):
        return _rewrite_internal_links(markdown, page, self.heading_map, self.page_slugs, "buch")

    def test_same_page_subheading_becomes_bkmrk_anchor(self):
        self.assertEqual(
            self._rewrite("siehe [Lizenz prüfen](#lizenz-prüfen)"),
            "siehe [Lizenz prüfen](#bkmrk-lizenz-pr%C3%BCfen)",
        )

    def test_cross_page_link_gets_page_url_and_anchor(self):
        self.assertEqual(
            self._rewrite("siehe [Zwei-Faktor](#zwei-faktor)"),
            "siehe [Zwei-Faktor](/books/buch/page/anmeldung-sitzung#bkmrk-zwei-faktor)",
        )

    def test_cross_page_link_to_page_title_has_no_fragment(self):
        # Heading with "&": resolvable only because hyphens are no longer collapsed.
        self.assertEqual(
            self._rewrite("siehe [Anmeldung](#anmeldung--sitzung)"),
            "siehe [Anmeldung](/books/buch/page/anmeldung-sitzung)",
        )

    def test_link_to_own_page_title_points_at_the_page(self):
        self.assertEqual(
            self._rewrite("[nach oben](#ersteinrichtung-administratoren)"),
            "[nach oben](/books/buch/page/ersteinrichtung-administratoren)",
        )

    def test_unknown_anchor_is_left_untouched(self):
        markdown = "siehe [Dark Mode](#dunkle-darstellung)"
        self.assertEqual(self._rewrite(markdown), markdown)

    def test_external_links_are_left_untouched(self):
        markdown = "siehe [Handbuch](https://example.com/a#b)"
        self.assertEqual(self._rewrite(markdown), markdown)


class LocalImagePathTests(unittest.TestCase):
    def test_relative_paths_are_local(self):
        self.assertTrue(_is_local_image_path("bilder/suche.png"))
        self.assertTrue(_is_local_image_path("./bilder/suche.png"))

    def test_absolute_and_remote_paths_are_not(self):
        for pfad in ["https://example.com/a.png", "http://example.com/a.png",
                     "//example.com/a.png", "/img/a.png", "data:image/png;base64,AAA"]:
            with self.subTest(pfad=pfad):
                self.assertFalse(_is_local_image_path(pfad))


class CollectLocalImagesTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        (self.dir / "bilder").mkdir()
        (self.dir / "bilder" / "suche.png").write_bytes(PNG_1PX)
        (self.dir / "bilder" / "notiz.svg").write_bytes(b"<svg/>")
        self.addCleanup(self._tmp.cleanup)

    def _sammle(self, *inhalte):
        sections = [{"title": f"Seite {i+1}", "content": c} for i, c in enumerate(inhalte)]
        return _collect_local_images(sections, self.dir)

    def test_finds_local_image_and_reads_bytes(self):
        bilder = self._sammle("Text\n\n![Suche](bilder/suche.png)\n")
        self.assertEqual(list(bilder), ["bilder/suche.png"])
        eintrag = bilder["bilder/suche.png"]
        self.assertEqual(eintrag["bytes"], PNG_1PX)
        self.assertEqual(eintrag["mime"], "image/png")
        self.assertEqual(eintrag["pages"], ["Seite 1"])

    def test_image_used_on_two_pages_is_collected_once(self):
        bilder = self._sammle("![A](bilder/suche.png)", "![B](bilder/suche.png)")
        self.assertEqual(len(bilder), 1)
        self.assertEqual(bilder["bilder/suche.png"]["pages"], ["Seite 1", "Seite 2"])

    def test_remote_images_are_ignored(self):
        self.assertEqual(self._sammle("![X](https://example.com/a.png)"), {})

    def test_missing_file_is_skipped(self):
        self.assertEqual(self._sammle("![X](bilder/fehlt.png)"), {})

    def test_unsupported_format_is_skipped(self):
        # BookStack nimmt nur png/jpeg/gif/webp an.
        self.assertEqual(self._sammle("![X](bilder/notiz.svg)"), {})

    def test_ignored_sections_contribute_nothing(self):
        sections = [{"title": "Intern",
                     "content": "<!-- bookstack:ignore -->\n![X](bilder/suche.png)"}]
        self.assertEqual(_collect_local_images(sections, self.dir), {})


class RewriteImageLinksTests(unittest.TestCase):
    def test_replaces_only_known_paths(self):
        md = "![Suche](bilder/suche.png) und ![Extern](https://example.com/a.png)"
        ergebnis = _rewrite_image_links(md, {"bilder/suche.png": "/uploads/images/suche.png"})
        self.assertEqual(
            ergebnis,
            "![Suche](/uploads/images/suche.png) und ![Extern](https://example.com/a.png)",
        )

    def test_keeps_optional_title(self):
        md = '![Suche](bilder/suche.png "Die Suchmaske")'
        ergebnis = _rewrite_image_links(md, {"bilder/suche.png": "/u/s.png"})
        self.assertEqual(ergebnis, '![Suche](/u/s.png "Die Suchmaske")')

    def test_leaves_plain_links_untouched(self):
        md = "[kein Bild](bilder/suche.png)"
        self.assertEqual(_rewrite_image_links(md, {"bilder/suche.png": "/u/s.png"}), md)


class ZipExportImageTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        (self.dir / "a.png").write_bytes(PNG_1PX)
        self.addCleanup(self._tmp.cleanup)

    def test_zip_uses_bsexport_token_and_declares_image(self):
        sections = [{"title": "Seite", "content": "![Alt](a.png)"}]
        bilder = _collect_local_images(sections, self.dir)
        data = build_data_json("Buch", "", sections, "produkt", "inst", None, bilder)
        seite = data["book"]["pages"][0]
        self.assertEqual(seite["markdown"], "![Alt]([[bsexport:image:1]])")
        self.assertEqual(
            seite["images"],
            [{"id": 1, "name": "a.png", "file": "a.png", "type": "gallery"}],
        )

    def test_image_on_two_pages_is_declared_once(self):
        sections = [{"title": "Eins", "content": "![A](a.png)"},
                    {"title": "Zwei", "content": "![B](a.png)"}]
        bilder = _collect_local_images(sections, self.dir)
        data = build_data_json("Buch", "", sections, "produkt", "inst", None, bilder)
        eins, zwei = data["book"]["pages"]
        # Deklaration nur bei der ersten Seite -- doppelte IDs verletzen die
        # Eindeutigkeitspruefung des BookStack-Imports.
        self.assertEqual(len(eins["images"]), 1)
        self.assertEqual(zwei["images"], [])
        # Der Verweis funktioniert trotzdem auf beiden Seiten.
        self.assertIn("[[bsexport:image:1]]", eins["markdown"])
        self.assertIn("[[bsexport:image:1]]", zwei["markdown"])

    def test_zip_without_images_keeps_empty_list(self):
        sections = [{"title": "Seite", "content": "nur Text"}]
        data = build_data_json("Buch", "", sections, "produkt", "inst")
        self.assertEqual(data["book"]["pages"][0]["images"], [])


class CollectLocalAttachmentsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        (self.dir / "rechner.html").write_text("<html>Kalkulator</html>", encoding="utf-8")
        (self.dir / "muster.pdf").write_bytes(b"%PDF-1.4 ...")
        (self.dir / "nachbar.md").write_text("# Nachbar", encoding="utf-8")
        self.addCleanup(self._tmp.cleanup)

    def _sammle(self, *inhalte):
        sections = [{"title": f"Seite {i+1}", "content": c} for i, c in enumerate(inhalte)]
        return pub._collect_local_attachments(sections, self.dir)

    def test_html_is_zipped_before_attaching(self):
        anhaenge = self._sammle("[Kalkulator](rechner.html)")
        eintrag = anhaenge["rechner.html"]
        self.assertEqual(eintrag["name"], "rechner.zip")
        with zipfile.ZipFile(io.BytesIO(eintrag["bytes"])) as zf:
            self.assertEqual(zf.namelist(), ["rechner.html"])
            self.assertEqual(zf.read("rechner.html").decode(), "<html>Kalkulator</html>")

    def test_other_types_are_attached_unchanged(self):
        anhaenge = self._sammle("[Muster](muster.pdf)")
        self.assertEqual(anhaenge["muster.pdf"]["name"], "muster.pdf")
        self.assertEqual(anhaenge["muster.pdf"]["bytes"], b"%PDF-1.4 ...")

    def test_markdown_targets_are_ignored(self):
        # Die behandelt das Cross-Book-Rewriting.
        self.assertEqual(self._sammle("[Nachbar](nachbar.md)"), {})

    def test_markdown_target_with_anchor_is_ignored(self):
        # Ohne Abtrennen des Ankers liefe das als "Datei nicht gefunden" auf.
        self.assertEqual(self._sammle("[Nachbar](nachbar.md#abschnitt)"), {})

    def test_pure_anchor_link_is_ignored(self):
        self.assertEqual(self._sammle("[Oben](#ueberblick)"), {})

    def test_images_are_not_treated_as_attachments(self):
        self.assertEqual(self._sammle("![Bild](rechner.html)"), {})

    def test_remote_and_missing_targets_are_skipped(self):
        self.assertEqual(self._sammle("[X](https://example.com/a.html)"), {})
        self.assertEqual(self._sammle("[X](fehlt.html)"), {})

    def test_same_file_on_two_pages_collected_once(self):
        anhaenge = self._sammle("[A](rechner.html)", "[B](rechner.html)")
        self.assertEqual(len(anhaenge), 1)
        self.assertEqual(anhaenge["rechner.html"]["pages"], ["Seite 1", "Seite 2"])

    def test_zip_export_declares_attachment_and_rewrites_link(self):
        sections = [{"title": "Seite", "content": "[Kalkulator](rechner.html)"}]
        anhaenge = pub._collect_local_attachments(sections, self.dir)
        data = build_data_json("Buch", "", sections, "t", "i", None, None, anhaenge)
        seite = data["book"]["pages"][0]
        self.assertEqual(seite["markdown"], "[Kalkulator]([[bsexport:attachment:1]])")
        self.assertEqual(
            seite["attachments"],
            [{"id": 1, "name": "rechner.zip", "file": "rechner.zip"}],
        )

    def test_attachment_ids_do_not_collide_with_collection(self):
        # Die Bruno-Collection belegt ID 1, die verlinkte Datei muss danach kommen.
        sections = [{"title": "Seite", "content": "[Kalkulator](rechner.html)"}]
        anhaenge = pub._collect_local_attachments(sections, self.dir)
        collection = [{"id": 1, "display_name": "API-Tests",
                       "filename": "api.zip", "target_page": "Seite"}]
        data = build_data_json("Buch", "", sections, "t", "i", collection, None, anhaenge)
        ids = [a["id"] for a in data["book"]["pages"][0]["attachments"]]
        self.assertEqual(ids, [1, 2])
        self.assertIn("[[bsexport:attachment:2]]", data["book"]["pages"][0]["markdown"])


class UpsertGalleryImageTests(unittest.TestCase):
    """Die Wiedererkennung ist der kritische Teil: ohne sie legt jeder Lauf
    eine weitere Kopie an, weil BookStack Dateinamen beim Upload eindeutig macht."""

    def setUp(self):
        self.aufrufe: list[dict] = []
        # Antwort auf GET /api/image-gallery/{id}/data: Bytes oder HTTP-Status.
        self.gespeichert: bytes | int = PNG_1PX

        def _fake_api_request(method, url, headers, data=None, content_type=None):
            self.aufrufe.append({"method": method, "url": url, "data": data})
            if url.endswith("/data"):
                if isinstance(self.gespeichert, int):
                    fehler = HTTPError(url, self.gespeichert, "Error", None, io.BytesIO(b""))
                    self.addCleanup(fehler.close)
                    raise fehler
                return self.gespeichert
            return {"id": 99, "name": "suche.png", "url": "/uploads/images/suche.png"}

        patcher = mock.patch.object(pub, "_api_request", _fake_api_request)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_uploads_when_gallery_is_empty(self):
        vorhandene: list[dict] = []
        url = pub.upsert_gallery_image("https://bs", {}, 7, "suche.png", PNG_1PX,
                                       "image/png", vorhandene)
        self.assertEqual(url, "/uploads/images/suche.png")
        self.assertEqual(len(self.aufrufe), 1)
        self.assertEqual(self.aufrufe[0]["method"], "POST")

    def _vorhandenes(self, vorhandene=None):
        """Veröffentlicht PNG_1PX über das vorhandene Bild 5 und liefert die Adresse."""
        if vorhandene is None:
            vorhandene = [{"id": 5, "name": "suche.png", "uploaded_to": 7, "url": "/uploads/alt.png"}]
        return pub.upsert_gallery_image("https://bs", {}, 7, "suche.png", PNG_1PX,
                                        "image/png", vorhandene)

    def _ersetzungen(self):
        return [a for a in self.aufrufe if a["method"] != "GET"]

    def test_unchanged_image_is_not_written(self):
        self.assertEqual(self._vorhandenes(), "/uploads/alt.png")
        self.assertEqual([(a["method"], a["url"]) for a in self.aufrufe],
                         [("GET", "https://bs/api/image-gallery/5/data")])

    def test_changed_image_is_replaced(self):
        self.gespeichert = b"alt"
        self.assertEqual(self._vorhandenes(), "/uploads/alt.png", "die Adresse bleibt gleich")
        ersetzt = self._ersetzungen()
        self.assertEqual([(a["method"], a["url"]) for a in ersetzt],
                         [("POST", "https://bs/api/image-gallery/5")])
        # PHP liest Dateien nur aus einem POST, deshalb steht die Methode im Formular.
        self.assertIn(b'name="_method"\r\n\r\nPUT\r\n', ersetzt[0]["data"])
        self.assertIn(b'name="name"\r\n\r\nsuche.png\r\n', ersetzt[0]["data"])
        self.assertIn(PNG_1PX, ersetzt[0]["data"])

    def test_image_is_replaced_when_data_is_not_available(self):
        # BookStack vor v25.11 kennt den Endpunkt nicht.
        self.gespeichert = 404
        self.assertEqual(self._vorhandenes(), "/uploads/alt.png")
        self.assertEqual(len(self._ersetzungen()), 1)

    def test_other_errors_while_reading_stop_the_run(self):
        self.gespeichert = 403
        with self.assertRaises(HTTPError):
            self._vorhandenes()
        self.assertEqual(self._ersetzungen(), [])

    def test_same_image_is_compared_once_per_run(self):
        self.gespeichert = b"alt"
        vorhandene = [{"id": 5, "name": "suche.png", "uploaded_to": 7, "url": "/uploads/alt.png"}]
        for _ in range(2):
            self.assertEqual(self._vorhandenes(vorhandene), "/uploads/alt.png")
        self.assertEqual(len(self.aufrufe), 2, "ein Vergleich und ein Ersetzen, danach nichts mehr")

    def test_same_name_on_other_page_is_uploaded_separately(self):
        # uploaded_to gehoert zur Identitaet: dasselbe Bild auf einer anderen
        # Seite ist in BookStack ein eigener Galerie-Eintrag.
        vorhandene = [{"name": "suche.png", "uploaded_to": 3, "url": "/uploads/alt.png"}]
        url = pub.upsert_gallery_image("https://bs", {}, 7, "suche.png", PNG_1PX,
                                       "image/png", vorhandene)
        self.assertEqual(url, "/uploads/images/suche.png")
        self.assertEqual(len(self.aufrufe), 1)

    def test_second_call_in_same_run_reuses_first_upload(self):
        vorhandene: list[dict] = []
        for _ in range(2):
            pub.upsert_gallery_image("https://bs", {}, 7, "suche.png", PNG_1PX,
                                     "image/png", vorhandene)
        self.assertEqual(len(self.aufrufe), 1, "der zweite Aufruf darf nicht erneut hochladen")


class ParsePageTargetTests(unittest.TestCase):
    def test_book_target(self):
        self.assertEqual(pub.parse_page_target("book:977"), ("book", 977))

    def test_chapter_target(self):
        self.assertEqual(pub.parse_page_target("chapter:949"), ("chapter", 949))

    def test_surrounding_whitespace_is_ignored(self):
        self.assertEqual(pub.parse_page_target(" chapter:949 "), ("chapter", 949))

    def test_invalid_values_raise_with_message(self):
        for wert in ["kapitel:949", "949", "book:", "book:abc", "Book:977",
                     "book:9a", "book:977:1", "chapter:-3", "book:١٢"]:
            with self.subTest(wert=wert):
                with self.assertRaises(ValueError) as ctx:
                    pub.parse_page_target(wert)
                self.assertEqual(
                    str(ctx.exception),
                    f"Invalid --page-target '{wert}': expected book:<id> or chapter:<id>",
                )


class ReadSinglePageTests(unittest.TestCase):
    def _lesen(self, dateiname: str, inhalt: str) -> tuple[str, str]:
        """Schreibt die Quelldatei (UTF-8) in ein Temp-Verzeichnis und liest sie ein."""
        with tempfile.TemporaryDirectory() as tmp:
            pfad = Path(tmp) / dateiname
            pfad.write_text(inhalt, encoding="utf-8")
            return pub.read_single_page(str(pfad))

    def test_h1_becomes_name_and_is_removed(self):
        self.assertEqual(
            self._lesen("seite.md", "# Seite A\n\nIntro\n\n## Teil\nText\n"),
            ("Seite A", "Intro\n\n## Teil\nText"),
        )

    def test_only_first_h1_is_used(self):
        name, markdown = self._lesen("seite.md", "# Eins\n\nText\n\n# Zwei\n")
        self.assertEqual(name, "Eins")
        self.assertEqual(markdown, "Text\n\n# Zwei")

    def test_without_h1_uses_file_stem(self):
        name, markdown = self._lesen("Mein-Artikel.md", "Text\n\n## Teil\n")
        self.assertEqual(name, "Mein-Artikel")
        self.assertEqual(markdown, "Text\n\n## Teil")

    def test_h2_is_not_taken_as_name(self):
        name, markdown = self._lesen("x.md", "## Nur H2\nText")
        self.assertEqual(name, "x")
        self.assertTrue(markdown.startswith("## Nur H2"))

    def test_ignore_below_cuts_rest(self):
        _, markdown = self._lesen(
            "seite.md",
            "# A\nsichtbar\n<!-- bookstack:ignore-below -->\ngeheim\n",
        )
        self.assertNotIn("geheim", markdown)
        self.assertIn("sichtbar", markdown)

    def test_h1_below_ignore_marker_is_not_used(self):
        name, _ = self._lesen("y.md", "Text\n<!-- bookstack:ignore-below -->\n# Spät\n")
        self.assertEqual(name, "y")

    def test_frontmatter_is_not_in_markdown(self):
        self.assertEqual(
            self._lesen("seite.md", KB_FRONTMATTER + "\n# Grafiken\n\n**Gilt für:** x\n"),
            ("Grafiken", "**Gilt für:** x"))

    def test_frontmatter_with_crlf_is_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            pfad = Path(tmp) / "seite.md"
            pfad.write_bytes((EXT_FRONTMATTER + "# Bilder\n\nText\n")
                             .replace("\n", "\r\n").encode("utf-8"))
            self.assertEqual(pub.read_single_page(str(pfad)), ("Bilder", "Text"))

    def test_unclosed_frontmatter_raises(self):
        with self.assertRaises(ValueError):
            self._lesen("seite.md", "---\ntitle: x\n# A\nText\n")


class SinglePageHeadingMapTests(unittest.TestCase):
    MD = ("Intro\n\n## Überblick\ntext\n\n### Zugriff einrichten\ntext\n\n"
          "#### Details zur Konfiguration\ntext\n\n## Größe & Maße\ntext\n")

    def _rewrite(self, md_link: str) -> str:
        """Schreibt einen Sprungmarken-Link mit der Karte der Beispielseite um."""
        karte = pub._build_single_page_heading_map("Seite A", self.MD)
        return _rewrite_internal_links(md_link, "Seite A", karte, {"Seite A": "seite-a"}, "buch")

    def test_link_to_h2_becomes_bkmrk(self):
        self.assertEqual(self._rewrite("[a](#überblick)"), "[a](#bkmrk-%C3%9Cberblick)")

    def test_link_to_h4_becomes_bkmrk(self):
        self.assertEqual(self._rewrite("[a](#details-zur-konfiguration)"),
                         "[a](#bkmrk-details-zur-konfigur)")

    def test_umlaut_and_sharp_s_heading(self):
        self.assertEqual(self._rewrite("[a](#größe--maße)"),
                         "[a](#bkmrk-gr%C3%B6%C3%9Fe-%26-ma%C3%9Fe)")

    def test_link_to_page_name_points_at_page(self):
        self.assertEqual(self._rewrite("[oben](#seite-a)"), "[oben](/books/buch/page/seite-a)")

    def test_unknown_anchor_is_left_untouched(self):
        self.assertEqual(self._rewrite("[x](#gibt-es-nicht)"), "[x](#gibt-es-nicht)")

    def test_duplicate_headings_numbered_like_book_mode(self):
        # Wie _build_heading_page_map: Bei gleichem Slug gewinnt die zweite Ueberschrift (-1).
        karte = pub._build_single_page_heading_map("Seite A", "## Überblick\n\n### Überblick\n")
        self.assertEqual(karte["überblick"]["anchor"], "bkmrk-%C3%9Cberblick-1")

    def test_matches_book_mode_for_h3_to_h6(self):
        md = "### Eins\ntext\n\n#### Zwei\ntext\n\n##### Drei\n\n###### Vier\n\n### Eins\n"
        self.assertEqual(
            pub._build_single_page_heading_map("Seite A", md),
            _build_heading_page_map([{"title": "Seite A", "content": md}]),
        )

    def test_page_name_has_no_anchor(self):
        karte = pub._build_single_page_heading_map("Seite A", self.MD)
        self.assertEqual(karte["seite-a"], {"page": "Seite A", "anchor": None})


class FakeBookStack:
    """Ersetzt pub._api_request: beantwortet BookStack-Aufrufe aus Testdaten und
    protokolliert jeden Aufruf als {"method", "path", "query", "payload"}."""

    def __init__(self, books=(), chapters=(), pages=(), gallery=(), attachments=(),
                 filter_ignorieren=False, fehler=None):
        self.books = list(books)
        self.chapters = list(chapters)
        self.pages = list(pages)
        self.gallery = list(gallery)
        self.attachments = list(attachments)
        # True: GET /api/pages liefert alle Seiten, auch wenn filter[book_id] gesetzt ist.
        self.filter_ignorieren = filter_ignorieren
        # {(methode, pfad): statuscode}: der Aufruf endet mit einem HTTPError.
        self.fehler = dict(fehler or {})
        self.aufrufe: list[dict] = []
        # Alle erzeugten HTTPError; schliessen() schließt sie am Testende.
        self._fehlerobjekte: list[HTTPError] = []

    def __call__(self, method, url, headers, data=None, content_type=None):
        teile = urlsplit(url)
        query = parse_qs(teile.query)
        nutzlast = data
        if content_type == "application/json":
            nutzlast = pub.json.loads(data)
        self.aufrufe.append({"method": method, "path": teile.path,
                             "query": query, "payload": nutzlast})

        if (method, teile.path) in self.fehler:
            raise self._http_fehler(url, self.fehler[(method, teile.path)], "Error")

        for bild in self.gallery:
            if (method, teile.path) == ("GET", f"/api/image-gallery/{bild.get('id')}/data"):
                return bild["data"]

        # Numerische ID im letzten Pfadsegment durch {id} ersetzen: "/api/books/977" -> Route.
        segmente = teile.path.split("/")
        kennung = None
        if segmente[-1].isdecimal():
            kennung = int(segmente[-1])
            segmente[-1] = "{id}"
        route = (method, "/".join(segmente))

        if route == ("GET", "/api/books"):
            return {"data": list(self.books), "total": len(self.books)}
        if route == ("GET", "/api/books/{id}"):
            return self._datensatz(self.books, kennung, url)
        if route == ("GET", "/api/chapters/{id}"):
            return self._datensatz(self.chapters, kennung, url)
        if route == ("GET", "/api/pages"):
            seiten = self.pages
            if "filter[book_id]" in query and not self.filter_ignorieren:
                seiten = [s for s in seiten
                          if str(s.get("book_id")) in query["filter[book_id]"]]
            return {"data": list(seiten), "total": len(seiten)}
        if route == ("POST", "/api/pages"):
            return {"id": 500, "slug": pub._book_name_to_slug(nutzlast["name"]), **nutzlast}
        if route == ("PUT", "/api/pages/{id}"):
            return {"id": kennung, "slug": pub._book_name_to_slug(nutzlast["name"]), **nutzlast}
        if route == ("GET", "/api/image-gallery"):
            return {"data": list(self.gallery), "total": len(self.gallery)}
        if route == ("GET", "/api/attachments"):
            return {"data": list(self.attachments), "total": len(self.attachments)}
        if route == ("POST", "/api/image-gallery"):
            return {"id": 70, "url": "/uploads/images/gallery/neu.png"}
        if route == ("POST", "/api/attachments"):
            return {"id": 31}
        raise AssertionError(f"unerwarteter Aufruf {method} {url}")

    def _http_fehler(self, url: str, code: int, text: str) -> HTTPError:
        """HTTPError wie von urlopen. Der Antwortstrom bleibt lesbar (e.read() liefert
        b""), damit Fehlerbehandlung wie in main() ihn auslesen kann; geschlossen wird
        erst in schliessen(), sonst meldet Python eine ResourceWarning."""
        fehler = HTTPError(url, code, text, None, io.BytesIO(b""))
        self._fehlerobjekte.append(fehler)
        return fehler

    def schliessen(self) -> None:
        """Schließt alle erzeugten HTTPError (Aufräumen am Testende)."""
        for fehler in self._fehlerobjekte:
            fehler.close()

    def _datensatz(self, bestand: list[dict], kennung: int, url: str) -> dict:
        """Liefert den Datensatz mit dieser ID oder wirft wie BookStack einen 404."""
        for eintrag in bestand:
            if eintrag.get("id") == kennung:
                return eintrag
        raise self._http_fehler(url, 404, "Not Found")

    def schreibende(self) -> list[dict]:
        """Alle protokollierten Aufrufe außer GET."""
        return [a for a in self.aufrufe if a["method"] != "GET"]


class EinzelseitenApiTestMixin:
    """Hilfe für Tests des Einzelseiten-Modus gegen FakeBookStack.

    Vor unittest.TestCase einbinden. Jeder Test, der _fake() nutzt, prüft am Ende
    automatisch die Schutzregeln des Modus: kein DELETE und kein schreibender
    Aufruf auf /api/books oder /api/chapters."""

    def _fake(self, **daten) -> FakeBookStack:
        fake = FakeBookStack(**daten)
        patcher = mock.patch.object(pub, "_api_request", fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(fake.schliessen)
        self.addCleanup(self._pruefe_schutzregeln, fake)
        return fake

    def _pruefe_schutzregeln(self, fake: FakeBookStack) -> None:
        loeschend = [a for a in fake.aufrufe if a["method"] == "DELETE"]
        self.assertEqual(loeschend, [], "der Einzelseiten-Modus darf nichts löschen")
        buch_oder_kapitel = [a for a in fake.schreibende()
                             if a["path"].startswith(("/api/books", "/api/chapters"))]
        self.assertEqual(buch_oder_kapitel, [],
                         "der Einzelseiten-Modus darf Bücher und Kapitel nicht schreiben")


class GetBookChapterTests(EinzelseitenApiTestMixin, unittest.TestCase):
    BUCH = {"id": 977, "name": "Testbuch", "slug": "testbuch"}
    KAPITEL = {"id": 949, "book_id": 977, "name": "Kapitel A", "slug": "kapitel-a"}

    def test_get_book_returns_record(self):
        fake = self._fake(books=[self.BUCH])
        self.assertEqual(pub.get_book("https://bs", {}, 977)["slug"], "testbuch")
        self.assertEqual([(a["method"], a["path"]) for a in fake.aufrufe],
                         [("GET", "/api/books/977")])

    def test_get_book_missing_returns_none(self):
        self._fake(books=[self.BUCH])
        self.assertIsNone(pub.get_book("https://bs", {}, 1))

    def test_get_chapter_returns_record(self):
        fake = self._fake(chapters=[self.KAPITEL])
        self.assertEqual(pub.get_chapter("https://bs", {}, 949)["book_id"], 977)
        self.assertEqual([(a["method"], a["path"]) for a in fake.aufrufe],
                         [("GET", "/api/chapters/949")])

    def test_get_chapter_missing_returns_none(self):
        self._fake(chapters=[self.KAPITEL])
        self.assertIsNone(pub.get_chapter("https://bs", {}, 1))

    def test_other_http_errors_propagate(self):
        self._fake(books=[self.BUCH], fehler={("GET", "/api/books/977"): 403})
        with self.assertRaises(HTTPError) as ctx:
            pub.get_book("https://bs", {}, 977)
        self.assertEqual(ctx.exception.code, 403)


class FindPageInTargetTests(unittest.TestCase):
    def test_book_target_matches_page_without_chapter(self):
        seiten = [
            {"id": 11, "name": "Seite A", "book_id": 977, "chapter_id": None},
            {"id": 12, "name": "Seite B", "book_id": 977, "chapter_id": 0},
        ]
        self.assertEqual(pub._find_page_in_target(seiten, "Seite A", None)["id"], 11)
        self.assertEqual(pub._find_page_in_target(seiten, "Seite B", None)["id"], 12)

    def test_book_target_ignores_page_in_chapter(self):
        seiten = [{"id": 11, "name": "Seite A", "book_id": 977, "chapter_id": 949}]
        self.assertIsNone(pub._find_page_in_target(seiten, "Seite A", None))

    def test_chapter_target_matches_only_that_chapter(self):
        seiten = [
            {"id": 11, "name": "Seite A", "book_id": 977, "chapter_id": 949},
            {"id": 12, "name": "Seite A", "book_id": 977, "chapter_id": 950},
        ]
        self.assertEqual(pub._find_page_in_target(seiten, "Seite A", 949)["id"], 11)

    def test_name_must_match_exactly(self):
        seiten = [{"id": 11, "name": "Seite a", "book_id": 977, "chapter_id": None}]
        self.assertIsNone(pub._find_page_in_target(seiten, "Seite A", None))

    def test_multiple_matches_in_target(self):
        seiten = [
            {"id": 12, "name": "Seite A", "book_id": 977, "chapter_id": None},
            {"id": 13, "name": "Seite A", "book_id": 977, "chapter_id": 0},
        ]
        with self.assertRaises(LookupError) as ctx:
            pub._find_page_in_target(seiten, "Seite A", None)
        self.assertEqual(
            str(ctx.exception),
            "Multiple pages named 'Seite A' found in target (IDs 12, 13), "
            "cannot decide which to update.",
        )


class GetPagesInBookTests(EinzelseitenApiTestMixin, unittest.TestCase):
    def test_uses_server_filter(self):
        fake = self._fake(pages=[
            {"id": 11, "name": "Seite A", "book_id": 977, "chapter_id": None},
        ])
        seiten = pub.get_pages_in_book("https://bs", {}, 977)
        self.assertEqual([s["id"] for s in seiten], [11])
        abfragen = [a for a in fake.aufrufe if a["path"] == "/api/pages"]
        self.assertEqual(len(abfragen), 1)
        self.assertEqual(abfragen[0]["query"]["filter[book_id]"], ["977"])

    def test_foreign_book_pages_are_dropped(self):
        self._fake(
            pages=[
                {"id": 11, "name": "Seite A", "book_id": 977, "chapter_id": None},
                {"id": 99, "name": "Seite A", "book_id": 5, "chapter_id": None},
            ],
            filter_ignorieren=True,
        )
        seiten = pub.get_pages_in_book("https://bs", {}, 977)
        self.assertEqual([s["id"] for s in seiten], [11])


class SinglePageWriteTests(EinzelseitenApiTestMixin, unittest.TestCase):
    def test_create_in_book_sends_book_id_only(self):
        fake = self._fake()
        ergebnis = pub.create_single_page("https://bs", {}, "Seite A", "Text", book_id=977)
        schreibend = fake.schreibende()
        self.assertEqual(len(schreibend), 1)
        self.assertEqual((schreibend[0]["method"], schreibend[0]["path"]),
                         ("POST", "/api/pages"))
        self.assertEqual(schreibend[0]["payload"],
                         {"book_id": 977, "name": "Seite A", "markdown": "Text"})
        self.assertEqual(ergebnis["id"], 500)

    def test_create_in_chapter_sends_chapter_id_only(self):
        fake = self._fake()
        pub.create_single_page("https://bs", {}, "Seite A", "Text", chapter_id=949)
        schreibend = fake.schreibende()
        self.assertEqual(len(schreibend), 1)
        self.assertEqual((schreibend[0]["method"], schreibend[0]["path"]),
                         ("POST", "/api/pages"))
        self.assertEqual(schreibend[0]["payload"],
                         {"chapter_id": 949, "name": "Seite A", "markdown": "Text"})

    def test_update_sends_name_and_markdown_only(self):
        fake = self._fake()
        ergebnis = pub.update_single_page("https://bs", {}, 12, "Seite A", "Neu")
        schreibend = fake.schreibende()
        self.assertEqual(len(schreibend), 1)
        self.assertEqual((schreibend[0]["method"], schreibend[0]["path"]),
                         ("PUT", "/api/pages/12"))
        self.assertEqual(schreibend[0]["payload"], {"name": "Seite A", "markdown": "Neu"})
        self.assertEqual(ergebnis["id"], 12)

    def test_create_and_update_send_tags(self):
        fake = self._fake()
        tags = [{"name": "updated", "value": "2026-11-27"}]
        pub.create_single_page("https://bs", {}, "A", "T", book_id=977, tags=tags)
        pub.update_single_page("https://bs", {}, 12, "A", "T", tags=tags)
        self.assertEqual([a["payload"]["tags"] for a in fake.schreibende()], [tags, tags])

    def test_empty_tags_are_not_sent(self):
        fake = self._fake()
        pub.create_single_page("https://bs", {}, "A", "T", book_id=977, tags=[])
        pub.update_single_page("https://bs", {}, 12, "A", "T", tags=[])
        self.assertEqual(["tags" in a["payload"] for a in fake.schreibende()], [False, False])


class PublishSinglePageTests(EinzelseitenApiTestMixin, unittest.TestCase):
    BUCH = {"id": 977, "slug": "testbuch"}
    KAPITEL = {"id": 949, "book_id": 977, "slug": "kapitel"}
    SEITE_A = {"id": 12, "name": "Seite A", "book_id": 977, "chapter_id": None}

    def _quelle(self, inhalt: str) -> str:
        """Schreibt die Quelldatei (UTF-8) in ein Temp-Verzeichnis und gibt den Pfad zurück."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        pfad = Path(tmp.name) / "seite.md"
        pfad.write_text(inhalt, encoding="utf-8")
        return str(pfad)

    def _veroeffentliche(self, pfad: str, ziel: tuple[str, int], link_targets=None) -> dict:
        """Ruft publish_single_page auf; die Fortschrittsausgabe landet in self.ausgabe."""
        ausgabe = io.StringIO()
        with contextlib.redirect_stdout(ausgabe):
            ergebnis = pub.publish_single_page("https://bs", {}, pfad, ziel, link_targets)
        self.ausgabe = ausgabe.getvalue()
        return ergebnis

    def test_book_target_new_page(self):
        fake = self._fake(books=[self.BUCH])
        ergebnis = self._veroeffentliche(self._quelle("# Seite A\n\nText\n"), ("book", 977))
        schreibend = fake.schreibende()
        self.assertEqual(len(schreibend), 1)
        self.assertEqual((schreibend[0]["method"], schreibend[0]["path"]),
                         ("POST", "/api/pages"))
        self.assertEqual(schreibend[0]["payload"],
                         {"book_id": 977, "name": "Seite A", "markdown": "Text"})
        self.assertEqual(ergebnis, {"id": 500, "slug": "seite-a",
                                    "url": "/books/testbuch/page/seite-a"})
        self.assertEqual(self.ausgabe,
                         "  Target: book 977\n    Created: Seite A (ID 500)\n")

    def test_chapter_target_new_page(self):
        fake = self._fake(books=[self.BUCH], chapters=[self.KAPITEL])
        ergebnis = self._veroeffentliche(self._quelle("# Seite A\n\nText\n"), ("chapter", 949))
        self.assertIn(("GET", "/api/chapters/949"),
                      [(a["method"], a["path"]) for a in fake.aufrufe])
        schreibend = fake.schreibende()
        self.assertEqual(len(schreibend), 1)
        self.assertEqual((schreibend[0]["method"], schreibend[0]["path"]),
                         ("POST", "/api/pages"))
        self.assertEqual(schreibend[0]["payload"],
                         {"chapter_id": 949, "name": "Seite A", "markdown": "Text"})
        self.assertEqual(ergebnis["url"], "/books/testbuch/page/seite-a")
        self.assertEqual(
            self.ausgabe,
            "  Target: chapter 949 (book 977)\n    Created: Seite A (ID 500)\n")

    def test_existing_page_in_book_is_updated(self):
        fake = self._fake(books=[self.BUCH], pages=[self.SEITE_A])
        ergebnis = self._veroeffentliche(self._quelle("# Seite A\n\nText\n"), ("book", 977))
        schreibend = fake.schreibende()
        self.assertEqual(len(schreibend), 1)
        self.assertEqual((schreibend[0]["method"], schreibend[0]["path"]),
                         ("PUT", "/api/pages/12"))
        self.assertEqual(schreibend[0]["payload"], {"name": "Seite A", "markdown": "Text"})
        self.assertEqual(ergebnis, {"id": 12, "slug": "seite-a",
                                    "url": "/books/testbuch/page/seite-a"})
        self.assertEqual(self.ausgabe,
                         "  Target: book 977\n    Updated: Seite A (ID 12)\n")

    def test_existing_page_in_chapter_is_updated(self):
        fake = self._fake(books=[self.BUCH], chapters=[self.KAPITEL],
                          pages=[{**self.SEITE_A, "chapter_id": 949}])
        ergebnis = self._veroeffentliche(self._quelle("# Seite A\n\nText\n"), ("chapter", 949))
        schreibend = fake.schreibende()
        self.assertEqual(len(schreibend), 1)
        self.assertEqual((schreibend[0]["method"], schreibend[0]["path"]),
                         ("PUT", "/api/pages/12"))
        self.assertEqual(ergebnis["id"], 12)

    def test_same_name_in_other_chapter_is_untouched(self):
        fake = self._fake(books=[self.BUCH], chapters=[self.KAPITEL],
                          pages=[{**self.SEITE_A, "chapter_id": 950}])
        self._veroeffentliche(self._quelle("# Seite A\n\nText\n"), ("chapter", 949))
        schreibend = fake.schreibende()
        self.assertEqual(len(schreibend), 1)
        self.assertEqual((schreibend[0]["method"], schreibend[0]["path"]),
                         ("POST", "/api/pages"))
        self.assertEqual(schreibend[0]["payload"]["chapter_id"], 949)
        self.assertEqual([a for a in fake.aufrufe if a["path"] == "/api/pages/12"], [])

    def test_book_not_found_aborts_without_write(self):
        fake = self._fake()
        with self.assertRaises(LookupError) as ctx:
            self._veroeffentliche(self._quelle("# Seite A\n\nText\n"), ("book", 977))
        self.assertEqual(str(ctx.exception), "Book 977 not found.")
        self.assertEqual(fake.schreibende(), [])

    def test_chapter_not_found_aborts_without_write(self):
        fake = self._fake(books=[self.BUCH])
        with self.assertRaises(LookupError) as ctx:
            self._veroeffentliche(self._quelle("# Seite A\n\nText\n"), ("chapter", 949))
        self.assertEqual(str(ctx.exception), "Chapter 949 not found.")
        self.assertEqual(fake.schreibende(), [])

    def test_book_of_chapter_not_found_aborts(self):
        fake = self._fake(books=[self.BUCH],
                          chapters=[{**self.KAPITEL, "book_id": 978}])
        with self.assertRaises(LookupError) as ctx:
            self._veroeffentliche(self._quelle("# Seite A\n\nText\n"), ("chapter", 949))
        self.assertEqual(str(ctx.exception), "Book 978 not found.")
        self.assertEqual(fake.schreibende(), [])

    def test_link_map_rewrites_cross_book_links(self):
        fake = self._fake(books=[self.BUCH])
        self._veroeffentliche(self._quelle("# Seite A\n\n[X](andere.md)\n"), ("book", 977),
                              link_targets={"andere.md": "anderes-buch"})
        schreibend = fake.schreibende()
        self.assertEqual(len(schreibend), 1)
        self.assertEqual(schreibend[0]["payload"]["markdown"], "[X](/books/anderes-buch)")

    def test_ignore_marker_aborts_without_api_call(self):
        fake = self._fake(books=[self.BUCH])
        pfad = self._quelle("# Seite A\n\nText\n<!-- bookstack:ignore -->\n")
        with self.assertRaises(ValueError) as ctx:
            self._veroeffentliche(pfad, ("book", 977))
        self.assertEqual(
            str(ctx.exception),
            f"<!-- bookstack:ignore --> is not supported in single-page mode ({pfad}).")
        self.assertEqual(fake.aufrufe, [])

    def test_page_named_inhaltsverzeichnis_aborts_without_api_call(self):
        fake = self._fake(books=[self.BUCH])
        pfad = self._quelle("# Inhaltsverzeichnis\n\nText\n")
        with self.assertRaises(ValueError) as ctx:
            self._veroeffentliche(pfad, ("book", 977))
        self.assertEqual(
            str(ctx.exception),
            f"Page name 'Inhaltsverzeichnis' is not supported in single-page mode ({pfad}).")
        self.assertEqual(fake.aufrufe, [])

    def test_ignore_below_marker_is_still_allowed(self):
        fake = self._fake(books=[self.BUCH])
        self._veroeffentliche(
            self._quelle("# Seite A\n\nText\n<!-- bookstack:ignore-below -->\nintern\n"),
            ("book", 977))
        schreibend = fake.schreibende()
        self.assertEqual(len(schreibend), 1)
        self.assertEqual(schreibend[0]["payload"]["markdown"], "Text")

    def test_frontmatter_becomes_tags_on_new_page(self):
        fake = self._fake(books=[self.BUCH])
        self._veroeffentliche(self._quelle(KB_FRONTMATTER + "# Seite A\n\nText\n"),
                              ("book", 977))
        nutzlast = fake.schreibende()[0]["payload"]
        self.assertEqual(nutzlast["markdown"], "Text")
        self.assertEqual(nutzlast["tags"], KB_TAGS)
        self.assertIn("    Tags: 11 from frontmatter\n", self.ausgabe)

    def test_frontmatter_becomes_tags_on_update(self):
        fake = self._fake(books=[self.BUCH], pages=[self.SEITE_A])
        self._veroeffentliche(self._quelle(EXT_FRONTMATTER + "# Seite A\n\nText\n"),
                              ("book", 977))
        schreibend = fake.schreibende()
        self.assertEqual((schreibend[0]["method"], schreibend[0]["payload"]["tags"]),
                         ("PUT", EXT_TAGS))

    def test_frontmatter_without_tag_fields_sends_no_tags(self):
        fake = self._fake(books=[self.BUCH], pages=[self.SEITE_A])
        self._veroeffentliche(self._quelle("---\ntitle: T\n---\n# Seite A\n\nText\n"),
                              ("book", 977))
        self.assertEqual(fake.schreibende()[0]["payload"], {"name": "Seite A", "markdown": "Text"})
        self.assertNotIn("Tags:", self.ausgabe)

    def test_unclosed_frontmatter_raises_before_api(self):
        fake = self._fake(books=[self.BUCH])
        with self.assertRaises(ValueError):
            self._veroeffentliche(self._quelle("---\naudience: A\n# Seite A\n"), ("book", 977))
        self.assertEqual(fake.aufrufe, [])


class PublishSinglePageSecondPassTests(EinzelseitenApiTestMixin, unittest.TestCase):
    """Zweiter Durchgang von publish_single_page: Bilder, Dateien, Sprungmarken."""
    BUCH = {"id": 977, "slug": "testbuch"}
    SEITE_A = {"id": 12, "name": "Seite A", "book_id": 977, "chapter_id": None}

    def _quelle(self, inhalt: str, dateien: dict[str, bytes] | None = None) -> str:
        """Schreibt seite.md samt Nachbardateien in ein Temp-Verzeichnis, gibt den Pfad zurück."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        verzeichnis = Path(tmp.name)
        (verzeichnis / "seite.md").write_text(inhalt, encoding="utf-8")
        for name, daten in (dateien or {}).items():
            (verzeichnis / name).write_bytes(daten)
        return str(verzeichnis / "seite.md")

    def _veroeffentliche(self, pfad: str) -> dict:
        """Ruft publish_single_page für Buch 977 auf; die Fortschrittsausgabe wird verworfen."""
        with contextlib.redirect_stdout(io.StringIO()):
            return pub.publish_single_page("https://bs", {}, pfad, ("book", 977))

    def _seitenzugriffe(self, fake: FakeBookStack) -> list[dict]:
        """Alle schreibenden Aufrufe auf /api/pages…, in Reihenfolge."""
        return [a for a in fake.schreibende() if a["path"].startswith("/api/pages")]

    def _zweiter_put(self, fake: FakeBookStack, seite: int = 500) -> str:
        """Prüft POST/PUT + genau ein weiteres PUT auf die Seite und gibt dessen Markdown zurück."""
        zugriffe = self._seitenzugriffe(fake)
        self.assertEqual([(a["method"], a["path"]) for a in zugriffe][1:],
                         [("PUT", f"/api/pages/{seite}")])
        return zugriffe[-1]["payload"]["markdown"]

    def test_plain_page_needs_single_write(self):
        fake = self._fake(books=[self.BUCH])
        self._veroeffentliche(self._quelle("# Seite A\n\nNur Text.\n"))
        self.assertEqual(len(fake.schreibende()), 1)

    def test_internal_anchor_triggers_one_put(self):
        fake = self._fake(books=[self.BUCH])
        self._veroeffentliche(self._quelle("# Seite A\n\n## Überblick\n\n[hin](#überblick)\n"))
        zugriffe = self._seitenzugriffe(fake)
        self.assertEqual([(a["method"], a["path"]) for a in zugriffe],
                         [("POST", "/api/pages"), ("PUT", "/api/pages/500")])
        # Der erste Schreibzugriff trägt das Markdown unverändert, erst das PUT die Sprungmarke.
        self.assertIn("[hin](#überblick)", zugriffe[0]["payload"]["markdown"])
        self.assertIn("[hin](#bkmrk-%C3%9Cberblick)", zugriffe[1]["payload"]["markdown"])

    def test_link_to_page_name_uses_page_slug(self):
        fake = self._fake(books=[self.BUCH])
        self._veroeffentliche(self._quelle("# Seite A\n\n[oben](#seite-a)\n"))
        self.assertIn("[oben](/books/testbuch/page/seite-a)", self._zweiter_put(fake))

    def test_html_anchor_tags_are_stripped(self):
        fake = self._fake(books=[self.BUCH])
        self._veroeffentliche(self._quelle('# Seite A\n\n<a id="x"></a>\n## Teil\n'))
        self.assertNotIn("<a id=", self._zweiter_put(fake))

    def test_local_image_uploaded_to_page(self):
        fake = self._fake(books=[self.BUCH])
        self._veroeffentliche(self._quelle("# Seite A\n\n![B](bild.png)\n",
                                           {"bild.png": PNG_1PX}))
        uploads = [a for a in fake.schreibende() if a["path"] == "/api/image-gallery"]
        self.assertEqual(len(uploads), 1)
        # Das Bild gehört zur eben angelegten Seite und trägt die Bytes der Datei.
        self.assertIn(b'name="uploaded_to"\r\n\r\n500\r\n', uploads[0]["payload"])
        self.assertIn(PNG_1PX, uploads[0]["payload"])
        markdown = self._zweiter_put(fake)
        self.assertIn("![B](/uploads/images/gallery/neu.png)", markdown)
        self.assertNotIn("bild.png)", markdown)

    def test_existing_gallery_image_is_reused(self):
        fake = self._fake(
            books=[self.BUCH], pages=[self.SEITE_A],
            gallery=[{"id": 5, "name": "bild.png", "uploaded_to": 12, "url": "/uploads/alt.png",
                      "data": PNG_1PX}])
        self._veroeffentliche(self._quelle("# Seite A\n\n![B](bild.png)\n",
                                           {"bild.png": PNG_1PX}))
        self.assertEqual([a for a in fake.schreibende() if a["path"].startswith("/api/image-gallery")], [])
        self.assertIn("![B](/uploads/alt.png)", self._zweiter_put(fake, seite=12))

    def test_linked_file_becomes_attachment(self):
        fake = self._fake(books=[self.BUCH])
        self._veroeffentliche(self._quelle("# Seite A\n\n[Muster](muster.pdf)\n",
                                           {"muster.pdf": b"%PDF-1.4 Muster"}))
        uploads = [a for a in fake.schreibende() if a["path"] == "/api/attachments"]
        self.assertEqual([a["method"] for a in uploads], ["POST"])
        self.assertIn(b'name="uploaded_to"\r\n\r\n500\r\n', uploads[0]["payload"])
        self.assertIn("[Muster](/attachments/31)", self._zweiter_put(fake))

    def test_at_most_one_put_after_write(self):
        fake = self._fake(books=[self.BUCH])
        self._veroeffentliche(self._quelle(
            "# Seite A\n\n## Teil\n\n![B](bild.png)\n\n[Muster](muster.pdf)\n\n[hin](#teil)\n",
            {"bild.png": PNG_1PX, "muster.pdf": b"%PDF-1.4 Muster"}))
        self.assertEqual([(a["method"], a["path"]) for a in self._seitenzugriffe(fake)],
                         [("POST", "/api/pages"), ("PUT", "/api/pages/500")])
        # Das eine PUT enthält alle drei Umschreibungen zugleich.
        markdown = self._zweiter_put(fake)
        self.assertIn("![B](/uploads/images/gallery/neu.png)", markdown)
        self.assertIn("[Muster](/attachments/31)", markdown)
        self.assertIn("[hin](#bkmrk-teil)", markdown)

    def test_second_put_sends_no_tags(self):
        fake = self._fake(books=[self.BUCH])
        self._veroeffentliche(self._quelle(
            KB_FRONTMATTER + "# Seite A\n\n## Überblick\n\n[hin](#überblick)\n"))
        zugriffe = self._seitenzugriffe(fake)
        self.assertEqual(["tags" in a["payload"] for a in zugriffe], [True, False])


# Gültige Zugangsdaten für main(); der Host ist ein reservierter Testname (.test), nie echt.
GUELTIGE_ENV = {
    "BOOKSTACK_URL": "https://bookstack.example.test",
    "BOOKSTACK_TOKEN_ID": "test-token-id",
    "BOOKSTACK_TOKEN_SECRET": "test-token-secret",
}


class MainEinzelseitenModusTests(EinzelseitenApiTestMixin, unittest.TestCase):
    """main() im Einzelseiten-Modus (--page-target) gegen FakeBookStack.

    Jeder Test bekommt ein Temp-Verzeichnis mit einer README.md (Standard: die Seite
    "Seite A"); _starte() wechselt hinein und ruft main() wie die Action auf.
    """
    BUCH = {"id": 977, "name": "Testbuch", "slug": "testbuch"}
    QUELLE = "# Seite A\n\nText\n"
    BUCH_QUELLE = KB_FRONTMATTER + "\n# Buch\n\nIntro\n\n## Teil\n\nText\n"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.verz = Path(tmp.name)
        self._quelle(self.QUELLE)

    def _quelle(self, inhalt: str) -> None:
        """Ersetzt die README.md des Temp-Verzeichnisses (UTF-8)."""
        (self.verz / "README.md").write_text(inhalt, encoding="utf-8")

    def _starte(self, *argv: str,
                env: dict[str, str] = GUELTIGE_ENV) -> tuple[int | None, str, str]:
        """Ruft main() mit diesen Argumenten und genau diesen Umgebungsvariablen auf.

        Liefert (exit_code | None, stdout, stderr); None heißt: main() kehrte normal zurück.
        """
        # Sicherung: ohne _fake() ginge der Aufruf an das echte BookStack.
        self.assertIsInstance(pub._api_request, FakeBookStack,
                              "_starte() braucht vorher _fake()")
        alt = os.getcwd()
        os.chdir(self.verz)
        # Läuft vor tmp.cleanup (umgekehrte Reihenfolge), das Verzeichnis ist dann frei.
        self.addCleanup(os.chdir, alt)
        out, err = io.StringIO(), io.StringIO()
        code = None
        with mock.patch.object(sys, "argv", ["publish_to_bookstack.py", *argv]), \
                mock.patch.dict(os.environ, env, clear=True), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                pub.main()
            except SystemExit as ende:
                code = ende.code
        return code, out.getvalue(), err.getvalue()

    def test_incompatible_options_fail(self):
        fake = self._fake(books=[self.BUCH])
        # Ohne --upload: die Verträglichkeitsprüfung kommt vor der Upload-Prüfung.
        for option, wert in (("--book-name", "X"), ("--product-tag", "X"),
                             ("--instance-id", "X"), ("--collection", "d"),
                             ("--collection-name", "X"), ("--collection-target-page", "X")):
            with self.subTest(option=option):
                code, out, err = self._starte("--page-target", "book:977", option, wert)
                self.assertEqual(code, 1)
                self.assertIn(f"Error: --page-target cannot be combined with {option}.", err)
                self.assertEqual(fake.aufrufe, [])
        # Mehrere Optionen: Liste in fester Reihenfolge, nicht in der Reihenfolge der Argumente.
        with self.subTest(option="mehrere"):
            code, out, err = self._starte("--page-target", "book:977",
                                          "--collection", "d", "--book-name", "X")
            self.assertEqual(code, 1)
            self.assertIn(
                "Error: --page-target cannot be combined with --book-name, --collection.", err)
            self.assertEqual(fake.aufrufe, [])

    def test_invalid_page_target_fails(self):
        fake = self._fake(books=[self.BUCH])
        # Ohne --upload: die Zielprüfung kommt vor der Upload-Prüfung.
        code, out, err = self._starte("--page-target", "kapitel:949")
        self.assertEqual(code, 1)
        self.assertIn(
            "Error: Invalid --page-target 'kapitel:949': expected book:<id> or chapter:<id>",
            err)
        self.assertEqual(fake.aufrufe, [])

    def test_without_upload_fails(self):
        fake = self._fake(books=[self.BUCH])
        code, out, err = self._starte("--page-target", "book:977")
        self.assertEqual(code, 1)
        self.assertIn("Error: --page-target requires --upload.", err)
        self.assertEqual(fake.aufrufe, [])
        # Außer der Quelldatei darf nichts entstanden sein (kein ZIP).
        self.assertEqual([p.name for p in self.verz.iterdir()], ["README.md"])

    def test_ignore_marker_exits_with_1(self):
        fake = self._fake(books=[self.BUCH])
        self._quelle("# Seite A\n\nText\n<!-- bookstack:ignore -->\n")
        code, out, err = self._starte("--upload", "--page-target", "book:977")
        self.assertEqual(code, 1)
        self.assertIn(
            "Error: <!-- bookstack:ignore --> is not supported in single-page mode", err)
        self.assertEqual(fake.aufrufe, [])

    def test_missing_environment_fails(self):
        fake = self._fake(books=[self.BUCH])
        code, out, err = self._starte("--upload", "--page-target", "book:977", env={})
        self.assertEqual(code, 1)
        self.assertIn(
            "Error: Set BOOKSTACK_URL, BOOKSTACK_TOKEN_ID, and "
            "BOOKSTACK_TOKEN_SECRET environment variables.", err)
        self.assertEqual(fake.aufrufe, [])

    def test_publishes_page_and_creates_no_zip(self):
        fake = self._fake(books=[self.BUCH])
        code, out, err = self._starte("--upload", "--page-target", "book:977")
        self.assertIsNone(code)
        self.assertEqual(err, "")
        self.assertEqual(
            out,
            "  Target: book 977\n"
            "    Created: Seite A (ID 500)\n"
            "  Page ID: 500\n"
            "  Page URL: https://bookstack.example.test/books/testbuch/page/seite-a\n"
            "Done.\n")
        self.assertEqual([(a["method"], a["path"]) for a in fake.schreibende()],
                         [("POST", "/api/pages")])
        self.assertEqual(list(self.verz.glob("*.zip")), [])

    def test_link_map_is_allowed(self):
        fake = self._fake(books=[self.BUCH])
        self._quelle("# Seite A\n\n[X](andere.md)\n")
        code, out, err = self._starte("--upload", "--page-target", "book:977",
                                      "--link-map", "andere.md = Anderes Buch")
        self.assertIsNone(code)
        schreibend = fake.schreibende()
        self.assertEqual(len(schreibend), 1)
        self.assertIn("/books/anderes-buch", schreibend[0]["payload"]["markdown"])

    def test_link_map_uses_api_slugs_and_target_anchors(self):
        # Wie im Buchmodus: echte Slugs per API, Anker zeigen auf Seite und Sprungmarke.
        fake = self._fake(
            books=[self.BUCH, {"id": 5, "name": "Anderes Buch", "slug": "anderes-buch-x7a"}],
            pages=[{"id": 60, "book_id": 5, "name": "Betrieb", "slug": "betrieb-q2c"}])
        (self.verz / "andere.md").write_text(
            "# Anderes Buch\n\n## Betrieb\n\n### Suchindex\n\nText.\n", encoding="utf-8")
        self._quelle("# Seite A\n\n[X](andere.md#suchindex) [Y](andere.md#gibt-es-nicht)\n")
        code, out, err = self._starte("--upload", "--page-target", "book:977",
                                      "--link-map", "andere.md = Anderes Buch")
        self.assertIsNone(code)
        self.assertEqual(
            fake.schreibende()[0]["payload"]["markdown"],
            "[X](/books/anderes-buch-x7a/page/betrieb-q2c#bkmrk-suchindex) "
            "[Y](/books/anderes-buch-x7a)")
        self.assertIn("Anker im Zielbuch nicht gefunden, Link zeigt auf den Buchanfang: "
                      "andere.md#gibt-es-nicht", out)

    def test_unclosed_frontmatter_exits_with_1(self):
        fake = self._fake(books=[self.BUCH])
        self._quelle("---\naudience: A\n# Seite A\n\nText\n")
        code, out, err = self._starte("--upload", "--page-target", "book:977")
        self.assertEqual(code, 1)
        self.assertIn("Error: YAML frontmatter in README.md is not closed", err)
        self.assertEqual(fake.aufrufe, [])

    def test_unclosed_frontmatter_in_linked_file_exits_with_1(self):
        fake = self._fake(books=[self.BUCH])
        (self.verz / "andere.md").write_text("---\ntitle: x\n# Anderes Buch\n",
                                             encoding="utf-8")
        self._quelle("# Seite A\n\n[X](andere.md#a)\n")
        code, out, err = self._starte("--upload", "--page-target", "book:977",
                                      "--link-map", "andere.md = Anderes Buch")
        self.assertEqual(code, 1)
        # _resolve_link_map_targets uebergibt Path.cwd() / "andere.md", also einen absoluten Pfad.
        self.assertIn("Error: YAML frontmatter in ", err)
        self.assertIn("andere.md is not closed", err)
        self.assertEqual(fake.schreibende(), [])

    def test_not_found_exits_with_1(self):
        fake = self._fake(books=[self.BUCH])
        code, out, err = self._starte("--upload", "--page-target", "book:1")
        self.assertEqual(code, 1)
        self.assertIn("Error: Book 1 not found.", err)
        self.assertEqual(fake.schreibende(), [])

    def test_http_error_on_write_exits_with_1(self):
        fake = self._fake(books=[self.BUCH], fehler={("POST", "/api/pages"): 422})
        code, out, err = self._starte("--upload", "--page-target", "book:977")
        self.assertEqual(code, 1)
        self.assertIn("Error: 422", err)
        # Nach dem fehlgeschlagenen POST folgt kein weiterer Schreibzugriff.
        self.assertEqual([(a["method"], a["path"]) for a in fake.schreibende()],
                         [("POST", "/api/pages")])

    def test_book_mode_does_not_reach_new_code(self):
        fake = self._fake()
        self._quelle("# Testbuch\n\nEinleitung.\n\n## Abschnitt\n\nInhalt.\n")
        with contextlib.ExitStack() as stack:
            for name in ("parse_page_target", "read_single_page", "publish_single_page",
                         "_main_einzelseite", "_build_single_page_heading_map"):
                stack.enter_context(mock.patch.object(
                    pub, name,
                    side_effect=AssertionError(f"{name} darf im Buchmodus nicht laufen")))
            code, out, err = self._starte("--output", str(self.verz / "x.zip"))
        self.assertIsNone(code)
        self.assertTrue((self.verz / "x.zip").is_file())
        self.assertEqual(fake.aufrufe, [])

    def test_book_mode_zip_has_tags_and_no_frontmatter(self):
        fake = self._fake()
        self._quelle(self.BUCH_QUELLE)
        code, out, err = self._starte("--output", str(self.verz / "x.zip"))
        self.assertIsNone(code)
        with zipfile.ZipFile(self.verz / "x.zip") as zf:
            buch = pub.json.loads(zf.read("data.json"))["book"]
        self.assertEqual(buch["description_html"], "<p>Intro</p>")
        self.assertEqual(buch["tags"][3:], KB_TAGS)
        self.assertNotIn("applies-to", pub.json.dumps(buch["pages"], ensure_ascii=False))
        self.assertIn("Frontmatter tags: 11", out)
        self.assertEqual(fake.aufrufe, [])

    def test_book_mode_upload_sends_frontmatter_tags(self):
        self._fake()
        self._quelle(self.BUCH_QUELLE)
        with mock.patch.object(pub, "publish_to_bookstack", return_value=1) as veroeffentlichen:
            code, out, err = self._starte("--upload", "--output", str(self.verz / "x.zip"))
        self.assertIsNone(code)
        args = veroeffentlichen.call_args.args
        self.assertEqual(args[3], "<p>Intro</p>")   # description_html
        self.assertEqual(args[4][3:], KB_TAGS)      # tags

    def test_book_mode_unclosed_frontmatter_exits_with_1(self):
        fake = self._fake()
        self._quelle("---\naudience: A\n# Buch\n\n## Teil\nText\n")
        code, out, err = self._starte("--output", str(self.verz / "x.zip"))
        self.assertEqual(code, 1)
        self.assertIn("Error: YAML frontmatter in README.md is not closed", err)
        self.assertFalse((self.verz / "x.zip").exists())
        self.assertEqual(fake.aufrufe, [])

    def test_book_mode_unclosed_frontmatter_in_linked_file_exits_with_1(self):
        fake = self._fake()
        (self.verz / "andere.md").write_text("---\ntitle: x\n# Anderes Buch\n",
                                             encoding="utf-8")
        self._quelle("# Buch\n\n## Teil\n\n[X](andere.md#a)\n")
        code, out, err = self._starte("--output", str(self.verz / "x.zip"),
                                      "--link-map", "andere.md = Anderes Buch")
        self.assertEqual(code, 1)
        self.assertIn("Error: YAML frontmatter in ", err)
        self.assertIn("andere.md is not closed", err)
        self.assertFalse((self.verz / "x.zip").exists())
        self.assertEqual(fake.aufrufe, [])


class BookstackSlugTests(unittest.TestCase):
    """Fallback-Slugs muessen BookStacks ``Str::slug`` treffen, sonst zeigt der
    Link vor dem ersten API-Lauf auf eine nicht existierende Seite."""

    def test_umlauts_and_punctuation(self):
        self.assertEqual(pub._bookstack_slug("KI-Zugänge, Modellprofile und Suchprofile"),
                         "ki-zugange-modellprofile-und-suchprofile")

    def test_punctuation_is_dropped_not_hyphenated(self):
        self.assertEqual(pub._bookstack_slug("AIDA-Indexierung (ab WinLine 12.36)"),
                         "aida-indexierung-ab-winline-1236")

    def test_sharp_s_dashes_and_accents(self):
        self.assertEqual(pub._bookstack_slug("Straße – Café"), "strasse-cafe")

    def test_book_slug_unchanged_for_existing_books(self):
        self.assertEqual(pub._book_name_to_slug("MESO WebArchiv BelegPro-Rucksack"),
                         "meso-webarchiv-belegpro-rucksack")


ZIELBUCH = """# Zielbuch

Beschreibung.

## Inhaltsverzeichnis

- [Suchindex](#suchindex)

## Betrieb

Text.

### Suchindex

Text.

## Pipeline-Konfiguration

Text.

<!-- bookstack:ignore-below -->

## Intern

### Nur im Repo
"""


class CrossBookLinkTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "docs").mkdir()
        (self.root / "docs" / "ziel.md").write_text(ZIELBUCH, encoding="utf-8")
        self.targets = pub._resolve_link_map_targets(
            {"docs/ziel.md": "MESO Zielbuch"}, None, None, self.root)

    def _rewrite(self, md: str, unresolved: list | None = None) -> str:
        return pub._rewrite_cross_book_links(md, self.targets, unresolved)

    def test_sub_heading_resolves_to_page_and_bookstack_anchor(self):
        self.assertEqual(self._rewrite("[x](ziel.md#suchindex)"),
                         "[x](/books/meso-zielbuch/page/betrieb#bkmrk-suchindex)")

    def test_h2_title_resolves_to_page_without_fragment(self):
        self.assertEqual(self._rewrite("[x](ziel.md#pipeline-konfiguration)"),
                         "[x](/books/meso-zielbuch/page/pipeline-konfiguration)")

    def test_link_without_anchor_points_to_book(self):
        self.assertEqual(self._rewrite("[x](../docs/ziel.md)"), "[x](/books/meso-zielbuch)")

    def test_unknown_anchor_falls_back_to_book_and_is_reported(self):
        offen: list[str] = []
        self.assertEqual(self._rewrite("[x](ziel.md#gibt-es-nicht)", offen),
                         "[x](/books/meso-zielbuch)")
        self.assertEqual(offen, ["ziel.md#gibt-es-nicht"])

    def test_ignored_parts_of_target_are_not_link_targets(self):
        # Inhaltsverzeichnis und alles unter ignore-below werden keine Seiten.
        offen: list[str] = []
        self._rewrite("[a](ziel.md#inhaltsverzeichnis) [b](ziel.md#nur-im-repo)", offen)
        self.assertEqual(offen, ["ziel.md#inhaltsverzeichnis", "ziel.md#nur-im-repo"])

    def test_unmapped_file_is_left_alone(self):
        self.assertEqual(self._rewrite("[x](fremd.md#a)"), "[x](fremd.md#a)")

    def test_missing_target_file_still_links_the_book(self):
        targets = pub._resolve_link_map_targets(
            {"docs/fehlt.md": "MESO Fehlt"}, None, None, self.root)
        self.assertEqual(pub._rewrite_cross_book_links("[x](fehlt.md#a)", targets),
                         "[x](/books/meso-fehlt)")

    def test_plain_slug_values_keep_working(self):
        self.assertEqual(pub._rewrite_cross_book_links("[x](a.md#b)", {"a.md": "buch-a"}),
                         "[x](/books/buch-a)")

    def test_api_slugs_win_and_are_fetched_once(self):
        aufrufe: list[str] = []

        def _fake_get_all(url, headers):
            aufrufe.append(url)
            if url.endswith("/api/books"):
                return [{"id": 5, "name": "MESO Zielbuch", "slug": "meso-zielbuch-x7a"}]
            return [{"book_id": 5, "name": "Betrieb", "slug": "betrieb-q2c"},
                    {"book_id": 9, "name": "Betrieb", "slug": "fremdes-buch"}]

        with mock.patch.object(pub, "_api_get_all", _fake_get_all):
            targets = pub._resolve_link_map_targets(
                {"docs/ziel.md": "MESO Zielbuch", "docs/andere.md": "MESO Andere"},
                "https://bs", {"Authorization": "x"}, self.root)

        self.assertEqual(len(aufrufe), 2, "Buecher und Seiten je genau einmal abrufen")
        self.assertEqual(pub._rewrite_cross_book_links("[x](ziel.md#suchindex)", targets),
                         "[x](/books/meso-zielbuch-x7a/page/betrieb-q2c#bkmrk-suchindex)")
        # Ein noch nicht existierendes Buch faellt auf den abgeleiteten Slug zurueck.
        self.assertEqual(targets["docs/andere.md"]["book_slug"], "meso-andere")

    def test_api_failure_falls_back_to_derived_slugs(self):
        def _kaputt(url, headers):
            raise OSError("429")

        with mock.patch.object(pub, "_api_get_all", _kaputt):
            targets = pub._resolve_link_map_targets(
                {"docs/ziel.md": "MESO Zielbuch"}, "https://bs", {"Authorization": "x"}, self.root)
        self.assertEqual(pub._rewrite_cross_book_links("[x](ziel.md#suchindex)", targets),
                         "[x](/books/meso-zielbuch/page/betrieb#bkmrk-suchindex)")


class SplitFrontmatterTests(unittest.TestCase):
    def test_without_frontmatter_text_is_unchanged(self):
        text = "# Titel\n\nText\n---\nmehr\n"
        self.assertEqual(pub._split_frontmatter(text, "x.md"), (None, text))

    def test_frontmatter_is_removed(self):
        self.assertEqual(pub._split_frontmatter("---\na: 1\nb: 2\n---\n# T\n", "x.md"),
                         (["a: 1", "b: 2"], "# T\n"))

    def test_dots_close_frontmatter(self):
        self.assertEqual(pub._split_frontmatter("---\na: 1\n...\nRest", "x.md"),
                         (["a: 1"], "Rest"))

    def test_trailing_whitespace_on_delimiters(self):
        self.assertEqual(pub._split_frontmatter("---  \na: 1\n---\t\nRest", "x.md"),
                         (["a: 1"], "Rest"))

    def test_empty_block_is_removed(self):
        self.assertEqual(pub._split_frontmatter("---\n---\n# T", "x.md"), ([], "# T"))

    def test_later_horizontal_rule_is_kept(self):
        _, rest = pub._split_frontmatter("---\na: 1\n---\nText\n\n---\n\nmehr", "x.md")
        self.assertEqual(rest, "Text\n\n---\n\nmehr")

    def test_bom_before_frontmatter_is_removed(self):
        self.assertEqual(pub._split_frontmatter("﻿---\na: 1\n---\nRest", "x.md"),
                         (["a: 1"], "Rest"))

    def test_bom_without_frontmatter_is_kept(self):
        self.assertEqual(pub._split_frontmatter("﻿# T", "x.md"), (None, "﻿# T"))

    def test_frontmatter_must_start_on_first_line(self):
        text = "\n---\na: 1\n---\n"
        self.assertEqual(pub._split_frontmatter(text, "x.md"), (None, text))

    def test_unclosed_frontmatter_raises(self):
        with self.assertRaisesRegex(ValueError, r"YAML frontmatter in x\.md is not closed"):
            pub._split_frontmatter("---\na: 1\n# T\n", "x.md")


class SplitReadmeFrontmatterTests(unittest.TestCase):
    def _datei(self, inhalt: str) -> str:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        pfad = Path(tmp.name) / "README.md"
        pfad.write_text(inhalt, encoding="utf-8")
        return str(pfad)

    def test_frontmatter_not_in_book_description(self):
        name, beschreibung, abschnitte = pub.split_readme_into_sections(
            self._datei(KB_FRONTMATTER + "\n# Buch\n\nIntro\n\n## Teil\nText\n"))
        self.assertEqual((name, beschreibung), ("Buch", "Intro"))
        self.assertEqual(abschnitte, [{"title": "Teil", "content": "Text"}])

    def test_heading_map_ignores_frontmatter(self):
        rumpf = "# Buch\n\n## Betrieb\n\n### Suchindex\n\nText\n"
        # Ein YAML-Kommentar der Form '## ...' waere ohne Entfernen ein eigener Abschnitt.
        frontmatter = KB_FRONTMATTER.replace("updated:", "## Entwurf\nupdated:")
        karte = pub._load_heading_map_of_file(Path(self._datei(frontmatter + rumpf)))
        self.assertEqual(karte, pub._load_heading_map_of_file(Path(self._datei(rumpf))))
        self.assertNotIn("entwurf", karte)


def _parse(zeilen: list[str]) -> tuple[dict, str]:
    """Parst Frontmatter-Zeilen; liefert (felder, stdout)."""
    ausgabe = io.StringIO()
    with contextlib.redirect_stdout(ausgabe):
        felder = pub._parse_frontmatter(zeilen, "x.md")
    return felder, ausgabe.getvalue()


class ParseFrontmatterTests(unittest.TestCase):
    def test_kb_example(self):
        zeilen, _ = pub._split_frontmatter(KB_FRONTMATTER, "kb.md")
        felder, ausgabe = _parse(zeilen)
        self.assertEqual(ausgabe, "")
        self.assertEqual(felder["title"],
                         "Grafiken: Prozessablauf von der WinLine bis ins aurumX-Frontend")
        self.assertEqual(felder["audience"], "Support, Implementierung, Administration")
        self.assertEqual(felder["applies-to"], ["aurumX ERP-Connector", "aurumX Backend",
                                                "aurumX Frontend", "mesonic WinLine"])
        self.assertEqual(felder["updated"], "2026-11-27")

    def test_quotes_are_removed(self):
        felder, _ = _parse(['a: "x \\"y\\" \\\\ z"', "b: 'it''s'", 'c: "Ä: ö"'])
        self.assertEqual(felder, {"a": 'x "y" \\ z', "b": "it's", "c": "Ä: ö"})

    def test_unquoted_value_with_colon(self):
        self.assertEqual(_parse(["audience: Support: Level 2"])[0],
                         {"audience": "Support: Level 2"})

    def test_list_without_indent_and_quoted_items(self):
        felder, _ = _parse(["applies-to:", '- "A, B"', "- 'C'", "-   D  "])
        self.assertEqual(felder, {"applies-to": ["A, B", "C", "D"]})

    def test_list_key_without_items(self):
        felder, ausgabe = _parse(["applies-to:", "updated: x"])
        self.assertEqual((felder, ausgabe), ({"applies-to": [], "updated": "x"}, ""))

    def test_empty_lines_and_comments_are_skipped(self):
        felder, _ = _parse(["", "# Kommentar", "  # eingerueckt", "updated: x"])
        self.assertEqual(felder, {"updated": "x"})

    def test_inline_comment_is_kept(self):
        self.assertEqual(_parse(["audience: A # B"])[0], {"audience": "A # B"})

    def test_unsupported_tag_field_warns_and_is_dropped(self):
        for zeilen in (["audience: [A, B]"], ["audience: |", "  Text"],
                       ["applies-to:", "  sub: x"], ["audience: A", "- B"]):
            with self.subTest(zeilen=zeilen):
                felder, ausgabe = _parse(zeilen + ["updated: x"])
                self.assertEqual(felder, {"updated": "x"})
                self.assertIn("WARNUNG", ausgabe)
                self.assertIn("x.md", ausgabe)
                self.assertIn(zeilen[0].split(":")[0], ausgabe)

    def test_unsupported_other_field_is_silent(self):
        felder, ausgabe = _parse(["title: |", "  lang", "foo: [1]", "- lose", "updated: x"])
        self.assertEqual((felder.get("updated"), "title" in felder, ausgabe), ("x", False, ""))

    def test_duplicate_tag_field_last_wins_with_warning(self):
        felder, ausgabe = _parse(["updated: 1", "updated: 2"])
        self.assertEqual(felder, {"updated": "2"})
        self.assertIn("WARNUNG", ausgabe)


class FrontmatterTagsTests(unittest.TestCase):
    def _tags(self, frontmatter: str) -> list[dict]:
        zeilen, _ = pub._split_frontmatter(frontmatter, "x.md")
        return pub._frontmatter_tags(pub._parse_frontmatter(zeilen, "x.md"))

    def test_examples(self):
        self.assertEqual(self._tags(KB_FRONTMATTER), KB_TAGS)
        self.assertEqual(self._tags(EXT_FRONTMATTER), EXT_TAGS)

    def test_split_respects_parentheses(self):
        self.assertEqual(pub._split_tag_values("A (x, y), B"), ["A (x, y)", "B"])
        self.assertEqual(pub._split_tag_values("A (x (y, z)), B"), ["A (x (y, z))", "B"])
        self.assertEqual(pub._split_tag_values("A), B"), ["A)", "B"])

    def test_trim_empty_and_duplicates(self):
        self.assertEqual(pub._frontmatter_tags({"audience": " A, , A ,B "}),
                         [{"name": "audience", "value": "A"},
                          {"name": "audience", "value": "B"}])

    def test_list_items_are_not_split(self):
        self.assertEqual(pub._frontmatter_tags({"article-type": ["A, B"]}),
                         [{"name": "article-type", "value": "A, B"}])

    def test_updated_is_not_split(self):
        self.assertEqual(pub._frontmatter_tags({"updated": "2026-11-27, 2026-11-28"}),
                         [{"name": "updated", "value": "2026-11-27, 2026-11-28"}])

    def test_fixed_order_and_other_fields_ignored(self):
        felder = {"updated": "u", "title": "T", "description": "D", "foo": "f",
                  "applies-to": ["p"], "audience": "a"}
        self.assertEqual([t["name"] for t in pub._frontmatter_tags(felder)],
                         ["audience", "applies-to", "updated"])

    def test_long_value_is_not_truncated(self):
        self.assertEqual(pub._frontmatter_tags({"updated": "x" * 250})[0]["value"], "x" * 250)

    def test_read_frontmatter_tags(self):
        with tempfile.TemporaryDirectory() as tmp:
            pfad = Path(tmp) / "a.md"
            pfad.write_text(KB_FRONTMATTER + "# A\n", encoding="utf-8")
            self.assertEqual(pub.read_frontmatter_tags(str(pfad)), KB_TAGS)
            pfad.write_text("# A\n", encoding="utf-8")
            self.assertEqual(pub.read_frontmatter_tags(str(pfad)), [])
            pfad.write_text("---\ntitle: T\n---\n# A\n", encoding="utf-8")
            self.assertEqual(pub.read_frontmatter_tags(str(pfad)), [])
            pfad.write_text("---\naudience: A\n# A\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                pub.read_frontmatter_tags(str(pfad))


class BookTagsTests(unittest.TestCase):
    def test_book_tags_without_extras_unchanged(self):
        self.assertEqual([t["name"] for t in pub._book_tags("A, B")],
                         ["product", "product", "source", "generated"])

    def test_book_tags_append_frontmatter_tags(self):
        tags = pub._book_tags("A", EXT_TAGS)
        self.assertEqual([t["name"] for t in tags[:3]], ["product", "source", "generated"])
        self.assertEqual(tags[3:], EXT_TAGS)

    def test_build_data_json_appends_frontmatter_tags(self):
        data = build_data_json("Buch", "", [{"title": "S", "content": "x"}], "p", "i",
                               frontmatter_tags=KB_TAGS)
        self.assertEqual(data["book"]["tags"][3:], KB_TAGS)


class RateLimitTest(unittest.TestCase):
    """BookStack drosselt je API-Token; ein 429 darf den Lauf nicht abbrechen."""

    def setUp(self):
        self.sleeps = []
        patcher = mock.patch("time.sleep", self.sleeps.append)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.calls = 0

    def _urlopen(self, *statuses, retry_after=None):
        """Liefert nacheinander die Status aus `statuses`, danach immer 200."""
        kopf = {"Retry-After": retry_after} if retry_after else {}
        offen = list(statuses)

        def fake(req, timeout=None):
            self.calls += 1
            if offen:
                raise HTTPError(req.full_url, offen.pop(0), "x", kopf, io.BytesIO(b"{}"))
            antwort = mock.MagicMock()
            antwort.__enter__.return_value = antwort
            antwort.read.return_value = b'{"ok": true}'
            antwort.headers = {"Content-Type": "application/json"}
            return antwort

        return mock.patch.object(pub, "urlopen", fake)

    def _request(self, method="GET"):
        with contextlib.redirect_stdout(io.StringIO()):
            return pub._api_request(method, "https://wiki.example/api/books", {})

    def test_429_wird_nach_retry_after_wiederholt(self):
        with self._urlopen(429, 429, retry_after="17"):
            self.assertEqual(self._request("POST"), {"ok": True})
        self.assertEqual(self.calls, 3)
        self.assertEqual(self.sleeps, [18, 18])

    def test_429_ohne_retry_after_wartet_zunehmend(self):
        with self._urlopen(429, 429, 429):
            self.assertEqual(self._request(), {"ok": True})
        self.assertEqual(self.sleeps, [5, 10, 20])

    def test_dauerhafter_429_wird_nach_allen_versuchen_durchgereicht(self):
        with self._urlopen(*[429] * 50):
            with self.assertRaises(HTTPError) as ctx:
                self._request()
        self.assertEqual(ctx.exception.code, 429)
        self.assertEqual(self.calls, pub.RATE_LIMIT_ATTEMPTS)
        self.assertTrue(all(w <= 120 for w in self.sleeps))

    def test_voruebergehende_serverfehler_werden_bei_get_und_put_wiederholt(self):
        for method in ("GET", "PUT"):
            for status in (500, 502, 503, 504):
                with self.subTest(method=method, status=status):
                    self.calls, self.sleeps[:] = 0, []
                    with self._urlopen(status, status):
                        self.assertEqual(self._request(method), {"ok": True})
                    self.assertEqual(self.calls, 3)
                    self.assertEqual(self.sleeps, [5, 10])

    def test_serverfehler_bei_post_und_delete_werden_nicht_wiederholt(self):
        # Der Server kann die Anfrage schon ausgefuehrt haben: ein zweiter POST legte die Seite doppelt an.
        for method in ("POST", "DELETE"):
            with self.subTest(method=method):
                self.calls = 0
                with self._urlopen(503):
                    with self.assertRaises(HTTPError):
                        self._request(method)
                self.assertEqual(self.calls, 1)
        self.assertEqual(self.sleeps, [])

    def test_dauerhafter_serverfehler_wird_nach_wenigen_versuchen_durchgereicht(self):
        with self._urlopen(*[503] * 50):
            with self.assertRaises(HTTPError) as ctx:
                self._request("PUT")
        self.assertEqual(ctx.exception.code, 503)
        self.assertEqual(self.calls, pub.SERVER_ERROR_ATTEMPTS)

    def test_drossel_und_serverfehler_zaehlen_getrennt(self):
        with self._urlopen(429, 429, 429, 503, 503, 503):
            self.assertEqual(self._request(), {"ok": True})
        self.assertEqual(self.sleeps, [5, 10, 20, 5, 10, 20])

    def test_503_nennt_die_wartezeit_selbst(self):
        with self._urlopen(503, retry_after="17"):
            self.assertEqual(self._request(), {"ok": True})
        self.assertEqual(self.sleeps, [18])

    def test_andere_fehler_werden_nicht_wiederholt(self):
        for status in (400, 401, 403, 404, 422, 501):
            with self.subTest(status=status):
                self.calls = 0
                with self._urlopen(status):
                    with self.assertRaises(HTTPError):
                        self._request()
                self.assertEqual(self.calls, 1)
        self.assertEqual(self.sleeps, [])


class AntwortOhneJsonTest(unittest.TestCase):
    """Eine HTML-Seite statt der Liste (Wartung, vorgeschalteter Schutz) braucht eine klare Meldung."""

    def test_liste_ohne_json_nennt_adresse_und_anfang_der_antwort(self):
        with mock.patch.object(pub, "_api_request", lambda *a, **k: b"<!DOCTYPE html>\n<title>Wartung</title>" + b"x" * 500):
            with self.assertRaises(pub.UnerwarteteAntwort) as ctx:
                pub._api_get_all("https://wiki.example/api/books", {"Authorization": "Token GEHEIM"})
        meldung = str(ctx.exception)
        self.assertIn("https://wiki.example/api/books", meldung)
        self.assertIn("<!DOCTYPE html>", meldung)
        self.assertNotIn("GEHEIM", meldung)
        self.assertLess(len(meldung), 300)

    def test_json_ohne_objekt_wird_ebenso_abgelehnt(self):
        with mock.patch.object(pub, "_api_request", lambda *a, **k: ["x"]):
            with self.assertRaises(pub.UnerwarteteAntwort):
                pub._api_get_all("https://wiki.example/api/books", {})


if __name__ == "__main__":
    unittest.main()
