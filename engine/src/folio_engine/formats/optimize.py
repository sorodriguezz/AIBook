"""A lighter copy of a book: pictures at reading resolution, text and structure untouched.

The original is never modified, and the result can be compared with it page by page.
"""

import io
from collections.abc import Callable
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from ..errors import UserError
from .convert import Cancelled

DPI = 150         # enough for an e-reader page seen at full size
MAX_SIDE = 1600   # pixels, for EPUB pictures
QUALITY = 75


def run(src: Path, out: Path, on_progress: Callable[[float, str], None] = lambda *_: None,
        should_stop: Callable[[], bool] = lambda: False) -> Path:
    try:
        (_pdf if src.suffix.lower() == ".pdf" else _epub)(src, out, on_progress, should_stop)
        if out.stat().st_size > src.stat().st_size * 0.95:
            raise UserError("optimize_no_gain", "the pictures are already light", 422)
    except BaseException:
        out.unlink(missing_ok=True)
        raise
    on_progress(1.0, "")
    return out


def _pdf(src: Path, out: Path, on_progress, should_stop) -> None:
    import pymupdf

    with pymupdf.open(src) as doc:
        pages, words = doc.page_count, _words(doc)
        on_progress(0.05, "")
        if should_stop():
            raise Cancelled()
        doc.rewrite_images(dpi_threshold=DPI + 30, dpi_target=DPI, quality=QUALITY, bitonal=False)
        on_progress(0.8, "")
        if should_stop():
            raise Cancelled()
        doc.save(out, garbage=4, deflate=True, use_objstms=1)
    with pymupdf.open(out) as copy:
        if copy.page_count != pages or _words(copy) != words:
            raise UserError("layout_invalid", "the optimised copy lost content", 422)


def _words(doc) -> list[int]:
    return [len(page.get_text("words")) for page in doc]


def _epub(src: Path, out: Path, on_progress, should_stop) -> None:
    with ZipFile(src) as old, ZipFile(out, "w", ZIP_DEFLATED) as new:
        entries = old.infolist()
        for n, entry in enumerate(entries):
            if should_stop():
                raise Cancelled()
            data = old.read(entry.filename)
            if entry.filename.lower().endswith((".jpg", ".jpeg", ".png")):
                data = _lighter(data)
            new.writestr(entry, data, ZIP_STORED if entry.filename == "mimetype" else ZIP_DEFLATED)
            on_progress((n + 1) / len(entries) * 0.95, "")


def _lighter(data: bytes) -> bytes:
    """The same picture in the same format, or the original bytes when nothing is gained."""
    from PIL import Image

    try:
        with Image.open(io.BytesIO(data)) as im:
            kind = im.format
            if kind not in ("JPEG", "PNG") or getattr(im, "n_frames", 1) > 1:
                return data
            options = {"quality": QUALITY} if kind == "JPEG" else {}
            if kind == "JPEG" and im.info.get("icc_profile"):
                options["icc_profile"] = im.info["icc_profile"]
            if kind == "JPEG" and im.getexif().get(274, 1) != 1:  # orientation
                options["exif"] = im.info["exif"]
            im.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS if im.mode not in ("P", "1") else Image.Resampling.NEAREST)
            buf = io.BytesIO()
            im.save(buf, kind, optimize=True, **options)
    except (OSError, ValueError, Image.DecompressionBombError):
        return data
    return buf.getvalue() if buf.tell() < len(data) else data


def view(path: Path, n: int) -> tuple[bytes, str]:
    """What to look at to compare two copies: a PDF page, or a picture of an EPUB."""
    if path.suffix.lower() == ".pdf":
        import pymupdf

        with pymupdf.open(path) as doc:
            if not 0 <= n < doc.page_count:
                raise UserError("page_not_found", "page out of range", 404)
            return doc[n].get_pixmap(dpi=DPI).tobytes("png"), "image/png"
    with ZipFile(path) as z:
        pictures = [i for i in z.infolist() if i.filename.lower().endswith((".jpg", ".jpeg", ".png"))]
        if not 0 <= n < len(pictures):
            raise UserError("page_not_found", "picture out of range", 404)
        entry = pictures[n]
        return z.read(entry), "image/png" if entry.filename.lower().endswith("png") else "image/jpeg"
