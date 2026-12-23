import { openUrl, revealItemInDir } from "@tauri-apps/plugin-opener";
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { engine, native, type Conversion, type KindleAttempt, type KindleStatus, type KindleTicket } from "../lib/api";
import { identify, type Deliverable } from "../lib/edition";
import { friendlyError } from "../lib/errors";
import { bytes } from "../lib/format";
import { t, type Key } from "../lib/i18n";
import { outputDir, useApp } from "../lib/store";
import { Button } from "./ui";

export const KINDLE_WEB = "https://www.amazon.com/sendtokindle";

/** The same action everywhere: library, finished translation and conversions. */
export function KindleButton({ path, className, variant }: { path: string; className?: string; variant?: "ghost" | "quiet" }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <Button className={className} variant={variant} onClick={() => setOpen(true)}>{t("kd.send")}</Button>
      {open && <SendToKindle path={path} onClose={() => setOpen(false)} />}
    </>
  );
}

export function SendToKindle({ path: first, onClose }: { path: string; onClose: () => void }) {
  const { jobs, conversions, exports, go } = useApp();
  const [path, setPath] = useState(first);
  const [status, setStatus] = useState<KindleStatus | null>(null);
  const [ticket, setTicket] = useState<KindleTicket | null>(null);
  const [again, setAgain] = useState(false);
  const [busy, setBusy] = useState<"send" | "rebuild" | null>(null);
  const [result, setResult] = useState<KindleAttempt | null>(null);
  const [web, setWeb] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [copyId, setCopyId] = useState<string | null>(null);
  const panel = useRef<HTMLDivElement>(null);
  const item = identify(path, jobs, conversions);
  const { stale, edition, revision, jobId } = item;
  const copy = copyId ? conversions[copyId] : null;

  const prepare = useCallback(async () => {
    setTicket(null);
    setAgain(false);
    setError(null);
    try {
      setStatus(await native.kindleStatus());
      setTicket(await native.kindlePrepare({ path, edition, revision }));
    } catch (e) {
      setError(friendlyError(e));
    }
  }, [path, edition, revision]);
  useEffect(() => { if (!stale) void prepare(); }, [stale, prepare]);

  useEffect(() => {
    const before = document.activeElement as HTMLElement | null;
    panel.current?.focus();
    return () => before?.focus?.();
  }, []);

  const rebuilding = jobId ? exports[jobId] : undefined;
  useEffect(() => { // wait for the rebuild to end well before going on
    if (busy !== "rebuild" || !rebuilding || rebuilding.state === "running" || rebuilding.path !== path) return;
    setBusy(null);
    if (rebuilding.state === "failed") setError(friendlyError(new Error(rebuilding.error ?? ""), rebuilding.error_code));
  }, [busy, rebuilding, path]);
  const rebuild = async () => {
    setBusy("rebuild");
    setError(null);
    useApp.setState((s) => { const e = { ...s.exports }; delete e[jobId!]; return { exports: e }; });
    try {
      await engine.exportBook(jobId!, undefined, path.toLowerCase().endsWith(".epub") && jobs[jobId!].format === "pdf");
    } catch (e) {
      setBusy(null);
      setError(friendlyError(e));
    }
  };

  const send = async () => {
    if (!ticket || busy) return;
    setBusy("send");
    setError(null);
    try {
      if (jobId) { // it may have been corrected since this window opened
        const job = await engine.job(jobId);
        useApp.setState((s) => ({ jobs: { ...s.jobs, [jobId]: { ...s.jobs[jobId], ...job } } }));
        const fresh: Deliverable = identify(path, { [jobId]: job }, {});
        if (fresh.stale || fresh.revision !== revision) return;
      }
      setResult(await native.kindleSend(ticket.id, again));
    } catch (e) {
      await prepare();
      setError(friendlyError(e));
    } finally {
      setBusy(null);
    }
  };

  const openWeb = async () => {
    setError(null);
    try {
      await revealItemInDir(ticket?.path ?? path);
      await openUrl(KINDLE_WEB);
      setWeb(true);
    } catch (e) {
      setError(friendlyError(e));
    }
  };
  const lighter = async () => {
    setError(null);
    try {
      const c = await engine.convert({ path, target: ticket!.format, options: { optimize: true, label: t("kd.optimizedLabel") }, out_dir: outputDir() });
      useApp.setState((s) => ({ conversions: { ...s.conversions, [c.id]: c } }));
      setCopyId(c.id);
    } catch (e) {
      setError(friendlyError(e));
    }
  };

  const tooBig = !!ticket && (!ticket.web.ok || ticket.limits.some((l) => !l.ok));
  const canMail = !!ticket && !ticket.blocked;
  const tooHeavy = ticket?.blocked === "kindle_too_large";
  const most = tooHeavy ? Math.min(...ticket.limits.filter((l) => !l.ok).map((l) => l.limit)) : 0;

  // Out of the side panel it may be opened from: that panel is animated, and would trap it inside.
  return createPortal(
    <div className="fixed inset-0 z-[60] flex items-center justify-center bg-ink/25 p-6 backdrop-blur-[2px]" onClick={(e) => { e.stopPropagation(); if (!busy) onClose(); }}>
      <div ref={panel} tabIndex={-1} role="dialog" aria-modal="true" aria-labelledby="kindle-title"
        onClick={(e) => e.stopPropagation()}
        onKeyDown={(e) => { e.stopPropagation(); if (e.key === "Escape" && !busy) onClose(); }}
        className="rise flex max-h-full w-full max-w-[560px] flex-col overflow-hidden rounded-[22px] border border-rule bg-paper text-left shadow-[0_32px_80px_-24px_rgba(0,0,0,.45)] outline-none">
        <div className="flex items-center justify-between gap-4 px-7 pb-4 pt-6">
          <h2 id="kindle-title" className="display text-[26px] leading-tight">{t("kd.title")}</h2>
          <button aria-label={t("kd.close")} disabled={!!busy} onClick={onClose}
            className="-mr-2 flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-[18px] leading-none text-ink-3 transition-colors hover:bg-card hover:text-ink">×</button>
        </div>
        <div className="min-h-0 overflow-y-auto px-7 pb-7">
        {error && <p role="alert" className="mb-4 rounded-xl bg-ribbon-soft px-4 py-3 text-[13px]">{error}</p>}

        {result ? <Outcome result={result} onRetry={() => { setResult(null); void prepare(); }} onClose={onClose} />
        : stale === "translate" ? (
          <Notice text={t("kd.needsTranslation")}>
            <Button variant="primary" onClick={() => { onClose(); go({ name: "job", id: jobId! }); }}>{t("kd.openJob")}</Button>
          </Notice>
        ) : stale ? (
          <Notice text={t("kd.dirty")}>
            <Button variant="primary" disabled={busy === "rebuild"} onClick={rebuild}>
              {busy === "rebuild" ? <span className="breathe">{t("rv.rebuilding", { p: Math.round((rebuilding?.progress ?? 0) * 100) })}</span> : t("kd.rebuildFirst")}
            </Button>
          </Notice>
        ) : !ticket ? !error && <p className="breathe text-[13px] text-ink-3">{t("kd.checking")}</p> : (
          <>
            <div className="rounded-2xl border border-rule bg-card/60 p-4">
              <div className="flex items-start gap-3.5">
                <span className="mt-0.5 shrink-0 rounded-md border border-rule px-1.5 py-1 text-[10.5px] font-medium leading-none tracking-wide text-ink-2">{ticket.format.toUpperCase()}</span>
                <div className="min-w-0 text-[12.5px] text-ink-2">
                  <p className="select-text text-[14px] font-medium leading-snug text-ink [overflow-wrap:anywhere]">{ticket.file_name}</p>
                  <p className="mt-1">
                    <span>{t(`kd.edition.${ticket.edition}` as Key)}</span> · <span>{size(ticket.size)}</span> · <span>{when(ticket.modified)}</span>
                  </p>
                </div>
              </div>
              {status?.configured && (ticket.sender || ticket.destination) && (
                <dl className="mt-4 grid grid-cols-[auto_1fr] gap-x-4 gap-y-1.5 border-t border-rule pt-3.5 text-[13px]">
                  {ticket.sender && <Row k={t("kd.from")}>{ticket.sender}</Row>}
                  {ticket.destination && <Row k={t("kd.to")}>{ticket.destination}</Row>}
                </dl>
              )}
            </div>
            {ticket.edition === "partial" && <p className="mt-3 text-[12.5px] text-amber">{t("kd.partial")}</p>}

            {canMail ? (
              <section className="mt-5">
                {ticket.previous && (
                  <label className="mb-4 flex items-start gap-3 rounded-xl bg-ribbon-soft px-4 py-3 text-[13px]">
                    <input type="checkbox" checked={again} onChange={(e) => setAgain(e.target.checked)} className="mt-0.5 h-4 w-4 accent-[var(--ribbon)]" />
                    <span>{t(ticket.previous.state === "accepted" ? "kd.sentBefore" : "kd.uncertainBefore", { d: new Date(ticket.previous.at * 1000).toLocaleString() })}</span>
                  </label>
                )}
                <Button variant="primary" className="w-full" disabled={!!busy || (!!ticket.previous && !again)} onClick={send}>
                  {busy === "send" ? <span className="breathe">{t("kd.sending")}</span> : t("kd.confirm")}
                </Button>
                <p className="mt-2.5 text-center text-[12px] text-ink-3">{t("kd.mailHint")}</p>
              </section>
            ) : tooHeavy ? (
              <div className="mt-5">
                <p className="text-[14px] font-medium">{t("kd.tooHeavy", { l: size(most) })}</p>
                <p className="mt-0.5 text-[12.5px] text-ink-2">{t(ticket.web.ok ? "kd.tooHeavyHint" : "kd.tooHeavyBoth", { l: size(ticket.web.limit) })}</p>
              </div>
            ) : (
              <Choice title={t("kd.mail")} hint={t(`err.${ticket.blocked}` as Key)}>
                {(ticket.blocked === "kindle_not_connected" || ticket.blocked === "kindle_addresses") && (
                  <Button onClick={() => { onClose(); go({ name: "settings" }); }}>{t("kd.configure")}</Button>
                )}
              </Choice>
            )}

            <Choice title={t("kd.web")} hint={ticket.web.ok ? t("kd.webHint") : t("kd.limit.amazon_web", { a: size(ticket.web.actual), l: size(ticket.web.limit) })}
              note={web && <p role="status" className="mt-3 border-t border-rule pt-3 text-[12.5px] text-ink-2">{t("kd.webOpened")}</p>}>
              <Button variant={!canMail && ticket.web.ok ? "primary" : "ghost"} disabled={!ticket.web.ok} onClick={openWeb}>{t("kd.openWeb")}</Button>
            </Choice>

            {(tooBig || copy) && (
              <Choice title={t("kd.lighter")} hint={t("kd.lighterHint")}
                note={copy && (copy.status === "failed" ? <p role="alert" className="mt-3 text-[13px] text-ribbon">{friendlyError(new Error(copy.error ?? ""), copy.error_code)}</p>
                  : copy.status !== "done" ? <p className="breathe mt-3 text-[13px]">{t("ex.running", { p: Math.round(copy.progress * 100) })}</p>
                  : copy.output_path !== path && <Compare copy={copy} onUse={() => { setPath(copy.output_path); setWeb(false); }} />)}>
                {!copy && <Button onClick={lighter}>{t("kd.makeLighter")}</Button>}
              </Choice>
            )}
          </>
        )}
        </div>
      </div>
    </div>,
    document.body,
  );
}

