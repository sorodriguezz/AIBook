"""A provider's program behind the same calls as llama-server's client."""

import asyncio
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from ...translate.segments import estimate_tokens
from ..client import Completion, parse_json_loose
from ..provider import Capabilities, ProviderError
from . import process
from .adapters import ADAPTERS, Adapter, Support, clean

REQUEST_TIMEOUT = 600
NETWORK_PAUSES = (2.0, 8.0)  # a hiccup should not stop a book overnight; anything else is not retried


@dataclass
class Meter:
    """What a job has spent with a provider, and the most it may spend."""
    max_requests: int | None = None
    max_tokens: int | None = None
    used: dict = field(default_factory=dict)
    on_change: Callable[[dict], None] = lambda _: None
    load: Callable[[], dict] | None = None  # the stored count: a review may spend while the book is translated

    def _refresh(self) -> None:
        if self.load:
            self.used = self.load()

    def check(self, provider: str, prompt: int) -> None:
        self._refresh()
        for name, limit, spent in (("requests", self.max_requests, self.used.get("requests", 0) + 1),
                                   ("tokens", self.max_tokens, self.tokens + prompt)):
            if limit is not None and spent > limit:
                raise ProviderError("budget", f"the limit of {limit} {name} was reached", provider, unit=name, limit=str(limit))

    @property
    def tokens(self) -> int:
        return self.used.get("prompt_tokens", 0) + self.used.get("completion_tokens", 0)

    def add(self, purpose: str, part: int | None, *, requests: int = 0, prompt: int = 0, completion: int = 0,
            seconds: float = 0, estimated: bool = False) -> None:
        delta = {"requests": requests, "prompt_tokens": prompt, "completion_tokens": completion, "seconds": round(seconds, 2)}
        self._refresh()
        groups = [self.used, self.used.setdefault("by_purpose", {}).setdefault(purpose, {})]
        if part is not None:
            groups.append(self.used.setdefault("by_part", {}).setdefault(str(part), {}))
        for group in groups:
            for key, value in delta.items():
                group[key] = round(group.get(key, 0) + value, 2)
        if estimated:
            self.used["estimated"] = True
        self.on_change(self.used)


class CliClient:
    def __init__(self, adapter: Adapter, program: process.Program, support: Support, model: str | None, *,
                 allow: Callable[[str], None], meter: Meter | None = None, context_tokens: int | None = None,
                 timeout: float = REQUEST_TIMEOUT, on_outcome: Callable[[ProviderError | None], None] = lambda _: None):
        self.adapter, self.program, self.support, self.model = adapter, program, support, model
        self.allow = allow  # raises unless the person agreed to this use of this book
        self.meter = meter or Meter()
        self.timeout = timeout
        self.on_outcome = on_outcome
        self.capabilities = Capabilities(local=False, structured=False, exact_tokens=False, speed=False,
                                         context_tokens=context_tokens or adapter.context_tokens, context_known=False)

    async def close(self) -> None:
        pass

    @property
    def identity(self) -> dict:
        """What makes two answers interchangeable, for caches."""
        return {"provider": self.adapter.id, "model": self.model or "default", "context": self.capabilities.context_tokens}

    async def chat(self, messages: list[dict], *, temperature: float = 0.3, max_tokens: int = 4096, json_mode: bool = False,
                   top_p: float = 0.9, purpose: str = "", part: int | None = None) -> Completion:
        """`temperature`, `top_p` and `max_tokens` have no equivalent in these programs and are ignored."""
        self.allow(purpose)  # before anything is written, started or sent
        system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        user = "\n\n".join(m["content"] for m in messages if m["role"] != "system")
        if json_mode:
            system += "\n\nAnswer with one JSON object and nothing else."
        guess = estimate_tokens(system) + estimate_tokens(user)
        started = time.monotonic()
        for pause in (*NETWORK_PAUSES, None):
            self.meter.check(self.adapter.id, guess)
            self.meter.add(purpose, part, requests=1)
            try:
                result = await process.run(self.program, self.adapter.ask(system, user, self.model, self.support),
                                           provider=self.adapter.id, own_env=self.adapter.own_env, timeout=self.timeout)
                reply = self.adapter.reply(result)
                break
            except ProviderError as e:
                if e.reason != "network" or pause is None:
                    self.on_outcome(e)
                    raise
                await asyncio.sleep(pause)
        self.on_outcome(None)
        text = clean(reply.text)
        text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
        estimated = reply.prompt_tokens is None or reply.completion_tokens is None
        prompt = guess if reply.prompt_tokens is None else reply.prompt_tokens
        completion = estimate_tokens(text) if reply.completion_tokens is None else reply.completion_tokens
        self.meter.add(purpose, part, prompt=prompt, completion=completion, seconds=result.seconds, estimated=estimated)
        if reply.context_tokens and reply.context_tokens != self.capabilities.context_tokens:
            self.capabilities = Capabilities(False, False, reply.context_tokens, True, False, False)
        return Completion(text, prompt, completion, None, None, time.monotonic() - started, estimated)

    async def chat_json(self, messages: list[dict], **kw) -> tuple[dict, Completion]:
        comp = await self.chat(messages, json_mode=True, **kw)
        return parse_json_loose(comp.text), comp

    async def tokenize_count(self, text: str) -> int:
        return estimate_tokens(text)


