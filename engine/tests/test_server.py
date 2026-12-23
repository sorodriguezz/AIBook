import os
import tempfile

os.environ.setdefault("FOLIO_DATA_DIR", tempfile.mkdtemp())
os.environ.setdefault("FOLIO_TOKEN", "test")

from fastapi.testclient import TestClient  # noqa: E402

from folio_engine.server import app  # noqa: E402


def test_webview2_private_network_preflight():
    # WebView2 sends this before every call from the Windows app to 127.0.0.1;
    # a 400 here surfaces in the UI as "TypeError: Failed to fetch".
    r = TestClient(app).options("/jobs", headers={
        "Origin": "http://tauri.localhost",
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "x-folio-token,content-type",
        "Access-Control-Request-Private-Network": "true",
    })
    assert r.status_code == 200
    assert r.headers["access-control-allow-private-network"] == "true"
    assert r.headers["access-control-allow-origin"] == "http://tauri.localhost"


def _client():
    return TestClient(app, headers={"x-folio-token": os.environ["FOLIO_TOKEN"]})


def test_models_are_local_unless_said_otherwise():
    from pydantic import TypeAdapter, ValidationError

    from folio_engine.server import CliSpec, ModelConfig, ModelSpec

    parse = TypeAdapter(ModelConfig).validate_python
    assert isinstance(parse({"model_path": "/m.gguf"}), ModelSpec)  # what earlier versions of the app send
    assert isinstance(parse({"kind": "cli", "provider": "codex"}), CliSpec)
    for bad in ({"provider": "bash"}, {"provider": "codex", "model": "--yolo"}, {"provider": "codex", "model": "a b"},
                {"provider": "../codex"}, {"provider": "claude", "max_requests": 0}):
        try:
            parse({"kind": "cli", **bad})
        except ValidationError:
            continue
        raise AssertionError(bad)


def test_a_book_needs_permission_before_it_is_queued(tmp_path):
    from .make_fixtures import make_epub

    book = str(make_epub(tmp_path / "b.epub"))
    settings = {"path": book, "src": "en", "tgt": "es", "quality": "high", "model": {"kind": "cli", "provider": "claude"}}
    with _client() as client:
        for url in ("/jobs", "/sample"):
            r = client.post(url, json=settings)
            assert (r.status_code, r.json()["detail"]["code"]) == (409, "provider_consent"), r.text
        assert client.get("/jobs").json() == []
        given = client.post("/consents", json={"path": book, "provider": "claude", "scopes": ["analysis", "translation"]})
        assert given.json() == ["analysis", "translation"]
        assert client.post("/sample", json=settings).status_code == 409  # a sample is another matter
        assert client.request("DELETE", "/consents", params={"path": book, "provider": "claude"}).status_code == 200
        assert client.get("/consents", params={"path": book, "provider": "claude"}).json() == []
        assert client.post("/providers/bash/probe", json={}).status_code == 404
    assert TestClient(app).get("/providers").status_code == 401


def test_changing_provider_is_explicit_and_needs_permission(tmp_path, monkeypatch):
    from folio_engine import server

    from .make_fixtures import make_epub

    book = str(make_epub(tmp_path / "b.epub"))

    async def stay(self, job_id):
        pass

    monkeypatch.setattr("folio_engine.jobs.JobRunner.enqueue", stay)
    with _client() as client:
        job = server.state.store.create_job(input_path=book, format="epub", src="en", tgt="es", quality="fast", model_id="qwen", status="paused",
                                            options={"model_path": "/m.gguf", "ctx_size": 8192, "gpu_layers": 20, "low_memory": True, "book_type": "technical"})
        url = f"/jobs/{job['id']}/resume"
        assert client.post(url, json={"model_path": "/moved.gguf"}).status_code == 200  # as before
        assert server.state.store.get_job(job["id"])["options"] == {**job["options"], "model_path": "/moved.gguf"}
        spec = {"kind": "cli", "provider": "codex", "model": "x", "max_requests": 9}
        assert client.post(url, json=spec).json()["detail"]["code"] == "provider_consent"
        assert server.state.store.get_job(job["id"])["model_id"] == "qwen"
        client.post("/consents", json={"path": book, "provider": "codex", "scopes": ["translation"]})
        assert client.post(url, json=spec).status_code == 200
        now = server.state.store.get_job(job["id"])
        assert now["model_id"] == "codex:x" and now["options"] == {"book_type": "technical", **spec}
        client.post(url + "?model_id=gemma", json={"model_path": "/g.gguf"})
        now = server.state.store.get_job(job["id"])
        assert now["model_id"] == "gemma" and now["options"]["kind"] == "local" and "provider" not in now["options"]
        server.state.store.delete_job(job["id"])
