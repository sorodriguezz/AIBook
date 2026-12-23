"""Synthetic scans: text typeset by PyMuPDF, rasterised, and placed as page images."""

from types import SimpleNamespace

LINE = "Here is a long line of text from a printed book."
BODY = [
    "The river carried the boat past the last houses of the",
    "village, where the lamps were already lit and the dogs",
    "barked at nothing. Mira counted the bridges as they slid",
    "overhead and wondered which of them her father had built",
    "before the great flood took the mill and half the town.",
]


def raster(lines, *, top=140, left=72, size=11, leading=16, width=612, height=792, dpi=150, draw=None,
           font="helv") -> bytes:
    import pymupdf

    with pymupdf.open() as doc:
        page = doc.new_page(width=width, height=height)
        for i, line in enumerate(lines):
            page.insert_text((left, top + i * leading), line, fontsize=size, fontname=font)
        if draw:
            draw(page)
        return page.get_pixmap(dpi=dpi).tobytes("png")


def scan_page(doc, png: bytes, header: str = "", width=612, height=792):
    page = doc.new_page(width=width, height=height)
    page.insert_image(page.rect, stream=png)
    if header:
        page.insert_text((72, 40), header, fontsize=9)
    return page


def fake_engine(lines, scores, *, left=72, right=330, top=130, leading=14, height=11):
    """Stands in for RapidOCR: these scores are invented, they say nothing about its accuracy."""
    import numpy as np

    from folio_engine.formats import ocr

    scale = ocr.OCR_DPI / 72
    boxes = np.array([[(left, y), (right, y), (right, y + height), (left, y + height)]
                      for y in (top + i * leading for i in range(len(lines)))], dtype=np.float32) * scale
    result = SimpleNamespace(boxes=boxes, txts=list(lines), scores=list(scores))
    return lambda _src: lambda _img: result
