"""Read-only Markdown preview. Keep source offsets for the existing search index."""
from bisect import bisect_left, bisect_right
from dataclasses import replace
from functools import lru_cache
from io import BytesIO
from pathlib import Path
import re
from threading import Lock
from urllib.parse import unquote, urlsplit
from xml.etree.ElementTree import tostring

from .docx_preview import Block, Formatted, Illustration, Inline, Layout, OBJECT
from .media import IMAGES

MATH_LOCK = Lock()
MATH_SCALE = 3
BODY = Inline(0, 0, None, 10.5, (), "#202733")
CODE = Inline(0, 0, "Consolas", 10, (), "#243b53", "#eef2f6")


def markdown_parser():
    from mistune import create_markdown
    from mistune.plugins.formatting import strikethrough
    from mistune.plugins.math import math, math_in_list, math_in_quote
    from mistune.plugins.table import table
    from mistune.plugins.task_lists import task_lists

    def delimiters(parser):
        # A price followed by another dollar sign must not swallow the next formula.
        parser.inline.specification["inline_math"] = (
            r"(?!\$\d+(?:[.,]\d+)?(?:[，。；、]|[ \t]+[^$\n]*[ \t]\$|[ \t]+\$))"
            + "(?:" + parser.inline.specification["inline_math"] + ")"
        )
        # Register before ordinary Markdown escapes. Code spans/fences stay literal.
        def parse(_, match, state):
            kind = "block_math" if match[0].startswith(r"\[") else "inline_math"
            state.append_token({"type": kind, "raw": match[0][2:-2]})
            return match.end()

        def display(_, match, state):
            raw = match["tex_body"] if match["tex_body"] is not None else match[0].strip()
            state.append_token({"type": "block_math", "raw": raw})
            return match.end()

        parser.block.register(
            "display_tex",
            r"^ {0,3}\\\[(?P<tex_body>[\s\S]*?)\\\][ \t]*(?:\n|$)|"
            r"^ {0,3}\\begin\{(?P<tex_env>equation\*?|align\*?|gather\*?)\}[\s\S]*?"
            r"\\end\{(?P=tex_env)\}[ \t]*(?:\n|$)", display, before="list")
        parser.inline.register("tex_delimiters", r"\\\([^\n]+?\\\)|\\\[[\s\S]+?\\\]", parse, before="escape")

    return create_markdown(renderer="ast", plugins=[
        table, task_lists, strikethrough, math, math_in_list, math_in_quote, delimiters,
    ])


@lru_cache(maxsize=64)
def formula_png(tex, inline):
    """Only rasterize internally generated glyph paths. Never run a TeX process."""
    if not tex or len(tex) > 2048 or re.search(
            r"\\(?:def|gdef|edef|newcommand|renewcommand|input|include|href|html|require)\b", tex):
        return None
    import resvg_py
    import ziamath

    if inline:
        # Text-style fractions become illegible in a narrow, 10-point preview.
        tex = re.sub(r"\\frac\b", r"\\dfrac", tex)
    with MATH_LOCK:
        math = ziamath.Math.fromlatex(tex, size=(11 if inline else 14) * MATH_SCALE,
                                      inline=inline, color="#172b43", margin=2)
        # Unsupported commands can otherwise look like a correctly typeset variable.
        if any(re.search(r"\\[a-zA-Z]+", node.text or "") for node in math.mathml.iter()):
            return None
        svg = math.svgxml()
        width, height = (float(svg.get(k)) for k in ("width", "height"))
        if not (0 < width <= 8192 and 0 < height <= 2048 and width * height <= 2000000):
            return None
        if any(node.get("href", "").endswith("_0") for node in svg.iter("use")):
            return None  # Missing font glyph. Keep the source readable.
        return resvg_py.svg_to_bytes(svg_string=tostring(svg, encoding="unicode"), skip_system_fonts=True)


