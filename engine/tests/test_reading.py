"""The reading preview: what the EPUB will look like, shown without running or loading anything."""

import asyncio
import re
import zipfile

import pytest

from folio_engine import editing, reading
from folio_engine.errors import UserError
from folio_engine.store import Store

from .make_fixtures import _png, make_epub

HEAD = '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xmlns:xlink="http://www.w3.org/1999/xlink" lang="es">'
ONE = HEAD + """<head><title>1</title><link rel="stylesheet" href="s.css"/><link rel="stylesheet" href="https://evil.example/r.css"/>
<style>@import url(https://evil.example/i.css); p { color: red; background: url(https://evil.example/b.png) } h1 { margin: 1em }</style>
<script>steal()</script><meta http-equiv="refresh" content="0;url=https://evil.example/m"/><base href="https://evil.example/"/></head>
<body onload="steal()"><h1 id="top">Uno</h1><script src="https://evil.example/x.js">x</script> queda
<p onclick="steal()" style="color: blue; background: url('https://evil.example/p.png')">Hola<a epub:type="noteref" href="#n1">1</a> y <a href="#n9">2</a>.</p>
<p><a href="two.xhtml#here">sigue</a> <a href="gone.xhtml">roto</a> <a href="https://evil.example/?q=1">fuera</a> <a href="javascript:steal()">js</a> H<sup>2</sup></p>
<img src="https://evil.example/t.gif" srcset="https://evil.example/2x.gif 2x" alt="remota"/><img src="p.png" onerror="steal()" alt="local"/>
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1"><script>steal()</script><image xlink:href="p.png"/><a xlink:href="javascript:steal()"><rect width="1"/></a>
<foreignObject><p>oculto</p></foreignObject></svg>
<iframe src="https://evil.example/f"></iframe><form action="https://evil.example/s"><input name="q"/></form><object data="https://evil.example/o"/>
<video src="https://evil.example/v.mp4"/><custom-tag onfocus="steal()">raro</custom-tag>
<aside id="n1"><p><a href="#top">1</a> La nota.</p></aside></body></html>"""
TWO = HEAD + """<head><title>2</title></head><body><h2 id="here">Dos</h2><table><tr>""" + "".join(f"<td>{i}</td>" for i in range(7)) + "</tr></table></body></html>"


@pytest.fixture
def hostile(tmp_path):
    path = tmp_path / "h.epub"
    items = {"one.xhtml": ONE, "two.xhtml": TWO, "blank.xhtml": HEAD + "<head><title>3</title></head><body><p> </p></body></html>",
             "nav.xhtml": HEAD + '<head><title>n</title></head><body><nav epub:type="toc"><ol><li><a href="one.xhtml">El uno</a></li>'
                                 '<li><a href="two.xhtml#nowhere">Perdido</a></li></ol></nav></body></html>'}
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="O/b.opf"/></rootfiles></container>')
        z.writestr("O/b.opf", '<package xmlns="http://www.idpf.org/2007/opf"><manifest>' + "".join(
            f'<item id="{n[:3]}" href="{n}" media-type="application/xhtml+xml"{" properties=" + chr(34) + "nav" + chr(34) if n == "nav.xhtml" else ""}/>' for n in items)
            + '</manifest><spine><itemref idref="one"/><itemref idref="two"/><itemref idref="bla"/></spine></package>')
        for n, text in items.items():
            z.writestr(f"O/{n}", text)
        z.writestr("O/s.css", "p { font-size: 1em } /* </style><script>steal()</script> */ .x { behavior: url(#x) } </style>")
        z.writestr("O/p.png", _png(4, 4))
    return path


def test_the_book_is_inert(hostile):
    with reading.Book(hostile) as b:
        html = b.html(0)
    assert "evil.example" not in html.replace('data-link="web"', "")
    assert not re.search(r"steal|<script|onload|onclick|onerror|onfocus|javascript:|<iframe|<form|<input|<object|<video|http-equiv=\"refresh|<base|srcset|@import|url\(", html, re.I)
    assert html.count("</style>") == 1 and "default-src 'none'" in html
    # What the person reads is still there, including text next to what was removed.
    for kept in ("Uno", "queda", "Hola", "La nota.", "raro", "remota", "margin: 1em", "font-size: 1em", "color: blue"):
        assert kept in html, kept
    assert html.count("data:image/png;base64,") == 2 and 'href="#n1"' in html
    assert re.search(r'<h1 id="top" data-n="0">', html)


