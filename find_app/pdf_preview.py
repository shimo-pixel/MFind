"""Local PDF page layout, text coordinates and bounded, query-independent page cache."""
from bisect import bisect_right
from collections import OrderedDict
from contextlib import closing
from dataclasses import dataclass
import math
from pathlib import Path

from .embedding import Cancelled
from .pdf_text import PDF_LOCK, page_text


def check(stop):
    if stop.is_set():
        raise Cancelled()


def signature(path):
    stat = path.stat()
    return path, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino


@dataclass(frozen=True)
class PdfLayout:
    path: Path
    identity: tuple
    sizes: tuple
    starts: tuple
    text: str

    def page_at(self, offset):
        return max(0, bisect_right(self.starts, offset) - 1)

    def scale(self, index, width):
        w, h = self.sizes[index]
        # Limit bitmap allocations even for unusually long pages.
        return min(width / w, 4096 / h, 4096 / w, math.sqrt(6000000 / (w * h)))

    def dimensions(self, index, width):
        scale = self.scale(index, width)
        w, h = self.sizes[index]
        return math.ceil(w * scale), math.ceil(h * scale)


@dataclass(frozen=True)
class PdfPage:
    image: object
    text: str
    boxes: tuple


class PdfCache:
    """Owned by one preview worker. Close file handles after each read."""

    def __init__(self):
        self.layout = None
        self.pages = OrderedDict()

    def read(self, path, with_text, stop):
        check(stop)
        identity = signature(path)
        if self.layout and self.layout.identity == identity and (not with_text or self.layout.starts):
            return self.layout

        sizes, starts, parts = [], [], []
        offset = 0
        with PDF_LOCK:
            import pypdfium2 as pdfium
            with pdfium.PdfDocument(path) as doc:
                for index in range(len(doc)):
                    check(stop)
                    size = doc.get_page_size(index)
                    if not all(math.isfinite(v) and v > 0 for v in size):
                        raise ValueError("Invalid PDF page size")
                    sizes.append(size)
                    if with_text:
                        text = page_text(doc, index)
                        starts.append(offset)
                        parts.append(text)
                        offset += len(text) + 1
        if not sizes:
            raise ValueError("Empty PDF")
        check(stop)
        self.layout = PdfLayout(path, identity, tuple(sizes), tuple(starts), "\n".join(parts))
        return self.layout

    def render(self, layout, index, width, stop):
        check(stop)
        if signature(layout.path) != layout.identity:
            raise OSError("PDF changed")
        key = layout.identity, index, width
        if key in self.pages:
            self.pages.move_to_end(key)
            return self.pages[key][0]
        result = render_page(layout, index, width, stop)
        check(stop)
        cost = result.image.width * result.image.height * 3 + len(result.boxes) * 200
        budget = 24 * 1024 * 1024
        if cost <= budget:
            while len(self.pages) >= 8 or sum(size for _, size in self.pages.values()) + cost > budget:
                self.pages.popitem(last=False)
            self.pages[key] = result, cost
        return result


def render_page(layout, index, width, stop):
    with PDF_LOCK:
        import pypdfium2 as pdfium
        check(stop)
        with pdfium.PdfDocument(layout.path) as doc, closing(doc[index]) as page:
            scale = layout.scale(index, width)
            with closing(page.render(scale=scale)) as bitmap:
                image = bitmap.to_pil().convert("RGB")
                position = bitmap.get_posconv(page)
            check(stop)
            with closing(page.get_textpage()) as layer:
                text = layer.get_text_range()
                boxes = []
                # PDFium's text indices count UTF-16 units and can omit internal glyphs.
                unit = 0
                for i, char in enumerate(text):
                    if i % 256 == 0:
                        check(stop)
                    glyph = pdfium.raw.FPDFText_GetCharIndexFromTextIndex(layer, unit)
                    unit += 2 if ord(char) > 0xffff else 1
                    box = None
                    if glyph >= 0 and not char.isspace():
                        try:
                            left, bottom, right, top = layer.get_charbox(glyph)
                            x0, y0 = position.to_bitmap(left, top)
                            x1, y1 = position.to_bitmap(right, bottom)
                            box = min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)
                        except pdfium.PdfiumError:
                            pass
                    boxes.append(box)
        return PdfPage(image, text, tuple(boxes))


def rectangles(boxes, start, end):
    """Merge neighboring glyphs into a line while preserving column gaps."""
    previous = None
    for box in boxes[start:end]:
        if box is None:
            continue
        x0, y0, x1, y1 = box
        if previous:
            left, top, right, bottom = previous
            if (left <= x0 <= right + max(3, bottom - top)
                    and min(bottom, y1) > max(top, y0)):
                previous = left, min(top, y0), max(right, x1), max(bottom, y1)
                continue
            yield previous
        previous = box
    if previous:
        yield previous


def highlight(page, spans, active):
    from PIL import Image, ImageDraw

    if not spans:
        return page.image, None
    overlay = Image.new("RGBA", page.image.size)
    draw = ImageDraw.Draw(overlay)
    target = None
    for start, end, kind, hit in sorted(spans, key=lambda span: span[3] == active):
        color = ((255, 142, 35, 135) if hit == active else
                 (255, 205, 57, 110) if kind == "match" else (85, 164, 255, 85))
        for rect in rectangles(page.boxes, start, end):
            if hit == active and target is None:
                target = rect
            draw.rectangle(rect, fill=color)
    return Image.alpha_composite(page.image.convert("RGBA"), overlay).convert("RGB"), target
