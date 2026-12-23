"""Looking at a PDF page by page and correcting its *source* text.

Works on any job, including a draft: a job that exists only to hold the pages
reviewed before translating. Pages are recognised one at a time, when opened.
Corrections are saved as they are made, can be undone, and only invalidate the
translations that came from the text that changed.
"""

import asyncio
import copy
from pathlib import Path

from .errors import UserError
from .formats.ocr import Block, Line, join_lines
from .formats.page_analysis import PageAnalysis, assign_ids
from .store import Store

DRAFT = "draft"


def stamp(path: Path) -> str:
    st = path.stat()
    return f"{st.st_size}:{st.st_mtime_ns}"


def draft(store: Store, path: Path, src: str, tgt: str) -> dict:
    """The draft for this file and language, reused so earlier corrections are still there."""
    if not path.is_file():
        raise UserError("file_not_found", "source file not found", 404)
    if path.suffix.lower() != ".pdf":
        raise UserError("unsupported_format", "page review is for PDF files")
    mark = stamp(path)
    for job in store.list_jobs():
        if (job["status"] == DRAFT and job["input_path"] == str(path) and job["src"] == src
                and job["stats"].get("source_stamp") == mark):
            return job
    return store.create_job(input_path=str(path), format="pdf", src=src, tgt=tgt, quality="best", model_id="",
                            status=DRAFT, stats={"source_stamp": mark})


