"""HTTP + WebSocket API consumed by the Tauri app."""

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Discriminator, Field, Tag

from . import benchmark, editing, glossary, jobs, langs, reading, review, sample, second_opinion
from .exports import Exporter
from .conversions import Conversions
from .library import Library, import_books
from .errors import UserError
from .formats import epub_check, optimize
from .formats.page_analysis import PageAnalysis
from .llm import backends
from .llm.cli import client as cli
from .llm.cli import process as cli_process
from .llm.cli.adapters import ADAPTERS, MODEL_RE
from .llm.server_manager import LlamaServerManager, ServerConfig
from .store import Store

log = logging.getLogger(__name__)

TOKEN = os.environ.get("FOLIO_TOKEN", "")
# Free the model's memory after this long without use (and no queued work).
IDLE_UNLOAD_SECONDS = float(os.environ.get("FOLIO_IDLE_UNLOAD", "300"))
DATA_DIR = Path(os.environ.get("FOLIO_DATA_DIR", Path.home() / ".folio"))


class State:
    store: Store
    llm: LlamaServerManager
    bus: jobs.EventBus
    runner: jobs.JobRunner
    library: Library
    conversions: Conversions
    exporter: Exporter
    sampling: bool = False
    previewing: asyncio.Lock  # one book is laid out at a time


state = State()


@asynccontextmanager
async def lifespan(app: FastAPI):
    state.store = Store(DATA_DIR / "folio.db")
    state.previewing = asyncio.Lock()
    state.llm = LlamaServerManager()
    state.bus = jobs.EventBus()
    state.runner = jobs.JobRunner(state.store, state.llm, state.bus, DATA_DIR)
    state.runner.start()
    state.library = Library(DATA_DIR)
    state.conversions = Conversions(DATA_DIR, state.bus.publish)
    state.conversions.start()
    state.exporter = Exporter(state.store, state.bus.publish, DATA_DIR, state.runner.publish_job)
    watchdog = asyncio.create_task(_exit_with_parent())
    unloader = asyncio.create_task(_unload_when_idle())
    yield
    watchdog.cancel()
    unloader.cancel()
    cli_process.kill_all()
    await state.llm.stop()


def _llm_busy() -> bool:
    # BabelDOC talks to llama-server directly, so a running job counts as busy
    # even between our own tracked requests.
    return state.sampling or bool(state.runner.current) or not state.runner.queue.empty() or state.llm.active_requests > 0


async def _unload_when_idle() -> None:
    while True:
        await asyncio.sleep(15)
        if state.llm.running and not _llm_busy() and state.llm.idle_seconds() >= IDLE_UNLOAD_SECONDS:
            log.info("model idle for %.0fs; freeing its memory", state.llm.idle_seconds())
            await state.llm.stop()
            await state.bus.publish({"type": "llm", **_llm_status()})


def _llm_status() -> dict:
    llm = state.llm
    cfg = llm.config
    idle = llm.idle_seconds() if llm.running else 0
    return {
        "running": llm.running,
        "model_path": cfg.model_path if cfg and llm.running else None,
        "ctx_size": cfg.ctx_size if cfg and llm.running else None,
        "busy": _llm_busy(),
        "idle_seconds": round(idle),
        "unload_in": None if not llm.running or _llm_busy() else max(0, round(IDLE_UNLOAD_SECONDS - idle)),
    }


async def _exit_with_parent() -> None:
    """Exit (stopping llama-server) if the app that launched us disappears.

    Covers crashes and force-quits, where the app never gets to ask us to stop.
    """
    parent = int(os.environ.get("FOLIO_PARENT_PID", "0"))
    if not parent:
        return
    while True:
        await asyncio.sleep(2)
        if not _pid_alive(parent):
            log.warning("parent process %d is gone; shutting down", parent)
            cli_process.kill_all()
            await state.llm.stop()
            os._exit(0)


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes

        SYNCHRONIZE, WAIT_TIMEOUT = 0x00100000, 0x102
        handle = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE, False, pid)
        if not handle:
            return False
        try:
            return ctypes.windll.kernel32.WaitForSingleObject(handle, 0) == WAIT_TIMEOUT
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


