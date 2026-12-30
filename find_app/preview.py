"""Full local document text and offsets for the right-hand preview pane."""
import re
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, replace
from xml.etree.ElementTree import ParseError

from . import expressions
from .documents import DocumentError, MARKDOWN, SUPPORTED, extract
from .embedding import Cancelled
from .ranking import search_terms
from .index import Index


@dataclass(frozen=True)
class Preview:
    text: str
    matches: tuple = ()
    blocks: tuple = ()
    notice: str = ""
    formatting: object | None = None
    pdf: object | None = None

    @property
    def block(self):
        return self.blocks[0] if self.blocks else ()

    @property
    def highlights(self):
        return (("block", self.blocks), ("match", self.matches))

    def navigation_spans(self):
        """Visit each start once, preferring the keyword range on a tie."""
        stops = dict(self.blocks)
        stops.update(self.matches)
        return tuple(sorted(stops.items()))


def locate_block(text, block):
    """Map a normalized index passage to the source, including grouped paragraphs."""
    if not block:
        return ()
    start = text.find(block)
    if start >= 0:
        return start, start + len(block)
    # Grouped paragraphs omit blank lines and indentation. A heading can also
    # be repeated by the chunker but only occur once in the original file.
    lines = [line.strip() for line in block.splitlines() if line.strip()]
    if not lines:
        return ()
    if len(lines) > 1:
        start = text.find(lines[0])
        if start >= 0:
            end = start + len(lines[0])
            for line in lines[1:]:
                while end < len(text) and text[end].isspace():
                    end += 1
                if not text.startswith(line, end):
                    break
                end += len(line)
            else:
                return start, end
    for line in reversed(lines):
        pos = text.find(line)
        if pos >= 0:
            return pos, pos + len(line)
    return ()


WHITESPACE = re.compile(r"\s+")
PDF_GAPS = re.compile(r"[\s\x00\u200b\ufeff\u00ad]+")


class WhitespaceOffsets:
    """Collapse whitespace while preserving offsets back to extracted text."""
    def __init__(self, text, compact=False):
        self.boundaries = []
        self.original_ends = []
        self.removed = [0]
        replacement = "" if compact else " "

        def collapse(match):
            if len(match[0]) > len(replacement):
                self.boundaries.append(match.start() - self.removed[-1] + len(replacement))
                self.original_ends.append(match.end())
                self.removed.append(self.removed[-1] + len(match[0]) - len(replacement))
            return replacement

        self.text = (PDF_GAPS if compact else WHITESPACE).sub(collapse, text)

    def normalized(self, index):
        run = bisect_right(self.original_ends, index)
        pos = index - self.removed[run]
        if run < len(self.boundaries):
            start = self.boundaries[run] - 1
            end = self.original_ends[run] - self.removed[run]
            if start < pos < end:
                return start + 1
        return pos

    def original(self, index):
        return index + self.removed[bisect_right(self.boundaries, index)]

    def span(self, start, end):
        return self.original(start), self.original(end - 1) + 1


def passage_locations(document, piece):
    start = 0
    while (position := document.text.find(piece, start)) >= 0:
        yield position
        start = position + 1


def merge_overlaps(spans):
    merged = []
    for left, right in sorted(set(spans)):
        if merged and left < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], right))
        else:
            merged.append((left, right))
    return tuple(merged)


def locate(text, item, query, vector=False, expression=False, *, passages=(), expression_rows=None,
           checkpoint=lambda: None, pdf=False):
    if not query:
        return Preview(text)
    if expression and expression_rows is not None:
        def expression_hits():
            document = WhitespaceOffsets(text, compact=pdf)
            for body, matches in expression_rows:
                checkpoint()
                indexed = WhitespaceOffsets(body, compact=pdf)
                if indexed.text:
                    for origin in passage_locations(document, indexed.text):
                        for left, right in matches:
                            # Turn offsets in the indexed text into offsets in the preview.
                            a = indexed.normalized(left)
                            b = indexed.normalized(right)
                            if b > a:
                                yield document.span(origin+a, origin+b) if pdf else (
                                    document.original(origin+a), document.original(origin+b))
        return Preview(text, merge_overlaps(expression_hits()))

    if expression:
        block = locate_block(text, item.block or item.text)
        matches = tuple((block[0]+a, block[0]+b) for a, b in item.highlights
                        if block and 0 <= a < b <= block[1]-block[0])
        return Preview(text, matches)

    # Map every hit back to page coordinates, including mixed contiguous and
    # spaced occurrences of the same word in the same PDF.
    compact = None
    phrase = PDF_GAPS.sub("", query) if pdf else ""
    if phrase:
        compact = WhitespaceOffsets(text, compact=True)
        literal = re.compile(re.escape(phrase), re.IGNORECASE)
        matches = [compact.span(*hit.span()) for hit in literal.finditer(compact.text)]
    else:
        literal = re.compile(re.escape(query), re.IGNORECASE)
        matches = [hit.span() for hit in literal.finditer(text)]
    if item.keyword and not matches:
        tokens = sorted(set(search_terms(query, query=True)), key=lambda t: (-len(t), t))[:64]
        if tokens:
            words = re.compile("|".join(re.escape(term) for term in tokens), re.IGNORECASE)
            matches = [hit.span() for hit in words.finditer(text)]

    blocks = ()
    if vector and passages:
        doc = compact or WhitespaceOffsets(text, compact=pdf)
        spans = []
        for passage in passages:
            checkpoint()
            piece = PDF_GAPS.sub("", passage) if pdf else WHITESPACE.sub(" ", passage).strip()
            if piece:
                for pos in passage_locations(doc, piece):
                    spans.append(doc.span(pos, pos + len(piece)) if pdf else
                                 (doc.original(pos), doc.original(pos + len(piece))))
        blocks = merge_overlaps(spans)
    elif vector and item.vector_context is None:
        block = locate_block(text, item.block or item.text)
        if block:
            blocks = (block,)
    return Preview(text, tuple(matches), blocks=blocks)


