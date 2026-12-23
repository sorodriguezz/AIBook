import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { engine } from "../lib/api";
import { friendlyError } from "../lib/errors";
import { t, type Key } from "../lib/i18n";
import type { PageAction, PageBlock, PageData, PageIssue, PagesOverview } from "../lib/types";
import { Button } from "./ui";

export const blockText = (b: PageBlock) => b.corrected ?? b.text ?? "";
const reasonText = (r: string) => {
  const key = `reason.${r}` as Key;
  const label = t(key);
  return label === key ? t(`layout.${r}` as Key) : label;
};
export const reasonList = (reasons: string[]) => reasons.map(reasonText).join(" ");
const inField = (e: { target: EventTarget }) => /^(TEXTAREA|INPUT|SELECT)$/.test((e.target as HTMLElement).tagName);

/** The page as the engine reads it: selectable regions, reading order and extracted text.
 *  Corrections are saved as they are made; nothing here needs a model. */
export default function PageReview({ jobId, initial, locked, jump, onChanged }: {
  jobId: string;
  initial?: PagesOverview;
  locked?: boolean;
  jump?: { page: number; block?: string | null } | null;
  onChanged?: () => void;
}) {
  const [overview, setOverview] = useState<PagesOverview | null>(initial ?? null);
  const [issues, setIssues] = useState<PageIssue[]>([]);
  const [index, setIndex] = useState<number | null>(jump?.page ?? initial?.sample[0] ?? null);
  const [page, setPage] = useState<PageData | null>(null);
  const [image, setImage] = useState<string | null>(null);
  const [selected, setSelected] = useState<string[]>(jump?.block ? [jump.block] : []);
  const [text, setText] = useState("");
  const [busy, setBusy] = useState<"load" | "save" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const root = useRef<HTMLDivElement>(null);
  const area = useRef<HTMLTextAreaElement>(null);
  const wanted = useRef<string | null>(jump?.block ?? null);

  const refresh = useCallback(async () => {
    const [o, i] = await Promise.all([engine.pages(jobId), engine.issues(jobId)]);
    setOverview(o);
    setIssues(i);
    setIndex((n) => n ?? o.sample[0] ?? 0);
  }, [jobId]);
  useEffect(() => { refresh().catch((e) => setError(friendlyError(e))); }, [refresh]);
  useEffect(() => {
    if (!jump) return;
    wanted.current = jump.block ?? null;
    setIndex(jump.page);
    setSelected(jump.block ? [jump.block] : []);
  }, [jump]);

  useEffect(() => {
    if (index === null) return;
    let alive = true;
    setBusy("load");
    setError(null);
    setPage(null);
    engine.pageUrl(jobId, index, "source").then((u) => alive && setImage(u)).catch(() => {});
    engine.page(jobId, index).then((p) => {
      if (!alive) return;
      setPage(p);
      const target = p.blocks.find((b) => b.id === wanted.current) ?? p.blocks.find((b) => b.review) ?? p.blocks[0];
      wanted.current = null;
      setSelected(target ? [target.id] : []);
      setBusy(null);
      refresh().catch(() => {}); // opening a page may have recognised it
    }).catch((e) => {
      if (!alive) return;
      setError(friendlyError(e));
      setBusy(null);
    });
    return () => { alive = false; };
  }, [jobId, index, refresh]);

  const current = page?.blocks.find((b) => b.id === selected[selected.length - 1]) ?? null;
  const original = current ? blockText(current) : "";
  useEffect(() => setText(original), [current?.id, original]);

  const act = async (req: PageAction) => {
    if (index === null || busy || locked) return;
    setBusy("save");
    setError(null);
    try {
      const order = page?.blocks.findIndex((b) => b.id === (req.block ?? selected[0])) ?? 0;
      const next = await engine.correctPage(jobId, index, req);
      setPage(next);
      const keep = next.blocks.find((b) => b.id === req.block) ?? next.blocks[Math.min(Math.max(order, 0), next.blocks.length - 1)];
      setSelected(keep ? [keep.id] : []);
      await refresh();
      onChanged?.();
    } catch (e) {
      setError(friendlyError(e));
    } finally {
      setBusy(null);
      root.current?.focus({ preventScroll: true });
    }
  };

  const again = async () => {
    if (index === null || busy || locked) return;
    setBusy("load");
    setError(null);
    try {
      setPage(await engine.recognizePage(jobId, index));
      setSelected([]);
      await refresh();
      onChanged?.();
    } catch (e) {
      setError(friendlyError(e));
    } finally {
      setBusy(null);
    }
  };

  const step = (by: number) => {
    if (!page?.blocks.length) return;
    const at = page.blocks.findIndex((b) => b.id === current?.id);
    const next = page.blocks[Math.min(page.blocks.length - 1, Math.max(0, at + by))];
    setSelected([next.id]);
  };
  const goTo = (i: PageIssue) => {
    if (i.page === index) setSelected(i.block ? [i.block] : []);
    else {
      wanted.current = i.block;
      setIndex(i.page);
    }
  };
  const nextIssue = () => {
    if (!issues.length || index === null) return;
    const order = page?.blocks.map((b) => b.id) ?? [];
    const place = (i: PageIssue) => i.page * 1e4 + (i.page === index && i.block ? order.indexOf(i.block) : 0);
    const here = index * 1e4 + (current ? order.indexOf(current.id) : -1);
    goTo(issues.find((i) => place(i) > here) ?? issues[0]);
  };
  const order = current && page ? page.blocks.indexOf(current) : -1;
  const move = (by: number) => {
    if (current?.editable && page && order + by >= 0 && order + by < page.blocks.length)
      void act({ action: "move", block: current.id, to: order + by });
  };
  const total = overview?.pages.length ?? 0;

  const onKey = (e: React.KeyboardEvent) => {
    const mod = e.metaKey || e.ctrlKey;
    if (inField(e)) {
      if (e.key === "Escape") root.current?.focus();
      if (e.key === "Enter" && mod && current?.editable && e.target === area.current) void act({ action: "text", block: current.id, text });
      return;
    }
    if (mod && e.key.toLowerCase() === "z") void act({ action: "undo" });
    else if (mod) return;
    else if (e.altKey && e.key === "ArrowUp") move(-1);
    else if (e.altKey && e.key === "ArrowDown") move(1);
    else if (e.key === "ArrowDown") step(1);
    else if (e.key === "ArrowUp") step(-1);
    else if (e.key === "PageDown" && index !== null && index < total - 1) setIndex(index + 1);
    else if (e.key === "PageUp" && index) setIndex(index - 1);
    else if (e.key === "Enter" && e.target === root.current && current?.editable) area.current?.focus();
    else if (e.key.toLowerCase() === "n") nextIssue();
    else return;
    e.preventDefault();
  };

  const pending = useMemo(() => overview?.pages.filter((p) => p.needs_ocr && p.status === "pending").length ?? 0, [overview]);
  const info = overview?.pages.find((p) => p.page === index);
  const disabled = !!busy || !!locked || !current?.editable;
  const undoable = !!page?.undo && !busy && !locked;

  return (
    <div ref={root} tabIndex={0} onKeyDown={onKey} role="region" aria-label={t("pr.title")} className="outline-none">
      <div className="flex flex-wrap items-center gap-2 text-[12.5px]">
        <Button variant="quiet" aria-label={t("pr.prevPage")} disabled={!index} onClick={() => setIndex(index! - 1)}>←</Button>
        <label className="flex items-center gap-2 text-ink-2">
          {t("pr.pageLabel")}
          <input type="number" min={1} max={total || 1} value={index === null ? "" : index + 1}
            onChange={(e) => { const n = Number(e.target.value); if (n >= 1 && n <= total) setIndex(n - 1); }}
            className="tabular h-8 w-16 rounded-lg border border-rule bg-card px-2 text-center outline-none focus:border-ink-3" />
          / {total || "…"}
        </label>
        <Button variant="quiet" aria-label={t("pr.nextPage")} disabled={index === null || index >= total - 1} onClick={() => setIndex(index! + 1)}>→</Button>
        {info && <span className="text-ink-3">· {t(`pr.kind.${page?.kind ?? info.kind}` as Key)}</span>}
        <span className="flex-1" />
        {(overview?.sample.length ?? 0) > 1 && <span className="text-ink-3">{t("pr.sample")}</span>}
        {(overview?.sample.length ?? 0) > 1 && overview!.sample.map((n) => (
          <button key={n} onClick={() => setIndex(n)} aria-pressed={n === index}
            className={`rounded-full px-2.5 py-1 ${n === index ? "bg-ink text-paper" : "bg-paper-2 text-ink-2 hover:text-ink"}`}>{n + 1}</button>
        ))}
        <Button disabled={!issues.length} onClick={nextIssue} title="N">{t("pr.nextIssue")}</Button>
      </div>
      <p className="mt-2 text-[12px] text-ink-3" role="status">
        {pending > 0 ? t("pr.partial", { n: pending }) : t("pr.complete")}
      </p>
      {locked && <p className="mt-2 text-[12.5px] text-amber">{t("err.source_locked")}</p>}
      {overview?.bible_stale && <p className="mt-2 text-[12.5px] text-amber">{t("pr.bibleStale")}</p>}
      {error && <p role="alert" className="mt-3 rounded-xl bg-ribbon-soft px-4 py-3 text-[13px]">{error}</p>}

      <div className="mt-4 grid grid-cols-[minmax(0,1.15fr)_minmax(0,1fr)] gap-6">
        <div className="relative self-start overflow-hidden rounded-[3px] bg-white shadow-[0_8px_24px_-12px_rgba(40,25,10,.45)]">
          {image && <img src={image} alt={t("job.page", { n: (index ?? 0) + 1 })} className="block w-full" draggable={false} />}
          {page && (
            <svg viewBox="0 0 1 1" preserveAspectRatio="none" className="absolute inset-0 h-full w-full">
              {page.blocks.map((b) => {
                const on = selected.includes(b.id);
                const color = b.review ? "#b07a1f" : b.origin === "native" || b.cls === "figure" ? "#8f877c" : "#4f6b3c";
                return (
                  <polygon key={b.id} data-region={b.id} points={b.polygon.map((p) => p.join(",")).join(" ")}
                    fill={on ? "#c4402b" : color} fillOpacity={on ? 0.16 : 0.07} stroke={on ? "#c4402b" : color}
                    strokeWidth={on ? 2.5 : 1.2} vectorEffect="non-scaling-stroke" className="cursor-pointer"
                    onClick={(e) => setSelected((s) => e.shiftKey ? (s.includes(b.id) ? s.filter((x) => x !== b.id) : [...s, b.id]) : [b.id])} />
                );
              })}
            </svg>
          )}
          {page?.blocks.map((b, i) => (
            <span key={b.id} className={`tabular pointer-events-none absolute -translate-y-1/2 rounded px-1 text-[10px] font-semibold text-white ${selected.includes(b.id) ? "bg-[#c4402b]" : "bg-black/55"}`}
              style={{ left: `${Math.min(...b.polygon.map((p) => p[0])) * 100}%`, top: `${Math.max(0.01, Math.min(...b.polygon.map((p) => p[1]))) * 100}%` }}>{i + 1}</span>
          ))}
          {busy === "load" && <div className="absolute inset-x-0 top-0 bg-black/60 px-3 py-2 text-[12px] text-white"><span className="breathe">{t("pr.reading")}</span></div>}
        </div>

        <div className="min-w-0">
          {current ? (
            <section aria-label={t("pr.region")}>
              <div className="flex items-center justify-between gap-2 text-[12px] text-ink-3">
                <span>{order + 1} · {t(`pr.cls.${current.cls}` as Key)}{current.keep ? ` · ${t("pr.kept")}` : ""}{current.human ? ` · ${t("pr.checked")}` : ""}</span>
                {current.confidence != null && <span title={t("pr.scoreHint")}>{t("pr.score", { n: current.confidence.toFixed(2) })}</span>}
              </div>
              {current.reasons.length > 0 && !current.human && <p className="mt-2 text-[12.5px] text-amber">{reasonList(current.reasons)}</p>}
              {current.editable ? (
                <>
                  <textarea ref={area} value={text} onChange={(e) => setText(e.target.value)} disabled={!!locked} aria-label={t("pr.text")}
                    rows={Math.min(14, Math.max(4, Math.ceil(text.length / 48)))}
                    className="reading mt-2 w-full resize-y select-text rounded-xl border border-rule bg-card px-3 py-2 outline-none focus:border-ink-3" />
                  <div className="mt-2 flex flex-wrap gap-2">
                    <Button variant="primary" disabled={disabled || !text.trim() || (text === original && !current.keep && current.human)}
                      onClick={() => act(text === original ? { action: current.keep ? "use" : "accept", block: current.id } : { action: "text", block: current.id, text })}>
                      {t(text === original ? (current.keep ? "pr.use" : "pr.accept") : "pr.save")}
                    </Button>
                    {!current.keep && <Button disabled={disabled} onClick={() => act({ action: "keep", block: current.id })}>{t("pr.keep")}</Button>}
                    <Button disabled={disabled} onClick={() => act({ action: "retry", block: current.id })}>{t("pr.retry")}</Button>
                  </div>
                  <div className="mt-1 flex flex-wrap">
                    <Button variant="quiet" disabled={disabled || order <= 0} onClick={() => move(-1)} title="Alt ↑">↑ {t("pr.earlier")}</Button>
                    <Button variant="quiet" disabled={disabled || order >= (page?.blocks.length ?? 0) - 1} onClick={() => move(1)} title="Alt ↓">↓ {t("pr.later")}</Button>
                    <Button variant="quiet" disabled={disabled || text !== original}
                      onMouseDown={(e) => e.preventDefault()} // keep the cursor in the text
                      onClick={() => act({ action: "split", block: current.id, at: area.current?.selectionStart ?? 0 })} title={t("err.split_position")}>{t("pr.split")}</Button>
                    <Button variant="quiet" disabled={!!busy || !!locked || selected.length < 2} onClick={() => act({ action: "merge", blocks: selected })} title={t("pr.mergeHint")}>
                      {t("pr.merge")}</Button>
                  </div>
                </>
              ) : (
                <p className="reading mt-2 max-h-48 select-text overflow-y-auto text-ink-2">{current.cls === "figure" ? t("pr.figure") : blockText(current)}</p>
              )}
            </section>
          ) : page && <p className="text-[13px] text-ink-3">{page.status === "failed" ? t("reason.ocr_failed") : page.blocks.length ? t("pr.choose") : t("pr.nothing")}</p>}

          <div className="mt-3 flex flex-wrap gap-2 border-t border-rule pt-3">
            <Button variant="quiet" disabled={!undoable} onClick={() => act({ action: "undo" })} title="⌘Z / Ctrl Z">↶ {t("pr.undo")}</Button>
            {info?.needs_ocr && <Button variant="quiet" disabled={!!busy || !!locked} onClick={again}>{t("pr.again")}</Button>}
          </div>

          {!!page?.blocks.length && (
            <ol className="mt-3 max-h-64 overflow-y-auto border-y border-rule" aria-label={t("pr.order")}>
              {page.blocks.map((b, i) => (
                <li key={b.id}>
                  <button onClick={(e) => setSelected((s) => e.shiftKey ? [...new Set([...s, b.id])] : [b.id])} aria-current={selected.includes(b.id)}
                    className={`flex w-full gap-2 px-2 py-1.5 text-left text-[12.5px] ${selected.includes(b.id) ? "bg-card text-ink" : "text-ink-2 hover:bg-card/60"}`}>
                    <span className="tabular w-5 shrink-0 text-ink-3">{i + 1}</span>
                    <span className="min-w-0 flex-1 truncate">{b.cls === "figure" ? t("pr.cls.figure") : blockText(b) || t("reason.unreadable")}</span>
                    {b.review && <span className="text-amber" title={reasonList(b.reasons)}>●</span>}
                  </button>
                </li>
              ))}
            </ol>
          )}

          <details className="mt-4 text-[12.5px]" open={issues.length > 0 && issues.length < 30}>
            <summary className="cursor-pointer font-medium">{t("pr.issues", { n: issues.length })}</summary>
            <ul className="mt-1 max-h-56 overflow-y-auto">
              {issues.map((i, n) => (
                <li key={n}>
                  <button onClick={() => goTo(i)} className="w-full rounded-lg px-2 py-1.5 text-left text-ink-2 hover:bg-card">
                    <span className="tabular text-ink-3">{t("rv.page", { n: i.page + 1 })}</span> · {reasonList(i.reasons)}
                    {i.text && <span className="block truncate text-ink-3">{i.text}</span>}
                  </button>
                </li>
              ))}
            </ul>
          </details>
          <p className="mt-3 text-[11.5px] leading-relaxed text-ink-3">{t("pr.keys")}</p>
        </div>
      </div>
    </div>
  );
}
