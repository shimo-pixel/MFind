"""Compact address and search fields, using Windows symbol fonts for actions."""
import os
import tkinter as tk
from .expressions import SEARCH_MODES, mode_command, mode_matches
from .i18n import tr
from tkinter import ttk

from .views import ACCENT, BACKGROUND, INK, MUTED, WHITE, PALE, FONT


def attach_tooltip(widget, label, *, wrap=0, highlight=False, keyboard=False):
    label = tr(label)
    pending = tip = None

    def show():
        nonlocal tip, pending
        pending = None
        if tip is not None or not widget.winfo_ismapped():
            return
        tip = tk.Toplevel(widget)
        tip.withdraw()
        tip.overrideredirect(True)
        tk.Label(tip, text=label, font=FONT, fg=INK, bg="#ffffeb", padx=5, pady=2,
                 bd=1, relief="solid", justify="left", wraplength=wrap).pack()
        tip.update_idletasks()
        left = widget.winfo_rootx() + widget.winfo_width() - tip.winfo_reqwidth()
        top = widget.winfo_rooty() + widget.winfo_height() + 3
        if top + tip.winfo_reqheight() > widget.winfo_screenheight():
            top = widget.winfo_rooty() - tip.winfo_reqheight() - 3
        tip.geometry(f"+{max(0,left)}+{max(0,top)}")
        tip.deiconify()

    def leave(*_):
        nonlocal pending, tip
        if pending:
            widget.after_cancel(pending)
            pending = None
        if tip:
            if tip.winfo_exists():
                tip.destroy()
            tip = None
        if highlight and widget.winfo_exists():
            widget.configure(bg=WHITE)

    def enter(_):
        nonlocal pending
        leave()
        if highlight:
            widget.configure(bg=PALE)
        pending = widget.after(500, show)

    for event in ("<Leave>", "<Unmap>", "<Destroy>", "<ButtonPress-1>"):
        widget.bind(event, leave, add="+")
    widget.bind("<Enter>", enter, add="+")
    if keyboard:
        widget.bind("<FocusIn>", enter, add="+")
        widget.bind("<FocusOut>", leave, add="+")


def help_icon(parent, text):
    from PIL import Image, ImageDraw, ImageTk

    icon = ttk.Label(parent, cursor="question_arrow", padding=0, borderwidth=0, takefocus=True)
    size = max(12, round(icon.winfo_fpixels("9p")))
    canvas = Image.new("RGBA", (48, 48))
    draw = ImageDraw.Draw(canvas)
    color = "#587087"
    draw.ellipse((3, 3, 44, 44), outline=color, width=3)
    draw.arc((16, 12, 31, 25), 190, 425, fill=color, width=4)
    draw.line(((27, 23), (24, 26), (24, 29)), fill=color, width=4, joint="curve")
    draw.ellipse((22, 33, 26, 37), fill=color)
    icon.help_image = ImageTk.PhotoImage(canvas.resize((size, size), Image.Resampling.LANCZOS),
                                        master=icon)
    icon.configure(image=icon.help_image)
    attach_tooltip(icon, text, wrap=350, keyboard=True)
    return icon


def icon_button(parent, symbol, fallback, label, command):
    button = tk.Button(parent, text=symbol if os.name == "nt" else fallback, command=command,
                       font=("Segoe MDL2 Assets", -11) if os.name == "nt" else FONT,
                       bd=0, relief="flat", highlightthickness=0, padx=0, pady=0,
                       cursor="hand2", bg=WHITE, fg=MUTED, activebackground="#cce4f7",
                       activeforeground=INK, disabledforeground="#9a9a9a", takefocus=True)
    attach_tooltip(button, label, highlight=True)
    button.bind("<Return>", lambda _: button.invoke())
    return button