def locate_preview(index, path, text, item, query, vector, expression, raw, stop, *, pdf=False):
    def checkpoint():
        if stop.is_set():
            raise Cancelled()

    checkpoint()
    passages = index.preview_vectors(path, item, stop) if vector and index else ()
    if passages and item.rerank_score is not None and item.block:
        passages = tuple(item.text if passage == item.block else passage for passage in passages)
    rows = expressions.preview_matches(index, path, query, raw, stop) if expression and index else None
    try:
        return locate(text, item, query, vector, expression, passages=passages,
                      expression_rows=rows, checkpoint=checkpoint, pdf=pdf)
    except (OSError, RuntimeError, ValueError) as error:
        if not expression:
            raise
        result = locate(text, item, query, expression=True)
        return replace(result, notice=f"无法定位全部表达式匹配 · {error}")


def read_preview(index, path, item, query, vector, expression, stop, *, allow_external=False, raw=False,
                 docx_cache=None, pdf_cache=None):
    def checkpoint():
        if stop.is_set():
            raise Cancelled()

    checkpoint()
    formatted = None
    pdf = None
    try:
        if path.suffix.lower() not in SUPPORTED:
            raise DocumentError("此文件格式暂不支持预览")
        if not path.is_file() or Index.is_link(path):
            raise DocumentError("原文件不可用")
        if not allow_external and (not index or not path.resolve().is_relative_to(index.directory)):
            raise DocumentError("文件不在当前目录")
        if path.stat().st_size > 128 * 1024 * 1024:
            raise DocumentError("文件已超过索引支持的大小")
        if path.suffix.lower() == ".pdf" and pdf_cache is not None:
            try:
                pdf = pdf_cache.read(path, bool(query), stop)
            except Cancelled:
                raise
            except Exception:
                # Fall back to the existing text reader for unsupported PDFs.
                checkpoint()
        elif path.suffix.lower() == ".docx":
            from .docx_preview import read_formatted

            try:
                reader = docx_cache.read if docx_cache else read_formatted
                formatted = reader(path, checkpoint)
            except Cancelled:
                raise
            except (AttributeError, KeyError, OSError, ValueError, ParseError):
                # Read the document without formatting if unsupported styles prevent parsing.
                pass
        if pdf is not None:
            text = pdf.text
        elif formatted is not None:
            parts = []
            cursor = 0
            hidden = 0
            insertion_offsets = []
            inserted_lengths = [0]
            for start, end in formatted.insertions:
                parts.append(formatted.text[cursor:start])
                insertion_offsets.append(start - hidden)
                hidden += end - start
                inserted_lengths.append(hidden)
                cursor = end
            parts.append(formatted.text[cursor:])
            text = "".join(parts)
        else:
            parts = []
            for part in extract(path, checkpoint):
                checkpoint()
                parts.append(part)
            text = "\n".join(parts).replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
        notice = ""
    except Cancelled:
        raise
    except Exception as error:
        # Older indexes and disconnected drives may only have the saved passages.
        checkpoint()
        text = index.preview(path) if index else ""
        notice = ("原文件不可用，显示已索引的正文" if text else
                  str(error) if isinstance(error, DocumentError) else "无法预览此文件")
    checkpoint()
    result = locate_preview(index, path, text, item, query, vector, expression, raw, stop, pdf=pdf is not None)
    checkpoint()
    if path.suffix.lower() in MARKDOWN and not notice:
        try:
            from .markdown_preview import Markdown
            result = Markdown(text, path.parent, checkpoint).render(result)
        except Cancelled:
            raise
        except Exception:
            from .i18n import tr
            notice = tr("Markdown 排版失败，已显示源码", "Markdown rendering failed. Showing source.")
    if formatted is not None:
        def display_span(span):
            if not span:
                return ()
            start, end = span
            return (start + inserted_lengths[bisect_right(insertion_offsets, start)],
                    end + inserted_lengths[bisect_left(insertion_offsets, end)])

        result = replace(result, text=formatted.text, formatting=formatted,
                         matches=tuple(map(display_span, result.matches)),
                         blocks=tuple(map(display_span, result.blocks)))
    return replace(result, pdf=pdf, notice="\n".join(value for value in (notice, result.notice) if value))
