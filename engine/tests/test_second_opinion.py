"""A second model for the few passages in doubt: what is chosen, what is sent, and who decides."""

import os
import re
import sys
import tempfile

os.environ.setdefault("FOLIO_DATA_DIR", tempfile.mkdtemp())
os.environ.setdefault("FOLIO_TOKEN", "test")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from folio_engine import editing, second_opinion, server  # noqa: E402
from folio_engine.errors import UserError  # noqa: E402
from folio_engine.formats.ocr import Block  # noqa: E402
from folio_engine.formats.page_analysis import PageAnalysis  # noqa: E402
from folio_engine.llm import backends  # noqa: E402
from folio_engine.llm.client import Completion  # noqa: E402
from folio_engine.llm.provider import ProviderError  # noqa: E402
from folio_engine.store import Store  # noqa: E402
from folio_engine.translate.segments import Segment  # noqa: E402

from .make_fixtures import make_epub  # noqa: E402
from .test_cli_providers import fakes  # noqa: E402,F401

BIBLE = {"characters": [], "terms": [{"source": "Night Watch", "target": "Guardia de la Noche"}, {"source": "sword", "target": "espada"}]}
BOOK = {  # id: (source, translation)
    "good": ("The rain fell all night over the harbour.", "La lluvia cayó toda la noche sobre el puerto."),
    "numbers": ("She counted 14 ships and 3 boats.", "Contó 41 barcos y 3 botes."),
    "omission": ("The captain walked slowly to the window, opened it, and stood there for a long time while the storm "
                 "broke over the city and the bells began to ring.", "El capitán caminó."),
    "terms": ("The Night Watch closed the gates.", "Los vigilantes cerraron las puertas."),
    "format": ("He said ⟦1⟧never⟦/1⟧ and left.", "Dijo nunca y se fue."),
    "edited": ("There were 9 of them in the hall.", "Eran nueve o diez en la sala."),
}


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path / "folio.db")
    yield store
    store.close()


@pytest.fixture
def job(store, tmp_path):
    return fill(store, make_epub(tmp_path / "book.epub"))


def fill(store, path):
    job = store.create_job(format="epub", input_path=str(path), title="T", src="en", tgt="es", quality="high", model_id="local",
                           status="done", bible=BIBLE, options={"model_path": "/m/local.gguf", "output_dir": str(path.parent)})
    store.add_segments(job["id"], [Segment(k, 0, "para", s) for k, (s, _) in BOOK.items()])
    for k, (_, t) in BOOK.items():
        store.save_final(job["id"], k, t)
    store.save_edit(job["id"], "edited", BOOK["edited"][1])
    return store.get_job(job["id"])


class Other:
    """Another model; keeps what it was sent."""

    def __init__(self, answer=lambda i, text: f"[{text}]", fail_at=None):
        self.sent, self.answer, self.fail_at = [], answer, fail_at

    async def connect(self):
        return self

    async def chat(self, messages, **kw):
        if self.fail_at == len(self.sent):
            raise ProviderError("quota", "limit", "claude")
        assert kw["purpose"] == "second_opinion"
        self.sent.append({"system": messages[0]["content"], "user": messages[1]["content"]})

        parts = re.findall(r'<seg id="(\d+)">(.*?)</seg>', messages[1]["content"], re.S)
        return Completion("\n".join(f'<seg id="{i}">{self.answer(i, t)}</seg>' for i, t in parts), 10, 10, None, None, 1.0)


def by_id(items):
    return {d["seg_id"]: d for d in items}


def test_only_concrete_doubts_are_offered(store, job):
    found = by_id(second_opinion.doubts(store, job))
    assert {k: d["kinds"] for k, d in found.items()} == {"numbers": ["numbers"], "omission": ["omission"], "terms": ["terms"], "format": ["format"]}
    assert found["terms"]["terms"] == ["Night Watch"]


def test_a_misread_page_is_pointed_out_first(store, job):
    store.save_page_analysis(job["id"], PageAnalysis(4, "scanned", 400, 600, blocks=[
        Block([], id="numbers", recognized="She counted 14", reasons=["low_confidence"], area=[(0, 0), (9, 0), (9, 9), (0, 9)])]).to_dict())
    assert PageAnalysis.from_dict(store.page_analyses(job["id"])[0]).review, "the fixture must be in doubt"
    found = by_id(second_opinion.doubts(store, job))
    assert found["numbers"]["origin"] == {"page": 4, "block": "numbers"} and found["terms"]["origin"] is None


@pytest.mark.asyncio
async def test_what_was_shown_is_exactly_what_is_sent(store, job):
    plan = second_opinion.prepare(store, job, ["terms", "numbers"])
    other = Other()
    await second_opinion.ask(store, job, other, "claude:x", ["terms", "numbers"], plan["digest"])
    assert other.sent == [{k: r[k] for k in ("system", "user")} for r in plan["requests"]]
    everything = str(other.sent)
    assert "Guardia de la Noche" in everything and "espada" not in everything  # only the glossary these passages use
    assert not any(BOOK[k][0] in everything for k in ("good", "omission", "edited", "format"))
    assert not any(t in everything for _, t in BOOK.values())  # nor our own translation


