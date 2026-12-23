"""How the EPUB will read, before exporting it.

The book is built exactly as an export would build it, in a folder of ours, and
each chapter is handed to the window as inert HTML: only known elements, no
scripts, forms or navigation, and pictures copied in from the archive, so
showing it can neither run anything nor contact anyone. The window adds a
sandbox and a content policy on top.
"""

import base64
import hashlib
import json
import posixpath
import re
import shutil
from pathlib import Path
from urllib.parse import unquote, urlsplit
from zipfile import ZipFile

from lxml import etree

from . import exports
from .errors import UserError
from .store import Store

POLICY = "default-src 'none'; img-src data:; style-src 'unsafe-inline'"
MOST_ENTRY, MOST_IMAGES = 32 << 20, 24 << 20  # of one file, and of one chapter's pictures
WIDE_COLUMNS = 5

HTML = set("""html body section article aside nav header footer main div p h1 h2 h3 h4 h5 h6 hgroup address blockquote pre hr br wbr ul ol li
dl dt dd figure figcaption img table caption colgroup col thead tbody tfoot tr td th a abbr b bdi bdo cite code data del dfn em i ins kbd mark
q rb rp rt rtc ruby s samp small span strong sub sup time u var center font big tt details summary""".split())
SVG = set("svg g path rect circle ellipse line polyline polygon text tspan image title desc defs lineargradient radialgradient stop clippath".split())
DROPPED = set("""head script style noscript template iframe frame frameset object embed applet param form input button select textarea option
audio video source track canvas link meta base portal foreignobject animate animatemotion animatetransform set use annotation-xml maction""".split())
KEPT_ATTRS = set("""id class dir lang title alt width height colspan rowspan span start value reversed type align valign border cellpadding cellspacing
color size face viewbox preserveaspectratio d x y x1 y1 x2 y2 cx cy r rx ry points fill stroke stroke-width transform offset stop-color display
mathvariant scope headers open""".split())
PICTURES = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif", "webp": "image/webp", "svg": "image/svg+xml"}
_NOTE_TEXT = re.compile(r"^\W{0,2}(?:\d{1,4}|[*†‡§a-z]|[ivxl]{1,6})\W{0,2}$", re.I)
_CSS_URL = re.compile(r"url\s*\(|@import|@namespace|expression\s*\(|-moz-binding|behavior\s*:", re.I)


def _name(el) -> str:
    return etree.QName(el).localname.lower() if isinstance(el.tag, str) else ""