app = FastAPI(title="Folio engine", lifespan=lifespan)
# The Tauri webview calls the engine directly; the token is the real guard.
# WebView2 (Windows) sends a Private Network Access preflight before reaching
# 127.0.0.1; without allow_private_network it gets a 400 and fetch fails.
app.add_middleware(
    CORSMiddleware,
    allow_private_network=True,
    allow_origins=["tauri://localhost", "http://tauri.localhost", "https://tauri.localhost",
                   "http://localhost:1420"],
    allow_methods=["*"],
    allow_headers=["*"],
)



@app.exception_handler(UserError)
async def user_error(_, exc: UserError) -> JSONResponse:
    return JSONResponse(status_code=exc.status, content={"detail": exc.to_dict()})


def auth(x_folio_token: str = Header(default="")) -> None:
    if TOKEN and x_folio_token != TOKEN:
        raise HTTPException(401, "bad token")


class ModelSpec(BaseModel):
    kind: Literal["local"] = "local"
    model_path: str
    ctx_size: int = Field(default=16384, ge=2048, le=262144)
    gpu_layers: int = Field(default=999, ge=0, le=999)
    threads: int | None = Field(default=None, ge=1, le=256)
    cache_ram_mb: int | None = Field(default=None, ge=0, le=16384)
    batch_size: int | None = Field(default=None, ge=32, le=2048)
    micro_batch_size: int | None = Field(default=None, ge=32, le=512)
    kv_cache: Literal["f16", "q8_0", "q4_0"] | None = None


class CliSpec(BaseModel):
    """A provider's own program. Only names from our list; never a path, a command or a flag."""
    kind: Literal["cli"]
    provider: Literal["codex", "claude", "gemini-api", "gemini"]
    model: str | None = Field(default=None, pattern=MODEL_RE)
    context_tokens: int | None = Field(default=None, ge=8192, le=2_000_000)
    max_requests: int | None = Field(default=None, ge=1, le=1_000_000)
    max_tokens: int | None = Field(default=None, ge=1000, le=10_000_000_000)


def _kind(value) -> str:
    """Requests from before providers existed have no kind: they are local."""
    return (value.get("kind") if isinstance(value, dict) else getattr(value, "kind", None)) or "local"


ModelConfig = Annotated[Annotated[ModelSpec, Tag("local")] | Annotated[CliSpec, Tag("cli")], Discriminator(_kind)]


class ConsentReq(BaseModel):
    path: str
    provider: Literal["codex", "claude", "gemini-api", "gemini"]
    scopes: list[Literal["sample", "analysis", "translation", "review", "retranslate", "second_opinion"]] = Field(min_length=1)


class ProbeReq(BaseModel):
    model: str | None = Field(default=None, pattern=MODEL_RE)


class InspectReq(BaseModel):
    path: str


class BookSettings(BaseModel):
    path: str
    src: str
    tgt: str
    quality: Literal["fast", "high", "best"] = "best"
    model: ModelConfig
    honorifics: Literal["adapt", "keep"] = "adapt"
    glossary_seed: dict | None = None  # from glossary.read or another job's bible
    book_type: Literal["literary", "technical"] = "literary"
    low_memory: bool = False
    review_scope: Literal["full", "flagged"] = "full"
    draft_id: str | None = None  # pages reviewed before translating


class CreateJob(BookSettings):
    model_id: str = ""  # of the catalogue; a provider's is made here
    review_glossary: bool = False
    output_dir: str | None = None
    benchmark: dict | None = None


class DraftReq(BaseModel):
    path: str
    src: str
    tgt: str


class PageAction(BaseModel):
    action: Literal["text", "accept", "keep", "use", "move", "merge", "split", "retry", "undo"]
    block: str | None = None
    blocks: list[str] | None = None
    text: str | None = Field(default=None, max_length=20000)
    at: int | None = None
    to: int | None = None


class SegmentEdit(BaseModel):
    seg_id: str
    text: str


class Retranslate(BaseModel):
    seg_id: str
    instruction: str = ""


