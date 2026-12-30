"""Read DOCX body formatting for a continuous, selectable preview."""
from collections import OrderedDict, defaultdict
from dataclasses import dataclass
from io import BytesIO
import posixpath
import re
from urllib.parse import unquote
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from .documents import validate_office

OBJECT = "\ufffc"
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
BLIP = "{http://schemas.openxmlformats.org/drawingml/2006/main}blip"
EMBED = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed"


@dataclass(frozen=True)
class Inline:
    start: int
    end: int
    family: str | None
    points: float
    flags: tuple[str, ...]
    color: str | None
    background: str | None = None


@dataclass(frozen=True)
class Layout:
    align: str = "left"
    left: float = 0
    first: float = 0
    right: float = 0
    before: float = 0
    after: float = 3
    leading: float = 3
    columns: tuple[tuple[int, str], ...] = ()
    header: bool = False
    list_tab: float = 0
    background: str | None = None


@dataclass(frozen=True)
class Block:
    start: int
    end: int
    layout: Layout


@dataclass(frozen=True)
class Illustration:
    position: int
    image: object
    inline: bool = False
    pixels_per_point: float = 0


@dataclass(frozen=True)
class Formatted:
    text: str
    runs: tuple[Inline, ...]
    blocks: tuple[Block, ...]
    images: tuple[Illustration, ...]
    # Display-only numbers and image placeholders have no offsets in the index.
    insertions: tuple[tuple[int, int], ...]


class DocumentCache:
    """Per-window, accessed only by the serial preview worker. Never cache search hits."""

    def __init__(self):
        self.documents = OrderedDict()

    def read(self, path, checkpoint):
        stat = path.stat()
        signature = (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino)
        entry = self.documents.pop(path, None)
        if entry and entry[0] == signature:
            self.documents[path] = entry
            return entry[1]
        document = read_formatted(path, checkpoint)
        checkpoint()
        # Include decoded pixels and object overhead in the retention budget.
        cost = (len(document.text) * 4 + 320 * (len(document.blocks) + len(document.runs))
                + sum(pic.image.width * pic.image.height * 4 for pic in document.images))
        budget = 24 * 1024 * 1024
        if cost <= budget:
            while len(self.documents) >= 5 or sum(v[2] for v in self.documents.values()) + cost > budget:
                self.documents.popitem(last=False)
            self.documents[path] = signature, document, cost
        return document


def value(node, name):
    child = node.find(W + name) if node is not None else None
    return child.get(W + "val") if child is not None else None


def number(text, default=0):
    try:
        return int(text)
    except (ValueError, TypeError):
        return default


def font_properties(node):
    if node is None:
        return {}
    props = {}
    for element in node:
        tag = element.tag[len(W):]
        val = element.get(W + "val")
        if tag == "rFonts":
            for family in ("eastAsia", "ascii", "hAnsi"):
                if name := element.get(W + family):
                    props[family] = name
        elif tag == "sz" and val:
            props["size"] = min(32, max(7, number(val, 20) / 2))
        elif tag == "color":
            props["color"] = "#" + val if val and re.fullmatch("[0-9a-fA-F]{6}", val) else None
        elif tag in ("b", "i", "u", "strike"):
            props[tag] = val not in ("0", "false", "off", "none")
    return props


def paragraph_properties(node):
    if node is None:
        return {}
    props = {}
    for element in node:
        if element.tag == W + "jc":
            props["align"] = {"center": "center", "right": "right", "end": "right"}.get(
                element.get(W + "val"), "left")
        elif element.tag == W + "outlineLvl":
            level = number(element.get(W + "val"), 9)
            props["heading"] = level + 1 if level < 9 else 0
        elif element.tag == W + "numPr":
            if (ident := value(element, "numId")) is not None:
                props["numId"] = ident
            if (level := value(element, "ilvl")) is not None:
                props["level"] = number(level)
        elif element.tag == W + "tabs":
            for stop in element.findall(W + "tab"):
                if stop.get(W + "val") == "num":
                    props["list_tab"] = number(stop.get(W + "pos")) / 20
        elif element.tag == W + "ind":
            # Word stores distances in twips or hundredths of a character.
            for key, names in (("left", ("start", "left")), ("right", ("end", "right")),
                               ("first", ("hanging", "firstLine"))):
                for name in names:
                    chars = element.get(W + name + "Chars")
                    twips = element.get(W + name)
                    if chars is not None or twips is not None:
                        sign = -1 if name == "hanging" else 1
                        props[key] = (sign * number(chars) / 100, 0) if chars is not None else (
                            0, sign * number(twips) / 20)
                        break
        elif element.tag == W + "spacing":
            for key in ("before", "after", "line"):
                if (amount := element.get(W + key)) is not None:
                    props[key] = number(amount)
            if rule := element.get(W + "lineRule"):
                props["rule"] = rule
    return props


