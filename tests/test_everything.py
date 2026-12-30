import json
from pathlib import Path
import tempfile
import time
from threading import Event
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from docx import Document
from PIL import Image

from find_app import everything
from find_app.index import Index
from find_app.embedding import EmbeddingError
from find_app.preview import Preview, read_preview
from find_app.ranking import Result
from main import FindWindow


class EverythingResultsTest(unittest.TestCase):
    def test_read_results_with_unicode_folder_file_and_filetime(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            full = base / "逗号,文件.txt"
            child = base / "测试文件夹"
            result_file = base / "results.json"
            result_file.write_text(json.dumps([
                {"filename": str(full), "size": 0, "date_modified": everything.EPOCH_FILETIME+13, "attributes": 32},
                {"filename": str(child), "size": 0, "attributes": 16},
                {"filename": "relative.txt", "size": 1},
            ], ensure_ascii=False), encoding="utf-8-sig")
            file, folder = everything.read_results(result_file, Event())
            self.assertTrue(file.external and folder.external)
            self.assertEqual(file.modified, 1300)
            self.assertEqual(file.size, 0)
            self.assertTrue(folder.is_dir)
            self.assertIsNone(folder.size)
            self.assertEqual(Path(file.path), full)


    def test_empty_es_export_is_a_valid_search_result(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "results.json"
            for data in (b"", b"   ", b"[]", b"\xef\xbb\xbf"):
                path.write_bytes(data)
                self.assertEqual(everything.read_results(path, Event()), [])
            path.write_bytes(b"[{broken")
            with self.assertRaisesRegex(OSError, "格式不兼容"):
                everything.read_results(path, Event())


class SearchWindowTest(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(str(error))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        self.window = FindWindow(self.root, self.data)
        self.addCleanup(self.window.dispose)
        self.root.update()

    def test_name_mode_searches_without_a_directory(self):
        win = self.window
        self.assertTrue(win.name_only)
        self.assertFalse(win.tree.instate(["disabled"]))
        self.assertIsNone(win.index)
        self.assertEqual(str(win.search_button.cget("state")), "normal")
        win.query.set("report")
        item = Result(str(self.data / "report.txt"), "", False, None, False, external=True)
        with patch("main.everything.search", return_value=([item], "Everything")) as search:
            win.search()
            win.worker.submit(lambda: None).result(timeout=5)
            win.process_events()
            self.assertEqual(search.call_args.args[0], "report")
        self.assertEqual(win.listing.items, [item])
        self.assertEqual(win.absolute(item), self.data / "report.txt")

    def test_filename_live_search_debounces_and_discards_superseded_results(self):
        win = self.window
        win.switch_mode(2)
        calls = []
        first_started = Event()
        first_stop_seen = Event()
        win.search_entry.focus_force()
        win.query.set("r")
        win.query.set("re")
        win.query.set("report")
        def backend(word, stop):
            calls.append(word)
            if word == "report":
                first_started.set()
                if stop.wait(2):
                    first_stop_seen.set()
            return [Result(str(self.data / f"{word}.txt"), "", False, None, False, external=True)], word

        def pump_until(predicate):
            deadline = time.monotonic() + 4
            while not predicate() and time.monotonic() < deadline:
                self.root.update()
                time.sleep(.005)
            self.assertTrue(predicate())

        with patch("main.everything.search", side_effect=backend):
            pump_until(first_started.is_set)
            win.query.set("reports")
            pump_until(lambda: not win.busy and win.status.get() == "reports")
            self.assertTrue(first_stop_seen.is_set())
            self.assertIs(self.root.focus_get(), win.search_entry)
            self.assertEqual([Path(item.path).name for item in win.results], ["reports.txt"])
            self.assertEqual(calls, ["report", "reports"])
            win.query.set("")
            self.assertFalse(win.results)
            self.assertIsNone(win.filename_timer)

    def test_switch_from_keyword_hits_to_empty_filename_export(self):
        win = self.window
        local = self.data / "docs"
        local.mkdir()
        win.index = Index(local, self.data)
        win.switch_mode(1)
        win.query.set("正文关键词")
        item = Result("other.txt", "正文关键词", True, None, True)
        with patch.object(win.index, "search", return_value=([item], "")):
            win.search()
            win.worker.submit(lambda: None).result(timeout=5)
            win.process_events()
        self.assertEqual(win.results, [item])
        def export_empty(args, stop):
            Path(args[args.index("-export-json")+1]).touch()
            return 0
        with patch("find_app.everything.run_es", side_effect=export_empty), \
             patch("main.messagebox.showerror") as error:
            win.switch_mode(2)
            win.worker.submit(lambda: None).result(timeout=5)
            win.process_events()
            error.assert_not_called()
        self.assertFalse(win.results)
        self.assertIn("0 项", win.status.get())

    def test_file_drag_marks_staging_until_released(self):
        win = self.window
        path = self.data / "drop.txt"
        path.touch()
        win.switch_mode(2)
        win.show_results([Result(str(path), "", False, None, False, external=True)])
        self.root.update()
        canvas = win.listing.canvas
        start = SimpleNamespace(x=10, y=8, x_root=canvas.winfo_rootx()+10, y_root=canvas.winfo_rooty()+8)
        frame = win.staging.frame
        target = SimpleNamespace(x=-90, y=50, x_root=frame.winfo_rootx()+14, y_root=frame.winfo_rooty()+14)
        win.listing.press(start)
        win.listing.start_file_drag(target)
        self.assertIs(win.drag_feedback.target, frame)
        self.assertIsNotNone(win.drag_feedback.badge)
        with patch.object(win.staging, "receive") as receive:
            win.listing.release(target)
            receive.assert_called_once_with([path])
        self.assertIsNone(win.drag_feedback.badge)
        self.assertIsNone(win.drag_feedback.target)

    def test_dragging_a_selected_file_copies_other_selected_files_to_staging(self):
        win = self.window
        win.switch_mode(2)
        sources = [self.data / f"file{i}.txt" for i in range(3)]
        for source in sources:
            source.write_text(source.name, encoding="utf-8")
        win.settings.options["staging_directory"] = str(self.data / "staging")
        win.show_results([Result(str(path), "", False, None, False, external=True) for path in sources])
        self.root.update()
        view = win.listing
        view.select(0)
        view.select(2, additive=True)
        canvas = view.canvas
        start = SimpleNamespace(x=10, y=8, x_root=canvas.winfo_rootx()+10, y_root=canvas.winfo_rooty()+8)
        frame = win.staging.frame
        target = SimpleNamespace(x=-90, y=50, x_root=frame.winfo_rootx()+14, y_root=frame.winfo_rooty()+14)
        view.press(start)
        view.start_file_drag(target)
        self.assertEqual(len(view.drag_selection), 2)
        self.assertIs(win.drag_feedback.target, frame)
        view.release(target)
        win.worker.submit(lambda: None).result(timeout=5)
        win.process_events()
        self.assertEqual({path.name for path in win.staging.directory.iterdir()}, {"file0.txt", "file2.txt"})
        self.assertTrue(all(path.is_file() for path in sources))

    def test_filename_folder_drag_enables_directory_search(self):
        win = self.window
        local = self.data / "indexed"
        local.mkdir()
        win.index = Index(local, self.data)
        win.roots = [local]
        win.refresh_tree()
        win.switch_mode(1)
        win.switch_mode(2)
        self.assertTrue(win.tree.instate(["!disabled"]))
        self.assertFalse(win.tree.item(win.tree.get_children()[0], "tags"))
        found = self.data / "found"
        found.mkdir()
        item = Result(str(found), "", False, None, False, is_dir=True, external=True)
        win.show_results([item])
        self.root.update()
        view = win.listing
        press = SimpleNamespace(x=10, y=8, x_root=view.canvas.winfo_rootx()+10, y_root=view.canvas.winfo_rooty()+8)
        target = SimpleNamespace(x=-100, y=10, x_root=win.tree.winfo_rootx()+16, y_root=win.tree.winfo_rooty()+16)
        with patch.object(win, "activate") as activate:
            view.press(press)
            view.start_file_drag(target)
            self.assertIs(view.drag_item, item)
            self.assertIs(win.drag_feedback.target, win.tree_area)
            view.release(target)
            self.assertIsNone(win.drag_feedback.badge)
            activate.assert_called_once_with(found, auto_update=True, local=True)
        self.assertFalse(win.name_only)
        self.assertTrue(win.keyword_only and win.tree.instate(["!disabled"]))

    def test_filename_result_path_click_opens_parent_and_drag_adds_it(self):
        win = self.window
        folder = self.data / "target"
        folder.mkdir()
        found = folder / "document.txt"
        found.touch()
        win.has_searched = True
        win.show_results([Result(str(found), "", False, None, False, external=True)])
        self.root.update()
        view = win.listing
        canvas = view.canvas
        left, top, right, bottom = canvas.bbox(view.rows[0][2])
        x, y = (left + right) // 2, (top + bottom) // 2
        source = SimpleNamespace(x=x, y=y, x_root=canvas.winfo_rootx() + x, y_root=canvas.winfo_rooty() + y)
        target_x, target_y = win.tree.winfo_rootx() + 14, win.tree.winfo_rooty() + 14
        target = SimpleNamespace(x=target_x - canvas.winfo_rootx(), y=target_y - canvas.winfo_rooty(),
                                 x_root=target_x, y_root=target_y)
        self.assertEqual(view.hit(source), (0, "folder"))
        with patch.object(win, "open_folder") as open_folder, patch.object(win, "activate") as activate:
            view.press(source)
            view.release(source)
            open_folder.assert_called_once_with(folder)
            view.press(source)
            view.start_file_drag(target)
            self.assertTrue(view.drag_item.is_dir)
            self.assertIs(win.drag_feedback.target, win.tree_area)
            view.release(target)
            activate.assert_called_once_with(folder, auto_update=True, local=True)
            open_folder.assert_called_once()

    def test_preview_selection_blends_keyword_and_vector_backgrounds(self):
        win = self.window
        win.toggle_preview()
        win.fill_preview(Preview("命中 其它 语义", matches=((0, 2),), blocks=((6, 8),)), Event())
        self.root.update()
        content = win.preview
        content.tag_add("sel", "1.1", "end-1c")
        self.root.update()
        self.assertTrue(content.tag_cget("current_match", "background"))
        self.assertFalse(bool(int(content.tag_cget("current_match", "underline") or 0)))
        self.assertEqual(str(content.tag_ranges("selected_match")[0]), "1.1")
        self.assertIn("selected_current_match", content.tag_names("1.1"))
        self.assertIn("selected_block", content.tag_names("1.6"))
        self.assertNotIn("selected_match", content.tag_names("1.4"))
        self.assertIn("sel", content.tag_names("1.4"))
        self.assertNotEqual(content.tag_cget("selected_match", "background"), content.cget("selectbackground"))

    def test_filename_mode_shows_real_paths_and_previews_unindexed_files(self):
        win = self.window
        folder = self.data / "docs"
        folder.mkdir()
        inside = folder / "inside.txt"
        inside.write_text("目录中的正文", encoding="utf-8")
        outside = self.data / "outside.txt"
        outside.write_text("Everything 结果的正文", encoding="utf-8")
        win.full_paths.set(False)
        win.activate(folder)
        win.worker.submit(lambda: None).result(timeout=5)
        win.process_events()
        win.listing.select(0)
        win.listing.show_right()
        self.assertEqual(win.listing.cell(win.listing.selected, "path"), str(folder))
        win.preview_pool.submit(lambda: None).result(timeout=5)
        win.process_events()
        self.assertEqual(win.preview.get("1.0", "end-1c"), "目录中的正文")

        item = Result(str(outside), "", False, None, False, external=True)
        with patch("main.everything.search", return_value=([item], "")):
            win.query.set("outside")
            win.search()
            win.worker.submit(lambda: None).result(timeout=5)
            win.process_events()
        self.assertEqual(win.listing.cell(item, "path"), str(self.data))
        win.preview_pool.submit(lambda: None).result(timeout=5)
        win.process_events()
        self.assertEqual(win.preview.get("1.0", "end-1c"), "Everything 结果的正文")
        self.assertFalse(win.preview_matches)

    def test_pdf_preview_preserves_pages_and_jumps_to_keyword_and_vector_hits(self):
        from pypdf import PdfWriter
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

        folder = self.data / "docs"
        folder.mkdir()
        path = folder / "report.pdf"
        writer = PdfWriter()
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                 NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        for line in ("Cover", "Project kickoff", "Project report"):
            page = writer.add_blank_page(width=360, height=560)
            page["/Resources"][NameObject("/Font")] = DictionaryObject({NameObject("/F1"): font})
            stream = DecodedStreamObject()
            stream.set_data(f"BT /F1 18 Tf 50 460 Td ({line}) Tj ET".encode())
            page[NameObject("/Contents")] = writer._add_object(stream)
        writer.write(path)
        win = self.window
        win.switch_mode(1)
        win.index = Index(folder, self.data)
        win.has_searched = True
        win.last_query = "Project"
        item = Result(path.name, "", True, None, False)
        win.show_results([item])
        if not win.preview_visible:
            win.toggle_preview()
        view = win.pdf_view

        def wait_page(number):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                self.root.update()
                if number in view.pages and view.target is None:
                    return
                time.sleep(.01)
            self.fail(f"PDF page {number + 1} missing")

        wait_page(1)
        self.assertEqual(len(win.preview_matches), 2)
        self.assertEqual(len(view.offsets), 3)
        self.assertCountEqual(view.winfo_children(), [view.canvas, view.scroll, view.horizontal])
        win.match_position.value.set("2")
        win.match_position.submit()
        wait_page(2)
        data = view.pages[2][0]
        self.assertTrue(data.text.startswith("Project report"))
        self.assertIsNotNone(data.boxes[0])
        view.go(0)
        wait_page(0)
        view.wheel(SimpleNamespace(state=4, delta=120))
        self.assertEqual(view.zoom, 1.25)
        self.assertTrue(view.horizontal.winfo_manager())
        view.wheel(SimpleNamespace(state=4, delta=-120))
        self.assertEqual(view.zoom, 1)
        self.assertFalse(view.horizontal.winfo_manager())
        wait_page(0)
        win.cancel_preview()
        self.assertFalse(view.pages)
        with patch.object(win.index, "preview_vectors", return_value=["Project  report"]):
            result = read_preview(win.index, path, item, "summary", True, False, Event(), pdf_cache=view.cache)
        start, end = result.block
        self.assertEqual(result.text[start:end], "Project report")
        self.assertEqual(result.pdf.page_at(start), 2)

    def test_pdf_scan_preview_keeps_images_and_invalidates_modified_pages(self):
        path = self.data / "scan.pdf"
        view = self.window.pdf_view
        stop = Event()
        Image.new("RGB", (120, 180), "red").save(path)
        first = view.cache.read(path, False, stop)
        page = view.cache.render(first, 0, 240, stop)
        self.assertFalse(page.text)
        self.assertGreater(page.image.getpixel((80, 120))[0], 240)
        self.assertIs(view.cache.render(first, 0, 240, stop), page)
        Image.new("RGB", (300, 180), "blue").save(path)
        changed = view.cache.read(path, False, stop)
        self.assertNotEqual(changed.identity, first.identity)
        new_page = view.cache.render(changed, 0, 240, stop)
        self.assertGreater(new_page.image.getpixel((80, 120))[2], 240)

    def test_markdown_preview_inline_formula_and_resizing(self):
        from find_app.docx_preview import fit_pictures

        path = self.data / "note.md"
        path.write_text(r"😀 **命中** $\frac{1}{2}$ 再次命中" + "\n\n$$" + "x+" * 18 + "y$$",
                        encoding="utf-8")
        win = self.window
        win.toggle_preview()
        win.cancel_preview()
        for query in ("命中", "frac"):
            result = read_preview(None, path, Result(path.name, "", True, None, False),
                                  query, False, False, Event(), allow_external=True)
            win.fill_preview(result, Event())
            self.assertEqual(len(win.preview.image_names()), 2)
            fit_pictures(win.preview, 120)
            self.assertEqual(win.preview.docx_images[-1][2].width(), 120)
            if query == "命中":
                self.assertEqual(len(win.preview_matches), 2)
                win.go_to_match(1)
                self.assertEqual(win.preview.get(*win.preview.tag_ranges("current_match")), query)
            else:
                self.assertEqual(len(win.preview_matches), 1)
                self.assertTrue(win.preview.compare("insert", "==", win.preview.docx_images[0][0]))
                self.assertIn("current_match", win.preview.tag_names("insert"))
        win.fill_preview(Preview("plain"), Event())
        self.assertFalse(win.preview.image_names())
        self.assertFalse(win.preview.docx_tags)

    def test_docx_preview_keeps_formatting_and_match_offsets(self):
        folder = self.data / "docs"
        folder.mkdir()
        path = folder / "report.docx"
        figure = self.data / "figure.png"
        Image.new("RGB", (300, 100), "blue").save(figure)
        document = Document()
        document.add_heading("会议纪要", 1)
        paragraph = document.add_paragraph("😀 ")
        paragraph.add_run().add_picture(str(figure))
        paragraph.add_run("采购").bold = True
        paragraph.add_run("清单").italic = True
        document.add_table(1, 2).cell(0, 1).text = "采购清单"
        document.save(path)

        result = Result(path.name, "", True, None, False)
        stop = Event()
        preview = read_preview(Index(folder, self.data), path, result, "采购清单", False, False, stop)
        self.assertEqual(len(preview.matches), 2)
        win = self.window
        win.toggle_preview()
        win.cancel_preview()
        win.fill_preview(preview, stop)
        self.assertEqual(len(win.preview.image_names()), 1)
        self.assertTrue(win.preview.docx_tables)
        self.assertEqual(win.preview.get(*win.preview.tag_ranges("current_match")), "采购清单")
        win.match_position.value.set("2")
        win.match_position.submit()
        self.assertEqual(win.preview_match, 1)
        self.assertEqual(win.preview.get(*win.preview.tag_ranges("current_match")), "采购清单")

    def test_docx_inherited_alignment_indentation_and_cache_refresh(self):
        from docx.enum.style import WD_STYLE_TYPE
        from docx.enum.text import WD_ALIGN_PARAGRAPH
        from docx.oxml.ns import qn
        from docx.shared import Pt

        path = self.data / "layout.docx"
        document = Document()
        base = document.styles.add_style("Centered", WD_STYLE_TYPE.PARAGRAPH)
        base.paragraph_format.alignment = WD_ALIGN_PARAGRAPH.CENTER
        title = document.styles.add_style("CustomTitle", WD_STYLE_TYPE.PARAGRAPH)
        title.base_style = base
        document.add_paragraph("会议纪要", title)
        paragraph = document.add_paragraph("本次会议的安排")
        paragraph.runs[0].font.size = Pt(12)
        ind = paragraph._p.get_or_add_pPr().get_or_add_ind()
        ind.set(qn("w:firstLineChars"), "200")
        ind.set(qn("w:firstLine"), "100")
        paragraph = document.add_paragraph("一、工作计划")
        paragraph.paragraph_format.left_indent = Pt(30)
        paragraph.paragraph_format.first_line_indent = Pt(-18)
        paragraph.paragraph_format.right_indent = Pt(6)
        paragraph = document.add_paragraph("办公室", title)
        paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        document.save(path)
        win = self.window
        result = Result(str(path), "", True, None, False, external=True)

        def load(word):
            return read_preview(None, path, result, word, False, False, Event(),
                                allow_external=True, docx_cache=win.docx_cache)

        preview = load("工作计划")
        win.fill_preview(preview, Event())
        widget = win.preview

        def option(line, name):
            values = [widget.tag_cget(tag, name) for tag in widget.tag_names(f"{line}.0")]
            return next(str(value) for value in values if str(value))

        self.assertEqual(option(1, "justify"), "center")
        self.assertEqual(option(4, "justify"), "right")
        scale = widget.winfo_fpixels("1p")
        self.assertEqual(int(option(2, "lmargin1")), round(24 * scale))
        self.assertEqual(int(option(2, "lmargin2")), 0)
        self.assertEqual(int(option(3, "lmargin1")), round(12 * scale))
        self.assertEqual(int(option(3, "lmargin2")), round(30 * scale))
        self.assertEqual(int(option(3, "rmargin")), round(6 * scale))
        again = load("办公室")
        self.assertIs(again.formatting, preview.formatting)
        self.assertNotEqual(again.matches, preview.matches)
        document.add_paragraph("新增段落")
        document.save(path)
        self.assertIn("新增段落", load("新增").text)

    def test_enter_jumps_to_page_and_preview_match(self):
        win = self.window
        folder = self.data / "docs"
        win.has_searched = True
        win.show_results([Result(str(folder / f"{i}.txt"), "", False, None, False, external=True)
                          for i in range(205)])
        self.root.update()

        def enter(control, text):
            control.entry.focus_force()
            self.root.update()
            control.value.set(text)
            control.entry.event_generate("<Return>")
            self.root.update()

        enter(win.page_position, "3")
        self.assertEqual(win.page, 2)
        self.assertEqual(Path(win.listing.items[0].path).name, "200.txt")
        win.previous.invoke()
        self.assertEqual(win.page_position.value.get(), "2")
        with patch.object(win.page_position, "bell") as bell:
            enter(win.page_position, "4")
            bell.assert_called_once()
        self.assertEqual(win.page, 1)
        self.assertEqual(win.page_position.value.get(), "2")

        win.toggle_preview()
        win.cancel_preview()
        win.fill_preview(Preview("甲 乙 丙", matches=((0, 1), (2, 3), (4, 5))), Event())
        self.root.update()
        enter(win.match_position, "3")
        self.assertEqual(win.preview_match, 2)
        self.assertEqual(win.preview.get(*win.preview.tag_ranges("current_match")), "丙")
        win.match_previous.invoke()
        self.assertEqual(win.match_position.value.get(), "2")

    def test_hiding_address_is_saved_and_stays_hidden_when_rescaled(self):
        win = self.window
        self.assertFalse(win.address_check.get())
        win.address_check.set(False)
        win.toggle_address()
        win.toolbar.configure(1.25, ("Segoe UI", 9))
        self.root.update()
        self.assertFalse(win.address.winfo_ismapped())
        self.assertTrue(win.search_entry.winfo_ismapped())
        win.save_layout()
        self.assertFalse(win.settings.layout["address_visible"])
        win.reset_layout()
        self.root.update()
        self.assertFalse(win.address.winfo_ismapped())

    def test_vector_api_failure_opens_dialog_and_keeps_keywords(self):
        win = self.window
        win.switch_mode(0)
        doc = self.data / "docs"
        doc.mkdir()
        (doc / "note.txt").write_text("付款合同", encoding="utf-8")
        win.index = Index(doc, self.data)
        prepared = win.index.prepare(win.settings.profile, Event(), lambda _: None)
        try:
            win.index.update(prepared, win.settings.profile, None, Event(), lambda _: None)
        finally:
            prepared.close()
        win.settings.api_key = "test-use-only"
        win.query.set("付款")
        client = MagicMock()
        client.__enter__.return_value.rerank_profile = win.settings.rerank
        client.__enter__.return_value.embed.side_effect = EmbeddingError("HTTP 401 · 无法验证密钥")
        with patch.object(win.index, "vectors_available", return_value=True), \
             patch("main.EmbeddingClient", return_value=client), patch("main.messagebox.showerror") as error:
            win.search()
            win.worker.submit(lambda: None).result(timeout=5)
            win.process_events()
        error.assert_called_once()
        self.assertEqual(error.call_args.args[0], "向量检索错误")
        self.assertIn("HTTP 401", error.call_args.args[1])
        self.assertEqual([item.path for item in win.results], ["note.txt"])
        self.assertIsNone(win.search_wait)

    def test_rerank_length_failure_opens_dialog_and_keeps_recalled_results(self):
        win = self.window
        win.switch_mode(0)
        win.index = Index(self.data, self.data / "catalogue")
        win.settings.api_key = "test-use-only"
        win.query.set("情节")
        result = Result("整篇.txt", "全文", False, .75, False, whole_file=True)

        def search(*args, report_error, **kwargs):
            report_error("结果精排失败，已显示相关度排序\n精排请求超过模型输入上限\n整篇.txt")
            return [result], "已按综合相关度排序"

        with patch.object(win.index, "search", side_effect=search), patch("main.messagebox.showerror") as popup:
            win.search()
            win.worker.submit(lambda: None).result(timeout=5)
            win.process_events()
        popup.assert_called_once()
        self.assertEqual(popup.call_args.args[0], "精排错误")
        self.assertIn("整篇.txt", popup.call_args.args[1])
        self.assertEqual(win.results, [result])

    def test_filename_folder_click_browses_without_registering_directory(self):
        win = self.window
        folder = self.data / "outside"
        folder.mkdir()
        child = folder / "document.txt"
        child.touch()
        win.has_searched = True
        win.show_results([Result(str(folder), "", False, None, False, is_dir=True, external=True)])
        self.root.update()
        event = SimpleNamespace(x=10, y=8, state=0)
        win.listing.press(event)
        win.listing.release(event)
        win.worker.submit(lambda: None).result(timeout=5)
        win.process_events()
        self.assertTrue(win.name_only)
        self.assertIsNone(win.index)
        self.assertFalse(win.tree.selection())
        self.assertEqual([row.path for row in win.results], [str(child)])

    def test_slash_completes_mode_without_querying_backend(self):
        win = self.window
        with patch("main.everything.search", return_value=([], "")) as everything_search:
            win.query.set("/")
            self.assertIsNone(win.filename_timer)
            win.query.set("/ex")
            self.assertIsNone(win.filename_timer)
            win.toolbar.complete_mode(None)
            self.assertEqual(win.query.get(), "/exact")
            win.search()
            everything_search.assert_not_called()
        self.assertTrue(win.keyword_only)
        self.assertEqual(len(win.toolbar.mode["values"]), 3)
        self.assertEqual(win.query.get(), "")
        win.index = Index(self.data, self.data / "catalogue")
        with patch("main.expressions.isolated", return_value=([], "")) as clipboard_search:
            win.query.set('"合同 AND 付款"')
            win.search()
            win.worker.submit(lambda: None).result(timeout=5)
            win.process_events()
        self.assertTrue(win.keyword_only)
        self.assertEqual(clipboard_search.call_args.args[1:3], ('"合同 AND 付款"', False))
        win.query.set("/vec")
        win.search()
        self.assertEqual(win.mode_index(), 0)
        win.query.set("/file")
        win.search()
        with patch("main.everything.search", return_value=([], "")) as everything_search:
            win.query.set("file:*.txt")
            win.search()
            win.worker.submit(lambda: None).result(timeout=5)
            win.process_events()
        self.assertEqual(everything_search.call_args.args[0], "file:*.txt")

    def test_filename_starts_blank_browses_click_goes_up_and_clears(self):
        win = self.window
        collection = self.data / "collection"
        folder = collection / "Folder"
        folder.mkdir(parents=True)
        file = folder / "note.txt"
        file.touch()
        win.activate(collection, show_files=False)
        win.worker.submit(lambda: None).result(timeout=5)
        win.process_events()
        self.assertTrue(win.name_only)
        self.assertFalse(win.results)
        self.assertEqual(win.listing.empty, "")
        node = next(node for node, path in win.tree_paths.items() if path == folder)
        win.tree.selection_set(node)
        win.tree_selected(None)
        win.worker.submit(lambda: None).result(timeout=5)
        win.process_events()
        self.assertEqual([win.absolute(item) for item in win.results], [file])
        win.up_from_folder()
        win.worker.submit(lambda: None).result(timeout=5)
        win.process_events()
        self.assertEqual(win.filename_folder, collection)
        win.tree_clicked(SimpleNamespace(y=10000, state=0))
        self.assertFalse(win.tree.selection())
        self.assertFalse(win.results)
        self.assertEqual(win.listing.empty, "")

    def test_removing_active_filename_folder_clears_list_with_other_roots_available(self):
        win = self.window
        folder, other = self.data / "removed", self.data / "other"
        for path in (folder, other):
            path.mkdir()
            (path / "chapter.txt").touch()
            Index(path, self.data, explicit=True)
        win.activate(folder)
        win.worker.submit(lambda: None).result(timeout=5)
        win.process_events()
        self.assertEqual(win.filename_folder, folder)
        self.assertTrue(win.listing.items)
        win.remove_root_button.invoke()
        self.assertFalse(win.listing.items)
        win.worker.submit(lambda: None).result(timeout=5)
        win.process_events()
        self.assertFalse(win.listing.items)
        self.assertIsNone(win.filename_folder)
        self.assertIsNone(win.filename_browsing)
        self.assertFalse(win.tree.selection())
        self.assertEqual(win.roots, [other])
        self.assertTrue((folder / "chapter.txt").is_file())
        self.assertIn(folder, win.index.roots())

    def test_removing_active_root_from_multiselection_keeps_checked_survivors(self):
        win = self.window
        folder, other = self.data / "removed", self.data / "other"
        for path in (folder, other):
            path.mkdir()
            (path / (path.name + ".txt")).touch()
            Index(path, self.data, explicit=True)
        win.activate(folder)
        win.worker.submit(lambda: None).result(timeout=5)
        win.process_events()
        win.tree.selection_set(*win.tree.get_children())
        win.tree_selected(None)
        self.assertEqual({Path(item.path).name for item in win.listing.items}, {"removed.txt", "other.txt"})
        win.remove_root(folder)
        self.assertFalse(win.listing.items)
        win.worker.submit(lambda: None).result(timeout=5)
        win.process_events()
        self.assertEqual(win.search_folders, (other,))
        self.assertEqual([Path(item.path).name for item in win.listing.items], ["other.txt"])

    def test_changing_semantic_directory_waits_for_explicit_search(self):
        win = self.window
        win.switch_mode(0)
        folder = self.data / "other"
        folder.mkdir()
        (folder / "item.txt").touch()
        win.query.set("保留这句查询")
        with patch.object(win, "search") as search:
            win.activate(folder)
            win.worker.submit(lambda: None).result(timeout=5)
            win.process_events()
            search.assert_not_called()
        self.assertEqual(win.query.get(), "保留这句查询")
        self.assertEqual(len(win.results), 1)

    def test_up_goes_to_parent_then_restores_filename_search(self):
        win = self.window
        folder = self.data / "matches"
        nested = folder / "nested"
        nested.mkdir(parents=True)
        other = self.data / "match.txt"
        other.touch()
        original = [Result(str(folder), "", False, None, False, is_dir=True, external=True),
                    Result(str(other), "", False, None, False, external=True)]
        with patch("main.everything.search", return_value=(original, "测试结果")) as backend:
            win.query.set("match")
            win.search()
            win.worker.submit(lambda: None).result(timeout=5)
            win.process_events()
            for destination in (folder, nested):
                win.open_filename_folder(destination)
                win.worker.submit(lambda: None).result(timeout=5)
                win.process_events()
            self.assertEqual(str(win.toolbar.up_button.cget("state")), "normal")
            win.toolbar.up_button.invoke()
            win.worker.submit(lambda: None).result(timeout=5)
            win.process_events()
            self.assertEqual(win.filename_folder, folder)
            self.assertFalse(win.has_searched)
            win.toolbar.up_button.invoke()
            self.assertTrue(win.has_searched)
            self.assertEqual(win.query.get(), "match")
            self.assertEqual(win.results, original)
            self.assertIsNone(win.filename_timer)
            backend.assert_called_once()

    def test_cancel_vector_wait_invalidates_queued_results(self):
        win = self.window
        local = self.data / "work"
        local.mkdir()
        win.index = Index(local, self.data)
        win.generation = 1
        win.searching = True
        win.set_busy(True)
        win.events.put(("vector_wait", 1))
        win.process_events()
        self.root.update()
        self.assertTrue(win.search_wait.winfo_viewable())
        win.cancel_search_wait()
        item = Result("late.txt", "", True, .9, False)
        win.events.put(("partial", (1, [item])))
        win.process_events()
        self.assertIsNone(win.search_wait)
        self.assertTrue(win.stop.is_set())
        self.assertFalse(win.busy)
        self.assertNotIn(item, win.all_results)