class SelectionReq(BaseModel):
    seg_ids: list[str] = Field(min_length=1, max_length=second_opinion.MOST)


class SecondOpinionReq(SelectionReq):
    digest: str  # of what the person was shown
    model: ModelConfig


class ProposalReq(BaseModel):
    seg_id: str
    accept: bool


class ExportReq(BaseModel):
    partial_label: str | None = None  # set → a separate "partial" file
    as_epub: bool = False  # a PDF's reflowable edition, from the stored translation


class PathReq(BaseModel):
    path: str


class GlossaryExport(BaseModel):
    path: str
    bible: dict | None = None  # unsaved edits from the glossary screen


class BenchReq(BaseModel):
    model: ModelSpec
    tgt: str = Field(default="es")


@app.get("/health")
async def health() -> dict:
    return {"ok": True, "llm_running": state.llm.running, "current_job": state.runner.current}


@app.get("/languages", dependencies=[Depends(auth)])
async def languages() -> list[dict]:
    return [{"code": l.code, "name": l.name, "native": l.native} for l in langs.LANGUAGES.values()]


@app.post("/inspect", dependencies=[Depends(auth)])
async def inspect(req: InspectReq) -> dict:
    p = Path(req.path)
    if not p.is_file():
        raise UserError("file_not_found", "file not found", 404)
    try:
        return await asyncio.to_thread(jobs.inspect, p)
    except UserError:
        raise
    except Exception as e:
        log.exception("inspect failed")
        raise UserError("unreadable_book", f"could not read this book: {e}", 422) from e


@app.post("/jobs", dependencies=[Depends(auth)])
async def create_job(req: CreateJob) -> dict:
    if state.sampling:
        raise UserError("model_busy", "a book sample is using the model", 409)
    langs.validate_pair(req.src, req.tgt)
    if req.glossary_seed:
        glossary.check_pair(req.glossary_seed, req.src, req.tgt)
    if not Path(req.path).is_file():
        raise UserError("file_not_found", "file not found", 404)
    fmt = jobs.detect_format(Path(req.path))
    if isinstance(req.model, CliSpec):
        backends.require_consent(state.store, Path(req.path), req.model.provider, backends.scopes_for(req.quality))
    info = await asyncio.to_thread(jobs.inspect, Path(req.path))
    if state.sampling:
        raise UserError("model_busy", "a book sample is using the model", 409)
    fields = dict(
        input_path=req.path, format=fmt, title=info.get("title"), src=req.src, tgt=req.tgt,
        quality=req.quality, model_id=_model_id(req.model, req.model_id),
        options={
            **req.model.model_dump(exclude_none=True), "honorifics": req.honorifics,
            "review_glossary": req.review_glossary, "output_dir": req.output_dir,
            "benchmark": req.benchmark, "cover": info.get("cover"),
            "glossary_seed": req.glossary_seed, "book_type": req.book_type,
            "low_memory": req.low_memory and req.model.kind == "local", "review_scope": req.review_scope,
        },
    )
    job = review.adopt(state.store, req.draft_id, fields) if req.draft_id else state.store.create_job(**fields)
    await state.runner.enqueue(job["id"])
    return _public(state.store.get_job(job["id"]))


def _model_id(model: ModelSpec | CliSpec, local_id: str) -> str:
    return local_id if isinstance(model, ModelSpec) else f"{model.provider}:{model.model or 'default'}"


# ---- providers -----------------------------------------------------------------

@app.get("/providers", dependencies=[Depends(auth)])
async def providers(refresh: bool = False) -> list[dict]:
    """The programs found here and what is known of them. Sends nothing and spends nothing."""
    return list(await asyncio.gather(*(cli.status(p, refresh) for p in ADAPTERS)))


PROBE = "The old lighthouse keeper counted 12 ships before breakfast."


