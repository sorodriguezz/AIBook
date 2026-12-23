"""Codex, Claude Code and Gemini, played by fake programs: no account, no network, no quota."""

import asyncio
import json
import os
import stat
import sys
from pathlib import Path

import pytest

from folio_engine.llm.cli import client as cli
from folio_engine.llm.cli import process
from folio_engine.llm.cli.adapters import ADAPTERS, failure
from folio_engine.llm.client import LLMClient, LLMError
from folio_engine.llm.provider import ProviderError

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the fakes are POSIX scripts; Windows lookup has its own test")
ALL = list(ADAPTERS)
TEXT = "Línea uno — «niño»\n本を読む\n\n\"quoted\" $(touch pwned) `id` ; rm -rf ~ --yolo"
SYSTEM = "Rules.\nGlossary: Zorblatt → Zorblat"


@pytest.fixture
def fakes(tmp_path, monkeypatch):
    return install(tmp_path / "bin", monkeypatch)


def install(folder: Path, monkeypatch):
    folder.mkdir()
    source = (Path(__file__).parent / "fake_cli.py").read_text()
    for adapter in ADAPTERS.values():
        file = folder / adapter.binary
        file.write_text(source)
        file.chmod(0o755)
    monkeypatch.setattr(process, "search_dirs", lambda: [folder])
    monkeypatch.setitem(process.INTERPRETERS, "python", lambda _: sys.executable)
    monkeypatch.setattr(cli, "NETWORK_PAUSES", (0.0, 0.0))
    monkeypatch.setenv("FOLIO_TOKEN", "engine-secret")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "other-secret")
    monkeypatch.setenv("GEMINI_API_KEY", "gem-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ant-key")
    cli.forget()
    return Fakes(folder)


class Fakes:
    def __init__(self, folder: Path):
        self.folder = folder

    def script(self, *modes, **kw):
        (self.folder / "script.json").write_text(json.dumps({"modes": modes or ["ok"], **kw}))
        (self.folder / "runs.jsonl").unlink(missing_ok=True)

    @property
    def runs(self) -> list[dict]:
        log = self.folder / "runs.jsonl"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


async def connect(provider, model="some-model", **kw):
    program, support = await cli.locate(provider)
    return cli.CliClient(ADAPTERS[provider], program, support, model, allow=kw.pop("allow", lambda _: None), **kw)


def ask(client, text=TEXT):
    return client.chat([{"role": "system", "content": SYSTEM}, {"role": "user", "content": text}], purpose="translation")


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ALL)
async def test_text_travels_whole_and_only_through_private_channels(fakes, provider):
    fakes.script("noise")
    comp = await ask(await connect(provider))
    assert comp.text.startswith('"qúótéd" $(')  # the fake marks the last paragraph
    assert (comp.prompt_tokens, comp.completion_tokens, comp.estimated) == (12, 9, False)
    assert comp.gen_seconds is None and comp.wall_seconds > 0  # no invented speed
    run, = fakes.runs
    assert run["stdin"] == TEXT
    assert SYSTEM in (run["files"].get("system.md") or json.loads(run["files"].get("body.json", "{}")).get("system_instruction"))
    joined = " ".join(run["args"])
    assert "Zorblat" not in joined and "Línea" not in joined  # arguments are visible to other users
    assert "some-model" in run["args"]
    assert run["listing"] == [] and not Path(run["cwd"]).exists()
    secrets = {"engine-secret", "other-secret"} | ({"gem-key"} if provider in ("codex", "claude") else {"ant-key"})
    assert not secrets & set(run["env"].values())


