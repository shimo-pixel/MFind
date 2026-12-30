"""Exercise link geometry and fonts with native Tk when a display is available."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

try:
    import tkinter as tk
except ImportError:
    tk = None

from find_app.ranking import Result


@unittest.skipIf(tk is None, "Tk is not installed")
class ResultListTest(unittest.TestCase):
    def test_native_hover_and_click_targets(self):
        from find_app.views import ACCENT, INK, ResultList

        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        root.withdraw()
        self.addCleanup(root.destroy)
        opened = Mock()
        show_pane = Mock()
        view = ResultList(root, Mock(), opened, Mock(), Mock(), show_pane)
        c = view.canvas
        item = Result("资料/" * 36 + "中文文档" * 12 + ".pdf", "正文", True, 0.8, True, 0.9)

        def center(target):
            left, top, right, bottom = c.bbox(target)
            return SimpleNamespace(x=(left + right) // 2, y=(top + bottom) // 2)

        with patch.object(c, "winfo_height", return_value=380):
            for width in (690, 1080):
                with patch.object(c, "winfo_width", return_value=width):
                    view.replace([item], "正文", ("", "", ""))
                    _, name, path = view.rows[0]
                    self.assertLess(c.bbox(name)[2], c.bbox(path)[0])
                    for target, folder in ((name, False), (path, True)):
                        event = center(target)
                        view.highlight(view.hit(event))
                        self.assertEqual(str(c.itemcget(name, "fill")), INK if folder else ACCENT)
                        self.assertEqual(str(c.itemcget(name, "font")), str(view.title if folder else view.link))
                        if folder:
                            self.assertEqual(str(c.itemcget(path, "fill")), ACCENT)
                            self.assertEqual(str(c.itemcget(path, "font")), str(view.folder_link))
                        view.press(event)
                        view.release(event)
                        if not folder:
                            opened.assert_not_called()
                            self.assertIsNotNone(view.pending_click)
                            view.press(event)
                            view.release(event)
                            self.assertIsNone(view.pending_click)
                            show_pane.assert_not_called()
                        opened.assert_called_once_with(folder=folder)
                        opened.reset_mock()
                        view.highlight(None)
                        self.assertEqual(str(c.itemcget(name, "fill")), INK)
                    view.press(center(name))
                    view.release(center(path))
                    view.press(center(name))
                    view.replace([item], "正文", ("", "", ""))
                    view.release(event)
                    opened.assert_not_called()

    def test_single_click_preview_double_click_open_and_cancel(self):
        import tempfile
        from pathlib import Path
        from main import FindWindow
        from find_app.index import Index
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        root.withdraw()
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            window = FindWindow(root, data)
            try:
                window.switch_mode(0)
                folder = data / "docs"
                folder.mkdir()
                document = folder / "file.txt"
                document.write_text("前文\n命中内容\n末尾", encoding="utf-8")
                window.index = Index(folder, data)
                window.settings.applications[".txt"] = "system"
                window.last_query = "命中"
                item = Result("file.txt", "命中内容", True, None, True)
                window.results = [item]
                window.render()
                root.update_idletasks()
                with patch("find_app.views.double_click_settings", return_value=(500, 3, 3)), \
                     patch.object(root, "winfo_viewable", return_value=True), \
                     patch("main.center"), patch("main.launch") as launch:
                    view = window.listing
                    view.replace([item], "命中", "")
                    c = view.canvas
                    with patch.object(c, "winfo_width", return_value=800), \
                         patch.object(c, "winfo_height", return_value=200):
                        view.draw()
                        event = SimpleNamespace(x=9, y=view.height // 2)
                        def click():
                            view.press(event)
                            view.release(event)
                        click()
                        root.update()
                        launch.assert_not_called()
                        self.assertTrue(window.preview_visible)
                        self.assertIsNotNone(view.pending_click)
                        self.assertFalse(any(isinstance(w, tk.Toplevel) for w in root.winfo_children()))
                        window.preview_pool.submit(lambda: None).result(timeout=5)
                        window.process_events()
                        content = window.preview
                        self.assertEqual(content.get("1.0", "end-1c"), "前文\n命中内容\n末尾")
                        self.assertEqual(str(content.tag_ranges("match")[0]), "2.0")
                        window.toggle_preview()
                        click()
                        click()
                        launch.assert_called_once_with(document, "system")
                        launch.reset_mock()
                        self.assertIsNone(view.pending_click)
                        click()
                        view.replace([item], "命中", "")
                        root.after(10)
                        root.update()
                        self.assertFalse(window.preview_visible)
                        launch.assert_not_called()
            finally:
                window.close()

    def test_window_and_settings_construct(self):
        import tempfile
        from pathlib import Path
        from main import FindWindow
        from find_app.index import Index
        from find_app.preferences import Preferences

        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        root.withdraw()
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            window = FindWindow(root, data)
            try:
                for name in ("go", "up", "history", "position", "nav_buttons"):
                    self.assertFalse(hasattr(window, name))
                for event in ("<Alt-Left>", "<Alt-Right>", "<Alt-Up>"):
                    self.assertFalse(root.bind(event))
                self.assertEqual(int(window.address.grid_info()["column"]), 0)
                folder = data / "docs"
                folder.mkdir()
                window.index = Index(folder, data)
                window.roots = window.index.roots()
                window.refresh_tree()
                self.assertEqual(len(window.tree.get_children()), 1)
                with patch("find_app.preferences.center"):
                    dialog = Preferences(window)
                    self.assertEqual(dialog.config().rerank.model, "qwen3-rerank")
                    self.assertEqual(dialog.config().rerank.min_score, .5)
                    dialog.min_score.set("0.44")
                    dialog.relative_factor.set("0.72")
                    self.assertEqual(dialog.config().rerank.relative_factor, .72)
                    self.assertEqual(dialog.config().rerank.min_score, .44)
                    dialog.min_cosine.set("0.28")
                    self.assertEqual(dialog.config().min_cosine, .28)
                    dialog.min_cosine.set("nan")
                    with self.assertRaisesRegex(ValueError, "最低向量相似度"):
                        dialog.config()
                    dialog.min_cosine.set("0.45")
                    dialog.vector_gap.set("0.24")
                    self.assertEqual(dialog.config().vector_gap, .24)
                    dialog.vector_gap.set("1.1")
                    with self.assertRaisesRegex(ValueError, "向量最大分差"):
                        dialog.config()
                    dialog.vector_gap.set("0.15")
                    dialog.passage_limits["window"].set("7")
                    self.assertEqual(dialog.config().rerank.passage_limit("window"), 7)
                    dialog.passage_limits["window"].set("0")
                    with self.assertRaisesRegex(ValueError, "精排段数"):
                        dialog.config()
                    dialog.reset_passage_limits()
                    dialog.candidate_count.set("115")
                    self.assertFalse(hasattr(dialog, "passage_bytes"))
                    self.assertEqual(dialog.config().rerank.candidate_count, 115)
                    dialog.candidate_count.set("0")
                    with self.assertRaisesRegex(ValueError, "候选文件数"):
                        dialog.config()
                    dialog.candidate_count.set("30")
                    for bad in ("", "abc", "nan", "-0.01", "1.5"):
                        dialog.min_score.set(bad)
                        with self.assertRaises(ValueError):
                            dialog.config()
                        dialog.config(embedding_only=True)
                    dialog.mode.current(2)
                    dialog.mode_changed()
                    self.assertEqual(dialog.policy().overlap, 80)
                    dialog.dialog.destroy()
                window.toggle_preview()
                window.toggle_preview()
                root.update_idletasks()
            finally:
                window.close()

    def test_compact_toolbar_menu_and_folder_controls(self):
        import tempfile
        from pathlib import Path
        from main import FindWindow

        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        root.withdraw()
        with tempfile.TemporaryDirectory() as temp:
            window = FindWindow(root, Path(temp))
            try:
                self.assertIs(window.choose_button.master, window.close_tree_button.master)
                self.assertFalse(hasattr(window, "go_button"))
                self.assertIs(window.search_button.master, window.search_entry.master)
                self.assertTrue(window.left_visible)
                window.close_tree_button.invoke()
                self.assertFalse(window.left_visible)
                self.assertFalse(window.tree_check.get())
                window.toggle_tree()
                self.assertTrue(window.left_visible)
                self.assertFalse(window.preview_visible)
                self.assertTrue(root.bind("<Control-f>"))
                self.assertTrue(root.bind("<Control-l>"))
                search = root.nametowidget(window.menubar.entrycget(2, "menu"))
                labels = [search.entrycget(i,"label") for i in range(search.index("end")+1)]
                self.assertEqual(labels, ["切换检索模式", "纯正则表达式","搜索语法帮助"])
                self.assertGreaterEqual(int(window.panes.cget("sashwidth")), 8)
                self.assertTrue(root.bind("<Shift-Tab>"))
                self.assertEqual(window.toolbar.mode.get(), "文件名检索")
                window.switch_mode()
                self.assertEqual(window.toolbar.mode.get(), "语义检索")
                window.switch_mode()
                self.assertEqual(window.toolbar.mode.get(), "关键词检索")
                window.settings.options["keys"] = {"mode": "Ctrl+K"}
                window.menus()
                self.assertTrue(root.bind("<Control-k>"))
                self.assertFalse(root.bind("<Shift-Tab>"))
                window.has_searched = True
                window.last_query = "test"
                window.show_results([Result("test.txt","",True,None,True,size=420),
                                     Result("notes.txt","",False,0.7,False,size=1100)])
                window.toolbar.combo.current(2)
                window.toolbar.pick(None)
                self.assertEqual([r.path for r in window.results], ["notes.txt"])
                window.clear_search()
                self.assertFalse(window.results)
            finally:
                window.close()

    def test_keyword_mode_first_selection_paging_and_right_pane(self):
        import tempfile
        from pathlib import Path
        from main import FindWindow
        from find_app.index import Index
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        root.withdraw()
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp)
            window = FindWindow(root, data)
            try:
                folder = data / "folder"
                folder.mkdir()
                window.index = Index(folder, data)
                window.settings.api_key = "fake"
                window.switch_mode(1)
                window.query.set("资料")
                results = [Result(f"{i}.txt", "资料", True, None, True) for i in range(102)]
                with patch("main.EmbeddingClient") as api, patch.object(
                        window.index, "search", return_value=(results, "")) as search:
                    window.search()
                    window.worker.submit(lambda: None).result(timeout=5)
                    window.process_events()
                    api.assert_not_called()
                    self.assertIsNone(search.call_args.args[2])
                view = window.listing
                self.assertEqual(view.selected, results[0])
                view.move(1)
                self.assertEqual(view.selected, results[1])
                view.move(-1)
                self.assertEqual(view.selected, results[0])
                view.select(99)
                view.move(1)
                self.assertEqual(view.selected, results[100])
                view.move(-1)
                self.assertEqual(view.selected, results[99])
                self.assertFalse(window.preview_visible)
                view.show_right()
                self.assertTrue(window.preview_visible)
                view.show_right()
                self.assertTrue(window.preview_visible)
                root.deiconify()
                root.update()
                view.canvas.focus_force()
                view.canvas.event_generate("<Left>")
                self.assertFalse(window.preview_visible)
                self.assertEqual(view.selected, results[99])
                view.canvas.event_generate("<Left>")
                self.assertFalse(window.preview_visible)
                window.settings.api_key = ""
            finally:
                window.close()

    def test_compact_columns_and_literal_highlighting(self):
        from find_app.views import ResultList, format_size
        from pathlib import Path
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        root.withdraw()
        self.addCleanup(root.destroy)
        view = ResultList(root, Mock(), Mock(), Mock(), Mock())
        view.directory = Path.cwd()
        view.metrics = False
        row = Result("docs/example.exe", "", True, None, True, size=1025)
        self.assertEqual(format_size(row.size), "2 KB")
        self.assertEqual(format_size(None), "")
        self.assertEqual(view.cell(row,"path"), str(Path.cwd()/"docs"))
        c = view.canvas
        with patch.object(c, "winfo_width", return_value=950), patch.object(c,"winfo_height",return_value=400):
            for scale in (1,1.25,1.5,2):
                view.rescale(scale)
                view.replace([row],"exe","")
                self.assertGreaterEqual(view.height, round(21*scale))
                self.assertGreaterEqual(view.header_height, round(24*scale))
                self.assertEqual([col[0] for col in view.columns], ["name","path","size","modified"])
                self.assertEqual([bold for _,bold in view.name_parts[0]], [False,True])
                bold_id = view.name_parts[0][-1][0]
                x1,y1,x2,y2 = c.bbox(bold_id)
                self.assertEqual(view.hit(SimpleNamespace(x=(x1+x2)//2,y=(y1+y2)//2)), (0,"file"))
                view.highlight((0,"file"))
                self.assertEqual(str(c.itemcget(bold_id,"font")),str(view.bold_link))
                view.fit("name")
                self.assertGreaterEqual(view.columns[0][3], view.name_width(row.path.split("/")[-1])+view.px(44)-1)
