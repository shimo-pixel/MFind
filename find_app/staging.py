"""Copies tracked separately from the search catalogue."""
from .i18n import tr
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from .desktop import launch
from .embedding import Cancelled
from .filedrop import documents_folder, recycle
from .installation import PORTABLE_DATA, portable_home
from .toolbar import icon_button, sidebar_icon
from .views import WHITE
from . import windows


def default_directory():
    portable = portable_home()
    if portable:
        return portable / PORTABLE_DATA / "Staging"
    home = documents_folder()
    current, legacy = home / "MFind暂存", home / "Find暂存"
    return legacy if not current.exists() and legacy.is_dir() else current


def validate_directory(value):
    path = Path(os.path.normpath(os.path.expandvars(value.strip().strip('"'))))
    if not path.is_absolute() or path == path.parent:
        raise ValueError("请输入暂存文件夹的完整路径，磁盘根目录不能作为暂存位置。")
    if path.exists() and not path.is_dir():
        raise ValueError("暂存位置必须是文件夹。")
    return path


def identity(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            getattr(info, "st_birthtime_ns", info.st_ctime_ns)]


def fingerprint(path):
    if path.is_symlink() or not path.is_file():
        raise OSError("副本已被替换。")
    with path.open("rb") as source:
        before = identity(path.stat())
        if before[:3] != identity(os.fstat(source.fileno()))[:3]:
            raise OSError("检查过程中副本发生变化。")
        sha256 = hashlib.sha256()
        while block := source.read(1024 * 1024):
            sha256.update(block)
        digest = sha256.hexdigest()
        if before != identity(path.stat()):
            raise OSError("检查过程中副本发生变化。")
    return json.dumps([before, digest])


class StagingStore:
    def __init__(self, data):
        self.path = data / "staging.sqlite"

    def connect(self):
        db = sqlite3.connect(self.path)
        db.execute("CREATE TABLE IF NOT EXISTS copies (path TEXT PRIMARY KEY, fingerprint TEXT NOT NULL)")
        return db

    def entries(self):
        if not self.path.exists():
            return []
        with closing(self.connect()) as db:
            return [(Path(path), key) for path, key in db.execute(
                "SELECT path,fingerprint FROM copies ORDER BY rowid DESC")]

    def copy(self, source, directory, stop):
        if not source.is_file():
            raise OSError("原文件不可用。")
        directory.mkdir(parents=True, exist_ok=True)
        if source.parent.resolve() == directory.resolve():
            raise OSError("文件已位于暂存目录。")
        digest = hashlib.sha256()
        with source.open("rb") as stream:
            before = identity(source.stat())
            if before[:3] != identity(os.fstat(stream.fileno()))[:3]:
                raise OSError("文件已被替换，请重试。")
            for number in range(1, 10001):
                name = source.name if number == 1 else f"{source.stem} ({number}){source.suffix}"
                target = directory / name
                try:
                    output = target.open("xb")
                    break
                except FileExistsError:
                    continue
            else:
                raise OSError("找不到可用的副本文件名。")
            created = identity(os.fstat(output.fileno()))[:2]
            try:
                with output:
                    while block := stream.read(1024 * 1024):
                        if stop.is_set():
                            raise Cancelled()
                        output.write(block)
                        digest.update(block)
                if before != identity(source.stat()):
                    raise OSError("复制期间原文件发生变化，请重试。")
                key = json.dumps([identity(target.stat()), digest.hexdigest()])
                with closing(self.connect()) as db, db:
                    db.execute("INSERT OR REPLACE INTO copies VALUES (?,?)", (str(target), key))
            except BaseException:
                try:
                    if identity(target.lstat())[:2] == created:
                        target.unlink()
                except FileNotFoundError:
                    pass
                raise
        return target

    def snapshot_directory(self, directory):
        directory = directory.resolve()
        if directory == directory.parent:
            raise ValueError("请将暂存位置设为专用文件夹，磁盘根目录不能作为清空目标。")
        entries = []
        try:
            children = os.scandir(directory)
        except FileNotFoundError:
            return directory, entries
        with children:
            for child in children:
                path = Path(child.path)
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    continue
                entries.append((path, (info.st_dev, info.st_ino)))
        return directory, entries

    def clear_directory(self, directory, entries, stop, *, protected=None):
        """Recycle the confirmed contents of the current directory only."""
        removed, issues = 0, []
        if os.name == "nt":
            windows.check(windows.ole.CoInitializeEx(None, 2))
        try:
            for path, key in entries:
                if stop.is_set():
                    break
                try:
                    if protected and protected(path):
                        raise OSError("正在更新该项目的索引")
                    info = path.lstat()
                    if (info.st_dev, info.st_ino) != key:
                        raise OSError("确认后项目已被替换")
                    recycle(path)
                    removed += 1
                except FileNotFoundError:
                    continue
                except OSError as error:
                    issues.append(f"{path.name} · {error}")
            missing = []
            for path, fingerprint_key in self.entries():
                try:
                    if path.parent.resolve() != directory:
                        continue
                except (OSError, RuntimeError):
                    continue
                try:
                    path.lstat()
                except FileNotFoundError:
                    missing.append((str(path), fingerprint_key))
                except OSError:
                    continue
            if missing:
                with closing(self.connect()) as db, db:
                    db.executemany("DELETE FROM copies WHERE path=? AND fingerprint=?", missing)
        finally:
            if os.name == "nt":
                windows.ole.CoUninitialize()
        return removed, issues

    def clear(self, stop, *, paths=None, protected=None):
        removed, skipped = 0, []
        if os.name == "nt":
            windows.check(windows.ole.CoInitializeEx(None, 2))
        try:
            chosen = set(paths) if paths is not None else None
            for path, key in self.entries():
                if stop.is_set():
                    break
                if chosen is not None and path not in chosen:
                    continue
                try:
                    if protected and protected(path):
                        raise OSError("正在更新该项目的索引")
                    if path.exists() or path.is_symlink():
                        if fingerprint(path) != key:
                            raise OSError("副本已被修改或替换")
                        recycle(path)
                    with closing(self.connect()) as db, db:
                        db.execute("DELETE FROM copies WHERE path=? AND fingerprint=?", (str(path), key))
                    removed += 1
                except OSError as error:
                    skipped.append(f"{path.name} · {error}")
        finally:
            if os.name == "nt":
                windows.ole.CoUninitialize()
        return removed, skipped