def sidebar_icon(button, action, scale=1):
    """Draw sidebar buttons with the gold folder and blue badge used by Add Folder."""
    from PIL import Image, ImageDraw, ImageTk

    image = Image.new("RGBA", (64, 64))
    draw = ImageDraw.Draw(image)
    paper = "#ffffff"
    blue = "#0067b8"
    if action in {"add", "choose", "open", "remove", "clear", "refresh"}:
        draw.rounded_rectangle((1, 7, 28, 29), 4, fill="#df8c0b")
        draw.rounded_rectangle((1, 14, 60, 54), 4, fill="#df8c0b")
        draw.rectangle((5, 19, 56, 26), fill="#fff3d3")
        draw.rounded_rectangle((1, 24, 60, 54), 4, fill="#ffca43", outline="#d49a19", width=2)
        draw.ellipse((28, 27, 63, 62), fill=paper)
        draw.ellipse((31, 30, 61, 60), fill="#b93c3c" if action == "clear" else blue)
        if action in {"add", "remove"}:
            draw.rectangle((36, 43, 56, 47), fill=paper)
            if action == "add":
                draw.rectangle((44, 35, 48, 55), fill=paper)
        elif action == "clear":
            draw.rectangle((40, 42, 52, 53), fill=paper)
            draw.line(((37, 39), (55, 39)), fill=paper, width=3)
        elif action == "choose":
            draw.line(((37, 46), (43, 51), (54, 39)), fill=paper, width=4)
        elif action == "refresh":
            draw.arc((37, 36, 55, 54), 32, 318, fill=paper, width=4)
            draw.polygon(((48, 40), (56, 36), (56, 45)), fill=paper)
        else:
            draw.line(((39, 52), (53, 38), (53, 48)), fill=paper, width=4)
            draw.line(((43, 38), (53, 38)), fill=paper, width=4)
    else:
        draw.ellipse((11, 11, 52, 52), fill="#e2f0fc")
        if action == "close":
            draw.line(((24, 24), (39, 39)), fill=blue, width=5)
            draw.line(((39, 24), (24, 39)), fill=blue, width=5)
        else:
            arrow = ((21, 27), (32, 38), (43, 27)) if action == "down" else ((21, 36), (32, 25), (43, 36))
            draw.line(arrow, fill=blue, width=5)

    size = max(1, round(16*scale))
    button.sidebar_image = ImageTk.PhotoImage(image.resize((size, size), Image.Resampling.LANCZOS), master=button)
    button.configure(image=button.sidebar_image)




