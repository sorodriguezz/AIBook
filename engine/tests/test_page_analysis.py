"""Regions, coordinates, the page cache and repainting. Engine scores are simulated here."""

import asyncio

import pytest

pymupdf = pytest.importorskip("pymupdf")
np = pytest.importorskip("numpy")

from folio_engine.formats import ocr, page_analysis, pdf  # noqa: E402
from folio_engine.formats.ocr import Block, Line  # noqa: E402
from folio_engine.store import SOURCE_CHANGED, Store  # noqa: E402

from .make_fixtures import _png  # noqa: E402
from .make_scans import BODY, LINE, fake_engine, raster, scan_page  # noqa: E402


@pytest.fixture
def scan(tmp_path):
    path = tmp_path / "scan.pdf"
    with pymupdf.open() as doc:
        scan_page(doc, raster(BODY))
        doc.save(path)
    return path


def recognize(path, store, **kw):
    return asyncio.run(pdf.recognize_page(path, 0, "en", store, "j", **kw))


def test_clean_digital_pages_never_reach_ocr(tmp_path, monkeypatch):
    monkeypatch.setattr(ocr, "_engine", lambda _: pytest.fail("no OCR on digital pages"))
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_textbox(pymupdf.Rect(72, 72, 500, 300), " ".join(BODY))
        page.insert_image(pymupdf.Rect(100, 320, 400, 600), stream=_png(64, 64))
        doc.new_page()
        kinds = [page_analysis.analyze(p, "en").kind for p in doc]
    assert kinds == ["digital", "empty"]


def test_unreadable_text_layer_is_replaced_by_ocr(monkeypatch):
    monkeypatch.setattr(ocr, "_engine", fake_engine(BODY, [0.97] * 5, right=360))
    monkeypatch.setattr(page_analysis, "_invalid_ratio", lambda _: 0.6)
    with pymupdf.open() as doc:
        doc.new_page().insert_textbox(pymupdf.Rect(72, 72, 500, 300), " ".join(BODY))
        page = page_analysis.analyze(doc[0], "en")
    assert page.kind == "scanned" and "invalid_text_layer" in page.reasons
    assert "carried the boat" in " ".join(b.recognized for b in page.readable)


def test_analysis_roundtrip_is_normalised_and_versioned(scan, monkeypatch):
    monkeypatch.setattr(ocr, "_engine", fake_engine(BODY, [0.97] * 5, right=360))
    with pymupdf.open(scan) as doc:
        page = page_analysis.analyze(doc[0], "en")
    data = page.to_dict()
    points = [v for b in data["blocks"] for ln in b["lines"] for p in ln["polygon"] for v in p]
    assert data["version"] == page_analysis.VERSION and 0 <= min(points) and max(points) <= 1
    again = page_analysis.PageAnalysis.from_dict(data)
    assert again.blocks[0].id == page.blocks[0].id
    assert again.blocks[0].rect == pytest.approx(page.blocks[0].rect, abs=0.05)
    with pytest.raises(ValueError):
        page_analysis.PageAnalysis.from_dict({**data, "version": 99})


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_stored_coordinates_map_back_to_the_unrotated_page(rotation):
    with pymupdf.open() as doc:
        page = doc.new_page(width=500, height=700)
        page.insert_text((100, 200), "A single digital line of text")
        page.set_cropbox(pymupdf.Rect(40, 60, 480, 660))
        page.set_rotation(rotation)
        analysis = page_analysis.analyze(page, "en", with_native=True)
        data = analysis.to_dict()
        (x0, y0), _, (x1, y1), _ = data["blocks"][0]["polygon"]
        back = pymupdf.Rect((x0, y0), (x1, y1)).normalize() * pymupdf.Matrix(*data["to_page"])
        real = pymupdf.Rect(page.get_text("blocks")[0][:4])
    assert tuple(back) == pytest.approx(tuple(real), abs=0.1)


def test_reading_order_keeps_columns_together_but_not_label_value_rows():
    def block(x, y, text, w=200):
        return Block([Line(x, y, x + w, y + 40, text)])

    prose = "word " * 20
    columns = [block(40, 100, "a " + prose), block(300, 102, "c " + prose), block(40, 200, "b " + prose), block(300, 202, "d " + prose)]
    assert [b.recognized[0] for b in ocr.reading_order(columns)] == ["a", "b", "c", "d"]
    rows = [block(40, 100, "Name", 60), block(300, 100, "Mira", 60), block(40, 200, "Town", 60), block(300, 200, "Hollin", 60)]
    assert [b.recognized for b in ocr.reading_order(rows)] == ["Name", "Mira", "Town", "Hollin"]


