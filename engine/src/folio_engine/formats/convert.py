"""EPUB ⇄ PDF conversion.

EPUB → PDF uses MuPDF's own HTML/CSS layout engine, so the book's styles,
images and tables are typeset as an e-reader would, onto the chosen page size.

PDF → EPUB has two modes:
- "reflow": rebuilds real text (headings, paragraphs, emphasis, tables,
  images) so it adapts to any screen. Running headers, footers and page
  numbers are dropped and paragraphs split by page breaks are rejoined.
- "fixed": a pre-paginated EPUB 3 with one image per page, visually identical
  to the PDF (best for comics, art books or complex layouts).
"""

import html
import re
import statistics
import time
import uuid
import zipfile
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from ..errors import UserError
from ..langs import LANGUAGES
from ..translate import langdetect
from ..translate.booktype import MONO_FONT_RE
from . import ocr, page_analysis, pdf_text

Progress = Callable[[float, str], None]  # (fraction 0..1, detail)
ShouldStop = Callable[[], bool]

PAGE_SIZES = {  # points
    "a5": (420, 595),
    "6x9": (432, 648),
    "a4": (595, 842),
    "letter": (612, 792),
}


class Cancelled(Exception):
    pass


# ---- EPUB → PDF -----------------------------------------------------------------

def epub_to_pdf(src: Path, out: Path, page: str = "a5", font_size: float = 11.0, margin_mm: float = 16.0,
                on_progress: Progress = lambda f, d: None, should_stop: ShouldStop = lambda: False) -> Path:
    import pymupdf

    width, height = PAGE_SIZES.get(page, PAGE_SIZES["a5"])
    m = margin_mm * 72 / 25.4
    # Page margins via user CSS; the book's own styles still apply to everything else.
    pymupdf.mupdf.fz_set_user_css(f"@page {{ margin: {m:.1f}pt {m * 0.9:.1f}pt }}")
    try:
        book = pymupdf.open(src)
        book.layout(width=width, height=height, fontsize=font_size)
        total = book.page_count
        pdf = pymupdf.open()
        step = 20
        for start in range(0, total, step):
            if should_stop():
                raise Cancelled()
            end = min(total, start + step) - 1
            part = pymupdf.open("pdf", book.convert_to_pdf(from_page=start, to_page=end))
            pdf.insert_pdf(part)
            on_progress((end + 1) / total, f"{end + 1}/{total}")
        toc = book.get_toc()
        if toc:
            pdf.set_toc(toc)
        meta = book.metadata or {}
        pdf.set_metadata({"title": meta.get("title") or src.stem, "author": meta.get("author") or "",
                          "creator": "AIBook", "producer": "AIBook"})
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(".part.pdf")
        pdf.save(tmp, garbage=3, deflate=True)
        tmp.replace(out)
        return out
    finally:
        pymupdf.mupdf.fz_set_user_css("")


# ---- PDF → EPUB (fixed layout) -----------------------------------------------------

def pdf_to_epub_fixed(src: Path, out: Path, dpi: int = 150,
                      on_progress: Progress = lambda f, d: None, should_stop: ShouldStop = lambda: False) -> Path:
    import pymupdf

    doc = pymupdf.open(src)
    meta = doc.metadata or {}
    title = meta.get("title") or src.stem
    w0, h0 = doc[0].rect.width, doc[0].rect.height
    vw, vh = round(w0 * dpi / 72), round(h0 * dpi / 72)
    pages: list[tuple[str, str]] = []
    images: list[tuple[str, bytes]] = []
    for i, page in enumerate(doc):
        if should_stop():
            raise Cancelled()
        pix = page.get_pixmap(dpi=dpi)
        name = f"p{i + 1:04d}"
        images.append((f"images/{name}.jpg", pix.tobytes("jpeg", jpg_quality=88)))
        body = (f'<div style="width:{vw}px;height:{vh}px;margin:0;padding:0">'
                f'<img src="../images/{name}.jpg" alt="" style="width:{vw}px;height:{vh}px"/></div>')
        pages.append((f"text/{name}.xhtml", _xhtml(f"{i + 1}", body, viewport=(vw, vh))))
        on_progress((i + 1) / doc.page_count, f"{i + 1}/{doc.page_count}")
    toc = [(lvl, t, max(1, p)) for lvl, t, p in doc.get_toc()] or [(1, title, 1)]
    nav = [(t, f"text/p{p:04d}.xhtml") for lvl, t, p in toc if lvl == 1]
    _write_epub(out, title, meta.get("author") or "", pages, images, nav, cover=images[0][0] if images else None,
                fixed=(vw, vh))
    return out