class Toolbar:
    def __init__(self, win):
        self.win = win
        self.buttons = []
        self.frames = []
        self.address_shown = True
        self.address_padding = 3
        win.directory_text = tk.StringVar(value="")
        win.query = tk.StringVar()
        top = tk.Frame(win.root, bg=BACKGROUND)
        top.grid(row=0, column=0, rowspan=2, sticky="ew")
        top.columnconfigure(0, weight=1)
        self.top = top

        def field(row, value, hint):
            line = tk.Frame(top, bg=WHITE, highlightthickness=1, highlightbackground="#9e9e9e")
            line.grid(row=row, column=0, columnspan=3 if row == 0 else 1, sticky="ew")
            line.columnconfigure(0, weight=1)
            line.rowconfigure(0, weight=1)
            line.grid_propagate(False)
            self.frames.append(line)
            entry = tk.Entry(line, textvariable=value, bg=WHITE, fg=INK, relief="flat", bd=0,
                             highlightthickness=0, insertwidth=1, insertbackground=INK, font=FONT)
            entry.grid(row=0, column=0, sticky="ew", padx=5)
            note = tk.Label(line, text=tr(hint), bg=WHITE, fg="#666666", cursor="xterm", bd=0, padx=0, pady=0)
            note.bind("<Button-1>", lambda _: entry.focus_set())
            note.grid(row=0, column=0, sticky="w", padx=5)

            def refresh(*_):
                focused = win.root.focus_get() == entry
                line.configure(highlightbackground=ACCENT if focused else "#9e9e9e")
                if value.get() or focused:
                    note.grid_remove()
                else:
                    note.grid()
            entry.bind("<FocusIn>", refresh)
            entry.bind("<FocusOut>", refresh)
            value.trace_add("write", refresh)
            refresh()
            return line, entry

        def action(line, col, symbol, fallback, label, command):
            button = icon_button(line, symbol, fallback, label, command)
            button.grid(row=0, column=col, sticky="nsew")
            self.buttons.append((line, col, button))
            return button

        _, win.address = field(0, win.directory_text, "输入文件夹路径并按 Enter 跳转")
        win.address.bind("<Return>", win.jump)
        search, win.search_entry = field(1, win.query, "搜索文件名和正文")
        win.search_entry.bind("<Return>", lambda _: win.search())
        win.search_entry.bind("<Down>", self.move_mode)
        win.search_entry.bind("<Up>", self.move_mode)
        win.search_entry.bind("<Tab>", self.complete_mode)
        win.search_entry.bind("<FocusIn>", lambda _: self.update_modes(mode_command(win.query.get())), add="+")
        win.search_entry.bind("<FocusOut>", lambda _: self.hide_modes(), add="+")
        win.regex_label = tk.Label(search, text="", fg=ACCENT, bg=WHITE, bd=0, padx=0, pady=0)
        win.regex_label.grid(row=0, column=1)
        clear = self.clear_button = action(search, 2, "\ue711", "×", "清空搜索", win.clear_search)
        win.search_button = action(search, 3, "\ue721", "⌕", "搜索 (Enter)", win.search)
        self.up_button = action(search, 4, "\ue74a", "↑", "返回上一级 (Alt+↑)", win.up_from_folder)
        def clear_state(*_):
            if win.query.get():
                clear.grid()
            else:
                clear.grid_remove()
        win.query.trace_add("write", clear_state)
        clear_state()
        self.mode = ttk.Combobox(top, width=10, state="readonly", values=[tr(label) for _, label in SEARCH_MODES])
        self.mode.current(win.mode_index())
        self.mode.grid(row=1, column=1, sticky="ns", padx=(4, 0))
        self.mode.bind("<<ComboboxSelected>>", lambda _: win.switch_mode(self.mode.current()))
        self.combo = ttk.Combobox(top, width=13, state="readonly", takefocus=True)
        self.combo.grid(row=1, column=2, sticky="ns", padx=(4, 0))
        self.combo.bind("<<ComboboxSelected>>", self.pick)
        self.suggestions = tk.Listbox(win.root, width=29, takefocus=False, exportselection=False,
                                      font=FONT, bd=1, relief="solid", background=WHITE, foreground=INK,
                                      selectbackground=PALE, selectforeground=INK, activestyle="none")
        self.suggestions.bind("<ButtonPress-1>", self.pick_mode)
        self.mode_choices = []
        self.mode_navigated = False
        self.configure(1, FONT)

    def hide_modes(self):
        self.suggestions.place_forget()

    def update_modes(self, command):
        self.mode_choices = [] if command is None else mode_matches(command)
        self.mode_navigated = False
        self.suggestions.delete(0, "end")
        if not self.mode_choices:
            self.hide_modes()
            return
        for _, name, label in self.mode_choices:
            self.suggestions.insert("end", f"  {name}    {tr(label)}")
        self.suggestions.configure(height=len(self.mode_choices))
        self.suggestions.selection_set(0)
        if self.win.root.focus_get() == self.win.search_entry:
            self.suggestions.place(in_=self.top, relx=0, rely=1, x=5, y=2, anchor="nw")
            self.suggestions.lift()

    def move_mode(self, event):
        if mode_command(self.win.query.get()) is None:
            return self.win.focus_results(event)
        if self.mode_choices:
            current = self.suggestions.curselection()[0]
            step = -1 if event.keysym == "Up" else 1
            next_row = (current + step) % len(self.mode_choices)
            self.suggestions.selection_clear(0, "end")
            self.suggestions.selection_set(next_row)
            self.mode_navigated = True
        return "break"

    def complete_mode(self, _event):
        if mode_command(self.win.query.get()) is None:
            return None
        if self.mode_choices:
            name = self.mode_choices[self.suggestions.curselection()[0]][1]
            self.win.query.set(name)
            self.win.search_entry.icursor("end")
        return "break"

    def pick_mode(self, event):
        if self.mode_choices:
            index = self.suggestions.nearest(event.y)
            self.win.activate_mode_command(self.mode_choices[index][0])
        return "break"

    def command_mode(self, text):
        for i, name, _ in self.mode_choices:
            if text == name:
                return i
        if len(self.mode_choices) == 1 or (self.mode_navigated and self.mode_choices):
            return self.mode_choices[self.suggestions.curselection()[0]][0]
        return None

    def show_address(self, visible):
        self.address_shown = visible
        if visible:
            self.frames[0].grid(pady=(0, self.address_padding))
        else:
            self.frames[0].grid_remove()

    def pick(self, _):
        index = self.combo.current()
        if index >= 0:
            self.win.filter_by(self.labels[index])
        self.combo.selection_clear()
        self.win.focus_result_list()

    def update_filter(self, groups, active):
        self.labels = list(groups)
        values = [f"{tr(name)} ({len(items)})" for name, items in groups.items()] if active else [tr("全部")]
        self.combo.configure(values=values, state="readonly" if active else "disabled")
        self.combo.current(self.labels.index(self.win.source.get()) if active else 0)
        self.combo.selection_clear()

    def configure(self, scale, face):
        px = lambda value: round(scale*value)
        self.top.configure(padx=px(4), pady=px(4))
        self.address_padding = px(3)
        if self.address_shown:
            self.frames[0].grid_configure(pady=(0, self.address_padding))
        for line in self.frames:
            line.configure(height=px(26))
        self.combo.configure(font=face)
        self.mode.configure(font=face)
        for line, col, button in self.buttons:
            line.columnconfigure(col, minsize=px(34 if line == self.frames[0] else 28))
            button.configure(font=("Segoe MDL2 Assets", -px(14)))
        sidebar_icon(self.clear_button, "close", scale)
