import { useCallback, useEffect, useRef, useState } from "react";
import { engine } from "../lib/api";
import { friendlyError } from "../lib/errors";
import { t } from "../lib/i18n";
import { noBrowserMenu } from "../lib/menu";
import type { BookPreview, Job } from "../lib/types";
import { Button, Select } from "./ui";

/** The reflowable edition at a chosen width and letter size, next to the same page of the PDF.
 *  The chapter is inert HTML in a frame that cannot run scripts, navigate or load anything. */
export default function ReadingPreview({ job }: { job: Job }) {
  const [book, setBook] = useState<BookPreview | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [chapter, setChapter] = useState(0);
  const [page, setPage] = useState(0);
  const [html, setHtml] = useState<string | null>(null);
  const [image, setImage] = useState<string | null>(null);
  const [width, setWidth] = useState(380);
  const [size, setSize] = useState(17);
  const [cut, setCut] = useState(0);
  const frame = useRef<HTMLIFrameElement>(null);
  const target = useRef<number | null>(null);
  const faithful = job.status === "done" && !!job.output_path;
  const revision = job.stats?.edit_revision;

  useEffect(() => {
    let alive = true;
    setError(null);
    setBook(null);
    engine.preview(job.id).then((b) => {
      if (!alive) return;
      setBook(b);
      setChapter((c) => Math.min(c, Math.max(0, b.chapters.length - 1)));
    }).catch((e) => alive && setError(friendlyError(e)));
    return () => { alive = false; };
  }, [job.id, revision, job.status]);

  useEffect(() => {
    if (!book?.chapters.length) return;
    let alive = true;
    setHtml(null);
    engine.previewChapter(job.id, book.mark, chapter).then((r) => alive && setHtml(r.html)).catch((e) => alive && setError(friendlyError(e)));
    return () => { alive = false; };
  }, [job.id, book, chapter]);

  useEffect(() => {
    if (job.format !== "pdf") return;
    let alive = true;
    engine.pageUrl(job.id, page, faithful ? "output" : "source")
      .then((u) => alive && setImage(`${u}&v=${job.stats?.exported_at ?? 0}`)).catch(() => {});
    return () => { alive = false; };
  }, [job.id, job.format, page, faithful, job.stats?.exported_at]);

  /** Applies the controls, goes to the page's place, and finds what does not fit. */
  const settle = useCallback(() => {
    const doc = frame.current?.contentDocument;
    if (!doc?.body) return;
    doc.addEventListener("contextmenu", noBrowserMenu); // macOS does not deliver it: see menu.rs
    doc.documentElement.style.fontSize = `${size}px`;
    doc.body.style.padding = "0 14px";
    if (target.current !== null) {
      const el = doc.querySelector<HTMLElement>(`[data-n="${target.current}"]`);
      const view = doc.scrollingElement;
      if (el && view) view.scrollTop = Math.max(0, el.offsetTop - 10);
    }
    const limit = doc.documentElement.clientWidth;
    setCut([...doc.querySelectorAll("table, pre")].filter((e) => e.scrollWidth > limit || e.getBoundingClientRect().right > limit + 1).length);
  }, [size]);
  useEffect(settle, [settle, width]);

  const showPage = (n: number) => {
    setPage(n);
    const place = placeOf(book, n);
    if (!place) return;
    target.current = place[1];
    if (place[0] === chapter) settle();
    else setChapter(place[0]);
  };
  const showChapter = (n: number) => {
    target.current = 0;
    setChapter(n);
    const first = Object.entries(book?.places ?? {}).filter(([, [c]]) => c === n).map(([p]) => Number(p));
    if (first.length) setPage(Math.min(...first));
  };

  if (error) return <p role="alert" className="rounded-xl bg-ribbon-soft px-4 py-3 text-[13px]">{error}</p>;
  if (!book) return <p role="status" className="breathe text-[13px] text-ink-3">{t("rd.building")}</p>;
  const pdf = job.format === "pdf";
  return (
    <div>
      <p className="mb-4 max-w-[640px] text-[12.5px] text-ink-2">{t("rd.approx")}{book.fixed && ` ${t("rd.fixed")}`}</p>
      <div className="mb-4 flex flex-wrap items-center gap-x-6 gap-y-3 text-[12.5px] text-ink-2">
        <div className="w-[260px]">
          <Select label={t("rd.chapter")} value={String(chapter)} onChange={(v) => showChapter(Number(v))}>
            {book.chapters.map((c, i) => <option key={i} value={i}>{c.title || t("rd.part", { n: i + 1 })}</option>)}
          </Select>
        </div>
        <label className="flex items-center gap-2">{t("rd.width")}
          <input type="range" min={260} max={760} step={10} value={width} onChange={(e) => setWidth(Number(e.target.value))} className="w-[120px] accent-[var(--ribbon)]" />
        </label>
        <label className="flex items-center gap-2">{t("rd.size")}
          <input type="range" min={11} max={32} value={size} onChange={(e) => setSize(Number(e.target.value))} className="w-[120px] accent-[var(--ribbon)]" />
        </label>
      </div>
      <div className={pdf ? "grid grid-cols-2 items-start gap-6" : ""}>
        {pdf && (
          <div>
            <div className="eyebrow mb-2">{t(faithful ? "rd.pdf" : "rd.pdfSource")}</div>
            {image && <img src={image} alt={t("job.page", { n: page + 1 })} draggable={false}
              className="w-full rounded-[3px] bg-white shadow-[0_8px_24px_-12px_rgba(40,25,10,.45)]" />}
          </div>
        )}
        <div className="min-w-0">
          <div className="eyebrow mb-2">{t("rd.epub")}</div>
          <div className="overflow-x-auto">
            {html === null ? <p className="breathe text-[13px] text-ink-3">{t("rd.building")}</p> : (
              // Same origin only so that this window can measure and scroll it; without allow-scripts nothing in it runs.
              <iframe ref={frame} title={t("rd.epub")} sandbox="allow-same-origin" srcDoc={html} onLoad={settle} referrerPolicy="no-referrer"
                style={{ width, colorScheme: "light" }} className="h-[560px] rounded-[3px] bg-white shadow-[0_8px_24px_-12px_rgba(40,25,10,.45)]" />
            )}
          </div>
          {cut > 0 && <p role="status" className="mt-2 text-[12.5px] text-amber">{t("rd.cut", { n: cut })}</p>}
        </div>
      </div>
      {pdf && !!book.pages && (
        <div className="mt-5 flex items-center justify-center gap-4">
          <Button variant="quiet" aria-label={t("rd.prev")} disabled={page === 0} onClick={() => showPage(page - 1)}>←</Button>
          <span className="tabular text-[13px] text-ink-2">{t("job.page", { n: page + 1 })}</span>
          <Button variant="quiet" aria-label={t("rd.next")} disabled={page >= book.pages - 1} onClick={() => showPage(page + 1)}>→</Button>
        </div>
      )}
      {pdf && !book.places?.[page] && <p className="mt-1 text-center text-[12px] text-ink-3">{t("rd.nothing")}</p>}
      <Checks book={book} pdf={pdf} onChapter={showChapter} />
    </div>
  );
}

