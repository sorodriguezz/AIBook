"""Rebuilding a book from stored translations, without the model.

Used after editing paragraphs (the output is regenerated in place) and to read
a book before it is finished (a separate "partial" file where untranslated
passages keep the original text).
"""

import asyncio
import logging
import shutil
import tempfile
import time
from pathlib import Path

from . import langs
from .errors import UserError
from .jobs import finish_file_operation, pdf_routes, require_source
from .store import Store

log = logging.getLogger(__name__)


def output_path(job: dict, partial_label: str | None, suffix_as: str | None = None) -> Path:
    """The regular output, or a sibling named with `partial_label` (in the UI's language)."""
    src = Path(job["input_path"])
    out_dir = Path(job["options"].get("output_dir") or src.parent)
    name = langs.LANGUAGES[job["tgt"]].native
    suffix = f" — {partial_label}" if partial_label else ""
    return out_dir / f"{src.stem} ({name}){suffix}{suffix_as or src.suffix}"


class Exporter:
    def __init__(self, store: Store, publish, data_dir: Path, on_job_changed=None) -> None:
        self.store = store
        self.publish = publish
        self.on_job_changed = on_job_changed
        self.data_dir = data_dir
        self.tasks: dict[str, asyncio.Task] = {}

    def busy(self, job_id: str) -> bool:
        task = self.tasks.get(job_id)
        return bool(task and not task.done())

    async def start(self, job: dict, partial_label: str | None, as_epub: bool = False) -> Path:
        """`as_epub` builds a reflowable edition of a PDF, next to the regular output."""
        if self.busy(job["id"]):
            raise UserError("export_running", "this book is already being exported", 409)
        reflow = as_epub and job["format"] == "pdf"
        out = output_path(job, partial_label, ".epub" if reflow else None)
        self.tasks[job["id"]] = asyncio.create_task(self._run(job, out, bool(partial_label), reflow))
        return out

    async def _emit(self, job_id: str, state: str, progress: float, path: Path,
                    error: str | None = None, code: str | None = None, issues: list[dict] | None = None) -> None:
        await self.publish({"type": "export", "job_id": job_id, "state": state, "progress": round(progress, 4),
                            "path": str(path), "error": error, "error_code": code, "at": time.time(),
                            "layout_issues": issues or []})

    async def _run(self, job: dict, out: Path, partial: bool, reflow: bool = False) -> None:
        job_id = job["id"]
        await self._emit(job_id, "running", 0.0, out)
        try:
            require_source(job)
            revision = (self.store.get_job(job_id) or job)["stats"].get("edit_revision", 0)
            translations = self.store.translations(job_id)
            out.parent.mkdir(parents=True, exist_ok=True)
            if reflow:
                issues = await self._write_reflow(job, translations, out)
            elif job["format"] == "epub":
                issues = await finish_file_operation(write_epub, job, translations, out)
            else:
                issues = await self._write_pdf(job, translations, out)
            if reflow and not partial:
                stats = (self.store.get_job(job_id) or job)["stats"]
                self.store.update_job(job_id, stats={**stats, "epub_path": str(out), "epub_revision": revision})
                if self.on_job_changed:
                    await self.on_job_changed(job_id)
            elif not partial:
                stats = (self.store.get_job(job_id) or job)["stats"]
                stats = {**stats, "exported_at": time.time(), "dirty": stats.get("edit_revision", 0) != revision,
                         "layout_issues": issues}
                self.store.update_job(job_id, output_path=str(out), stats=stats)
                if self.on_job_changed:
                    await self.on_job_changed(job_id)
            else:  # remembered so the file can be told apart from the finished book
                stats = (self.store.get_job(job_id) or job)["stats"]
                partials = {**stats.get("partials", {}), str(out): revision}
                self.store.update_job(job_id, stats={**stats, "partials": partials})
                if self.on_job_changed:
                    await self.on_job_changed(job_id)
            await self._emit(job_id, "done", 1.0, out, issues=issues)
        except PermissionError as e:  # Windows: the previous file is open in a reader
            await self._emit(job_id, "failed", 0.0, out, str(e), "export_locked")
        except UserError as e:
            await self._emit(job_id, "failed", 0.0, out, str(e), e.code)
        except Exception as e:
            log.exception("export of %s failed", job_id)
            await self._emit(job_id, "failed", 0.0, out, str(e) or type(e).__name__, "internal")

    async def _write_reflow(self, job: dict, translations: dict[str, str], out: Path) -> list[dict]:
        loop = asyncio.get_running_loop()

        def progress(frac: float, _detail: str) -> None:
            loop.call_soon_threadsafe(asyncio.ensure_future, self._emit(job["id"], "running", min(frac, 0.99), out))

        write = reflow(self.store, job, translations, out, progress)
        return await finish_file_operation(write)

    async def _write_pdf(self, job: dict, translations: dict[str, str], out: Path) -> list[dict]:
        from .formats import layout_check, pdf

        done = [row for row in self.store.segments(job["id"]) if row["seg_id"] in translations]
        has_digital = any(row["seg_id"].startswith(("pdf:", "pdf2:")) for row in done)
        ocr_pages = {row["chapter"] for row in done if row["seg_id"].startswith("ocr:")}
        if not (has_digital or ocr_pages):
            raise UserError("export_no_paragraphs", "no paragraphs recorded for this PDF", 409)
        work = self.data_dir / "export" / job["id"]
        path = Path(job["input_path"])
        info = await asyncio.to_thread(pdf.read_info, path)
        digital, scanned = await pdf_routes(self.store, job, info)

        async def on_progress(stage: str, frac: float, *_):
            await self._emit(job["id"], "running", min(frac, 0.99), out)

        def stored(use: pdf.Occurrence, source: str) -> str | None:
            return self.store.occurrence(job["id"], use.id, use.page, source, pdf.paragraph_key(source),
                                         use.place)

        async def replay_scan(page: int, blocks: list) -> list[str | None]:
            return [translations.get(b.id) for b in blocks]

        issues: list[dict] = []

        def on_issue(code: str, page: int, block: str | None) -> None:
            issues.append({"code": code, "page": page, **({"block": block} if block else {})})

        try:
            with tempfile.TemporaryDirectory(prefix=".aibook-", dir=out.parent) as staging:
                target = Path(staging) / out.name
                if has_digital and digital:
                    produced = await pdf.translate_digital(
                        path, work / "out", work / "tmp", job["src"], job["tgt"], job["bible"], None,
                        on_progress, lambda: False, pdf.ParagraphHooks(stored=stored, replay=True),
                        job["options"].get("book_type", "literary"), pages=digital)
                    self.store.finish_migration(job["id"])
                    shutil.move(produced, target)
                else:
                    shutil.copyfile(path, target)
                previous = job.get("output_path")
                legacy = [i for i in scanned if i not in ocr_pages and i not in digital]
                if legacy and previous and Path(previous).is_file():
                    await asyncio.to_thread(_copy_pages, Path(previous), target, legacy)
                painted = {}
                if ocr_pages:
                    async def recognize(page: int):
                        return await pdf.recognize_page(path, page, job["src"], self.store, job["id"], frozen=True)

                    painted = await pdf.translate_scanned_pages(
                        target, sorted(ocr_pages), job["tgt"], replay_scan, on_progress,
                        lambda: False, recognize, on_issue)
                issues += await finish_file_operation(layout_check.pdf, path, target, digital, lambda: False, painted)
                require_source(job)
                target.replace(out)
                return issues
        finally:
            shutil.rmtree(work, ignore_errors=True)


