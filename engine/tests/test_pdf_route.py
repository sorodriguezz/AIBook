"""Whole PDF jobs through the real BabelDOC, with a fake model and simulated or real OCR.

BabelDOC needs its layout model and fonts, about 330 MB:
the first run downloads them. Set AIBOOK_REQUIRE_PDF=1 to fail instead of skip.
"""

import asyncio
import os
import sys
from pathlib import Path

import pytest

pymupdf = pytest.importorskip("pymupdf")
pytest.importorskip("babeldoc")

from folio_engine.exports import Exporter  # noqa: E402
from folio_engine.formats import pdf  # noqa: E402
from folio_engine.jobs import EventBus, JobRunner  # noqa: E402
from folio_engine.store import SHARED_EDIT, Store  # noqa: E402

from .fake_llm import FakeLLM, mark  # noqa: E402
from .make_scans import BODY, raster, scan_page  # noqa: E402

ASSETS = Path.home() / ".cache" / "babeldoc" / "models"
pytestmark = pytest.mark.skipif(not os.environ.get("AIBOOK_REQUIRE_PDF") and not any(ASSETS.glob("*.onnx")),
                                reason="BabelDOC layout model not downloaded")

PROSE = ("The old clerk walked slowly along the quiet street while the evening lamps were being lit one after "
         "another, and nobody greeted him until he reached the corner of the square.")


@pytest.fixture
def llm():
    fake = FakeLLM()
    yield fake
    fake.close()


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    isolate_babeldoc(monkeypatch)


def isolate_babeldoc(monkeypatch):
    """BabelDOC keeps translations in the user's cache: tests neither read nor write it."""
    from babeldoc.translator.cache import TranslationCache

    monkeypatch.setattr(TranslationCache, "get", lambda *_: None)
    monkeypatch.setattr(TranslationCache, "set", lambda *_: None)

    # It subsets fonts and saves in child processes that take seconds to start.
    from babeldoc.format.pdf.document_il.backend import pdf_creater

    class Now:
        def __init__(self, target, args):
            self.exitcode, self._run = None, lambda: target(*args)

        def start(self):
            with monkeypatch.context() as m:
                m.setattr(os, "_exit", sys.exit)  # the child ends itself; here that would end pytest
                try:
                    self._run()
                    self.exitcode = 0
                except SystemExit as e:
                    self.exitcode = e.code or 0

        def is_alive(self):
            return False

    monkeypatch.setattr(pdf_creater, "Process", Now)


def bank_pdf(path):
    """The heading "Bank" once on page 1 and twice on page 2."""
    with pymupdf.open() as doc:
        for spots in ((90,), (90, 400)):
            page = doc.new_page()
            for y in spots:
                page.insert_text((72, y), "Bank", fontsize=20)
                page.insert_textbox(pymupdf.Rect(72, y + 30, 520, y + 130), PROSE, fontsize=11)
        doc.save(path)
    return path


def make_job(store, path, **kw):
    return store.create_job(format="pdf", input_path=str(path), src="en", tgt="es", quality="fast", bible={},
                            model_id="test", options={"model_path": "x.gguf", "output_dir": str(path.parent)}, **kw)


async def run(store, llm, job, tmp_path):
    runner = JobRunner(store, llm, EventBus(), tmp_path)
    runner.current = job["id"]
    await runner._run(store.get_job(job["id"]))
    return store.get_job(job["id"])


async def export(store, job, tmp_path):
    events = []

    async def publish(e):
        events.append(e)

    exporter = Exporter(store, publish, tmp_path)
    out = await exporter.start(store.get_job(job["id"]), None)
    await exporter.tasks[job["id"]]
    assert events[-1]["state"] == "done", events[-1]
    return out, events[-1]


def test_equal_paragraphs_are_edited_and_rebuilt_one_by_one(tmp_path, llm):
    store = Store(tmp_path / "db.sqlite")
    job = make_job(store, bank_pdf(tmp_path / "bank.pdf"))
    asyncio.run(run(store, llm, job, tmp_path))
    rows = [r for r in store.segments(job["id"]) if r["source"] == "Bank"]
    assert sorted(r["chapter"] for r in rows) == [0, 1, 1]
    by_place = {tuple(r["seg_id"].split(":")[1::2]): r["seg_id"] for r in rows}
    for place, text in {("0", "0"): "Banco", ("1", "0"): "Orilla", ("1", "1"): "Banca"}.items():
        store.save_edit(job["id"], by_place[place], text)

    asked = len(llm.prompts)
    out, _ = asyncio.run(export(store, job, tmp_path))
    assert len(llm.prompts) == asked, "rebuilding must not use the model"
    with pymupdf.open(out) as doc:
        assert "Banco" in doc[0].get_text() and "Orilla" not in doc[0].get_text()
        assert doc[1].search_for("Orilla")[0].y0 < 200 < doc[1].search_for("Banca")[0].y0

    # Running the job again (a resume) neither asks for finished paragraphs nor touches the edits.
    asyncio.run(run(store, llm, job, tmp_path))
    assert len(llm.prompts) == asked
    assert store.segment(job["id"], by_place["1", "0"])["final"] == "Orilla"


