"""PDF translation.

Digital pages go through BabelDOC, which rebuilds each page from an
intermediate representation so text lands in the original boxes while images,
vector graphics, tables and formulas are untouched. Our book bible is injected
as BabelDOC's system prompt and glossary, so PDFs get the same literary
treatment as EPUBs. Scanned pages are handled afterwards by the OCR path.
"""

import asyncio
import copy
import hashlib
import inspect
import logging
import re
import shutil
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from ..translate import prompts
from ..translate.segments import Segment
from ..store import Store
from . import ocr, page_analysis, pdf_layout
from .page_analysis import PageAnalysis
from .page_analysis import analyze as analyze_page  # noqa: F401  (the shared entry point)

log = logging.getLogger(__name__)

TRANSLATE_STAGE = "Translate Paragraphs"  # BabelDOC stage that calls the model
BABELDOC_LANG = {"zh": "zh-CN", "ja": "ja", "en": "en", "es": "es", "fr": "fr", "de": "de", "it": "it"}


def read_info(path: Path) -> dict:
    """What the book contains. `digital_pages` go through BabelDOC; `scanned_pages` and
    `mixed_pages` need OCR, and mixed ones appear in both routes, for different regions."""
    import pymupdf

    with pymupdf.open(path) as doc:
        from ..translate.segments import estimate_tokens

        kinds: dict[str, list[int]] = {k: [] for k in ("digital", "scanned", "mixed", "illustration", "empty")}
        texts = []
        unreliable = []
        for i, page in enumerate(doc):
            info = page_analysis.inspect(page)
            kinds[info.kind].append(i)
            if info.unreliable:
                unreliable.append(i)
            texts.append("" if info.unreliable else page.get_text("text"))
        ocr_pages = len(kinds["scanned"]) + len(kinds["mixed"])
        tokens = sum(estimate_tokens(t) for t in texts)
        if ocr_pages:  # assume scanned pages are as dense as the digital ones
            digital = len(kinds["digital"])
            dense = sum(estimate_tokens(texts[i]) for i in kinds["digital"]) / digital if digital else 450
            tokens += int(dense * ocr_pages)
        return {"title": _title(doc, path), "pages": doc.page_count, "scanned_pages": kinds["scanned"],
                "mixed_pages": kinds["mixed"], "digital_pages": sorted(kinds["digital"] + kinds["mixed"]),
                "illustration_pages": kinds["illustration"], "empty_pages": kinds["empty"],
                "unreliable_pages": unreliable, "sample": " ".join(texts)[:4000], "language": None,
                "tokens": tokens, "book_type": _book_type(doc, texts)}


_JUNK_TITLE_RE = re.compile(r"^(untitled|sin t[ií]tulo|microsoft word|document\d*$)|\.(pdf|docx?|indd|tex|qxd)$", re.IGNORECASE)
_HEADING_RE = re.compile(r"^(table of contents|contents|tabla de contenidos?|[ií]ndice|sommaire|inhalt|indice|"
                         r"copyright|pr[oó]logo|preface|prefacio|introducci[oó]n|introduction)$", re.IGNORECASE)


def _title(doc, path: Path) -> str:
    """The metadata title if it looks like one, else the largest line on the first page, else the file name."""
    meta = " ".join(((doc.metadata or {}).get("title") or "").split())
    if meta and not _JUNK_TITLE_RE.search(meta):
        return meta
    for page in doc.pages(0, min(doc.page_count, 1)):  # later pages give "Contents" or chapter titles
        spans = [(round(s["size"]), " ".join(s["text"].split()))
                 for b in page.get_text("dict")["blocks"] for line in b.get("lines", []) for s in line["spans"]]
        spans = [(size, text) for size, text in spans if sum(c.isalpha() for c in text) >= 2]
        if not spans:
            continue
        top = max(size for size, _ in spans)
        title = " ".join(text for size, text in spans if size == top)[:120].strip()
        if 2 <= len(title) and top >= 14 and not _HEADING_RE.match(title):
            return title
    stem = re.sub(r"[-_]+", " ", path.stem).strip()
    return stem[:1].upper() + stem[1:] if stem.islower() else stem


