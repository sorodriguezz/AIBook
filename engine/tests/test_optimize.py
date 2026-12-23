"""Lighter copies keep the text and never touch the original."""

import io
from zipfile import ZipFile

import pytest

pymupdf = pytest.importorskip("pymupdf")
np = pytest.importorskip("numpy")
Image = pytest.importorskip("PIL.Image")

from folio_engine.errors import UserError
from folio_engine.formats import optimize


def photo(kind="JPEG", side=2400):
    ramp = np.linspace(0, 255, side)[None, :] * np.ones((side, 1))
    noise = np.random.default_rng(1).normal(0, 12, (side, side))
    data = np.clip(ramp + noise, 0, 255).astype(np.uint8)
    buf = io.BytesIO()
    Image.fromarray(data).convert("RGB").save(buf, kind, **({"quality": 97} if kind == "JPEG" else {}))
    return buf.getvalue()


def test_pdf_copy_is_lighter_and_keeps_its_text(tmp_path):
    src, out = tmp_path / "a.pdf", tmp_path / "b.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_image((50, 50, 350, 350), stream=photo())
        page.insert_text((50, 400), "The text stays as it was.")
        doc.save(src)
    before = src.read_bytes()
    optimize.run(src, out)
    assert src.read_bytes() == before
    assert out.stat().st_size < len(before) / 3
    with pymupdf.open(out) as doc:
        assert "The text stays as it was." in doc[0].get_text()
        assert len(doc[0].get_images()) == 1
    assert optimize.view(out, 0)[1] == "image/png"
    with pytest.raises(UserError):
        optimize.view(out, 1)


def test_epub_copy_changes_only_heavy_pictures(tmp_path):
    src, out = tmp_path / "a.epub", tmp_path / "b.epub"
    small = photo("PNG", 40)
    with ZipFile(src, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("text.xhtml", "<p>Hola</p>" * 50)
        z.writestr("big.jpg", photo())
        z.writestr("small.png", small)
        z.writestr("broken.jpg", b"not a picture")
    optimize.run(src, out)
    with ZipFile(out) as z:
        assert z.namelist()[0] == "mimetype" and z.getinfo("mimetype").compress_type == 0
        assert z.read("text.xhtml").startswith(b"<p>Hola</p>") and z.read("broken.jpg") == b"not a picture"
        with Image.open(io.BytesIO(z.read("big.jpg"))) as im:
            assert im.size == (1600, 1600)
        with Image.open(io.BytesIO(z.read("small.png"))) as im:
            assert im.size == (40, 40)


def test_a_book_that_is_already_light_leaves_no_copy(tmp_path):
    src, out = tmp_path / "a.pdf", tmp_path / "b.pdf"
    with pymupdf.open() as doc:
        doc.new_page().insert_text((50, 50), "Only text")
        doc.save(src, garbage=4, deflate=True, use_objstms=1)
    with pytest.raises(UserError) as e:
        optimize.run(src, out)
    assert e.value.code == "optimize_no_gain" and not out.exists()