def test_resume_only_asks_for_missing_paragraphs(tmp_path, llm):
    store = Store(tmp_path / "db.sqlite")
    job = make_job(store, bank_pdf(tmp_path / "bank.pdf"))
    asyncio.run(run(store, llm, job, tmp_path))
    lost = next(r for r in store.segments(job["id"]) if r["source"] == "Bank" and r["chapter"] == 1)
    store._db.execute("DELETE FROM segments WHERE seg_id=?", (lost["seg_id"],))
    llm.prompts.clear()
    asyncio.run(run(store, llm, job, tmp_path))
    # BabelDOC may ask twice for a single word (its own length check), never for the rest.
    assert llm.prompts and all("Bank" in p and "clerk" not in p for p in llm.prompts)
    assert store.segment(job["id"], lost["seg_id"])["draft"] == mark("Bank")


def test_older_database_is_migrated_without_guessing(tmp_path, llm):
    """One shared row for three places: each gets a copy, and the edit is flagged because its place is unknown."""
    store = Store(tmp_path / "db.sqlite")
    job = make_job(store, bank_pdf(tmp_path / "bank.pdf"), status="done")
    store.record_paragraph(job["id"], pdf.paragraph_key("Bank"), 1, "Bank", "Banco")
    store.record_paragraph(job["id"], pdf.paragraph_key(PROSE), 1, PROSE, "Prosa traducida hace tiempo por otra versión.")
    store.save_edit(job["id"], pdf.paragraph_key("Bank"), "Orilla")
    out, _ = asyncio.run(export(store, job, tmp_path))
    with pymupdf.open(out) as doc:
        assert [len(p.search_for("Orilla")) for p in doc] == [1, 2]
    rows, total = store.find_segments(job["id"], query="Bank")
    assert total == 3 and all(SHARED_EDIT in r["flags"] for r in rows)
    assert store.counts(job["id"])["flagged"] == 3
    store.save_edit(job["id"], next(r["seg_id"] for r in rows if r["chapter"] == 0), "Banco")
    out, _ = asyncio.run(export(store, job, tmp_path))
    with pymupdf.open(out) as doc:
        assert len(doc[0].search_for("Banco")) == 1 and len(doc[1].search_for("Orilla")) == 2
    assert store.segment(job["id"], pdf.paragraph_key("Bank"))["final"] == "Orilla"  # the old row is only hidden


def test_mixed_page_is_translated_once_by_each_route(tmp_path, llm):
    src = tmp_path / "mixed.pdf"
    header = "A Digital Header Above The Scan"
    with pymupdf.open() as doc:
        scan_page(doc, raster(BODY, size=12, leading=17), header)
        doc.new_page().insert_textbox(pymupdf.Rect(72, 72, 520, 200), PROSE, fontsize=11)
        doc.save(src)
    store = Store(tmp_path / "db.sqlite")
    job = make_job(store, src)
    done = asyncio.run(run(store, llm, job, tmp_path))
    with pymupdf.open(done["output_path"]) as doc:
        text = " ".join(doc[0].get_text().split())
        assert text.count(mark(header)) == 1 and text.count(mark("carried the boat")) == 1
        assert mark("quiet street") in " ".join(doc[1].get_text().split())
    asked = "".join(llm.prompts)
    assert asked.count(header) == 1 and asked.count("carried the boat") == 1
    ids = [r["seg_id"].split(":")[0] for r in store.segments(job["id"])]
    assert sorted(ids) == ["ocr", "pdf2", "pdf2"]


# ---- through a provider's program ----------------------------------------------

from folio_engine.llm import backends  # noqa: E402

from .test_cli_jobs import NoLocalModel, work  # noqa: E402
from .test_cli_providers import fakes  # noqa: E402, F401

posix = pytest.mark.skipif(sys.platform == "win32", reason="the fakes are POSIX scripts")


