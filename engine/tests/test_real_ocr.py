"""Real recognition with the weights bundled in the RapidOCR wheel: no network, no simulated scores.

Measured with rapidocr 3.10.0 (PP-OCRv6 small) on typeset pages. If an upgrade
moves these numbers, run scripts/ocr_benchmark.py and compare before changing them.
"""

import importlib.metadata
import sys
from pathlib import Path

import pytest

pymupdf = pytest.importorskip("pymupdf")
pytest.importorskip("rapidocr")

sys.path.insert(0, str(Path(__file__).parents[2] / "scripts"))
from ocr_benchmark import cases, epub_text, score  # noqa: E402

from folio_engine.formats import convert  # noqa: E402

pytestmark = pytest.mark.real_ocr


@pytest.mark.parametrize("name", ["digital_columns", "scan_es", "scan_columns", "scan_table", "scan_title", "scan_ja",
                                  "upside_down", "mixed_header", "hidden_bad"])
def test_annotated_page(tmp_path, name):
    assert importlib.metadata.version("rapidocr") == "3.10.0", "measure again before trusting these limits"
    _, lang, build, expected = cases()[name]
    with pymupdf.open() as doc:
        build(doc)
        doc.save(tmp_path / "in.pdf")
    out = convert.pdf_to_epub_reflow(tmp_path / "in.pdf", tmp_path / "out.epub", lang=lang)
    result = score(expected, epub_text(out)[0], lang == "ja")
    assert result["cer"] <= 0.02 and result["omitted"] == result["repeated"] == 0 and result["order"] == 1, result
