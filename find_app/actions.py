"""Commands shared by the menu bar, shortcuts, pinned list and directory pane."""
from .i18n import tr
from dataclasses import replace
import os
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk, font

from . import dialogs, windows, expressions
from .exporting import export
from .preferences import Preferences
from .keys import configured, parse
from .views import COLUMN_LABELS
from .ranking import Result
from .library import canonical
from .schedule import roots, root_paused
from .toolbar import sidebar_icon
from .installation import VERSION
from .desktop import center


class WindowActions:
    def menus(self):
        def app_only(handler):
            return lambda: handler(self) if self.app else None
        commands = dict(new=lambda: self.app and self.app.create(self.current_folder()),
                        search=self.focus_search, clear=self.clear_search, address=self.focus_address,
                        mode=self.switch_mode,
                        update=self.prepare, tree=self.toggle_tree, preview=self.toggle_preview,
                        pin=self.toggle_pin, pin_permanent=lambda: self.toggle_pin(True), export=self.export_results, settings=self.edit_settings,
                        close=self.close, quit=self.app.quit if self.app else self.close)
        keys = configured(self.settings.options)
        for seq in getattr(self, 'bound_keys', []):
            self.root.unbind(seq)
        self.bound_keys = []
        def call(fn):
            fn()
            return 'break'
        for key, fn in commands.items():
            if keys[key]:
                seq = parse(keys[key])[0]
                self.root.bind(seq, lambda e, f=fn: call(f))
                self.bound_keys.append(seq)
                if seq == "<Shift-Tab>" and os.name != "nt":
                    self.root.bind("<ISO_Left_Tab>", lambda e, f=fn: call(f))
                    self.bound_keys.append("<ISO_Left_Tab>")
        previous = getattr(self, 'menubar', None)
        self.menubar = bar = tk.Menu(self.root, tearoff=False)
        def menu(label, entries):
            sub = tk.Menu(bar, tearoff=False)
            translated = tr(label)
            bar.add_cascade(label=translated, menu=sub, underline=label.index("(")+1 if translated == label else 0)
            for entry in entries:
                if entry is None:
                    sub.add_separator()
                    continue
                text, handler, *var = entry
                opts = dict(label=tr(text), command=commands.get(handler, handler),
                            accelerator=keys.get(handler, ""))
                if var:
                    sub.add_checkbutton(variable=var[0], **opts)
                else:
                    sub.add_command(**opts)
            return sub
        menu("文件(F)", [("新建窗口", "new"), ("返回上一级", self.up_from_folder), ("添加搜索目录…", self.select),
                         ("导出搜索结果…", "export"), None, ("关闭窗口", "close"), ("退出 MFind", "quit")])
        menu("编辑(E)", [("复制文件或文件夹", self.copy_selection), ("粘贴文件或文件夹", self.paste_selection),
                         ("复制文件名", lambda: self.copy_path(True)), ("复制完整路径", self.copy_path),
                         ("选择打开方式…", lambda: self.open_selected(choose=True)),
                         ("打开所在文件夹", lambda: self.open_selected(folder=True)), None,
                         ("临时置顶 / 取消", "pin"), ("永久置顶 / 取消", "pin_permanent"),
                         ("取消临时置顶", lambda: self.clear_pins("temporary")),
                         ("取消永久置顶", lambda: self.clear_pins("permanent")),
                         ("取消全部置顶", self.clear_pins), ("清空搜索", "clear")])
        menu("搜索(S)", [("切换检索模式", "mode"), ("纯正则表达式", self.mode_changed, self.raw_regex),
                         ("搜索语法帮助", self.syntax)])
        view = menu("查看(V)", [("显示地址栏", self.toggle_address, self.address_check),
                                ("显示搜索目录", "tree", self.tree_check),
                                ("显示暂存文件夹", self.staging.toggle, self.staging.shown),
                                ("显示文件预览", "preview", self.preview_check),
                                ("显示完整路径", self.render, self.full_paths)])
        columns = tk.Menu(view, tearoff=False)
        view.add_cascade(label=tr("显示列"), menu=columns)
        for key, label in COLUMN_LABELS.items():
            columns.add_checkbutton(label=tr(label), variable=self.column_checks[key], command=self.apply_columns,
                                    state="disabled" if key == "name" else "normal")
        view.add_separator()
        view.add_command(label=tr("自动调整全部列宽"), command=self.listing.fit)
        view.add_command(label=tr("保存当前布局"), command=self.save_layout)
        view.add_command(label=tr("恢复默认布局"), command=self.reset_layout)
        menu("索引(I)", [("更新当前目录", "update"), ("更新全部目录", self.update_all),
                         ("已向量化的文件夹…", lambda: dialogs.vector_folders(self)),
                         ("定时更新…", app_only(dialogs.plans)), ("更新记录…", app_only(dialogs.history)),
                         None, ("移除当前搜索目录…", self.remove_selected_root)])
        menu("工具(T)", [("设置…", "settings"), ("API 配置…", lambda: self.edit_settings(1)),
                         ("图片理解…", lambda: self.edit_settings(4)), ("文档分块…", lambda: self.edit_settings(2)),
                         ("快捷键设置…", lambda: dialogs.shortcuts(self)),
                         ("后台运行设置…", lambda: dialogs.background(self))])
        menu("帮助(H)", [("使用帮助", self.help), ("搜索语法", self.syntax), ("关于 MFind", self.about)])
        self.root.configure(menu=bar)
        if previous:
            previous.destroy()

    def mode_changed(self):
        if self.name_only:
            self.raw_regex.set(False)
            self.status.set("文件名检索使用 Everything 的搜索语法。")
            return
        self.status.set("纯正则模式 · 仅搜索本地索引" if self.raw_regex.get() else "自动识别表达式")
        self.regex_label.configure(text="正则" if self.raw_regex.get() else "")
        self.focus_search()

    def syntax(self):
        messagebox.showinfo(tr("搜索语法"), tr(expressions.HELP,
                            "Type / to see search modes, then press Tab and Enter.\n"
                            "/file searches filenames, /keyword searches indexed text, and /vector runs semantic search.\n\n"
                            "Use AND, OR, NOT and parentheses to combine conditions. "
                            'Put an exact phrase in double quotes or a regular expression between slashes.\n'
                            "Filename mode accepts Everything syntax."), parent=self.root)

    def help(self):
        messagebox.showinfo(tr("使用 MFind"), tr("输入目录路径后按 Enter，或从左侧添加目录。\n"
                            "输入关键词或一句话按 Enter 搜索。高级条件见“搜索语法”。\n\n"
                            "单击文件或按 → 展开右侧全文预览，上下键选择文件，双击打开。\n"
                            "单击路径进入所在文件夹，单击图钉置顶。\n"
                            "拖动表头分隔线调整列宽，双击自动适配。\n"
                            "在“索引”设置定时更新，在“工具”配置快捷键和后台授权。\n\n"
                            "关闭最后一个窗口会隐藏到托盘。使用“文件 → 退出 MFind”彻底退出。",
                            "Add a search folder or enter a path. Type a query and press Enter.\n\n"
                            "Click a file or press Right to preview it. Double-click to open it. "
                            "Use the pin icon to keep it at the top. Double-click column dividers to auto-fit.\n\n"
                            "Manage scheduled updates under Index and shortcuts under Tools. "
                            "Use File → Exit MFind to quit the application."), parent=self.root)

    def about(self):
        d, b = dialogs.panel(self, tr("关于 MFind"))
        if os.name == 'nt':
            from PIL import Image, ImageTk
            with Image.open(windows.ICON) as im:
                d.logo = ImageTk.PhotoImage(im.resize((64, 64)))
            ttk.Label(b, image=d.logo).pack(pady=6)
        ttk.Label(b, text=f"MFind   {VERSION}", font=("Microsoft YaHei UI",14,"bold")).pack()
        ttk.Label(b, text=f"本地文件检索 · 向量搜索 · Rerank 精排\n\n本地索引和设置\n{self.data}",
                  justify="center", wraplength=480).pack(pady=14)
        ttk.Button(b, text=tr("确定"), command=d.destroy).pack()
        center(d, self.root)

    def current_folder(self):
        return self.index.directory if self.index else None

    def toggle_address(self):
        self.toolbar.show_address(self.address_check.get())

    def focus_address(self):
        if not self.address_check.get():
            self.address_check.set(True)
            self.toggle_address()
        self.address.focus_set()
        self.address.selection_range(0, "end")
        return 'break'

    def jump(self, *_):
        if self.busy:
            self.status.set("请等待当前操作完成。")
            return
        value = os.path.expandvars(self.directory_text.get().strip().strip('"'))
        path = Path(value).expanduser()
        if not value or not path.is_absolute():
            self.status.set("请输入完整的文件夹路径。")
            self.focus_address()
            return
        if self.name_only:
            self.open_filename_folder(path)
        else:
            self.activate(path, local=True)

    def toggle_tree(self):
        if self.left_visible:
            self.left_width = max(160, self.left.winfo_width())
            self.panes.forget(self.left)
        else:
            self.panes.add(self.left, before=self.middle, width=self.left_width, minsize=160, stretch="never")
        self.left_visible = not self.left_visible
        self.tree_check.set(self.left_visible)

    def apply_columns(self):
        self.listing.visible = {key for key, var in self.column_checks.items() if var.get()}
        if self.listing.sort_key not in self.listing.visible:
            self.listing.sort_key = None
            self.filter_results()
        else:
            self.listing.measured = None
            self.listing.draw()

    def reset_layout(self):
        self.address_check.set(False)
        self.toggle_address()
        if not self.left_visible:
            self.toggle_tree()
        if self.preview_visible:
            self.toggle_preview()
        self.root.state("normal")
        self.root.geometry("1210x754")
        self.left_width = 213
        self.panes.paneconfigure(self.left, width=213)
        self.preview_width = 310
        self.full_paths.set(True)
        for var in self.column_checks.values():
            var.set(True)
        self.staging.reset_layout()
        self.listing.widths.clear()
        self.apply_columns()
        self.render()
        self.settings.layout = {}
        self.persist()
        self.status.set("已恢复默认布局")

    def root_paused(self, path):
        return root_paused(path, self.settings.options.get("paused_roots", {}))

    def visible_roots(self, paths):
        return [p for p in paths if not self.root_paused(p)]

    def resume_root(self, path):
        markers = self.settings.options.setdefault("paused_roots", {})
        markers[canonical(path)] = False
        if self.app:
            self.app.next_check = 0

    def clear_roots(self):
        if self.busy or not self.roots:
            return
        markers = self.settings.options.setdefault("paused_roots", {})
        for path in roots(self.data):
            markers[canonical(path)] = True
        if self.app:
            for plan in self.app.schedule.plans:
                for path in plan.get("paths", ()):
                    markers[canonical(path)] = True
            if self.app.background:
                self.app.stop.set()
        self.settings.directory = ""
        self.index = None
        self.roots = []
        self.browsing = []
        self.filename_folder, self.filename_browsing = None, None
        self.filename_return = None
        self.directory_text.set("")
        self.refresh_tree()
        self.clear_search()
        self.set_busy(False)
        self.persist()
        if self.app:
            self.app.changed(self)
        self.status.set(tr("已清空搜索目录 · 索引已保留"))

    def adjust_dpi(self):
        dpi = windows.dpi(self.root)
        if dpi == self.dpi:
            return
        self.dpi = dpi
        scale = dpi/96
        # A single point-to-pixel conversion per monitor. Tk scaling is
        # interpreter-wide, so each window owns its pixel-sized fonts.
        icon_font = font.nametofont("TkIconFont", root=self.root).actual()
        points = icon_font["size"]
        pixels = round((points*96/72 if points > 0 else -points)*scale)
        family = icon_font["family"]
        face = (family, -pixels)
        if not hasattr(self, "scaled_widgets"):
            self.scaled_widgets = []
            def collect(parent):
                for widget in parent.winfo_children():
                    if isinstance(widget, (tk.Toplevel, tk.Menu)):
                        continue
                    if isinstance(widget, (tk.Label, tk.Button)):
                        self.scaled_widgets.append(widget)
                    if isinstance(widget, (ttk.Label, ttk.Button)):
                        base = widget.cget("style") or widget.winfo_class()
                        widget.configure(style=f"Win{id(self)}.{base}")
                    collect(widget)
            collect(self.root)
        for widget in self.scaled_widgets:
            widget.configure(font=face)
        self.preview_title.configure(font=(*face, "bold"))
        self.toolbar.configure(scale, face)
        self.staging.rescale(scale)
        self.scale_sidebar_buttons(scale)
        self.listing.rescale(scale, family, pixels)
        for header, button in self.pane_headers:
            header.configure(height=self.listing.header_height)
            header.columnconfigure(int(button.grid_info()["column"]), minsize=round(25*scale))
            sidebar_icon(button, "close", scale)
        self.listing.draw()
        style = ttk.Style(self.root)
        for base in ("TLabel", "Muted.TLabel", "TButton"):
            style.configure(f"Win{id(self)}.{base}", font=face)
        style.configure(self.tree_style, rowheight=self.listing.height, font=face)
        for widget in (self.preview, self.address, self.search_entry):
            widget.configure(font=face)
        self.panes.configure(sashwidth=max(8, round(8*scale)))
        from .desktop import shell_icon
        self.folder_icon = shell_icon("", True, size=round(16*scale))
        self.refresh_tree_icons()

    def refresh_tree_icons(self):
        icon = self.folder_icon
        for node in self.tree_paths:
            if self.tree.exists(node):
                self.tree.item(node, image=icon or "")

    def scale_sidebar_buttons(self, scale):
        for button, action in ((self.choose_button, "add"), (self.remove_root_button, "remove"),
                               (self.clear_roots_button, "clear"), (self.refresh_roots_button, "refresh")):
            button.master.columnconfigure(int(button.grid_info()["column"]), minsize=round(25*scale))
            sidebar_icon(button, action, scale)

    def remove_selected_root(self):
        if not self.busy:
            paths = [self.tree_paths[node] for node in self.tree.selection() if node in self.tree_paths]
            if paths:
                self.remove_roots(paths)
            else:
                self.status.set("请在左侧选中要移除的搜索目录。")

    def edit_settings(self, tab=0):
        if not self.busy:
            dialog = Preferences(self)
            dialog.tabs.select(tab)

    def result_base(self):
        return (self.filename_folder if self.name_only else None) or self.current_folder()

    def display_path(self, item):
        path = Path(item.path)
        root = self.result_base()
        return path if path.is_absolute() or root is None else root / path

    def pin_level(self, item):
        if item.is_dir or not (self.permanent_pins or self.temporary_pins):
            return None
        path = self.display_path(item)
        if path in self.permanent_pins:
            return "permanent"
        if path in self.temporary_pins:
            return "temporary"
        return None

    def absolute(self, item):
        path = Path(item.path)
        if path.is_absolute():
            if not item.external and path not in self.permanent_pins and path not in self.temporary_pins:
                raise OSError("未识别的置顶文件。")
            return path
        root = self.result_base()
        if root is None or '..' in path.parts:
            raise OSError("文件路径无效。")
        return root / path

    @property
    def pins(self):
        return {**self.permanent_pins, **self.temporary_pins}

    def load_permanent_pins(self):
        pins = {}
        for value in self.settings.options.get("permanent_pins", ()):
            path = Path(value)
            if not path.is_absolute():
                continue
            try:
                info = path.stat()
            except OSError:
                info = None
            pins[path] = Result(str(path), "", False, None, False,
                                modified=info.st_mtime_ns if info else 0, size=info.st_size if info else None,
                                missing=info is None)
        self.permanent_pins = pins
        for path in pins:
            self.temporary_pins.pop(path, None)

    def save_permanent_pins(self):
        self.settings.options["permanent_pins"] = [str(path) for path in self.permanent_pins]
        if self.app:
            for window in self.app.windows:
                if window is not self:
                    window.permanent_pins = self.permanent_pins.copy()
                    for path in self.permanent_pins:
                        window.temporary_pins.pop(path, None)
                    window.listing.schedule_pin_reorder()
        if getattr(self, "pin_save_id", None) is None:
            self.pin_save_id = self.root.after(40, self.flush_pin_settings)

    def flush_pin_settings(self):
        if getattr(self, "pin_save_id", None) is not None:
            self.root.after_cancel(self.pin_save_id)
            self.pin_save_id = None
            self.persist()

    def toggle_pin(self, permanent=False, item=None, *, refresh=True):
        item = item if item is not None else self.active_list.selected
        if not item or item.is_dir:
            self.status.set("请先选中一个文件。")
            return
        path = self.display_path(item)
        if not path.is_absolute():
            return
        if permanent:
            if path in self.permanent_pins:
                del self.permanent_pins[path]
            else:
                self.temporary_pins.pop(path, None)
                self.permanent_pins[path] = replace(item, path=str(path))
        elif path in self.temporary_pins:
            del self.temporary_pins[path]
        elif path not in self.permanent_pins:
            self.temporary_pins[path] = replace(item, path=str(path))
        else:
            return
        if refresh:
            self.render(pins_changed=True)
        if permanent:
            self.save_permanent_pins()

    def clear_pins(self, scope=None):
        if scope != "permanent":
            self.temporary_pins.clear()
        if scope != "temporary":
            self.permanent_pins.clear()
            self.save_permanent_pins()
        self.render()

    def export_results(self):
        if not self.has_searched or self.busy or not self.index:
            self.status.set("请在搜索完成后导出结果。")
            return
        path = filedialog.asksaveasfilename(parent=self.root, title="导出全部分页的搜索结果",
                                            defaultextension=".xlsx", initialfile="MFind 搜索结果",
                                            filetypes=[("Excel 工作簿","*.xlsx"), ("UTF-8 CSV","*.csv")])
        if not path:
            return
        extra = bool(self.pins) and messagebox.askyesno("导出搜索结果", "额外包含未命中的置顶文件？",
                                                        default="no", parent=self.root)
        directory, items, pins = self.index.directory, list(self.results), self.pins.copy()
        self.status.set("正在导出…")
        self.submit(lambda: export(path, directory, items, pins, extra),
                    lambda _: self.status.set("已导出到 " + path))

    def native_menu(self, event, path, *, on_missing=None):
        if self.is_indexing_path(path):
            self.status.set("该文件或目录正在更新索引")
            return False
        if os.name != 'nt':
            return False
        try:
            result = windows.context_menu(self.root, path, event.x_root, event.y_root,
                                          can_invoke=lambda: not self.is_indexing_path(path))
            if result == "blocked":
                self.status.set("该文件或目录正在更新索引")
                return True
            if result == "rename":
                name = simpledialog.askstring("重命名", "新名称", initialvalue=path.name, parent=self.root)
                if not name or name == path.name:
                    return True
                if name in (".","..") or Path(name).name != name or ":" in name:
                    raise ValueError("请输入有效文件名。")
                if self.is_indexing_path(path):
                    self.status.set("该文件或目录正在更新索引")
                    return True
                path.rename(path.with_name(name))
            if result:
                callback = on_missing or self.check_path
                retries = 240 if result == "delete" else 8 if result == "invoked" else 0
                self.root.after_idle(self.watch_shell_path, path, callback, retries)
            return True
        except (OSError, ValueError) as exc:
            self.status.set(f"系统菜单操作失败，使用基础菜单 · {exc}")
            return False

    def watch_shell_path(self, path, callback, retries):
        try:
            path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            callback(path)
        except OSError:
            return
        else:
            if retries:
                self.root.after(250, self.watch_shell_path, path, callback, retries-1)

    def hide_missing_path(self, path):
        self.browsing = [item for item in self.browsing if not self.display_path(item).is_relative_to(path)]
        if self.filename_browsing is not None:
            self.filename_browsing = [item for item in self.filename_browsing
                                      if not self.display_path(item).is_relative_to(path)]
        if self.filename_folder and self.filename_folder.is_relative_to(path):
            self.filename_folder, self.filename_browsing = None, None
        self.show_results([item for item in self.all_results if not self.display_path(item).is_relative_to(path)])
        for node, folder in list(self.tree_paths.items()):
            if folder.is_relative_to(path):
                self.tree_paths.pop(node, None)
                if self.tree.exists(node):
                    self.tree.delete(node)

    def check_path(self, path):
        if self.busy:
            self.root.after(100, self.watch_shell_path, path, self.check_path, 0)
            return
        index = self.index
        self.hide_missing_path(path)
        if index is None:
            return
        self.status.set("文件或目录已删除或移动，正在同步索引…")

        def done(changed):
            if not changed:
                self.needs_refresh = True
                return
            windows_open = self.app.windows if self.app else [self]
            for win in windows_open:
                if win is not self and not win.busy and win.index:
                    win.hide_missing_path(path)
                win.needs_refresh = True
            self.status.set("已同步文件和搜索目录")

        if self.app or self.update_stop is not None:
            future = self.index_writer.submit(index.forget_missing, path)
            future.add_done_callback(lambda result: self.events.put(("catalogue_done", (result, done))))
        else:
            self.submit(lambda: index.forget_missing(path), done)