def test_what_a_reader_could_stumble_on(hostile):
    with reading.Book(hostile) as b:
        checks, chapters = b.checks(), b.chapters()
    assert [c["title"] for c in chapters] == ["El uno", "Perdido", ""]
    assert checks["chapters"] == {"count": 3, "toc": 2, "broken": ["Perdido"], "blank": [2]}
    assert checks["tables"] == {"count": 1, "wide": [{"chapter": 1, "columns": 7}]}
    assert checks["notes"] == {"linked": 1, "broken": [{"chapter": 0, "text": "2"}], "no_return": 0, "loose": 1}
    assert checks["links"] == {"internal": 3, "external": 2, "broken": [{"chapter": 0, "text": "roto"}]}


def test_epub_job_before_it_is_finished(tmp_path):
    from folio_engine.formats.epub import EpubBook

    store = Store(tmp_path / "db.sqlite")
    path = make_epub(tmp_path / "in.epub")
    original = path.read_bytes()
    job = store.create_job(input_path=str(path), format="epub", title="T", src="en", tgt="es", quality="fast", model_id="m", options={"output_dir": str(tmp_path)})
    segs = EpubBook(path).extract()
    store.add_segments(job["id"], segs)
    para = next(s for s in segs if s.kind == "para" and "⟦" not in s.source)
    store.save_final(job["id"], para.id, "Traducido.")
    data = tmp_path / "data"
    about = reading.build(store, job, data)
    assert about["places"] is None and about["chapters"]
    assert any("Traducido." in reading.chapter(job["id"], data, about["mark"], n) for n in range(len(about["chapters"])))
    made = next((data / "preview" / job["id"]).glob("*.epub")).stat().st_mtime_ns
    assert reading.build(store, job, data) == about  # nothing changed: not built again
    assert next((data / "preview" / job["id"]).glob("*.epub")).stat().st_mtime_ns == made
    editing.save(store, job, para.id, "Corregido.")
    again = reading.build(store, job, data)
    assert again["mark"] != about["mark"]
    assert any("Corregido." in reading.chapter(job["id"], data, again["mark"], n) for n in range(len(again["chapters"])))
    for bad in (about["mark"], "../../etc/passwd", ""):
        with pytest.raises(UserError):
            reading.chapter(job["id"], data, bad, 0)
    assert path.read_bytes() == original and len(list(tmp_path.glob("*.epub"))) == 1  # nothing written next to the book
    reading.forget(job["id"], data)
    assert not (data / "preview" / job["id"]).exists()


def test_each_page_of_the_pdf_has_its_place(tmp_path, monkeypatch):
    pymupdf = pytest.importorskip("pymupdf")
    pytest.importorskip("numpy")
    from folio_engine.formats import ocr, pdf

    from .make_scans import BODY, fake_engine, raster, scan_page

    path = tmp_path / "book.pdf"
    with pymupdf.open() as doc:
        doc.new_page().insert_textbox(pymupdf.Rect(72, 72, 500, 300), " ".join(BODY))
        scan_page(doc, raster(BODY))
        doc.new_page()
        doc.new_page().insert_textbox(pymupdf.Rect(72, 72, 500, 300), "The last page stays as it was.")
        doc.save(path)
    monkeypatch.setattr(ocr, "_engine", fake_engine(BODY, [0.97] * 5, right=360))
    store = Store(tmp_path / "db.sqlite")
    job = store.create_job(format="pdf", input_path=str(path), src="en", tgt="es", quality="fast", model_id="m", title="Libro", options={})
    (block,) = asyncio.run(pdf.recognize_page(path, 1, "en", store, job["id"])).readable
    store.record_paragraph(job["id"], block.id, 1, block.recognized, "Texto del escaneo.")
    about = reading.build(store, job, tmp_path)
    assert about["pages"] == 4 and set(about["places"]) == {"0", "1", "3"}  # the blank page has nothing to show
    html = reading.chapter(job["id"], tmp_path, about["mark"], about["places"]["1"][0])
    at = about["places"]["1"][1]
    assert re.search(rf'data-n="{at}">Texto del escaneo\.', html), html[-600:]
    assert re.search(rf'data-n="{about["places"]["3"][1]}">The last page', html)


def test_a_note_number_is_kept_apart_from_its_word(tmp_path):
    from folio_engine.formats.convert import _span_html

    assert _span_html({"text": "12", "flags": 1, "font": "Times"}) == "<sup>12</sup>"