# ---- PDF → EPUB (reflow) -----------------------------------------------------------

@dataclass
class Para:
    kind: str  # "h1" | "h2" | "h3" | "p" | "img" | "table"
    html: str
    text: str = ""
    size: float = 0.0
    page: int = 0
    ends_sentence: bool = True
    edge: str = ""  # OCR text at the top or bottom of the page: maybe a running header


@dataclass
class Chapter:
    title: str
    items: list[str] = field(default_factory=list)
    pages: list[int] = field(default_factory=list)  # where each item came from


_END_RE = re.compile(r"[.!?…:;»”\"’)\]]\s*$")
_PAGE_NUM_RE = re.compile(r"^\s*(?:page\s+|página\s+)?[\divxlcdm]{1,6}\s*$", re.I)
_LIST_START = re.compile(r"^(?:[•●▪◦]|[-–—]|\d{1,3}[.)])\s+")
_CODE_ROW = re.compile(r"^(\d{1,4})(?:\s+(.*))?$")
_SECTION_PAGES = 32


def pdf_to_epub_reflow(src: Path, out: Path, lang: str | None = None,
                       on_progress: Progress = lambda f, d: None, should_stop: ShouldStop = lambda: False) -> Path:
    import pymupdf

    paras: list[Para] = []
    images: list[tuple[str, bytes]] = []
    font_maps: dict[int, dict[int, str]] = {}
    ocr_pages = 0
    with pymupdf.open(src) as doc:
        meta = doc.metadata or {}
        title = meta.get("title") or src.stem
        lang = lang or _document_language(doc)
        bookmarks = {page - 1: name for level, name, page in doc.get_toc() if level == 1 and page > 0}
        furniture = _running_furniture(doc)
        body_size = _body_font_size(doc)
        heading_sizes = _heading_sizes(doc, body_size)
        for i, page in enumerate(doc):
            if should_stop():
                raise Cancelled()
            analysis = page_analysis.analyze(page, lang or "en") if ocr.is_scanned(page) else None
            if analysis is None:
                items = _page_paras(page, i, body_size, heading_sizes, furniture, images, font_maps)
            else:
                ocr_pages += 1
                native = (_page_items(page, i, body_size, heading_sizes, furniture, images, font_maps,
                                      analysis.readable) if analysis.kind == "mixed" else [])
                items = _ocr_paras(page, i, analysis, lang or "en", images, native)
            paras.extend(items)
            on_progress(0.9 * (i + 1) / doc.page_count, f"{i + 1}/{doc.page_count}")
        cover = None
        if doc.page_count:
            pix = doc[0].get_pixmap(dpi=110)
            images.insert(0, ("images/cover.jpg", pix.tobytes("jpeg", jpg_quality=88)))
            cover = "images/cover.jpg"

    if should_stop():
        raise Cancelled()
    repeated = Counter(p.edge for p in paras if p.edge)
    paras = [p for p in paras if not p.edge or repeated[p.edge] < max(3, ocr_pages * 0.2)]
    if not paras:
        raise UserError("pdf_no_text", "no content to convert in this PDF")
    _assemble(out, paras, images, title, meta.get("author") or "", lang, bookmarks, cover)
    on_progress(1.0, "")
    return out


def _assemble(out: Path, paras: list[Para], images, title: str, author: str, lang: str | None,
              bookmarks: dict[int, str], cover: str | None, places: dict[int, tuple[int, int]] | None = None) -> None:
    """`places` receives, for each page, the chapter and the element where it starts."""
    paras = _join_across_pages(paras, bookmarks)
    chapters = _split_chapters(paras, title, bookmarks)
    pages: list[tuple[str, str]] = []
    nav: list[tuple[str, str]] = []
    for n, ch in enumerate(chapters, 1):
        path = f"text/ch{n:03d}.xhtml"
        pages.append((path, _xhtml(ch.title, "\n".join(ch.items), lang=lang)))
        nav.append((ch.title, path))
        for i, page in enumerate(ch.pages if places is not None else ()):
            places.setdefault(page, (n - 1, i))
    _write_epub(out, title, author, pages, images, nav, cover=cover, lang=lang, css=REFLOW_CSS)


