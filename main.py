import os
import re
import sqlite3
import sys
import time
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Empty, Queue
from threading import Event
from tkinter import filedialog, messagebox, ttk

from find_app.desktop import choose_application, launch, center, shell_icon
from find_app.toolbar import Toolbar, icon_button, sidebar_icon
from find_app.embedding import (Cancelled, EmbeddingClient, Settings, data_directory,
                                load_settings, save_settings)
from find_app.index import Index
from find_app.library import browse_directory, canonical
from find_app.preview import Preview, read_preview, locate_preview
from find_app.media import Player, is_image
from find_app.ranking import Result
from bisect import bisect_left
from dataclasses import dataclass, replace
from find_app import windows, expressions, everything
from find_app.actions import WindowActions
from find_app.application import Application
from find_app.schedule import run_batch, roots
from find_app.staging import StagingPane
from find_app.filedrop import FileDropReceiver, clipboard_paths, copy_files, copy_to_clipboard, drag
from find_app.drag_feedback import DragFeedback
from find_app.i18n import read_language, set_language, tr
from find_app.docx_preview import DocumentCache, apply_formatting, clear_formatting, resize_layout
from find_app.pdf_view import PdfView
from find_app.views import (BACKGROUND, FAMILY, FONT, INK, LINE, MUTED,
                            WHITE, COLUMN_LABELS, PositionEntry, ResultList, format_time)

PAGE_SIZE = 100
FILENAME_DEBOUNCE_MS = 220


@dataclass
class FilenameSearchReturn:
    entry: Path
    query: str
    results: list
    page: int
    order: tuple
    parent: Path | None
    browsing: list | None
    status: str
    summary: str