@app.post("/providers/{provider}/probe", dependencies=[Depends(auth)])
async def probe_provider(provider: str, req: ProbeReq) -> dict:
    """One real request with a sentence of ours, only when the person asks: it may use their quota."""
    if provider not in ADAPTERS:
        raise HTTPException(404, "unknown provider")
    program, support = await cli.locate(provider)
    client = cli.CliClient(ADAPTERS[provider], program, support, req.model, allow=lambda _: None, timeout=120,
                           on_outcome=lambda e: cli.note(provider, e))
    comp = await client.chat([{"role": "system", "content": "You translate into Spanish. Output only the translation."},
                              {"role": "user", "content": PROBE}], purpose="probe")
    return {"status": await cli.status(provider), "text": comp.text[:400], "seconds": round(comp.wall_seconds, 1),
            "prompt_tokens": comp.prompt_tokens, "completion_tokens": comp.completion_tokens, "estimated": comp.estimated}


@app.get("/consents", dependencies=[Depends(auth)])
async def consents(path: str, provider: str) -> list[str]:
    return sorted(state.store.consent(backends.book_stamp(Path(path)), provider))


@app.post("/consents", dependencies=[Depends(auth)])
async def give_consent(req: ConsentReq) -> list[str]:
    book = backends.book_stamp(Path(req.path))
    state.store.give_consent(book, req.provider, list(req.scopes))
    return sorted(state.store.consent(book, req.provider))


@app.delete("/consents", dependencies=[Depends(auth)])
async def withdraw_consent(path: str, provider: str) -> dict:
    state.store.withdraw_consent(backends.book_stamp(Path(path)), provider)
    return {"ok": True}


# ---- page review ---------------------------------------------------------------

@app.post("/drafts", dependencies=[Depends(auth)])
async def create_draft(req: DraftReq) -> dict:
    langs.validate_pair(req.src, req.tgt)
    job = review.draft(state.store, Path(req.path), req.src, req.tgt)
    return await review.overview(state.store, job)


@app.get("/jobs/{job_id}/pages", dependencies=[Depends(auth)])
async def job_pages(job_id: str) -> dict:
    return await review.overview(state.store, _pdf_job(job_id))


@app.get("/jobs/{job_id}/issues", dependencies=[Depends(auth)])
async def job_issues(job_id: str) -> list[dict]:
    return review.issues(state.store, _pdf_job(job_id))


@app.get("/jobs/{job_id}/pages/{n}", dependencies=[Depends(auth)])
async def job_page(job_id: str, n: int) -> dict:
    return await review.page(state.store, _pdf_job(job_id), n)


@app.post("/jobs/{job_id}/pages/{n}/recognize", dependencies=[Depends(auth)])
async def recognize_again(job_id: str, n: int) -> dict:
    return await review.page(state.store, _unlocked(job_id), n, refresh=True)


@app.post("/jobs/{job_id}/pages/{n}", dependencies=[Depends(auth)])
async def correct_page(job_id: str, n: int, req: PageAction) -> dict:
    out = await review.correct(state.store, _unlocked(job_id), n, req.action, req.block, text=req.text,
                               blocks=req.blocks, at=req.at, to=req.to)
    if _job_or_404(job_id)["status"] != review.DRAFT:  # drafts are not in anyone's list
        await state.runner.publish_job(job_id)
    return out


def _pdf_job(job_id: str) -> dict:
    job = _job_or_404(job_id)
    if job["format"] != "pdf":
        raise UserError("unsupported_format", "page review is for PDF files")
    return job


def _unlocked(job_id: str) -> dict:
    if state.runner.current == job_id:
        raise UserError("source_locked", "pause the translation to correct its source text", 409)
    return _pdf_job(job_id)


@app.post("/sample", dependencies=[Depends(auth)])
async def book_sample(req: BookSettings) -> dict:
    langs.validate_pair(req.src, req.tgt)
    if req.glossary_seed:
        glossary.check_pair(req.glossary_seed, req.src, req.tgt)
    local = req.model.kind == "local"
    options = {**req.model.model_dump(exclude_none=True), "low_memory": req.low_memory}
    path = Path(req.path)
    backend = backends.choose(state.llm, state.store, options, path, **({} if local else {"scope": "sample"}))

    draft = state.store.get_job(req.draft_id) if req.draft_id else None
    if draft and (draft["input_path"] != req.path or draft["src"] != req.src):
        draft = None
    reviewed = {a["page"]: PageAnalysis.from_dict(a) for a in state.store.page_analyses(draft["id"])} if draft else None

    async def run() -> dict:
        return await sample.run(path, state.llm, backend, req.src, req.tgt, req.quality, req.book_type, req.honorifics,
                                req.glossary_seed, req.review_scope, req.low_memory, reviewed)

    if not local:  # nothing here uses this computer's model, so nobody has to wait for it
        backends.require_consent(state.store, path, req.model.provider, ["sample"])
        return await run()
    if _llm_busy():
        raise UserError("model_busy", "the model is busy", 409)
    state.sampling = True
    try:
        return await run()
    finally:
        try:
            await state.llm.stop()
        finally:
            state.sampling = False