@dataclass
class Placed:
    """A stored translation and where its original sits, in displayed page points."""
    rect: tuple
    text: str
    label: str = ""
    size: float | None = None
    source: str = ""


def translated_epub(src: Path, out: Path, title: str, tgt: str, pages: dict[int, list[Placed]],
                    analysis: Callable[[int], "page_analysis.PageAnalysis | None"],
                    translated: Callable[[ocr.Block], str | None], bookmarks: dict[int, str] | None = None,
                    places: dict[int, tuple[int, int]] | None = None,
                    on_progress: Progress = lambda f, d: None, should_stop: ShouldStop = lambda: False) -> Path:
    """A reflowable book from the stored translation of a PDF, without reading the repainted PDF again.

    `pages` holds the digital paragraphs, `analysis` the recognised regions of
    pages that needed OCR and `translated` their text. Whatever has no
    translation keeps the original, and what is not text stays as a picture.
    """
    import pymupdf

    paras: list[Para] = []
    images: list[tuple[str, bytes]] = []
    font_maps: dict[int, dict[int, str]] = {}
    with pymupdf.open(src) as doc:
        meta = doc.metadata or {}
        marks = {page - 1: name for level, name, page in doc.get_toc() if level == 1 and page > 0}
        furniture, body = _running_furniture(doc), _body_font_size(doc)
        sizes = _heading_sizes(doc, body)
        for i, page in enumerate(doc):
            if should_stop():
                raise Cancelled()
            regions = analysis(i)
            items = []
            if regions is None or regions.kind == "mixed":
                original = _page_items(page, i, body, sizes, furniture, images, font_maps,
                                       regions.readable if regions else ())
                items = _replace_text(page, i, original, pages.get(i, []), sizes, furniture)
            if regions is not None:
                for b in regions.readable:
                    b.corrected = translated(b) or b.text(False)
                items = _ocr_paras(page, i, regions, tgt, images, items)
            else:
                items = _in_order(page, items)
            if i in marks:  # the translated heading of the page names its chapter
                heading = next((p.text for p in items if p.kind.startswith("h")), None)
                marks[i] = heading or marks[i]
            paras.extend(items)
            on_progress(0.95 * (i + 1) / doc.page_count, f"{i + 1}/{doc.page_count}")
        pix = doc[0].get_pixmap(dpi=110)
        images.insert(0, ("images/cover.jpg", pix.tobytes("jpeg", jpg_quality=88)))
    if not paras:
        raise UserError("pdf_no_text", "no content to convert in this PDF")
    _assemble(out, paras, images, title, meta.get("author") or "", tgt, {**marks, **(bookmarks or {})}, "images/cover.jpg", places)
    on_progress(1.0, "")
    return out


# BabelDOC's inline markup in stored paragraphs. Its styles are positions in the
# original's formatting, not something an e-reader understands.
_MARKUP = re.compile(r"</?[A-Za-z][^<>]{0,40}>|\{v?\d+\}")


def _replace_text(page, index: int, original: list[tuple], placed: list[Placed], sizes, furniture) -> list[tuple]:
    """Put translations where their originals were; originals nobody translated stay."""
    import pymupdf

    to_page = page.derotation_matrix
    placed = [(pymupdf.Rect(p.rect) * to_page, p) for p in placed]
    links = _links(page)
    used: set[int] = set()
    out = []

    def inside(rect) -> list[int]:
        rect = pymupdf.Rect(rect)
        return [n for n, (r, _) in enumerate(placed) if (r.tl + r.br) / 2 in rect]

    for rect, para in original:
        if para.kind == "table":
            hits = inside(rect)
            used.update(hits)
            items = [(rect, _translated_table(page, index, rect, [placed[n] for n in hits]) or para)]
            out += items
            continue
        if para.kind == "img" or para.kind == "pre":
            out.append((rect, para))
            used.update(inside(rect) if para.kind == "pre" else ())
            continue
        box = pymupdf.Rect(rect)
        area = max(1.0, box.get_area())
        covered = sum(max(0.0, (box & r).get_area()) for r, _ in placed if not (box & r).is_empty)
        if covered < 0.4 * area:
            out.append((rect, para))  # left out by the translator: numbers, codes, or still pending
    for n, (rect, p) in enumerate(placed):
        text = " ".join(pdf_text.xml_text(_MARKUP.sub("", p.text)).split())
        if n in used or not text or _furniture_key(_MARKUP.sub("", p.source)) in furniture:
            continue
        level = next((k for k, size in enumerate(sizes, 1) if p.size and abs(round(p.size) - size) <= 0.5), None)
        if p.label == "title" and not level:
            level = min(3, len(sizes) + 1)
        kind = f"h{level}" if level and len(text) <= 160 else "p"
        body = html.escape(text)
        for r, uri in links:  # the exact words are unknown after translating; the paragraph keeps the address
            if (r.tl + r.br) / 2 in rect:
                body += f' <a href="{html.escape(uri)}">[↗]</a>'
        out.append((tuple(rect), Para(kind, body, text=text, page=index, ends_sentence=bool(_END_RE.search(text)))))
    return out


