"""A stand-in for llama-server that "translates" by tagging text, and records what it was asked."""

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SEG = re.compile(r'<seg id="(\d+)"[^>]*>(.*?)</seg>', re.S)


def mark(text: str) -> str:
    """Same length and markup, unmistakably not the original."""
    return re.sub(r"(<[^>]*>|\{v\d+\}|⟦[^⟧]*⟧)|([aeiou])", lambda m: m[1] or {"a": "á", "e": "é", "i": "í", "o": "ó", "u": "ú"}[m[2]], text)


def to_translate(prompt: str) -> list[str]:
    """The texts a request asks for, without its context."""
    if "JSON" in prompt and '"input"' in prompt:
        return [i["input"] for i in json.JSONDecoder().raw_decode(prompt[prompt.rindex("[\n  {"):])[0]]
    return [t for _, t in SEG.findall(prompt)] or [prompt.rsplit("\n\n", 1)[-1]]


def answer(prompt: str, translate=mark) -> str:
    if "JSON" in prompt and '"input"' in prompt:  # BabelDOC, a batch of paragraphs
        start = prompt.rindex("[\n  {")
        items, _ = json.JSONDecoder().raw_decode(prompt[start:])
        return json.dumps([{"id": i["id"], "output": translate(i["input"])} for i in items], ensure_ascii=False)
    segs = SEG.findall(prompt)
    if segs:
        return "\n".join(f'<seg id="{i}">{translate(t)}</seg>' for i, t in segs)
    return translate(prompt.rsplit("\n\n", 1)[-1])


class FakeLLM:
    """Quacks like LlamaServerManager, over a real local HTTP server."""

    config = None
    log_tail: list[str] = []

    def __init__(self, translate=mark, fail_after: int | None = None):
        self.prompts: list[str] = []
        self.running = True
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                prompt = "\n\n".join(m["content"] for m in body.get("messages", []))
                fake.prompts.append(prompt)
                failed = fail_after is not None and len(fake.prompts) > fail_after
                data = json.dumps({"id": "x", "object": "chat.completion", "created": 0, "model": "local", "choices": [
                    {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": answer(prompt, translate)}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20}}).encode()
                self.send_response(400 if failed else 200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._http.serve_forever, daemon=True).start()
        self.base_url = f"http://127.0.0.1:{self._http.server_port}"

    async def ensure(self, _config):
        from folio_engine.llm.client import LLMClient

        return LLMClient(self.base_url)

    async def stop(self):
        pass

    async def generation_rate(self):
        return None

    def close(self):
        self._http.shutdown()
