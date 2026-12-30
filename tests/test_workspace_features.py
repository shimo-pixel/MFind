import ctypes
from contextlib import closing
from ctypes import wintypes
from pathlib import Path
import os
import sqlite3
import tempfile
import time
from threading import Event
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from find_app import windows
from find_app.filedrop import copy_files
from find_app.index import Index, Progress
from find_app.library import canonical
from find_app.ranking import Result
from find_app.schedule import Schedule, update_folder
from find_app.staging import StagingStore
from main import FindWindow


class WorkspaceTest(unittest.TestCase):
    def test_file_paste_copies_files_and_directories_without_overwriting(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            directory, target = base / "source", base / "target"
            directory.mkdir()
            target.mkdir()
            (directory / "文档.txt").write_text("folder contents", encoding="utf-8")
            file = base / "文件.txt"
            file.write_text("file contents", encoding="utf-8")
            (target / file.name).touch()
            self.assertEqual(copy_files([file, directory], target, Event()), (2, []))
            self.assertEqual((target / "文件 (2).txt").read_text(encoding="utf-8"), "file contents")
            self.assertTrue((target / "source" / "文档.txt").is_file())
            self.assertEqual(copy_files([directory], directory, Event())[0], 0)

    def test_stage_reuses_names_without_touching_modified_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            source = base / "original.txt"
            source.write_text("original", encoding="utf-8")
            dest = base / "staging"
            dest.mkdir()
            existing = dest / source.name
            existing.write_text("existing", encoding="utf-8")
            store = StagingStore(base)
            one = store.copy(source, dest, Event())
            two = store.copy(source, dest, Event())
            self.assertEqual(one.name, "original (2).txt")
            self.assertEqual(two.name, "original (3).txt")
            one.write_text("edited", encoding="utf-8")
            with patch("find_app.staging.recycle", side_effect=lambda path: path.unlink()) as mocked:
                removed, skipped = store.clear(Event())
            mocked.assert_called_once_with(two)
            self.assertEqual((removed, len(skipped)), (1, 1))
            self.assertEqual(existing.read_text(encoding="utf-8"), "existing")
            self.assertEqual(source.read_text(encoding="utf-8"), "original")
            self.assertEqual(one.read_text(encoding="utf-8"), "edited")

    def test_clear_current_staging_folder_removes_actual_contents_and_keeps_other_folders(self):
        import shutil
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            stage, previous = base / "stage", base / "previous"
            source = base / "original.txt"
            source.write_text("keep", encoding="utf-8")
            store = StagingStore(base)
            copy = store.copy(source, stage, Event())
            copy.write_text("edited copy", encoding="utf-8")
            previous_copy = store.copy(source, previous, Event())
            manual = stage / "manual.txt"
            manual.touch()
            subdir = stage / "subfolder"
            subdir.mkdir()
            (subdir / "content.txt").touch()
            confirmed, entries = store.snapshot_directory(stage)
            def recycle(path):
                if path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink()
            with patch("find_app.staging.recycle", side_effect=recycle) as mocked:
                self.assertEqual(store.clear_directory(confirmed, entries, Event()), (3, []))
            self.assertEqual({call.args[0] for call in mocked.call_args_list}, {copy, manual, subdir})
            self.assertTrue(stage.is_dir())
            self.assertFalse(list(stage.iterdir()))
            self.assertTrue(source.is_file() and previous_copy.is_file())
            self.assertEqual([path for path, _ in store.entries()], [previous_copy])

    def test_explicit_schedule_cannot_restore_a_paused_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            parent = base / "docs"
            child = parent / "child"
            child.mkdir(parents=True)
            data = base / "settings"
            data.mkdir()
            Index(parent, data, explicit=True)
            Index(child, data, explicit=True)
            schedule = Schedule(data)
            plan = {"all": False, "paths": [str(parent), str(child)]}
            self.assertFalse(schedule.paths([plan], {canonical(parent): True}))
            self.assertEqual(schedule.paths([plan], {canonical(child): True}), [parent])
            self.assertEqual(schedule.paths([plan], {canonical(parent): True, canonical(child): False}), [child])


class WorkspaceWindowTest(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(str(error))
        self.root.withdraw()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.data = self.base / "data"
        self.data.mkdir()
        self.window = FindWindow(self.root, self.data)
        self.addCleanup(self.window.dispose)
        self.window.switch_mode(0)

    def test_staging_location_from_preferences_drives_new_copies(self):
        from find_app.embedding import load_settings
        from find_app.preferences import Preferences

        window = self.window
        self.root.deiconify()
        self.root.update()
        old = self.base / "original staging"
        old.mkdir()
        existing = old / "earlier.txt"
        existing.touch()
        window.settings.options["staging_directory"] = str(old)
        target = self.base / "new staging"
        dialog = Preferences(window)
        dialog.tabs.select(0)
        with patch("find_app.preferences.filedialog.askdirectory", return_value=str(target)):
            dialog.choose_staging()
        dialog.save()
        self.assertEqual(window.staging.directory, target)
        self.assertEqual(load_settings(self.data).options["staging_directory"], str(target))
        original = self.base / "new.txt"
        original.write_text("new copy", encoding="utf-8")
        window.staging.receive([original])
        window.worker.submit(lambda: None).result(timeout=5)
        window.process_events()
        self.assertEqual((target / original.name).read_text(encoding="utf-8"), "new copy")
        self.assertTrue(existing.is_file())

    def test_selected_directories_restore_browsing_and_search_across_roots(self):
        w = self.window
        parent = self.base / "Alpha"
        nested = parent / "Nested"
        nested.mkdir(parents=True)
        other = self.base / "Beta"
        other.mkdir()
        excluded = self.base / "Excluded"
        excluded.mkdir()
        paths = (parent / "z.txt", nested / "a.txt", other / "b.txt", excluded / "c.txt")
        for path in paths:
            path.write_text("work report", encoding="utf-8")
        for folder in (parent, other, excluded):
            index = Index(folder, self.data, explicit=True)
            update_folder(index, w.settings.profile, "", Event(), lambda _: None)
        w.activate(parent)
        w.worker.submit(lambda: None).result(timeout=5)
        w.process_events()
        nodes = {path: node for node, path in w.tree_paths.items()}
        w.tree.selection_set(nodes[other], nodes[nested], nodes[parent])
        w.tree_selected(None)
        self.assertEqual(w.search_folders, (parent, nested, other))
        self.assertEqual([w.absolute(item) for item in w.results], list(paths[:3]))
        w.query.set("report")
        w.search()
        w.worker.submit(lambda: None).result(timeout=5)
        w.process_events()
        self.assertTrue(w.has_searched)
        self.assertEqual([w.absolute(item) for item in w.results], list(paths[:3]))
        w.query.set("")
        self.assertFalse(w.has_searched)
        self.assertEqual([w.absolute(item) for item in w.results], list(paths[:3]))
        w.clear_search()
        self.assertEqual([w.absolute(item) for item in w.results], list(paths[:3]))

    def test_new_directory_and_refresh_show_files_before_indexing(self):
        w = self.window
        directory = self.base / "new folder"
        directory.mkdir()
        (directory / "unindexed.bin").touch()
        w.query.set("prior search text")
        with patch.object(w, "prepare") as prepare:
            w.activate(directory, auto_update=True)
            w.worker.submit(lambda: None).result(timeout=5)
            w.process_events()
            prepare.assert_called_once_with(local=True)
        self.assertEqual(w.query.get(), "")
        self.assertEqual([item.path for item in w.results], ["unindexed.bin"])
        (directory / "unindexed.bin").unlink()
        (directory / "new.txt").touch()
        subfolder = directory / "empty child"
        subfolder.mkdir()
        w.refresh_roots_button.invoke()
        w.worker.submit(lambda: None).result(timeout=5)
        w.process_events()
        self.assertEqual([item.path for item in w.results], ["empty child", "new.txt"])
        self.assertIn(subfolder, w.tree_paths.values())
        w.query.set("missing")
        w.search()
        w.worker.submit(lambda: None).result(timeout=5)
        w.process_events()
        self.assertFalse(w.results)
        w.clear_search()
        self.assertEqual([item.path for item in w.results], ["empty child", "new.txt"])

    def test_refresh_discovers_a_pdf_export_in_an_indexed_folder(self):
        from test_pdf_search import write_pdf
        w = self.window
        folder = self.base / "docs"
        folder.mkdir()
        (folder / "existing.txt").write_text("项目验收报告", encoding="utf-8")
        w.index = Index(folder, self.data, explicit=True)
        update_folder(w.index, w.settings.profile, "", Event(), lambda _: None)
        w.switch_mode(2)
        w.filename_folder = folder
        w.filename_browsing = w.index.browse()
        write_pdf(folder / "export.pdf", ["项 目 验 收 报 告"])
        w.refresh_roots_button.invoke()
        w.worker.submit(lambda: None).result(timeout=5)
        w.process_events()
        w.index_writer.submit(lambda: None).result(timeout=5)
        w.process_events()
        self.assertEqual({item.path for item in w.filename_browsing}, {"existing.txt", "export.pdf"})
        w.switch_mode(1)
        w.query.set("项目验收报告")
        w.search()
        w.worker.submit(lambda: None).result(timeout=5)
        w.process_events()
        self.assertEqual({Path(item.path).name for item in w.results}, {"export.pdf", "existing.txt"})

    def test_refresh_repairs_pdf_only_index_and_finds_word_with_same_name(self):
        from docx import Document
        from test_pdf_search import write_pdf
        w = self.window
        folder = self.base / "docs"
        folder.mkdir()
        write_pdf(folder / "manual.pdf", ["操作"])
        w.index = Index(folder, self.data, explicit=True)
        update_folder(w.index, w.settings.profile, "", Event(), lambda _: None)
        word = Document()
        word.add_paragraph("操作步骤")
        word.save(folder / "manual.docx")
        self.assertTrue(w.index.local_refresh_needed(w.index.browse()))
        self.assertEqual([r.path for r in w.index.search("操作", w.settings.profile, None, None)[0]],
                         ["manual.pdf"])
        w.settings.api_key = "unused"
        with patch("find_app.schedule.EmbeddingClient", side_effect=AssertionError("network")):
            w.refresh_roots_button.invoke()
            w.worker.submit(lambda: None).result(timeout=5)
            w.process_events()
            w.index_writer.submit(lambda: None).result(timeout=5)
            w.process_events()
        self.assertFalse(w.index.local_refresh_needed(w.index.browse()))
        w.switch_mode(1)
        w.query.set("操作")
        w.search()
        w.worker.submit(lambda: None).result(timeout=5)
        w.process_events()
        self.assertEqual({item.path for item in w.results}, {"manual.pdf", "manual.docx"})

    def test_index_update_leaves_search_and_staging_available(self):
        w = self.window
        source = self.base / "docs"
        source.mkdir()
        active = source / "active.txt"
        active.touch()
        unrelated = source / "other.txt"
        unrelated.write_text("work report", encoding="utf-8")
        w.index = Index(source, self.data, explicit=True)
        update_folder(w.index, w.settings.profile, "", Event(), lambda _: None)
        w.settings.options["staging_directory"] = str(self.base / "staging")
        running = Event()
        release = Event()

        def run(_data, _paths, _settings, _mode, stop, progress, *_, activity, on_oversized, markers=None):
            activity((active,))
            progress(Progress("embed", "", 1, 2))
            running.set()
            release.wait(5)
            self.assertTrue(stop.is_set())
            return ["已取消"], []

        with patch("main.run_batch", side_effect=run):
            w.prepare()
            try:
                self.assertTrue(running.wait(5))
                w.process_events()
                self.assertEqual(w.bar.grid_info()["row"], w.cancel_button.grid_info()["row"])
                self.assertFalse(w.busy)
                self.assertTrue(w.is_indexing_path(active))
                self.assertFalse(w.is_indexing_path(unrelated))
                w.query.set("report")
                w.search()
                w.worker.submit(lambda: None).result(timeout=5)
                w.process_events()
                self.assertEqual([item.path for item in w.results], [unrelated.name])
                w.staging.receive([unrelated])
                w.worker.submit(lambda: None).result(timeout=5)
                w.process_events()
                self.assertTrue((w.staging.directory / unrelated.name).is_file())
                self.assertTrue(w.progress_area.winfo_manager())
                w.cancel()
            finally:
                release.set()
                w.index_writer.submit(lambda: None).result(timeout=5)
                w.process_events()
        self.assertFalse(w.is_indexing_path(active))
        self.assertFalse(w.progress_area.winfo_manager())

    def test_whole_file_length_popup_identifies_the_file(self):
        w = self.window
        self.root.deiconify()
        self.root.update()
        path = str(self.base / "超长文档.txt")
        with patch("main.messagebox.showerror") as popup:
            w.events.put(("oversized_files", [(path, "向量模型拒绝超长输入（HTTP 400）")]))
            w.process_events()
        popup.assert_called_once()
        self.assertEqual(popup.call_args.args[0], "整文件向量化失败")
        self.assertIn(path, popup.call_args.args[1])

    def test_layout_and_pins(self):
        w = self.window
        self.root.deiconify()
        self.root.update()
        folder = self.base / "docs"
        folder.mkdir()
        for name in ("one.txt", "two.txt"):
            (folder / name).touch()
        w.index = Index(folder, self.data)
        w.roots = [folder]
        w.browsing = [Result(name, "", False, None, False) for name in ("one.txt", "two.txt")]
        w.reset_results()
        w.listing.select(0)
        w.toggle_pin(True)
        w.listing.select(1)
        w.toggle_pin()
        self.assertEqual(len(w.pins), 2)
        w.clear_search()
        self.assertEqual(list(w.pins), [folder / "one.txt"])
        self.root.update_idletasks()
        self.assertFalse(hasattr(w, "pinlist"))
        self.assertEqual(w.listing.canvas.itemcget(w.listing.rows[0][0], "fill"), "#fff3d6")
        w.column_checks["path"].set(False)
        w.apply_columns()
        self.assertNotIn("path", [column[0] for column in w.listing.columns])
        w.save_layout()
        w.toggle_preview()
        self.root.update()
        self.assertFalse(w.settings.layout["compact_preview"])
        w.reset_layout()
        self.assertEqual(w.settings.layout, {})
        self.assertTrue(w.column_checks["path"].get())

    def test_clear_directories_keeps_catalogue_and_vectors(self):
        w = self.window
        folder = self.base / "docs"
        folder.mkdir()
        (folder / "one.txt").write_text("local text", encoding="utf-8")
        w.index = index = Index(folder, self.data)
        w.roots = [folder]
        with closing(sqlite3.connect(index.db)) as db, db:
            db.execute("INSERT INTO vectors VALUES (?, ?, ?)", ("test", b"digest", b"vector"))
        w.clear_roots()
        self.assertFalse(w.tree.get_children())
        self.assertTrue(w.root_paused(folder))
        self.assertEqual(index.roots(), [folder])
        with closing(sqlite3.connect(index.db)) as db, db:
            self.assertEqual(db.execute("SELECT count(*) FROM vectors").fetchone()[0], 1)
        w.resume_root(folder)
        self.assertEqual(w.visible_roots(index.roots()), [folder])

    def test_pin_double_click_cancels_temporary_action(self):
        w = self.window
        self.root.deiconify()
        self.root.update()
        folder = self.base / "docs"
        folder.mkdir()
        (folder / "one.txt").touch()
        w.index = Index(folder, self.data)
        w.browsing = [Result("one.txt", "", False, None, False)]
        w.reset_results()
        click = SimpleNamespace(x_root=100, y_root=100)
        w.listing.pin_click(click, 0)
        self.assertIn(folder / "one.txt", w.temporary_pins)
        row = w.listing.rows[0][0]
        self.assertEqual(w.listing.canvas.itemcget(row, "fill"), "#eaf4ff")
        measured = w.listing.measured
        w.listing.pin_click(click, 0)
        self.assertIs(w.listing.measured, measured)
        self.assertFalse(w.temporary_pins)
        self.assertIn(folder / "one.txt", w.permanent_pins)

    def test_pin_updates_one_row_before_reordering(self):
        w = self.window
        self.root.deiconify()
        self.root.update()
        folder = self.base / "docs"
        folder.mkdir()
        for name in ("one.txt", "two.txt"):
            (folder / name).touch()
        w.index = Index(folder, self.data)
        w.browsing = [Result(name, "", False, None, False) for name in ("one.txt", "two.txt")]
        w.reset_results()
        view = w.listing
        with patch.object(view, "draw", wraps=view.draw) as draw:
            view.pin_click(SimpleNamespace(x_root=100, y_root=100), 1)
            self.assertIn(folder / "two.txt", w.temporary_pins)
            self.assertEqual([r.path for r in view.items], ["one.txt", "two.txt"])
            draw.assert_not_called()
            view.finish_pin_click()
            self.root.update_idletasks()
        self.assertEqual([r.path for r in view.items], ["two.txt", "one.txt"])

    def test_sidebar_actions_use_colored_icons(self):
        w = self.window
        self.assertTrue(w.choose_button.cget("image"))
        for button in (w.clear_roots_button, *w.staging.buttons):
            self.assertEqual(button.sidebar_image.width(), w.choose_button.sidebar_image.width())
            self.assertTrue(button.cget("image"))

    def test_remove_selected_directory_preserves_source_and_index(self):
        w = self.window
        parent = self.base / "docs"
        folder = parent / "removed"
        folder.mkdir(parents=True)
        example = folder / "details.txt"
        example.write_text("should stay", encoding="utf-8")
        Index(folder, self.data, explicit=True)
        w.index = Index(parent, self.data, explicit=True)
        w.roots = w.index.roots()
        w.refresh_tree()
        child = next(node for node in w.tree.get_children() if w.tree_paths[node] == folder)
        w.tree.selection_set(child)
        w.remove_root_button.invoke()
        self.assertEqual(example.read_text(encoding="utf-8"), "should stay")
        self.assertIn(folder, w.index.roots())
        self.assertTrue(w.root_paused(folder))
        self.assertNotIn(folder, w.tree_paths.values())
        w.resume_root(folder)
        w.roots = w.visible_roots(w.index.roots())
        w.refresh_tree()
        self.assertIn(folder, w.tree_paths.values())

    def test_remove_selected_stage_copy_preserves_source(self):
        w = self.window
        source = self.base / "note.txt"
        source.write_text("keep me", encoding="utf-8")
        copy = w.staging.store.copy(source, self.base / "stage", Event())
        w.staging.refresh()
        node = next(node for node, path in w.staging.paths.items() if path == copy)
        w.staging.tree.selection_set(node)
        with patch("find_app.staging.messagebox.askokcancel", return_value=True), \
             patch("find_app.staging.recycle", side_effect=lambda path: path.unlink()) as recycle:
            w.staging.buttons[2].invoke()
            self.assertFalse(w.progress_area.winfo_manager())
            w.worker.submit(lambda: None).result(timeout=5)
            w.process_events()
            recycle.assert_called_once_with(copy)
        self.assertFalse(copy.is_file())
        self.assertTrue(source.is_file())
        self.assertFalse(w.staging.store.entries())
        self.assertNotIn(copy, w.staging.paths.values())

    def test_clearing_staging_uses_no_progress_area(self):
        w = self.window
        directory = self.base / "staging"
        directory.mkdir()
        (directory / "manual.txt").touch()
        w.settings.options["staging_directory"] = str(directory)
        with patch("find_app.staging.messagebox.askokcancel", return_value=True), \
             patch("find_app.staging.recycle", side_effect=lambda path: path.unlink()):
            w.staging.buttons[3].invoke()
            self.assertTrue(w.busy)
            self.assertFalse(w.progress_area.winfo_manager())
            w.worker.submit(lambda: None).result(timeout=5)
            w.process_events()
        self.assertEqual(list(directory.iterdir()), [])
        self.assertEqual(w.status.get(), "已回收 1 项")

    def test_delayed_shell_delete_refreshes_tree_and_catalogue(self):
        w = self.window
        folder = self.base / "removed"
        folder.mkdir()
        w.index = Index(folder, self.data, explicit=True)
        w.roots = [folder]
        w.settings.directory = str(folder)
        w.refresh_tree()
        w.watch_shell_path(folder, w.check_path, 2)
        self.root.after(60, folder.rmdir)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and w.index is not None:
            self.root.update()
            time.sleep(.01)
        self.assertIsNone(w.index)
        self.assertFalse(w.tree_paths)
        self.assertEqual(w.settings.directory, "")
        with closing(sqlite3.connect(self.data / "library-v2.sqlite")) as db:
            self.assertFalse(db.execute("SELECT path FROM roots").fetchall())

    def test_horizontal_drag_keeps_scrollbar_and_title_still_until_release(self):
        w = self.window
        self.root.deiconify()
        self.root.update()
        w.toggle_preview()
        self.root.update()
        header = w.pane_headers[-1][0]
        original = w.left.winfo_width(), w.right.winfo_width(), header.winfo_rootx()
        x, y = w.panes.sash_coord(0)
        w.panes.event_generate("<ButtonPress-1>", x=x+2, y=y+2)
        w.panes.event_generate("<B1-Motion>", x=x+90, y=y+2)
        self.root.update_idletasks()
        self.assertEqual((w.left.winfo_width(), w.right.winfo_width(), header.winfo_rootx()), original)
        w.panes.event_generate("<ButtonRelease-1>", x=x+90, y=y+2)
        self.root.update()
        self.assertGreater(w.left.winfo_width(), original[0])
        self.assertEqual((w.right.winfo_width(), header.winfo_rootx()), original[1:])

    def test_result_ctrl_toggle_and_shift_range_across_pages(self):
        from main import PAGE_SIZE
        w = self.window
        self.root.deiconify()
        self.root.update()
        folder = self.base / "docs"
        folder.mkdir()
        w.index = Index(folder, self.data)
        w.browsing = [Result(f"{i}.txt", "", False, None, False) for i in range(PAGE_SIZE+8)]
        w.reset_results()
        view = w.listing
        with patch.object(view, "hit"), patch.object(view, "show_pane") as show_pane:
            def click(i, state):
                view.hit.return_value = (i, "file")
                event = SimpleNamespace(x=10, y=view.height*i+2, state=state)
                view.press(event)
                view.release(event)
            click(0, 4)
            click(2, 4)
            self.assertEqual(view.selection, {0, 2})
            click(2, 4)
            self.assertEqual(view.selection, {0})
            click(PAGE_SIZE-2, 4)
            w.change_page(1)
            click(2, 1)
            self.assertEqual(view.selection, set(range(PAGE_SIZE-2, PAGE_SIZE+3)))
            self.assertEqual([item.path for item in view.selected_items],
                             [f"{i}.txt" for i in range(PAGE_SIZE-2, PAGE_SIZE+3)])
            show_pane.assert_called()
            w.copy_path(True)
            self.assertEqual(self.root.clipboard_get().splitlines(), [r.path for r in view.selected_items])

    def test_preview_navigation_keeps_all_highlights(self):
        from find_app.preview import Preview
        w = self.window
        self.root.deiconify()
        self.root.update()
        w.toggle_preview()
        text = "😀先付款，再付款。语义段落"
        left, right = text.index("语义"), len(text)
        matches = tuple((i, i+2) for i in (text.index("付款"), text.rindex("付款")))
        w.fill_preview(Preview(text, matches, blocks=((left, right),)), Event())
        w.jump_match(1)
        self.assertEqual(w.match_position.value.get(), "2")
        self.assertEqual(w.match_position.maximum.cget("text"), "/ 3")
        self.assertEqual(w.preview.get("current_match.first", "current_match.last"), "付款")
        w.jump_match(1)
        self.assertEqual(w.preview.get("current_match.first", "current_match.last"), "语义段落")
        self.assertEqual(str(w.match_next.cget("state")), "disabled")
        w.jump_match(-1)
        self.assertEqual(w.match_position.value.get(), "2")
        self.assertEqual(len(w.preview.tag_ranges("match")), 4)
        self.assertEqual(len(w.preview.tag_ranges("block")), 2)

    def test_sidebar_multi_select_removes_only_selected_items(self):
        w = self.window
        dirs = [self.base / f"dir{i}" for i in range(3)]
        for folder in dirs:
            folder.mkdir()
            Index(folder, self.data, explicit=True)
        w.index = Index(dirs[2], self.data)
        w.roots = w.index.roots()
        w.refresh_tree()
        self.assertEqual(str(w.tree.cget("selectmode")), "extended")
        w.tree.selection_set(tuple(node for node in w.tree.get_children() if w.tree_paths[node] in dirs[:2]))
        w.remove_selected_root()
        self.assertEqual(w.roots, dirs[2:])
        self.assertTrue(all(folder.is_dir() for folder in dirs))
        originals = [self.base / f"{i}.txt" for i in range(3)]
        copies = []
        for original in originals:
            original.write_text(original.name, encoding="utf-8")
            copies.append(w.staging.store.copy(original, self.base / "stage", Event()))
        w.staging.refresh()
        self.assertEqual(str(w.staging.tree.cget("selectmode")), "extended")
        w.staging.tree.selection_set(tuple(node for node, path in w.staging.paths.items() if path in copies[:2]))
        with patch("find_app.staging.messagebox.askokcancel", return_value=True), \
             patch("find_app.staging.recycle", side_effect=lambda path: path.unlink()):
            w.staging.remove_selected()
            w.worker.submit(lambda: None).result(timeout=5)
            w.process_events()
        self.assertEqual(list(w.staging.paths.values()), copies[2:])
        self.assertEqual([path.exists() for path in copies], [False, False, True])
        self.assertTrue(all(path.exists() for path in originals))

    def test_preview_resize_and_cursor_reset(self):
        w = self.window
        self.root.deiconify()
        self.root.update()
        w.toggle_preview()
        self.root.update()
        width = sum(column[3] for column in w.listing.columns)
        sash = len(w.panes.panes()) - 2
        x, y = w.panes.sash_coord(sash)
        self.drag_sash(w.panes, sash, -130, 0)
        self.root.update()
        self.assertLess(sum(column[3] for column in w.listing.columns), width)
        x, y = w.panes.sash_coord(sash)
        w.panes.event_generate("<Motion>", x=x+2, y=12)
        self.assertEqual(str(w.panes.cget("cursor")), "sb_h_double_arrow")
        w.panes.event_generate("<Leave>")
        self.assertEqual(str(w.panes.cget("cursor")), "arrow")
        header = w.listing.header
        key, label, left, size = w.listing.columns[0]
        w.listing.cursor(SimpleNamespace(x=left+size))
        self.assertEqual(str(header.cget("cursor")), "sb_h_double_arrow")
        header.event_generate("<Leave>")
        self.assertEqual(str(header.cget("cursor")), "arrow")

    def drag_sash(self, panes, i, dx, dy):
        x, y = panes.sash_coord(i)
        x += 2
        y += 2
        for event, left, top in (("<ButtonPress-1>", x, y),
                                 ("<B1-Motion>", x+dx, y+dy), ("<ButtonRelease-1>", x+dx, y+dy)):
            panes.event_generate(event, x=left, y=top)
            self.root.update_idletasks()

    def test_search_and_staging_splitters_and_full_fold(self):
        w = self.window
        self.root.deiconify()
        self.root.update()
        left, stage = w.left.winfo_width(), w.staging.frame.winfo_height()
        self.drag_sash(w.panes, 0, 65, 0)
        self.assertGreater(w.left.winfo_width(), left)
        self.drag_sash(w.left_split, 0, 0, -45)
        self.assertGreater(w.staging.frame.winfo_height(), stage)
        resized = w.staging.frame.winfo_height()
        w.staging.fold()
        self.root.update_idletasks()
        self.assertFalse(w.staging.body.winfo_ismapped())
        self.assertEqual(w.staging.frame.winfo_height(), w.staging.header.winfo_height() + 4)
        self.assertEqual(int(w.left_split.cget("sashwidth")), 0)
        self.assertTrue(w.tree_scroll.winfo_ismapped())
        w.staging.fold()
        self.root.update_idletasks()
        self.assertTrue(w.staging.body.winfo_ismapped())
        self.assertEqual(w.staging.frame.winfo_height(), resized)

    def test_staging_copy_uses_no_progress_area(self):
        w = self.window
        source = self.base / "file.txt"
        source.write_text("quiet", encoding="utf-8")
        w.settings.options["staging_directory"] = str(self.base / "staging")
        with patch.object(w, "submit", wraps=w.submit) as submit, patch.object(w, "progress") as progress:
            w.staging.receive([source])
            submit.assert_called_once()
            self.assertFalse(w.progress_area.winfo_manager())
            w.worker.submit(lambda: None).result(timeout=5)
            w.process_events()
            self.assertFalse(progress.called)
            self.assertTrue((self.base / "staging" / source.name).is_file())

    @unittest.skipUnless(os.name == "nt", "Windows Shell WM_DROPFILES")
    def test_native_shell_folder_drop_on_search_tree(self):
        folder = self.base / "目录"
        folder.mkdir()
        self.root.deiconify()
        self.root.update_idletasks()

        class DropFiles(ctypes.Structure):
            _fields_ = [("offset", wintypes.DWORD), ("point", wintypes.POINT),
                        ("nonclient", wintypes.BOOL), ("wide", wintypes.BOOL)]

        payload = bytes(DropFiles(ctypes.sizeof(DropFiles), wintypes.POINT(3, 3), False, True))
        payload += (str(folder)+"\0\0").encode("utf-16-le")
        kernel, user = windows.kernel, windows.user
        kernel.GlobalAlloc.argtypes = (wintypes.UINT, ctypes.c_size_t)
        kernel.GlobalAlloc.restype = ctypes.c_void_p
        kernel.GlobalLock.argtypes = (ctypes.c_void_p,)
        kernel.GlobalLock.restype = ctypes.c_void_p
        kernel.GlobalUnlock.argtypes = (ctypes.c_void_p,)
        user.SendMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        handle = kernel.GlobalAlloc(0x42, len(payload))
        address = kernel.GlobalLock(handle)
        ctypes.memmove(address, payload, len(payload))
        kernel.GlobalUnlock(handle)
        target = self.window.file_drop
        self.assertIn(self.window.tree.winfo_id(), target.windows)
        with patch.object(self.window, "activate") as activate:
            user.SendMessageW(self.window.tree.winfo_id(), target.message, handle, 0)
            activate.assert_not_called()
            target.drain(self.window.receive_file_drop)
            activate.assert_called_once_with(folder, auto_update=True, local=True)