def reflow(store: Store, job: dict, translations: dict[str, str], out: Path, progress=lambda f, d: None,
           places: dict | None = None):
    """A function that writes the EPUB from the ordered regions and stored translations of a PDF, for a worker thread."""
    import json

    from .formats import convert, epub_check
    from .formats.page_analysis import PageAnalysis

    rows = [r for r in store.segments(job["id"]) if r["kind"] != "legacy" and r["seg_id"] in translations]
    placed: dict[int, list] = {}
    for r in rows:
        place = json.loads(r["extra"] or "{}")
        if r["seg_id"].startswith("pdf2:") and place.get("box"):
            placed.setdefault(r["chapter"], []).append(convert.Placed(
                place["box"], translations[r["seg_id"]], place.get("label") or "", place.get("size"), r["source"]))
        elif r["seg_id"].startswith(("pdf:", "pdf2:")):
            raise UserError("export_needs_pdf", "rebuild the PDF once before making the EPUB", 409)
    analyses = store.page_analyses(job["id"])
    regions = {d["page"]: PageAnalysis.from_dict(d) for d in analyses if d["status"] == "ok"}
    if not (placed or any(r["seg_id"].startswith("ocr:") for r in rows)):
        raise UserError("export_no_paragraphs", "no paragraphs recorded for this PDF", 409)

    def write() -> list[dict]:
        import pymupdf

        with pymupdf.open(job["input_path"]) as doc:  # stored boxes are in unrotated page points
            for n, group in placed.items():
                for p in group:
                    p.rect = tuple(pymupdf.Rect(p.rect) * doc[n].rotation_matrix)
        with tempfile.TemporaryDirectory(prefix=".aibook-", dir=out.parent) as staging:
            target = Path(staging) / out.name
            convert.translated_epub(Path(job["input_path"]), target, job["title"] or out.stem, job["tgt"], placed,
                                    regions.get, lambda b: translations.get(b.id), places=places, on_progress=progress)
            report = epub_check.structure(target)
            if report:
                raise UserError("layout_invalid", f"the EPUB is not valid: {report[0]}", 422)
            require_source(job)
            target.replace(out)
        return [{"code": "ocr_failed", "page": d["page"] + 1} for d in analyses if d["status"] != "ok"]

    return write


def write_epub(job: dict, translations: dict[str, str], out: Path) -> list[dict]:
    from .formats import layout_check
    from .formats.epub import EpubBook

    source = Path(job["input_path"])
    book = EpubBook(source, technical=job["options"].get("book_type") == "technical")
    with book.zip, tempfile.TemporaryDirectory(prefix=".aibook-", dir=out.parent) as staging:
        book.extract()
        protected = book.apply(translations, job["tgt"])
        target = Path(staging) / out.name
        book.write(target)
        layout_check.epub(source, target, {*book.docs, book.opf_path})
        require_source(job)
        target.replace(out)
    return [{"code": "protected_epub", "count": len(protected)}] if protected else []


def _copy_pages(source: Path, target: Path, pages: list[int]) -> None:
    """Scanned pages are translated by OCR, not BabelDOC: carry them over from the last output."""
    import pymupdf

    with pymupdf.open(source) as src, pymupdf.open(target) as dst:
        for i in pages:
            if i < dst.page_count and i < src.page_count:
                dst.delete_page(i)
                dst.insert_pdf(src, from_page=i, to_page=i, start_at=i)
        tmp = target.with_suffix(".pages.pdf")
        dst.save(tmp, garbage=3, deflate=True)
    tmp.replace(target)
