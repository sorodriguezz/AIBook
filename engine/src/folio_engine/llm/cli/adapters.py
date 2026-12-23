"""How to ask each provider's official program for one plain answer.

Every adapter closes what the program could do besides answering: tools, shell,
web, MCP servers, hooks, extensions, memory, the user's own instructions and
saved sessions. If an installed version lacks one of those switches the
provider is reported as incompatible; it is never used without them. Even so,
an answer that shows a tool was asked for is discarded and stops the job.

Contracts checked against Codex 0.180.0, Claude Code 2.1.357, gemini-api 0.8.0
and gemini 0.74.1; see docs/PROVIDERS.md.
"""

import json
import os
import re
from dataclasses import dataclass

from ..provider import ProviderError
from .process import Call, Result

_NETWORK = re.compile(r"ENOTFOUND|ECONN|ETIMEDOUT|EAI_AGAIN|getaddrinfo|dns|network|offline|no such host|"
                      r"connection (?:refused|reset|error|closed)|could not connect|unable to connect|error sending request|"
                      r"stream disconnected|timed? ?out|overloaded|unavailable|internal server error|bad gateway", re.I)
_QUOTA = re.compile(r"\b429\b|quota|usage limit|rate.?limit|resource_exhausted|credit balance|insufficient (?:funds|credit)|"
                    r"hit your .{0,30}limit|limit reached|out of credits", re.I)
_AUTH = re.compile(r"\b40[13]\b|unauthori[sz]ed|authenticat|not logged in|log ?in|api.?key|invalid.{0,20}token|"
                   r"expired.{0,20}(?:token|credential|session)|(?:token|credential|session).{0,20}expired|permission_denied", re.I)
_MODEL = re.compile(r"model.{0,60}(?:not found|not exist|not supported|unknown|invalid|no access|not have access)|"
                    r"(?:unknown|invalid|unsupported) model|not_found_error", re.I)
_SECRET = re.compile(r"(?:sk-|AIza|ya29\.|eyJ|gh[pousr]_)[\w.\-]{6,}|[\w.+-]+@[\w-]+\.[\w.]+|(?:bearer|key|token)[ =:]+[\w.\-]{12,}", re.I)
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-_])")


@dataclass
class Reply:
    text: str
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    context_tokens: int | None = None


@dataclass(frozen=True)
class Support:
    version: str
    missing: tuple[str, ...] = ()  # switches this version does not have
    closed: tuple[str, ...] = ()  # optional features to turn off


def failure(provider: str, text: str, status: int | None = None) -> ProviderError:
    """Sort a provider's own error message. The message is shown to the person, redacted, and never logged."""
    text = _ANSI.sub("", text or "").strip()
    if status == 429 or _QUOTA.search(text):
        reason = "quota"
    elif status in (401, 403):
        reason = "auth"
    elif status == 404 or _MODEL.search(text):
        reason = "model"
    elif status and status >= 500:
        reason = "network"
    elif _AUTH.search(text):
        reason = "auth"
    elif _NETWORK.search(text):
        reason = "network"
    else:
        reason = "failed"
    detail = _SECRET.sub("…", " ".join(text.split()))[:240]
    return ProviderError(reason, f"{provider} reported a problem ({reason})", provider, detail=detail)


def _json(provider: str, text: str) -> dict:
    try:
        data = json.loads(text)
    except ValueError:
        # Some versions print notices before the answer.
        start = text.find("\n{")
        try:
            data = json.loads(text[start + 1:]) if start >= 0 else None
        except ValueError:
            data = None
    if not isinstance(data, dict):
        raise ProviderError("output", f"{provider} did not finish its answer", provider)
    return data


