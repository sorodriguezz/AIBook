"""Translation of scanned pages: OCR → paragraphs → translate → repaint.

Scanned pages have no text layer, so the original lettering is painted over
with the surrounding background colour and the translation is typeset into
the same box, shrinking the font only as much as needed to fit.
"""

import hashlib
import html
import logging
import math
import re
import statistics
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

log = logging.getLogger(__name__)

OCR_DPI = 300
MAX_PIXELS = 25_000_000  # a page is never rendered larger than this
RETRY_DPI = 450
MAX_RETRIES = 12         # doubtful lines read again per page
# RapidOCR's own score, used only to rank attempts and to ask for review. It is
# not a calibrated probability.
TRUSTED = 0.5
UNREADABLE = 0.3

Point = tuple[float, float]


@dataclass
class Line:
    x0: float
    y0: float
    x1: float
    y1: float
    text: str
    score: float | None = None
    polygon: list[Point] | None = None  # from the first corner in reading direction
    turn: int = 0  # clockwise quarter turns of the lettering on the page, in degrees

    @classmethod
    def of(cls, polygon: list[Point], text: str, score: float | None = None, turn: int = 0) -> "Line":
        xs, ys = [p[0] for p in polygon], [p[1] for p in polygon]
        return cls(min(xs), min(ys), max(xs), max(ys), text, score, [tuple(p) for p in polygon], turn)

    @property
    def height(self) -> float:
        return self.y1 - self.y0

    @property
    def rect(self) -> tuple[float, float, float, float]:
        return self.x0, self.y0, self.x1, self.y1

    @property
    def poly(self) -> list[Point]:
        return self.polygon or [(self.x0, self.y0), (self.x1, self.y0), (self.x1, self.y1), (self.x0, self.y1)]


@dataclass
class Block:
    lines: list[Line]
    id: str = ""
    cls: str = "text"       # text | heading | note | caption | page_number | table | code | formula | figure
    origin: str = "ocr"     # ocr | native | hidden_layer | image
    recognized: str | None = None
    corrected: str | None = None  # what a person typed; always wins
    reasons: list[str] = field(default_factory=list)
    keep: bool = False      # leave the original image: not translated, not repainted
    human: bool = False     # a person decided something about this block
    angle: int = 0          # clockwise quarter turns of the lettering, in degrees
    area: list[Point] | None = None

    def __post_init__(self) -> None:
        if self.recognized is None:
            self.recognized = join_lines([ln.text for ln in self.lines])

    @property
    def rect(self) -> tuple[float, float, float, float]:
        points = self.area or [p for ln in self.lines for p in ln.poly]
        xs, ys = [p[0] for p in points], [p[1] for p in points]
        return min(xs), min(ys), max(xs), max(ys)

    @property
    def polygon(self) -> list[Point]:
        x0, y0, x1, y1 = self.rect
        return self.area or [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]

    @property
    def confidence(self) -> float | None:
        scores = [ln.score for ln in self.lines if ln.score is not None]
        return round(min(scores), 3) if scores else None

    @property
    def line_height(self) -> float:
        sides = [math.dist(ln.poly[0], ln.poly[3]) for ln in self.lines]
        return statistics.mean(sides) if sides else 0.0

    def text(self, cjk: bool) -> str:
        if self.corrected is not None:
            return self.corrected
        return join_lines([ln.text for ln in self.lines], cjk) if self.lines else (self.recognized or "")


_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff]")


def join_lines(lines: list[str], cjk: bool | None = None) -> str:
    if cjk is None:
        cjk = bool(_CJK_RE.search("".join(lines)))
    joiner = "" if cjk else " "
    out = ""
    for t in (t.strip() for t in lines):
        if not cjk and out.endswith("-") and t[:1].islower():
            out = out[:-1] + t  # re-join hyphenated words
        elif t:
            out = (out + joiner + t) if out else t
    return out


