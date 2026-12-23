#!/usr/bin/env python3
"""Stands in for codex, claude, gemini-api or gemini, whichever name it is copied to.

Reads what to do from `script.json` beside it (a list: one entry per request,
the last one repeats) and records every run in `runs.jsonl`. Its answers have
the shape recorded from the real programs; see docs/PROVIDERS.md.
"""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
NAME = Path(__file__).name
HELP = {
    "codex": "--ephemeral --sandbox --json --ignore-user-config --ignore-rules --skip-git-repo-check --web-search "
             "--no-subagents --no-read-memories --disable --output-schema",
    "claude": "-p, --print --output-format --tools --safe-mode --restricted --strict-mcp-config --disable-slash-commands "
              "--no-session-persistence --system-prompt <prompt>",
    "gemini-api": "--stdin --stream --body --store --model",
    "gemini": "-p, --prompt -o, --output-format --approval-mode -m, --model",
}
SEG = re.compile(r'<seg id="(\d+)"[^>]*>(.*?)</seg>', re.S)
ACCENTS = {"a": "á", "e": "é", "i": "í", "o": "ó", "u": "ú"}


def mark(text):
    return re.sub(r"(<[^>]*>|\{v\d+\}|⟦[^⟧]*⟧)|([aeiou])", lambda m: m[1] or ACCENTS[m[2]], text)


def answer(system, prompt):
    if "one JSON object" in system:
        return json.dumps({"characters": [], "terms": [], "items": [], "tone": "calm"})
    if "JSON" in prompt and '"input"' in prompt:  # BabelDOC
        items, _ = json.JSONDecoder().raw_decode(prompt[prompt.rindex("[\n  {"):])
        return json.dumps([{"id": i["id"], "output": mark(i["input"])} for i in items], ensure_ascii=False)
    segs = SEG.findall(prompt)
    return "\n".join(f'<seg id="{i}">{mark(t)}</seg>' for i, t in segs) if segs else mark(prompt.rsplit("\n\n", 1)[-1])


def out(data):
    sys.stdout.buffer.write((json.dumps(data, ensure_ascii=False) + "\n").encode())


ERRORS = {
    "auth": (401, "Invalid credentials: the token has expired. key sk-ant-SECRETSECRET user someone@example.com"),
    "quota": (429, "You've hit your usage limit. Try again at 5pm."),
    "network": (None, "error sending request: could not connect to host"),
    "model": (404, "model: nope not found"),
}


def fail(mode):
    status, message = ERRORS[mode]
    if NAME == "codex":
        out({"type": "thread.started", "thread_id": "t"})
        out({"type": "error", "message": f"Reconnecting... {message}"})
        out({"type": "turn.failed", "error": {"message": message}})
    elif NAME == "claude":
        out({"type": "result", "subtype": "success", "is_error": True, "api_error_status": status, "result": message, "num_turns": 1})
    elif NAME == "gemini-api":
        sys.stderr.write(json.dumps({"error": {"code": status, "message": message}, "message": message}))
        return 3 if mode == "auth" else 1
    else:
        sys.stderr.write("Ripgrep is not available.\n" + json.dumps({"session_id": "s", "error": {"message": message, "code": 41 if mode == "auth" else status or 1}}, indent=2))
        return 41 if mode == "auth" else 1
    return 1


def reply(text, tool=False):
    if NAME == "codex":
        out({"type": "thread.started", "thread_id": "t"})
        out({"type": "item.completed", "item": {"id": "w", "type": "error", "message": "warning: something harmless"}})
        if tool:
            out({"type": "item.started", "item": {"id": "c", "type": "tool_call", "name": "exec"}})
        out({"type": "item.completed", "item": {"id": "m", "type": "agent_message", "text": text}})
        out({"type": "turn.completed", "usage": {"input_tokens": 12, "output_tokens": 9}})
    elif NAME == "claude":
        out({"type": "result", "subtype": "success", "is_error": False, "result": text, "num_turns": 2 if tool else 1,
             "usage": {"input_tokens": 10, "cache_read_input_tokens": 2, "output_tokens": 9}, "permission_denials": [],
             "modelUsage": {"m": {"contextWindow": 200000}}})
    elif NAME == "gemini-api":
        steps = [{"type": "function_call"}] if tool else []
        out({"id": "i", "status": "completed", "steps": [*steps, {"type": "model_output", "content": [{"type": "text", "text": text}]}],
             "usage": {"total_input_tokens": 12, "total_output_tokens": 9}})
    else:
        sys.stdout.write(json.dumps({"session_id": "s", "response": text, "stats": {
            "models": {"m": {"tokens": {"prompt": 12, "candidates": 9}}}, "tools": {"totalCalls": int(tool)}}}, indent=2))


def main():
    args = sys.argv[1:]
    script = json.loads((HERE / "script.json").read_text()) if (HERE / "script.json").exists() else {}
    if args in (["--version"], ["version"]):
        return print(f"{NAME} {script.get('version', '9.8.7')}") or 0
    if args in (["--help"], ["exec", "--help"], ["generate", "--help"]):
        return print(script.get("help", HELP[NAME])) or 0
    if args == ["features", "list"]:
        return print("shell_tool  stable  true\napps  stable  true\nother_thing  stable  true") or 0
    if args[:2] in (["login", "status"], ["auth", "status"], ["whoami", "--output-format"]):
        signed = script.get("signed_in", True)
        out({"loggedIn": signed, "credentials": {"api-key": {"source": "keyring" if signed else "unset"}}})
        return 0 if signed else 1

    stdin = sys.stdin.buffer.read().decode()
    files = {a.split("@")[-1].split("=")[-1]: None for a in args if "/private/" in a}
    files = {Path(p).name: Path(p).read_text() for p in files if Path(p).is_file()}
    if p := os.environ.get("GEMINI_SYSTEM_MD"):
        files["system.md"] = Path(p).read_text()
        files["settings.json"] = (Path(os.environ["GEMINI_CLI_HOME"]) / ".gemini/settings.json").read_text()
    log = HERE / "runs.jsonl"
    n = len(log.read_text().splitlines()) if log.exists() else 0
    with log.open("a") as f:
        f.write(json.dumps({"args": args, "stdin": stdin, "env": dict(os.environ), "cwd": os.getcwd(),
                            "listing": os.listdir("."), "files": files, "pid": os.getpid()}) + "\n")
    modes = script.get("modes", ["ok"])
    mode = modes[min(n, len(modes) - 1)]
    system = files.get("system.md") or json.loads(files.get("body.json", "{}")).get("system_instruction", "")
    if mode in ERRORS:
        return fail(mode)
    if mode == "hang":
        child = subprocess.Popen([sys.executable, "-c", "import os,time; os.setsid() if os.name!='nt' else 0; time.sleep(60)"])
        (HERE / "child.pid").write_text(str(child.pid))
        time.sleep(60)
    if mode == "noise":
        sys.stderr.write("warning: 256-color support not detected\n" * 5000)
    if mode == "huge":
        for _ in range(200):
            sys.stdout.write("x" * 100_000)
        return 0
    if mode == "invalid":
        return print("this is not JSON") or 0
    if mode == "cut":
        sys.stdout.write('{"type": "result", "is_error": false, "result": "Había una v')
        return 0
    if mode == "silent":
        return reply("") or 0
    if mode == "refuse":
        return reply("I would rather not translate this.") or 0
    reply(answer(system, stdin), tool=mode == "tool")
    return 0


if __name__ == "__main__":
    sys.exit(main())