async def overview(store: Store, job: dict) -> dict:
    """Every page with what is known so far. `sample` suggests which ones to look at first."""
    from .formats import page_analysis

    def look() -> list[dict]:
        import pymupdf

        with pymupdf.open(job["input_path"]) as doc:
            out = []
            for page in doc:
                info = page_analysis.inspect(page)
                busy = len(page.get_image_info()) * 2 + min(20, len(page.get_bboxlog()) // 50) + 10 * info.unreliable
                out.append({"page": page.number, "kind": info.kind, "chars": info.native_chars, "busy": busy})
            return out

    pages = job["stats"].get("page_kinds")
    if not pages:
        pages = await asyncio.to_thread(look)
        fresh = store.get_job(job["id"]) or job
        store.update_job(job["id"], stats={**fresh["stats"], "page_kinds": pages})
    known = {a["page"]: PageAnalysis.from_dict(a) for a in store.page_analyses(job["id"])}
    out = []
    for p in pages:
        a = known.get(p["page"])
        needs = p["kind"] in ("scanned", "mixed")
        out.append({"page": p["page"], "kind": a.kind if a and a.status == "ok" else p["kind"], "needs_ocr": needs,
                    "status": a.status if a else ("pending" if needs else "ok"),
                    "review": len(a.review) if a else 0, "reasons": a.reasons if a else []})
    return {"job_id": job["id"], "pages": out, "sample": _sample(pages),
            "partial": any(p["needs_ocr"] and p["status"] == "pending" for p in out),
            "bible_stale": bool(job["stats"].get("bible_stale"))}


def _sample(pages: list[dict]) -> list[int]:
    """One ordinary page, one mixed and one complex, when the book has them."""
    middle = len(pages) / 2
    readable = [p for p in pages if p["kind"] in ("digital", "scanned")]
    chosen = []
    if readable:
        common = max(("digital", "scanned"), key=lambda k: sum(p["kind"] == k for p in readable))
        chosen.append(min((p for p in readable if p["kind"] == common), key=lambda p: (p["busy"] > 6, abs(p["page"] - middle))))
    mixed = [p for p in pages if p["kind"] == "mixed"]
    if mixed:
        chosen.append(min(mixed, key=lambda p: abs(p["page"] - middle)))
    rest = [p for p in pages if p not in chosen and p["kind"] in ("digital", "scanned", "mixed")]
    if rest:
        chosen.append(max(rest, key=lambda p: (p["busy"], p["kind"] != "digital")))
    return sorted(p["page"] for p in chosen)


def public(store: Store, job_id: str, page: PageAnalysis) -> dict:
    data = page.to_dict()
    review = {b.id for b in page.review}
    for b in data["blocks"]:
        b["review"] = b["id"] in review
        b["editable"] = b["origin"] != "native" and b["cls"] != "figure"
    data["undo"] = store.undo_depth(job_id, page.index)
    return data


async def page(store: Store, job: dict, index: int, refresh: bool = False) -> dict:
    from .formats import page_analysis, pdf

    path = Path(job["input_path"])

    def native() -> PageAnalysis | None:
        import pymupdf

        with pymupdf.open(path) as doc:
            if not 0 <= index < doc.page_count:
                raise UserError("page_not_found", "page out of range", 404)
            if not page_analysis.inspect(doc[index]).needs_ocr:
                return page_analysis.analyze(doc[index], job["src"], with_native=True)
        return None

    found = await asyncio.to_thread(native)
    if found is None:
        found = await pdf.recognize_page(path, index, job["src"], store, job["id"], refresh=refresh)
    return public(store, job["id"], found)


def issues(store: Store, job: dict) -> list[dict]:
    """Everything worth a look, in book order: doubtful regions, failed pages and layout warnings."""
    out = []
    for data in store.page_analyses(job["id"]):
        a = PageAnalysis.from_dict(data)
        if a.status == "failed" or {"no_text_found", "invalid_text_layer", "hidden_layer_mismatch"} & set(a.reasons):
            out.append({"page": a.index, "block": None, "reasons": a.reasons, "text": ""})
        out += [{"page": a.index, "block": b.id, "reasons": b.reasons, "text": (b.recognized or "")[:120]} for b in a.review]
    out += [{"page": i["page"] - 1, "block": i.get("block"), "reasons": [i["code"]], "text": ""}
            for i in job["stats"].get("layout_issues") or [] if i.get("page")]
    return sorted(out, key=lambda i: i["page"])


# ---- corrections ------------------------------------------------------------------

def _load(store: Store, job: dict, index: int) -> PageAnalysis:
    data = store.page_analysis(job["id"], index)
    if not data or data["status"] != "ok":
        raise UserError("page_not_ready", "this page has not been recognised", 409)
    return PageAnalysis.from_dict(data)


def _find(page: PageAnalysis, name: str) -> Block:
    block = next((b for b in page.blocks if b.id == name), None)
    if not block:
        raise UserError("region_not_found", "region not found", 404)
    if block.origin == "native" or block.cls == "figure":
        raise UserError("region_locked", "digital text and pictures are not edited here", 409)
    return block


async def correct(store: Store, job: dict, index: int, action: str, block: str | None = None, *,
                  text: str | None = None, blocks: list[str] | None = None, at: int | None = None,
                  to: int | None = None) -> dict:
    page = _load(store, job, index)
    cjk = job["src"] in ("ja", "zh")
    before = {b.id: _meaning(b, cjk) for b in page.blocks}

    if action == "undo":
        previous = store.undo_page(job["id"], index)
        if previous is None:
            raise UserError("nothing_to_undo", "nothing to undo on this page", 409)
        page = PageAnalysis.from_dict(previous)
        _invalidate(store, job, before, page, cjk)
        return public(store, job["id"], page)

    if action == "text":
        b = _find(page, block or "")
        if not (text or "").strip():
            raise UserError("empty_text", "write some text, or keep the original image", 422)
        b.corrected, b.keep, b.human = text.strip(), False, True
    elif action in ("accept", "keep", "use"):
        b = _find(page, block or "")
        if action == "use" and not b.text(cjk).strip():
            raise UserError("empty_text", "there is no text here to translate", 422)
        b.human, b.keep = True, {"accept": b.keep, "keep": True, "use": False}[action]
    elif action == "move":
        b = _find(page, block or "")
        page.blocks.remove(b)
        page.blocks.insert(max(0, min(len(page.blocks), to or 0)), b)
        b.human = True
    elif action == "merge":
        chosen = [b for b in page.blocks if b.id in set(blocks or [])]
        if len(chosen) < 2:
            raise UserError("merge_needs_two", "choose at least two regions", 422)
        for b in chosen:
            _find(page, b.id)
        first = chosen[0]
        whole = join_lines([b.text(cjk) for b in chosen], cjk)
        x0, y0, x1, y1 = zip(*(b.rect for b in chosen))
        box = (min(x0), min(y0), max(x1), max(y1))
        merged = Block([ln for b in chosen for ln in b.lines], id=first.id, cls=first.cls, origin=first.origin,
                       corrected=whole, reasons=[], human=True, angle=first.angle,
                       area=[(box[0], box[1]), (box[2], box[1]), (box[2], box[3]), (box[0], box[3])])
        page.blocks[page.blocks.index(first)] = merged
        page.blocks = [b for b in page.blocks if b is merged or b not in chosen]
    elif action == "split":
        b = _find(page, block or "")
        whole = b.text(cjk)
        if at is None or not whole[:at].strip() or not whole[at:].strip():
            raise UserError("split_position", "place the cursor where the text should be divided", 422)
        page.blocks[page.blocks.index(b):page.blocks.index(b) + 1] = _split(b, whole, at)
    elif action == "retry":
        await _retry(job, page, _find(page, block or ""), index)
    else:
        raise UserError("unknown_action", f"unknown action {action}")

    assign_ids(page)
    store.save_page_analysis(job["id"], page.to_dict(), undoable=True)
    _invalidate(store, job, before, page, cjk)
    return public(store, job["id"], page)


def _split(b: Block, whole: str, at: int) -> list[Block]:
    """Divide the text at the cursor, and the box at the nearest line."""
    lines, share, cut, seen = b.lines, at / len(whole), 1, 0
    total = sum(len(ln.text) for ln in lines) or 1
    for i, ln in enumerate(lines):
        seen += len(ln.text)
        if seen / total >= share - 0.02:
            cut = i + 1
            break
    parts = [lines[:cut], lines[cut:]]
    if not parts[1]:  # one line: divide its box in proportion
        x0, y0, x1, y1 = b.rect
        middle = x0 + (x1 - x0) * share
        parts = [[Line(x0, y0, middle, y1, whole[:at])], [Line(middle, y0, x1, y1, whole[at:])]]
    texts = (whole[:at].strip(), whole[at:].strip())
    return [Block(ls, id=b.id if n == 0 else "", cls=b.cls, origin=b.origin, corrected=t, human=True, angle=b.angle)
            for n, (ls, t) in enumerate(zip(parts, texts))]


async def _retry(job: dict, page: PageAnalysis, b: Block, index: int) -> None:
    from .formats import ocr

    def read():
        import pymupdf

        with pymupdf.open(job["input_path"]) as doc:
            return [ocr.read_clip(doc[index], ln.rect, job["src"], b.angle) for ln in b.lines]

    for ln, better in zip(b.lines, await asyncio.to_thread(read)):
        if better and better[1] >= (ln.score or 0):
            ln.text, ln.score = better
    b.recognized, b.corrected = join_lines([ln.text for ln in b.lines]), None
    b.reasons = [r for r in b.reasons if r not in ("low_confidence", "unreadable")]
    if (b.confidence or 0) < ocr.TRUSTED:
        b.reasons.append("low_confidence")
    elif not b.reasons:
        b.keep = False


def _meaning(b: Block, cjk: bool) -> str | None:
    """What is translated for a block; None when nothing is."""
    return None if b.keep or b.origin == "native" else b.text(cjk)


def _invalidate(store: Store, job: dict, before: dict, page: PageAnalysis, cjk: bool) -> None:
    after = {b.id: _meaning(b, cjk) for b in page.blocks}
    changed = [k for k in before.keys() | after.keys() if before.get(k) != after.get(k)]
    if not changed:
        return
    affected = store.has_translations(job["id"], changed)
    for k in changed:
        store.source_changed(job["id"], k, after.get(k) or "")
    stats = (store.get_job(job["id"]) or job)["stats"]
    stats = {**stats, "edit_revision": stats.get("edit_revision", 0) + 1}
    if job.get("bible"):
        stats["bible_stale"] = True  # it was built from the text as it was
    if affected or job["status"] == "done":
        stats.update(dirty=True, needs_translation=True)
    store.update_job(job["id"], stats=stats)


def adopt(store: Store, draft_id: str, fields: dict) -> dict:
    """Turn a reviewed draft into a real translation, keeping its corrected pages."""
    job = store.get_job(draft_id)
    if not job or job["status"] != DRAFT:
        raise UserError("draft_missing", "the page review was not found", 404)
    if fields["input_path"] != job["input_path"] or fields["src"] != job["src"]:
        raise UserError("draft_mismatch", "the page review belongs to another file or language", 409)
    if stamp(Path(job["input_path"])) != job["stats"].get("source_stamp"):
        raise UserError("input_changed", "source file changed after it was reviewed", 409)
    store.update_job(draft_id, **copy.deepcopy(fields), status="queued")
    return store.get_job(draft_id)
