"""Correcting the source text of recognised pages, and the reflowable EPUB built from it."""

import asyncio
import os
import zipfile

import pytest

pymupdf = pytest.importorskip("pymupdf")
pytest.importorskip("numpy")

from folio_engine import review  # noqa: E402
from folio_engine.errors import UserError  # noqa: E402
from folio_engine.exports import Exporter  # noqa: E402
from folio_engine.formats import convert, epub_check, ocr, pdf  # noqa: E402
from folio_engine.store import SOURCE_CHANGED, Store  # noqa: E402

from .make_fixtures import _png, make_epub  # noqa: E402
from .make_scans import BODY, fake_engine, raster, scan_page  # noqa: E402


@pytest.fixture
def book(tmp_path, monkeypatch):
    """Digital page, scan and blank page; the fake engine is unsure about the third line."""
    path = tmp_path / "book.pdf"
    with pymupdf.open() as doc:
        doc.new_page().insert_textbox(pymupdf.Rect(72, 72, 500, 300), " ".join(BODY))
        scan_page(doc, raster(BODY))
        doc.new_page()
        doc.save(path)
    monkeypatch.setattr(ocr, "_engine", fake_engine(BODY, [0.97, 0.97, 0.45, 0.97, 0.97], right=360))
    store = Store(tmp_path / "db.sqlite")
    return store, path


def act(store, job, action, block=None, n=1, **kw):
    return asyncio.run(review.correct(store, store.get_job(job["id"]), n, action, block, **kw))


def open_page(store, job, n=1):
    return asyncio.run(review.page(store, store.get_job(job["id"]), n))


def test_overview_is_cheap_and_draft_survives_restart(book, tmp_path, monkeypatch):
    store, path = book
    monkeypatch.setattr(ocr, "ocr_page", lambda *_: pytest.fail("opening the review must not recognise the book"))
    job = review.draft(store, path, "en", "es")
    seen = asyncio.run(review.overview(store, job))
    assert [p["kind"] for p in seen["pages"]] == ["digital", "scanned", "empty"]
    assert seen["partial"] and 1 in seen["sample"]
    again = Store(tmp_path / "db.sqlite")
    assert review.draft(again, path, "en", "es")["id"] == job["id"]


def test_corrections_undo_and_what_they_invalidate(book):
    store, path = book
    job = review.draft(store, path, "en", "es")
    store.update_job(job["id"], bible={"characters": []})
    job = store.get_job(job["id"])
    page = open_page(store, job)
    (block,) = [b for b in page["blocks"] if b["editable"]]
    assert block["review"] and review.issues(store, job)[0]["block"] == block["id"]
    store.record_paragraph(job["id"], block["id"], 1, block["text"], "Borrador")

    page = act(store, job, "text", block["id"], text="The river carried the boat.")
    fixed = next(b for b in page["blocks"] if b["id"] == block["id"])
    assert fixed["corrected"] and not fixed["review"] and page["undo"] == 1
    assert store.segment(job["id"], block["id"]) is None, "a draft of the old text is discarded"
    stats = store.get_job(job["id"])["stats"]
    assert stats["bible_stale"] and stats["needs_translation"]

    store.record_paragraph(job["id"], block["id"], 1, "The river carried the boat.", "x")
    store.save_edit(job["id"], block["id"], "El río llevaba el bote.")
    page = act(store, job, "undo")
    assert next(b for b in page["blocks"] if b["id"] == block["id"])["corrected"] is None
    row = store.segment(job["id"], block["id"])
    assert row["final"] == "El río llevaba el bote." and SOURCE_CHANGED in row["flags"]
    with pytest.raises(UserError) as e:
        act(store, job, "undo")
    assert e.value.code == "nothing_to_undo"


def test_split_merge_move_keep(book):
    store, path = book
    job = review.draft(store, path, "en", "es")
    block = next(b for b in open_page(store, job)["blocks"] if b["editable"])
    at = block["text"].index("barked")
    parts = [b for b in act(store, job, "split", block["id"], at=at)["blocks"] if b["editable"]]
    assert [p["corrected"][:6] for p in parts] == ["The ri", "barked"] and parts[0]["id"] == block["id"]
    assert parts[0]["polygon"][2][1] <= parts[1]["polygon"][2][1]
    moved = act(store, job, "move", parts[1]["id"], to=0)["blocks"]
    assert moved[0]["id"] == parts[1]["id"]
    act(store, job, "undo")
    whole = [b for b in act(store, job, "merge", blocks=[p["id"] for p in parts])["blocks"] if b["editable"]]
    assert len(whole) == 1 and whole[0]["corrected"].startswith("The river") and "barked" in whole[0]["corrected"]
    act(store, job, "keep", block["id"])
    assert asyncio.run(pdf.recognize_page(path, 1, "en", store, job["id"])).readable == []
    with pytest.raises(UserError):
        act(store, job, "split", block["id"], at=0)