class Book:
    """Read-only view of an EPUB: its chapters in order, its contents and its links."""

    def __init__(self, path: Path) -> None:
        self.zip = ZipFile(path)
        self.names = set(self.zip.namelist())
        self.parser = etree.XMLParser(recover=True, resolve_entities=False, no_network=True, huge_tree=True, load_dtd=False)
        opf_path = self.xml("META-INF/container.xml").find(".//{*}rootfile").get("full-path")
        opf, base = self.xml(opf_path), posixpath.dirname(opf_path)
        items = {i.get("id"): (posixpath.normpath(posixpath.join(base, unquote(i.get("href") or ""))), i) for i in opf.iterfind(".//{*}item")}
        self.spine = [p for r in opf.iterfind(".//{*}itemref") if (p := items.get(r.get("idref"), ("",))[0]) in self.names]
        nav = next((p for p, i in items.values() if "nav" in (i.get("properties") or "").split() and p in self.names), None)
        ncx = next((p for p, i in items.values() if "dtbncx" in (i.get("media-type") or "") and p in self.names), None)
        self.toc = self._toc(nav, ncx)
        self.fixed = "pre-paginated" in "".join(opf.xpath("//*[local-name()='meta'][@property='rendition:layout']/text()"))
        self.trees = {p: self.xml(p) for p in self.spine}
        self.ids = {p: set(t.xpath("//@id")) | set(t.xpath("//*[local-name()='a']/@name")) for p, t in self.trees.items()}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.zip.close()

    def read(self, name: str) -> bytes:
        if self.zip.getinfo(name).file_size > MOST_ENTRY:
            raise UserError("preview_too_big", "a file in the book is too big to show", 422)
        return self.zip.read(name)

    def xml(self, name: str):
        root = etree.fromstring(self.read(name), self.parser)
        if root is None:
            raise UserError("layout_invalid", f"{name} cannot be read", 422)
        return root

    def target(self, at: str, href: str) -> tuple[str, str] | None:
        """(file, place) an address inside the book points to; None when it leaves the book."""
        parts = urlsplit(href.strip())
        if parts.scheme or parts.netloc:
            return None
        return (posixpath.normpath(posixpath.join(posixpath.dirname(at), unquote(parts.path))) if parts.path else at), unquote(parts.fragment)

    def arrives(self, to: tuple[str, str]) -> bool:
        name, place = to
        return name in self.names and (not place or name not in self.ids or place in self.ids[name])

    def _toc(self, nav: str | None, ncx: str | None) -> list[tuple[str, tuple[str, str]]]:
        if nav:
            found = [(" ".join("".join(a.itertext()).split()), self.target(nav, a.get("href") or ""))
                     for n in self.xml(nav).iterfind(".//{*}nav") if "toc" in (n.get("{http://www.idpf.org/2007/ops}type") or "toc").split()
                     for a in n.iterfind(".//{*}a")]
        elif ncx:
            found = [(" ".join("".join(p.find("{*}navLabel").itertext()).split()), self.target(ncx, p.find("{*}content").get("src") or ""))
                     for p in self.xml(ncx).iterfind(".//{*}navPoint") if p.find("{*}navLabel") is not None and p.find("{*}content") is not None]
        else:
            found = []
        return [(title, to) for title, to in found if to]

    def chapters(self) -> list[dict]:
        titles = {}
        for title, (name, _) in self.toc:
            titles.setdefault(name, title)
        out = []
        for p in self.spine:
            heading = next((" ".join("".join(e.itertext()).split()) for e in self.trees[p].iter() if _name(e) in ("h1", "h2", "h3")), "")
            out.append({"title": (titles.get(p) or heading)[:120], "listed": p in titles})
        return out

    # ---- what an e-reader could stumble on ----
    def checks(self) -> dict:
        links = {"internal": 0, "external": 0, "broken": []}
        notes = {"linked": 0, "broken": [], "no_return": 0, "loose": 0}
        tables = {"count": 0, "wide": []}
        for n, p in enumerate(self.spine):
            for el in self.trees[p].iter():
                name = _name(el)
                if name == "table":
                    tables["count"] += 1
                    columns = max((sum(int(c.get("colspan")) if (c.get("colspan") or "").isdigit() else 1 for c in row if _name(c) in ("td", "th"))
                                   for row in el.iter() if _name(row) == "tr"), default=0)
                    if columns > WIDE_COLUMNS:
                        tables["wide"].append({"chapter": n, "columns": columns})
                elif name == "a" and el.get("href"):
                    self._link(n, p, el, links, notes)
                elif name == "sup" and _NOTE_TEXT.match("".join(el.itertext()).strip()):
                    around = {_name(e) for e in (*el.iterancestors(), *el.iter())}
                    notes["loose"] += "a" not in around
        broken_toc = [title for title, to in self.toc if not self.arrives(to)]
        bodies = [next((e for e in self.trees[p].iter() if _name(e) == "body"), None) for p in self.spine]
        blank = [n for n, body in enumerate(bodies) if body is None or not "".join(body.itertext()).strip()
                 and not any(_name(e) in ("img", "image", "svg") for e in body.iter())]
        return {"chapters": {"count": len(self.spine), "toc": len(self.toc), "broken": broken_toc[:50], "blank": blank},
                "tables": tables, "links": {**links, "broken": links["broken"][:50]}, "notes": {**notes, "broken": notes["broken"][:50]}}

    def _link(self, n: int, at: str, el, links: dict, notes: dict) -> None:
        to = self.target(at, el.get("href"))
        if to is None:
            links["external"] += 1
            return
        text = "".join(el.itertext()).strip()
        kind = f'{el.get("{http://www.idpf.org/2007/ops}type") or ""} {el.get("role") or ""}'
        good = self.arrives(to)
        if "noteref" in kind or to[1] and "backlink" not in kind and _NOTE_TEXT.match(text) and self._first(el):
            if good:
                notes["linked"] += 1
                notes["no_return"] += not self._returns(at, el, to)
            else:
                notes["broken"].append({"chapter": n, "text": text[:60]})
            return
        links["internal"] += 1
        if not good:
            links["broken"].append({"chapter": n, "text": text[:60]})

    @staticmethod
    def _first(el) -> bool:
        """A note's own number, at the start of the note, links back: it is not another call."""
        parent = el.getparent()
        while parent is not None and _name(parent) in ("sup", "span", "b", "strong", "small"):
            el, parent = parent, parent.getparent()
        return parent is None or bool((parent.text or "").strip()) or el.getprevious() is not None

    def _returns(self, at: str, el, to: tuple[str, str]) -> bool:
        tree = self.trees.get(to[0])
        note = next((e for e in tree.iter() if isinstance(e.tag, str) and to[1] in (e.get("id"), e.get("name"))), None) if tree is not None else None
        if note is None:
            return True  # outside what we read
        if _name(note) in ("a", "sup", "span") and note.getparent() is not None:
            note = note.getparent()
        return any((back := self.target(to[0], a.get("href"))) and back[0] == at for a in note.iter() if _name(a) == "a" and a.get("href"))

    # ---- inert HTML ----
    def html(self, n: int) -> str:
        p = self.spine[n]
        root = self.trees[p]
        self.room = MOST_IMAGES
        css = "\n".join(self._css(p, root))
        body = next((e for e in root.iter() if _name(e) == "body"), None)
        clean = etree.Element("body")
        if body is not None:
            self._copy(body, clean, p)
            for i, child in enumerate(c for c in clean if isinstance(c.tag, str)):
                child.set("data-n", str(i))
        inner = etree.tostring(clean, method="html", encoding="unicode")
        lang = re.sub(r"[^A-Za-z0-9-]", "", root.get("lang") or root.get("{http://www.w3.org/XML/1998/namespace}lang") or "")
        return (f'<!DOCTYPE html><html lang="{lang}"><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="{POLICY}">'
                f"<style>{css}</style></head>{inner}</html>")

    def _css(self, at: str, root) -> list[str]:
        out = []
        for el in root.iter():
            if _name(el) == "link" and "stylesheet" in (el.get("rel") or "") and (to := self.target(at, el.get("href") or "")) and to[0] in self.names:
                out.append(self.read(to[0]).decode("utf-8", "replace"))
            elif _name(el) == "style":
                out.append("".join(el.itertext()))
        return [_css(c) for c in out]

    def _copy(self, src, dst, at: str) -> None:
        dst.text = src.text
        last = None
        for child in src:
            name = _name(child)
            new = None
            if name and name not in DROPPED:
                math = isinstance(child.tag, str) and "MathML" in (etree.QName(child).namespace or "")
                new = etree.SubElement(dst, name if name in HTML or name in SVG or math and re.fullmatch(r"m[a-z]+", name) else "span")
                self._attributes(child, new, name, at)
                self._copy(child, new, at)
                last = new
            if child.tail:  # what was dropped does not take the following text with it
                if last is None:
                    dst.text = (dst.text or "") + child.tail
                else:
                    last.tail = (last.tail or "") + child.tail

    def _attributes(self, src, dst, name: str, at: str) -> None:
        for key, value in src.attrib.items():
            local = etree.QName(key).localname.lower()
            if local in KEPT_ATTRS:
                dst.set(local, value)
            elif local == "style":
                dst.set("style", _css(value))
        if name in ("img", "image"):
            address = src.get("src") or src.get("href") or src.get("{http://www.w3.org/1999/xlink}href") or ""
            if data := self._picture(at, address):
                dst.set("src" if name == "img" else "href", data)
            else:
                dst.set("data-missing", "")
        elif name == "a" and src.get("href"):
            to = self.target(at, src.get("href"))
            # Only jumps within what is on screen; the rest looks like a link and does nothing.
            dst.set("href", f"#{to[1]}") if to and to[0] == at and to[1] else dst.set("data-link", "book" if to else "web")

    def _picture(self, at: str, address: str) -> str | None:
        to = self.target(at, address)
        kind = PICTURES.get(to[0].rsplit(".", 1)[-1].lower()) if to else None
        if not kind or to[0] not in self.names or self.zip.getinfo(to[0]).file_size > self.room:
            return None
        self.room -= self.zip.getinfo(to[0]).file_size
        return f"data:{kind};base64,{base64.b64encode(self.zip.read(to[0])).decode()}"