def _translated_table(page, index: int, rect, placed: list[tuple]) -> Para | None:
    import pymupdf

    table = next((t for t in page.find_tables(strategy="lines_strict").tables
                  if (pymupdf.Rect(t.bbox) & pymupdf.Rect(rect)).get_area() > 0.9 * pymupdf.Rect(rect).get_area()), None)
    if table is None:
        return None
    rows = []
    for r, row in enumerate(table.rows):
        cells = []
        for cell in row.cells:
            box = pymupdf.Rect(cell) if cell else None
            inside = [_MARKUP.sub("", p.text) for rc, p in placed if box and (rc.tl + rc.br) / 2 in box]
            text = " ".join(inside) if inside else (page.get_text(clip=box) if box else "")
            tag = "th" if r == 0 else "td"
            cells.append(f"<{tag}>{html.escape(pdf_text.xml_text(' '.join(text.split())))}</{tag}>")
        rows.append(f"<tr>{''.join(cells)}</tr>")
    return Para("table", f"<table>{''.join(rows)}</table>", page=index)


REFLOW_CSS = """
body { font-family: serif; line-height: 1.5; margin: 0 5%; }
h1, h2, h3 { font-family: serif; line-height: 1.25; page-break-after: avoid; }
h1 { font-size: 1.6em; margin: 2em 0 1em; text-align: center; }
h2 { font-size: 1.3em; margin: 1.6em 0 0.8em; }
h3 { font-size: 1.1em; margin: 1.3em 0 0.6em; }
p { margin: 0 0 0.75em; }
pre { font-family: monospace; font-size: 0.9em; white-space: pre-wrap; margin: 0.75em 0; }
figure { margin: 1em 0; text-align: center; }
figure img { max-width: 100%; height: auto; }
table { border-collapse: collapse; margin: 1em auto; font-size: 0.9em; }
td, th { border: 1px solid #999; padding: 0.25em 0.5em; vertical-align: top; }
"""


def _document_language(doc) -> str | None:
    import pymupdf

    kind, value = doc.xref_get_key(doc.pdf_catalog(), "Lang")
    if kind == "string" and (lang := value.lower().split("-")[0]) in LANGUAGES:
        return lang
    flags = pymupdf.TEXTFLAGS_TEXT & ~pymupdf.TEXT_USE_CID_FOR_UNKNOWN_UNICODE
    sample = "\n".join(page.get_text(flags=flags)[:1200] for page in doc.pages(0, min(doc.page_count, 20)))
    return langdetect.detect(sample.replace("\ufffd", " "))


def _body_font_size(doc) -> float:
    import pymupdf

    sizes: Counter = Counter()
    for page in doc.pages(0, min(doc.page_count, 40)):
        for b in page.get_text("dict", flags=pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES)["blocks"]:
            for line in b.get("lines", []):
                for s in line["spans"]:
                    sizes[round(s["size"], 1)] += len(s["text"])
    return sizes.most_common(1)[0][0] if sizes else 11.0


def _heading_sizes(doc, body: float) -> list[float]:
    """Distinct font sizes used for short lines noticeably larger than body text."""
    import pymupdf

    found: Counter = Counter()
    for page in doc:
        for b in page.get_text("dict", flags=pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES)["blocks"]:
            for line in b.get("lines", []):
                text = "".join(s["text"] for s in line["spans"]).strip()
                if not text or len(text) > 120:
                    continue
                size = max(s["size"] for s in line["spans"])
                if size >= body * 1.18:
                    found[round(size)] += 1
    return sorted(found, reverse=True)[:3]


