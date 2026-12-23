"""Whole journeys with synthetic books: each step uses what the previous one left on disk.

With AIBOOK_JOURNEY_DIR, the finished books are left there for the simulated
delivery (`cargo test journey` with the same variable).
"""

import asyncio
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("FOLIO_DATA_DIR", tempfile.mkdtemp())
os.environ.setdefault("FOLIO_TOKEN", "test")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from folio_engine import library, reading, review, server  # noqa: E402
from folio_engine.exports import Exporter  # noqa: E402
from folio_engine.formats import epub_check  # noqa: E402
from folio_engine.jobs import EventBus, JobRunner  # noqa: E402
from folio_engine.store import Store  # noqa: E402

from .fake_llm import FakeLLM, mark, to_translate  # noqa: E402
from .make_fixtures import make_epub  # noqa: E402
from .test_cli_providers import fakes  # noqa: E402,F401

posix = pytest.mark.skipif(sys.platform == "win32", reason="the fakes are POSIX scripts")


def deliver(path: Path, name: str) -> None:
    if folder := os.environ.get("AIBOOK_JOURNEY_DIR"):
        shutil.copyfile(path, Path(folder) / name)


def test_mixed_pdf_to_a_kindle_book(tmp_path, monkeypatch):
    """Fix the source, translate here, stop, start again, build the EPUB, look at it and validate it."""
    pymupdf = pytest.importorskip("pymupdf")
    pytest.importorskip("babeldoc")
    from folio_engine.formats import ocr

    from .make_scans import BODY, fake_engine, raster, scan_page
    from .test_pdf_route import ASSETS, PROSE, isolate_babeldoc

    if not os.environ.get("AIBOOK_REQUIRE_PDF") and not any(ASSETS.glob("*.onnx")):
        pytest.skip("BabelDOC layout model not downloaded")
    isolate_babeldoc(monkeypatch)
    monkeypatch.setattr(ocr, "_engine", fake_engine(BODY, [0.97, 0.97, 0.4, 0.97, 0.97], right=360))
    path = tmp_path / "mixed.pdf"
    with pymupdf.open() as doc:
        doc.new_page().insert_textbox(pymupdf.Rect(72, 72, 520, 200), PROSE, fontsize=11)
        scan_page(doc, raster(BODY))
        scan_page(doc, raster(BODY), "A Digital Header Above The Scan")
        doc.save(path)
    original = path.read_bytes()

    store = Store(tmp_path / "db.sqlite")
    draft = review.draft(store, path, "en", "es")
    page = asyncio.run(review.page(store, draft, 1))
    block = next(b for b in page["blocks"] if b["review"])
    asyncio.run(review.correct(store, store.get_job(draft["id"]), 1, "text", block["id"], text="Mira counted 12 bridges before the flood."))
    job = review.adopt(store, draft["id"], {"input_path": str(path), "format": "pdf", "src": "en", "tgt": "es", "quality": "fast", "model_id": "m",
                                            "title": "Mixed", "options": {"model_path": "x.gguf", "output_dir": str(tmp_path)}})

    async def translate(store, stop_at=None):
        loop, runner = asyncio.get_running_loop(), None

        def answer(text):
            if stop_at and stop_at in text:
                loop.call_soon_threadsafe(runner.pause, job["id"])
            return mark(text)

        llm = FakeLLM(answer)
        runner = JobRunner(store, llm, EventBus(), tmp_path)
        runner.start()
        await runner.enqueue(job["id"])
        for _ in range(1200):
            await asyncio.sleep(0.05)
            if (now := store.get_job(job["id"]))["status"] in ("done", "paused", "failed") and runner.current is None:
                break
        runner._worker.cancel()
        llm.close()
        return now, llm.prompts

    now, _ = asyncio.run(translate(store, stop_at="Mira counted"))  # the digital pages are done, the scans are not
    assert now["status"] == "paused", now["error"]
    finished = {r["seg_id"]: r["source"] for r in store.segments(job["id"]) if r["final"] or r["draft"]}
    store.close()

    store = Store(tmp_path / "db.sqlite")  # the app was closed and opened again
    now, prompts = asyncio.run(translate(store))
    assert now["status"] == "done", now["error"]
    # Finished text may come along as context, never to be translated again.
    asked = "".join(text for p in prompts for text in to_translate(p))
    assert finished and "Mira counted" in asked and not any(source in asked for source in finished.values())
    assert path.read_bytes() == original

    about = reading.build(store, now, tmp_path / "data")
    shown = "".join(reading.chapter(job["id"], tmp_path / "data", about["mark"], n) for n in range(len(about["chapters"])))
    assert mark("Mira counted 12 bridges") in shown and mark("quiet street") in shown

    async def export():
        async def publish(_):
            pass

        exporter = Exporter(store, publish, tmp_path)
        out = await exporter.start(store.get_job(job["id"]), None, as_epub=True)
        await exporter.tasks[job["id"]]
        return out

    out = asyncio.run(export())
    report = epub_check.run(out)
    assert report["valid"], report
    deliver(out, "journey-1.epub")


def test_existing_epub_through_the_library(tmp_path):
    """No model anywhere: the book is added and is ready to be sent as it is."""
    book = make_epub(tmp_path / "Bought elsewhere.epub")
    shelf = tmp_path / "library"
    added, = library.import_books([str(book)], shelf)
    found = library.Library(tmp_path / "data").scan(shelf)
    assert [b["path"] for b in found] == [str(added)] and Path(added).read_bytes() == book.read_bytes()
    deliver(Path(added), "journey-2.epub")


