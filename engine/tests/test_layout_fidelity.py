"""The faithful PDF is compared with the original, independently from what painted it."""

import pytest

pymupdf = pytest.importorskip("pymupdf")

from folio_engine.formats import layout_check

LONG = "This sentence is long enough to be recognised as a passage of the book."


def scan(path, dark=None, text=None):
    doc = pymupdf.open()
    page = doc.new_page(width=400, height=600)
    page.draw_rect((40, 40, 360, 120), color=None, fill=(0, 0, 0))
    if dark:
        page.draw_rect(dark, color=None, fill=(0, 0, 0))
    for y in text or []:
        page.insert_text((40, y), LONG, fontsize=9)
    doc.save(path)
    return path


def codes(source, target, **kw):
    return [i["code"] for i in layout_check.pdf(source, target, [], lambda: False, **kw)]


def test_changes_outside_the_repainted_regions_are_reported(tmp_path):
    source = scan(tmp_path / "a.pdf")
    target = scan(tmp_path / "b.pdf", dark=(40, 300, 360, 400))
    assert codes(source, target, painted={0: [(40, 300, 360, 400)]}) == []
    assert codes(source, target, painted={0: [(40, 300, 360, 340)]}) == ["outside_change"]


def test_text_repeated_only_in_the_output_is_reported(tmp_path):
    once, twice = scan(tmp_path / "a.pdf", text=[200]), scan(tmp_path / "b.pdf", text=[200, 400])
    assert codes(once, twice) == ["duplicate_text"]
    assert codes(twice, twice) == [] == codes(once, once)
