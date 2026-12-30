"""One Tk interpreter, one tray icon and one index writer per user."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
from queue import Queue
import os
from threading import Event
import time
import tkinter as tk
from tkinter import messagebox

from . import windows
from .embedding import Settings, load_settings, save_settings, Cancelled
from .keys import DEFAULTS
from .schedule import Schedule, run_batch


class Application:
    def __init__(self, host, data, instance, factory):
        self.host, self.data, self.instance, self.factory = host, data, instance, factory
        self.windows = []
        self.events, self.commands = Queue(), Queue()
        self.writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix='FindIndex')
        self.staging_writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix='FindStaging')
        self.indexing_paths = ()
        self.stop = Event()
        self.background = None
        self.active_plans = []
        self.tray = None
        self.quitting = False
        self.next_check = 0
        self.next_request = 0
        self.notice = tk.StringVar()
        try:
            self.settings = load_settings(data)
        except (OSError, ValueError, TypeError):
            self.settings = Settings()
            messagebox.showwarning("MFind", "无法读取原设置，请重新配置。")
        self.schedule = Schedule(data)
        if os.name == 'nt':
            try:
                host.iconbitmap(default=str(windows.ICON))
            except tk.TclError:
                from PIL import Image, ImageTk
                with Image.open(windows.ICON) as image:
                    self.icon = ImageTk.PhotoImage(image.resize((48,48)))
                host.iconphoto(True, self.icon)
            host.update_idletasks()
            try:
                self.tray = windows.Tray(host, self.commands)
                self.tray.bind(self.settings.options.get('keys', DEFAULTS).get('wake', DEFAULTS['wake']))
            except (ValueError, OSError) as exc:
                messagebox.showwarning("MFind", str(exc))
        host.after(80, self.poll)

    def create(self, directory=None, local=False, hidden=False):
        root = tk.Toplevel(self.host)
        root.withdraw()
        win = self.factory(root, self.data, self, directory, local)
        if self.windows and not hidden:
            parent = self.windows[-1].root
            if parent.state() == "normal":
                root.geometry(f"+{max(0,parent.winfo_x()+26)}+{max(0,parent.winfo_y()+26)}")
        self.windows.append(win)
        root.bind("<FocusIn>", lambda _: self.recent(win), add="+")
        if not hidden or not self.tray or not self.tray.visible:
            self.show(win)
        return win

    def recent(self, win):
        if win in self.windows and self.windows[-1] != win:
            self.windows.remove(win)
            self.windows.append(win)

    def show(self, win):
        modal = self.host.grab_current()
        if modal:
            modal.lift()
            modal.focus_force()
            return
        win.root.deiconify()
        win.root.lift()
        win.root.focus_force()
        if os.name == 'nt':
            windows.user.SetForegroundWindow(windows.hwnd(win.root))
        win.focus_search()

    def request(self, message, first=False):
        action, path = message["action"], message.get("folder")
        if action == "folder" and path:
            self.create(path, local=True)
        elif first or not self.windows:
            self.create(hidden=action == "background")
        elif action == "new":
            self.create(self.windows[-1].current_folder())
        elif action != "background":
            self.show(self.windows[-1])

    def close(self, win):
        if len(self.windows) == 1:
            if self.tray and self.tray.visible:
                win.root.withdraw()
            else:
                self.quit()
            return
        self.windows.remove(win)
        win.dispose()

    def quit(self):
        if self.quitting:
            return
        self.quitting = True
        self.stop.set()
        if self.tray:
            self.tray.close()
        for win in self.windows:
            win.dispose()
        self.windows.clear()
        self.writer.shutdown(wait=False, cancel_futures=True)
        self.staging_writer.shutdown(wait=False, cancel_futures=True)
        self.host.destroy()

    def settings_changed(self, new):
        old = self.settings
        if self.background and (new.vision != old.vision or new.profile != old.profile or new.api_key != old.api_key):
            self.stop.set()
        if new.authorization != old.authorization:
            new.options = {k:v for k,v in new.options.items() if k != "authorized"}
        save_settings(self.data, new)
        self.settings = new
        for win in self.windows:
            win.settings = new
            if win.index:
                if not new.same_scoring_service(old):
                    win.index.rerank_cache.clear()
                if new.profile != old.profile or new.api_key != old.api_key:
                    win.invalidate_search()
                    win.index.queries.clear()
                    win.index.snapshot = win.index.snapshot_key = None
                    win.has_vectors = win.index.has_vectors(new.profile)
                    win.reset_results()

    def changed(self, origin=None):
        for win in self.windows:
            if win != origin:
                win.needs_refresh = True

    def run_plans(self, plans):
        if self.background is not None:
            return False
        markers = dict(self.settings.options.get("paused_roots", {}))
        paths = self.schedule.paths(plans, markers)
        if not paths:
            self.schedule.finish(plans, time.time())
            self.notice.set("定时任务暂无启用的目录")
            return False
        self.stop = Event()
        self.active_plans = list(plans)
        self.notice.set("正在后台更新索引…")
        def activity(paths):
            self.indexing_paths = tuple(Path(path) for path in paths)

        def run():
            try:
                return run_batch(self.data, paths, self.settings, 'schedule', self.stop,
                                 lambda _: None, lambda row: self.events.put(('record', row)),
                                 markers=markers, activity=activity,
                                 on_oversized=lambda items: self.events.put(('oversized_files', items)))
            finally:
                self.indexing_paths = ()
        self.background = self.writer.submit(run)
        self.background.add_done_callback(lambda future: self.events.put(('batch', future)))
        return True

    def command(self, name):
        win = self.windows[-1]
        if name == 'tray':
            self.tray.popup(self.schedule.paused)
        elif name == 'quit':
            self.quit()
        elif name == 'pause':
            self.schedule.paused = not self.schedule.paused
            if self.schedule.paused and self.background:
                self.stop.set()
            self.schedule.save()
            self.next_check = 0
        elif name == 'new':
            self.create(win.current_folder())
        else:
            self.show(win)
            if name == 'settings':
                win.edit_settings()
            elif name == 'update':
                win.update_all()

    def poll(self):
        try:
            while not self.commands.empty() and not self.quitting:
                self.command(self.commands.get_nowait())
            if self.quitting:
                return
            while not self.events.empty():
                kind, value = self.events.get_nowait()
                if kind == 'record':
                    self.schedule.record(value)
                elif kind == 'oversized_files' and self.windows:
                    win = next((win for win in reversed(self.windows) if win.root.winfo_viewable()), self.windows[-1])
                    win.events.put(('oversized_files', value))
                elif kind == 'batch':
                    self.background = None
                    try:
                        messages, issues = value.result()
                        if issues:
                            self.notice.set("后台更新有提示，请查看更新记录")
                        self.changed()
                    except Cancelled:
                        self.changed()
                    finally:
                        self.schedule.finish(self.active_plans, time.time())
                        self.active_plans = []
                        self.next_check = 0
            if time.monotonic() >= self.next_request:
                self.next_request = time.monotonic() + .45
                for request in self.instance.receive():
                    self.request(request)
            if time.monotonic() >= self.next_check and self.background is None:
                self.next_check = time.monotonic() + 5
                due = self.schedule.due(time.time())
                if due:
                    self.run_plans(due)
                else:
                    self.notice.set(self.schedule.upcoming())
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            self.notice.set(f"后台任务异常：{exc}")
        finally:
            if not self.quitting:
                self.host.after(80, self.poll)
