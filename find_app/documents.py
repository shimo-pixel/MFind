import codecs
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from itertools import islice
from zipfile import BadZipFile, ZipFile

from .media import IMAGES, is_image


OFFICE = {".docx", ".xlsx", ".pptx"}
TEXT = set(("""
    .txt .rst .log .csv .tsv .json .jsonl .xml .yaml .yml .ini .toml .conf
    .cfg .sql .py .pyw .js .jsx .ts .tsx .java .c .h .cc .cpp .hpp .cs .go .rs
    .rb .php .swift .kt .ps1 .sh .bat .cmd .css .vue .html .htm
""").split())
MARKDOWN = {".md", ".markdown", ".mdown", ".mkd"}
TEXT |= MARKDOWN
SUPPORTED = TEXT | OFFICE | {".pdf"} | IMAGES
HAN = r"\u3400-\u9fff\uf900-\ufaff\U00020000-\U000323af"
CHUNK_VERSION = 1
PDF_CHUNK_VERSION = 2
WHOLE_SIGNATURE = "whole:direct-v1"


class DocumentError(Exception):
    pass


class WebText(HTMLParser):
    block_tags = {"p", "div", "li", "br", "h1", "h2", "h3", "tr", "section"}
    hidden_tags = {"script", "style", "template"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.hidden_tags:
            self.hidden += 1
        if tag in self.block_tags and not self.hidden:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.hidden_tags and self.hidden:
            self.hidden -= 1
        if tag in self.block_tags and not self.hidden:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(re.sub(r"[ \t\r\n]+", " ", data))


def read_text(path):
    content = path.read_bytes()
    for marks, encoding in [
        ((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE), "utf-32"),
        ((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE), "utf-16"),
        ((codecs.BOM_UTF8,), "utf-8-sig"),
    ]:
        if content.startswith(marks):
            return content.decode(encoding)
    if b"\0" in content:
        pair = content[:4096]
        left, right = pair[::2], pair[1::2]
        for lane, encoding in [(right, "utf-16-le"), (left, "utf-16-be")]:
            if lane and lane.count(0) / len(lane) > 0.35:
                return content.decode(encoding)
        raise DocumentError("文件含二进制数据或编码无法识别")
    for encoding in ("utf-8", "gb18030", "cp1252"):
        try:
            return content.decode(encoding)
        except UnicodeError:
            continue
    raise DocumentError("无法识别文本编码")


def spreadsheet_text(path):
    from openpyxl import load_workbook

    sheetbook = load_workbook(path, read_only=True, data_only=False, keep_links=False)
    try:
        for sheet in sheetbook:
            yield sheet.title
            # Some producers write an incorrect used range.
            sheet.reset_dimensions()
            for row in sheet.values:
                cells = [" ".join(str(value).splitlines()) for value in row if value is not None]
                if cells:
                    yield " | ".join(cells)
    finally:
        sheetbook.close()


def slides_text(path):
    from pptx import Presentation

    def shape_text(shapes):
        for shape in shapes:
            if shape.has_text_frame:
                yield shape.text.replace("\v", " ")
            if shape.has_table:
                for row in shape.table.rows:
                    yield " | ".join(" ".join(cell.text.splitlines()) for cell in row.cells)
            nested = getattr(shape, "shapes", None)
            if nested is not None:
                yield from shape_text(nested)

    for slide in Presentation(path).slides:
        yield from shape_text(slide.shapes)
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
            yield slide.notes_slide.notes_text_frame.text.replace("\v", " ")


def validate_office(path):
    if path.name.startswith("~$"):
        raise DocumentError("Office 临时文件")
    try:
        with ZipFile(path) as archive:
            if sum(item.file_size for item in archive.infolist()) > 384 * 1024 * 1024:
                raise DocumentError("Office 解包体积超过 384 MiB")
    except BadZipFile as exc:
        raise DocumentError("Office 文件已加密或已损坏") from exc


def extract(path, checkpoint=lambda: None):
    extension = path.suffix.lower()
    if extension in OFFICE:
        validate_office(path)

    if extension == ".docx":
        from docx import Document

        document = Document(path)
        for element in document.element.body.iter():
            if element.tag.endswith("}p"):
                checkpoint()
                yield "".join(node.text or "" for node in element.iter() if node.tag.endswith("}t"))
    elif extension == ".xlsx":
        yield from spreadsheet_text(path)
    elif extension == ".pptx":
        yield from slides_text(path)
    elif extension == ".pdf":
        from .pdf_text import extract_pdf

        yield from extract_pdf(path, checkpoint)
    else:
        value = read_text(path)
        if extension in {".html", ".htm"}:
            reader = WebText()
            reader.feed(value)
            reader.close()
            value = "".join(reader.parts)
        yield value


def chunks(parts, checkpoint=lambda: None):
    """Keep each extracted paragraph intact, with no overlap between neighbours."""
    for part in parts:
        checkpoint()
        for line in part.splitlines():
            checkpoint()
            paragraph = line.replace("\x00", "").strip()
            if paragraph:
                yield paragraph


MODES = {"paragraph": "按段落", "fixed": "按字数", "window": "滑动窗口",
         "sentence": "按句子", "heading": "按标题", "whole": "整个文件"}
PARAMETERS = {
    "whole": (),
    "paragraph": (("paragraphs", "每块段落数"),),
    "fixed": (("characters", "每块字符数"),),
    "window": (("window", "窗口字符数"), ("overlap", "重叠字符数 (Overlap)")),
    "sentence": (("sentences", "每块句子数"),),
    "heading": (("depth", "标题层级 (1–6)"), ("maximum", "每块最多字符数")),
}


@dataclass(frozen=True)
class ChunkPolicy:
    mode: str = "paragraph"
    paragraphs: int = 1
    characters: int = 500
    window: int = 500
    overlap: int = 80
    sentences: int = 5
    depth: int = 3
    maximum: int = 1500

    def __post_init__(self):
        if self.mode not in MODES:
            raise ValueError("请选择分块方式。")
        for params in PARAMETERS.values():
            for key, label in params:
                n = getattr(self, key)
                low = 0 if key == "overlap" else 1
                high = 6 if key == "depth" else 1_000_000
                if type(n) is not int or not low <= n <= high:
                    raise ValueError(f"{label}应在 {low} 至 {high} 之间。")
        if self.overlap >= self.window:
            raise ValueError("重叠字符数必须小于窗口字符数。")

    @property
    def signature(self):
        if self.mode == "whole":
            return WHOLE_SIGNATURE
        return ":".join([self.mode, *(str(getattr(self, name)) for name, _ in PARAMETERS[self.mode])])


def groups(parts, size):
    parts = iter(parts)
    while group := list(islice(parts, size)):
        yield "\n".join(group)


def windows(lines, size, overlap, checkpoint):
    # Retain only the partial window between paragraphs.
    pending = ""
    first = True
    emitted = False
    for line in lines:
        value = pending + ("" if first else "\n") + line
        first = False
        start = 0
        while len(value) - start >= size:
            checkpoint()
            piece = value[start:start+size]
            if piece.strip():
                yield piece
            emitted = True
            start += size - overlap
        pending = value[start:]
    if pending.strip() and (not emitted or len(pending) > overlap):
        yield pending


def sentences(lines):
    for line in lines:
        start = 0
        for match in re.finditer(r'(?:[。！？!?]+|\.(?!\d)(?=\s|$))["”’」』）)]*', line):
            yield line[start:match.end()].strip()
            start = match.end()
        if line[start:].strip():
            yield line[start:].strip()


def markdown_lines(value):
    fence = None
    lines = value.splitlines()
    for i, raw in enumerate(lines):
        line = raw.strip()
        mark = re.match(r"^(`{3,}|~{3,})", line)
        if mark:
            if fence is None:
                fence = mark[1]
            elif line.startswith(fence) and not line[len(fence):].strip():
                fence = None
        if not line:
            continue
        match = not fence and re.match(r"^ {0,3}(#{1,6})\s+(.+)", raw)
        if match:
            yield len(match[1]), match[2].strip()
        elif not fence and i+1 < len(lines) and re.fullmatch(r" {0,3}(=+|-+)\s*", lines[i+1]):
            yield (1 if lines[i+1].strip()[0] == "=" else 2), line
        elif not fence and i and lines[i-1].strip() and re.fullmatch(r"=+|-+", line):
            continue
        else:
            yield 0, line


def word_lines(path, checkpoint):
    """Read built-in and localized Word heading styles, including outline levels."""
    from xml.etree import ElementTree as ET

    w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

    def attribute(node, element):
        match = node.find(element)
        return "" if match is None else match.get(w + "val", "")

    def level(node, name):
        outline = attribute(node, w + "pPr/" + w + "outlineLvl")
        if outline in tuple("012345678"):
            return int(outline) + 1
        match = re.search(r"(?:Heading|标题)\s*([1-9])$", name, re.I)
        return int(match[1]) if match else 0

    with ZipFile(path) as archive:
        styles = {}
        if "word/styles.xml" in archive.namelist():
            for style in ET.fromstring(archive.read("word/styles.xml")).iter(w + "style"):
                key = style.get(w + "styleId", "")
                styles[key] = level(style, attribute(style, w + "name") or key)
        with archive.open("word/document.xml") as stream:
            for _, para in ET.iterparse(stream):
                if para.tag != w + "p":
                    continue
                checkpoint()
                style_id = attribute(para, w + "pPr/" + w + "pStyle")
                depth = level(para, style_id) or styles.get(style_id, 0)
                text = "".join(node.text or "" for node in para.iter(w + "t")).strip()
                if text:
                    yield depth, text
                para.clear()


def sections(lines, policy, checkpoint):
    headings = {}
    body = []

    def flush():
        if not headings:
            yield from body
            return
        limit = policy.maximum
        title = " / ".join(headings.values())
        # A title can itself exceed the limit. Preserve it in full before splitting the body.
        if len(title) >= limit:
            yield from windows([title], limit, 0, checkpoint)
            prefix = ""
        else:
            prefix = title + "\n" if len(title)+1 < limit else ""
            if not prefix or not body:
                yield title
        room = limit - len(prefix)
        block = ""
        for line in body:
            if block and len(block) + 1 + len(line) > room:
                yield prefix + block
                block = ""
            if len(line) > room:
                yield from (prefix + part for part in windows([line], room, 0, checkpoint))
            else:
                block = block + "\n" + line if block else line
        if block:
            yield prefix + block

    for level, text in lines:
        checkpoint()
        if 0 < level <= policy.depth:
            yield from flush()
            headings = {k: v for k, v in headings.items() if k < level}
            headings[level] = text
            body = []
        else:
            body.append(text)
    yield from flush()


def document_chunks(path, policy=ChunkPolicy(), checkpoint=lambda: None):
    if path.stat().st_size > 128 * 1024 * 1024:
        raise DocumentError("文件体积超过 128 MiB")
    suffix = path.suffix.lower()
    if is_image(path):
        raise DocumentError("图片使用完整的文字描述作为一个块。")
    if policy.mode == "whole":
        body = "\n".join(extract(path, checkpoint)).replace("\x00", "").strip()
        if body:
            yield body
        return
    if policy.mode == "heading" and (suffix in MARKDOWN or suffix == ".docx"):
        if suffix == ".docx":
            validate_office(path)
            lines = word_lines(path, checkpoint)
        else:
            lines = markdown_lines(read_text(path))
        yield from sections(lines, policy, checkpoint)
        return
    lines = chunks(extract(path, checkpoint), checkpoint)
    if policy.mode == "sentence":
        yield from groups(sentences(lines), policy.sentences)
    elif policy.mode in ("window", "fixed"):
        size, overlap = (policy.window, policy.overlap) if policy.mode == "window" else (policy.characters, 0)
        yield from windows(lines, size, overlap, checkpoint)
    else:
        yield from groups(lines, policy.paragraphs if policy.mode == "paragraph" else 1)