def _running_furniture(doc) -> set[str]:
    """Text that repeats at the top or bottom of many pages (headers, footers)."""
    counts: Counter = Counter()
    n = doc.page_count
    for page in doc:
        h = page.rect.height
        for b in page.get_text("blocks"):
            if b[6] != 0:
                continue
            if b[1] < h * 0.08 or b[3] > h * 0.92:
                key = _furniture_key(b[4])
                counts[key] += 1
    return {k for k, c in counts.items() if c >= max(3, n * 0.2)}


def _furniture_key(text: str) -> str:
    return re.sub(r"\d+", "#", " ".join(pdf_text.xml_text(text).lower().split()))


def _links(page) -> list[tuple]:
    """Web and mail links of a page, as (rectangle, address)."""
    import pymupdf

    return [(pymupdf.Rect(ln["from"]), ln["uri"]) for ln in page.get_links()
            if ln.get("uri", "").lower().startswith(("http://", "https://", "mailto:"))]


def _mark_links(blocks: list[dict], links: list[tuple]) -> None:
    import pymupdf

    for span in (s for b in blocks for ln in b.get("lines", []) for s in ln["spans"]) if links else ():
        box = pymupdf.Rect(span["bbox"])
        span["uri"] = next((uri for r, uri in links if not box.is_empty
                            and (r & box).get_area() > 0.6 * box.get_area()), None)


def _span_html(span: dict) -> str:
    text = html.escape(span["text"])
    if not text.strip():
        return text
    flags, font = span["flags"], span.get("font", "").lower()
    bold = bool(flags & 16) or "bold" in font or "black" in font
    italic = bool(flags & 2) or "italic" in font or "oblique" in font
    if bold:
        text = f"<strong>{text}</strong>"
    if italic:
        text = f"<em>{text}</em>"
    if flags & 1:  # a note's number is not part of the word before it
        text = f"<sup>{text}</sup>"
    if span.get("uri"):
        text = f'<a href="{html.escape(span["uri"])}">{text}</a>'
    return text


def _raster_figure(page, index, images, bbox=None, clip=None, alt="") -> Para:
    """`bbox` in page coordinates or `clip` as displayed; the whole page without either."""
    import pymupdf

    if bbox:
        clip = pymupdf.Rect(bbox) * page.rotation_matrix
    pix = page.get_pixmap(clip=clip, dpi=144 if not alt else 200)
    return _figure(index, images, pix.tobytes("png"), "png", alt)


def _figure(index, images, data, ext, alt="") -> Para:
    name = f"images/i{len(images) + 1:04d}.{ext}"
    images.append((name, data))
    return Para("img", f'<figure><img src="../{name}" alt="{html.escape(pdf_text.xml_text(alt))}"/></figure>', page=index)


def _line_text(line) -> str:
    return "".join(s["text"] for s in line["spans"]).strip()


def _cell_text(cell, lines) -> str:
    if not cell:
        return ""
    x0, y0, x1, y1 = cell
    return " ".join(" ".join("".join(
        char["c"] for span in line["spans"] for char in span["chars"]
        if x0 <= (char["bbox"][0] + char["bbox"][2]) / 2 <= x1
    ) for line in lines if y0 <= (line["bbox"][1] + line["bbox"][3]) / 2 <= y1).split())


def _paragraph_lines(lines, body):
    """Split a PDF text block at real paragraph breaks, retaining wrapped lines."""
    group = []
    left = min(line["bbox"][0] for line in lines)
    right = max(line["bbox"][2] for line in lines)
    for line in lines:
        if group:
            prev = group[-1]
            y_gap = line["bbox"][1] - prev["bbox"][3]
            new_indent = line["bbox"][0] - left > 0.75 * body and prev["bbox"][0] - left < 0.4 * body
            prev_short = right - prev["bbox"][2] > 2 * body
            new_item = _LIST_START.match(_line_text(line))
            if (y_gap > 0.6 * body or new_item or
                    (new_indent or prev_short) and _END_RE.search(_line_text(prev))):
                yield group
                group = []
        group.append(line)
    if group:
        yield group


