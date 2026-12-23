#!/usr/bin/env python3
"""Measure how much of a page survives PDF → text, with real OCR on annotated synthetic pages.

Every page is generated here (original text), so the expected text and reading
order are known. It goes through `convert.pdf_to_epub_reflow`, the one entry
point old and new versions share, and the text of the EPUB is compared with the
annotation. To compare against another version, point --src at its sources:

    git worktree add /tmp/ref b35a2e8
    uv run --project engine --extra pdf python scripts/ocr_benchmark.py --json new.json
    uv run --project engine --extra pdf python scripts/ocr_benchmark.py --src /tmp/ref/engine/src --json ref.json

These are clean, typeset pages: use the numbers to compare versions, not to
predict accuracy on real scans.
"""

import argparse
import html
import json
import platform
import re
import statistics
import sys
import tempfile
import time
import zipfile
from pathlib import Path

W, H = 420, 595
EN = [
    "The river carried the boat past the last houses of the village, where the lamps were already lit and the dogs "
    "barked at nothing in particular.",
    "Mira counted the bridges as they slid overhead and wondered which of them her father had built before the great "
    "flood of 1874 took the mill.",
    "Nobody in Hollin spoke of that night. They spoke of the weather, of the price of rope, and of the lanterns that "
    "burned whale oil.",
    "By morning the marsh had closed behind them, and the only road left was the one the herons used.",
]
ES = [
    "La niña cruzó el puente de piedra cuando aún era de noche, y el farolero le preguntó adónde iba con tanta prisa.",
    "—A buscar a mi hermano —respondió ella—. Salió en otoño y todavía no ha vuelto del pantano.",
    "El viejo apagó la última lámpara, miró las garzas y pensó que aquel año el invierno llegaría muy pronto.",
]
JA = ["川の流れは静かで、舟は最後の家を過ぎた。", "灯りはもうともり、犬は何もないところに吠えていた。", "彼女は橋を数えながら父のことを考えた。"]
ZH = ["河水带着小船经过村里最后的房子。", "灯已经亮了，狗对着空处叫。", "她数着桥，想起了父亲。"]


def paint(page, texts, rect=(50, 70, 370, 540), size=10.5, font="tiro", gap=8):
    """Typeset paragraphs and return the y where they end."""
    import pymupdf

    x0, y, x1, y1 = rect
    for text in texts:
        box = pymupdf.Rect(x0, y, x1, y1)
        left = page.insert_textbox(box, text, fontsize=size, fontname=font, lineheight=1.3)
        assert left >= 0, "the page is too small for its text"
        y = y1 - left + gap
    return y


def new(doc):
    return doc.new_page(width=W, height=H)


def scan(doc, draw, dpi=150, distort=None, rect=None, page_size=(W, H)):
    """Draw a page, turn it into an image and place that image on a page of `doc`."""
    import cv2
    import numpy as np
    import pymupdf

    with pymupdf.open() as tmp:
        page = new(tmp)
        draw(page)
        pix = page.get_pixmap(dpi=dpi)
    img = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, 3).copy()
    if distort:
        img = distort(img)
    out = doc.new_page(width=page_size[0], height=page_size[1])
    out.insert_image(rect or out.rect, stream=cv2.imencode(".png", img[:, :, ::-1])[1].tobytes())
    return out


def tilt(degrees):
    def apply(img):
        import cv2

        h, w = img.shape[:2]
        m = cv2.getRotationMatrix2D((w / 2, h / 2), degrees, 1)
        return cv2.warpAffine(img, m, (w, h), borderValue=(255, 255, 255))
    return apply


def aged(img):
    """Yellow, faded and noisy."""
    import cv2
    import numpy as np

    rng = np.random.default_rng(7)
    faded = 150 + img.astype(np.float32) * 0.3
    faded *= np.array([1.0, 0.96, 0.85])
    return np.clip(cv2.GaussianBlur(faded + rng.normal(0, 7, img.shape), (3, 3), 0), 0, 255).astype(np.uint8)


def picture(size=(300, 200)):
    import cv2
    import numpy as np

    rng = np.random.default_rng(3)
    small = rng.integers(20, 200, (8, 12, 3), dtype=np.uint8)
    return cv2.imencode(".png", cv2.resize(small, size, interpolation=cv2.INTER_CUBIC))[1].tobytes()


def table(page, y=330):
    import pymupdf

    rows = [("Item", "Price", "Stock"), ("Lantern oil", "3 coppers", "14"), ("Rope", "5 coppers", "9")]
    for r, row in enumerate(rows):
        for c, cell in enumerate(row):
            box = pymupdf.Rect(60 + c * 100, y + r * 24, 160 + c * 100, y + (r + 1) * 24)
            page.draw_rect(box, color=(0, 0, 0), width=0.8)
            page.insert_text((box.x0 + 6, box.y1 - 8), cell, fontsize=10)


