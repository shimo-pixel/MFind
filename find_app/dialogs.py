"""Window-scoped actions and application-level preferences."""
from .i18n import tr
from pathlib import Path
import os
import sys
import time
import sqlite3
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from .desktop import center
from . import installation
from .index import Index
from .keys import configured, COMMANDS, DEFAULTS, validate
from .schedule import next_run, fmt, roots
from .toolbar import help_icon


def panel(win, title):
    dialog = tk.Toplevel(win.root)
    dialog.withdraw()
    dialog.title(tr(title))
    dialog.bind("<Escape>", lambda _: dialog.destroy())
    body = ttk.Frame(dialog, padding=16)
    body.pack(fill="both", expand=True)
    return dialog, body


def check(win, title, message):
    return messagebox.askokcancel(tr(title), tr(message), parent=win)


def shortcuts(win):
    d, body = panel(win, tr("快捷键设置"))
    current = configured(win.settings.options)
    values = {}
    def capture(event, key):
        sym = event.keysym
        if sym == "Tab" and not event.state & (1 | 4 | (0x20000 if os.name == "nt" else 8)):
            return
        if sym in ('BackSpace', 'Delete'):
            values[key].set("")
        elif sym not in ('Control_L','Control_R','Alt_L','Alt_R','Shift_L','Shift_R'):
            mods = [name for flag, name in ((4, "Ctrl"), (0x20000 if os.name=='nt' else 8, "Alt"),
                                            (1, "Shift")) if event.state & flag]
            name = {"comma": ",", "Escape": "Esc", "Tab": "Tab", "ISO_Left_Tab": "Tab"}.get(sym, sym.upper())
            values[key].set("+".join([*mods, name]))
        return "break"

    for i, (key, (title, default)) in enumerate(COMMANDS.items()):
        ttk.Label(body, text=title).grid(row=i, column=0, sticky="w", padx=(0, 32), pady=3)
        values[key] = var = tk.StringVar(value=current.get(key, default))
        entry = ttk.Entry(body, textvariable=var, state="readonly", width=22)
        entry.grid(row=i, column=1, sticky="ew")
        entry.bind("<KeyPress>", lambda e, k=key: capture(e, k))
        ttk.Button(body, text="清除", width=5, command=lambda v=var: v.set("")).grid(row=i, column=2, padx=6)
    def save():
        keys = {k:v.get() for k,v in values.items()}
        try:
            validate(keys)
            if win.app and win.app.tray:
                win.app.tray.bind(keys['wake'])
            win.settings.options['keys'] = keys
            win.persist()
            for window in win.app.windows if win.app else [win]:
                window.menus()
            d.destroy()
        except (ValueError, tk.TclError) as exc:
            messagebox.showerror(tr("快捷键设置"), str(exc), parent=d)
    bar = ttk.Frame(body)
    bar.grid(row=len(values), column=0, columnspan=3, sticky="ew", pady=(14,0))
    ttk.Button(bar, text=tr("恢复默认"), command=lambda: [v.set(DEFAULTS[k]) for k,v in values.items()]).pack(side="left")
    ttk.Button(bar, text=tr("保存"), command=save).pack(side="right")
    center(d, win.root)


def background(win):
    d, body = panel(win, tr("后台运行设置"))
    opts = win.settings.options
    profile = win.settings.profile
    portable = installation.portable_home() is not None
    startup = tk.BooleanVar(value=not portable and installation.registry_enabled(installation.RUN, installation.PRODUCT))
    explorer = tk.BooleanVar(value=not portable and installation.registry_enabled(installation.EXPLORER[0]))
    authorize = tk.BooleanVar(value=opts.get('authorized') == win.settings.authorization)
    for label, var in [("登录 Windows 时在托盘启动 MFind", startup),
                       ("在资源管理器文件夹右键菜单中添加 MFind", explorer),
                       ("允许所有定时计划自动生成向量", authorize)]:
        button = ttk.Checkbutton(body, text=tr(label), variable=var)
        if portable and var in (startup, explorer):
            button.state(["disabled"])
        button.pack(anchor="w", pady=6)
    ttk.Label(body, text="关闭最后一个窗口时隐藏到托盘。彻底退出后定时任务停止。\n"
              "未授权时，定时任务只更新本地索引。可随时撤销授权。\n"
              f"向量服务  {profile.base_url}\n模型  {profile.model}", wraplength=510).pack(anchor="w", pady=12)
    def save():
        if authorize.get() and opts.get('authorized') != win.settings.authorization:
            if not check(d, "允许后台发送文档内容？",
                         f"所有现有及以后创建的计划会自动发送计划目录中缺少向量的正文块，"
                         f"图片及 GIF 抽帧将发送给已配置的图片理解服务，描述再送去向量化，服务商可能计费。\n{win.settings.vision.model} · {win.settings.vision.url}\n\n{profile.base_url}\n{profile.model}"):
                return
        try:
            if os.name == "nt" and not portable:
                exe = Path(sys.executable)
                if exe.name.lower() not in ('mfind.exe', 'find.exe') and not getattr(sys, 'frozen', False):
                    if explorer.get() or startup.get():
                        raise ValueError("请使用已安装的 MFind.exe 设置系统集成。")
                else:
                    installation.integration(exe, explorer.get(), startup.get())
        except (OSError, ValueError) as exc:
            messagebox.showerror("系统设置失败", str(exc), parent=d)
            return
        if not authorize.get() and win.app and win.app.background and opts.get("authorized"):
            win.app.stop.set()
        opts["authorized"] = win.settings.authorization if authorize.get() else ""
        win.persist()
        d.destroy()
    ttk.Button(body, text=tr("保存"), command=save).pack(side="right")
    center(d, win.root)