# ---- engine -----------------------------------------------------------------------

@lru_cache(maxsize=4)
def _engine(src: str):
    from rapidocr import RapidOCR

    # The bundled PP-OCRv6 model takes individual language codes, including
    # Spanish and French. The old "latin" model family is specific to v5.
    # RapidOCR would hide every line below its own threshold; we keep them to
    # try again or to report them.
    return RapidOCR(params={"Rec.lang_type": {"ja": "japan", "zh": "ch"}.get(src, src), "Global.text_score": 0.0,
                            "Global.log_level": "warning"})


def release_models() -> None:
    _engine.cache_clear()


@lru_cache(maxsize=1)
def _weights() -> str:
    try:
        import importlib.metadata

        import rapidocr

        digest = hashlib.sha256()
        for path in sorted((Path(rapidocr.__file__).parent / "models").glob("*.onnx")):
            digest.update(path.name.encode() + path.read_bytes())
        return f"rapidocr {importlib.metadata.version('rapidocr')} {digest.hexdigest()[:16]}"
    except ImportError:
        return "none"


def engine_identity(src: str) -> str:
    """Changes whenever a page could be recognised differently: engine, weights, language or settings."""
    return f"{_weights()}|{src}|{OCR_DPI}/{RETRY_DPI}/{TRUSTED}/{UNREADABLE}"


def is_scanned(page, text: str = "") -> bool:
    """True when some content of the page is missing from its text layer."""
    from . import page_analysis

    return page_analysis.inspect(page).needs_ocr


def _render(page, dpi: int, clip=None):
    import numpy as np
    import pymupdf

    area = pymupdf.Rect(clip) & page.rect if clip else page.rect
    pixels = area.get_area() * (dpi / 72) ** 2
    if pixels > MAX_PIXELS:
        dpi = max(72, int(dpi * math.sqrt(MAX_PIXELS / pixels)))
    pix = page.get_pixmap(dpi=dpi, colorspace=pymupdf.csRGB, clip=clip)
    img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.stride)[:, :pix.width * 3]
    return img.reshape(pix.height, pix.width, 3), 72 / dpi, (pix.x * 72 / dpi, pix.y * 72 / dpi)