@app.get("/jobs", dependencies=[Depends(auth)])
async def list_jobs() -> list[dict]:
    return [_public(j) for j in state.store.list_jobs() if j["status"] != review.DRAFT]


@app.get("/jobs/{job_id}", dependencies=[Depends(auth)])
async def get_job(job_id: str) -> dict:
    return _public(_job_or_404(job_id), with_bible=True)


@app.post("/jobs/{job_id}/pause", dependencies=[Depends(auth)])
async def pause(job_id: str) -> dict:
    _job_or_404(job_id)
    state.runner.pause(job_id)
    return {"ok": True}


@app.post("/jobs/{job_id}/resume", dependencies=[Depends(auth)])
async def resume(job_id: str, req: ModelConfig | None = None, lighter: bool = False, model_id: str = "") -> dict:
    """Continue. With a model, continue with that one: a change of provider is always the person's decision."""
    job = _job_or_404(job_id)
    # A finished book can run again when its source text was corrected: only what changed is translated.
    redo = job["status"] == "done" and job["stats"].get("needs_translation")
    if job["status"] in ("running", "queued", review.DRAFT) or job["status"] == "done" and not redo:
        return {"ok": True}
    if state.sampling:
        raise UserError("model_busy", "a book sample is using the model", 409)
    opts = dict(job["options"])
    fields = {}
    if isinstance(req, ModelSpec) and backends.is_local(opts):  # a moved model file; the other settings stay
        opts["model_path"] = req.model_path
        if model_id:
            fields["model_id"] = model_id
    elif req:
        if isinstance(req, CliSpec):
            backends.require_consent(state.store, Path(job["input_path"]), req.provider, backends.scopes_for(job["quality"]))
        for key in (*ModelSpec.model_fields, *CliSpec.model_fields, "benchmark", "low_memory"):
            opts.pop(key, None)
        opts.update(req.model_dump(exclude_none=True))
        fields["model_id"] = _model_id(req, model_id or Path(getattr(req, "model_path", "")).stem)
    if lighter and backends.is_local(opts):
        opts.update(low_memory=True, cache_ram_mb=0,
                    batch_size=min(opts.get("batch_size") or 2048, 256),
                    micro_batch_size=min(opts.get("micro_batch_size") or 512, 64))
    state.store.update_job(job_id, options=opts, **fields)
    await state.runner.enqueue(job_id)
    return {"ok": True}


@app.post("/jobs/{job_id}/cancel", dependencies=[Depends(auth)])
async def cancel(job_id: str) -> dict:
    _job_or_404(job_id)
    state.runner.cancel(job_id)
    return {"ok": True}


@app.delete("/jobs/{job_id}", dependencies=[Depends(auth)])
async def delete(job_id: str) -> dict:
    _job_or_404(job_id)
    if state.runner.current == job_id:
        raise UserError("job_running", "job is running", 409)
    state.store.delete_job(job_id)
    await asyncio.to_thread(reading.forget, job_id, DATA_DIR)
    return {"ok": True}


@app.get("/jobs/{job_id}/bible", dependencies=[Depends(auth)])
async def get_bible(job_id: str) -> dict:
    return _job_or_404(job_id)["bible"] or {}