def _numbered_code(lines, body: float) -> str | None:
    """Preserve numbered listings even when they use a proportional font."""
    rows: list[list[dict]] = []
    for line in sorted(lines, key=lambda line: line["bbox"][1]):
        if not rows or line["bbox"][1] - rows[-1][0]["bbox"][1] > body * 0.25:
            rows.append([])
        rows[-1].append(line)
    listing = []
    for row in rows:
        row.sort(key=lambda line: line["bbox"][0])
        parts = [_line_text(line) for line in row]
        match = _CODE_ROW.fullmatch(" ".join(parts))
        if not match:
            return None
        x = row[1]["bbox"][0] if len(row) > 1 and parts[0].isdigit() else None
        listing.append((int(match[1]), match[2] or "", x))
    if len(listing) < 3 or sum(text.endswith(("{", "}", ";")) for _, text, _ in listing) < 2:
        return None
    if any(b[0] != a[0] + 1 for a, b in zip(listing, listing[1:])):
        return None
    left = min((x for _, _, x in listing if x is not None), default=0)
    width = len(str(listing[-1][0]))
    output = []
    for number, text, x in listing:
        indent = round((x - left) / (body * 0.5)) if x is not None else 0
        output.append(f"{number:>{width}}  {' ' * indent}{text}".rstrip())
    return "\n".join(output)


def _in_order(page, items: list[tuple[tuple, Para]]) -> list[Para]:
    """Paragraphs with their boxes (page coordinates), column by column when there are columns."""
    return [p for _, p in ocr.reading_order(items, lambda it: it[0], lambda it: len(it[1].text))]


def _page_paras(page, *args) -> list[Para]:
    return _in_order(page, _page_items(page, *args))


def _page_items(page, index, body, heading_sizes, furniture, images, font_maps, recognized=()) -> list[tuple[tuple, Para]]:
    """`recognized`: OCR blocks of the page; the pictures they were read from are not repeated."""
    import pymupdf

    h = page.rect.height
    blocks = pdf_text.page_blocks(page, font_maps)
    _mark_links(blocks, _links(page))
    tables = []
    try:
        tables = list(page.find_tables(strategy="lines_strict").tables)
    except Exception:
        pass
    table_rects = [t.bbox for t in tables]

    items: list[tuple[tuple, Para]] = []
    text_lines = [line for block in blocks for line in block.get("lines", [])]
    for t in tables:
        lines = [line for line in text_lines if t.bbox[1] <= line["bbox"][1] < t.bbox[3]]
        rows = [[_cell_text(cell, lines) for cell in row.cells] for row in t.rows]
        if not rows:
            continue
        if any("\ufffd" in cell for row in rows for cell in row):
            items.append((tuple(t.bbox), _raster_figure(page, index, images, t.bbox)))
            continue
        cells = "".join(
            "<tr>" + "".join(f"<{'th' if r == 0 else 'td'}>{html.escape(c or '')}</{'th' if r == 0 else 'td'}>"
                             for c in row) + "</tr>"
            for r, row in enumerate(rows))
        items.append((tuple(t.bbox), Para("table", f"<table>{cells}</table>", page=index)))

    for b in blocks:
        x0, y0, x1, y1 = b["bbox"]
        if any(x0 >= r[0] - 2 and y0 >= r[1] - 2 and x1 <= r[2] + 2 and y1 <= r[3] + 2 for r in table_rects):
            continue
        if b["type"] == 1:  # image
            if (x1 - x0) * (y1 - y0) < 40 * 40:
                continue
            area = pymupdf.Rect(b["bbox"]) * page.rotation_matrix
            if any((pymupdf.Rect(r.rect).tl + pymupdf.Rect(r.rect).br) / 2 in area for r in recognized):
                continue
            ext = b.get("ext", "png")
            figure = (_figure(index, images, b["image"], ext) if ext in ("jpeg", "jpg", "png", "gif")
                      else _raster_figure(page, index, images, b["bbox"]))
            items.append((tuple(b["bbox"]), figure))
            continue
        lines = [line for line in b.get("lines", []) if _line_text(line)]
        if not lines:
            continue
        text = " ".join(_line_text(line) for line in lines)
        key = _furniture_key(text)
        edge = y0 < h * 0.08 or y1 > h * 0.92
        if edge and (key in furniture or _PAGE_NUM_RE.match(text)):
            continue
        spans = [s for line in lines for s in line["spans"] if s["text"].strip()]
        listing = _numbered_code(lines, body) if len(lines) >= 3 and re.search(r"[{};]", text) else None
        code = listing is not None or all(s["flags"] & 8 or MONO_FONT_RE.search(s["font"]) for s in spans)
        for group in [lines] if code else _paragraph_lines(lines, body):
            text = " ".join(_line_text(line) for line in group)
            bbox = (min(line["bbox"][0] for line in group), min(line["bbox"][1] for line in group),
                    max(line["bbox"][2] for line in group), max(line["bbox"][3] for line in group))
            if "\ufffd" in text:
                items.append((bbox, _raster_figure(page, index, images, bbox)))
                continue
            size = max(s["size"] for line in group for s in line["spans"])
            level = next((n for n, hs in enumerate(heading_sizes, 1) if abs(round(size) - hs) <= 0.5), None)
            if code:
                left = min(line["bbox"][0] for line in group)
                raw = listing or "\n".join(" " * round((line["bbox"][0] - left) / (size * 0.6)) + _line_text(line)
                                          for line in group)
                para = Para("pre", f"<code>{html.escape(raw)}</code>", text=text, page=index)
            elif level and len(text) <= 120:
                para = Para(f"h{level}", _join_lines(group), text=text, page=index)
            else:
                para = Para("p", _join_lines(group), text=text, page=index, ends_sentence=bool(_END_RE.search(text)))
            items.append((bbox, para))
    return items


