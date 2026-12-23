"""Is this EPUB sound? Our own quick check always; the official EPUBCheck when it is on this computer.

EPUBCheck needs Java, which AIBook does not install or require. It is found
through AIBOOK_EPUBCHECK (path to epubcheck.jar) or an `epubcheck` command.
"""

import json
import os
import posixpath
import shutil
import subprocess
from pathlib import Path
from urllib.parse import unquote, urlsplit
from zipfile import BadZipFile, ZipFile

from lxml import etree


def structure(path: Path) -> list[str]:
    """Problems that stop a reader: broken archive or XML, missing files, dangling links."""
    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True)
    problems: list[str] = []
    try:
        with ZipFile(path) as z:
            names = set(z.namelist())
            if z.namelist()[:1] != ["mimetype"] or z.read("mimetype") != b"application/epub+zip":
                problems.append("mimetype must be the first entry")
            container = etree.fromstring(z.read("META-INF/container.xml"), parser)
            opf_path = container.find(".//{*}rootfile").get("full-path")
            opf = etree.fromstring(z.read(opf_path), parser)
            base = posixpath.dirname(opf_path)
            items = {i.get("id"): posixpath.normpath(posixpath.join(base, unquote(i.get("href"))))
                     for i in opf.iterfind(".//{*}item")}
            problems += [f"missing file {p}" for p in items.values() if p not in names]
            problems += [f"spine refers to {r.get('idref')}" for r in opf.iterfind(".//{*}itemref") if r.get("idref") not in items]
            for field in ("title", "language", "identifier"):
                if not "".join(opf.xpath(f".//*[local-name()='{field}']/text()")).strip():
                    problems.append(f"no {field}")
            ids, links = {}, []
            for name in (p for p in items.values() if p.endswith((".xhtml", ".html")) and p in names):
                try:
                    root = etree.fromstring(z.read(name), parser)
                except etree.XMLSyntaxError as e:
                    problems.append(f"{name}: {e.msg}")
                    continue
                ids[name] = set(root.xpath("//@id"))
                links += [(name, v) for v in root.xpath("//@href|//@src")]
            for name, link in links:
                parts = urlsplit(link)
                if parts.scheme or parts.netloc:
                    continue
                target = posixpath.normpath(posixpath.join(posixpath.dirname(name), unquote(parts.path))) if parts.path else name
                if target not in names:
                    problems.append(f"{name}: {link} does not exist")
                elif parts.fragment and target in ids and parts.fragment not in ids[target]:
                    problems.append(f"{name}: {link} has no such place")
    except (BadZipFile, KeyError, AttributeError, TypeError, etree.XMLSyntaxError) as e:
        problems.append(f"unreadable: {type(e).__name__} {e}")
    return problems


def command() -> list[str] | None:
    jar, java = os.environ.get("AIBOOK_EPUBCHECK"), shutil.which("java")
    if jar and Path(jar).is_file() and java:
        return [java, "-jar", jar]
    found = shutil.which("epubcheck")
    return [found] if found else None


def run(path: Path, timeout: float = 180) -> dict:
    problems = [{"severity": "ERROR", "id": "structure", "message": p} for p in structure(path)]
    tool = command()
    if not tool:
        return {"tool": "internal", "valid": not problems, "messages": problems}
    try:
        done = subprocess.run([*tool, str(path), "--json", "-", "--quiet"], capture_output=True, timeout=timeout,
                              stdin=subprocess.DEVNULL)
        out = done.stdout.decode("utf-8", "replace")
        report = json.loads(out[out.index("{"):])
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:  # e.g. macOS's java stub without a runtime
        return {"tool": "internal", "valid": not problems, "messages": problems, "note": f"EPUBCheck did not run: {type(e).__name__}"}
    messages = [{"severity": m["severity"], "id": m["ID"], "message": m["message"]} for m in report.get("messages", [])]
    bad = any(m["severity"] in ("ERROR", "FATAL") for m in messages)
    return {"tool": "epubcheck", "valid": not (bad or problems), "messages": problems + messages[:200]}