def _css(text: str) -> str:
    """The book's own style without anything that could load or close the style element."""
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S).replace("<", " ").replace("\\", " ")
    text = re.sub(r"@(?:import|charset|namespace)[^;]*;?", " ", text, flags=re.I)
    return "".join(part for part in re.split(r"(?<=[;{}])", text) if not _CSS_URL.search(part) or part.endswith("{")) if _CSS_URL.search(text) else text


# ---- the preview of a job ----------------------------------------------------

def _mark(store: Store, job: dict) -> str:
    """Changes whenever the text or the original does."""
    translations = store.translations(job["id"])
    pages = [(a["page"], a.get("status")) for a in store.page_analyses(job["id"])]
    st = Path(job["input_path"]).stat()
    return hashlib.sha256(json.dumps([translations, pages, job["title"], st.st_size, st.st_mtime_ns], sort_keys=True).encode()).hexdigest()[:20]


def build(store: Store, job: dict, data_dir: Path) -> dict:
    """Make (or reuse) the EPUB and describe it. Blocking: for a worker thread."""
    if not Path(job["input_path"]).is_file():
        raise UserError("file_not_found", "source file not found", 404)
    folder, mark = data_dir / "preview" / job["id"], _mark(store, job)
    book, about = folder / f"{mark}.epub", folder / f"{mark}.json"
    if not about.is_file():
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True)
        translations = store.translations(job["id"])
        places: dict[int, tuple[int, int]] | None = None
        pages = None
        if job["format"] == "pdf":
            import pymupdf

            with pymupdf.open(job["input_path"]) as doc:
                pages = doc.page_count
            places = {}
            exports.reflow(store, job, translations, book, places=places)()
        else:
            exports.write_epub(job, translations, book)
        with Book(book) as b:
            about.write_text(json.dumps({"mark": mark, "chapters": b.chapters(), "checks": b.checks(), "fixed": b.fixed,
                                         "places": places, "pages": pages}), encoding="utf-8")
    return json.loads(about.read_text(encoding="utf-8"))


def chapter(job_id: str, data_dir: Path, mark: str, n: int) -> str:
    path = data_dir / "preview" / job_id / f"{mark}.epub"
    if not re.fullmatch(r"[0-9a-f]{20}", mark) or not path.is_file():
        raise UserError("preview_changed", "the book changed: open the preview again", 409)
    with Book(path) as b:
        if not 0 <= n < len(b.spine):
            raise UserError("preview_changed", "there is no such chapter", 404)
        return b.html(n)


def forget(job_id: str, data_dir: Path) -> None:
    shutil.rmtree(data_dir / "preview" / job_id, ignore_errors=True)