@pytest.mark.asyncio
async def test_nothing_is_sent_if_the_text_changed_since(store, job):
    digest = second_opinion.prepare(store, job, ["numbers"])["digest"]
    other = Other()
    with pytest.raises(UserError) as e:
        await second_opinion.ask(store, {**job, "bible": {"terms": [{"source": "ships", "target": "naves"}]}}, other, "m", ["numbers"], digest)
    assert e.value.code == "second_opinion_changed" and not other.sent
    for ids, code in (([], "second_opinion_selection"), (["nope"], "segment_not_found")):
        with pytest.raises(UserError) as e:
            second_opinion.prepare(store, job, ids)
        assert e.value.code == code


@pytest.mark.asyncio
async def test_the_person_decides_and_their_text_wins(store, job):
    ids = ["numbers", "omission"]
    digest = second_opinion.prepare(store, job, ids)["digest"]
    found = by_id(await second_opinion.ask(store, job, Other(lambda i, t: "Contó 14 barcos y 3 botes."), "claude:x", ids, digest))
    assert found["numbers"]["proposal"] == {"text": "Contó 14 barcos y 3 botes.", "model_id": "claude:x", "problems": [], "stale": False}
    assert found["omission"]["proposal"]["problems"]  # a proposal is checked like any translation
    assert store.segment(job["id"], "numbers")["final"] == BOOK["numbers"][1]  # nothing changed yet

    editing.save(store, job, "omission", "Texto escrito por una persona.")
    assert by_id(second_opinion.doubts(store, job))["omission"]["proposal"]["stale"]
    with pytest.raises(UserError) as e:
        second_opinion.settle(store, job, "omission", True)
    assert e.value.code == "second_opinion_changed"
    assert store.segment(job["id"], "omission")["final"] == "Texto escrito por una persona."
    second_opinion.settle(store, job, "omission", False)

    row = second_opinion.settle(store, job, "numbers", True)
    assert (row["final"], row["edited"]) == ("Contó 14 barcos y 3 botes.", 1)
    assert set(by_id(second_opinion.doubts(store, job))) == {"terms", "format"} and not store.proposals(job["id"])


@pytest.mark.asyncio
async def test_a_proposal_that_breaks_the_format_cannot_be_taken(store, job):
    digest = second_opinion.prepare(store, job, ["format"])["digest"]
    await second_opinion.ask(store, job, Other(lambda i, t: "Dijo jamás y se fue."), "m", ["format"], digest)
    with pytest.raises(UserError) as e:
        second_opinion.settle(store, job, "format", True)
    assert e.value.code == "edit_markup" and store.proposals(job["id"])


@pytest.mark.asyncio
async def test_a_quota_halfway_keeps_the_answers_received(store, job, monkeypatch):
    monkeypatch.setattr(second_opinion, "BATCH_SEGS", 1)
    ids = ["numbers", "terms"]
    digest = second_opinion.prepare(store, job, ids)["digest"]
    with pytest.raises(ProviderError):
        await second_opinion.ask(store, job, Other(fail_at=1), "m", ids, digest)
    assert [p["seg_id"] for p in store.proposals(job["id"])] == ["numbers"]


@pytest.mark.skipif(sys.platform == "win32", reason="the fakes are POSIX scripts")
def test_through_the_app_with_consent(fakes, tmp_path):  # noqa: F811
    fakes.script()
    path = make_epub(tmp_path / "private.epub")
    with TestClient(server.app, headers={"x-folio-token": server.TOKEN}) as client:
        store = server.state.store
        job = fill(store, path)
        url = f"/jobs/{job['id']}"
        r = client.get(f"{url}/doubts")
        assert r.status_code == 200, r.text
        ids = [d["seg_id"] for d in r.json()]
        assert len(ids) == 4
        plan = client.post(f"{url}/second-opinion/preview", json={"seg_ids": ids}).json()
        ask = {"seg_ids": ids, "digest": plan["digest"], "model": {"kind": "cli", "provider": "claude"}}
        # Permission to translate is not permission for this.
        store.give_consent(backends.book_stamp(path), "claude", ["analysis", "translation", "review"])
        r = client.post(f"{url}/second-opinion", json=ask)
        assert (r.status_code, r.json()["detail"]["code"]) == (409, "provider_consent") and not fakes.runs
        client.post("/consents", json={"path": str(path), "provider": "claude", "scopes": ["second_opinion"]})
        r = client.post(f"{url}/second-opinion", json=ask)
        assert r.status_code == 200, r.text
        assert len(fakes.runs) == len(plan["requests"]) and plan["requests"][0]["user"] in fakes.runs[0]["stdin"]
        assert all(d["proposal"] for d in r.json())
        assert store.get_job(job["id"])["stats"]["usage"]["by_purpose"].keys() == {"second_opinion"}
        good = next(d for d in r.json() if not d["proposal"]["problems"])
        before = store.get_job(job["id"])["stats"].get("edit_revision", 0)
        assert client.post(f"{url}/proposal", json={"seg_id": good["seg_id"], "accept": True}).json()["edited"] == 1
        assert store.get_job(job["id"])["stats"]["edit_revision"] == before + 1
        client.delete(url)
