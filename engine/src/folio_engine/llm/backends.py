"""Which model a book uses, and everything that depends on where it runs."""

from pathlib import Path

from ..errors import UserError
from ..eta import EtaTracker, RequestEta
from ..store import Store
from ..translate.pipeline import Settings
from .cli import client as cli
from .cli.adapters import ADAPTERS
from .provider import ProviderError
from .server_manager import LlamaServerManager, ServerConfig

# What can be sent to a provider, each agreed to separately. "analysis" covers the
# whole book in parts; every request also carries nearby passages and the glossary.
SCOPES = ("sample", "analysis", "translation", "review", "retranslate", "second_opinion")
CLI_FIELDS = ("provider", "model", "context_tokens", "max_requests", "max_tokens")


def is_local(options: dict) -> bool:
    """Books from before providers existed have no kind: they are local."""
    return options.get("kind", "local") == "local"


def book_stamp(path: Path) -> str:
    """Consent is for this file as it is now, not for whatever later has its name."""
    if not path.is_file():
        raise UserError("file_not_found", "source file not found", 404)
    st = path.stat()
    return f"{path.resolve()}|{st.st_size}|{st.st_mtime_ns}"


def scopes_for(quality: str) -> list[str]:
    return {"fast": ["translation"], "high": ["analysis", "translation"], "best": ["analysis", "translation", "review"]}[quality]


def require_consent(store: Store, path: Path, provider: str, scopes: list[str]) -> None:
    given = store.consent(book_stamp(path), provider)
    if missing := [s for s in scopes if s not in given]:
        raise ProviderError("consent", f"sending this book to {provider} was not authorised ({', '.join(missing)})",
                            provider, scopes=",".join(missing))


class LocalBackend:
    local = True

    def __init__(self, llm: LlamaServerManager, options: dict) -> None:
        self.llm, self.options = llm, options
        self.config = ServerConfig.from_options(options)

    async def connect(self):
        return await self.llm.ensure(self.config)

    def eta(self) -> EtaTracker:
        eta = EtaTracker()
        bench = self.options.get("benchmark") or {}
        eta.seed(bench.get("prompt_tps"), bench.get("gen_tps"))
        return eta

    def settings(self, job: dict) -> Settings:
        settings = _settings(job)
        settings.context_limit = self.config.ctx_size if self.config.ctx_size < 8192 else None
        return settings


class CliBackend:
    """Never touches llama-server. `usage` is where the book's spending is kept."""
    local = False

    def __init__(self, store: Store, options: dict, path: Path, *, job_id: str | None = None, scope: str | None = None,
                 max_requests: int | None = None) -> None:
        if options["provider"] not in ADAPTERS:
            raise ProviderError("missing", "unknown provider", str(options["provider"]))
        self.store, self.options, self.path, self.job_id, self.scope = store, options, path, job_id, scope
        self.provider = options["provider"]
        self.meter = cli.Meter(options.get("max_requests") or max_requests, options.get("max_tokens"),
                               on_change=self._save, load=self._load if job_id else None)

    def _load(self) -> dict:
        return dict((self.store.get_job(self.job_id) or {}).get("stats", {}).get("usage") or {})

    def _save(self, used: dict) -> None:
        if self.job_id and (job := self.store.get_job(self.job_id)):
            self.store.update_job(self.job_id, stats={**job["stats"], "usage": used})

    def _allow(self, purpose: str) -> None:
        # Read every time: consent can be withdrawn while a book is being translated.
        require_consent(self.store, self.path, self.provider, [self.scope or purpose or "unknown"])

    async def connect(self) -> cli.CliClient:
        program, support = await cli.locate(self.provider)
        adapter = ADAPTERS[self.provider]
        return cli.CliClient(adapter, program, support, self.options.get("model"), allow=self._allow, meter=self.meter,
                             context_tokens=self.options.get("context_tokens"), on_outcome=lambda e: cli.note(self.provider, e))

    def eta(self) -> RequestEta:
        return RequestEta()

    def settings(self, job: dict) -> Settings:
        settings = _settings(job)
        context = self.options.get("context_tokens") or ADAPTERS[self.provider].context_tokens
        # Starting a program costs seconds: send as much per request as stays accurate and fits.
        settings.batch_tokens = max(400, min(2600, context // 8))
        settings.batch_segs = 40
        settings.window_tokens = max(1500, min(9000, context // 4))
        settings.regroup = True
        return settings


def _settings(job: dict) -> Settings:
    opts = job["options"]
    return Settings(job["src"], job["tgt"], job["quality"], opts.get("honorifics", "adapt"),
                    opts.get("book_type", "literary"), opts.get("review_scope", "full"))


def choose(llm: LlamaServerManager, store: Store, options: dict, path: Path, **kw):
    return LocalBackend(llm, options) if is_local(options) else CliBackend(store, options, path, **kw)