def cases():
    """name → (kind of page, language, builder(doc), expected paragraphs)."""
    import numpy as np
    import pymupdf

    columns = [(35, 70, 200, 540), (220, 70, 385, 540)]

    def two_columns(p):
        paint(p, EN[:2], columns[0], 9.5)
        paint(p, EN[2:], columns[1], 9.5)

    def hidden(doc, texts):
        page = scan(doc, lambda p: paint(p, EN))
        y = 70
        for t in texts:
            left = page.insert_textbox(pymupdf.Rect(50, y, 370, 540), t, fontsize=10.5, fontname="tiro",
                                       lineheight=1.3, render_mode=3)
            y = 540 - left + 8

    def header(doc):
        page = scan(doc, lambda p: paint(p, EN))
        page.insert_text((50, 34), "The Lantern of Vaelmoor and other stories", fontsize=8)

    def rotated(turn):
        def build(doc):
            scan(doc, lambda p: paint(p, EN)).set_rotation(turn)
        return build

    def turned(k):
        def build(doc):
            size = (H, W) if k % 2 else (W, H)
            scan(doc, lambda p: paint(p, EN), distort=lambda i: np.ascontiguousarray(np.rot90(i, k)), page_size=size)
        return build

    def cropped(doc):
        page = scan(doc, lambda p: paint(p, EN), rect=pymupdf.Rect(60, 50, 60 + W, 50 + H), page_size=(560, 720))
        page.set_cropbox(pymupdf.Rect(60, 50, 60 + W, 50 + H))

    def with_picture(p):
        y = paint(p, EN[:2])
        p.insert_image(pymupdf.Rect(110, y + 5, 310, y + 145), stream=picture())
        paint(p, EN[2:], (50, y + 160, 370, 580))

    def with_table(p):
        paint(p, EN[:2])
        table(p)
        paint(p, EN[2:3], (50, 430, 370, 580))

    def cover(doc):
        page = new(doc)
        page.insert_image(page.rect, stream=picture((420, 595)))
        page.insert_text((60, 150), "The Lantern of Vaelmoor", fontsize=26, color=(1, 1, 1))
        page.insert_text((60, 185), "A novel in four tides", fontsize=14, color=(1, 1, 1))

    def cjk(texts, font):
        return lambda p: [p.insert_text((50, 90 + i * 24), t, fontsize=13, fontname=font) for i, t in enumerate(texts)]

    return {
        "digital": ("digital", "en", lambda d: paint(new(d), EN), EN),
        "digital_columns": ("digital", "en", lambda d: two_columns(new(d)), EN),
        "digital_picture": ("digital", "en", lambda d: with_picture(new(d)), EN),
        "digital_table": ("digital", "en", lambda d: with_table(new(d)), EN[:3]),
        "cover": ("digital", "en", cover, ["The Lantern of Vaelmoor", "A novel in four tides"]),
        "scan": ("scan", "en", lambda d: scan(d, lambda p: paint(p, EN)), EN),
        "scan_es": ("scan", "es", lambda d: scan(d, lambda p: paint(p, ES)), ES),
        "scan_small": ("scan", "en", lambda d: scan(d, lambda p: paint(p, EN, size=8), dpi=110), EN),
        "scan_aged": ("scan", "en", lambda d: scan(d, lambda p: paint(p, EN), distort=aged), EN),
        "scan_tilted": ("scan", "en", lambda d: scan(d, lambda p: paint(p, EN), distort=tilt(2.5)), EN),
        "scan_columns": ("scan", "en", lambda d: scan(d, two_columns), EN),
        "scan_picture": ("scan", "en", lambda d: scan(d, with_picture), EN),
        "scan_table": ("scan", "en", lambda d: scan(d, with_table), EN[:3]),
        "scan_title": ("scan", "en", lambda d: scan(d, lambda p: p.insert_text((110, 200), "Chapter Seven", fontsize=26)),
                       ["Chapter Seven"]),
        "scan_ja": ("scan_cjk", "ja", lambda d: scan(d, cjk(JA, "japan")), JA),
        "scan_zh": ("scan_cjk", "zh", lambda d: scan(d, cjk(ZH, "china-s")), ZH),
        "rotate_90": ("geometry", "en", rotated(90), EN),
        "rotate_180": ("geometry", "en", rotated(180), EN),
        "rotate_270": ("geometry", "en", rotated(270), EN),
        "sideways": ("geometry", "en", turned(1), EN),
        "upside_down": ("geometry", "en", turned(2), EN),
        "sideways_other": ("geometry", "en", turned(3), EN),
        "cropbox": ("geometry", "en", cropped, EN),
        "mixed_header": ("mixed", "en", header, ["The Lantern of Vaelmoor and other stories", *EN]),
        "hidden_good": ("mixed", "en", lambda d: hidden(d, EN), EN),
        "hidden_bad": ("mixed", "en", lambda d: hidden(d, [t[::-1] for t in EN]), EN),
    }


# ---- scoring ----------------------------------------------------------------------

def distance(a, b) -> int:
    from Levenshtein import distance as fast

    return fast(a, b)


def squash(text: str) -> str:
    return " ".join(text.split())