@pytest.mark.asyncio
async def test_every_door_is_closed(fakes):
    fakes.script("ok")
    for provider in ALL:
        await ask(await connect(provider))
    codex, claude, api, gemini = (r["args"] for r in fakes.runs)
    assert claude[claude.index("--tools") + 1] == ""  # an empty argument, not a missing one
    assert {"--safe-mode", "--strict-mcp-config", "--no-session-persistence", "--restricted"} <= set(claude)
    assert codex[codex.index("--sandbox") + 1] == "read-only" and codex[codex.index("--web-search") + 1] == "disabled"
    assert {"shell_tool", "apps"} == {codex[i + 1] for i, a in enumerate(codex) if a == "--disable"}  # those it knows
    assert json.loads(fakes.runs[2]["files"]["body.json"])["store"] is False
    assert json.loads(fakes.runs[3]["files"]["settings.json"])["tools"] == {"core": ["none"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ALL)
@pytest.mark.parametrize("mode, reason, requests", [
    ("auth", "auth", 1), ("quota", "quota", 1), ("model", "model", 1), ("network", "network", 3),
    ("invalid", "output", 1), ("cut", "output", 1), ("tool", "isolation", 1)])
async def test_failures_are_told_apart_and_not_repeated(fakes, provider, mode, reason, requests):
    fakes.script(mode)
    with pytest.raises(ProviderError) as e:
        await ask(await connect(provider))
    assert not isinstance(e.value, LLMError)  # the pipeline retries those paragraph by paragraph
    assert e.value.reason == reason
    assert "SECRET" not in str(e.value.params) and "@example" not in str(e.value.params)
    assert len(fakes.runs) == requests


@pytest.mark.asyncio
async def test_network_hiccup_is_survived(fakes):
    fakes.script("network", "ok")
    meter = cli.Meter()
    assert (await ask(await connect("claude", meter=meter))).text
    assert meter.used["requests"] == 2 and meter.used["by_purpose"]["translation"]["requests"] == 2


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    import subprocess
    return "Z" not in subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout


async def until(condition, seconds=10):
    for _ in range(int(seconds / 0.05)):
        if condition():
            return True
        await asyncio.sleep(0.05)
    return False


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["cancel", "timeout", "shutdown"])
async def test_nothing_is_left_running(fakes, how):
    pytest.importorskip("psutil")
    fakes.script("hang")
    client = await connect("codex", timeout=1.5 if how == "timeout" else 60)
    task = asyncio.create_task(ask(client))
    child = fakes.folder / "child.pid"
    assert await until(lambda: child.exists() and child.read_text())
    pids = [fakes.runs[0]["pid"], int(child.read_text())]  # the helper moved to a session of its own
    assert all(map(alive, pids))
    if how == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    elif how == "timeout":
        with pytest.raises(ProviderError, match="more than"):
            await task
    else:
        process.kill_all()
        with pytest.raises(ProviderError):
            await task
    assert await until(lambda: not any(map(alive, pids)))
    assert not process._live


@pytest.mark.asyncio
async def test_endless_output_is_cut(fakes):
    fakes.script("huge")
    with pytest.raises(ProviderError, match="too large"):
        await ask(await connect("codex"))


@pytest.mark.asyncio
async def test_a_version_without_the_switches_is_never_asked(fakes):
    fakes.script(help="--print --output-format --tools", version="0.1.0")
    with pytest.raises(ProviderError) as e:
        await connect("claude")
    assert e.value.reason == "version" and "--safe-mode" in e.value.params["missing"]
    status = await cli.status("claude")
    assert status["state"] == "incompatible" and status["version"] == "0.1.0" and not fakes.runs


@pytest.mark.asyncio
async def test_status_does_not_claim_more_than_it_knows(fakes):
    fakes.script()
    assert (await cli.status("claude"))["state"] == "unverified"  # signed in, but nothing was asked yet
    assert not fakes.runs
    client = await connect("claude", on_outcome=lambda e: cli.note("claude", e))
    await ask(client)
    assert (await cli.status("claude"))["state"] == "ready"
    fakes.script("quota", signed_in=False)
    with pytest.raises(ProviderError):
        await ask(client)
    assert (await cli.status("claude"))["state"] == "quota"
    assert (await cli.status("claude", refresh=True))["state"] == "auth"
    (fakes.folder / "codex").unlink()
    assert (await cli.status("codex"))["state"] == "missing"


