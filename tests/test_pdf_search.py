from contextlib import closing
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from pypdf import PdfWriter
from pypdf.generic import (ArrayObject, DecodedStreamObject, DictionaryObject, NameObject,
                           NumberObject, TextStringObject)

from find_app.documents import ChunkPolicy, document_chunks
from find_app.embedding import Cancelled, Profile, Settings
from find_app.index import Index
from find_app.pdf_preview import PdfCache
from find_app.pdf_text import searchable_text
from find_app.preview import read_preview
from find_app.schedule import run_batch, update_folder


def write_pdf(path, lines):
    # A CID font with real Chinese glyphs, without system font or Word dependencies.
    writer = PdfWriter()
    name = NameObject
    system = DictionaryObject({name("/Registry"): TextStringObject("Adobe"),
                               name("/Ordering"): TextStringObject("GB1"),
                               name("/Supplement"): NumberObject(4)})
    cid = DictionaryObject({name("/Type"): name("/Font"), name("/Subtype"): name("/CIDFontType0"),
                            name("/BaseFont"): name("/STSong-Light"), name("/CIDSystemInfo"): system})
    font = DictionaryObject({name("/Type"): name("/Font"), name("/Subtype"): name("/Type0"),
                             name("/BaseFont"): name("/STSong-Light"), name("/Encoding"): name("/UniGB-UCS2-H"),
                             name("/DescendantFonts"): ArrayObject([writer._add_object(cid)])})
    page = writer.add_blank_page(width=500, height=600)
    page["/Resources"][name("/Font")] = DictionaryObject({name("/F1"): font})
    stream = DecodedStreamObject()
    text = " ".join("<" + line.encode("utf-16be").hex() + "> Tj T*" for line in lines)
    stream.set_data(f"BT /F1 16 Tf 20 580 Td 24 TL {text} ET".encode())
    page[name("/Contents")] = writer._add_object(stream)
    writer.write(path)


class PdfSearchTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name) / "docs"
        self.folder.mkdir()
        self.path = self.folder / "export.PDF"
        self.index = Index(self.folder, self.folder.parent / "data")
        self.stop = Event()
        self.profile = Profile()

    def test_search_spaced_and_wrapped_chinese_and_preview_all_occurrences(self):
        write_pdf(self.path, ["项 目 验 收 报 告。", "项目验收报告。", "文", "档", "搜索"])
        update_folder(self.index, self.profile, "", self.stop, lambda _: None)
        for query, count in [("项目验收报告", 2), ("文档搜索", 1)]:
            hits, _ = self.index.search(query, self.profile, None, lambda _: None)
            self.assertEqual(len(hits), 1)
            self.assertTrue(hits[0].exact)
            result = read_preview(self.index, self.path, hits[0], query, False, False,
                                  self.stop, pdf_cache=PdfCache())
            self.assertEqual(len(result.matches), count)
            for a, b in result.matches:
                self.assertEqual("".join(result.text[a:b].split()), query)
        self.assertEqual(searchable_text("中\u200b文\r\n\r\n两 段\nProject report"),
                         "中文\n\n两段\nProject report")

    def test_pdf_refresh_after_export_does_not_reindex_word_or_use_api(self):
        from docx import Document
        word = Document()
        word.add_paragraph("项目验收报告")
        word.save(self.path.with_suffix(".docx"))
        update_folder(self.index, self.profile, "", self.stop, lambda _: None)
        write_pdf(self.path, ["项目验收报告"])
        self.assertTrue(self.index.local_refresh_needed(self.index.browse()))
        settings = Settings(api_key="unused")
        with patch("find_app.schedule.EmbeddingClient", side_effect=AssertionError("network")), \
                patch("find_app.index.document_chunks", wraps=document_chunks) as chunks:
            _, issues = run_batch(self.index.data, [self.folder], settings, "local", self.stop,
                                  lambda _: None, lambda _: None)
            self.assertFalse(issues)
            self.assertEqual([call.args[0] for call in chunks.call_args_list], [self.path])
        self.assertFalse(self.index.local_refresh_needed(self.index.browse()))
        hits, _ = self.index.search("项目验收报告", self.profile, None, lambda _: None)
        self.assertEqual({item.path for item in hits}, {"export.docx", "export.PDF"})
        with closing(self.index.connect()) as db, db:
            db.execute("UPDATE files SET chunk_version=1 WHERE path LIKE '%.pdf'")
        self.assertTrue(self.index.needs_rechunk())
        with patch("find_app.index.document_chunks", wraps=document_chunks) as chunks:
            update_folder(self.index, self.profile, "", self.stop, lambda _: None)
            self.assertEqual([call.args[0] for call in chunks.call_args_list], [self.path])
        self.assertFalse(self.index.needs_rechunk())

    def test_exact_phrase_precedes_short_partial_passages(self):
        write_pdf(self.path, ["项目验收。"] * 9 + ["很长的段落" * 4 + "项目验收报告。"])
        update_folder(self.index, self.profile, "", self.stop, lambda _: None)
        with closing(self.index.connect()) as db:
            hits = self.index.lexical(db, "项目验收报告", passage_limit=1)
            match, = next(iter(hits.values()))
            body, = db.execute("SELECT body FROM passages WHERE id=?", (match.passage,)).fetchone()
            self.assertIn("项目验收报告", body)

    def test_fallback_and_cancel_keep_whole_file_policy(self):
        write_pdf(self.path, ["资 料。", "归档"])
        with patch("find_app.pdf_text.page_text", side_effect=RuntimeError):
            blocks = list(document_chunks(self.path, ChunkPolicy("whole")))
        self.assertEqual(len(blocks), 1)
        self.assertIn("资料。", blocks[0])
        self.assertIn("归档", blocks[0])

        def cancel():
            raise Cancelled()

        with self.assertRaises(Cancelled):
            list(document_chunks(self.path, checkpoint=cancel))
