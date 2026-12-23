"""SQLite persistence for jobs and per-segment checkpoints."""

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from .translate.segments import Segment

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    input_path TEXT NOT NULL,
    output_path TEXT,
    format TEXT NOT NULL,
    title TEXT,
    src TEXT NOT NULL,
    tgt TEXT NOT NULL,
    quality TEXT NOT NULL,
    model_id TEXT NOT NULL,
    options TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL,
    phase TEXT,
    progress REAL NOT NULL DEFAULT 0,
    bible TEXT,
    error TEXT,
    stats TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS segments (
    job_id TEXT NOT NULL,
    seg_id TEXT NOT NULL,
    idx INTEGER NOT NULL,
    chapter INTEGER NOT NULL,
    chapter_title TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    source TEXT NOT NULL,
    extra TEXT NOT NULL DEFAULT '{}',
    draft TEXT,
    final TEXT,
    flags TEXT,
    edited INTEGER NOT NULL DEFAULT 0,
    saved_at REAL,
    PRIMARY KEY (job_id, seg_id)
);
CREATE INDEX IF NOT EXISTS segments_job_idx ON segments(job_id, idx);
CREATE TABLE IF NOT EXISTS pdf_ocr_pages (
    job_id TEXT NOT NULL,
    page INTEGER NOT NULL,
    blocks TEXT NOT NULL,
    saved_at REAL,
    PRIMARY KEY (job_id, page)
);
CREATE TABLE IF NOT EXISTS page_regions (
    job_id TEXT NOT NULL,
    page INTEGER NOT NULL,
    status TEXT NOT NULL,
    data TEXT NOT NULL,
    saved_at REAL,
    PRIMARY KEY (job_id, page)
);
CREATE TABLE IF NOT EXISTS page_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    page INTEGER NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS page_history_idx ON page_history(job_id, page, id);
CREATE TABLE IF NOT EXISTS proposals (
    job_id TEXT NOT NULL,
    seg_id TEXT NOT NULL,
    model_id TEXT NOT NULL,
    text TEXT NOT NULL,
    problems TEXT NOT NULL,
    base TEXT NOT NULL,
    saved_at REAL NOT NULL,
    PRIMARY KEY (job_id, seg_id)
);
CREATE TABLE IF NOT EXISTS consents (
    book TEXT NOT NULL,
    provider TEXT NOT NULL,
    scope TEXT NOT NULL,
    given_at REAL NOT NULL,
    PRIMARY KEY (book, provider, scope)
);
"""

# An edit settles a warning, except those about the edit itself.
SHARED_EDIT = "shared_edit"        # one older correction now applies to several places
SOURCE_CHANGED = "source_changed"  # the original text was corrected after this was translated
FLAGGED = f"(flags IS NOT NULL AND (edited=0 OR flags LIKE '%{SHARED_EDIT}%' OR flags LIKE '%{SOURCE_CHANGED}%'))"

JOB_FIELDS = (
    "id", "input_path", "output_path", "format", "title", "src", "tgt", "quality", "model_id",
    "options", "status", "phase", "progress", "bible", "error", "stats", "created_at", "updated_at",
)


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        cols = {r["name"] for r in self._db.execute("PRAGMA table_info(segments)")}
        if "edited" not in cols:  # databases from before paragraph editing
            self._db.execute("ALTER TABLE segments ADD COLUMN edited INTEGER NOT NULL DEFAULT 0")
        if "saved_at" not in cols:
            self._db.execute("ALTER TABLE segments ADD COLUMN saved_at REAL")
        if "saved_at" not in {r["name"] for r in self._db.execute("PRAGMA table_info(pdf_ocr_pages)")}:
            self._db.execute("ALTER TABLE pdf_ocr_pages ADD COLUMN saved_at REAL")
        self._lock = threading.Lock()
        # Jobs that were running when the app quit are resumable, not failed.
        self._db.execute("UPDATE jobs SET status='paused' WHERE status IN ('running','queued')")

    def close(self) -> None:
        self._db.close()

    # ---- jobs ----
    def create_job(self, **fields) -> dict:
        now = time.time()
        job = {
            "id": uuid.uuid4().hex[:12],
            "output_path": None,
            "title": None,
            "options": {},
            "status": "queued",
            "phase": None,
            "progress": 0.0,
            "bible": None,
            "error": None,
            "stats": {},
            "created_at": now,
            "updated_at": now,
            **fields,
        }
        row = {k: _enc(job[k]) for k in JOB_FIELDS}
        with self._lock:
            self._db.execute(
                f"INSERT INTO jobs ({','.join(JOB_FIELDS)}) VALUES ({','.join('?' * len(JOB_FIELDS))})",
                [row[k] for k in JOB_FIELDS],
            )
        return job

    def update_job(self, job_id: str, **fields) -> None:
        fields["updated_at"] = time.time()
        sets = ",".join(f"{k}=?" for k in fields)
        with self._lock:
            self._db.execute(f"UPDATE jobs SET {sets} WHERE id=?", [*(_enc(v) for v in fields.values()), job_id])

    def get_job(self, job_id: str) -> dict | None:
        r = self._db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return _job(r) if r else None

    def list_jobs(self) -> list[dict]:
        return [_job(r) for r in self._db.execute("SELECT * FROM jobs ORDER BY created_at DESC")]

    def delete_job(self, job_id: str) -> None:
        with self._lock:
            self._db.execute("DELETE FROM segments WHERE job_id=?", (job_id,))
            for table in ("pdf_ocr_pages", "page_regions", "page_history", "proposals"):
                self._db.execute(f"DELETE FROM {table} WHERE job_id=?", (job_id,))
            self._db.execute("DELETE FROM jobs WHERE id=?", (job_id,))

    # ---- another model's proposals, beside the translation ----
    def proposals(self, job_id: str) -> list[dict]:
        rows = self._db.execute("SELECT * FROM proposals WHERE job_id=?", (job_id,))
        return [{**dict(r), "problems": json.loads(r["problems"])} for r in rows]

    def save_proposal(self, job_id: str, seg_id: str, model_id: str, text: str, problems: list[str], base: str) -> None:
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO proposals VALUES (?,?,?,?,?,?,?)",
                             (job_id, seg_id, model_id, text, json.dumps(problems), base, time.time()))

    def drop_proposal(self, job_id: str, seg_id: str) -> None:
        with self._lock:
            self._db.execute("DELETE FROM proposals WHERE job_id=? AND seg_id=?", (job_id, seg_id))

    # ---- consent to send a book to a provider ----
    def consent(self, book: str, provider: str) -> set[str]:
        return {r[0] for r in self._db.execute("SELECT scope FROM consents WHERE book=? AND provider=?", (book, provider))}

    def give_consent(self, book: str, provider: str, scopes: list[str]) -> None:
        with self._lock:
            self._db.executemany("INSERT OR IGNORE INTO consents VALUES (?,?,?,?)",
                                 [(book, provider, scope, time.time()) for scope in scopes])

    def withdraw_consent(self, book: str, provider: str) -> None:
        with self._lock:
            self._db.execute("DELETE FROM consents WHERE book=? AND provider=?", (book, provider))

    def ocr_page(self, job_id: str, page: int) -> list | None:
        row = self._db.execute("SELECT blocks FROM pdf_ocr_pages WHERE job_id=? AND page=?", (job_id, page)).fetchone()
        return json.loads(row[0]) if row else None

    # ---- page analysis ----
    # `pdf_ocr_pages` is only read: it holds pages recognised by earlier versions.
    def page_analysis(self, job_id: str, page: int) -> dict | None:
        row = self._db.execute("SELECT data FROM page_regions WHERE job_id=? AND page=?", (job_id, page)).fetchone()
        return json.loads(row[0]) if row else None

    def page_analyses(self, job_id: str) -> list[dict]:
        return [json.loads(r[0]) for r in self._db.execute(
            "SELECT data FROM page_regions WHERE job_id=? ORDER BY page", (job_id,))]

    def save_page_analysis(self, job_id: str, data: dict, undoable: bool = False) -> None:
        with self._lock:
            self._db.execute("BEGIN")
            if undoable:
                self._db.execute("INSERT INTO page_history (job_id, page, data)"
                                 " SELECT job_id, page, data FROM page_regions WHERE job_id=? AND page=?",
                                 (job_id, data["page"]))
                self._db.execute("DELETE FROM page_history WHERE job_id=? AND page=? AND id NOT IN (SELECT id FROM"
                                 " page_history WHERE job_id=? AND page=? ORDER BY id DESC LIMIT 50)",
                                 (job_id, data["page"]) * 2)
            self._db.execute("INSERT OR REPLACE INTO page_regions (job_id, page, status, data, saved_at)"
                             " VALUES (?, ?, ?, ?, ?)",
                             (job_id, data["page"], data["status"], json.dumps(data, ensure_ascii=False), time.time()))
            self._db.execute("COMMIT")

    def undo_page(self, job_id: str, page: int) -> dict | None:
        """Go back to the page as it was before the last correction."""
        with self._lock:
            row = self._db.execute("SELECT id, data FROM page_history WHERE job_id=? AND page=? ORDER BY id DESC LIMIT 1",
                                   (job_id, page)).fetchone()
            if not row:
                return None
            self._db.execute("BEGIN")
            self._db.execute("UPDATE page_regions SET data=?, status='ok', saved_at=? WHERE job_id=? AND page=?",
                             (row["data"], time.time(), job_id, page))
            self._db.execute("DELETE FROM page_history WHERE id=?", (row["id"],))
            self._db.execute("COMMIT")
        return json.loads(row["data"])

    def undo_depth(self, job_id: str, page: int) -> int:
        return self._db.execute("SELECT COUNT(*) FROM page_history WHERE job_id=? AND page=?", (job_id, page)).fetchone()[0]

    # ---- segments ----
    def has_segments(self, job_id: str) -> bool:
        return self._db.execute("SELECT 1 FROM segments WHERE job_id=? LIMIT 1", (job_id,)).fetchone() is not None

    def add_segments(self, job_id: str, segs: list[Segment]) -> None:
        with self._lock:
            self._db.execute("BEGIN")
            self._db.executemany(
                "INSERT OR IGNORE INTO segments (job_id, seg_id, idx, chapter, chapter_title, kind, source, extra)"
                " VALUES (?,?,?,?,?,?,?,?)",
                [(job_id, s.id, i, s.chapter, s.chapter_title, s.kind, s.source, json.dumps(s.extra))
                 for i, s in enumerate(segs)],
            )
            self._db.execute("COMMIT")

    def segments(self, job_id: str) -> list[dict]:
        return [dict(r) for r in self._db.execute(
            "SELECT * FROM segments WHERE job_id=? ORDER BY idx", (job_id,))]

    def recent_translations(self, job_id: str, limit: int = 8) -> list[dict]:
        return [dict(r) for r in self._db.execute(
            "SELECT * FROM segments WHERE job_id=? AND kind NOT IN ('attr','meta','legacy')"
            " AND COALESCE(final, draft) IS NOT NULL ORDER BY idx DESC LIMIT ?", (job_id, limit))]

    def find_segments(self, job_id: str, flagged: bool = False, query: str = "",
                      offset: int = 0, limit: int = 200) -> tuple[list[dict], int]:
        """A page of segments for review, plus the total that match."""
        where, args = "job_id=? AND kind NOT IN ('attr','meta','legacy')", [job_id]
        if flagged:
            where += f" AND {FLAGGED}"
        if query:
            where += " AND (source LIKE ? OR COALESCE(final, draft, '') LIKE ?)"
            args += [f"%{query}%"] * 2
        total = self._db.execute(f"SELECT COUNT(*) FROM segments WHERE {where}", args).fetchone()[0]
        rows = self._db.execute(f"SELECT * FROM segments WHERE {where} ORDER BY idx LIMIT ? OFFSET ?",
                                [*args, limit, offset])
        return [dict(r) for r in rows], total

    def segment(self, job_id: str, seg_id: str) -> dict | None:
        r = self._db.execute("SELECT * FROM segments WHERE job_id=? AND seg_id=?", (job_id, seg_id)).fetchone()
        return dict(r) if r else None

    def save_edit(self, job_id: str, seg_id: str, text: str) -> None:
        """A translation chosen by the user: it wins over drafts and clears warnings."""
        with self._lock:
            self._db.execute(
                "UPDATE segments SET final=?, flags=NULL, edited=1, saved_at=? WHERE job_id=? AND seg_id=?",
                (text, time.time(), job_id, seg_id),
            )

    def record_paragraph(self, job_id: str, seg_id: str, page: int | None, source: str, translation: str,
                         flags: list[str] | None = None, place: dict | None = None) -> None:
        """Store a paragraph translated outside our pipeline (BabelDOC, OCR); user edits are kept."""
        with self._lock:
            self._db.execute(
                "INSERT INTO segments (job_id, seg_id, idx, chapter, kind, source, extra, draft, flags, saved_at)"
                " VALUES (?, ?, (SELECT COALESCE(MAX(idx), -1) + 1 FROM segments WHERE job_id=?), ?, 'para', ?, ?, ?, ?, ?)"
                " ON CONFLICT(job_id, seg_id) DO UPDATE SET source=excluded.source, draft=excluded.draft, final=NULL,"
                " extra=excluded.extra, flags=excluded.flags, saved_at=excluded.saved_at WHERE segments.edited=0",
                (job_id, seg_id, job_id, page or 0, source, json.dumps(place or {}), translation,
                 json.dumps(flags) if flags else None, time.time()),
            )

    def occurrence(self, job_id: str, seg_id: str, page: int, source: str, legacy_id: str,
                   place: dict | None = None) -> str | None:
        """The stored translation of one paragraph in one place.

        Databases from before per-occurrence identity keep one row per distinct
        text. The first time a place asks for it, that row is copied so each
        place can be edited on its own.
        """
        row = self.segment(job_id, seg_id)
        if row:
            return row["final"] or row["draft"]
        old = self.segment(job_id, legacy_id)
        if not old or not (old["final"] or old["draft"]):
            return None
        with self._lock:
            self._db.execute(
                "INSERT OR IGNORE INTO segments (job_id, seg_id, idx, chapter, kind, source, extra, draft, final, flags,"
                " edited, saved_at) VALUES (?, ?, (SELECT MAX(idx) + 1 FROM segments WHERE job_id=?), ?, 'para', ?, ?, ?, ?, ?, ?, ?)",
                (job_id, seg_id, job_id, page, source, json.dumps({**(place or {}), "legacy": legacy_id}), old["draft"], old["final"],
                 old["flags"], old["edited"], time.time()))
        return old["final"] or old["draft"]

    def has_legacy_paragraphs(self, job_id: str) -> bool:
        return self._db.execute("SELECT 1 FROM segments WHERE job_id=? AND (seg_id LIKE 'pdf:%') LIMIT 1",
                                (job_id,)).fetchone() is not None

    def finish_migration(self, job_id: str) -> int:
        """Once every place has its own row, hide the shared ones and flag edits whose intended place is unknown."""
        with self._lock:
            copies: dict[str, list[sqlite3.Row]] = {}
            for r in self._db.execute("SELECT seg_id, extra, edited, flags FROM segments WHERE job_id=?"
                                      " AND extra LIKE '%\"legacy\"%'", (job_id,)):
                copies.setdefault(json.loads(r["extra"])["legacy"], []).append(r)
            self._db.execute("BEGIN")
            shared = 0
            for legacy_id, rows in copies.items():
                hidden = self._db.execute("UPDATE segments SET kind='legacy' WHERE job_id=? AND seg_id=? AND kind='para'",
                                          (job_id, legacy_id)).rowcount
                if hidden and len(rows) > 1:
                    for r in rows:
                        if r["edited"]:
                            shared += 1
                            self._db.execute("UPDATE segments SET flags=? WHERE job_id=? AND seg_id=?",
                                             (json.dumps([SHARED_EDIT]), job_id, r["seg_id"]))
            self._db.execute("COMMIT")
        return shared

    def has_translations(self, job_id: str, seg_ids: list[str]) -> bool:
        marks = ",".join("?" * len(seg_ids))
        return bool(seg_ids) and self._db.execute(
            f"SELECT 1 FROM segments WHERE job_id=? AND COALESCE(final, draft) IS NOT NULL AND seg_id IN ({marks}) LIMIT 1",
            (job_id, *seg_ids)).fetchone() is not None

    def source_changed(self, job_id: str, seg_id: str, source: str) -> None:
        """The original was corrected: an approved translation stays but is flagged; a model's draft is discarded.

        Without a source the region is gone or stays as an image: the approved text is hidden, in case of an undo.
        """
        with self._lock:
            self._db.execute("UPDATE segments SET source=?, flags=?, kind=? WHERE job_id=? AND seg_id=? AND edited=1",
                             (source, json.dumps([SOURCE_CHANGED]), "para" if source else "legacy", job_id, seg_id))
            self._db.execute("DELETE FROM segments WHERE job_id=? AND seg_id=? AND edited=0", (job_id, seg_id))

    def saved_at(self, job_id: str) -> float | None:
        row = self._db.execute("SELECT MAX(saved_at) FROM (SELECT MAX(saved_at) AS saved_at FROM segments WHERE job_id=?"
                               " UNION ALL SELECT MAX(saved_at) FROM page_regions WHERE job_id=?)", (job_id, job_id)).fetchone()
        return row[0]

    def counts(self, job_id: str) -> dict:
        r = self._db.execute(
            "SELECT COUNT(*) AS total,"
            " SUM(CASE WHEN COALESCE(final, draft) IS NOT NULL THEN 1 ELSE 0 END) AS translated,"
            f" SUM(CASE WHEN {FLAGGED} THEN 1 ELSE 0 END) AS flagged,"
            " SUM(edited) AS edited"
            " FROM segments WHERE job_id=? AND kind NOT IN ('attr','meta','legacy')", (job_id,)).fetchone()
        return {k: r[k] or 0 for k in ("total", "translated", "flagged", "edited")}

    def save_draft(self, job_id: str, seg_id: str, draft: str, flags: list[str] | None = None) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE segments SET draft=?, flags=?, saved_at=? WHERE job_id=? AND seg_id=? AND edited=0",
                (draft, json.dumps(flags) if flags else None, time.time(), job_id, seg_id),
            )

    def save_final(self, job_id: str, seg_id: str, final: str, flags: list[str] | None = None) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE segments SET final=?, flags=COALESCE(?, flags), saved_at=? WHERE job_id=? AND seg_id=? AND edited=0",
                (final, json.dumps(flags) if flags else None, time.time(), job_id, seg_id),
            )

    def translations(self, job_id: str) -> dict[str, str]:
        return {
            r["seg_id"]: (r["final"] or r["draft"])
            for r in self._db.execute("SELECT seg_id, draft, final FROM segments WHERE job_id=?", (job_id,))
            if (r["final"] or r["draft"])
        }


def _enc(v):
    return json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v


def _job(r: sqlite3.Row) -> dict:
    d = dict(r)
    for k in ("options", "stats"):
        d[k] = json.loads(d[k] or "{}")
    d["bible"] = json.loads(d["bible"]) if d["bible"] else None
    return d