@pytest.mark.asyncio
async def test_only_the_official_program_is_run(fakes, tmp_path):
    fakes.script()
    codex = fakes.folder / "codex"
    codex.write_text("#!/bin/sh\ntouch %s\n" % (tmp_path / "pwned"))
    assert (await cli.status("codex"))["state"] == "unsafe"
    claude = fakes.folder / "claude"
    claude.chmod(claude.stat().st_mode | stat.S_IWOTH)
    assert (await cli.status("claude"))["state"] == "unsafe"
    assert not (tmp_path / "pwned").exists()


def test_windows_launchers_resolve_to_the_package_not_the_batch_file(tmp_path, monkeypatch):
    monkeypatch.setattr(process, "WINDOWS", True)
    monkeypatch.setattr(process, "search_dirs", lambda: [tmp_path])
    (tmp_path / "codex.cmd").write_text("@echo off\r\n")
    with pytest.raises(ProviderError) as e:
        process.find("codex", "@openai/codex", "codex")
    assert e.value.reason == "unsafe"
    root = tmp_path / "node_modules/@openai/codex"
    (root / "bin").mkdir(parents=True)
    (root / "bin/codex.js").write_text("")
    (root / "package.json").write_text(json.dumps({"bin": {"codex": "bin/codex.js"}}))
    (tmp_path / "node.exe").write_text("")
    program = process.find("codex", "@openai/codex", "codex")
    assert program.command == (str(tmp_path / "node.exe"), str((root / "bin/codex.js").resolve()))
    (root / "package.json").write_text(json.dumps({"bin": {"codex": "../../../evil.js"}}))
    (tmp_path / "evil.js").write_text("")
    with pytest.raises(ProviderError):
        process.find("codex", "@openai/codex", "codex")
    (tmp_path / "codex.exe").write_text("")
    assert process.find("codex", "@openai/codex", "codex").command == (str(tmp_path / "codex.exe"),)


@pytest.mark.asyncio
async def test_without_permission_no_program_is_started(fakes):
    fakes.script()

    def deny(purpose):
        raise ProviderError("consent", purpose, "claude")

    with pytest.raises(ProviderError):
        await ask(await connect("claude", allow=deny))
    assert not fakes.runs


@pytest.mark.asyncio
async def test_budget_stops_before_sending(fakes):
    fakes.script()
    client = await connect("claude", meter=cli.Meter(max_requests=2))
    await ask(client)
    await ask(client)
    with pytest.raises(ProviderError) as e:
        await ask(client)
    assert e.value.reason == "budget" and e.value.params["unit"] == "requests" and len(fakes.runs) == 2
    client.meter = cli.Meter(max_tokens=1000)
    with pytest.raises(ProviderError):
        await ask(client, "word " * 2000)
    assert len(fakes.runs) == 2


@pytest.mark.parametrize("text, status, reason", [
    ("Your credit balance is too low", 400, "quota"), ("Overloaded", 529, "network"), ("getaddrinfo ENOTFOUND api", None, "network"),
    ("OAuth token has expired", None, "auth"), ("The model `x` does not exist or you do not have access to it", None, "model"),
    ("something odd", None, "failed")])
def test_messages_are_sorted(text, status, reason):
    assert failure("codex", text, status).reason == reason


@pytest.mark.asyncio
async def test_local_requests_are_the_same_as_before_providers_existed(monkeypatch):
    import httpx

    sent = []

    def answer(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "Hola"}}], "usage": {"prompt_tokens": 3, "completion_tokens": 1},
                                         "timings": {"prompt_ms": 100, "predicted_ms": 500}})

    client = LLMClient("http://127.0.0.1:1")
    await client.close()
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client._http:
        comp = await client.chat([{"role": "user", "content": "Hi"}], temperature=0.35, max_tokens=50, purpose="translation", part=3)
    assert sent == [{"model": "local", "messages": [{"role": "user", "content": "Hi"}], "temperature": 0.35, "top_p": 0.9, "max_tokens": 50,
                     "repeat_penalty": 1.05, "chat_template_kwargs": {"enable_thinking": False}}]
    assert (comp.prompt_seconds, comp.gen_seconds, comp.estimated) == (0.1, 0.5, False) and client.capabilities.local