/** Where a page starts; one whose text was joined to the page before is found there. */
function placeOf(book: BookPreview | null, page: number): [number, number] | null {
  for (let n = page; n >= 0; n--) if (book?.places?.[n]) return book.places[n];
  return null;
}

function Checks({ book, pdf, onChapter }: { book: BookPreview; pdf: boolean; onChapter: (n: number) => void }) {
  const { chapters, tables, links, notes } = book.checks;
  const rows: { name: string; ok: boolean; text: string; at?: number }[] = [
    { name: t("rd.c.chapters"), ok: !chapters.broken.length && !chapters.blank.length && chapters.toc > 0, at: chapters.blank[0],
      text: [t("rd.c.chaptersOk", { n: chapters.count, k: chapters.toc }), chapters.broken.length && t("rd.c.tocBroken", { n: chapters.broken.length }),
        chapters.blank.length && t("rd.c.blank", { n: chapters.blank.length })].filter(Boolean).join(" ") },
    { name: t("rd.c.tables"), ok: !tables.wide.length, at: tables.wide[0]?.chapter,
      text: tables.count ? [t("rd.c.tablesOk", { n: tables.count }), tables.wide.length && t("rd.c.wide", { n: tables.wide.length })].filter(Boolean).join(" ") : t("rd.c.none") },
    { name: t("rd.c.links"), ok: !links.broken.length, at: links.broken[0]?.chapter,
      text: links.internal + links.external ? [t("rd.c.linksOk", { n: links.internal, k: links.external }), links.broken.length && t("rd.c.broken", { n: links.broken.length })].filter(Boolean).join(" ") : t("rd.c.none") },
    { name: t("rd.c.notes"), ok: !notes.broken.length && !notes.no_return && !notes.loose, at: notes.broken[0]?.chapter,
      text: [notes.linked ? t("rd.c.notesOk", { n: notes.linked }) : !notes.broken.length && !notes.loose && t(pdf ? "rd.c.notesPdf" : "rd.c.none"),
        notes.broken.length && t("rd.c.broken", { n: notes.broken.length }), notes.no_return && t("rd.c.noReturn", { n: notes.no_return }),
        notes.loose && t("rd.c.loose", { n: notes.loose })].filter(Boolean).join(" ") },
  ];
  return (
    <section aria-label={t("rd.checks")} className="mt-8 rounded-xl border border-rule px-4 py-3 text-[13px]">
      <div className="mb-2 font-medium">{t("rd.checks")}</div>
      <ul className="space-y-1.5">
        {rows.map((r) => (
          <li key={r.name} className="flex items-baseline gap-3">
            <span className="w-[80px] shrink-0 text-ink-3">{r.name}</span>
            <span className={`flex-1 ${r.ok ? "text-ink-2" : "text-amber"}`}>{r.text}</span>
            {!r.ok && r.at !== undefined && <Button variant="quiet" className="h-6" onClick={() => onChapter(r.at!)}>{t("rd.see")}</Button>}
          </li>
        ))}
      </ul>
    </section>
  );
}