def wait_for(client, job_id, states=("done", "paused", "failed")):
    for _ in range(600):
        time.sleep(0.05)
        job = client.get(f"/jobs/{job_id}").json()
        if job["status"] in states and server.state.runner.current is None:
            return job
    raise AssertionError(job)


@posix
@pytest.mark.parametrize("provider", ["codex", "claude", "gemini-api", "gemini"])
def test_provider_from_sample_to_second_opinion(fakes, tmp_path, provider):  # noqa: F811
    path = str(make_epub(tmp_path / "book.epub"))
    model = {"kind": "cli", "provider": provider, "model": "m"}
    settings = {"path": path, "src": "en", "tgt": "es", "quality": "best", "model": model}
    with TestClient(server.app, headers={"x-folio-token": server.TOKEN}) as client:
        def allow(*scopes):
            assert client.post("/consents", json={"path": path, "provider": provider, "scopes": list(scopes)}).status_code == 200

        fakes.script()
        assert client.post("/sample", json=settings).json()["detail"]["code"] == "provider_consent" and not fakes.runs
        allow("sample")
        assert client.post("/sample", json=settings).json()["usage"]["requests"] == len(fakes.runs) > 0

        allow("analysis", "translation", "review")
        fakes.script("ok", "ok", "ok", "quota")
        job = client.post("/jobs", json={**settings, "output_dir": str(tmp_path)}).json()
        now = wait_for(client, job["id"])
        assert (now["status"], now["stats"]["error_code"]) == ("paused", "provider_quota"), now["error"]
        spent = now["stats"]["usage"]["requests"]
        fakes.script()
        assert client.post(f"/jobs/{job['id']}/resume").status_code == 200
        now = wait_for(client, job["id"])
        assert now["status"] == "done", now["error"]
        assert now["stats"]["usage"]["requests"] == spent + len(fakes.runs)

        # One passage lost its number; the rest of the book is not sent for it.
        row = next(r for r in server.state.store.segments(job["id"]) if r["kind"] == "para")
        server.state.store._db.execute("UPDATE segments SET source=?, final=? WHERE job_id=? AND seg_id=?",
                                       ("She counted 14 ships in the harbour.", "Contó 41 barcos en el puerto.", job["id"], row["seg_id"]))
        doubt = next(d for d in client.get(f"/jobs/{job['id']}/doubts").json() if d["seg_id"] == row["seg_id"])
        assert "numbers" in doubt["kinds"]
        fakes.script()
        plan = client.post(f"/jobs/{job['id']}/second-opinion/preview", json={"seg_ids": [row["seg_id"]]}).json()
        ask = {"seg_ids": [row["seg_id"]], "digest": plan["digest"], "model": model}
        assert client.post(f"/jobs/{job['id']}/second-opinion", json=ask).json()["detail"]["code"] == "provider_consent" and not fakes.runs
        allow("second_opinion")
        answered = client.post(f"/jobs/{job['id']}/second-opinion", json=ask).json()
        assert len(fakes.runs) == 1
        assert next(d for d in answered if d["seg_id"] == row["seg_id"])["proposal"]["text"] == mark("She counted 14 ships in the harbour.")
        assert server.state.store.segment(job["id"], row["seg_id"])["final"] == "Contó 41 barcos en el puerto."
        assert client.delete(f"/jobs/{job['id']}").status_code == 200


@posix
def test_a_private_book_never_leaves(fakes, tmp_path):  # noqa: F811
    """Without permission nothing is sent by any door, not even when the local model fails."""
    fakes.script()
    path = str(make_epub(tmp_path / "private.epub"))
    settings = {"path": path, "src": "en", "tgt": "es", "quality": "best", "output_dir": str(tmp_path)}
    with TestClient(server.app, headers={"x-folio-token": server.TOKEN}) as client:
        job = client.post("/jobs", json={**settings, "model": {"kind": "local", "model_path": str(tmp_path / "gone.gguf")}}).json()
        now = wait_for(client, job["id"])
        assert now["status"] == "failed" and now["options"].get("kind", "local") == "local"
        url = f"/jobs/{job['id']}"
        store = server.state.store
        row = next(r for r in store.segments(job["id"]) if r["kind"] == "para") if store.segments(job["id"]) else None
        for provider in ("codex", "claude", "gemini-api", "gemini"):
            model = {"kind": "cli", "provider": provider}
            for method, where, body in (("POST", "/sample", {**settings, "model": model}), ("POST", "/jobs", {**settings, "model": model}),
                                        ("POST", f"{url}/resume", model)):
                r = client.request(method, where, json=body)
                assert (r.status_code, r.json()["detail"]["code"]) == (409, "provider_consent"), (where, r.text)
            if row:
                store.save_final(job["id"], row["seg_id"], "x")
                plan = client.post(f"{url}/second-opinion/preview", json={"seg_ids": [row["seg_id"]]}).json()
                r = client.post(f"{url}/second-opinion", json={"seg_ids": [row["seg_id"]], "digest": plan["digest"], "model": model})
                assert r.json()["detail"]["code"] == "provider_consent"
        assert not fakes.runs
        client.delete(url)