def test_draft_becomes_the_job_with_its_corrections(book):
    store, path = book
    job = review.draft(store, path, "en", "es")
    block = next(b for b in open_page(store, job)["blocks"] if b["editable"])
    act(store, job, "text", block["id"], text="Corrected before translating.")
    fields = {"input_path": str(path), "format": "pdf", "src": "en", "tgt": "fr", "quality": "fast", "model_id": "m",
              "title": "T", "options": {}}
    with pytest.raises(UserError):
        review.adopt(store, job["id"], {**fields, "src": "de"})
    real = review.adopt(store, job["id"], fields)
    assert real["id"] == job["id"] and real["status"] == "queued" and real["tgt"] == "fr"
    page = asyncio.run(pdf.recognize_page(path, 1, "en", store, real["id"]))
    assert [b.text(False) for b in page.readable] == ["Corrected before translating."]


def test_the_sample_uses_the_corrected_text(book, monkeypatch):
    from folio_engine import sample
    from folio_engine.formats.page_analysis import PageAnalysis

    store, path = book
    job = review.draft(store, path, "en", "es")
    block = next(b for b in open_page(store, job)["blocks"] if b["editable"])
    fixed = "A corrected sentence that is long enough to be chosen as a representative passage."
    act(store, job, "text", block["id"], text=fixed)
    reviewed = {a["page"]: PageAnalysis.from_dict(a) for a in store.page_analyses(job["id"])}
    monkeypatch.setattr(ocr, "ocr_page", lambda *_: pytest.fail("a page already read is not read again"))
    segments, kind = sample.passages(path, "en", False, reviewed)
    assert [s.source for s in segments] == [fixed] and kind == "ocr"


def check(path):
    """Official EPUBCheck when present (always in the PDF job of CI), our own check otherwise."""
    if not epub_check.command() and os.environ.get("AIBOOK_REQUIRE_PDF"):
        pytest.fail("EPUBCheck is required here")
    report = epub_check.run(path)
    assert report["valid"], report["messages"][:10]
    if os.environ.get("AIBOOK_REQUIRE_PDF"):
        assert report["tool"] == "epubcheck", report


def test_reflowable_epub_from_stored_translation(book, tmp_path):
    store, path = book
    with pymupdf.open(path) as doc:
        page = doc[0]
        page.insert_text((72, 330), "Visit the museum", fontsize=11)
        page.insert_link({"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(72, 318, 170, 334), "uri": "https://example.org/a?b=1&c=2"})
        page.insert_image(pymupdf.Rect(200, 400, 300, 480), stream=_png(64, 64))
        page.insert_text((72, 520), "4711", fontsize=11)
        doc.saveIncr()
    job = store.create_job(format="pdf", input_path=str(path), src="en", tgt="es", quality="fast", model_id="m", title="Libro",
                           status="done", options={"output_dir": str(tmp_path)})
    place = {"box": [72, 72, 500, 150], "label": "text", "size": 11}
    use = pdf.Occurrence.make(0, " ".join(BODY), 0)
    store.record_paragraph(job["id"], use.id, 0, " ".join(BODY), "El río <style id='1'>llevó</style> el bote & más.", place=place)
    use = pdf.Occurrence.make(0, "Visit the museum", 0)
    store.record_paragraph(job["id"], use.id, 0, "Visit the museum", "Visite el museo.", place={"box": [72, 318, 170, 334], "size": 11})
    scanned = asyncio.run(pdf.recognize_page(path, 1, "en", store, job["id"])).readable
    store.record_paragraph(job["id"], scanned[0].id, 1, scanned[0].recognized, "Texto del escaneo, traducido.")
    events = []

    async def publish(e):
        events.append(e)

    async def run():
        exporter = Exporter(store, publish, tmp_path)
        out = await exporter.start(store.get_job(job["id"]), None, as_epub=True)
        await exporter.tasks[job["id"]]
        return out

    out = asyncio.run(run())
    assert events[-1]["state"] == "done", events[-1]
    assert out.suffix == ".epub" and store.get_job(job["id"])["output_path"] is None
    with zipfile.ZipFile(out) as z:
        text = "".join(z.read(n).decode() for n in z.namelist() if n.startswith("OEBPS/text/"))
        opf = z.read("OEBPS/content.opf").decode()
    assert "El río llevó el bote &amp; más." in text and "Texto del escaneo, traducido." in text
    assert "The river" not in text and "4711" in text  # untranslated leftovers stay
    assert 'href="https://example.org/a?b=1&amp;c=2"' in text and "<img" in text
    assert "<dc:language>es</dc:language>" in opf and "<dc:creator>" not in opf
    check(out)


def test_generated_epubs_are_valid(book, tmp_path):
    from .test_convert import make_pdf

    src = make_pdf(tmp_path / "plain.pdf")
    check(convert.pdf_to_epub_reflow(src, tmp_path / "reflow.epub", lang="en"))
    check(convert.pdf_to_epub_fixed(src, tmp_path / "fixed.epub", dpi=50))
    check(convert.pdf_to_epub_reflow(book[1], tmp_path / "scan.epub", lang="en"))


def test_structure_check_finds_broken_books(tmp_path):
    good = make_epub(tmp_path / "good.epub")
    assert epub_check.structure(good) == []
    bad = tmp_path / "bad.epub"
    with zipfile.ZipFile(good) as old, zipfile.ZipFile(bad, "w") as new:
        for n in old.namelist():
            if n != "OEBPS/images/map.png":
                new.writestr(n, old.read(n))
    assert any("map.png" in p for p in epub_check.structure(bad))
    bad.write_bytes(b"not a zip")
    assert epub_check.structure(bad)
