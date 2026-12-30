"""PDF text layers for both indexing and page previews."""
from contextlib import closing, ExitStack
import re
from threading import Lock

from .documents import DocumentError, HAN

# PDFium is process-global, including across index and preview workers.
PDF_LOCK = Lock()
# A single line break inside a Chinese word often comes from page layout.
# Keep blank lines, sentence boundaries, Latin word spaces and page boundaries.
_HAN_GAP = re.compile(rf"(?<=[{HAN}])(?=\s)[^\S\n]*(?:\n[^\S\n]*)?(?=[{HAN}])")
_INVISIBLE = str.maketrans("", "", "\x00\u200b\ufeff\u00ad")


def searchable_text(text):
    text = text.translate(_INVISIBLE).replace("\r\n", "\n").replace("\r", "\n")
    return _HAN_GAP.sub("", text)


def page_text(doc, index):
    """Caller holds PDF_LOCK. Keep the raw offsets for preview highlighting."""
    with closing(doc[index]) as page, closing(page.get_textpage()) as layer:
        return layer.get_text_range()


def close_document(doc):
    with PDF_LOCK:
        doc.close()


def extract_pdf(path, checkpoint):
    """Read one page at a time. Never hold the PDFium lock while yielding."""
    with ExitStack() as stack:
        reader = None

        def alternate():
            nonlocal reader
            if reader is None:
                from pypdf import PdfReader
                pdf = PdfReader(stack.enter_context(path.open("rb")))
                if pdf.is_encrypted and not pdf.decrypt(""):
                    raise DocumentError("PDF 需要密码")
                reader = pdf
            return reader

        checkpoint()
        try:
            with PDF_LOCK:
                import pypdfium2 as pdfium
                doc = pdfium.PdfDocument(path)
                stack.callback(close_document, doc)
                count = len(doc)
        except (ImportError, OSError, ValueError, RuntimeError):
            doc = None
            count = len(alternate().pages)

        for index in range(count):
            checkpoint()
            text = ""
            if doc is not None:
                try:
                    with PDF_LOCK:
                        text = page_text(doc, index)
                except (ValueError, RuntimeError, UnicodeError):
                    pass
            if not text.strip() or "\ufffd" in text:
                try:
                    backup = alternate().pages[index].extract_text() or ""
                except Exception:
                    if doc is None:
                        raise
                    # An unsupported fallback font must not discard the other pages.
                else:
                    if not text.strip() or backup.strip() and backup.count("\ufffd") < text.count("\ufffd"):
                        text = backup
            yield searchable_text(text)