const size = (n: number) => bytes(n).replace(".0 ", " ");
const when = (s: number) => new Date(s * 1000).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });

function Row({ k, children }: { k: string; children: ReactNode }) {
  return <><dt className="text-ink-3">{k}</dt><dd className="min-w-0 select-text break-all">{children}</dd></>;
}

/** One way to get the book there: what it does, and its button. */
function Choice({ title, hint, note, children }: { title: string; hint: string; note?: ReactNode; children?: ReactNode }) {
  return (
    <section className="mt-3 rounded-2xl border border-rule p-4">
      <div className="flex items-center justify-between gap-5">
        <div className="min-w-0">
          <h3 className="text-[13.5px] font-medium">{title}</h3>
          <p className="mt-0.5 text-[12.5px] leading-relaxed text-ink-2">{hint}</p>
        </div>
        <div className="shrink-0 whitespace-nowrap empty:hidden">{children}</div>
      </div>
      {note}
    </section>
  );
}

function Notice({ text, children }: { text: string; children: ReactNode }) {
  return <div className="mt-5"><p className="mb-4 text-[13.5px] text-ink-2">{text}</p>{children}</div>;
}

function Outcome({ result, onRetry, onClose }: { result: KindleAttempt; onRetry: () => void; onClose: () => void }) {
  return (
    <div role="status" className="mt-5">
      <p className={`display text-[20px] ${result.state === "accepted" ? "text-moss" : result.state === "uncertain" ? "text-amber" : "text-ribbon"}`}>
        {t(`kd.state.${result.state}` as Key)}
      </p>
      <p className="mt-2 text-[13px] text-ink-2">
        {result.state === "failed" ? friendlyError(new Error(result.code ?? ""), result.code) : t(`kd.state.${result.state}.hint` as Key)}
      </p>
      <div className="mt-5 flex gap-2">
        <Button variant="primary" onClick={onClose}>{t("kd.close")}</Button>
        {result.state !== "accepted" && <Button onClick={onRetry}>{t("kd.review")}</Button>}
      </div>
    </div>
  );
}

