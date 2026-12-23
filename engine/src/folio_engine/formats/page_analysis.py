"""What is on a PDF page, region by region, and where each piece of text came from.

Shared by the sample, the translation, the conversion and the re-export, so they
all agree on which text exists. Two steps:

- `inspect` is cheap (no OCR) and decides whether anything on the page is
  missing from its text layer. It looks at where the native text is, not just at
  how much of it there is.
- `analyze` runs OCR only when needed and returns ordered blocks. Nothing is
  dropped silently: what cannot be read well stays as an image (`keep`) and
  carries the reasons to review it.

Coordinates: in memory, blocks use points on the page *as displayed* (after
/Rotate, relative to the CropBox). Stored pages use the same space normalised to
0..1, plus the matrix that takes it back to the unrotated page.
"""

import difflib
import hashlib
import logging
import statistics
from dataclasses import dataclass, field

from . import ocr, pdf_text
from .ocr import Block, Line

log = logging.getLogger(__name__)

VERSION = 1
MIN_TEXT = 25
BIG_IMAGE = 0.08        # share of the page an image needs to be a possible scan
INVALID_TEXT = 0.2      # share of unreadable characters that makes a text layer useless
HIDDEN_AGREEMENT = 0.75  # similarity between a hidden OCR layer and what the image says

# Reasons a person should look at a block. "Kept as image" alone is not one of them.
REVIEW = {"low_confidence", "unreadable", "table", "code", "formula", "short_text", "hidden_layer_mismatch",
          "no_text_found"}


@dataclass
class Inspection:
    kind: str  # digital | scanned | mixed | illustration | empty
    native_chars: int = 0
    invalid_ratio: float = 0.0
    hidden: bool = False      # the only text is an invisible OCR layer over an image
    unreliable: bool = False  # a visible text layer that cannot be read
    areas: list = field(default_factory=list)  # images that may hold text, displayed space

    @property
    def needs_ocr(self) -> bool:
        return self.kind in ("scanned", "mixed")


@dataclass
class PageAnalysis:
    index: int
    kind: str
    width: float
    height: float
    rotation: int = 0
    blocks: list[Block] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    status: str = "ok"  # ok | failed
    error: str | None = None
    fingerprint: str = ""
    to_page: tuple = (1, 0, 0, 1, 0, 0)
    seconds: float = 0.0

    @property
    def readable(self) -> list[Block]:
        """Blocks to translate, in reading order."""
        return [b for b in self.blocks if not b.keep and b.origin != "native"]

    @property
    def review(self) -> list[Block]:
        return [b for b in self.blocks if not b.human and REVIEW & set(b.reasons)]

    def to_dict(self) -> dict:
        w, h = self.width or 1, self.height or 1

        def norm(poly):
            return [[round(x / w, 5), round(y / h, 5)] for x, y in poly]

        return {
            "version": VERSION, "page": self.index, "kind": self.kind, "width": self.width, "height": self.height,
            "rotation": self.rotation, "to_page": list(self.to_page), "reasons": self.reasons,
            "status": self.status, "error": self.error, "fingerprint": self.fingerprint,
            "seconds": round(self.seconds, 2),
            "blocks": [{
                "id": b.id, "order": n, "cls": b.cls, "origin": b.origin, "polygon": norm(b.polygon),
                "angle": b.angle, "text": b.recognized, "corrected": b.corrected, "confidence": b.confidence,
                "reasons": b.reasons, "keep": b.keep, "human": b.human,
                "lines": [{"polygon": norm(ln.poly), "text": ln.text, "score": ln.score} for ln in b.lines],
            } for n, b in enumerate(self.blocks)],
        }

    @classmethod
    def from_dict(cls, d: dict) -> "PageAnalysis":
        if d.get("version") != VERSION:
            raise ValueError(f"unknown page analysis version {d.get('version')}")
        w, h = d["width"], d["height"]

        def denorm(poly):
            return [(x * w, y * h) for x, y in poly]

        blocks = []
        for b in sorted(d["blocks"], key=lambda b: b["order"]):
            lines = [Line.of(denorm(ln["polygon"]), ln["text"], ln["score"]) for ln in b["lines"]]
            blocks.append(Block(lines, id=b["id"], cls=b["cls"], origin=b["origin"], recognized=b["text"],
                                corrected=b["corrected"], reasons=list(b["reasons"]), keep=b["keep"],
                                human=b["human"], angle=b["angle"], area=denorm(b["polygon"])))
        return cls(d["page"], d["kind"], w, h, d["rotation"], blocks, list(d["reasons"]), d["status"], d["error"],
                   d["fingerprint"], tuple(d["to_page"]), d.get("seconds", 0.0))