# ---- which programs are here -------------------------------------------------

@dataclass
class _Known:
    program: process.Program
    support: Support


_known: dict[str, _Known] = {}
# The last thing each provider answered to a real request, while the engine runs.
_outcome: dict[str, str] = {}


def note(provider: str, error: ProviderError | None) -> None:
    if error is None:
        _outcome[provider] = "ready"
    elif error.reason in ("auth", "quota", "network"):
        _outcome[provider] = error.reason


def forget() -> None:
    _known.clear()
    _outcome.clear()


async def locate(provider: str) -> tuple[process.Program, Support]:
    """The installed program, checked once per version. Raises ProviderError when it cannot be used safely."""
    adapter = ADAPTERS[provider]
    program = await asyncio.to_thread(process.find, adapter.binary, adapter.package, provider)
    if (seen := _known.get(provider)) and seen.program == program and seen.program.stamp == program.stamp:
        return program, seen.support

    async def output(call: process.Call | None) -> str:
        if call is None:
            return ""
        result = await process.run(program, call, provider=provider, own_env=adapter.own_env, timeout=30)
        return result.stdout + result.stderr

    support = adapter.support(*await asyncio.gather(output(adapter.version), output(adapter.help), output(adapter.extra)))
    if support.missing:
        raise ProviderError("version", f"{adapter.name} {support.version} lacks {', '.join(support.missing)}", provider,
                            version=support.version, missing=", ".join(support.missing))
    _known[provider] = _Known(program, support)
    return program, support


async def status(provider: str, refresh: bool = False) -> dict:
    """What is known without spending anything. Being signed in is not proof that a request will work."""
    adapter = ADAPTERS[provider]
    if refresh:
        _known.pop(provider, None)
        _outcome.pop(provider, None)
    out = {"id": provider, "name": adapter.name, "state": "missing", "version": None, "path": None, "login": adapter.login,
           "api_only": adapter.api_only, "models": list(adapter.models), "default_model": adapter.default_model,
           "context_tokens": adapter.context_tokens, "context_known": False, "detail": ""}
    try:
        program, support = await locate(provider)
    except ProviderError as e:
        state = {"missing": "missing", "version": "incompatible"}.get(e.reason, "unsafe")
        return {**out, "state": state, "version": e.params.get("version"),
                "detail": e.params.get("missing") or e.params.get("detail") or ""}
    out.update(version=support.version, path=str(program.path))
    try:
        call = adapter.session()
        signed = adapter.signed_in(await process.run(program, call, provider=provider, own_env=adapter.own_env, timeout=30)
                                   if call else None)
    except ProviderError:
        signed = None
    state = _outcome.get(provider)
    if state is None:
        state = "auth" if signed is False else "unverified"
    return {**out, "state": state, "signed_in": signed}