/** The same page before and after, to judge the quality before using the copy. */
function Compare({ copy, onUse }: { copy: Conversion; onUse: () => void }) {
  const [n, setN] = useState(0);
  const [urls, setUrls] = useState<string[]>([]);
  const [missing, setMissing] = useState(false);
  useEffect(() => {
    setMissing(false);
    Promise.all([engine.conversionView(copy.id, n, "source"), engine.conversionView(copy.id, n, "output")]).then(setUrls);
  }, [copy.id, n]);
  return (
    <div className="mt-3">
      <div className="grid grid-cols-2 gap-3">
        {urls.map((u, i) => (
          <figure key={i}>
            <figcaption className="eyebrow mb-1">{t(i ? "kd.edition.optimized" : "job.original")}</figcaption>
            {!missing && <img src={u} onError={() => setMissing(true)} alt="" className="w-full bg-white" />}
          </figure>
        ))}
      </div>
      {missing && <p className="text-[12.5px] text-ink-3">{t("kd.noMore")}</p>}
      <div className="mt-3 flex items-center gap-2">
        <Button variant="quiet" aria-label={t("pr.prevPage")} disabled={!n} onClick={() => setN(n - 1)}>←</Button>
        <span className="tabular text-[12.5px]">{n + 1}</span>
        <Button variant="quiet" aria-label={t("pr.nextPage")} disabled={missing} onClick={() => setN(n + 1)}>→</Button>
        <span className="flex-1" />
        <Button variant="primary" onClick={onUse}>{t("kd.useCopy")}</Button>
      </div>
    </div>
  );
}