@app.put("/jobs/{job_id}/bible", dependencies=[Depends(auth)])
async def put_bible(job_id: str, bible: dict) -> dict:
    job = _job_or_404(job_id)
    if state.sampling and job["status"] == "awaiting_glossary":
        raise UserError("model_busy", "a book sample is using the model", 409)
    if state.runner.current == job_id:
        raise UserError("glossary_locked", "cannot edit the glossary while translating; pause first", 409)
    stats = {k: v for k, v in job["stats"].items() if k != "bible_stale"}
    state.store.update_job(job_id, bible=bible, stats=stats)
    if job["status"] == "awaiting_glossary":
        await state.runner.enqueue(job_id)
    return {"ok": True}


@app.get("/jobs/{job_id}/segments", dependencies=[Depends(auth)])
async def segments(job_id: str, offset: int = 0, limit: int = 200, flagged: bool = False, q: str = "") -> dict:
    _job_or_404(job_id)
    rows, total = state.store.find_segments(job_id, flagged, q.strip(), offset, limit)
    keys = ("seg_id", "kind", "chapter", "source", "draft", "final", "flags", "edited")
    return {"items": [{k: r[k] for k in keys} for r in rows], "total": total,
            "counts": state.store.counts(job_id)}


@app.get("/jobs/{job_id}/activity", dependencies=[Depends(auth)])
async def activity(job_id: str) -> dict:
    _job_or_404(job_id)
    keys = ("seg_id", "kind", "chapter", "source", "draft", "final", "flags", "edited")
    rows = state.store.recent_translations(job_id)
    return {"items": [{k: row[k] for k in keys} for row in rows], "counts": state.store.counts(job_id),
            "saved_at": state.store.saved_at(job_id)}


@app.put("/jobs/{job_id}/segment", dependencies=[Depends(auth)])
async def edit_segment(job_id: str, req: SegmentEdit) -> dict:
    job = _job_or_404(job_id)
    row = editing.save(state.store, job, req.seg_id, req.text)
    await _edited(job_id)
    return {k: row[k] for k in ("seg_id", "kind", "chapter", "source", "draft", "final", "flags", "edited")}


@app.post("/jobs/{job_id}/segment/retranslate", dependencies=[Depends(auth)])
async def retranslate_segment(job_id: str, req: Retranslate) -> dict:
    job = _job_or_404(job_id)
    if state.sampling and backends.is_local(job["options"]):
        raise UserError("model_busy", "a book sample is using the model", 409)
    current = state.store.get_job(state.runner.current) if state.runner.current else None
    return await editing.retranslate(state.store, state.llm, current, job, req.seg_id, req.instruction)


@app.get("/jobs/{job_id}/doubts", dependencies=[Depends(auth)])
async def job_doubts(job_id: str) -> list[dict]:
    return await asyncio.to_thread(second_opinion.doubts, state.store, _job_or_404(job_id))


@app.post("/jobs/{job_id}/second-opinion/preview", dependencies=[Depends(auth)])
async def preview_second_opinion(job_id: str, req: SelectionReq) -> dict:
    """What would be sent, word for word. Sends nothing."""
    return second_opinion.prepare(state.store, _job_or_404(job_id), req.seg_ids)


@app.post("/jobs/{job_id}/second-opinion", dependencies=[Depends(auth)])
async def ask_second_opinion(job_id: str, req: SecondOpinionReq) -> list[dict]:
    job = _job_or_404(job_id)
    options = req.model.model_dump(exclude_none=True)
    path = Path(job["input_path"])
    local = backends.is_local(options)
    # What it spends is added to the book's, except while the book itself is being translated and counting.
    counted = None if state.runner.current == job_id else job_id
    backend = backends.choose(state.llm, state.store, options, path,
                              **({} if local else {"scope": "second_opinion", "job_id": counted}))

    async def ask() -> list[dict]:
        return await second_opinion.ask(state.store, job, backend, second_opinion.model_id(options), req.seg_ids, req.digest)

    if not local:
        backends.require_consent(state.store, path, req.model.provider, ["second_opinion"])
        return await ask()
    if _llm_busy():
        raise UserError("model_busy", "the model is busy", 409)
    state.sampling = True
    try:
        return await ask()
    finally:
        state.sampling = False


