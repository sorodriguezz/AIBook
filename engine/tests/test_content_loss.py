"""The three ways AIBook used to lose content without saying so."""

import zipfile

import pytest

pymupdf = pytest.importorskip("pymupdf")
pytest.importorskip("numpy")

from folio_engine.formats import convert, ocr, pdf  # noqa: E402
from folio_engine.store import Store  # noqa: E402

from .make_fixtures import _png  # noqa: E402
from .make_scans import BODY, LINE, fake_engine, raster, scan_page  # noqa: E402


@pytest.mark.parametrize("chars", [0, 24, 25, 60])
def test_digital_header_does_not_hide_a_scanned_body(tmp_path, monkeypatch, chars):
    src = tmp_path / "in.pdf"
    header = ("THE LANTERN OF VAELMOOR AND OTHER TALES OF THE SOUTHERN MARSH " * 2)[:chars].strip().ljust(chars, "X")
    with pymupdf.open() as doc:
        scan_page(doc, raster(BODY), header)
        doc.save(src)
    # The engine also "sees" the header, as the real one does on a rendered page.
    seen = ([header] if header else []) + BODY
    monkeypatch.setattr(ocr, "_engine", fake_engine(seen, [0.98] * len(seen), top=33 if header else 130))
    with pymupdf.open(src) as doc:
        assert ocr.is_scanned(doc[0], doc[0].get_text())
        text = " ".join(b.text(False) for b in pdf.scan_blocks(doc[0], "en"))
    assert text.count("carried the boat") == 1
    if header:
        assert header not in text
    out = convert.pdf_to_epub_reflow(src, tmp_path / "out.epub", lang="en")
    chapter = zipfile.ZipFile(out).read("OEBPS/text/ch001.xhtml").decode()
    assert chapter.count("carried the boat") == 1


def test_cover_with_title_and_illustration_is_kept(tmp_path, monkeypatch):
    src = tmp_path / "in.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_image(page.rect, stream=_png(60, 80, (40, 90, 160)))
        page.insert_text((90, 200), "The Lantern of Vaelmoor, a novel", fontsize=26)
        doc.save(src)
    monkeypatch.setattr(ocr, "_engine", lambda _: pytest.fail("a plain illustration needs no OCR"))
    info = pdf.read_info(src)
    assert info["digital_pages"] == [0] and info["scanned_pages"] == [] and info["mixed_pages"] == []
    out = convert.pdf_to_epub_reflow(src, tmp_path / "out.epub", lang="en")
    with zipfile.ZipFile(out) as z:
        assert "The Lantern of Vaelmoor, a novel" in z.read("OEBPS/text/ch001.xhtml").decode()
        assert any(n.startswith("OEBPS/images/i") for n in z.namelist())


@pytest.mark.parametrize("scores", [(0.98, 0.98, 0.98), (0.98, 0.49, 0.98), (0.98, 0.1, 0.98)])
def test_one_doubtful_line_does_not_drop_its_paragraph(tmp_path, monkeypatch, scores):
    src = tmp_path / "in.pdf"
    lines = [LINE.replace("long", word) for word in ("first", "vague", "third")]
    with pymupdf.open() as doc:
        scan_page(doc, raster(lines))
        doc.save(src)
    monkeypatch.setattr(ocr, "_engine", fake_engine(lines, scores))
    with pymupdf.open(src) as doc:
        page = pdf.analyze_page(doc[0], "en")
    text = " ".join(b.text(False) for b in page.blocks)
    assert "first" in text and "third" in text
    if min(scores) < 0.5:
        assert page.review, "a doubtful line must be reported"
    out = convert.pdf_to_epub_reflow(src, tmp_path / "out.epub", lang="en")
    chapter = zipfile.ZipFile(out).read("OEBPS/text/ch001.xhtml").decode()
    assert "first" in chapter and "third" in chapter
    assert "vague" in chapter or "<img" in chapter  # recovered, or kept as a clipping


def test_two_uses_of_a_word_keep_their_own_edit(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    uses = [pdf.Occurrence.make(1, "Bank", 0), pdf.Occurrence.make(5, "Bank", 0), pdf.Occurrence.make(5, "Bank", 1)]
    for use, text in zip(uses, ("Banco", "Orilla", "Banca")):
        store.record_paragraph("j", use.id, use.page, "Bank", text)
    store.save_edit("j", uses[1].id, "La orilla")
    store.record_paragraph("j", uses[1].id, 5, "Bank", "Banco")  # a resumed run
    assert [(r["chapter"], r["final"] or r["draft"]) for r in store.segments("j")] == [
        (1, "Banco"), (5, "La orilla"), (5, "Banca")]
