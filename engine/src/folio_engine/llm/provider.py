"""What the rest of the engine needs from a language model, wherever it runs.

`LLMClient` (llama-server) and `cli.client.CliClient` (Codex, Claude Code,
Gemini) both follow it, so the pipeline, the sample and the review never ask
which one they are talking to; they read `capabilities` when it matters.
"""

from dataclasses import dataclass
from typing import Protocol

from ..errors import UserError


@dataclass(frozen=True)
class Capabilities:
    local: bool  # the text never leaves this computer
    structured: bool  # JSON is guaranteed by the server, not merely asked for
    context_tokens: int | None
    context_known: bool  # False: a cautious estimate
    exact_tokens: bool  # tokenize_count counts; False: it estimates
    speed: bool  # reports how long it read and wrote, apart from start-up and network


class LanguageModel(Protocol):
    capabilities: Capabilities

    async def chat(self, messages: list[dict], *, temperature: float = ..., max_tokens: int = ...,
                   json_mode: bool = ..., top_p: float = ..., purpose: str = ..., part: int | None = ...): ...

    async def chat_json(self, messages: list[dict], **kw): ...

    async def tokenize_count(self, text: str) -> int: ...

    async def close(self) -> None: ...


class ProviderError(UserError):
    """The provider itself failed: account, quota, network, isolation or budget.

    Not an answer that could be asked for again, so nothing may catch it to
    retry a paragraph or keep the original: the job stops where it is, resumable.
    """

    status = 503

    def __init__(self, reason: str, message: str, provider: str = "", **params) -> None:
        super().__init__(f"provider_{reason}", message, provider=provider, **params)
        self.reason = reason
        if reason in ("consent", "budget", "missing", "version", "unsafe", "isolation"):
            self.status = 409