def local_image(folder, url):
    """Only open relative raster files inside the document's folder."""
    from PIL import Image, ImageOps
    parts = urlsplit(url)
    relative = Path(unquote(parts.path))
    if (parts.scheme or parts.netloc or relative.anchor or ".." in relative.parts
            or ":" in str(relative) or relative.suffix.lower() not in IMAGES):
        return None
    path = (folder / relative).resolve()
    if not path.is_relative_to(folder.resolve()) or path.stat().st_size > 24 * 1024 * 1024:
        return None
    with Image.open(path) as image:
        if image.width * image.height > 24000000:
            return None
        image.thumbnail((1400, 900))
        return ImageOps.exif_transpose(image).convert("RGBA")


class Markdown:
    def __init__(self, source, folder, checkpoint):
        self.source, self.folder, self.checkpoint = source, folder, checkpoint
        self.parts, self.blocks, self.runs, self.images = [], [], [], []
        self.cursor = self.size = self.pixels = 0
        self.starts, self.ends, self.ranges = [], [], []

    def append(self, text, style=None, raw=None):
        if not text:
            return
        start = self.size
        self.parts.append(text)
        self.size += len(text)
        if style:
            self.runs.append(replace(style, start=start, end=self.size))
        if raw:
            # Syntax removed by the parser has no visible length. Find successive
            # leaves in reading order, never matching a repeated word backwards.
            pos = self.source.find(raw, self.cursor, self.cursor + len(raw) + 8192)
            if pos >= 0:
                self.cursor = pos + len(raw)
                self.starts.append(pos)
                self.ends.append(self.cursor)
                self.ranges.append((start, self.size))

    def map_spans(self, spans):
        mapped = []
        for a, b in spans:
            first = bisect_right(self.ends, a)
            last = bisect_left(self.starts, b) - 1
            if first > last:
                continue
            left, right = self.ranges[first][0], self.ranges[last][1]
            # A whole equation or picture is one selectable Tk object.
            if self.ranges[first][1] - left == self.ends[first] - self.starts[first]:
                left += max(0, a - self.starts[first])
            if right - self.ranges[last][0] == self.ends[last] - self.starts[last]:
                right -= max(0, self.ends[last] - b)
            if left < right and (not mapped or mapped[-1] != (left, right)):
                mapped.append((left, right))
        return tuple(mapped)

    def picture(self, image, raw, inline=False, scale=0):
        if image is None or self.pixels + image.width * image.height > 12000000:
            return False
        self.pixels += image.width * image.height
        self.images.append(Illustration(self.size, image, inline, scale))
        self.append(OBJECT, raw=raw)
        return True

    def math(self, raw, inline):
        from PIL import Image
        self.checkpoint()
        try:
            data = formula_png(raw.strip(), inline)
            if data:
                with Image.open(BytesIO(data)) as image:
                    if self.picture(image.convert("RGBA"), raw, inline, MATH_SCALE):
                        return
        except Exception:
            # Bad or unsupported LaTeX affects just this expression.
            pass
        self.append(raw, CODE, raw)

    def inline(self, nodes, style):
        for node in nodes:
            kind = node["type"]
            raw = node.get("raw", "")
            children = node.get("children", ())
            if kind in ("inline_math", "block_math"):
                self.math(raw, kind == "inline_math")
            elif kind == "codespan":
                self.append(raw, CODE, raw)
            elif kind in ("softbreak", "linebreak"):
                self.append("\n", raw="\n")
            elif kind in ("strong", "emphasis", "strikethrough", "link"):
                flag = {"strong": "bold", "emphasis": "italic",
                        "strikethrough": "overstrike", "link": "underline"}[kind]
                color = "#1565ad" if kind == "link" else style.color
                self.inline(children, replace(style, flags=style.flags + (flag,), color=color))
                if kind == "link":
                    self.skip_destination()
            elif kind == "image":
                self.checkpoint()
                url = node["attrs"]["url"]
                try:
                    image = local_image(self.folder, url)
                except (OSError, ValueError, RuntimeError, SyntaxError):
                    image = None
                label = "".join(child.get("raw", "") for child in children)
                if not self.picture(image, label or url):
                    self.append(label or url or "▧", replace(style, color="#637080"), label or url)
                self.skip_destination()
            elif children:
                self.inline(children, style)
            else:
                self.append(raw, style, raw)

    def skip_destination(self):
        tail = re.match(r"\]\((?:\\.|[^)\\\n])*\)", self.source[self.cursor:self.cursor + 4096])
        if tail:
            self.cursor += tail.end()

    def row(self, cells, header):
        columns = []
        start = self.size
        for cell in cells:
            if columns:
                self.append("\t")
            columns.append((1, cell["attrs"].get("align") or "left"))
            self.inline(cell["children"], replace(BODY, points=10, flags=("bold",) if header else ()))
        self.finish(start, Layout(columns=tuple(columns), header=header))

    def finish(self, start, layout):
        if self.size == start:
            return
        if not self.parts[-1].endswith("\n"):
            self.append("\n")
        self.blocks.append(Block(start, self.size, layout))

    def blocks_from(self, nodes, indent=0, quote=False, prefix=""):
        for node in nodes:
            self.checkpoint()
            kind = node["type"]
            children = node.get("children", ())
            attrs = node.get("attrs", {})
            raw = node.get("raw", "")
            if kind == "blank_line":
                continue
            if kind == "list":
                for i, item in enumerate(children, attrs.get("start", 1)):
                    label = f"{i}." if attrs["ordered"] else "•"
                    if item["type"] == "task_list_item":
                        label = "☑" if item["attrs"]["checked"] else "☐"
                    self.blocks_from(item["children"], indent + 16, quote, label + "\t")
                continue
            if kind == "block_quote":
                self.blocks_from(children, indent + 10, True, prefix)
                prefix = ""
                continue
            if kind in ("table", "table_body"):
                self.blocks_from(children, indent, quote)
                continue
            if kind in ("table_head", "table_row"):
                self.row(children, kind == "table_head")
                continue

            start = self.size
            style = BODY
            layout = Layout(left=indent, after=5, leading=3)
            if quote:
                layout = replace(layout, background="#f0f5fa", right=5)
                style = replace(style, color="#4b6076")
            if prefix:
                self.append(prefix, replace(BODY, color="#366291"))
                layout = replace(layout, first=-16, list_tab=indent, after=2)
                prefix = ""
            if kind == "heading":
                size = (18, 15, 13, 12, 11, 10.5)[attrs["level"] - 1]
                style = replace(style, points=size, flags=("bold",), color="#102841")
                layout = replace(layout, before=7 if start else 0, after=5)
            if kind == "block_math" or (kind == "block_code" and attrs.get("info") == "math"):
                self.math(raw.rstrip("\n"), False)
                layout = replace(layout, align="center")
            elif kind == "block_code":
                code = raw.removesuffix("\n")
                self.append(code, CODE, code)
                layout = replace(layout, left=indent + 6, background=CODE.background, leading=2)
            elif kind == "thematic_break":
                self.append("─" * 16, replace(BODY, color="#bac6d2"))
                layout = replace(layout, align="center")
            elif children:
                if len(children) == 1 and children[0]["type"] in ("image", "block_math"):
                    layout = replace(layout, align="center")
                self.inline(children, style)
            else:
                self.append(raw, style, raw)
            self.finish(start, layout)

    def render(self, result):
        self.blocks_from(markdown_parser()(self.source))
        self.checkpoint()
        if not self.parts:
            return result
        doc = Formatted("".join(self.parts), tuple(self.runs), tuple(self.blocks), tuple(self.images), ())
        matches, blocks = self.map_spans(result.matches), self.map_spans(result.blocks)
        if (result.matches or result.blocks) and not (matches or blocks):
            # The only match can be hidden Markdown syntax, e.g. a link target.
            return result
        return replace(result, text=doc.text, formatting=doc, matches=matches, blocks=blocks)
