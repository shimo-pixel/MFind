"""Continuous, fit-to-width PDF reading in the right-hand pane."""
from bisect import bisect_right
from collections import defaultdict
import tkinter as tk
from tkinter import ttk

from .pdf_preview import PdfCache, highlight, rectangles


class PdfView(ttk.Frame):
    gap = 8

    def __init__(self, parent, pool, on_error):
        super().__init__(parent)
        self.pool = pool
        self.cache = PdfCache()
        self.on_error = on_error
        self.layout = self.pending = self.timer = self.resize_timer = None
        self.pages = {}
        self.page = 0
        self.spans = defaultdict(list)
        self.offsets = []
        self.zoom = 1
        self.active = self.target = self.anchor = self.selection = None
        self.requested_page = None
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self.canvas = c = tk.Canvas(self, bg="#e8ebef", highlightthickness=0, width=1, height=1)
        c.grid(row=0, column=0, sticky="nsew")
        self.scroll = ttk.Scrollbar(self, command=c.yview)
        self.scroll.grid(row=0, column=1, sticky="ns")
        self.horizontal = ttk.Scrollbar(self, orient="horizontal", command=c.xview)
        self.horizontal.grid(row=1, column=0, sticky="ew")
        self.horizontal.grid_remove()
        c.configure(yscrollcommand=self.scrolled, xscrollcommand=self.horizontal.set)
        c.bind("<Configure>", self.resize)
        c.bind("<MouseWheel>", self.wheel)
        c.bind("<Button-1>", self.start_selection)
        c.bind("<B1-Motion>", self.extend_selection)
        c.bind("<Control-c>", self.copy_selection)
        c.bind("<Prior>", lambda _: self.go(self.page - 1))
        c.bind("<Next>", lambda _: self.go(self.page + 1))

    def clear(self):
        self.layout = self.active = self.target = None
        self.requested_page = None
        self.selection = self.anchor = None
        self.hits = ()
        self.spans.clear()
        self.offsets.clear()
        for timer in (self.timer, self.resize_timer):
            if timer is not None:
                self.after_cancel(timer)
        self.timer = self.resize_timer = None
        if self.pending:
            self.pending[1].cancel()
            self.pending = None
        self.canvas.delete("all")
        self.pages.clear()
        self.grid_remove()

    def show(self, result, hits, stop):
        self.layout = result.pdf
        self.stop = stop
        self.zoom = 1
        self.page = 0
        self.hits = hits
        starts = self.layout.starts
        for kind, ranges in result.highlights:
            for left, right in ranges:
                for index in range(self.layout.page_at(left), self.layout.page_at(right - 1) + 1):
                    start = starts[index]
                    self.spans[index].append((max(0, left-start), right-start, kind, left))
        self.grid()
        self.tkraise()
        self.reflow()

    def resize(self, _event):
        if not self.layout:
            return
        if self.resize_timer is not None:
            self.after_cancel(self.resize_timer)
        self.resize_timer = self.after(55 if self.offsets else 0, self.reflow)

    def change_zoom(self, delta):
        self.zoom = min(4, max(1, self.zoom + delta * .25))
        self.reflow()

    def wheel(self, event):
        if event.state & 4:
            self.change_zoom(1 if event.delta > 0 else -1)
        else:
            self.canvas.yview_scroll(-int(event.delta / 120) * 2, "units")
        return "break"

    def reflow(self):
        if self.resize_timer is not None:
            self.after_cancel(self.resize_timer)
            self.resize_timer = None
        if not self.layout or self.canvas.winfo_width() <= 1:
            return
        c = self.canvas
        if self.zoom > 1:
            self.horizontal.grid()
        else:
            self.horizontal.grid_remove()
        width = max(100, int((c.winfo_width() - 2 * self.gap) * self.zoom))
        if self.offsets and width == self.width:
            self.refresh()
            return
        fraction = c.yview()[0] if self.offsets else 0
        self.width = width
        self.pages.clear()
        self.selection = self.anchor = None
        c.delete("all")
        self.offsets.clear()
        top = self.gap
        for index in range(len(self.layout.sizes)):
            self.offsets.append(top)
            top += self.layout.dimensions(index, width)[1] + self.gap
        self.height = top
        c.configure(scrollregion=(0, 0, width + 2 * self.gap, top))
        c.yview_moveto(fraction)
        if self.target is not None:
            self.go(self.target, keep_target=True)
        self.refresh()

    def scrolled(self, first, last):
        self.scroll.set(first, last)
        if not self.offsets:
            return
        top = self.canvas.canvasy(0)
        page = max(0, bisect_right(self.offsets, top + self.gap) - 1)
        # Several short pages can fit in the viewport. Retain the selected
        # page when the scrollbar reaches its limit before that page is at top.
        if self.requested_page is not None and float(last) == 1:
            page = max(page, self.requested_page)
        self.requested_page = None
        self.page = page
        self.refresh()

    def go(self, page, keep_target=False):
        if not self.offsets:
            return
        if not keep_target:
            self.target = None
        page = max(0, min(len(self.offsets)-1, page))
        self.requested_page = page
        self.page = page
        self.canvas.yview_moveto((self.offsets[page] - self.gap) / self.height)
        self.refresh()

    def select_hit(self, index):
        old = self.active
        self.active = self.hits[index][0]
        self.target = self.layout.page_at(self.active)
        if self.offsets:
            self.go(self.target, keep_target=True)
            for page in list(self.pages):
                if any(hit in (old, self.active) for _, _, _, hit in self.spans.get(page, ())):
                    self.paint(page)

    def refresh(self):
        if not self.offsets or self.stop.is_set():
            return
        top = self.canvas.canvasy(0)
        first = max(0, bisect_right(self.offsets, top) - 1)
        end = bisect_right(self.offsets, top + self.canvas.winfo_height())
        visible = range(first, min(len(self.offsets), max(first + 1, end)))
        for page in list(self.pages):
            if page not in visible:
                self.canvas.delete(f"page-{page}")
                del self.pages[page]
        if self.pending is not None:
            return
        for page in visible:
            if page not in self.pages:
                future = self.pool.submit(self.cache.render, self.layout, page, self.width, self.stop)
                self.pending = page, future, self.width
                self.timer = self.after(8, self.deliver)
                break

    def deliver(self):
        self.timer = None
        page, future, width = self.pending
        if not future.done():
            self.timer = self.after(12, self.deliver)
            return
        self.pending = None
        if self.stop.is_set():
            return
        if width == self.width:
            try:
                self.pages[page] = (future.result(), None)
                self.paint(page)
            except Exception as error:
                self.on_error(error)
                return
        self.refresh()

    def left(self, page):
        return self.gap + (self.width - self.pages[page][0].image.width) // 2

    def paint(self, page):
        from PIL import ImageTk
        data = self.pages[page][0]
        image, rect = highlight(data, self.spans.get(page, ()), self.active)
        photo = ImageTk.PhotoImage(image, master=self)
        self.pages[page] = data, photo
        tag = f"page-{page}"
        self.canvas.delete(tag)
        x, y = self.left(page), self.offsets[page]
        self.canvas.create_image(x, y, image=photo, anchor="nw", tags=tag)
        if page == self.target:
            self.target = None
            if rect:
                width, height = self.canvas.winfo_width(), self.canvas.winfo_height()
                self.canvas.yview_moveto(max(0, y + rect[1] - height // 4) / self.height)
                self.canvas.xview_moveto(max(0, x + rect[0] - width // 4) / (self.width + 2*self.gap))
        self.draw_selection()

    def character(self, event):
        y = self.canvas.canvasy(event.y)
        page = bisect_right(self.offsets, y) - 1
        if page not in self.pages:
            return None
        x = self.canvas.canvasx(event.x) - self.left(page)
        y -= self.offsets[page]
        data = self.pages[page][0]
        if y > data.image.height:
            return None
        candidates = ((max(box[0]-x, x-box[2], 0)**2 + 4 * max(box[1]-y, y-box[3], 0)**2, i)
                      for i, box in enumerate(data.boxes) if box)
        nearest = min(candidates, default=None)
        return (page, nearest[1]) if nearest else None

    def start_selection(self, event):
        self.canvas.focus_set()
        self.canvas.delete("selection")
        self.anchor = self.character(event)
        self.selection = None

    def extend_selection(self, event):
        end = self.character(event)
        if self.anchor is None or not end:
            return
        first, last = sorted((self.anchor, end))
        self.selection = {}
        for page in range(first[0], last[0]+1):
            if page in self.pages:
                text = self.pages[page][0].text
                a = first[1] if page == first[0] else 0
                b = last[1]+1 if page == last[0] else len(text)
                self.selection[page] = a, b, text[a:b]
        self.draw_selection()

    def draw_selection(self):
        self.canvas.delete("selection")
        if not self.selection:
            return
        for page, (a, b, _) in self.selection.items():
            if page in self.pages:
                x, y = self.left(page), self.offsets[page]
                for left, top, right, bottom in rectangles(self.pages[page][0].boxes, a, b):
                    self.canvas.create_rectangle(x+left, y+top, x+right, y+bottom, fill="#337dcc",
                                                 stipple="gray25", outline="", tags="selection")

    def copy_selection(self, _event):
        if self.selection:
            self.clipboard_clear()
            self.clipboard_append("\n".join(text for _, _, text in self.selection.values()))
        return "break"