def score(paragraphs: list[str], found: str, cjk: bool) -> dict:
    """Error rates, plus which paragraphs are missing, repeated or out of order."""
    import difflib

    expected, found = squash(" ".join(paragraphs)), squash(found)
    if cjk:
        expected, found = expected.replace(" ", ""), found.replace(" ", "")
    omitted = repeated = 0
    places = []
    for p in (squash(p) for p in paragraphs):
        n, hits = len(p), []
        for start in range(0, max(1, len(found) - n // 2), max(1, n // 8)):
            part = found[start:start + n]
            if difflib.SequenceMatcher(None, p, part, autojunk=False).quick_ratio() > 0.75:
                r = 1 - distance(p, part) / max(1, n)
                if r > 0.6 and (not hits or start - hits[-1][0] > 0.6 * n):
                    hits.append((start, r))
                elif r > 0.6 and r > hits[-1][1]:
                    hits[-1] = (start, r)
        omitted += not hits
        repeated += max(0, len(hits) - 1)
        if hits:
            places.append(max(hits, key=lambda h: h[1])[0])
    pairs = [(a, b) for i, a in enumerate(places) for b in places[i + 1:]]
    out = {"cer": distance(expected, found) / max(1, len(expected)), "omitted": omitted, "repeated": repeated,
           "regions": len(paragraphs), "order": sum(a < b for a, b in pairs) / len(pairs) if pairs else 1.0}
    if not cjk:
        a, b = expected.split(), found.split()
        out["wer"] = distance(a, b) / max(1, len(a))
    return out


def epub_text(path: Path) -> tuple[str, int]:
    with zipfile.ZipFile(path) as z:
        pages = [z.read(n).decode() for n in sorted(z.namelist()) if n.startswith("OEBPS/text/")]
    body = " ".join(re.search(r"<body>(.*)</body>", p, re.S)[1] for p in pages)
    body = re.sub(r"<table>.*?</table>", " ", body, flags=re.S)  # annotated as a region, not as text
    return html.unescape(re.sub(r"<[^>]+>", " ", body)), body.count("<img")


def percentile(values, q):
    values = sorted(values)
    return values[min(len(values) - 1, round(q * (len(values) - 1)))]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--src", type=Path, help="sources of another version (…/engine/src)")
    ap.add_argument("--only", nargs="*", help="case names")
    ap.add_argument("--repeat", type=int, default=2, help="timed runs per page, after a cold one")
    ap.add_argument("--json", type=Path)
    args = ap.parse_args()
    if args.src:
        sys.path.insert(0, str(args.src))
    import logging

    logging.disable(logging.WARNING)
    from folio_engine.formats import convert, ocr, pdf

    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        for name, (kind, lang, build, expected) in cases().items():
            if args.only and name not in args.only:
                continue
            import pymupdf

            path = Path(tmp) / f"{name}.pdf"
            with pymupdf.open() as doc:
                build(doc)
                doc.set_metadata({"title": "Benchmark"})
                doc.save(path)
            times = []
            for _ in range(args.repeat + 1):
                t0 = time.perf_counter()
                out = convert.pdf_to_epub_reflow(path, Path(tmp) / f"{name}.epub", lang=lang)
                times.append(time.perf_counter() - t0)
            text, images = epub_text(out)
            row = {"case": name, "kind": kind, **score(expected, text, lang in ("ja", "zh")), "images": images,
                   "first": times[0], "times": times[1:]}
            if hasattr(pdf, "analyze_page"):
                with pymupdf.open(path) as doc:
                    page = pdf.analyze_page(doc[0], lang)
                row["blocks"], row["review"] = len(page.blocks), len(page.review)
            rows.append(row)
            print(f"{name:16} cer {row['cer']:.3f}  wer {row.get('wer', float('nan')):.3f}  omitted {row['omitted']}/{row['regions']}"
                  f"  repeated {row['repeated']}  order {row['order']:.2f}  img {images}  {statistics.median(times[1:]):.2f}s"
                  + (f"  review {row['review']}/{row['blocks']}" if "blocks" in row else ""))
    print()
    groups = {}
    for row in rows:
        groups.setdefault(row["kind"], []).append(row)
    for kind, group in groups.items():
        times = [t for r in group for t in r["times"]]
        print(f"{kind:10} n={len(group)}  cer {statistics.mean(r['cer'] for r in group):.3f}"
              f"  omitted {sum(r['omitted'] for r in group)}/{sum(r['regions'] for r in group)}"
              f"  repeated {sum(r['repeated'] for r in group)}"
              f"  order {statistics.mean(r['order'] for r in group):.2f}"
              f"  p50 {percentile(times, .5):.2f}s  p95 {percentile(times, .95):.2f}s")
    import resource  # not on Windows, where the tests import this file for its pages

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 ** 2 if sys.platform == "darwin" else 1024)
    machine = {"platform": platform.platform(), "machine": platform.machine(), "python": platform.python_version(),
               "engine": getattr(ocr, "_weights", lambda: "reference")(), "peak_rss_mb": round(peak)}
    print(machine)
    if args.json:
        args.json.write_text(json.dumps({"machine": machine, "rows": rows}, indent=1))


if __name__ == "__main__":
    main()