def _book_type(doc, texts: list[str]) -> str:
    """Classify from ~30 pages spread through the book, counting text set in code fonts."""
    from ..translate import booktype

    n = doc.page_count
    pages = pdf_layout.spread_pages(n, 30)
    mono = total = 0
    for i in pages:
        for block in doc[i].get_text("dict")["blocks"]:
            for line in block.get("lines", []):
                for span in line["spans"]:
                    k = len(span["text"].strip())
                    total += k
                    if booktype.MONO_FONT_RE.search(span["font"]):
                        mono += k
    return booktype.classify("\n".join(texts[i] for i in pages), mono / max(1, total))


def legacy_routes(path: Path) -> tuple[list[int], list[int]]:
    """(digital, scanned) pages as decided before page analysis existed.

    A book translated then must be rebuilt along the same routes, or its stored
    paragraphs would no longer match.
    """
    import pymupdf

    digital, scanned = [], []
    with pymupdf.open(path) as doc:
        for i, page in enumerate(doc):
            text = page.get_text("text").strip()
            images = page.get_image_info() if len(text) < 25 else []
            bounds = page.rect * page.derotation_matrix
            if images and (not text or any((pymupdf.Rect(m["bbox"]) & bounds).get_area() > bounds.get_area() * 0.5
                                           for m in images)):
                scanned.append(i)
            elif text:
                digital.append(i)
    return digital, scanned