@app.post("/jobs/{job_id}/proposal", dependencies=[Depends(auth)])
async def settle_proposal(job_id: str, req: ProposalReq) -> dict:
    row = second_opinion.settle(state.store, _job_or_404(job_id), req.seg_id, req.accept)
    if req.accept:
        await _edited(job_id)
    return {k: row[k] for k in ("seg_id", "kind", "chapter", "source", "draft", "final", "flags", "edited")}


async def _edited(job_id: str) -> None:
    stats = _job_or_404(job_id)["stats"]
    state.store.update_job(job_id, stats={**stats, "dirty": True, "edit_revision": stats.get("edit_revision", 0) + 1})
    await state.runner.publish_job(job_id)


@app.get("/jobs/{job_id}/preview", dependencies=[Depends(auth)])
async def preview_book(job_id: str) -> dict:
    """The EPUB as it would be exported now: chapters, what to check, and where each page of the PDF went."""
    job = _job_or_404(job_id)
    async with state.previewing:
        return await asyncio.to_thread(reading.build, state.store, job, DATA_DIR)


@app.get("/jobs/{job_id}/preview/{mark}/{n}", dependencies=[Depends(auth)])
async def preview_chapter(job_id: str, mark: str, n: int) -> dict:
    _job_or_404(job_id)
    return {"html": await asyncio.to_thread(reading.chapter, job_id, DATA_DIR, mark, n)}


@app.post("/jobs/{job_id}/export", dependencies=[Depends(auth)])
async def export(job_id: str, req: ExportReq) -> dict:
    job = _job_or_404(job_id)
    if not req.partial_label and job["status"] != "done":
        raise UserError("export_unfinished", "the translation is not finished", 409)
    return {"path": str(await state.exporter.start(job, req.partial_label, req.as_epub))}


@app.post("/epub/check", dependencies=[Depends(auth)])
async def check_epub(req: PathReq) -> dict:
    path = Path(req.path)
    if path.suffix.lower() != ".epub" or not path.is_file():
        raise UserError("file_not_found", "EPUB not found", 404)
    return await asyncio.to_thread(epub_check.run, path)


@app.post("/jobs/{job_id}/glossary/export", dependencies=[Depends(auth)])
async def export_glossary(job_id: str, req: GlossaryExport) -> dict:
    job = _job_or_404(job_id)
    if req.bible is not None:
        job = {**job, "bible": req.bible}
    if not job["bible"]:
        raise UserError("glossary_empty", "this translation has no glossary", 409)
    await asyncio.to_thread(glossary.export, job, Path(req.path))
    return {"path": req.path}


@app.post("/glossary/read", dependencies=[Depends(auth)])
async def read_glossary(req: PathReq) -> dict:
    return await asyncio.to_thread(glossary.read, Path(req.path))


@app.get("/jobs/{job_id}/page")
async def page_image(job_id: str, n: int, which: Literal["source", "output"], token: str = Query(default="")) -> Response:
    """PNG of one PDF page, for the side-by-side comparison (token in query: used by <img>)."""
    if TOKEN and token != TOKEN:
        raise HTTPException(401, "bad token")
    job = _job_or_404(job_id)
    path = job["input_path"] if which == "source" else job["output_path"]
    if not path or job["format"] != "pdf":
        raise HTTPException(404, "no page")

    def render() -> bytes:
        import pymupdf

        with pymupdf.open(path) as doc:
            if not 0 <= n < doc.page_count:
                raise HTTPException(404, "page out of range")
            return doc[n].get_pixmap(dpi=110).tobytes("png")  # the coordinates of regions are relative to this image

    return Response(await asyncio.to_thread(render), media_type="image/png")


# ---- library -------------------------------------------------------------------

class ImportReq(BaseModel):
    dir: str
    paths: list[str]


@app.get("/library", dependencies=[Depends(auth)])
async def library(dir: str) -> list[dict]:
    return await asyncio.to_thread(state.library.scan, Path(dir).expanduser())


@app.get("/library/cover/{cover_id}")
async def library_cover(cover_id: str, token: str = Query(default="")) -> Response:
    if TOKEN and token != TOKEN:
        raise HTTPException(401, "bad token")
    path = state.library.cover_path(cover_id)
    if not path:
        raise HTTPException(404, "no cover")
    return Response(path.read_bytes(), media_type="image/jpeg", headers={"Cache-Control": "max-age=31536000"})