def _join_lines(lines: list[dict]) -> str:
    parts: list[str] = []
    for ln in lines:
        frag = "".join(_span_html(s) for s in ln["spans"]).strip()
        if not frag:
            continue
        if parts and parts[-1].endswith(("-", "\u00ad")) and frag[:1].islower():
            parts[-1] = parts[-1][:-1] + frag  # re-join hyphenated words
        else:
            parts.append(frag)
    return " ".join(parts)


def _ocr_paras(page, index: int, analysis, lang: str, images, native=()) -> list[Para]:
    """Recognised text, with everything that could not be turned into text kept as a picture."""
    import pymupdf

    cjk = lang in ("ja", "zh")
    if not analysis.readable and not native:
        # Artwork or a title page: keep it as an image so nothing is lost.
        return [] if analysis.kind == "empty" else [_raster_figure(page, index, images)]
    items = [(tuple(pymupdf.Rect(box) * page.rotation_matrix), para) for box, para in native]
    for b in analysis.blocks:
        if b.origin == "native" or b.cls == "page_number":
            continue
        text = pdf_text.xml_text(b.text(cjk)).strip()
        if b.keep:
            if analysis.kind == "mixed" and "short_text" in b.reasons:
                continue  # lettering inside a picture that is already there
            r = pymupdf.Rect(b.rect) + (-3, -3, 3, 3)
            items.append((b.rect, _raster_figure(page, index, images, clip=r & page.rect, alt=text or " ")))
        elif text:
            kind = {"heading": "h2"}.get(b.cls, "p")
            edge = b.rect[3] < 0.08 * page.rect.height or b.rect[1] > 0.92 * page.rect.height
            items.append((b.rect, Para(kind, html.escape(text), text=text, page=index,
                                       ends_sentence=bool(_END_RE.search(text)),
                                       edge=_furniture_key(text) if edge else "")))
    # The analysis is already in reading order, which on a turned page is not top to bottom.
    return _in_order(page, items) if native else [p for _, p in items]


def _join_across_pages(paras: list[Para], bookmarks: dict[int, str]) -> list[Para]:
    """Rejoin paragraphs that a page break split in two."""
    out: list[Para] = []
    for p in paras:
        prev = out[-1] if out else None
        if (prev and prev.kind == "p" and p.kind == "p" and p.page == prev.page + 1
                and p.page not in bookmarks
                and not prev.ends_sentence and p.text[:1].islower()):
            joined = prev.html[:-1] + p.html if prev.html.endswith("-") else prev.html + " " + p.html
            out[-1] = Para("p", joined, text=prev.text + " " + p.text, page=p.page,
                           ends_sentence=p.ends_sentence)
        else:
            out.append(p)
    return out


def _split_chapters(paras: list[Para], book_title: str, bookmarks: dict[int, str]) -> list[Chapter]:
    top = "h1" if any(p.kind == "h1" for p in paras) else "h2"
    chapters: list[Chapter] = [Chapter(book_title)]
    marks = iter(sorted(bookmarks.items()))
    mark = next(marks, None)
    start = 0
    for p in paras:
        title = None
        while mark and mark[0] <= p.page:
            title = mark[1]
            mark = next(marks, None)
        if not bookmarks and p.kind == top:
            title = p.text[:80]
        if title is None and p.page - start >= _SECTION_PAGES:
            title = f"{book_title} · {p.page + 1}"
        if title is not None:
            if chapters[-1].items:
                chapters.append(Chapter(title))
            else:
                chapters[-1].title = title
            start = p.page
        tag = {"img": None, "table": None}.get(p.kind, p.kind)
        chapters[-1].pages.append(p.page)
        chapters[-1].items.append(p.html if tag is None else f"<{tag}>{p.html}</{tag}>")
    return [c for c in chapters if c.items]