def cli_job(store, path, provider="codex", **options):
    store.give_consent(backends.book_stamp(path), provider, ["translation"])
    return store.create_job(format="pdf", input_path=str(path), src="en", tgt="es", quality="fast", bible={}, model_id=f"{provider}:m",
                            options={"kind": "cli", "provider": provider, "model": "m", "output_dir": str(path.parent), **options})


def long_pdf(path, pages=2):
    with pymupdf.open() as doc:
        for n in range(pages):
            page = doc.new_page()
            for i in range(8):
                page.insert_textbox(pymupdf.Rect(72, 60 + i * 80, 520, 130 + i * 80), f"Item {n}-{i}. {PROSE}", fontsize=11)
        doc.save(path)
    return path


@posix
def test_digital_pdf_through_a_provider(tmp_path, fakes):  # noqa: F811
    """Translated in large batches, edited, and rebuilt without asking anyone."""
    fakes.script()
    store = Store(tmp_path / "s.db")
    job = asyncio.run(work(store, cli_job(store, long_pdf(tmp_path / "book.pdf")), tmp_path))
    assert job["status"] == "done", job["error"]
    rows = store.segments(job["id"])
    assert len(rows) >= 16 and all("á" in r["draft"] for r in rows)
    assert len(fakes.runs) <= 6  # BabelDOC alone would make about eleven
    with pymupdf.open(job["output_path"]) as doc:
        assert "clérk" in doc[0].get_text() and "clérk" in doc[1].get_text()
    asked = len(fakes.runs)
    store.save_edit(job["id"], rows[0]["seg_id"], rows[0]["draft"].replace("clérk", "escribano"))
    asyncio.run(export(store, job, tmp_path))
    with pymupdf.open(job["output_path"]) as doc:
        assert "escribano" in doc[0].get_text()
    assert len(fakes.runs) == asked


@posix
def test_digital_pdf_quota_and_resume(tmp_path, fakes):  # noqa: F811
    """The first refusal stops the book: no paragraph-by-paragraph retries, no original kept as a translation."""
    fakes.script("ok", "quota")
    store = Store(tmp_path / "s.db")
    job = asyncio.run(work(store, cli_job(store, long_pdf(tmp_path / "book.pdf", 3)), tmp_path))
    assert (job["status"], job["stats"]["error_code"]) == ("paused", "provider_quota"), job["error"]
    assert len(fakes.runs) == 2 and not list(tmp_path.glob("*Español*"))
    done = {r["seg_id"] for r in store.segments(job["id"])}
    assert done and all("á" in r["draft"] for r in store.segments(job["id"]))
    fakes.script("ok")
    job = asyncio.run(work(store, job, tmp_path))
    assert job["status"] == "done", job["error"]
    sent = "\n".join(r["stdin"].rsplit("[\n  {", 1)[-1] for r in fakes.runs)
    for row in store.segments(job["id"]):
        assert (row["source"].split(".")[0] + "." in sent) != (row["seg_id"] in done), row["source"]


@posix
def test_mixed_pdf_through_a_provider(tmp_path, fakes):  # noqa: F811
    fakes.script()
    path = tmp_path / "mixed.pdf"
    with pymupdf.open() as doc:
        scan_page(doc, raster(BODY, size=12, leading=17), "A Digital Header Above The Scan")
        doc.save(path)
    store = Store(tmp_path / "s.db")
    job = asyncio.run(work(store, cli_job(store, path, "gemini-api"), tmp_path))
    assert job["status"] == "done", job["error"]
    assert job["stats"]["usage"]["requests"] == len(fakes.runs)
    assert {r["seg_id"].split(":")[0] for r in store.segments(job["id"])} == {"ocr", "pdf2"}


@posix
def test_pausing_a_digital_pdf_ends_the_program(tmp_path, fakes):  # noqa: F811
    import time

    from folio_engine.llm.cli import process

    fakes.script("hang")
    store = Store(tmp_path / "s.db")
    job = cli_job(store, long_pdf(tmp_path / "book.pdf"))

    async def scenario():
        runner = JobRunner(store, NoLocalModel(), EventBus(), tmp_path)
        runner.start()
        await runner.enqueue(job["id"])
        while not fakes.runs:
            await asyncio.sleep(0.1)
        started = time.monotonic()
        runner.pause(job["id"])
        while store.get_job(job["id"])["status"] != "paused":
            await asyncio.sleep(0.05)
            assert time.monotonic() - started < 20
        runner._worker.cancel()

    asyncio.run(scenario())
    assert not process._live and "error_code" not in store.get_job(job["id"])["stats"]