def history(win):
    d, body = panel(win, tr("更新记录 · 最近 100 次"))
    box = tk.Text(body, width=90, height=24, wrap="word", padx=10, pady=10)
    scroll = ttk.Scrollbar(body, command=box.yview)
    scroll.pack(side="right", fill="y")
    box.pack(fill="both", expand=True)
    box.configure(yscrollcommand=scroll.set)
    for stamp, mode, path, stats in win.app.schedule.history:
        label = {"manual":"手动", "schedule":"定时", "local":"本地"}.get(mode, mode)
        box.insert("end", f"{fmt(stamp)}   {label}    {path}\n{stats}\n\n")
    if not win.app.schedule.history:
        box.insert("end", "暂无更新记录")
    box.configure(state="disabled")
    center(d, win.root)


def vector_folders(win):
    dialog, body = panel(win, tr("已向量化的文件夹"))
    body.columnconfigure(0, weight=1)
    body.rowconfigure(0, weight=1)
    tree = ttk.Treeview(body, columns=("path", "count"), show="headings", height=12, selectmode="extended")
    tree.heading("path", text=tr("文件夹"))
    tree.heading("count", text=tr("已有向量的文件"))
    tree.column("path", width=525, minwidth=160)
    tree.column("count", width=120, stretch=False, anchor="e")
    tree.grid(row=0, column=0, sticky="nsew")
    scroll = ttk.Scrollbar(body, command=tree.yview)
    scroll.grid(row=0, column=1, sticky="ns")
    tree.configure(yscrollcommand=scroll.set)
    status = tk.StringVar(value=tr("正在读取向量索引…"))
    ttk.Label(body, textvariable=status).grid(row=1, column=0, sticky="w", pady=(8, 0))
    controls = ttk.Frame(body)
    controls.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(10, 0))
    paths = {}
    pending = False

    def selection_changed(_event=None):
        delete.configure(state="normal" if tree.selection() and not pending else "disabled")

    def load(directories=()):
        nonlocal pending
        pending = True
        selection_changed()
        refresh.configure(state="disabled")
        index = win.index

        def work():
            catalogue = index
            if catalogue is None:
                known = roots(win.data)
                if not known:
                    return 0, []
                catalogue = Index(known[0], win.data)
            changed = catalogue.delete_directory_vectors(directories) if directories else 0
            return changed, catalogue.vector_folders()

        def done(result):
            nonlocal pending
            changed, rows = result
            if changed:
                for window in win.app.windows if win.app else [win]:
                    if not window.index:
                        continue
                    scope = window.search_folders or (window.index.directory,)
                    if not any(folder.is_relative_to(path) or path.is_relative_to(folder)
                               for folder in scope for path in directories):
                        continue
                    window.index.snapshot = window.index.snapshot_key = None
                    window.needs_refresh = True
                    if not window.name_only and not window.keyword_only and (not window.busy or window.searching):
                        window.invalidate_search()
                        window.reset_results()
            if not dialog.winfo_exists():
                return
            pending = False
            refresh.configure(state="normal")
            tree.delete(*tree.get_children())
            paths.clear()
            for path, count in rows:
                paths[tree.insert("", "end", values=(str(path), f"{count:,}"))] = path
            selection_changed()
            message = f"已删除 {changed:,} 个文件的向量 · " if directories else ""
            status.set(message + (f"{len(rows):,} 个文件夹，数量包含子目录" if rows else "暂无已向量化的文件夹"))

        future = win.index_writer.submit(work)
        def deliver():
            nonlocal pending
            if not future.done():
                win.root.after(50, deliver)
                return
            try:
                done(future.result())
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
                if dialog.winfo_exists():
                    status.set("向量管理操作失败")
                    messagebox.showerror("向量管理失败", str(error), parent=dialog)
                else:
                    win.status.set(str(error))
            finally:
                if dialog.winfo_exists():
                    pending = False
                    refresh.configure(state="normal")
                    selection_changed()

        win.root.after(20, deliver)

    def remove():
        directories = tuple(paths[row] for row in tree.selection())
        if not directories or pending:
            return
        names = "\n".join(str(path) for path in directories[:5])
        if len(directories) > 5:
            names += f"\n另有 {len(directories) - 5} 个目录"
        if check(dialog, "删除向量", f"删除这些目录及子目录中的向量？\n\n{names}\n\n"
                 "原文件和关键词索引会保留。需要重新生成时，请手动更新目录索引。"):
            status.set("正在删除向量…")
            load(directories)

    delete = ttk.Button(controls, text=tr("删除所选向量…"), command=remove, state="disabled")
    delete.pack(side="left")
    refresh = ttk.Button(controls, text=tr("刷新"), command=load)
    refresh.pack(side="left", padx=8)
    ttk.Button(controls, text=tr("关闭"), command=dialog.destroy).pack(side="right")
    tree.bind("<<TreeviewSelect>>", selection_changed)
    center(dialog, win.root)
    load()