class Styles:
    def __init__(self, root):
        self.nodes = {node.get(W + "styleId"): node for node in root.findall(W + "style")}
        self.normal = next((key for key, node in self.nodes.items() if node.get(W + "type") == "paragraph"
                            and node.get(W + "default") in ("1", "true")), "Normal")
        self.paragraph = paragraph_properties(root.find(f"{W}docDefaults/{W}pPrDefault/{W}pPr"))
        self.font = font_properties(root.find(f"{W}docDefaults/{W}rPrDefault/{W}rPr"))
        self.resolved = {}

    def resolve(self, key):
        if key in self.resolved:
            return self.resolved[key]
        original = key
        paragraph, font = {}, {}
        seen = set()
        while key in self.nodes and key not in seen:
            seen.add(key)
            node = self.nodes[key]
            props = paragraph_properties(node.find(W + "pPr"))
            name = value(node, "name") or ""
            if name.lower() == "title" or re.fullmatch(r"heading\s*[1-9]", name, re.I):
                props.setdefault("heading", 1 if name.lower() == "title" else int(name[-1]))
            paragraph = props | paragraph
            font = font_properties(node.find(W + "rPr")) | font
            key = value(node, "basedOn")
        self.resolved[original] = paragraph, font
        return paragraph, font


def format_number(n, kind):
    if kind in ("upperLetter", "lowerLetter") and 0 < n <= 18278:
        letter = chr(ord("A") + (n - 1) % 26)
        return (letter.lower() if kind == "lowerLetter" else letter) * ((n - 1) // 26 + 1)
    if kind in ("chineseCounting", "chineseCountingThousand") and 0 < n < 10000:
        result = ""
        for power, unit in ((1000, "千"), (100, "百"), (10, "十"), (1, "")):
            digit = n // power % 10
            if digit:
                if digit != 1 or power != 10 or result:
                    result += "零一二三四五六七八九"[digit]
                result += unit
            elif result and n % power and not result.endswith("零"):
                result += "零"
        return result
    if kind in ("lowerRoman", "upperRoman") and 0 < n < 4000:
        result = ""
        for amount, symbol in ((1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"),
                               (90, "XC"), (50, "L"), (40, "XL"), (10, "X"), (9, "IX"),
                               (5, "V"), (4, "IV"), (1, "I")):
            count, n = divmod(n, amount)
            result += symbol * count
        return result.lower() if kind == "lowerRoman" else result
    return str(n).zfill(2) if kind == "decimalZero" else str(n)


class Numbering:
    """Resolve Word list instances and advance counters in document order."""

    def __init__(self, root):
        templates = {node.get(W + "abstractNumId"): node for node in root.findall(W + "abstractNum")}
        self.levels = {}
        self.counters = defaultdict(dict)
        for instance in root.findall(W + "num"):
            template = templates.get(value(instance, "abstractNumId"))
            if template is None:
                continue
            ident = instance.get(W + "numId")
            overrides = {node.get(W + "ilvl"): node for node in instance.findall(W + "lvlOverride")}
            for level in template.findall(W + "lvl"):
                key = level.get(W + "ilvl")
                override = overrides.get(key)
                if override is not None and override.find(W + "lvl") is not None:
                    level = override.find(W + "lvl")
                start = number(value(override, "startOverride"), number(value(level, "start"), 1))
                self.levels[ident, number(key)] = (level, start)

    def advance(self, ident, depth):
        level, start = self.levels.get((ident, depth), (None, 1))
        if level is None or ident == "0":
            return None, ""
        counters = self.counters[ident]
        for child in tuple(counters):
            if child > depth:
                definition, _ = self.levels[ident, child]
                restart = number(value(definition, "lvlRestart"), child)
                if restart and depth < restart:
                    del counters[child]
        counters[depth] = counters.get(depth, start - 1) + 1

        def substitute(match):
            index = int(match[1]) - 1
            definition, initial = self.levels.get((ident, index), (None, 1))
            return format_number(counters.get(index, initial), value(definition, "numFmt"))

        kind = value(level, "numFmt")
        pattern = value(level, "lvlText") or ""
        if kind == "none" or not pattern:
            return level, ""
        label = re.sub(r"%([1-9])", substitute, pattern)
        if kind == "bullet" and any("\uf000" <= char <= "\uf8ff" for char in label):
            label = "•"
        suffix = {"nothing": "", "space": " "}.get(value(level, "suff"), "\t")
        return level, label + suffix


def paragraph_layout(props, size):
    def points(key):
        chars, distance = props.get(key, (0, 0))
        return chars * size + distance

    heading = props.get("heading", 0)
    before = props.get("before", 100 if heading else 0) / 20
    after = props.get("after", 90 if heading else 60) / 20
    leading = 3
    if "line" in props:
        if props.get("rule", "auto") == "auto":
            leading = size * (props["line"] / 240 - 1)
        else:
            leading = props["line"] / 20 - size
    return Layout(props.get("align", "left"), points("left"), points("first"), points("right"),
                  before, after, leading, list_tab=props.get("list_tab", 0))


def read_formatted(path, checkpoint):
    validate_office(path)
    with ZipFile(path) as archive:
        names = set(archive.namelist())

        def xml(name):
            checkpoint()
            return ET.fromstring(archive.read(name)) if name in names else ET.Element("empty")

        body = xml("word/document.xml").find(W + "body")
        if body is None:
            raise ValueError("Missing DOCX body")
        styles = Styles(xml("word/styles.xml"))
        numbering = Numbering(xml("word/numbering.xml"))
        pictures = {rel.get("Id"): posixpath.normpath(posixpath.join("word", unquote(rel.get("Target")))).lstrip("/")
                    for rel in xml("word/_rels/document.xml.rels")
                    if rel.get("Type", "").endswith("/image") and rel.get("Target")
                    and rel.get("TargetMode") != "External"}
        return read_body(body, styles, numbering, archive, pictures, checkpoint)


def read_body(body, styles, numbering, archive, pictures, checkpoint):
    fragments, runs, blocks, images = [], [], [], []
    insertions = []
    image_cache = {}
    offset = 0

    def append(text):
        nonlocal offset
        fragments.append(text)
        offset += len(text)

    def picture(rel):
        from PIL import Image, ImageOps

        checkpoint()
        name = pictures.get(rel)
        if not name or len(images) >= 64:
            return None
        if name not in image_cache:
            try:
                if len(image_cache) >= 32 or archive.getinfo(name).file_size > 16 * 1024 * 1024:
                    return None
                with Image.open(BytesIO(archive.read(name))) as image:
                    if image.width * image.height > 24_000_000:
                        return None
                    image.thumbnail((760, 430), Image.Resampling.LANCZOS)
                    image_cache[name] = ImageOps.exif_transpose(image).convert("RGBA")
            except (KeyError, OSError, ValueError, Image.DecompressionBombError):
                return None
        return image_cache[name]

    def properties(element, *, advance=False):
        ppr = element.find(W + "pPr")
        paragraph_style, font_style = styles.resolve(value(ppr, "pStyle") or styles.normal)
        props = styles.paragraph | paragraph_style
        direct = paragraph_properties(ppr)
        label = ""
        label_font = {}
        if advance and ("numId" in direct or "numId" in props):
            ident = direct.get("numId", props.get("numId"))
            depth = direct.get("level", props.get("level", 0))
            level, label = numbering.advance(ident, depth)
            if level is not None:
                # List indents override List Paragraph defaults. An explicit
                # paragraph indent (including zero) still wins over the list.
                props.update(paragraph_properties(level.find(W + "pPr")))
                if ppr is not None:
                    label_font.update(font_properties(ppr.find(W + "rPr")))
                label_font.update(font_properties(level.find(W + "rPr")))
        props.update(direct)
        if label.endswith("\t") and "list_tab" not in props:
            props["list_tab"] = props.get("left", (0, 0))[1]
        return props, font_style, label, label_font

    def add_run(start, end, font, heading, *, latin=False):
        east = font.get("eastAsia")
        west = font.get("ascii") or font.get("hAnsi")
        family = (west or east) if latin else (east or west)
        flags = tuple(name for key, name in (("b", "bold"), ("i", "italic"), ("u", "underline"),
                                             ("strike", "overstrike")) if font.get(key, key == "b" and heading))
        runs.append(Inline(start, end, family, font.get("size", 10), flags, font.get("color")))

    def paragraph(element, *, table=False):
        checkpoint()
        props, font_style, label, label_font = properties(element, advance=True)
        base_font = styles.font | font_style
        heading = props.get("heading", 0)
        if heading and "size" not in font_style:
            base_font["size"] = max(11, 19 - heading * 2)
        start = offset
        if label:
            if table:
                label = label.replace("\t", " ")
            append(label)
            insertions.append((start, offset))
            add_run(start, offset, base_font | label_font, heading, latin=label.isascii())
        content_start = offset
        picture_break = None
        first_size = base_font.get("size", 10)
        for run in element.iter(W + "r"):
            rpr = run.find(W + "rPr")
            font = base_font
            if rpr is not None:
                _, character = styles.resolve(value(rpr, "rStyle"))
                font = base_font | character | font_properties(rpr)
            size = font.get("size", 10)
            if offset == content_start:
                first_size = size
            run_start = offset
            latin = True
            for node in run:
                if node.tag == W + "t":
                    text = (node.text or "").replace(OBJECT, "\ufffd")
                    latin = latin and text.isascii()
                    append(text)
                elif node.tag == W + "tab":
                    append(" " if table else "\t")
                elif node.tag in (W + "br", W + "cr") and node.get(W + "type") in (None, "textWrapping"):
                    append(" " if table else "\n")
                elif node.tag == W + "drawing":
                    for blip in node.iter(BLIP):
                        image = picture(blip.get(EMBED))
                        if image is None:
                            continue
                        hidden_start = offset
                        tall = not table and image.height > 40
                        if tall and offset > start and picture_break != offset:
                            append("\n")
                        position = offset
                        append(OBJECT)
                        if tall:
                            append("\n")
                            picture_break = offset
                        images.append(Illustration(position, image))
                        insertions.append((hidden_start, offset))
            if offset > run_start:
                add_run(run_start, offset, font, heading, latin=latin)
        if not table:
            if picture_break == offset:
                # The line break after a final picture also ends this paragraph.
                insertions[-1] = (insertions[-1][0], offset - 1)
            else:
                append("\n")
            blocks.append(Block(start, offset, paragraph_layout(props, first_size)))

    def table(node):
        for row_index, row in enumerate(node.findall(W + "tr")):
            start = offset
            columns = []
            for cell in row.findall(W + "tc"):
                width = cell.find(f"{W}tcPr/{W}tcW")
                weight = number(width.get(W + "w")) if width is not None else 0
                first = cell.find(W + "p")
                align = properties(first)[0].get("align", "left") if first is not None else "left"
                if columns or align != "left":
                    append("\t")
                columns.append((weight, align))
                for count, element in enumerate(cell.iter(W + "p")):
                    if count:
                        append(" ")
                    paragraph(element, table=True)
            append("\n")
            blocks.append(Block(start, offset, Layout(columns=tuple(columns), header=row_index == 0)))
        append("\n")

    def visit(nodes):
        for node in nodes:
            if node.tag == W + "p":
                paragraph(node)
            elif node.tag == W + "tbl":
                table(node)
            else:
                visit(node)

    visit(body)
    return Formatted("".join(fragments), tuple(runs), tuple(blocks), tuple(images), tuple(insertions))


def clear_formatting(widget):
    if tags := getattr(widget, "docx_tags", ()):
        widget.tag_delete(*tags)
        widget.configure(padx=16)
    if getattr(widget, "docx_resize", None) is not None:
        widget.after_cancel(widget.docx_resize)
    widget.docx_resize = None
    widget.docx_tags = []
    widget.docx_tables = {}
    widget.docx_margins = {}
    widget.docx_images = []


def preview_padding(width):
    # Preserve a 278 px text column when possible, even in the default narrow pane.
    return max(6, min(16, (width - 278) // 2))


def picture_thumbnail(widget, source, width):
    from PIL import Image, ImageTk

    frame = source.copy()
    frame.thumbnail((width, 430), Image.Resampling.LANCZOS)
    return ImageTk.PhotoImage(frame, master=widget)


def fit_pictures(widget, width):
    widget.docx_resize = None
    for index, (name, source, photo) in enumerate(widget.docx_images):
        if photo.width() == min(source.width, width):
            continue
        resized = picture_thumbnail(widget, source, width)
        widget.image_configure(name, image=resized)
        widget.docx_images[index] = name, source, resized


def resize_layout(widget, width):
    if not getattr(widget, "docx_tags", None):
        return
    padding = preview_padding(width)
    widget.configure(padx=padding)
    width = max(100, width - 2 * padding - 6)
    if widget.docx_images:
        if widget.docx_resize is not None:
            widget.after_cancel(widget.docx_resize)
            widget.docx_resize = None
        if any(photo.width() != min(source.width, width) for _, source, photo in widget.docx_images):
            widget.docx_resize = widget.after(100, fit_pictures, widget, width)
    for tag, (first, left, right) in getattr(widget, "docx_margins", {}).items():
        # Keep a usable line width when the preview is narrower than the Word page.
        factor = min(1, max(1, width - 60) / max(1, max(first, left) + right))
        widget.tag_configure(tag, lmargin1=round(first * factor), lmargin2=round(left * factor),
                             rmargin=round(right * factor))
    for tag, columns in getattr(widget, "docx_tables", {}).items():
        weights = [weight for weight, _ in columns]
        if min(weights) <= 0:
            weights = [1] * len(columns)
        step = max(100, width - 12) / sum(weights)
        tabs = []
        left = 0
        for weight, (_, align) in zip(weights, columns):
            size = weight * step
            if left or align != "left":
                anchor = {"left": 0, "center": 0.5, "right": 1}[align]
                tabs.extend((max(1, round(left + anchor * size)), align))
            left += size
        widget.tag_configure(tag, tabs=tuple(tabs))


def apply_formatting(widget, document, position, width, family):
    if document.images:
        image_width = max(100, width - 2 * preview_padding(width) - 6)
        widget.configure(state="normal")
        try:
            for illustration in document.images:
                offset = illustration.position
                source = illustration.image
                if illustration.pixels_per_point:
                    # Typeset at high resolution, then match the current Tk font scale.
                    scale = widget.winfo_fpixels("1p") / illustration.pixels_per_point
                    if scale < 1:
                        from PIL import Image
                        source = source.resize((max(1, round(source.width * scale)),
                                                max(1, round(source.height * scale))), Image.Resampling.LANCZOS)
                photo = picture_thumbnail(widget, source, image_width)
                widget.delete(position(offset), position(offset + 1))
                name = widget.image_create(position(offset), image=photo, padx=2,
                                           pady=0 if illustration.inline else 5, align="center")
                widget.docx_images.append((name, source, photo))
        finally:
            widget.configure(state="disabled")

    def add_group(mapping, options, table_options=False):
        for key, spans in mapping.items():
            tag = f"docx-{len(widget.docx_tags)}"
            widget.docx_tags.append(tag)
            widget.tag_configure(tag, **options(key))
            if table_options:
                if key.columns:
                    widget.docx_tables[tag] = key.columns
                elif key.left or key.first or key.right:
                    widget.docx_margins[tag] = (pixels(key.left + key.first), pixels(key.left), pixels(key.right))
            for start in range(0, len(spans), 512):
                widget.tag_add(tag, *spans[start:start + 512])
            widget.tag_lower(tag, "block")

    scale = widget.winfo_fpixels("1p")

    def pixels(points):
        return round(max(0, min(600, points)) * scale)

    def grouped_ranges(items, get_key):
        # Most adjacent paragraphs use the same style. Apply a single Tk range.
        groups = defaultdict(list)
        previous = None
        last = -1
        for item in items:
            key = get_key(item)
            if previous == key and last == item.start:
                groups[key][-1] = position(item.end)
            else:
                groups[key].extend((position(item.start), position(item.end)))
            previous, last = key, item.end
        return groups

    def block_style(key):
        if key.columns:
            return dict(background="#e7eef6" if key.header else "#f3f6f9", lmargin1=4, lmargin2=4,
                        spacing1=2, spacing3=3)
        # Tk's spacing2 only applies between wrapped lines. Split the same
        # leading around each paragraph so short paragraphs keep the rhythm.
        leading = pixels(min(key.leading, 24))
        options = dict(justify=key.align, spacing1=pixels(min(key.before, 36)) + leading // 2,
                       spacing2=leading, spacing3=pixels(min(key.after, 36)) + leading - leading // 2)
        if key.background:
            options["background"] = key.background
        if key.list_tab > 0:
            options["tabs"] = (max(1, pixels(key.list_tab)),)
        return options

    add_group(grouped_ranges(document.blocks, lambda block: block.layout), block_style, table_options=True)
    resize_layout(widget, width)

    def run_key(run):
        return run.family or family, -pixels(run.points), run.flags, run.color, run.background

    def run_style(key):
        family_name, points, flags, color, background = key
        return dict(font=(family_name, points, " ".join(flags) or "normal"),
                    **({"foreground": color} if color else {}),
                    **({"background": background} if background else {}))

    add_group(grouped_ranges(document.runs, run_key), run_style)
