"""Native Windows installation wizard for MFind."""
from find_app.i18n import LANGUAGES, language, save_language, set_language, tr
from pathlib import Path
from queue import Empty, Queue
import subprocess
import sys
from threading import Thread
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageTk

from find_app.installation import (APP_NAME, EXE_NAME, EXPLORER, MARKER, VERSION, default_dir,
                                   install, known_folder, marker, preferred_data_path, registry_enabled, validate_target)
from find_app.windows import ICON
from find_app.everything_component import install_component


class Wizard:
    PAGES = {
        "location": ("选择安装位置", "指定 MFind 程序文件的安装目录。", "下一步(N)"),
        "options": ("安装选项", "选择需要安装的附加功能。", "安装(I)"),
        "install": ("正在安装", "请稍候，正在安装 MFind。", "安装(I)"),
        "finish": ("安装完成", f"MFind {VERSION} 安装向导已完成。", "完成(F)"),
    }

    def __init__(self, root, source):
        self.root, self.source = root, source
        self.queue = Queue()
        root.withdraw()
        root.title(tr("安装 - ", "Setup - ") + f"{APP_NAME} {VERSION}")
        root.protocol("WM_DELETE_WINDOW", self.cancel)
        root.resizable(False, False)
        root.option_add("*Font", ("Microsoft YaHei UI", 9))
        root.configure(bg="#f0f0f0")
        root.columnconfigure(0, weight=1)
        root.rowconfigure(2, weight=1)
        style = ttk.Style(root)
        if "vista" in style.theme_names():
            style.theme_use("vista")
        style.configure(".", font=("Microsoft YaHei UI", 9), foreground="#171717")
        style.configure("SetupNote.TLabel", foreground="#626262")
        folder = default_dir()
        existing = marker(folder)
        shortcuts = {Path(p) for p in existing["shortcuts"]} if existing else set()
        desktop = known_folder(16)
        self.folder = tk.StringVar(master=root, value=str(folder))
        self.desktop = tk.BooleanVar(master=root, value=any(
            (desktop / f"{name}.lnk") in shortcuts for name in (APP_NAME, "Find", "Find 文件搜索")))
        self.explorer = tk.BooleanVar(master=root, value=registry_enabled(EXPLORER[0]) if existing else True)
        self.run = tk.BooleanVar(master=root, value=True)
        self.everything = tk.BooleanVar(master=root, value=False)
        self.component_note = ""

        header = tk.Frame(root, bg="white")
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(1, weight=1)
        size = round(root.winfo_fpixels("27p"))
        with Image.open(ICON) as source_icon:
            logo = source_icon.convert("RGBA").resize((size, size), Image.Resampling.LANCZOS)
        self.logo = ImageTk.PhotoImage(logo, master=root)
        tk.Label(header, image=self.logo, bg="white", bd=0).grid(
            row=0, column=0, rowspan=2, padx=(16, 11), pady=10)
        self.heading = tk.Label(header, bg="white", fg="#151b22", font=("Microsoft YaHei UI", 11, "bold"))
        self.heading.grid(row=0, column=1, sticky="sw", pady=(7, 0))
        self.subtitle = tk.Label(header, bg="white", fg="#535b63", anchor="w")
        self.subtitle.grid(row=1, column=1, sticky="nw", pady=(0, 8))
        ttk.Separator(root).grid(row=1, column=0, sticky="ew")

        body = ttk.Frame(root, padding=(16, 12, 16, 8))
        body.grid(row=2, column=0, sticky="nsew")
        body.columnconfigure(0, weight=1, minsize=round(root.winfo_fpixels("365p")))
        body.rowconfigure(0, weight=1)
        self.pages = {}
        for name in self.PAGES:
            panel = self.pages[name] = ttk.Frame(body)
            panel.grid(row=0, column=0, sticky="nsew")
            getattr(self, f"build_{name}")(panel)
        root.update_idletasks()
        body.rowconfigure(0, minsize=max(panel.winfo_reqheight() for panel in self.pages.values()))
        for panel in self.pages.values():
            panel.grid_remove()

        version = ttk.Frame(root, padding=(15, 0))
        version.grid(row=3, column=0, sticky="ew")
        version.columnconfigure(1, weight=1)
        ttk.Label(version, text=f"{APP_NAME} {VERSION}", style="SetupNote.TLabel").grid(row=0, column=0)
        ttk.Separator(version).grid(row=0, column=1, sticky="ew", padx=(8, 0))
        buttons = ttk.Frame(root, padding=(15, 8, 15, 12))
        buttons.grid(row=4, column=0, sticky="ew")
        self.cancel_button = ttk.Button(buttons, text=tr("取消"), command=self.cancel, width=10)
        self.cancel_button.pack(side="right", padx=(9, 0))
        self.go = ttk.Button(buttons, command=self.proceed, width=10, default="active")
        self.go.pack(side="right")
        self.previous = ttk.Button(buttons, text=tr("上一步(P)"), command=self.back, width=10, underline=4)
        self.previous.pack(side="right", padx=(0, 6))
        root.bind("<Return>", self.proceed)
        root.bind("<KP_Enter>", self.proceed)
        root.bind("<Escape>", self.cancel)
        for key, page in (("n", "location"), ("i", "options"), ("f", "finish")):
            root.bind(f"<Alt-{key}>", lambda _, stage=page: self.proceed() if self.page == stage else None)
        root.bind("<Alt-p>", lambda _: self.back())
        root.bind("<Alt-b>", lambda _: self.choose() if self.page == "location" else None)
        self.page = "location"
        self.show("location")
        root.update_idletasks()
        x = max(0, (root.winfo_screenwidth() - root.winfo_reqwidth()) // 2)
        y = max(0, (root.winfo_screenheight() - root.winfo_reqheight()) // 2)
        root.geometry(f"+{x}+{y}")
        root.deiconify()
        self.go.focus_set()

    def build_location(self, panel):
        group = ttk.LabelFrame(panel, text=tr("目标文件夹"), padding=(11, 8))
        group.pack(fill="x")
        group.columnconfigure(0, weight=1)
        self.entry = ttk.Entry(group, textvariable=self.folder, width=43)
        self.entry.grid(row=0, column=0, sticky="ew")
        ttk.Button(group, text=tr("浏览(B)…"), command=self.choose, underline=3).grid(row=0, column=1, padx=(8, 0))
        ttk.Label(group, text=tr("如需安装到其他文件夹，请单击“浏览”。"), style="SetupNote.TLabel").grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(5, 0))
        note = ttk.Frame(panel)
        note.pack(anchor="w", pady=(10, 0))
        ttk.Label(note, text="ⓘ", foreground="#2978bb").pack(side="left", anchor="n", padx=(0, 7))
        ttk.Label(note, text=tr("本次安装仅适用于当前 Windows 用户。\n升级前请从系统托盘退出旧版，并选择原安装目录。",
                               "Install for the current Windows user.\nTo upgrade, exit the previous version and select its install folder."),
                  justify="left").pack(side="left")
        ttk.Label(panel, text=tr("已有的索引和设置将会保留。"), style="SetupNote.TLabel").pack(
            side="bottom", anchor="w", pady=(10, 2))

    def build_options(self, panel):
        shortcuts = ttk.LabelFrame(panel, text=tr("快捷方式与系统集成"), padding=(11, 6))
        shortcuts.pack(fill="x", pady=(0, 8))
        self.start_menu = tk.BooleanVar(master=self.root, value=True)
        ttk.Checkbutton(shortcuts, text=tr("创建开始菜单快捷方式"), variable=self.start_menu,
                        state="disabled").pack(anchor="w", pady=1)
        desktop = ttk.Checkbutton(shortcuts, text=tr("创建桌面快捷方式"), variable=self.desktop)
        desktop.pack(anchor="w", pady=1)
        explorer = ttk.Checkbutton(shortcuts, text=tr("添加资源管理器文件夹右键菜单"), variable=self.explorer)
        explorer.pack(anchor="w", pady=1)

        component = ttk.LabelFrame(panel, text=tr("扩展组件"), padding=(11, 6))
        component.pack(fill="x")
        everything = ttk.Checkbutton(component, text=tr("安装 Everything 全盘文件名检索"), variable=self.everything)
        everything.pack(anchor="w")
        ttk.Label(component, text=tr("随包附带，首次安装可能需要管理员授权。"),
                  style="SetupNote.TLabel").pack(anchor="w", padx=(20, 0), pady=(2, 0))

    def build_install(self, panel):
        row = ttk.Frame(panel)
        row.pack(fill="x")
        self.install_status = tk.StringVar(master=self.root)
        self.percent = tk.StringVar(master=self.root)
        ttk.Label(row, textvariable=self.install_status).pack(side="left")
        ttk.Label(row, textvariable=self.percent).pack(side="right")
        self.progress = ttk.Progressbar(panel, maximum=100)
        self.progress.pack(fill="x", pady=(5, 9))
        log_frame = ttk.Frame(panel)
        log_frame.pack(fill="both", expand=True)
        self.install_log = tk.Text(log_frame, width=1, height=5, wrap="word", state="disabled",
                                   font=("Microsoft YaHei UI", 9), bg="white", fg="#333333",
                                   padx=7, pady=5, relief="solid", borderwidth=1)
        scrollbar = ttk.Scrollbar(log_frame, command=self.install_log.yview)
        self.install_log.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.install_log.pack(fill="both", expand=True)

    def build_finish(self, panel):
        row = ttk.Frame(panel)
        row.pack(fill="x", pady=(8, 0))
        ttk.Label(row, text="✓", foreground="#258a43", font=("Segoe UI", 23, "bold")).pack(
            side="left", anchor="n", padx=(2, 12))
        content = ttk.Frame(row)
        content.pack(side="left", fill="x", expand=True)
        ttk.Label(content, text=tr("MFind 已成功安装到您的计算机。"),
                  font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w")
        self.finish_message = ttk.Label(content, wraplength=390, justify="left")
        self.finish_message.pack(anchor="w", pady=(5, 0))
        ttk.Checkbutton(content, text=tr("运行 MFind"), variable=self.run).pack(anchor="w", pady=(12, 0))

    def show(self, page):
        self.pages[self.page].grid_remove()
        self.page = page
        self.pages[page].grid()
        heading, subtitle, action = self.PAGES[page]
        self.heading.configure(text=tr(heading))
        self.subtitle.configure(text=tr(subtitle))
        self.go.configure(text=tr(action), underline=(4 if page == "location" else 3) if language() == "zh" else 0)
        self.go.state(["disabled" if page == "install" else "!disabled"])
        self.previous.state(["!disabled" if page == "options" else "disabled"])
        self.cancel_button.state(["disabled" if page == "install" else "!disabled"])
        if page == "finish":
            self.previous.pack_forget()
            self.cancel_button.pack_forget()
        if page != "install":
            self.go.focus_set()

    def choose(self):
        current = Path(self.folder.get())
        start = current if current.is_dir() else current.parent
        name = filedialog.askdirectory(parent=self.root, title=tr("选择安装位置"),
                                       initialdir=start if start.is_dir() else Path.home())
        if name:
            path = Path(name)
            self.folder.set(str(path if path.name.casefold() == APP_NAME.casefold() or (path / MARKER).is_file()
                                else path / APP_NAME))

    def cancel(self, *_):
        if self.page == "finish" or (self.page != "install" and messagebox.askyesno(
                tr("退出 MFind 安装程序"), tr("确定要退出安装程序吗？"), parent=self.root, default="no")):
            self.root.destroy()
        return "break"

    def back(self):
        if self.page == "options":
            self.show("location")
        return "break"

    def proceed(self, *_):
        if self.page == "location":
            try:
                target = Path(self.folder.get().strip().strip('"'))
                if not target.is_absolute():
                    raise ValueError("请输入完整的安装路径。")
                self.target = target.resolve()
                validate_target(self.target)
            except (OSError, ValueError, RuntimeError) as error:
                messagebox.showerror(tr("安装位置"), str(error), parent=self.root)
                self.entry.focus_set()
                return "break"
            self.show("options")
        elif self.page == "options":
            self.begin_install()
        elif self.page == "finish":
            if self.run.get():
                try:
                    subprocess.Popen([str(self.target / EXE_NAME)], cwd=self.target)
                except OSError as error:
                    messagebox.showerror(tr("无法启动 MFind"), str(error), parent=self.root)
                    return "break"
            self.root.destroy()
        return "break"

    def log_progress(self, message):
        message = tr(message)
        if self.install_status.get() == message:
            return
        self.install_status.set(message)
        self.install_log.configure(state="normal")
        self.install_log.insert("end", message + "\n")
        self.install_log.see("end")
        self.install_log.configure(state="disabled")

    def begin_install(self):
        self.progress.configure(value=0)
        self.percent.set("0%")
        self.component_note = ""
        self.install_status.set("")
        self.install_log.configure(state="normal")
        self.install_log.delete("1.0", "end")
        self.install_log.configure(state="disabled")
        self.log_progress("正在准备安装文件…")
        self.show("install")
        desktop, explorer, component = self.desktop.get(), self.explorer.get(), self.everything.get()
        ui_language = language()

        def work():
            try:
                install(self.source, self.target, desktop, self.queue.put, explorer)
                save_language(preferred_data_path(known_folder(28)), ui_language)
                if component:
                    try:
                        self.queue.put(install_component())
                    except OSError as error:
                        self.queue.put(f"Everything 安装未完成。\n{error}")
                self.queue.put(None)
            except Exception as error:
                self.queue.put(error)

        Thread(target=work).start()
        self.root.after(45, self.poll)

    def poll(self):
        try:
            while True:
                result = self.queue.get_nowait()
                if isinstance(result, Exception):
                    self.show("options")
                    messagebox.showerror(tr("安装失败"), str(result), parent=self.root)
                    return
                if result is None:
                    self.progress.configure(value=100)
                    self.percent.set("100%")
                    self.log_progress("安装完成。")
                    self.finish_message.configure(text="单击“完成”关闭安装程序。" +
                                                  ("\n\n" + self.component_note if self.component_note else ""))
                    self.show("finish")
                    return
                if isinstance(result, str):
                    self.component_note = result
                else:
                    value = min(int(result), 99)
                    self.progress.configure(value=value)
                    self.percent.set(f"{value}%")
                    message = ("正在完成安装…" if result >= 100 else "正在配置 Windows 快捷方式与集成…"
                               if result >= 94 else "正在复制 MFind 程序文件…")
                    self.log_progress(message)
        except Empty:
            self.root.after(45, self.poll)


def select_language(owner):
    picker = tk.Toplevel(owner)
    picker.title("MFind · 安装语言 / Setup language")
    picker.resizable(False, False)
    body = ttk.Frame(picker, padding=16)
    body.pack()
    ttk.Label(body, text="请选择安装语言 / Choose your setup language").pack(anchor="w", pady=(0, 8))
    combo = ttk.Combobox(body, values=list(LANGUAGES.values()), state="readonly", width=24)
    combo.current(0)
    combo.pack(fill="x")
    selection = None

    def apply(_event=None):
        nonlocal selection
        selection = list(LANGUAGES)[combo.current()]
        picker.destroy()

    ttk.Button(body, text="OK", command=apply).pack(side="right", pady=(12, 0))
    ttk.Button(body, text="取消 / Cancel", command=picker.destroy).pack(side="right", padx=8, pady=(12, 0))
    picker.bind("<Return>", apply)
    picker.bind("<Escape>", lambda _: picker.destroy())
    picker.update_idletasks()
    picker.geometry(f"+{(picker.winfo_screenwidth()-picker.winfo_reqwidth())//2}"
                    f"+{(picker.winfo_screenheight()-picker.winfo_reqheight())//2}")
    combo.focus_set()
    owner.wait_window(picker)
    return selection


if __name__ == "__main__":
    window = tk.Tk()
    window.withdraw()
    try:
        window.iconbitmap(default=str(ICON))
    except tk.TclError:
        pass
    try:
        chosen = select_language(window)
        if chosen is None:
            window.destroy()
            sys.exit(0)
        set_language(chosen)
        Wizard(window, Path(__file__).resolve().parent / "payload")
        window.mainloop()
    except Exception as error:
        messagebox.showerror(tr("安装失败"), str(error), parent=window)
        sys.exit(1)