class FindWindow(WindowActions):
    def __init__(self, root, data, app=None, directory=None, local=False):
        self.app = app
        self.disposed = False
        self.generation = self.dpi = self.next_dpi_check = 0
        self.searching = self.needs_refresh = False
        self.temporary_pins = {}
        self.permanent_pins = {}
        self.keyword_only, self.name_only = False, True
        self.filename_folder = None
        self.filename_browsing = None
        self.filename_return = None
        self.restoring_filename_search = False
        self.previous_directory_mode = 0
        self.filename_timer = None
        self.preview_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="preview")
        self.docx_cache = DocumentCache()
        self.preview_poll = None
        self.preview_stop = Event()
        self.preview_timer = None
        self.preview_matches = ()
        self.preview_match = None
        self.player = None
        self.raw_regex = tk.BooleanVar(value=False)
        self.root, self.data = root, data
        self.drag_feedback = DragFeedback(root)
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.index_writer = app.writer if app else ThreadPoolExecutor(max_workers=1, thread_name_prefix="FindIndex")
        self.update_stop = None
        self.indexing_paths = ()
        self.events = Queue()
        self.stop = Event()
        self.search_wait = None
        self.index = None
        self.results = []
        self.all_results = []
        self.browsing = []
        self.issues = []
        self.oversized_files = {}
        self.page = 0
        self.busy = self.has_searched = self.has_vectors = False
        self.last_query = ""
        self.last_expression = None
        self.roots = []
        self.tree_paths = {}
        self.tree_synced = ()
        self.search_folders = ()
        self.source = tk.StringVar(value="全部")
        self.status = tk.StringVar(value=tr("输入文件名即可检索"))
        try:
            self.settings = app.settings if app else load_settings(data)
        except (OSError, ValueError, TypeError):
            self.settings = Settings()
            self.status.set("未能读取保存的设置，请重新配置。")
        self.settings.options.pop("dark_mode", None)
        self.build_layout()
        self.query_trace = self.query.trace_add("write", self.query_changed)
        self.file_drop = FileDropReceiver(root, self.tree, self.staging.frame, self.staging.tree)
        self.menus()
        self.configure_preview_colors()
        self.set_busy(False)
        self.filter_results()
        self.poll_id = root.after(40, self.poll)
        self.load_permanent_pins()
        available = self.visible_roots(roots(data))
        if not directory and self.settings.directory:
            last = Path(self.settings.directory)
            if any(last.is_relative_to(path) for path in available) and not self.root_paused(last):
                directory = last
        if directory or available:
            self.activate(directory or available[0], local=local, show_files=local)
        elif self.pins:
            self.render()

    def receive_file_drop(self, paths, x, y):
        if self.busy:
            self.status.set("请等待当前操作完成后再拖入。")
            return
        if self.staging.contains(x, y):
            files = [path for path in paths if path.is_absolute() and path.is_file()]
            if files:
                self.staging.receive(files)
                return
        self.open_dropped_folders(paths)

    def accept_dropped_folder(self, path):
        return not self.busy and path.is_absolute() and path.is_dir()

    def open_dropped_folders(self, paths):
        if self.busy:
            return
        paths = [path for path in paths if self.accept_dropped_folder(path)]
        if paths:
            if self.name_only:
                self.query.set("")
                self.switch_mode(self.previous_directory_mode, repeat=False)
            self.activate(paths[0], auto_update=True, local=True)
            if self.app:
                for path in paths[1:]:
                    self.app.create(path, local=True)

    def build_layout(self):
        root = self.root
        layout = self.settings.layout
        root.title("MFind")
        width = min(root.winfo_screenwidth(), layout.get("width", 1210))
        height = min(root.winfo_screenheight(), layout.get("height", 754))
        root.geometry(f"{width}x{height}")
        self.normal_size = layout.get("width", 1210), layout.get("height", 754)
        root.bind("<Configure>", self.remember_window_size, add="+")
        root.minsize(640, 340)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(2, weight=1)
        root.configure(bg=BACKGROUND, cursor="arrow")
        if layout.get("maximized"):
            root.state("zoomed") if os.name == "nt" else root.attributes("-zoomed", True)
        root.option_add("*Font", FONT)
        style = ttk.Style(root)
        style.theme_use("vista" if "vista" in style.theme_names() else "clam")
        style.configure(".", font=FONT, foreground=INK)
        style.configure("TButton", padding=(8, 4))
        style.configure("TEntry", padding=6)
        style.configure("Muted.TLabel", foreground=MUTED, font=(FAMILY, 9))
        style.configure("Section.TLabel", foreground=INK, font=(FAMILY, 11, "bold"))
        style.configure("Treeview", font=FONT, rowheight=21, background=WHITE,
                        fieldbackground=WHITE, borderwidth=0)
        style.map("Treeview", background=[("selected", "#dcecf9")], foreground=[("selected", "#144c77")])

        self.toolbar = Toolbar(self)
        self.address_check = tk.BooleanVar(value=layout.get("address_visible", False))
        self.toggle_address()

        self.panes = panels = tk.PanedWindow(root, orient="horizontal", sashwidth=8, sashrelief="flat", cursor="arrow",
                                            background="#edf0f3", borderwidth=0, showhandle=False)
        panels.grid(row=2, column=0, sticky="nsew")
        windows.bind_sash_cursor(panels, defer_resize=True)
        left = tk.Frame(panels, bg=WHITE, cursor="arrow")
        left.columnconfigure(0, weight=1)
        left.rowconfigure(1, weight=1)
        panels.add(left, width=layout.get("left", 213), minsize=160, stretch="never")
        self.left = left
        self.pane_headers = []
        def pane_header(parent, title, close):
            header = tk.Frame(parent, height=24, bg=WHITE)
            header.grid(row=0, column=0, columnspan=2, sticky="ew")
            header.grid_propagate(False)
            header.columnconfigure(0, weight=1)
            header.rowconfigure(0, weight=1)
            tk.Label(header, text=title, fg=INK, bg=WHITE, font=FONT, bd=0).grid(
                row=0, column=0, sticky="w", padx=5)
            button = icon_button(header, "\ue711", "×", "关闭" + title, close)
            button.grid(row=0, column=1, sticky="nsew")
            header.columnconfigure(1, minsize=24)
            sidebar_icon(button, "close")
            self.pane_headers.append((header, button))
            return button
        self.close_tree_button = pane_header(left, tr("搜索目录"), self.toggle_tree)
        search_header = self.close_tree_button.master
        self.choose_button = icon_button(search_header, "\ue8f4", "＋", tr("添加搜索文件夹…"), self.select)
        self.refresh_roots_button = icon_button(search_header, "\ue72c", "↻", tr("刷新目录和文件列表"), self.reload_directories)
        self.clear_roots_button = icon_button(search_header, "\ue74d", "⌫", tr("清空搜索目录"), self.clear_roots)
        self.remove_root_button = icon_button(search_header, "\ue738", "−", tr("移除选中的搜索目录"), self.remove_selected_root)
        for column, button in enumerate((self.choose_button, self.refresh_roots_button, self.remove_root_button,
                                         self.clear_roots_button, self.close_tree_button), 1):
            search_header.columnconfigure(column, minsize=24)
            button.grid(row=0, column=column, sticky="nsew")
        self.scale_sidebar_buttons(1)
        self.left_split = tk.PanedWindow(left, orient="vertical", sashwidth=8, borderwidth=0,
                                        bg="#edf0f3", cursor="arrow")
        self.left_split.grid(row=1, column=0, columnspan=2, sticky="nsew")
        windows.bind_sash_cursor(self.left_split)
        self.tree_area = tree_area = tk.Frame(self.left_split, bg=WHITE, cursor="arrow",
                                             highlightbackground=WHITE, highlightcolor=WHITE, highlightthickness=2)
        tree_area.columnconfigure(0, weight=1)
        tree_area.rowconfigure(1, weight=1)
        self.left_split.add(tree_area, minsize=55, stretch="always")
        self.folder_icon = shell_icon("", True)
        self.tree_style = f"Find{id(self)}.Treeview"
        style.configure(self.tree_style + ".Item", padding=0)
        style.configure(self.tree_style, indent="11p")
        self.tree = ttk.Treeview(tree_area, show="tree", selectmode="extended", style=self.tree_style, cursor="arrow")
        self.tree.column("#0", width=140, minwidth=75, stretch=True)
        self.tree.grid(row=1, column=0, sticky="nsew")
        self.tree_scroll = ttk.Scrollbar(tree_area, orient="vertical", command=self.tree.yview)
        self.tree_scroll.grid(row=1, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=self.tree_scroll.set)
        self.tree.bind("<<TreeviewOpen>>", self.expand_tree)
        self.tree.bind("<<TreeviewSelect>>", self.tree_selected)
        self.tree.bind("<ButtonRelease-1>", self.tree_clicked)
        tree_area.bind("<ButtonRelease-1>", lambda _: (
            self.clear_filename_browse() if self.name_only and (not self.busy or self.searching) else None))
        self.tree.bind("<Button-3>", self.tree_menu)

        self.staging = StagingPane(self, self.left_split, layout)
        self.left_width = layout.get("left",213)
        self.left_visible = layout.get("tree", True)
        if not self.left_visible:
            panels.forget(self.left)
        self.middle = middle = tk.Frame(panels, bg=WHITE, cursor="arrow")
        panels.add(middle, minsize=240, stretch="always")
        middle.columnconfigure(0, weight=1)
        middle.rowconfigure(3, weight=1)
        self.listing = ResultList(middle, self.preview_selection, self.open_selected,
                                  self.context_menu, self.sort, self.show_right, self.move_result)
        self.active_list = self.listing
        self.listing.pin = lambda item: self.toggle_pin(item=item, refresh=False)
        self.listing.pin_strong = lambda item: self.toggle_pin(True, item, refresh=False)
        self.listing.pin_reorder = lambda: self.render(pins_changed=True)
        self.listing.all_items = lambda: self.displayed_results[:400] if self.name_only else self.displayed_results
        self.listing.selection_source = lambda: self.displayed_results
        self.listing.canvas.bind("<Left>", self.hide_preview)
        self.listing.drag_update = self.drag_result
        self.listing.pin_level = self.pin_level
        self.displayed_results = []
        self.listing.widths = dict(layout.get("columns", {})) if layout.get("version") == 2 else {}
        self.column_checks = {key: tk.BooleanVar(value=key in layout.get("visible_columns", COLUMN_LABELS) or key == "name")
                              for key in COLUMN_LABELS}
        self.listing.visible = {key for key, var in self.column_checks.items() if var.get()}
        self.listing.header.grid(row=1, column=0, sticky="ew")
        canvas = self.listing.canvas
        for widget in (canvas, self.tree, self.staging.tree):
            widget.bind("<Control-c>", self.copy_selection)
            widget.bind("<Control-v>", self.paste_selection)
        canvas.bind("<Alt-Up>", lambda _: self.up_from_folder())
        canvas.bind("<BackSpace>", lambda _: self.up_from_folder() if self.name_only else None)
        canvas.grid(row=3, column=0, sticky="nsew")
        vertical = ttk.Scrollbar(middle, orient="vertical", command=canvas.yview)
        vertical.grid(row=3, column=1, sticky="ns")
        horizontal = self.result_scroll = ttk.Scrollbar(middle, orient="horizontal", command=self.listing.xview)
        horizontal.grid(row=4, column=0, sticky="ew")

        def scroll_x(first, last):
            horizontal.set(first, last)
            if float(first) <= 0 and float(last) >= 1:
                horizontal.grid_remove()
            else:
                horizontal.grid()

        canvas.configure(yscrollcommand=vertical.set, xscrollcommand=scroll_x)
        self.right = right = tk.Frame(panels, bg=WHITE, cursor="arrow")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(4, weight=1)
        self.preview_width = layout.get("right", 310)
        self.preview_visible = layout.get("compact_preview", False)
        self.full_paths = tk.BooleanVar(value=layout.get("full_paths", True))
        self.tree_check = tk.BooleanVar(value=self.left_visible)
        self.preview_check = tk.BooleanVar(value=self.preview_visible)
        if self.preview_visible:
            panels.add(right, width=self.preview_width, minsize=225, stretch="never")
        pane_header(right, tr("文件预览"), self.toggle_preview)
        self.preview_title = tk.Label(right, text="", fg=INK, bg=WHITE, justify="left", anchor="w",
                                      font=(FAMILY, 9, "bold"))
        self.preview_title.grid(row=1, column=0, columnspan=2, sticky="ew", padx=16, pady=(8, 4))
        self.preview_info = tk.Label(right, text="", bg=WHITE, fg=MUTED, font=(FAMILY, 9),
                                     anchor="w", justify="left")
        self.preview_info.grid(row=2, column=0, columnspan=2, sticky="ew", padx=16, pady=(0, 14))
        self.preview_wrap = None
        right.bind("<Configure>", self.resize_preview)
        tk.Frame(right, height=1, bg=LINE).grid(row=3, column=0, columnspan=2, sticky="ew", padx=16)
        self.preview = tk.Text(right, width=1, height=1, wrap="char", relief="flat", padx=16, pady=12,
                               bg=WHITE, fg=INK, font=FONT, spacing2=5, spacing3=6, state="disabled",
                               selectbackground="#bdd7ff", selectforeground=INK)
        self.preview.grid(row=4, column=0, sticky="nsew")
        self.preview.bind("<<Selection>>", self.update_preview_selection_colors)
        self.preview.bind("<Configure>", lambda event: resize_layout(self.preview, event.width))
        scroll = ttk.Scrollbar(right, command=self.preview.yview)
        scroll.grid(row=4, column=1, sticky="ns")
        self.preview.configure(yscrollcommand=scroll.set)
        self.pdf_view = PdfView(right, self.preview_pool, self.pdf_error)
        self.pdf_view.grid(row=4, column=0, columnspan=2, sticky="nsew")
        self.pdf_view.grid_remove()
        self.image_view = tk.Label(right, bg=WHITE, bd=0, width=1, height=1)
        self.image_view.bind("<Configure>", self.resize_image)
        self.match_bar = ttk.Frame(right, padding=(6, 3))
        self.match_bar.grid(row=5, column=0, columnspan=2, sticky="ew")
        self.match_bar.columnconfigure(1, weight=1)
        self.match_previous = ttk.Button(self.match_bar, text=tr("上一个"), width=7,
                                         command=lambda: self.jump_match(-1))
        self.match_previous.grid(row=0, column=0)
        self.match_position = PositionEntry(self.match_bar, self.go_to_match)
        self.match_position.grid(row=0, column=1, padx=4)
        self.match_next = ttk.Button(self.match_bar, text=tr("下一个"), width=7, command=lambda: self.jump_match(1))
        self.match_next.grid(row=0, column=2)
        self.match_bar.grid_remove()
        self.caption_button = ttk.Button(right, text=tr("查看图片描述"), command=self.show_caption)
        self.caption_button.grid(row=6, columnspan=2, sticky="ew", padx=8, pady=5)
        self.caption_button.grid_remove()
        self.progress_area = ttk.Frame(root, padding=(14, 8))
        self.progress_area.grid(row=3, column=0, sticky="ew")
        self.progress_area.columnconfigure(0, weight=1)
        self.progress_text = tk.StringVar()
        ttk.Label(self.progress_area, textvariable=self.progress_text, width=1).grid(
            row=0, column=0, columnspan=2, sticky="ew", pady=(0, 5))
        self.bar = ttk.Progressbar(self.progress_area)
        self.bar.grid(row=1, column=0, sticky="ew")
        self.cancel_button = ttk.Button(self.progress_area, text=tr("取消更新"), command=self.cancel)
        self.cancel_button.grid(row=1, column=1, padx=(12, 0))
        self.progress_area.grid_remove()
        footer = ttk.Frame(root, padding=(6, 2))
        footer.grid(row=4, column=0, sticky="ew")
        footer.columnconfigure(1, weight=1)
        self.summary = tk.StringVar()
        ttk.Label(footer, textvariable=self.summary, style="Muted.TLabel").grid(row=0, column=0, padx=(0, 14))
        ttk.Label(footer, textvariable=self.status, width=1, style="Muted.TLabel").grid(
            row=0, column=1, sticky="ew")
        self.details_button = ttk.Button(footer, text=tr("跳过详情"), command=self.show_issues)
        self.details_button.grid(row=0, column=2)
        self.details_button.grid_remove()
        self.previous = ttk.Button(footer, text=tr("上一页"), width=6, command=lambda: self.change_page(-1))
        self.previous.grid(row=0, column=3)
        self.page_position = PositionEntry(footer, self.go_to_page)
        self.page_position.grid(row=0, column=4, padx=6)
        self.next = ttk.Button(footer, text=tr("下一页"), width=6, command=lambda: self.change_page(1))
        self.next.grid(row=0, column=5)
        if self.app:
            ttk.Label(footer, textvariable=self.app.notice, style="Muted.TLabel").grid(row=0,column=6,padx=6)

    def configure_preview_colors(self):
        palette = {"block": ("#ddecfd", "#102e50"), "match": ("#ffe499", "#593800"),
                   "current_match": ("#ffb86d", "#492a13")}
        selection = self.preview.winfo_rgb(self.preview.cget("selectbackground"))
        self.preview_selection_colors = {}
        for tag, (background, foreground) in palette.items():
            self.preview.tag_configure(tag, background=background, foreground=foreground)
            base = self.preview.winfo_rgb(background)
            blend = "#" + "".join(f"{round((original*.45 + selected*.55)/257):02x}"
                                  for original, selected in zip(base, selection))
            self.preview_selection_colors[tag] = blend
            self.preview.tag_configure(f"selected_{tag}", background=blend, foreground=INK)
            self.preview.tag_raise(f"selected_{tag}")
        self.preview.tag_raise("sel", "current_match")

    def toggle_preview(self):
        if self.preview_visible:
            self.active_list.cancel_click()
            self.preview_width = self.right.winfo_width()
            self.panes.forget(self.right)
        else:
            self.panes.add(self.right, width=self.preview_width, minsize=225, stretch="never")
        self.preview_visible = not self.preview_visible
        self.preview_check.set(self.preview_visible)
        self.preview_selection()

    def resize_preview(self, event):
        wrap = max(140, event.width - 36)
        if wrap != self.preview_wrap:
            self.preview_wrap = wrap
            for widget in (self.preview_title, self.preview_info):
                widget.configure(wraplength=wrap)

    def focus_search(self, _event=None):
        self.search_entry.focus_set()
        self.search_entry.selection_range(0, "end")
        return "break"

    def cancel_filename_timer(self):
        if self.filename_timer is not None:
            self.root.after_cancel(self.filename_timer)
            self.filename_timer = None

    def query_changed(self, *_):
        self.cancel_filename_timer()
        if self.disposed or self.restoring_filename_search:
            return
        query = self.query.get().strip()
        command = expressions.mode_command(query)
        self.toolbar.update_modes(command)
        if command is not None:
            if self.searching:
                self.invalidate_search()
                self.reset_results()
            self.status.set("选择搜索模式，按 Tab 补全，按 Enter 确认")
            return
        if not query:
            if self.has_searched or self.searching:
                self.invalidate_search()
                self.reset_results()
                self.status.set("输入文件名即可检索" if self.name_only else "已清空搜索")
            return
        if not self.name_only:
            return
        if self.searching:
            self.invalidate_search()
        self.filename_timer = self.root.after(FILENAME_DEBOUNCE_MS, self.run_filename_search)

    def run_filename_search(self):
        self.filename_timer = None
        query = self.query.get().strip()
        if self.disposed or not self.name_only or not query or expressions.mode_command(query) is not None:
            return
        if self.busy:
            self.filename_timer = self.root.after(FILENAME_DEBOUNCE_MS, self.run_filename_search)
        else:
            self.search(live=True)

    def invalidate_search(self):
        self.generation += 1
        if self.searching:
            self.stop.set()
            self.searching = False
            self.set_busy(False)

    def clear_search(self):
        self.invalidate_search()
        self.temporary_pins.clear()
        self.reset_results()
        self.query.set("")
        self.status.set(tr("已清空搜索"))
        self.focus_search()

    def set_busy(self, busy):
        self.busy = busy
        if not busy:
            self.close_search_wait()
        for button in (self.choose_button, self.refresh_roots_button, self.remove_root_button, self.clear_roots_button):
            button.configure(state="disabled" if busy else "normal")
        for button in (self.search_button,):
            button.configure(state="disabled" if busy or (self.index is None and not self.name_only) else "normal")
        self.tree.state(["disabled" if busy else "!disabled"])
        self.update_parent_button()

    def show_progress(self, event):
        if event and event.phase == "embed" and event.total:
            self.bar.stop()
            self.bar.configure(mode="determinate", maximum=event.total, value=event.done)
            rate = event.done / max(.001, event.seconds)
            estimate = f"  ·  {rate:.1f} 块/秒  ·  预计剩余 {round((event.total-event.done)/rate)} 秒" if rate else ""
            self.progress_text.set(f"正在生成向量   {event.done:,} / {event.total:,} 块   "
                                   f"{event.done/event.total:.1%}  ·  已复用 {event.reused:,} 块{estimate}")
        else:
            if str(self.bar.cget("mode")) != "indeterminate":
                self.bar.configure(mode="indeterminate", maximum=100)
                self.bar.start(14)
            self.progress_text.set(event.message if event else self.status.get())

    def show_search_wait(self, token):
        if token != self.generation or not self.searching or self.search_wait or not self.root.winfo_viewable():
            return
        dialog = self.search_wait = tk.Toplevel(self.root)
        dialog.withdraw()
        dialog.transient(self.root)
        dialog.title(tr("正在进行向量搜索"))
        dialog.resizable(False, False)
        dialog.protocol("WM_DELETE_WINDOW", self.cancel_search_wait)
        dialog.bind("<Escape>", self.cancel_search_wait)
        body = ttk.Frame(dialog, padding=16)
        body.pack(fill="both", expand=True)
        self.search_wait_label = ttk.Label(body, text=tr("正在匹配语义相关的文件…"))
        self.search_wait_label.pack(anchor="w")
        progress = self.search_wait_progress = ttk.Progressbar(body, length=285, mode="indeterminate")
        progress.pack(fill="x", pady=(10, 12))
        progress.start(14)
        cancel = ttk.Button(body, text=tr("取消搜索"), command=self.cancel_search_wait)
        cancel.pack(anchor="e")
        center(dialog, self.root, modal=False)
        cancel.focus_set()

    def close_search_wait(self):
        if self.search_wait is not None:
            self.search_wait_progress.stop()
            dialog, self.search_wait = self.search_wait, None
            dialog.destroy()

    def cancel_search_wait(self, _event=None):
        self.invalidate_search()
        self.status.set(tr("已取消搜索"))
        self.focus_search()
        return "break"

    def submit(self, action, done, *, staging=False, search=False, stop=None):
        self.set_busy(True)
        self.stop = stop if stop is not None else Event()
        token = self.generation if search else None
        self.searching = search
        pool = self.app.staging_writer if staging and self.app else self.worker
        future = pool.submit(action)
        future.add_done_callback(lambda result: self.events.put(("done", (result, done, token))))

    def poll(self):
        try:
            self.process_events()
            self.file_drop.drain(self.receive_file_drop)
        except (OSError, sqlite3.Error, tk.TclError) as exc:
            self.status.set(f"窗口刷新失败：{exc}")
        finally:
            if not self.disposed:
                self.poll_id = self.root.after(60, self.poll)

    def process_events(self):
        try:
            while True:
                event, value = self.events.get_nowait()
                if event == "progress":
                    if self.update_stop is not None and not self.update_stop.is_set():
                        self.show_progress(value)
                elif event == "vector_wait":
                    self.show_search_wait(value)
                elif event == "confirm":
                    text, response = value
                    response.put(self.update_stop is not None and not self.update_stop.is_set() and messagebox.askokcancel(
                        "确认生成向量", text, parent=self.root))
                elif event == "oversized_files":
                    self.oversized_files.update(value)
                elif event in ("update_done", "catalogue_done"):
                    future, done = value
                    if event == "update_done":
                        self.update_stop = None
                        self.bar.stop()
                        self.progress_area.grid_remove()
                    try:
                        done(future.result())
                    except Cancelled:
                        self.needs_refresh = True
                        if event == "update_done" and self.app:
                            self.app.changed(self)
                        self.status.set("已取消，已保存的索引仍可使用。")
                    except Exception as exc:
                        self.status.set(str(exc))
                        if self.root.state() != "withdrawn":
                            messagebox.showerror(tr("操作失败"), str(exc), parent=self.root)
                elif event == "preview":
                    stop, future = value
                    if not stop.is_set():
                        if self.preview_poll is not None:
                            self.root.after_cancel(self.preview_poll)
                            self.preview_poll = None
                        try:
                            result = future.result()
                        except Exception:
                            result = Preview("暂时无法读取文件内容。")
                        if result.notice:
                            self.preview_info.configure(text=self.preview_info.cget("text") + "\n" + tr(result.notice))
                        self.fill_preview(result, stop)
                elif event in ("partial", "refining"):
                    token, results = value
                    if token == self.generation:
                        self.show_results(results)
                        self.status.set("正在搜索语义匹配…" if event == "partial" else "正在对候选文件进行精排…")
                        if event == "refining" and self.search_wait is not None:
                            self.search_wait_label.configure(text=tr("正在对候选文件进行精排…"))
                else:
                    future, done, token = value
                    if token is not None and token != self.generation:
                        continue
                    self.searching = False
                    self.set_busy(False)
                    try:
                        done(future.result())
                    except Cancelled:
                        self.needs_refresh = True
                        if self.app:
                            self.app.changed(self)
                        self.status.set("已取消，之前保存的索引仍可搜索。")
                    except Exception as exc:
                        self.status.set(str(exc))
                        if self.root.state() != 'withdrawn':
                            messagebox.showerror(tr("操作失败"), str(exc), parent=self.root)
        except Empty:
            pass
        if self.oversized_files and self.root.winfo_viewable() and self.root.grab_current() is None:
            failures = list(self.oversized_files.items())
            self.oversized_files.clear()
            details = "\n\n".join(f"{path}\n{reason}" for path, reason in failures[:6])
            if len(failures) > 6:
                details += "\n\n其余文件可在索引详情中查看。"
            messagebox.showerror("整文件向量化失败", f"{len(failures)} 个文件的全文超过所选模型的输入上限。\n\n"
                                 f"{details}\n\n可更换支持更长输入的模型，或为该目录选择其他分块方式。",
                                 parent=self.root)
        if self.needs_refresh and not self.busy:
            self.needs_refresh = False
            filename_removed = self.discard_paused_filename_view()
            if not self.index and self.app:
                folders = self.visible_roots(roots(self.data))
                if filename_removed and self.name_only and not self.has_searched:
                    self.clear_filename_browse()
                if folders:
                    self.activate(folders[0], show_files=not self.name_only)
            elif self.index:
                self.roots = self.visible_roots(self.index.roots())
                directory = self.index.directory
                if (self.root_paused(directory) or not directory.is_dir()
                        or not any(directory.is_relative_to(folder) for folder in self.roots)):
                    if self.settings.directory and Path(self.settings.directory) == directory:
                        self.settings.directory = ""
                        self.persist()
                    self.index = None
                    self.browsing = []
                    remaining = tuple(path for path in self.search_folders if not self.root_paused(path)
                                      and any(path.is_relative_to(folder) for folder in self.roots))
                    self.filename_folder = self.filename_browsing = self.filename_return = None
                    self.directory_text.set("")
                    self.clear_search()
                    self.refresh_tree()
                    self.set_busy(False)
                    if self.roots:
                        self.activate(remaining[0] if remaining else self.roots[0],
                                      show_files=bool(remaining) or not self.name_only, folders=remaining)
                    return
                previous_scope = self.search_folders
                self.refresh_tree()
                self.browsing = self.browse_scope()
                self.sync_filename_scope(previous_scope)
                self.has_vectors = self.index.has_vectors(self.settings.profile)
                if not self.has_searched:
                    if filename_removed and self.name_only:
                        self.clear_filename_browse()
                    else:
                        self.reset_results()
                else:
                    if not self.name_only:
                        retained = self.visible_directory_items(self.all_results, directory)
                        if len(retained) != len(self.all_results):
                            self.show_results(retained)
                    self.status.set(tr("索引已更新，按 Enter 重新搜索。"))
        if time.monotonic() >= self.next_dpi_check:
            self.next_dpi_check = time.monotonic() + .5
            if os.name == 'nt' and self.root.state() in ('normal', 'zoomed'):
                self.adjust_dpi()

    def persist(self):
        try:
            save_settings(self.data, self.settings)
        except OSError as exc:
            messagebox.showerror("保存设置失败", str(exc), parent=self.root)

    def select(self):
        if self.busy:
            return
        directory = filedialog.askdirectory(
            parent=self.root, initialdir=self.settings.directory or str(Path.home())
        )
        if directory:
            self.activate(directory, auto_update=True)

    def tree_node(self, parent, path):
        node = self.tree.insert(parent, "end", text=(path.name or str(path)) if parent else str(path),
                                image=self.folder_icon or "")
        self.tree_paths[node] = path
        self.tree.insert(node, "end", text="…")
        return node

    def expand_tree(self, _event=None, node=None):
        node = node or self.tree.focus()
        children = self.tree.get_children(node)
        if node not in self.tree_paths or not children or children[0] in self.tree_paths:
            return
        self.tree.delete(*children)
        path = self.tree_paths[node]
        for name in self.index.folders(path):
            folder = path / name
            if not self.root_paused(folder):
                self.tree_node(node, folder)

    def visible_directory_items(self, items, directory):
        if not self.settings.options.get("paused_roots"):
            return items
        return [item for item in items if not self.root_paused(directory / item.path)]

    def browse_scope(self):
        index = self.index
        items = index.browse_selected(self.search_folders) if self.search_folders else index.browse()
        return self.visible_directory_items(items, index.directory)

    def discard_paused_filename_view(self):
        history = self.filename_return
        if history and (self.root_paused(history.entry) or (history.parent and self.root_paused(history.parent))):
            self.filename_return = None
        if self.filename_folder:
            if self.root_paused(self.filename_folder):
                self.filename_folder = self.filename_browsing = None
                return True
            if self.filename_browsing is not None:
                self.filename_browsing = self.visible_directory_items(self.filename_browsing, self.filename_folder)
        return False

    def sync_filename_scope(self, previous_scope):
        if not previous_scope or self.filename_folder is not None or self.filename_browsing is None:
            return
        self.filename_browsing = self.browsing if self.search_folders else None
        if self.name_only and not self.has_searched:
            address = "多个搜索目录" if len(self.search_folders) > 1 else str(next(iter(self.search_folders), ""))
            self.directory_text.set(address)

    def reload_directories(self):
        if self.busy:
            return
        if self.name_only and self.filename_folder and self.filename_folder != self.current_folder():
            self.refresh_tree()
            self.open_filename_folder(self.filename_folder)
            return
        if not self.index:
            return
        index, directories = self.index, self.search_folders

        def action():
            items = index.browse_selected(directories) if directories else index.browse()
            return index.roots(), items

        def done(value):
            catalogue, self.browsing = value
            self.roots = self.visible_roots(catalogue)
            self.refresh_tree()
            if self.search_folders != directories:
                self.browsing = self.browse_scope()
            else:
                self.browsing = self.visible_directory_items(self.browsing, index.directory)
            self.sync_filename_scope(directories)
            if self.name_only and self.filename_folder == index.directory:
                self.filename_browsing = self.browsing
            self.reset_results()
            self.query.set("")
            self.status.set(tr("已刷新目录和文件列表"))
            if self.index is index and self.search_folders == directories:
                self.prepare(local=True)

        self.submit(action, done)

    def refresh_tree(self):
        expanded = [path for node, path in self.tree_paths.items()
                    if self.tree.exists(node) and self.tree.item(node, "open")
                    and path.is_dir() and not self.root_paused(path)]
        self.tree.delete(*self.tree.get_children())
        self.tree_paths.clear()
        self.tree_synced = ()
        if not self.index:
            self.search_folders = ()
            return
        root_nodes = {path: self.tree_node("", path) for path in self.roots}

        def find_node(path, *, open_folder=False):
            root = max((root for root in root_nodes if path.is_relative_to(root)),
                       key=lambda root: len(root.parts), default=None)
            if root is None:
                return None
            node = root_nodes[root]
            for part in path.relative_to(root).parts:
                self.expand_tree(node=node)
                self.tree.item(node, open=True)
                child = next((x for x in self.tree.get_children(node)
                              if self.tree_paths[x].name.casefold() == part.casefold()), None)
                if child is None:
                    return None
                node = child
            if open_folder:
                self.expand_tree(node=node)
                self.tree.item(node, open=True)
            return node

        for path in expanded:
            find_node(path, open_folder=True)
        surviving = [(path, node) for path in self.search_folders
                     if path.is_dir() and not self.root_paused(path)
                     if (node := find_node(path)) is not None]
        surviving.sort(key=lambda pair: self.tree_order(pair[1]))
        self.search_folders = tuple(path for path, _ in surviving)
        if surviving:
            self.tree.selection_set(*(node for _, node in surviving))
            first = surviving[0][1]
        else:
            first = find_node(self.index.directory, open_folder=True)
            if first is not None and (not self.name_only or self.filename_browsing is not None):
                self.tree.selection_set(first)
        if first is not None:
            self.tree.focus(first)
            self.tree.see(first)
        self.tree_synced = self.tree.selection()

    def tree_order(self, node):
        positions = []
        while node:
            positions.append(self.tree.index(node))
            node = self.tree.parent(node)
        return tuple(reversed(positions))

    def tree_selected(self, _event):
        if self.busy or not self.index:
            return
        selection = self.tree.selection()
        if selection == self.tree_synced:
            return
        self.tree_synced = selection
        nodes = sorted(selection, key=self.tree_order)
        folders = tuple(dict.fromkeys(self.tree_paths[node] for node in nodes if node in self.tree_paths))
        if len(folders) > 1:
            if folders == self.search_folders:
                return
            self.search_folders = folders
            self.browsing = self.browse_scope()
            self.status.set(f"已选中 {len(folders)} 个搜索目录")
        else:
            previous = self.search_folders
            if previous == folders and previous:
                return
            self.search_folders = ()
            path = folders[0] if folders else self.index.directory
            if path != self.index.directory:
                self.activate(path)
                return
            if not previous and not self.name_only:
                return
            if not previous and self.name_only and (self.filename_folder == path or not folders):
                return
            self.browsing = self.browse_scope()
            self.status.set(f"当前搜索目录 · {path.name or path}")
        if self.name_only:
            folder = folders[0] if len(folders) == 1 else None
            self.remember_filename_search(folder)
            self.filename_folder = folder
            self.filename_browsing = self.browsing
            self.directory_text.set(str(self.filename_folder or "多个搜索目录"))
            self.query.set("")
        self.reset_results()

    def tree_clicked(self, event):
        if not self.name_only or (self.busy and not self.searching) or event.state & 0x05:
            return
        row = self.tree.identify_row(event.y)
        if not row:
            self.clear_filename_browse()
            return
        if self.busy or len(self.tree.selection()) != 1:
            return
        path = self.tree_paths.get(row)
        if row in self.tree.selection() and path == self.current_folder() and self.filename_folder != path:
            self.open_filename_folder(path)

    def tree_menu(self, event):
        if self.busy:
            return
        node = self.tree.identify_row(event.y)
        path = self.tree_paths.get(node)
        if not path:
            return
        if node in self.tree.selection() and len(self.tree.selection()) > 1:
            menu = tk.Menu(self.tree, tearoff=False)
            menu.add_command(label=tr("移除选中的搜索目录"), command=self.remove_selected_root)
            try:
                menu.tk_popup(event.x_root, event.y_root)
            finally:
                menu.grab_release()
                menu.destroy()
            return
        if self.native_menu(event, path):
            return
        menu = tk.Menu(self.tree, tearoff=False)
        menu.add_command(label=tr("在资源管理器中打开"), command=lambda: self.open_folder(path))
        menu.add_command(label=tr("移除搜索目录"), command=lambda: self.remove_root(path))
        if self.tree.parent(node):
            menu.add_command(label=tr("添加为搜索目录"), command=lambda: self.activate(path, True))
        menu.tk_popup(event.x_root, event.y_root)

    def remove_root(self, path):
        self.remove_roots((path,))

    def remove_roots(self, paths):
        if self.busy or not paths:
            return
        markers = self.settings.options.setdefault("paused_roots", {})
        for path in paths:
            key = canonical(path)
            for descendant in list(markers):
                if Path(descendant).is_relative_to(key):
                    del markers[descendant]
            markers[key] = True
        if self.app and self.app.background:
            self.app.stop.set()
        self.roots = self.visible_roots(self.roots)
        filename_removed = self.discard_paused_filename_view()
        previous_scope = self.search_folders
        current = self.current_folder()
        if current and self.root_paused(current):
            remaining = tuple(path for path in previous_scope if not self.root_paused(path))
            target = next((parent for parent in current.parents if not self.root_paused(parent)
                           and any(parent.is_relative_to(root) for root in self.roots)), None)
            target = (remaining[0] if remaining else target) or next(iter(self.roots), None)
            if self.settings.directory and self.root_paused(self.settings.directory):
                self.settings.directory = ""
            self.index = None
            self.browsing = []
            self.filename_folder = self.filename_browsing = self.filename_return = None
            self.directory_text.set("")
            self.invalidate_search()
            self.query.set("")
            self.reset_results()
            self.set_busy(False)
            if target:
                self.activate(target, show_files=bool(remaining) or not self.name_only, folders=remaining)
        self.refresh_tree()
        if self.index:
            self.browsing = self.browse_scope()
            self.sync_filename_scope(previous_scope)
        if not self.has_searched and self.name_only and filename_removed:
            self.clear_filename_browse()
        elif self.index and not self.has_searched:
            if self.filename_folder == current:
                self.filename_browsing = self.browsing
            self.reset_results()
        elif self.index and not self.name_only:
            retained = self.visible_directory_items(self.all_results, current)
            if len(retained) != len(self.all_results):
                self.show_results(retained)
        self.persist()
        if self.app:
            self.app.changed(self)
        self.status.set(tr("已从搜索目录移除 · 本地文件和索引已保留"))

    def activate(self, directory, auto_update=False, local=False, *, show_files=True, folders=()):
        if self.busy:
            return
        previous_status = self.status.get()
        self.status.set(tr("正在打开本地索引…"))
        profile = self.settings.profile

        def action():
            if local and (not Path(directory).is_absolute() or not Path(directory).is_dir()):
                return None
            index = Index(directory, self.data, explicit=auto_update or (local and self.root_paused(directory)))
            items = index.browse_selected(folders) if folders else index.browse()
            refresh = (auto_update or local) and (not index.covered() or index.local_refresh_needed(items))
            return (index, index.roots(), index.count(), items, index.has_vectors(profile),
                    index.needs_rechunk(), refresh)

        def done(value):
            if value is None:
                self.directory_text.set(str(self.current_folder() or ""))
                self.status.set("目录不存在或不可访问，请检查地址。")
                self.focus_address()
                return
            self.index, catalogue, count, self.browsing, self.has_vectors, stale, refresh = value
            if (auto_update or local) and self.root_paused(self.index.directory):
                self.resume_root(self.index.directory)
            self.roots = self.visible_roots(catalogue)
            self.search_folders = folders
            folder = self.index.directory
            self.browsing = self.visible_directory_items(self.browsing, folder)
            if self.name_only and show_files:
                self.remember_filename_search(folder, status=previous_status)
            if auto_update or local or self.name_only:
                self.query.set("")
            if self.name_only and show_files:
                self.filename_folder, self.filename_browsing = (None if folders else folder), self.browsing
            self.settings.directory = str(folder)
            self.directory_text.set(("多个搜索目录" if len(folders) > 1 else str(folder))
                                    if not self.name_only or show_files else "")
            self.address.xview_moveto(1)
            self.persist()
            self.issues = list(self.index.warnings)
            if self.issues:
                self.details_button.grid()
            else:
                self.details_button.grid_remove()
            self.refresh_tree()
            self.reset_results()
            self.set_busy(False)
            self.status.set(f"已索引 {count:,} 个文件" + ("  ·  可语义检索" if self.has_vectors else "  ·  关键词索引"))
            if stale:
                self.status.set(tr("索引规则已更新，请选择「索引 → 更新当前目录」。当前仍可搜索。",
                                   "Indexing rules changed. Choose Index → Update current folder to refresh."))
            if self.issues:
                self.status.set("部分旧索引无法导入，请查看详情。")
            if self.app and (auto_update or local):
                self.app.changed(self)
            if refresh and not self.issues:
                # Adding a folder should not depend on approval for a paid vector request.
                self.prepare(local=True)
            elif self.keyword_only and self.query.get().strip() and expressions.mode_command(self.query.get()) is None:
                self.search()

        self.submit(action, done)

    def open_filename_folder(self, directory):
        if self.searching:
            self.invalidate_search()
        if self.busy:
            return
        def action():
            if not directory.is_absolute() or not directory.is_dir():
                raise OSError("目录不存在或不可访问。")
            return browse_directory(directory, absolute=True)

        def done(items):
            self.remember_filename_search(directory)
            self.filename_folder, self.filename_browsing = directory, items
            self.directory_text.set(str(directory))
            self.query.set("")
            self.reset_results()
            self.status.set(tr("当前文件夹 · ") + str(directory))
            self.listing.canvas.focus_set()

        self.submit(action, done)

    def clear_filename_browse(self):
        self.invalidate_search()
        self.filename_folder = self.filename_browsing = None
        self.filename_return = None
        self.search_folders = ()
        self.tree.selection_remove(*self.tree.selection())
        self.tree_synced = ()
        self.directory_text.set("")
        self.query.set("")
        self.reset_results()
        self.status.set(tr("输入文件名即可检索"))

    def up_from_folder(self):
        folder = self.filename_folder if self.name_only else self.current_folder()
        history = self.filename_return
        if self.name_only and history and folder == history.entry and not self.busy:
            self.restore_filename_search(history)
            return "break"
        if folder and folder.parent != folder:
            (self.open_filename_folder if self.name_only else self.activate)(folder.parent)
        return "break"

    def update_parent_button(self):
        folder = self.filename_folder if self.name_only else self.current_folder()
        history = self.filename_return if self.name_only else None
        can_return = folder and (folder.parent != folder or (history and history.entry == folder))
        state = "normal" if not self.busy and can_return else "disabled"
        self.toolbar.up_button.configure(state=state)

    def remember_filename_search(self, folder, *, status=None):
        history = self.filename_return
        if folder and self.has_searched and self.last_query:
            self.filename_return = FilenameSearchReturn(
                folder, self.last_query, self.all_results.copy(), self.page,
                (self.listing.sort_key, self.listing.reverse), self.filename_folder, self.filename_browsing,
                self.status.get() if status is None else status, self.summary.get())
        elif history and (not folder or not folder.is_relative_to(history.entry)):
            self.filename_return = None

    def restore_filename_search(self, history):
        self.filename_return = None
        self.filename_folder, self.filename_browsing = history.parent, history.browsing
        self.directory_text.set(str(history.parent or ""))
        self.restoring_filename_search = True
        try:
            self.query.set(history.query)
        finally:
            self.restoring_filename_search = False
        self.has_searched = True
        self.last_query = history.query
        self.source.set("全部")
        self.listing.sort_key, self.listing.reverse = history.order
        self.show_results(history.results)
        if history.page:
            self.change_page(history.page)
        self.status.set(history.status)
        self.summary.set(history.summary)
        self.update_parent_button()

    def progress(self, event):
        self.events.put(("progress", event))

    def set_indexing_paths(self, paths):
        owner = self.app or self
        owner.indexing_paths = tuple(Path(path) for path in paths)

    def is_indexing_path(self, path):
        return any(active.is_relative_to(path) for active in (self.app or self).indexing_paths)

    def update_all(self):
        if self.roots:
            self.prepare(paths=self.roots)

    def prepare(self, *, paths=None, local=False):
        if self.busy or self.update_stop is not None or self.index is None:
            return
        self.status.set(tr("正在检查文件和已有向量…"))
        settings = self.settings
        paths = list(paths or self.search_folders or [self.index.directory])
        markers = dict(settings.options.get("paused_roots", {})) if local else None
        events = self.events
        app = self.app
        stop = self.update_stop = Event()
        self.cancel_button.configure(state="normal")
        self.progress_area.grid()
        self.show_progress(None)

        def confirm(directory, profile, prepared):
            response = Queue()
            text = (f"目录  {directory}\n已检查 {prepared.files:,} 个文件，复用 {prepared.reused:,} 块。\n"
                    f"本次将发送 {prepared.pending-prepared.images:,} 个正文块，约 {prepared.characters:,} 字符。\n"
                    f"另有 {prepared.images:,} 张图片需发送至 {settings.vision.url} 的 {settings.vision.model} 生成文字描述后再向量化。"
                    f"动画每个最多抽取 4 帧。\n"
                    f"{profile.base_url}\n模型  {profile.model}\n\n服务商可能按输入量计费。"
                    f"语义检索还会向精排服务发送查询及最多 {settings.rerank.candidate_count} 个文件"
                    "的正文，可能产生费用。整文件模式发送全文，其他模式按设置发送片段。")
            events.put(("confirm", (text, response)))
            while not stop.is_set():
                try:
                    return response.get(timeout=.2)
                except Empty:
                    continue
            return False

        def action():
            try:
                mode = "local" if local else "manual"
                return run_batch(self.data, paths, settings, mode, stop,
                                 self.progress, lambda entry: app and app.events.put(("record", entry)), confirm,
                                 markers=markers, activity=self.set_indexing_paths,
                                 on_oversized=lambda items: events.put(("oversized_files", items)))
            finally:
                self.set_indexing_paths(())

        def done(value):
            messages, self.issues = value
            self.needs_refresh = True
            if app:
                app.changed(self)
            if self.issues:
                self.details_button.grid()
            else:
                self.details_button.grid_remove()
            self.status.set(messages[0] if len(messages)==1 else f"已处理 {len(messages)} 个目录，请查看更新记录。")

        future = self.index_writer.submit(action)
        future.add_done_callback(lambda result: events.put(("update_done", (result, done))))

    def cancel(self):
        if self.update_stop is None:
            return
        self.update_stop.set()
        self.status.set("正在取消，等待进行中的操作结束…")
        self.progress_text.set(self.status.get())
        self.cancel_button.configure(state="disabled")

    def mode_index(self):
        return 2 if self.name_only else int(self.keyword_only)

    def switch_mode(self, index=None, *, repeat=True):
        current = self.mode_index()
        requested = (current + 1) % len(expressions.SEARCH_MODES) if index is None else index
        if self.busy and not self.searching:
            self.toolbar.mode.current(current)
            return
        self.toolbar.mode.current(requested)
        self.toolbar.mode.selection_clear()
        if requested == current and not self.raw_regex.get():
            return
        if current != 2:
            self.previous_directory_mode = current
        self.cancel_filename_timer()
        self.keyword_only, self.name_only = requested == 1, requested == 2
        if current == 2 and requested != 2:
            self.filename_return = None
        self.raw_regex.set(False)
        self.regex_label.configure(text="")
        query = self.query.get().strip()
        rerun = repeat and self.has_searched and query == self.last_query
        if self.searching:
            self.invalidate_search()
        if self.name_only or current == 2:
            self.reset_results()
            folder = self.filename_folder if self.name_only else self.current_folder()
            self.directory_text.set(str(folder or ""))
        self.set_busy(False)
        if rerun:
            self.search(live=self.name_only)
        else:
            if self.name_only and repeat:
                self.query_changed()
            self.status.set(tr(("语义检索 · 关键词、向量与精排", "关键词检索 · 仅查询本地索引",
                                "文件名检索 · Everything 全部已索引位置")[requested]))
            self.search_entry.focus_set()

    def activate_mode_command(self, index):
        if self.busy and not self.searching:
            return
        self.invalidate_search()
        self.query.set("")
        self.switch_mode(index, repeat=False)
        self.reset_results()
        self.search_entry.focus_set()
        label = expressions.SEARCH_MODES[index][1]
        self.status.set(f"已切换到{label}，请输入搜索内容")

    def drag_result(self, item, x, y, finished, selection=()):
        path = self.absolute(item) if item is not None else None
        files = tuple(self.absolute(row) for row in selection) if finished and item and not item.is_dir else ()
        return self.track_file_drag(path, bool(item and item.is_dir), x, y, finished,
                                    batch_size=len(selection) or 1, batch_paths=files)

    def drag_result_parent(self, item):
        return replace(item, path=str(self.absolute(item).parent), is_dir=True, external=True)

    @staticmethod
    def contains_point(widget, x, y):
        left, top = widget.winfo_rootx(), widget.winfo_rooty()
        return (widget.winfo_ismapped() and left <= x < left + widget.winfo_width()
                and top <= y < top + widget.winfo_height())

    def track_file_drag(self, path, directory, x, y, finished, *, from_staging=False,
                        batch_size=1, batch_paths=()):
        feedback = self.drag_feedback
        if path is None or self.busy:
            feedback.clear()
            return True
        scope = (directory and self.left_visible and self.contains_point(self.left, x, y)
                 and (self.contains_point(self.tree_area, x, y)
                      or self.contains_point(self.close_tree_button.master, x, y)))
        stage = not directory and not from_staging and self.staging.contains(x, y)
        if finished:
            feedback.clear()
            if scope:
                self.open_dropped_folders([path])
            elif stage:
                self.staging.receive(list(batch_paths or (path,)))
            return True

        feedback.move(path, directory, x, y, self.listing.scale, batch_size)
        if batch_size == 1 and not self.contains_point(self.root, x, y) and os.name == "nt":
            feedback.mark()
            try:
                drag(self.root, path, follow=feedback.native_position)
            except OSError as error:
                self.status.set(str(error))
            finally:
                feedback.clear()
            return True
        target = self.tree_area if scope else self.staging.frame if stage else None
        label = "松开后添加到搜索目录" if scope else (
            f"松开后复制 {batch_size} 个文件" if batch_size > 1 else "松开后复制到暂存区")
        feedback.mark(target, label)
        return False

    def search(self, *, live=False):
        self.cancel_filename_timer()
        query = self.query.get().strip()
        command = expressions.mode_command(query)
        if command is not None:
            index = self.toolbar.command_mode(command)
            if index is not None:
                self.activate_mode_command(index)
            else:
                self.status.set("请输入 /vector、/file 或 /keyword")
            return
        if not query:
            self.clear_search()
            return
        if self.busy or (self.index is None and not self.name_only):
            return
        if len(query) > 2000:
            self.status.set("搜索文字最多 2,000 个字符。")
            return
        index, settings = self.index, self.settings
        self.generation += 1
        token = self.generation
        self.last_query = query
        raw = self.raw_regex.get()
        expression = not self.name_only and expressions.is_expression(query, raw)
        self.last_expression = (query, raw) if expression else None
        expression_query = self.last_expression
        keyword_only, name_only = self.keyword_only, self.name_only
        directories = self.search_folders
        origin = self.root.focus_get()
        self.source.set("全部")
        self.has_searched = True
        self.listing.sort_key = None
        started = time.perf_counter()
        vector_errors = []
        stop = Event()
        self.show_results([])
        self.status.set(tr("正在搜索…"))

        def partial(results):
            self.events.put(("partial", (token, results)))

        def refining(results):
            self.events.put(("refining", (token, results)))

        def action():
            if token != self.generation:
                raise Cancelled()
            if name_only:
                return everything.search(query, stop)
            if expression:
                return expressions.isolated(index, *expression_query, stop, directories=directories)
            if keyword_only:
                results, _ = index.search(query, settings.profile, None, partial, directories=directories)
                return results, "关键词检索 · 本地索引" if results else ""
            if settings.api_key:
                with EmbeddingClient(settings.profile, settings.api_key, settings.rerank, settings.rerank_key) as api:
                    return index.search(query, settings.profile, api, partial, refining=refining,
                                        stop=stop, waiting=lambda: self.events.put(("vector_wait", token)),
                                        report_error=vector_errors.append, directories=directories,
                                        min_cosine=settings.min_cosine, vector_gap=settings.vector_gap)
            return index.search(query, settings.profile, None, partial, directories=directories)

        def done(value):
            results, note = value
            self.show_results(results)
            if not live and results and self.query.get().strip() == query and self.root.focus_get() in (
                    self.search_entry, self.search_button, self.toolbar.mode, self.listing.canvas,
                    self.root, origin, None):
                self.focus_result_list()
            model = settings.rerank.model
            mode = tr(f"已完成 {model} 精排", f"Reranked with {model}") if any(
                r.rerank_score is not None for r in results) else tr("搜索完成")
            self.status.set(tr(note) if note else mode if results else tr("没有达到匹配条件的文件"))
            elapsed = time.perf_counter() - started
            self.summary.set(tr(f"{len(results):,} 个文件  ·  {elapsed:.2f} 秒",
                                f"{len(results):,} files  ·  {elapsed:.2f}s"))
            if vector_errors and self.root.winfo_viewable():
                error = vector_errors[0]
                title = "精排错误" if error.startswith("结果精排失败") else "向量检索错误"
                messagebox.showerror(tr(title), error, parent=self.root)

        self.submit(action, done, search=True, stop=stop)

    def reset_results(self):
        self.has_searched = False
        self.last_query = ""
        self.last_expression = None
        self.source.set("全部")
        self.listing.sort_key = None
        self.show_results((self.filename_browsing or []) if self.name_only else self.browsing)
        self.update_parent_button()

    def show_results(self, results):
        self.all_results = results
        self.filter_results()

    def focus_result_list(self):
        view = self.active_list
        if not view.selected:
            if not view.items:
                return
            view.select(0)
        view.canvas.focus_set()
        view.reveal()

    def focus_results(self, event):
        if self.results or self.pins:
            if self.active_list.selected:
                self.move_result(-1 if event.keysym == "Up" else 1)
            else:
                self.focus_result_list()
            return "break"

    def move_result(self, delta, *, extend=False, additive=False):
        view = self.active_list
        if not view.selected:
            self.focus_result_list()
            return "break"
        i = view.active + delta
        if i < 0 and self.page:
            self.change_page(-1)
            i = len(view.items) - 1
        elif i >= len(view.items) and str(self.next.cget("state")) != "disabled":
            self.change_page(1)
            i = 0
        if 0 <= i < len(view.items):
            view.select(i, extend=extend, additive=additive)
            view.canvas.focus_set()
            view.reveal()
        return "break"

    def filter_by(self, label):
        self.source.set(label)
        self.filter_results()

    def filter_results(self):
        groups = {
            "全部": self.all_results,
            "关键词": [item for item in self.all_results if item.keyword],
            "向量": [item for item in self.all_results if item.cosine is not None],
        }
        self.toolbar.update_filter(groups, self.has_searched and not self.name_only)
        self.results = list(groups[self.source.get()])
        self.page = 0
        amount = len(self.results)
        self.summary.set(tr(f"{amount:,} 个" + ("结果" if self.has_searched else "项目"),
                            f"{amount:,} " + ("results" if self.has_searched else "items")))
        self.order_results()

    def sort(self, key):
        view = self.listing
        if view.sort_key == key:
            if view.reverse != (key in ("cosine", "rerank_score", "modified", "size")):
                view.sort_key = None
                self.filter_results()
                return
            view.reverse = not view.reverse
        else:
            view.sort_key = key
            view.reverse = key in ("cosine", "rerank_score", "modified", "size")
        self.page = 0
        self.order_results()

    def order_results(self):
        key = self.listing.sort_key
        if key:
            def value(item):
                if key == "name":
                    return Path(item.path).name.casefold()
                if key == "path":
                    path = self.display_path(item) if self.name_only else Path(item.path)
                    return str(path.parent).casefold()
                return getattr(item, key) or 0

            self.results.sort(key=value, reverse=self.listing.reverse)
            self.results.sort(key=lambda item: (not item.is_dir, key in ("rerank_score", "cosine")
                                                and getattr(item, key) is None))
        if self.search_folders and (not self.name_only or (not self.has_searched and self.filename_folder is None)):
            groups = {folder: position for position, folder in enumerate(self.search_folders)}
            self.results.sort(key=lambda item: next(
                (groups[parent] for parent in Path(item.path).parents if parent in groups), len(groups)))
        self.render()

    def render(self, *, pins_changed=False, paging=False):
        if self.name_only:
            empty = ("未找到匹配的文件或文件夹" if self.has_searched else
                     "" if self.filename_browsing is None else "当前文件夹为空")
        elif self.index is None:
            empty = "在地址栏输入目录，或从文件菜单添加文件夹"
        elif self.has_searched:
            empty = "当前范围内没有匹配的文件"
        else:
            empty = "当前目录暂无已索引内容"
        view = self.listing
        previous_selection = view.selected if pins_changed else None
        previous_path = self.display_path(previous_selection) if previous_selection else None
        pins = {} if self.name_only and not self.has_searched and self.filename_browsing is None else self.pins
        ordinary = self.results
        pinned = []
        if pins:
            ordinary = []
            hits = {}
            for item in self.results:
                path = self.absolute(item)
                if path in pins:
                    hits[path] = item
                else:
                    ordinary.append(item)
            for path, saved in pins.items():
                relative = path.relative_to(self.index.directory) if not self.name_only and self.index and path.is_relative_to(self.index.directory) else path
                current = hits.get(path, saved)
                missing = path not in hits and (saved.missing if pins_changed else not path.is_file())
                pinned.append(replace(current, path=str(relative), missing=missing))
        self.displayed_results = [*pinned, *ordinary] if pinned else ordinary
        if not pins_changed:
            view.metrics = {key for key in ("cosine", "rerank_score")
                            if self.has_searched and any(getattr(item, key) is not None for item in self.all_results)}
            view.measured = None
        view.directory = self.result_base() if self.name_only or self.full_paths.get() else None
        view.absolute_paths = self.name_only or bool(self.search_folders)
        view.open_directory_row = self.name_only
        view.drag_parent = self.drag_result_parent if self.name_only and self.has_searched else None
        self.middle.rowconfigure(4, minsize=self.result_scroll.winfo_reqheight())
        self.previous.master.rowconfigure(0, minsize=self.previous.winfo_reqheight())
        total = len(self.displayed_results)
        pages = (total + PAGE_SIZE - 1) // PAGE_SIZE
        self.page = max(0, min(self.page, pages - 1))
        start = self.page * PAGE_SIZE
        visible = self.displayed_results[start:start + PAGE_SIZE]
        self.page_position.update_position(self.page + 1, pages)
        for control in (self.previous, self.page_position, self.next):
            if pages > 1:
                control.grid()
            else:
                control.grid_remove()
        self.previous.configure(state="normal" if self.page else "disabled")
        self.next.configure(state="normal" if start + PAGE_SIZE < total else "disabled")
        selected = next((i for i, item in enumerate(visible)
                         if previous_path is not None and self.display_path(item) == previous_path), None)
        if selected is None and visible and self.has_searched and self.results:
            selected = 0
        if paging:
            selected = next((i for i in range(len(visible)) if start+i in view.selection), None)
        view.replace(visible, self.last_query, tr(empty), active=selected, keep_scroll=pins_changed,
                     offset=start, keep_selection=paging,
                     notify=not pins_changed or selected is None or self.display_path(visible[selected]) != previous_path)
        if not pins_changed and selected is not None:
            view.reveal()

    def change_page(self, delta):
        self.go_to_page(self.page + delta)

    def go_to_page(self, page):
        self.page = page
        self.render(paging=True)

    def show_right(self):
        if not self.active_list.selected:
            return
        if not self.preview_visible:
            self.toggle_preview()
        else:
            self.jump_match(0)

    def hide_preview(self, _event=None):
        if self.preview_visible:
            self.toggle_preview()
        return "break"

    def resize_image(self, _event):
        if self.player and not self.image_busy and not self.animated:
            self.request_frame()

    def request_frame(self, advance=False):
        self.preview_timer = None
        stop = self.preview_stop
        bounds = (max(1, self.image_view.winfo_width()-12), max(1, self.image_view.winfo_height()-12))
        self.image_busy = True
        future = self.preview_pool.submit(self.player.next, bounds, advance)
        def display():
            if stop.is_set():
                return
            if not future.done():
                self.preview_timer = self.root.after(12, display)
                return
            self.preview_timer = None
            self.image_busy = False
            try:
                from PIL import ImageTk
                frame, delay = future.result()
                self.image_view.photo = ImageTk.PhotoImage(frame, master=self.root)
                self.image_view.configure(image=self.image_view.photo)
            except Exception:
                self.image_view.place_forget()
                self.player = None
                self.fill_preview(Preview("图片已移动、损坏或当前解码器不支持此格式。"), stop)
                return
            self.animated = bool(delay)
            if delay:
                self.preview_timer = self.root.after(delay, self.request_frame, True)
            elif bounds != (max(1, self.image_view.winfo_width()-12), max(1, self.image_view.winfo_height()-12)):
                self.request_frame()
        display()

    def cancel_preview(self):
        self.preview_stop.set()
        self.pdf_view.clear()
        if self.preview_poll is not None:
            self.root.after_cancel(self.preview_poll)
            self.preview_poll = None
        if self.player:
            self.image_view.place_forget()
            self.image_view.configure(image="")
            self.image_view.photo = None
            self.player = None
        if self.preview_timer is not None:
            self.root.after_cancel(self.preview_timer)
            self.preview_timer = None

    def show_caption(self):
        item = self.active_list.selected
        if not item or not self.index or not is_image(item.path):
            return
        self.cancel_preview()
        self.caption_button.configure(text=tr("返回图片"), command=self.preview_selection)
        self.preview_stop = stop = Event()
        self.fill_preview(Preview("正在读取描述…"), stop)
        index, path, query = self.index, self.absolute(item), self.last_query
        expression = self.last_expression is not None
        raw = False
        if expression:
            query, raw = self.last_expression
        vector = item.cosine is not None and self.source.get() != "关键词" and not self.keyword_only
        def load():
            caption = index.preview(path)
            if not caption:
                return Preview("暂无图片描述。请配置图片理解服务和独立密钥后更新索引。")
            return locate_preview(index, path, caption, item, query, vector, expression, raw, stop)
        future = self.preview_pool.submit(load)
        future.add_done_callback(lambda done: self.events.put(("preview", (stop, done))))

    def preview_staged(self, path):
        self.display_preview(Result(str(path), "", False, None, False), path, staged=True)

    def preview_selection(self):
        self.display_preview(self.active_list.selected)

    def display_preview(self, item, path=None, *, staged=False):
        self.cancel_preview()
        self.caption_button.grid_remove()
        if not self.preview_visible:
            return
        title = Path(item.path).name if item else "选择一个文件"
        self.preview_title.configure(text=title)
        details = ""
        if item:
            details = str((path or self.display_path(item)).parent)
            if item.is_dir:
                details += "\n文件夹"
            else:
                details += "\n" + format_time(item.modified)
                if self.has_searched and not staged:
                    details += "\n" + ("Everything · 文件名" if self.name_only else item.source)
                    if item.cosine is not None:
                        details += f"  ·  相似度 {item.cosine:.3f}"
                    if item.rerank_score is not None:
                        details += f"  ·  精排 {item.rerank_score:.3f}"
        self.preview_info.configure(text=details)
        self.preview_stop = stop = Event()
        if not item or item.is_dir:
            self.fill_preview(Preview(""), stop)
            return
        self.fill_preview(Preview("正在读取全文…"), stop)
        path = path or self.absolute(item)
        self.caption_button.state(["!disabled"])
        if is_image(path):
            if self.index and not staged and not self.name_only:
                self.caption_button.configure(text=tr("查看图片描述"), command=self.show_caption)
                self.caption_button.grid()
            self.player = Player(path)
            self.image_busy = True
            self.animated = False
            self.image_view.place(in_=self.preview, relwidth=1, relheight=1)
            self.image_view.lift()
            self.preview_timer = self.root.after(15, self.request_frame)
            return
        vector = item.cosine is not None and self.source.get() != "关键词" and not self.keyword_only
        plain = staged or self.name_only
        expression = not plain and self.last_expression is not None
        query, raw = self.last_expression if expression else (self.last_query, False)
        future = self.preview_pool.submit(read_preview, None if plain else self.index, path, item,
                                          "" if plain else query, vector and not plain, expression, stop,
                                          allow_external=plain or item.external or path in self.pins, raw=raw,
                                          docx_cache=self.docx_cache, pdf_cache=self.pdf_view.cache)
        future.add_done_callback(lambda done: self.events.put(("preview", (stop, done))))
        # Wake the UI sooner for local previews without increasing the idle poll rate.
        self.preview_poll = self.root.after(8, self.poll_preview, stop, future)

    def poll_preview(self, stop, future):
        self.preview_poll = None
        if stop.is_set():
            return
        if future.done():
            self.process_events()
        else:
            self.preview_poll = self.root.after(12, self.poll_preview, stop, future)

    def pdf_error(self, error):
        text = self.pdf_view.layout.text
        self.pdf_view.clear()
        self.preview_info.configure(text=self.preview_info.cget("text") + "\n" +
                                    tr("PDF 页面显示失败", "Unable to render PDF") + f" · {error}")
        self.fill_preview(Preview(text), self.preview_stop)

    def fill_preview(self, result, stop):
        widget = self.preview
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.configure(state="disabled")
        clear_formatting(widget)
        self.preview_matches = ()
        self.preview_match = None
        self.match_position.update_position(0, 0)
        self.match_bar.grid_remove()
        if result.pdf is not None:
            self.preview_matches = result.navigation_spans()
            self.pdf_view.show(result, self.preview_matches, stop)
            if self.preview_matches:
                self.match_bar.grid()
                self.go_to_match(0)
            return
        text = result.text

        def add_tags():
            if stop.is_set():
                return
            # Some Tk builds use UTF-16 offsets for supplementary characters.
            astral = [i for i, ch in enumerate(text) if ord(ch) > 0xffff] if (
                int(widget.tk.call("string", "length", "😀")) == 2) else []

            # Address a formatted range directly by line. Walking from 1.0 for every
            # formatted run makes drawing long documents quadratic.
            newlines = [m.start() for m in re.finditer("\n", text)] if result.formatting else []

            def position(i):
                if result.formatting:
                    line = bisect_left(newlines, i)
                    start = newlines[line-1] + 1 if line else 0
                    column = i - start + bisect_left(astral, i) - bisect_left(astral, start)
                    return f"{line+1}.{column}"
                return f"1.0+{i + bisect_left(astral, i)}chars"

            if result.formatting:
                width = widget.winfo_width()
                apply_formatting(widget, result.formatting, position, width if width > 1 else self.preview_width, FAMILY)
            stops = result.navigation_spans()
            if not stops:
                widget.yview_moveto(0)
                return

            batches = ((tag, spans[start:start+256]) for tag, spans in result.highlights
                       for start in range(0, len(spans), 256))

            def paint():
                self.preview_timer = None
                if stop.is_set():
                    return
                for _ in range(8):
                    batch = next(batches, None)
                    if batch is None:
                        self.preview_matches = tuple((position(left), position(right)) for left, right in stops)
                        self.match_bar.grid()
                        self.jump_match(0)
                        return
                    tag, spans = batch
                    widget.tag_add(tag, *(position(i) for span in spans for i in span))
                self.preview_timer = self.root.after(1, paint)

            paint()

        def insert(start=0):
            self.preview_timer = None
            if stop.is_set():
                return
            end = start + 65536
            widget.configure(state="normal")
            widget.insert("end", text[start:end])
            widget.configure(state="disabled")
            if end < len(text):
                self.preview_timer = self.root.after(1, insert, end)
            else:
                add_tags()
        insert()

    def jump_match(self, delta):
        self.go_to_match(0 if self.preview_match is None else self.preview_match + delta)

    def go_to_match(self, index):
        total = len(self.preview_matches)
        if not total:
            return
        i = max(0, min(total - 1, index))
        self.preview_match = i
        if self.pdf_view.layout:
            self.pdf_view.select_hit(i)
        else:
            left, right = self.preview_matches[i]
            self.preview.tag_remove("current_match", "1.0", "end")
            self.preview.tag_add("current_match", left, right)
            self.preview.mark_set("insert", left)
            self.preview.see(left)
            self.update_preview_selection_colors()
        self.match_position.update_position(i + 1, total)
        self.match_previous.configure(state="normal" if i else "disabled")
        self.match_next.configure(state="normal" if i+1 < total else "disabled")

    def update_preview_selection_colors(self, _event=None):
        widget = self.preview
        selection = widget.tag_ranges("sel")
        for tag in self.preview_selection_colors:
            overlay = f"selected_{tag}"
            widget.tag_remove(overlay, "1.0", "end")
            for first, last in zip(selection[::2], selection[1::2]):
                if tag in widget.tag_names(first):
                    edge = widget.tag_prevrange(tag, f"{first}+1c")[-1]
                    widget.tag_add(overlay, first, edge if widget.compare(edge, "<", last) else last)
                start = first
                while span := widget.tag_nextrange(tag, start, last):
                    left, right = span
                    widget.tag_add(overlay, left, right if widget.compare(right, "<", last) else last)
                    start = right

    def open_folder(self, path):
        try:
            launch(path, "system")
        except OSError as exc:
            messagebox.showerror(tr("无法打开目录"), str(exc), parent=self.root)

    def open_selected(self, folder=False, choose=False):
        self.active_list.cancel_click()
        item = self.active_list.selected
        if not item:
            return
        try:
            path = self.absolute(item)
            local = self.index and path.resolve().is_relative_to(self.index.directory)
            if not path.exists() or not (item.external or path in self.pins or local):
                raise OSError("文件已移动，请更新索引。")
            if folder:
                return self.open_folder(path.parent)
            if item.is_dir:
                return self.open_filename_folder(path) if self.name_only else self.activate(path)
            suffix = path.suffix.lower()
            app = self.settings.applications.get(suffix)
            remember = False
            if choose or not app or (app not in ("system", "notepad") and not Path(app).is_file()):
                answer = choose_application(self.root, path, app)
                if not answer:
                    return
                app, remember = answer
            launch(path, app)
            if remember:
                self.settings.applications[suffix] = app
                self.persist()
        except OSError as exc:
            messagebox.showerror(tr("无法打开"), str(exc), parent=self.root)

    def context_menu(self, event):
        item = self.active_list.selected
        if not item:
            return
        if len(self.active_list.selected_items) > 1:
            menu = tk.Menu(self.root, tearoff=False)
            menu.add_command(label=tr("复制所选文件路径"), command=self.copy_path)
            menu.add_command(label=tr("复制所选文件名"), command=lambda: self.copy_path(True))
            try:
                menu.tk_popup(event.x_root, event.y_root)
            finally:
                menu.grab_release()
            return
        if self.native_menu(event, self.absolute(item)):
            return
        menu = tk.Menu(self.root, tearoff=False)
        menu.add_command(label=tr("打开"), command=self.open_selected)
        if not item.is_dir:
            menu.add_command(label=tr("打开方式…"), command=lambda: self.open_selected(choose=True))
        menu.add_command(label=tr("打开所在文件夹"), command=lambda: self.open_selected(folder=True))
        menu.add_command(label=tr("复制路径"), command=self.copy_path)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def copy_path(self, name=False):
        items = self.active_list.selected_items
        if items:
            self.root.clipboard_clear()
            self.root.clipboard_append("\n".join(Path(item.path).name if name else str(self.absolute(item))
                                                   for item in items))

    def copy_selection(self, event=None):
        widget = event.widget if event else self.root.focus_get()
        if widget is self.tree:
            paths = [self.tree_paths[row] for row in self.tree.selection() if row in self.tree_paths]
        elif widget is self.staging.tree:
            paths = [self.staging.paths[row] for row in self.staging.tree.selection() if row in self.staging.paths]
        else:
            paths = [self.absolute(item) for item in self.listing.selected_items]
        try:
            available = [path for path in dict.fromkeys(paths) if path.exists()]
            if available:
                copy_to_clipboard(self.root, available)
                self.status.set(f"已复制 {len(available)} 项到剪贴板")
        except OSError as error:
            self.status.set(str(error))
        return "break"

    def paste_selection(self, event=None):
        if self.busy:
            return "break"
        widget = event.widget if event else self.root.focus_get()
        try:
            paths = clipboard_paths(self.root)
            if not paths:
                self.status.set("剪贴板没有文件或文件夹")
                return "break"
            if widget is self.staging.tree:
                if any(path.is_dir() for path in paths):
                    self.status.set("请在文件列表或搜索目录的实际文件夹中粘贴文件夹")
                else:
                    self.staging.receive(paths)
                return "break"
            target = (self.filename_folder if self.name_only else None) or self.current_folder()
            if widget is self.tree:
                focused = self.tree.focus()
                if focused in self.tree.selection():
                    target = self.tree_paths.get(focused, target)
            if not target:
                selected = self.listing.selected
                if selected and selected.is_dir:
                    target = self.absolute(selected)
            if not target:
                self.status.set("请先打开要粘贴到的文件夹")
                return "break"

            def done(result):
                count, issues = result
                if self.name_only and self.filename_folder == target:
                    self.filename_browsing = browse_directory(target, absolute=True)
                if self.index and target.is_relative_to(self.index.directory):
                    self.browsing = self.browse_scope()
                    self.refresh_tree()
                    if self.app:
                        self.app.changed(self)
                if not self.has_searched:
                    self.reset_results()
                self.status.set(f"已粘贴 {count} 项 · {target}")
                if issues:
                    messagebox.showwarning("粘贴文件", "\n".join(issues[:8]), parent=self.root)

            self.submit(lambda: copy_files(paths, target, self.stop), done, staging=True)
        except OSError as error:
            self.status.set(str(error))
        return "break"

    def show_issues(self):
        dialog = tk.Toplevel(self.root)
        dialog.withdraw()
        dialog.title(tr("索引详情"))
        content = tk.Text(dialog, width=82, height=20, wrap="word")
        scrollbar = ttk.Scrollbar(dialog, command=content.yview)
        scrollbar.pack(side="right", fill="y")
        content.configure(yscrollcommand=scrollbar.set)
        content.pack(fill="both", expand=True)
        content.insert("1.0", "\n".join(self.issues))
        content.configure(state="disabled")
        center(dialog, self.root)

    def save_layout(self):
        state = self.root.state()
        geometry = self.root.wm_geometry().split("+", 1)[0].split("-")[0].split("x")
        width, height = map(int, geometry)
        if state == "zoomed":
            width, height = self.normal_size
        self.settings.layout = dict(
            version=2, width=max(640, width), height=max(340, height), maximized=state == "zoomed",
            left=self.left.winfo_width() if self.left_visible else self.left_width,
            tree=self.left_visible, compact_preview=self.preview_visible, full_paths=self.full_paths.get(),
            address_visible=self.address_check.get(),
            right=self.right.winfo_width() if self.preview_visible else self.preview_width,
            columns=dict(self.listing.widths), visible_columns=list(self.listing.visible),
            **self.staging.layout())
        self.persist()
        self.status.set("已保存当前布局")

    def remember_window_size(self, event):
        if event.widget is self.root and self.root.state() == "normal":
            self.normal_size = event.width, event.height

    def dispose(self):
        self.flush_pin_settings()
        self.disposed = True
        self.cancel_filename_timer()
        self.query.trace_remove("write", self.query_trace)
        self.file_drop.close()
        self.drag_feedback.clear()
        self.close_search_wait()
        self.stop.set()
        if self.update_stop is not None:
            self.update_stop.set()
        if not self.app:
            self.index_writer.shutdown(wait=False, cancel_futures=True)
        self.generation += 1
        self.cancel_preview()
        clear_formatting(self.preview)
        self.preview_pool.shutdown(wait=False, cancel_futures=True)
        self.worker.shutdown(wait=False, cancel_futures=True)
        self.root.after_cancel(self.poll_id)
        self.root.destroy()

    def close(self):
        self.cancel_filename_timer()
        if self.name_only and self.searching:
            self.invalidate_search()
        self.active_list.cancel_click()
        self.active_list.cancel_drag()
        self.staging.cancel_drag()
        self.close_search_wait()
        if self.app:
            self.app.close(self)
        else:
            self.dispose()


def main():
    if sys.argv[1:] == ["--expression-worker"]:
        expressions.worker()
        return 0
    windows.initialize()
    if sys.argv[1:] == ["--uninstall"]:
        from find_app.installation import uninstall
        return uninstall()
    from argparse import ArgumentParser
    parser = ArgumentParser()
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--search-folder")
    group.add_argument("--new-window", action="store_true")
    group.add_argument("--background", action="store_true")
    args = parser.parse_args()
    action = ("folder" if args.search_folder else "new" if args.new_window else
              "background" if args.background else "wake")
    request = dict(action=action, folder=args.search_folder or "")
    data = data_directory()
    set_language(read_language(data))
    instance = windows.Instance(data)
    try:
        if not instance.primary:
            instance.send(request)
            return 0
        root = tk.Tk()
        root.withdraw()
        try:
            app = Application(root, data, instance, FindWindow)
            app.request(request, first=True)
        except Exception as exc:
            messagebox.showerror("MFind 无法启动", str(exc), parent=root)
            root.destroy()
            return 1
        root.mainloop()
        app.writer.shutdown(wait=True, cancel_futures=True)
    finally:
        instance.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