def bible_segments(path: Path, src: str, scans: dict[int, PageAnalysis]) -> list[Segment]:
    """Plain-text segments used only to analyse the book before translation."""
    import pymupdf

    segs: list[Segment] = []
    with pymupdf.open(path) as doc:
        for i, page in enumerate(doc):
            if i in scans:  # native text of a mixed page is part of its analysis
                texts = [b.text(src in ("ja", "zh")) for b in scans[i].blocks if not b.keep]
            else:
                texts = [b[4] for b in page.get_text("blocks") if b[6] == 0]
            for j, t in enumerate(texts):
                t = " ".join(t.split())
                if len(t) > 3:
                    segs.append(Segment(f"p{i}b{j}", i // 15, "para", t))
    return segs


# BabelDOC's own pattern for formula fonts (left untranslated), plus the
# monospace fonts technical books set code in. Only used in technical mode.
CODE_FONT_PATTERN = (
    r"(CM[^RB]|(MS|XY|MT|BL|RM|EU|LA|RS)[A-Z]|LINE|LCIRCLE|TeX-|rsfs|txsy|wasy|stmary|.*Mono|.*Code"
    r"|.*Sym|.*Math|AdvP4C4E74|AdvPSSym|AdvP4C4E59"
    r"|.*Courier|.*Consola|.*Menlo|.*Monaco|.*Inconsolata|.*Lucida ?Console|.*LucidaSansTypewriter"
    r"|.*Typewriter|.*Andale|.*LetterGothic|.*FiraCode|.*Cousine|.*Hack-|.*OCR-?A|.*CMTT|.*SFMono)"
)


def _code_font_pattern(path: Path) -> str | None:
    """CODE_FONT_PATTERN, unless the body text itself is set in such a font.

    Protected fonts are left untranslated, so a book typeset entirely in, say,
    Courier would otherwise come out unchanged.
    """
    import re

    import pymupdf

    code = total = 0
    with pymupdf.open(path) as doc:
        for i in pdf_layout.spread_pages(doc.page_count, 20):
            for block in doc[i].get_text("dict")["blocks"]:
                for line in block.get("lines", []):
                    for span in line["spans"]:
                        k = len(span["text"].strip())
                        total += k
                        if re.match(CODE_FONT_PATTERN, span["font"].split("+")[-1]):
                            code += k
    if total and code / total > 0.5:
        log.info("most text is in a code-like font; not protecting code fonts")
        return None
    return CODE_FONT_PATTERN


def _custom_prompt(src: str, tgt: str, bible: dict | None, book_type: str = "literary") -> str:
    chars = (bible or {}).get("characters", [])[:60]
    terms = (bible or {}).get("terms", [])[:80]
    honor = (bible or {}).get("honorifics", "adapt")
    base = prompts.translator_system(src, tgt, bible, chars, terms, honor, book_type)
    # BabelDOC uses its own markup and output format; drop our marker/format rules.
    return "\n".join(l for l in base.splitlines() if "⟦" not in l and "requested format" not in l)


def _glossary(bible: dict | None, tgt: str):
    from babeldoc.glossary import Glossary, GlossaryEntry

    entries = [
        GlossaryEntry(e["source"], e["target"], BABELDOC_LANG[tgt])
        for e in (bible or {}).get("characters", []) + (bible or {}).get("terms", [])
        if e.get("source") and e.get("target")
    ]
    return [Glossary("folio-bible", entries)] if entries else []


ProgressCb = Callable[..., Awaitable[None]]  # (stage, fraction, current=None, total=None)


def paragraph_key(text: str) -> str:
    """Names a source text, not a place in the book. Only used to find older data and similar passages."""
    return "pdf:" + hashlib.sha1(text.encode()).hexdigest()[:20]


paragraph_id = paragraph_key  # what databases before per-occurrence identity stored as the id


@dataclass(frozen=True)
class Occurrence:
    """One paragraph in one place: the page, what it says and which of its repetitions on that page it is."""
    id: str
    page: int
    place: dict = field(default_factory=dict, compare=False)  # box (unrotated page points), layout label, font size

    @classmethod
    def make(cls, page: int, text: str, nth: int, place: dict | None = None) -> "Occurrence":
        digest = hashlib.sha1(" ".join(text.split()).encode()).hexdigest()[:16]
        return cls(f"pdf2:{page}:{digest}:{nth}", page, place or {})


def number_paragraphs(pages) -> dict[int, Occurrence]:
    """Identify every paragraph of a parsed document, keyed by id(paragraph).

    Repetitions are numbered from the top of the page, so the result does not
    depend on the order in which BabelDOC batches or finishes them.
    """
    out: dict[int, Occurrence] = {}
    for page in pages:
        repeated: dict[str, list] = {}
        for p in page.pdf_paragraph:
            if p.debug_id is not None and p.unicode:
                repeated.setdefault(" ".join(p.unicode.split()), []).append(p)
        for text, group in repeated.items():
            group.sort(key=lambda p: (-round(p.box.y2, 1), round(p.box.x, 1)) if p.box else (0, 0))
            for nth, p in enumerate(group):
                out[id(p)] = Occurrence.make(page.page_number, text, nth, _place(page, p))
    return out


def _place(page, p) -> dict:
    crop, style = page.cropbox.box, p.pdf_style
    place = {"label": p.layout_label, "size": round(style.font_size, 1) if style and style.font_size else None}
    if p.box and p.box.x is not None:
        place["box"] = [round(v, 1) for v in (p.box.x - crop.x, crop.y2 - p.box.y2, p.box.x2 - crop.x, crop.y2 - p.box.y)]
    return place


@dataclass
class ParagraphHooks:
    """Per-run taps into BabelDOC's paragraph translation.

    `record(occurrence, source, translation)` sees every paragraph the model
    translated, so the text can be reviewed and edited later.
    `stored(occurrence, source)` supplies a saved translation instead of calling
    the model. With `replay`, paragraphs without one keep the original text,
    which rebuilds the PDF after edits (or from a half-translated book).
    """
    record: Callable[[Occurrence, str, str], None] | None = None
    stored: Callable[[Occurrence, str], str | None] | None = None
    replay: bool = False
    fatal: Callable[[], BaseException | None] = lambda: None  # an error that must stop the run
    large_batches: bool = False  # for models where every request is slow to start
    occurrences: dict[int, Occurrence] = field(default_factory=dict)


# Keyed by id(TranslationConfig): BabelDOC's classes are patched once, and each
# run (a translation and an export may overlap) finds its own hooks.
_HOOKS: dict[int, ParagraphHooks] = {}
_installed = False


def _install_hooks() -> None:
    global _installed
    if _installed:
        return
    from babeldoc.format.pdf.document_il.midend.il_translator import ILTranslator
    from babeldoc.format.pdf.document_il.midend.il_translator_llm_only import ILTranslatorLLMOnly

    orig_post = ILTranslator.post_translate_paragraph
    orig_single = ILTranslator.translate_paragraph
    orig_batch = ILTranslatorLLMOnly.translate_paragraph
    orig_translate = ILTranslatorLLMOnly.translate
    orig_page = ILTranslatorLLMOnly.process_page
    batch_sig = inspect.signature(orig_batch)

    def translate(self, docs):
        hooks = _HOOKS.get(id(self.translation_config))
        if hooks:  # before anything rewrites paragraph.unicode
            hooks.occurrences = number_paragraphs(docs.page)
        return orig_translate(self, docs)

    def process_page(self, *args, **kwargs):
        hooks = _HOOKS.get(id(self.translation_config))
        if hooks and hooks.large_batches:
            from . import pdf_translator

            return pdf_translator.process_page(self, *args, **kwargs)
        return orig_page(self, *args, **kwargs)

    def post_translate_paragraph(self, paragraph, tracker, translate_input, translated_text):
        hooks = _HOOKS.get(id(self.translation_config))
        use = hooks.occurrences.get(id(paragraph)) if hooks else None
        if use and hooks.record and translate_input is not None and translated_text:
            try:
                hooks.record(use, translate_input.unicode, translated_text)
            except Exception:
                log.exception("could not record a translated paragraph")
        return orig_post(self, paragraph, tracker, translate_input, translated_text)

    def translate_single(self, *args, **kwargs):
        # The fallback for a failed batch: pointless, and costly, when the provider itself refused.
        hooks = _HOOKS.get(id(self.translation_config))
        if hooks and hooks.fatal():
            return None
        return orig_single(self, *args, **kwargs)

    def translate_paragraph(self, *args, **kwargs):
        hooks = _HOOKS.get(id(self.translation_config))
        if hooks and hooks.fatal():
            return None
        if not (hooks and hooks.stored):
            return orig_batch(self, *args, **kwargs)
        bound = batch_sig.bind(self, *args, **kwargs)
        batch = bound.arguments["batch_paragraph"]
        pbar = bound.arguments.get("pbar")
        fonts, xfonts = bound.arguments.get("page_font_map"), bound.arguments.get("xobj_font_map")
        missing = []
        for i, (paragraph, tracker) in enumerate(zip(batch.paragraphs, batch.trackers)):
            before = paragraph.unicode
            text, translate_input = self.il_translator.pre_translate_paragraph(paragraph, tracker, fonts, xfonts)
            use = hooks.occurrences.get(id(paragraph))
            saved = hooks.stored(use, translate_input.unicode) if use and text is not None else None
            if saved:
                orig_post(self.il_translator, paragraph, tracker, translate_input, saved)
            elif text is not None and not hooks.replay:
                paragraph.unicode = before
                missing.append(i)
                continue
            if pbar:
                pbar.advance(1)
        if missing:
            rest = copy.copy(batch)
            for name in ("paragraphs", "pages", "trackers"):
                setattr(rest, name, [getattr(batch, name)[i] for i in missing])
            bound.arguments["batch_paragraph"] = rest
            return orig_batch(*bound.args, **bound.kwargs)

    ILTranslatorLLMOnly.translate = translate
    ILTranslatorLLMOnly.process_page = process_page
    ILTranslator.post_translate_paragraph = post_translate_paragraph
    ILTranslator.translate_paragraph = translate_single
    ILTranslatorLLMOnly.translate_paragraph = translate_paragraph
    _installed = True


async def translate_digital(
    path: Path,
    out_dir: Path,
    work_dir: Path,
    src: str,
    tgt: str,
    bible: dict | None,
    model,  # llama-server's address, another LanguageModel, or None to only replay
    on_progress: ProgressCb,
    should_stop: Callable[[], bool],
    hooks: ParagraphHooks | None = None,
    book_type: str = "literary",
    *,
    pages: list[int],
) -> Path:
    from babeldoc.docvision.doclayout import DocLayoutModel
    from babeldoc.format.pdf import high_level
    from babeldoc.format.pdf.translation_config import TranslationConfig, WatermarkOutputMode
    from babeldoc.translator.translator import OpenAITranslator

    high_level.init()
    _install_hooks()
    pdf_layout.install()
    replaying = bool(hooks and hooks.replay)
    await on_progress("preparing", 0.0)
    layout = await asyncio.to_thread(DocLayoutModel.load_onnx)
    release = lambda: None
    if model is None or isinstance(model, str):
        translator = OpenAITranslator(
            lang_in=BABELDOC_LANG[src], lang_out=BABELDOC_LANG[tgt], model="local",
            # Replays never reach the model, which may not even be loaded.
            base_url=f"{model or 'http://127.0.0.1:9'}/v1", api_key="local", ignore_cache=False,
            # Disable "thinking" on reasoning models, as in our own client.
            send_temperature=True,
        )
        translator.extra_body["chat_template_kwargs"] = {"enable_thinking": False}
        translator.options = {"temperature": 0.2}
    else:
        from .pdf_translator import EngineTranslator

        translator = EngineTranslator(BABELDOC_LANG[src], BABELDOC_LANG[tgt], model, model.identity, asyncio.get_running_loop())
        hooks = hooks or ParagraphHooks()
        hooks.fatal, hooks.large_batches, release = lambda: translator.failure, True, translator.close
    work_dir.mkdir(parents=True, exist_ok=True)
    config = TranslationConfig(
        translator=translator,
        input_file=str(path),
        pages=",".join(str(i + 1) for i in pages),
        lang_in=BABELDOC_LANG[src],
        lang_out=BABELDOC_LANG[tgt],
        doc_layout_model=layout,
        output_dir=str(out_dir),
        working_dir=str(work_dir),
        no_dual=True,
        watermark_output_mode=WatermarkOutputMode.NoWatermark,
        qps=1,
        pool_max_workers=1,  # one local model, one request at a time
        custom_system_prompt=_custom_prompt(src, tgt, bible, book_type),
        formular_font_pattern=await asyncio.to_thread(_code_font_pattern, path) if book_type == "technical" else None,
        glossaries=_glossary(bible, tgt),
        # One more pass over the book, not worth its cost where every request is paid for.
        auto_extract_glossary=bible is None and not replaying and not (hooks and hooks.large_batches),
        use_rich_pbar=False,
        # AIBook already routes pages without usable text to OCR. BabelDOC's
        # visual comparison can also reject valid text layers on mixed PDFs.
        skip_scanned_detection=True,
        min_text_length=2,  # short TOC entries and headings ("ONE", "Index") still get translated
    )
    result = None
    if hooks:
        _HOOKS[id(config)] = hooks
    pdf_layout.BODY_WIDTH[id(config)] = await asyncio.to_thread(pdf_layout.body_width, path)
    try:
        result = await _run_babeldoc(high_level, config, on_progress,
                                     lambda: should_stop() or bool(hooks and hooks.fatal()), release)
    except (Exception, asyncio.CancelledError):
        if hooks and (failure := hooks.fatal()) and not should_stop():
            raise failure from None
        raise
    finally:
        _HOOKS.pop(id(config), None)
        pdf_layout.BODY_WIDTH.pop(id(config), None)
    if hooks and (failure := hooks.fatal()):
        raise failure
    if result is None or not result.mono_pdf_path:
        raise RuntimeError("BabelDOC finished without producing a PDF")
    return Path(result.mono_pdf_path)


async def _run_babeldoc(high_level, config, on_progress: ProgressCb, should_stop: Callable[[], bool],
                        release: Callable[[], None] = lambda: None):
    from babeldoc.progress_monitor import ProgressMonitor

    # Own the worker future so failures are observed and cancellation can wait
    # for BabelDOC to release its files before a retry starts.
    loop = asyncio.get_running_loop()
    events = asyncio.Queue()
    cancel = threading.Event()

    def progress(**event):
        if event["type"].startswith("progress_"):
            loop.call_soon_threadsafe(events.put_nowait, event)

    def run():
        try:
            with ProgressMonitor(high_level.get_translation_stage(config), progress_change_callback=progress,
                                 finish_callback=lambda **_: None, cancel_event=cancel,
                                 report_interval=config.report_interval) as monitor:
                return high_level.do_translate(monitor, config)
        finally:
            loop.call_soon_threadsafe(events.put_nowait, None)

    worker = loop.run_in_executor(None, run)
    try:
        while (event := await events.get()) is not None:
            if should_stop():
                raise asyncio.CancelledError()
            await on_progress(event["stage"], event["overall_progress"] / 100,
                              event["stage_current"], event["stage_total"])
        return await asyncio.shield(worker)
    finally:
        cancel.set()
        release()
        await asyncio.gather(worker, return_exceptions=True)


def scan_blocks(page, src: str) -> list[ocr.Block]:
    """Text to translate from the parts of a page that have no usable text layer."""
    return analyze_page(page, src).readable


def document_id(path: Path) -> str:
    st = path.stat()
    return _document_digest(path, st.st_size, st.st_mtime_ns)


@lru_cache(maxsize=16)
def _document_digest(path: Path, _size: int, _mtime: int) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()[:24]


def page_fingerprint(path: Path, index: int, src: str) -> str:
    return f"{page_analysis.VERSION}|{document_id(path)}|{index}|{ocr.engine_identity(src)}"


def legacy_page(index: int, saved: list, path: Path) -> PageAnalysis:
    """A page recognised by an earlier version: bare lines, without scores or regions."""
    import pymupdf

    with pymupdf.open(path) as doc:
        page = doc[index]
        m, w, h, rotation = page.derotation_matrix, page.rect.width, page.rect.height, page.rotation
    blocks = []
    for i, lines in enumerate(saved):
        block = ocr.Block([ocr.Line(*line) for line in lines])
        block.id = ocr_paragraph_id(index, i, block.recognized)  # its translation is stored under this name
        blocks.append(block)
    return PageAnalysis(index, "scanned" if blocks else "illustration", w, h, rotation, blocks, ["legacy"],
                        to_page=(m.a * w, m.b * w, m.c * h, m.d * h, m.e, m.f), fingerprint="legacy")


async def recognize_page(path: Path, index: int, src: str, store: Store, job_id: str, *,
                         refresh: bool = False, frozen: bool = False) -> PageAnalysis:
    """The stored analysis of a page, or a new one.

    A page recognised with another engine or settings is redone only if nobody
    has worked on it: translations and corrections outlive an engine change.
    `frozen` never runs OCR on a page that already has a usable result.
    """
    import pymupdf

    saved = store.page_analysis(job_id, index)
    current = PageAnalysis.from_dict(saved) if saved else None
    if current is None and (old := store.ocr_page(job_id, index)) is not None:
        current = await asyncio.to_thread(legacy_page, index, old, path)
        store.save_page_analysis(job_id, current.to_dict())
    fingerprint = await asyncio.to_thread(page_fingerprint, path, index, src)
    if current and current.status == "ok" and not refresh:
        used = any(b.human for b in current.blocks) or store.has_translations(job_id, [b.id for b in current.blocks])
        if frozen or used or current.fingerprint == fingerprint:
            return current

    def scan() -> PageAnalysis:
        started = time.monotonic()
        with pymupdf.open(path) as doc:
            page = analyze_page(doc[index], src)
        page.seconds = time.monotonic() - started
        return page

    try:
        page = await asyncio.to_thread(scan)
    except Exception as e:
        log.exception("page %d could not be recognised", index + 1)
        if current and current.status == "ok":
            return current
        # Stored as a failure, never as an empty page: the next run tries again.
        page = PageAnalysis(index, "scanned", 1, 1, status="failed", error=type(e).__name__, reasons=["ocr_failed"])
    if current and current.status == "ok" and page.status == "ok":
        page = page_analysis.carry_over(current, page)
    page.fingerprint = fingerprint
    store.save_page_analysis(job_id, page.to_dict())
    return page


async def translate_scanned_pages(
    pdf_path: Path,
    pages: list[int],
    tgt: str,
    translate: Callable[[int, list[ocr.Block]], Awaitable[list[str | None]]],
    on_progress: ProgressCb,
    should_stop: Callable[[], bool],
    recognize: Callable[[int], Awaitable[PageAnalysis]],
    on_issue: Callable[[str, int, str | None], None] = lambda *_: None,
) -> dict[int, list[tuple]]:
    """OCR, translate and repaint the given pages of `pdf_path` in place. Returns where it painted, by page."""
    import pymupdf

    painted: dict[int, list[tuple]] = {}
    tmp = pdf_path.with_suffix(".ocr.pdf")
    with pymupdf.open(pdf_path) as doc:
        for n, i in enumerate(pages):
            if should_stop():
                raise asyncio.CancelledError()
            await on_progress("ocr", n / len(pages), n + 1, len(pages))
            page = doc[i]
            analysis = await recognize(i)
            if analysis.status == "failed":
                on_issue("ocr_failed", i + 1, None)
                continue
            blocks = analysis.readable
            if not blocks:
                continue
            await on_progress("translate_scan", n / len(pages), n + 1, len(pages))
            translated = await translate(i, blocks)
            if abs(page.rect.width - analysis.width) > 1 or abs(page.rect.height - analysis.height) > 1:
                # The digital route changed the page geometry: painting would land in the wrong place.
                on_issue("mixed_geometry", i + 1, None)
                continue
            for b, t in zip(blocks, translated):
                if t:
                    problem = ocr.repaint_problem(page, b, t, tgt)
                    if problem:
                        on_issue(problem, i + 1, b.id)
                    else:
                        painted.setdefault(i, []).append(b.rect)
        if painted:
            doc.save(tmp, garbage=3, deflate=True)
    if painted:
        tmp.replace(pdf_path)
    await on_progress("ocr", 1.0)
    return painted


def ocr_paragraph_id(page: int, index: int, text: str) -> str:
    """Name given to OCR paragraphs before regions had their own."""
    return f"ocr:{page}:{index}:{hashlib.sha1(text.encode()).hexdigest()[:20]}"