# ---- cheap inspection -------------------------------------------------------------

def _invalid_ratio(text: str) -> float:
    chars = [c for c in text if not c.isspace()]
    bad = sum(c == "\ufffd" or 0xE000 <= ord(c) <= 0xF8FF or bool(pdf_text._INVALID_XML.fullmatch(c)) for c in chars)
    return bad / len(chars) if chars else 0.0


def inspect(page) -> Inspection:
    import pymupdf

    flags = pymupdf.TEXTFLAGS_TEXT & ~pymupdf.TEXT_USE_CID_FOR_UNKNOWN_UNICODE
    text = page.get_text(flags=flags).strip()
    chars = len(text)
    bounds = page.rect * page.derotation_matrix
    total = bounds.get_area() or 1
    images = [r for i in page.get_image_info() if not (r := pymupdf.Rect(i["bbox"]) & bounds).is_empty]
    if not chars:
        if images:
            return Inspection("scanned", areas=[r * page.rotation_matrix for r in images])
        # Lettering converted to outlines has no text layer either.
        outlines = sum(kind == "fill-path" for kind, *_ in page.get_bboxlog())
        if outlines >= 40:
            return Inspection("scanned", areas=[page.rect])
        return Inspection("illustration" if outlines else "empty")

    invalid = _invalid_ratio(text)
    if invalid > 0.05:  # try the glyph maps before giving up on the text layer
        blocks = pdf_text.page_blocks(page, {})
        invalid = _invalid_ratio("".join(s["text"] for b in blocks for ln in b.get("lines", []) for s in ln["spans"]))
    if invalid > INVALID_TEXT and chars >= MIN_TEXT:
        return Inspection("scanned", chars, invalid, unreliable=True, areas=[page.rect])

    big = [r for r in images if r.get_area() >= BIG_IMAGE * total and min(r.width, r.height) >= 60]
    if not big:
        return Inspection("digital", chars, invalid)
    covered = max(r.get_area() for r in big) / total
    if covered > 0.5 and _hidden_ratio(page) > 0.8:
        return Inspection("scanned", chars, invalid, hidden=True, areas=[r * page.rotation_matrix for r in big])
    words = [pymupdf.Rect(w[:4]) * page.rotation_matrix for w in page.get_text("words")]
    areas = [r for r in (b * page.rotation_matrix for b in big) if _has_lettering(page, r, words)]
    return Inspection("mixed" if areas else "digital", chars, invalid, areas=areas)


def _hidden_ratio(page) -> float:
    hidden = total = 0
    for span in page.get_texttrace():
        n = len(span["chars"])
        total += n
        if span["type"] == 3 or span.get("opacity", 1) == 0:
            hidden += n
    return hidden / total if total else 0.0


