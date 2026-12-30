"""Compact file list with independent links and a fixed, sortable header."""
import re
import time
import tkinter as tk
from pathlib import Path
from tkinter import font, ttk

from .desktop import shell_icon
from .i18n import tr
from .windows import double_click_settings


FAMILY = "Microsoft YaHei UI"
FONT = (FAMILY, 9)
BACKGROUND = "#f0f0f0"
INK = "#000000"
MUTED = "#353535"
ACCENT = "#0067b8"
PALE = "#e7f3fe"
LINE = "#d9d9d9"
WHITE = "#ffffff"


def format_time(stamp):
    if not stamp:
        return ""
    try:
        dt = time.localtime(stamp / 1e9)
        return f"{dt.tm_year}/{dt.tm_mon}/{dt.tm_mday} {dt.tm_hour}:{dt.tm_min:02}"
    except (OverflowError, ValueError, OSError):
        return ""


def format_size(size):
    if size is None:
        return ""
    return f"{(size + 1023) // 1024:,} KB"


def elide(value, face, width, tail=False):
    if face.measure(value) <= width:
        return value
    low, high = 0, len(value)
    while low < high:
        middle = (low + high + 1) // 2
        piece = value[-middle:] if tail else value[:middle]
        if face.measure(piece + "…") <= width:
            low = middle
        else:
            high = middle - 1
    return "…" + value[len(value) - low:] if tail else value[:low] + "…"


COLUMN_MINIMUMS = {"name": 84, "path": 64, "size": 50, "modified": 80,
                   "cosine": 62, "rerank_score": 62}
COLUMN_LABELS = dict(zip(COLUMN_MINIMUMS, ("名称", "路径", "大小", "修改时间", "相似度", "精排分")))
PIN_COLORS = {"temporary": ("#eaf4ff", "#d5ebfc", "#c6e1fa"),
              "permanent": ("#fff3d6", "#fae9c1", "#f6dfa8")}


class PositionEntry(ttk.Frame):
    def __init__(self, parent, go_to):
        super().__init__(parent)
        self.go_to = go_to
        self.current = self.total = 0
        self.value = tk.StringVar(master=self)
        self.entry = ttk.Entry(self, textvariable=self.value, width=4, justify="center")
        self.entry.pack(side="left")
        self.maximum = ttk.Label(self)
        self.maximum.pack(side="left", padx=(3, 0))
        self.entry.bind("<Return>", self.submit)
        self.entry.bind("<KP_Enter>", self.submit)
        self.entry.bind("<FocusIn>", lambda _: self.entry.selection_range(0, "end"))
        self.entry.bind("<FocusOut>", self.reset)
        self.entry.bind("<Escape>", self.reset)

    def update_position(self, current, total):
        self.current, self.total = current, total
        self.maximum.configure(text=f"/ {total}")
        self.entry.configure(width=max(4, len(str(total))))
        self.reset()

    def reset(self, _event=None):
        self.value.set(str(self.current) if self.total else "")
        return "break"

    def submit(self, _event=None):
        text = self.value.get().strip()
        if text.isdecimal() and len(text) < 20 and 1 <= int(text) <= self.total:
            self.go_to(int(text) - 1)
        else:
            self.bell()
            self.reset()
        self.entry.selection_range(0, "end")
        return "break"