def _count(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _breach(provider: str, what: str) -> ProviderError:
    return ProviderError("isolation", f"{provider} tried to use a tool", provider, detail=what[:60])


class Adapter:
    id: str
    name: str
    binary: str
    package: str | None = None
    own_env: tuple[str, ...] = ()  # its own settings and keys; nobody else's
    needs: tuple[str, ...] = ()  # switches that must appear in its help
    context_tokens = 128_000  # cautious: its real size is not published by the program
    models: tuple[str, ...] = ()  # names it documents; any other can be typed
    default_model = True  # works without naming one
    login = ""  # what the person runs, outside AIBook, to sign in
    api_only = False  # needs an API key billed by use; no subscription covers it

    version = Call(["--version"])
    help = Call(["--help"])
    extra: Call | None = None

    def support(self, version: str, help_text: str, extra: str = "") -> Support:
        number = re.search(r"\d+\.\d+[\w.\-]*", version)
        return Support(number[0] if number else "", tuple(f for f in self.needs if not re.search(re.escape(f) + r"(?![\w-])", help_text)))

    def session(self) -> Call | None:
        """A command that tells whether someone is signed in, without spending anything."""
        return None

    def signed_in(self, result: Result | None) -> bool | None:
        return None

    def ask(self, system: str, user: str, model: str | None, support: Support) -> Call:
        raise NotImplementedError

    def reply(self, result: Result) -> Reply:
        raise NotImplementedError


class Codex(Adapter):
    id, name, binary, package = "codex", "Codex", "codex", "@openai/codex"
    own_env = ("CODEX_HOME", "CODEX_API_KEY")
    needs = ("--ephemeral", "--sandbox", "--json", "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check",
             "--web-search", "--no-subagents", "--no-read-memories", "--disable")
    login = "codex login"
    help = Call(["exec", "--help"])
    extra = Call(["features", "list"])
    _close = ("shell_tool", "unified_exec", "apps", "plugins", "remote_plugin", "hooks", "multi_agent", "image_generation",
              "view_image", "browser_use", "browser_use_external", "in_app_browser", "computer_use", "tool_suggest",
              "memories", "goals", "skill_mcp_dependency_install", "sleep_tool", "standalone_web_search",
              "model_catalog_in_context", "model_catalog_lookup", "code_mode_host", "workspace_dependencies")

    def support(self, version, help_text, extra=""):
        base = super().support(version, help_text)
        known = {line.split()[0] for line in extra.splitlines() if line.split()}
        missing = base.missing if "shell_tool" in known else (*base.missing, "shell_tool")
        return Support(base.version, missing, tuple(f for f in self._close if f in known))

    def session(self):
        return Call(["login", "status"])

    def signed_in(self, result):
        return bool(os.environ.get("CODEX_API_KEY")) or result.code == 0

    def ask(self, system, user, model, support):
        args = ["exec", "--ephemeral", "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check",
                "--sandbox", "read-only", "--web-search", "disabled", "--no-subagents", "--no-read-memories",
                "--color", "never", "--json"]
        for feature in support.closed:
            args += ["--disable", feature]
        for setting in ('approval_policy="never"', "project_doc_max_bytes=0", "skills.include_instructions=false",
                        "skills.bundled.enabled=false", "model_instructions_file={system.md}"):
            args += ["-c", setting]
        if model:
            args += ["--model", model]
        return Call([*args, "-"], user, {"system.md": system})

    def reply(self, result):
        text, usage, error = None, {}, ""
        finished = False
        for line in result.stdout.splitlines():
            if not line.strip().startswith("{"):
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue  # a cut line: `finished` decides
            kind, item = event.get("type"), event.get("item") or {}
            if kind and kind.startswith("item."):
                if item.get("type") not in ("agent_message", "reasoning", "error"):
                    raise _breach(self.id, str(item.get("type")))
                if kind == "item.completed" and item.get("type") == "agent_message":
                    text = str(item.get("text") or "")
            elif kind == "turn.completed":
                usage, finished = event.get("usage") or {}, True
            elif kind == "turn.failed":
                error = str((event.get("error") or {}).get("message") or "failed")
            elif kind == "error":
                error = error or str(event.get("message") or "")
        if finished and text is not None:
            return Reply(text, _count(usage.get("input_tokens")), _count(usage.get("output_tokens")))
        if error or result.code:
            raise failure(self.id, error or result.stderr[-600:])
        raise ProviderError("output", "codex did not finish its answer", self.id)


class ClaudeCode(Adapter):
    id, name, binary, package = "claude", "Claude Code", "claude", "@anthropic-ai/claude-code"
    own_env = ("CLAUDE_CONFIG_DIR", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN")
    needs = ("--print", "--output-format", "--tools", "--safe-mode", "--restricted", "--strict-mcp-config",
             "--disable-slash-commands", "--no-session-persistence", "--system-prompt")
    context_tokens = 200_000
    models = ("sonnet", "opus", "haiku")
    login = "claude auth login"
    _env = {"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1", "CLAUDE_CODE_MAX_RETRIES": "0"}

    def session(self):
        return Call(["auth", "status"], env=self._env)

    def signed_in(self, result):
        try:
            return bool(json.loads(result.stdout).get("loggedIn"))
        except (ValueError, AttributeError):
            return None

    def ask(self, system, user, model, support):
        # Not --bare: it would ignore the account the person signed in with.
        args = ["-p", "--output-format", "json", "--tools", "", "--safe-mode", "--restricted", "--strict-mcp-config",
                "--disable-slash-commands", "--no-session-persistence", "--no-chrome", "--permission-prompts", "none",
                "--system-prompt-file", "{system.md}"]
        if model:
            args += ["--model", model]
        return Call(args, user, {"system.md": system}, self._env)

    def reply(self, result):
        if not result.stdout.strip() and result.code:
            raise failure(self.id, result.stderr[-600:])
        data = _json(self.id, result.stdout)
        if data.get("permission_denials") or (_count(data.get("num_turns")) or 0) > 1:
            raise _breach(self.id, "tool")
        if data.get("is_error") or result.code or not isinstance(data.get("result"), str):
            raise failure(self.id, str(data.get("result") or result.stderr[-600:]), _count(data.get("api_error_status")))
        usage = data.get("usage") or {}
        read = [_count(usage.get(k)) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")]
        window = next((_count(m.get("contextWindow")) for m in (data.get("modelUsage") or {}).values() if isinstance(m, dict)), None)
        return Reply(data["result"], sum(n or 0 for n in read) if read[0] is not None else None,
                     _count(usage.get("output_tokens")), window)


class GeminiApi(Adapter):
    id, name, binary = "gemini-api", "Gemini API", "gemini-api"
    own_env = ("GEMINI_API_KEY", "GEMINI_NO_KEYRING", "GEMINI_USER_PROJECT")
    needs = ("--stdin", "--stream", "--body", "--store", "--model")
    context_tokens = 200_000
    models = ("gemini-pro-latest", "gemini-flash-latest", "gemini-flash-lite-latest")
    login = "gemini-api auth login"
    api_only = True
    version = Call(["version"])
    help = Call(["generate", "--help"])

    def session(self):
        return Call(["whoami", "--output-format", "json", "--no-interactive"])

    def signed_in(self, result):
        try:
            found = json.loads(result.stdout)["credentials"]
            return any(c.get("source") != "unset" for c in found.values())
        except (ValueError, KeyError, AttributeError):
            return None

    def ask(self, system, user, model, support):
        # `store` is on by default in this API: the book must not stay on their servers.
        body = json.dumps({"system_instruction": system, "store": False, "stream": False}, ensure_ascii=False)
        args = ["generate", "--stdin", "--body", "@{body.json}", "--output-format", "json", "--no-interactive", "--color", "never"]
        if model:
            args += ["--model", model]
        return Call(args, user, {"body.json": body})

    def reply(self, result):
        if result.code:
            try:
                data = json.loads(result.stderr[result.stderr.index("{"):])
                error = data.get("error") or {}
                message = str(error.get("message") or data.get("message") or "")
                status = 401 if result.code == 3 else _count(error.get("code"))
            except (ValueError, AttributeError):
                message, status = result.stderr[-600:], 401 if result.code == 3 else None
            raise failure(self.id, message, status)
        data = _json(self.id, result.stdout)
        texts = []
        for step in data.get("steps") or [{"type": "model_output", "content": data.get("outputs") or []}]:
            if step.get("type") in ("user_input", "thought"):
                continue
            if step.get("type") != "model_output":
                raise _breach(self.id, str(step.get("type")))
            texts += [str(c.get("text") or "") for c in step.get("content") or [] if c.get("type") == "text"]
        if data.get("status") not in (None, "completed", "incomplete"):
            raise ProviderError("output", "gemini-api did not finish its answer", self.id)
        usage = data.get("usage") or {}
        return Reply("".join(texts), _count(usage.get("total_input_tokens")), _count(usage.get("total_output_tokens")))


class GeminiCli(Adapter):
    """The older agent. It only answers without tools under settings of ours, and
    those leave out the person's Google session: it needs GEMINI_API_KEY."""
    id, name, binary, package = "gemini", "Gemini CLI", "gemini", "@google/gemini-cli"
    own_env = ("GEMINI_API_KEY", "GOOGLE_GEMINI_BASE_URL")
    needs = ("--prompt", "--output-format", "--approval-mode", "--model")
    context_tokens = 200_000
    models = ("gemini-pro-latest", "gemini-flash-latest")
    default_model = False
    login = "GEMINI_API_KEY"
    api_only = True
    _settings = {"security": {"auth": {"selectedType": "gemini-api-key"}}, "tools": {"core": ["none"]}, "mcp": {"allowed": []},
                 "hooksConfig": {"enabled": False}, "skills": {"enabled": False}, "experimental": {"enableAgents": False},
                 "privacy": {"usageStatisticsEnabled": False}, "telemetry": {"enabled": False},
                 "general": {"maxAttempts": 1, "enableAutoUpdate": False, "enableAutoUpdateNotification": False}}

    def signed_in(self, result):
        return bool(os.environ.get("GEMINI_API_KEY"))

    def ask(self, system, user, model, support):
        args = ["-p", "", "--output-format", "json", "--approval-mode", "plan"]
        if model:
            args += ["--model", model]
        return Call(args, user, {".gemini/settings.json": json.dumps(self._settings), "system.md": system},
                    {"GEMINI_CLI_HOME": "{private}", "GEMINI_SYSTEM_MD": "{system.md}", "GEMINI_CLI_TRUST_WORKSPACE": "true"})

    def reply(self, result):
        if result.code:
            try:
                start = result.stderr.rindex('{\n  "session_id"')  # after its own traces
                error = json.loads(result.stderr[start:]).get("error") or {}
                message, status = str(error.get("message") or ""), _count(error.get("code"))
            except (ValueError, AttributeError):
                message, status = result.stderr[-600:], None
            raise failure(self.id, message, 401 if result.code == 41 else status if status and status >= 400 else None)
        data = _json(self.id, result.stdout)
        stats = data.get("stats") or {}
        if ((stats.get("tools") or {}).get("totalCalls") or 0) > 0:
            raise _breach(self.id, "tool")
        if not isinstance(data.get("response"), str):
            raise ProviderError("output", "gemini did not finish its answer", self.id)
        used = [m.get("tokens") or {} for m in (stats.get("models") or {}).values() if isinstance(m, dict)]
        return Reply(data["response"], sum(_count(u.get("prompt")) or 0 for u in used) or None,
                     sum(_count(u.get("candidates")) or 0 for u in used) or None)


ADAPTERS: dict[str, Adapter] = {a.id: a for a in (Codex(), ClaudeCode(), GeminiApi(), GeminiCli())}
MODEL_RE = r"^[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,79}$"


def clean(text: str) -> str:
    return _ANSI.sub("", text).strip()