# ---- EPUB writer ----------------------------------------------------------------

def _xhtml(title: str, body: str, lang: str | None = None, viewport: tuple[int, int] | None = None) -> str:
    vp = f'<meta name="viewport" content="width={viewport[0]}, height={viewport[1]}"/>' if viewport else ""
    style = "body{margin:0;padding:0}" if viewport else ""
    lang_attr = f' xml:lang="{html.escape(lang)}" lang="{html.escape(lang)}"' if lang else ""
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n'
        f'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"{lang_attr}>\n'
        f"<head><meta charset=\"utf-8\"/>{vp}<title>{html.escape(pdf_text.xml_text(title))}</title>"
        '<link rel="stylesheet" type="text/css" href="../style.css"/>'
        f"<style>{style}</style></head>\n<body>\n{body}\n</body>\n</html>\n"
    )


def _write_epub(out: Path, title: str, author: str, pages: list[tuple[str, str]], images: list[tuple[str, bytes]],
                nav: list[tuple[str, str]], cover: str | None = None, lang: str | None = None,
                fixed: tuple[int, int] | None = None, css: str = "") -> None:
    uid = f"urn:uuid:{uuid.uuid4()}"
    media = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif",
             "webp": "image/webp", "jxr": "image/jxr", "bmp": "image/bmp"}
    manifest = ['<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
                '<item id="css" href="style.css" media-type="text/css"/>']
    for k, (path, _) in enumerate(pages):
        manifest.append(f'<item id="x{k}" href="{path}" media-type="application/xhtml+xml"/>')
    for k, (path, _) in enumerate(images):
        ext = path.rsplit(".", 1)[-1].lower()
        props = ' properties="cover-image"' if path == cover else ""
        manifest.append(f'<item id="i{k}" href="{path}" media-type="{media.get(ext, "image/png")}"{props}/>')
    spine = "".join(f'<itemref idref="x{k}"/>' for k in range(len(pages)))
    fixed_meta = ('<meta property="rendition:layout">pre-paginated</meta>'
                  '<meta property="rendition:spread">auto</meta>') if fixed else ""
    author = html.escape(pdf_text.xml_text(author)).strip()
    creator = f"<dc:creator>{author}</dc:creator>" if author else ""  # an empty one is invalid
    opf = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f'<dc:identifier id="uid">{uid}</dc:identifier><dc:title>{html.escape(pdf_text.xml_text(title))}</dc:title>'
        f'{creator}<dc:language>{html.escape(lang or "und")}</dc:language>'
        f'<meta property="dcterms:modified">{time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}</meta>{fixed_meta}'
        f'</metadata><manifest>{"".join(manifest)}</manifest><spine>{spine}</spine></package>'
    )
    nav_items = "".join(f'<li><a href="{href}">{html.escape(pdf_text.xml_text(t))}</a></li>' for t, href in nav)
    nav_doc = _xhtml(title, f'<nav epub:type="toc" id="toc"><ol>{nav_items}</ol></nav>', lang=lang).replace(
        "../style.css", "style.css")
    container = ('<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                 '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
                 '</rootfiles></container>')
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".part.epub")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml", container)
        z.writestr("OEBPS/content.opf", opf)
        z.writestr("OEBPS/nav.xhtml", nav_doc)
        z.writestr("OEBPS/style.css", css)
        for path, data in pages:
            z.writestr(f"OEBPS/{path}", data)
        for path, data in images:
            z.writestr(f"OEBPS/{path}", data, compress_type=zipfile.ZIP_STORED)
    tmp.replace(out)


def output_name(src: Path, fmt: str, out_dir: Path) -> Path:
    """`<stem>.<fmt>` in out_dir without overwriting anything."""
    target = out_dir / f"{src.stem}.{fmt}"
    n = 2
    while target.exists():
        target = out_dir / f"{src.stem} ({n}).{fmt}"
        n += 1
    return target