@app.post("/library/import", dependencies=[Depends(auth)])
async def library_import(req: ImportReq) -> list[str]:
    return await asyncio.to_thread(import_books, req.paths, Path(req.dir).expanduser())


# ---- conversions ------------------------------------------------------------------

class ConvertReq(BaseModel):
    path: str
    target: Literal["pdf", "epub"]
    options: dict = Field(default_factory=dict)
    out_dir: str | None = None
    title: str | None = None


@app.post("/conversions", dependencies=[Depends(auth)])
async def create_conversion(req: ConvertReq) -> dict:
    p = Path(req.path)
    return await state.conversions.create(p, req.target, req.options,
                                          Path(req.out_dir).expanduser() if req.out_dir else None,
                                          req.title or p.stem)


@app.get("/conversions", dependencies=[Depends(auth)])
async def list_conversions() -> list[dict]:
    return state.conversions.list()


@app.get("/conversions/{cid}/view")
async def conversion_view(cid: str, n: int, which: Literal["source", "output"], token: str = Query(default="")) -> Response:
    """The same page or picture before and after optimising (token in query: used by <img>)."""
    if TOKEN and token != TOKEN:
        raise HTTPException(401, "bad token")
    job = state.conversions.get(cid)
    path = Path(job["input_path" if which == "source" else "output_path"])
    if not path.is_file():
        raise UserError("file_not_found", "file not found", 404)
    data, kind = await asyncio.to_thread(optimize.view, path, n)
    return Response(data, media_type=kind)


@app.post("/conversions/{cid}/cancel", dependencies=[Depends(auth)])
async def cancel_conversion(cid: str) -> dict:
    state.conversions.cancel(cid)
    return {"ok": True}


@app.delete("/conversions/{cid}", dependencies=[Depends(auth)])
async def delete_conversion(cid: str) -> dict:
    state.conversions.delete(cid)
    return {"ok": True}


@app.post("/benchmark", dependencies=[Depends(auth)])
async def run_benchmark(req: BenchReq) -> dict:
    if _llm_busy():
        raise UserError("translation_running", "a translation is running; pause it to benchmark", 409)
    state.sampling = True
    try:
        client = await state.llm.ensure(ServerConfig.from_options(req.model.model_dump(exclude_none=True)))
        return await benchmark.run(client, req.tgt)
    finally:
        state.sampling = False


@app.get("/llm/status", dependencies=[Depends(auth)])
async def llm_status() -> dict:
    return _llm_status()


@app.post("/llm/stop", dependencies=[Depends(auth)])
async def llm_stop() -> dict:
    if _llm_busy():
        raise UserError("translation_running", "a translation is running", 409)
    await state.llm.stop()
    status = _llm_status()
    await state.bus.publish({"type": "llm", **status})
    return status


@app.post("/shutdown", dependencies=[Depends(auth)])
async def shutdown() -> dict:
    """Stop llama-server and exit. Used before app exit and before installing updates,
    so no orphaned model server keeps files locked."""
    cli_process.kill_all()
    await state.llm.stop()

    async def _exit() -> None:
        await asyncio.sleep(0.2)  # let the response go out first
        os._exit(0)

    asyncio.create_task(_exit())
    return {"ok": True}


@app.get("/llm/log", dependencies=[Depends(auth)])
async def llm_log() -> list[str]:
    return state.llm.log_tail[-100:]


@app.websocket("/events")
async def events(ws: WebSocket, token: str = Query(default="")) -> None:
    if TOKEN and token != TOKEN:
        await ws.close(code=4401)
        return
    await ws.accept()
    q = state.bus.subscribe()
    try:
        while True:
            ev = await q.get()
            await ws.send_json(ev)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        state.bus.unsubscribe(q)


def _job_or_404(job_id: str) -> dict:
    job = state.store.get_job(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    return job


def _public(job: dict, with_bible: bool = False) -> dict:
    out = dict(job)
    if not with_bible:
        out.pop("bible", None)
    return out