def test_failure_is_not_an_empty_page_and_is_tried_again(scan, tmp_path, monkeypatch):
    store = Store(tmp_path / "db.sqlite")
    monkeypatch.setattr(ocr, "ocr_page", lambda *_: (_ for _ in ()).throw(MemoryError()))
    page = recognize(scan, store)
    assert page.status == "failed" and page.error == "MemoryError" and "ocr_failed" in page.reasons
    monkeypatch.undo()
    monkeypatch.setattr(ocr, "_engine", fake_engine(BODY, [0.97] * 5, right=360))
    assert recognize(scan, store).status == "ok"


def test_page_cache_follows_engine_but_keeps_human_work(scan, tmp_path, monkeypatch):
    store = Store(tmp_path / "db.sqlite")
    runs = []
    monkeypatch.setattr(ocr, "_engine", fake_engine(BODY, [0.97] * 5, right=360))
    real = ocr.ocr_page
    monkeypatch.setattr(ocr, "ocr_page", lambda *a: runs.append(1) or real(*a))
    first = recognize(scan, store)
    recognize(scan, store)
    assert len(runs) == 1, "a valid page is not read twice"

    monkeypatch.setattr(ocr, "_weights", lambda: "another engine")
    second = recognize(scan, store)
    assert len(runs) == 2 and second.blocks[0].id == first.blocks[0].id

    # Once translated, a new engine does not throw the page away; asking for it does redo it.
    store.record_paragraph("j", second.blocks[0].id, 0, second.blocks[0].recognized, "Traducción")
    monkeypatch.setattr(ocr, "_weights", lambda: "a third engine")
    recognize(scan, store)
    assert len(runs) == 2
    second.blocks[0].corrected, second.blocks[0].human = "Fixed by hand", True
    store.save_page_analysis("j", second.to_dict())
    redone = recognize(scan, store, refresh=True)
    assert len(runs) == 3 and [b.corrected for b in redone.blocks] == ["Fixed by hand"]


def test_pages_recognised_by_older_versions_keep_their_translations(scan, tmp_path, monkeypatch):
    monkeypatch.setattr(ocr, "_engine", lambda _: pytest.fail("the old result is still valid"))
    store = Store(tmp_path / "db.sqlite")
    store._db.execute("INSERT INTO pdf_ocr_pages VALUES ('j', 0, ?, 0)", ('[[[72, 130, 330, 141, "%s"]]]' % LINE,))
    old_id = pdf.ocr_paragraph_id(0, 0, LINE)
    store.record_paragraph("j", old_id, 0, LINE, "Una línea larga")
    page = recognize(scan, store)
    assert [b.id for b in page.readable] == [old_id] and page.readable[0].text(False) == LINE


def test_correcting_the_source_invalidates_only_what_depends_on_it(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    for name, text in (("ocr:0:a", "Teh"), ("ocr:0:b", "Teh"), ("ocr:0:c", "Fine")):
        store.record_paragraph("j", name, 0, text, "t-" + name)
    store.save_edit("j", "ocr:0:b", "aprobada")
    store.source_changed("j", "ocr:0:a", "The")
    store.source_changed("j", "ocr:0:b", "The")
    rows = {r["seg_id"]: r for r in store.segments("j")}
    assert set(rows) == {"ocr:0:b", "ocr:0:c"}
    assert rows["ocr:0:b"]["final"] == "aprobada" and SOURCE_CHANGED in rows["ocr:0:b"]["flags"]
    assert store.find_segments("j", flagged=True)[1] == 1


def _paint(page, rect, text="Una traducción breve."):
    before = page.get_pixmap(dpi=72).samples
    problem = ocr.repaint_problem(page, Block([Line(*rect, "x" * 20)]), text, "es")
    return problem, page.get_pixmap(dpi=72).samples == before


def test_repaint_leaves_pictures_and_overflowing_text_untouched():
    with pymupdf.open() as doc:
        page = doc.new_page()
        for i in range(0, 600, 12):  # a busy background
            page.draw_rect(pymupdf.Rect(i, 0, i + 6, 400), color=None, fill=(0.1, 0.3, 0.6))
        assert _paint(page, (100, 100, 300, 116)) == ("ocr_background", True)
        assert _paint(page, (100, 600, 160, 612), "Un texto demasiado largo para esta caja. " * 8) == ("ocr_fit", True)
        assert _paint(page, (100, 600, 400, 616)) == (None, False)


def test_repaint_changes_nothing_outside_the_block():
    with pymupdf.open() as doc:
        page = scan_page(doc, raster(BODY))
        before = np.frombuffer(page.get_pixmap(dpi=72).samples, np.uint8).reshape(792, 612, 3).copy()
        assert ocr.repaint(page, Block([Line(72, 131, 360, 142, "x"), Line(72, 147, 360, 158, "x")]), "Hola.", "es")
        after = np.frombuffer(page.get_pixmap(dpi=72).samples, np.uint8).reshape(792, 612, 3)
        changed = np.argwhere(np.abs(before.astype(int) - after).max(axis=2) > 8)
    (y0, x0), (y1, x1) = changed.min(axis=0), changed.max(axis=0)
    assert y0 >= 128 and y1 <= 161 and x0 >= 69 and x1 <= 363