def plans(win):
    d, body = panel(win, tr("定时更新索引"))
    app, schedule = win.app, win.app.schedule
    tree = ttk.Treeview(body, columns=("name","range","last","next"), show="headings", height=8,
                        selectmode="browse")
    tree.pack(fill="both", expand=True)
    for name, title, size in zip(tree["columns"], ("计划", "更新范围", "上次运行", "下次运行"), (170,195,155,155)):
        tree.heading(name, text=title)
        tree.column(name, width=size)
    def render():
        tree.delete(*tree.get_children())
        for i, p in enumerate(schedule.plans):
            scope = "所有搜索目录" if p["all"] else "、".join(p["paths"])
            tree.insert("", "end", iid=str(i), values=(p['name'], scope, fmt(p.get("last")),
                                                   fmt(p["next"]) if p["enabled"] else "已停用"))
        app.next_check = 0
    def act(action):
        if action == "new":
            return edit_plan(d, app, None, render)
        if not tree.selection():
            return
        p = schedule.plans[int(tree.selection()[0])]
        if action == "edit":
            return edit_plan(d, app, p, render)
        if action == "run":
            if not app.run_plans([p]):
                messagebox.showinfo(tr("定时更新"), "已有后台计划正在执行。", parent=d)
            else:
                messagebox.showinfo(tr("定时更新"), "任务已加入队列，完成后可查看更新记录。", parent=d)
            return
        if action == "delete" and check(d, "删除计划", f"删除计划「{p['name']}」？"):
            schedule.plans.remove(p)
        elif action == "toggle":
            p["enabled"] = not p["enabled"]
            if p['enabled']:
                p.pop('next', None)
                p['next'] = next_run(p, time.time())
        schedule.save()
        render()
    render()
    bar = ttk.Frame(body)
    bar.pack(fill='x', pady=(12,0))
    for label, cmd in (("新建","new"),("编辑","edit"),("启用 / 停用","toggle"),("立即运行","run"),("删除","delete")):
        ttk.Button(bar, text=label, command=lambda c=cmd: act(c)).pack(side="left", padx=(0,6))
    ttk.Button(bar, text=tr("刷新"), command=render).pack(side="right")
    tree.bind("<Double-Button-1>", lambda _: act("edit"))
    ttk.Label(body, text="在“工具 → 后台运行设置”中统一授权定时向量化。错过的任务会合并补跑一次。").pack(anchor="w", pady=(10,0))
    center(d, win.root)