class StagingPane:
    def __init__(self, window, split, layout):
        self.window, self.split = window, split
        self.store = StagingStore(window.data)
        self.height = layout.get("staging_height", 150)
        self.scale = 1
        self.header_height = 24
        self.sashwidth = 8
        self.expanded = layout.get("staging_expanded", True)
        self.shown = tk.BooleanVar(master=split, value=layout.get("staging_visible", True))
        self.frame = frame = tk.Frame(split, bg=WHITE, highlightthickness=2,
                                     highlightbackground=WHITE, highlightcolor=WHITE)
        frame.rowconfigure(1, weight=1)
        frame.columnconfigure(0, weight=1)
        header = self.header = tk.Frame(frame, height=self.header_height, bg=WHITE)
        header.grid(row=0, column=0, sticky="ew")
        header.grid_propagate(False)
        header.rowconfigure(0, weight=1)
        header.columnconfigure(0, weight=1)
        tk.Label(header, text=tr("暂存文件夹"), bg=WHITE, padx=5, anchor="w").grid(row=0, column=0, sticky="ew")
        self.buttons = []
        for i, (symbol, fallback, hint, command) in enumerate((
                ("\ue8b7", "…", "选择存放目录", self.choose),
                ("\ued25", "↗", "打开存放目录", self.open_directory),
                ("\ue738", "−", "将选中的暂存副本移入回收站", self.remove_selected),
                ("\ue74d", "⌫", "清空暂存文件夹", self.clear),
                ("\ue70e", "▾", "折叠或展开", self.fold)), 1):
            button = icon_button(header, symbol, fallback, hint, command)
            header.columnconfigure(i, minsize=23)
            button.grid(row=0, column=i, sticky="nsew")
            self.buttons.append(button)
        self.fold_button = button
        for control, action in zip(self.buttons, ("choose", "open", "remove", "clear", "down")):
            sidebar_icon(control, action)
        body = self.body = tk.Frame(frame)
        body.grid(row=1, column=0, sticky="nsew")
        self.tree = ttk.Treeview(body, columns=("name",), show="", selectmode="extended", cursor="arrow")
        self.tree.column("name", width=110, minwidth=60, anchor="w")
        scroll = ttk.Scrollbar(body, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.tree.bind("<Double-Button-1>", self.open_selected)
        self.tree.bind("<Return>", self.open_selected)
        self.tree.bind("<<TreeviewSelect>>", self.preview)
        self.tree.bind("<Button-1>", self.press)
        self.tree.bind("<Button-3>", self.file_menu)
        self.tree.bind("<B1-Motion>", self.move)
        self.tree.bind("<ButtonRelease-1>", self.release)
        self.tree.bind("<Escape>", self.cancel_drag)
        self.tree.bind("<Unmap>", self.cancel_drag)
        self.pressed = self.dragging = None
        self.apply()
        self.refresh()

    @property
    def directory(self):
        value = self.window.settings.options.get("staging_directory")
        return Path(value) if value else default_directory()

    def refresh(self):
        self.tree.delete(*self.tree.get_children())
        self.paths = {}
        for path, _ in self.store.entries():
            row = self.tree.insert("", "end", values=(path.name if path.is_file() else path.name+"（失效）",))
            self.paths[row] = path
        if not self.paths:
            self.tree.insert("", "end", values=("将文件拖到这里",))

    def contains(self, x, y):
        frame = self.frame
        if not frame.winfo_ismapped():
            return False
        left, top = frame.winfo_rootx(), frame.winfo_rooty()
        return left <= x < left + frame.winfo_width() and top <= y < top + frame.winfo_height()

    def rescale(self, scale):
        self.scale = scale
        self.header_height = round(24*scale)
        self.sashwidth = max(8, round(8*scale))
        self.header.configure(height=self.header_height)
        for i, (button, action) in enumerate(zip(self.buttons, ("choose", "open", "remove", "clear", self.fold_action)), 1):
            button.master.columnconfigure(i, minsize=round(24*scale))
            sidebar_icon(button, action, scale)
        if self.shown.get() and self.expanded:
            self.split.configure(sashwidth=self.sashwidth)
        else:
            self.apply()

    @property
    def fold_action(self):
        return "down" if self.expanded else "up"

    def apply(self):
        self.split.configure(sashwidth=self.sashwidth if self.expanded and self.shown.get() else 0)
        if not self.shown.get():
            self.split.forget(self.frame)
        elif self.expanded:
            self.body.grid()
            self.split.add(self.frame, height=max(75, self.height), minsize=75, stretch="never")
        else:
            self.body.grid_remove()
            self.split.add(self.frame, height=self.header_height+4, minsize=self.header_height+4, stretch="never")
        sidebar_icon(self.fold_button, self.fold_action, self.scale)

    def layout(self):
        height = self.frame.winfo_height() if self.shown.get() and self.expanded else self.height
        return dict(staging_visible=self.shown.get(), staging_height=max(75, height),
                    staging_expanded=self.expanded)

    def remember_height(self):
        self.height = self.layout()["staging_height"]

    def toggle(self):
        # Tk menu updates the variable before the command.
        if not self.shown.get() and self.expanded:
            self.height = max(75, self.frame.winfo_height())
        self.apply()

    def fold(self):
        self.remember_height()
        self.expanded = not self.expanded
        self.apply()

    def reset_layout(self):
        self.shown.set(True)
        self.expanded, self.height = True, 150
        self.apply()

    def choose(self):
        value = filedialog.askdirectory(parent=self.window.root, title=tr("选择暂存文件夹"),
                                         initialdir=self.directory if self.directory.exists() else self.directory.parent)
        if value:
            try:
                directory = validate_directory(value)
            except (ValueError, OSError) as error:
                messagebox.showerror("无效的暂存位置", str(error), parent=self.window.root)
                return
            self.window.settings.options["staging_directory"] = str(directory)
            self.window.persist()
            self.window.status.set(f"暂存文件夹 · {directory}")

    def open_directory(self):
        try:
            path = self.directory
            path.mkdir(parents=True, exist_ok=True)
            launch(path, "system")
        except OSError as error:
            self.window.status.set(str(error))

    def open_selected(self, _event=None):
        path = self.selected()
        if path:
            try:
                launch(path, "system")
            except OSError as error:
                self.window.status.set(str(error))

    def selected(self):
        selection = self.tree.selection()
        focus = self.tree.focus()
        return self.paths.get(focus if focus in selection else selection[0]) if selection else None

    def preview(self, _event):
        path = self.selected()
        if path and path.is_file() and self.window.preview_visible:
            self.window.preview_staged(path)

    def remove_selected(self):
        paths = [self.paths[row] for row in self.tree.selection() if row in self.paths]
        if paths:
            self.remove(paths)
        else:
            self.window.status.set("请先选中要移除的暂存文件。")

    def remove(self, paths, *, confirmed=False):
        if self.window.busy:
            return
        if not confirmed and not messagebox.askokcancel(
                "移除暂存副本", f"将选中的 {len(paths)} 个暂存副本移入回收站？",
                parent=self.window.root):
            return
        self.window.submit(lambda: self.store.clear(self.window.stop, paths=paths, protected=self.window.is_indexing_path),
                           lambda result: self.finish(*result, "已移除暂存副本"), staging=True)

    def file_menu(self, event):
        if self.window.busy:
            return
        row = self.tree.identify_row(event.y)
        path = self.paths.get(row)
        if not path:
            return
        if row not in self.tree.selection():
            self.tree.selection_set(row)
        self.tree.focus(row)
        if len(self.tree.selection()) > 1:
            menu = tk.Menu(self.tree, tearoff=False)
            menu.add_command(label="移除选中的暂存记录", command=self.remove_selected)
            try:
                menu.tk_popup(event.x_root, event.y_root)
            finally:
                menu.grab_release()
                menu.destroy()
            return
        if self.window.native_menu(event, path, on_missing=self.remove_missing):
            return
        menu = tk.Menu(self.tree, tearoff=False)
        menu.add_command(label=tr("打开"), command=self.open_selected)
        menu.add_command(label="从暂存列表移除", command=lambda: self.remove((path,)))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
            menu.destroy()

    def remove_missing(self, path):
        if self.window.busy:
            self.frame.after(100, self.remove_missing, path)
        else:
            self.remove((path,), confirmed=True)

    def press(self, event):
        path = self.paths.get(self.tree.identify_row(event.y))
        self.pressed = (path, event.x_root, event.y_root) if path else None

    def move(self, event):
        if self.dragging is None and self.pressed:
            path, x, y = self.pressed
            dx, dy = windows.drag_threshold()
            if abs(event.x_root-x) >= dx or abs(event.y_root-y) >= dy:
                self.pressed = None
                if not path.is_file():
                    self.window.status.set("文件已移动或无法访问。")
                    return
                self.dragging = path
        if self.dragging is not None and self.window.track_file_drag(
                self.dragging, False, event.x_root, event.y_root, False, from_staging=True):
            self.dragging = None

    def release(self, event):
        self.pressed = None
        if self.dragging is not None:
            path, self.dragging = self.dragging, None
            self.window.track_file_drag(path, False, event.x_root, event.y_root, True, from_staging=True)
            return "break"

    def cancel_drag(self, _event=None):
        self.pressed = None
        if self.dragging is not None:
            self.dragging = None
            self.window.drag_feedback.clear()
            return "break"

    def receive(self, paths):
        if self.window.busy:
            return
        target = self.directory
        copied, issues = [], []
        def action():
            for path in dict.fromkeys(paths):
                try:
                    copied.append(self.store.copy(path, target, self.window.stop))
                except Cancelled:
                    break
                except OSError as error:
                    issues.append(f"{path.name} · {error}")
            return copied, issues
        self.window.submit(action, lambda result: self.finish(len(result[0]), result[1], "已复制"), staging=True)

    def clear(self):
        if self.window.busy:
            return
        try:
            directory, entries = self.store.snapshot_directory(self.directory)
        except (OSError, ValueError, RuntimeError) as error:
            messagebox.showerror("无法清空暂存文件夹", str(error), parent=self.window.root)
            return
        if not entries:
            def done(_result):
                self.finish(0, [], "已回收")
                self.window.status.set("当前暂存文件夹为空")

            self.window.submit(lambda: self.store.clear_directory(directory, entries, self.window.stop),
                               done, staging=True)
            return
        message = (f"将以下文件夹中的 {len(entries)} 项移入 Windows 回收站？\n\n"
                   f"{directory}\n\n包括子文件夹和手动放入的文件。暂存文件夹本身会保留。")
        if not messagebox.askokcancel(tr("清空暂存文件夹"), message, parent=self.window.root):
            return
        self.window.status.set("正在回收暂存文件夹内容…")
        self.window.submit(lambda: self.store.clear_directory(directory, entries, self.window.stop,
                                                            protected=self.window.is_indexing_path),
                           lambda result: self.finish(*result, "已回收"), staging=True)

    def finish(self, count, issues, action):
        windows_open = self.window.app.windows if self.window.app else [self.window]
        for window in windows_open:
            window.staging.refresh()
        self.window.status.set(f"{action} {count} 项" + (f" · 跳过 {len(issues)} 项" if issues else ""))
        if issues:
            messagebox.showwarning(tr("暂存文件夹"), "\n".join(issues[:15]), parent=self.window.root)