def _has_lettering(page, area, words) -> bool:
    """Whether an image may contain lines of text besides the native words over it.

    Errs on the side of saying yes: a wrong yes costs one OCR pass, a wrong no
    would hide content.
    """
    import numpy as np
    import pymupdf

    zoom = 100 / 72
    pix = page.get_pixmap(clip=area, dpi=100, colorspace=pymupdf.csGRAY)
    if pix.width < 24 or pix.height < 24:
        return False
    img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.stride)[:, :pix.width].astype(np.int16)
    edges = np.abs(np.diff(img, axis=1)) > 35
    for w in words:  # native text drawn over the picture is already accounted for
        x0, y0 = (w.x0 - 2) * zoom - pix.x, (w.y0 - 2) * zoom - pix.y
        x1, y1 = (w.x1 + 2) * zoom - pix.x, (w.y1 + 2) * zoom - pix.y
        edges[max(0, int(y0)):max(0, int(y1) + 1), max(0, int(x0)):max(0, int(x1) + 1)] = False
    strips = max(1, edges.shape[1] // 160)
    for strip in np.array_split(edges, strips, axis=1):
        busy = strip.sum(axis=1) >= max(4, strip.shape[1] * 0.05)
        change = np.flatnonzero(np.diff(np.concatenate(([0], busy.astype(np.int8), [0]))))
        heights = change[1::2] - change[::2]
        if ((heights >= 4) & (heights <= 60)).sum() >= 2:
            return True
    return False


# ---- full analysis ----------------------------------------------------------------

def analyze(page, src: str, with_native: bool = False) -> PageAnalysis:
    """Read everything on the page. `with_native` also lists the digital text, for display."""
    info = inspect(page)
    m = page.derotation_matrix
    out = PageAnalysis(page.number, info.kind, page.rect.width, page.rect.height, page.rotation,
                       to_page=(m.a * page.rect.width, m.b * page.rect.width, m.c * page.rect.height,
                                m.d * page.rect.height, m.e, m.f))
    cjk = src in ("ja", "zh")
    native = [] if info.hidden or info.unreliable else _native_blocks(page)
    if info.unreliable:
        out.reasons.append("invalid_text_layer")
    if info.needs_ocr:
        blocks = None
        if info.hidden:
            blocks = _hidden_layer_blocks(page, src)
            if blocks is None:
                out.reasons.append("hidden_layer_mismatch")
        if blocks is None:
            lines = drop_duplicates(ocr.ocr_page(page, src), native)
            blocks = ocr.build_blocks(page, lines, src)
            if not lines and info.kind == "scanned" and _has_lettering(page, page.rect, []):
                out.reasons.append("no_text_found")
        _decide_artwork(page, blocks, cjk)
        out.blocks = blocks
        if info.kind == "scanned" and not any(b.recognized for b in blocks):
            out.kind = "illustration" if blocks or out.reasons else "empty"
    if with_native or info.kind == "mixed":
        out.blocks = ocr.reading_order([*native, *out.blocks]) if out.blocks else native
    assign_ids(out)
    return out


def _native_blocks(page, tight: bool = False) -> list[Block]:
    """Digital text by block. `tight` boxes hug the letters, like OCR ones, instead of including the leading."""
    out = []
    for b in page.get_text("dict", flags=_text_flags())["blocks"]:
        lines = []
        for ln in b.get("lines", []):
            text = "".join(s["text"] for s in ln["spans"]).strip()
            if text:
                x0, y0, x1, y1 = ln["bbox"]
                if tight and ln["dir"] == (1.0, 0.0):
                    base, size = ln["spans"][0]["origin"][1], max(s["size"] for s in ln["spans"])
                    y0, y1 = base - 0.75 * size, base + 0.22 * size
                lines.append(Line.of(_quad(page, (x0, y0, x1, y1)), text))
        if lines:
            out.append(Block(lines, origin="native"))
    return out


def _text_flags() -> int:
    import pymupdf

    return pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES


def _quad(page, bbox) -> list[tuple[float, float]]:
    import pymupdf

    r = pymupdf.Rect(bbox) * page.rotation_matrix
    return [(r.x0, r.y0), (r.x1, r.y0), (r.x1, r.y1), (r.x0, r.y1)]


def _overlap(a: Line, b: Line) -> float:
    w = min(a.x1, b.x1) - max(a.x0, b.x0)
    h = min(a.y1, b.y1) - max(a.y0, b.y0)
    area = (a.x1 - a.x0) * (a.y1 - a.y0)
    return max(0.0, w) * max(0.0, h) / area if area > 0 else 0.0


def similarity(a: str, b: str) -> float:
    a, b = ("".join(t.casefold().split()) for t in (a, b))
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


def drop_duplicates(lines: list[Line], native: list[Block]) -> list[Line]:
    """Remove OCR lines that only re-read the digital text: same place, or nearby with the same words."""
    known = [ln for b in native for ln in b.lines]

    def repeated(ln: Line) -> bool:
        near = [k for k in known if _overlap(ln, k) > 0.05 or _overlap(k, ln) > 0.3]
        return (sum(_overlap(ln, k) for k in near) > 0.6
                or any(similarity(ln.text, k.text) > 0.8 for k in near))

    return [ln for ln in lines if not repeated(ln)]


def _hidden_layer_blocks(page, src: str) -> list[Block] | None:
    """Reuse the invisible text of an already OCRed scan, if it matches what the image shows."""
    lines = [ln for b in _native_blocks(page, tight=True) for ln in b.lines]
    probes = sorted((ln for ln in lines if len(ln.text) >= 8), key=lambda ln: -len(ln.text))[:3]
    if not probes:
        return None
    scores = []
    for ln in probes:
        read = ocr.read_clip(page, ln.rect, src)
        scores.append(similarity(ln.text, read[0]) if read else 0.0)
    if statistics.mean(scores) < HIDDEN_AGREEMENT:
        log.info("page %d: the hidden text layer does not match the image", page.number + 1)
        return None
    return ocr.build_blocks(page, lines, src, origin="hidden_layer")


def _decide_artwork(page, blocks: list[Block], cjk: bool) -> None:
    """Lettering that belongs to a picture stays in it; short text on plain paper is still text."""
    texts = [b for b in blocks if not b.keep]
    if not texts or ocr.is_prose_page(texts, cjk):
        return
    if ocr.on_plain_paper(page, blocks) and all((b.confidence or 1) >= 0.8 for b in texts):
        return
    for b in texts:
        b.keep = True
        b.reasons.append("short_text")


def assign_ids(page: PageAnalysis) -> None:
    """Stable names that do not depend on list position or on text a person may later correct."""
    used = {b.id for b in page.blocks if b.id}
    for b in page.blocks:
        if b.id:
            continue
        x0, y0, x1, y1 = b.rect
        key = f"{b.recognized}|{x0 / page.width:.2f},{y0 / page.height:.2f},{x1 / page.width:.2f},{y1 / page.height:.2f}"
        digest = hashlib.sha1(key.encode()).hexdigest()[:12]
        prefix, n = "nat" if b.origin == "native" else "ocr", 0
        while (name := f"{prefix}:{page.index}:r{digest}" + (f".{n}" if n else "")) in used:
            n += 1
        b.id = name
        used.add(name)


def carry_over(old: PageAnalysis, new: PageAnalysis) -> PageAnalysis:
    """Keep names and human corrections when a page is recognised again."""
    def share(a: Block, b: Block) -> float:
        a, b = (Line(*x.rect, "") for x in (a, b))
        return max(_overlap(a, b), _overlap(b, a))

    human = [b for b in old.blocks if b.human]
    fresh = [b for b in new.blocks if b.origin == "native" or not any(share(b, h) > 0.5 for h in human)]
    names = [b for b in old.blocks if not b.human and b.origin != "native"]
    for b in fresh:
        match = next((o for o in names if share(b, o) > 0.7 and similarity(b.recognized, o.recognized) > 0.6), None)
        if match:
            names.remove(match)
            b.id = match.id
    new.blocks = ocr.reading_order([*fresh, *human]) if human else fresh
    assign_ids(new)
    return new
