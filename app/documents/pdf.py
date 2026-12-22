"""PDF reading with pypdf (pure Python, BSD): the text layer per page and, for pages without
usable text (scans), the largest embedded images. CPU-bound: call through
``asyncio.to_thread``. Nothing here is logged or stored.

Image decoding is bounded before any stream is decoded (a small PDF can name one huge
Flate image many times): the page's own image XObjects are listed from its resources,
deduplicated by object reference, sized from their /Width and /Height, and only the largest
few under the pixel caps are decoded. ``asyncio.timeout`` cannot stop work in a thread, so
``read_pdf`` also checks a monotonic ``deadline`` between pages and between decodes."""

import io
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from pypdf import PageObject, PdfReader
from pypdf.errors import PyPdfError
from pypdf.generic import DictionaryObject, IndirectObject, StreamObject

from app.documents.errors import DocumentError

# A page with fewer characters of text than this is treated as scanned.
SCANNED_PAGE_MIN_CHARS = 40
# Embedded images taken from one scanned page (largest first).
MAX_IMAGES_PER_PAGE = 2
# Tiny images are logos and decorations, not scanned content.
MIN_IMAGE_BYTES = 2_000
# Image XObjects considered per page (largest declared size first); the rest are ignored.
MAX_IMAGE_CANDIDATES_PER_PAGE = 10
# Larger images are skipped undecoded (an A4 scan at 350 dpi is ~11.8 MP).
MAX_IMAGE_PIXELS = 12_000_000
# Pixels decoded for the whole document; once spent, no further image is decoded.
MAX_DOCUMENT_PIXELS = 40_000_000

PDF_TIMEOUT = ("extraction_timeout", "Reading that document took too long. Try a shorter one.")


@dataclass(frozen=True)
class PdfPage:
    number: int
    text: str
    images: tuple[bytes, ...] = ()

    @property
    def scanned(self) -> bool:
        return len(self.text.strip()) < SCANNED_PAGE_MIN_CHARS


@dataclass(frozen=True)
class PdfContent:
    page_count: int
    pages: tuple[PdfPage, ...] = field(default_factory=tuple)


def read_pdf(
    data: bytes,
    *,
    max_pages: int,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> PdfContent:
    """Text and scanned-page images of a PDF. Raises ``DocumentError`` for encrypted,
    malformed or too-long documents, and ``extraction_timeout`` once ``clock()`` passes
    ``deadline`` (checked between pages and between image decodes)."""
    # pypdf warns about recoverable syntax problems on its own logger; they are noise here.
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    budget = _Budget(deadline, clock)
    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted:
            # Many PDFs only carry an owner password (print/copy restrictions) and open
            # with an empty user password; anything else is refused.
            try:
                opened = bool(reader.decrypt(""))
            except Exception:
                opened = False
            if not opened:
                raise DocumentError(
                    "encrypted_pdf", "That PDF is password-protected. Send an unlocked copy."
                )
        page_count = len(reader.pages)
        if page_count == 0:
            raise DocumentError("empty_document", "That PDF has no pages.")
        if page_count > max_pages:
            raise DocumentError(
                "too_many_pages",
                f"That PDF has {page_count} pages; I can read at most {max_pages}.",
            )
        pages: list[PdfPage] = []
        for index in range(page_count):
            budget.check()
            pages.append(_read_page(reader, index, budget))
    except DocumentError:
        raise
    except (PyPdfError, ValueError, KeyError, TypeError, AttributeError, OSError, RecursionError):
        raise DocumentError("unreadable_pdf", "I couldn't read that PDF.") from None
    return PdfContent(page_count=page_count, pages=tuple(pages))


class _Budget:
    """The deadline and the document's remaining decode pixels."""

    def __init__(self, deadline: float | None, clock: Callable[[], float]) -> None:
        self.deadline = deadline
        self.clock = clock
        self.pixels_left = MAX_DOCUMENT_PIXELS

    def check(self) -> None:
        if self.deadline is not None and self.clock() >= self.deadline:
            raise DocumentError(*PDF_TIMEOUT)


def _read_page(reader: PdfReader, index: int, budget: _Budget) -> PdfPage:
    page = reader.pages[index]
    try:
        text = page.extract_text() or ""
    except Exception:
        text = ""
    images: tuple[bytes, ...] = ()
    if len(text.strip()) < SCANNED_PAGE_MIN_CHARS:
        budget.check()
        images = _page_images(page, budget)
    return PdfPage(number=index + 1, text=text, images=images)


def _image_candidates(page: PageObject) -> list[tuple[int, str]]:
    """(declared pixels, resource name) of the page's distinct image XObjects within the
    pixel cap, largest first, at most ``MAX_IMAGE_CANDIDATES_PER_PAGE``. Nothing is
    decoded: sizes come from the stream dictionaries."""
    resources = page.get("/Resources")
    resources = resources.get_object() if resources is not None else None
    if not isinstance(resources, DictionaryObject):
        return []
    xobjects = resources.get("/XObject")
    xobjects = xobjects.get_object() if xobjects is not None else None
    if not isinstance(xobjects, DictionaryObject):
        return []
    seen: set[tuple[int, int] | int] = set()
    found: list[tuple[int, str]] = []
    for name, ref in xobjects.items():
        ident: tuple[int, int] | int = (
            (ref.idnum, ref.generation) if isinstance(ref, IndirectObject) else id(ref)
        )
        if ident in seen:
            continue  # several names for one stream: decode it at most once
        seen.add(ident)
        obj = ref.get_object()
        if not isinstance(obj, StreamObject) or obj.get("/Subtype") != "/Image":
            continue
        try:
            width = int(obj.get("/Width", 0))
            height = int(obj.get("/Height", 0))
        except (TypeError, ValueError):
            continue
        pixels = width * height
        if width <= 0 or height <= 0 or pixels > MAX_IMAGE_PIXELS:
            continue
        found.append((pixels, str(name)))
    found.sort(key=lambda entry: entry[0], reverse=True)
    return found[:MAX_IMAGE_CANDIDATES_PER_PAGE]


def _page_images(page: PageObject, budget: _Budget) -> tuple[bytes, ...]:
    found: list[bytes] = []
    try:
        candidates = _image_candidates(page)
    except Exception:
        return ()
    for pixels, name in candidates:
        if len(found) >= MAX_IMAGES_PER_PAGE or pixels > budget.pixels_left:
            break
        budget.check()
        budget.pixels_left -= pixels
        try:
            # Decodes only this image (pypdf's image list is lazy per name).
            raw: object = page.images[name].data
        except Exception:
            # A broken image stream must not sink the whole document.
            raw = None
        if isinstance(raw, bytes) and len(raw) >= MIN_IMAGE_BYTES:
            found.append(raw)
    return tuple(sorted(found, key=len, reverse=True))
