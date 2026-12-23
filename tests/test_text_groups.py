"""Synthetic PDFs only: selection, actual edits, then reopen text and pixels."""
import tempfile
import unittest
from pathlib import Path

import fitz
from fastapi import HTTPException

from backend import main


def fixture(path, link=False):
    with fitz.open() as doc:
        page = doc.new_page(width=420, height=235)
        page.insert_text((40, 35), "Relazione di prova", fontname="hebo", fontsize=18)
        for y, line in [(75, "La nostra sede si trova a Torino"),
                        (91, "e apre ogni mattina alle nove.")]:
            x = 40
            for word in line.split():
                page.insert_text((x, y), word, fontsize=12)
                x += fitz.get_text_length(word, fontsize=12) + 10
        if link:
            page.insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(40, 63, 58, 76),
                              "uri": "https://example.org/"})
        page.insert_text((40, 125), "Colonna", fontsize=12)
        page.insert_text((210, 125), "Importo", fontsize=12)
        page.insert_text((40, 145), "Cella", fontsize=12)
        page.draw_line((72, 131), (72, 150))
        page.insert_text((77, 145), "Vicino", fontsize=12)
        page.insert_text((40, 175), "Testo", fontsize=12)
        page.insert_text((80, 175), "grassetto", fontsize=12, fontname="hebo")
        page.insert_text((40, 210), "FINE DOCUMENTO", fontsize=10)
        doc.save(path)


class GroupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name) / "frase.pdf"
        self.output = Path(temp.name) / "nuovo.pdf"
        fixture(self.source)

    def inspect(self):
        return main.inspect_text(main.InspectRequest(file_path=str(self.source)))

    def request(self, text, scope="line"):
        data = self.inspect()
        group = data["text_groups"][0]
        first = data["spans"][group[0]["indices"][0]]
        old = "\n".join(r["text"] for r in group) if scope == "paragraph" else group[0]["text"]
        return main.EditTextRequest(**first, file_path=str(self.source), output_path=str(self.output),
                                    original_text=old, new_text=text, scope=scope)

    def test_group_only_same_style_without_table_cells_or_columns(self):
        groups = self.inspect()["text_groups"]
        self.assertEqual(len(groups), 1)
        self.assertEqual([row["text"] for row in groups[0]],
                         ["La nostra sede si trova a Torino", "e apre ogni mattina alle nove."])
        self.assertEqual(len(groups[0][0]["indices"]), 7)

    def test_tight_unruled_columns_and_field_labels_are_not_sentences(self):
        with fitz.open() as doc:
            page = doc.new_page()
            for y, label in [(40, "Nome:"), (95, "Colonna")]:
                page.insert_text((20, y), label, fontsize=12)
                x = 20 + fitz.get_text_length(label, fontsize=12) + 10
                page.insert_text((x, y), "Valore", fontsize=12)
            spans = main.native_text_spans(page)
            self.assertEqual(len(spans), 4)
            self.assertFalse(main.text_groups.groups(page, spans))

    def test_translucent_text_is_not_eligible_for_rewriting(self):
        with fitz.open() as doc:
            page = doc.new_page()
            page.insert_text((20, 40), "Trasparente", fill_opacity=.5)
            raw = page.get_text("dict")["blocks"][0]["lines"][0]["spans"][0]
            self.assertIn("bidi", raw)
            self.assertLess(raw["alpha"], 255)
            self.assertFalse(main.native_text_spans(page)[0]["horizontal"])

    def test_horizontal_rule_blocks_paragraph_but_keeps_both_lines(self):
        with fitz.open(self.source) as doc:
            doc[0].draw_line((20, 79), (380, 79))
            self.source = self.source.with_name("cells.pdf")
            doc.save(self.source)
        self.assertEqual([len(group) for group in self.inspect()["text_groups"]], [1, 1])

    def test_line_roundtrip_preserves_every_pixel_outside_the_row(self):
        original = self.source.read_bytes()
        text = "La società oggi ha sede a Milano"
        result = main.edit_text(self.request(text))
        self.assertEqual(result["font_used"], "Helvetica")
        self.assertEqual(self.source.read_bytes(), original)
        with fitz.open(self.source) as before, fitz.open(self.output) as after:
            self.assertNotIn("Torino", after[0].get_text())
            self.assertIn(text, after[0].get_text())
            for clip in [(0, 0, 420, 62), (0, 79, 420, 235), (300, 62, 420, 79)]:
                self.assertEqual(before[0].get_pixmap(clip=clip).samples, after[0].get_pixmap(clip=clip).samples)

    def test_paragraph_rewraps_in_place(self):
        text = "La nuova sede apre a Milano tutti i giorni dalle otto alle diciotto."
        main.edit_text(self.request(text, "paragraph"))
        with fitz.open(self.output) as doc:
            rows = [s for s in main.native_text_spans(doc[0]) if 70 <= s["origin"][1] <= 95]
            self.assertEqual([r["origin"][1] for r in rows], [75, 91])
            self.assertEqual(" ".join(s["text"] for s in rows), text)

    def test_change_only_second_line_keeps_first_line_spacing(self):
        main.edit_text(self.request("La nostra sede si trova a Torino\ne chiude alle ore diciotto.", "paragraph"))
        with fitz.open(self.source) as before, fitz.open(self.output) as after:
            clip = fitz.Rect(0, 60, 420, 79)
            self.assertEqual(before[0].get_pixmap(clip=clip).samples, after[0].get_pixmap(clip=clip).samples)
            self.assertIn("e chiude alle ore diciotto.", after[0].get_text())

    def test_fitting_longer_replacement_does_not_rewrite_unchanged_row(self):
        req = self.request("La nostra sede si trova a Torino\n" + "W"*18, "paragraph")
        result = main.edit_text(req)
        self.assertLess(result["size_used"], 12)
        with fitz.open(self.source) as before, fitz.open(self.output) as after:
            clip = fitz.Rect(0, 60, 420, 79)
            self.assertEqual(before[0].get_pixmap(clip=clip).samples, after[0].get_pixmap(clip=clip).samples)

    def test_hidden_layer_blocks_group_replacement(self):
        with fitz.open(self.source) as doc:
            doc[0].insert_text((44, 75), "OCR", render_mode=3)
            self.source = self.source.with_name("hidden.pdf")
            doc.save(self.source)
        with self.assertRaises(HTTPException) as error:
            main.edit_text(self.request("Altra frase"))
        self.assertIn("invisibile", error.exception.detail)
        self.assertFalse(self.output.exists())

    def test_substitute_requires_confirmation_and_preserves_input(self):
        req = self.request("La nostra nuova sede")
        req.font = "Inesistente-Demo"
        with self.assertRaises(HTTPException) as error:
            main.edit_text(req)
        self.assertEqual(error.exception.status_code, 409)
        self.assertFalse(self.output.exists())
        req.confirmed_substitute_font = error.exception.detail["substitutions"][0]["proposed_font"]
        req.confirm_font_substitution = True
        result = main.edit_text(req)
        self.assertEqual(result["font_used"], req.confirmed_substitute_font)

    def test_refuse_stale_overflow_or_moved_group_without_writing(self):
        for changes in (dict(original_text="Altro"), dict(new_text="Testo " * 60), dict(new_text="   "),
                        dict(origin=(80, 75)), dict(new_text="A\nB"), dict(size=30)):
            req = self.request("Nuova frase").model_copy(update=changes)
            with self.assertRaises(HTTPException) as error:
                main.edit_text(req)
            self.assertEqual(error.exception.status_code, 422)
            self.assertFalse(self.output.exists())

    def test_reject_link_in_fragment(self):
        self.source = self.source.with_name("link.pdf")
        fixture(self.source, link=True)
        with self.assertRaises(HTTPException) as error:
            main.edit_text(self.request("Nuova frase"))
        self.assertEqual(error.exception.status_code, 422)
        self.assertFalse(self.output.exists())

    def test_reflow_preserves_internal_spaces_and_nonbreaking_spaces(self):
        req = self.request("La  società\u00a0e il nostro nuovo ufficio aprono oggi", "paragraph")
        with fitz.open(self.source) as doc:
            rows = main.text_groups.selected_rows(doc[0], main.native_text_spans(doc[0]), req)
            lines, _ = main.text_groups.layout(rows, req.new_text, fitz.Font("helv"), 12)
        self.assertEqual(" ".join(lines), req.new_text)

    def test_unselected_superscript_blocks_replacement(self):
        with fitz.open(self.source) as doc:
            doc[0].insert_text((55, 71), "2", fontsize=3)
            self.source = self.source.with_name("note.pdf")
            doc.save(self.source)
        with self.assertRaises(HTTPException) as error:
            main.edit_text(self.request("Altra frase"))
        self.assertIn("attraversa", error.exception.detail)
        self.assertFalse(self.output.exists())