def ocr_page(page, src: str) -> list[Line]:
    """Every line the engine finds, with its score. Doubtful ones are read again at higher quality."""
    import numpy as np

    img, scale, _ = _render(page, OCR_DPI)
    lines = _read(img, scale, src)
    if turn := orientation(page, lines, src):
        # Reading each line on its own side works, but the page the right way up is far more reliable.
        h, w = img.shape[:2]
        back = {90: lambda x, y: (w - y, x), 180: lambda x, y: (w - x, h - y), 270: lambda x, y: (y, h - x)}[turn]
        lines = _read(np.ascontiguousarray(np.rot90(img, turn // 90)), scale, src, back, turn)
    doubtful = sorted((ln for ln in lines if ln.score < TRUSTED), key=lambda ln: ln.x0 - ln.x1)
    for ln in doubtful[:MAX_RETRIES]:
        better = read_clip(page, ln.rect, src, ln.turn)
        if better and better[1] > ln.score:
            ln.text, ln.score = better
    return lines


def _read(img, scale: float, src: str, back=lambda x, y: (x, y), turn: int = 0) -> list[Line]:
    result = _engine(src)(img)
    if result is None or result.boxes is None:
        return []
    return [Line.of([tuple(v * scale for v in back(float(x), float(y))) for x, y in box], txt.strip(), float(score), turn)
            for box, txt, score in zip(result.boxes, result.txts, result.scores) if txt.strip()]


def read_clip(page, rect, src: str, turn: int = 0) -> tuple[str, float] | None:
    """Best reading of a small area at higher resolution, plain and with the contrast stretched."""
    import numpy as np

    best = None
    clip = (rect[0] - 4, rect[1] - 3, rect[2] + 4, rect[3] + 3)
    img, _, _ = _render(page, RETRY_DPI, clip)
    if img.size == 0:
        return None
    img = np.rot90(img, turn // 90)
    low, high = np.percentile(img, (2, 90))
    stretched = np.clip((img.astype(np.float32) - low) * 255 / max(1.0, high - low), 0, 255).astype(np.uint8)
    for variant in (img, stretched):
        result = _engine(src)(np.ascontiguousarray(variant))
        if result is None or result.boxes is None or not len(result.boxes):
            continue
        h, w = variant.shape[:2]
        found = [(b, t, s) for b, t, s in zip(result.boxes, result.txts, result.scores) if t.strip()]
        if not found or any(p[0] > w * 1.05 or p[1] > h * 1.05 for b, _, _ in found for p in b):
            continue  # not a reading of this clip
        found.sort(key=lambda f: (round(float(f[0][0][1]) / max(1, h / 2)), float(f[0][0][0])))
        text, score = " ".join(t.strip() for _, t, _ in found), float(min(s for *_, s in found))
        if best is None or score > best[1]:
            best = text, score
        if score >= 0.9:
            break
    return best


# ---- structure -------------------------------------------------------------------

def group_blocks(lines: list[Line]) -> list[Block]:
    """Merge OCR lines into paragraphs by vertical proximity and left alignment."""
    lines = sorted(lines, key=lambda l: (round(l.y0 / 4), l.x0))
    blocks: list[list[Line]] = []
    for ln in lines:
        target = None
        for b in reversed(blocks[-4:]):
            last = b[-1]
            gap = ln.y0 - last.y1
            similar_size = abs(ln.height - last.height) < 0.35 * max(ln.height, last.height)
            overlaps_x = ln.x0 < last.x1 and ln.x1 > last.x0
            # A first-line indent moves the second line left of the first.
            aligned = abs(ln.x0 - last.x0) < 1.2 * last.height or (len(b) == 1 and 0 < last.x0 - ln.x0 < 3 * last.height)
            if -0.4 * last.height <= gap < 0.75 * last.height and similar_size and overlaps_x and aligned:
                target = b
                break
        if target:
            target.append(ln)
        else:
            blocks.append([ln])
    return [Block(b) for b in blocks]


def _turn(points: list[Point], degrees: float, center: Point) -> list[Point]:
    a, (cx, cy) = math.radians(degrees), center
    cos, sin = math.cos(a), math.sin(a)
    return [(cx + (x - cx) * cos - (y - cy) * sin, cy + (x - cx) * sin + (y - cy) * cos) for x, y in points]


def _is_tall(ln: Line) -> bool:
    return ln.y1 - ln.y0 > 1.8 * (ln.x1 - ln.x0) and len(ln.text) > 1


def _skew(lines: list[Line]) -> float:
    """Tilt of the text in degrees, from the top edge of the longest lines."""
    angles = []
    for ln in lines:
        (x0, y0), (x1, y1) = ln.poly[0], ln.poly[1]
        if x1 - x0 > 8 * max(1.0, ln.height / 2):
            angles.append(math.degrees(math.atan2(y1 - y0, x1 - x0)))
    angle = statistics.median(angles) if len(angles) >= 3 else 0.0
    return angle if 0.3 < abs(angle) < 20 else 0.0


def _upside_down(page, lines: list[Line], engine) -> bool:
    """Ask the engine's own direction classifier about the three longest lines."""
    import numpy as np

    classify = getattr(engine, "cls_and_rotate", None)
    if not classify:
        return False
    votes = 0
    probes = sorted(lines, key=lambda ln: -max(ln.x1 - ln.x0, ln.y1 - ln.y0))[:3]
    for ln in probes:
        img, _, _ = _render(page, 150, ln.rect)
        if img.shape[0] > 1.5 * img.shape[1]:
            img = np.rot90(img)
        try:
            _, out = classify([np.ascontiguousarray(img)])
            votes += str(out.cls_res[0][0]) == "180" and out.cls_res[0][1] > 0.8
        except Exception:
            return False
    return len(probes) > 0 and votes * 2 > len(probes)


def orientation(page, lines: list[Line], src: str) -> int:
    """How far the lettering is turned clockwise on the page: 0, 90, 180 or 270."""
    if len(lines) < 3:
        return 0
    tall = sum(_is_tall(ln) for ln in lines) > 0.6 * len(lines)
    if tall and src in ("ja", "zh"):
        return 0  # vertical writing, not a turned page
    flipped = _upside_down(page, lines, _engine(src))
    if tall:
        # The engine turns tall crops counter-clockwise before reading them.
        return 270 if flipped else 90
    return 180 if flipped else 0


def build_blocks(page, lines: list[Line], src: str, origin: str = "ocr") -> list[Block]:
    """Ordered blocks from recognised lines, with tables and pictures set apart."""
    cjk = src in ("ja", "zh")
    turn = statistics.mode(ln.turn for ln in lines) if lines else 0
    center = (page.rect.width / 2, page.rect.height / 2)
    straight = []
    for ln in lines:
        straight.append((ln, Line.of(_turn(ln.poly, -turn, center), ln.text, ln.score)))
    skew = _skew([flat for _, flat in straight])
    if skew:
        straight = [(ln, Line.of(_turn(flat.poly, -skew, center), ln.text, ln.score)) for ln, flat in straight]

    original = {id(flat): ln for ln, flat in straight}
    tables, figures = find_graphics(page, lines)
    blocks: list[Block] = []
    free = []
    for ln, flat in straight:
        cx, cy = (ln.x0 + ln.x1) / 2, (ln.y0 + ln.y1) / 2
        table = next((t for t in tables if t[0] <= cx <= t[2] and t[1] <= cy <= t[3]), None)
        if table:
            tables[table].append(ln)
        elif ln.score is not None and ln.score < UNREADABLE:
            blocks.append(Block([ln], origin=origin, reasons=["unreadable"], keep=True))
        else:
            free.append(flat)
    unreadable = [flat for ln, flat in straight if ln.score is not None and ln.score < UNREADABLE]

    vertical = cjk and len(free) >= 2 and sum(_is_tall(ln) for ln in free) > 0.6 * len(free)
    grouped = _group_vertical(free) if vertical else _split_at(group_blocks(free), unreadable)
    body = statistics.median([ln.height for ln in free]) if free else 0
    for g in grouped:
        block = Block([original[id(ln)] for ln in g.lines], origin=origin, angle=turn)
        _classify(block, g, page, body)
        if any(ln.score is not None and ln.score < TRUSTED for ln in block.lines):
            block.reasons.append("low_confidence")
        blocks.append(block)
    for rect, inside in tables.items():
        blocks.append(Block(inside, cls="table", origin=origin, keep=True, reasons=["table"], area=_corners(rect)))
    for rect in figures:
        blocks.append(Block([], cls="figure", origin="image", keep=True, area=_corners(rect)))
    if vertical:
        return blocks
    return reading_order(blocks, lambda b: _bounds(_turn(b.polygon, -turn, center)))


def _corners(r) -> list[Point]:
    return [(r[0], r[1]), (r[2], r[1]), (r[2], r[3]), (r[0], r[3])]


def _bounds(points: list[Point]) -> tuple[float, float, float, float]:
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return min(xs), min(ys), max(xs), max(ys)


def _split_at(blocks: list[Block], holes: list[Line]) -> list[Block]:
    """A line that stays as an image splits the paragraph around it, so repainting cannot cover it."""
    for hole in holes:
        out = []
        for b in blocks:
            above = [ln for ln in b.lines if ln.y1 <= (hole.y0 + hole.y1) / 2]
            below = [ln for ln in b.lines if ln.y1 > (hole.y0 + hole.y1) / 2]
            x0, _, x1, _ = b.rect
            if above and below and hole.x0 < x1 and hole.x1 > x0:
                out += [Block(above), Block(below)]
            else:
                out.append(b)
        blocks = out
    return blocks


def _group_vertical(lines: list[Line]) -> list[Block]:
    """Japanese or Chinese set in columns: right to left, neighbouring columns form a paragraph."""
    groups: list[list[Line]] = []
    for ln in sorted(lines, key=lambda l: -l.x1):
        last = groups[-1][-1] if groups else None
        width = ln.x1 - ln.x0
        if last and last.x0 - ln.x1 < 1.5 * width and abs(last.y0 - ln.y0) < 2 * width:
            groups[-1].append(ln)
        else:
            groups.append([ln])
    return [Block(g) for g in groups]


_CAPTION_RE = re.compile(r"^(fig(ure|ura|\.)?|table|tabla|tableau|abb(ildung|\.)?|tab\.|図|表|图)\s*\.?\s*\d", re.I)
_NUMBER_RE = re.compile(r"^[-–—\s]*(\d{1,4}|[ivxlcdm]{1,7})[-–—\s]*$", re.I)
_MATH_RE = re.compile(r"[=+×÷∑∫√≤≥≠±∂∞αβγδθλμπσφω^{}|]")


def _classify(block: Block, flat: Block, page, body: float) -> None:
    text, (_, y0, _, y1) = block.recognized, flat.rect
    height = page.rect.height if block.angle % 180 == 0 else page.rect.width
    y0, y1 = (y - (page.rect.height - height) / 2 for y in (y0, y1))
    if _NUMBER_RE.match(text) and (y1 < 0.1 * height or y0 > 0.88 * height):
        block.cls, block.keep = "page_number", True
        return
    size = statistics.mean(ln.height for ln in flat.lines)
    rows = [ln.text.strip() for ln in flat.lines]
    symbols = len(_MATH_RE.findall(text))
    if len(rows) >= 3 and sum(r.endswith((";", "{", "}")) for r in rows) >= len(rows) / 2:
        block.cls, block.keep = "code", True
        block.reasons.append("code")
    elif symbols >= 2 and symbols > 0.12 * len(text.replace(" ", "")):
        block.cls, block.keep = "formula", True
        block.reasons.append("formula")
    elif _CAPTION_RE.match(text) and len(text) < 300:
        block.cls = "caption"
    elif len(rows) <= 2 and body and size > 1.3 * body and len(text) <= 120:
        block.cls = "heading"
    elif body and size < 0.85 * body and y0 > 0.7 * height:
        block.cls = "note"


def _has_columns(items) -> bool:
    """Two or more columns of running text, not label/value pairs that happen to line up."""
    boxes = [(r, n) for r, n in items if n]
    if len(boxes) < 2:
        return False
    left, right = min(r[0] for r, _ in boxes), max(r[2] for r, _ in boxes)
    narrow = [(r, n) for r, n in boxes if r[2] - r[0] < 0.55 * (right - left)]
    middle, total = (left + right) / 2, sum(n for _, n in boxes)
    sides = [[n for r, n in narrow if ((r[0] + r[2]) / 2 < middle) == first] for first in (True, False)]
    return all(sum(side) > 0.2 * total and max(side, default=0) >= 60 for side in sides)


def reading_order(blocks: list, bounds=lambda b: b.rect, size=lambda b: len(b.recognized or "")) -> list:
    """Top to bottom, taking columns one at a time (recursive cuts along empty gutters)."""
    items = [(bounds(b), b) for b in blocks]
    if not _has_columns([(r, size(b)) for r, b in items]):
        return [b for _, b in sorted(items, key=lambda it: (round(it[0][1] / 4), it[0][0]))]

    def cut(items):
        if len(items) < 2:
            return items
        for axis in (1, 0):
            ordered = sorted(items, key=lambda it: it[0][axis])
            parts, end = [[ordered[0]]], ordered[0][0][axis + 2]
            for it in ordered[1:]:
                if it[0][axis] >= end - (1 if axis == 0 else 2):
                    parts.append([])
                parts[-1].append(it)
                end = max(end, it[0][axis + 2])
            if len(parts) > 1:
                if axis == 1:
                    # Rows that line up as two columns must not be read across.
                    parts = _merge_columns(parts)
                    if len(parts) == 1:
                        continue
                return [it for part in parts for it in cut(part)]
        return sorted(items, key=lambda it: (it[0][1], it[0][0]))

    def _merge_columns(rows):
        out = [rows[0]]
        for row in rows[1:]:
            if _gutter(out[-1] + row) and (_gutter(out[-1]) or _gutter(row)):
                out[-1] = out[-1] + row
            else:
                out.append(row)
        return out

    def _gutter(row) -> bool:
        spans = sorted((r[0], r[2]) for r, _ in row)
        end = spans[0][1]
        for x0, x1 in spans[1:]:
            if x0 > end + 4:
                return True
            end = max(end, x1)
        return False

    return [b for _, b in cut(items)]


def find_graphics(page, lines: list[Line]) -> tuple[dict, list]:
    """Ruled tables and pictures on a page image, as rectangles in points."""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return {}, []
    img, scale, _ = _render(page, 100)
    gray = cv2.cvtColor(np.ascontiguousarray(img), cv2.COLOR_RGB2GRAY)
    h, w = gray.shape
    paper = float(np.percentile(gray, 85))
    dark = (gray < paper - 45).astype(np.uint8)
    run_w, run_h = max(40, w // 12), max(18, h // 45)
    across = cv2.morphologyEx(dark, cv2.MORPH_OPEN, np.ones((1, run_w), np.uint8))
    down = cv2.morphologyEx(dark, cv2.MORPH_OPEN, np.ones((run_h, 1), np.uint8))
    rules = cv2.dilate(across | down, np.ones((3, 3), np.uint8))
    tables: dict = {}
    count, labels, stats, _ = cv2.connectedComponentsWithStats(rules)
    for i in range(1, count):
        x, y, bw, bh, _ = stats[i]
        part = labels[y:y + bh, x:x + bw] == i
        rows = cv2.connectedComponents((across[y:y + bh, x:x + bw] & part).astype(np.uint8))[0] - 1
        cols = cv2.connectedComponents((down[y:y + bh, x:x + bw] & part).astype(np.uint8))[0] - 1
        solid = part.mean() > 0.5
        if rows >= 3 and cols >= 3 and not solid:
            tables[(x * scale, y * scale, (x + bw) * scale, (y + bh) * scale)] = []

    # Pictures: large dense areas that are neither text nor tables.
    rest = dark.copy()
    for box in [ln.rect for ln in lines] + list(tables):
        x0, y0, x1, y1 = (int(v / scale) for v in box)
        rest[max(0, y0 - 2):y1 + 3, max(0, x0 - 2):x1 + 3] = 0
    rest = cv2.morphologyEx(rest, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
    count, _, stats, _ = cv2.connectedComponentsWithStats(rest)
    figures = []
    for x, y, bw, bh, filled in stats[1:count]:
        big = bw * bh > 0.02 * w * h and min(bw, bh) > 50 and filled > 0.15 * bw * bh
        whole = bw * bh > 0.95 * w * h and lines  # a dark scan, not a picture
        if big and not whole:
            figures.append((x * scale, y * scale, (x + bw) * scale, (y + bh) * scale))
    return tables, figures


# Pages below this are covers, illustrations or title cards: lettering that is
# part of the artwork, which repainting would ruin.
MIN_PROSE_LINES = 3
MIN_PROSE_CHARS = 120


def is_prose_page(blocks: list[Block], cjk: bool) -> bool:
    """True when OCR found running text worth translating on this page."""
    lines = sum(len(b.lines) for b in blocks)
    chars = sum(len(b.text(cjk)) for b in blocks)
    min_chars = MIN_PROSE_CHARS // 3 if cjk else MIN_PROSE_CHARS
    return lines >= MIN_PROSE_LINES and chars >= min_chars


def on_plain_paper(page, blocks: list[Block]) -> bool:
    """A mostly blank page with a few words: a chapter opening, not a cover."""
    import numpy as np

    if any(b.cls == "figure" for b in blocks):
        return False
    img, _, _ = _render(page, 50)
    gray = img.mean(axis=2)
    paper = np.median(gray)
    return paper > 170 and float((np.abs(gray - paper) < 14).mean()) > 0.88


# ---- repainting -------------------------------------------------------------------

def _frame(page, rect):
    """Pixels of a thin frame around the box: the paper behind the text."""
    import numpy as np
    import pymupdf

    r = pymupdf.Rect(rect) + (-3, -3, 3, 3)
    r *= page.rotation_matrix
    r &= page.rect
    if r.is_empty:
        return None
    pix = page.get_pixmap(clip=r, dpi=72, colorspace=pymupdf.csRGB)
    a = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
    return np.concatenate([a[0], a[-1], a[:, 0], a[:, -1]])[:, :3] if a.size else None


def background_color(page, rect) -> tuple[float, float, float]:
    """Median colour of a thin frame around the box."""
    import numpy as np

    frame = _frame(page, rect)
    if frame is None:
        return (1, 1, 1)
    return tuple(float(c) / 255 for c in np.median(frame, axis=0))


def _uneven(page, rect) -> bool:
    """A flat rectangle here would leave a visible patch over a picture or a pattern."""
    import numpy as np

    frame = _frame(page, rect)
    if frame is None:
        return False
    away = np.abs(frame.astype(np.int16) - np.median(frame, axis=0)).max(axis=1)
    return float((away > 30).mean()) > 0.25


def repaint_problem(page, block: Block, translated: str, tgt: str) -> str | None:
    """Typeset the translation over the original. Returns why it was left untouched, or None if painted."""
    import pymupdf

    visual_rect = pymupdf.Rect(block.rect)
    rect = visual_rect * page.derotation_matrix
    if _uneven(page, rect):
        return "ocr_background"
    color = background_color(page, rect)
    font_pt = max(5.0, block.line_height * 0.78)
    if block.angle % 180 == 0 and _is_tall(Line(*block.rect, "xx")) and len(block.lines) > 1 and _is_tall(block.lines[0]):
        font_pt = max(5.0, statistics.mean(ln.x1 - ln.x0 for ln in block.lines) * 0.7)  # vertical writing
    family = {"ja": "serif", "zh": "serif"}.get(tgt, "serif")
    css = f"* {{ font-family: {family}; font-size: {font_pt:.1f}pt; line-height: 1.15; margin: 0; }}"
    body = html.escape(translated)
    size = (visual_rect.width, visual_rect.height)
    if block.angle % 180:
        size = size[::-1]
    # Layout first, so a failed fit cannot erase the original lettering.
    with pymupdf.open() as overlay:
        tile = overlay.new_page(width=size[0], height=size[1])
        spare, scale = tile.insert_htmlbox(tile.rect, f'<p lang="{tgt}">{body}</p>', css=css, scale_low=0.55)
        if spare < 0 or font_pt * scale < min(font_pt, 6):
            return "ocr_fit"
        page.draw_rect(rect + (-1, -1, 1, 1), color=None, fill=color, overlay=True)
        page.show_pdf_page(rect, overlay, 0, rotate=(page.rotation - block.angle) % 360, overlay=True)
        return None


def repaint(page, block: Block, translated: str, tgt: str) -> bool:
    return repaint_problem(page, block, translated, tgt) is None