class ResultList:
    def __init__(self, parent, preview, open_result, menu, sort, show_pane=None, navigate=None):
        self.show_pane = show_pane
        self.navigate = navigate
        self.selection = set()
        self.selection_anchor = None
        self.offset = 0
        self.selection_source = lambda: self.items
        self.pending_click = None
        self.preview_idle = None
        self.double = False
        self.preview, self.open, self.menu, self.sort = preview, open_result, menu, sort
        self.header = tk.Canvas(parent, bg=WHITE, height=24, width=1, highlightthickness=0)
        self.header.bind("<Button-1>", self.header_click)
        self.header.bind("<Motion>", self.cursor)
        self.header.bind("<Enter>", self.cursor)
        self.header.bind("<Leave>", self.reset_cursor)
        self.header.bind("<Unmap>", self.reset_cursor)
        self.header.bind("<B1-Motion>", self.drag_column)
        self.header.bind("<ButtonRelease-1>", self.end_column_drag)
        self.header.bind("<Double-Button-1>", self.header_double)
        self.drag = self.all_items = self.pin = None
        self.widths = {}
        self.visible = set(COLUMN_LABELS)
        self.measured = None
        self.pin_pending = self.pin_reorder_id = None
        self.pin_strong = self.pin_reorder = None
        self.pin_level = lambda item: None
        self.drag_update = self.drag_item = None
        self.drag_parent = None
        self.drag_selection = ()
        self.press_origin = None
        self.scale = 1
        self.directory = None
        self.absolute_paths = False
        self.open_directory_row = False
        self.pin_marks = {}
        self.name_parts = {}
        self.match = None
        self.metrics = True
        self.canvas = c = tk.Canvas(parent, bg=WHITE, highlightthickness=0,
                                    width=1, height=1, cursor="arrow", takefocus=True, yscrollincrement=1)
        self.title = font.Font(family=FAMILY, size=9)
        self.small = font.Font(family=FAMILY, size=9)
        self.heading = font.Font(family="Segoe UI", size=9)
        self.bold = font.Font(family=FAMILY, size=9, weight="bold")
        self.bold_link = self.bold.copy()
        self.bold_link.configure(underline=True)
        self.link = self.title.copy()
        self.link.configure(underline=True)
        self.folder_link = self.small.copy()
        self.folder_link.configure(underline=True)
        self.height = max(21, self.title.metrics("linespace") + 3)
        self.header_height = max(24, self.height+3)
        self.header.configure(height=self.header_height)
        self.items = []
        self.rows = []
        self.columns = []
        self.icons = {}
        self.active = self.hover = self.pressed = None
        self.empty = ""
        self.sort_key = None
        self.reverse = False
        self.searching = False
        c.bind("<Configure>", self.draw)
        c.bind("<Motion>", self.motion)
        c.bind("<B1-Motion>", self.start_file_drag)
        c.bind("<Leave>", self.leave)
        c.bind("<ButtonPress-1>", self.press)
        c.bind("<ButtonRelease-1>", self.release)
        c.bind("<Button-3>", self.right_click)
        c.bind("<MouseWheel>", self.wheel)
        c.bind("<Up>", lambda _: self.move(-1))
        c.bind("<Down>", lambda _: self.move(1))
        c.bind("<Shift-Up>", lambda _: self.move(-1, extend=True))
        c.bind("<Shift-Down>", lambda _: self.move(1, extend=True))
        c.bind("<Control-Shift-Up>", lambda _: self.move(-1, extend=True, additive=True))
        c.bind("<Control-Shift-Down>", lambda _: self.move(1, extend=True, additive=True))
        c.bind("<Return>", self.open_current)
        c.bind("<Right>", self.show_right)
        c.bind("<FocusOut>", self.cancel_click)
        c.bind("<Unmap>", self.destroy_clicks)
        c.bind("<Escape>", self.cancel_drag)
        c.bind("<Destroy>", self.destroy_clicks)


    @property
    def selected(self):
        return self.items[self.active] if self.active is not None else None

    @property
    def selected_items(self):
        items = self.selection_source()
        return [items[i] for i in sorted(self.selection) if i < len(items)]

    def replace(self, items, query, empty, *, active=None, keep_scroll=False, notify=True,
                offset=0, keep_selection=False):
        self.cancel_click()
        self.clear_pin_gesture()
        self.cancel_pin_reorder()
        self.items, self.empty = items, empty
        self.searching = bool(query)
        self.match = re.compile(re.escape(query), re.IGNORECASE) if query else None
        self.offset = offset
        self.active = active
        if not keep_selection:
            self.selection_anchor = offset+active if active is not None else None
            self.selection = {self.selection_anchor} if self.selection_anchor is not None else set()
        if not keep_scroll:
            self.canvas.yview_moveto(0)
        self.draw()
        if notify:
            self.preview()

    def xview(self, *args):
        self.canvas.xview(*args)
        self.sync()

    def sync(self):
        fraction = self.canvas.xview()[0]
        self.header.xview_moveto(fraction)

    def separator(self, x):
        return next(((key, size) for key, _, left, size in self.columns
                     if abs(left+size-x) <= self.px(5)), None)

    def cursor(self, event):
        self.header.configure(cursor="sb_h_double_arrow" if self.separator(
            self.header.canvasx(event.x)) else "hand2")

    def reset_cursor(self, _event=None):
        self.header.configure(cursor="arrow")

    def end_column_drag(self, event):
        self.drag = None
        if 0 <= event.x < self.header.winfo_width() and 0 <= event.y < self.header.winfo_height():
            self.cursor(event)
        else:
            self.reset_cursor()

    def header_click(self, event):
        x = self.header.canvasx(event.x)
        self.drag = self.separator(x)
        self.origin = event.x_root
        self.drag_started = False
        if self.drag and len(self.columns) > 1:
            n = next(i for i, column in enumerate(self.columns) if column[0] == self.drag[0])
            self.drag_peer, _, _, self.drag_peer_width = self.columns[n+1 if n+1 < len(self.columns) else n-1]
        if not self.drag:
            for key, _, left, width in self.columns:
                if left <= x < left + width:
                    self.sort(key)
                    return

    def drag_column(self, event):
        if self.drag:
            key, width = self.drag
            if not self.drag_started:
                self.widths.update({column: size / self.scale for column, _, _, size in self.columns})
                self.drag_started = True
            target = max(self.minimum(key), width + event.x_root-self.origin)
            if len(self.columns) > 1:
                other = next(column for column in self.columns if column[0] != key and column[0] == self.drag_peer)
                peer, _, _, _ = other
                total = width + self.drag_peer_width
                target = min(target, total - self.minimum(peer))
                self.widths[peer] = (total - target) / self.scale
            self.widths[key] = target / self.scale
            self.draw()

    def header_double(self, event):
        hit = self.separator(self.header.canvasx(event.x))
        self.drag = None
        if hit:
            self.fit(hit[0])
        else:
            self.header_click(event)

    def px(self, value):
        return round(value*self.scale)

    def rescale(self, scale, family=FAMILY, pixels=None):
        self.scale = scale
        self.measured = None
        for face in (self.title, self.link, self.small, self.folder_link, self.bold, self.bold_link):
            face.configure(family=family, size=-(pixels or self.px(12)))
        self.heading.configure(size=-(pixels or self.px(12)))
        self.height = max(self.px(21), self.title.metrics("linespace")+self.px(3))
        self.header_height = max(self.px(24), self.height+self.px(3))
        self.header.configure(height=self.header_height)
        self.icons.clear()

    def minimum(self, key):
        return self.px(COLUMN_MINIMUMS[key])

    def cell(self, item, key):
        if key == "name":
            return Path(item.path).name + ("（失效）" if item.missing else "")
        if key == "path":
            folder = Path(item.path).parent
            if self.directory:
                return str(self.directory / folder)
            return str(folder) if folder != Path(".") else "当前目录"
        if key == "size":
            return format_size(item.size)
        value = getattr(item, key)
        return format_time(value) if key == "modified" else f"{value:.3f}" if value is not None else "—"

    def fit(self, key=None):
        if key:
            self.widths.pop(key, None)
            self.widths.pop(getattr(self, "drag_peer", None), None)
        else:
            self.widths.clear()
        self.measured = None
        self.draw()

    def column_sizes(self, width):
        labels = [(key, tr(label if key != "path" or self.directory or self.absolute_paths else "相对路径"))
                  for key, label in COLUMN_LABELS.items()
                  if key in self.visible and (key not in ("cosine", "rerank_score") or
                     (self.searching and (key in self.metrics if isinstance(self.metrics, set) else self.metrics)))]
        signature = (tuple(labels), self.directory, self.searching, self.match.pattern if self.match else None)
        if self.measured is None or self.measured[0] != signature:
            items = self.all_items() if self.all_items else self.items
            preferred = {}
            for key, label in labels:
                measure = self.name_width if key == "name" else self.small.measure
                strings = {self.cell(item, key) for item in items}
                content = max(map(measure, strings), default=0) + self.px(47 if key == "name" else 14)
                size = min(content, self.px(640)) if key in ("path", "name") else content
                preferred[key] = max(self.minimum(key), size, self.heading.measure(label+" ↓")+self.px(16))
            self.measured = signature, preferred
        minima = [self.minimum(key) for key, _ in labels]
        targets = [max(base, self.px(self.widths[key]) if key in self.widths else self.measured[1][key])
                   for (key, _), base in zip(labels, minima)]
        extra = max(0, width - sum(minima))
        weights = [target-base for target, base in zip(targets, minima)]
        total = sum(weights)
        sizes = minima[:]
        if total > extra:
            if not self.widths and any(key == "path" for key, _ in labels):
                path_index = next(i for i, (key, _) in enumerate(labels) if key == "path")
                weights[path_index] -= min(weights[path_index], total-extra)
                total = sum(weights)
            allocated = 0
            cumulative = 0
            for i, weight in enumerate(weights):
                cumulative += weight
                next_total = round(extra * cumulative / total) if total else 0
                sizes[i] += next_total - allocated
                allocated = next_total
        else:
            sizes = targets[:]
            flexible = [i for i, (key, _) in enumerate(labels) if key in ("name", "path") and key not in self.widths]
            if not flexible:
                flexible = [len(sizes)-1]
            spare = extra - total
            for n, i in enumerate(flexible, 1):
                sizes[i] += spare*n//len(flexible) - spare*(n-1)//len(flexible)
        return [(key, label, size) for (key, label), size in zip(labels, sizes)]

    def draw(self, _event=None):
        c = self.canvas
        width, height = c.winfo_width(), c.winfo_height()
        c.delete("all")
        self.header.delete("all")
        self.rows = []
        self.pin_marks.clear()
        self.name_parts.clear()
        self.hover = self.pressed = None
        if width < 50 or height < 10:
            return
        self.reset_cursor()
        cols = self.column_sizes(width)
        self.columns = []
        left = 0
        for key, label, size in cols:
            self.columns.append((key, label, left, size))
            if key == self.sort_key:
                label += "  ↓" if self.reverse else "  ↑"
            x = left+self.px(6)
            self.header.create_text(x, self.header_height//2-1, text=elide(label, self.heading, size-self.px(10)),
                                    anchor="w", fill=INK, font=self.heading)
            left += size
            self.header.create_line(left-1, 0, left-1, self.header_height, fill="#e4e4e4")
        self.header.configure(scrollregion=(0, 0, left, self.header_height))
        c.configure(cursor="arrow", scrollregion=(0, 0, left, max(len(self.items)*self.height, height)))
        self.sync()
        if not self.items:
            c.create_text(width/2, min(height/2, 95), text=self.empty, fill=MUTED, font=self.title)
        for i, item in enumerate(self.items):
            self.draw_row(i, item, left)
        for row in range(len(self.rows)):
            if self.offset+row in self.selection:
                self.style(row)
        x, y = self.header.winfo_pointerxy()
        if self.header.winfo_containing(x, y) is self.header:
            from types import SimpleNamespace
            self.cursor(SimpleNamespace(x=x-self.header.winfo_rootx()))

    def name_runs(self, text):
        """Draw literal filename hits with the same bold emphasis as Explorer-style lists."""
        start = 0
        if self.match:
            for hit in self.match.finditer(text):
                if hit.start() > start:
                    yield text[start:hit.start()], False
                yield hit.group(), True
                start = hit.end()
        if start < len(text):
            yield text[start:], False

    def name_width(self, text):
        return sum((self.bold if bold else self.title).measure(part)
                   for part, bold in self.name_runs(text))

    def draw_name(self, i, name, suffix, mid, room):
        if self.name_width(name) > room:
            ext = suffix if suffix and self.name_width(suffix) <= room/2 else ""
            stem = name[:-len(ext)] if ext else name
            low, high = 0, len(stem)
            while low < high:
                n = (low+high+1)//2
                if self.name_width(stem[:n]+"…"+ext) <= room:
                    low = n
                else:
                    high = n-1
            name = stem[:low]+"…"+ext
        x = self.px(22)
        runs = self.name_parts[i] = []
        for part, bold in self.name_runs(name):
            face = self.bold if bold else self.title
            item = self.canvas.create_text(x, mid, anchor="w", text=part, font=face, fill=INK)
            runs.append((item,bold))
            x += face.measure(part)
        return runs[0][0]

    def draw_row(self, i, item, width):
        c = self.canvas
        path = Path(item.path)
        y = i * self.height
        mid = y + self.height//2
        colors = PIN_COLORS.get(self.pin_level(item))
        bg = c.create_rectangle(0, y, width, y+self.height, outline="", fill=colors[0] if colors else WHITE)
        px = self.px
        icon_key = ("" if item.is_dir else path.suffix.lower(), item.is_dir)
        if icon_key not in self.icons:
            try:
                self.icons[icon_key] = shell_icon(*icon_key, size=px(16))
            except (ImportError, OSError, ValueError, AttributeError, tk.TclError):
                self.icons[icon_key] = None
        if self.icons[icon_key]:
            c.create_image(px(12), mid, image=self.icons[icon_key])
        else:
            c.create_rectangle(px(5), mid-px(7), px(19), mid+px(7),
                               fill="#f8c859" if item.is_dir else WHITE, outline="#8698a7")
        if not item.is_dir and self.pin:
            x = self.columns[0][3]-px(11)
            tag = f"pin{i}"
            self.pin_marks[i] = tag
            color = ACCENT if colors else "#607485"
            c.create_line(x-px(3), mid-px(5), x+px(3), mid-px(5), fill=color, width=px(2), tags=tag)
            c.create_rectangle(x-px(2), mid-px(4), x+px(2), mid, outline=color,
                               fill=color if colors else WHITE, tags=(tag, f"pin-head{i}"))
            c.create_line(x-px(4), mid+px(1), x+px(4), mid+px(1), fill=color, width=px(2), tags=tag)
            c.create_line(x, mid+px(1), x, mid+px(6), fill=color, tags=tag)
            if not colors:
                c.itemconfigure(tag, state="hidden")
        name_width = self.columns[0][3] - px(44 if i in self.pin_marks else 27)
        name_id = self.draw_name(i, self.cell(item, "name"), "" if item.is_dir else path.suffix, mid, name_width)
        path_id = None
        for key, _, left, size in self.columns[1:]:
            text = elide(self.cell(item, key), self.small, size-px(12))
            x = left+px(6)
            cell = c.create_text(x, mid, anchor="w", text=text, font=self.small, fill=INK)
            if key == "path":
                path_id = cell
        self.rows.append((bg, name_id, path_id))

    def hit(self, event):
        if not 0 <= event.x < self.canvas.winfo_width() or not 0 <= event.y < self.canvas.winfo_height():
            return None
        x, y = self.canvas.canvasx(event.x), self.canvas.canvasy(event.y)
        i = int(y // self.height)
        if not 0 <= i < len(self.rows):
            return None
        if self.pin and not self.items[i].is_dir and abs(x-self.columns[0][3]+self.px(11)) < self.px(10):
            return (i, "pin")
        _, _, path = self.rows[i]
        for item in [part for part, _ in self.name_parts[i]] + ([path] if path is not None else []):
            left, top, right, bottom = self.canvas.bbox(item)
            if left <= x <= right and top <= y <= bottom:
                return (i, "folder" if item == path else "file")
        return (i, "row")

    def motion(self, event):
        self.highlight(self.hit(event))
        if self.pin_pending:
            _, row, _, x, y = self.pin_pending
            _, dx, dy = double_click_settings()
            if self.hover != (row, "pin") or abs(event.x_root-x) > dx or abs(event.y_root-y) > dy:
                self.finish_pin_click()

    def leave(self, _event):
        self.highlight(None)
        self.finish_pin_click()

    def highlight(self, hit):
        if hit == self.hover:
            return
        before, self.hover = self.hover, hit
        self.canvas.configure(cursor="hand2" if hit and hit[1] != "row" else "arrow")
        for cell in (before, hit):
            if cell:
                self.style(cell[0])

    def style(self, i):
        if i is None or i >= len(self.rows):
            return
        bg, _, path = self.rows[i]
        kind = self.hover[1] if self.hover and self.hover[0] == i else None
        link = kind == "file"
        c = self.canvas
        colors = PIN_COLORS.get(self.pin_level(self.items[i]))
        if i in self.pin_marks:
            c.itemconfigure(self.pin_marks[i], state="normal" if colors or kind or i == self.active else "hidden")
            c.itemconfigure(f"pin-head{i}", fill=ACCENT if colors else WHITE)
        state = 2 if i+self.offset in self.selection else 1 if kind else 0
        c.itemconfigure(bg, fill=(colors or (WHITE, "#f2f7fc", PALE))[state])
        for part, bold in self.name_parts[i]:
            face = (self.bold_link if link else self.bold) if bold else (self.link if link else self.title)
            c.itemconfigure(part, font=face, fill=ACCENT if link else INK)
        if path is not None:
            c.itemconfigure(path, font=self.folder_link if kind == "folder" else self.small,
                            fill=ACCENT if kind == "folder" else INK)

    def select(self, i, *, extend=False, additive=False, preserve=False):
        self.cancel_click()
        old = self.selection
        before, self.active = self.active, i
        pos = self.offset+i
        if extend:
            if self.selection_anchor is None:
                self.selection_anchor = self.offset+before if before is not None else pos
            start, end = sorted((self.selection_anchor, pos))
            between = set(range(start, end+1))
            self.selection = old | between if additive else between
        elif not preserve:
            self.selection = old ^ {pos} if additive else {pos}
            self.selection_anchor = pos
        affected = (old ^ self.selection) | {pos}
        if before is not None:
            affected.add(self.offset + before)
        for index in affected:
            if self.offset <= index < self.offset + len(self.items):
                self.style(index-self.offset)
        self.preview()

    def cancel_click(self, _event=None):
        if self.preview_idle is not None:
            self.canvas.after_cancel(self.preview_idle)
            self.preview_idle = None
        if self.pending_click:
            self.canvas.after_cancel(self.pending_click[0])
            self.pending_click = None

    def destroy_clicks(self, _event=None):
        self.cancel_click()
        self.clear_pin_gesture()
        self.cancel_pin_reorder()
        self.cancel_drag()

    def open_current(self, _event=None):
        self.cancel_click()
        self.open()
        return "break"

    def press(self, event):
        self.canvas.focus_set()
        self.pressed = self.hit(event)
        self.press_origin = (event.x, event.y)
        self.double = False
        if self.pending_click:
            _, i, x, y, dx, dy = self.pending_click
            self.cancel_click()
            self.double = (self.pressed in ((i, "file"), (i, "row"))
                           and abs(event.x - x) <= dx and abs(event.y - y) <= dy)

    def show_right(self, _event=None):
        self.cancel_click()
        if self.selected and not self.selected.is_dir and self.show_pane:
            self.show_pane()
        return "break"

    def show_preview(self):
        self.preview_idle = None
        if self.selected and self.show_pane:
            self.show_pane()

    def expire_click(self):
        self.pending_click = None

    def start_file_drag(self, event):
        if self.drag_item is None:
            if not self.drag_update or not self.pressed:
                return
            i, kind = self.pressed
            if kind not in ("file", "row") and not (kind == "folder" and self.drag_parent):
                return
            from .windows import drag_threshold
            dx, dy = drag_threshold()
            x, y = self.press_origin
            if abs(event.x-x) < dx and abs(event.y-y) < dy:
                return
            item = self.items[i]
            self.drag_item = self.drag_parent(item) if kind == "folder" else item
            if not self.drag_item.is_dir and self.offset+i in self.selection:
                self.drag_selection = tuple(item for item in self.selected_items if not item.is_dir)
            else:
                self.drag_selection = (self.drag_item,)
            self.pressed = None
            self.cancel_click()
        if self.drag_update(self.drag_item, event.x_root, event.y_root, False, self.drag_selection):
            self.drag_item = None
            self.drag_selection = ()

    def pin_click(self, event, i):
        item = self.items[i]
        if self.pin_pending:
            _, _, first, x, y = self.pin_pending
            _, dx, dy = double_click_settings()
            if first is item and abs(event.x_root-x) <= dx and abs(event.y_root-y) <= dy:
                self.clear_pin_gesture()
                (self.pin_strong or self.pin)(item)
                self.style(i)
                self.schedule_pin_reorder()
                return
            self.clear_pin_gesture()

        # Apply the single click now. Keep the hit target in place until a
        # double click is no longer possible, then reorder the shared list.
        self.pin(item)
        self.style(i)
        delay, _, _ = double_click_settings()
        timer = self.canvas.after(delay, self.finish_pin_click)
        self.pin_pending = timer, i, item, event.x_root, event.y_root

    def clear_pin_gesture(self):
        if self.pin_pending:
            self.canvas.after_cancel(self.pin_pending[0])
            self.pin_pending = None

    def finish_pin_click(self):
        if self.pin_pending:
            self.clear_pin_gesture()
            self.schedule_pin_reorder()

    def cancel_pin_reorder(self):
        if self.pin_reorder_id is not None:
            self.canvas.after_cancel(self.pin_reorder_id)
            self.pin_reorder_id = None

    def schedule_pin_reorder(self):
        if self.pin_reorder and self.pin_reorder_id is None:
            self.pin_reorder_id = self.canvas.after_idle(self.reorder_pins)

    def reorder_pins(self):
        self.pin_reorder_id = None
        self.pin_reorder()

    def cancel_drag(self, _event=None):
        if self.drag_item is not None:
            self.drag_item = None
            self.drag_selection = ()
            self.drag_update(None, -1, -1, True, ())
            return "break"

    def release(self, event):
        if self.drag_item is not None:
            item, self.drag_item = self.drag_item, None
            selection, self.drag_selection = self.drag_selection, ()
            self.drag_update(item, event.x_root, event.y_root, True, selection)
            return "break"
        hit, self.pressed = self.pressed, None
        if not hit or hit != self.hit(event):
            return
        i, kind = hit
        modifiers = getattr(event, "state", 0)
        extend = bool(modifiers & 0x01)
        additive = bool(modifiers & 0x04)
        if extend or additive:
            self.select(i, extend=extend, additive=additive)
            self.reveal()
            if self.selection and not self.selected.is_dir and self.show_pane:
                self.show_pane()
            return
        if kind == "pin":
            self.pin_click(event, i)
            return
        self.select(i)
        self.reveal()
        if kind == "folder":
            self.open(folder=True)
        elif self.items[i].is_dir:
            if kind == "file" or self.open_directory_row:
                self.open(folder=False)
        elif self.double:
            self.open(folder=False)
        else:
            delay, dx, dy = double_click_settings()
            # Keep recognizing the second click while the first one opens the pane.
            timer = self.canvas.after(delay, self.expire_click)
            self.pending_click = timer, i, event.x, event.y, dx, dy
            self.preview_idle = self.canvas.after_idle(self.show_preview)

    def right_click(self, event):
        self.cancel_click()
        hit = self.hit(event)
        if hit and hit[0] is not None:
            self.select(hit[0], preserve=self.offset+hit[0] in self.selection)
            self.menu(event)

    def move(self, delta, *, extend=False, additive=False):
        if self.navigate:
            return self.navigate(delta, extend=extend, additive=additive)
        if self.items:
            i = 0 if self.active is None else min(len(self.items)-1, max(0, self.active+delta))
            self.select(i, extend=extend, additive=additive)
            self.reveal()

    def reveal(self):
        if self.active is None:
            return
        c = self.canvas
        top = c.canvasy(0)
        offset = self.active * self.height
        target = min(offset, max(top, offset+self.height-c.winfo_height()))
        if round(target-top):
            self.highlight(None)
            c.yview_scroll(round(target-top), "units")

    def wheel(self, event):
        self.canvas.yview_scroll(-round(event.delta * self.height / 120), "units")
        self.highlight(self.hit(event))