def edit_plan(owner, app, old, render):
    d = tk.Toplevel(owner)
    d.withdraw()
    d.title(tr("编辑定时计划" if old else "新建定时计划"))
    b = ttk.Frame(d, padding=16)
    b.pack(fill="both", expand=True)
    p = old or {}
    name = tk.StringVar(value=p.get("name", "文档更新"))
    ttk.Label(b, text=tr("计划名称")).pack(anchor="w")
    ttk.Entry(b, textvariable=name).pack(fill="x", pady=(4,10))
    kinds = {"每天": "daily", "每周": "weekly", "固定间隔": "interval"}
    line = ttk.Frame(b)
    line.pack(fill="x")
    kind = ttk.Combobox(line, values=[tr(label) for label in kinds], state="readonly", width=15)
    kind.current(list(kinds.values()).index(p.get("kind","daily")))
    kind.pack(side="left", padx=(0,10))
    clock = tk.StringVar(value=p.get("time","18:00"))
    clock_entry = ttk.Entry(line, textvariable=clock, width=9)
    clock_help = help_icon(line, "使用本机时间和 24 小时制（HH:MM）。下次运行 = 当前时刻之后第一个"
                                 "符合每天或每周规则、并且到达设定时间的时刻。")
    units = ttk.Combobox(line, values=(tr("分钟"), tr("小时")), state="readonly", width=8)
    units.current(0)
    minutes = tk.StringVar(value=str(p.get("minutes",30)))
    interval = ttk.Entry(line, textvariable=minutes, width=7)
    interval_help = help_icon(line, "间隔需在 1 分钟至 365 天之间。选择小时后，间隔分钟数 = 输入值 × 60。"
                                    "下次运行取当前时刻之后的第一个计划间隔点。")
    days = ttk.Frame(b)
    days.pack(fill="x", pady=8)
    selected = []
    for day, (label, english) in enumerate(zip("一二三四五六日", ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"))):
        var = tk.BooleanVar(value=day in p.get("days",[0]))
        selected.append(var)
        ttk.Checkbutton(days, text=tr("周"+label, english), variable=var).pack(side="left", padx=3)
    def mode(*_):
        for child in days.winfo_children():
            child.configure(state="normal" if kind.current() == 1 else "disabled")
        for control in (clock_entry, clock_help, interval, units, interval_help):
            control.pack_forget()
        if kind.current() == 2:
            interval.pack(side="left")
            units.pack(side="left")
            interval_help.pack(side="left", padx=(5, 0))
        else:
            clock_entry.pack(side="left")
            clock_help.pack(side="left", padx=(5, 0))
    kind.bind("<<ComboboxSelected>>", mode)
    mode()
    all_dirs = tk.BooleanVar(value=p.get("all",True))
    folders = list(dict.fromkeys([*map(str, app.windows[-1].visible_roots(roots(app.data))), *p.get("paths",[])]))
    choices = tk.Listbox(b, selectmode="multiple", height=7, exportselection=False, width=58)
    def scope():
        choices.configure(state="disabled" if all_dirs.get() else "normal")
    ttk.Checkbutton(b, text="所有搜索目录（取消后可多选下方目录）", variable=all_dirs, command=scope).pack(anchor="w", pady=5)
    choices.pack(fill="x")
    for i, path in enumerate(folders):
        choices.insert("end",path)
        if path in p.get("paths",[]):
            choices.selection_set(i)
    scope()
    def add():
        path = filedialog.askdirectory(parent=d)
        if path:
            path = str(Path(path).resolve())
            all_dirs.set(False)
            scope()
            if path not in folders:
                folders.append(path)
                choices.insert("end",path)
            choices.selection_set(folders.index(path))
    ttk.Button(b, text=tr("选择其他目录…"), command=add).pack(anchor="w", pady=6)
    enabled = tk.BooleanVar(value=p.get("enabled",True))
    ttk.Checkbutton(b, text=tr("启用计划"), variable=enabled).pack(side="left")
    def close():
        d.destroy()
        owner.grab_set()
    def save():
        try:
            paths = [] if all_dirs.get() else [folders[i] for i in choices.curselection()]
            if not name.get().strip() or (not paths and not all_dirs.get()):
                raise ValueError("请填写名称并选择更新范围。")
            mins = int(minutes.get()) * (60 if units.current() else 1) if kind.current()==2 else 30
            if not 1 <= mins <= 525600:
                raise ValueError("间隔需在 1 分钟到 365 天之间。")
            plan = dict(name=name.get().strip(), enabled=enabled.get(), kind=list(kinds.values())[kind.current()],
                        time=clock.get() if kind.current()!=2 else "18:00", minutes=mins,
                        paths=paths, all=all_dirs.get(), days=[i for i,v in enumerate(selected) if v.get()],
                        last=p.get("last"))
            plan['next'] = next_run(plan, time.time())
            if old:
                app.schedule.plans[app.schedule.plans.index(old)] = plan
            else:
                app.schedule.plans.append(plan)
            app.schedule.save()
        except (ValueError, OSError) as exc:
            messagebox.showerror("计划设置错误", f"{exc}\n固定时间使用 24 小时制，例如 18:30。", parent=d)
            return
        render()
        close()
    ttk.Button(b, text=tr("保存"), command=save).pack(side="right")
    d.protocol("WM_DELETE_WINDOW", close)
    d.bind("<Escape>",lambda _:close())
    center(d,owner)
